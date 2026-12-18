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

    def run_once(self, settings: dict) -> dict:
        """执行一轮抓取。返回统计 dict。"""
        city_code = settings.get("city_code") or "100010000"
        keywords = app_config.parse_keyword_list(settings.get("keyword") or "")
        salary_min = settings.get("salary_min") or ""
        salary_max = settings.get("salary_max") or ""
        boss_active = settings.get("boss_active") or app_config.BOSS_ACTIVE_ALL
        max_pages = max(1, int(settings.get("max_pages") or 5))
        title_exclude_kw = settings.get("title_exclude_keywords") or ""
        title_whitelist_kw = settings.get("title_whitelist_keywords") or ""

        self.log("开始抓取：城市=%s 关键词=%s 每个关键词页数=%d" % (
            settings.get("city_name"), keywords, max_pages))

        if not self.bm.ensure_login():
            self.log("登录失败，本轮中止。")
            return {"error": "未登录"}

        total = 0
        new_count = 0
        kept = 0
        salary_fail_total = 0
        boss_fail_total = 0
        title_fail_total = 0
        whitelist_fail_total = 0
        all_kept = []  # 本轮所有通过过滤的岗位（已去重），用于日志汇总
        seen_kept_ids = set()  # 本轮已保留的岗位 id（跨页/同页去重）
        dedup_total = 0  # 本轮因重复被去重的条数
        city_name = settings.get("city_name") or ""
        for ki, kw in enumerate(keywords, 1):
            if len(keywords) > 1:
                self.log("—— 关键词 %d/%d：%s ——" % (ki, len(keywords), kw or "(默认)"))
            for page in range(1, max_pages + 1):
                self.bm.handle_verification()
                jobs = self._fetch_page(kw, city_code, page)
                if not jobs:
                    self.log("第 %d 页无数据，停止翻页（可能未登录/被风控/接口未返回）。" % page)
                    break

                # ---- 逐条件过滤并统计每步筛掉多少 ----
                salary_fail = 0
                boss_fail = 0
                title_fail = 0
                whitelist_fail = 0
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
                    if not ok_salary:
                        salary_fail += 1
                        page_results.append((job, False, "薪资不符"))
                    elif not ok_boss:
                        boss_fail += 1
                        page_results.append((job, False, "Boss活跃度不符"))
                    elif not app_config.title_matches_whitelist(job_name, title_whitelist_kw):
                        whitelist_fail += 1
                        page_results.append((job, False, "标题白名单未命中"))
                    elif app_config.title_excluded(job_name, title_exclude_kw):
                        title_fail += 1
                        page_results.append((job, False, "标题排除"))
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
                            page_results.append((job, True, "保留"))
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
                for job in kept_jobs:
                    job["activeTimeDesc"] = _extract_active(job)
                    if storage.upsert_job(job):
                        new_count += 1
                kept += len(kept_jobs)
                all_kept.extend(kept_jobs)
                salary_fail_total += salary_fail
                boss_fail_total += boss_fail
                title_fail_total += title_fail
                whitelist_fail_total += whitelist_fail

                self.log(
                    "第 %d 页（关键词：%s）：接口返回 %d 条 → 薪资过滤掉 %d，Boss活跃度过滤掉 %d，"
                    "白名单未命中 %d，标题排除 %d，重复去重 %d，保留 %d 条。"
                    % (page, kw or "默认", len(jobs), salary_fail, boss_fail, whitelist_fail, title_fail, dedup_page, len(kept_jobs))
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

                # 每页间随机停顿，降低风控
                time.sleep(random.uniform(2.0, 4.5))

        self.log(
            "本轮完成：接口返回 %d 条，薪资过滤掉 %d，Boss活跃度过滤掉 %d，"
            "白名单未命中 %d，标题排除 %d，重复去重 %d，最终保留 %d 条（其中新增 %d 条）。"
            % (total, salary_fail_total, boss_fail_total, whitelist_fail_total,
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
        return {"total": total, "kept": kept, "new": new_count}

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
            self.bm.navigate(url)
            # 给接口一点时间；部分情况需要滚动触发
            for _ in range(20):
                if captured:
                    break
                self.bm.random_scroll()
                time.sleep(0.6)
                if self.bm.detect_verification():
                    self.bm.handle_verification()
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
            return []
        zp = data.get("zpData") or data.get("data") or {}
        jobs = zp.get("jobList") or []
        return jobs
