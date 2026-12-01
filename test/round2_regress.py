"""Run with the server dependencies installed: python test/round2_regress.py."""
import asyncio
import csv
import io
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient


class PosRoundTwo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db_dir = tempfile.TemporaryDirectory(prefix="pos-round2-tests-")
        cls.addClassCleanup(db_dir.cleanup)
        cls.root = Path(db_dir.name)
        os.environ.update(
            POS2_DB=str(cls.root / "pos.db"),
            POS2_PAYMENTS_DB=str(cls.root / "payments.db"),
            POS2_ADMIN_PIN="928431",
            POS2_STAFF_PIN="634921",
        )
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
        import main
        cls.main = main
        main.APP_DIR = str(cls.root)
        cls.client = TestClient(main.app)
        cls.addClassCleanup(cls.client.close)
        cls.admin = cls.login("admin", "928431")
        cls.staff = cls.login("staff", "634921")

    @classmethod
    def login(cls, username, pin):
        response = cls.client.post("/api/auth/login", json={"username": username, "pin": pin})
        response.raise_for_status()
        return {"Authorization": "Bearer " + response.json()["token"]}

    def request(self, method, path, body=None, *, headers=None, status=200):
        response = self.client.request(method, path, json=body, headers=headers or self.admin)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def post(self, path, **body):
        return self.request("POST", path, body)

    def product(self, label, price=1000, cost=100, stock=10):
        return self.post("/api/products", name=label, price_cents=price,
                         cost_cents=cost, stock_qty=stock)["id"]

    def find_product(self, product_id):
        return next(p for p in self.request("GET", "/api/products")["items"] if p["id"] == product_id)

    def test_01_stale_price_and_non_cash_amount(self):
        product = self.product("Checkout pricing")
        self.post("/api/products", id=product, name="Checkout pricing", price_cents=800)
        body = {"items": [{"product_id": product, "qty": 1}], "method": "CARD", "paid_cents": 1000}
        self.request("POST", "/api/sales", body, status=409)
        body["paid_cents"] = 800
        body["items"][0]["expected_price_cents"] = 1000
        self.request("POST", "/api/sales", body, status=409)
        self.assertEqual(self.find_product(product)["stock_qty"], 10)

    def test_02_stocktake_compares_revision(self):
        product = self.product("Stock count")
        original = self.find_product(product)
        self.post("/api/sales", items=[{"product_id": product, "qty": 1}], method="CASH")
        route = f"/api/products/{product}/stocktake"
        self.request("POST", route, dict(stocktake=10, expected_stock_qty=10,
                     stock_revision=original["stock_revision"]), status=409)
        self.assertEqual(self.find_product(product)["stock_qty"], 9)

    def test_03_manual_purchase_retry(self):
        product = self.product("Manual purchase")
        body = dict(items=[dict(product_id=product, qty=2, cost_cents=100)], client_ref="manual-1")
        first = self.post("/api/purchases", **body)
        again = self.post("/api/purchases", **body)
        self.assertEqual(first["id"], again["id"])
        self.assertTrue(again["duplicate"])
        self.assertEqual(self.find_product(product)["stock_qty"], 12)

    def test_04_ocr_amount_and_reversal(self):
        product = self.product("OCR purchase")
        supplier = self.post("/api/suppliers", name="OCR Test Supplier")["id"]
        lines = [dict(matched_product_id=product, quantity=1, conversion_factor=factor,
                      unit_cost_cents=cost, line_subtotal_cents=cost)
                 for factor, cost in ((3, 1000), (1, 200))]
        draft = self.post("/api/purchase-drafts", supplier_id=supplier, lines=lines)["id"]
        result = self.post(f"/api/purchase-drafts/{draft}/commit")
        purchase = result["id"]
        detail = self.request("GET", f"/api/purchases/{purchase}")
        self.assertEqual(sum(line["line_total_cents"] for line in detail["items"]), 1200)
        self.assertEqual(detail["purchase"]["total_cents"], 1200)
        self.assertEqual(self.post(f"/api/purchase-drafts/{draft}/commit")["purchase_no"], result["purchase_no"])
        self.post(f"/api/purchases/{purchase}/reverse")
        restored = self.find_product(product)
        self.assertEqual((restored["stock_qty"], restored["cost_cents"]), (10, 100))

    def test_05_credit_refund_and_closing_recount(self):
        product = self.product("Credit refund")
        customer = self.post("/api/customers", name="Refund test")["id"]
        sale = self.post("/api/sales", items=[{"product_id": product, "qty": 1}],
                         customer_id=customer, method="CREDIT", deposit_method="CASH", paid_cents=200)["id"]
        self.post(f"/api/credit/{sale}/repay", amount_cents=300, method="CASH", client_ref="repay-1")
        self.assertEqual(self.request("GET", f"/api/sales/{sale}")["refund_amounts"], {"CASH": 500})
        initial = self.post("/api/closings", cash_counted_cents=2000)["closing"]
        void = f"/api/sales/{sale}/void"
        self.request("POST", void, {"refund_confirmed": True, "refund_cents": 200}, status=409)
        self.post(void, refund_confirmed=True, refund_cents=500)
        final = self.post("/api/closings")["closing"]
        self.assertEqual(final["cash_expected_cents"], initial["cash_expected_cents"] - 500)
        self.assertEqual(final["cash_counted_cents"], 2000)
        self.assertEqual(final["cash_breakdown_cents"]["refunds_cash"], 500)

    def test_06_bank_amount_and_explicit_confirmation(self):
        product = self.product("Bank payment")
        self.create_ledger()
        self.write_payment("verified-bank-ref")
        bank = {"ref_no": "verified-bank-ref", "amount_cents": 1000}
        self.request("POST", "/api/payments/claim", dict(bank, amount_cents=2000), status=409)
        self.assertTrue(self.post("/api/payments/claim", **bank)["claimed"])
        body = dict(items=[{"product_id": product, "qty": 1}], method="DUITNOW", paid_cents=1000,
                    bank_ref=bank["ref_no"], bank_claimed=True, client_ref="bank-sale-1")
        self.request("POST", "/api/sales", body, status=409)
        self.assertTrue(self.post("/api/sales", **body, bank_verified=True)["ok"])

    def test_07_held_pickup_survives_retry(self):
        product = self.product("Held pickup")
        held = self.post("/api/held", payload={"items": [{"product_id": product, "qty": 1}]})["id"]
        url = f"/api/held/{held}/consume?client_ref=held-1"
        original = self.request("POST", url)
        self.assertEqual(self.request("POST", url)["item"]["payload"], original["item"]["payload"])
        self.request("POST", f"/api/held/{held}/consume?client_ref=held-2", status=409)
        ack = f"/api/held/{held}/ack?client_ref=held-1"
        self.request("POST", ack)
        self.request("POST", ack)
        self.assertFalse(any(x["id"] == held for x in self.request("GET", "/api/held")["items"]))

    def test_08_backup_rotation_and_partial_restore(self):
        backup_dir = self.root / "backups"
        backup_dir.mkdir(exist_ok=True)
        for i in range(10):
            (backup_dir / f"pos2-pre-wipe-202501{i + 1:02d}-000000.db").touch()
        self.assertTrue(Path(self.main._snapshot_db("pre-restore")).is_file())
        self.assertEqual(len(list(backup_dir.glob("*.db"))), 10)
        backup = self.request("GET", "/api/export/backup.json")
        backup["tables"].pop("sales")
        self.request("POST", "/api/admin/restore", {"backup": backup, "pin": "928431"}, status=400)

    def test_09_phone_and_cost_access(self):
        product = self.product("Receipt details")
        sale = self.post("/api/sales", items=[{"product_id": product, "qty": 1}],
                         method="CASH", customer_phone="0123000000")["id"]
        detail = self.request("GET", f"/api/sales/{sale}", headers=self.staff)
        self.assertEqual(detail["sale"]["customer_phone"], "0123000000")
        self.assertNotIn("unit_cost_cents", detail["items"][0])

    def test_10_product_csv_roundtrip(self):
        from import_parse import parse_product_file
        product = self.post("/api/products", name="CSV fixture", price_cents=1010,
                            cost_cents=500, stock_qty=7, barcode="036000291452")["id"]
        response = self.client.get("/api/export/products.csv", headers=self.admin)
        response.raise_for_status()
        parsed = parse_product_file(response.content, "products.csv")
        expected = self.find_product(product)
        imported = next(p for p in parsed["rows"] if p["name"] == expected["name"])
        for col in ("price_cents", "cost_cents", "stock_qty", "barcode"):
            self.assertEqual(imported[col], expected[col])

    def test_11_monthly_margin_omits_uncovered_order_discount(self):
        from unittest.mock import patch
        known = self.product("Known cost", price=10000, cost=6000)
        unknown = self.product("Unknown cost", price=10000, cost=0)
        with patch.object(self.main, "now_iso", return_value="2025-02-10T12:00:00+08:00"):
            self.post("/api/sales", items=[{"product_id": known, "qty": 1}], method="CASH")
            self.post("/api/sales", items=[{"product_id": unknown, "qty": 1}],
                      method="CASH", discount_cents=2000)
        report = self.request("GET", "/api/reports/monthly?month=2025-02")
        self.assertEqual(report["margin"], {"profit_cents": 4000, "covered_cents": 10000})

    def test_12_cursor_replays_after_listener_disconnect(self):
        self.create_ledger()
        async def check():
            await self.main._poll_payments()
            self.write_payment("offline-payment")
            await self.main._poll_payments()
            events = []
            class Listener:
                async def send_json(self, event):
                    events.append(event)
            peer = Listener()
            self.main._ws_clients.add(peer)
            try:
                await self.main._poll_payments()
                await self.main._poll_payments()
            finally:
                self.main._ws_clients.discard(peer)
            self.assertEqual([e["payment"]["ref_no"] for e in events], ["offline-payment"])
        asyncio.run(check())

    def test_13_training_einvoice_visibility(self):
        product = self.product("Training e-invoice")
        self.post("/api/settings", settings={"training_mode": "1"})
        try:
            sale = self.post("/api/sales", items=[{"product_id": product, "qty": 1}], method="CASH")["id"]
            listed = self.request("GET", "/api/einvoice-status?environment=production")
            self.assertFalse(any(x["id"] == sale for x in listed["items"]))
        finally:
            self.post("/api/settings", settings={"training_mode": "0"})

    def test_14_manual_payment_blocks_duplicate_after_bank_sync(self):
        product = self.product("Manual payment")
        body = dict(items=[{"product_id": product, "qty": 1}], method="DUITNOW", paid_cents=1000)
        self.request("POST", "/api/sales", dict(body, bank_manual=True), status=400)
        sale = self.post("/api/sales", **body, bank_ref="manual-sync-14",
                         bank_manual=True, client_ref="manual-14")
        self.assertEqual(self.request("GET", f"/api/sales/{sale['id']}")["sale"]["bank_ref"],
                         "MANUAL-SYNC-14")
        self.create_ledger()
        self.write_payment("manual-sync-14")
        self.assertFalse(self.post("/api/payments/claim", ref_no=" MANUAL-SYNC-14 ",
                                   amount_cents=1000)["claimed"])
        self.request("POST", "/api/sales", dict(body, bank_ref="Manual-sync-14"), status=409)
        self.assertEqual(self.find_product(product)["stock_qty"], 9)

    def test_15_invalid_bank_date_does_not_block_queue_or_export(self):
        self.create_ledger()
        asyncio.run(self.main._poll_payments())
        with sqlite3.connect(self.main.PAYMENTS_DB) as ledger:
            ledger.executemany(
                "INSERT INTO payments(ref_no,amount_cents,recorded_at) VALUES(?,?,?)",
                [("date-invalid-15", 1000, "unknown"),
                 ("date-valid-15", 1200, "2025-02-10T04:00:00+00:00")])
        events = []

        class Listener:
            async def send_json(self, event):
                events.append(event["payment"])

        peer = Listener()
        self.main._ws_clients.add(peer)
        try:
            asyncio.run(self.main._poll_payments())
            asyncio.run(self.main._poll_payments())
        finally:
            self.main._ws_clients.discard(peer)
        self.assertEqual([e["ref_no"] for e in events[-2:]], ["date-invalid-15", "date-valid-15"])
        self.assertIsNone(events[-2]["time_kl"])
        self.assertEqual(events[-1]["time_kl"], "2025-02-10 12:00:00")
        self.assertTrue(self.request("GET", "/api/payments")["ok"])
        response = self.client.get("/api/export/payments.csv", headers=self.admin)
        response.raise_for_status()
        rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
        invalid = next(r for r in rows if r["ref_no"] == "date-invalid-15")
        self.assertEqual(invalid["time_kl"], "")

    def test_16_held_create_retry_returns_original_order(self):
        product = self.product("Hold once")
        payload = {"items": [{"product_id": product, "qty": 1}]}
        first = self.post("/api/held", payload=payload, client_ref="hold-create-16")
        retry = self.post("/api/held", payload=payload, client_ref="hold-create-16")
        self.assertEqual(first["id"], retry["id"])
        self.assertTrue(retry["duplicate"])

    def test_17_sales_csv_original_and_cumulative_paid(self):
        from unittest.mock import patch
        product = self.product("Credit export")
        customer = self.post("/api/customers", name="Export test")["id"]
        with patch.object(self.main, "now_iso", return_value="2025-03-10T12:00:00+08:00"):
            sale = self.post("/api/sales", items=[{"product_id": product, "qty": 1}],
                             customer_id=customer, method="CREDIT", paid_cents=200)["id"]
        with patch.object(self.main, "now_iso", return_value="2025-03-11T12:00:00+08:00"):
            self.post(f"/api/credit/{sale}/repay", amount_cents=300, method="CASH")
        response = self.client.get("/api/export/sales.csv", headers=self.admin,
                                   params={"date_from": "2025-03-10", "date_to": "2025-03-10"})
        response.raise_for_status()
        row, = csv.DictReader(io.StringIO(response.content.decode("utf-8-sig")))
        self.assertEqual((row["paid_rm"], row["repaid_to_date_rm"], row["paid_to_date_rm"]),
                         ("2.00", "3.00", "5.00"))

    def test_18_stock_zero_blocks_old_purchase_reversal(self):
        product = self.product("Stock zero test", stock=0)
        purchase = self.post("/api/purchases", items=[dict(product_id=product, qty=3, cost_cents=100)])
        self.post("/api/admin/wipe", categories=["stock_zero"], pin="928431")
        self.request("POST", f"/api/purchases/{purchase['id']}/reverse", {}, status=400)
        self.assertEqual(self.find_product(product)["stock_qty"], 0)

    def create_ledger(self):
        with sqlite3.connect(self.main.PAYMENTS_DB) as ledger:
            ledger.execute("CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY,"
                           " ref_no TEXT,amount_cents INTEGER,recorded_at TEXT)")

    def write_payment(self, ref):
        with sqlite3.connect(self.main.PAYMENTS_DB) as ledger:
            ledger.execute("INSERT INTO payments(ref_no,amount_cents,recorded_at) VALUES(?,?,?)",
                           (ref, 1000, "2025-02-10T04:00:00+00:00"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
