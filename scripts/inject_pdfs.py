# -*- coding: utf-8 -*-
"""批量处理 PDF 论文：先翻译成中文 → 再抽取实体/关系 → 注入类脑认知图谱

用法：
  python inject_pdfs.py --paper 2026.acl-long.33.pdf   # 试点：只处理指定论文
  python inject_pdfs.py                                # 处理数据集目录全部 PDF
  python inject_pdfs.py --max-chars 30000              # 每篇最多取前 N 字符
  python inject_pdfs.py --dry-run                      # 只翻译+抽取预览，不写库
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 项目根（scripts 的上一级）
import argparse
import glob
import os
import re
import time
from functools import partial

import pypdf

from brain_kg.brain_graph import Neo4jBrainCognitiveGraph
from brain_kg.neo4j_driver import Neo4jDriver
from brain_kg import llm_client, mineru_parser
from config import Config, data_root
from inject import EXTRACT_PROMPT, extract_relations, parse_json, store_paper_metadata, write_to_graph

DEFAULT_DIR = os.path.join(data_root(), "arxiv_pdfs")
TRANSLATED_DIR = os.path.join(data_root(), "translated")
CHUNK_SIZE = 5000
CHUNK_OVERLAP = 200

ARXIV_ID_RE = re.compile(r"(\d{4}\.\d{4,5})(?:v\d+)?")

TRANSLATE_PROMPT = """你是一名专业学术翻译。请将下面的英文文本准确翻译成中文：
- 保持专业术语准确，首次出现的术语可附英文原文（如“工作记忆（working memory）”）。
- 保留段落与编号结构。
- 只输出翻译后的中文文本，不要输出任何解释。

英文文本：
{text}
"""


def extract_pdf_text(path: str, report=print) -> str:
    """提取文本：优先 MinerU（保留 LaTeX 公式），失败回退 pypdf。

    .txt 直接读取（不含公式）。MinerU 结果按 (path, mtime) 缓存，
    与 parse_pdf_structured 共享同一次调用，公式抽取阶段取页码块零开销。
    """
    if path.lower().endswith(".txt"):
        with open(path, encoding="utf-8") as f:
            return re.sub(r"\n{3,}", "\n\n", f.read())
    # 优先 MinerU：保留 $$...$$ / $...$ LaTeX，下游公式抽取依赖此格式
    if mineru_parser.available():
        try:
            text = mineru_parser.parse_pdf(path)
            report("  文本提取: MinerU（LaTeX 公式保留）")
            return text
        except Exception as e:
            report(f"  ⚠️ MinerU 解析失败，回退 pypdf: {e}")
    # 回退 pypdf：扁平文本，公式会被破坏（仅实体/翻译可用）
    reader = pypdf.PdfReader(path)
    parts = []
    for page in reader.pages:
        try:
            parts.append(page.extract_text() or "")
        except Exception:
            parts.append("")
    report("  文本提取: pypdf（公式未保留）")
    return re.sub(r"\n{3,}", "\n\n", "\n".join(parts))


def chunk_text(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list:
    if len(text) <= size:
        return [text]
    chunks, start = [], 0
    while start < len(text):
        end = min(start + size, len(text))
        chunks.append(text[start:end])
        if end >= len(text):
            break
        start = end - overlap
    return chunks


def call_with_retry(fn, retries: int = 4, backoff: float = 3.0, report=print):
    """调用 LLM，失败自动重试（网络抖动/服务端临时错误）"""
    last_err = None
    for attempt in range(retries):
        try:
            return fn()
        except Exception as e:
            last_err = e
            report(f"    重试 {attempt + 1}/{retries}（{type(e).__name__}: {e}）")
            time.sleep(backoff * (attempt + 1))
    raise last_err


def translate_chunk(text: str, report=print) -> str:
    prompt = TRANSLATE_PROMPT.replace("{text}", text)
    return call_with_retry(partial(llm_client.generate_response, prompt, temperature=0.2),
                           report=report).strip()


def extract_chunk(text: str, report=print) -> dict:
    """两阶段抽取：先实体（NER）再关系（RE），失败重试"""

    def _run():
        return extract_relations(text)

    return call_with_retry(_run, report=report)


def merge_data(all_entities: list, all_relations: list):
    """跨分块合并：实体按 name 去重；关系按 (source, predicate, target) 去重取最大权重

    关系的 evidence（原文依据）一并保留，写图谱时进入 assertions，供争议挖掘取证。
    """
    ent_map = {}
    for e in all_entities:
        name = str(e.get("name", "")).strip()
        if not name:
            continue
        if name not in ent_map:
            ent_map[name] = {"name": name, "type": e.get("type", "未知"),
                             "description": e.get("description", "")}
        else:
            # 描述取更详尽者
            if len(str(e.get("description", ""))) > len(str(ent_map[name]["description"])):
                ent_map[name]["description"] = e.get("description", "")

    rel_map = {}
    for rel in all_relations:
        src = str(rel.get("source", "")).strip()
        tgt = str(rel.get("target", "")).strip()
        pred = str(rel.get("predicate", "关联")).strip()
        if not src or not tgt:
            continue
        key = (src, pred, tgt)
        w = float(rel.get("weight", 0.5))
        # evidence（原文依据）随关系一起保留，供争议挖掘展示证据链；重复关系取更长的依据
        ev = str(rel.get("evidence", "") or "").strip()
        if key not in rel_map:
            rel_map[key] = {"source": src, "target": tgt, "predicate": pred,
                            "weight": w, "evidence": ev}
        else:
            rel_map[key]["weight"] = max(rel_map[key]["weight"], w)
            if len(ev) > len(rel_map[key].get("evidence", "")):
                rel_map[key]["evidence"] = ev
    return list(ent_map.values()), list(rel_map.values())


def _print_report(msg, pct=None):
    """默认进度上报：直接打印（兼容 report(msg, pct) 签名）"""
    print(msg, flush=True)


def resolve_paper_meta(path: str) -> dict:
    """解析论文元数据：优先按文件名中的 arXiv ID 调官方 API，否则回退为文件名"""
    name = os.path.basename(path)
    meta = {"source": name, "arxiv_id": "",
            "title": os.path.splitext(name)[0], "authors": [],
            "abstract": "", "published": "", "categories": []}
    m = ARXIV_ID_RE.search(name)
    if not m:
        return meta
    from arxiv_fetch import fetch
    try:
        entries = fetch(id_list=m.group(1), max_results=1)
        if entries:
            e = entries[0]
            meta.update({"arxiv_id": e["arxiv_id"], "title": e["title"],
                         "authors": e["authors"], "abstract": e["abstract"],
                         "published": e["published"], "categories": e["categories"]})
            print(f"  arXiv 元数据: {e['title'][:70]}")
    except Exception as ex:
        print(f"  arXiv 元数据获取失败（回退文件名）: {ex}")
    return meta


def load_or_translate(path: str, name: str, en_chunks: list, skip_translate: bool,
                      report=_print_report, base_pct: float = 0.0, span: float = 1.0):
    """复用已有中文译文，或重新翻译全部分块（report 用于进度上报，pct 0~1）"""
    zh_path = os.path.join(TRANSLATED_DIR, name.replace(".pdf", "_中文.txt"))
    if skip_translate and os.path.exists(zh_path):
        with open(zh_path, encoding="utf-8") as f:
            report(f"  复用已有中文译文: {zh_path}", pct=base_pct)
            return f.read()

    total = len(en_chunks)
    zh_chunks = []
    for i, c in enumerate(en_chunks, 1):
        report(f"  [{i}/{total}] 翻译中...", pct=base_pct + (i - 1) / total * span)
        try:
            zh_chunks.append(translate_chunk(c, report=report))
        except Exception as e:
            report(f"    翻译失败: {e}")

    zh_text = "\n\n".join(zh_chunks)
    os.makedirs(TRANSLATED_DIR, exist_ok=True)
    with open(zh_path, "w", encoding="utf-8") as f:
        f.write(zh_text)
    report(f"  中文译文已保存: {zh_path}", pct=base_pct + span)
    return zh_text


def process_paper(path: str, driver: Neo4jDriver, max_chars: int, dry_run: bool,
                  skip_translate: bool = False, report=_print_report,
                  base_pct: float = 0.0, pct_span: float = 1.0,
                  extract_math: bool = None) -> dict:
    """处理单篇论文。report(msg, pct) 上报进度，pct 为 0~1 区间内比例；
    base_pct/pct_span 用于多篇时把本片进度映射到全局区间。

    extract_math：是否抽取公式/定理并写入 Formula 图谱。None 时取 Config.EXTRACT_MATH。
    流程：① 文本提取(MinerU) → ② 公式抽取+写入(节点/边，概念连接暂缓)
          → ③ 翻译 EN→ZH → ④ 实体/关系抽取+写入 → ⑤ 公式↔实体概念连接
    """
    if extract_math is None:
        extract_math = Config.EXTRACT_MATH
    name = os.path.basename(path)
    report(f"\n=== 处理: {name} ===", pct=base_pct)
    text = extract_pdf_text(path, report=report)
    if max_chars:
        text = text[:max_chars]
    en_chunks = chunk_text(text)
    report(f"原文 {len(text)} 字符 → {len(en_chunks)} 个分块", pct=base_pct + 0.02 * pct_span)

    # 进度分段：文本0.05 / 公式0.20 / 翻译0.45 / 实体0.25 / 概念连接0.05
    P_TEXT, P_MATH, P_TR, P_ENT, P_LINK = 0.05, 0.20, 0.45, 0.25, 0.05
    math_data = None

    # ---- ① 公式/定理抽取（在原文 Markdown 上进行，LaTeX 语言中立）----
    if extract_math:
        try:
            from math_extract import extract_math as _extract_math, verify_math, enrich_pages
            from brain_kg.math_graph import write_math_to_graph, link_math_to_entities
            # 取 MinerU 结构化块（与 extract_pdf_text 共享缓存）补全页码
            blocks = []
            if mineru_parser.available():
                try:
                    blocks = mineru_parser.parse_pdf_structured(path)
                except Exception as e:
                    report(f"  ⚠️ 取结构化块失败（页码归因降级）: {e}")
            m_base = base_pct + P_TEXT * pct_span
            m_span = P_MATH * pct_span
            report("  公式/定理抽取中...", pct=m_base)
            math_data = _extract_math(text, report=lambda msg, pct=None: report(
                msg, pct=(m_base + (pct or 0) * m_span if pct is not None else None)))
            math_data = verify_math(math_data)
            if blocks:
                filled = enrich_pages(math_data["elements"], blocks)
                if filled:
                    report(f"  页码归因: 补全 {filled} 个元素页码", pct=m_base + m_span)
            n_el = len(math_data.get("elements", []))
            n_rel = len(math_data.get("relations", []))
            report(f"  公式抽取汇总: 元素 {n_el} 个, 关系 {n_rel} 条"
                   + (f"，告警 {len(math_data.get('warnings', []))}" if math_data.get("warnings") else ""),
                   pct=m_base + m_span)
            if not dry_run and n_el:
                store_paper_metadata(driver, resolve_paper_meta(path))  # 确保 Paper 节点存在
                write_math_to_graph(driver, name, math_data, report=report)
        except Exception as e:
            report(f"  ⚠️ 公式抽取阶段失败（继续实体流程）: {e}")
            import traceback; traceback.print_exc()
            math_data = None
    else:
        report("  已跳过公式/定理抽取（--no-math）")

    # ---- ② 翻译为中文（或复用已有译文）----
    tr_base = base_pct + (P_TEXT + P_MATH) * pct_span
    T_SPAN = P_TR
    zh_text = load_or_translate(path, name, en_chunks, skip_translate,
                                report=report, base_pct=tr_base, span=pct_span * T_SPAN)

    # ---- ③ 从中文抽取实体与关系 ----
    ent_base = base_pct + (P_TEXT + P_MATH + P_TR) * pct_span
    zh_chunks = chunk_text(zh_text)
    total = len(zh_chunks)
    all_ent, all_rel = [], []
    for i, c in enumerate(zh_chunks, 1):
        report(f"  [{i}/{total}] 抽取中...",
               pct=ent_base + (i - 1) / total * pct_span * P_ENT)
        try:
            data = extract_chunk(c, report=report)
            all_ent += data.get("entities", []) or []
            all_rel += data.get("relations", []) or []
        except Exception as e:
            report(f"    抽取失败: {e}")

    entities, relations = merge_data(all_ent, all_rel)
    report(f"  抽取汇总: 实体 {len(entities)} 个, 关系 {len(relations)} 条",
           pct=base_pct + (P_TEXT + P_MATH + P_TR + P_ENT) * pct_span)

    if dry_run:
        return {"file": name, "entities": len(entities), "relations": len(relations),
                "math_elements": len(math_data["elements"]) if math_data else 0,
                "math_relations": len(math_data["relations"]) if math_data else 0}

    # 写入论文元数据节点（arXiv API / 文件名回退），再写知识三元组并关联
    store_paper_metadata(driver, resolve_paper_meta(path))
    result = write_to_graph(driver, entities, relations, source=name)

    # ---- ④ 公式↔实体 概念连接（实体已写入，现可建立 REFERENCES 边）----
    if extract_math and math_data and math_data.get("elements"):
        try:
            link_math_to_entities(driver, name, math_data, report=report)
        except Exception as e:
            report(f"  ⚠️ 公式↔实体连接失败: {e}")

    return {"file": name, **result,
            "math_elements": len(math_data["elements"]) if math_data else 0,
            "math_relations": len(math_data["relations"]) if math_data else 0}


def main():
    parser = argparse.ArgumentParser(description="PDF 论文翻译成中文并注入类脑认知图谱")
    parser.add_argument("--dir", default=DEFAULT_DIR, help="PDF 所在目录")
    parser.add_argument("--paper", nargs="+", help="只处理指定文件名（可多个）")
    parser.add_argument("--max-chars", type=int, default=0, help="每篇最多处理前 N 字符，0=全文")
    parser.add_argument("--dry-run", action="store_true", help="仅翻译+抽取预览，不写入数据库")
    parser.add_argument("--skip-translate", action="store_true", help="复用已有中文译文，不重新翻译")
    parser.add_argument("--no-math", action="store_true", help="跳过公式/定理抽取（快速重跑）")
    args = parser.parse_args()

    pdfs = sorted(glob.glob(os.path.join(args.dir, "*.pdf")))
    if args.paper:
        pdfs = [p for p in pdfs if os.path.basename(p) in args.paper]
    if not pdfs:
        parser.error(f"目录中未找到 PDF 文件: {args.dir}")

    driver = Neo4jDriver(uri=Config.NEO4J_URI, user=Config.NEO4J_USER, password=Config.NEO4J_PASSWORD)
    graph = Neo4jBrainCognitiveGraph(driver)
    graph._update_global_stats_from_db()
    print("注入前统计:", graph.stats())
    try:
        for p in pdfs:
            try:
                result = process_paper(p, driver, args.max_chars, args.dry_run, args.skip_translate,
                                       extract_math=not args.no_math)
                print("  ✅", result)
            except Exception as e:
                print(f"  ❌ {os.path.basename(p)} 处理失败: {e}")
        if not args.dry_run:
            print("\n注入后统计:", graph.stats())
    finally:
        driver.close()


if __name__ == "__main__":
    main()
