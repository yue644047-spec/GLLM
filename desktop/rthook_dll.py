# -*- coding: utf-8 -*-
"""PyInstaller 运行时钩子：把解压目录加入 DLL 搜索路径，
确保 _ssl/libcrypto 等扩展在任何时候都能找到正确的 DLL。"""
import os
import sys

if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    _meipass = sys._MEIPASS
    if os.path.isdir(_meipass):
        try:
            os.add_dll_directory(_meipass)
        except Exception:
            pass
