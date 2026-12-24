# -*- coding: utf-8 -*-
"""tkinter 桌面界面。"""

import os
import threading
import time
from queue import Queue
from tkinter import (
    Tk, StringVar, IntVar, BooleanVar, Menu, END, BOTH, X, Y, LEFT, RIGHT, TOP, BOTTOM,
    filedialog, messagebox,
)
from tkinter import ttk

from . import app_config, storage
from .browser_mgr import BrowserManager
from .greeter import Greeter
from .scraper import Scraper
from .scheduler import Scheduler


class App:
    def __init__(self, root: Tk):
        self.root = root
        root.title(app_config.APP_TITLE)
        root.geometry("1200x740")
        root.minsize(1080, 640)

        self.settings = app_config.load_settings()
        self.q = Queue()

        self._build_vars()
        self._build_ui()

        self.bm = BrowserManager(log=self._log_threadsafe, on_verify=self._on_verify)
        self.scraper = Scraper(self.bm, self._log_threadsafe)
        self.greeter = Greeter(self.bm, self._log_threadsafe)
        self.scheduler = Scheduler(
            self.bm, self.scraper, self.greeter,
            settings_provider=self.collect_settings, queue=self.q,
        )

        self._drain_queue()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._refresh_stats()
        self._log("应用已启动。点击『开始』后会先打开浏览器并要求登录。")

    # ---------------- 变量 ----------------
    def _build_vars(self):
        s = self.settings
        cities0 = app_config.parse_city_list(s.get("city_code", "") or "")
        self.var_city_code = StringVar(value=",".join(c for c, _ in cities0))
        self.var_city_display = StringVar(value="已选城市：" + "、".join(nm for _, nm in cities0))
        self.var_city_btn = StringVar(value="选择城市")
        self.city_menu_vars = {code: BooleanVar(value=False) for code in app_config.CITY_CODES.values()}
        self._refresh_city_display()
        self.var_keyword = StringVar(value=s.get("keyword", ""))
        self.var_smin = StringVar(value=str(s.get("salary_min", "") or ""))
        self.var_smax = StringVar(value=str(s.get("salary_max", "") or ""))
        self.var_boss = StringVar(value=s.get("boss_active", app_config.BOSS_ACTIVE_ALL))
        self.var_pages = StringVar(value=str(s.get("max_pages", 5)))
        self.var_greet = BooleanVar(value=bool(s.get("greet_enabled")))
        self.var_greet_max = StringVar(value=str(s.get("greet_max_per_round", 5)))
        self.var_interval = StringVar(value=str(s.get("interval_seconds", 300)))
        self.var_jitter = StringVar(value=str(s.get("jitter_seconds", 15)))
        self.var_status = StringVar(value="未开始")
        self.var_title_exclude = StringVar(value=s.get("title_exclude_keywords", "") or "")
        self.var_title_whitelist = StringVar(value=s.get("title_whitelist_keywords", "") or "")
        self.var_quiet = StringVar(value=s.get("quiet_periods", "") or "")
        self.var_pace = StringVar(value=s.get("pace_level", "平衡") or "平衡")
        self.var_auto_slider = BooleanVar(value=bool(s.get("auto_slider")))
        self.var_prevent_sleep = BooleanVar(value=bool(s.get("prevent_sleep", True)))
        self.var_whitelist_match_body = BooleanVar(value=bool(s.get("whitelist_match_body", True)))
        self.var_login_cooldown = StringVar(value=str(s.get("login_cooldown_minutes", 240)))
        self.var_risk_cooldown = StringVar(value=str(s.get("risk_cooldown_minutes", 60)))

    # ---------------- 界面 ----------------
    def _build_ui(self):
        pad = {"padx": 6, "pady": 4}

        # 顶部状态栏
        top = ttk.Frame(self.root)
        top.pack(side=TOP, fill=X)
        ttk.Label(top, text="状态：").pack(side=LEFT, padx=(10, 2), pady=8)
        ttk.Label(top, textvariable=self.var_status, foreground="#1976D2").pack(side=LEFT, pady=8)
        self.lbl_stats = ttk.Label(top, text="")
        self.lbl_stats.pack(side=RIGHT, padx=10, pady=8)

        # 筛选区
        f1 = ttk.LabelFrame(self.root, text="筛选条件")
        f1.pack(side=TOP, fill=X, padx=8, pady=6)

        ttk.Label(f1, text="城市：").grid(row=0, column=0, sticky="e", **pad)
        city_btn = ttk.Menubutton(f1, textvariable=self.var_city_btn, width=14)
        city_btn.grid(row=0, column=1, **pad)
        city_menu = Menu(city_btn, tearoff=0)
        for name, code in app_config.CITY_CODES.items():
            city_menu.add_checkbutton(label=name, variable=self.city_menu_vars[code],
                                      command=lambda c=code: self._on_city_menu_toggle(c))
        city_btn.config(menu=city_menu)
        ttk.Label(f1, text="城市代码：").grid(row=0, column=2, sticky="e", **pad)
        city_code_entry = ttk.Entry(f1, textvariable=self.var_city_code, width=18)
        city_code_entry.grid(row=0, column=3, **pad)
        city_code_entry.bind("<KeyRelease>", self._on_city_code_edit)
        ttk.Label(f1, textvariable=self.var_city_display, foreground="gray").grid(
            row=0, column=7, sticky="w", **pad)

        ttk.Label(f1, text="岗位关键词：").grid(row=0, column=4, sticky="e", **pad)
        ttk.Entry(f1, textvariable=self.var_keyword, width=22).grid(row=0, column=5, **pad)

        ttk.Label(f1, text="Boss活跃：").grid(row=1, column=0, sticky="e", **pad)
        ttk.Combobox(f1, textvariable=self.var_boss, width=12,
                     values=app_config.BOSS_ACTIVE_CHOICES, state="readonly"
                     ).grid(row=1, column=1, **pad)

        ttk.Label(f1, text="薪资下限(K)：").grid(row=1, column=2, sticky="e", **pad)
        ttk.Entry(f1, textvariable=self.var_smin, width=8).grid(row=1, column=3, **pad)
        ttk.Label(f1, text="上限(K)：").grid(row=1, column=4, sticky="e", **pad)
        ttk.Entry(f1, textvariable=self.var_smax, width=8).grid(row=1, column=5, **pad)

        ttk.Label(f1, text="抓取页数：").grid(row=2, column=0, sticky="e", **pad)
        ttk.Entry(f1, textvariable=self.var_pages, width=8).grid(row=2, column=1, **pad)
        ttk.Label(f1, text="抓取间隔(秒)：").grid(row=2, column=2, sticky="e", **pad)
        ttk.Entry(f1, textvariable=self.var_interval, width=8).grid(row=2, column=3, **pad)
        ttk.Label(f1, text="随机抖动(±秒)：").grid(row=2, column=4, sticky="e", **pad)
        ttk.Entry(f1, textvariable=self.var_jitter, width=8).grid(row=2, column=5, **pad)
        ttk.Label(f1, text="节奏档位：").grid(row=2, column=6, sticky="e", **pad)
        ttk.Combobox(f1, textvariable=self.var_pace, width=8,
                     values=app_config.PACE_LEVELS, state="readonly"
                     ).grid(row=2, column=7, **pad)
        ttk.Checkbutton(f1, text="自动滑块", variable=self.var_auto_slider).grid(
            row=2, column=8, sticky="w", **pad)
        ttk.Checkbutton(f1, text="阻止系统睡眠", variable=self.var_prevent_sleep).grid(
            row=2, column=9, sticky="w", **pad)

        ttk.Label(f1, text="标题排除关键字：").grid(row=3, column=0, sticky="e", **pad)
        ttk.Entry(f1, textvariable=self.var_title_exclude, width=24).grid(
            row=3, column=1, columnspan=2, sticky="ew", **pad)
        ttk.Label(f1, text="静默时段：").grid(row=3, column=3, sticky="e", **pad)
        ttk.Entry(f1, textvariable=self.var_quiet, width=26).grid(
            row=3, column=4, columnspan=2, sticky="ew", **pad)

        ttk.Label(f1, text="标题白名单关键字：").grid(row=4, column=0, sticky="e", **pad)
        ttk.Entry(f1, textvariable=self.var_title_whitelist, width=24).grid(
            row=4, column=1, columnspan=2, sticky="ew", **pad)
        ttk.Label(f1, text="白名单：逗号/换行分隔，命中任一才保留；留空则不限制。",
                  foreground="gray").grid(row=4, column=3, columnspan=3, sticky="w", **pad)
        ttk.Checkbutton(f1, text="正文也匹配白名单", variable=self.var_whitelist_match_body).grid(
            row=4, column=6, sticky="w", **pad)

        ttk.Label(f1, text="登录冷却(分)：").grid(row=5, column=0, sticky="e", **pad)
        ttk.Entry(f1, textvariable=self.var_login_cooldown, width=7).grid(row=5, column=1, **pad)
        ttk.Label(f1, text="风控冷却(分)：").grid(row=5, column=2, sticky="e", **pad)
        ttk.Entry(f1, textvariable=self.var_risk_cooldown, width=7).grid(row=5, column=3, **pad)
        ttk.Label(f1, text="检测到被踢/风控后停止操作冷却，避免反复重登加重封禁；停止再开始可立即重试。",
                  foreground="gray").grid(row=5, column=4, columnspan=5, sticky="w", **pad)

        ttk.Label(f1, text="城市：下拉可勾选多个，或城市代码框英文逗号分隔多个；留空默认全国。  "
                        "岗位关键词：多个用英文逗号分隔（如 go,golang,python），逐个搜索合并结果；留空抓默认列表。  "
                        "标题排除：逗号/换行分隔，命中任一即排除（如 外包,实习）。  "
                        "静默时段：每行 HH:MM-HH:MM，支持跨天（如 23:00-09:00）；期间不抓取、允许系统睡眠并关闭浏览器。  "
                        "节奏档位：越慢越像真人越安全（刚被封建议保守/平衡）；自动滑块默认关，遇验证请手动完成。",
                  foreground="gray").grid(row=6, column=0, columnspan=9, sticky="w", **pad)
        f1.columnconfigure(5, weight=1)

        # 打招呼区
        f2 = ttk.LabelFrame(self.root, text="自动打招呼（可选）")
        f2.pack(side=TOP, fill=X, padx=8, pady=6)
        ttk.Checkbutton(f2, text="启用自动打招呼", variable=self.var_greet).grid(
            row=0, column=0, sticky="w", **pad)
        ttk.Label(f2, text="每轮最多：").grid(row=0, column=1, sticky="e", **pad)
        ttk.Entry(f2, textvariable=self.var_greet_max, width=8).grid(row=0, column=2, **pad)
        ttk.Label(f2, text="快捷招呼语（每行一句，随机选用）：").grid(
            row=1, column=0, columnspan=3, sticky="w", **pad)
        self.txt_phrases = tk_text(f2, height=4)
        self.txt_phrases.grid(row=2, column=0, columnspan=6, sticky="ew", **pad)
        self.txt_phrases.insert("1.0", self.settings.get("greet_phrases", ""))
        f2.columnconfigure(5, weight=1)

        # 控制按钮区
        f3 = ttk.Frame(self.root)
        f3.pack(side=TOP, fill=X, padx=8, pady=6)
        self.btn_start = ttk.Button(f3, text="开始", command=self._on_start)
        self.btn_start.pack(side=LEFT, padx=4)
        self.btn_stop = ttk.Button(f3, text="停止", command=self._on_stop, state="disabled")
        self.btn_stop.pack(side=LEFT, padx=4)
        self.btn_now = ttk.Button(f3, text="立即抓一次", command=self._on_run_now)
        self.btn_now.pack(side=LEFT, padx=4)
        self.btn_verify = ttk.Button(f3, text="我已完成验证/登录", command=self._on_verify_done)
        self.btn_verify.pack(side=LEFT, padx=4)
        ttk.Button(f3, text="导出 Excel", command=self._on_export).pack(side=LEFT, padx=4)
        ttk.Button(f3, text="导出原始数据(CSV)", command=self._on_export_raw).pack(side=LEFT, padx=4)
        ttk.Button(f3, text="打开数据目录", command=self._on_open_dir).pack(side=LEFT, padx=4)

        # 日志区
        f4 = ttk.LabelFrame(self.root, text="运行日志")
        f4.pack(side=TOP, fill=BOTH, expand=True, padx=8, pady=6)
        self.txt_log = tk_text(f4, height=18)
        self.txt_log.pack(side=LEFT, fill=BOTH, expand=True, padx=4, pady=4)
        sb = ttk.Scrollbar(f4, command=self.txt_log.yview)
        sb.pack(side=RIGHT, fill=Y)
        self.txt_log.config(yscrollcommand=sb.set)

    # ---------------- 事件 ----------------
    def _on_city_menu_toggle(self, code):
        # 勾选/取消下拉城市项后，按勾选状态重建城市代码列表（保持字典顺序）
        codes = [c for c, v in self.city_menu_vars.items() if v.get()]
        self.var_city_code.set(",".join(codes) if codes else "100010000")
        self._refresh_city_display()

    def _on_city_code_edit(self, _evt=None):
        # 手动编辑城市代码框时，同步刷新展示与下拉勾选状态
        self._refresh_city_display()

    def _refresh_city_display(self):
        cities = app_config.parse_city_list(self.var_city_code.get())
        names = [nm for _, nm in cities]
        self.var_city_display.set("已选城市：" + "、".join(names))
        # 同步下拉勾选状态（兼容手动编辑代码框）
        selected = {c for c, _ in cities}
        for code, var in self.city_menu_vars.items():
            var.set(code in selected)
        # 下拉按钮摘要
        if len(names) <= 2:
            self.var_city_btn.set("、".join(names) if names else "选择城市")
        else:
            self.var_city_btn.set("、".join(names[:2]) + " +%d" % (len(names) - 2))

    def collect_settings(self) -> dict:
        s = {
            "city_code": self.var_city_code.get().strip(),
            "city_name": ",".join(nm for _, nm in app_config.parse_city_list(self.var_city_code.get())),
            "keyword": self.var_keyword.get().strip(),
            "salary_min": self.var_smin.get().strip(),
            "salary_max": self.var_smax.get().strip(),
            "boss_active": self.var_boss.get(),
            "max_pages": self._to_int(self.var_pages.get(), 5),
            "greet_enabled": self.var_greet.get(),
            "greet_phrases": self.txt_phrases.get("1.0", END).strip(),
            "greet_max_per_round": self._to_int(self.var_greet_max.get(), 5),
            "interval_seconds": self._to_int(self.var_interval.get(), 300),
            "jitter_seconds": self._to_int(self.var_jitter.get(), 15),
            "title_exclude_keywords": self.var_title_exclude.get().strip(),
            "title_whitelist_keywords": self.var_title_whitelist.get().strip(),
            "quiet_periods": self.var_quiet.get().strip(),
            "pace_level": self.var_pace.get() or "平衡",
            "auto_slider": self.var_auto_slider.get(),
            "prevent_sleep": self.var_prevent_sleep.get(),
            "whitelist_match_body": self.var_whitelist_match_body.get(),
            "login_cooldown_minutes": self._to_int(self.var_login_cooldown.get(), 240),
            "risk_cooldown_minutes": self._to_int(self.var_risk_cooldown.get(), 60),
        }
        app_config.save_settings(s)
        return s

    def _on_start(self):
        self.collect_settings()
        # 重新开始时，把此前因过滤条件被标记跳过的岗位重置，让它们按新条件重新评估
        try:
            n = storage.reset_skipped()
            if n:
                self._log("已重置 %d 条此前被过滤跳过的岗位，将按当前条件重新评估。" % n)
        except Exception:
            pass
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.btn_now.config(state="normal")
        self.scheduler.start()

    def _on_stop(self):
        self.scheduler.stop()
        self.btn_start.config(state="normal")
        self.btn_stop.config(state="disabled")
        self.btn_now.config(state="disabled")

    def _on_run_now(self):
        self.collect_settings()
        # 改完条件立即抓一次时，也重置被跳过的岗位，使其按新条件重新评估
        try:
            storage.reset_skipped()
        except Exception:
            pass
        if not self.scheduler.is_running():
            self._on_start()
        self.scheduler.run_now()

    def _on_verify_done(self):
        self.bm.notify_manual_done()
        self._log("收到：已完成验证/登录，继续运行。")

    def _on_export(self):
        ts = time.strftime("%Y%m%d_%H%M%S")
        default = os.path.join(os.path.expanduser("~"), "Desktop", "岗位数据_%s.xlsx" % ts)
        path = filedialog.asksaveasfilename(
            defaultextension=".xlsx",
            filetypes=[("Excel 文件", "*.xlsx")],
            initialfile=os.path.basename(default),
            initialdir=os.path.dirname(default),
        )
        if not path:
            return
        try:
            n = storage.export_excel(path)
            messagebox.showinfo("导出完成", "已导出 %d 条岗位到：\n%s" % (n, path))
        except Exception as e:
            messagebox.showerror("导出失败", str(e))

    def _on_export_raw(self):
        try:
            st = storage.raw_stats()
        except Exception:
            st = {"total": 0, "passed": 0, "today": 0}
        ts = time.strftime("%Y%m%d_%H%M%S")
        default = os.path.join(os.path.expanduser("~"), "Desktop", "原始岗位数据_%s.csv" % ts)
        path = filedialog.asksaveasfilename(
            defaultextension=".csv",
            filetypes=[("CSV 文件", "*.csv")],
            initialfile=os.path.basename(default),
            initialdir=os.path.dirname(default),
        )
        if not path:
            return
        try:
            n = storage.export_raw_csv(path)
            messagebox.showinfo(
                "导出完成",
                "已导出 %d 条过滤前原始数据到：\n%s\n\n"
                "（累计 %d 条，其中通过过滤 %d 条，今日抓取 %d 条）\n\n"
                "提示：若『是否通过过滤』列全为『否』，说明是过滤条件把数据筛掉了，"
                "可参考『薪资原文/解析』『活跃度等级』列调整筛选条件。"
                % (n, path, st["total"], st["passed"], st["today"])
            )
        except Exception as e:
            messagebox.showerror("导出失败", str(e))

    def _on_open_dir(self):
        try:
            os.startfile(str(app_config.app_dir()))
        except Exception as e:
            messagebox.showerror("打开失败", str(e))

    def _on_close(self):
        try:
            self.scheduler.stop()
        except Exception:
            pass
        try:
            self.bm.stop()
        except Exception:
            pass
        self.root.destroy()

    # ---------------- 日志 ----------------
    # ---------------- 日志 ----------------
    def _log(self, text: str):
        """主线程内直接写日志（初始化、按钮回调等 UI 线程调用）。"""
        self._append_log(text)

    def _log_threadsafe(self, text: str):
        """后台线程写日志：推入队列，由主线程 _drain_queue 消费。"""
        self.q.put(("log", text))


    def _on_verify(self, need: bool):
        self.q.put(("verify", need))

    def _drain_queue(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self._append_log(payload)
                elif kind == "status":
                    self.var_status.set(payload)
                elif kind == "stats":
                    self._show_stats(payload)
                elif kind == "verify":
                    if payload:
                        self.var_status.set("等待人工完成验证/登录")
                        self._append_log("⚠ 需要人工完成验证或登录，完成后点『我已完成验证/登录』。")
                        self.btn_verify.config(state="normal")
                    else:
                        self.btn_verify.config(state="normal")
        except Exception:
            pass
        self.root.after(150, self._drain_queue)

    def _append_log(self, text: str):
        ts = time.strftime("%H:%M:%S")
        self.txt_log.insert(END, "[%s] %s\n" % (ts, text))
        self.txt_log.see(END)

    def _refresh_stats(self):
        self._show_stats(storage.stats())

    def _show_stats(self, st: dict):
        self.lbl_stats.config(
            text="累计 %d 条 | 已打招呼 %d | 今日发现 %d" % (
                st.get("total", 0), st.get("greeted", 0), st.get("today_seen", 0)))

    @staticmethod
    def _to_int(v, default):
        try:
            return int(str(v).strip())
        except Exception:
            return default


def tk_text(parent, **kw):
    from tkinter import Text
    return Text(parent, wrap="word", font=("Microsoft YaHei UI", 9), **kw)
