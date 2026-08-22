# -*- coding: utf-8 -*-
"""数学元素图谱写入：把抽取+验证后的公式/定理写入 Neo4j，构建公式知识流图谱。

节点：Formula（id = "{paper_source}::{label}"，唯一且重启安全）
关系：
  Paper -[:CONTAINS]-> Formula            论文包含公式
  Formula -[:DERIVES_FROM]-> Formula      推导自
  Formula -[:PREREQUISITE_OF]-> Formula   前提
  Formula -[:APPLIES_TO]-> Formula        应用于
  Formula -[:PROVES]-> Formula            证明
  Formula -[:EQUIVALENT_TO]-> Formula     等价
  Formula -[:REFERENCES]-> Entity         公式引用概念（语义匹配 + 显式提示）

写入幂等（MERGE），重复注入同一论文不会产生重复节点/边。
概念连接独立为 link_math_to_entities()，需在实体抽取完成后调用。
"""
import numpy as np

from brain_kg.embedder import embed_text, EMBED_DIM
from brain_kg.gpu_linalg import cosine_sim, topk
from config import Config

# 关系类型白名单（与 math_extract.VALID_RELATIONS 对齐），用于动态拼接 Cypher
_REL_TYPES = {"DERIVES_FROM", "PREREQUISITE_OF", "APPLIES_TO", "PROVES", "EQUIVALENT_TO"}


def _formula_id(paper_source: str, label: str) -> str:
    """稳定唯一 ID：{paper_source}::{label}。截断超长名（与 mysql_store.safe_id 一致口径）。"""
    fid = f"{paper_source}::{label}"
    return fid if len(fid) <= 760 else fid[:752] + "#" + str(hash(fid))[-7:]


def write_math_to_graph(driver, paper_source: str, math_data: dict, report=print) -> dict:
    """写入公式节点、Paper→Formula 关联、公式间有向关系边。

    math_data: {"elements": [...], "relations": [...], "concept_links": [...], "warnings": [...]}
    概念连接（REFERENCES→Entity）由 link_math_to_entities 单独处理。
    返回 {formulas, theorems, relations} 计数。
    """
    elements = math_data.get("elements", []) or []
    relations = math_data.get("relations", []) or []

    n_formula = n_theorem = 0
    # 1. 公式节点 + Paper 关联
    for e in elements:
        label = str(e.get("label", "")).strip()
        if not label:
            continue
        fid = _formula_id(paper_source, label)
        kind = e.get("kind", "formula")
        # 嵌入：优先用描述（语义更丰富），描述空则用 latex
        emb_src = e.get("description") or e.get("latex") or label
        try:
            emb = embed_text(emb_src)
        except Exception:
            emb = None
        driver.write(
            """MERGE (f:Formula {id: $fid})
               SET f.label = $label,
                   f.kind = $kind,
                   f.latex = $latex,
                   f.description = $desc,
                   f.page = $page,
                   f.purpose = $purpose,
                   f.conclusion = $conclusion,
                   f.verification_status = $vstat,
                   f.source = $source
               SET f.embedding = CASE WHEN f.embedding IS NULL THEN $emb ELSE f.embedding END""",
            fid=fid, label=label, kind=kind, latex=e.get("latex", ""),
            desc=e.get("description", ""), page=e.get("page"),
            purpose=e.get("purpose", ""), conclusion=e.get("conclusion", ""),
            vstat=e.get("verification_status", "verified"),
            source=paper_source, emb=emb)
        # Paper -[:CONTAINS]-> Formula
        driver.write(
            """MATCH (p:Paper {source: $src}), (f:Formula {id: $fid})
               MERGE (p)-[:CONTAINS]->(f)""",
            src=paper_source, fid=fid)
        if kind in ("theorem", "lemma", "corollary", "proposition"):
            n_theorem += 1
        else:
            n_formula += 1

    # 2. 公式间有向关系边（关系类型来自白名单，安全拼接 Cypher）
    n_rel = 0
    for r in relations:
        rtype = r.get("type", "")
        rel_type = {"derives_from": "DERIVES_FROM", "prerequisite_of": "PREREQUISITE_OF",
                    "applies_to": "APPLIES_TO", "proves": "PROVES",
                    "equivalent_to": "EQUIVALENT_TO"}.get(rtype)
        if rel_type not in _REL_TYPES:
            continue
        src_fid = _formula_id(paper_source, str(r.get("source", "")).strip())
        tgt_fid = _formula_id(paper_source, str(r.get("target", "")).strip())
        if not src_fid or not tgt_fid:
            continue
        # 关系类型白名单内，直接拼接（无法用参数化 Cypher 表达动态关系类型）
        driver.write(
            f"""MATCH (a:Formula {{id: $src}}), (b:Formula {{id: $tgt}})
                MERGE (a)-[rel:{rel_type}]->(b)
                SET rel.description = $desc, rel.source = $source""",
            src=src_fid, tgt=tgt_fid, desc=r.get("description", ""), source=paper_source)
        n_rel += 1

    report(f"  公式图谱写入: 公式 {n_formula} 个 / 定理类 {n_theorem} 个 / 关系边 {n_rel} 条")
    if math_data.get("warnings"):
        report(f"  ⚠️ 验证告警 ({len(math_data['warnings'])}): " + "; ".join(math_data["warnings"][:3]))
    return {"formulas": n_formula, "theorems": n_theorem, "relations": n_rel}


def link_math_to_entities(driver, paper_source: str, math_data: dict, report=print) -> int:
    """公式↔概念 语义连接：bge-m3 余弦匹配 + LLM 显式提示 name-match，建 REFERENCES 边。

    在实体抽取完成、Entity 节点已写入后调用。返回建立的连接数。
    """
    from brain_kg.entity_align import build_entity_index, align_name

    elements = math_data.get("elements", []) or []
    concept_links = math_data.get("concept_links", []) or []
    if not elements:
        return 0

    ids, mat = build_entity_index(driver)
    if not ids:
        report("  公式↔实体连接: 库内无实体，跳过")
        return 0
    existing_set = set(ids)
    # 概念名 -> 实体 id 的 lower 索引（显式提示 name-match）
    lower_map = {i.lower(): i for i in ids}

    # 按 element label 聚合显式概念提示
    explicit = {}
    for cl in concept_links:
        el = str(cl.get("element", "")).strip()
        concept = str(cl.get("concept", "")).strip()
        if el and concept:
            explicit.setdefault(el, []).append(concept)

    n_links = 0
    threshold = Config.MATH_LINK_THRESHOLD
    for e in elements:
        label = str(e.get("label", "")).strip()
        if not label:
            continue
        fid = _formula_id(paper_source, label)
        linked_entities = set()

        # (a) 显式提示：概念名 name-match 到实体
        for concept in explicit.get(label, []):
            cl = concept.lower()
            # 精确（忽略大小写）
            if cl in lower_map:
                linked_entities.add(lower_map[cl])
                continue
            # 包含匹配（概念名是实体 id 的子串，或反之）
            hit = None
            for lid, eid in lower_map.items():
                if cl in lid or lid in cl:
                    hit = eid
                    break
            if hit:
                linked_entities.add(hit)
                continue
            # align_name 语义对齐（处理中英对照/同义改写）：existing/merged 时 final_id 即目标实体
            final_id, action = align_name(concept, existing_set, ids, mat)
            if action in ("existing", "merged") and final_id in existing_set:
                linked_entities.add(final_id)

        # (b) 语义匹配：公式描述 embedding vs 全库实体 embedding，取 Top-K 超阈值
        emb_src = e.get("description") or e.get("latex") or label
        try:
            femb = np.array(embed_text(emb_src), dtype=np.float64)
        except Exception:
            femb = None
        if femb is not None and len(femb) == EMBED_DIM and mat is not None and len(mat):
            sims = cosine_sim(mat, femb)  # 均已归一化，点积即余弦（GPU 优先）
            # 取 Top-5 实体，超阈值
            top_idx, top_vals = topk(sims, 5)
            for i, v in zip(top_idx, top_vals):
                if v >= threshold:
                    linked_entities.add(ids[i])

        # 写 REFERENCES 边
        for eid in linked_entities:
            driver.write(
                """MATCH (f:Formula {id: $fid}), (e:Entity {id: $eid})
                   MERGE (f)-[:REFERENCES]->(e)""",
                fid=fid, eid=eid)
            n_links += 1

    report(f"  公式↔实体连接: 建立 {n_links} 条 REFERENCES 边")
    return n_links


def delete_paper_math(driver, paper_source: str) -> int:
    """删除某论文的全部 Formula 节点及其关系边（用于重建公式流前清理）。
    返回删除的公式节点数。"""
    r = driver.write(
        """MATCH (f:Formula {source: $src})
           DETACH DELETE f RETURN count(f) AS n""",
        src=paper_source)
    return r[0]["n"] if r else 0
