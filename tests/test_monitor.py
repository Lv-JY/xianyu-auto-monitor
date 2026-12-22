"""离线回归测试，所有数据均写入临时目录。"""

import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import app
import collectors

RULE = "rule-example"
ITEM = {"id": "xianyu-42", "title": "N100 小主机", "price": 499, "url": "https://www.goofish.com/item?id=42"}


class MonitorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for name, value in (("STORE_PATH", Path(temp.name) / "store.json"), ("STORE", app.default_store())):
            context = patch.object(app, name, value)
            context.start()
            self.addCleanup(context.stop)

    def check_price(self, price):
        with patch.object(app.DemoCollector, "collect", return_value=[dict(ITEM, price=price)]):
            return app.run_rule(RULE)["hits"]

    def test_publish_window_validation_and_edits(self):
        for days in (0, 3, 7, 14):
            rule = app.normalize_rule({"published_days": str(days)}, app.find_rule(RULE))
            self.assertEqual(app.normalize_rule({"enabled": False}, rule)["published_days"], days)
        for invalid in (-1, 1, 6, 15, True, 3.5):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                app.normalize_rule({"published_days": invalid}, app.find_rule(RULE))

    def test_check_log_counts_and_history(self):
        app.STORE["settings"].update(source_mode="xianyu", price_drop_enabled=True)
        app.find_rule(RULE)["published_days"] = 7
        with patch.object(app.XianyuCdpCollector, "collect") as collect:
            collect.return_value = [
                ITEM,
                dict(ITEM, id="other", price=1000),
                dict(ITEM, id="third", title="N100 配件"),
            ]
            app.run_rule(RULE, scheduled=True)
            app.run_rule(RULE)
            collect.return_value = [dict(ITEM, price=450)]
            app.run_rule(RULE)
            collect.side_effect = RuntimeError("登录过期")
            with self.assertRaises(RuntimeError):
                app.run_rule(RULE)
        fail, drop, repeat, first = app.load_store()["rules"][0]["checks"]
        self.assertTrue(fail["failed"])
        self.assertEqual(drop["drops"], 1)
        self.assertTrue(first["scheduled"])
        self.assertEqual(first["published_days"], 7)
        self.assertEqual(first["source_mode"], "xianyu")
        self.assertEqual(first["excluded"], {"高于最高价格": 1, "包含排除词": 1})
        self.assertEqual((first["checked"], first["matched"], first["hits"]), (3, 1, 1))
        self.assertEqual((repeat["matched"], repeat["repeated"], repeat["hits"]), (1, 1, 0))
        self.assertEqual(app.STORE["records"][0]["source_mode"], "xianyu")
        self.assertEqual(app.normalize_rule({"checks": []}, app.find_rule(RULE))["checks"][0], fail)

    def test_check_log_retention(self):
        self.check_price(450)
        for _ in range(12):
            self.check_price(450)
        entries = app.load_store()["rules"][0]["checks"]
        self.assertEqual(len(entries), 10)
        self.assertTrue(all(entry["repeated"] == 1 for entry in entries))

    def test_matching(self):
        rule = dict(app.find_rule(RULE), required_terms="n100，16g")
        self.assertFalse(app.match(rule, ITEM)[0])
        rule["required_mode"] = "any"
        for price in (300, 800):
            self.assertTrue(app.match(rule, dict(ITEM, price=price))[0])
        for price in (299.9, 801, float("nan"), None, True):
            self.assertFalse(app.match(rule, dict(ITEM, price=price))[0])
        self.assertFalse(app.match(rule, dict(ITEM, title="维修 N100"))[0])

    def test_invalid_rules(self):
        for changes in (
            {"min_price": -1},
            {"min_price": "nan"},
            {"max_price": "inf"},
            {"required_mode": "none"},
            {"enabled": "false"},
            {"interval_seconds": 10},
            {"search_url": "https://www.goofish.com.example.org/search?q=test"},
            {"search_url": "http://localhost/search"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                app.normalize_rule(changes, app.find_rule(RULE))

    def test_price_drop_and_restart(self):
        self.assertEqual(len(self.check_price(500)), 1)
        self.assertEqual(self.check_price(460), [])
        app.STORE["settings"]["price_drop_enabled"] = True
        self.assertEqual(self.check_price(465), [])
        self.assertEqual(self.check_price(299), [])
        (hit,) = self.check_price(400)
        self.assertEqual((hit["previous_price"], hit["match_reason"]), (460, "降价"))
        app.STORE = app.load_store()
        self.assertEqual(self.check_price(400), [])
        self.assertEqual(self.check_price(420), [])
        self.assertEqual(len(app.STORE["records"]), 2)

    def test_legacy_data(self):
        old = app.default_store()
        old.pop("lowest_prices")
        old["rules"][0]["required_mode"] = ""
        old["rules"][0].pop("published_days")
        old["settings"].pop("price_drop_enabled")
        old["settings"]["smtp_port"] = "465"
        old["records"] = [ITEM]
        old["seen_ids"] = [ITEM["id"]]
        app.save_store(old)
        app.STORE = app.load_store()
        self.assertEqual(app.STORE["rules"][0]["required_mode"], "all")
        self.assertEqual(app.STORE["rules"][0]["published_days"], 0)
        self.assertEqual(app.STORE["records"][0]["source_mode"], "xianyu")
        self.assertEqual(app.STORE["settings"]["smtp_port"], 465)
        self.assertFalse(app.STORE["settings"]["price_drop_enabled"])
        app.STORE["settings"]["price_drop_enabled"] = True
        self.assertEqual(self.check_price(350)[0]["previous_price"], 499)

    def test_corrupt_data_preserved(self):
        app.STORE_PATH.write_text("{", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            app.load_store()
        self.assertEqual(app.STORE_PATH.read_text(), "{")

    def test_failed_write_keeps_state(self):
        with patch.object(app, "save_store", side_effect=OSError), self.assertRaises(OSError):
            self.check_price(420)
        self.assertEqual(app.STORE["records"], [])
        self.assertFalse(app.RUNNING)
        self.assertEqual(len(self.check_price(420)), 1)

    def test_collection_does_not_block_edits(self):
        started, finish = threading.Event(), threading.Event()

        def collect(rule):
            started.set()
            finish.wait(3)
            return [ITEM]

        with patch.object(app.DemoCollector, "collect", side_effect=collect):
            task = threading.Thread(target=app.run_rule, args=(RULE,))
            task.start()
            try:
                self.assertTrue(started.wait(2))
                self.assertFalse(app.LOCK.locked())
                with self.assertRaises(app.BusyError):
                    app.run_rule(RULE)
                with app.LOCK:
                    app.replace_rule(dict(app.find_rule(RULE), enabled=False))
            finally:
                finish.set()
                task.join(3)
        self.assertIsNone(app.run_rule(RULE, scheduled=True))
        self.assertFalse(app.RUNNING)
        self.assertEqual(app.STORE["records"], [])

    def test_smtp_success_after_persisting(self):
        app.STORE["settings"].update(
            email_enabled=True,
            smtp_host="smtp.invalid",
            smtp_user="a@example.org",
            smtp_password="fake",
            email_to="b@example.org",
        )

        def sent(message):
            self.assertFalse(app.LOCK.locked())
            self.assertEqual(app.load_store()["records"][0]["id"], ITEM["id"])
            self.assertIn(ITEM["url"], message.get_content())
            self.assertEqual(message["To"], "b@example.org")

        with patch("smtplib.SMTP_SSL") as client:
            smtp = client.return_value.__enter__.return_value
            smtp.send_message.side_effect = sent
            self.check_price(500)
            self.check_price(500)
            smtp.login.assert_called_once_with("a@example.org", "fake")
            smtp.send_message.assert_called_once()

    def test_one_email_per_check_with_all_matches(self):
        app.STORE["settings"].update(
            email_enabled=True,
            smtp_host="smtp.invalid",
            smtp_user="a@example.org",
            smtp_password="fake",
            email_to="b@example.org",
        )
        second = dict(ITEM, id="xianyu-43", url="https://www.goofish.com/item?id=43", price=350)
        with (
            patch.object(app.DemoCollector, "collect", return_value=[ITEM, second]),
            patch("smtplib.SMTP_SSL") as client,
        ):
            self.assertEqual(len(app.run_rule(RULE)["hits"]), 2)
            self.assertEqual(app.run_rule(RULE)["hits"], [])
            send = client.return_value.__enter__.return_value.send_message
            send.assert_called_once()
            message = send.call_args.args[0]
            self.assertIn("2 件商品", message["Subject"])
            body = message.get_content()
            self.assertLess(body.index(second["url"]), body.index(ITEM["url"]))

    def test_smtp_failure_preserves_hits_and_recovers(self):
        app.STORE["settings"].update(
            email_enabled=True,
            smtp_host="smtp.invalid",
            smtp_user="a@example.org",
            smtp_password="fake",
            email_to="b@example.org",
        )
        with patch("smtplib.SMTP_SSL", side_effect=OSError("fake")) as client:
            self.assertEqual(len(self.check_price(499)), 1)
            client.assert_called_once()
        self.assertIn("邮件发送失败", app.find_rule(RULE)["last_status"])
        self.assertIn("邮件发送失败", app.load_store()["rules"][0]["checks"][0]["email_error"])
        self.assertNotIn("fake", app.find_rule(RULE)["last_status"])
        self.assertEqual(self.check_price(499), [])
        self.assertNotIn("失败", app.find_rule(RULE)["last_status"])

    def test_collection_error_releases_rule(self):
        with (
            patch.object(app.DemoCollector, "collect", side_effect=RuntimeError("请先登录")),
            self.assertRaises(RuntimeError),
        ):
            app.run_rule(RULE)
        self.assertIn("请先登录", app.find_rule(RULE)["last_status"])
        self.assertFalse(app.RUNNING)
        self.assertIsNone(app.run_rule(RULE, scheduled=True))
        self.assertEqual(len(self.check_price(499)), 1)

    def test_http_settings_and_history(self):
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.AppHandler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        def request(body=None, status=200, headers=None):
            conn = HTTPConnection(*server.server_address, timeout=3)
            try:
                if body is None:
                    conn.request("GET", "/api/bootstrap")
                else:
                    conn.request(
                        "POST",
                        "/api/settings",
                        json.dumps(body),
                        {"Content-Type": "application/json", **(headers or {})},
                    )
                response = conn.getresponse()
                data = json.load(response)
                self.assertEqual(response.status, status, data)
                self.assertNotIn("SENSITIVE", str(data))
                return data
            finally:
                conn.close()

        app.STORE["records"] = [ITEM] * 124
        with patch.object(app, "browser_status", return_value={}):
            self.check_price(430)
            self.assertFalse(app.is_due(app.find_rule(RULE)))
            request({"source_mode": "xianyu"})
            self.assertTrue(app.is_due(app.find_rule(RULE)))
            self.assertEqual(request()["records"][0]["source_mode"], "demo")
            self.assertEqual(app.find_rule(RULE)["checks"][0]["source_mode"], "demo")
            request({"source_mode": "demo"})
            request({}, 403, {"Origin": "https://example.org"})
            request([], 400)
            request({"source_mode": "bad"}, 400)
            self.assertEqual(app.STORE["settings"]["source_mode"], "demo")
            result = request({"smtp_password": "SENSITIVE", "smtp_host": "smtp.invalid"})
            self.assertTrue(result["has_smtp_password"])
            request({"smtp_password": ""})
            self.assertNotIn("smtp_password", request()["settings"])
            self.assertEqual(len(request()["records"]), 125)
            self.assertEqual(app.load_store()["settings"]["smtp_password"], "SENSITIVE")
            request({"smtp_host": "another.invalid"}, 400)
            request({"smtp_password": "", "smtp_user": "a@example.org"}, 400)
            self.assertFalse(request({"clear_smtp_password": True})["has_smtp_password"])

    def test_collector_parsing(self):
        raw = {"href": ITEM["url"], "cardText": "主机\n￥ 1,234.50", "alt": "主机"}
        items = collectors.XianyuCdpCollector._parse_items(
            [
                raw,
                dict(raw, href=ITEM["url"] + "&from=share"),
                dict(raw, href="https://example.org/item?id=9"),
                dict(raw, href="https://www.goofish.com/user?id=7"),
                dict(raw, href="https://www.goofish.com/item?id=4", cardText="¥1.2万"),
            ]
        )
        self.assertEqual([(i["id"], i["price"]) for i in items], [(ITEM["id"], 1234.50)])


if __name__ == "__main__":
    unittest.main()
