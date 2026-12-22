"""商品采集适配器与闲鱼浏览器会话管理。"""

from __future__ import annotations

import inspect
import json
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import ProxyHandler, build_opener

ROOT = Path(__file__).parent.resolve()
PROFILE_DIR = ROOT / "data" / "xianyu-browser-profile"
LAUNCH_LOCK = threading.Lock()


def goofish_url(url: str, *, search: bool = False) -> bool:
    try:
        parsed = urlparse(url)
        return (
            parsed.scheme == "https"
            and parsed.netloc.lower() in {"www.goofish.com", "goofish.com"}
            and (not search or parsed.path.rstrip("/") == "/search")
            and not any(c.isspace() for c in url)
        )
    except ValueError:
        return False


class Collector:
    def collect(self, rule: dict[str, Any]) -> list[dict[str, Any]]:
        raise NotImplementedError


class DemoCollector(Collector):
    """本地样例源，用来验证筛选、去重、记录与提醒。"""

    def collect(self, rule: dict[str, Any]) -> list[dict[str, Any]]:
        keyword = rule.get("keyword") or "闲置商品"
        stamp = datetime.now().strftime("%H%M")
        return [
            {
                "id": f"demo-{rule['id']}-{datetime.now().strftime('%Y%m%d')}",
                "title": f"{keyword} 个人闲置，成色不错",
                "price": 499.0,
                "url": rule.get("search_url") or "https://www.goofish.com/",
                "image": "",
                "seller": "本地演示卖家",
                "published_text": f"刚刚发现 {stamp}",
            }
        ]


def chrome_path() -> Path | None:
    override = os.environ.get("DUNHUO_BROWSER")
    if override:
        path = Path(override).expanduser()
        return path if path.is_file() else None
    candidates = []
    for base in (Path("/Applications"), Path.home() / "Applications"):
        for name in ("Google Chrome", "Microsoft Edge", "Chromium"):
            candidates.append(base / f"{name}.app/Contents/MacOS/{name}")
    for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        if base := os.environ.get(key):
            candidates.extend(
                [
                    Path(base) / "Google/Chrome/Application/chrome.exe",
                    Path(base) / "Microsoft/Edge/Application/msedge.exe",
                ]
            )
    for name in ("google-chrome", "microsoft-edge", "chromium", "chromium-browser"):
        if path := shutil.which(name):
            candidates.append(Path(path))
    return next((path for path in candidates if path.is_file()), None)


def browser_endpoint() -> str | None:
    """只连接独立配置目录记录的浏览器，避免误用其他调试会话。"""
    try:
        lines = (PROFILE_DIR / "DevToolsActivePort").read_text(encoding="utf-8").splitlines()
        port = int(lines[0])
        if not 1 <= port <= 65535 or not lines[1].startswith("/devtools/browser/"):
            return None
        endpoint = f"127.0.0.1:{port}"
        opener = build_opener(ProxyHandler({}))
        with opener.open(f"http://{endpoint}/json/version", timeout=1) as response:
            actual = json.load(response).get("webSocketDebuggerUrl")
        expected = f"ws://{endpoint}{lines[1]}"
        if actual == expected:
            return expected
    except (OSError, ValueError, IndexError, AttributeError):
        pass
    return None


def browser_status() -> dict[str, Any]:
    if browser_endpoint():
        return {"ready": True, "message": "已连接独立浏览器，请在浏览器内确认登录状态"}
    return {"ready": False, "message": "尚未打开闲鱼登录浏览器"}


def open_xianyu_browser() -> dict[str, Any]:
    with LAUNCH_LOCK:
        if browser_endpoint():
            return {"ready": True, "message": "登录浏览器已经打开"}
        executable = chrome_path()
        if not executable:
            raise RuntimeError("未找到 Chrome 或 Edge，请安装浏览器或设置 DUNHUO_BROWSER")
        PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(
            [
                str(executable),
                "--remote-debugging-port=0",
                "--remote-debugging-address=127.0.0.1",
                f"--user-data-dir={PROFILE_DIR}",
                "--no-first-run",
                "--no-default-browser-check",
                "https://www.goofish.com/login",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(40):
            time.sleep(0.25)
            if browser_endpoint():
                return {"ready": True, "message": "请在新窗口手动登录闲鱼"}
        raise RuntimeError("启动超时，请先关闭本工具的独立浏览器再重试")


# 只读搜索页渲染出的商品。登录框、空结果和推荐列表可能同时存在。
SEARCH_SNAPSHOT = r"""
() => {
    const visible = el => el && el.getClientRects().length > 0 &&
        getComputedStyle(el).visibility !== 'hidden';
    const shown = selector => [...document.querySelectorAll(selector)].some(visible);
    if (shown('iframe#alibaba-login-box, iframe[src*="passport.goofish.com/mini_login"]'))
        return {state: 'login'};
    if (shown('iframe#baxia-dialog-content, iframe[src*="captcha"], #nocaptcha'))
        return {state: 'verify'};
    if (shown('[class*="empty-text-notfound"], [class*="empty-feed-container"]'))
        return {state: 'empty'};

    const anchors = document.querySelectorAll('a[href*="/item"], a[href*="/detail"], a[href*="/offer"]');
    const rows = [];
    for (const a of anchors) {
        if (!visible(a) || a.closest('[class*="recommend"], [class*="empty-feed"]')) continue;
        const card = a.closest('[class*="feeds-item-wrap"], article, li, [class*="card-wrap"]') || a;
        const title = card.querySelector('[class*="main-title"], [class*="row1-wrap-title"]');
        const price = card.querySelector('[class*="price-wrap"]');
        const seller = card.querySelector('[class*="seller-text"]');
        const img = card.querySelector('img');
        rows.push({
            href: a.href, title: title?.innerText?.trim(), text: a.innerText.trim(),
            priceText: price?.textContent?.trim(), seller: seller?.innerText?.trim(),
            cardText: card.innerText.trim(), image: img?.currentSrc || img?.src || '', alt: img?.alt || ''
        });
    }
    return {state: 'results', rows};
}
"""


PUBLISH_WINDOWS = (0, 3, 7, 14)


class XianyuCdpCollector(Collector):
    """连接用户已登录的可见 Chrome，不规避登录、验证码或风控。"""

    def __init__(self, wait_seconds: int = 60, keep_failed: bool = True):
        self.keep_failed = keep_failed
        self.wait_ms = max(15, min(int(wait_seconds), 180)) * 1000

    def collect(self, rule: dict[str, Any]) -> list[dict[str, Any]]:
        endpoint = browser_endpoint()
        if not endpoint:
            raise RuntimeError("请先在通知设置中打开闲鱼登录浏览器，并完成手动登录")
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as error:
            raise RuntimeError("缺少 Playwright，请执行 python -m pip install playwright") from error
        query = rule.get("keyword", "")
        search_url = rule.get("search_url") or f"https://www.goofish.com/search?q={quote(query)}"
        if not goofish_url(search_url, search=True):
            raise ValueError("请使用 https://www.goofish.com/search 开头的闲鱼搜索链接")
        with sync_playwright() as playwright:
            # Edge 关闭最后一个窗口后可能仍在运行，不要改动已有会话的下载设置。
            connect = playwright.chromium.connect_over_cdp
            options = {"no_defaults": True} if "no_defaults" in inspect.signature(connect).parameters else {}
            browser = connect(endpoint, timeout=10000, **options)
            context = browser.contexts[0]
            page = context.new_page()
            keep_page_open = False
            try:
                deadline = time.monotonic() + self.wait_ms / 1000
                page.goto(search_url, wait_until="domcontentloaded", timeout=self.wait_ms)
                items = self._wait_for_items(page, deadline)
                days = rule.get("published_days", 0)
                if not days or not items:
                    return items
                return self._filter_by_age(page, deadline, days)
            except Exception as error:
                keep_page_open = self.keep_failed
                if "Timeout" in type(error).__name__:
                    raise RuntimeError(
                        f"等待 {self.wait_ms // 1000} 秒后仍未识别搜索结果，请检查网络、登录或页面结构"
                    ) from error
                raise
            finally:
                if not keep_page_open:
                    page.close()
                browser.close()

    def _filter_by_age(self, page: Any, deadline: float, days: int) -> list[dict[str, Any]]:
        """使用闲鱼页面上的发布时间选项，确认旧列表已替换，避免混入未筛选的结果。"""
        if days not in PUBLISH_WINDOWS or not days:
            raise ValueError("发布时间范围无效")
        label = f"{days}天内"
        titles = page.locator('span[class*="search-select-title"]')
        selected = titles.filter(has_text=re.compile(f"^{label}$"))
        if not selected.count():
            menu = titles.filter(has_text=re.compile(r"^(新发布|3天内|7天内|14天内)$"))
            if menu.count() != 1:
                raise RuntimeError("未找到闲鱼的发布时间菜单，已停止本次检查")
            from playwright.sync_api import TimeoutError as PlaywrightTimeout

            def remaining_ms() -> int:
                return max(1, int((deadline - time.monotonic()) * 1000))

            try:
                old = page.locator('a[class*="feeds-item-wrap"]').first.element_handle(
                    timeout=min(3000, remaining_ms())
                )
                menu.hover(timeout=min(3000, remaining_ms()))
                option = page.locator('[class*="search-select-item--"]').filter(
                    has_text=re.compile(f"^{label}$")
                )
                option.click(timeout=min(3000, remaining_ms()))
                page.mouse.move(0, 0)
                selected.wait_for(state="visible", timeout=min(3000, remaining_ms()))
                old.wait_for_element_state("hidden", timeout=remaining_ms())
            except PlaywrightTimeout as error:
                raise RuntimeError(f"未确认闲鱼已切换到{label}发布，已跳过本次检查") from error
        items = self._wait_for_items(page, deadline)
        if not selected.is_visible():
            raise RuntimeError("闲鱼发布时间筛选已失效，已跳过本次检查")
        return items

    def _wait_for_items(self, page: Any, deadline: float) -> list[dict[str, Any]]:
        previous = None
        while True:
            if not goofish_url(page.url, search=True):
                raise RuntimeError("已离开搜索页，请先完成登录或验证")
            snapshot = page.evaluate(SEARCH_SNAPSHOT)
            state = snapshot["state"]
            if state == "login":
                raise RuntimeError("闲鱼要求登录，请在独立浏览器中扫码登录后再检查")
            if state == "verify":
                raise RuntimeError("闲鱼要求安全验证，请在独立浏览器中手动完成后再检查")
            items = self._parse_items(snapshot.get("rows", []))
            # 连续两次结果相同后再返回。等待过程中若弹出登录框，不使用之前的卡片。
            current = (state, [(item["id"], item["price"]) for item in items])
            ready = bool(items) or state == "empty"
            if ready and previous == current:
                return items
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if ready:
                    return items
                raise TimeoutError
            previous = current
            page.wait_for_timeout(min(remaining * 1000, 800 if ready else 500))

    @staticmethod
    def _parse_items(raw_items: list[dict[str, str]]) -> list[dict[str, Any]]:
        collected: dict[str, dict[str, Any]] = {}
        for raw in raw_items:
            href, text, card_text = raw.get("href", ""), raw.get("text", ""), raw.get("cardText", "")
            if not goofish_url(href) or not re.match(
                r"^/(item|detail|offer)(/|$)", urlparse(href).path, re.IGNORECASE
            ):
                continue
            # 闲鱼将货币符号、整数和小数分别渲染。优先读现价节点，避开标题和划线原价。
            price_text = raw.get("priceText") or card_text
            price_match = re.search(
                r"[¥￥]\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)(?![\d.,万千])", price_text
            )
            if not price_match:
                continue
            parsed = urlparse(href)
            query = parse_qs(parsed.query)
            item_id = (query.get("id") or query.get("itemId") or [""])[0]
            if not item_id:
                item_id = parsed.path.rstrip("/").split("/")[-1]
                if not item_id.isdigit():
                    continue
            title = re.sub(
                r"\s+", " ", raw.get("title") or raw.get("alt") or (text or card_text or " ").splitlines()[0]
            ).strip()
            if len(title) < 2:
                continue
            collected[item_id] = {
                "id": f"xianyu-{item_id}",
                "title": title[:180],
                "price": float(price_match.group(1).replace(",", "")),
                "url": href,
                "image": raw.get("image", ""),
                "seller": (raw.get("seller") or "闲鱼卖家")[:60],
                "published_text": "页面发现",
            }
        return list(collected.values())
