# -*- coding: utf-8 -*-
"""数学公式/定理结构化抽取：从 MinerU Markdown（LaTeX 完整保留）中抽取全部数学元素，
并做双重验证（LaTeX 合法性 + 引用闭包），输出可写入图谱的结构化数据。

抽取对象：公式(formula)、定理(theorem)、引理(lemma)、推论(corollary)、
        定义(definition)、命题(proposition)。

输出 JSON：
  elements: [{label, kind, latex, description, page, prerequisites, conclusion, purpose}]
  relations: [{source, target, type, description}]   # 公式间有向逻辑关系
  concept_links: [{element, concept, relation}]       # 公式↔概念 显式引用

抽取阶段在原文（英文）Markdown 上进行：LaTeX 是语言中立的，且公式上下文在
原文中最清晰。中文翻译与实体抽取仍走原管线，概念连接由 math_graph 用 bge-m3
语义匹配补全（避免英中术语不一致导致的漏连）。
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 项目根
import re

from brain_kg import llm_client
from config import Config
from inject import parse_json  # 复用鲁棒 JSON 解析

# 数学元素类型枚举（防止 LLM 自由发挥）
VALID_KINDS = {"formula", "theorem", "lemma", "corollary", "definition", "proposition"}
# 关系类型枚举 → Neo4j 边类型
VALID_RELATIONS = {
    "derives_from": "DERIVES_FROM",       # 推导自（A 由 B 推导而来）
    "prerequisite_of": "PREREQUISITE_OF", # 前提（B 是 A 的前提）
    "applies_to": "APPLIES_TO",           # 应用于（A 应用于 B）
    "proves": "PROVES",                   # 证明（A 证明 B）
    "equivalent_to": "EQUIVALENT_TO",     # 等价（A 等价于 B）
}

MATH_EXTRACT_PROMPT = """你是数学文献结构化抽取引擎。请从下面的学术论文 Markdown 文本中，\
严格、完整地抽取所有数学元素及其逻辑关系。公式以 LaTeX 形式保留（$...$ 或 $$...$$）。

抽取要求（务必 100% 完整，宁多勿漏）：
1. elements：抽取所有公式、定理、引理、推论、定义、命题。
   - label：论文中的原始编号（如 "公式(3)"、"Eq.(3)"、"Theorem 2"、"定理2"、"Lemma 1"）。\
若无编号则用简短描述性标签（如 "损失函数"、"注意力定义"）。同一编号只出现一次。
   - kind：必须是下列之一：formula / theorem / lemma / corollary / definition / proposition。
   - latex：数学内容的 LaTeX 源码，逐字保留所有符号、上下标、希腊字母、特殊字符，\
不要翻译或改写。定理/引理类若以文字陈述为主无 LaTeX，则 latex 留空字符串。
   - description：用中文一句话概括该元素的含义或作用。
   - page：若上下文可推断页码则填整数，否则填 null。
   - prerequisites：该元素显式依赖的其他元素 label 列表（如文中出现 "by Eq.(1)"、\
"from Theorem 2"、"根据公式(3)"）。无则空数组。
   - conclusion：仅定理/引理/推论类填写其核心结论（中文），其余留空字符串。
   - purpose：该元素在论文中的作用（如 "用于定义损失函数"、"证明收敛性"），中文。
2. relations：抽取元素之间的有向逻辑关系。source/target 必须是 elements 中已出现的 label。
   - type 必须是：derives_from / prerequisite_of / applies_to / proves / equivalent_to。
   - description：中文简述该关系。
3. concept_links：抽取元素与文中概念术语的显式关联。
   - element：elements 中的 label。
   - concept：文中出现的概念/术语（英文原文，如 "attention mechanism"、"loss function"）。
   - relation：references（默认）。

只输出一个严格的 JSON 对象，不要输出任何其他文字、解释或 markdown 代码块标记。
JSON 格式：
{
  "elements": [{"label": "公式(3)", "kind": "formula", "latex": "...", "description": "...",
                 "page": 5, "prerequisites": ["公式(1)"], "conclusion": "", "purpose": "..."}],
  "relations": [{"source": "公式(3)", "target": "公式(1)", "type": "derives_from", "description": "..."}],
  "concept_links": [{"element": "公式(3)", "concept": "attention mechanism", "relation": "references"}]
}

论文 Markdown 文本：
{text}
"""


def _chunk_markdown(text: str, size: int) -> list:
    """按大小分块，块边界避开 $$...$$ 公式（防公式被切断导致 LLM 漏抽/错抽）。"""
    if len(text) <= size:
        return [text]
    chunks, start = [], 0
    n = len(text)
    while start < n:
        end = min(start + size, n)
        if end < n:
            # 向后扩展到最近的不在 $$...$$ 内的安全切点（双换行优先）
            look = text[start:end]
            # 找最后一个段落断点
            cut = max(look.rfind("\n\n"), look.rfind("\n#"), look.rfind(". "))
            if cut > size * 0.5:
                end = start + cut + 1
            # 校验不切断 $$...$$：统计 start..end 内 $$ 数量为偶数
            seg = text[start:end]
            if seg.count("$$") % 2 != 0:
                # 扩展到下一个 $$ 闭合
                nxt = text.find("$$", end)
                if nxt != -1:
                    end = nxt + 2
                else:
                    end = n
        chunks.append(text[start:end])
        if end >= n:
            break
        start = end
    return chunks


def extract_math(markdown: str, report=print) -> dict:
    """分块调用 LLM 抽取数学元素，跨块合并（按 label 去重，保留最详尽描述）。

    返回 {"elements": [...], "relations": [...], "concept_links": [...]}。
    """
    if not markdown or not markdown.strip():
        return {"elements": [], "relations": [], "concept_links": []}

    chunks = _chunk_markdown(markdown, Config.MATH_CHUNK_SIZE)
    total = len(chunks)
    all_el, all_rel, all_cl = [], [], []
    for i, c in enumerate(chunks, 1):
        report(f"  [公式抽取 {i}/{total}] 调用 LLM...")
        try:
            prompt = MATH_EXTRACT_PROMPT.replace("{text}", c)
            content = llm_client.generate_response(prompt, temperature=0.1, json_mode=True)
            data = parse_json(content)
            all_el += data.get("elements", []) or []
            all_rel += data.get("relations", []) or []
            all_cl += data.get("concept_links", []) or []
        except Exception as e:
            report(f"    公式抽取失败（块 {i}）: {e}")

    return _merge_math(all_el, all_rel, all_cl)


def _merge_math(elements, relations, concept_links) -> dict:
    """跨块合并：元素按 label 去重（保留更详尽的 description/latex）；关系按三元组去重。"""
    el_map = {}
    for e in elements:
        label = str(e.get("label", "")).strip()
        if not label:
            continue
        kind = str(e.get("kind", "formula")).strip().lower()
        if kind not in VALID_KINDS:
            kind = "formula"
        latex = str(e.get("latex", "")).strip()
        desc = str(e.get("description", "")).strip()
        if label not in el_map:
            el_map[label] = {
                "label": label, "kind": kind, "latex": latex,
                "description": desc, "page": e.get("page"),
                "prerequisites": list(e.get("prerequisites", []) or []),
                "conclusion": str(e.get("conclusion", "")).strip(),
                "purpose": str(e.get("purpose", "")).strip(),
            }
        else:
            cur = el_map[label]
            # 取更详尽的描述/结论/目的；合并 prerequisites
            if len(desc) > len(cur["description"]):
                cur["description"] = desc
            if len(latex) > len(cur["latex"]):
                cur["latex"] = latex
            if len(cur["conclusion"]) < len(str(e.get("conclusion", ""))):
                cur["conclusion"] = str(e.get("conclusion", "")).strip()
            if len(cur["purpose"]) < len(str(e.get("purpose", ""))):
                cur["purpose"] = str(e.get("purpose", "")).strip()
            for p in (e.get("prerequisites", []) or []):
                p = str(p).strip()
                if p and p not in cur["prerequisites"]:
                    cur["prerequisites"].append(p)
            # 页码取非空者
            if cur["page"] is None and e.get("page") is not None:
                cur["page"] = e.get("page")

    merged_elements = list(el_map.values())

    # 关系按 (source, type, target) 去重
    rel_map = {}
    for r in relations:
        src = str(r.get("source", "")).strip()
        tgt = str(r.get("target", "")).strip()
        rtype = str(r.get("type", "")).strip().lower()
        if not src or not tgt or rtype not in VALID_RELATIONS:
            continue
        key = (src, rtype, tgt)
        if key not in rel_map:
            rel_map[key] = {"source": src, "target": tgt, "type": rtype,
                            "description": str(r.get("description", "")).strip()}
    merged_relations = list(rel_map.values())

    # 概念链接按 (element, concept) 去重
    cl_map = {}
    for cl in concept_links:
        el = str(cl.get("element", "")).strip()
        concept = str(cl.get("concept", "")).strip()
        if not el or not concept:
            continue
        key = (el, concept.lower())
        if key not in cl_map:
            cl_map[key] = {"element": el, "concept": concept,
                           "relation": str(cl.get("relation", "references")).strip() or "references"}
    merged_cl = list(cl_map.values())

    return {"elements": merged_elements, "relations": merged_relations, "concept_links": merged_cl}


# ---- 双重验证（要求 1 & 5：完整性 + 准确性）----

def _latex_sane(latex: str) -> bool:
    """LaTeX 合法性初查：非空、$ 配对、大括号配对。"""
    if not latex:
        return True  # 文字陈述类定理无 LaTeX，视为合法
    if latex.count("$$") % 2 != 0:
        return False
    # 去掉 $$ 后检查单 $ 配对
    body = latex.replace("$$", "")
    if body.count("$") % 2 != 0:
        return False
    # 大括号配对
    depth = 0
    for ch in latex:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def verify_math(data: dict) -> dict:
    """双重验证：
    1. LaTeX 合法性（$ 配对、大括号配对）—— 不合法则 verification_status='ambiguous'。
    2. 引用闭包—— prerequisites 与 relations 两端的 label 必须存在于 elements；
       悬空引用记入 warnings 并剔除。
    3. 数量上限：超过 MATH_MAX_ELEMENTS 截断并告警。

    返回带 verification_status / warnings 的数据（原数据增强，不破坏结构）。
    """
    warnings = []
    elements = data.get("elements", []) or []

    # 3. 数量上限
    if len(elements) > Config.MATH_MAX_ELEMENTS:
        warnings.append(f"抽取到 {len(elements)} 个元素，超过上限 {Config.MATH_MAX_ELEMENTS}，已截断")
        elements = elements[:Config.MATH_MAX_ELEMENTS]

    valid_labels = {e["label"] for e in elements}

    # 1. LaTeX 合法性 + 页码归一
    for e in elements:
        e["verification_status"] = "verified" if _latex_sane(e.get("latex", "")) else "ambiguous"
        if e.get("verification_status") == "ambiguous":
            warnings.append(f"LaTeX 可能不合法: {e['label']}")
        # 页码归一为整数或 None
        pg = e.get("page")
        if pg is not None:
            try:
                e["page"] = int(pg)
            except (TypeError, ValueError):
                e["page"] = None
        if e.get("page") is None and e.get("verification_status") == "verified":
            # 页码缺失不影响合法性，但记录
            pass

    # 2. 引用闭包：prerequisites
    for e in elements:
        kept = []
        for p in (e.get("prerequisites") or []):
            if p in valid_labels:
                kept.append(p)
            else:
                warnings.append(f"悬空前提引用: {e['label']} -> {p}（已剔除）")
        e["prerequisites"] = kept

    # 2. 引用闭包：relations（剔除悬空端点；无效类型已在 merge 阶段过滤）
    kept_rel = []
    for r in (data.get("relations") or []):
        if r["source"] in valid_labels and r["target"] in valid_labels:
            kept_rel.append(r)
        else:
            warnings.append(f"悬空关系: {r.get('source')} -[{r.get('type')}]-> {r.get('target')}（已剔除）")
    data["relations"] = kept_rel

    # concept_links 的 element 闭包（concept 不做闭包检查，由后续语义匹配兜底）
    kept_cl = []
    for cl in (data.get("concept_links") or []):
        if cl.get("element") in valid_labels:
            kept_cl.append(cl)
        else:
            warnings.append(f"悬空概念链接: {cl.get('element')}（已剔除）")
    data["concept_links"] = kept_cl

    data["elements"] = elements
    data["warnings"] = warnings
    return data


def enrich_pages(elements: list, blocks: list) -> int:
    """用 MinerU 结构化块的 page_idx 补全元素页码（要求 5：精确页码归因）。

    对 page 为 None 的元素，在其 latex/label 出现的块中查找首个带页码者并继承。
    返回补全的元素数。
    """
    if not blocks:
        return 0
    # 仅保留带页码的块，按出现顺序
    paged = [b for b in blocks if b.get("page") is not None]
    if not paged:
        return 0
    n = 0
    for e in elements:
        if e.get("page") is not None:
            continue
        latex = (e.get("latex") or "").strip()
        label = (e.get("label") or "").strip()
        # 取 latex 中一段有区分度的子串（去 $$ 和首尾空白）
        needle = latex.replace("$$", "").strip()
        if len(needle) > 60:
            needle = needle[:60]
        hit_page = None
        for b in paged:
            if b.get("type") == "equation":
                hay = (b.get("latex") or "")
            else:
                hay = (b.get("text") or "")
            if needle and needle in hay:
                hit_page = b["page"]
                break
            if label and label in hay:
                hit_page = b["page"]
                break
        if hit_page is not None:
            e["page"] = hit_page
            n += 1
    return n
