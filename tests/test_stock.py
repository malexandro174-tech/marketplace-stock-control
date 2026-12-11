import csv
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from app import Handler
from engine import InputError, parse_file, report_csv
from repository import (
    ROOT,
    bootstrap,
    broker_sender,
    database,
    deliver,
    import_sources,
    queue_signals,
    retry_rejected,
    telegram_send,
    save_meta,
    transaction,
    view,
)

FIXTURES = ROOT / "examples" / "baseline"
CHANGES = ROOT / "examples" / "changes"
DAY = "2026-12-11"


def get(snapshot, sku):
    return next(row for row in snapshot["items"] if row["sku"] == sku)


def change_csv(text, match, **changes):
    reader = csv.DictReader(io.StringIO(text))
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=reader.fieldnames)
    writer.writeheader()
    for row in reader:
        if all(row[k] == v for k, v in match.items()):
            row.update(changes)
        writer.writerow(row)
    return output.getvalue()


class Sample(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "stock.sqlite"
        self.ctx = database(self.path)
        self.db = self.ctx.__enter__()
        self.addCleanup(self.ctx.__exit__, None, None, None)
        bootstrap(self.db)

    def upload(self, kind, text):
        with transaction(self.db):
            import_sources(self.db, {kind: (kind + ".csv", text)})

    def run_queue(self, scope="local"):
        with transaction(self.db):
            return queue_signals(self.db, view(self.db), scope)

    def test_baseline_and_multiwarehouse(self):
        snapshot = view(self.db)
        self.assertEqual(snapshot["counts"], dict(critical=2, risk=2, ok=1, quiet=1, empty=0, blocked=0))
        cream = get(snapshot, "HYD-050")
        self.assertEqual(
            [
                cream[k]
                for k in ("stock", "sales", "velocity", "cover", "order_by", "order_qty", "depletion")
            ],
            [18, 63, 9.0, 2.0, "2026-12-06", 108, "2026-12-13"],
        )
        self.assertEqual(len(snapshot["log"]), 4)
        self.assertEqual(self.run_queue(), 0)
        self.assertIn("Увлажняющий крем", report_csv(snapshot))

    def test_no_sales_with_and_without_stock(self):
        mist = get(view(self.db), "MST-100")
        self.assertEqual(mist["status"], "quiet")
        self.assertIsNone(mist["cover"])
        self.assertIsNone(mist["depletion"])
        for kind, field in [("stock", "units"), ("control", "stock_units")]:
            text = (FIXTURES / (kind + ".csv")).read_text()
            self.upload(kind, change_csv(text, {"sku": "MST-100"}, **{field: 0}))
        empty = get(view(self.db), "MST-100")
        self.assertEqual(empty["status"], "empty")
        self.assertEqual(empty["velocity"], 0)
        for key in ("cover", "order_by", "order_qty", "depletion"):
            self.assertIsNone(empty[key], key)
        self.assertEqual(self.run_queue(), 1)
        self.assertIn("Пустой склад", view(self.db)["log"][0]["body"])

    def test_mismatch_and_correct_data_dedup(self):
        self.upload("stock", (CHANGES / "stock_mismatch.csv").read_text())
        cream = get(view(self.db), "HYD-050")
        self.assertEqual((cream["stock"], cream["control_stock"], cream["stock_delta"]), (26, 18, 8))
        self.assertEqual(cream["status"], "blocked")
        self.assertIsNone(cream["order_qty"])
        self.assertEqual(self.run_queue(), 1)
        self.assertEqual(self.run_queue(), 0)
        self.upload("stock", (FIXTURES / "stock.csv").read_text())
        self.assertEqual(get(view(self.db), "HYD-050")["status"], "critical")
        self.assertEqual(self.run_queue(), 0)

    def test_stale_snapshot_and_missing_sales_day(self):
        self.upload("stock", (CHANGES / "stock_late.csv").read_text())
        self.assertIn("2026-12-10", get(view(self.db), "SER-030")["issues"][0])
        text = (FIXTURES / "sales.csv").read_text()
        text = "\n".join(line for line in text.splitlines() if "HYD-050,2026-12-09" not in line)
        self.upload("sales", text)
        row = get(view(self.db), "HYD-050")
        self.assertEqual(row["status"], "blocked")
        self.assertIsNone(row["sales"])
        self.assertIn("2026-12-09", row["issues"][0])
        self.assertEqual(view(self.db)["counts"]["blocked"], 2)

    def test_zero_stock_with_demand_and_risk_boundary(self):
        for kind, field in [("stock", "units"), ("control", "stock_units")]:
            raw = (FIXTURES / (kind + ".csv")).read_text()
            self.upload(kind, change_csv(raw, {"sku": "SER-030"}, **{field: 0}))
        sku = get(view(self.db), "SER-030")
        self.assertEqual((sku["status"], sku["cover"], sku["order_qty"]), ("critical", 0, 128))
        for kind, field in [("stock", "units"), ("control", "stock_units")]:
            raw = (FIXTURES / (kind + ".csv")).read_text()
            self.upload(kind, change_csv(raw, {"sku": "SER-030"}, **{field: 56}))
        self.assertEqual(get(view(self.db), "SER-030")["status"], "risk")

    def test_changed_and_reopened_risk_creates_new_episode(self):
        for kind, field in [("stock", "units"), ("control", "stock_units")]:
            raw = (FIXTURES / (kind + ".csv")).read_text()
            self.upload(kind, change_csv(raw, {"sku": "SER-030"}, **{field: 200}))
        self.assertEqual(get(view(self.db), "SER-030")["status"], "ok")
        self.assertEqual(self.run_queue(), 0)
        for kind in ("stock", "control"):
            self.upload(kind, (FIXTURES / (kind + ".csv")).read_text())
        self.assertEqual(self.run_queue(), 1)
        self.assertEqual(self.run_queue(), 0)

    def test_pending_signal_cancelled_when_inputs_fail(self):
        self.assertEqual(self.run_queue("sandbox"), 4)
        self.upload("stock", (CHANGES / "stock_mismatch.csv").read_text())
        self.assertEqual(self.run_queue("sandbox"), 1)
        self.assertEqual(
            self.db.execute(
                "SELECT delivery FROM signal WHERE scope='sandbox' AND sku='HYD-050' AND track='stock'"
            ).fetchone()[0],
            "cancelled",
        )

    def test_tomorrow_stale_across_sources(self):
        with transaction(self.db):
            save_meta(self.db, "day", "2026-12-12")
        snapshot = view(self.db)
        self.assertEqual(snapshot["counts"]["blocked"], 6)
        self.assertTrue(all("Контроль за другую дату или период" in r["issues"] for r in snapshot["items"]))
        self.assertEqual(self.run_queue(), 6)
        self.assertEqual(self.run_queue(), 0)

    def test_import_atomic_and_invalid_duplicates(self):
        corrupt = (FIXTURES / "sales.csv").read_text()
        corrupt += corrupt.splitlines()[1] + "\n"
        with self.assertRaisesRegex(InputError, "Повторяющийся ключ"), transaction(self.db):
            import_sources(
                self.db,
                {
                    "stock": ("wrong.csv", (CHANGES / "stock_mismatch.csv").read_text()),
                    "sales": ("broken.csv", corrupt),
                },
            )
        self.assertEqual(get(view(self.db), "HYD-050")["stock"], 18)
        with self.assertRaises(InputError):
            parse_file("rules", (FIXTURES / "rules.csv").read_text().replace(",5,2,7", ",-5,2,7"))

    def test_control_sales_disagrees_and_csv_bom_semicolon(self):
        raw = (FIXTURES / "control.csv").read_text()
        self.upload(
            "control", "\ufeff" + change_csv(raw, {"sku": "HYD-050"}, sales_units="50").replace(",", ";")
        )
        row = get(view(self.db), "HYD-050")
        self.assertEqual((row["sales_delta"], row["status"]), (13, "blocked"))

    def test_parallel_cli_deduplicates(self):
        db = self.path.with_name("parallel.sqlite")
        cmd = [
            sys.executable,
            str(ROOT / "app.py"),
            "daily",
            "--db",
            str(db),
            "--inputs",
            str(FIXTURES),
            "--as-of",
            DAY,
        ]
        procs = [
            subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for _ in range(2)
        ]
        outputs = []
        for proc in procs:
            out, err = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 0, err)
            outputs.append(json.loads(out)["new_signals"])
        self.assertCountEqual(outputs, [0, 4])


@contextmanager
def running_server(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield server, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


class LocalBroker(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, data))
        code = 200
        if self.path == "/access/request":
            reply = (
                {"result": "GRANTED", "connection_handle": "broker://demo/notification-service"}
                if self.server.granted
                else {"result": "DENIED_BY_POLICY", "connection_handle": None}
            )
        else:
            reply = self.server.ack
            code = self.server.send_status
        body = json.dumps(reply).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class BrokerTests(unittest.TestCase):
    def test_sandbox_contract_denial_and_idempotent_delivery(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            running_server(LocalBroker) as (mock, url),
            database(Path(tmp) / "queue.sqlite") as db,
        ):
            bootstrap(db)
            with transaction(db):
                self.assertEqual(queue_signals(db, view(db), "sandbox"), 4)
            mock.calls, mock.granted, mock.send_status = [], False, 200
            mock.ack = {"status": "PASS", "message_id": 123, "target_registered": True}
            self.assertEqual(deliver(db, "sandbox", broker_sender(url, "stock-test")), {"rejected": 4})
            self.assertEqual([r[0] for r in mock.calls], ["/access/request"])
            self.assertEqual(
                mock.calls[0][1],
                {
                    "requester_id": "stock-test",
                    "service_id": "demo-notification-service",
                    "capability": "DEMO_TICKET_DELIVERY",
                },
            )
            mock.granted = True
            with transaction(db):
                retry_rejected(db, "sandbox")
            self.assertEqual(
                deliver(db, "sandbox", broker_sender(url, "stock-test", "[ДЕМО] ")), {"sent": 4}
            )
            self.assertEqual(len([r for r in mock.calls if r[0] == "/access/request"]), 2)
            calls = [r[1] for r in mock.calls if r[0] == "/telegram/send"]
            self.assertEqual(len(calls), 4)
            self.assertEqual(set(calls[0]), {"requester_id", "capability", "text"})
            self.assertTrue(calls[0]["text"].startswith("[ДЕМО] "))
            deliver(db, "sandbox", broker_sender(url, "stock-test"))
            self.assertEqual(len(mock.calls), 6)

    def test_ambiguous_receipt_is_not_replayed(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            running_server(LocalBroker) as (mock, url),
            database(Path(tmp) / "queue.sqlite") as db,
        ):
            bootstrap(db)
            with transaction(db):
                queue_signals(db, view(db), "sandbox")
            mock.calls, mock.granted, mock.send_status = [], True, 200
            mock.ack = {"status": "PASS", "target_registered": True}
            self.assertEqual(deliver(db, "sandbox", broker_sender(url, "stock-test")), {"unknown": 4})
            with transaction(db):
                retry_rejected(db, "sandbox")
            deliver(db, "sandbox", broker_sender(url, "stock-test"))
            self.assertEqual(len(mock.calls), 5)

    def test_telegram_protocol_ack_is_required(self):
        answers = [
            ({"ok": True, "result": {"message_id": 101}}, "sent"),
            ({"ok": True}, "unknown"),
            ({"ok": False}, "rejected"),
        ]
        for reply, expected in answers:
            with self.subTest(reply=reply), patch("repository.urllib.request.build_opener") as opener:
                opener.return_value.open.return_value.__enter__.return_value = io.BytesIO(
                    json.dumps(reply).encode()
                )
                state, _ = telegram_send("123:fake", "unit-test-chat", "Тест без сети")
                self.assertEqual(state, expected)
                req = opener.return_value.open.call_args.args[0]
                self.assertEqual(
                    json.loads(req.data), {"chat_id": "unit-test-chat", "text": "Тест без сети"}
                )

    def test_http_endpoints_import_correct_export_and_simulate(self):
        with tempfile.TemporaryDirectory() as tmp, running_server(Handler) as (web, url):
            web.db_path = Path(tmp) / "web.sqlite"
            with database(web.db_path) as db:
                bootstrap(db)

            def post(route, data):
                req = urllib.request.Request(
                    url + route,
                    data=json.dumps(data).encode(),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req) as res:
                    return json.load(res)

            def upload(path):
                return post(
                    "/api/import", {"files": {"stock": {"filename": path.name, "text": path.read_text()}}}
                )

            with urllib.request.urlopen(url + "/api/view") as res:
                self.assertEqual(json.load(res)["counts"]["critical"], 2)
            self.assertEqual(upload(CHANGES / "stock_mismatch.csv")["counts"]["blocked"], 1)
            self.assertEqual(post("/api/simulate", {})["created"], 1)
            self.assertEqual(post("/api/simulate", {})["created"], 0)
            self.assertEqual(upload(FIXTURES / "stock.csv")["counts"]["blocked"], 0)
            with urllib.request.urlopen(url + "/report.csv") as res:
                self.assertEqual(len(res.read().decode("utf-8-sig").splitlines()), 7)
            with self.assertRaises(urllib.error.HTTPError) as err:
                post("/api/import", {"files": {"stock": {"filename": "bad.csv", "text": "foo"}}})
            self.assertEqual(err.exception.code, 400)


if __name__ == "__main__":
    unittest.main()
