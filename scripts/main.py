"""类脑认知图谱微服务 (FastAPI)

启动: uvicorn main:app --host 0.0.0.0 --port 8000
"""
import os, sys
import threading
import time as _time
from datetime import datetime as _datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 项目根（scripts 的上一级）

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
from pydantic import BaseModel, Field

from brain_kg.brain_graph import Neo4jBrainCognitiveGraph
from brain_kg.neo4j_driver import Neo4jDriver
from config import Config
from brain_api import router as brain_router
from inject_api import router as inject_router

# 全局实例，由 lifespan 创建/释放
graph: Optional[Neo4jBrainCognitiveGraph] = None


def _nightly_sleep_loop(g: Neo4jBrainCognitiveGraph):
    """夜间自动睡眠：每天在 SLEEP_HOUR 整点后触发一次 sleep_replay（守护线程）"""
    last_done = None
    while True:
        _time.sleep(Config.SLEEP_CHECK_SEC)
        try:
            now = _datetime.now()
            if now.hour == Config.SLEEP_HOUR and last_done != now.date():
                last_done = now.date()
                print(f"🌙 夜间自动睡眠触发（{now:%H:%M}）…")
                summary = g.sleep_replay()
                print(f"🌅 夜间自动睡眠完成: {summary}")
        except Exception as e:
            print(f"⚠️ 夜间自动睡眠异常: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global graph
    driver = Neo4jDriver(uri=Config.NEO4J_URI, user=Config.NEO4J_USER, password=Config.NEO4J_PASSWORD)
    if not driver.ping():
        raise RuntimeError(f"无法连接 Neo4j: {Config.NEO4J_URI} (user={Config.NEO4J_USER})")
    graph = Neo4jBrainCognitiveGraph(driver)
    graph._update_global_stats_from_db()
    print(f"✅ 类脑认知图谱服务已就绪, 初始模式: {graph.mode}")

    # ---- MySQL 图谱镜像存储：建库建表 + 后台全量同步（Node/Edge/Index）----
    try:
        from brain_kg.mysql_store import get_store
        mysql = get_store()
        if mysql.ping():
            # 为同步单独创建 Neo4j 连接，线程结束自动关闭
            sync_driver = Neo4jDriver(uri=Config.NEO4J_URI, user=Config.NEO4J_USER,
                                      password=Config.NEO4J_PASSWORD)
            mysql.start_background_sync(sync_driver)
            print("✅ MySQL 图谱镜像已就绪，后台同步已启动")
        else:
            print("⚠️ 无法连接 MySQL，图谱检索功能不可用")
    except Exception as e:
        print(f"⚠️ MySQL 初始化失败: {e}")

    # ---- 夜间自动睡眠调度（守护线程，每日定时巩固）----
    if Config.SLEEP_AUTO:
        _sleep_thread = threading.Thread(target=_nightly_sleep_loop, args=(graph,), daemon=True)
        _sleep_thread.start()
        print(f"🌙 夜间自动睡眠已开启（每日 {Config.SLEEP_HOUR:02d}:00 触发）")

    yield
    driver.close()


def _record_traversal(seed_entity: str, mode: str, steps: int, path: list):
    """将认知游走路径写入 MySQL kg_traversal（失败不影响主流程）"""
    try:
        from brain_kg.mysql_store import get_store
        get_store().add_traversal(seed_entity, mode, steps, path or [])
    except Exception:
        pass


app = FastAPI(title="类脑认知图谱微服务", version="2.0.0", lifespan=lifespan)
app.include_router(brain_router)
app.include_router(inject_router)


def _require_graph() -> Neo4jBrainCognitiveGraph:
    if graph is None:
        raise HTTPException(status_code=503, detail="服务尚未初始化")
    return graph


# ---------------- 请求/响应模型 ----------------
class InteractRequest(BaseModel):
    query: str = Field(..., description="用户查询")
    seed_entity: str = Field(..., description="种子实体 (图谱节点 id)")
    feedback_score: float = Field(0.5, ge=0.0, le=1.0, description="用户反馈评分 0~1")


class WalkRequest(BaseModel):
    seed_entity: str = Field(..., description="种子实体")
    steps: int = Field(4, ge=1, le=20, description="游走步数")
    mode: Optional[str] = Field(None, description="强制指定模式: CONVERGENT / DIVERGENT")


# ---------------- 接口 ----------------
@app.get("/", include_in_schema=False)
def index():
    """根路径重定向到知识大脑前端"""
    return RedirectResponse("/brain")


@app.get("/health")
def health():
    g = _require_graph()
    return {"status": "ok", "db": g.driver.ping(), "mode": g.mode}


@app.post("/api/interact")
def interact(req: InteractRequest):
    """单次人机交互：模式切换 → 认知游走 → STDP 更新 → LLM 生成"""
    g = _require_graph()
    response, path = g.run_interaction(req.query, req.seed_entity, req.feedback_score)
    _record_traversal(req.seed_entity, g.mode, len(path or []), path)
    return {
        "response": response,
        "path": path,
        "mode": g.mode,
        "llm_temperature": g.llm_temperature,
    }


@app.post("/api/walk")
def walk(req: WalkRequest):
    """仅执行认知游走，返回路径（不触发 STDP / LLM）"""
    g = _require_graph()
    if req.mode:
        g.mode = req.mode.upper()
    path = g.cognitive_walk(req.seed_entity, steps=req.steps)
    _record_traversal(req.seed_entity, g.mode, len(path or []), path)
    return {"path": path, "mode": g.mode}


@app.post("/api/sleep")
def sleep_replay():
    """触发夜间睡眠重放：全局缩放 / 晚期LTP / 创造力津贴 / 突触修剪 / 冻结边验证"""
    g = _require_graph()
    summary = g.sleep_replay()
    return {"status": "done", "summary": summary}


@app.get("/api/stats")
def stats():
    """图谱全局统计"""
    g = _require_graph()
    return g.stats()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=Config.HOST, port=Config.PORT)
