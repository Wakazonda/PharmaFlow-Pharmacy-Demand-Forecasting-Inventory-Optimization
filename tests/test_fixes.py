import os
import sys
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(ROOT_DIR, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)


class FakeQuery:
    def __init__(self, table_name, tables):
        self.table_name = table_name
        self.tables = tables
        self._filters = []
        self._order = None
        self._limit = None
        self._update_data = None
        self._insert_data = None

    def select(self, *args, **kwargs):
        return self

    def eq(self, col, val):
        self._filters.append(("eq", col, val))
        return self

    def ilike(self, col, pattern):
        self._filters.append(("ilike", col, pattern))
        return self

    def gt(self, col, val):
        self._filters.append(("gt", col, val))
        return self

    def gte(self, col, val):
        self._filters.append(("gte", col, val))
        return self

    def order(self, col, desc=False):
        self._order = (col, desc)
        return self

    def limit(self, n):
        self._limit = n
        return self

    def update(self, data):
        self._update_data = data
        return self

    def insert(self, data):
        self._insert_data = data
        return self

    def _matches(self, row):
        for op, col, val in self._filters:
            row_val = row.get(col)
            if op == "eq" and row_val != val:
                return False
            if op == "ilike":
                needle = val.strip("%").lower()
                if needle not in str(row_val or "").lower():
                    return False
            if op == "gt":
                if row_val is None or row_val <= val:
                    return False
            if op == "gte":
                if row_val is None or str(row_val) < str(val):
                    return False
        return True

    def execute(self):
        rows = self.tables[self.table_name]
        if self._insert_data is not None:
            payload = self._insert_data if isinstance(self._insert_data, list) else [self._insert_data]
            rows.extend(payload)
            return SimpleNamespace(data=payload)

        matched = [r for r in rows if self._matches(r)]

        if self._update_data is not None:
            for r in matched:
                r.update(self._update_data)
            return SimpleNamespace(data=matched)

        if self._order:
            col, desc = self._order
            matched = sorted(matched, key=lambda r: r.get(col) or "", reverse=desc)
        if self._limit is not None:
            matched = matched[: self._limit]

        return SimpleNamespace(data=matched)


class FakeDB:
    def __init__(self, tables):
        self.tables = tables

    def table(self, name):
        return FakeQuery(name, self.tables)


class TestPharmaFlowFixes(unittest.TestCase):
    def setUp(self):
        today = datetime.now().date()
        self.yesterday = (today - timedelta(days=1)).isoformat()
        self.in_5_days = (today + timedelta(days=5)).isoformat()
        self.in_30_days = (today + timedelta(days=30)).isoformat()

        self.tables = {
            "products": [
                {
                    "id": "prod-1",
                    "name": "Dolo 650 (Paracetamol)",
                    "category": "Fever",
                    "base_price": 30.0,
                    "requires_prescription": False,
                },
                {
                    "id": "prod-2",
                    "name": "Crocin Advance",
                    "category": "Fever",
                    "requires_prescription": False,
                },
            ],
            "batches": [
                {
                    "id": "b-exp",
                    "product_id": "prod-1",
                    "internal_batch_code": "DOLO-EXP-001",
                    "expiry_date": self.yesterday,
                    "quantity_remaining": 50,
                },
                {
                    "id": "b-soon",
                    "product_id": "prod-1",
                    "internal_batch_code": "DOLO-SOON-002",
                    "expiry_date": self.in_5_days,
                    "quantity_remaining": 4,
                },
                {
                    "id": "b-later",
                    "product_id": "prod-1",
                    "internal_batch_code": "DOLO-LATER-003",
                    "expiry_date": self.in_30_days,
                    "quantity_remaining": 10,
                },
                {
                    "id": "b-crocin",
                    "product_id": "prod-2",
                    "internal_batch_code": "CROCI-001",
                    "expiry_date": self.in_30_days,
                    "quantity_remaining": 10,
                },
            ],
            "transactions": [
                {
                    "id": "t-hist",
                    "product_id": "prod-2",
                    "batch_id": "b-crocin",
                    "quantity": 2,
                    "unit_price": 20.0,
                    "total_amount": 40.0,
                    "transaction_date": "2026-01-01T10:00:00",
                }
            ],
        }
        self.fake_db = FakeDB(self.tables)

    def test_fefo_skips_expired_batches_and_excludes_from_stock(self):
        import inventory_manager

        with patch.object(inventory_manager, "db", self.fake_db):
            im = inventory_manager.InventoryManager()
            total_stock = im.get_total_stock("Dolo 650")
            self.assertEqual(total_stock, 14)

            rec = im.get_batch_to_sell("Dolo 650", 3)
            self.assertIsInstance(rec, dict)
            self.assertEqual(rec["Sell_From_Batch"], "DOLO-SOON-002")
            self.assertEqual(len(rec["Batch_Allocations"]), 1)

    def test_multi_batch_allocation_and_sale_succeeds(self):
        import inventory_manager
        import pos_system

        with patch.object(inventory_manager, "db", self.fake_db), patch.object(pos_system, "db", self.fake_db):
            im = inventory_manager.InventoryManager()
            pos = pos_system.POS_System()

            rec = im.get_batch_to_sell("Dolo 650", 7)
            self.assertIsInstance(rec, dict)
            self.assertEqual(
                [(a["batch_code"], a["qty"]) for a in rec["Batch_Allocations"]],
                [("DOLO-SOON-002", 4), ("DOLO-LATER-003", 3)],
            )

            ok, msg = pos.process_multi_batch_sale("9876543210", rec["Batch_Allocations"])
            self.assertTrue(ok, msg)
            self.assertEqual(self.tables["batches"][1]["quantity_remaining"], 0)
            self.assertEqual(self.tables["batches"][2]["quantity_remaining"], 7)
            # Check revenue saved on both new transactions
            new_txns = self.tables["transactions"][1:]
            self.assertEqual(len(new_txns), 2)
            self.assertEqual(new_txns[0]["unit_price"], 30.0)
            self.assertEqual(new_txns[0]["total_amount"], 120.0)
            self.assertEqual(new_txns[1]["unit_price"], 30.0)
            self.assertEqual(new_txns[1]["total_amount"], 90.0)

    def test_single_batch_sale_returns_false_on_insufficient_or_expired_stock(self):
        import pos_system

        with patch.object(pos_system, "db", self.fake_db):
            pos = pos_system.POS_System()

            ok_short, _ = pos.process_sale("9876543210", "prod-1", "DOLO-SOON-002", 10)
            self.assertFalse(ok_short)

            ok_exp, _ = pos.process_sale("9876543210", "prod-1", "DOLO-EXP-001", 1)
            self.assertFalse(ok_exp)

    def test_price_fallback_when_product_has_no_base_price(self):
        import pos_system

        with patch.object(pos_system, "db", self.fake_db):
            pos = pos_system.POS_System()
            ok, msg = pos.process_sale("9876543210", "prod-2", "CROCI-001", 3)
            self.assertTrue(ok, msg)
            last_txn = self.tables["transactions"][-1]
            self.assertEqual(last_txn["unit_price"], 20.0)
            self.assertEqual(last_txn["total_amount"], 60.0)

    def test_forecasting_uses_out_of_sample_holdout(self):
        import forecasting_engine

        # Build 36 months of noisy sales so in-sample overfits more than out-of-sample
        dates = pd.date_range("2023-01-01", periods=36, freq="MS", tz="UTC")
        rng = np.random.default_rng(42)
        df = pd.DataFrame(
            {
                "Date": dates,
                "Qty_Sold": rng.integers(20, 120, size=36),
                "Product_Name": ["Dolo 650 (Paracetamol)"] * 36,
            }
        )

        fe = forecasting_engine.ForecastingEngine.__new__(forecasting_engine.ForecastingEngine)
        fe.df = df

        forecast_df, avg_sales, acc = fe.predict_demand("Dolo 650 (Paracetamol)", months_ahead=3)
        self.assertIsNotNone(forecast_df)
        self.assertEqual(len(forecast_df), 3)
        # With random data on a 20% holdout, accuracy should not be near-100% overfitted
        self.assertLess(acc, 95.0)


if __name__ == "__main__":
    unittest.main()
