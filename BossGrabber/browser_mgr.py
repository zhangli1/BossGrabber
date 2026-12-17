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
  // webdriver
  Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
  // chrome
  window.chrome = window.chrome || { runtime: {} };
  // languages / plugins
  Object.defineProperty(navigator, 'languages', { get: () => ['zh-CN', 'zh', 'en'] });
  Object.defineProperty(navigator, 'plugins', { get: () => [1,2,3,4,5] });
  // permissions
  const origQuery = window.navigator.permissions.query;
  window.navigator.permissions.query = (p) =>
    p.name === 'notifications'
      ? Promise.resolve({ state: Notification.permission })
      : origQuery(p);
  // WebGL vendor
  try {
    const getParameter = WebGLRenderingContext.prototype.getParameter;
    WebGLRenderingContext.prototype.getParameter = function(p) {
      if (p === 37445) return 'Intel Inc.';
      if (p === 37446) return 'Intel Iris OpenGL Engine';
      return getParameter.apply(this, [p]);
    };
  } catch(e){}
})();
"""


def _human_sleep(base: float, jitter: float = 0.4):
    time.sleep(max(0.05, base + random.uniform(-jitter, jitter)))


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

    # ---------------- 生命周期 ----------------

    def start(self):
        if self.page is not None:
            return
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
        try:
            pos = self.page.evaluate(
                "() => { return {x: window.scrollX, y: window.scrollY}; }"
            )
            # 取一个起点（已知位置不易得，用屏幕中心附近随机起点）
            sx = random.randint(100, 600)
            sy = random.randint(100, 500)
            steps = random.randint(18, 30)
            cp1x = (sx + tx) / 2 + random.randint(-120, 120)
            cp1y = (sy + ty) / 2 + random.randint(-120, 120)
            for i in range(1, steps + 1):
                t = i / steps
                x = (1 - t) ** 2 * sx + 2 * (1 - t) * t * cp1x + t ** 2 * tx
                y = (1 - t) ** 2 * sy + 2 * (1 - t) * t * cp1y + t ** 2 * ty
                self.page.mouse.move(x, y)
                time.sleep(random.uniform(0.005, 0.02))
        except Exception:
            pass

    # ---------------- 登录态 ----------------

    def is_logged_in(self) -> bool:
        """检测是否已登录：登录按钮不存在，或出现用户头像。"""
        try:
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

    def handle_verification(self, max_auto_attempts: int = 3) -> bool:
        """检测到验证时：先尝试自动拖滑块，失败则等待人工。返回是否解除。"""
        if not self.detect_verification():
            return True
        self.log("检测到人机验证，尝试自动通过…")
        for attempt in range(1, max_auto_attempts + 1):
            if self._try_auto_slider():
                _human_sleep(2, 0.6)
                if not self.detect_verification():
                    self.log("第 %d 次自动验证通过。" % attempt)
                    return True
            _human_sleep(1, 0.4)
        self.log("自动验证未通过，请在浏览器中手动完成，然后点『我已完成验证』。")
        self._wait_manual_confirm(timeout_sec=600)
        return not self.detect_verification()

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
