# -*- coding: utf-8 -*-
"""自动打招呼：基于配置的快捷短语，对未沟通过的岗位发起沟通。

以可观察的页面信号判断是否发送成功，失败只记录不中断。
"""

import random
import time
from typing import Callable, List

from . import app_config, storage
from .browser_mgr import BrowserManager


class Greeter:
    def __init__(self, bm: BrowserManager, log: Callable[[str], None]):
        self.bm = bm
        self.log = log
        # 本地文件硬门禁：已打招呼的岗位 ID 集合，启动时加载到内存
        self._greeted_file_ids = storage.load_greeted_ids()
        # 把本地记录同步回数据库（防止 DB 的 greeted 标记丢失）
        try:
            n = storage.sync_greeted_from_file()
            if n:
                self.log("已从本地打招呼记录同步 %d 条到数据库。" % n)
        except Exception:
            pass

    def _phrases(self, raw: str) -> List[str]:
        return [p.strip() for p in (raw or "").splitlines() if p.strip()]

    def _log_chat_diag(self, page, job: dict):
        """找不到聊天输入框时，打印当前页面信息与候选元素，帮助定位真实选择器。"""
        try:
            url = page.url
            title = page.title()
        except Exception:
            url, title = "?", "?"
        self.log("岗位[%s]未找到聊天输入框。诊断：url=%s | title=%s" % (
            job.get("job_name"), url, title))
        try:
            info = page.evaluate(
                """() => {
                    const out = [];
                    document.querySelectorAll('textarea, [contenteditable="true"], [contenteditable=""]').forEach(el => {
                        out.push({tag: el.tagName, id: el.id || '', cls: (el.className||'').toString().slice(0,60), ph: el.getAttribute('placeholder') || ''});
                    });
                    return out.slice(0, 12);
                }"""
            )
            if info:
                for it in info:
                    self.log("  候选输入框 → tag=%s id=%s class=%s placeholder=%s" % (
                        it.get("tag"), it.get("id"), it.get("cls"), it.get("ph")))
            else:
                self.log("  页面上未发现任何 textarea / contenteditable 元素（聊天窗可能未打开或在 iframe 中）")
        except Exception as e:
            self.log("  诊断信息采集失败：%s" % e)

    # ---------- Boss 侧已沟通硬门禁 ----------
    def _mark_already_greeted(self, job: dict, reason: str) -> None:
        """Boss 侧确认已沟通过：本地标记为已打招呼，避免重复发送。"""
        eid = str(job.get("encrypt_job_id") or "")
        if not eid:
            return
        try:
            storage.mark_greeted(eid)
            storage.save_greeted_id(eid, job.get("job_name") or "")
            self._greeted_file_ids.add(eid)
        except Exception:
            pass
        name = job.get("job_name") or (eid[-6:] if eid else "?")
        self.log("岗位[%s] %s，判定已沟通过，跳过重复发送。" % (name, reason))

    def _chat_has_my_message(self, page) -> bool:
        """Boss 侧真相：当前聊天会话是否已存在我方发送的消息（轮询最多约 1.5s）。"""
        sel = ".message-item.item-myself, .item-myself, [class*='item-myself']"
        for _ in range(3):
            try:
                if page.locator(sel).count() > 0:
                    return True
            except Exception:
                return False
            time.sleep(0.5)
        return False

    def run_once(self, settings: dict, stop_check=None) -> dict:
        self.stop_check = stop_check
        self.auto_slider = bool(settings.get("auto_slider"))
        if not settings.get("greet_enabled"):
            return {"done": 0}
        phrases = self._phrases(settings.get("greet_phrases") or "")
        if not phrases:
            self.log("未配置打招呼语，跳过打招呼。")
            return {"done": 0}
        limit = max(0, int(settings.get("greet_max_per_round") or 5))
        if limit <= 0:
            return {"done": 0}
        # 多取一些候选，避免被旧垃圾岗位占满本轮配额
        fetch_limit = max(limit * 3, 20)
        jobs = storage.get_ungreeted(fetch_limit)
        self.log("DB 取到 %d 条待打招呼（greeted=0）岗位。" % len(jobs))
        # 硬门禁：本地文件已记录打过招呼的岗位，绝不重复打招呼
        pending = []
        for job in jobs:
            eid = str(job.get("encrypt_job_id") or "")
            name = job.get("job_name") or eid
            short = (eid[-6:] if eid else "?")
            if eid and eid in self._greeted_file_ids:
                self.log("跳过（本地已打招呼记录）：%s [%s]" % (name, short))
                continue
            pending.append(job)
        jobs = pending
        # 用当前过滤条件再筛一遍（旧数据是条件生效前入库的，也必须过一遍，防止漏打招呼给垃圾岗位）。
        # 白名单单独分派：标题命中 → 直接打招呼；标题未命中 → 若开启正文匹配，
        # 留到打开详情页后校验正文（见 _greet_one），否则当场跳过。
        whitelist_kw = settings.get("title_whitelist_keywords") or ""
        match_body = bool(settings.get("whitelist_match_body", True))
        greet_queue = []   # 标题已命中白名单，直接打招呼
        body_check = []    # 标题未命中，待详情页正文校验
        if jobs:
            skipped = 0
            for job in jobs:
                name = job.get("job_name") or ""
                # 快过滤：黑名单 / 薪资 / Boss活跃（列表数据即可判断，不含白名单）
                reason = ""
                if app_config.title_excluded(name, settings.get("title_exclude_keywords") or ""):
                    reason = "命中标题黑名单"
                elif not app_config.salary_in_range(job.get("salary_desc") or "",
                                                    settings.get("salary_min") or "",
                                                    settings.get("salary_max") or ""):
                    reason = "薪资不符"
                elif not app_config.boss_match_filter(job.get("active_time_desc") or "",
                                                      settings.get("boss_active") or app_config.BOSS_ACTIVE_ALL):
                    reason = "Boss活跃度不符"
                if reason:
                    eid = str(job.get("encrypt_job_id") or "")
                    self.log("跳过（%s）：%s" % (reason, name))
                    if eid:
                        storage.mark_skipped(eid)  # 标记已过滤跳过，下轮不再取
                    skipped += 1
                    continue
                # 白名单分派
                if app_config.title_matches_whitelist(name, whitelist_kw):
                    greet_queue.append(job)
                elif match_body and whitelist_kw:
                    body_check.append(job)
                else:
                    eid = str(job.get("encrypt_job_id") or "")
                    self.log("跳过（标题白名单未命中）：%s" % name)
                    if eid:
                        storage.mark_skipped(eid)
                    skipped += 1
            jobs = greet_queue + body_check
            if skipped:
                self.log("过滤条件筛掉 %d 条（已标记跳过，不再重复处理）。" % skipped)
            if body_check:
                self.log("其中 %d 条标题未命中白名单，将在打开详情页后校验正文。" % len(body_check))
        if not jobs:
            self.log("没有可打招呼的岗位（本地记录/过滤条件均已筛完）。")
            return {"done": 0}
        # 本轮只取前 limit 个通过过滤的岗位去打招呼（标题命中的优先）
        jobs = jobs[:limit]
        # 列出每个岗位名 + ID 短码（后6位），方便比对是否同一岗位被重复处理
        self.log("本轮尝试打招呼 %d 个岗位：%s" % (
            len(jobs), "、".join(
                "%s[%s]" % (j.get("job_name") or "?", str(j.get("encrypt_job_id") or "")[-6:])
                for j in jobs)))

        done = 0
        for job in jobs:
            try:
                if self._greet_one(job, phrases, whitelist_kw, match_body):
                    eid = str(job["encrypt_job_id"])
                    storage.mark_greeted(eid)          # 写 DB
                    storage.save_greeted_id(eid, job.get("job_name") or "")  # 写本地文件
                    self._greeted_file_ids.add(eid)    # 更新内存集合
                    done += 1
            except Exception as e:
                self.log("打招呼异常（%s）：%s" % (job.get("job_name"), e))
            # 限速：每次沟通间随机停顿（可被停止中断）
            self.bm._wait(random.uniform(4.0, 8.0), self.stop_check)
        self.log("本轮打招呼完成：成功 %d / %d。" % (done, len(jobs)))
        return {"done": done, "total": len(jobs)}

    def _greet_one(self, job: dict, phrases: List[str], whitelist_kw: str = "",
                   match_body: bool = True) -> bool:
        eid = job["encrypt_job_id"]
        detail_url = "https://www.zhipin.com/job_detail/%s.html" % eid
        self.bm.handle_verification(auto_slider=self.auto_slider, stop_check=self.stop_check)
        self.bm.navigate(detail_url)
        # 打开详情后先停一下读岗位，再点沟通（更像真人）
        self.bm.dwell_read(2, 5, wander=True, stop_check=self.stop_check)

        # 正文白名单二次校验：标题未命中的岗位，看详情正文是否命中关键字；未命中则跳过不打招呼
        if match_body and whitelist_kw and not app_config.title_matches_whitelist(
                job.get("job_name") or "", whitelist_kw):
            body = self.bm.extract_job_detail_text()
            if not app_config.matches_whitelist(
                    (job.get("job_name") or "") + "\n" + body, whitelist_kw):
                eid_str = str(job.get("encrypt_job_id") or "")
                self.log("正文未命中白名单，跳过：%s" % (job.get("job_name") or eid_str))
                if eid_str:
                    storage.mark_skipped(eid_str)
                return False
            self.log("正文命中白名单关键字，继续打招呼：%s" % (job.get("job_name") or ""))

        # 1) 点「立即沟通 / 打招呼」（聊天窗可能在新标签页打开）
        start = self.bm.page.locator(
            ".btn-startchat, .start-chat-btn, a.btn-startchat, [class*='startchat']"
        ).first
        try:
            start.wait_for(state="visible", timeout=8000)
        except Exception:
            self.log("岗位[%s]未找到沟通按钮，跳过。" % job.get("job_name"))
            return False
        # Boss 侧硬门禁①：按钮文案变为「继续沟通/已沟通」说明此前已打招呼，直接标记跳过
        try:
            btn_text = (start.inner_text() or "").strip()
        except Exception:
            btn_text = ""
        if any(k in btn_text for k in ["继续沟通", "已沟通", "再次沟通", "继续聊天", "查看沟通"]):
            self._mark_already_greeted(job, "Boss按钮显示「%s」" % btn_text)
            return True
        before = set(self.bm.context.pages)
        self.bm.human_click(start)
        time.sleep(random.uniform(1.5, 2.8))

        # 确定聊天窗所在页面：优先新打开的标签页，否则当前页
        new_pages = [p for p in self.bm.context.pages if p not in before]
        target = new_pages[-1] if new_pages else self.bm.page
        if new_pages:
            self.log("聊天窗在新标签页打开，已切换。")
            self.bm.page = target  # 后续 bm 方法都在聊天页操作

        if self.bm.detect_verification():
            self.bm.handle_verification(auto_slider=self.auto_slider, stop_check=self.stop_check)

        # Boss 侧硬门禁②：会话里若已存在我方消息，说明此前已打招呼，标记跳过绝不重发
        if self._chat_has_my_message(target):
            self._mark_already_greeted(job, "Boss会话已有我方消息")
            return True

        # 2) 定位输入框（在聊天页 target 上找）
        input_loc = None
        matched_sel = None
        for sel in app_config.CHAT_INPUT_SELECTORS:
            try:
                if target.locator(sel).count() > 0:
                    input_loc = target.locator(sel).first
                    matched_sel = sel
                    break
            except Exception:
                continue
        if input_loc is None:
            self._log_chat_diag(target, job)
            return False
        self.log("岗位[%s]聊天输入框定位成功（选择器：%s）。" % (
            job.get("job_name"), matched_sel))

        # 3) 随机选一句话输入并发送
        phrase = random.choice(phrases)
        self.bm.human_type(input_loc, phrase)
        time.sleep(random.uniform(0.6, 1.2))

        sent = False
        # 优先回车
        try:
            input_loc.press("Enter")
            sent = True
        except Exception:
            pass
        if not sent:
            for sel in app_config.SEND_BTN_SELECTORS:
                try:
                    if self.bm.page.locator(sel).count() > 0:
                        self.bm.human_click(self.bm.page.locator(sel))
                        sent = True
                        break
                except Exception:
                    continue
        if not sent:
            self.log("岗位[%s]未找到发送按钮/回车失败，跳过。" % job.get("job_name"))
            return False

        time.sleep(random.uniform(1.5, 2.5))

        # 4) 可核验信号：是否出现我方消息 / 输入框已清空
        ok = False
        try:
            mine = self.bm.page.locator(".message-item.item-myself, .item-myself").count()
            if mine > 0:
                ok = True
        except Exception:
            pass
        if not ok:
            try:
                val = input_loc.input_value()
                ok = (not val) or (val != phrase)
            except Exception:
                ok = True  # 取不到值时不阻塞，默认已发送
        if ok:
            self.log("已向「%s @ %s」发送招呼（%s）。" % (
                job.get("boss_name"), job.get("brand_name"), job.get("job_name") or "未知岗位"))
        else:
            self.log("岗位[%s]发送后未检测到确认信号，仍标记为已沟通。" % job.get("job_name"))
        return True
