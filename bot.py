import json
import logging
import sys
import os
import shutil
import threading
import asyncio
import base58
import traceback
import random
import datetime
import re
import math
import aiohttp

from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo, MenuButtonWebApp
from telegram_webhook import (
    configure_telegram_webhook, register_telegram_webhook, webhook_secret,
)
from telegram_users import TelegramUsers

from flask import Flask, request, jsonify
from solana.rpc.api import Client
from solders.pubkey import Pubkey
from solders.keypair import Keypair
from solders.transaction import Transaction
from solders.message import Message
from solders.hash import Hash
from solders.signature import Signature
from solders.system_program import transfer, TransferParams
from spl.token.instructions import transfer_checked, TransferCheckedParams, get_associated_token_address, create_associated_token_account

# Marathon scheduler
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from presale_telegram import PresaleSubscribers
from launch_reminders import (
    LAUNCH_REMINDER_CHANNEL_URL,
    LAUNCH_REMINDER_TEXT,
    LAUNCH_REMINDER_TIMEZONE,
    LaunchReminderPreferences,
    last_launch_reminder_at,
    next_launch_reminder_at,
)

api_app = Flask(__name__)
# Old token-bearing webhook requests may still be retried during migration.
# Keep their URLs out of access logs even after switching to the header-based route.
logging.getLogger("werkzeug").disabled = True
from security_config import configure_cors

configure_cors(api_app)

TOKEN = os.getenv("BOT_TOKEN")
TELEGRAM_WEBHOOK_SECRET = webhook_secret(TOKEN)
RENDER_URL = "https://zer0life-ai-iz5n.onrender.com"
APP_URL = "https://wlodek2106-cyber.github.io/Zer0life_ai/?build=marathon-prize-preview-2"

# ==================== ADMIN SETTINGS ====================
ADMIN_TELEGRAM_ID = "428821665"
ADMIN_POOL_WALLET = "HWkraaCqG3iY7hMbBZMsrYrChmctsvcmPdumGE8RVAix" 
# ==========================================================

dp = Dispatcher()
bot = Bot(token=TOKEN) if TOKEN else None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RENDER_DISK_DIR = os.getenv("RENDER_DISK_PATH", "/var/data")
DATA_DIR = RENDER_DISK_DIR if os.path.isdir(RENDER_DISK_DIR) else BASE_DIR
os.makedirs(DATA_DIR, exist_ok=True)

from wallet_service import register_wallet_routes, _verify_telegram_init_data
from admin_broadcast import register_admin_broadcast
from marathon_prizes import roster_for_period
register_wallet_routes(
    api_app,
    DATA_DIR,
    admin_telegram_id=ADMIN_TELEGRAM_ID,
    marathon_roster_provider=lambda start_date, end_date: marathon_roster_for_period(
        start_date, end_date
    ),
)

def migrate_legacy_data_file(filename):
    target_path = os.path.join(DATA_DIR, filename)
    if os.path.exists(target_path):
        return
    legacy_paths = [os.path.join(os.getcwd(), filename), os.path.join(BASE_DIR, filename)]
    for legacy_path in legacy_paths:
        if os.path.abspath(legacy_path) == os.path.abspath(target_path):
            continue
        if os.path.isfile(legacy_path):
            try:
                shutil.copy2(legacy_path, target_path)
                logging.info("Copied existing %s to persistent data directory.", filename)
            except Exception as exc:
                logging.error("Could not migrate existing %s: %s", filename, exc)
            return

USERS_FILE = os.path.join(DATA_DIR, "users.json")
STATS_FILE = os.path.join(DATA_DIR, "leaderboard_stats.json")
MARATHON_FILE = os.path.join(DATA_DIR, "marathon_state.json")
launch_reminder_preferences = LaunchReminderPreferences(
    os.path.join(DATA_DIR, "launch_reminder_preferences.json")
)
presale_subscribers = PresaleSubscribers(os.path.join(DATA_DIR, "zrl_presale_subscribers.json"))
migrate_legacy_data_file("users.json")
migrate_legacy_data_file("leaderboard_stats.json")

def get_pool_pubkey_str():
    try:
        pk = os.getenv('PRIVATE_KEY')
        if pk:
            kp = Keypair.from_bytes(base58.b58decode(pk))
            return str(kp.pubkey())
    except:
        pass
    return ADMIN_POOL_WALLET

telegram_users = TelegramUsers(USERS_FILE)


def load_users():
    return telegram_users.read()

def save_user(user_id):
    return telegram_users.add(user_id)

def get_total_users():
    return len(load_users())

stats_write_lock = threading.Lock()

def load_stats():
    """Load leaderboard data without ever treating corruption as an empty database."""
    if not os.path.exists(STATS_FILE):
        return {}
    try:
        with open(STATS_FILE, "r", encoding="utf-8") as f:
            stats = json.load(f)
    except Exception as exc:
        logging.exception("Leaderboard database could not be read; refusing writes.")
        raise RuntimeError("Leaderboard database is unreadable; existing data was preserved.") from exc
    if not isinstance(stats, dict):
        logging.error("Leaderboard database has an invalid root type; refusing writes.")
        raise RuntimeError("Leaderboard database format is invalid; existing data was preserved.")
    return stats


def marathon_roster_for_period(start_date, end_date):
    """Read every stored leaderboard account and its daily distance in a fixed period."""
    with stats_write_lock:
        stats = load_stats()
    return roster_for_period(stats, start_date, end_date)

def save_stats_data(stats):
    """Atomically save leaderboard data and keep the previous valid file as a backup."""
    if not isinstance(stats, dict):
        raise ValueError("Refusing to save invalid leaderboard data.")
    temporary_path = STATS_FILE + "." + str(os.getpid()) + ".tmp"
    backup_path = STATS_FILE + ".bak"
    try:
        if os.path.isfile(STATS_FILE):
            shutil.copy2(STATS_FILE, backup_path)
        with open(temporary_path, "w", encoding="utf-8") as f:
            json.dump(stats, f, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary_path, STATS_FILE)
        try:
            directory_fd = os.open(DATA_DIR, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            logging.warning("Could not fsync leaderboard data directory.")
        return True
    except Exception:
        try:
            if os.path.exists(temporary_path):
                os.remove(temporary_path)
        except OSError:
            pass
        logging.exception("Error saving leaderboard data; previous file was preserved where possible.")
        raise

def load_marathon_state():
    if os.path.exists(MARATHON_FILE):
        try:
            with open(MARATHON_FILE, "r") as f:
                state = json.load(f)
                return state if isinstance(state, dict) else {}
        except Exception:
            logging.exception("Could not read marathon state")
    return {}

def save_marathon_state(state):
    temporary_path = MARATHON_FILE + "." + str(os.getpid()) + ".tmp"
    with open(temporary_path, "w") as f:
        json.dump(state, f)
    os.replace(temporary_path, MARATHON_FILE)

# Marathon progress and leaderboard records must remain persistent across restarts.

bot_loop = asyncio.new_event_loop()
def start_background_loop(loop):
    asyncio.set_event_loop(loop)
    loop.run_forever()

threading.Thread(target=start_background_loop, args=(bot_loop,), daemon=True).start()

# ==================== BULK MESSAGING AND PHANTOM / JUPITER RATES ====================
async def send_broadcast_to_all(text: str):
    users = load_users()
    if not bot:
        return
    for user_id in users:
        try:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🚀 Open Zer0Life Run & Casino", web_app=WebAppInfo(url=APP_URL))]
            ])
            await bot.send_message(chat_id=int(user_id), text=text, reply_markup=keyboard, parse_mode="HTML")
            await asyncio.sleep(0.05)
        except Exception as e:
            logging.error(f"Failed to send broadcast to {user_id}: {e}")

async def send_launch_reminder():
    if not bot:
        return

    try:
        opted_out_user_ids = launch_reminder_preferences.disabled_user_ids()
    except Exception as exc:
        logging.error(
            "Launch reminder skipped because preferences could not be read: %s",
            type(exc).__name__,
        )
        return

    recipients = {str(user_id) for user_id in load_users()} - opted_out_user_ids
    if not recipients:
        logging.info("Launch reminder skipped because there are no eligible recipients.")
        return

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="Follow @zer0life_official",
            url=LAUNCH_REMINDER_CHANNEL_URL,
        )]
    ])
    sent_count = 0
    failed_count = 0
    for user_id in recipients:
        try:
            await bot.send_message(
                chat_id=int(user_id),
                text=LAUNCH_REMINDER_TEXT,
                reply_markup=keyboard,
                parse_mode="HTML",
            )
            sent_count += 1
        except Exception as exc:
            failed_count += 1
            logging.warning(
                "Launch reminder delivery failed (%s).",
                type(exc).__name__,
            )
        await asyncio.sleep(0.05)

    logging.info(
        "Launch reminder completed: sent=%s failed=%s opted_out=%s",
        sent_count,
        failed_count,
        len(opted_out_user_ids),
    )


async def send_zrl_presale_reminder():
    """Send the ZRL pre-sale announcement only to explicit subscribers."""
    if not bot:
        return {"sent": 0, "failed": 0}
    try:
        recipients = presale_subscribers.list()
    except Exception:
        logging.exception("ZRL pre-sale subscribers could not be read; sending nothing.")
        return {"sent": 0, "failed": 0}
    message_text = (
        "🚀 <b>ZRL TOKEN PRE-SALE IS NOW OPEN</b>\\n"
        "<i>Launched October 26, 2026</i>\\n\\n"
        "Be part of the Zer0Life ecosystem. Explore our latest updates, "
        "discover the ZRL token, and check out Zer0Life AI Trader.\\n\\n"
        "📺 <b>Official Vlog &amp; Community:</b> https://t.me/zer0life_official\\n"
        "💎 <b>Explore &amp; Buy ZRL:</b> https://zer0lifelabs.com/#zrl\\n"
        "🤖 <b>Zer0Life AI Trader:</b> "
        "https://t.me/Zer0lifeAutopilot_bot?start=ref_gTEnKbXon7Qb\\n\\n"
        "Send /stopzrl to unsubscribe from ZRL pre-sale updates."
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📺 Official community", url="https://t.me/zer0life_official")],
        [InlineKeyboardButton(text="💎 Explore & Buy ZRL", url="https://zer0lifelabs.com/#zrl")],
        [InlineKeyboardButton(text="🤖 AI Trader", url="https://t.me/Zer0lifeAutopilot_bot?start=ref_gTEnKbXon7Qb")],
    ])
    sent = failed = 0
    for user_id in sorted(recipients):
        try:
            await bot.send_message(chat_id=int(user_id), text=message_text,
                                   reply_markup=keyboard, parse_mode="HTML")
            sent += 1
        except Exception as exc:
            failed += 1
            logging.warning("ZRL pre-sale delivery failed for %s (%s).", user_id, type(exc).__name__)
        await asyncio.sleep(0.05)
    logging.info("ZRL pre-sale announcement: sent=%s failed=%s subscribers=%s",
                 sent, failed, len(recipients))
    return {"sent": sent, "failed": failed}

def enqueue_admin_broadcast(text):
    if not bot or not bot_loop.is_running():
        raise RuntimeError("Telegram delivery is unavailable")
    coroutine = send_broadcast_to_all(text)
    try:
        asyncio.run_coroutine_threadsafe(coroutine, bot_loop)
    except Exception:
        coroutine.close()
        raise


register_admin_broadcast(
    api_app, _verify_telegram_init_data, ADMIN_TELEGRAM_ID,
    enqueue_admin_broadcast, get_total_users,
)

# Automatic game event generator
async def automated_ecosystem_notifications():
    while True:
        await asyncio.sleep(1800)
        if get_total_users() == 0:
            continue
            
        prompts = [
            "📤 <b>Withdrawal Alert:</b> A player successfully withdrew 5,000 ZRL to their Solana wallet!",
            "🎰 <b>Casino Alert:</b> CryptoNinja just hit a massive multiplier and won 10,000 ZRL in Slots!",
            "🌾 <b>Farming Alert:</b> A user locked 5 SOL in the 300% APY Super Yield farming pool!",
            "🌾 <b>ZRL Farming Notice:</b> Someone just staked 250,000 ZRL into the 12-month farming vault!",
            "👟 <b>Store Alert:</b> A runner just purchased <b>Boots x2</b> (7-day boost) from the merchant store!",
            "⚡ <b>VIP Store Alert:</b> A whale player just unlocked the <b>Boots x10</b> speed package!",
            "🔥 <b>Jackpot Alert:</b> Another lucky runner won Solana in the Zer0Life Casino roulette!"
        ]
        chosen_text = random.choice(prompts)
        await send_broadcast_to_all(chosen_text)

# BTC, ETH, SOL and ZRL price summary from Solana / Phantom oracles (Jupiter Price API)
async def crypto_market_price_alerts():
    while True:
        await asyncio.sleep(10800) # Every 3 hours
        if get_total_users() == 0:
            continue
        
        try:
            async with aiohttp.ClientSession() as session:
                ids = "SOL,BTC,ETH"
                zrl_mint = os.getenv('ZRL_MINT', '')
                if zrl_mint:
                    ids += f",{zrl_mint}"

                jup_url = f"https://price.jup.ag/v6/price?ids={ids}"
                async with session.get(jup_url) as resp:
                    if resp.status == 200:
                        res = await resp.json()
                        data = res.get('data', {})
                        
                        date_str = datetime.datetime.now().strftime("%B %d, %Y")
                        msg = f"📢 <b>Phantom Market Overview — {date_str}</b>\n\n"
                        
                        sol_p = data.get('SOL', {}).get('price', 0)
                        btc_p = data.get('BTC', {}).get('price', 0)
                        eth_p = data.get('ETH', {}).get('price', 0)
                        
                        msg += f"<b>SOL:</b> ${sol_p:,.2f} (Phantom Oracle 🟢)\n"
                        msg += f"<b>BTC:</b> ${btc_p:,.2f} (Phantom Oracle 🟢)\n"
                        msg += f"<b>ETH:</b> ${eth_p:,.2f} (Phantom Oracle 🟢)\n"

                        if zrl_mint and zrl_mint in data:
                            zrl_p = data[zrl_mint].get('price', 0)
                            msg += f"<b>ZRL Token:</b> ${zrl_p:.4f} (DEX Live 🚀)\n"
                        else:
                            msg += "<b>ZRL Token:</b> Not Listed Yet (Keep Farming! 🌾)\n"
                        
                        await send_broadcast_to_all(msg)
        except Exception as e:
            logging.error(f"Phantom price fetch error: {e}")

marathon_scheduler = AsyncIOScheduler(timezone="UTC")
launch_reminder_scheduler = AsyncIOScheduler(timezone=LAUNCH_REMINDER_TIMEZONE)
zrl_presale_scheduler = AsyncIOScheduler(timezone=LAUNCH_REMINDER_TIMEZONE)

async def send_marathon_start_push():
    # Announce the event without modifying any participant progress.
    text = (
        "🚨 <b>MARATHON STARTED!</b> 🚨\n\n"
        "The 30-day ZRL marathon has officially begun! 🏆\n"
        "The marathon is underway. Existing participant distances remain saved, and the 1,000,000 ZRL prize pool is up for grabs. "
        "Lace up your sneakers and start running right now! 🚀"
    )
    await send_broadcast_to_all(text)

def schedule_marathon_start():
    marathon_time = datetime.datetime(2026, 10, 7, 0, 0, 0, tzinfo=datetime.timezone.utc)
    if marathon_time <= datetime.datetime.now(datetime.timezone.utc):
        logging.info("Marathon already started; skipping old start notification and preserving all progress.")
        return
    marathon_scheduler.add_job(
        send_marathon_start_push,
        'date',
        run_date=marathon_time,
        id='marathon_start_event'
    )
    marathon_scheduler.start()

async def schedule_launch_reminders():
    first_run = next_launch_reminder_at(
        datetime.datetime.now(LAUNCH_REMINDER_TIMEZONE)
    )
    last_run = last_launch_reminder_at()
    if first_run is None or last_run is None:
        logging.info("Launch reminders are not scheduled because the campaign has ended.")
        return

    launch_reminder_scheduler.add_job(
        send_launch_reminder,
        "cron",
        hour=18,
        minute=0,
        timezone=LAUNCH_REMINDER_TIMEZONE,
        start_date=first_run,
        end_date=last_run,
        id="zerolife_ai_trader_launch_reminder",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=300,
    )
    if not launch_reminder_scheduler.running:
        launch_reminder_scheduler.start()
    logging.info(
        "English launch reminders scheduled from %s through %s (Europe/Warsaw).",
        first_run.isoformat(),
        last_run.isoformat(),
    )

def start_periodic_notifications():
    asyncio.run_coroutine_threadsafe(automated_ecosystem_notifications(), bot_loop)
    asyncio.run_coroutine_threadsafe(crypto_market_price_alerts(), bot_loop)
    schedule_marathon_start() 
    launch_reminder_future = asyncio.run_coroutine_threadsafe(
        schedule_launch_reminders(),
        bot_loop,
    )
    # ZRL pre-sale is sent only on explicit admin command, never on a timer.
    try:
        launch_reminder_future.result(timeout=10)
    except Exception:
        logging.exception("Could not start the launch reminder schedule.")
# ==============================================================================

@api_app.route('/update-stats', methods=['POST'])
def update_stats():
    try:
        data = request.json
        if not data or 'telegramId' not in data:
            return jsonify({"error": "Invalid data"}), 400

        authenticated = _verify_telegram_init_data(data.get("initData"))
        tg_id = str(data['telegramId'])
        if authenticated["id"] != tg_id:
            return jsonify({"error": "Telegram identity mismatch"}), 403
        incoming_distance = float(data.get('distance', 0.0))
        if not math.isfinite(incoming_distance) or incoming_distance < 0 or incoming_distance > 10000000:
            return jsonify({"error": "Invalid cumulative distance"}), 400

        with stats_write_lock:
            stats = load_stats()
            previous = stats.get(tg_id, {})
            previous_record = previous if isinstance(previous, dict) else {}
            try:
                previous_distance = float(previous_record.get('distance', 0.0) or 0.0)
                if not math.isfinite(previous_distance) or previous_distance < 0:
                    previous_distance = 0.0
            except (TypeError, ValueError):
                previous_distance = 0.0

            daily_distances = previous_record.get("dailyDistances", {})
            daily_distances = dict(daily_distances) if isinstance(daily_distances, dict) else {}
            today_key = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
            try:
                incoming_today = float(data.get("todayDistance", 0.0) or 0.0)
                if not math.isfinite(incoming_today) or incoming_today < 0 or incoming_today > 1000000:
                    incoming_today = 0.0
            except (TypeError, ValueError):
                incoming_today = 0.0
            if incoming_today > 0:
                try:
                    previous_today = float(daily_distances.get(today_key, 0.0) or 0.0)
                    if not math.isfinite(previous_today) or previous_today < 0:
                        previous_today = 0.0
                except (TypeError, ValueError):
                    previous_today = 0.0
                daily_distances[today_key] = max(previous_today, incoming_today)

            # Keep the complete daily history; do not expire past leaderboard records.
            try:
                previous_balance = float(previous_record.get('balance', 0.0) or 0.0)
                if not math.isfinite(previous_balance) or previous_balance < 0:
                    previous_balance = 0.0
            except (TypeError, ValueError):
                previous_balance = 0.0
            stats[tg_id] = {
                "name": str(data.get('username') or previous_record.get('name') or 'Runner')[:80],
                "wallet": str(data.get('walletAddress') or previous_record.get('wallet') or '')[:128],
                "distance": max(previous_distance, incoming_distance),
                "dailyDistances": daily_distances,
                "balance": previous_balance
            }
            save_stats_data(stats)
        return jsonify({"success": True})
    except RuntimeError as e:
        logging.exception("Leaderboard stats sync blocked to protect existing data.")
        return jsonify({"error": str(e)}), 503
    except Exception:
        logging.exception("Leaderboard stats sync failed.")
        return jsonify({"error": "Could not safely save leaderboard progress"}), 503

def start_new_marathon():
    """Create one 30-day marathon with the approved 5,000,000 ZRL prize plan."""
    with stats_write_lock:
        state = load_marathon_state()
        today = datetime.datetime.now(datetime.timezone.utc).date()
        existing = state.get("activeCompetition")
        if isinstance(existing, dict):
            try:
                existing_end = datetime.date.fromisoformat(existing.get("endDate", ""))
            except (TypeError, ValueError):
                existing_end = today - datetime.timedelta(days=1)
            if today <= existing_end:
                return {"success": True, "alreadyActive": True, "competition": existing}
        start_day = today
        end_day = start_day + datetime.timedelta(days=29)
        competition = {
            "competitionId": "zer0life-marathon-" + start_day.strftime("%Y%m%d"),
            "startDate": start_day.isoformat(),
            "endDate": end_day.isoformat(),
            "durationDays": 30,
            "status": "active",
            "startedAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "prizePoolZrl": 5000000,
            "topPrizesZrl": {"1": 1000000, "2": 500000, "3": 250000, "4": 200000, "5": 150000},
            "sharedRemainderZrl": 2900000,
            "sharedDistribution": "equal_among_all_participants",
        }
        state["activeCompetition"] = competition
        save_marathon_state(state)
        return {"success": True, "alreadyActive": False, "competition": competition}


@api_app.route('/admin/marathon/start', methods=['POST'])
def admin_marathon_start():
    """Start a fresh 30-day competition without modifying existing user balances or stats."""
    try:
        data = request.get_json(silent=True) or {}
        admin = _verify_telegram_init_data(data.get("initData"))
        if admin["id"] != str(ADMIN_TELEGRAM_ID):
            return jsonify({"error": "Administrator access required"}), 403
        return jsonify(start_new_marathon())
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 401
    except Exception:
        logging.exception("Admin marathon start failed")
        return jsonify({"error": "Could not start marathon"}), 503


@api_app.route('/admin/marathon-roster', methods=['POST'])
def admin_marathon_roster():
    """Return competition-only ranking from daily distances to the verified admin."""
    try:
        data = request.get_json(silent=True) or {}
        admin = _verify_telegram_init_data(data.get("initData"))
        if admin["id"] != str(ADMIN_TELEGRAM_ID):
            return jsonify({"error": "Administrator access required"}), 403
        with stats_write_lock:
            stats = load_stats()
            state = load_marathon_state()
        competition = state.get("activeCompetition")
        today = datetime.datetime.now(datetime.timezone.utc).date()
        start_date = end_date = None
        if isinstance(competition, dict):
            try:
                start_date = datetime.date.fromisoformat(competition["startDate"])
                end_date = datetime.date.fromisoformat(competition["endDate"])
            except (KeyError, TypeError, ValueError):
                competition = None
        participants = []
        history_days = set()
        for telegram_id, user in stats.items():
            if not isinstance(user, dict):
                continue
            daily = user.get("dailyDistances", {})
            if not isinstance(daily, dict):
                daily = {}
            clean_daily = {}
            competition_distance = 0.0
            for day, value in daily.items():
                try:
                    if not isinstance(day, str):
                        continue
                    distance = max(0.0, float(value or 0.0))
                    clean_daily[day] = distance
                    if start_date and end_date and start_date.isoformat() <= day <= min(end_date, today).isoformat():
                        competition_distance += distance
                        if distance > 0:
                            history_days.add(day)
                except (TypeError, ValueError):
                    continue
            try:
                total_distance = max(0.0, float(user.get("distance", 0.0) or 0.0))
            except (TypeError, ValueError):
                total_distance = 0.0
            participants.append({
                "telegramId": str(telegram_id),
                "name": str(user.get("name", "Runner"))[:80],
                "lifetimeDistanceKm": round(total_distance, 2),
                "competitionDistanceKm": round(competition_distance, 2),
                "dailyDistancesKm": clean_daily,
            })
        participants.sort(key=lambda p: p["competitionDistanceKm"] if competition else p["lifetimeDistanceKm"], reverse=True)
        completed = bool(competition and end_date and today > end_date)
        return jsonify({
            "success": True,
            "competition": competition,
            "competitionCompleted": completed,
            "historicalCompleteness": "daily distance recorded per UTC date during this competition",
            "historyStart": min(history_days) if history_days else None,
            "historyEnd": max(history_days) if history_days else None,
            "participantCount": len(participants),
            "participants": participants,
        })
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 401
    except Exception:
        logging.exception("Admin marathon roster request failed")
        return jsonify({"error": "Could not load marathon roster"}), 503

@api_app.route('/leaderboard', methods=['GET'])
def get_leaderboard():
    try:
        stats = load_stats()
        period = str(request.args.get("period", "all")).lower()
        today = datetime.datetime.now(datetime.timezone.utc).date()
        if period == "daily":
            start_day = today
        elif period == "weekly":
            start_day = today - datetime.timedelta(days=6)
        elif period in ("monthly", "30d", "marathon"):
            start_day = today - datetime.timedelta(days=29)
        else:
            start_day = None

        ranked_users = []
        for telegram_id, user in stats.items():
            if not isinstance(user, dict):
                continue
            if start_day is None:
                dist = float(user.get("distance", 0.0) or 0.0)
            else:
                daily = user.get("dailyDistances", {})
                dist = sum(
                    max(0.0, float(value or 0.0))
                    for day, value in daily.items()
                    if isinstance(day, str) and start_day.isoformat() <= day <= today.isoformat()
                ) if isinstance(daily, dict) else 0.0
            ranked_users.append((user, dist))
        sorted_users = sorted(ranked_users, key=lambda item: item[1], reverse=True)

        leaderboard = []
        for index, (user, dist) in enumerate(sorted_users[:50], start=1):
            level = int(dist // 5) + 1
            
            leaderboard.append({
                "rank": index,
                "name": f"{user.get('name', 'Runner')} (Lvl {level})",
                "dist": round(dist, 2),
                "zrl": int(user.get('balance', 0.0))
            })
            
        return jsonify({
            "success": True,
            "leaderboard": leaderboard,
            "myRank": {"rank": 1}
        })
    except Exception:
        logging.exception("Leaderboard request failed.")
        return jsonify({"success": False, "error": "Leaderboard temporarily unavailable"}), 503

@api_app.route('/check-deposit', methods=['POST'])
def check_deposit():
    try:
        data = request.json
        if not data:
            return jsonify({"error": "Invalid request data"}), 400

        tg_id = str(data.get('telegramId', ''))
        
        if tg_id == ADMIN_TELEGRAM_ID:
            wallet_str = get_pool_pubkey_str()
        else:
            wallet_str = data.get('walletAddress')

        if not wallet_str:
            return jsonify({"error": "Wallet address missing"}), 400

        client = Client("https://api.mainnet-beta.solana.com")
        pubkey = Pubkey.from_string(wallet_str)
        
        sol_response = client.get_balance(pubkey)
        sol_balance = sol_response.value / (10**9) if sol_response.value else 0.0
        
        usdc_balance = 0.0
        try:
            usdc_mint = Pubkey.from_string("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")
            usdc_ata = get_associated_token_address(pubkey, usdc_mint)
            token_account_resp = client.get_token_account_balance(usdc_ata)
            if token_account_resp and token_account_resp.value:
                usdc_balance = float(token_account_resp.value.ui_amount or 0.0)
        except Exception as e:
            print("USDC balance fetch notice:", e)

        zrl_balance = 0.0
        zrl_mint_address = os.getenv('ZRL_MINT')
        if zrl_mint_address:
            try:
                zrl_mint = Pubkey.from_string(zrl_mint_address)
                zrl_ata = get_associated_token_address(pubkey, zrl_mint)
                zrl_resp = client.get_token_account_balance(zrl_ata)
                if zrl_resp and zrl_resp.value:
                    zrl_balance = float(zrl_resp.value.ui_amount or 0.0)
            except Exception as e:
                print("ZRL balance fetch notice:", e)

        return jsonify({
            "success": True, 
            "solBalance": sol_balance,
            "usdcBalance": usdc_balance,
            "zrlBalance": zrl_balance
        })
        
    except Exception as e:
        print("ERROR IN DEPOSIT CHECK:", traceback.format_exc())
        return jsonify({"error": str(e)}), 400

@api_app.route('/verify-deposit', methods=['POST'])
def verify_deposit():
    return jsonify({
        "success": False,
        "error": "Legacy deposits are disabled. Use /wallet/deposit/verify after linking Phantom.",
    }), 410

@api_app.route('/withdraw', methods=['POST'])
def withdraw():
    return jsonify({
        "success": False,
        "error": "Legacy withdrawals are disabled. Use /wallet/withdraw with a linked Phantom wallet and signed confirmation.",
    }), 410

def enqueue_telegram_update(update):
    if not bot or not bot_loop.is_running():
        raise RuntimeError("Telegram processing is unavailable")
    coroutine = dp.feed_update(bot, update)
    try:
        return asyncio.run_coroutine_threadsafe(coroutine, bot_loop)
    except Exception:
        coroutine.close()
        raise


register_telegram_webhook(
    api_app, TELEGRAM_WEBHOOK_SECRET,
    lambda data: types.Update.model_validate(data, context={"bot": bot}),
    enqueue_telegram_update,
)


async def get_start_runner_count(user_id):
    try:
        # A slow/broken recipient file must not block the bot's event loop or
        # prevent the player from receiving the launch button.
        return await asyncio.wait_for(asyncio.to_thread(save_user, user_id), timeout=1)
    except Exception as exc:
        logging.warning("Start recipient registration/statistics unavailable (%s)",
                        type(exc).__name__)
        return None


@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    total_users = await get_start_runner_count(message.from_user.id)
    start_args = (message.text or "").split(maxsplit=1)
    referral_match = re.fullmatch(r"ref_([A-Fa-f0-9]{10})", start_args[1].strip()) if len(start_args) > 1 else None
    app_url = APP_URL
    if referral_match:
        app_url += f"&ref={referral_match.group(1).upper()}"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🏃 Launch Zer0Life Run", web_app=WebAppInfo(url=app_url))]
    ])
    runner_count_line = (
        f"👥 Total Runners: <b>{total_users}</b>\n" if total_users is not None
        else "Runner statistics are temporarily unavailable.\n"
    )
    await message.answer(
        f"Yo! Welcome to <b>Zer0Life Run</b> ⚡️\n\n"
        f"{runner_count_line}"
        f"Train, walk and earn <b>ZRL</b> tokens!\n\n"
        f"Click the button below to open the app:",
        reply_markup=keyboard,
        parse_mode="HTML"
    )

@dp.message(Command("startmarathon"))
async def cmd_start_marathon(message: types.Message):
    """Admin-only Telegram command to start the approved 30-day marathon."""
    if message.from_user is None or str(message.from_user.id) != str(ADMIN_TELEGRAM_ID):
        await message.answer("Administrator access required.")
        return
    try:
        result = await asyncio.to_thread(start_new_marathon)
        competition = result["competition"]
        if result.get("alreadyActive"):
            await message.answer(
                "A marathon is already active. No second marathon was created.\\n"
                f"Competition: {competition.get('competitionId')}\\n"
                f"Ends: {competition.get('endDate')}"
            )
            return
        await message.answer(
            "🏁 NEW ZER0LIFE MARATHON STARTED\\n"
            f"Competition: {competition['competitionId']}\\n"
            f"Period: {competition['startDate']} — {competition['endDate']} (30 days)\\n"
            "Prize pool: 5,000,000 ZRL\\n"
            "1st: 1,000,000 | 2nd: 500,000 | 3rd: 250,000 | 4th: 200,000 | 5th: 150,000 ZRL\\n"
            "Remaining 2,900,000 ZRL is shared equally among all participants.\\n"
            "No balances have been credited; this records the competition and prize rules."
        )
    except Exception:
        logging.exception("Could not start marathon from Telegram command")
        await message.answer("Could not start marathon. No changes were confirmed; please retry later.")



@dp.message(Command("zrlupdates"))
async def cmd_zrl_updates(message: types.Message):
    if message.from_user is None:
        return
    try:
        count = presale_subscribers.set(message.from_user.id, True)
        save_user(message.from_user.id)
        await message.answer("🔔 You are subscribed to ZRL Pre-Sale updates. Send /stopzrl to unsubscribe.")
    except Exception:
        logging.exception("Could not subscribe user to ZRL updates.")
        await message.answer("Could not save your subscription. Please try again later.")

@dp.message(Command("stopzrl"))
async def cmd_stop_zrl_updates(message: types.Message):
    if message.from_user is None:
        return
    try:
        presale_subscribers.set(message.from_user.id, False)
        await message.answer("ZRL Pre-Sale updates stopped. Send /zrlupdates to subscribe again.")
    except Exception:
        logging.exception("Could not unsubscribe user from ZRL updates.")
        await message.answer("Could not update your subscription. Please try again later.")

@dp.message(Command("testzrlpresale"))
async def cmd_test_zrl_presale(message: types.Message):
    """Admin-only delivery test; sends only to the administrator, never to subscribers."""
    if message.from_user is None or str(message.from_user.id) != str(ADMIN_TELEGRAM_ID):
        await message.answer("Administrator access required.")
        return
    if not bot:
        await message.answer("Bot delivery is unavailable.")
        return
    try:
        await bot.send_message(
            chat_id=int(ADMIN_TELEGRAM_ID),
            text=(
                "✅ <b>ZRL Pre-Sale Telegram delivery test</b>\n\n"
                "Your bot can send direct messages. This is a private test; "
                "no other subscribers were contacted."
            ),
            parse_mode="HTML",
        )
        await message.answer("Test message sent privately to the administrator.")
    except Exception:
        logging.exception("ZRL pre-sale private delivery test failed.")
        await message.answer("Test delivery failed. Check the Render application logs.")

@dp.message(Command("sendzrlpresale"))
async def cmd_send_zrl_presale(message: types.Message):
    if message.from_user is None or str(message.from_user.id) != str(ADMIN_TELEGRAM_ID):
        await message.answer("Administrator access required.")
        return
    result = await send_zrl_presale_reminder()
    await message.answer(
        "ZRL Pre-Sale announcement finished.\\n"
        f"Sent: {result['sent']}\\nFailed: {result['failed']}"
    )

@dp.message(Command("stopreminders"))
async def cmd_stop_launch_reminders(message: types.Message):
    if message.from_user is None:
        return
    try:
        launch_reminder_preferences.set_enabled(message.from_user.id, False)
    except Exception:
        logging.exception("Could not save launch reminder opt-out.")
        await message.answer(
            "I couldn't save your reminder preference. Please try again later."
        )
        return
    await message.answer(
        "Launch reminders are stopped. Send /startreminders to receive them again."
    )

@dp.message(Command("startreminders"))
async def cmd_start_launch_reminders(message: types.Message):
    if message.from_user is None:
        return
    try:
        launch_reminder_preferences.set_enabled(message.from_user.id, True)
        save_user(message.from_user.id)
    except Exception:
        logging.exception("Could not save launch reminder opt-in.")
        await message.answer(
            "I couldn't update your reminder preference. Please try again later."
        )
        return
    await message.answer("Launch reminders are enabled.")

def setup_webhook_sync():
    if bot and RENDER_URL:
        async def configure():
            await configure_telegram_webhook(bot, RENDER_URL, TELEGRAM_WEBHOOK_SECRET)
            # The chat menu is separate from message delivery; its failure must not
            # undo a successful webhook or claim that registration failed.
            try:
                await asyncio.wait_for(bot.set_chat_menu_button(
                    menu_button=MenuButtonWebApp(
                        text="🏃 Zer0Life Run", web_app=WebAppInfo(url=APP_URL),
                    )
                ), timeout=10)
            except Exception as exc:
                logging.warning("Telegram chat menu setup failed (%s)", type(exc).__name__)

        coroutine = configure()
        try:
            # Do not hold HTTP startup for a slow Telegram connection.
            asyncio.run_coroutine_threadsafe(coroutine, bot_loop)
        except Exception as exc:
            coroutine.close()
            logging.error("Could not schedule Telegram setup (%s)", type(exc).__name__)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, stream=sys.stdout)
    
    # Preserve existing leaderboard records and participant progress on every startup.

    if TOKEN:
        setup_webhook_sync()
        start_periodic_notifications()
    
    port = int(os.environ.get("PORT", 10000))
    api_app.run(host="0.0.0.0", port=port)
