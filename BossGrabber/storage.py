# -*- coding: utf-8 -*-
"""SQLite 去重存储 + Excel 导出。"""

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from . import app_config

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    encrypt_job_id  TEXT PRIMARY KEY,
    security_id     TEXT,
    encrypt_boss_id TEXT,
    job_name        TEXT,
    salary_desc     TEXT,
    salary_min      REAL,
    salary_max      REAL,
    city_name       TEXT,
    area_district   TEXT,
    brand_name      TEXT,
    brand_info      TEXT,
    boss_name       TEXT,
    boss_title      TEXT,
    active_time_desc TEXT,
    job_labels      TEXT,
    job_url         TEXT,
    first_seen      TEXT,
    last_seen       TEXT,
    greeted         INTEGER DEFAULT 0,
    greeted_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_last_seen ON jobs(last_seen);
CREATE INDEX IF NOT EXISTS idx_greeted ON jobs(greeted);

-- 过滤前的原始抓取数据（用于排查为何过滤后为空）
CREATE TABLE IF NOT EXISTS raw_jobs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_time       TEXT,
    city_name        TEXT,
    keyword          TEXT,
    page             INTEGER,
    encrypt_job_id   TEXT,
    job_name         TEXT,
    salary_desc      TEXT,
    salary_min       REAL,
    salary_max       REAL,
    area_district    TEXT,
    brand_name       TEXT,
    boss_name        TEXT,
    boss_title       TEXT,
    active_time_desc TEXT,
    active_level     TEXT,
    job_labels       TEXT,
    job_url          TEXT,
    passed_filter    INTEGER DEFAULT 0,
    raw_json         TEXT
);
CREATE INDEX IF NOT EXISTS idx_raw_batch ON raw_jobs(batch_time);
"""


def _conn():
    conn = sqlite3.connect(str(app_config.db_path()), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def upsert_job(job: dict) -> bool:
    """插入或更新一条岗位。返回 True 表示是新增（此前不存在）。"""
    conn = _conn()
    try:
        cur = conn.cursor()
        eid = job.get("encryptJobId") or job.get("jobId")
        if not eid:
            return False
        cur.execute("SELECT 1 FROM jobs WHERE encrypt_job_id=?", (str(eid),))
        exists = cur.fetchone() is not None
        now = datetime.now().isoformat(timespec="seconds")
        salary_desc = job.get("salaryDesc") or ""
        lo, hi = app_config.parse_salary(salary_desc)
        labels = job.get("jobLabels") or []
        area = job.get("areaDistrict") or ""
        city = job.get("cityName") or ""
        if not city and job.get("city"):
            city = str(job.get("city"))
        url = f"https://www.zhipin.com/job_detail/{eid}.html"
        brand_info = " / ".join(
            x for x in [
                job.get("brandStageName") or "",
                job.get("brandScaleName") or "",
                job.get("industryName") or "",
            ] if x
        )
        active = job.get("activeTimeDesc") or ""
        if not active:
            # 有些字段叫 lastActiveTime / bossActive
            active = job.get("lastActiveTime") or job.get("bossActiveTimeDesc") or ""
        if exists:
            cur.execute(
                """UPDATE jobs SET security_id=?, encrypt_boss_id=?, job_name=?,
                   salary_desc=?, salary_min=?, salary_max=?, city_name=?, area_district=?,
                   brand_name=?, brand_info=?, boss_name=?, boss_title=?, active_time_desc=?,
                   job_labels=?, job_url=?, last_seen=?
                   WHERE encrypt_job_id=?""",
                (
                    job.get("securityId") or "",
                    job.get("encryptBossId") or "",
                    job.get("jobName") or "",
                    salary_desc, lo, hi, city, area,
                    job.get("brandName") or "", brand_info,
                    job.get("bossName") or "", job.get("bossTitle") or "",
                    active, json.dumps(labels, ensure_ascii=False), url, now,
                    str(eid),
                ),
            )
        else:
            cur.execute(
                """INSERT INTO jobs (encrypt_job_id, security_id, encrypt_boss_id,
                   job_name, salary_desc, salary_min, salary_max, city_name, area_district,
                   brand_name, brand_info, boss_name, boss_title, active_time_desc,
                   job_labels, job_url, first_seen, last_seen, greeted)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
                (
                    str(eid), job.get("securityId") or "", job.get("encryptBossId") or "",
                    job.get("jobName") or "", salary_desc, lo, hi, city, area,
                    job.get("brandName") or "", brand_info,
                    job.get("bossName") or "", job.get("bossTitle") or "",
                    active, json.dumps(labels, ensure_ascii=False), url, now, now,
                ),
            )
        conn.commit()
        return not exists
    finally:
        conn.close()


def stats() -> dict:
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM jobs")
        total = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM jobs WHERE greeted=1")
        greeted = cur.fetchone()[0]
        today = datetime.now().strftime("%Y-%m-%d")
        cur.execute("SELECT COUNT(*) FROM jobs WHERE last_seen LIKE ?", (today + "%",))
        today_seen = cur.fetchone()[0]
        return {"total": total, "greeted": greeted, "today_seen": today_seen}
    finally:
        conn.close()


def get_ungreeted(limit: int):
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """SELECT * FROM jobs WHERE greeted=0
               ORDER BY last_seen DESC LIMIT ?""",
            (limit,),
        )
        return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def mark_greeted(encrypt_job_id: str):
    conn = _conn()
    try:
        conn.execute(
            "UPDATE jobs SET greeted=1, greeted_at=? WHERE encrypt_job_id=?",
            (datetime.now().isoformat(timespec="seconds"), str(encrypt_job_id)),
        )
        conn.commit()
    finally:
        conn.close()


def mark_skipped(encrypt_job_id: str) -> int:
    """标记岗位为'已过滤跳过'（greeted=2），不再进入待打招呼池。

    用于打招呼前用当前白/黑名单等条件筛掉旧数据，避免每轮重复捞取。
    仅当 greeted=0 时才标记，返回受影响行数。
    """
    if not encrypt_job_id:
        return 0
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "UPDATE jobs SET greeted=2 WHERE encrypt_job_id=? AND greeted=0",
            (str(encrypt_job_id),),
        )
        n = cur.rowcount
        conn.commit()
        return n
    finally:
        conn.close()


def reset_skipped() -> int:
    """把'已过滤跳过'（greeted=2）的岗位重置为待处理（greeted=0），重新评估。

    用户修改过滤条件后重新开始/立即抓一次时调用，让旧岗位按新条件重新判断。
    返回重置条数。
    """
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE jobs SET greeted=0 WHERE greeted=2")
        n = cur.rowcount
        conn.commit()
        return n
    finally:
        conn.close()


# ---------- 本地文件级打招呼去重（硬门禁） ----------
# 即使 jobs.db 的 greeted 标记因任何原因失效，本地文件也能拦住重复打招呼。
# 文件位于 %LOCALAPPDATA%\BossGrabber\greeted_jobs.json，持久稳定。

def greeted_ids_path() -> Path:
    return app_config.app_dir() / "greeted_jobs.json"


def load_greeted_ids() -> set:
    """读取本地已打招呼岗位 ID 集合（容错：文件损坏/不存在返回空集）。"""
    p = greeted_ids_path()
    if not p.exists():
        return set()
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        ids = data.get("ids") or []
        return {str(x) for x in ids if x}
    except Exception:
        return set()


def save_greeted_id(encrypt_job_id: str, job_name: str = "") -> None:
    """把成功打招呼的岗位 ID 追加写入本地文件（全量重写，简单可靠）。"""
    if not encrypt_job_id:
        return
    eid = str(encrypt_job_id)
    ids = load_greeted_ids()
    if eid in ids:
        return
    ids.add(eid)
    try:
        with open(greeted_ids_path(), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "ids": sorted(ids),
                    "count": len(ids),
                    "updated": datetime.now().isoformat(timespec="seconds"),
                },
                f, ensure_ascii=False, indent=2,
            )
    except Exception:
        pass


def is_greeted_in_file(encrypt_job_id: str) -> bool:
    return str(encrypt_job_id) in load_greeted_ids()


def sync_greeted_from_file() -> int:
    """把本地文件已记录、但 DB 中仍为 greeted=0 的岗位补标为已打招呼。返回补标条数。"""
    ids = load_greeted_ids()
    if not ids:
        return 0
    conn = _conn()
    try:
        cur = conn.cursor()
        n = 0
        now = datetime.now().isoformat(timespec="seconds")
        for eid in ids:
            cur.execute(
                "UPDATE jobs SET greeted=1, greeted_at=COALESCE(greeted_at, ?) "
                "WHERE encrypt_job_id=? AND greeted=0",
                (now, eid),
            )
            n += cur.rowcount
        conn.commit()
        return n
    finally:
        conn.close()


def export_excel(out_path: str) -> int:
    """导出全部岗位到 Excel，返回导出条数。"""
    from openpyxl import Workbook

    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """SELECT job_name, salary_desc, city_name, area_district, brand_name,
                      brand_info, boss_name, boss_title, active_time_desc, job_labels,
                      job_url, first_seen, last_seen, greeted, greeted_at
               FROM jobs ORDER BY last_seen DESC"""
        )
        rows = cur.fetchall()
    finally:
        conn.close()

    wb = Workbook()
    ws = wb.active
    ws.title = "岗位数据"
    headers = ["岗位", "薪资", "城市", "区域", "公司", "公司信息",
               "Boss", "Boss职位", "活跃度", "标签", "链接",
               "首次发现", "最近发现", "已打招呼", "打招呼时间"]
    ws.append(headers)
    for r in rows:
        ws.append([
            r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8],
            r[9], r[10], r[11], r[12], "是" if r[13] else "否", r[14],
        ])
    # 列宽
    widths = [28, 16, 10, 14, 22, 22, 12, 16, 14, 28, 50, 20, 20, 10, 20]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[chr(64 + i)].width = w
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    return len(rows)


# ---------- 原始（过滤前）数据 ----------

def save_raw_jobs(jobs, city_name: str, keyword: str, page: int,
                  passed_ids=None) -> int:
    """把过滤前的原始岗位写入 raw_jobs 表，返回写入条数。

    passed_ids: 通过过滤的 encryptJobId 集合，用于标记 passed_filter=1。
    """
    if not jobs:
        return 0
    passed_ids = passed_ids or set()
    conn = _conn()
    try:
        cur = conn.cursor()
        now = datetime.now().isoformat(timespec="seconds")
        n = 0
        for job in jobs:
            if not isinstance(job, dict):
                continue
            eid = job.get("encryptJobId") or job.get("jobId") or ""
            salary_desc = job.get("salaryDesc") or ""
            lo, hi = app_config.parse_salary(salary_desc)
            active = app_config.extract_active_text(job)
            level = app_config.boss_active_level(active) if active else "unknown"
            labels = job.get("jobLabels") or []
            url = "https://www.zhipin.com/job_detail/%s.html" % eid if eid else ""
            try:
                raw = json.dumps(job, ensure_ascii=False)
            except Exception:
                raw = ""
            cur.execute(
                """INSERT INTO raw_jobs
                   (batch_time, city_name, keyword, page, encrypt_job_id, job_name,
                    salary_desc, salary_min, salary_max, area_district, brand_name,
                    boss_name, boss_title, active_time_desc, active_level, job_labels,
                    job_url, passed_filter, raw_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (now, city_name or "", keyword or "", int(page), str(eid),
                 job.get("jobName") or "", salary_desc, lo, hi,
                 job.get("areaDistrict") or "", job.get("brandName") or "",
                 job.get("bossName") or "", job.get("bossTitle") or "",
                 active, level, json.dumps(labels, ensure_ascii=False),
                 url, 1 if str(eid) in passed_ids else 0, raw),
            )
            n += 1
        conn.commit()
        return n
    finally:
        conn.close()


def raw_stats() -> dict:
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM raw_jobs")
        total = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM raw_jobs WHERE passed_filter=1")
        passed = cur.fetchone()[0]
        today = datetime.now().strftime("%Y-%m-%d")
        cur.execute("SELECT COUNT(*) FROM raw_jobs WHERE batch_time LIKE ?", (today + "%",))
        today_count = cur.fetchone()[0]
        return {"total": total, "passed": passed, "today": today_count}
    finally:
        conn.close()


def export_raw_csv(out_path: str) -> int:
    """导出全部过滤前原始数据为 CSV（UTF-8 BOM，Excel 可直接打开），返回条数。"""
    import csv

    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """SELECT batch_time, city_name, keyword, page, job_name, salary_desc,
                      salary_min, salary_max, area_district, brand_name,
                      boss_name, boss_title, active_time_desc, active_level,
                      job_labels, job_url, passed_filter, raw_json
               FROM raw_jobs ORDER BY batch_time DESC, id ASC"""
        )
        rows = cur.fetchall()
    finally:
        conn.close()

    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    headers = ["抓取时间", "城市", "关键词", "页", "岗位", "薪资原文",
               "薪资下限K", "薪资上限K", "区域", "公司", "Boss", "Boss职位",
               "活跃度原文", "活跃度等级", "标签", "链接", "是否通过过滤", "原始JSON"]
    with open(out_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(headers)
        for r in rows:
            w.writerow([
                r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9],
                r[10], r[11], r[12], r[13], r[14], r[15],
                "是" if r[16] else "否", r[17],
            ])
    return len(rows)
