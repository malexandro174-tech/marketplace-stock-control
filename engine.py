"""Расчёт покрытия и сверка независимо полученных данных."""

import csv
import io
import math
from collections import defaultdict
from datetime import date, timedelta
from fractions import Fraction


SCHEMAS = {
    "rules": ("market", "sku", "name", "priority", "lead_days", "reserve_days", "cycle_days"),
    "stock": ("market", "sku", "warehouse", "as_of", "units"),
    "sales": ("market", "sku", "day", "units"),
    "control": ("market", "sku", "as_of", "period_start", "period_end", "stock_units", "sales_units"),
}
LABELS = {"rules": "Правила SKU", "stock": "Остатки", "sales": "Продажи", "control": "Независимая сверка"}
STATUS = {
    "critical": "Дефицит",
    "risk": "Пора заказать",
    "ok": "Запас в норме",
    "quiet": "Без продаж",
    "empty": "Пустой склад",
    "blocked": "Проверить данные",
}
NUMERIC = {"units", "lead_days", "reserve_days", "cycle_days", "stock_units", "sales_units"}
DATES = {"as_of", "day", "period_start", "period_end"}
IDENTITY = {
    "rules": ("market", "sku"),
    "stock": ("market", "sku", "warehouse"),
    "sales": ("market", "sku", "day"),
    "control": ("market", "sku"),
}
WINDOW = 7


class InputError(ValueError):
    pass


def iso(value):
    day = date.fromisoformat(value)
    if day.isoformat() != value:
        raise ValueError("Ожидается дата ГГГГ-ММ-ДД")
    return day


def parse_file(kind, raw):
    if kind not in SCHEMAS:
        raise InputError("Неизвестный тип файла")
    raw = raw.lstrip("\ufeff")
    if not raw.strip():
        raise InputError(f"{LABELS[kind]} — пустой файл")
    header = raw.splitlines()[0]
    reader = csv.DictReader(io.StringIO(raw), delimiter=";" if ";" in header else ",", strict=True)
    try:
        fieldnames = reader.fieldnames
    except csv.Error as error:
        raise InputError(f"{LABELS[kind]} — не удалось прочитать заголовок CSV") from error
    if fieldnames is None or sorted(fieldnames) != sorted(SCHEMAS[kind]):
        raise InputError(f"{LABELS[kind]} — нужны колонки " + ", ".join(SCHEMAS[kind]))
    seen, rows = set(), []
    try:
        for row in reader:
            if None in row or any(v is None or not v.strip() for v in row.values()):
                raise ValueError("Пустое или лишнее поле")
            record = {k: v.strip() for k, v in row.items()}
            if record["market"] not in ("WB", "Ozon"):
                raise ValueError("Площадка должна быть WB или Ozon")
            for k, v in record.items():
                if k in NUMERIC:
                    if not v.isascii() or not v.isdecimal() or len(v) > 9:
                        raise ValueError(f"{k} — ожидается целое число от 0 до 999999999")
                    record[k] = int(v)
                if k in DATES:
                    iso(v)
            if kind == "rules":
                if record["priority"] not in ("A", "B", "C"):
                    raise ValueError("Приоритет должен быть A, B или C")
                if max(record[k] for k in ("lead_days", "reserve_days", "cycle_days")) > 3650:
                    raise ValueError("Срок в правилах превышает 3650 дней")
            if kind == "control" and record["period_start"] > record["period_end"]:
                raise ValueError("Начало периода позже окончания")
            key = tuple(record[k] for k in IDENTITY[kind])
            if key in seen:
                raise ValueError("Повторяющийся ключ " + " / ".join(key))
            rows.append(record)
            seen.add(key)
    except (ValueError, csv.Error) as exc:
        raise InputError(f"{LABELS[kind]}, строка {reader.line_num} — {exc}") from exc
    if not rows:
        raise InputError(f"{LABELS[kind]} — в файле только заголовок")
    return rows


def forecast_day(day, delta):
    # При единичных продажах и очень большом остатке дата может выйти за диапазон ISO.
    if delta > (date.max - day).days or delta < (date.min - day).days:
        return None
    return (day + timedelta(days=delta)).isoformat()


def assess(rule, stock, sales, control, day, days):
    current = day.isoformat()
    issues = []
    stock_dates = sorted({row["as_of"] for row in stock})
    if not stock:
        issues.append("Нет остатков")
    elif stock_dates != [current]:
        issues.append("Дата остатков: " + ", ".join(stock_dates))
    present = {row["day"] for row in sales}
    required = set(days)
    missing = sorted(required - present)
    if missing:
        issues.append("Нет продаж за " + ", ".join(missing))
    if not control:
        issues.append("Нет независимого контроля")
    elif (control["as_of"], control["period_start"], control["period_end"]) != (current, days[0], days[-1]):
        issues.append("Контроль за другую дату или период")
    quantity = sum(row["units"] for row in stock) if stock else None
    sold = sum(row["units"] for row in sales if row["day"] in required) if not missing else None
    d_stock = d_sales = None
    if control and stock_dates == [current] and control["as_of"] == current:
        d_stock = quantity - control["stock_units"]
        if d_stock:
            issues.append(f"Расхождение остатков {d_stock:+} шт.")
    if (
        control
        and sold is not None
        and (control["period_start"], control["period_end"]) == (days[0], days[-1])
    ):
        d_sales = sold - control["sales_units"]
        if d_sales:
            issues.append(f"Расхождение продаж {d_sales:+} шт.")
    result = dict(
        rule,
        stock=quantity,
        sales=sold,
        issues=issues,
        stock_delta=d_stock,
        sales_delta=d_sales,
        control_stock=control and control["stock_units"],
        control_sales=control and control["sales_units"],
        stock_dates=stock_dates,
        sales_last=max(present) if present else None,
        control_date=control and control["as_of"],
        series=[
            {"day": d, "units": next((r["units"] for r in sales if r["day"] == d), None)} for d in days
        ],
        velocity=None,
        cover=None,
        order_by=None,
        depletion=None,
        order_qty=None,
        status="blocked" if issues else "quiet",
    )
    if issues:
        return result
    velocity = Fraction(sold, WINDOW)
    result["velocity"] = round(float(velocity), 2)
    if not sold:
        if quantity == 0:
            result["status"] = "empty"
        else:
            result["order_qty"] = 0
        return result
    coverage = quantity / velocity
    lead, reserve, cycle = (rule[k] for k in ("lead_days", "reserve_days", "cycle_days"))
    result.update(
        cover=round(float(coverage), 1),
        depletion=forecast_day(day, math.floor(coverage)),
        order_by=forecast_day(day, math.floor(coverage) - lead - reserve),
        order_qty=max(0, math.ceil((lead + reserve + cycle) * velocity - quantity)),
    )
    if quantity == 0 or coverage < lead:
        result["status"] = "critical"
    elif coverage <= lead + reserve:
        result["status"] = "risk"
    else:
        result["status"] = "ok"
    return result


def evaluate(sources, day):
    if day < date.min + timedelta(days=WINDOW):
        raise InputError("Недостаточно календарных дней до указанной даты")
    days = [(day - timedelta(days=i)).isoformat() for i in range(WINDOW, 0, -1)]
    grouped = {kind: defaultdict(list) for kind in SCHEMAS}
    for kind, src in sources.items():
        for row in src["rows"]:
            grouped[kind][(row["market"], row["sku"])].append(row)
    items = []
    for key, (rule,) in grouped["rules"].items():
        controls = grouped["control"].get(key, [])
        items.append(
            assess(
                rule,
                grouped["stock"][key],
                grouped["sales"][key],
                controls[0] if controls else None,
                day,
                days,
            )
        )
    order = ["blocked", "critical", "empty", "risk", "ok", "quiet"]
    items.sort(
        key=lambda i: (
            order.index(i["status"]),
            i["priority"],
            i["cover"] if i["cover"] is not None else float("inf"),
            i["sku"],
        )
    )
    sources_meta = []
    for kind in SCHEMAS:
        src = sources[kind]
        unmatched = len(set(grouped[kind]) - set(grouped["rules"]))
        sources_meta.append(
            {
                "kind": kind,
                "title": LABELS[kind],
                "filename": src["filename"],
                "count": len(src["rows"]),
                "unmatched": unmatched,
                "loaded": src.get("loaded", ""),
            }
        )
    return {
        "as_of": day.isoformat(),
        "start": days[0],
        "end": days[-1],
        "items": items,
        "sources": sources_meta,
        "counts": {key: sum(i["status"] == key for i in items) for key in STATUS},
        "status_names": STATUS,
    }


def report_csv(view):
    out = io.StringIO(newline="")
    writer = csv.writer(out, delimiter=";")
    writer.writerow(
        [
            "Дата",
            "Площадка",
            "SKU",
            "Товар",
            "Приоритет",
            "Статус",
            "Остаток",
            "Продажи за 7 дн.",
            "Шт./день",
            "Покрытие, дн.",
            "Заказать до",
            "Заказ, шт.",
            "Проверка",
        ]
    )
    for r in view["items"]:
        values = [
            view["as_of"],
            r["market"],
            r["sku"],
            r["name"],
            r["priority"],
            STATUS[r["status"]],
            r["stock"],
            r["sales"],
            r["velocity"],
            r["cover"],
            r["order_by"],
            r["order_qty"],
            " / ".join(r["issues"]),
        ]
        writer.writerow(
            [
                "'" + v if isinstance(v, str) and v.startswith(("=", "+", "-", "@", "\t", "\r")) else v
                for v in values
            ]
        )
    return "\ufeff" + out.getvalue()
