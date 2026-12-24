# -*- coding: utf-8 -*-
"""Boss 直聘岗位抓取工具 —— 全局配置与常量。

设计要点：
- 地域 / 岗位关键词走搜索 URL 参数（最稳）。
- 薪资范围、Boss 活跃度在客户端对接口返回的真实字段做过滤（避免缺少
  encryptExpectId 导致接口返空的问题）。
"""

import datetime
import json
import os
import re
import sys
from pathlib import Path

APP_NAME = "BossGrabber"
APP_TITLE = "Boss 直聘岗位抓取助手"

# 城市代码表（Boss 直聘 city 参数）。可在界面里手动输入自定义代码。
CITY_CODES = {
    "全国": "100010000",
    "北京": "101010100",
    "上海": "101020100",
    "广州": "101280100",
    "深圳": "101280600",
    "杭州": "101210100",
    "南京": "101190100",
    "成都": "101270100",
    "武汉": "101200100",
    "西安": "101110100",
    "苏州": "101190400",
    "天津": "101030100",
    "重庆": "101040100",
    "长沙": "101250100",
    "郑州": "101180100",
    "青岛": "101120200",
    "大连": "101070200",
    "厦门": "101230200",
    "合肥": "101220100",
    "福州": "101230100",
    "济南": "101120100",
    "沈阳": "101070100",
    "长春": "101080100",
    "哈尔滨": "101090100",
    "昆明": "101290100",
    "贵阳": "101260100",
    "南宁": "101300100",
    "海口": "101310100",
    "南昌": "101240100",
    "宁波": "101210400",
    "无锡": "101190200",
    "佛山": "101280800",
    "东莞": "101281600",
}

# 城市代码反查表：code -> 名称（未知 code 回退用 code 本身作名称，避免手填名称与代码错位）
CITY_NAMES_BY_CODE = {code: name for name, code in CITY_CODES.items()}

# 抓取接口的 URL 特征（拦截响应用）
JOB_API_HINTS = (
    "zpgeek/search/joblist.json",
    "zpgeek/pc/recommend/job/list.json",
    "zpgeek/job/list.json",
)

LOGIN_URL = "https://www.zhipin.com/"
HOME_URL = "https://www.zhipin.com"

# Boss 活跃度客户端过滤选项
BOSS_ACTIVE_ALL = "不限"
BOSS_ACTIVE_ONLINE = "在线"
BOSS_ACTIVE_RECENT = "今日活跃"
BOSS_ACTIVE_3DAYS = "近3天活跃"
BOSS_ACTIVE_CHOICES = [BOSS_ACTIVE_ALL, BOSS_ACTIVE_ONLINE, BOSS_ACTIVE_RECENT, BOSS_ACTIVE_3DAYS]

# 验证页 / 滑块的特征选择器（多候选，兼容站点改版）
VERIFY_HINTS = ["安全验证", "请完成验证", "拖动", "滑块"]
VERIFY_SELECTORS = [
    ".geetest_panel", ".geetest_wrap", ".geetest_btn", ".geetest_button",
    ".geetest_slider_button", ".nc_iconfont", "[class*='captcha']",
    "[class*='Captcha']", "[class*='verify']", "[class*='Verify']",
    "#captcha", "iframe[src*='captcha']", "iframe[src*='verify']",
]
SLIDER_BTN_SELECTORS = [
    ".geetest_btn", ".geetest_button", ".geetest_slider_button",
    ".nc_iconfont.btn_slide", "[class*='slider'] [class*='btn']",
]
SLIDER_TRACK_SELECTORS = [
    ".geetest_bg", ".geetest_scale", ".nc_scale",
    "[class*='slider'] [class*='track']", "[class*='slider'] [class*='bg']",
]

# 打招呼聊天框相关
CHAT_INPUT_SELECTORS = [
    "#boss-chat-editor-input",  # Boss 聊天输入框真实锚点（contenteditable div）
    "#chat-input",
    ".chat-input textarea",
    ".chat-editor",
    "textarea[placeholder*='输入消息']",
    ".input-area textarea",
    "[contenteditable='true']",
]
SEND_BTN_SELECTORS = [
    ".btn-send", ".send-btn", "[class*='send']",
]


# ---------- 路径 ----------

def app_dir() -> Path:
    """返回应用数据目录：%LOCALAPPDATA%\\BossGrabber。"""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    d = Path(base) / APP_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def db_path() -> Path:
    return app_dir() / "jobs.db"


def settings_path() -> Path:
    return app_dir() / "settings.json"


def browser_profile_dir() -> Path:
    d = app_dir() / "firefox_profile"
    d.mkdir(parents=True, exist_ok=True)
    return d


def is_frozen() -> bool:
    return getattr(sys, "frozen", False)


def exe_dir() -> Path:
    if is_frozen():
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


# ---------- 设置持久化 ----------

DEFAULT_SETTINGS = {
    "city_name": "全国",          # 展示用：城市名称，英文逗号分隔多个（与 city_code 一一对应）
    "city_code": "100010000",      # 城市代码：英文逗号分隔多个，逐个搜索合并结果；留空/默认抓全国
    "keyword": "",          # 岗位关键词：英文逗号分隔多个（如 go,golang,python），逐个搜索合并结果；留空则抓默认列表
    "salary_min": "",        # K，留空不限
    "salary_max": "",        # K，留空不限
    "boss_active": BOSS_ACTIVE_ALL,
    "max_pages": 5,
    "pace_level": "平衡",    # 抓取节奏档位：保守/平衡/激进，映射到 PACE_PRESETS
    "auto_slider": False,    # 遇人机验证是否自动拖滑块（默认关，失败易加重风控）
    "prevent_sleep": True,   # 运行期间阻止系统睡眠/现代待机（锁屏后仍能继续抓取）；关闭则用系统默认电源设置
    "greet_enabled": False,
    "greet_phrases": "您好，我对这个岗位很感兴趣，方便聊聊吗？\n你好，看到贵司的岗位很匹配，想进一步沟通。",
    "greet_max_per_round": 5,
    "interval_seconds": 300,
    "jitter_seconds": 15,
    "title_exclude_keywords": "",   # 标题黑名单：逗号/换行分隔，命中任一即排除
    "title_whitelist_keywords": "", # 标题白名单：逗号/换行分隔，命中任一才保留；留空则不限制
    "whitelist_match_body": True,   # 白名单也匹配岗位详情正文：标题未命中但正文命中关键字的岗位，打招呼前打开详情页二次校验
    "quiet_periods": "",            # 静默时段：每行 HH:MM-HH:MM，支持跨天（如 23:00-09:00）
    "login_cooldown_minutes": 240,  # 检测到登录态丢失（被踢下线）后的冷却时长（分钟），期间不启动浏览器/不检测登录，避免反复重登加重封禁
    "risk_cooldown_minutes": 60,    # 检测到风控信号后的冷却时长（分钟）
}


def load_settings() -> dict:
    p = settings_path()
    data = dict(DEFAULT_SETTINGS)
    if p.exists():
        try:
            data.update(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            pass
    return data


def save_settings(data: dict) -> None:
    try:
        settings_path().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


# ---------- 抓取节奏档位（反爬/人类行为调参） ----------
# 数值越大越慢越像真人、越安全，但吞吐越低。界面可选档位。
PACE_LEVELS = ["保守", "平衡", "激进"]
PACE_PRESETS = {
    "保守": {
        "page_dwell": (15, 30),        # 每页抓到数据后的阅读停留（秒）
        "page_gap": (3, 6),            # 翻页额外间隔（秒，叠加在阅读停留之后）
        "kw_gap": (30, 60),            # 切换关键词之间的停顿（秒）
        "city_gap": (40, 70),          # 切换城市之间的停顿（秒）
        "detail_count": (4, 8),        # 每个城市集中浏览的岗位详情数量（个）
        "detail_dwell": (8, 16),       # 单个详情浏览停留（秒）
        "detail_gap": (3, 7),          # 两个详情之间返回列表后的停顿（秒）
        "max_pages_per_round": 10,     # 单轮总页数上限（跨所有城市×关键词）
        "backoff_factor": 3,           # 遇风控信号后，下一轮等待时间的退避倍数
        "wander": True,                # 停留期间是否穿插鼠标游走/小幅滚动
    },
    "平衡": {
        "page_dwell": (8, 18),
        "page_gap": (2, 4.5),
        "kw_gap": (15, 30),
        "city_gap": (20, 40),
        "detail_count": (3, 6),
        "detail_dwell": (6, 14),
        "detail_gap": (2, 5),
        "max_pages_per_round": 15,
        "backoff_factor": 2,
        "wander": True,
    },
    "激进": {
        "page_dwell": (3, 7),
        "page_gap": (1.5, 3),
        "kw_gap": (6, 12),
        "city_gap": (8, 16),
        "detail_count": (1, 3),
        "detail_dwell": (3, 7),
        "detail_gap": (1, 3),
        "max_pages_per_round": 25,
        "backoff_factor": 1.5,
        "wander": False,
    },
}


def get_pace(level: str) -> dict:
    """按档位名取参数集；未知档位回退到「平衡」。"""
    return PACE_PRESETS.get(level, PACE_PRESETS["平衡"])


# ---------- 薪资解析 ----------

_SALARY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[-~到至]\s*(\d+(?:\.\d+)?)")


def parse_salary(desc: str):
    """把 '18-22K·15薪' 解析为 (min_k, max_k)；解析失败返回 (None, None)。"""
    if not desc:
        return None, None
    desc = str(desc).strip()
    m = _SALARY_RE.search(desc)
    if not m:
        return None, None
    lo = float(m.group(1))
    hi = float(m.group(2))
    if lo > hi:
        lo, hi = hi, lo
    return lo, hi


def salary_in_range(desc: str, min_k, max_k) -> bool:
    """判断薪资区间是否与用户给定的 [min_k, max_k] 有交集。任一不限则视为通过。"""
    lo, hi = parse_salary(desc)
    if lo is None:
        return True  # 面议等无法判断时不过滤掉
    if min_k not in (None, "") and hi < float(min_k):
        return False
    if max_k not in (None, "") and lo > float(max_k):
        return False
    return True


# ---------- Boss 活跃度判断 ----------

# 活跃度描述里会出现的关键词（用于递归扫描时识别，兼容字段名变化）
_ACTIVE_KEYWORDS = ("活跃", "在线", "刚刚", "今天", "今日", "昨天", "前天", "天前")


def extract_active_text(job) -> str:
    """从岗位 dict 中递归提取活跃度描述文字。

    Boss 接口字段名多变（activeTimeDesc / bossActiveTimeDesc / activeDesc…），
    且在线状态可能是布尔字段 bossOnline。这里不依赖固定字段名，而是递归扫描
    整个对象：任何字符串值含活跃关键词、或键名含 active/online 的值，都收集起来；
    bossOnline=True 直接视为"在线"。返回首个非空描述，找不到返回空串。
    """
    if not isinstance(job, dict):
        return ""
    found = []

    def scan(obj):
        if isinstance(obj, dict):
            # 布尔在线状态
            if obj.get("bossOnline") is True:
                found.append("在线")
            elif obj.get("isOnline") is True:
                found.append("在线")
            for k, v in obj.items():
                kl = str(k).lower()
                if isinstance(v, str) and v and any(kw in v for kw in _ACTIVE_KEYWORDS):
                    found.append(v)
                elif "active" in kl or "online" in kl:
                    if isinstance(v, str) and v.strip():
                        found.append(v)
                    elif isinstance(v, dict) or isinstance(v, list):
                        scan(v)
                elif isinstance(v, dict) or isinstance(v, list):
                    scan(v)
        elif isinstance(obj, list):
            for item in obj:
                scan(item)

    scan(job)
    seen = set()
    out = []
    for f in found:
        if f and f not in seen:
            seen.add(f)
            out.append(f)
    return out[0] if out else ""


def boss_is_online(flags) -> bool:
    if not flags:
        return False
    if isinstance(flags, dict):
        return any(
            str(flags.get(k, "")).find("在线") >= 0
            for k in flags
        )
    return "在线" in str(flags)


def boss_active_level(active_time_desc: str) -> str:
    """返回 'online' / 'today' / '3days' / 'old' / 'unknown'。"""
    if not active_time_desc:
        return "unknown"
    t = str(active_time_desc)
    if "在线" in t:
        return "online"
    if t in ("刚刚活跃", "刚刚") or "今日" in t or "今天" in t:
        return "today"
    if ("1天" in t or "2天" in t or "3天" in t or "昨天" in t or "前天" in t
            or "昨日" in t):
        return "3days"
    return "old"


def boss_match_filter(active_time_desc, choice: str) -> bool:
    if choice == BOSS_ACTIVE_ALL:
        return True
    level = boss_active_level(active_time_desc)
    if choice == BOSS_ACTIVE_ONLINE:
        return level == "online"
    if choice == BOSS_ACTIVE_RECENT:
        return level in ("online", "today")
    if choice == BOSS_ACTIVE_3DAYS:
        return level in ("online", "today", "3days")
    return True


# ---------- 静默时段（不请求数据） ----------

def _parse_hhmm(s):
    """把 '23:05' 解析为当天分钟数；非法返回 None。"""
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(s or ""))
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return None
    return h * 60 + mi


def is_in_quiet_periods(periods_str, now=None) -> bool:
    """当前时间是否处于任一静默时段。

    periods_str: 每行一段 'HH:MM-HH:MM'，如 '23:00-09:00\\n12:00-14:00'。
    支持跨天：start > end 时（如 23:00-09:00），命中 [start, 24:00) ∪ [00:00, end)。
    空串/格式错误的行自动忽略。
    """
    if not periods_str or not str(periods_str).strip():
        return False
    if now is None:
        now = datetime.datetime.now()
    cur = now.hour * 60 + now.minute
    for line in str(periods_str).splitlines():
        line = line.strip()
        if not line or "-" not in line:
            continue
        a, b = line.split("-", 1)
        s = _parse_hhmm(a)
        e = _parse_hhmm(b)
        if s is None or e is None or s == e:
            continue
        if s < e:
            if s <= cur < e:
                return True
        else:
            # 跨午夜
            if cur >= s or cur < e:
                return True
    return False


# ---------- 岗位标题黑名单过滤 ----------

def title_excluded(job_name, keywords_str) -> bool:
    """标题黑名单：命中任一关键字即返回 True（应排除）。

    keywords_str: 用逗号/分号/换行分隔的关键字列表，全部平铺为"或"关系。
    留空则不过滤（返回 False）。
    """
    if not job_name or not keywords_str:
        return False
    nm = str(job_name)
    for kw in re.split(r"[,，;；\n\r]+", str(keywords_str)):
        kw = kw.strip()
        if kw and kw in nm:
            return True
    return False


def matches_whitelist(text, keywords_str) -> bool:
    """白名单通用匹配：任意文本命中任一关键字即返回 True（应保留）。

    keywords_str: 用逗号/分号/换行分隔的关键字列表，命中任一即通过。
    留空则不限制（返回 True，全部通过）。供标题与详情正文共用同一套规则。
    """
    if not text or not keywords_str:
        return True
    txt = str(text)
    for kw in re.split(r"[,，;；\n\r]+", str(keywords_str)):
        kw = kw.strip()
        if kw and kw in txt:
            return True
    return False


def title_matches_whitelist(job_name, keywords_str) -> bool:
    """标题白名单：命中任一关键字即返回 True（应保留）。

    keywords_str: 用逗号/分号/换行分隔的关键字列表，命中任一即通过。
    留空则不限制（返回 True，全部通过）。
    """
    return matches_whitelist(job_name, keywords_str)


def parse_keyword_list(keywords_str) -> list:
    """把岗位关键词字符串解析为关键词列表。

    与标题白/黑名单保持一致：按英文逗号/中文逗号/分号/换行分隔，逐个 strip，
    去空、去重且保留首次出现顺序。
    空串（或解析后全空）返回 [""]，表示"不指定关键词，抓默认列表"，与改造前
    单关键词留空时的行为保持一致。
    """
    if not keywords_str:
        return [""]
    seen = set()
    out = []
    for kw in re.split(r"[,，;；\n\r]+", str(keywords_str)):
        kw = kw.strip()
        if kw and kw not in seen:
            seen.add(kw)
            out.append(kw)
    return out or [""]


def city_name_of(code) -> str:
    """城市代码 -> 展示名称；未知代码回退为代码本身（空则回退“全国”）。"""
    c = str(code).strip()
    return CITY_NAMES_BY_CODE.get(c, c or "全国")


def parse_city_list(city_code_str) -> list:
    """把城市代码字符串解析为 [(code, name), ...] 列表。

    与关键词保持一致：按英文逗号/中文逗号/分号/换行分隔，逐个 strip，
    去空、去重且保留首次出现顺序。
    空串（或解析后全空）回退为 [("100010000", "全国")]，与旧版单城市留空时
    抓全国的行为一致。
    名称统一由 code 反查 CITY_NAMES_BY_CODE 得到（未知 code 用 code 本身），
    避免手填名称与代码错位。
    """
    seen = set()
    codes = []
    for c in re.split(r"[,，;；\n\r]+", str(city_code_str or "")):
        c = c.strip()
        if c and c not in seen:
            seen.add(c)
            codes.append(c)
    if not codes:
        codes = ["100010000"]
    return [(c, city_name_of(c)) for c in codes]


def job_filter_reject_reason(job_name, salary_desc, active_time_desc, settings: dict,
                             job_desc: str = "") -> str:
    """对岗位做完整过滤判断，返回第一个不满足条件的原因；全部通过返回空串。

    条件为 AND 关系（任一不满足即拒绝），判定顺序：
      1. 白名单：标题命中任一关键字（留空不限）；标题未命中时若传入 job_desc
         且正文命中任一关键字，亦视为通过
      2. 标题黑名单：不得命中任一关键字
      3. 薪资范围：与 [min, max] 有交集（留空不限）
      4. Boss 活跃度：匹配用户选择

    纯函数、无副作用，供 scraper（抓取入库）与 greeter（打招呼）复用同一套规则，
    避免旧数据绕过过滤被打招呼。
    """
    kw = settings.get("title_whitelist_keywords") or ""
    if not title_matches_whitelist(job_name, kw):
        if not (job_desc and matches_whitelist(job_desc, kw)):
            return "标题白名单未命中"
    if title_excluded(job_name, settings.get("title_exclude_keywords") or ""):
        return "命中标题黑名单"
    if not salary_in_range(salary_desc, settings.get("salary_min") or "",
                           settings.get("salary_max") or ""):
        return "薪资不符"
    if not boss_match_filter(active_time_desc, settings.get("boss_active") or BOSS_ACTIVE_ALL):
        return "Boss活跃度不符"
    return ""
