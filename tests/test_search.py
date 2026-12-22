"""基于闲鱼网页结构的离线回归测试，不访问外部站点。"""

import time
import unittest
from copy import deepcopy
from unittest.mock import Mock, patch

import app
import collectors as c

ROW = {
    "href": "https://www.goofish.com/item?id=42",
    "title": "N100 小主机，原价 ¥1200",
    "text": "N100 小主机，原价 ¥1200\n功能完好无维修\n¥\n450\n.50\n¥800",
    "priceText": "¥450.50",
    "seller": "示例卖家",
}


class SearchTest(unittest.TestCase):
    def wait(self, *snapshots):
        page = Mock(url="https://www.goofish.com/search?q=N100")
        page.evaluate.side_effect = snapshots
        return c.XianyuCdpCollector()._wait_for_items(page, time.monotonic() + 5)

    def test_login_after_results(self):
        with self.assertRaisesRegex(RuntimeError, "扫码登录"):
            self.wait({"state": "results", "rows": [ROW]}, {"state": "login"})

    def test_verification(self):
        with self.assertRaisesRegex(RuntimeError, "手动完成"):
            self.wait({"state": "verify"})

    def test_empty_results(self):
        self.assertEqual(self.wait({"state": "empty"}, {"state": "empty"}), [])

    def test_price_and_title(self):
        snapshot = {"state": "results", "rows": [ROW]}
        (item,) = self.wait(snapshot, snapshot)
        self.assertEqual(item["title"], ROW["title"])
        self.assertEqual(item["seller"], ROW["seller"])
        self.assertEqual(item["price"], 450.5)
        self.assertTrue(app.match(app.default_store()["rules"][0], item)[0])

    def test_preview_is_read_only(self):
        store = app.default_store()
        initial = deepcopy(store)
        (item,) = c.XianyuCdpCollector._parse_items([ROW])
        with (
            patch.object(app, "STORE", store),
            patch.object(app.XianyuCdpCollector, "collect") as collect,
            patch.object(app, "send_email") as send,
            patch.object(app, "save_store") as save,
        ):
            collect.return_value = [item, dict(item, price=900)]
            preview = app.run_rule("rule-example", preview=True)
            self.assertEqual([r["reason"] for r in preview["rows"]], ["命中", "高于最高价格"])
            collect.side_effect = RuntimeError("请登录")
            with self.assertRaisesRegex(RuntimeError, "请登录"):
                app.run_rule("rule-example", preview=True)
            send.assert_not_called()
            save.assert_not_called()
            self.assertEqual(initial, store)
            self.assertFalse(app.RUNNING)


class SearchDomTest(unittest.TestCase):
    def test_search_dom(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("未安装 Playwright")
        path = c.chrome_path()
        if not path:
            self.skipTest("未安装 Chrome 或 Edge")
        card = """
          <a href="https://www.goofish.com/item?id=42" class="feeds-item-wrap--example">
            <div class="main-title--example">N100 小主机，原价 ¥1200</div>
            <div>功能完好无维修</div>
            <div class="price-wrap--example"><span>¥</span><span>450</span><span>.50</span></div>
            <div class="price-desc--example">¥800</div>
            <div class="seller-text--example">示例卖家</div>
          </a>"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=str(path), headless=True)
            page = browser.new_page()
            try:
                page.set_content(f'<div class="empty-feed-container--example">{card}</div>')
                self.assertEqual(page.evaluate(c.SEARCH_SNAPSHOT), {"state": "empty"})
                page.set_content('<iframe id="alibaba-login-box"></iframe>' + card)
                self.assertEqual(page.evaluate(c.SEARCH_SNAPSHOT), {"state": "login"})
                page.set_content('<iframe id="baxia-dialog-content"></iframe>' + card)
                self.assertEqual(page.evaluate(c.SEARCH_SNAPSHOT), {"state": "verify"})
                page.set_content('<iframe hidden id="alibaba-login-box"></iframe>' + card)
                snapshot = page.evaluate(c.SEARCH_SNAPSHOT)
                self.assertEqual(len(snapshot["rows"]), 1)
                (item,) = c.XianyuCdpCollector._parse_items(snapshot["rows"])
                self.assertEqual(item["title"], ROW["title"])
                self.assertEqual(item["price"], 450.5)
                self.assertEqual(item["seller"], ROW["seller"])

                # 完全本地的搜索页，先显示旧结果，选中时间后异步替换。
                html = (
                    """
                  <span class="search-select-title--fixture">新发布</span>
                  <button class="search-select-item--fixture" onclick="applyFilter()">3天内</button>
                  <script>
                    function applyFilter() {
                      document.querySelector('span').textContent='3天内';
                      setTimeout(() => {
                        const a = document.querySelector('a');
                        const fresh = a.cloneNode(true);
                        fresh.href='/item?id=84';
                        a.replaceWith(fresh);
                      }, 150);
                    }
                  </script>"""
                    + card
                )
                page.route(
                    "**/*",
                    lambda route: route.fulfill(
                        status=200, content_type="text/html; charset=utf-8", body=html
                    ),
                )
                page.goto("https://www.goofish.com/search?q=example")
                collector = c.XianyuCdpCollector()
                results = collector._filter_by_age(page, time.monotonic() + 5, 3)
                self.assertEqual([r["id"] for r in results], ["xianyu-84"])
                page.set_content(card)
                with self.assertRaisesRegex(RuntimeError, "发布时间菜单"):
                    collector._filter_by_age(page, time.monotonic() + 2, 7)
            finally:
                browser.close()
