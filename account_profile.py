"""Read a player's existing identity without issuing rewards or changing funds."""
import json
import os


def account_profile(db, account, user, data_dir):
    name = account["player_name"] or ""
    legacy_name = ""
    if not name:
        path = os.path.join(data_dir, "leaderboard_stats.json")
        try:
            with open(path, encoding="utf-8") as source:
                records = json.load(source)
            if not isinstance(records, dict):
                raise ValueError("Invalid player profile archive")
            record = records.get(str(user["id"]), {})
            if isinstance(record, dict) and isinstance(record.get("name"), str):
                legacy_name = record["name"].strip()[:80]
        except FileNotFoundError:
            pass
        name = legacy_name
    registered = bool(account["registration_claimed"] or name)
    if registered and not name:
        name = str(user.get("username") or "Runner")[:80]
    return {"registered": registered, "displayName": name}
