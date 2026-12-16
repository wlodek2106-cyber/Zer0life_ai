"""Marathon prize allocation and wallet credits use synthetic local data only."""
import os
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask

import marathon_prizes
import wallet_service as service
from test_merchant_payments import TOKEN, init_data


def participant(telegram_id, distance, name=None):
    return {
        "telegramId": str(telegram_id),
        "name": name or f"Runner {telegram_id}",
        "competitionDistanceKm": distance,
    }


class MarathonPrizeCalculationTests(unittest.TestCase):
    def test_roster_uses_only_saved_days_inside_the_selected_utc_period(self):
        stats = {
            "100": {
                "name": "Runner",
                "distance": 999,
                "dailyDistances": {
                    "2026-11-06": 7,
                    "2026-11-07": 1.25,
                    "2026-12-06": 2.5,
                    "2026-12-07": 8,
                },
            },
            "200": {"name": "No run", "dailyDistances": {}},
        }

        roster = marathon_prizes.roster_for_period(
            stats, marathon_prizes.START_DATE, marathon_prizes.END_DATE
        )

        self.assertEqual(
            {row["telegramId"]: row["competitionDistanceKm"] for row in roster},
            {"100": 3.75, "200": 0},
        )

    def test_roster_rejects_corrupt_in_period_distance(self):
        with self.assertRaisesRegex(ValueError, "invalid distance"):
            marathon_prizes.roster_for_period(
                {
                    "100": {
                        "dailyDistances": {"2026-11-07": float("inf")},
                    }
                },
                marathon_prizes.START_DATE,
                marathon_prizes.END_DATE,
            )

    def test_fixed_prizes_follow_marathon_distance_and_shared_pool_includes_zeroes(self):
        roster = [
            participant(1, 12),
            participant(2, 10),
            participant(3, 10),
            participant(4, 9),
            participant(5, 8),
            participant(6, 0),
        ]

        result = marathon_prizes.calculate_marathon_prizes(roster)
        by_id = {row["telegramId"]: row for row in result["payouts"]}

        self.assertEqual(by_id["1"]["fixedPrizeUnits"], 1_000_000 * marathon_prizes.ZRL_SCALE)
        self.assertEqual(by_id["2"]["rankStart"], 2)
        self.assertEqual(by_id["2"]["rankEnd"], 3)
        self.assertEqual(by_id["2"]["fixedPrizeUnits"], 375_000 * marathon_prizes.ZRL_SCALE)
        self.assertEqual(by_id["3"]["fixedPrizeUnits"], 375_000 * marathon_prizes.ZRL_SCALE)
        self.assertEqual(by_id["4"]["fixedPrizeUnits"], 200_000 * marathon_prizes.ZRL_SCALE)
        self.assertEqual(by_id["5"]["fixedPrizeUnits"], 150_000 * marathon_prizes.ZRL_SCALE)
        self.assertEqual(by_id["6"]["fixedPrizeUnits"], 0)
        self.assertEqual(
            sum(row["reallocatedFixedPrizeUnits"] for row in result["payouts"]),
            0,
        )
        self.assertEqual(
            sum(row["sharedPrizeUnits"] for row in result["payouts"]),
            marathon_prizes.SHARED_POOL_ZRL * marathon_prizes.ZRL_SCALE,
        )
        self.assertEqual(result["totalPrizeUnits"], marathon_prizes.PRIZE_POOL_ZRL * marathon_prizes.ZRL_SCALE)

    def test_shared_pool_rounding_is_exact_and_deterministic(self):
        roster = [participant(30, 1), participant(10, 2), participant(20, 0)]
        first = marathon_prizes.calculate_marathon_prizes(roster)
        second = marathon_prizes.calculate_marathon_prizes(list(reversed(roster)))

        self.assertEqual(first, second)
        self.assertEqual(
            sum(row["sharedPrizeUnits"] for row in first["payouts"]),
            2_900_000 * marathon_prizes.ZRL_SCALE,
        )
        self.assertEqual(
            [row["telegramId"] for row in first["payouts"]],
            ["10", "30", "20"],
        )

    def test_unused_fixed_prizes_are_split_among_positive_distance_runners(self):
        result = marathon_prizes.calculate_marathon_prizes([
            participant(10, 5),
            participant(20, 0),
        ])

        by_id = {row["telegramId"]: row for row in result["payouts"]}
        self.assertEqual(result["unallocatedFixedPrizeUnits"], 0)
        self.assertEqual(
            by_id["10"]["reallocatedFixedPrizeUnits"],
            1_100_000 * marathon_prizes.ZRL_SCALE,
        )
        self.assertEqual(by_id["20"]["fixedPrizeUnits"], 0)
        self.assertEqual(by_id["20"]["reallocatedFixedPrizeUnits"], 0)
        self.assertEqual(
            result["totalPrizeUnits"],
            marathon_prizes.PRIZE_POOL_ZRL * marathon_prizes.ZRL_SCALE,
        )

    def test_reallocation_rounding_is_exact_and_excludes_zero_distance_accounts(self):
        result = marathon_prizes.calculate_marathon_prizes([
            participant(30, 3),
            participant(10, 2),
            participant(20, 1),
            participant(5, 0),
        ])
        by_id = {row["telegramId"]: row for row in result["payouts"]}
        expected_total = 350_000 * marathon_prizes.ZRL_SCALE

        self.assertEqual(result["unallocatedFixedPrizeUnits"], 0)
        self.assertEqual(result["reallocatedFixedPrizeUnits"], expected_total)
        self.assertEqual(
            by_id["10"]["reallocatedFixedPrizeUnits"],
            116_666_666_667,
        )
        self.assertEqual(
            by_id["20"]["reallocatedFixedPrizeUnits"],
            116_666_666_667,
        )
        self.assertEqual(
            by_id["30"]["reallocatedFixedPrizeUnits"],
            116_666_666_666,
        )
        self.assertEqual(by_id["5"]["reallocatedFixedPrizeUnits"], 0)

    def test_fixed_pool_stays_locked_when_no_runner_has_positive_distance(self):
        result = marathon_prizes.calculate_marathon_prizes([
            participant(10, 0),
            participant(20, 0),
        ])

        self.assertEqual(
            result["unallocatedFixedPrizeUnits"],
            2_100_000 * marathon_prizes.ZRL_SCALE,
        )
        self.assertEqual(result["reallocatedFixedPrizeUnits"], 0)
        self.assertEqual(
            result["totalPrizeUnits"],
            2_900_000 * marathon_prizes.ZRL_SCALE,
        )

    def test_invalid_or_duplicate_accounts_and_distances_fail_closed(self):
        for roster in (
            [participant(1, 1), participant(1, 2)],
            [participant("bad-id", 1)],
            [participant(1, float("nan"))],
            [participant(1, -1)],
        ):
            with self.subTest(roster=roster), self.assertRaises(ValueError):
                marathon_prizes.calculate_marathon_prizes(roster)


class MarathonPayoutRouteTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.roster = [
            participant(1001, 12),
            participant(1002, 10),
            participant(1003, 10),
            participant(1004, 9),
            participant(1005, 8),
            participant(1006, 0),
        ]
        self.provider_calls = []
        self.app = Flask(__name__)
        self.app.testing = True
        self.client = self.app.test_client()
        self.environment = patch.dict(os.environ, {"BOT_TOKEN": TOKEN})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        service.register_wallet_routes(
            self.app,
            self.folder.name,
            admin_telegram_id="428821665",
            marathon_roster_provider=self.provide_roster,
        )
        self.db_path = os.path.join(self.folder.name, "wallet_ledger.sqlite3")

    def provide_roster(self, start_date, end_date):
        self.provider_calls.append((start_date, end_date))
        return self.roster

    def post(self, route, body=None, user="428821665"):
        return self.client.post(
            route,
            json={"initData": init_data(user), **(body or {})},
        )

    def preview(self):
        return self.post(
            "/wallet/admin/marathon-payout-preview",
            {"competitionId": marathon_prizes.COMPETITION_ID},
        )

    def confirm(self, preview_id, **extra):
        return self.post(
            "/wallet/admin/marathon-payout",
            {
                "competitionId": marathon_prizes.COMPETITION_ID,
                "previewId": preview_id,
                "confirm": True,
                **extra,
            },
        )

    def test_preview_is_admin_only_and_does_not_credit(self):
        response = self.preview()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Zer0Life-Marathon-Payout"], "server-preview-v1")
        self.assertTrue(response.json["dryRun"])
        self.assertEqual(response.json["participantCount"], len(self.roster))
        self.assertEqual(response.json["totalZrl"], 5_000_000)
        self.assertEqual(response.json["startDate"], marathon_prizes.START_DATE)
        self.assertEqual(response.json["endDate"], marathon_prizes.END_DATE)
        self.assertEqual(
            self.provider_calls[-1],
            (marathon_prizes.START_DATE, marathon_prizes.END_DATE),
        )
        with service._connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wallet_ledger").fetchone()[0], 0)

        denied = self.post(
            "/wallet/admin/marathon-payout-preview",
            {"competitionId": marathon_prizes.COMPETITION_ID},
            user="1001",
        )
        self.assertEqual(denied.status_code, 403)

    def test_client_cannot_supply_its_own_rank_or_amounts(self):
        response = self.post(
            "/wallet/admin/marathon-payout",
            {
                "competitionId": marathon_prizes.COMPETITION_ID,
                "payouts": [{"telegramId": "1001", "rank": 1, "amount": 999_999_999}],
                "dryRun": False,
            },
        )

        self.assertEqual(response.status_code, 400)
        with service._connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wallet_ledger").fetchone()[0], 0)

    def test_confirmation_credits_exact_preview_and_repeat_cannot_duplicate(self):
        preview = self.preview()
        preview_id = preview.json["previewId"]
        self.assertTrue(preview_id)
        with service._connect(self.db_path) as db:
            self.assertEqual(service._balance_units(db, "1001"), 0)

        paid = self.confirm(preview_id)
        self.assertEqual(paid.status_code, 200)
        self.assertFalse(paid.json["alreadyCredited"])
        self.assertEqual(paid.json["totalZrl"], 5_000_000)
        with service._connect(self.db_path) as db:
            self.assertEqual(
                sum(row["delta_units"] for row in db.execute("SELECT delta_units FROM wallet_ledger")),
                5_000_000 * service.ZRL_SCALE,
            )
        for item in paid.json["payouts"]:
            with service._connect(self.db_path) as db:
                self.assertEqual(
                    service._balance_units(db, item["telegramId"]),
                    round(item["totalZrl"] * service.ZRL_SCALE),
                )

        fresh_preview = self.preview()
        repeated = self.confirm(fresh_preview.json["previewId"])
        self.assertEqual(repeated.status_code, 200)
        self.assertTrue(repeated.json["alreadyCredited"])
        with service._connect(self.db_path) as db:
            self.assertEqual(
                sum(row["delta_units"] for row in db.execute("SELECT delta_units FROM wallet_ledger")),
                5_000_000 * service.ZRL_SCALE,
            )

    def test_changed_roster_invalidates_preview_without_credit(self):
        preview = self.preview()
        self.roster[0] = participant(1001, 11)

        response = self.confirm(preview.json["previewId"])

        self.assertEqual(response.status_code, 409)
        with service._connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wallet_ledger").fetchone()[0], 0)

    def test_unused_fixed_prizes_are_reallocated_and_credited_to_runners(self):
        self.roster = [
            participant(1001, 12),
            participant(1002, 10),
            participant(1003, 0),
        ]
        preview = self.preview()

        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json["unallocatedFixedPrizeZrl"], 0)
        self.assertEqual(preview.json["reallocatedFixedPrizeZrl"], 600_000)
        self.assertEqual(preview.json["totalZrl"], 5_000_000)
        payouts = {row["telegramId"]: row for row in preview.json["payouts"]}
        self.assertEqual(payouts["1001"]["reallocatedFixedPrizeZrl"], 300_000)
        self.assertEqual(payouts["1002"]["reallocatedFixedPrizeZrl"], 300_000)
        self.assertEqual(payouts["1003"]["reallocatedFixedPrizeZrl"], 0)

        paid = self.confirm(preview.json["previewId"])
        self.assertEqual(paid.status_code, 200)
        self.assertEqual(paid.json["totalZrl"], 5_000_000)
        with service._connect(self.db_path) as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM wallet_ledger WHERE source = ?",
                    ("marathon_reallocated_prize",),
                ).fetchone()[0],
                2,
            )

    def test_no_runner_means_fixed_prizes_lock_every_credit(self):
        self.roster = [participant(1001, 0), participant(1002, 0)]
        preview = self.preview()

        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json["unallocatedFixedPrizeZrl"], 2_100_000)
        response = self.confirm(preview.json["previewId"])

        self.assertEqual(response.status_code, 409)
        with service._connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wallet_ledger").fetchone()[0], 0)

    def test_expired_preview_cannot_credit(self):
        preview = self.preview()
        with patch.object(service, "_utc_now", return_value=preview.json["expiresAt"]):
            response = self.confirm(preview.json["previewId"])

        self.assertEqual(response.status_code, 409)
        with service._connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wallet_ledger").fetchone()[0], 0)

    def test_mid_payout_failure_rolls_back_every_account(self):
        preview = self.preview()
        ledger_entry = service._ledger_entry

        def fail_midway(db, telegram_id, source, delta_units, event_id):
            if source == "marathon_shared_prize" and telegram_id == "1003":
                raise RuntimeError("synthetic credit failure")
            return ledger_entry(db, telegram_id, source, delta_units, event_id)

        with patch.object(service, "_ledger_entry", side_effect=fail_midway):
            response = self.confirm(preview.json["previewId"])

        self.assertEqual(response.status_code, 503)
        with service._connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wallet_ledger").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wallet_accounts").fetchone()[0], 0)

    def test_wrong_competition_and_missing_provider_fail_closed(self):
        wrong = self.post(
            "/wallet/admin/marathon-payout-preview",
            {"competitionId": "other-marathon"},
        )
        self.assertEqual(wrong.status_code, 400)

        app = Flask("missing-marathon-provider")
        app.testing = True
        service.register_wallet_routes(app, self.folder.name + "-missing", admin_telegram_id="428821665")
        response = app.test_client().post(
            "/wallet/admin/marathon-payout-preview",
            json={
                "initData": init_data("428821665"),
                "competitionId": marathon_prizes.COMPETITION_ID,
            },
        )
        self.assertEqual(response.status_code, 503)

    def test_legacy_competition_credits_block_new_payout(self):
        preview = self.preview()
        with service._connect(self.db_path) as db:
            service._ensure_account(db, "1001")
            service._ledger_entry(
                db,
                "1001",
                "marathon_prize",
                service.ZRL_SCALE,
                f"marathon:{marathon_prizes.COMPETITION_ID}:rank:1:1001",
            )

        response = self.confirm(preview.json["previewId"])

        self.assertEqual(response.status_code, 409)
        with service._connect(self.db_path) as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM wallet_ledger WHERE event_id LIKE ?",
                    (f"marathon:{marathon_prizes.COMPETITION_ID}:%",),
                ).fetchone()[0],
                1,
            )
