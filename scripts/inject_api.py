# -*- coding: utf-8 -*-
"""注入 Web API：页面 + 任务启停 + 进度查询"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 项目根（scripts 的上一级）
import time

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

import inject_service as svc

from config import web_dir

WEB_DIR = web_dir()
INJECT_HTML = os.path.join(WEB_DIR, "inject.html")

router = APIRouter()


class StartRequest(BaseModel):
    mode: str = "dataset"  # dataset / text / library / library_failed
    text: str = ""
    max_chars: int = Field(0, ge=0, description="每篇最多处理前 N 字符，0=全文")
    dry_run: bool = False
    skip_translate: bool = True


@router.get("/inject")
def inject_page():
    return FileResponse(INJECT_HTML)


@router.get("/api/inject/check")
def check():
    """注入前预检索：数据集目录 PDF 与库中已有论文比对；同时返回文献库 pending/failed 计数"""
    data = svc.check_dataset()
    try:
        pending = svc.list_pending_papers()
        data["library_pending"] = len(pending)
        data["library_pending_list"] = [
            {"source": p["source"], "title": (p.get("title") or "")[:80]} for p in pending[:50]]
    except Exception:
        data["library_pending"] = 0
        data["library_pending_list"] = []
    return data


@router.get("/api/inject/pending")
def list_pending():
    """列出文献管理库中待抽取（pending）的论文列表"""
    papers = svc.list_pending_papers()
    return {
        "count": len(papers),
        "papers": [{"source": p["source"], "title": (p.get("title") or "")[:100]} for p in papers],
    }


# ============ 自动获取（后台定时抓取 arXiv） ============
import auto_fetch_service as afs


@router.post("/api/autofetch/start")
def autofetch_start(req: dict):
    """启动后台自动获取任务：按间隔定时抓取 arXiv → 去重 → 下载 → 注入"""
    query = (req.get("query") or "").strip()
    categories = (req.get("categories") or "").strip()
    if not query and not categories:
        raise HTTPException(status_code=400, detail="请提供搜索词或分类至少一项")
    # 中文搜索词先转英文，arXiv 仅支持英文检索
    from brain_kg.llm_client import translate_to_english
    query = translate_to_english(query)
    max_results = int(req.get("max_results") or 10)
    interval_min = float(req.get("interval_min") or 60)
    if max_results < 1 or max_results > 200:
        raise HTTPException(status_code=400, detail="max_results 需在 1~200 之间")
    if interval_min < 1:
        raise HTTPException(status_code=400, detail="间隔需大于等于 1 分钟")
    job = afs.start_auto_fetch(query, categories, max_results, interval_min)
    return {"job_id": job.id}


@router.post("/api/autofetch/stop/{job_id}")
def autofetch_stop(job_id: str):
    job = afs.stop_auto_fetch(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"任务不存在: {job_id}")
    return job.to_dict()


@router.get("/api/autofetch/status/{job_id}")
def autofetch_status(job_id: str):
    job = afs.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"任务不存在: {job_id}")
    return job.to_dict()


@router.get("/api/autofetch/jobs")
def autofetch_jobs():
    return {"jobs": [j.to_dict() for j in afs.list_jobs()]}


@router.post("/api/inject/start")
def start(req: StartRequest):
    """启动注入任务：
    - mode=dataset（数据集全部 PDF）
    - mode=text（粘贴文本）
    - mode=library（从文献管理库抽取 pending 论文）
    - mode=library_failed（重试文献库中 failed 的论文）
    """
    if req.mode == "dataset":
        job = svc.start_dataset_job(req.max_chars, req.dry_run, req.skip_translate)
    elif req.mode == "text":
        if not req.text.strip():
            raise HTTPException(status_code=400, detail="文本内容为空")
        path = svc.save_upload(req.text.encode("utf-8"), f"pasted_{int(time.time())}.txt")
        job = svc.start_upload_job([path], req.max_chars, req.dry_run, req.skip_translate)
    elif req.mode == "library":
        job = svc.start_library_extract_job(req.max_chars, req.dry_run, req.skip_translate, only_failed=False)
    elif req.mode == "library_failed":
        job = svc.start_library_extract_job(req.max_chars, req.dry_run, req.skip_translate, only_failed=True)
    else:
        raise HTTPException(status_code=400, detail=f"未知模式: {req.mode}")
    return {"job_id": job.id}


@router.post("/api/inject/upload")
async def upload(max_chars: int = Form(0), dry_run: bool = Form(False),
                 skip_translate: bool = Form(True),
                 files: list[UploadFile] = File(...)):
    """上传 PDF/文本文件并注入"""
    if not files:
        raise HTTPException(status_code=400, detail="未选择文件")
    paths = []
    for f in files:
        paths.append(svc.save_upload(await f.read(), f.filename))
    job = svc.start_upload_job(paths, max_chars, dry_run, skip_translate)
    return {"job_id": job.id, "files": [os.path.basename(p) for p in paths]}


@router.post("/api/inject/stop/{job_id}")
def stop(job_id: str):
    """请求停止注入任务：当前论文处理完后中止后续论文"""
    job = svc.stop_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"任务不存在: {job_id}")
    return job.to_dict()


@router.post("/api/inject/stop-all")
def stop_all():
    """一次性停止所有 queued/running 状态的注入任务（后台暂停全部）"""
    stopped = svc.stop_all_jobs()
    return {"stopped_count": len(stopped), "jobs": [j.to_dict(log_size=4) for j in stopped]}


@router.get("/api/inject/status/{job_id}")
def status(job_id: str):
    job = svc.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"任务不存在: {job_id}")
    return job.to_dict()


@router.get("/api/inject/jobs")
def jobs():
    return {"jobs": [j.to_dict(log_size=8) for j in svc.list_jobs()]}
