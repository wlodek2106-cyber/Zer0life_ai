"""Principal refunds on synthetic SQLite databases only; no chain or bot calls."""
import os
import json
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from flask import Flask
import wallet_service as service
import farming_retirement as retirement
from test_merchant_payments import TOKEN, init_data


class FarmingRetirement(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = os.path.join(self.folder.name, "wallet_ledger.sqlite3")
        service._init_db(self.path)
        with service._connect(self.path) as db:
            for user in ("200", "201", "202"):
                service._ensure_account(db, user)
                service._ledger_entry(db, user, "test_seed", 10000_000000, "seed:" + user)
                db.execute("UPDATE wallet_accounts SET sol_lamports=2000000000 WHERE telegram_id=?", (user,))
            db.execute("UPDATE wallet_accounts SET referred_by='202' WHERE telegram_id='200'")

    def seed(self, farm_id, user="200", asset="zrl", amount=1000_000000, status="active"):
        now = int(time.time())
        with service._connect(self.path) as db:
            if asset == "zrl":
                service._ledger_entry(db, user, "farm_lock", -amount, "farm-lock:" + farm_id)
            else:
                db.execute("UPDATE wallet_accounts SET sol_lamports=sol_lamports-? WHERE telegram_id=?", (amount, user))
            db.execute("""INSERT INTO wallet_farms
                (farm_id,telegram_id,asset,principal_units,principal_lamports,daily_rate,
                 start_time,end_time,claimed_units,status) VALUES(?,?,?,?,?,.01,?,?,123,?)""",
                (farm_id, user, asset, amount if asset == "zrl" else 0,
                 amount if asset == "sol" else 0, now - 86400, now + 300*86400, status))

    def run_retirement(self):
        retirement.retire_farming(self.path, service._connect, service._ledger_entry)

    def balances(self):
        with service._connect(self.path) as db:
            return {row["telegram_id"]: (service._balance_units(db, row["telegram_id"]), row["sol_lamports"])
                    for row in db.execute("SELECT * FROM wallet_accounts")}

    def test_refunds_all_players_without_login_and_keeps_history_without_rewards(self):
        self.seed("a")
        self.seed("b", user="201", amount=123_456789)
        self.seed("c", asset="sol", amount=123456789)
        self.run_retirement()
        self.assertEqual(self.balances(), {user: (10000_000000, 2000000000) for user in ("200", "201", "202")})
        with service._connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wallet_farms WHERE status='retired'").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wallet_ledger WHERE source LIKE 'affiliate_%'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wallet_ledger WHERE source='farm_yield'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT SUM(claimed_units) FROM wallet_farms").fetchone()[0], 369)
            state = retirement.retirement_state(db, "200", service.ZRL_SCALE)
            self.assertEqual(state["returnedZrl"], 1000)
            self.assertEqual(state["returnedSol"], .123456789)
            self.assertEqual(state["closedCount"], 2)
            self.assertFalse(state["enabled"])
            self.assertIsInstance(state["retiredAt"], int)
        backups = os.listdir(os.path.join(self.folder.name, "farming-retirement-backups"))
        self.assertEqual(len(backups), 1)
        with sqlite3.connect(os.path.join(self.folder.name, "farming-retirement-backups", backups[0])) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wallet_farms WHERE status='active'").fetchone()[0], 3)

    def test_restarts_and_simultaneous_startups_cannot_credit_twice(self):
        self.seed("a")
        self.seed("b", asset="sol", amount=100000001)
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: self.run_retirement(), range(2)))
        before = self.balances()
        self.run_retirement()
        self.assertEqual(self.balances(), before)
        with service._connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wallet_farming_retirement").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wallet_ledger WHERE source='farm_principal_return'").fetchone()[0], 1)

    def test_completed_stakes_are_not_returned_again_and_prior_yield_is_unchanged(self):
        self.seed("completed", status="completed")
        with service._connect(self.path) as db:
            service._ledger_entry(db, "200", "farm_principal_return", 1000_000000, "farm-return:completed")
            service._ledger_entry(db, "200", "farm_yield", 100_000000, "old-yield")
        before = self.balances()
        self.run_retirement()
        self.assertEqual(self.balances(), before)
        with service._connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wallet_farming_retirement").fetchone()[0], 0)

    def test_previously_returned_active_row_is_closed_without_another_credit(self):
        self.seed("a")
        with service._connect(self.path) as db:
            service._ledger_entry(db, "200", "farm_principal_return", 1000_000000, "farm-return:a")
        before = self.balances()
        self.run_retirement()
        self.assertEqual(self.balances(), before)
        with service._connect(self.path) as db:
            self.assertEqual(db.execute("SELECT credited_now FROM wallet_farming_retirement").fetchone()[0], 0)

    def test_failure_midway_rolls_back_every_players_refund(self):
        self.seed("a")
        self.seed("z-invalid", user="201")
        with service._connect(self.path) as db:
            db.execute("DELETE FROM wallet_ledger WHERE event_id='farm-lock:z-invalid'")
        before = self.balances()
        with self.assertRaisesRegex(ValueError, "original debit"):
            self.run_retirement()
        self.assertEqual(self.balances(), before)
        with service._connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wallet_farms WHERE status='active'").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wallet_ledger WHERE source='farm_principal_return'").fetchone()[0], 0)

    def test_backup_failure_cannot_credit_or_close_a_stake(self):
        self.seed("a")
        before = self.balances()
        with patch.object(retirement, "_backup", side_effect=OSError("synthetic disk full")):
            with self.assertRaises(OSError):
                self.run_retirement()
        self.assertEqual(self.balances(), before)
        with service._connect(self.path) as db:
            self.assertEqual(db.execute("SELECT status FROM wallet_farms").fetchone()[0], "active")

    def test_tiny_legacy_inputs_rounded_to_zero_close_without_stalling_other_refunds(self):
        self.seed("tiny", amount=0)
        self.seed("normal", user="201")
        self.run_retirement()
        self.assertEqual(self.balances()["201"][0], 10000_000000)
        with service._connect(self.path) as db:
            self.assertEqual(db.execute("SELECT status FROM wallet_farms WHERE farm_id='tiny'").fetchone()[0], "retired")

    def test_corrupt_return_event_cannot_double_credit_or_close_positions(self):
        self.seed("a")
        with service._connect(self.path) as db:
            service._ledger_entry(db, "201", "unexpected", 1, "farm-return:a")
        before = self.balances()
        with self.assertRaisesRegex(ValueError, "conflicts"):
            self.run_retirement()
        self.assertEqual(self.balances(), before)

    def test_old_worker_cannot_commit_new_locks_or_reopen_closed_positions(self):
        self.seed("a")
        self.run_retirement()
        before = self.balances()
        with self.assertRaises(sqlite3.IntegrityError):
            with service._connect(self.path) as db:
                db.execute("BEGIN IMMEDIATE")
                service._ledger_entry(db, "200", "farm_lock", -10, "late-lock")
                db.execute("""INSERT INTO wallet_farms
                    (farm_id,telegram_id,asset,principal_units,daily_rate,start_time,end_time)
                    VALUES('late','200','zrl',10,.01,1,2)""")
                db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            with service._connect(self.path) as db:
                db.execute("UPDATE wallet_farms SET status='active' WHERE farm_id='a'")
        self.assertEqual(self.balances(), before)

    def test_cached_client_routes_are_closed_and_receipts_are_owner_scoped(self):
        self.seed("a")
        app = Flask(__name__)
        with patch.dict(os.environ, {"BOT_TOKEN": TOKEN}):
            service.register_wallet_routes(app, self.folder.name)
            client = app.test_client()
            for route in ("/wallet/farms/open", "/wallet/farms/claim"):
                self.assertEqual(client.post(route, json={}).status_code, 401)
                response = client.post(route, json={"initData": init_data("200"), "amount": 1, "asset": "zrl", "months": 1})
                self.assertEqual(response.status_code, 410)
                self.assertEqual(response.headers["X-Zer0Life-Farming"], retirement.RELEASE)
            first = client.post("/wallet/state", json={"initData": init_data("200"), "telegramId": "201"})
            other = client.post("/wallet/state", json={"initData": init_data("201")})
            self.assertEqual(first.status_code, 200, first.json)
            self.assertEqual(first.json["farmingRetirement"]["returnedZrl"], 1000)
            self.assertEqual(other.json["farmingRetirement"]["returnedZrl"], 0)
            self.assertEqual(first.json["farms"], [])
            self.assertEqual(first.json["availableZrl"], 10000)
        self.assertEqual(self.balances()["200"], (10000_000000, 2000000000))

    def test_historical_yield_stops_at_shutdown_but_principal_still_requires_review(self):
        from legacy_farm_settlement import init_settlement, quote_farms
        self.run_retirement()
        with service._connect(self.path) as db:
            db.execute("""CREATE TABLE wallet_legacy_farm_returns (
                telegram_id TEXT,farm_id TEXT,request_id TEXT,asset TEXT,
                principal_units INTEGER,returned_at INTEGER,PRIMARY KEY(telegram_id,farm_id))""")
            init_settlement(db)
            closed = db.execute("SELECT retired_at FROM wallet_farming_shutdown").fetchone()[0] * 1000
            farm = {"id": "unverified-device", "asset": "zrl", "units": 1000_000000,
                    "dailyRate": ".01", "claimedZrlUnits": 0,
                    "startTime": closed - 86400000, "endTime": closed + 30*86400000}
            before = service._balance_units(db, "200")
            result = quote_farms(db, "200", [farm], closed + 20*86400000, service.ZRL_SCALE)[0]
            self.assertEqual(result["cutoffMs"], closed)
            self.assertEqual(result["yieldOwed"], 10_000000)
            self.assertEqual(result["principalOwed"], 1000_000000)
            self.assertEqual(service._balance_units(db, "200"), before)

    def seed_archive(self, status="approved", credited=0, original_amount=500_000000):
        from legacy_farm_settlement import init_settlement
        with service._connect(self.path) as db:
            db.execute("""CREATE TABLE wallet_legacy_farm_returns (
                telegram_id TEXT,farm_id TEXT,request_id TEXT,asset TEXT,
                principal_units INTEGER,returned_at INTEGER,PRIMARY KEY(telegram_id,farm_id))""")
            db.execute("""CREATE TABLE wallet_recovery_requests (
                request_id TEXT PRIMARY KEY,telegram_id TEXT,status TEXT,snapshot_json TEXT)""")
            init_settlement(db)
            snapshot = {"farms": [{"id": "archive", "asset": "zrl", "units": original_amount}]}
            db.execute("INSERT INTO wallet_recovery_requests VALUES('request','200',?,?)",
                       (status, json.dumps(snapshot)))
            db.execute("""INSERT INTO wallet_legacy_farm_returns
                (telegram_id,farm_id,request_id,asset,principal_units,returned_at,
                 principal_credited_units,yield_credited_units,yield_reviewed,closed_at_ms)
                VALUES('200','archive','request','zrl',500000000,1,?,12345,0,1000)""", (credited,))

    def test_only_missing_approved_archive_principal_is_returned_once(self):
        self.seed_archive(credited=100_000000)
        before = self.balances()["200"][0]
        self.run_retirement()
        self.run_retirement()
        self.assertEqual(self.balances()["200"][0], before + 400_000000)
        with service._connect(self.path) as db:
            row = db.execute("SELECT * FROM wallet_legacy_farm_returns").fetchone()
            self.assertEqual(row["principal_credited_units"], 500_000000)
            self.assertEqual(row["yield_credited_units"], 12345)
            self.assertEqual(row["closed_at_ms"], 1000)
            self.assertEqual(row["yield_reviewed"], 0)

    def test_pending_archive_is_not_treated_as_an_approved_deposit(self):
        self.seed_archive(status="pending")
        before = self.balances()
        self.run_retirement()
        self.assertEqual(self.balances(), before)
        with service._connect(self.path) as db:
            self.assertEqual(db.execute("SELECT principal_credited_units FROM wallet_legacy_farm_returns").fetchone()[0], 0)

    def test_corrupt_approved_archive_rolls_back_verified_refunds_too(self):
        self.seed_archive(original_amount=999_000000)
        self.seed("a")
        before = self.balances()
        with self.assertRaisesRegex(ValueError, "approved archive principal"):
            self.run_retirement()
        self.assertEqual(self.balances(), before)

    def test_admin_totals_are_not_exposed_to_another_player(self):
        self.seed("a")
        app = Flask(__name__)
        with patch.dict(os.environ, {"BOT_TOKEN": TOKEN}):
            service.register_wallet_routes(app, self.folder.name, admin_telegram_id="200")
            client = app.test_client()
            owner = client.post("/wallet/state", json={"initData": init_data("200")}).json
            player = client.post("/wallet/state", json={"initData": init_data("201"), "telegramId": "200"}).json
            self.assertEqual(owner["farmingRetirement"]["adminReport"]["creditedZrl"], 1000)
            self.assertNotIn("adminReport", player["farmingRetirement"])


if __name__ == "__main__":
    unittest.main()
