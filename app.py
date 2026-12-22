"""闲鱼蹲货助手的本地服务。运行：python app.py"""

from __future__ import annotations

import json
import math
import os
import re
import smtplib
import ssl
import threading
import uuid
from datetime import datetime
from email.message import EmailMessage
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from collectors import (
    PUBLISH_WINDOWS,
    DemoCollector,
    XianyuCdpCollector,
    browser_status,
    goofish_url,
    open_xianyu_browser,
)

ROOT = Path(__file__).parent.resolve()
DATA_DIR = ROOT / "data"
STORE_PATH = DATA_DIR / "store.json"
LOCK = threading.Lock()
RUNNING: set[str] = set()
STORE: dict[str, Any] = {}


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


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
                "published_days": 0,
                "enabled": True,
                "last_run_at": "",
                "last_status": "等待首次检查",
            }
        ],
        "records": [],
        "seen_ids": [],
        "lowest_prices": {},
        "settings": {
            "source_mode": "demo",
            "page_wait_seconds": 60,
            "price_drop_enabled": False,
            "email_enabled": False,
            "smtp_host": "",
            "smtp_port": 465,
            "smtp_user": "",
            "smtp_password": "",
            "email_to": "",
        },
    }


def load_store() -> dict[str, Any]:
    store = default_store()
    if not STORE_PATH.exists():
        save_store(store)
        return store
    try:
        stored = json.loads(STORE_PATH.read_text(encoding="utf-8"))
        for key in ("rules", "records", "seen_ids"):
            if not isinstance(stored[key], list):
                raise TypeError(key)
        stored["settings"] = {**store["settings"], **stored.get("settings", {})}
        for record in stored["records"]:
            record.setdefault("source_mode", "demo" if str(record["id"]).startswith("demo-") else "xianyu")
        for rule in stored["rules"]:
            rule.setdefault("published_days", 0)
            if not rule.get("required_mode"):
                rule["required_mode"] = "all"
        if not stored["settings"]["smtp_port"]:
            stored["settings"]["smtp_port"] = 465
        stored["settings"]["smtp_port"] = int(stored["settings"]["smtp_port"])
        # 旧版本只有去重列表，尽量从历史记录恢复价格。
        if "lowest_prices" not in stored:
            for record in stored["records"]:
                prices = store["lowest_prices"]
                key, price = record["id"], record["price"]
                prices[key] = min(prices.get(key, price), price)
        return {**store, **stored}
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise RuntimeError(f"无法解析 {STORE_PATH}，请修复或恢复备份后重启。原文件已保留。") from error


def save_store(store: dict[str, Any]) -> None:
    STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = STORE_PATH.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as file:
        temporary.chmod(0o600)
        json.dump(store, file, ensure_ascii=False, indent=2, allow_nan=False)
    temporary.replace(STORE_PATH)


def commit(**changes: Any) -> None:
    """持锁调用。磁盘写入成功后才替换内存中的数据。"""
    save_store({**STORE, **changes})
    STORE.update(changes)


def public_settings(settings: dict[str, Any]) -> dict[str, Any]:
    result = settings.copy()
    result["has_smtp_password"] = bool(result.pop("smtp_password", ""))
    return result


def integer(value: Any, minimum: int, maximum: int, name: str) -> int:
    if not re.fullmatch(r"[0-9]{1,10}", str(value)) or not minimum <= int(value) <= maximum:
        raise ValueError(f"{name}必须为 {minimum} 到 {maximum} 之间的整数")
    return int(value)


def normalize_settings(payload: dict[str, Any], old: dict[str, Any]) -> dict[str, Any]:
    settings = old.copy()
    for key in default_store()["settings"]:
        if key in payload:
            settings[key] = payload[key]
    if settings["source_mode"] not in ("demo", "xianyu"):
        raise ValueError("未知的采集模式")
    for key in ("email_enabled", "price_drop_enabled"):
        if not isinstance(settings[key], bool):
            raise TypeError("开关设置无效")
    settings["page_wait_seconds"] = integer(settings["page_wait_seconds"], 15, 180, "等待时间")
    settings["smtp_port"] = integer(settings["smtp_port"], 1, 65535, "SMTP 端口")
    for key in ("smtp_host", "smtp_user", "email_to", "smtp_password"):
        value = settings[key]
        if not isinstance(value, str) or "\r" in value or "\n" in value:
            raise ValueError("邮件设置格式错误")
    if payload.get("clear_smtp_password") is True:
        settings["smtp_password"] = ""
    elif not payload.get("smtp_password") and old["smtp_password"]:
        if any(settings[key] != old[key] for key in ("smtp_host", "smtp_port", "smtp_user")):
            raise ValueError("更换服务器或发件人时请重新填写授权码，或清除旧授权码")
        settings["smtp_password"] = old["smtp_password"]
    if settings["email_enabled"]:
        if not settings["smtp_host"].strip() or not settings["smtp_password"]:
            raise ValueError("请填写 SMTP 服务器和授权码")
        for key in ("smtp_user", "email_to"):
            if not re.fullmatch(r"[^@,;<>\s]+@[^@,;<>\s]+", settings[key]):
                raise ValueError("请填写有效的发件邮箱和收件邮箱")
    return settings


def match(rule: dict[str, Any], item: dict[str, Any]) -> tuple[bool, str]:
    title = (item.get("title") or "").lower()
    price = item.get("price")
    if type(price) not in (int, float) or not math.isfinite(price) or price < 0:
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
        valid = (
            all(term in title for term in required)
            if required_all
            else any(term in title for term in required)
        )
        if not valid:
            return False, "未满足必须词"
    return True, "命中"


def send_email(records: list[dict[str, Any]], settings: dict[str, Any]) -> str | None:
    try:
        message = EmailMessage()
        first = records[0]
        if len(records) == 1:
            subject = f"[蹲货{first['match_reason']}] {first['title']} ¥{first['price']}"
        else:
            subject = f"[蹲货助手] {first['rule_name']} 命中 {len(records)} 件商品"
        message["Subject"] = " ".join(subject.splitlines())
        message["From"] = settings["smtp_user"]
        message["To"] = settings["email_to"]
        lines = [f"规则：{first['rule_name']}"]
        for record in sorted(records, key=lambda item: item["price"]):
            lines.extend(
                ["", f"{record['match_reason']} · ¥{record['price']} · {record['title']}", record["url"]]
            )
        message.set_content("\n".join(lines))
        with smtplib.SMTP_SSL(
            settings["smtp_host"],
            int(settings["smtp_port"]),
            timeout=12,
            context=ssl.create_default_context(),
        ) as smtp:
            smtp.login(settings["smtp_user"], settings["smtp_password"])
            smtp.send_message(message)
    except (OSError, ValueError, smtplib.SMTPException) as error:
        return f"邮件发送失败（{type(error).__name__}），请检查 SMTP 设置"
    return None


def find_rule(rule_id: str) -> dict[str, Any]:
    for rule in STORE["rules"]:
        if rule["id"] == rule_id:
            return rule
    raise KeyError("规则不存在")


def replace_rule(rule: dict[str, Any], **changes: Any) -> None:
    commit(rules=[rule if r["id"] == rule["id"] else r for r in STORE["rules"]], **changes)


def log_check(rule: dict[str, Any], scheduled: bool, status: str, **details: Any) -> None:
    rule["last_run_at"] = now()
    rule["last_status"] = status
    entry = {
        "at": rule["last_run_at"],
        "status": status,
        "source_mode": STORE["settings"]["source_mode"],
        "scheduled": scheduled,
        "published_days": rule.get("published_days", 0)
        if STORE["settings"]["source_mode"] == "xianyu"
        else 0,
        **details,
    }
    rule["checks"] = [entry, *rule.get("checks", [])[:9]]


def record_hits(
    rule: dict[str, Any], candidates: list[dict[str, Any]], scheduled: bool = False
) -> list[dict[str, Any]]:
    """在锁内完成全局去重、降价判断和落盘。"""
    hits = []
    matched = 0
    excluded: dict[str, int] = {}
    seen = dict.fromkeys(STORE["seen_ids"])
    prices = STORE["lowest_prices"].copy()
    for item in candidates:
        passed, reason = match(rule, item)
        if not passed:
            excluded[reason] = excluded.get(reason, 0) + 1
            continue
        matched += 1
        key, price = item["id"], item["price"]
        previous = prices.get(key)
        if key in seen:
            if previous is None:
                prices[key] = price
                continue
            if price >= previous:
                continue
            prices[key] = price
            if not STORE["settings"]["price_drop_enabled"]:
                continue
            reason = "降价"
            del seen[key]
        seen[key] = None
        prices[key] = price
        hits.append(
            {
                **item,
                "record_id": str(uuid.uuid4()),
                "rule_id": rule["id"],
                "rule_name": rule["name"],
                "source_mode": STORE["settings"]["source_mode"],
                "found_at": now(),
                "match_reason": reason,
                "previous_price": previous,
            }
        )
    ids = list(seen)[-5000:]
    repeated = matched - len(hits)
    status = f"发现 {len(candidates)} 件，符合 {matched} 件，新增记录 {len(hits)} 件"
    if repeated:
        status += f"（去重 {repeated} 件）"
    if not candidates:
        status = "检查完成，未找到相关商品"
    log_check(
        rule,
        scheduled,
        status,
        checked=len(candidates),
        matched=matched,
        excluded=excluded,
        repeated=repeated,
        hits=len(hits),
        drops=sum(r["match_reason"] == "降价" for r in hits),
    )
    replace_rule(
        rule,
        seen_ids=ids,
        lowest_prices={k: prices[k] for k in ids if k in prices},
        records=(hits + STORE["records"])[:1000],
    )
    return hits


class BusyError(RuntimeError):
    pass


def run_rule(rule_id: str, *, scheduled: bool = False, preview: bool = False) -> dict[str, Any] | None:
    with LOCK:
        rule = find_rule(rule_id)
        if scheduled and (not is_due(rule) or rule_id in RUNNING):
            return None
        if rule_id in RUNNING:
            raise BusyError("该规则正在检查中")
        settings = STORE["settings"]
        RUNNING.add(rule_id)
    try:
        # 采集可能耗时数分钟。期间允许查询、编辑、暂停和删除规则。
        try:
            if preview or settings["source_mode"] == "xianyu":
                collector = XianyuCdpCollector(settings["page_wait_seconds"], keep_failed=not scheduled)
            else:
                collector = DemoCollector()
            candidates = collector.collect(rule)
        except Exception as error:
            message = (
                str(error)[:160]
                if isinstance(error, (RuntimeError, ValueError))
                else "请检查浏览器或网络连接"
            )
            with LOCK:
                if not preview and any(r is rule for r in STORE["rules"]) and settings is STORE["settings"]:
                    failed = rule.copy()
                    log_check(failed, scheduled, f"检查失败：{message}", failed=True)
                    replace_rule(failed)
            raise RuntimeError(message) from error

        with LOCK:
            if not any(r is rule for r in STORE["rules"]) or settings is not STORE["settings"]:
                return {"hits": [], "checked": 0, "status": "规则或设置已变更，已忽略本次结果"}
            if preview:
                rows = []
                for item in candidates:
                    passed, reason = match(rule, item)
                    rows.append(
                        {
                            "title": item["title"],
                            "url": item["url"],
                            "price": item["price"],
                            "passed": passed,
                            "reason": reason,
                        }
                    )
                count = sum(row["passed"] for row in rows)
                summary = f"搜索到 {len(rows)} 件商品，{count} 件符合规则" if rows else "闲鱼未找到相关商品"
                return {"rows": rows, "status": summary}
            updated = rule.copy()
            hits = record_hits(updated, candidates, scheduled)
            status = updated["last_status"]
        if hits and settings["email_enabled"]:
            with LOCK:
                current = settings is STORE["settings"] and any(r is updated for r in STORE["rules"])
            email_error = send_email(hits, settings) if current else None
            if email_error:
                status += " · " + email_error
                with LOCK:
                    if any(r is updated for r in STORE["rules"]):
                        last, *older = updated["checks"]
                        checks = [{**last, "status": status, "email_error": email_error}, *older]
                        replace_rule({**updated, "last_status": status, "checks": checks})
        return {"hits": hits, "checked": len(candidates), "status": status}
    finally:
        with LOCK:
            RUNNING.discard(rule_id)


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
    from concurrent.futures import ThreadPoolExecutor

    pending = {}
    with ThreadPoolExecutor(max_workers=3) as workers:
        while True:
            for key, task in list(pending.items()):
                if task.done():
                    del pending[key]
                    error = task.exception()
                    if error and not isinstance(error, (RuntimeError, KeyError)):
                        print(f"检查异常：{error}", flush=True)
            with LOCK:
                due = [r["id"] for r in STORE["rules"] if is_due(r) and r["id"] not in RUNNING]
            for key in due:
                if key not in pending:
                    pending[key] = workers.submit(run_rule, key, scheduled=True)
            threading.Event().wait(5)


def normalize_rule(payload: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    source = existing or {}
    values = {**source, **payload}

    def field(key: str) -> str:
        value = values.get(key, "")
        if not isinstance(value, str):
            raise TypeError("规则文本格式错误")
        return value.strip()

    def number(key: str) -> float | None:
        value = values.get(key)
        if value in (None, ""):
            return None
        if type(value) not in (str, int, float):
            raise ValueError("价格格式错误")
        price = float(value)
        if not math.isfinite(price) or price < 0:
            raise ValueError("价格必须为非负数")
        return price

    name, keyword, search_url = field("name"), field("keyword"), field("search_url")
    if not name or (not keyword and not search_url):
        raise ValueError("请填写规则名称，以及关键词或搜索链接")
    if search_url and not goofish_url(search_url, search=True):
        raise ValueError("请使用 https://www.goofish.com/search 开头的闲鱼搜索链接")
    minimum, maximum = number("min_price"), number("max_price")
    if minimum is not None and maximum is not None and minimum > maximum:
        raise ValueError("最低价格不能大于最高价格")
    days = integer(values.get("published_days", 0), 0, 14, "发布时间")
    if days not in PUBLISH_WINDOWS:
        raise ValueError("请选择不限、3 天内、7 天内或 14 天内发布")
    mode = values.get("required_mode") or "all"
    if mode not in ("all", "any") or not isinstance(values.get("enabled", True), bool):
        raise ValueError("规则选项无效")
    return {
        "id": source.get("id", str(uuid.uuid4())),
        "name": name,
        "keyword": keyword,
        "search_url": search_url,
        "min_price": minimum,
        "max_price": maximum,
        "required_terms": field("required_terms"),
        "required_mode": mode,
        "excluded_terms": field("excluded_terms"),
        "published_days": days,
        "interval_seconds": integer(values.get("interval_seconds", 300), 30, 2147483647, "检查间隔"),
        "enabled": values.get("enabled", True),
        "last_run_at": source.get("last_run_at", ""),
        "last_status": source.get("last_status", "等待首次检查"),
        "checks": source.get("checks", []),
    }


class AppHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, directory=str(ROOT / "web"), **kwargs)

    def log_message(self, format: str, *args: Any) -> None:
        return

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        )
        super().end_headers()

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        port = self.server.server_port
        host = self.headers.get("Host")
        origin = self.headers.get("Origin")
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}") or (origin and origin != f"http://{host}"):
            self.send_error_json("仅允许本机同源请求", HTTPStatus.FORBIDDEN)
            return False
        return True

    def read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 <= length <= 65536 or self.headers.get_content_type() != "application/json":
            raise ValueError("请提交不超过 64 KB 的 JSON 数据")
        payload = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(payload, dict):
            raise TypeError("请提交 JSON 对象")
        return payload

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
                data = {
                    "rules": [{**r, "running": r["id"] in RUNNING} for r in STORE["rules"]],
                    "records": STORE["records"],
                    "settings": public_settings(STORE["settings"]),
                }
            self.send_json({**data, "browser": browser_status()})
        elif self.path == "/api/health":
            self.send_json({"ok": True})
        else:
            super().do_GET()

    def mutate(self) -> None:
        try:
            method = self.command
            payload = {} if method == "DELETE" else self.read_json()
            status = HTTPStatus.OK
            if method == "POST" and self.path == "/api/rules":
                result = normalize_rule(payload)
                with LOCK:
                    commit(rules=STORE["rules"] + [result])
                status = HTTPStatus.CREATED
            elif method == "POST" and re.fullmatch(r"/api/rules/[^/]+/(run|preview)", self.path):
                if payload:
                    raise ValueError("请直接运行规则，不接受外部商品数据")
                result = run_rule(self.path.split("/")[3], preview=self.path.endswith("/preview"))
            elif method in ("PUT", "DELETE") and re.fullmatch(r"/api/rules/[^/]+", self.path):
                with LOCK:
                    rule = find_rule(self.path.split("/")[-1])
                    if method == "PUT":
                        result = normalize_rule(payload, rule)
                        replace_rule(result)
                    else:
                        commit(rules=[r for r in STORE["rules"] if r is not rule])
                        result = {"ok": True}
            elif method == "POST" and self.path == "/api/settings":
                with LOCK:
                    settings = normalize_settings(payload, STORE["settings"])
                    if settings["source_mode"] != STORE["settings"]["source_mode"]:
                        # 上一个模式的时间戳不应推迟新采集源的第一次检查。
                        rules = [
                            {**r, "last_run_at": "", "last_status": "已切换采集源，等待检查"}
                            for r in STORE["rules"]
                        ]
                        commit(settings=settings, rules=rules)
                    else:
                        commit(settings=settings)
                    result = public_settings(settings)
            elif method == "POST" and self.path == "/api/browser/open-login":
                result = open_xianyu_browser()
            else:
                self.send_error_json("接口不存在", HTTPStatus.NOT_FOUND)
                return
        except (TypeError, ValueError, OverflowError) as error:
            self.send_error_json(str(error))
        except KeyError as error:
            self.send_error_json(str(error), HTTPStatus.NOT_FOUND)
        except BusyError as error:
            self.send_error_json(str(error), HTTPStatus.CONFLICT)
        except RuntimeError as error:
            self.send_error_json(str(error), HTTPStatus.BAD_GATEWAY)
        except OSError:
            self.send_error_json("本地操作失败，请检查文件权限和磁盘空间", HTTPStatus.INTERNAL_SERVER_ERROR)
        else:
            self.send_json(result, status)

    do_POST = do_PUT = do_DELETE = mutate


if __name__ == "__main__":
    STORE = load_store()
    port = int(os.environ.get("DUNHUO_PORT", "3001"))
    server = ThreadingHTTPServer(("127.0.0.1", port), AppHandler)
    threading.Thread(target=scheduler, name="rule-scheduler", daemon=True).start()
    print(f"闲鱼蹲货助手已启动：http://127.0.0.1:{port}")
    print("按 Ctrl+C 停止服务")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()
