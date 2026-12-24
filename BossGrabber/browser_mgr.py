# -*- coding: utf-8 -*-
"""浏览器管理：Playwright 持久化 Firefox + 反检测 + 登录/验证处理。

所有对外部站点的操作都以可观察的页面信号为准，不臆测结果。
"""

import random
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from . import app_config

# Playwright 在打包后可能延迟导入，这里包一层友好报错
try:
    from playwright.sync_api import (
        sync_playwright, Page, BrowserContext, TimeoutError as PWTimeout,
    )
except Exception as _e:  # pragma: no cover
    sync_playwright = None
    PWTimeout = Exception


# 反检测 init script：抹掉自动化指纹
STEALTH_JS = r"""
(() => {
  // webdriver：Firefox 正常值为 false，Playwright 会置 true，改回 false（不要留 undefined）
  try { Object.defineProperty(navigator, 'webdriver', { get: () => false }); } catch(e){}
  // languages（Firefox 原生支持，与 Accept-Language 一致）
  try { Object.defineProperty(navigator, 'languages', { get: () => ['zh-CN', 'zh', 'en'] }); } catch(e){}
  // 注意：不在 Firefox 上伪造 window.chrome / navigator.plugins / navigator.deviceMemory。
  // 真 Firefox 没有 window.chrome，也不支持 deviceMemory；plugins 是原生 PluginArray。
  // 伪造这些反而会被前端几行 JS 验出矛盾（自报家门），故只 patch 必要项。
  // permissions（必须包裹：Firefox 下 navigator.permissions 可能为 undefined，
  // 一旦抛错会中断整个 init script，导致后面的指纹 patch 全部失效）
  try {
    const origQuery = window.navigator.permissions && window.navigator.permissions.query;
    if (origQuery) {
      window.navigator.permissions.query = (p) =>
        p.name === 'notifications'
          ? Promise.resolve({ state: Notification.permission })
          : origQuery(p);
    }
  } catch(e){}
  // WebGL vendor
  try {
    const getParameter = WebGLRenderingContext.prototype.getParameter;
    WebGLRenderingContext.prototype.getParameter = function(p) {
      if (p === 37445) return 'Intel Inc.';
      if (p === 37446) return 'Intel Iris OpenGL Engine';
      return getParameter.apply(this, [p]);
    };
  } catch(e){}
  // 硬件 / 平台指纹（取常见且一致的值，不要离谱）
  try { Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8 }); } catch(e){}
  // deviceMemory 不定义：Firefox 不支持该属性，真 Firefox 下为 undefined
  try { Object.defineProperty(navigator, 'platform', { get: () => 'Win32' }); } catch(e){}
  try { Object.defineProperty(navigator, 'maxTouchPoints', { get: () => 0 }); } catch(e){}
})();
"""


def _human_sleep(base: float, jitter: float = 0.4):
    time.sleep(max(0.05, base + random.uniform(-jitter, jitter)))


def _skewed_duration(low: float, high: float) -> float:
    """右偏时长采样：多数靠近 low，少数长尾到 high。

    模拟真人节奏——大多快速翻过，偶尔停留较久；均匀分布的熵特征与真人不同。
    """
    low = max(0.0, low)
    high = max(low, high)
    return low + (high - low) * (random.random() ** 1.6)


class BrowserManager:
    """封装 Playwright 浏览器生命周期、登录与验证处理。"""

    def __init__(self, log: Callable[[str], None], on_verify: Callable[[bool], None]):
        self.log = log
        self.on_verify = on_verify  # UI 回调：True=检测到验证需人工，False=已解除
        self._pw = None
        self._browser = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None
        self._lock = threading.Lock()
        self._verify_manual_event = threading.Event()
        self._stopped = False
        self._mouse_pos = None  # 上一次鼠标坐标，贝塞尔点击从这里续接，避免瞬移

    # ---------------- 生命周期 ----------------

    def _is_alive(self) -> bool:
        """轻量探针：页面对象存在、未关闭、且底层连接能响应一次 evaluate。
        锁屏/睡眠唤醒后连接断开时，is_closed() 可能仍为 False，但 evaluate 会抛异常。"""
        if self.page is None:
            return False
        try:
            if self.page.is_closed():
                return False
            self.page.evaluate("1", timeout=3000)
            return True
        except Exception:
            return False

    def _reset_context(self):
        """关闭旧浏览器上下文并清空引用（连接断开后重启用），不置停止标记。"""
        with self._lock:
            try:
                if self.context:
                    self.context.close()
            except Exception:
                pass
        self.context = None
        self.page = None
        self._mouse_pos = None
        try:
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self._pw = None

    def start(self):
        # 活性检测：page 对象还在但连接已死（常见于锁屏/睡眠唤醒后），先清掉再重启
        if self.page is not None:
            if self._is_alive():
                return
            self.log("浏览器连接已断开（疑似锁屏/睡眠导致），正在自动重启…")
            self._reset_context()
        self._stopped = False
        profile = Path(app_config.browser_profile_dir())
        # 让 Playwright 从随包目录找浏览器（打包后）
        if app_config.is_frozen():
            browsers = app_config.exe_dir() / "ms-playwright"
            if browsers.exists():
                import os
                os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(browsers))

        self._pw = sync_playwright().start()
        self.context = self._pw.firefox.launch_persistent_context(
            user_data_dir=str(profile),
            headless=False,
            viewport={"width": 1360, "height": 820},
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            # 注意：不要传 Chromium 专属参数（如 --disable-blink-features=...），
            # Firefox 会把无法识别的参数值当作网址打开，导致地址栏出现异常 URL。
            # 反检测由 STEALTH_JS init script 负责。
        )
        self.context.add_init_script(STEALTH_JS)
        if self.context.pages:
            self.page = self.context.pages[0]
        else:
            self.page = self.context.new_page()
        # 启动后直接打开首页，避免空白页；失败不影响后续登录检测
        try:
            self.page.goto(app_config.HOME_URL, wait_until="domcontentloaded", timeout=30000)
        except Exception:
            pass
        self.log("浏览器已启动（持久化登录态目录：%s）" % profile)

    def stop(self):
        self._stopped = True
        self._verify_manual_event.set()
        with self._lock:
            try:
                if self.context:
                    self.context.close()
            except Exception:
                pass
            try:
                if self._pw:
                    self._pw.stop()
            except Exception:
                pass
        self._browser = None
        self.context = None
        self.page = None
        self.log("浏览器已关闭")

    # ---------------- 基本操作 ----------------

    def navigate(self, url: str, wait: str = "domcontentloaded", timeout: int = 30000):
        self.page.goto(url, wait_until=wait, timeout=timeout)
        _human_sleep(1.2, 0.5)

    def random_scroll(self):
        """随机滚动页面，模拟真人浏览。"""
        try:
            for _ in range(random.randint(2, 4)):
                delta = random.randint(200, 700)
                self.page.mouse.wheel(0, delta)
                _human_sleep(0.4, 0.3)
        except Exception:
            pass

    # ---------------- 人类行为（反爬） ----------------

    def _wait(self, seconds: float, stop_check=None) -> bool:
        """可中断的分段等待；stop_check 返回 True 时提前结束。返回是否等到结束（未被中断）。"""
        end = time.time() + max(0.0, seconds)
        while time.time() < end:
            if stop_check and stop_check():
                return False
            time.sleep(min(0.5, max(0.0, end - time.time())))
        return True

    def mouse_wander(self, stop_check=None, brief: bool = False):
        """页面内随机鼠标游走，模拟真人视线/鼠标移动。"""
        try:
            n = random.randint(2, 4) if brief else random.randint(3, 6)
            for _ in range(n):
                if stop_check and stop_check():
                    return
                x, y = random.randint(80, 1280), random.randint(60, 760)
                self.page.mouse.move(x, y, steps=random.randint(3, 8))
                self._mouse_pos = (x, y)
                self._wait(random.uniform(0.08, 0.3), stop_check)
        except Exception:
            pass

    def human_scroll_v2(self, stop_check=None):
        """更像真人的滚动：先移动鼠标，再上下混合、变速滚动。"""
        try:
            sx, sy = random.randint(300, 900), random.randint(200, 600)
            self.page.mouse.move(sx, sy, steps=5)
            self._mouse_pos = (sx, sy)
            self._wait(random.uniform(0.2, 0.5), stop_check)
            # 偶尔先滚回顶部再往下看（真人会回看列表开头），避免永远单向向下
            if random.random() < 0.18:
                self.page.mouse.wheel(0, -random.randint(600, 1400))
                self._wait(random.uniform(0.3, 0.7), stop_check)
            for _ in range(random.randint(3, 6)):
                if stop_check and stop_check():
                    return
                direction = random.choice([1, 1, 1, -1])  # 多数向下
                self.page.mouse.wheel(0, direction * random.randint(150, 480))
                self._wait(random.uniform(0.25, 0.7), stop_check)
        except Exception:
            pass

    def dwell_read(self, low: float, high: float, wander: bool = True, stop_check=None):
        """阅读停留：随机时长，并穿插鼠标游走/小幅滚动，避免抓完就走。"""
        total = _skewed_duration(low, high)
        self.log("    （阅读停留约 %d 秒）" % int(total))
        end = time.time() + total
        while time.time() < end:
            if stop_check and stop_check():
                return
            self._wait(min(2.0, end - time.time()), stop_check)
            if wander and random.random() < 0.5:
                try:
                    if random.random() < 0.5:
                        self.mouse_wander(stop_check, brief=True)
                    else:
                        self.page.mouse.wheel(0, random.randint(-120, 220))
                except Exception:
                    pass

    def extract_job_detail_text(self) -> str:
        """提取当前详情页的岗位正文文本（职位描述/任职要求等）。

        优先取正文容器，取不到则回退页面可见文本（截断），用于白名单关键字匹配。
        任何异常都返回空串，绝不影响主流程。
        """
        try:
            return self.page.evaluate(
                """() => {
                    const sels = [
                        '.job-sec-text', '.job-detail-section .text',
                        '.detail-content', '[class*="job-sec"]', '.job-detail',
                        '.position-content', '.text'
                    ];
                    for (const s of sels) {
                        const el = document.querySelector(s);
                        if (el) {
                            const t = (el.innerText || '').trim();
                            if (t.length >= 20) return t;
                        }
                    }
                    return (document.body ? (document.body.innerText || '') : '').slice(0, 6000);
                }"""
            ) or ""
        except Exception:
            return ""

    def browse_job_detail(self, job, dwell_range, stop_check=None, list_url=None):
        """点开指定岗位详情浏览再返回列表。失败绝不影响主流程，返回是否成功。"""
        eid = job.get("encryptJobId") or job.get("jobId")
        if not eid:
            return False
        detail_url = "https://www.zhipin.com/job_detail/%s.html" % eid
        if list_url is None:
            list_url = self.page.url
        name = job.get("jobName") or str(eid)[-6:]
        try:
            self.log("  浏览岗位详情：%s" % name)
            # 优先在当前列表页点击对应岗位卡片（真人行为）；点不到才回退 URL 直达
            if not self._click_job_card(eid, stop_check=stop_check):
                self.log("    （未在当前列表定位到卡片，回退直达详情页）")
                self.navigate(detail_url)
            self._wait(random.uniform(0.8, 1.6), stop_check)
            self.mouse_wander(stop_check)
            self.human_scroll_v2(stop_check)
            self._wait(random.uniform(*dwell_range), stop_check)
            try:
                self.page.go_back(wait_until="domcontentloaded", timeout=15000)
                self._wait(random.uniform(0.8, 1.6), stop_check)
            except Exception:
                self.navigate(list_url)
            return True
        except Exception as e:
            self.log("  详情浏览异常（已忽略）：%s" % e)
            try:
                self.navigate(list_url)
            except Exception:
                pass
            return False

    def browse_random_detail(self, jobs, dwell_range, stop_check=None):
        """从给定岗位里随机挑一个浏览详情（兼容旧调用）。"""
        if not jobs:
            return
        candidates = [j for j in jobs if (j.get("encryptJobId") or j.get("jobId"))]
        if not candidates:
            return
        self.browse_job_detail(random.choice(candidates), dwell_range, stop_check)

    def human_type(self, selector, text: str):
        # selector 可以是选择器字符串，也可以是已定位好的 Locator 对象。
        # 注意：不能把 Locator 再传给 self.page.locator(selector)，否则 Playwright
        # 会把 Locator 存进 _selector，后续 .first 拼接 "_selector + ' >> nth=0'"
        # 时触发 TypeError: unsupported operand type(s) for +: 'Locator' and 'str'。
        if isinstance(selector, str):
            loc = self.page.locator(selector).first
        else:
            loc = selector
        loc.click()
        for ch in text:
            loc.press_sequentially(ch)
            _human_sleep(0.06, 0.05)

    def human_click(self, locator):
        """贝塞尔曲线移动到元素再点击，模拟真人。"""
        box = None
        try:
            box = locator.first.bounding_box()
        except Exception:
            pass
        if box:
            self._move_mouse_bezier(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            _human_sleep(0.12, 0.1)
        try:
            locator.first.click()
        except Exception:
            try:
                locator.first.click(force=True)
            except Exception as e:
                raise e

    def _move_mouse_bezier(self, tx: float, ty: float):
        """从『上一次鼠标位置』用贝塞尔曲线移动到目标点，避免每次随机起点造成瞬移。"""
        try:
            # 起点续接上一次位置（首次未知则用屏幕中心附近随机点）
            if self._mouse_pos is not None:
                sx, sy = self._mouse_pos
            else:
                sx, sy = random.randint(100, 600), random.randint(100, 500)
            steps = random.randint(18, 30)
            cp1x = (sx + tx) / 2 + random.randint(-120, 120)
            cp1y = (sy + ty) / 2 + random.randint(-120, 120)
            for i in range(1, steps + 1):
                t = i / steps
                x = (1 - t) ** 2 * sx + 2 * (1 - t) * t * cp1x + t ** 2 * tx
                y = (1 - t) ** 2 * sy + 2 * (1 - t) * t * cp1y + t ** 2 * ty
                self.page.mouse.move(x, y)
                time.sleep(random.uniform(0.005, 0.02))
            self._mouse_pos = (tx, ty)
        except Exception:
            pass

    def _click_job_card(self, eid, stop_check=None) -> bool:
        """在当前列表页定位并点击指定岗位的卡片链接（真人式开详情）。成功返回 True。"""
        if not eid or not self.page:
            return False
        try:
            # 优先：卡片里指向 job_detail/<eid> 的链接（兼容 href 带/不带 .html）
            sel = "a[href*='job_detail/%s']" % eid
            loc = self.page.locator(sel).first
            if loc.count() == 0:
                # 回退：data 属性带 eid 的卡片内首个链接
                loc = self.page.locator(
                    "[data-jobid='%s'] a, [data-job-id='%s'] a" % (eid, eid)
                ).first
            try:
                loc.wait_for(state="attached", timeout=5000)
            except Exception:
                pass
            if loc.count() == 0:
                return False
            self.human_click(loc)
            self._wait(random.uniform(0.8, 1.4), stop_check)
            return True
        except Exception:
            return False

    def click_pagination(self, page_num, stop_check=None) -> bool:
        """点击列表分页控件里的第 page_num 页（真人式翻页，替代 URL 直跳）。成功返回 True。"""
        if not self.page:
            return False
        num = str(page_num)
        try:
            # 1) 优先按 href 里 page=N 定位（最准）
            loc = self.page.locator("a[href*='page=%s']" % num).first
            if loc.count() > 0:
                self.human_click(loc)
                self._wait(random.uniform(0.8, 1.4), stop_check)
                return True
            # 2) 分页容器内文本精确等于页码的可点击元素
            for cs in (".page-area", ".page", "[class*='pagination']", "[class*='page']"):
                try:
                    container = self.page.locator(cs).first
                    if container.count() == 0:
                        continue
                    btn = container.get_by_text(num, exact=True).first
                    if btn.count() > 0:
                        self.human_click(btn)
                        self._wait(random.uniform(0.8, 1.4), stop_check)
                        return True
                except Exception:
                    continue
            return False
        except Exception:
            return False

    # ---------------- 登录态 ----------------

    def is_logged_in(self) -> bool:
        """检测是否已登录：登录按钮不存在，或出现用户头像。"""
        try:
            # 已在 zhipin 域内就不重复导航，减少高频刷首页的异常导航指纹
            cur = (self.page.url or "") if self.page else ""
            if "zhipin.com" not in cur:
                self.navigate(app_config.LOGIN_URL)
                _human_sleep(1.5, 0.5)
            # 登录按钮存在 = 未登录
            login_btn = self.page.locator(
                "a.header-login-btn, .header-login-btn, a[ka='header-login']"
            )
            if login_btn.count() > 0:
                return False
            # 头像 / 用户菜单存在 = 已登录
            user = self.page.locator(".header-user, .user-nav, [class*='user-avatar']")
            return user.count() > 0
        except Exception:
            return False

    def ensure_login(self, timeout_sec: int = 300) -> bool:
        """未登录则唤起扫码并等待。返回最终是否登录。"""
        if self.is_logged_in():
            self.log("检测到已登录，继续。")
            return True
        self.log("未检测到登录态，尝试唤起扫码登录…")
        try:
            before = set(self.context.pages)
            loc = self.page.locator(
                "a.header-login-btn, .header-login-btn, a[ka='header-login']"
            ).first
            self.human_click(loc)
            _human_sleep(2.5, 0.8)
            # 在哪个页面出现扫码
            target = self.page
            new_pages = [p for p in self.context.pages if p not in before]
            if new_pages:
                target = new_pages[-1]
                self.log("登录在新标签页打开，请扫码。")
            # 等待扫码标题出现（强约束）
            title = target.locator("text=微信扫码").first
            try:
                title.wait_for(state="visible", timeout=15000)
            except Exception:
                self.log("未出现扫码界面，请在浏览器中手动完成登录后点击『我已登录』。")
                self._wait_manual_confirm(timeout_sec)
                return self.is_logged_in()
            self.log("请用 Boss 直聘 APP 扫码登录（等待 %d 秒）…" % timeout_sec)
            # 等待扫码面板消失 = 登录完成；超时算失败
            try:
                title.wait_for(state="hidden", timeout=timeout_sec * 1000)
                _human_sleep(2, 0.5)
            except Exception:
                self.log("扫码等待超时。")
                return False
            ok = self.is_logged_in()
            if ok:
                self.log("登录成功。")
            return ok
        except Exception as e:
            self.log("登录流程异常：%s" % e)
            return False

    def _wait_manual_confirm(self, timeout_sec: int):
        self._verify_manual_event.clear()
        self.on_verify(True)
        self._verify_manual_event.wait(timeout=timeout_sec)
        self.on_verify(False)

    # ---------------- 验证处理 ----------------

    def detect_verification(self) -> bool:
        """检测当前页是否出现人机验证。"""
        try:
            for sel in app_config.VERIFY_SELECTORS:
                if self.page.locator(sel).count() > 0:
                    return True
            for hint in app_config.VERIFY_HINTS:
                if self.page.locator("text=%s" % hint).count() > 0:
                    return True
        except Exception:
            pass
        return False

    def handle_verification(self, auto_slider: bool = False, stop_check=None,
                            max_auto_attempts: int = 1) -> tuple:
        """检测到验证时处理。默认不自动拖滑块（失败易加重风控），直接等人工。
        返回 (是否遇到验证, 是否解除)。"""
        if not self.detect_verification():
            return (False, True)
        self.log("检测到人机验证。")
        if auto_slider:
            for attempt in range(1, max_auto_attempts + 1):
                if stop_check and stop_check():
                    break
                if self._try_auto_slider():
                    self._wait(2, stop_check)
                    if not self.detect_verification():
                        self.log("自动验证通过（第 %d 次）。" % attempt)
                        return (True, True)
                self._wait(1, stop_check)
        self.log("请在浏览器中手动完成验证，然后点『我已完成验证/登录』。")
        self._wait_manual_confirm(timeout_sec=600)
        return (True, not self.detect_verification())

    def _try_auto_slider(self) -> bool:
        """尝试定位并拖动滑块。返回是否执行了拖动（不保证通过）。"""
        btn = None
        for sel in app_config.SLIDER_BTN_SELECTORS:
            try:
                if self.page.locator(sel).count() > 0:
                    btn = self.page.locator(sel).first
                    break
            except Exception:
                continue
        if btn is None:
            return False
        # 轨道宽度
        track_w = 300
        for sel in app_config.SLIDER_TRACK_SELECTORS:
            try:
                b = self.page.locator(sel).first.bounding_box()
                if b and b["width"] > 50:
                    track_w = int(b["width"])
                    break
            except Exception:
                continue
        try:
            bb = btn.bounding_box()
            if not bb:
                return False
            sx, sy = bb["x"] + bb["width"] / 2, bb["y"] + bb["height"] / 2
            self.page.mouse.move(sx, sy)
            self.page.mouse.down()
            # 分段拖动 + 随机抖动
            distance = track_w - bb["width"] - 5
            steps = random.randint(25, 40)
            for i in range(1, steps + 1):
                t = i / steps
                # ease-out 缓动 + 微小抖动
                x = sx + distance * (1 - (1 - t) ** 2) + random.uniform(-1.5, 1.5)
                y = sy + random.uniform(-1, 1)
                self.page.mouse.move(x, y)
                time.sleep(random.uniform(0.008, 0.025))
            time.sleep(random.uniform(0.1, 0.3))
            self.page.mouse.up()
            return True
        except Exception as e:
            self.log("拖动滑块异常：%s" % e)
            return False

    def notify_manual_done(self):
        """UI 调用：人工完成验证/登录后唤醒等待线程。"""
        self._verify_manual_event.set()
