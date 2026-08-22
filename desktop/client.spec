# -*- mode: python ; coding: utf-8 -*-
"""桌面客户端打包配置（PyInstaller 单文件、无控制台窗口）

用法: pyinstaller desktop/client.spec --noconfirm
产物: dist/KnowledgeBrainClient.exe（需放在项目根目录与 .env/scripts/web 同级运行）
"""
import os

import pythonnet  # noqa: 仅用于定位其 runtime 目录（构建机 clora 环境已安装）

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))  # SPECPATH: spec 所在目录（desktop/）

# pythonnet 的 .NET 运行时文件（Python.Runtime.dll 等）必须随包携带，
# frozen 后 pythonnet 会从 sys._MEIPASS/pythonnet/runtime 加载
_PNET_RUNTIME = os.path.join(os.path.dirname(pythonnet.__file__), "runtime")
_pnet_binaries = [(os.path.join(_PNET_RUNTIME, f), os.path.join("pythonnet", "runtime"))
                  for f in os.listdir(_PNET_RUNTIME)]

# OpenSSL 动态库：conda 环境位于 <env>\Library\bin，PyInstaller 常规收集可能遗漏；
# 同时放入包根与 pythonnet/runtime（pythonnet 会把后者加入 DLL 搜索路径）
import sys as _sys
_SSL_BIN = os.path.join(os.path.dirname(_sys.executable), "Library", "bin")
_ssl_binaries = [(os.path.join(_SSL_BIN, f), ".")
                 for f in ("libssl-3-x64.dll", "libcrypto-3-x64.dll")
                 if os.path.isfile(os.path.join(_SSL_BIN, f))]
_ssl_binaries += [(os.path.join(_SSL_BIN, f), os.path.join("pythonnet", "runtime"))
                  for f in ("libssl-3-x64.dll", "libcrypto-3-x64.dll")
                  if os.path.isfile(os.path.join(_SSL_BIN, f))]

a = Analysis(
    [os.path.join(ROOT, "desktop", "client.py")],
    pathex=[ROOT],
    binaries=_pnet_binaries + _ssl_binaries,
    datas=[],
    hiddenimports=[
        "clr",
        "clr_loader",
        "pythonnet",
        "webview",
        "webview.platforms",
        "webview.platforms.edgechromium",
        "webview.platforms.winforms",
        "webview.js",
        # License 验证
        "license_tool",
        "license_tool.licgen",
        "cryptography",
        "cryptography.hazmat.primitives.asymmetric.ed25519",
        "cryptography.hazmat.primitives.serialization",
        "cryptography.exceptions",
    ],
    hookspath=[],
    runtime_hooks=[os.path.join(ROOT, "desktop", "rthook_dll.py")],
    excludes=[
        "tkinter", "PyQt5", "PyQt6", "PySide2", "PySide6",
        "matplotlib", "IPython", "jupyter", "notebook",
        "torch", "paddle", "paddlenlp", "numpy", "scipy",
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
    name="KnowledgeBrainClient",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,          # 桌面客户端无需控制台（错误走 MessageBox / backend.log）
    disable_windowed_traceback=False,
    target_arch=None,
)
