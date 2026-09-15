"""闲鱼蹲货助手的本地服务。运行：python app.py"""

from __future__ import annotations

import json
import os
import re
import smtplib
import threading
import uuid
from datetime import datetime, timezone
from email.message import EmailMessage
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from collectors import DemoCollector, XianyuCdpCollector, browser_status, open_xianyu_browser

ROOT = Path(__file__).parent.resolve()
DATA_DIR = ROOT / "data"
STORE_PATH = DATA_DIR / "store.json"
LOCK = threading.Lock()


def now() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def split_terms(value: str | list[str] | None) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip().lower() for item in value if str(item).strip()]
    return [term.strip().lower() for term in re.split(r"[,，\n]", value or "") if term.strip()]


def default_store() -> dict[str, Any]:
    return {
        "rules": [
            {
                "id": "rule-example",
                "name": "N100 小主机",
                "keyword": "N100 小主机",
                "search_url": "",
                "min_price": 300,
                "max_price": 800,
                "required_terms": "N100",
                "required_mode": "all",
                "excluded_terms": "求购,维修,配件,空壳",
                "interval_seconds": 300,
                "enabled": True,
                "last_run_at": "",
                "last_status": "等待首次检查",
            }
        ],
        "records": [],
        "seen_ids": [],
        "settings": {
            "source_mode": "demo",
            "page_wait_seconds": 60,
            "email_enabled": False,
            "smtp_host": "",
            "smtp_port": 465,
            "smtp_user": "",
            "smtp_password": "",
            "email_to": "",
        },
    }


def load_store() -> dict[str, Any]:
    DATA_DIR.mkdir(exist_ok=True)
    if not STORE_PATH.exists():
        store = default_store()
        STORE_PATH.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
        return store
    try:
        defaults = default_store()
        stored = json.loads(STORE_PATH.read_text(encoding="utf-8"))
        stored["settings"] = {**defaults["settings"], **stored.get("settings", {})}
        return {**defaults, **stored}
    except (OSError, json.JSONDecodeError):
        return default_store()


STORE = load_store()


def save_store(store: dict[str, Any] | None = None) -> None:
    target = store if store is not None else STORE
    DATA_DIR.mkdir(exist_ok=True)
    temporary = STORE_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(target, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(STORE_PATH)


def public_rule(rule: dict[str, Any]) -> dict[str, Any]:
    return dict(rule)


def match(rule: dict[str, Any], item: dict[str, Any]) -> tuple[bool, str]:
    title = (item.get("title") or "").lower()
    price = item.get("price")
    if not isinstance(price, (int, float)):
        return False, "未识别到价格"
    minimum, maximum = rule.get("min_price"), rule.get("max_price")
    if minimum is not None and minimum != "" and price < float(minimum):
        return False, "低于最低价格"
    if maximum is not None and maximum != "" and price > float(maximum):
        return False, "高于最高价格"
    excluded = split_terms(rule.get("excluded_terms"))
    if any(term in title for term in excluded):
        return False, "包含排除词"
    required = split_terms(rule.get("required_terms"))
    if required:
        required_all = rule.get("required_mode", "all") == "all"
        valid = all(term in title for term in required) if required_all else any(term in title for term in required)
        if not valid:
            return False, "未满足必须词"
    return True, "命中"


def send_email(record: dict[str, Any]) -> str | None:
    settings = STORE["settings"]
    if not settings.get("email_enabled"):
        return None
    required = ("smtp_host", "smtp_user", "smtp_password", "email_to")
    if not all(settings.get(key) for key in required):
        return "邮件未发送：请补全 SMTP 设置"
    message = EmailMessage()
    message["Subject"] = f"[蹲货命中] {record['title']} ¥{record['price']}"
    message["From"] = settings["smtp_user"]
    message["To"] = settings["email_to"]
    message.set_content(f"规则：{record['rule_name']}\n价格：¥{record['price']}\n链接：{record['url']}")
    try:
        with smtplib.SMTP_SSL(settings["smtp_host"], int(settings.get("smtp_port") or 465), timeout=12) as smtp:
            smtp.login(settings["smtp_user"], settings["smtp_password"])
            smtp.send_message(message)
        return None
    except Exception as error:  # 运行状态中呈现，但不中断发现流程
        return f"邮件发送失败：{str(error)[:120]}"


def run_rule(rule_id: str, candidates: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    with LOCK:
        rule = next((r for r in STORE["rules"] if r["id"] == rule_id), None)
        if not rule:
            raise KeyError("规则不存在")
        if candidates is None:
            collector = XianyuCdpCollector(STORE["settings"].get("page_wait_seconds", 60)) if STORE["settings"].get("source_mode") == "xianyu" else DemoCollector()
            candidates = collector.collect(rule)
        hits: list[dict[str, Any]] = []
        for item in candidates:
            passed, reason = match(rule, item)
            if not passed or item["id"] in STORE["seen_ids"]:
                continue
            record = {
                **item,
                "record_id": str(uuid.uuid4()),
                "rule_id": rule["id"],
                "rule_name": rule["name"],
                "found_at": now(),
                "match_reason": reason,
            }
            STORE["seen_ids"].append(item["id"])
            STORE["records"].insert(0, record)
            hits.append(record)
            email_error = send_email(record)
            if email_error:
                rule["last_status"] = email_error
        STORE["seen_ids"] = STORE["seen_ids"][-5000:]
        STORE["records"] = STORE["records"][:1000]
        rule["last_run_at"] = now()
        if not rule["last_status"].startswith("邮件发送失败"):
            rule["last_status"] = f"检查完成，发现 {len(candidates)} 个，命中 {len(hits)} 个"
        save_store()
        return {"hits": hits, "checked": len(candidates), "status": rule["last_status"]}


def is_due(rule: dict[str, Any]) -> bool:
    """根据上次检查时间决定规则是否需要再次运行。"""
    if not rule.get("enabled"):
        return False
    last_run = rule.get("last_run_at")
    if not last_run:
        return True
    try:
        elapsed = (datetime.now() - datetime.strptime(last_run, "%Y-%m-%d %H:%M:%S")).total_seconds()
        return elapsed >= int(rule.get("interval_seconds") or 300)
    except ValueError:
        return True


def scheduler() -> None:
    """轻量后台调度器；各规则独立按自己的间隔执行。"""
    while True:
        with LOCK:
            rule_ids = [rule["id"] for rule in STORE["rules"] if is_due(rule)]
        for rule_id in rule_ids:
            try:
                run_rule(rule_id)
            except Exception as error:
                with LOCK:
                    rule = next((item for item in STORE["rules"] if item["id"] == rule_id), None)
                    if rule:
                        rule["last_run_at"] = now()
                        rule["last_status"] = f"检查失败：{str(error)[:120]}"
                        save_store()
        threading.Event().wait(5)


def normalize_rule(payload: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    source = existing or {}
    name = str(payload.get("name", source.get("name", ""))).strip()
    keyword = str(payload.get("keyword", source.get("keyword", ""))).strip()
    search_url = str(payload.get("search_url", source.get("search_url", ""))).strip()
    if not name or (not keyword and not search_url):
        raise ValueError("请填写规则名称，以及关键词或搜索链接")
    if search_url and urlparse(search_url).scheme not in ("http", "https"):
        raise ValueError("搜索链接必须以 http:// 或 https:// 开头")
    def number(key: str) -> float | None:
        value = payload.get(key, source.get(key))
        return None if value in (None, "") else float(value)
    minimum, maximum = number("min_price"), number("max_price")
    if minimum is not None and maximum is not None and minimum > maximum:
        raise ValueError("最低价格不能大于最高价格")
    return {
        "id": source.get("id", str(uuid.uuid4())),
        "name": name,
        "keyword": keyword,
        "search_url": search_url,
        "min_price": minimum,
        "max_price": maximum,
        "required_terms": str(payload.get("required_terms", source.get("required_terms", ""))).strip(),
        "required_mode": payload.get("required_mode", source.get("required_mode", "all")),
        "excluded_terms": str(payload.get("excluded_terms", source.get("excluded_terms", ""))).strip(),
        "interval_seconds": max(30, int(payload.get("interval_seconds", source.get("interval_seconds", 300)))),
        "enabled": bool(payload.get("enabled", source.get("enabled", True))),
        "last_run_at": source.get("last_run_at", ""),
        "last_status": source.get("last_status", "等待首次检查"),
    }


class AppHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, directory=str(ROOT / "web"), **kwargs)

    def log_message(self, format: str, *args: Any) -> None:
        return

    def read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(length) or b"{}")

    def send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, message: str, status: int = HTTPStatus.BAD_REQUEST) -> None:
        self.send_json({"error": message}, status)

    def do_GET(self) -> None:
        if self.path == "/api/bootstrap":
            with LOCK:
                self.send_json({"rules": [public_rule(r) for r in STORE["rules"]], "records": STORE["records"][:100], "settings": STORE["settings"], "browser": browser_status()})
            return
        if self.path == "/api/health":
            self.send_json({"ok": True})
            return
        super().do_GET()

    def do_POST(self) -> None:
        try:
            payload = self.read_json()
            if self.path == "/api/rules":
                with LOCK:
                    rule = normalize_rule(payload)
                    STORE["rules"].append(rule)
                    save_store()
                self.send_json(rule, HTTPStatus.CREATED)
                return
            if self.path.startswith("/api/rules/") and self.path.endswith("/run"):
                rule_id = self.path.split("/")[3]
                candidates = payload.get("candidates")
                self.send_json(run_rule(rule_id, candidates))
                return
            if self.path == "/api/settings":
                allowed = {"source_mode", "page_wait_seconds", "email_enabled", "smtp_host", "smtp_port", "smtp_user", "smtp_password", "email_to"}
                with LOCK:
                    STORE["settings"].update({key: payload[key] for key in allowed if key in payload})
                    if STORE["settings"].get("source_mode") not in ("demo", "xianyu"):
                        raise ValueError("未知的采集模式")
                    STORE["settings"]["page_wait_seconds"] = max(15, min(int(STORE["settings"].get("page_wait_seconds", 60)), 180))
                    save_store()
                self.send_json(STORE["settings"])
                return
            if self.path == "/api/browser/open-login":
                self.send_json(open_xianyu_browser())
                return
            self.send_error_json("接口不存在", HTTPStatus.NOT_FOUND)
        except (ValueError, json.JSONDecodeError) as error:
            self.send_error_json(str(error))
        except KeyError as error:
            self.send_error_json(str(error), HTTPStatus.NOT_FOUND)
        except Exception as error:
            self.send_error_json(f"服务错误：{error}", HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_PUT(self) -> None:
        if not self.path.startswith("/api/rules/"):
            self.send_error_json("接口不存在", HTTPStatus.NOT_FOUND)
            return
        try:
            rule_id = self.path.rsplit("/", 1)[-1]
            payload = self.read_json()
            with LOCK:
                index = next((i for i, r in enumerate(STORE["rules"]) if r["id"] == rule_id), None)
                if index is None:
                    raise KeyError("规则不存在")
                STORE["rules"][index] = normalize_rule(payload, STORE["rules"][index])
                save_store()
                self.send_json(STORE["rules"][index])
        except (ValueError, json.JSONDecodeError) as error:
            self.send_error_json(str(error))
        except KeyError as error:
            self.send_error_json(str(error), HTTPStatus.NOT_FOUND)

    def do_DELETE(self) -> None:
        if not self.path.startswith("/api/rules/"):
            self.send_error_json("接口不存在", HTTPStatus.NOT_FOUND)
            return
        rule_id = self.path.rsplit("/", 1)[-1]
        with LOCK:
            before = len(STORE["rules"])
            STORE["rules"] = [rule for rule in STORE["rules"] if rule["id"] != rule_id]
            if len(STORE["rules"]) == before:
                self.send_error_json("规则不存在", HTTPStatus.NOT_FOUND)
                return
            save_store()
        self.send_json({"ok": True})


if __name__ == "__main__":
    port = int(os.environ.get("DUNHUO_PORT", "3001"))
    server = ThreadingHTTPServer(("127.0.0.1", port), AppHandler)
    threading.Thread(target=scheduler, name="rule-scheduler", daemon=True).start()
    print(f"闲鱼蹲货助手已启动：http://127.0.0.1:{port}")
    print("按 Ctrl+C 停止服务")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()
