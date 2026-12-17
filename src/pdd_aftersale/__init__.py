"""PDD 售后与订单商品信息后台 6 并行自动化抓取程序。"""

from __future__ import annotations

import os
import sys
import warnings
from pathlib import Path
from typing import Any

__version__ = "0.1.0"

# 屏蔽第三方库 asyncssh 导入时触发的 cryptography DSA 弃用提示（本项目仅使用 ssh-ed25519）
warnings.filterwarnings("ignore", message="DSA is deprecated.*", module=r"asyncssh\..*")

_DLL_DIR_HANDLES: list[Any] = []


def _register_windows_venv_dlls() -> None:
    """将虚拟环境内由 msvc-runtime 提供的 VC++ 运行库加入 Windows DLL 搜索路径。"""
    if sys.platform != "win32" or not hasattr(os, "add_dll_directory"):
        return
    prefix = Path(sys.prefix)
    for candidate in (prefix, prefix / "Scripts"):
        if candidate.is_dir():
            try:
                _DLL_DIR_HANDLES.append(os.add_dll_directory(str(candidate)))
            except OSError:
                pass


_register_windows_venv_dlls()
