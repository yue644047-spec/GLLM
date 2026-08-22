# -*- mode: python ; coding: utf-8 -*-
"""License 生成器打包配置（PyInstaller 单文件、带窗口）

用法: pyinstaller license_tool/gen.spec --noconfirm
产物: dist/LicenseGenerator.exe

注意：主私钥 master_key.pem 不应打进 exe —— 生成器 exe 会在其所在目录
寻找/创建 license_tool\master_key.pem（与源码版一致），请妥善备份。
"""
import os
import sys

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))  # SPECPATH: license_tool/

import pythonnet

_PNET_RUNTIME = os.path.join(os.path.dirname(pythonnet.__file__), "runtime")
_pnet_binaries = [(os.path.join(_PNET_RUNTIME, f), os.path.join("pythonnet", "runtime"))
                  for f in os.listdir(_PNET_RUNTIME)]

_SSL_BIN = os.path.join(os.path.dirname(sys.executable), "Library", "bin")
_ssl_binaries = [(os.path.join(_SSL_BIN, f), ".")
                 for f in ("libssl-3-x64.dll", "libcrypto-3-x64.dll")
                 if os.path.isfile(os.path.join(_SSL_BIN, f))]
_ssl_binaries += [(os.path.join(_SSL_BIN, f), os.path.join("pythonnet", "runtime"))
                  for f in ("libssl-3-x64.dll", "libcrypto-3-x64.dll")
                  if os.path.isfile(os.path.join(_SSL_BIN, f))]

a = Analysis(
    [os.path.join(ROOT, "license_tool", "keygen_gui.py")],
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
    name="LicenseGenerator",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    target_arch=None,
)
