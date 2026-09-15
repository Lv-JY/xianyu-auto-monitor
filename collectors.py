"""商品采集适配器与闲鱼浏览器会话管理。"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import urlopen

ROOT = Path(__file__).parent.resolve()
PROFILE_DIR = ROOT / "data" / "xianyu-browser-profile"
DEBUG_PORT = 9222


class Collector:
    def collect(self, rule: dict[str, Any]) -> list[dict[str, Any]]:
        raise NotImplementedError


class DemoCollector(Collector):
    """本地样例源，用来验证筛选、去重、记录与提醒。"""

    def collect(self, rule: dict[str, Any]) -> list[dict[str, Any]]:
        keyword = rule.get("keyword") or "闲置商品"
        stamp = datetime.now().strftime("%H%M")
        return [{
            "id": f"demo-{rule['id']}-{datetime.now().strftime('%Y%m%d')}",
            "title": f"{keyword} 个人闲置，成色不错",
            "price": 499.0,
            "url": rule.get("search_url") or "https://www.goofish.com/",
            "image": "",
            "seller": "本地演示卖家",
            "published_text": f"刚刚发现 {stamp}",
        }]


def chrome_path() -> Path | None:
    candidates = [
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
    ]
    return next((path for path in candidates if path.exists()), None)


def browser_status() -> dict[str, Any]:
    try:
        with urlopen(f"http://127.0.0.1:{DEBUG_PORT}/json/version", timeout=1.5):
            pass
        return {"ready": True, "message": "闲鱼浏览器已连接"}
    except Exception:
        return {"ready": False, "message": "尚未打开闲鱼登录浏览器"}


def open_xianyu_browser() -> dict[str, Any]:
    """启动可见的普通 Chrome 会话，登录完全由用户手动完成。"""
    executable = chrome_path()
    if not executable:
        raise RuntimeError("未找到 Chrome 或 Edge，请安装其中一个浏览器后重试")
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    if browser_status()["ready"]:
        return {"ready": True, "message": "闲鱼登录浏览器已经打开"}
    subprocess.Popen([
        str(executable), f"--remote-debugging-port={DEBUG_PORT}",
        f"--user-data-dir={PROFILE_DIR}", "--no-first-run", "https://www.goofish.com/login",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(20):
        time.sleep(0.25)
        if browser_status()["ready"]:
            return {"ready": True, "message": "登录浏览器已打开，请在新窗口手动登录闲鱼"}
    raise RuntimeError("浏览器启动超时，请关闭后重试")


class XianyuCdpCollector(Collector):
    """连接用户已登录的可见 Chrome，不规避登录、验证码或风控。"""

    def __init__(self, wait_seconds: int = 60):
        self.wait_ms = max(15, min(int(wait_seconds), 180)) * 1000

    def collect(self, rule: dict[str, Any]) -> list[dict[str, Any]]:
        if not browser_status()["ready"]:
            raise RuntimeError("请先在通知设置中打开闲鱼登录浏览器，并完成手动登录")
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as error:
            raise RuntimeError("缺少 Playwright，请执行 python -m pip install playwright") from error
        query = rule.get("keyword", "")
        search_url = rule.get("search_url") or f"https://www.goofish.com/search?q={quote(query)}"
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp("http://127.0.0.1:9222")
            context = browser.contexts[0]
            page = context.new_page()
            keep_page_open = False
            try:
                page.goto(search_url, wait_until="domcontentloaded", timeout=self.wait_ms)
                # 商品列表是异步渲染的。等待商品详情链接和价格同时出现，
                # 而不是固定等待几秒后马上关闭标签页。
                page.wait_for_function("""
                  () => [...document.querySelectorAll('a[href]')].some((a) => {
                    const href = a.href || '';
                    const card = a.closest('article, li, [class*=item], [class*=card]') || a.parentElement;
                    const text = card?.innerText || '';
                    return /\\/(item|detail|offer)|[?&](id|itemId)=/i.test(href) && /[¥￥]\\s*\\d/.test(text);
                  })
                """, timeout=self.wait_ms, polling=500)
                page.wait_for_timeout(800)  # 最后给图片和文本一次稳定渲染机会。
                raw_items = page.locator("a[href]").evaluate_all("""
                  (anchors) => anchors.map((a) => {
                    const card = a.closest('article, li, [class*=item], [class*=card]') || a.parentElement;
                    const img = card?.querySelector('img');
                    return { href: a.href, text: (a.innerText || a.textContent || '').trim(),
                      cardText: (card?.innerText || '').trim(), image: img?.currentSrc || img?.src || '', alt: img?.alt || '' };
                  })
                """)
                items = self._parse_items(raw_items)
                if not items:
                    keep_page_open = True
                    raise RuntimeError("页面已打开，但尚未识别到商品；该标签页已保留，请确认页面内容后重试")
                return items
            except Exception as error:
                keep_page_open = True
                if "Timeout" in type(error).__name__:
                    raise RuntimeError(f"页面在 {self.wait_ms // 1000} 秒内仍未加载出商品；标签页已保留，可等待页面加载完成后再检查") from error
                raise
            finally:
                # 成功的检查关闭临时标签，失败时保留，方便确认网络、登录或验证码状态。
                if not keep_page_open:
                    page.close()
                browser.close()

    @staticmethod
    def _parse_items(raw_items: list[dict[str, str]]) -> list[dict[str, Any]]:
        collected: dict[str, dict[str, Any]] = {}
        for raw in raw_items:
            href, text, card_text = raw.get("href", ""), raw.get("text", ""), raw.get("cardText", "")
            if not re.search(r"/(item|detail|offer)|[?&](id|itemId)=", href, re.I):
                continue
            price_match = re.search(r"[¥￥]\s*(\d+(?:\.\d{1,2})?)", card_text)
            if not price_match:
                continue
            parsed = urlparse(href)
            query = parse_qs(parsed.query)
            item_id = (query.get("id") or query.get("itemId") or [""])[0]
            item_id = item_id or hashlib.sha256(href.encode("utf-8")).hexdigest()[:24]
            title = re.sub(r"\s+", " ", raw.get("alt") or text or card_text.splitlines()[0]).strip()
            if len(title) < 2:
                continue
            collected[item_id] = {
                "id": f"xianyu-{item_id}", "title": title[:180], "price": float(price_match.group(1)),
                "url": href, "image": raw.get("image", ""), "seller": "闲鱼卖家", "published_text": "页面发现",
            }
        return list(collected.values())
