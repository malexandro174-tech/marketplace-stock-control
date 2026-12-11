#!/usr/bin/env python3
"""Локальная панель и ежедневный пакетный запуск."""

import argparse
import json
import sys
from datetime import date
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from engine import InputError, SCHEMAS, iso, report_csv
from repository import (
    ROOT,
    bootstrap,
    broker_config,
    broker_sender,
    database,
    deliver,
    import_sources,
    meta,
    queue_signals,
    read_directory,
    retry_rejected,
    save_meta,
    telegram_config,
    telegram_send,
    transaction,
    view,
)


class Handler(BaseHTTPRequestHandler):
    server_version = "StockDesk/1.0"

    def reply(self, code, content, kind="application/json; charset=utf-8", download=False):
        if isinstance(content, (dict, list)):
            content = json.dumps(content, ensure_ascii=False)
        if isinstance(content, str):
            content = content.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'",
        )
        if download:
            self.send_header("Content-Disposition", 'attachment; filename="stock-report.csv"')
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        route = urlsplit(self.path).path
        if route in {"/api/view", "/report.csv"}:
            with database(self.server.db_path) as db, db:
                db.execute("BEGIN")
                snapshot = view(db)
            if route == "/report.csv":
                self.reply(200, report_csv(snapshot), "text/csv; charset=utf-8", True)
            else:
                self.reply(200, snapshot)
            return
        files = {
            "/": ("index.html", "text/html"),
            "/app.js": ("app.js", "text/javascript"),
            "/app.css": ("app.css", "text/css"),
        }
        if route not in files:
            return self.reply(404, {"error": "Страница отсутствует"})
        filename, mime = files[route]
        self.reply(200, (ROOT / "static" / filename).read_bytes(), mime + "; charset=utf-8")

    def do_POST(self):
        try:
            origin = self.headers.get("Origin")
            host = self.headers.get("Host", "")
            if origin and urlsplit(origin).netloc != host:
                raise InputError("Запрос с другого сайта")
            if self.headers.get_content_type() != "application/json":
                raise InputError("Требуется JSON")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 10_000_000:
                raise InputError("Размер запроса должен быть до 10 МБ")
            form = json.loads(self.rfile.read(length))
            if not isinstance(form, dict):
                raise InputError("Ожидается объект JSON")
            with database(self.server.db_path) as db, transaction(db):
                if self.path == "/api/import":
                    entries = form.get("files", {})
                    if not isinstance(entries, dict) or not entries or not set(entries) <= set(SCHEMAS):
                        raise InputError("Выберите источник CSV")
                    files = {k: (e["filename"], e["text"]) for k, e in entries.items()}
                    import_sources(db, files)
                elif self.path == "/api/simulate":
                    created = queue_signals(db, view(db), "local")
                    return_after = {"created": created}
                elif self.path == "/api/day":
                    save_meta(db, "day", iso(form["day"]).isoformat())
                else:
                    return self.reply(404, {"error": "Маршрут отсутствует"})
                snapshot = view(db)
                if self.path == "/api/simulate":
                    snapshot.update(return_after)
            self.reply(200, snapshot)
        except (ValueError, TypeError, KeyError, AttributeError, UnicodeError) as e:
            self.reply(400, {"error": str(e)})


def serve(args):
    with database(args.db) as db:
        bootstrap(db)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.db_path = args.db
    print(f"Контроль остатков — http://127.0.0.1:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def daily(args):
    day = iso(args.as_of or date.today().isoformat())
    if args.send_telegram and args.dataset != "working":
        raise InputError("Для Telegram требуется --dataset working с рабочими выгрузками")
    if args.send_telegram and day != date.today():
        raise InputError("Фактическая рассылка доступна только за сегодняшнюю локальную дату")
    if args.retry_rejected and not (args.send_broker or args.send_telegram):
        raise InputError("--retry-rejected требует явного флага отправки")
    if args.send_broker or args.queue_broker:
        cfg = broker_config()
        transport = "broker_test"
        prefix = (
            "[ДЕМО · синтетические данные] " if args.dataset == "demo" else "[Тестовый операторский чат] "
        )
        sender = broker_sender(cfg[0], cfg[1], prefix) if args.send_broker else None
    elif args.send_telegram:
        cfg = telegram_config()
        transport = "telegram"
        sender = partial(telegram_send, cfg[0], cfg[1])
    else:
        cfg = sender = None
        transport = "local_simulation"
    folder = Path(args.inputs).resolve()
    if args.dataset == "working" and folder == (ROOT / "examples" / "baseline").resolve():
        raise InputError(
            "Каталог examples/baseline содержит синтетические данные. Укажите рабочий каталог."
        )
    sources = read_directory(folder)
    with database(args.db) as db:
        with transaction(db):
            existing = meta(db, "mode")
            if existing and existing != args.dataset:
                raise InputError("У этой базы другой режим. Укажите отдельный путь --db.")
            save_meta(db, "mode", args.dataset)
            save_meta(db, "day", day.isoformat())
            import_sources(db, sources)
            snapshot = view(db)
            created = queue_signals(db, snapshot, cfg[2] if cfg else "local")
            if args.retry_rejected:
                retry_rejected(db, cfg[2])
        states = deliver(db, cfg[2], sender) if sender else {}
        if args.queue_broker:
            states = {
                r[0]: r[1]
                for r in db.execute(
                    "SELECT s.delivery,COUNT(*) FROM active a JOIN signal s ON s.id=a.signal_id WHERE a.scope=? GROUP BY s.delivery",
                    (cfg[2],),
                )
            }
        with db:
            db.execute("BEGIN")
            snapshot = view(db)
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(report_csv(snapshot), encoding="utf-8")
    print(
        json.dumps(
            {
                "date": snapshot["as_of"],
                "mode": args.dataset,
                "delivery": transport + ("_queue_only" if args.queue_broker else ""),
                "new_signals": created,
                "counts": snapshot["counts"],
                "delivery_states": states,
            },
            ensure_ascii=False,
        )
    )
    if sender and any(v for k, v in states.items() if k != "sent"):
        return 3
    return 2 if snapshot["counts"]["blocked"] else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="cmd", required=True)
    web = subs.add_parser("serve", help="Локальный интерфейс")
    web.add_argument("--db", default=str(ROOT / ".state" / "demo.sqlite"))
    web.add_argument("--port", type=int, default=8713)
    day = subs.add_parser("daily", help="Один ежедневный расчёт")
    day.add_argument("--inputs", required=True)
    day.add_argument("--db", required=True)
    day.add_argument("--as-of", help="Локальная дата отчёта, по умолчанию сегодня")
    day.add_argument("--dataset", choices=["demo", "working"], default="demo")
    day.add_argument("--report", help="Путь к итоговому CSV")
    delivery = day.add_mutually_exclusive_group()
    delivery.add_argument(
        "--queue-broker", action="store_true", help="Подготовить локальную очередь для тестового брокера"
    )
    delivery.add_argument(
        "--send-broker",
        action="store_true",
        help="Явно доставить через допущенный профиль тестового брокера",
    )
    day.add_argument(
        "--retry-rejected",
        action="store_true",
        help="Повторить активные сигналы после подтверждённого отказа",
    )
    delivery.add_argument("--send-telegram", action="store_true", help="Явно включить фактическую доставку")
    args = parser.parse_args()
    try:
        return serve(args) if args.cmd == "serve" else daily(args)
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
