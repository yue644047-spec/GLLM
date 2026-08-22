# -*- mode: python ; coding: utf-8 -*-
"""类脑认知图谱 Knowledge Brain 单文件 exe 打包配置

用法: python -m PyInstaller brain.spec --noconfirm
产物: dist/KnowledgeBrain.exe（含 web 静态资源与内置 .env 默认配置）
"""
import os

ROOT = os.path.abspath(".")

a = Analysis(
    [os.path.join(ROOT, "scripts", "main.py")],
    pathex=[ROOT, os.path.join(ROOT, "scripts")],
    binaries=[],
    datas=[
        (os.path.join(ROOT, "web"), "web"),
        (os.path.join(ROOT, ".env"), "."),
    ],
    hiddenimports=[
        # ---- Web 服务模块（scripts/）----
        "brain_api", "inject_api", "inject_service", "inject", "inject_pdfs",
        "auto_fetch", "auto_fetch_service", "arxiv_fetch", "math_extract",
        # ---- 图谱/存储模块（brain_kg/）----
        "brain_kg", "brain_kg.graph_stats", "brain_kg.neo4j_driver",
        "brain_kg.mysql_store", "brain_kg.embedder", "brain_kg.llm_client",
        "brain_kg.gpu_linalg", "brain_kg.entity_align", "brain_kg.math_graph",
        "brain_kg.mineru_parser",
        # ---- 第三方 ----
        "config", "pymysql", "pypdf",
        # uvicorn 动态加载的 loop/protocol 子模块
        "uvicorn.logging", "uvicorn.loops", "uvicorn.loops.auto",
        "uvicorn.protocols.http.auto", "uvicorn.protocols.http.h11_impl",
        "uvicorn.protocols.websockets.auto",
        "uvicorn.protocols.websockets.websockets_impl",
        "uvicorn.lifespan.on", "uvicorn.lifespan.off",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # 重型可选依赖：不打包，运行时走 numpy/pypdf/云端 API 回退
        "torch", "torchvision", "torchaudio", "paddle", "paddlenlp",
        "pyarrow", "onnx", "mineru", "datasets", "transformers",
        "sentencepiece", "jieba", "sklearn", "scipy", "matplotlib",
        # 多个 Qt 绑定并存会导致 PyInstaller 拒绝构建，全部排除
        "PyQt5", "PyQt6", "PySide2", "PySide6", "PyQt5.QtCore", "PyQt5.QtGui",
        "PyQt5.QtWidgets", "PySide6.QtCore", "PySide6.QtGui", "PySide6.QtWidgets",
        # 无关 GUI / 科学计算环境
        "tkinter", "IPython", "jupyter", "notebook",
        # 分析阶段导入会触发 gmpy2 DLL 崩溃（0xc0000139），一并排除
        "sympy", "mpmath", "gmpy2", "gmpy",
    ],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="KnowledgeBrain",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,               # 保留控制台窗口显示服务日志
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
