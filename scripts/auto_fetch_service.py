# -*- coding: utf-8 -*-
"""自动获取后台服务：后台线程按设定间隔运行 auto_fetch 抓取（Web 端启动/停止/状态）"""
import argparse
import threading
import time
import uuid

import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 项目根（scripts 的上一级）

import auto_fetch
from arxiv_fetch import DEFAULT_META_DIR, DEFAULT_PDF_DIR

_JOBS: dict = {}
_LOCK = threading.Lock()


class AutoFetchJob:
    def __init__(self, query: str, categories: str, max_results: int, interval_min: float):
        self.id = uuid.uuid4().hex[:12]
        self.query = query
        self.categories = categories
        self.max_results = max_results
        self.interval_min = max(1.0, interval_min)
        self.status = "running"        # running / stopped
        self.runs = 0
        self.last_run = None           # 最近一次完成时间
        self.last_result = None        # 最近一轮结果描述
        self.last_new = 0              # 最近一轮新增篇数
        self.error = None
        self.started_at = time.time()
        self._stop = threading.Event()

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "query": self.query,
            "categories": self.categories,
            "max_results": self.max_results,
            "interval_min": self.interval_min,
            "status": self.status,
            "runs": self.runs,
            "last_run": self.last_run,
            "last_result": self.last_result,
            "last_new": self.last_new,
            "error": self.error,
            "started_at": self.started_at,
        }


def start_auto_fetch(query: str = "", categories: str = "", max_results: int = 10,
                     interval_min: float = 60.0) -> AutoFetchJob:
    """启动一个自动获取任务（后台线程，按 interval 分钟循环）"""
    job = AutoFetchJob(query.strip(), categories.strip(), max_results, interval_min)
    with _LOCK:
        _JOBS[job.id] = job
    threading.Thread(target=_worker, args=(job,), daemon=True).start()
    return job


def stop_auto_fetch(job_id: str):
    """停止自动获取任务"""
    with _LOCK:
        job = _JOBS.get(job_id)
    if job:
        job._stop.set()
        job.status = "stopped"
    return job


def get_job(job_id: str):
    with _LOCK:
        return _JOBS.get(job_id)


def list_jobs() -> list:
    with _LOCK:
        return sorted(_JOBS.values(), key=lambda j: j.started_at, reverse=True)


def _worker(job: AutoFetchJob):
    """循环执行一轮 auto_fetch.run_once，间隔 interval_min 分钟"""
    ns = argparse.Namespace(
        query=job.query or None,
        categories=job.categories or None,
        since_hours=0,               # 不限制时间，靠去重跳过已注入
        max_results=job.max_results,
        sort_by="submittedDate",
        tag="",
        meta_dir=DEFAULT_META_DIR,
        download_dir=DEFAULT_PDF_DIR,
        dry_run=False,
        loop=False,
        interval=0,
        max_chars=0,
        no_skip_translate=False,
    )
    while not job._stop.is_set():
        try:
            n = auto_fetch.run_once(ns)
            job.last_new = n
            job.last_result = f"本轮处理 {n} 篇新论文"
        except Exception as e:
            job.error = f"{type(e).__name__}: {e}"
            job.last_result = f"本轮失败: {job.error}"
        job.runs += 1
        job.last_run = time.time()
        job._stop.wait(job.interval_min * 60)
