# -*- coding: utf-8 -*-
"""后台调度：按 interval ± jitter 随机间隔循环抓取，线程安全地把日志推给 UI。"""

import ctypes
import random
import threading
import time
from ctypes import wintypes
from queue import Queue
from typing import Callable

# Windows 电源管理：阻止系统进入睡眠/现代待机（避免锁屏后任务线程被冻结）
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
# Power Availability Request：比 SetThreadExecutionState 更可靠，对现代待机(S0)有效，
# 且不依赖调用线程存活（SetThreadExecutionState 是 per-thread，线程结束即失效）。
_POWER_REQUEST_SYSTEM_REQUIRED = 0  # 仅阻止系统睡眠/待机；不申请 DisplayRequired，允许息屏省电
_POWER_REQUEST_CONTEXT_SIMPLE_STRING = 0x1


class _REASON_CONTEXT(ctypes.Structure):
    _fields_ = [
        ("Version", wintypes.ULONG),
        ("Flags", wintypes.ULONG),
        ("Reason", wintypes.LPWSTR),
    ]


def _setup_power_api():
    """配置 ctypes 函数签名。关键：64 位下 PowerCreateRequest 必须设 restype=HANDLE，
    否则返回的句柄会被截断为 32 位，导致后续 PowerSetRequest 失败。幂等。"""
    k = ctypes.windll.kernel32
    if getattr(k, "_bg_power_configured", False):
        return
    k.PowerCreateRequest.restype = wintypes.HANDLE
    k.PowerCreateRequest.argtypes = [ctypes.POINTER(_REASON_CONTEXT)]
    k.PowerSetRequest.restype = wintypes.BOOL
    k.PowerSetRequest.argtypes = [wintypes.HANDLE, wintypes.ULONG]
    k.PowerClearRequest.restype = wintypes.BOOL
    k.PowerClearRequest.argtypes = [wintypes.HANDLE, wintypes.ULONG]
    k.CloseHandle.restype = wintypes.BOOL
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.SetThreadExecutionState.restype = wintypes.DWORD
    k._bg_power_configured = True


_power_handle = None


def _prevent_sleep():
    """申请电源请求，阻止系统进入睡眠/现代待机。
    以 Power Availability Request 为主（现代待机可靠），SetThreadExecutionState 兜底（老式电源管理）。
    仅 Windows；非 Windows 或调用失败均静默，不影响抓取主流程。"""
    global _power_handle
    try:
        _setup_power_api()
    except Exception:
        return  # 非 Windows 或 kernel32 不可用，直接放弃
    if _power_handle:
        return  # 已申请，避免重复创建句柄泄漏
    try:
        ctx = _REASON_CONTEXT()
        ctx.Version = 0
        ctx.Flags = _POWER_REQUEST_CONTEXT_SIMPLE_STRING
        ctx.Reason = "BossGrabber 抓取运行中，阻止系统睡眠"
        h = ctypes.windll.kernel32.PowerCreateRequest(ctypes.byref(ctx))
        if h:
            ctypes.windll.kernel32.PowerSetRequest(h, _POWER_REQUEST_SYSTEM_REQUIRED)
            _power_handle = h
    except Exception:
        pass
    # 兜底：老式电源管理 / 非现代待机设备
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)
    except Exception:
        pass


def _allow_sleep():
    """清除电源请求，恢复系统默认睡眠行为。幂等。"""
    global _power_handle
    if _power_handle:
        try:
            ctypes.windll.kernel32.PowerClearRequest(_power_handle, _POWER_REQUEST_SYSTEM_REQUIRED)
            ctypes.windll.kernel32.CloseHandle(_power_handle)
        except Exception:
            pass
        _power_handle = None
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
        # 运行期间阻止系统睡眠（可在设置里关闭），锁屏后也能继续抓取
        self._sleep_prevented = False
        try:
            s = self.settings_provider()
            if s.get("prevent_sleep", True):
                _prevent_sleep()
                self._sleep_prevented = True
                self._log("已阻止系统睡眠（锁屏后将继续抓取）。")
        except Exception:
            pass
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_evt.set()
        self.wake_evt.set()
        if getattr(self, "_sleep_prevented", False):
            _allow_sleep()
            self._sleep_prevented = False
        self._status("已停止")

    def run_now(self):
        self.wake_evt.set()

    # ---- 主循环 ----
    def _backoff_factor(self) -> float:
        s = self.settings_provider()
        pace = app_config.get_pace(s.get("pace_level") or "平衡")
        return float(pace.get("backoff_factor") or 2)

    def _loop(self):
        self._status("运行中")
        self._log("定时任务已启动，先来一轮。")
        backoff = 1.0
        res = self._round()
        if res and res.get("risk"):
            backoff = min(backoff * self._backoff_factor(), 6.0)
            self._log("⚠ 本轮触发风控信号，下一轮起退避（降速防风控）。")
        while not self.stop_evt.is_set():
            s = self.settings_provider()
            interval = int(s.get("interval_seconds") or 300)
            jitter = int(s.get("jitter_seconds") or 15)
            base = interval + random.randint(-jitter, jitter)
            wait = max(60, int(base * backoff))
            wait = min(wait, 1800)  # 退避上限 30 分钟
            next_t = time.time() + wait
            self._status("下次：%s" % time.strftime("%H:%M:%S", time.localtime(next_t)))
            tag = "（风控退避 ×%.1f）" % backoff if backoff > 1 else ""
            self._log("下次抓取约 %d 秒后（%s）%s。" % (
                wait, time.strftime("%H:%M:%S", time.localtime(next_t)), tag))
            self.wake_evt.clear()
            while time.time() < next_t and not self.stop_evt.is_set():
                if self.wake_evt.wait(timeout=1.0):
                    break
            if self.stop_evt.is_set():
                break
            res = self._round()
            if res and res.get("risk"):
                backoff = min(backoff * self._backoff_factor(), 6.0)
                self._log("⚠ 本轮触发风控信号，下一轮退避（当前 ×%.1f）。" % backoff)
            else:
                if backoff > 1:
                    self._log("本轮无风控信号，退避已重置。")
                backoff = 1.0
        self._log("定时任务已停止。")

    def _round(self) -> dict:
        # 静默时段内不请求数据（支持跨天，如 23:00-09:00）
        s0 = self.settings_provider()
        quiet = (s0.get("quiet_periods") or "").strip()
        if quiet and app_config.is_in_quiet_periods(quiet):
            self._log("当前处于静默时段「%s」，跳过本轮抓取，不请求数据。" % quiet)
            self._status("静默时段，跳过")
            return {}
        self._status("抓取中…")
        try:
            self.bm.start()
        except Exception as e:
            self._log("启动浏览器失败：%s" % e)
            self._status("浏览器启动失败")
            return {}
        res = {}
        try:
            s = self.settings_provider()
            res = self.scraper.run_once(s, stop_check=self.stop_evt.is_set) or {}
            # 触发风控信号时不继续打招呼，先退避
            if (isinstance(res, dict) and "error" not in res
                    and not res.get("risk") and s.get("greet_enabled")):
                self.greeter.run_once(s, stop_check=self.stop_evt.is_set)
            self._stats()
        except Exception as e:
            self._log("本轮抓取异常：%s" % e)
        self._status("本轮完成，等待下次")
        return res
