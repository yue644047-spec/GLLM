# -*- coding: utf-8 -*-
"""注入后台任务服务：线程运行注入管线，Web 端轮询任务状态/进度"""
import glob
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 项目根（scripts 的上一级）
import threading
import time
import uuid
from collections import deque

from brain_kg.brain_graph import Neo4jBrainCognitiveGraph
from brain_kg.neo4j_driver import Neo4jDriver
from config import Config, data_root
from inject_pdfs import DEFAULT_DIR, process_paper

UPLOAD_DIR = os.path.join(data_root(), "uploads")

_JOBS: dict = {}  # job_id -> InjectionJob

# 进程级单例连接：避免每次请求新建连接（重复执行 _init_db DDL 检查，~2s 开销）
_DRIVER = None

# 归一化防并发锁：同一时间只允许一个自动归一化任务在跑（多个注入任务可能同时完成）
_NORMALIZE_LOCK = threading.Lock()

def _get_driver():
    global _DRIVER
    if _DRIVER is None:
        _DRIVER = Neo4jDriver(uri=Config.NEO4J_URI, user=Config.NEO4J_USER, password=Config.NEO4J_PASSWORD)
    return _DRIVER


class InjectionJob:
    def __init__(self, kind: str, name: str):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.name = name
        self.status = "queued"          # queued / running / done / failed / stopped
        self.phase = "排队中"
        self.progress = 0.0
        self.log = deque(maxlen=500)
        self.result = None
        self.error = None
        self.stop_requested = False
        self.created_at = time.time()

    def report(self, msg, pct=None):
        """注入管线回调：更新进度与日志"""
        if pct is not None:
            self.progress = round(min(100.0, pct * 100), 1)
        line = str(msg).strip()
        if line:
            self.phase = line.rstrip()
        self.log.append(f"[{time.strftime('%H:%M:%S')}] {line}")

    def to_dict(self, log_size: int = 200) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "name": self.name,
            "status": self.status,
            "phase": self.phase,
            "progress": self.progress,
            "log": list(self.log)[-log_size:],
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
        }


def check_paper_exists(driver, source: str) -> dict:
    """检索库中是否已有该论文（按 source 文件名），返回是否存在及其实体/关系数"""
    exists = driver.read(
        "MATCH (p:Paper {source: $source}) RETURN p.source AS source LIMIT 1",
        source=source)
    if not exists:
        return {"exists": False, "entities": 0, "relations": 0}
    counts = driver.read(
        """MATCH (p:Paper {source: $source})
           OPTIONAL MATCH (p)-[:CONTAINS]->(e:Entity)
           OPTIONAL MATCH ()-[r:RELATES_TO {source: $source}]->()
           RETURN count(DISTINCT e) AS entities, count(DISTINCT r) AS relations""",
        source=source)
    return {"exists": True, **counts[0]}


def list_existing_papers() -> list:
    """列出库中已注入的论文（source/标题/实体数/关系数/抽取状态），供注入前预检索"""
    driver = _get_driver()
    rows = driver.read(
        "MATCH (p:Paper) RETURN p.source AS source, p.title AS title, "
        "coalesce(p.extracted_status, 'unknown') AS extracted_status, "
        "p.ingested_at AS ingested_at, p.extracted_at AS extracted_at")
    # 实体/关系计数一次性聚合（避免对每篇论文全图扫描 RELATES_TO）
    ec_map = {x["source"]: x["ec"] for x in driver.read(
        "MATCH (p:Paper)-[:CONTAINS]->(e:Entity) RETURN p.source AS source, count(e) AS ec")}
    rc_map = {x["source"]: x["rc"] for x in driver.read(
        "MATCH ()-[r:RELATES_TO]->() RETURN r.source AS source, count(r) AS rc")}
    for r in rows:
        r["entities"] = ec_map.get(r["source"], 0)
        r["relations"] = rc_map.get(r["source"], 0)
        # 无 extracted_status 但有实体/关系的旧数据 → 视为 done
        if (r.get("extracted_status") in (None, "", "unknown")) and (r["entities"] > 0 or r["relations"] > 0):
            r["extracted_status"] = "done"
    rows.sort(key=lambda r: (0 if r.get("extracted_status") == "pending" else 1,
                             -(r.get("ingested_at") or 0) if r.get("ingested_at") else 0,
                             -r["entities"]))
    return rows


def list_pending_papers() -> list:
    """从文献管理库扫描待抽取论文（extracted_status=pending），返回 [{'source','title','pdf_path'}]"""
    import glob as _glob
    driver = _get_driver()
    rows = driver.read(
        "MATCH (p:Paper) WHERE coalesce(p.extracted_status, '') = 'pending' "
        "RETURN p.source AS source, p.title AS title ORDER BY coalesce(p.ingested_at, 0) ASC")
    # 拼接磁盘路径
    pending = []
    for r in rows:
        src = r["source"]
        # 在 DEFAULT_DIR 或 UPLOAD_DIR 中查找实际文件
        candidates = [
            os.path.join(DEFAULT_DIR, src),
            os.path.join(UPLOAD_DIR, src),
        ]
        pdf_path = next((p for p in candidates if os.path.exists(p)), None)
        if pdf_path:
            pending.append({"source": src, "title": r.get("title") or src, "pdf_path": pdf_path})
        else:
            # 在所有 PDF 目录中模糊查找（文件名匹配即可）
            for d in (DEFAULT_DIR, UPLOAD_DIR):
                for p in _glob.glob(os.path.join(d, "*.pdf")):
                    if os.path.basename(p) == src:
                        pending.append({"source": src, "title": r.get("title") or src, "pdf_path": p})
                        break
                else:
                    continue
                break
    return pending


def check_dataset() -> dict:
    """预检索：数据集目录中的 PDF 与库中已有论文比对，返回待注入/已存在清单"""
    pdfs = sorted(glob.glob(os.path.join(DEFAULT_DIR, "*.pdf")))
    names = [os.path.basename(p) for p in pdfs]
    existing = list_existing_papers()
    existing_sources = {e["source"] for e in existing}
    return {
        "total": len(names),
        "new_files": [n for n in names if n not in existing_sources],
        "existing_files": [n for n in names if n in existing_sources],
        "existing_papers": existing,
    }


def _run_job(job: InjectionJob, paths: list, max_chars: int, dry_run: bool, skip_translate: bool):
    job.status = "running"
    driver = Neo4jDriver(uri=Config.NEO4J_URI, user=Config.NEO4J_USER, password=Config.NEO4J_PASSWORD)
    graph = Neo4jBrainCognitiveGraph(driver)
    graph._update_global_stats_from_db()
    job.report(f"注入前统计: {graph.stats()}")
    try:
        # ---- 预检索：跳过库中已存在的论文（按文件名 source 去重） ----
        job.report("🔍 检索库中已有数据...")
        pending, skipped = [], []
        for p in paths:
            name = os.path.basename(p)
            info = check_paper_exists(driver, name)
            if info["exists"]:
                skipped.append({"file": name, **info})
                job.report(f"⏭️ 跳过（已存在）: {name}（{info['entities']} 实体 / {info['relations']} 关系）")
            else:
                pending.append(p)
        if not pending:
            job.report(f"⚠️ 全部 {len(skipped)} 篇论文均已存在于知识库，无需注入")
            job.status = "done"
            job.result = {"per_file": [], "skipped_existing": skipped, "skipped_count": len(skipped)}
            # 若此前有任务因本任务仍在排队而延后了归一化，这里作为最后完成者补触发
            if not dry_run:
                _maybe_auto_normalize(job, has_new=False)
            return
        job.report(f"待处理 {len(pending)} 篇，跳过已存在 {len(skipped)} 篇")

        from inject import store_paper_metadata
        results = []
        total = len(pending)
        for idx, p in enumerate(pending):
            if job.stop_requested:
                job.report("⏹ 已收到停止请求，中止后续注入")
                break
            name = os.path.basename(p)
            job.phase = name
            try:
                r = process_paper(p, driver, max_chars, dry_run, skip_translate,
                                  report=job.report, base_pct=idx / total, pct_span=1.0 / total)
                results.append(r)
                if not dry_run:
                    # 成功 → 标记 extracted_status=done
                    meta = {"source": name}
                    store_paper_metadata(driver, meta, extracted_status="done")
                job.report(f"完成: {r}")
            except Exception as ex:
                err = f"{type(ex).__name__}: {ex}"
                results.append({"file": name, "error": err})
                if not dry_run:
                    store_paper_metadata(driver, {"source": name}, extracted_status="failed")
                job.report(f"❌ {name} 处理失败: {err}")
        job.result = {"per_file": results, "skipped_existing": skipped, "skipped_count": len(skipped)}
        if job.stop_requested:
            job.status = "stopped"
            job.result["stopped"] = True
            job.report(f"⏹ 已停止：完成 {len(results)}/{len(pending)} 篇")
        else:
            if not dry_run:
                job.result["stats"] = graph.stats()
                # 入库完成 → 自动实体归一化（异步，不阻塞任务收尾）。
                # 归一化统一延后到全部抽取任务完成后执行一次，避免每个任务收尾都 O(n²) 全库扫描
                ok = [r for r in results if not r.get("error")]
                if ok:
                    _maybe_auto_normalize(job, has_new=True)
                else:
                    job.report("⚠️ 无成功入库的论文，跳过自动归一化")
            job.status = "done"
    except Exception as e:
        job.error = f"{type(e).__name__}: {e}"
        job.status = "failed"
    finally:
        job.progress = 100.0
        driver.close()


def _auto_normalize(job: InjectionJob):
    """入库完成后自动实体归一化：合并同义实体节点（>=0.85），建立 ALIAS 边（>=0.72）。

    在独立线程中执行（不阻塞注入任务完成），用 _NORMALIZE_LOCK 防并发：
    同一时间只允许一个归一化任务运行，已排队时直接跳过（避免重复全库扫描）。
    """
    if not _NORMALIZE_LOCK.acquire(blocking=False):
        job.report("⏭️ 已有归一化任务在运行，本次跳过（新实体将在下次注入后自动归一化）")
        return

    def _run():
        try:
            from brain_kg.entity_align import normalize_all_entities
            driver = _get_driver()
            job.report("🔗 入库完成，自动执行实体归一化...")
            result = normalize_all_entities(driver, dry_run=False)
            job.report(
                f"🔗 实体归一化完成: 合并 {result.get('merged_pairs', 0)} 对 / "
                f"ALIAS {result.get('alias_pairs', 0)} 条 / 过滤噪声 {result.get('skipped_noise', 0)} 个")
            job.result = dict(job.result or {})
            job.result["normalize"] = result
            # 清空 TTL 缓存 + 触发 MySQL 镜像重同步（复用 brain_api 的同步逻辑）
            try:
                from brain_api import _cache_store
                _cache_store.clear()
            except Exception:
                pass
            try:
                from brain_kg.mysql_store import get_store
                mysql = get_store()
                if mysql.ping():
                    sync_driver = Neo4jDriver(uri=Config.NEO4J_URI, user=Config.NEO4J_USER,
                                              password=Config.NEO4J_PASSWORD)
                    mysql.start_background_sync(sync_driver)
            except Exception as e:
                print(f"[auto_normalize] MySQL 重同步失败: {e}")
        except Exception as e:
            job.report(f"❌ 自动归一化失败: {e}")
            import traceback; traceback.print_exc()
        finally:
            _NORMALIZE_LOCK.release()

    threading.Thread(target=_run, daemon=True).start()


# 归一化延后标志：有任务因其他任务仍在运行而推迟了归一化，
# 由最后完成的任务触发一次全库归一化（避免每个任务收尾都跑 O(n²) 全库扫描）
_NORMALIZE_DEFERRED = threading.Event()


def _has_active_inject_jobs(exclude: str = None) -> bool:
    """是否存在仍在排队/运行中的注入任务（用于决定归一化是否延后）"""
    return any(j.id != exclude and j.status in ("queued", "running") for j in _JOBS.values())


def _maybe_auto_normalize(job: InjectionJob, has_new: bool):
    """全部论文抽取完成后统一执行一次实体归一化。

    - 若仍有其他注入任务在排队/运行 → 置延后标志并跳过（由最后完成的任务触发）；
    - 若没有其他任务，且本次有新增入库或存在延后请求 → 真正执行一次全库归一化。
    """
    if _has_active_inject_jobs(exclude=job.id):
        _NORMALIZE_DEFERRED.set()
        job.report("⏭️ 仍有抽取任务运行中，实体归一化延后到全部论文抽取完成后执行")
        return
    if _NORMALIZE_DEFERRED.is_set() or has_new:
        _NORMALIZE_DEFERRED.clear()
        _auto_normalize(job)


def stop_job(job_id: str):
    """请求停止注入任务：设置停止标志，当前论文处理完后中止后续"""
    job = _JOBS.get(job_id)
    if not job:
        return None
    if job.status == "queued":
        job.status = "stopped"
        job.report("⏹ 排队中已取消")
    elif job.status == "running":
        job.stop_requested = True
        job.phase = "⏹ 停止中..."
    return job


def stop_all_jobs() -> list:
    """一次性停止所有 queued/running 状态的任务（后台暂停全部）。
    返回被停止的任务列表（含已请求停止的），供前端刷新状态。"""
    stopped = []
    for job in _JOBS.values():
        if job.status in ("queued", "running"):
            stop_job(job.id)
            stopped.append(job)
    return stopped


def save_upload(data: bytes, filename: str) -> str:
    """保存上传内容（PDF/文本）到本地并返回路径"""
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    path = os.path.join(UPLOAD_DIR, filename)
    with open(path, "wb") as f:
        f.write(data)
    return path


def start_dataset_job(max_chars: int = 0, dry_run: bool = False,
                      skip_translate: bool = True, papers: list = None) -> InjectionJob:
    """全数据注入：数据集目录全部 PDF（或指定 papers）"""
    pdfs = papers or sorted(glob.glob(os.path.join(DEFAULT_DIR, "*.pdf")))
    if not pdfs:
        raise ValueError(f"数据集目录中未找到 PDF: {DEFAULT_DIR}")
    job = InjectionJob("dataset", f"数据集注入（{len(pdfs)} 篇）")
    _JOBS[job.id] = job
    threading.Thread(target=_run_job, args=(job, pdfs, max_chars, dry_run, skip_translate),
                     daemon=True).start()
    return job


def start_upload_job(paths: list, max_chars: int = 0, dry_run: bool = False,
                     skip_translate: bool = True) -> InjectionJob:
    """上传文件/文本注入"""
    if not paths:
        raise ValueError("未提供任何文件")
    job = InjectionJob("upload", f"上传注入（{len(paths)} 个文件）")
    _JOBS[job.id] = job
    threading.Thread(target=_run_job, args=(job, paths, max_chars, dry_run, skip_translate),
                     daemon=True).start()
    return job


def start_library_extract_job(max_chars: int = 0, dry_run: bool = False,
                              skip_translate: bool = True, only_failed: bool = False) -> InjectionJob:
    """**第二阶段：从文献管理库抽取 pending/failed 论文**

    扫描 Neo4j 中 extracted_status=pending（或 failed）的 Paper 节点，
    调用 process_paper 执行翻译→抽取→写入图谱，完成后更新 extracted_status=done。
    """
    if only_failed:
        driver = _get_driver()
        rows = driver.read(
            "MATCH (p:Paper) WHERE coalesce(p.extracted_status, '') = 'failed' "
            "RETURN p.source AS source, p.title AS title")
        import glob as _glob
        pending = []
        for r in rows:
            src = r["source"]
            for d in (DEFAULT_DIR, UPLOAD_DIR):
                found = None
                for p in _glob.glob(os.path.join(d, "*.pdf")):
                    if os.path.basename(p) == src:
                        found = p
                        break
                if found:
                    pending.append({"source": src, "title": r.get("title") or src, "pdf_path": found})
                    break
    else:
        pending = list_pending_papers()
    paths = [p["pdf_path"] for p in pending]
    if not paths:
        raise ValueError("文献管理库中没有待抽取的论文（无 pending/failed 状态条目）")
    kind = "library_extract" + ("_failed" if only_failed else "")
    name = f"文献库抽取（{'失败重试' if only_failed else '待抽取'} {len(paths)} 篇）"
    job = InjectionJob(kind, name)
    _JOBS[job.id] = job
    threading.Thread(target=_run_job, args=(job, paths, max_chars, dry_run, skip_translate),
                     daemon=True).start()
    return job


def get_job(job_id: str):
    return _JOBS.get(job_id)


def list_jobs() -> list:
    return sorted(_JOBS.values(), key=lambda j: j.created_at, reverse=True)
