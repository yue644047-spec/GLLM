# -*- coding: utf-8 -*-
"""知识大脑 · 文献知识库微服务 (FastAPI)

启动: uvicorn main:app --host 0.0.0.0 --port 8101

说明：本仓库为文献知识库版本。类脑认知引擎（认知游走/STDP/睡眠重放等
接口 /api/interact、/api/walk、/api/sleep）为私有模块，未包含在此仓库中。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 项目根

# Windows 控制台默认 GBK 无法打印 emoji（✅/⚠️），统一强制 UTF-8 输出，避免启动即崩溃
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse

from brain_kg.neo4j_driver import Neo4jDriver
from config import Config
from brain_api import router as brain_router
from inject_api import router as inject_router

# 全局驱动，由 lifespan 创建/释放
driver: Optional[Neo4jDriver] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global driver
    driver = Neo4jDriver(uri=Config.NEO4J_URI, user=Config.NEO4J_USER,
                         password=Config.NEO4J_PASSWORD)
    if not driver.ping():
        raise RuntimeError(f"无法连接 Neo4j: {Config.NEO4J_URI} (user={Config.NEO4J_USER})")
    print("✅ 文献知识库服务已就绪")

    # ---- MySQL 图谱镜像存储：建库建表 + 后台全量同步（可选）----
    try:
        from brain_kg.mysql_store import get_store
        mysql = get_store()
        if mysql.ping():
            sync_driver = Neo4jDriver(uri=Config.NEO4J_URI, user=Config.NEO4J_USER,
                                      password=Config.NEO4J_PASSWORD)
            mysql.start_background_sync(sync_driver)
            print("✅ MySQL 图谱镜像已就绪，后台同步已启动")
        else:
            print("⚠️ 无法连接 MySQL，图谱检索功能不可用")
    except Exception as e:
        print(f"⚠️ MySQL 初始化失败: {e}")

    yield
    driver.close()


app = FastAPI(title="知识大脑 · 文献知识库", version="3.0.0", lifespan=lifespan)
app.include_router(brain_router)
app.include_router(inject_router)


@app.get("/", include_in_schema=False)
def index():
    """根路径重定向到知识库前端"""
    return RedirectResponse("/brain")


@app.get("/health")
def health():
    if driver is None:
        raise HTTPException(status_code=503, detail="服务尚未初始化")
    return {"status": "ok", "db": driver.ping(), "mode": "KB"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=Config.HOST, port=Config.PORT)
