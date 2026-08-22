# -*- coding: utf-8 -*-
"""GPU 线性代数工具：优先把批量矩阵计算放到 GPU（torch.cuda），无 GPU 时回退 numpy。

被实体归一化 / 公式↔实体语义连接 / 语义精排调用，把 mat @ mat.T、mat @ vec
这类 3000+ 维运算从 CPU 挪到 RTX 4060 Ti 上，避免归一化/连接时 CPU 满载。

安全探测：用子进程验证当前解释器能否 import torch 并访问 CUDA
（base 环境的 CPU 版 torch 存在 OpenMP 冲突，主进程直接 import 会 abort），
探测结果缓存，之后仅在 GPU 可用时才在服务进程内 import torch。
"""
import subprocess
import sys

import numpy as np

_GPU = None  # None=未探测 / True / False
_TORCH = None


def gpu_available() -> bool:
    """当前解释器能否用 CUDA 跑矩阵运算（子进程探测一次并缓存）"""
    global _GPU
    if _GPU is None:
        if getattr(sys, "frozen", False):
            # 打包版不含 torch（体积原因），直接禁用 GPU，走 numpy 回退
            _GPU = False
            return _GPU
        try:
            r = subprocess.run(
                [sys.executable, "-c",
                 "import torch; print(int(torch.cuda.is_available()))"],
                capture_output=True, timeout=60)
            _GPU = r.returncode == 0 and r.stdout.strip() == b"1"
        except Exception:
            _GPU = False
    return _GPU


def _torch():
    global _TORCH
    if _TORCH is None:
        import torch
        _TORCH = torch
    return _TORCH


def cosine_sim(mat, vec):
    """mat @ vec -> float64 numpy（向量均已归一化，点积即余弦）"""
    if gpu_available():
        t = _torch()
        mt = t.from_numpy(np.asarray(mat, np.float32)).to("cuda")
        vt = t.from_numpy(np.asarray(vec, np.float32)).to("cuda")
        return (mt @ vt).double().cpu().numpy()
    return np.asarray(mat, np.float64) @ np.asarray(vec, np.float64)


def cosine_sim_matrix(mat):
    """mat @ mat.T -> float64 numpy (n, n)"""
    if gpu_available():
        t = _torch()
        mt = t.from_numpy(np.asarray(mat, np.float32)).to("cuda")
        return (mt @ mt.T).double().cpu().numpy()
    return np.asarray(mat, np.float64) @ np.asarray(mat, np.float64).T


def argmax(sim):
    """最大值 (下标, 值)"""
    sim = np.asarray(sim)
    return int(np.argmax(sim)), float(np.max(sim))


def topk(sim, k):
    """Top-k (下标列表, 值列表)，按值降序"""
    if gpu_available():
        t = _torch()
        st = t.from_numpy(np.asarray(sim, np.float32)).to("cuda")
        vals, idx = t.topk(st, min(k, st.numel()))
        return [int(i) for i in idx.cpu().numpy()], \
               [float(v) for v in vals.double().cpu().numpy()]
    sim = np.asarray(sim, np.float64)
    k = min(k, len(sim))
    idx = np.argpartition(sim, -k)[-k:]
    vals = sim[idx]
    order = np.argsort(vals)[::-1]
    return [int(i) for i in idx[order]], [float(v) for v in vals[order]]


def threshold_pairs(mat, low_th, high_th):
    """全库两两相似度矩阵，提取 >=low_th 的候选对。

    返回 (merge_pairs, alias_pairs)，均按相似度降序：
    - merge_pairs: [(sim, i, j)]   sim >= high_th
    - alias_pairs: [(sim, i, j)]   low_th <= sim < high_th

    原实现是 O(n²) Python 双层循环（数千实体时数百万次迭代），
    这里用 GPU/向量化一次性完成。
    """
    n = mat.shape[0]
    if gpu_available():
        t = _torch()
        mt = t.from_numpy(np.asarray(mat, np.float32)).to("cuda")
        sim = mt @ mt.T
        tri = t.triu_indices(n, n, offset=1, device="cuda")
        vals = sim[tri[0], tri[1]]
        mask = vals >= low_th
        si = tri[0][mask].long()
        sj = tri[1][mask].long()
        sv = vals[mask].double()
        order = t.argsort(sv, descending=True)
        merge = [(float(sv[i]), int(si[i]), int(sj[i])) for i in order if float(sv[i]) >= high_th]
        alias = [(float(sv[i]), int(si[i]), int(sj[i])) for i in order if float(sv[i]) < high_th]
        return merge, alias
    # CPU 回退：numpy 向量化（同样避免 Python 双层循环）
    sim = np.asarray(mat, np.float64) @ np.asarray(mat, np.float64).T
    iu, il = np.triu_indices(n, k=1)
    vals = sim[iu, il]
    mask = vals >= low_th
    vi, vj, vv = iu[mask], il[mask], vals[mask]
    order = np.argsort(vv)[::-1]
    merge = [(float(vv[i]), int(vi[i]), int(vj[i])) for i in order if vv[i] >= high_th]
    alias = [(float(vv[i]), int(vi[i]), int(vj[i])) for i in order if vv[i] < high_th]
    return merge, alias
