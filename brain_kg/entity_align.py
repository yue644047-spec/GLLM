# -*- coding: utf-8 -*-
"""实体语义归一化：用 bge-m3 向量把同义实体合并/建立 ALIAS 关系。

解决知识图谱碎片化问题：同一概念的不同写法（如 "attention mechanism" 与
"注意力机制"、"Transformer" 与 "Transformer 架构"）在向量空间语义相近，
入库时自动对齐，避免重复节点与关系割裂。

策略：
- 相似度 >= HIGH_TH：视为同一实体 → 合并（不建新节点，名字记入已有节点 aliases）
- LOW_TH <= 相似度 < HIGH_TH：视为同义实体 → 保留新节点并建立 ALIAS 关系
- 低于 LOW_TH：全新实体，正常建节点
"""
import os
import re
import time

import numpy as np

from brain_kg.embedder import embed_text, EMBED_DIM
from brain_kg.gpu_linalg import cosine_sim, argmax, threshold_pairs

HIGH_TH = 0.85  # 合并阈值（几乎一致的同义改写，如 "attention"/"Attention"）
LOW_TH = 0.72   # ALIAS 阈值（同义改写/中英对照，如 "Transformer"~"Transformer 架构"）

_INDEX_CACHE = {"ts": 0.0, "ids": None, "mat": None}
INDEX_TTL = 60.0  # 秒


def build_entity_index(driver):
    """加载全库实体 id + embedding 到内存矩阵（60s 缓存，图谱增量变化可容忍）"""
    now = time.time()
    if _INDEX_CACHE["ids"] is not None and now - _INDEX_CACHE["ts"] < INDEX_TTL:
        return _INDEX_CACHE["ids"], _INDEX_CACHE["mat"]
    rows = driver.read(
        "MATCH (e:Entity) WHERE e.embedding IS NOT NULL RETURN e.id AS id, e.embedding AS emb")
    ids = [r["id"] for r in rows]
    if not ids:
        _INDEX_CACHE.update(ts=now, ids=[], mat=None)
        return [], None
    mat = np.array([r["emb"] for r in rows], dtype=np.float64)
    _INDEX_CACHE.update(ts=now, ids=ids, mat=mat)
    return ids, mat


def align_name(name: str, existing_set: set, ids: list, mat) -> tuple:
    """把待注入实体名对齐到库内实体。

    返回 (final_id, action)：
    - final_id：实际写入节点的 id（合并时为已有实体 id，否则为 name 本身）
    - action：'existing' | 'new' | 'merged' | 'alias' | 'hash_fallback'
    """
    if name in existing_set:
        return name, "existing"
    if mat is None or len(ids) == 0:
        return name, "new"
    emb = np.array(embed_text(name), dtype=np.float64)
    if len(emb) != EMBED_DIM:
        return name, "hash_fallback"  # bge-m3 不可用，不做语义对齐
    sims = cosine_sim(mat, emb)  # 均已归一化，点积即余弦（GPU 优先）
    i, s = argmax(sims)
    if s >= HIGH_TH:
        return ids[i], "merged"
    if s >= LOW_TH:
        return name, "alias"
    return name, "new"


def normalize_entities(driver, names: set) -> dict:
    """批量归一化实体名集合。

    返回 (id_map, alias_pairs, merged_names)：
    - id_map: {原始名 -> 最终写入 id}
    - alias_pairs: [(final_id, 原始名)] 需要写 ALIAS 边的
    - merged_names: {final_id: [原始名...]} 需要追加到 aliases 属性的
    """
    names = {str(n).strip() for n in names}
    names.discard("")
    if not names:
        return {}, [], {}

    existing_rows = driver.read(
        "MATCH (e:Entity) WHERE e.id IN $ids RETURN e.id AS id", ids=sorted(names))
    existing_set = {r["id"] for r in existing_rows}

    ids_idx, mat = build_entity_index(driver)

    id_map = {}
    alias_pairs = []
    merged_names = {}
    for name in sorted(names):
        final_id, action = align_name(name, existing_set, ids_idx, mat)
        id_map[name] = final_id
        if action == "merged":
            merged_names.setdefault(final_id, []).append(name)
        elif action == "alias":
            alias_pairs.append((name, final_id))  # 新节点 -> 同义已有节点
    return id_map, alias_pairs, merged_names


def apply_alias_edges(driver, alias_pairs: list, merged_names: dict):
    """写 ALIAS 关系与 aliases 属性"""
    for new_name, existing_id in alias_pairs:
        driver.write(
            """MATCH (a:Entity {id: $new}), (b:Entity {id: $old})
               MERGE (a)-[r:ALIAS]->(b)""",
            new=new_name, old=existing_id)
    for final_id, names in merged_names.items():
        driver.write(
            """MATCH (n:Entity {id: $id})
               WITH n, [x IN coalesce(n.aliases, []) + $names WHERE NOT x IN coalesce(n.aliases, [])] AS merged
               SET n.aliases = merged""",
            id=final_id, names=list(names))


# ============ 噪声过滤：排除不该参与归一化的"伪实体" ============
# bge-m3 会把结构相似的字符串嵌入相近向量空间，但它们并非"同一概念"：
#   - "命题2.5"~"命题2.6"（不同命题）、"第5.1节"~"第5.2节"（不同章节）
#   - "Peng, F."~"Meng, X.-L."（不同作者）、"(3,-3)"~"(-3,3)"（不同坐标解）
#   - "dXt = mXt dt"~"dXt = mXt dt + dWt"（不同公式）
# 这些若参与归一化会产生错误合并（删节点，破坏性）。下面逐类拦截。
_NUM_OR_SYM = re.compile(r'^[\d\s\.\-\(\)（）,，+\-*/=<>≤≥±×÷∑∏√∫α-ωα-ω]+$')
_CITATION = re.compile(r'\b(19|20)\d{2}\b')  # 含 4 位年份 → 引用格式
# 结构性引用：命题/定理/注记/情形/引理/推论/定义/性质/例/模式 + 编号（数字或字母，如"模式 i"）
_STRUCT_REF = re.compile(
    r'^(命题|定理|注记|情形|引理|推论|定义|性质|例|例题|步骤|阶段|模式|情况|章节|节|章)\s*[\d.a-zA-Z]')
# 章节号：第X节/章/部分/步/篇
_SECTION = re.compile(r'第[\d.]+\s*[节章部分步篇]')
# 坐标/数值解：(num, num) 形式，如 "(3, -3)"、"(-2, 2)"
_COORD = re.compile(r'\(\s*-?\d+\.?\d*\s*[,，]\s*-?\d+\.?\d*\s*\)')
# 作者引用：Surname, Initial.（"Peng, F."）或 Initial. Name（"A. Ames"、"L. H. R."）或单字母缩写（"A."、"H."）
_AUTHOR = re.compile(r'^[A-Z][a-z]+,\s*[A-Z]\.|^[A-Z]\.\s*[A-Z]\.|^[A-Z]\.\s*[A-Z][a-z]+|^[A-Z]\.?\s*$')
# 含等号的公式/方程（概念名不会含 "="）
_EQUATION = re.compile(r'=')
_MIN_LEN = 2


def _should_skip(name: str) -> bool:
    """判断实体名是否为噪声（纯数字/符号/引用/公式/结构性引用/作者引用/过短），不参与归一化"""
    name = name.strip()
    if len(name) < _MIN_LEN:
        return True
    if _NUM_OR_SYM.match(name):
        return True
    if _CITATION.search(name):
        return True
    if _STRUCT_REF.match(name):
        return True
    if _SECTION.search(name):
        return True
    if _COORD.search(name):
        return True
    if _AUTHOR.search(name):
        return True
    if _EQUATION.search(name):
        return True
    return False


def _merge_node(driver, src: str, dst: str):
    """安全合并：把 src 节点的所有关系、CONTAINS、属性转移到 dst，然后删除 src。
    关系冲突时保留已存在的（MERGE），权重取较大值。"""
    # 1. 出边 RELATES_TO：src→t 转为 dst→t
    driver.write(
        """MATCH (a:Entity {id: $src})-[r:RELATES_TO]->(t:Entity)
           MATCH (b:Entity {id: $dst})
           MERGE (b)-[nr:RELATES_TO]->(t)
           SET nr.weight = CASE WHEN nr.weight IS NULL THEN r.weight
                                WHEN r.weight > nr.weight THEN r.weight ELSE nr.weight END,
               nr.predicate = coalesce(nr.predicate, r.predicate),
               nr.source = r.source
           DELETE r""",
        src=src, dst=dst)
    # 2. 入边 RELATES_TO：s→src 转为 s→dst
    driver.write(
        """MATCH (s:Entity)-[r:RELATES_TO]->(a:Entity {id: $src})
           MATCH (b:Entity {id: $dst})
           MERGE (s)-[nr:RELATES_TO]->(b)
           SET nr.weight = CASE WHEN nr.weight IS NULL THEN r.weight
                                WHEN r.weight > nr.weight THEN r.weight ELSE nr.weight END,
               nr.predicate = coalesce(nr.predicate, r.predicate),
               nr.source = r.source
           DELETE r""",
        src=src, dst=dst)
    # 3. CONTAINS：论文→src 转为 论文→dst
    driver.write(
        """MATCH (p:Paper)-[r:CONTAINS]->(a:Entity {id: $src})
           MATCH (b:Entity {id: $dst})
           MERGE (p)-[:CONTAINS]->(b)
           DELETE r""",
        src=src, dst=dst)
    # 4. 合并属性 + 删除源节点
    driver.write(
        """MATCH (a:Entity {id: $src}), (b:Entity {id: $dst})
           SET b.type = coalesce(b.type, a.type),
               b.description = CASE WHEN b.description IS NULL OR b.description = '' THEN a.description
                                    ELSE b.description END,
               b.aliases = [x IN (coalesce(b.aliases,[]) + [a.id] + coalesce(a.aliases,[]))
                            WHERE NOT x IN coalesce(b.aliases,[])]
           DETACH DELETE a""",
        src=src, dst=dst)


def normalize_all_entities(driver, dry_run: bool = False) -> dict:
    """全库实体归一化：扫描所有实体，两两计算语义相似度，
    合并 >=HIGH_TH 的节点（安全转移关系边），对 >=LOW_TH 的建立 ALIAS 边。
    过滤纯数字/引用/公式等噪声实体。

    返回统计：{total, skipped_noise, merged_pairs, alias_pairs, dry_run}"""
    rows = driver.read(
        "MATCH (e:Entity) WHERE e.embedding IS NOT NULL RETURN e.id AS id, e.embedding AS emb")
    total = len(rows)
    if total < 2:
        return {"total": total, "skipped_noise": 0, "merged_pairs": 0,
                "alias_pairs": 0, "dry_run": dry_run}

    # 过滤噪声
    valid = [(r["id"], r["emb"]) for r in rows if not _should_skip(r["id"])]
    skipped_noise = total - len(valid)
    if len(valid) < 2:
        return {"total": total, "skipped_noise": skipped_noise, "merged_pairs": 0,
                "alias_pairs": 0, "dry_run": dry_run}

    ids = [v[0] for v in valid]
    mat = np.array([v[1] for v in valid], dtype=np.float64)
    # 全库相似度矩阵 + 候选对提取（GPU 优先，替代 O(n²) Python 双层循环）
    merge_pairs, alias_pairs = threshold_pairs(mat, LOW_TH, HIGH_TH)

    if dry_run:
        return {"total": total, "skipped_noise": skipped_noise,
                "merged_pairs": len(merge_pairs), "alias_pairs": len(alias_pairs),
                "dry_run": True,
                "merge_preview": [{"sim": round(s, 3), "a": a, "b": b} for s, a, b in merge_pairs[:20]],
                "alias_preview": [{"sim": round(s, 3), "a": a, "b": b} for s, a, b in alias_pairs[:20]]}

    # 正式执行：合并节点（注意处理传递合并——A 合到 B 后，C 不再指向 A）
    merged_ids = set()
    merged_count = 0
    for s, a, b in merge_pairs:
        if a in merged_ids or b in merged_ids:
            continue  # 任一端已被合并，跳过（避免悬空）
        _merge_node(driver, a, b)
        merged_ids.add(a)
        merged_count += 1

    # 建立 ALIAS 边（跳过已合并的）
    alias_count = 0
    for s, a, b in alias_pairs:
        if a in merged_ids or b in merged_ids:
            continue
        driver.write(
            """MATCH (x:Entity {id: $a}), (y:Entity {id: $b})
               WHERE NOT (x)-[:ALIAS]->(y) AND NOT (y)-[:ALIAS]->(x)
               MERGE (x)-[:ALIAS]->(y)""",
            a=a, b=b)
        alias_count += 1

    # 清空索引缓存（实体集合已变化）
    _INDEX_CACHE.update(ts=0.0, ids=None, mat=None)
    return {"total": total, "skipped_noise": skipped_noise,
            "merged_pairs": merged_count, "alias_pairs": alias_count,
            "dry_run": False}
