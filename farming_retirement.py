"""Close server-verified stakes atomically; never trust a device refund amount."""
import os
import json
import sqlite3
import tempfile
import time


RELEASE = "principal-refunds-1"


def _backup(db_path):
    folder = os.path.join(os.path.dirname(db_path), "farming-retirement-backups")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix="before-retirement-", suffix=".sqlite3", dir=folder)
    os.close(fd)
    # A separate reader sees the last committed state while BEGIN IMMEDIATE
    # prevents any other writer changing it before the refund commits.
    source = sqlite3.connect("file:" + db_path + "?mode=ro", uri=True)
    destination = sqlite3.connect(path)
    try:
        source.backup(destination)
        if destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("Farming retirement backup failed integrity check")
    finally:
        destination.close()
        source.close()


def retire_farming(db_path, connect, ledger_entry):
    """Run for all players on startup, not only when a player opens the app."""
    with connect(db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS wallet_farming_retirement (
            farm_id TEXT PRIMARY KEY, telegram_id TEXT NOT NULL, asset TEXT NOT NULL,
            principal_units INTEGER NOT NULL, principal_lamports INTEGER NOT NULL,
            returned_at INTEGER NOT NULL, credited_now INTEGER NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS wallet_farming_shutdown (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), retired_at INTEGER NOT NULL
        )""")
        farms = db.execute("SELECT * FROM wallet_farms WHERE status='active' ORDER BY farm_id").fetchall()
        legacy = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wallet_legacy_farm_returns'").fetchone():
            legacy = db.execute("""SELECT f.*,q.snapshot_json FROM wallet_legacy_farm_returns f
                JOIN wallet_recovery_requests q ON q.request_id=f.request_id AND q.telegram_id=f.telegram_id
                WHERE q.status='approved' AND f.principal_credited_units<f.principal_units
                ORDER BY f.telegram_id,f.farm_id""").fetchall()
        if farms or legacy:
            _backup(db_path)  # Abort without credits if a recoverable backup cannot be made.
        now = int(time.time())
        for farm in farms:
            user_id, farm_id = farm["telegram_id"], farm["farm_id"]
            units, lamports = farm["principal_units"], farm["principal_lamports"]
            if (not isinstance(units, int) or not isinstance(lamports, int)
                    or farm["asset"] not in ("zrl", "sol") or units < 0 or lamports < 0
                    or (farm["asset"] == "zrl" and lamports)
                    or (farm["asset"] == "sol" and units)):
                raise ValueError("A verified farming principal needs reconciliation")
            account = db.execute(
                "SELECT sol_lamports FROM wallet_accounts WHERE telegram_id=?", (user_id,)
            ).fetchone()
            if not account:
                raise ValueError("A farming position has no owner account")
            previous = db.execute(
                "SELECT * FROM wallet_ledger WHERE event_id=?", ("farm-return:" + farm_id,)
            ).fetchone()
            if previous and (farm["asset"] != "zrl" or previous["telegram_id"] != user_id
                             or previous["delta_units"] != units
                             or previous["source"] != "farm_principal_return"):
                raise ValueError("A previous farming return conflicts with its principal")
            credited = not bool(previous)
            if farm["asset"] == "zrl":
                locked = db.execute(
                    "SELECT * FROM wallet_ledger WHERE event_id=?", ("farm-lock:" + farm_id,)
                ).fetchone()
                if (not locked or locked["telegram_id"] != user_id
                        or locked["delta_units"] != -units or locked["source"] != "farm_lock"):
                    raise ValueError("A ZRL stake has no matching original debit")
                balance = db.execute(
                    "SELECT COALESCE(SUM(delta_units),0) FROM wallet_ledger WHERE telegram_id=?", (user_id,)
                ).fetchone()[0]
                if credited and balance > 2**63 - 1 - units:
                    raise ValueError("Farming refund exceeds the accounting range")
                ledger_entry(db, user_id, "farm_principal_return", units, "farm-return:" + farm_id)
            else:
                if account["sol_lamports"] > 2**63 - 1 - lamports:
                    raise ValueError("SOL farming refund exceeds the accounting range")
                db.execute(
                    "UPDATE wallet_accounts SET sol_lamports=sol_lamports+? WHERE telegram_id=?",
                    (lamports, user_id),
                )
            db.execute("""INSERT INTO wallet_farming_retirement
                (farm_id,telegram_id,asset,principal_units,principal_lamports,returned_at,credited_now)
                VALUES(?,?,?,?,?,?,?)""", (farm_id, user_id, farm["asset"], units, lamports, now, int(credited)))
            db.execute("UPDATE wallet_farms SET status='retired' WHERE farm_id=?", (farm_id,))
        for farm in legacy:
            # A previously approved archive is trusted owner evidence. Pending
            # uploads, device balances and projected income are never credited.
            original = next((item for item in json.loads(farm["snapshot_json"])["farms"]
                             if item["id"] == farm["farm_id"]), None)
            if (not original or original["asset"] != farm["asset"]
                    or original["units"] != farm["principal_units"]
                    or farm["asset"] not in ("zrl", "sol")
                    or farm["principal_credited_units"] < 0):
                raise ValueError("An approved archive principal needs reconciliation")
            if db.execute("SELECT 1 FROM wallet_farms WHERE telegram_id=? AND farm_id=?",
                          (farm["telegram_id"], farm["farm_id"])).fetchone():
                raise ValueError("An archived stake also exists in verified farming")
            user_id = farm["telegram_id"]
            amount = farm["principal_units"] - farm["principal_credited_units"]
            account = db.execute("SELECT sol_lamports FROM wallet_accounts WHERE telegram_id=?", (user_id,)).fetchone()
            if not account:
                raise ValueError("An approved archive has no owner account")
            key = f"legacy:{len(user_id)}:{user_id}:{farm['farm_id']}"
            if farm["asset"] == "zrl":
                balance = db.execute(
                    "SELECT COALESCE(SUM(delta_units),0) FROM wallet_ledger WHERE telegram_id=?", (user_id,)
                ).fetchone()[0]
                if balance > 2**63 - 1 - amount:
                    raise ValueError("Archived principal refund exceeds the accounting range")
                if not ledger_entry(db, user_id, "farm_principal_return", amount, "farm-return:" + key):
                    raise ValueError("An archived principal refund already has an inconsistent receipt")
            else:
                if account["sol_lamports"] > 2**63 - 1 - amount:
                    raise ValueError("Archived SOL refund exceeds the accounting range")
                db.execute("UPDATE wallet_accounts SET sol_lamports=sol_lamports+? WHERE telegram_id=?", (amount, user_id))
            db.execute("""UPDATE wallet_legacy_farm_returns SET principal_credited_units=principal_units,
                closed_at_ms=CASE WHEN closed_at_ms=0 THEN ? ELSE closed_at_ms END
                WHERE telegram_id=? AND farm_id=?""", (now * 1000, user_id, farm["farm_id"]))
            db.execute("""INSERT INTO wallet_farming_retirement
                (farm_id,telegram_id,asset,principal_units,principal_lamports,returned_at,credited_now)
                VALUES(?,?,?,?,?,?,1)""", (key, user_id, farm["asset"],
                amount if farm["asset"] == "zrl" else 0, amount if farm["asset"] == "sol" else 0, now))
        db.execute("INSERT OR IGNORE INTO wallet_farming_shutdown VALUES(1,?)", (now,))
        # Old application workers and direct SQL inserts cannot reopen stakes.
        db.execute("""CREATE TRIGGER IF NOT EXISTS wallet_farming_no_new_stakes
            BEFORE INSERT ON wallet_farms WHEN NEW.status='active'
            BEGIN SELECT RAISE(ABORT, 'Farming has been discontinued'); END""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS wallet_farming_no_reopen
            BEFORE UPDATE OF status ON wallet_farms WHEN NEW.status='active'
            BEGIN SELECT RAISE(ABORT, 'Farming has been discontinued'); END""")
        db.commit()


def retirement_state(db, user_id, scale, admin=False):
    rows = db.execute(
        "SELECT * FROM wallet_farming_retirement WHERE telegram_id=? ORDER BY returned_at,farm_id",
        (str(user_id),),
    ).fetchall()
    result = {
        "enabled": False,
        "release": RELEASE,
        "retiredAt": db.execute("SELECT retired_at FROM wallet_farming_shutdown WHERE singleton=1").fetchone()[0],
        "returnedZrl": sum(row["principal_units"] for row in rows) / scale,
        "returnedSol": sum(row["principal_lamports"] for row in rows) / 1_000_000_000,
        "closedCount": len(rows),
        "returnedAt": max((row["returned_at"] for row in rows), default=None),
        "legacyReviewRequired": True,
    }
    if admin:
        totals = db.execute("""SELECT COUNT(*) AS positions,
            COALESCE(SUM(CASE WHEN credited_now=1 THEN principal_units ELSE 0 END),0) AS zrl,
            COALESCE(SUM(CASE WHEN credited_now=1 THEN principal_lamports ELSE 0 END),0) AS sol
            FROM wallet_farming_retirement""").fetchone()
        result["adminReport"] = {
            "closedPositions": totals["positions"],
            "creditedZrl": totals["zrl"] / scale,
            "creditedSol": totals["sol"] / 1_000_000_000,
            "pendingArchivePlayers": db.execute("""SELECT COUNT(DISTINCT telegram_id)
                FROM wallet_recovery_requests WHERE status='pending'""").fetchone()[0],
        }
    return result
