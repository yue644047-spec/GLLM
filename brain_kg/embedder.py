"""实体向量嵌入器：优先使用 Ollama 本地 bge-m3 语义模型，Ollama 不可用时回退确定性哈希。

bge-m3 为专业 embedding 小模型（1024 维，中英文双语），替换原先 hash_embedding 的
伪随机向量，使语义相似的实体在向量空间中真正相近（图谱 LTP 融合/检索更有效）。

Ollama 可通过环境变量 OLLAMA_URL 覆盖默认地址（如 http://127.0.0.1:11434）。
"""
import os
import re

import numpy as np
import requests

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/")
EMBED_MODEL = "bge-m3"
EMBED_DIM = 1024
_HASH_DIM = 128  # 回退哈希向量维度（与旧 hash_embedding 一致）

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _hash_fallback(text: str, dim: int = _HASH_DIM) -> list:
    """确定性哈希向量：Ollama 不可用时的兜底（同一文本始终同一向量）"""
    vec = [0.0] * dim
    seed = 20260804
    for ch in text:
        code = ord(ch)
        for k in range(dim):
            seed = (seed * 31 + code + k * 131) % 2147483647
            vec[k] += (seed % 1000) / 1000.0 - 0.5
    norm = sum(v * v for v in vec) ** 0.5
    if norm > 0:
        vec = [v / norm for v in vec]
    return vec


def _l2_normalize(vec: list) -> list:
    norm = sum(v * v for v in vec) ** 0.5
    return vec if norm == 0 else [v / norm for v in vec]


def _ollama_available() -> bool:
    try:
        r = requests.get(f"{OLLAMA_URL}/api/tags", timeout=3)
        return r.status_code == 200 and EMBED_MODEL in str(r.content)
    except Exception:
        return False


def embed_text(text: str) -> list:
    """单个文本 -> 1024 维归一化向量（Ollama bge-m3；失败回退哈希）"""
    try:
        r = requests.post(f"{OLLAMA_URL}/api/embed", json={"model": EMBED_MODEL, "input": text}, timeout=120)
        r.raise_for_status()
        emb = r.json()["embeddings"][0]
        return _l2_normalize(emb)
    except Exception as e:
        print(f"[embedder] bge-m3 调用失败，回退哈希向量: {e}")
        return _hash_fallback(text)


def embed_batch(texts: list) -> list:
    """批量文本 -> 向量列表（保持与输入顺序一致）；单条失败不影响其他"""
    if not texts:
        return []
    try:
        r = requests.post(f"{OLLAMA_URL}/api/embed", json={"model": EMBED_MODEL, "input": texts}, timeout=300)
        r.raise_for_status()
        embs = r.json()["embeddings"]
        if len(embs) != len(texts):
            raise ValueError(f"批量向量数量不匹配: {len(embs)} != {len(texts)}")
        return [_l2_normalize(e) for e in embs]
    except Exception as e:
        print(f"[embedder] 批量调用失败({len(texts)}条)，逐条回退: {e}")
        return [embed_text(t) for t in texts]


def semantic_rerank(query: str, documents: list, top_k: int = None) -> list:
    """bge-m3 语义精排：按 query 与每篇文档的余弦相似度打分（映射到 0~1）。

    - 返回 [{"index": i, "score": 0~1, "text": doc}]，按分数降序；
    - Ollama 不可用/回退到哈希向量时返回 None，由调用方走其它回退逻辑。
    """
    if not query or not documents:
        return None
    q_emb = _l2_normalize(embed_text(query))
    if len(q_emb) != EMBED_DIM:
        return None  # 回退哈希向量，语义精排无意义
    try:
        from brain_kg.gpu_linalg import cosine_sim
        doc_embs = embed_batch(documents)
        if any(len(e) != EMBED_DIM for e in doc_embs):
            return None
        sims = cosine_sim(np.array(doc_embs, dtype=np.float64), np.array(q_emb, dtype=np.float64))  # GPU 优先
        scored = [{"index": i, "score": (float(sims[i]) + 1.0) / 2.0, "text": documents[i]}
                  for i in range(len(documents))]
        scored.sort(key=lambda x: x["score"], reverse=True)
        if top_k:
            scored = scored[:top_k]
        return scored
    except Exception as e:
        print(f"[rerank] 语义精排失败: {e}")
        return None
