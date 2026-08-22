# -*- coding: utf-8 -*-
"""数据注入：用 LLM 从文本抽取实体与关系，写入 Neo4j 类脑认知图谱

用法：
  python inject.py --file 文本文件路径     # 从文件读取文本
  python inject.py --sample               # 使用内置示例文本（可加 --dry-run 仅预览）
  Get-Content a.txt -Raw | python inject.py   # 从标准输入（可粘贴文本后按 Ctrl+Z 回车）
  python inject.py --dry-run --file a.txt     # 只抽取不写入
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 项目根（scripts 的上一级）
import argparse
import json
import re
import sys

from brain_kg import controversy, llm_client
from brain_kg.brain_graph import Neo4jBrainCognitiveGraph
from brain_kg.embedder import embed_text
from brain_kg.neo4j_driver import Neo4jDriver
from config import Config

EMBEDDING_DIM = 128

SAMPLE_TEXT = (
    "大脑由前额叶、海马体和小脑组成。前额叶负责执行控制和决策，并与工作记忆密切相关。"
    "海马体负责将短期记忆转化为长期记忆，其损伤会导致遗忘。多巴胺系统参与奖赏和动机，"
    "与创造力有关。睡眠期间，海马体会将白天的工作记忆重放到新皮层，完成记忆巩固。"
)

EXTRACT_PROMPT = """你是一个知识图谱抽取引擎。请从下面的文本中提取实体和实体间的关系。

要求：
1. 实体：具有独立意义的词或短语（概念、人物、地点、事件、专业术语等），只提取文本中明确出现的。
2. 关系：形如 (源实体 -谓词-> 目标实体) 的三元组，谓词用简洁的中文动词或短语。
3. weight：该关系在文本中体现的关联强度，取值 0~1（越紧密越大）。
4. 只输出一个严格的 JSON 对象，不要输出任何其他文字、解释或 markdown 代码块标记。

JSON 格式：
{
  "entities": [{"name": "实体名", "type": "实体类型", "description": "一句话描述"}],
  "relations": [{"source": "源实体名", "target": "目标实体名", "predicate": "关系谓词", "weight": 0.8}]
}

文本内容：
{text}
"""

# ---- 两阶段抽取（先实体后关系，提高关系精度）----
STAGE1_PROMPT = """你是命名实体识别引擎。请从下面的文本中提取所有具有独立意义的实体。

要求：
1. 实体：概念、方法、技术、模型、人物、机构、地点、事件、专业术语等，只提取文本中明确出现的词或短语。
2. 不要提取纯修饰性短语；实体必须是完整的名词短语，宁缺毋滥。
3. 只输出一个严格的 JSON 对象，不要输出任何其他文字、解释或 markdown 代码块标记。

JSON 格式：
{"entities": [{"name": "实体名", "type": "实体类型", "description": "一句话描述"}]}

文本内容：
{text}
"""

STAGE2_PROMPT = """你是关系抽取引擎。给定文本和实体列表，抽取实体之间明确存在的关系。

要求：
1. source 和 target 必须来自给定的实体列表（按原文精确使用实体名），禁止新造实体。
2. 关系必须由文本明确支持，不要臆测。
3. 谓词用简洁的中文动词或短语。表达结论性判断时请保留方向与极性
   （如"提升"/"降低"、"优于"/"劣于"、"证实"/"反驳"、"无法解决"），
   不要统一弱化成"相关"，否则跨论文的观点冲突会丢失。
4. weight：该关系在文本中体现的关联强度，取值 0~1（越紧密越大）。
5. evidence：支持该关系的原文片段（原文摘录，不超过 60 字；找不到就留空字符串）。
6. 只输出一个严格的 JSON 对象，不要输出任何其他文字、解释或 markdown 代码块标记。

JSON 格式：
{"relations": [{"source": "源实体名", "target": "目标实体名", "predicate": "关系谓词", "weight": 0.8, "evidence": "原文依据"}]}

文本内容：
{text}

实体列表：
{entities}
"""


def hash_embedding(text: str, dim: int = EMBEDDING_DIM) -> list:
    """确定性哈希嵌入：同一实体名始终得到相同向量（无需外部嵌入模型）"""
    vec = [0.0] * dim
    seed = 20260804
    for ch in text:
        code = ord(ch)
        for k in range(dim):
            seed = (seed * 31 + code + k * 131) % 2147483647
            vec[k] += (seed % 1000) / 1000.0 - 0.5
    norm = sum(v * v for v in vec) ** 0.5
    if norm > 0:
        vec = [v / norm for v in vec]
    return vec


def extract_relations(text: str) -> dict:
    """两阶段抽取：先抽实体（NER），再在实体闭集内抽关系（RE）。

    相比一次性输出实体+关系，两阶段可避免关系两端实体名不一致、
    提升关系精度。任一阶段失败则整体回退单阶段抽取。"""
    # 阶段1：命名实体识别
    try:
        entities = extract_entities(text)
    except Exception:
        return _extract_single_pass(text)
    if not entities:
        raise ValueError("LLM 未抽取到任何实体，请检查文本或提示词")

    # 阶段2：基于实体列表抽取关系（source/target 限定在实体闭集内）
    try:
        relations = extract_relations_from(text, entities)
    except Exception:
        relations = []
    return {"entities": entities, "relations": relations}


def extract_entities(text: str) -> list:
    """阶段1：实体抽取（LLM 命名实体识别）"""
    prompt = STAGE1_PROMPT.replace("{text}", text)
    content = llm_client.generate_response(prompt, temperature=0.1, json_mode=True)
    data = parse_json(content)
    return [e for e in (data.get("entities", []) or []) if str(e.get("name", "")).strip()]


def extract_relations_from(text: str, entities: list) -> list:
    """阶段2：基于给定实体列表抽取关系（source/target 必须来自实体闭集）"""
    ent_names = "、".join(str(e.get("name", "")).strip() for e in entities if str(e.get("name", "")).strip())
    prompt = STAGE2_PROMPT.replace("{text}", text).replace("{entities}", ent_names)
    content = llm_client.generate_response(prompt, temperature=0.1, json_mode=True)
    data = parse_json(content)
    # 过滤掉关系两端不在实体列表中的非法三元组
    name_set = {str(e.get("name", "")).strip() for e in entities}
    valid = []
    for rel in (data.get("relations", []) or []):
        src = str(rel.get("source", "")).strip()
        tgt = str(rel.get("target", "")).strip()
        if src and tgt and src in name_set and tgt in name_set:
            valid.append(rel)
    return valid


def _extract_single_pass(text: str) -> dict:
    """回退：一次性抽取实体+关系（旧逻辑）"""
    prompt = EXTRACT_PROMPT.replace("{text}", text)
    content = llm_client.generate_response(prompt, temperature=0.1)
    return parse_json(content)


def parse_json(content: str) -> dict:
    """鲁棒解析 LLM 输出中的 JSON（容忍代码块/前后缀文字/尾随逗号）"""
    content = content.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", content)
    if fence:
        content = fence.group(1).strip()
    start, end = content.find("{"), content.rfind("}")
    if start == -1 or end == -1:
        raise ValueError(f"LLM 输出中未找到 JSON：{content[:300]}")
    obj = content[start:end + 1]
    try:
        return json.loads(obj)
    except json.JSONDecodeError:
        # 轻量修复：去除尾随逗号（LLM 常见输出错误）后重试
        obj = re.sub(r",\s*([}\]])", r"\1", obj)
        return json.loads(obj)


def write_to_graph(driver: Neo4jDriver, entities: list, relations: list,
                   source: str = "LLM抽取") -> dict:
    """将抽取的实体与关系写入 Neo4j（实体/关系均 MERGE 幂等）。

    写入前先做实体语义归一化：同义实体（bge-m3 余弦 >= HIGH_TH）合并到已有节点，
    相近实体（>= LOW_TH）保留并建立 ALIAS 关系，解决图谱碎片化。"""
    # 收集所有节点名（实体列表 + 关系两端）
    names = {str(e["name"]).strip() for e in entities if str(e.get("name", "")).strip()}
    for rel in relations:
        if str(rel.get("source", "")).strip():
            names.add(str(rel["source"]).strip())
        if str(rel.get("target", "")).strip():
            names.add(str(rel["target"]).strip())
    names.discard("")

    # 1. 实体语义归一化：原始名 -> 最终写入 id（合并/别名/保持）
    from brain_kg.entity_align import normalize_entities, apply_alias_edges
    id_map, alias_pairs, merged_names = normalize_entities(driver, names)

    # 2. 注入节点（已有节点保留原 embedding；新实体用 bge-m3 语义向量）
    final_ids = {id_map[n] for n in names}
    for nid in sorted(final_ids):
        driver.write(
            "MERGE (n:Entity {id: $id}) SET n.embedding = coalesce(n.embedding, $emb)",
            id=nid, emb=embed_text(nid))

    # 3. 写 ALIAS 关系与合并别名属性
    if alias_pairs or merged_names:
        apply_alias_edges(driver, alias_pairs, merged_names)

    # 4. 补充实体类型/描述（名字映射到最终 id）
    for e in entities:
        name = str(e.get("name", "")).strip()
        if not name:
            continue
        final_id = id_map.get(name, name)
        driver.write(
            """MATCH (n:Entity {id: $id})
               SET n.type = coalesce(n.type, $type),
                   n.description = coalesce(n.description, $desc)""",
            id=final_id, type=e.get("type", "未知"), desc=e.get("description", ""))

    # 5. 注入关系（提取权重绝对值覆盖，谓词/来源/时间戳一并记录；两端映射到最终 id）
    # 每对实体保留单条边，但通过 assertions 列表累积各论文的断言
    # （"论文source::谓词::权重::原文依据"，旧库中的 "论文source::谓词" 仍可解析），
    # 供争议挖掘读取同一实体对在不同论文中的矛盾断言（跨论文谓词差异不再被覆盖丢失）。
    # 附带权重与原文依据，使争议挖掘能给出证据链、LLM 复核也有原文可依。
    # Neo4j 关系属性仅支持原始类型，故用字符串列表而非 Map 存储。
    for rel in relations:
        src = id_map.get(str(rel.get("source", "")).strip(), str(rel.get("source", "")).strip())
        tgt = id_map.get(str(rel.get("target", "")).strip(), str(rel.get("target", "")).strip())
        if not src or not tgt:
            continue
        weight = max(0.02, min(1.0, float(rel.get("weight", 0.5))))
        assertion = controversy.format_assertion(
            source, rel.get("predicate", "关联"), weight,
            rel.get("evidence") or rel.get("description") or "")
        driver.write(
            """MATCH (a:Entity {id: $src})
               MATCH (b:Entity {id: $tgt})
               MERGE (a)-[r:RELATES_TO]->(b)
               SET r.weight = $w,
                   r.predicate = $pred,
                   r.source = $source,
                   r.daily_freq = coalesce(r.daily_freq, 0),
                   r.last_activated = timestamp(),
                   r.assertions = [x IN coalesce(r.assertions, []) WHERE NOT x STARTS WITH ($source + '::')]
                                  + [$assertion]""",
            src=src, tgt=tgt, w=weight, pred=rel.get("predicate", "关联"),
            source=source, assertion=assertion)

    # 6. 论文→实体 关联（如存在对应 Paper 节点）
    if names:
        driver.write(
            """MATCH (p:Paper {source: $source})
               UNWIND $names AS name
               MATCH (e:Entity {id: name})
               MERGE (p)-[:CONTAINS]->(e)""",
            source=source, names=sorted(id_map.get(n, n) for n in names))

    return {"nodes": len(final_ids), "relations": len(relations)}


def store_paper_metadata(driver: Neo4jDriver, meta: dict, extracted_status: str = None) -> None:
    """写入论文元数据节点（MERGE 幂等；已有属性不覆盖）。

    extracted_status：
      - None：不修改抽取状态（兼容旧调用）
      - 'pending'：已入库文献管理库，等待抽取（抓取阶段写入）
      - 'done'：抽取完成写入图谱成功（抽取阶段完成）
      - 'failed'：抽取失败
    """
    set_clause = [
        "p.id = coalesce(p.id, $id)",
        "p.title = coalesce(p.title, $title)",
        "p.authors = coalesce(p.authors, $authors)",
        "p.abstract = coalesce(p.abstract, $abstract)",
        "p.published = coalesce(p.published, $published)",
        "p.categories = coalesce(p.categories, $categories)",
    ]
    params = {
        "source": meta.get("source", ""),
        "id": meta.get("arxiv_id", "") or meta.get("source", ""),
        "title": meta.get("title", ""),
        "authors": meta.get("authors", []) or [],
        "abstract": meta.get("abstract", ""),
        "published": meta.get("published", ""),
        "categories": meta.get("categories", []) or [],
    }
    if extracted_status is not None:
        set_clause.append("p.extracted_status = $extracted_status")
        params["extracted_status"] = extracted_status
        if extracted_status == "pending":
            # 入库时设置入库时间（首次 pending 时，不覆盖已有入库时间）
            set_clause.append("p.ingested_at = coalesce(p.ingested_at, timestamp())")
        if extracted_status == "done":
            set_clause.append("p.extracted_at = timestamp()")
    driver.write(
        f"""MERGE (p:Paper {{source: $source}})
           SET {", ".join(set_clause)}""",
        **params,
    )


def inject(text: str, driver: Neo4jDriver, dry_run: bool = False) -> dict:
    """抽取并注入：实体 MERGE 节点，关系 MERGE 边"""
    print("⏳ 正在调用 LLM 抽取实体与关系...")
    data = extract_relations(text)
    entities = data.get("entities", []) or []
    relations = data.get("relations", []) or []

    if not entities and not relations:
        raise ValueError("LLM 未抽取到任何实体/关系，请检查文本或提示词")

    print(f"📋 抽取结果：实体 {len(entities)} 个，关系 {len(relations)} 条")

    if dry_run:
        return {"entities": entities, "relations": relations}

    return write_to_graph(driver, entities, relations)


def main():
    parser = argparse.ArgumentParser(description="LLM 文本抽取并注入类脑认知图谱")
    parser.add_argument("--file", help="待注入的文本文件路径（UTF-8）")
    parser.add_argument("--sample", action="store_true", help="使用内置示例文本")
    parser.add_argument("--dry-run", action="store_true", help="仅抽取预览，不写入数据库")
    args = parser.parse_args()

    if args.sample:
        text = SAMPLE_TEXT
    elif args.file:
        with open(args.file, encoding="utf-8") as f:
            text = f.read()
    else:
        text = sys.stdin.read()

    text = text.strip()
    if not text:
        parser.error("未提供文本：使用 --file 指定文件、--sample 使用示例，或通过标准输入传入")

    if args.dry_run:
        data = extract_relations(text)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return

    driver = Neo4jDriver(uri=Config.NEO4J_URI, user=Config.NEO4J_USER, password=Config.NEO4J_PASSWORD)
    graph = Neo4jBrainCognitiveGraph(driver)
    graph._update_global_stats_from_db()
    try:
        result = inject(text, driver)
        print(f"✅ 注入完成：{result}")
        print("📊 注入后统计：", graph.stats())
    finally:
        driver.close()


if __name__ == "__main__":
    main()
