# -*- coding: utf-8 -*-
"""岗位抓取：拦截 Boss 直聘 joblist JSON 接口，翻页，客户端过滤，去重入库。"""

import random
import time
from typing import Callable

from . import app_config, storage
from .browser_mgr import BrowserManager


def search_url(keyword: str, city_code: str, page: int = 1) -> str:
    from urllib.parse import quote
    q = quote(keyword.strip()) if keyword else ""
    params = []
    if q:
        params.append("query=%s" % q)
    if city_code:
        params.append("city=%s" % city_code)
    if page > 1:
        params.append("page=%d" % page)
    qs = ("?" + "&".join(params)) if params else ""
    return "https://www.zhipin.com/web/geek/job%s" % qs


def _extract_active(job: dict) -> str:
    return app_config.extract_active_text(job)


class Scraper:
    def __init__(self, bm: BrowserManager, log: Callable[[str], None]):
        self.bm = bm
        self.log = log
        self.risk = False
        self.stop_check = None
        self.auto_slider = False

    def run_once(self, settings: dict, stop_check=None) -> dict:
        """执行一轮抓取。返回统计 dict（含 risk 字段标记是否触发风控信号）。"""
        self.stop_check = stop_check
        self.auto_slider = bool(settings.get("auto_slider"))
        self.pace = app_config.get_pace(settings.get("pace_level") or "平衡")

        cities = app_config.parse_city_list(settings.get("city_code") or "")
        keywords = app_config.parse_keyword_list(settings.get("keyword") or "")
        salary_min = settings.get("salary_min") or ""
        salary_max = settings.get("salary_max") or ""
        boss_active = settings.get("boss_active") or app_config.BOSS_ACTIVE_ALL
        max_pages = max(1, int(settings.get("max_pages") or 5))
        title_exclude_kw = settings.get("title_exclude_keywords") or ""
        title_whitelist_kw = settings.get("title_whitelist_keywords") or ""
        match_body = bool(settings.get("whitelist_match_body", True))

        self.risk = False
        pages_done = 0
        page_cap = int(self.pace.get("max_pages_per_round") or 999)
        # Tier2：每翻若干页插一次长发呆，打破"每页节奏完全一致"的机械感
        self._pages_since_long = 0
        self._long_dwell_at = random.randint(5, 8)

        # Tier3：每轮打乱城市/关键词遍历顺序（不减少覆盖，只消除"严格 1→2→3"的机械指纹）
        random.shuffle(cities)
        random.shuffle(keywords)
        city_labels = [nm for _, nm in cities]
        self.log("开始抓取：城市=%s 关键词=%s 每个城市x关键词页数=%d 节奏=%s（单轮页数上限=%d）" % (
            city_labels, keywords, max_pages, settings.get("pace_level") or "平衡", page_cap))

        if not self.bm.ensure_login():
            self.log("登录失败，本轮中止。")
            return {"error": "未登录", "risk": self.risk}

        total = 0
        new_count = 0
        kept = 0
        salary_fail_total = 0
        boss_fail_total = 0
        title_fail_total = 0
        whitelist_fail_total = 0
        body_pending_total = 0  # 本轮标题未命中但已入库、待打招呼时正文验证的条数
        all_kept = []  # 本轮所有通过过滤的岗位（已去重），用于日志汇总
        seen_kept_ids = set()  # 本轮已保留的岗位 id（跨页/同页去重）
        dedup_total = 0  # 本轮因重复被去重的条数
        for ci, (city_code, city_name) in enumerate(cities, 1):
            if self.risk or self._stopped():
                break
            if len(cities) > 1:
                self.log("—— 城市 %d/%d：%s ——" % (ci, len(cities), city_name))
            city_kept = []  # 本城市通过过滤的岗位（跨关键词/页去重后），用于末尾集中浏览详情
            for ki, kw in enumerate(keywords, 1):
                if self.risk or self._stopped():
                    break
                if len(keywords) > 1:
                    self.log("—— 关键词 %d/%d：%s ——" % (ki, len(keywords), kw or "(默认)"))
                for page in range(1, max_pages + 1):
                    if self.risk or self._stopped() or pages_done >= page_cap:
                        if pages_done >= page_cap and not self.risk:
                            self.log("达到单轮页数上限 %d，停止翻页（降速防风控）。" % page_cap)
                        break
                    encountered, resolved = self.bm.handle_verification(
                        auto_slider=self.auto_slider, stop_check=self.stop_check)
                    if encountered:
                        self.risk = True
                        self.log("⚠ 检测到人机验证，风控信号触发，本轮提前结束（下一轮将退避）。")
                        break
                    jobs = self._fetch_page(kw, city_code, page)
                    if not jobs:
                        self.log("第 %d 页无数据，停止翻页（可能未登录/被风控/接口未返回）。" % page)
                        break
                    pages_done += 1

                    # ---- 逐条件过滤并统计每步筛掉多少 ----
                    salary_fail = 0
                    boss_fail = 0
                    title_fail = 0
                    whitelist_fail = 0
                    body_pending_page = 0
                    dedup_page = 0
                    kept_jobs = []
                    kept_ids = set()
                    samples = []
                    page_results = []  # (job, keep, reason) 记录每条岗位的过滤结果，供日志排查
                    for job in jobs:
                        total += 1
                        salary_desc = job.get("salaryDesc") or ""
                        active = _extract_active(job)
                        job_name = job.get("jobName") or ""
                        ok_salary = app_config.salary_in_range(salary_desc, salary_min, salary_max)
                        ok_boss = app_config.boss_match_filter(active, boss_active)
                        reason = ""
                        body_pending = False
                        if not ok_salary:
                            reason = "薪资不符"
                        elif not ok_boss:
                            reason = "Boss活跃度不符"
                        elif app_config.title_excluded(job_name, title_exclude_kw):
                            reason = "标题排除"
                        elif not app_config.title_matches_whitelist(job_name, title_whitelist_kw):
                            # 标题未命中白名单：开启正文匹配时先入库，待打招呼打开详情页再校验正文；否则当场丢弃
                            whitelist_fail += 1
                            if match_body and title_whitelist_kw:
                                body_pending = True
                            else:
                                reason = "标题白名单未命中"
                        if reason:
                            page_results.append((job, False, reason))
                            if reason == "薪资不符":
                                salary_fail += 1
                            elif reason == "Boss活跃度不符":
                                boss_fail += 1
                            elif reason == "标题排除":
                                title_fail += 1
                        else:
                            eid = job.get("encryptJobId") or job.get("jobId")
                            eid_str = str(eid) if eid else ""
                            if eid_str:
                                kept_ids.add(eid_str)  # 通过过滤，原始数据标记 passed
                            if eid_str and eid_str in seen_kept_ids:
                                # 跨页/同页重复，去重不重复保留
                                dedup_page += 1
                                dedup_total += 1
                                page_results.append((job, False, "重复(已保留)"))
                            else:
                                kept_jobs.append(job)
                                if eid_str:
                                    seen_kept_ids.add(eid_str)
                                page_results.append((job, True,
                                                     "标题未命中-待正文验证" if body_pending else "保留"))
                                if body_pending:
                                    body_pending_page += 1
                        if len(samples) < 3:
                            samples.append((
                                job_name, salary_desc, active,
                                app_config.parse_salary(salary_desc),
                                app_config.boss_active_level(active) if active else "unknown",
                            ))

                    # ---- 保存过滤前的原始数据（标记哪些通过了过滤）----
                    try:
                        storage.save_raw_jobs(jobs, city_name, kw, page, passed_ids=kept_ids)
                    except Exception as e:
                        self.log("保存原始数据失败：%s" % e)

                    # ---- 入库保留的 ----
                    list_url = search_url(kw, city_code, page)  # 本页列表 URL，供集中浏览时回到该页点卡片
                    for job in kept_jobs:
                        job["activeTimeDesc"] = _extract_active(job)
                        job["_list_url"] = list_url  # 不入库（upsert 用白名单字段），仅运行期用
                        if storage.upsert_job(job):
                            new_count += 1
                    kept += len(kept_jobs)
                    all_kept.extend(kept_jobs)
                    city_kept.extend(kept_jobs)
                    salary_fail_total += salary_fail
                    boss_fail_total += boss_fail
                    title_fail_total += title_fail
                    whitelist_fail_total += whitelist_fail
                    body_pending_total += body_pending_page

                    self.log(
                        "第 %d 页（%s·%s）：接口返回 %d 条 → 薪资过滤掉 %d，Boss活跃度过滤掉 %d，"
                        "白名单未命中 %d（其中 %d 条待正文验证），标题排除 %d，重复去重 %d，保留 %d 条。"
                        % (page, city_name, kw or "默认", len(jobs), salary_fail, boss_fail, whitelist_fail, body_pending_page, title_fail, dedup_page, len(kept_jobs))
                    )

                    # ---- 诊断：原始有数据但全被筛掉时，打印样例帮助定位 ----
                    if jobs and not kept_jobs:
                        self.log("  【诊断】本页抓到 %d 条但全部未通过过滤，原始样例：" % len(jobs))
                        for nm, sal, act, psal, lvl in samples:
                            reasons = []
                            if title_whitelist_kw and not app_config.title_matches_whitelist(nm, title_whitelist_kw):
                                reasons.append("未命中标题白名单")
                            if app_config.title_excluded(nm, title_exclude_kw):
                                reasons.append("命中标题黑名单")
                            hit = " ".join(reasons)
                            self.log("    - 岗位=%s | 薪资原文=%s(解析为%s) | 活跃度=%s(等级=%s) %s"
                                     % (nm, sal, psal, act, lvl, hit))
                        self.log("    当前过滤条件：薪资下限=%s 上限=%s；Boss活跃度=%s；"
                                 "标题排除关键字=%s；标题白名单关键字=%s"
                                 % (salary_min or "不限", salary_max or "不限", boss_active,
                                    title_exclude_kw or "无", title_whitelist_kw or "无"))

                    # ---- 打印本页保留岗位明细（方便排查最终过滤结果）----
                    if kept_jobs:
                        self.log("  【本页保留 %d 条岗位明细】" % len(kept_jobs))
                        for i, job in enumerate(kept_jobs, 1):
                            self.log("    %d. %s | 薪资=%s | 公司=%s | 区域=%s | Boss=%s | 活跃度=%s"
                                     % (i, job.get("jobName") or "", job.get("salaryDesc") or "",
                                        job.get("brandName") or "", job.get("areaDistrict") or "",
                                        job.get("bossName") or "", _extract_active(job) or "-"))

                    # ---- 打印被筛掉岗位的原因（最多前 5 条，方便排查为什么没保留）----
                    dropped = [(j, r) for j, k, r in page_results if not k and r != "重复(已保留)"]
                    if dropped:
                        self.log("  【本页被筛掉 %d 条，原因示例（前 5 条）】" % len(dropped))
                        for job, reason in dropped[:5]:
                            self.log("    - %s | 薪资=%s | 活跃度=%s → 原因：%s"
                                     % (job.get("jobName") or "", job.get("salaryDesc") or "",
                                        _extract_active(job) or "-", reason))
                    if dedup_page:
                        dups = [j for j, k, r in page_results if r == "重复(已保留)"]
                        self.log("  【本页重复去重 %d 条（与前页/本页已保留的岗位相同，已跳过）】" % dedup_page)
                        for job in dups[:5]:
                            self.log("    - 跳过重复：%s | 薪资=%s | 公司=%s"
                                     % (job.get("jobName") or "", job.get("salaryDesc") or "",
                                        job.get("brandName") or ""))

                    # 阅读停留（模拟看列表），再翻页；详情浏览集中到该城市末尾统一进行
                    self._post_page_read()
                    self.bm.dwell_read(*self.pace["page_gap"], wander=self.pace["wander"],
                                       stop_check=self.stop_check)
                    self._maybe_long_dwell()

                # 关键词之间停顿（不是最后一个）
                if not self.risk and not self._stopped() and ki < len(keywords):
                    self.log("  （切换关键词，停顿 %d~%d 秒）" % self.pace["kw_gap"])
                    self.bm.dwell_read(*self.pace["kw_gap"], wander=self.pace["wander"],
                                       stop_check=self.stop_check)

            # 该城市所有列表抓完后，集中逐个浏览保留岗位的详情（更贴近真人：先收集再细看）
            if not self.risk and not self._stopped() and city_kept:
                self._browse_city_details(city_kept)

            # 城市之间停顿（不是最后一个）
            if not self.risk and not self._stopped() and ci < len(cities):
                self.log("（切换城市，停顿 %d~%d 秒）" % self.pace["city_gap"])
                self.bm.dwell_read(*self.pace["city_gap"], wander=self.pace["wander"],
                                   stop_check=self.stop_check)

        self.log(
            "本轮完成：接口返回 %d 条，薪资过滤掉 %d，Boss活跃度过滤掉 %d，"
            "白名单未命中 %d（其中 %d 条待正文验证），标题排除 %d，重复去重 %d，最终保留 %d 条（其中新增 %d 条）。"
            % (total, salary_fail_total, boss_fail_total, whitelist_fail_total, body_pending_total,
               title_fail_total, dedup_total, kept, new_count)
        )
        # ---- 本轮最终保留岗位汇总清单（含链接，方便排查）----
        if all_kept:
            self.log("====== 本轮最终保留岗位清单（共 %d 条，按抓取顺序）======" % len(all_kept))
            for i, job in enumerate(all_kept, 1):
                eid = job.get("encryptJobId") or ""
                link = ("https://www.zhipin.com/job_detail/%s.html" % eid) if eid else ""
                self.log("  %d. %s | 薪资=%s | 公司=%s | 区域=%s | Boss=%s(%s) | 活跃度=%s | %s"
                         % (i, job.get("jobName") or "", job.get("salaryDesc") or "",
                            job.get("brandName") or "", job.get("areaDistrict") or "",
                            job.get("bossName") or "", job.get("bossTitle") or "",
                            _extract_active(job) or "-", link))
        if total and not kept:
            self.log("  【提示】抓到了数据但过滤后为 0，可点『导出原始数据(CSV)』查看原始岗位与解析结果。")
        return {"total": total, "kept": kept, "new": new_count, "risk": self.risk}

    # ---------------- 反爬辅助 ----------------

    def _stopped(self) -> bool:
        return bool(self.stop_check and self.stop_check())

    def _post_page_read(self):
        """抓到一页列表后的人类行为：阅读停留（模拟看列表）。详情浏览集中到城市末尾。"""
        if self._stopped():
            return
        self.bm.dwell_read(*self.pace["page_dwell"], wander=self.pace["wander"],
                           stop_check=self.stop_check)

    def _maybe_long_dwell(self):
        """每翻若干页插一次较长静止（模拟真人走神/接水），打破每页节奏一致的机械感。"""
        if self._stopped() or self.risk:
            return
        self._pages_since_long += 1
        if self._pages_since_long >= self._long_dwell_at:
            self._pages_since_long = 0
            self._long_dwell_at = random.randint(5, 8)
            if random.random() < 0.7:  # 到点也不每次都发呆，保留不确定性
                dur = random.uniform(20, 60)
                self.log("  （模拟走神/短暂离开，静止约 %d 秒）" % int(dur))
                self.bm._wait(dur, self.stop_check)

    def _browse_city_details(self, city_kept):
        """一个城市的列表抓完后，集中逐个点开该城市保留岗位的详情浏览（真人式：先收集再细看）。"""
        if not city_kept or self._stopped():
            return
        lo, hi = self.pace.get("detail_count") or (2, 4)
        n = min(random.randint(int(lo), int(hi)), len(city_kept))
        if n <= 0:
            return
        # 随机抽取 n 个并打乱顺序，每轮不一样，避免刻板点击模式
        picks = random.sample(city_kept, n)
        random.shuffle(picks)
        self.log("  【集中浏览详情】本城市保留 %d 个，随机浏览其中 %d 个岗位详情…" % (len(city_kept), n))
        cur_url = None  # 当前浏览器所在列表页；浏览每个详情前先回到该岗位来源页，让卡片在 DOM 里
        for i, job in enumerate(picks, 1):
            if self._stopped() or self.risk:
                break
            encountered, _ = self.bm.handle_verification(
                auto_slider=self.auto_slider, stop_check=self.stop_check)
            if encountered:
                self.risk = True
                self.log("⚠ 浏览详情时检测到人机验证，风控信号触发，本轮提前结束。")
                break
            target = job.get("_list_url")
            if target and target != cur_url:
                self.bm.navigate(target)
                cur_url = target
                self.bm._wait(random.uniform(0.8, 1.4), self.stop_check)
            self.bm.browse_job_detail(job, self.pace["detail_dwell"],
                                      stop_check=self.stop_check, list_url=cur_url or self.bm.page.url)
            # 返回列表后停一下再点下一个（不是最后一个）
            if i < n and not self._stopped() and not self.risk:
                gap_lo, gap_hi = self.pace.get("detail_gap") or (2, 5)
                self.log("    （返回列表，停顿 %d~%d 秒再看下一个）" % (gap_lo, gap_hi))
                self.bm.dwell_read(gap_lo, gap_hi, wander=self.pace["wander"],
                                   stop_check=self.stop_check)

    def _fetch_page(self, keyword: str, city_code: str, page: int):
        url = search_url(keyword, city_code, page)
        captured = []

        def on_response(resp):
            try:
                u = resp.url
                if any(h in u for h in app_config.JOB_API_HINTS):
                    captured.append(resp.json())
            except Exception:
                pass

        self.bm.page.on("response", on_response)
        try:
            if page == 1:
                self.bm.navigate(url)
            else:
                # 第 2 页起用真实点击分页（更像真人）；点不到再回退 URL 直达
                if not self.bm.click_pagination(page, stop_check=self.stop_check):
                    self.log("  （未定位到分页按钮，回退直达第 %d 页）" % page)
                    self.bm.navigate(url)
            glance_done = False
            # 给接口一点时间；部分情况需要滚动触发。数据到了也不立刻走，多瞄一眼列表。
            for _ in range(20):
                if self._stopped():
                    break
                if self.bm.detect_verification():
                    encountered, _ = self.bm.handle_verification(
                        auto_slider=self.auto_slider, stop_check=self.stop_check)
                    if encountered:
                        self.risk = True
                    if self.bm.detect_verification():
                        break
                if captured:
                    if not glance_done:
                        glance_done = True
                        self.bm.human_scroll_v2(stop_check=self.stop_check)
                        self.bm._wait(random.uniform(0.6, 1.2), self.stop_check)
                    else:
                        break
                else:
                    self.bm.human_scroll_v2(stop_check=self.stop_check)
                    self.bm._wait(random.uniform(0.5, 0.9), self.stop_check)
        finally:
            try:
                self.bm.page.remove_listener("response", on_response)
            except Exception:
                pass

        if not captured:
            self.log("第 %d 页未捕获到岗位接口数据（可能被风控或需登录）。" % page)
            return []
        data = captured[-1]
        if not isinstance(data, dict):
            return []
        if data.get("code") not in (0, None) and "jobList" not in str(data):
            self.log("接口返回异常 code=%s msg=%s" % (data.get("code"), data.get("message")))
            self.risk = True
            return []
        zp = data.get("zpData") or data.get("data") or {}
        jobs = zp.get("jobList") or []
        return jobs
