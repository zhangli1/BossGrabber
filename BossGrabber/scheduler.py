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
        self._in_quiet: bool = None   # 上一时段状态：None=未知，True/False=是否处于静默时段
        self._cooldown_until: float = 0.0   # 风控/登录冷却截止时间戳；冷却期内不启动浏览器、不检测登录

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
        # 初始按当前时段决定电源请求（静默时段不阻止睡眠，非静默按开关阻止）
        self._sleep_prevented = False
        self._in_quiet = None
        try:
            s = self.settings_provider()
            self._sync_power_by_period((s.get("quiet_periods") or "").strip())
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
        self._in_quiet = None
        self._cooldown_until = 0.0   # 停止后重置冷却，用户重新开始可立即重试
        self._status("已停止")

    def run_now(self):
        self.wake_evt.set()

    # ---- 时段电源切换 ----
    def _sync_power_by_period(self, quiet_str: str):
        """根据当前是否处于静默时段，动态切换电源请求与浏览器：
        - 静默时段：不阻止系统睡眠（跟随系统熄屏/睡眠）+ 关闭浏览器
        - 非静默时段：按「阻止系统睡眠」开关决定是否阻止睡眠；浏览器由下一轮 _round 自动打开
        幂等：目标状态与当前一致时不重复操作。"""
        s = self.settings_provider()
        prevent = bool(s.get("prevent_sleep", True))
        now_quiet = bool(quiet_str) and app_config.is_in_quiet_periods(quiet_str)
        should_prevent = (not now_quiet) and prevent
        # 电源请求：目标与当前不一致才切换
        if should_prevent != getattr(self, "_sleep_prevented", False):
            if should_prevent:
                _prevent_sleep()
                self._sleep_prevented = True
                self._log("已阻止系统睡眠（锁屏后将继续抓取）。")
            else:
                _allow_sleep()
                self._sleep_prevented = False
                self._log("已允许系统睡眠（跟随系统电源设置）。")
        # 仅在「非静默 → 静默」跳变时关闭浏览器（退出静默时下一轮 bm.start 会重开）
        if now_quiet and getattr(self, "_in_quiet", None) is False:
            try:
                self.bm.stop()
            except Exception:
                pass
            self._log("进入静默时段，已关闭浏览器。")
        self._in_quiet = now_quiet

    # ---- 风控/登录冷却 ----
    def _enter_cooldown(self, minutes, reason: str):
        """进入冷却：minutes 分钟内不启动浏览器、不检测登录，避免反复操作加重封禁。
        用户点「停止」再「开始」会重置冷却，可立即重试。"""
        try:
            minutes = max(1, int(minutes))
        except Exception:
            minutes = 60
        self._cooldown_until = time.time() + minutes * 60
        self._log("⚠ 检测到「%s」，进入 %d 分钟冷却：期间不启动浏览器、不检测登录，避免反复操作加重风控。"
                  "如需立即重试请点停止再开始。" % (reason, minutes))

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
                # 每秒检测时段切换：进入/退出静默时及时切换电源与浏览器
                try:
                    s = self.settings_provider()
                    self._sync_power_by_period((s.get("quiet_periods") or "").strip())
                except Exception:
                    pass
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
        # 同步时段对应的电源/浏览器状态（兜底：确保即使等待循环未触发，状态也是最新的）
        s0 = self.settings_provider()
        quiet = (s0.get("quiet_periods") or "").strip()
        self._sync_power_by_period(quiet)
        # 静默时段内不请求数据（支持跨天，如 23:00-09:00）
        if self._in_quiet:
            self._log("当前处于静默时段「%s」，跳过本轮抓取，不请求数据。" % quiet)
            self._status("静默时段，跳过")
            return {}
        # 风控/登录冷却期：不启动浏览器、不检测登录，避免反复重登加重封禁
        if time.time() < self._cooldown_until:
            remain = int(self._cooldown_until - time.time())
            self._log("风控/登录冷却中（剩余约 %d 分钟），本轮不启动浏览器，避免加重封禁。" % (remain // 60))
            self._status("冷却中 %02d:%02d" % (remain // 3600, (remain % 3600) // 60))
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
            # 登录态丢失 / 风控信号 → 进入冷却，避免反复重登/重试加重封禁
            if isinstance(res, dict):
                if res.get("error") == "未登录":
                    self._enter_cooldown(s.get("login_cooldown_minutes", 240), "登录态丢失（疑似被踢下线）")
                elif res.get("risk"):
                    self._enter_cooldown(s.get("risk_cooldown_minutes", 60), "风控信号")
            # 触发风控信号时不继续打招呼，先退避
            if (isinstance(res, dict) and "error" not in res
                    and not res.get("risk") and s.get("greet_enabled")):
                self.greeter.run_once(s, stop_check=self.stop_evt.is_set)
            self._stats()
        except Exception as e:
            self._log("本轮抓取异常：%s" % e)
        self._status("本轮完成，等待下次")
        return res
