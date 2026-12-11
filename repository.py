"""Локальный набор входных файлов и идемпотентный журнал сигналов."""

import hashlib
import json
import os
import sqlite3
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from engine import InputError, SCHEMAS, STATUS, evaluate, iso, parse_file

ROOT = Path(__file__).resolve().parent
FIXTURE_DAY = "2026-12-11"


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def database(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=20)
    db.row_factory = sqlite3.Row
    try:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS source(kind TEXT PRIMARY KEY,filename TEXT, rows_json TEXT,loaded TEXT);
        CREATE TABLE IF NOT EXISTS signal(id INTEGER PRIMARY KEY, scope TEXT NOT NULL, market TEXT,sku TEXT, track TEXT, level TEXT, as_of TEXT, body TEXT, delivery TEXT, created TEXT, detail TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS active(scope TEXT, market TEXT,sku TEXT,track TEXT,level TEXT,signal_id INTEGER, PRIMARY KEY(scope,market,sku,track));
        """)
        yield db
    finally:
        db.close()


def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    return db


def save_meta(db, key, value):
    db.execute(
        "INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value)
    )


def meta(db, key):
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row and row[0]


def read_directory(folder):
    return {k: (f"{k}.csv", (Path(folder) / f"{k}.csv").read_text(encoding="utf-8-sig")) for k in SCHEMAS}


def import_sources(db, files):
    prepared = [
        (k, Path(name).name, json.dumps(parse_file(k, raw), ensure_ascii=False), now())
        for k, (name, raw) in files.items()
    ]
    db.executemany(
        "INSERT INTO source VALUES (?,?,?,?) ON CONFLICT(kind) DO UPDATE SET filename=excluded.filename, rows_json=excluded.rows_json, loaded=excluded.loaded",
        prepared,
    )


def bootstrap(db):
    with transaction(db):
        if meta(db, "mode") is None:
            import_sources(db, read_directory(ROOT / "examples" / "baseline"))
            save_meta(db, "mode", "demo")
            save_meta(db, "day", FIXTURE_DAY)
            queue_signals(db, view(db), "local")


def view(db):
    sources = {
        r["kind"]: {"filename": r["filename"], "rows": json.loads(r["rows_json"]), "loaded": r["loaded"]}
        for r in db.execute("SELECT * FROM source")
    }
    result = evaluate(sources, iso(meta(db, "day")))
    result["mode"] = meta(db, "mode")
    result["log"] = [dict(r) for r in db.execute("SELECT * FROM signal ORDER BY id DESC LIMIT 100")]
    return result


def local_message(r, level, day):
    tag = f"{r['market']} · {r['sku']} · {r['name']}"
    if level == "empty":
        return f"Пустой склад · {day}\n{tag}\nОстаток и продажи за 7 дней равны нулю. Проверьте доступность товара; объём заказа и дата исчерпания не определены."
    if level == "blocked":
        return f"Проверить данные · {day}\n{tag}\n" + "\n".join(r["issues"])
    return (
        f"{STATUS[level]} · {day}\n{tag}\nОстаток {r['stock']} шт. · {r['velocity']:g} шт./день · покрытие {r['cover']:g} дн.\n"
        f"Поставка {r['lead_days']} дн. · заказать до {r['order_by']} · ориентир {r['order_qty']} шт."
    )


def transition(db, scope, r, track, level, day):
    key = (scope, r["market"], r["sku"], track)
    prev = db.execute(
        "SELECT level,signal_id FROM active WHERE scope=? AND market=? AND sku=? AND track=?", key
    ).fetchone()
    if prev and prev["level"] == level:
        # Пока сообщение ожидает отправки, его числа должны соответствовать последнему снимку.
        db.execute(
            "UPDATE signal SET as_of=?,body=? WHERE id=? AND delivery='pending'",
            (day, local_message(r, level, day), prev["signal_id"]),
        )
        return 0
    if prev:
        db.execute(
            "UPDATE signal SET delivery='cancelled' WHERE id=? AND delivery='pending'", (prev["signal_id"],)
        )
        db.execute("DELETE FROM active WHERE scope=? AND market=? AND sku=? AND track=?", key)
    if not level:
        return 0
    delivery = "simulated" if scope == "local" else "pending"
    cursor = db.execute(
        "INSERT INTO signal(scope,market,sku,track,level,as_of,body,delivery,created) VALUES(?,?,?,?,?,?,?,?,?)",
        (*key, level, day, local_message(r, level, day), delivery, now()),
    )
    db.execute("INSERT INTO active VALUES (?,?,?,?,?,?)", (*key, level, cursor.lastrowid))
    return 1


def queue_signals(db, snapshot, scope):
    day = snapshot["as_of"]
    last = meta(db, "signal_day:" + scope)
    if last and day < last:
        raise InputError("Журнал уже содержит более поздний расчёт. Для исторической даты доступен отчёт.")
    count = 0
    active_keys = {(r["market"], r["sku"]) for r in snapshot["items"]}
    for market, sku, track in db.execute(
        "SELECT market,sku,track FROM active WHERE scope=?", (scope,)
    ).fetchall():
        if (market, sku) not in active_keys:
            transition(db, scope, {"market": market, "sku": sku}, track, None, day)
    for r in snapshot["items"]:
        blocked = r["status"] == "blocked"
        count += transition(db, scope, r, "data", "blocked" if blocked else None, day)
        if not blocked:
            count += transition(
                db,
                scope,
                r,
                "stock",
                r["status"] if r["status"] in ("critical", "risk", "empty") else None,
                day,
            )
        else:
            # Состояние запаса неизвестно. Старый неотправленный прогноз больше нельзя доставлять.
            pending = db.execute(
                "SELECT a.signal_id FROM active a JOIN signal s ON s.id=a.signal_id WHERE a.scope=? AND a.market=? AND a.sku=? AND a.track='stock' AND s.delivery='pending'",
                (scope, r["market"], r["sku"]),
            ).fetchone()
            if pending:
                transition(db, scope, r, "stock", None, day)
    save_meta(db, "signal_day:" + scope, day)
    return count


def telegram_config():
    token, chat = (
        os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
    )
    if not token or not chat or any(c in token for c in "/?#"):
        raise InputError("Для доставки задайте TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID")
    bot_id = token.split(":", 1)[0]
    if not bot_id.isdecimal() or ":" not in token:
        raise InputError("Некорректный формат токена Telegram")
    scope = "telegram:" + hashlib.sha256((bot_id + "|" + chat).encode()).hexdigest()[:14]
    return token, chat, scope


def telegram_send(token, chat, body):
    payload = json.dumps({"chat_id": chat, "text": body[:4096]}).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=12) as res:
            obj = json.load(res)
        if isinstance(obj, dict):
            result = obj.get("result")
            if (
                obj.get("ok") is True
                and isinstance(result, dict)
                and type(result.get("message_id")) is int
                and result["message_id"] > 0
            ):
                return "sent", f"Telegram подтвердил сообщение {result['message_id']}"
            if obj.get("ok") is False:
                return "rejected", "Telegram отклонил сообщение"
        return "unknown", "Ответ Telegram не подтверждает доставку. Проверьте чат."
    except urllib.error.HTTPError as e:
        if e.code == 429:
            return "pending", "Лимит Telegram. Повтор при следующем запуске."
        if 400 <= e.code < 500:
            return "rejected", f"Telegram HTTP {e.code}"
        return "unknown", f"Telegram HTTP {e.code}. Проверьте чат."
    except (OSError, ValueError):
        return "unknown", "Подтверждение доставки отсутствует. Проверьте чат."


def deliver(db, scope, sender):
    ids = [
        r[0]
        for r in db.execute(
            "SELECT id FROM signal WHERE scope=? AND delivery='pending' ORDER BY id", (scope,)
        )
    ]
    for event_id in ids:
        with transaction(db):
            won = db.execute(
                "UPDATE signal SET delivery='sending', detail='Отправка начата. При прерывании сверьте чат.' WHERE id=? AND delivery='pending'",
                (event_id,),
            ).rowcount
            if not won:
                continue
            body = db.execute("SELECT body FROM signal WHERE id=?", (event_id,)).fetchone()[0]
        state, detail = sender(body)
        with transaction(db):
            db.execute("UPDATE signal SET delivery=?,detail=? WHERE id=?", (state, detail, event_id))
        if state == "pending":
            break
    return {
        r[0]: r[1]
        for r in db.execute(
            "SELECT delivery,COUNT(*) FROM signal s JOIN active a ON a.signal_id=s.id WHERE s.scope=? GROUP BY delivery",
            (scope,),
        )
    }


def broker_config():
    from urllib.parse import urlsplit

    url = os.environ.get("STOCK_BROKER_URL", "").strip().rstrip("/")
    requester = os.environ.get("STOCK_BROKER_REQUESTER_ID", "").strip()
    parsed = urlsplit(url)
    if (
        not requester
        or not parsed.hostname
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
    ):
        raise InputError(
            "Укажите STOCK_BROKER_URL и STOCK_BROKER_REQUESTER_ID; адрес должен быть без параметров и учётных данных"
        )
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")
    ):
        raise InputError("Для брокера требуется HTTPS или локальный HTTP-адрес")
    scope = "broker:" + hashlib.sha256((url + "|" + requester).encode()).hexdigest()[:14]
    return url, requester, scope


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def broker_post(url, route, data):
    body = json.dumps(data).encode()
    req = urllib.request.Request(url + route, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=12) as res:
        return json.load(res)


def broker_sender(url, requester, prefix=""):
    capability = os.getenv("STOCK_DELIVERY_CAPABILITY", "DEMO_TICKET_DELIVERY")
    handle = os.getenv("STOCK_DELIVERY_HANDLE", "broker://demo/notification-service")
    access = None

    def send(text):
        nonlocal access
        if access is None:
            request = {
                "requester_id": requester,
                "service_id": os.getenv("STOCK_DELIVERY_SERVICE", "demo-notification-service"),
                "capability": capability,
            }
            try:
                access = broker_post(url, "/access/request", request)
            except (OSError, ValueError):
                return "pending", "Допуск проверить не удалось. Сообщение осталось в очереди."
        if isinstance(access, dict) and access.get("result") == "DENIED_BY_POLICY":
            return "rejected", "Брокер отказал в допуске профилю. Отправка не выполнялась."
        if (
            not isinstance(access, dict)
            or access.get("result") != "GRANTED"
            or access.get("connection_handle") != handle
        ):
            return "pending", "Допуск не подтверждён. Сообщение осталось в очереди."
        try:
            reply = broker_post(
                url,
                "/telegram/send",
                {"requester_id": requester, "capability": capability, "text": prefix + text},
            )
            if (
                isinstance(reply, dict)
                and reply.get("status") == "PASS"
                and type(reply.get("message_id")) is int
                and reply["message_id"] > 0
                and reply.get("target_registered") is True
            ):
                return "sent", f"Брокер подтвердил передачу в тестовый чат, сообщение {reply['message_id']}"
            return "unknown", "Ответ брокера не подтверждает доставку. Проверьте журнал брокера."
        except urllib.error.HTTPError as error:
            if error.code == 429:
                return "pending", "Лимит брокера, повтор при следующем запуске."
            if 400 <= error.code < 500:
                return "rejected", f"Брокер HTTP {error.code}. Проверьте допуск профиля."
            return "unknown", f"Брокер HTTP {error.code}. Проверьте журнал брокера."
        except (OSError, ValueError):
            return (
                "unknown",
                "Нет подтверждения от брокера. Сверьте его журнал перед дальнейшими действиями.",
            )

    return send


def retry_rejected(db, scope):
    db.execute(
        "UPDATE signal SET delivery='pending',detail='' WHERE scope=? AND delivery='rejected' AND id IN (SELECT signal_id FROM active WHERE scope=?)",
        (scope, scope),
    )
