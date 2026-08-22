# -*- coding: utf-8 -*-
"""知识大脑 API：论文搜索（模块1）/ 知识分析（模块2）/ 抓取存储（模块3）/ 智能问答（模块4）"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 项目根（scripts 的上一级）

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, Response

from brain_kg import controversy
from brain_kg.neo4j_driver import Neo4jDriver
from config import Config, web_dir

WEB_DIR = web_dir()
BRAIN_HTML = os.path.join(WEB_DIR, "brain.html")

router = APIRouter()


def get_driver() -> Neo4jDriver:
    # 进程级单例：连接与索引初始化只做一次。
    # 每次请求新建连接会重复执行 _init_db（DDL 检查）导致 ~2s 固定开销。
    global _driver_instance
    if _driver_instance is None:
        _driver_instance = Neo4jDriver(
            uri=Config.NEO4J_URI, user=Config.NEO4J_USER, password=Config.NEO4J_PASSWORD)
    return _driver_instance


_driver_instance = None


# 轻量 TTL 缓存：高频轮询（图谱 8s watcher、侧栏统计）会反复触发全库聚合查询，
# 加 TTL 缓存显著降低 Neo4j 压力，代价是计数更新延迟（注入进行中最多滞后 TTL 时长）
_cache_store = {}

def _cached(key: str, ttl: float, fn):
    import time as _t
    now = _t.time()
    hit = _cache_store.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache_store[key] = (now, val)
    return val


@router.get("/brain")
def brain_page():
    return FileResponse(BRAIN_HTML, headers={
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
    })


# ============ 模块1：论文搜索（库内检索） ============
@router.get("/api/search")
def search(q: str = "", limit: int = 20):
    """论文 + 实体混合检索：
    论文走全文索引（标题/摘要，cjk 分析器），实体走模糊匹配（含中文关键词）"""
    q = q.strip()
    if not q:
        return {"papers": [], "entities": [], "query": q}
    driver = get_driver()
    try:
        papers = driver.read(
            """CALL db.index.fulltext.queryNodes('paper_search', $q) YIELD node, score
               RETURN node.id AS arxiv_id, node.title AS title, node.authors AS authors,
                      node.abstract AS abstract, node.published AS published,
                      node.source AS source, score
               ORDER BY score DESC LIMIT $limit""",
            q=q, limit=limit)
        for p in papers:
            stats = driver.read(
                """CALL { MATCH (p:Paper {source: $src})-[:CONTAINS]->(e:Entity) RETURN count(e) AS ec }
                   CALL { MATCH ()-[r:RELATES_TO {source: $src}]->() RETURN count(r) AS rc }
                   RETURN ec AS entities, rc AS relations""",
                src=p["source"])
            p["entities"] = stats[0]["entities"] if stats else 0
            p["relations"] = stats[0]["relations"] if stats else 0

        entities = driver.read(
            """MATCH (e:Entity)
               WHERE toLower(e.id) CONTAINS toLower($q)
               OPTIONAL MATCH (e)<-[:CONTAINS]-(p:Paper)
               OPTIONAL MATCH (e)-[r]-()
               RETURN e.id AS name, e.type AS type, e.description AS description,
                      count(DISTINCT p.source) AS papers, count(DISTINCT r) AS degree
               ORDER BY degree DESC LIMIT $limit""",
            q=q, limit=limit)
        return {"papers": papers, "entities": entities, "query": q}
    finally:
        pass  # 单例连接不复用关闭；进程退出时统一释放


# ============ 模块2：论文知识分析（Neo4j 知识图谱） ============
@router.get("/api/knowledge/overview")
def knowledge_overview():
    """图谱全局概览统计（TTL 缓存 8s，适配前端轮询频率）"""
    driver = get_driver()
    try:
        row = _cached("overview", 8, lambda: driver.read(
            """CALL { MATCH (n:Entity) RETURN count(n) AS entities }
               CALL { MATCH ()-[r:RELATES_TO]->() RETURN count(r) AS relations }
               CALL { MATCH (p:Paper) RETURN count(p) AS papers }
               CALL { MATCH (f:Formula) RETURN count(f) AS formulas }
               CALL { MATCH ()-[r:DERIVES_FROM|PREREQUISITE_OF|APPLIES_TO|PROVES|EQUIVALENT_TO]->()
                       RETURN count(r) AS math_relations }
               RETURN entities, relations, papers, formulas, math_relations""")[0])
        top_entities = _cached("overview_top", 60, lambda: driver.read(
            """MATCH (e:Entity)-[r]-()
               RETURN e.id AS name, e.type AS type, count(r) AS degree
               ORDER BY degree DESC LIMIT 15"""))
        return {**row, "top_entities": top_entities}
    finally:
        pass  # 单例连接不复用关闭；进程退出时统一释放


@router.get("/api/knowledge/paper/{source}")
def paper_knowledge(source: str, limit: int = 0):
    """单篇论文的知识图谱（支持可视化）。
    默认只返回核心节点：按度中心性（该论文关系中出现次数）降序取前 10%
    （至少 5 个，至多 60 个），仅保留核心节点之间的边，保证图谱轻量快速。
    传 limit>0 时返回前 limit 个核心节点；传 limit>=1000 时返回全部（用于统计）。"""
    driver = get_driver()
    try:
        paper = driver.read(
            "MATCH (p:Paper {source: $source}) RETURN p{.*} AS paper", source=source)
        if not paper:
            raise HTTPException(status_code=404, detail="论文不存在")
        total = driver.read(
            """MATCH (p:Paper {source: $source})-[:CONTAINS]->(e:Entity)
               RETURN count(e) AS n""", source=source)[0]["n"]
        if limit and limit > 0:
            top_n = limit
        else:
            top_n = max(5, min(60, int(total * 0.1)))
        # 核心节点：按度中心性（实体在该论文关系中的参与度）降序取前 top_n
        nodes = driver.read(
            """MATCH (p:Paper {source: $source})-[:CONTAINS]->(e:Entity)
               OPTIONAL MATCH (e)-[r:RELATES_TO {source: $source}]-(x:Entity)
               WITH e, coalesce(e.type,'未知') AS type, e.description AS description, count(r) AS deg
               ORDER BY deg DESC, e.id
               LIMIT $top_n
               RETURN e.id AS id, type, description""",
            source=source, top_n=top_n)
        node_ids = [n["id"] for n in nodes]
        # 只保留两端都在核心节点内的关系边
        edges = driver.read(
            """MATCH (a:Entity)-[r:RELATES_TO {source: $source}]->(b:Entity)
               WHERE a.id IN $ids AND b.id IN $ids
               RETURN a.id AS source, r.predicate AS predicate,
                      b.id AS target, r.weight AS weight""",
            source=source, ids=node_ids)
        return {"paper": paper[0]["paper"], "nodes": nodes, "edges": edges,
                "total_entities": total,
                "display_ratio": round(top_n / total, 3) if total else 1}
    finally:
        pass  # 单例连接不复用关闭；进程退出时统一释放


@router.get("/api/knowledge/graph")
def knowledge_graph(limit: int = 0):
    """全局知识图谱：按度中心性取 Top 核心实体及其关系边（轻量可视化）。

    用于图谱页"全局视图"，与论文子图接口（/api/knowledge/paper/{source}）互补：
    展示整个 Neo4j 库的核心实体网络，注入新增实体后自动包含新节点。
    TTL 缓存 30s，避免注入/轮询期间反复全库聚合。"""
    driver = get_driver()
    try:
        top_n = max(20, min(150, limit)) if limit else 60
        data = _cached("graph_" + str(top_n), 30, lambda: _build_global_graph(driver, top_n))
        return data
    finally:
        pass  # 单例连接不复用关闭；进程退出时统一释放


def _build_global_graph(driver, top_n):
    nodes = driver.read(
        """MATCH (e:Entity)-[r]-()
           WITH e, coalesce(e.type,'未知') AS type, e.description AS description, count(r) AS deg
           ORDER BY deg DESC, e.id
           LIMIT $top_n
           RETURN e.id AS id, type, description""",
        top_n=top_n)
    ids = [n["id"] for n in nodes]
    edges = driver.read(
        """MATCH (a:Entity)-[r:RELATES_TO]->(b:Entity)
           WHERE a.id IN $ids AND b.id IN $ids
           RETURN a.id AS source, r.predicate AS predicate,
                  b.id AS target, r.weight AS weight""",
        ids=ids)
    total_entities = driver.read(
        "MATCH (e:Entity) RETURN count(e) AS n")[0]["n"]
    total_relations = driver.read(
        "MATCH ()-[r:RELATES_TO]->() RETURN count(r) AS n")[0]["n"]
    return {"nodes": nodes, "edges": edges, "total_entities": total_entities,
            "total_relations": total_relations, "displayed": len(nodes)}


@router.delete("/api/papers/{source}")
def delete_paper(source: str):
    """清除某篇论文的全部图谱节点：删除该论文专属实体（仅此篇引用的实体）及其关系边，
    共享实体保留（仅摘除与本论文的 CONTAINS 关联），最后删除论文节点。
    完成后触发 MySQL 镜像重同步。"""
    driver = get_driver()
    paper = driver.read("MATCH (p:Paper {source: $source}) RETURN p.source AS source", source=source)
    if not paper:
        raise HTTPException(status_code=404, detail="论文不存在")

    # 1. 该论文产生的关系边（带 source 标记）
    r1 = driver.write(
        "MATCH ()-[r:RELATES_TO {source: $source}]-() DELETE r RETURN count(r) AS n",
        source=source)
    edge_del = r1[0]["n"] if r1 else 0

    # 2. 专属实体（仅被这篇论文 CONTAINS）整体删除（含残余边）
    r2 = driver.write(
        """MATCH (p:Paper {source: $source})-[:CONTAINS]->(e:Entity)
           WHERE size([(other:Paper)-[:CONTAINS]->(e) | other]) = 1
           DETACH DELETE e RETURN count(e) AS n""",
        source=source)
    entity_del = r2[0]["n"] if r2 else 0

    # 3. 共享实体：只摘除本论文的 CONTAINS 关联
    r3 = driver.write(
        """MATCH (p:Paper {source: $source})-[c:CONTAINS]->(e:Entity)
           WHERE size([(other:Paper)-[:CONTAINS]->(e) | other]) > 1
           DELETE c RETURN count(c) AS n""",
        source=source)
    shared = r3[0]["n"] if r3 else 0

    # 4. 删除论文节点
    driver.write("MATCH (p:Paper {source: $source}) DELETE p", source=source)

    # 5. 触发 MySQL 镜像重同步（后台线程，独立连接）
    resynced = False
    try:
        from brain_kg.mysql_store import get_store
        mysql = get_store()
        if mysql.ping():
            sync_driver = Neo4jDriver(uri=Config.NEO4J_URI, user=Config.NEO4J_USER,
                                      password=Config.NEO4J_PASSWORD)
            mysql.start_background_sync(sync_driver)
            resynced = True
    except Exception as e:
        print(f"[brain_api] MySQL 重同步失败: {e}")

    _cache_store.clear()  # 清空 TTL 缓存，让统计/图谱立即反映删除
    return {"deleted_entities": entity_del, "deleted_edges": edge_del,
            "shared_detached": shared, "mysql_resynced": resynced}


@router.delete("/api/papers")
def delete_all_papers():
    """清空知识库：删除全部论文、公式、实体节点及全部关系边（图谱完全重置）。

    与单篇删除语义一致但作用于全库；完成后触发 MySQL 镜像重同步。
    注意：PDF 文件本身不会被删除。"""
    driver = get_driver()
    try:
        deleted = driver.write(
            "MATCH (n) WHERE n:Paper OR n:Entity OR n:Formula "
            "DETACH DELETE n RETURN count(n) AS n")[0]["n"]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"清空失败: {str(e)}")

    _cache_store.clear()  # 清空 TTL 缓存，让统计/图谱立即反映

    # 触发 MySQL 镜像重同步（后台线程，独立连接）
    resynced = False
    try:
        from brain_kg.mysql_store import get_store
        mysql = get_store()
        if mysql.ping():
            sync_driver = Neo4jDriver(uri=Config.NEO4J_URI, user=Config.NEO4J_USER,
                                      password=Config.NEO4J_PASSWORD)
            mysql.start_background_sync(sync_driver)
            resynced = True
    except Exception as e:
        print(f"[brain_api] MySQL 重同步失败: {e}")

    return {"deleted_nodes": deleted, "mysql_resynced": resynced}


@router.get("/api/papers")
def papers(q: str = "", category: str = "", sort: str = "published", order: str = "desc",
           offset: int = 0, limit: int = 0):
    """论文列表（支持搜索/分类筛选/排序/分页）+ 展示未处理的 PDF（pending 状态）

    offset/limit > 0 时启用分页（性能优化）；默认返回全量（向后兼容）。
    分页规则：第 1 页始终置顶 pending 论文，其余页纯取已入库论文；
    返回 total（过滤后总数含 pending）/ total_all（库内总数）/ category_counts（分类计数）。"""
    import glob
    from inject_pdfs import DEFAULT_DIR

    driver = get_driver()
    try:
        where = ""
        params = {}
        if q:
            where = "WHERE toLower(p.title) CONTAINS toLower($q) OR toLower(p.abstract) CONTAINS toLower($q)"
            params["q"] = q.lower()
        if category:
            cat_cond = "ANY(c IN coalesce(p.categories, []) WHERE c = $cat)"
            where += ((" AND " if where else " WHERE ") + cat_cond)
            params["cat"] = category

        # 库内已有论文的 source（用于判断 PDF 是否已注入）
        processed_sources = {r["source"] for r in driver.read(
            "MATCH (p:Paper) RETURN p.source AS source")}

        # 扫描 PDF 目录，找出未处理的文件
        from arxiv_fetch import load_title_map
        title_map = load_title_map(DEFAULT_DIR)
        pdfs = sorted(glob.glob(os.path.join(DEFAULT_DIR, "*.pdf")))
        pending = []
        for path in pdfs:
            fname = os.path.basename(path)
            if fname not in processed_sources:
                pending.append({
                    "source": fname,
                    "title": title_map.get(fname, os.path.splitext(fname)[0]),
                    "authors": [], "abstract": "", "published": "",
                    "categories": [], "entities": 0, "relations": 0,
                    "status": "pending"
                })

        # 实体/关系计数：一次性聚合（避免对每篇论文执行 CALL 子查询）
        ec_map = {x["source"]: x["ec"] for x in driver.read(
            "MATCH (p:Paper)-[:CONTAINS]->(e:Entity) RETURN p.source AS source, count(e) AS ec")}
        rc_map = {x["source"]: x["rc"] for x in driver.read(
            "MATCH ()-[r:RELATES_TO]->() RETURN r.source AS source, count(r) AS rc")}

        sort_map = {"published": "p.published", "title": "p.title"}
        sort_col = sort_map.get(sort, "p.published")
        order_dir = "DESC" if order.lower() == "desc" else "ASC"
        query = f"""MATCH (p:Paper)
           {where}
           RETURN p.source AS source, p.title AS title, p.authors AS authors,
                  p.abstract AS abstract, p.published AS published,
                  p.categories AS categories
           ORDER BY {sort_col} {order_dir}"""
        rows = driver.read(query, **params)
        # 合并计数；按实体/关系数排序在 Python 侧完成（库内论文规模小）
        for r in rows:
            r["entities"] = ec_map.get(r["source"], 0)
            r["relations"] = rc_map.get(r["source"], 0)
        if sort in ("entities", "relations"):
            rows.sort(key=lambda r: r[sort], reverse=(order.lower() == "desc"))

        # 总数（分页时单独统计，保证分页控件准确）
        total_in_db = len(rows)
        if limit > 0:
            count_params = {k: v for k, v in params.items() if k not in ("offset", "limit")}
            total_in_db = driver.read(
                f"MATCH (p:Paper) {where} RETURN count(p) AS n", **count_params)[0]["n"]

        # 标记已入库论文的 status
        for r in rows:
            r["status"] = "processed"

        # 待入库 PDF 与库内论文合并后按所选字段统一排序。
        # 此前 pending 永远置顶，54 篇待入库会让任意排序的前几页全是空日期/零计数
        # 的 PDF，导致排序看起来无效；无日期/实体数的 pending 按空值自然落位。
        all_papers = pending + rows
        if sort == "title":
            all_papers.sort(key=lambda p: (p.get("title") or "").lower(),
                            reverse=(order.lower() == "desc"))
        elif sort in ("entities", "relations"):
            all_papers.sort(key=lambda p: p.get(sort) or 0,
                            reverse=(order.lower() == "desc"))
        else:  # published
            all_papers.sort(key=lambda p: (p.get("published") or ""),
                            reverse=(order.lower() == "desc"))
        if limit > 0:
            all_papers = all_papers[offset: offset + limit]

        # 分类计数（分页下侧栏仍能准确显示）+ 库内总数
        cat_counts = driver.read(
            """MATCH (p:Paper) WHERE p.categories IS NOT NULL
               UNWIND p.categories AS c RETURN c AS cat, count(*) AS count
               ORDER BY count DESC""")
        total_all = driver.read("MATCH (p:Paper) RETURN count(p) AS n")[0]["n"]

        return {"papers": all_papers, "total": total_in_db + len(pending),
                "total_all": total_all,
                "categories": [c["cat"] for c in cat_counts],
                "category_counts": cat_counts,
                "pending_count": len(pending)}
    except Exception as e:
        import traceback; traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"papers API error: {str(e)}")
    finally:
        pass  # 单例连接不复用关闭；进程退出时统一释放


def _list_categories(driver) -> list:
    """获取所有 arXiv 分类"""
    rows = driver.read("MATCH (p:Paper) WHERE p.categories IS NOT NULL RETURN DISTINCT p.categories AS cats")
    cats = set()
    for r in rows:
        for c in (r.get("cats") or []):
            cats.add(c)
    return sorted(cats)


@router.get("/api/categories")
def list_categories():
    """公开分类接口"""
    driver = get_driver()
    try:
        return {"categories": _list_categories(driver)}
    finally:
        pass  # 单例连接不复用关闭；进程退出时统一释放


@router.get("/api/entities/neighbors")
def entity_neighbors_q(name: str, depth: int = 1, limit: int = 30):
    """实体邻居（query 参数版本，避免实体名含 / 时 path 截断导致 404）"""
    return entity_neighbors(name, depth, limit)


@router.get("/api/entities/detail")
def entity_detail_q(name: str):
    """实体详情（query 参数版本，避免实体名含 / 时 path 截断导致 404）"""
    return entity_detail(name)


@router.get("/api/entities/{name}/neighbors")
def entity_neighbors(name: str, depth: int = 1, limit: int = 30):
    """获取某实体的邻居节点与关系（用于 Neo4j 风格双击展开）"""
    driver = get_driver()
    try:
        if depth == 1:
            rows = driver.read(
                """MATCH (e:Entity {id: $name})-[r:RELATES_TO]-(n:Entity)
                   RETURN DISTINCT n.id AS id, coalesce(n.type,'未知') AS type,
                          n.description AS description,
                          r.predicate AS predicate, r.weight AS weight
                   ORDER BY r.weight DESC LIMIT $limit""",
                name=name, limit=limit)
            # 聚合为节点+关系
            seen = {}
            edges = []
            for r in rows:
                nid = r["id"]
                if nid not in seen:
                    seen[nid] = {"id": nid, "type": r["type"], "description": r["description"]}
                edges.append({"source": name, "target": nid, "predicate": r["predicate"], "weight": r["weight"]})
            return {
                "center": {"id": name},
                "nodes": list(seen.values()),
                "edges": edges,
                "degree": len(edges)
            }
        return {"error": "depth=2 not implemented", "nodes": [], "edges": []}
    finally:
        pass  # 单例连接不复用关闭；进程退出时统一释放


@router.get("/api/entities/{name}")
def entity_detail(name: str):
    """实体详情页"""
    driver = get_driver()
    try:
        rows = driver.read(
            """MATCH (e:Entity {id: $name})
               OPTIONAL MATCH (e)-[r:RELATES_TO]-(n:Entity)
               RETURN e.id AS id, e.type AS type, e.description AS description,
                      collect(DISTINCT {target:n.id, predicate:r.predicate, weight:r.weight}) AS neighbors,
                      COUNT { (e)-[:CONTAINS]->() } AS papers
               LIMIT 1""",
            name=name)
        if not rows:
            raise HTTPException(status_code=404, detail="实体不存在")
        return rows[0]
    finally:
        pass  # 单例连接不复用关闭；进程退出时统一释放


@router.post("/api/entities/normalize-all")
def entities_normalize_all(req: dict = None):
    """全库实体语义归一化：合并同义实体节点（>=0.85），建立 ALIAS 边（>=0.72）。
    过滤纯数字/引用/公式等噪声。dry_run=true 时只返回预览不执行。

    合并时安全转移所有 RELATES_TO 边、CONTAINS 关联、实体属性，然后删除源节点。"""
    req = req or {}
    dry_run = bool(req.get("dry_run", False))
    driver = get_driver()
    try:
        from brain_kg.entity_align import normalize_all_entities
        result = normalize_all_entities(driver, dry_run=dry_run)
        if not dry_run:
            _cache_store.clear()  # 清空 TTL 缓存让统计/图谱立即反映
            # 触发 MySQL 镜像重同步
            try:
                from brain_kg.mysql_store import get_store
                mysql = get_store()
                if mysql.ping():
                    sync_driver = Neo4jDriver(uri=Config.NEO4J_URI, user=Config.NEO4J_USER,
                                              password=Config.NEO4J_PASSWORD)
                    mysql.start_background_sync(sync_driver)
            except Exception as e:
                print(f"[normalize-all] MySQL 重同步失败: {e}")
        return result
    except Exception as e:
        import traceback; traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"归一化失败: {str(e)}")
    finally:
        pass  # 单例连接不复用关闭；进程退出时统一释放


# ============ 模块2b：公式/定理知识流图谱 ============
_MATH_REL_TYPES = ["DERIVES_FROM", "PREREQUISITE_OF", "APPLIES_TO", "PROVES", "EQUIVALENT_TO"]


@router.get("/api/knowledge/formulas")
def knowledge_formulas(source: str = "", limit: int = 0):
    """公式知识流图谱：单篇论文的公式/定理节点 + 有向关系边（或全局 Top 公式）。

    核心节点 = 论文标题（requirement 6：Core node named as 论文名），
    周围节点 = 公式/定理，有向边 = DERIVES_FROM/PREREQUISITE_OF/... 关系类型。
    TTL 缓存 30s。"""
    driver = get_driver()
    try:
        if source:
            paper = driver.read("MATCH (p:Paper {source: $source}) RETURN p.title AS title, p.source AS source",
                                source=source)
            title = paper[0]["title"] if paper else source
            nodes = driver.read(
                """MATCH (f:Formula {source: $source})
                   RETURN f.id AS id, f.label AS label, f.kind AS kind, f.latex AS latex,
                          f.description AS description, f.page AS page,
                          f.verification_status AS verification_status""",
                source=source)
            edges = driver.read(
                """MATCH (a:Formula {source: $source})-[r]->(b:Formula {source: $source})
                   WHERE type(r) IN $types
                   RETURN a.id AS source, type(r) AS type, b.id AS target,
                          coalesce(r.description,'') AS description""",
                source=source, types=_MATH_REL_TYPES)
            total = len(nodes)
            return {"paper": source, "title": title, "nodes": nodes, "edges": edges,
                    "total_formulas": total}
        # 全局视图：按度中心性（公式参与关系数）取 Top N
        top_n = max(10, min(150, limit)) if limit else 50
        data = _cached("formulas_" + str(top_n), 30, lambda: _build_global_formula_graph(driver, top_n))
        return data
    finally:
        pass  # 单例连接不复用关闭；进程退出时统一释放


def _build_global_formula_graph(driver, top_n):
    nodes = driver.read(
        """MATCH (f:Formula)-[r]-()
           WITH f, count(r) AS deg
           ORDER BY deg DESC, f.id LIMIT $top_n
           RETURN f.id AS id, f.label AS label, f.kind AS kind, f.latex AS latex,
                  f.description AS description, f.page AS page,
                  f.verification_status AS verification_status""",
        top_n=top_n)
    ids = [n["id"] for n in nodes]
    edges = driver.read(
        """MATCH (a:Formula)-[r]->(b:Formula)
           WHERE type(r) IN $types AND a.id IN $ids AND b.id IN $ids
           RETURN a.id AS source, type(r) AS type, b.id AS target,
                  coalesce(r.description,'') AS description""",
        ids=ids, types=_MATH_REL_TYPES)
    total = driver.read("MATCH (f:Formula) RETURN count(f) AS n")[0]["n"]
    return {"paper": "", "title": "全局公式流", "nodes": nodes, "edges": edges,
            "total_formulas": total, "displayed": len(nodes)}


@router.get("/api/formulas/detail")
def formula_detail(id: str = ""):
    """单个公式/定理详情：LaTeX、类型、描述、页码、前提（PREREQUISITE_OF 出边）、
    相关公式（DERIVES_FROM 等）、关联概念（REFERENCES→Entity）、所属论文。"""
    driver = get_driver()
    try:
        if not id:
            raise HTTPException(status_code=400, detail="缺少 id 参数")
        rows = driver.read("MATCH (f:Formula {id: $id}) RETURN f{.*} AS f", id=id)
        if not rows:
            raise HTTPException(status_code=404, detail="公式不存在")
        f = rows[0]["f"]
        # 所属论文
        paper = driver.read(
            """MATCH (p:Paper)-[:CONTAINS]->(f:Formula {id: $id})
               RETURN p.source AS source, p.title AS title LIMIT 1""", id=id)
        # 前提（出边 PREREQUISITE_OF）
        prereqs = driver.read(
            """MATCH (f:Formula {id: $id})-[:PREREQUISITE_OF]->(b:Formula)
               RETURN b.id AS id, b.label AS label, b.kind AS kind""", id=id)
        # 相关公式（其他有向关系，双向）
        related = driver.read(
            """MATCH (a:Formula {id: $id})-[r]->(b:Formula)
               WHERE type(r) <> 'PREREQUISITE_OF'
               RETURN b.id AS id, b.label AS label, b.kind AS kind, type(r) AS rel, 'out' AS dir
               UNION ALL
               MATCH (a:Formula)<-[r]-(b:Formula {id: $id})
               WHERE type(r) <> 'PREREQUISITE_OF'
               RETURN a.id AS id, a.label AS label, a.kind AS kind, type(r) AS rel, 'in' AS dir""",
            id=id)
        # 关联概念（REFERENCES → Entity）
        concepts = driver.read(
            """MATCH (f:Formula {id: $id})-[:REFERENCES]->(e:Entity)
               RETURN e.id AS name, e.type AS type, e.description AS description""", id=id)
        return {"formula": f, "paper": paper[0] if paper else None,
                "prerequisites": prereqs, "related": related, "concepts": concepts}
    finally:
        pass  # 单例连接不复用关闭；进程退出时统一释放


@router.post("/api/papers/{source}/reextract-math")
def reextract_math(source: str):
    """对已入库论文重新抽取公式/定理（不重新翻译）：删除旧 Formula 节点 →
    MinerU 解析 → LLM 抽取+验证 → 写图谱 → 概念连接。用于回填存量论文。"""
    import glob
    from inject_pdfs import DEFAULT_DIR, extract_pdf_text, resolve_paper_meta
    from inject_service import UPLOAD_DIR
    from brain_kg import mineru_parser
    from math_extract import extract_math, verify_math, enrich_pages
    from brain_kg.math_graph import write_math_to_graph, link_math_to_entities, delete_paper_math
    from inject import store_paper_metadata

    driver = get_driver()
    # 定位 PDF：数据集目录 → 上传目录
    candidates = [os.path.join(DEFAULT_DIR, source), os.path.join(UPLOAD_DIR, source)]
    path = next((p for p in candidates if os.path.exists(p)), None)
    if not path:
        raise HTTPException(status_code=404, detail=f"未找到论文 PDF: {source}")

    try:
        # 1. 清理旧公式节点
        deleted = delete_paper_math(driver, source)
        # 2. MinerU 解析（保留 LaTeX + 结构化块页码）
        text = extract_pdf_text(path)
        blocks = []
        if mineru_parser.available():
            try:
                blocks = mineru_parser.parse_pdf_structured(path)
            except Exception:
                pass
        # 3. LLM 抽取 + 验证 + 页码补全
        math_data = verify_math(extract_math(text))
        if blocks:
            enrich_pages(math_data["elements"], blocks)
        # 4. 写图谱（确保 Paper 节点存在）+ 概念连接
        store_paper_metadata(driver, resolve_paper_meta(path))
        counts = write_math_to_graph(driver, source, math_data)
        link_math_to_entities(driver, source, math_data)
        _cache_store.clear()
        return {"source": source, "deleted_old": deleted,
                "elements": len(math_data.get("elements", [])),
                "relations": len(math_data.get("relations", [])),
                "warnings": math_data.get("warnings", [])[:10], **counts}
    except Exception as e:
        import traceback; traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"公式重抽取失败: {str(e)}")
    finally:
        pass  # 单例连接不复用关闭；进程退出时统一释放


# ============ 模块3：论文抓取存储 ============
@router.get("/api/fetch/status")
def fetch_status():
    """arXiv 抓取服务状态"""
    return {"service": "arxiv_fetch", "rate_limit": "3秒/次", "status": "online"}

@router.post("/api/fetch/search")
def fetch_search(req: dict):
    """根据关键词搜索 arXiv（返回元数据列表，供用户勾选）"""
    from arxiv_fetch import fetch
    query = req.get("query", "").strip()
    max_results = req.get("max_results", 10)
    if not query:
        raise HTTPException(status_code=400, detail="搜索词不能为空")
    try:
        entries = fetch(query=query, max_results=max_results)
        return {"total": len(entries), "entries": entries}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"arXiv 搜索失败: {str(e)}")

@router.post("/api/fetch/download")
def fetch_download(req: dict):
    """下载指定 arXiv ID 的论文并触发后台注入"""
    import os
    from arxiv_fetch import fetch, download_pdf, DEFAULT_PDF_DIR
    import inject_service
    
    ids = req.get("arxiv_ids", [])
    if not ids:
        raise HTTPException(status_code=400, detail="未选择论文")
    
    # 1. 获取元数据并下载 PDF (存到默认 PDF 目录)
    paths = []
    for arxiv_id in ids:
        try:
            entries = fetch(id_list=arxiv_id, max_results=1)
            if entries:
                path, _ = download_pdf(entries[0], DEFAULT_PDF_DIR)
                paths.append(path)
        except Exception as e:
            print(f"下载 {arxiv_id} 失败: {e}")
    
    if not paths:
        raise HTTPException(status_code=500, detail="所有论文下载失败")

    # 2. 启动后台注入任务 (将下载的 PDF 路径列表传给注入服务)
    job = inject_service.start_upload_job(paths, skip_translate=True)
    return {"job_id": job.id, "message": f"下载 {len(paths)} 篇完成，后台注入任务已启动"}


# ============ 模块4：争议点挖掘 ============
# 挖掘链路：Cypher 粗筛候选边 -> controversy 引擎语义判定 -> 分级/排序/导出/LLM 深析。
# 语义判定（同义/反义/否定/被动/方向）全部收敛在 brain_kg.controversy 中实现
# （纯函数、可单测，见 scripts/test_controversy.py），本层只负责取数、缓存、
# 过滤分页与响应组装，避免把语义规则写死在 Cypher 里。
_CONTRO_TTL = 30          # 候选边 + 挖掘结果缓存秒数（注入后最多滞后该时长）
_ANALYSIS_TTL = 3600      # LLM 争议分析结果缓存秒数
_ANALYSIS_CACHE_MAX = 200
_analysis_cache: dict = {}


def _cache_evict(prefix: str) -> int:
    """按 key 前缀清理 TTL 缓存（供 /api/controversy/refresh 使用）"""
    keys = [k for k in list(_cache_store) if k.startswith(prefix)]
    for k in keys:
        _cache_store.pop(k, None)
    return len(keys)


def _controversy_dataset() -> dict:
    """候选数据集：同一无向实体对累计断言数 >= 2 的边 + 相关论文元数据。

    Cypher 只做粗筛（全库上千条带断言的边通常只剩十几对候选），
    正反向边一并取回：A->B 与 B->A 在引擎里会合并为同一实体对，
    使"方向倒置"这类争议也能被发现。
    """
    def _load():
        driver = get_driver()
        rows = driver.read(
            """MATCH (a:Entity)-[r:RELATES_TO]->(b:Entity)
               WHERE r.assertions IS NOT NULL AND size(r.assertions) >= 1
               WITH a, b, r,
                    CASE WHEN a.id < b.id THEN a.id + '||' + b.id
                         ELSE b.id + '||' + a.id END AS pk
               WITH pk, collect({source: a.id, target: b.id,
                                 assertions: r.assertions, weight: r.weight}) AS edges
               WITH pk, edges, reduce(n = 0, e IN edges | n + size(e.assertions)) AS total
               WHERE total >= 2
               RETURN edges""")
        edges = [e for row in rows for e in (row.get("edges") or [])]
        sources = {controversy.parse_assertion(a)["source"]
                   for e in edges for a in (e.get("assertions") or [])}
        sources.discard("")
        papers = {}
        if sources:
            for p in driver.read(
                    """MATCH (p:Paper) WHERE p.source IN $sources
                       RETURN p.source AS source, p.title AS title, p.published AS published,
                              p.authors AS authors, p.categories AS categories""",
                    sources=sorted(sources)):
                papers[p["source"]] = p
        return {"edges": edges, "papers": papers, "pair_count": len(rows)}

    return _cached("controversy:dataset", _CONTRO_TTL, _load)


def _controversy_records() -> list:
    """全量争议记录（阈值 0，过滤在 Python 侧做，避免重复挖掘）"""
    def _mine():
        ds = _controversy_dataset()
        return controversy.mine_pairs(ds["edges"], ds["papers"], min_severity=0.0)

    return _cached("controversy:records", _CONTRO_TTL, _mine)


def _norm_severity(value) -> float:
    """min_severity 参数归一：负数/None 表示使用引擎默认阈值"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return controversy.DEFAULT_MIN_SEVERITY
    if v < 0:
        return controversy.DEFAULT_MIN_SEVERITY
    return max(0.0, min(1.0, v))


_SORT_KEYS = {
    "score": lambda r: (r["score"], r["severity"]),
    "severity": lambda r: (r["severity"], r["score"]),
    "papers": lambda r: (r["paper_count"], r["score"]),
    "recent": lambda r: ((r["year_span"] or [0])[-1], r["score"]),
}


def _filter_records(min_severity: float, entity: str = "", target: str = "",
                    conflict_type: str = "", sort: str = "score") -> list:
    """按实体/阈值/类型过滤争议记录（实体匹配大小写不敏感，且不区分方向）"""
    ent = (entity or "").strip().lower()
    tgt = (target or "").strip().lower()
    types = {t.strip() for t in (conflict_type or "").split(",") if t.strip()}
    out = []
    for r in _controversy_records():
        if r["severity"] < min_severity:
            continue
        names = (r["entity"].lower(), r["target"].lower())
        if ent and ent not in names:
            continue
        if tgt and tgt not in names:
            continue
        if types and r["conflict_type"] not in types:
            continue
        out.append(r)
    out.sort(key=_SORT_KEYS.get(sort, _SORT_KEYS["score"]), reverse=True)
    return out


_CLAIM_FIELDS = ("source", "title", "year", "predicate", "group", "group_label",
                 "negated", "passive", "direction", "weight", "evidence", "head", "tail")


def _brief(record: dict, with_claims: bool = True, max_conflicts: int = 4) -> dict:
    """裁剪响应体：列表视图不需要完整 claims/conflicts，避免大 payload"""
    out = {k: v for k, v in record.items() if k not in ("claims", "conflicts")}
    out["conflicts"] = record.get("conflicts", [])[:max_conflicts]
    if with_claims:
        out["claims"] = [{f: c.get(f) for f in _CLAIM_FIELDS} for c in record.get("claims", [])]
    return out


def _find_record(entity: str, target: str):
    """按无向实体对定位争议记录（大小写不敏感）"""
    a, b = (entity or "").strip().lower(), (target or "").strip().lower()
    for r in _controversy_records():
        if {r["entity"].lower(), r["target"].lower()} == {a, b}:
            return r
    return None


def _fallback_record(req: dict, entity: str, target: str) -> dict:
    """兼容旧前端：图谱中找不到记录时，用请求里的两条断言临时构造一条"""
    pred1 = str(req.get("pred1", "") or "").strip() or "关联"
    pred2 = str(req.get("pred2", "") or "").strip() or "关联"
    src1 = str(req.get("source1") or req.get("paper1") or "论文A").strip()
    src2 = str(req.get("source2") or req.get("paper2") or "论文B").strip()
    if src1 == src2:
        src2 = "%s#2" % src2
    edges = [{"source": entity, "target": target, "weight": None, "assertions": [
        controversy.format_assertion(src1, pred1), controversy.format_assertion(src2, pred2)]}]
    papers = {src1: {"title": str(req.get("paper1") or src1)},
              src2: {"title": str(req.get("paper2") or src2)}}
    recs = controversy.mine_pairs(edges, papers, min_severity=0.0)
    if recs:
        return recs[0]
    # 两条断言被判为同义时 mine_pairs 会过滤掉，此处构造最小记录让 LLM 仍可复核
    verdict = controversy.classify(pred1, pred2)
    claims = []
    for src, pred in ((src1, pred1), (src2, pred2)):
        info = controversy.analyze_predicate(pred)
        claims.append({"source": src, "title": papers[src]["title"], "year": 0,
                       "predicate": pred, "group": info["group"],
                       "group_label": info["group_label"], "negated": info["negated"],
                       "passive": info["passive"], "direction": "forward", "weight": None,
                       "evidence": "", "head": entity, "tail": target})
    return {"entity": entity, "target": target, "pair_key": "%s||%s" % (entity, target),
            "conflict_type": verdict["type"], "conflict_label": verdict["label"],
            "conflict_color": controversy.CONFLICT_TYPES[verdict["type"]]["color"],
            "severity": verdict["severity"], "score": verdict["severity"],
            "conflict_score": verdict["severity"], "reason": verdict["reason"],
            "paper_count": len({src1, src2}), "claim_count": 2,
            "predicates": [pred1, pred2], "groups": [], "group_labels": [],
            "conflict_types": [verdict["type"]], "year_span": [], "weight_gap": 0.0,
            "has_evidence": False, "claims": claims, "conflicts": [],
            "pred1": pred1, "paper1": papers[src1]["title"], "source1": src1,
            "pred2": pred2, "paper2": papers[src2]["title"], "source2": src2}


def _analysis_text(structured: dict, raw: str) -> str:
    """把结构化分析拼成可读文本（LLM 未按 JSON 输出时直接回退原文）"""
    if not structured:
        return str(raw or "")
    parts = []
    verdict = structured.get("verdict") or ("真实争议" if structured.get("is_real") else "非真实争议")
    parts.append("【结论】%s（置信度 %.0f%%）" % (verdict, 100 * structured.get("confidence", 0)))
    if structured.get("summary"):
        parts.append("【争议焦点】%s" % structured["summary"])
    for p in structured.get("positions", []):
        line = "  - 《%s》：%s" % (p.get("paper", ""), p.get("stance", ""))
        if p.get("basis"):
            line += "（依据：%s）" % p["basis"]
        parts.append(line)
    if structured.get("root_causes"):
        parts.append("【分歧根因】\n" + "\n".join("  - %s" % c for c in structured["root_causes"]))
    if structured.get("resolution"):
        parts.append("【验证/调和路径】%s" % structured["resolution"])
    if structured.get("future_work"):
        parts.append("【后续方向】\n" + "\n".join("  - %s" % c for c in structured["future_work"]))
    if structured.get("risk"):
        parts.append("【误判风险】%s" % structured["risk"])
    return "\n".join(parts)


@router.get("/api/controversy/overview")
def controversy_overview(min_severity: float = -1.0):
    """争议挖掘全局概览：候选规模、类型分布、假阳性过滤量、Top 榜与词典信息"""
    ms = _norm_severity(min_severity)
    try:
        ds = _controversy_dataset()
        allrec = _controversy_records()
        real = [r for r in allrec if r["severity"] >= ms]
        graph = _cached("controversy:graph", 60, lambda: get_driver().read(
            """CALL () { MATCH ()-[r:RELATES_TO]->() WHERE r.assertions IS NOT NULL
                      RETURN count(r) AS asserted_edges }
               CALL () { MATCH ()-[r:RELATES_TO]->() RETURN count(r) AS total_edges }
               CALL () { MATCH (p:Paper) RETURN count(p) AS papers }
               RETURN asserted_edges, total_edges, papers""")[0])
        summary = controversy.summarize(real)
        return {
            "min_severity": ms,
            "graph": graph,
            "candidate_pairs": ds["pair_count"],       # Cypher 粗筛出的多断言实体对
            "candidate_edges": len(ds["edges"]),
            "signal_pairs": len(allrec),                # 谓词存在差异信号（含同义）的对
            "controversial_pairs": len(real),           # 达到阈值的真实争议
            "filtered_noise": ds["pair_count"] - len(real),  # 被判为同义/一致而剔除的对
            "evidence_ready": sum(1 for r in real if r["has_evidence"]),
            "summary": summary,
            "noise_by_type": controversy.summarize(
                [r for r in allrec if r["severity"] < ms])["by_type"],
            "top_entities": controversy.aggregate_entities(real, limit=8),
            "top_pairs": [_brief(r, with_claims=False) for r in real[:5]],
            "lexicon": controversy.lexicon_info(),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"争议概览失败: {str(e)}")


@router.get("/api/controversy/topics")
def controversy_topics(limit: int = 20, offset: int = 0, entity: str = "", target: str = "",
                       min_severity: float = -1.0, conflict_type: str = "",
                       sort: str = "score", with_claims: bool = True):
    """跨论文矛盾列表（支持实体过滤 / 严重度阈值 / 类型过滤 / 排序 / 分页）。

    同一实体对的正反向边已合并；返回项同时保留 pred1/pred2/paper1/paper2/
    conflict_score 等旧字段，保证老前端不破。
    """
    ms = _norm_severity(min_severity)
    limit = max(1, min(500, int(limit or 20)))
    offset = max(0, int(offset or 0))
    try:
        records = _filter_records(ms, entity=entity, target=target,
                                  conflict_type=conflict_type, sort=sort)
        page = records[offset:offset + limit]
        return {
            "controversies": [_brief(r, with_claims=with_claims) for r in page],
            "total": len(records), "limit": limit, "offset": offset,
            "min_severity": ms, "sort": sort,
            "filters": {"entity": entity, "target": target, "conflict_type": conflict_type},
            "stats": controversy.summarize(records),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"争议挖掘失败: {str(e)}")


@router.get("/api/controversy/entities")
def controversy_entities(limit: int = 20, min_severity: float = -1.0,
                         conflict_type: str = ""):
    """争议实体榜：按最高综合评分排序，附冲突数 / 最高严重度 / 涉及论文数"""
    ms = _norm_severity(min_severity)
    limit = max(1, min(200, int(limit or 20)))
    try:
        records = _filter_records(ms, conflict_type=conflict_type)
        entities = controversy.aggregate_entities(records, limit=limit)
        return {"entities": entities, "total": len(entities),
                "min_severity": ms, "pairs": len(records)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"争议实体统计失败: {str(e)}")


@router.get("/api/controversy/detail")
def controversy_detail(entity: str, target: str):
    """单个争议实体对的完整证据链：逐篇断言 + 原文依据 + 实体/论文元数据"""
    entity, target = (entity or "").strip(), (target or "").strip()
    if not entity or not target:
        raise HTTPException(status_code=400, detail="entity 和 target 不能为空")
    record = _find_record(entity, target)
    if record is None:
        raise HTTPException(status_code=404, detail=f"未找到争议记录：{entity} / {target}")
    driver = get_driver()
    try:
        ids = [record["entity"], record["target"]]
        ent_rows = driver.read(
            """MATCH (e:Entity) WHERE e.id IN $ids
               OPTIONAL MATCH (e)-[r:RELATES_TO]-()
               OPTIONAL MATCH (e)<-[:CONTAINS]-(p:Paper)
               RETURN e.id AS id, e.type AS type, e.description AS description,
                      count(DISTINCT r) AS degree, count(DISTINCT p.source) AS papers""",
            ids=ids)
        sources = sorted({c["source"] for c in record["claims"]})
        paper_rows = driver.read(
            """MATCH (p:Paper) WHERE p.source IN $sources
               RETURN p.source AS source, p.title AS title, p.authors AS authors,
                      p.published AS published, p.categories AS categories,
                      left(coalesce(p.abstract, ''), 300) AS abstract""",
            sources=sources) if sources else []
        return {**_brief(record, max_conflicts=12),
                "entity_meta": {r["id"]: r for r in ent_rows},
                "papers": paper_rows,
                "conflict_type_meta": controversy.CONFLICT_TYPES.get(record["conflict_type"], {})}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"争议详情查询失败: {str(e)}")


@router.post("/api/controversy/analyze")
def controversy_analyze(req: dict):
    """LLM 深度分析特定争议点：结构化裁决（是否真实争议/根因/调和路径）+ 结果缓存。

    请求：{"entity": .., "target": .., "force": false}
    兼容旧前端：额外传 pred1/pred2/paper1/paper2 时，若图谱中查不到该实体对，
    则用请求中的两条断言临时构造记录后再分析。
    """
    import time as _t
    from brain_kg import llm_client

    entity = str(req.get("entity", "") or "").strip()
    target = str(req.get("target", "") or "").strip()
    if not entity or not target:
        raise HTTPException(status_code=400, detail="entity 和 target 不能为空")

    try:
        record = _find_record(entity, target)
    except Exception:
        record = None
    if record is None:
        record = _fallback_record(req, entity, target)

    key = "%s||%s||%s" % (record["entity"], record["target"], "|".join(record["predicates"]))
    if not req.get("force"):
        hit = _analysis_cache.get(key)
        if hit and _t.time() - hit[0] < _ANALYSIS_TTL:
            return {**hit[1], "cached": True}

    try:
        raw = llm_client.generate_response(
            controversy.build_analysis_prompt(record), temperature=0.3, json_mode=True)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"分析失败: {str(e)}")

    structured = controversy.parse_analysis(raw)
    payload = {
        "entity": record["entity"], "target": record["target"],
        "conflict_type": record["conflict_type"], "conflict_label": record["conflict_label"],
        "conflict_color": record.get("conflict_color", ""),
        "severity": record["severity"], "score": record["score"], "reason": record["reason"],
        "paper_count": record["paper_count"], "predicates": record["predicates"],
        "claims": _brief(record)["claims"], "conflicts": record.get("conflicts", [])[:6],
        "structured": structured, "analysis": _analysis_text(structured, raw),
        "llm_structured": bool(structured), "cached": False,
        # ---- 兼容旧前端字段 ----
        "pred1": record.get("pred1", ""), "pred2": record.get("pred2", ""),
        "paper1": record.get("paper1", ""), "paper2": record.get("paper2", ""),
    }
    _analysis_cache[key] = (_t.time(), payload)
    if len(_analysis_cache) > _ANALYSIS_CACHE_MAX:   # 防止无界增长：淘汰最旧的一批
        for k in sorted(_analysis_cache, key=lambda x: _analysis_cache[x][0])[:50]:
            _analysis_cache.pop(k, None)
    return payload


@router.get("/api/controversy/export")
def controversy_export(format: str = "md", limit: int = 100, min_severity: float = -1.0,
                       entity: str = "", conflict_type: str = ""):
    """导出争议报告：md（Markdown 报告）/ csv（Excel 友好）/ json（原始记录）"""
    import time as _t
    ms = _norm_severity(min_severity)
    limit = max(1, min(1000, int(limit or 100)))
    fmt = (format or "md").lower()
    try:
        records = _filter_records(ms, entity=entity, conflict_type=conflict_type)[:limit]
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"导出失败: {str(e)}")

    stamp = _t.strftime("%Y%m%d-%H%M%S")
    if fmt == "json":
        return {"records": [_brief(r, max_conflicts=12) for r in records],
                "total": len(records), "min_severity": ms,
                "stats": controversy.summarize(records), "generated_at": stamp}
    if fmt == "csv":
        body = "\ufeff" + controversy.render_csv(records)
        return Response(content=body, media_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="controversy-{stamp}.csv"'})
    if fmt in ("md", "markdown"):
        body = controversy.render_markdown(records)
        return Response(content=body, media_type="text/markdown; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="controversy-{stamp}.md"'})
    raise HTTPException(status_code=400, detail="format 仅支持 md / csv / json")


@router.post("/api/controversy/refresh")
def controversy_refresh():
    """强制重算争议：清理候选边/挖掘结果/LLM 分析缓存"""
    n = _cache_evict("controversy:")
    m = len(_analysis_cache)
    _analysis_cache.clear()
    return {"message": "争议缓存已清空，下次请求将重新挖掘",
            "cleared_cache_keys": n, "cleared_analyses": m}



# ============ 模块5：智能订阅过滤 ============
# 订阅配置存储（生产环境应持久化到 Neo4j 或文件）
_subscription_config: dict = {}


@router.get("/api/subscription/config")
def get_subscription_config():
    """获取当前订阅配置"""
    return {"config": _subscription_config}


@router.post("/api/subscription/config")
def set_subscription_config(req: dict):
    """设置订阅配置"""
    global _subscription_config
    _subscription_config = {
        "keywords": req.get("keywords", []),
        "categories": req.get("categories", []),
        "entities": req.get("entities", []),
        "min_score": req.get("min_score", 0.3),
        "max_results": req.get("max_results", 20),
    }
    return {"config": _subscription_config, "message": "订阅配置已更新"}


@router.post("/api/subscription/filter")
def subscription_filter(req: dict):
    """基于订阅配置，对 Neo4j 中的论文进行智能评分和过滤。
    支持传入 keywords/categories/entities 覆盖已保存的配置。
    也可传 papers 参数指定候选论文列表（用于对新抓取的论文做过滤）。"""
    from brain_kg import llm_client

    keywords = req.get("keywords") or _subscription_config.get("keywords", [])
    categories = req.get("categories") or _subscription_config.get("categories", [])
    entities = req.get("entities") or _subscription_config.get("entities", [])
    min_score = req.get("min_score", _subscription_config.get("min_score", 0.3))
    max_results = req.get("max_results", _subscription_config.get("max_results", 20))
    candidate_papers = req.get("papers")  # 可选的候选论文JSON列表

    if not keywords and not categories and not entities:
        raise HTTPException(status_code=400, detail="请至少设置 keywords、categories 或 entities 之一")

    driver = get_driver()
    try:
        # 1. 从图谱获取候选论文（先用 Cypher 粗筛，再用 LLM 精排）
        if candidate_papers:
            papers = candidate_papers
        else:
            # Cypher 粗筛：关键词匹配 + 分类匹配 + 实体关联
            where_parts = []
            params = {}
            if keywords:
                kw_conds = []
                for i, kw in enumerate(keywords):
                    k = f"kw{i}"
                    kw_conds.append(f"toLower(p.title) CONTAINS toLower(${k}) OR toLower(p.abstract) CONTAINS toLower(${k})")
                    params[k] = kw.lower()
                where_parts.append("(" + " OR ".join(kw_conds) + ")")
            if categories:
                cat_conds = []
                for i, c in enumerate(categories):
                    ck = f"cat{i}"
                    cat_conds.append(f"ANY(cat IN coalesce(p.categories, []) WHERE toLower(cat) = toLower(${ck}))")
                    params[ck] = c.lower()
                where_parts.append("(" + " OR ".join(cat_conds) + ")")
            if entities:
                ent_conds = []
                for i, e in enumerate(entities):
                    ek = f"ent{i}"
                    ent_conds.append(
                        f"EXISTS {{ MATCH (p)-[:CONTAINS]->(en:Entity) WHERE toLower(en.id) CONTAINS toLower(${ek}) }}")
                    params[ek] = e.lower()
                where_parts.append("(" + " OR ".join(ent_conds) + ")")

            where = "WHERE " + " AND ".join(where_parts) if where_parts else ""
            limit = min(max_results * 3, 60)
            rows = driver.read(
                f"""MATCH (p:Paper)
                   {where}
                   RETURN p.source AS source, p.title AS title, p.abstract AS abstract,
                          p.authors AS authors, p.published AS published,
                          p.categories AS categories
                   ORDER BY p.published DESC LIMIT $limit""",
                limit=limit, **params)
            papers = rows

        if not papers:
            return {"papers": [], "total": 0, "message": "未找到匹配论文"}

        # 2. 语义精排：bge-m3（GPU 小模型）对候选论文与兴趣描述做余弦打分；
        #    Ollama 不可用或回退哈希向量时，再走 LLM 精排 / 关键词回退
        interest_query = " ".join(keywords + entities + categories)
        documents = [
            f"标题: {p.get('title') or ''}\n摘要: {(p.get('abstract') or '')[:500]}"
            for p in papers
        ]

        summary = ""
        try:
            from brain_kg.embedder import semantic_rerank
            reranked = semantic_rerank(interest_query, documents)
        except Exception:
            reranked = None

        if reranked:
            scores = {
                item["index"]: {"index": item["index"],
                                "score": max(0.0, min(1.0, item["score"])),
                                "reason": "语义精排(bge-m3)"}
                for item in reranked
            }
        else:
            # 回退1：LLM 精排（带评分与整体总结）
            interest_desc = ""
            if keywords:
                interest_desc += f"关键词：{', '.join(keywords)}\n"
            if categories:
                interest_desc += f"研究方向：{', '.join(categories)}\n"
            if entities:
                interest_desc += f"关注实体：{', '.join(entities)}\n"

            paper_list = "\n".join(
                f"[{i}] 标题: {p['title']}\n    摘要: {(p.get('abstract') or '')[:200]}"
                for i, p in enumerate(papers)
            )

            scorer_prompt = f"""你是一个学术订阅过滤器。用户的兴趣配置如下：
{interest_desc}

以下是候选论文列表，请对每篇论文与用户兴趣的相关性打分（0-1，仅输出 JSON）：
{paper_list}

输出格式：
{{"scores": [{{"index": 0, "score": 0.85, "reason": "..."}}, ...], "summary": "整体评估一句话"}}"""

            try:
                resp = llm_client.generate_response(scorer_prompt, temperature=0.3, json_mode=True)
                import json
                result = json.loads(resp)
                scores = {s["index"]: s for s in result.get("scores", [])}
                summary = result.get("summary", "")
            except Exception:
                # 回退2：简单关键词匹配评分
                scores = {}
                for i, p in enumerate(papers):
                    score = 0.2
                    title_lower = (p.get("title") or "").lower()
                    abstract_lower = (p.get("abstract") or "").lower()
                    for kw in keywords:
                        if kw.lower() in title_lower:
                            score += 0.3
                        elif kw.lower() in abstract_lower:
                            score += 0.15
                    scores[i] = {"index": i, "score": min(score, 1.0), "reason": "关键词匹配回退"}

        # 3. 合并评分、排序、过滤
        scored_papers = []
        for i, p in enumerate(papers):
            s = scores.get(i, {"score": 0.1, "reason": ""})
            scored_papers.append({**p, "relevance": s["score"], "reason": s.get("reason", "")})

        scored_papers.sort(key=lambda x: x["relevance"], reverse=True)
        filtered = [p for p in scored_papers if p["relevance"] >= min_score][:max_results]

        return {
            "papers": filtered,
            "total": len(filtered),
            "candidate_total": len(papers),
            "summary": summary,
            "interests": {"keywords": keywords, "categories": categories, "entities": entities}
        }
    except Exception as e:
        import traceback; traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"过滤失败: {str(e)}")
    finally:
        pass  # 单例连接不复用关闭；进程退出时统一释放


# 向后兼容：模块5保留原来的模块4编号
# ============ 模块6：智能问答 (Graph RAG + 认知游走) ============
@router.post("/api/qa/ask")
def qa_ask(req: dict):
    """智能问答：图谱 RAG + 认知游走"""
    from brain_kg import llm_client
    
    question = req.get("question", "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="问题不能为空")
    
    driver = get_driver()
    try:
        # 1. 关键词抽取 (简化版：从问题中提取已知实体)
        # 这里可以先用 LLM 抽取关键词，或者简单用中文分词
        prompt_extract = f"""从以下用户问题中提取最核心的 2-3 个实体或概念（直接提取，不要解释），用逗号分隔。
例如：'什么是注意力机制？' -> '注意力机制'。
问题：{question}
提取："""
        try:
            keywords_str = llm_client.generate_response(prompt_extract, temperature=0.1).strip()
            seed_entities = [k.strip() for k in keywords_str.replace("，", ",").split(",") if k.strip()]
        except Exception:
            # LLM 抽取失败回退：用简单的包含匹配
            seed_entities = driver.read(
                """MATCH (e:Entity) WHERE $q CONTAINS e.id RETURN e.id AS id LIMIT 3""",
                q=question)
            seed_entities = [e["id"] for e in seed_entities]
        
        if not seed_entities:
            seed_entities = ["Transformer"]  # 默认种子，避免空
        
        # 2. 图谱检索 (RAG)：基于种子实体获取相关子图
        context_chunks = []
        evidence_paths = []
        
        for seed in seed_entities[:2]:  # 最多取 2 个种子实体
            # 获取种子实体的邻居（1-hop）作为上下文
            neighbors = driver.read(
                """MATCH (e:Entity {id: $seed})-[r:RELATES_TO]->(n:Entity)
                   RETURN e.id AS source, r.predicate AS predicate, n.id AS target, r.weight AS weight
                   ORDER BY r.weight DESC LIMIT 10""",
                seed=seed)
            for n in neighbors:
                context_chunks.append(f"- {n['source']} {n['predicate']} {n['target']} (权重: {n['weight']:.2f})")
                evidence_paths.append({
                    "from": n['source'],
                    "predicate": n['predicate'],
                    "to": n['target']
                })
        
        # 如果上下文不足，补充论文摘要
        if len(context_chunks) < 3:
            relevant_papers = driver.read(
                """CALL db.index.fulltext.queryNodes('paper_search', $q) YIELD node, score
                   RETURN node.title AS title, node.abstract AS abstract
                   ORDER BY score DESC LIMIT 2""",
                q=question)
            for p in relevant_papers:
                if p["abstract"]:
                    context_chunks.append(f"论文《{p['title']}》摘要: {p['abstract'][:200]}")
        
        # 3. 构造 Prompt 并调用 LLM 生成答案
        context_text = "\n".join(context_chunks) if context_chunks else "(图谱中未找到相关知识，请基于常识回答)"
        
        prompt_answer = f"""你是一个基于知识图谱的问答助手。请严格根据以下提供的知识图谱上下文回答用户问题。
如果上下文没有答案，请说"根据现有知识库，暂无相关信息"。

【知识图谱上下文】：
{context_text}

【用户问题】：{question}

【要求】：
1. 用中文回答。
2. 尽量引用上下文中的具体实体和关系。
3. 回答末尾附上"【证据路径】"，列出支撑你回答的核心关系链。

回答："""
        
        answer = llm_client.generate_response(prompt_answer, temperature=0.7)
        
        return {
            "answer": answer,
            "evidence": evidence_paths[:5],  # 返回前5条证据
            "seed_entities": seed_entities
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"问答处理失败: {str(e)}")
    finally:
        pass  # 单例连接不复用关闭；进程退出时统一释放


# ============ 实体关联抓取：点击图谱节点自动搜索 arXiv 并下载 ============


@router.post("/api/entities/{name}/fetch-related")
def entity_fetch_related(name: str, count: int = 5):
    """点击图谱实体时，自动搜索 arXiv 关联论文 5 篇并下载 PDF（仅抓取，不入库）"""
    from arxiv_fetch import fetch, download_pdf, DEFAULT_PDF_DIR

    # 0. 生成 arXiv 查询词（中文实体名翻译为英文，英文直接使用）
    from brain_kg import llm_client
    query = llm_client.translate_to_english(name)

    # 1. 搜索 arXiv
    try:
        entries = fetch(query=query, max_results=count)
        if not entries:
            return {"job_id": None, "message": f"arXiv 未找到与「{name}」相关的论文", "downloaded": 0}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"arXiv 搜索失败: {str(e)}")

    # 2. 与库中已有论文去重（已入库的 PDF 无需重复下载）
    driver = get_driver()
    existing = set()
    try:
        rows = driver.read("MATCH (p:Paper) RETURN p.source AS source")
        existing = {r["source"].replace(".pdf", "") for r in rows if r.get("source")}
    finally:
        pass  # 单例连接不复用关闭；进程退出时统一释放
    new_entries = [e for e in entries if e["arxiv_id"] not in existing]

    if not new_entries:
        return {"job_id": None, "message": f"arXiv 搜索到 {len(entries)} 篇但均已入库", "downloaded": 0}

    # 3. 下载 PDF（串行，遵循 arXiv 限速）；仅保存到数据集目录，不启动入库
    paths = []
    for entry in new_entries:
        try:
            path, _ = download_pdf(entry, DEFAULT_PDF_DIR)
            paths.append(path)
        except Exception as e:
            print(f"下载 {entry['arxiv_id']} 失败: {e}")

    if not paths:
        raise HTTPException(status_code=500, detail="所有论文下载失败")

    return {
        "job_id": None,
        "message": f"arXiv 搜索到 {len(entries)} 篇（新 {len(new_entries)} 篇），已下载 {len(paths)} 篇到数据集目录（仅抓取，未入库）",
        "downloaded": len(paths),
        "query": query,
        "query_raw": name
    }
