"""商品采集适配器与闲鱼浏览器会话管理。"""

from __future__ import annotations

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
            browser = playwright.chromium.connect_over_cdp(endpoint, timeout=10000)
            context = browser.contexts[0]
            page = context.new_page()
            keep_page_open = False
            try:
                deadline = time.monotonic() + self.wait_ms / 1000
                page.goto(search_url, wait_until="domcontentloaded", timeout=self.wait_ms)
                links = page.locator('a[href*="/item"], a[href*="/detail"], a[href*="/offer"]')
                # 只在能解析出价格和商品 ID 后结束等待，再给剩余卡片一次渲染机会。
                found = []
                while True:
                    if not goofish_url(page.url, search=True):
                        raise RuntimeError("已离开搜索页，请先完成登录或验证")
                    raw_items = links.evaluate_all("""
                      (anchors) => anchors.map((a) => {
                        const card = a.closest('article, li, [class*=item], [class*=card]') || a.parentElement;
                        const img = card?.querySelector('img');
                        return { href: a.href, text: (a.innerText || '').trim(),
                          cardText: (card?.innerText || '').trim(), image: img?.currentSrc || img?.src || '', alt: img?.alt || '' };
                      })
                    """)
                    items = self._parse_items(raw_items)
                    if found:
                        return items or found
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        if items:
                            return items
                        raise TimeoutError
                    found = items
                    page.wait_for_timeout(min(remaining * 1000, 800 if items else 500))
            except Exception as error:
                keep_page_open = self.keep_failed
                if "Timeout" in type(error).__name__:
                    raise RuntimeError(
                        f"页面在 {self.wait_ms // 1000} 秒内仍未加载出商品；请确认登录和验证码后重试"
                    ) from error
                raise
            finally:
                # 成功的检查关闭临时标签，仅手动检查失败时保留，方便确认网络、登录或验证码状态。
                if not keep_page_open:
                    page.close()
                browser.close()

    @staticmethod
    def _parse_items(raw_items: list[dict[str, str]]) -> list[dict[str, Any]]:
        collected: dict[str, dict[str, Any]] = {}
        for raw in raw_items:
            href, text, card_text = raw.get("href", ""), raw.get("text", ""), raw.get("cardText", "")
            if not goofish_url(href) or not re.match(
                r"^/(item|detail|offer)(/|$)", urlparse(href).path, re.IGNORECASE
            ):
                continue
            price_match = re.search(
                r"[¥￥]\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)(?![\d.,万千])", card_text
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
            title = re.sub(r"\s+", " ", raw.get("alt") or text or card_text.splitlines()[0]).strip()
            if len(title) < 2:
                continue
            collected[item_id] = {
                "id": f"xianyu-{item_id}",
                "title": title[:180],
                "price": float(price_match.group(1).replace(",", "")),
                "url": href,
                "image": raw.get("image", ""),
                "seller": "闲鱼卖家",
                "published_text": "页面发现",
            }
        return list(collected.values())
