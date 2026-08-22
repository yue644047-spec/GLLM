# -*- coding: utf-8 -*-
"""UIE 混合抽取：PaddleNLP UIE 做实体粗抽（本地 GPU、免费、毫秒级），
LLM 负责关系精抽。paddle 未安装时所有函数返回 None，调用方自动回退纯 LLM。"""
import os
import sys

# 沙箱受限时 paddle 装到了项目内 pylib 目录，先把它加入搜索路径
_PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PYLIB = os.path.join(_PROJ, "pylib")
if os.path.isdir(_PYLIB) and _PYLIB not in sys.path:
    sys.path.insert(0, _PYLIB)

# 沙箱受限：paddlenlp/paddle/HF 的默认缓存目录（用户主目录）不可写，
# 全部重定向到项目内，避免 WinError 5 拒绝访问
os.environ.setdefault("PPNLP_HOME", os.path.join(_PROJ, ".paddlenlp"))
os.environ.setdefault("PADDLE_HOME", os.path.join(_PROJ, ".paddle"))
os.environ.setdefault("HF_HOME", os.path.join(_PROJ, ".hf_cache"))
os.environ.setdefault("FLAGS_use_gpu", "1")

try:
    from paddlenlp import Taskflow

    _UIE_AVAILABLE = True
except Exception as e:  # ImportError / 依赖缺失
    _UIE_AVAILABLE = False
    _UIE_ERROR = str(e)

# 通用实体类型 schema（UIE 零样本，schema 自由定义）
DEFAULT_SCHEMA = ["人物", "机构", "地点", "时间", "概念", "方法", "技术", "模型", "算法", "术语", "事件"]

_ie = None  # 懒加载单例


def uie_available() -> bool:
    """paddle/UIE 是否可用"""
    return _UIE_AVAILABLE


def _get_ie(schema: list = None):
    """懒加载 Taskflow 抽取模型（uie-m-large，中英双语，GPU）
    position_prob=0.1：paddle 3.x 静态图 PIR 优化会把输出概率压缩到 0.1~0.2 区间，
    用默认 0.5 阈值会全部漏抽，因此放宽到 0.1。"""
    global _ie
    if _ie is None:
        schema = schema or DEFAULT_SCHEMA
        _ie = Taskflow("information_extraction", schema=schema,
                       model="uie-m-large", device_id=0,
                       position_prob=0.1)
    return _ie


def extract_entities_uie(text: str, schema: list = None) -> list:
    """用 UIE 抽取实体，返回 [{"name", "type", "description": ""}]；
    paddle 不可用或抽取失败返回 None（调用方回退 LLM）"""
    if not _UIE_AVAILABLE:
        return None
    try:
        ie = _get_ie(schema)
        result = ie(text)
        entities = []
        # Taskflow IE 返回 [{"类型": [{"text": "span", "start":.., "end":.., "probability":..}, ...]}, ...]
        for item in result:
            if not isinstance(item, dict):
                continue
            for etype, spans in item.items():
                if not isinstance(spans, list):
                    continue
                for span in spans:
                    if isinstance(span, dict):
                        name = str(span.get("text", "")).strip()
                    else:
                        name = str(span).strip()
                    if name and len(name) <= 50:
                        entities.append({"name": name, "type": str(etype), "description": ""})
        return entities
    except Exception as e:
        print(f"[UIE] 实体抽取失败（回退 LLM）: {e}")
        return None
