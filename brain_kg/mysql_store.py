# -*- coding: utf-8 -*-
"""MySQL 图谱镜像存储：Node / Edge / Traversal / Index 四类数据 + 后台检索。

- kg_node      实体节点镜像（id/type/description/embedding）
- kg_edge      关系边镜像（source/predicate/target/weight/paper_source/daily_freq）
- kg_traversal 认知游走/遍历历史记录（seed/mode/steps/path）
- kg_index     检索倒排索引（分词 term -> node_id，中文 bigram + 英文单词）

Neo4j 仍是主存储，本模块作为检索副本：Node/Edge 全量同步自 Neo4j，
Traversal 在每次游走时直接写入，Index 在同步时重建。
"""
import os
import pickle
import re
import sys
import threading
import time
from typing import Callable, Optional

# 收编库目录（pymysql 等纯 Python 依赖装在这里，避免污染 conda 环境）。
# 打包后（frozen）pymysql 已由 PyInstaller 收集进 exe，无需插入 pylib。
_LIB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pylib")
if not getattr(sys, "frozen", False) and _LIB not in sys.path and os.path.isdir(_LIB):
    sys.path.insert(0, _LIB)

import pymysql
from pymysql.cursors import DictCursor

from config import Config

_WORD_RE = re.compile(r"[A-Za-z0-9]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

DDL = [
    """CREATE TABLE IF NOT EXISTS kg_node (
         id VARCHAR(767) NOT NULL PRIMARY KEY,
         type VARCHAR(100) DEFAULT '',
         description TEXT,
         embedding MEDIUMBLOB,
         is_novel TINYINT DEFAULT 0,
         node_type VARCHAR(20) DEFAULT 'entity',   -- entity / formula
         latex TEXT,                               -- Formula 节点 LaTeX 源码
         math_kind VARCHAR(40) DEFAULT '',         -- formula/theorem/lemma/corollary/...
         page INT DEFAULT NULL,                    -- 公式在论文中的页码（1-indexed）
         updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
       ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS kg_edge (
         id BIGINT AUTO_INCREMENT PRIMARY KEY,
         source VARCHAR(767) NOT NULL,
         predicate VARCHAR(200) NOT NULL,
         target VARCHAR(767) NOT NULL,
         weight DOUBLE DEFAULT 0,
         paper_source VARCHAR(500) DEFAULT '',
         daily_freq INT DEFAULT 0,
         UNIQUE KEY uk_edge (source(191), predicate(100), target(191), paper_source(191)),
         KEY idx_source (source(191)),
         KEY idx_target (target(191)),
         KEY idx_predicate (predicate(100))
       ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS kg_traversal (
         id BIGINT AUTO_INCREMENT PRIMARY KEY,
         seed_entity VARCHAR(767) NOT NULL,
         mode VARCHAR(20) DEFAULT '',
         steps INT DEFAULT 0,
         path TEXT,
         created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
         KEY idx_seed (seed_entity(191)),
         KEY idx_created (created_at)
       ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS kg_index (
         id BIGINT AUTO_INCREMENT PRIMARY KEY,
         term VARCHAR(100) NOT NULL,
         node_id VARCHAR(767) NOT NULL,
         freq INT DEFAULT 1,
         UNIQUE KEY uk_term_node (term, node_id(191)),
         KEY idx_node (node_id(191))
       ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
]

# MySQL 列长上限（utf8mb4 下 VARCHAR(767) 可作主键），超长实体名截断并加哈希保证唯一
_ID_MAX = 760


def safe_id(v) -> str:
    import hashlib
    s = str(v or "")
    if len(s) <= _ID_MAX:
        return s
    return s[:_ID_MAX] + "#" + hashlib.md5(s.encode("utf-8")).hexdigest()[:8]


def tokenize(text: str) -> set:
    """轻量中英文分词：英文按单词（小写），中文按 bigram，用于倒排索引与检索。"""
    terms = set()
    for w in _WORD_RE.findall(text or ""):
        w = w.lower()
        if len(w) >= 2:
            terms.add(w)
    cjk = "".join(_CJK_RE.findall(text or ""))
    for i in range(len(cjk) - 1):
        terms.add(cjk[i:i + 2])
    return terms


class MySQLStore:
    def __init__(self, host: str = None, port: int = None, user: str = None,
                 password: str = None, database: str = None):
        self.cfg = dict(
            host=host or Config.MYSQL_HOST,
            port=port or Config.MYSQL_PORT,
            user=user or Config.MYSQL_USER,
            password=password or Config.MYSQL_PASSWORD,
            database=database or Config.MYSQL_DB,
        )
        self.sync_status = {
            "state": "idle",            # idle / running / done / error
            "nodes": 0, "edges": 0, "terms": 0,
            "started_at": None, "finished_at": None, "message": "",
        }
        self._sync_lock = threading.Lock()
        self._ensure_db()

    # ---------- 连接 ----------
    def _connect(self, database: bool = True):
        kwargs = dict(self.cfg)
        if not database:
            kwargs.pop("database", None)
        return pymysql.connect(charset="utf8mb4", cursorclass=DictCursor,
                               autocommit=False, connect_timeout=5, **kwargs)

    def _ensure_db(self):
        """创建数据库与表结构（幂等）。"""
        conn = self._connect(database=False)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"CREATE DATABASE IF NOT EXISTS `{self.cfg['database']}` "
                    "DEFAULT CHARACTER SET utf8mb4")
            conn.commit()
        finally:
            conn.close()
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                for ddl in DDL:
                    cur.execute(ddl)
                # 旧表结构升级：实体名可能超过 500（长公式/长文本），统一扩到 767
                for alter in (
                    "ALTER TABLE kg_node MODIFY id VARCHAR(767) NOT NULL",
                    "ALTER TABLE kg_edge MODIFY source VARCHAR(767) NOT NULL",
                    "ALTER TABLE kg_edge MODIFY target VARCHAR(767) NOT NULL",
                    "ALTER TABLE kg_traversal MODIFY seed_entity VARCHAR(767) NOT NULL",
                    # kg_index 旧主键 (term, node_id) 全列超 3072 字节限制：
                    # 改为自增主键 + (term, node_id(191)) 前缀唯一键，node_id 保留 767 便于 JOIN kg_node
                    "ALTER TABLE kg_index DROP PRIMARY KEY, "
                    "ADD COLUMN id BIGINT AUTO_INCREMENT PRIMARY KEY, "
                    "ADD UNIQUE KEY uk_term_node (term, node_id(191)), "
                    "MODIFY node_id VARCHAR(767) NOT NULL",
                    # 公式图谱扩展：kg_node 增加 node_type/latex/math_kind/page 列（旧表无）
                    "ALTER TABLE kg_node ADD COLUMN node_type VARCHAR(20) DEFAULT 'entity'",
                    "ALTER TABLE kg_node ADD COLUMN latex TEXT",
                    "ALTER TABLE kg_node ADD COLUMN math_kind VARCHAR(40) DEFAULT ''",
                    "ALTER TABLE kg_node ADD COLUMN page INT DEFAULT NULL",
                ):
                    try:
                        cur.execute(alter)
                    except Exception:
                        pass  # 表不存在或已是最新时忽略
                # 节点 id/type/描述 全文索引（MySQL 8 的 CREATE INDEX 不支持 IF NOT EXISTS，需先检查）
                cur.execute(
                    "SELECT COUNT(*) AS c FROM information_schema.statistics "
                    "WHERE table_schema=%s AND table_name='kg_node' AND index_name='ftx_node_text'",
                    (self.cfg["database"],))
                if cur.fetchone()["c"] == 0:
                    cur.execute(
                        "CREATE FULLTEXT INDEX ftx_node_text ON kg_node(id, type, description) "
                        "WITH PARSER ngram")
            conn.commit()
        finally:
            conn.close()

    def ping(self) -> bool:
        try:
            conn = self._connect()
            conn.close()
            return True
        except Exception:
            return False

    # ---------- 同步：Neo4j -> MySQL ----------
    def sync_from_neo4j(self, driver, progress: Optional[Callable[[str], None]] = None):
        """全量同步 Node/Edge 并从节点构建倒排索引。建议在后台线程调用。"""
        def log(msg):
            print(f"[MySQL同步] {msg}")
            if progress:
                progress(msg)

        with self._sync_lock:
            if self.sync_status["state"] == "running":
                return self.sync_status
            self.sync_status.update(state="running", started_at=time.time(),
                                    nodes=0, edges=0, terms=0, message="开始同步")
        try:
            t0 = time.time()
            log("开始从 Neo4j 全量同步 Node/Edge...")

            conn = self._connect()
            try:
                # --- 1. 节点（Entity + Formula 统一镜像，node_type 区分）---
                conn.cursor().execute("TRUNCATE TABLE kg_node")
                conn.commit()
                node_rows, skip = [], 0
                while True:
                    batch = driver.read(
                        "MATCH (n) WHERE n:Entity OR n:Formula "
                        "RETURN n.id AS id, coalesce(n.type,'') AS type, "
                        "coalesce(n.description,'') AS description, n.embedding AS emb, "
                        "n.latex AS latex, coalesce(n.kind,'') AS kind, n.page AS page, "
                        "CASE WHEN n:Formula THEN 'formula' ELSE 'entity' END AS nt "
                        "SKIP $skip LIMIT $size", skip=skip, size=1000)
                    if not batch:
                        break
                    for r in batch:
                        emb = None
                        if r.get("emb"):
                            try:
                                emb = pickle.dumps(list(r["emb"]))
                            except Exception:
                                emb = None
                        node_rows.append((safe_id(r["id"]), r.get("type") or "", r.get("description") or "",
                                          emb, r.get("nt") or "entity", r.get("latex"),
                                          r.get("kind") or "", r.get("page")))
                    skip += len(batch)
                    if len(batch) < 1000:
                        break
                with conn.cursor() as cur:
                    cur.executemany(
                        "REPLACE INTO kg_node (id, type, description, embedding, node_type, latex, math_kind, page) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)", node_rows)
                conn.commit()
                self.sync_status["nodes"] = len(node_rows)
                log(f"节点 {len(node_rows)} 个")

                # --- 2. 边（含 RELATES_TO 实体关系 + 公式间 DERIVES_FROM/... + REFERENCES 概念连接）---
                conn.cursor().execute("TRUNCATE TABLE kg_edge")
                conn.commit()
                edge_rows, skip = [], 0
                while True:
                    batch = driver.read(
                        "MATCH (a)-[r]->(b) WHERE (a:Entity OR a:Formula) AND (b:Entity OR b:Formula) "
                        "RETURN a.id AS src, coalesce(r.predicate, type(r)) AS pred, b.id AS tgt, "
                        "coalesce(r.weight,0) AS w, coalesce(r.source,'') AS src_paper, "
                        "coalesce(r.daily_freq,0) AS freq "
                        "SKIP $skip LIMIT $size", skip=skip, size=1000)
                    if not batch:
                        break
                    for r in batch:
                        edge_rows.append((safe_id(r["src"]), r.get("pred") or "关联", safe_id(r["tgt"]),
                                          float(r.get("w") or 0), r.get("src_paper") or "",
                                          int(r.get("freq") or 0)))
                    skip += len(batch)
                    if len(batch) < 1000:
                        break
                with conn.cursor() as cur:
                    cur.executemany(
                        "INSERT IGNORE INTO kg_edge (source, predicate, target, weight, paper_source, daily_freq) "
                        "VALUES (%s,%s,%s,%s,%s,%s)", edge_rows)
                conn.commit()
                self.sync_status["edges"] = len(edge_rows)
                log(f"边 {len(edge_rows)} 条")

                # --- 3. 倒排索引（基于节点 id 分词） ---
                conn.cursor().execute("TRUNCATE TABLE kg_index")
                conn.commit()
                idx_rows, batch_terms = [], []
                with conn.cursor() as cur:
                    cur.execute("SELECT id FROM kg_node")
                    all_ids = [r["id"] for r in cur.fetchall()]
                for nid in all_ids:
                    for term in tokenize(nid):
                        batch_terms.append((term, nid))
                    if len(batch_terms) >= 2000:
                        idx_rows.extend(batch_terms); batch_terms = []
                idx_rows.extend(batch_terms)
                with conn.cursor() as cur:
                    cur.executemany(
                        "INSERT IGNORE INTO kg_index (term, node_id, freq) VALUES (%s,%s,1)",
                        idx_rows)
                conn.commit()
                self.sync_status["terms"] = len(idx_rows)
                log(f"倒排索引 {len(idx_rows)} 条")
            finally:
                conn.close()

            self.sync_status.update(state="done", finished_at=time.time(),
                                    message=f"完成，耗时 {time.time()-t0:.1f}s")
            log(f"同步完成，耗时 {time.time()-t0:.1f}s")
        except Exception as e:
            self.sync_status.update(state="error", message=str(e))
            log(f"同步失败: {e}")
        return self.sync_status

    # ---------- 后台同步 ----------
    def start_background_sync(self, driver) -> dict:
        """后台线程执行同步；同步结束后关闭传入的 driver（由调用方为同步专门创建）。"""
        def _run():
            try:
                self.sync_from_neo4j(driver)
            finally:
                driver.close()
        threading.Thread(target=_run, daemon=True).start()
        return self.sync_status

    # ---------- 检索 ----------
    def search_nodes(self, q: str, limit: int = 20, type_filter: str = ""):
        """后台检索节点：倒排命中 + 全文/模糊兜底，合并排序。"""
        q = (q or "").strip()
        if not q:
            return []
        terms = tokenize(q)
        scores: dict = {}
        conn = self._connect()
        try:
            # 1. 倒排索引命中（按词频排序）
            if terms:
                with conn.cursor() as cur:
                    placeholders = ",".join(["%s"] * len(terms))
                    sql = (f"SELECT node_id, SUM(freq) AS s FROM kg_index "
                           f"WHERE term IN ({placeholders}) GROUP BY node_id "
                           "ORDER BY s DESC LIMIT %s")
                    cur.execute(sql, list(terms) + [limit * 4])
                    for r in cur.fetchall():
                        scores[r["node_id"]] = scores.get(r["node_id"], 0) + r["s"]

            # 2. 全文索引（id/type/description）
            with conn.cursor() as cur:
                try:
                    cur.execute(
                        "SELECT id FROM kg_node WHERE MATCH(id, type, description) AGAINST (%s IN NATURAL LANGUAGE MODE) LIMIT %s",
                        (q, limit))
                    for r in cur.fetchall():
                        scores[r["id"]] = scores.get(r["id"], 0) + 3
                except pymysql.err.OperationalError:
                    pass  # 全文索引不可用时跳过

            # 3. LIKE 兜底（前缀/包含匹配）
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id FROM kg_node WHERE id LIKE %s LIMIT %s",
                    (f"%{q}%", limit))
                for r in cur.fetchall():
                    scores[r["id"]] = scores.get(r["id"], 0) + 2

            ids = [i for i, _ in sorted(scores.items(), key=lambda kv: -kv[1])[:limit]]
            rows = self._nodes_with_degree(ids, conn)
            if type_filter:
                rows = [r for r in rows if (r.get("type") or "") == type_filter]
            return rows
        finally:
            conn.close()

    def _nodes_with_degree(self, ids: list, conn=None):
        if not ids:
            return []
        own_conn = conn is None
        if own_conn:
            conn = self._connect()
        try:
            placeholders = ",".join(["%s"] * len(ids))
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT n.id, n.type, n.description, "
                    f"(SELECT COUNT(*) FROM kg_edge e WHERE e.source = n.id OR e.target = n.id) AS degree "
                    f"FROM kg_node n WHERE n.id IN ({placeholders})", ids)
                rows = cur.fetchall()
            order = {i: k for k, i in enumerate(ids)}
            rows.sort(key=lambda r: order.get(r["id"], 999))
            return rows
        finally:
            if own_conn:
                conn.close()

    def search_edges(self, q: str = "", entity: str = "", predicate: str = "", limit: int = 50):
        """按谓词/实体/关键词检索边（q 对谓词与两端实体做宽松匹配）。"""
        conn = self._connect()
        try:
            where, params = [], []
            if predicate:
                where.append("e.predicate LIKE %s")
                params.append(f"%{predicate}%")
            if entity:
                where.append("(e.source = %s OR e.target = %s)")
                params.extend([entity, entity])
            if q:
                where.append("(e.predicate LIKE %s OR e.source LIKE %s OR e.target LIKE %s)")
                params.extend([f"%{q}%", f"%{q}%", f"%{q}%"])
            sql = "SELECT e.source, e.predicate, e.target, e.weight, e.paper_source, e.daily_freq FROM kg_edge e"
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += " ORDER BY e.weight DESC LIMIT %s"
            params.append(limit)
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchall()
        finally:
            conn.close()

    def find_path(self, start: str, end: str, max_hops: int = 4):
        """基于 MySQL 边的 BFS 最短路径检索（纯后台计算）。"""
        max_hops = max(1, min(8, max_hops))
        conn = self._connect()
        try:
            # 校验端点存在
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS c FROM kg_node WHERE id = %s", (start,))
                if cur.fetchone()["c"] == 0:
                    return {"found": False, "reason": f"起点不存在: {start}"}
                cur.execute("SELECT COUNT(*) AS c FROM kg_node WHERE id = %s", (end,))
                if cur.fetchone()["c"] == 0:
                    return {"found": False, "reason": f"终点不存在: {end}"}

            parent = {start: None}
            frontier = [start]
            for _ in range(max_hops):
                if end in parent:
                    break
                placeholders = ",".join(["%s"] * len(frontier))
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT source, predicate, target FROM kg_edge "
                        f"WHERE source IN ({placeholders})", frontier)
                    rows = cur.fetchall()
                next_nodes = set()
                for r in rows:
                    if r["target"] not in parent:
                        parent[r["target"]] = (r["source"], r["predicate"])
                        next_nodes.add(r["target"])
                frontier = list(next_nodes)
                if not frontier:
                    break
            if end not in parent:
                return {"found": False, "reason": f"{max_hops} 跳内未找到可达路径"}
            path, cur_id = [], end
            while cur_id is not None:
                node = parent[cur_id]
                if node is None:
                    path.append({"entity": cur_id, "predicate": None})
                    break
                src, pred = node
                path.append({"entity": cur_id, "predicate": pred})
                cur_id = src
            path.reverse()
            return {"found": True, "hops": len(path) - 1, "path": path}
        finally:
            conn.close()

    # ---------- Traversal 游走记录 ----------
    def add_traversal(self, seed_entity: str, mode: str, steps: int, path: list):
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO kg_traversal (seed_entity, mode, steps, path) VALUES (%s,%s,%s,%s)",
                    (safe_id(seed_entity), mode, int(steps), " -> ".join(str(x) for x in (path or []))))
            conn.commit()
        finally:
            conn.close()

    def list_traversals(self, limit: int = 20):
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, seed_entity, mode, steps, path, created_at "
                    "FROM kg_traversal ORDER BY id DESC LIMIT %s", (limit,))
                return cur.fetchall()
        finally:
            conn.close()

    def stats(self) -> dict:
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS c FROM kg_node")
                nodes = cur.fetchone()["c"]
                cur.execute("SELECT COUNT(*) AS c FROM kg_edge")
                edges = cur.fetchone()["c"]
                cur.execute("SELECT COUNT(*) AS c FROM kg_index")
                terms = cur.fetchone()["c"]
                cur.execute("SELECT COUNT(*) AS c FROM kg_traversal")
                traversals = cur.fetchone()["c"]
            return {
                "mysql_ok": True,
                "nodes": nodes, "edges": edges,
                "index_terms": terms, "traversals": traversals,
                "sync": dict(self.sync_status),
            }
        finally:
            conn.close()


# 模块级单例（lazy）
_store: Optional[MySQLStore] = None
_store_lock = threading.Lock()


def get_store() -> MySQLStore:
    """获取全局 MySQL 镜像存储单例。"""
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = MySQLStore()
    return _store
