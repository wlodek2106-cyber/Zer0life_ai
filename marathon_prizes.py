"""Deterministic ZRL prize allocation for the November 2026 marathon."""

import datetime
import math
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


COMPETITION_ID = "zer0life-marathon-20261107"
START_DATE = "2026-11-07"
END_DATE = "2026-12-06"
PRIZE_POOL_ZRL = 5_000_000
SHARED_POOL_ZRL = 2_900_000
FIXED_RANK_PRIZES_ZRL = (1_000_000, 500_000, 250_000, 200_000, 150_000)
ZRL_SCALE = 1_000_000


def roster_for_period(stats, start_date, end_date):
    """Project stored daily leaderboard history into a fixed UTC date range."""
    try:
        start = datetime.date.fromisoformat(start_date)
        end = datetime.date.fromisoformat(end_date)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid marathon date range") from exc
    if end < start or not isinstance(stats, dict):
        raise ValueError("Invalid marathon date range or leaderboard")

    participants = []
    for telegram_id, user in stats.items():
        if not isinstance(user, dict):
            raise ValueError("Leaderboard contains an invalid participant record")
        daily = user.get("dailyDistances", {})
        if not isinstance(daily, dict):
            raise ValueError("Leaderboard contains invalid daily-distance history")
        distance_total = 0.0
        for day, value in daily.items():
            if not isinstance(day, str):
                continue
            try:
                recorded_day = datetime.date.fromisoformat(day)
            except ValueError:
                continue
            if not start <= recorded_day <= end:
                continue
            try:
                distance = float(value or 0.0)
            except (TypeError, ValueError) as exc:
                raise ValueError("Marathon history contains an invalid distance") from exc
            if not math.isfinite(distance) or distance < 0:
                raise ValueError("Marathon history contains an invalid distance")
            distance_total += distance
        if not math.isfinite(distance_total):
            raise ValueError("Marathon history total is invalid")
        participants.append({
            "telegramId": str(telegram_id),
            "name": str(user.get("name") or "Runner")[:80],
            "competitionDistanceKm": round(distance_total, 2),
        })
    return participants


def _distance_hundredths(value):
    try:
        distance = Decimal(str(value or 0))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("Invalid marathon distance")
    if not distance.is_finite() or distance < 0:
        raise ValueError("Invalid marathon distance")
    return int(distance.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) * 100)


def calculate_marathon_prizes(participants):
    """Allocate fixed place prizes, unused fixed prizes, and the shared pool."""
    if not isinstance(participants, list) or not participants or len(participants) > 500:
        raise ValueError("Expected between 1 and 500 marathon accounts")

    rows = []
    seen = set()
    for participant in participants:
        if not isinstance(participant, dict):
            raise ValueError("Invalid marathon participant")
        telegram_id = str(participant.get("telegramId", "")).strip()
        if not telegram_id.isdigit() or len(telegram_id) > 24 or telegram_id in seen:
            raise ValueError("Invalid or duplicate marathon account")
        seen.add(telegram_id)
        name = "".join(
            character if character.isprintable() and character not in "\r\n\t" else " "
            for character in str(participant.get("name") or "Runner")
        ).strip()[:80]
        rows.append({
            "telegramId": telegram_id,
            "name": name or "Runner",
            "distanceHundredths": _distance_hundredths(
                participant.get("competitionDistanceKm", 0)
            ),
        })

    rows.sort(key=lambda row: (-row["distanceHundredths"], int(row["telegramId"])))
    shared_units, shared_remainder = divmod(
        SHARED_POOL_ZRL * ZRL_SCALE, len(rows)
    )
    remainder_recipients = {
        row["telegramId"]
        for row in sorted(rows, key=lambda row: int(row["telegramId"]))[:shared_remainder]
    }
    results = {
        row["telegramId"]: {
            "telegramId": row["telegramId"],
            "name": row["name"],
            "competitionDistanceKm": row["distanceHundredths"] / 100,
            "rankStart": None,
            "rankEnd": None,
            "fixedPrizeUnits": 0,
            "reallocatedFixedPrizeUnits": 0,
            "sharedPrizeUnits": shared_units + (
                1 if row["telegramId"] in remainder_recipients else 0
            ),
        }
        for row in rows
    }

    active_rows = [row for row in rows if row["distanceHundredths"] > 0]
    rank = 1
    index = 0
    while index < len(active_rows):
        end = index + 1
        distance = active_rows[index]["distanceHundredths"]
        while end < len(active_rows) and active_rows[end]["distanceHundredths"] == distance:
            end += 1
        group = active_rows[index:end]
        rank_end = rank + len(group) - 1
        occupied_prizes = FIXED_RANK_PRIZES_ZRL[rank - 1:min(rank_end, 5)]
        group_units = sum(occupied_prizes) * ZRL_SCALE
        per_player, extra_units = divmod(group_units, len(group))
        extra_recipients = {
            row["telegramId"]
            for row in sorted(group, key=lambda row: int(row["telegramId"]))[:extra_units]
        }
        for row in group:
            result = results[row["telegramId"]]
            result["rankStart"] = rank
            result["rankEnd"] = rank_end
            result["fixedPrizeUnits"] = per_player + (
                1 if row["telegramId"] in extra_recipients else 0
            )
        rank = rank_end + 1
        index = end

    fixed_awarded_units = sum(row["fixedPrizeUnits"] for row in results.values())
    fixed_pool_units = sum(FIXED_RANK_PRIZES_ZRL) * ZRL_SCALE
    unallocated_fixed_units = fixed_pool_units - fixed_awarded_units
    if active_rows:
        reallocated_per_runner, reallocated_remainder = divmod(
            unallocated_fixed_units, len(active_rows)
        )
        reallocated_recipients = {
            row["telegramId"]
            for row in sorted(active_rows, key=lambda row: int(row["telegramId"]))[
                :reallocated_remainder
            ]
        }
        for row in active_rows:
            results[row["telegramId"]]["reallocatedFixedPrizeUnits"] = (
                reallocated_per_runner
                + (1 if row["telegramId"] in reallocated_recipients else 0)
            )
        unallocated_fixed_units = 0

    for row in results.values():
        row["totalPrizeUnits"] = (
            row["fixedPrizeUnits"]
            + row["reallocatedFixedPrizeUnits"]
            + row["sharedPrizeUnits"]
        )

    return {
        "payouts": [results[row["telegramId"]] for row in rows],
        "totalPrizeUnits": sum(row["totalPrizeUnits"] for row in results.values()),
        "reallocatedFixedPrizeUnits": sum(
            row["reallocatedFixedPrizeUnits"] for row in results.values()
        ),
        "unallocatedFixedPrizeUnits": unallocated_fixed_units,
    }
