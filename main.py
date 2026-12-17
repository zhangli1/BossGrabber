# -*- coding: utf-8 -*-
"""Boss 直聘岗位抓取助手 —— 程序入口。"""

import os
import sys
import traceback
from pathlib import Path


def _bootstrap_env():
    """打包后让 Playwright 从 exe 同目录的 ms-playwright 找浏览器。"""
    if getattr(sys, "frozen", False):
        browsers = Path(sys.executable).parent / "ms-playwright"
        if browsers.exists():
            os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(browsers))
    # 高 DPI 感知（让 tkinter 在缩放屏上清晰）
    try:
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def _show_fatal(msg: str):
    try:
        from tkinter import Tk, messagebox
        r = Tk()
        r.withdraw()
        messagebox.showerror("Boss 抓取助手启动失败", msg)
        r.destroy()
    except Exception:
        print(msg)


def main():
    _bootstrap_env()
    try:
        from BossGrabber.ui import App
        import tkinter as tk
    except Exception as e:
        tb = traceback.format_exc()
        _show_fatal("缺少依赖或导入失败：%s\n\n%s" % (e, tb))
        sys.exit(1)

    try:
        root = tk.Tk()
        try:
            root.iconbitmap(default="")
        except Exception:
            pass
        App(root)
        root.mainloop()
    except Exception as e:
        tb = traceback.format_exc()
        _show_fatal("运行异常：%s\n\n%s" % (e, tb))
        sys.exit(1)


if __name__ == "__main__":
    main()
