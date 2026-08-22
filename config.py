# -*- coding: utf-8 -*-
"""全局配置：优先读取项目根目录 .env，缺省用代码内默认值。

- 敏感信息（Token/Key/密码）统一放 .env，本文件不直接写死；
- 数值字段在此统一转 int/float，供业务代码直接使用。
"""
import os
import sys

_BASE = os.path.dirname(os.path.abspath(__file__))
_ENV = {}


def _is_frozen() -> bool:
    """是否运行在 PyInstaller 打包后的环境（exe）中"""
    return bool(getattr(sys, "frozen", False))


def project_root() -> str:
    """项目根（只读资源目录）：打包后为解压目录 sys._MEIPASS，开发时为源码根"""
    return _BASE


def data_root() -> str:
    """运行时数据根（可写、持久）：打包后为 exe 所在目录，开发时为项目根"""
    if _is_frozen():
        return os.path.dirname(os.path.abspath(sys.executable))
    return _BASE


def web_dir() -> str:
    """前端静态资源目录（web/*.html）"""
    return os.path.join(project_root(), "web")


def _load_env():
    global _ENV
    candidates = []
    if _is_frozen():
        # 打包后：优先 exe 旁的 .env（用户可改配置），否则用内置默认
        candidates = [
            os.path.join(os.path.dirname(os.path.abspath(sys.executable)), ".env"),
            os.path.join(_BASE, ".env"),
        ]
    else:
        candidates = [os.path.join(_BASE, ".env")]
    for p in candidates:
        if os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, _, v = line.partition("=")
                    _ENV[k.strip()] = v.strip()
            break


def _env(key, default):
    """取 .env 值；未配置或为空时用默认值。"""
    return _ENV.get(key) or default


_load_env()


class Config:
    # ================= 知识图谱 Neo4j =================
    NEO4J_URI = _env("NEO4J_URI", "bolt://localhost:7688")
    NEO4J_USER = _env("NEO4J_USER", "neo4j")
    NEO4J_PASSWORD = _env("NEO4J_PASSWORD", "neo4j123")

    # ================= Web 服务 =================
    HOST = _env("HOST", "0.0.0.0")
    PORT = int(_env("PORT", "8000"))

    # ================= MySQL 图谱镜像 =================
    MYSQL_HOST = _env("MYSQL_HOST", "127.0.0.1")
    MYSQL_PORT = int(_env("MYSQL_PORT", "3306"))
    MYSQL_USER = _env("MYSQL_USER", "root")
    MYSQL_PASSWORD = _env("MYSQL_PASSWORD", "")
    MYSQL_DB = _env("MYSQL_DB", "brain_kg")

    # ================= 大模型服务 =================
    LLM_BASE_URL = _env("LLM_BASE_URL", "")
    LLM_API_KEY = _env("LLM_API_KEY", "")
    LLM_MODEL = _env("LLM_MODEL", "deepseek-chat")
    LLM_TIMEOUT = int(_env("LLM_TIMEOUT", "120"))

    # ================= MinerU 云端 API（PDF→LaTeX）=================
    MINERU_API_TOKEN = _env("MINERU_API_TOKEN", "")
    MINERU_API_MODEL = _env("MINERU_API_MODEL", "vlm")
    MINERU_API_TIMEOUT = int(_env("MINERU_API_TIMEOUT", "600"))
    MINERU_API_POLL_INTERVAL = int(_env("MINERU_API_POLL_INTERVAL", "3"))
    # 本地 MinerU 回退
    MINERU_BACKEND = _env("MINERU_BACKEND", "pipeline")
    MINERU_EXE = _env("MINERU_EXE", "")
    MINERU_MODEL_SOURCE = _env("MINERU_MODEL_SOURCE", "modelscope")
    MINERU_LANG = _env("MINERU_LANG", "ch")
    MINERU_TIMEOUT = int(_env("MINERU_TIMEOUT", "900"))

    # ================= 公式抽取 =================
    MATH_LINK_THRESHOLD = float(_env("MATH_LINK_THRESHOLD", "0.55"))
    MATH_CHUNK_SIZE = int(_env("MATH_CHUNK_SIZE", "1500"))
    MATH_MAX_ELEMENTS = int(_env("MATH_MAX_ELEMENTS", "200"))
    EXTRACT_MATH = int(_env("EXTRACT_MATH", "1"))

    # ================= 夜间自动睡眠（每日定时 sleep_replay） =================
    SLEEP_AUTO = int(_env("SLEEP_AUTO", "1"))       # 1=开启每日自动睡眠
    SLEEP_HOUR = int(_env("SLEEP_HOUR", "3"))       # 触发整点（默认凌晨 3 点）
    SLEEP_CHECK_SEC = int(_env("SLEEP_CHECK_SEC", "300"))  # 检查间隔（秒）

    # ================= 突触可塑性 =================
    LTP_RATE = float(_env("LTP_RATE", "0.15"))
    LTD_RATE = float(_env("LTD_RATE", "0.05"))
    TAU_STDP = float(_env("TAU_STDP", "50.0"))

    # ================= 认知引擎 CGE（可选）=================
    CGE_EMBED_DIM = int(_env("CGE_EMBED_DIM", "1024"))
    CGE_TOP_K = int(_env("CGE_TOP_K", "5"))
    CGE_USE_LLM_CORE = int(_env("CGE_USE_LLM_CORE", "0"))
    CGE_LLM_CORE_DIM = int(_env("CGE_LLM_CORE_DIM", "256"))
    CGE_SLEEP_STEPS = int(_env("CGE_SLEEP_STEPS", "100"))
