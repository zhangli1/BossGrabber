# -*- coding: utf-8 -*-
"""后台调度：按 interval ± jitter 随机间隔循环抓取，线程安全地把日志推给 UI。"""

import ctypes
import random
import threading
import time
from queue import Queue
from typing import Callable

# Windows 电源管理：阻止系统进入睡眠/现代待机（避免锁屏后任务线程被冻结）
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


def _prevent_sleep():
    """申请「系统必需」电源请求，阻止进入睡眠/现代待机。仅 Windows，失败静默。"""
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)
    except Exception:
        pass


def _allow_sleep():
    """清除电源请求，恢复系统默认睡眠行为。仅 Windows，失败静默。"""
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS)
    except Exception:
        pass


from . import app_config, storage
from .browser_mgr import BrowserManager
from .greeter import Greeter
from .scraper import Scraper


class Scheduler:
    def __init__(self, bm: BrowserManager, scraper: Scraper, greeter: Greeter,
                 settings_provider: Callable[[], dict], queue: Queue):
        self.bm = bm
        self.scraper = scraper
        self.greeter = greeter
        self.settings_provider = settings_provider
        self.q = queue
        self.stop_evt = threading.Event()
        self.wake_evt = threading.Event()
        self.thread: threading.Thread = None

    # ---- UI 辅助 ----
    def _log(self, text: str):
        self.q.put(("log", text))

    def _status(self, text: str):
        self.q.put(("status", text))

    def _stats(self):
        self.q.put(("stats", storage.stats()))

    # ---- 控制 ----
    def is_running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self):
        if self.is_running():
            return
        self.stop_evt.clear()
        self.wake_evt.clear()
        _prevent_sleep()  # 运行期间阻止系统睡眠/现代待机，锁屏也能继续抓取
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_evt.set()
        self.wake_evt.set()
        _allow_sleep()  # 停止后恢复系统默认睡眠行为
        self._status("已停止")

    def run_now(self):
        self.wake_evt.set()

    # ---- 主循环 ----
    def _loop(self):
        self._status("运行中")
        self._log("定时任务已启动，先来一轮。")
        self._round()
        while not self.stop_evt.is_set():
            s = self.settings_provider()
            interval = int(s.get("interval_seconds") or 300)
            jitter = int(s.get("jitter_seconds") or 15)
            wait = interval + random.randint(-jitter, jitter)
            wait = max(60, wait)  # 最小 60 秒，避免误伤
            next_t = time.time() + wait
            self._status("下次：%s" % time.strftime("%H:%M:%S", time.localtime(next_t)))
            self._log("下次抓取约 %d 秒后（%s）。" % (
                wait, time.strftime("%H:%M:%S", time.localtime(next_t))))
            self.wake_evt.clear()
            while time.time() < next_t and not self.stop_evt.is_set():
                if self.wake_evt.wait(timeout=1.0):
                    break
            if self.stop_evt.is_set():
                break
            self._round()
        self._log("定时任务已停止。")

    def _round(self):
        # 静默时段内不请求数据（支持跨天，如 23:00-09:00）
        s0 = self.settings_provider()
        quiet = (s0.get("quiet_periods") or "").strip()
        if quiet and app_config.is_in_quiet_periods(quiet):
            self._log("当前处于静默时段「%s」，跳过本轮抓取，不请求数据。" % quiet)
            self._status("静默时段，跳过")
            return
        self._status("抓取中…")
        try:
            self.bm.start()
        except Exception as e:
            self._log("启动浏览器失败：%s" % e)
            self._status("浏览器启动失败")
            return
        try:
            s = self.settings_provider()
            res = self.scraper.run_once(s)
            if isinstance(res, dict) and "error" not in res and s.get("greet_enabled"):
                self.greeter.run_once(s)
            self._stats()
        except Exception as e:
            self._log("本轮抓取异常：%s" % e)
        self._status("本轮完成，等待下次")
