#!/usr/bin/env python3
"""
بوت استضافة بوتات Telegram - نسخة كاملة ومعدلة
"""

import asyncio
import datetime as dt
import html
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
import zipfile
from pathlib import Path

import aiosqlite
from aiogram import Bot, Dispatcher, Router, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, CallbackQuery, LabeledPrice, PreCheckoutQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder

# =========================
# Config
# =========================
BOT_TOKEN = os.getenv("BOT_TOKEN", "9071316259:AAH7KfPcNZ8dIcEZxFwKZGYM9-8b-AZc0U4")

ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "6540758881").split(",") if x.strip().isdigit()}
ADMIN_CONTACT_USERNAME = os.getenv("ADMIN_CONTACT_USERNAME", "ZOROCOMSS")

BASE_DIR = Path(__file__).resolve().parent
UPLOADS_DIR = BASE_DIR / "uploaded_bots"
DB_PATH = BASE_DIR / "database.db"

USE_DOCKER = os.getenv("USE_DOCKER", "0").lower() in {"1", "true", "yes", "on"}
DOCKER_IMAGE = os.getenv("DOCKER_IMAGE", "python:3.11-slim")
DOCKER_NETWORK = os.getenv("DOCKER_NETWORK", "bridge")

MAX_ZIP_MB = int(os.getenv("MAX_ZIP_MB", "100"))
MAX_ZIP_FILES = int(os.getenv("MAX_ZIP_FILES", "2000"))
MAX_EXTRACTED_MB = int(os.getenv("MAX_EXTRACTED_MB", "1024"))

TOKEN_RE = re.compile(r"^\d{6,15}:[A-Za-z0-9_-]{20,}$")

UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

_running_processes: dict[int, subprocess.Popen] = {}
_docker_containers: dict[int, str] = {}


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def now_iso() -> str:
    return utcnow().isoformat()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def safe_filename(name: str) -> str:
    name = Path(name).name
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    return name[:128]


def valid_main_file(name: str) -> bool:
    if not name or not name.endswith(".py"):
        return False
    p = Path(name)
    return len(p.parts) == 1 and p.name == name


# =========================
# Database
# =========================
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    points INTEGER NOT NULL DEFAULT 0,
    vip INTEGER NOT NULL DEFAULT 0,
    referred_by INTEGER,
    last_daily TEXT,
    joined_at TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS force_channels (
    chat_id TEXT PRIMARY KEY,
    title TEXT
);

CREATE TABLE IF NOT EXISTS bots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    file_path TEXT,
    file_name TEXT,
    main_file TEXT,
    bot_name TEXT,
    bot_token TEXT,
    status TEXT DEFAULT 'pending',
    pid INTEGER,
    container_name TEXT,
    package_id INTEGER,
    price_points INTEGER NOT NULL DEFAULT 0,
    duration_days INTEGER NOT NULL DEFAULT 30,
    ram_mb INTEGER NOT NULL DEFAULT 256,
    cpu_percent INTEGER NOT NULL DEFAULT 50,
    disk_mb INTEGER NOT NULL DEFAULT 500,
    expires_at TEXT,
    reminder_sent INTEGER NOT NULL DEFAULT 0,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS packages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    price_points INTEGER NOT NULL,
    duration_days INTEGER NOT NULL DEFAULT 30,
    ram_mb INTEGER NOT NULL,
    cpu_percent INTEGER NOT NULL,
    disk_mb INTEGER NOT NULL,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS points_links (
    code TEXT PRIMARY KEY,
    points INTEGER NOT NULL,
    created_by INTEGER,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS points_link_redemptions (
    code TEXT,
    user_id INTEGER,
    redeemed_at TEXT,
    PRIMARY KEY (code, user_id)
);

CREATE TABLE IF NOT EXISTS payments (
    charge_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    points INTEGER NOT NULL,
    stars INTEGER NOT NULL,
    created_at TEXT
);
"""

DEFAULT_SETTINGS = {
    "daily_reward_enabled": "1",
    "daily_reward_amount": "5",
    "referral_reward": "10",
    "stars_per_point": "1",
}


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA)

        bot_cols = {row[1] for row in await (await db.execute("PRAGMA table_info(bots)")).fetchall()}
        if "duration_days" not in bot_cols:
            await db.execute("ALTER TABLE bots ADD COLUMN duration_days INTEGER NOT NULL DEFAULT 30")
        if "container_name" not in bot_cols:
            await db.execute("ALTER TABLE bots ADD COLUMN container_name TEXT")

        pkg_cols = {row[1] for row in await (await db.execute("PRAGMA table_info(packages)")).fetchall()}
        if "duration_days" not in pkg_cols:
            await db.execute("ALTER TABLE packages ADD COLUMN duration_days INTEGER NOT NULL DEFAULT 30")

        for key, value in DEFAULT_SETTINGS.items():
            await db.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)",
                (key, value),
            )
        await db.commit()


async def get_setting(key: str, default: str = "") -> str:
    async with aiosqlite.connect(DB_PATH) as db:
        row = await (await db.execute("SELECT value FROM settings WHERE key=?", (key,))).fetchone()
        return row[0] if row else default


async def set_setting(key: str, value: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO settings(key,value) VALUES(?,?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
            (key, value),
        )
        await db.commit()


async def get_or_create_user(user_id: int, username: str, referred_by: int | None):
    async with aiosqlite.connect(DB_PATH) as db:
        row = await (await db.execute("SELECT user_id FROM users WHERE user_id=?", (user_id,))).fetchone()
        if row:
            await db.execute("UPDATE users SET username=? WHERE user_id=?", (username, user_id))
            await db.commit()
            return False

        if referred_by == user_id:
            referred_by = None
        if referred_by is not None:
            exists = await (await db.execute("SELECT 1 FROM users WHERE user_id=?", (referred_by,))).fetchone()
            if not exists:
                referred_by = None

        await db.execute(
            """INSERT INTO users(user_id,username,points,vip,referred_by,joined_at)
               VALUES(?,?,?,?,?,?)""",
            (user_id, username, 0, 0, referred_by, now_iso()),
        )
        await db.commit()
        return True


async def get_user(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        return await (await db.execute("SELECT * FROM users WHERE user_id=?", (user_id,))).fetchone()


async def update_points(user_id: int, delta: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET points=MAX(0, points+?) WHERE user_id=?", (delta, user_id))
        await db.commit()


async def claim_daily(user_id: int, amount: int) -> bool:
    today = dt.date.today().isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        row = await (await db.execute("SELECT last_daily FROM users WHERE user_id=?", (user_id,))).fetchone()
        if row and row[0] == today:
            return False
        await db.execute("UPDATE users SET points=points+?,last_daily=? WHERE user_id=?", (amount, today, user_id))
        await db.commit()
        return True


async def get_all_user_ids():
    async with aiosqlite.connect(DB_PATH) as db:
        rows = await (await db.execute("SELECT user_id FROM users")).fetchall()
        return [r[0] for r in rows]


async def add_force_channel(chat_id: str, title: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR REPLACE INTO force_channels(chat_id,title) VALUES(?,?)", (chat_id, title))
        await db.commit()


async def remove_force_channel(chat_id: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM force_channels WHERE chat_id=?", (chat_id,))
        await db.commit()


async def list_force_channels():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        return await (await db.execute("SELECT * FROM force_channels ORDER BY title")).fetchall()


async def create_bot_upload(user_id, file_path, file_name, main_file, bot_name,
                            bot_token, package_id, price_points, duration_days,
                            ram_mb, cpu_percent, disk_mb):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """INSERT INTO bots(
                user_id,file_path,file_name,main_file,bot_name,bot_token,status,
                package_id,price_points,duration_days,ram_mb,cpu_percent,disk_mb,created_at
            ) VALUES(?,?,?,?,?,?, 'pending',?,?,?,?,?,?,?)""",
            (
                user_id, str(file_path), file_name, main_file, bot_name, bot_token,
                package_id, price_points, duration_days, ram_mb, cpu_percent, disk_mb, now_iso()
            ),
        )
        await db.commit()
        return cur.lastrowid


async def get_bot(bot_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        return await (await db.execute("SELECT * FROM bots WHERE id=?", (bot_id,))).fetchone()


async def get_user_bots(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        return await (await db.execute("SELECT * FROM bots WHERE user_id=? ORDER BY id DESC", (user_id,))).fetchall()


async def get_pending_bots():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        return await (await db.execute("SELECT * FROM bots WHERE status='pending' ORDER BY id ASC")).fetchall()


async def set_bot_status(bot_id: int, status: str, pid=None, container_name=None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE bots SET status=?, pid=?, container_name=? WHERE id=?",
            (status, pid, container_name, bot_id),
        )
        await db.commit()


async def activate_bot(bot_id: int):
    record = await get_bot(bot_id)
    days = int(record["duration_days"] or 30)
    expires = (utcnow() + dt.timedelta(days=days)).isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE bots SET status='approved', expires_at=?, reminder_sent=0 WHERE id=?",
            (expires, bot_id),
        )
        await db.commit()
    return expires


async def renew_bot(bot_id: int):
    record = await get_bot(bot_id)
    if not record:
        return None

    days = int(record["duration_days"] or 30)
    now = utcnow()
    try:
        current = dt.datetime.fromisoformat(record["expires_at"]) if record["expires_at"] else now
    except (TypeError, ValueError):
        current = now

    base = max(current, now)
    expires = (base + dt.timedelta(days=days)).isoformat()

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE bots SET expires_at=?, reminder_sent=0 WHERE id=?",
            (expires, bot_id),
        )
        await db.commit()
    return expires


async def get_bots_needing_reminder(threshold_iso: str):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        return await (await db.execute(
            """SELECT * FROM bots
               WHERE status IN('approved','running','stopped','crashed')
               AND expires_at IS NOT NULL
               AND expires_at<=?
               AND reminder_sent=0""",
            (threshold_iso,),
        )).fetchall()


async def mark_reminder_sent(bot_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE bots SET reminder_sent=1 WHERE id=?", (bot_id,))
        await db.commit()


async def get_expired_bots(now_iso_value: str):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        return await (await db.execute(
            """SELECT * FROM bots
               WHERE expires_at IS NOT NULL
               AND expires_at<=?""",
            (now_iso_value,),
        )).fetchall()


async def delete_bot_record(bot_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM bots WHERE id=?", (bot_id,))
        await db.commit()


async def create_package(name, price_points, duration_days, ram_mb, cpu_percent, disk_mb):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """INSERT INTO packages
               (name,price_points,duration_days,ram_mb,cpu_percent,disk_mb,created_at)
               VALUES(?,?,?,?,?,?,?)""",
            (name, price_points, duration_days, ram_mb, cpu_percent, disk_mb, now_iso()),
        )
        await db.commit()
        return cur.lastrowid


async def list_packages():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        return await (await db.execute("SELECT * FROM packages ORDER BY price_points ASC")).fetchall()


async def get_package(package_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        return await (await db.execute("SELECT * FROM packages WHERE id=?", (package_id,))).fetchone()


async def delete_package(package_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM packages WHERE id=?", (package_id,))
        await db.commit()


async def create_points_link(code, points, created_by):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO points_links (code,points,created_by,created_at) VALUES(?,?,?,?)",
            (code, points, created_by, now_iso()),
        )
        await db.commit()


async def redeem_points_link(code, user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        row = await (await db.execute(
            "SELECT 1 FROM points_link_redemptions WHERE code=? AND user_id=?",
            (code, user_id),
        )).fetchone()
        if row:
            return False

        link = await (await db.execute("SELECT points FROM points_links WHERE code=?", (code,))).fetchone()
        if not link:
            return None

        await db.execute(
            "INSERT INTO points_link_redemptions(code,user_id,redeemed_at) VALUES(?,?,?)",
            (code, user_id, now_iso()),
        )
        await db.execute("UPDATE users SET points=points+? WHERE user_id=?", (int(link[0]), user_id))
        await db.commit()
        return int(link[0])


def folder_size_mb(path: Path) -> float:
    total = 0
    for root, _, files in os.walk(path):
        for filename in files:
            try:
                total += (Path(root) / filename).stat().st_size
            except OSError:
                pass
    return total / (1024 * 1024)


def safe_extract_zip(zip_path: Path, extract_to: Path, max_files: int, max_extracted_mb: int):
    extract_root = extract_to.resolve()
    total_uncompressed = 0

    with zipfile.ZipFile(zip_path, "r") as zf:
        members = zf.infolist()
        if len(members) > max_files:
            raise ValueError("عدد ملفات ZIP أكبر من الحد المسموح.")

        for member in members:
            name = member.filename
            target = (extract_root / name).resolve()
            try:
                target.relative_to(extract_root)
            except ValueError:
                raise ValueError("ZIP يحتوي على مسار غير آمن.")

            if name.startswith("/") or name.startswith("\\"):
                raise ValueError("مسار غير مسموح.")

            total_uncompressed += member.file_size
            if total_uncompressed > max_extracted_mb * 1024 * 1024:
                raise ValueError("حجم الملفات بعد فك الضغط تجاوز حد الباقة.")

        zf.extractall(extract_root)


async def ensure_requirements(bot_dir: Path, log_path: Path) -> Path:
    bot_dir.mkdir(parents=True, exist_ok=True)
    req = bot_dir / "requirements.txt"
    marker = bot_dir / ".requirements_installed"

    if req.exists() and not marker.exists():
        with log_path.open("a", encoding="utf-8", errors="ignore") as log:
            log.write("\n[System] Installing requirements.txt...\n")
            log.flush()
            result = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-m", "pip", "install", "--no-cache-dir", "-r", str(req)],
                stdout=log,
                stderr=subprocess.STDOUT,
                check=False,
            )
        if result.returncode != 0:
            raise RuntimeError("فشل تثبيت requirements.txt. راجع ملف الـ Log.")
        try:
            marker.write_text("ok", encoding="utf-8")
        except OSError:
            pass

    return Path(sys.executable)


async def start_bot(bot_id: int):
    record = await get_bot(bot_id)
    if not record:
        return False, "❌ البوت غير موجود."

    if record["status"] == "running":
        alive = await is_bot_alive(record)
        if alive:
            return False, "⚠️ البوت يعمل بالفعل."
        await set_bot_status(bot_id, "crashed", None, None)

    if record["expires_at"]:
        try:
            if dt.datetime.fromisoformat(record["expires_at"]) <= utcnow():
                return False, "❌ انتهت مدة اشتراك البوت. جدد أولاً ليتم تشغيله."
        except ValueError:
            pass

    file_path = Path(record["file_path"]).resolve()
    if not file_path.exists():
        return False, "❌ الملف الرئيسي غير موجود."

    bot_dir = file_path.parent
    log_path = bot_dir / "bot.log"

    try:
        python_bin = await ensure_requirements(bot_dir, log_path)
    except Exception as exc:
        return False, f"❌ خطأ أثناء تجهيز البيئة: {exc}"

    env = os.environ.copy()
    env["BOT_TOKEN"] = record["bot_token"] or ""

    log = log_path.open("a", encoding="utf-8", errors="ignore")
    log.write(f"\n[{now_iso()}] Starting bot process\n")
    log.flush()

    try:
        process = subprocess.Popen(
            [str(python_bin), str(file_path)],
            cwd=str(bot_dir),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=(os.name != "nt"),
        )
    except Exception as e:
        log.close()
        return False, f"❌ فشل تشغيل السيرفر للبوت: {e}"
    finally:
        log.close()

    _running_processes[bot_id] = process
    await set_bot_status(bot_id, "running", process.pid, None)
    return True, "✅ تم تشغيل البوت بنجاح."


async def stop_bot(bot_id: int):
    record = await get_bot(bot_id)
    if not record:
        return False

    process = _running_processes.pop(bot_id, None)
    pid = process.pid if process else record["pid"]

    if process:
        try:
            if process.poll() is None:
                if os.name != "nt":
                    os.killpg(os.getpgid(process.pid), signal.SIGTERM)
                else:
                    process.terminate()
                await asyncio.sleep(1)
                if process.poll() is None:
                    process.kill()
        except Exception:
            pass
    elif pid and os.name != "nt":
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass

    await set_bot_status(bot_id, "stopped", None, None)
    return True


async def is_bot_alive(record) -> bool:
    process = _running_processes.get(record["id"])
    if process:
        return process.poll() is None
    if record["pid"]:
        try:
            os.kill(int(record["pid"]), 0)
            return True
        except OSError:
            return False
    return False


async def delete_bot_files(bot_id: int):
    record = await get_bot(bot_id)
    if not record:
        return

    await stop_bot(bot_id)

    if record["file_path"]:
        bot_dir = Path(record["file_path"]).parent
        try:
            bot_dir.resolve().relative_to(UPLOADS_DIR.resolve())
            if bot_dir.exists():
                await asyncio.to_thread(shutil.rmtree, bot_dir, True)
        except ValueError:
            logging.error("Refusing to delete path outside uploads: %s", bot_dir)


# =========================
# Background Workers
# =========================
async def process_monitor_worker():
    while True:
        try:
            async with aiosqlite.connect(DB_PATH) as db:
                db.row_factory = aiosqlite.Row
                records = await (await db.execute("SELECT * FROM bots WHERE status='running'")).fetchall()

            for record in records:
                alive = await is_bot_alive(record)
                if not alive:
                    logging.warning("Bot %s crashed/stopped.", record["id"])
                    await set_bot_status(record["id"], "crashed", None, None)
        except Exception:
            pass
        await asyncio.sleep(20)


async def expiry_worker(bot: Bot):
    while True:
        try:
            now = utcnow()
            reminder_threshold = (now + dt.timedelta(days=1)).isoformat()
            for record in await get_bots_needing_reminder(reminder_threshold):
                try:
                    await bot.send_message(
                        record["user_id"],
                        f"⚠️ <b>تنبيه باقتراب انتهاء الاستضافة:</b>\n"
                        f"بوت «{html.escape(record['bot_name'])}» سينتهي اشتراكه في {record['expires_at'][:10]}.\n"
                        f"يرجى التجديد لتفادي إيقافه وحذفه نهائياً من السيرفر.",
                    )
                except Exception:
                    pass
                await mark_reminder_sent(record["id"])

            for record in await get_expired_bots(now.isoformat()):
                await delete_bot_files(record["id"])
                await delete_bot_record(record["id"])
                try:
                    await bot.send_message(
                        record["user_id"],
                        f"🚨 <b>تم حذف البوت نهائياً!</b>\n"
                        f"تم إيقاف وحذف بوت «{html.escape(record['bot_name'])}» وجميع ملفاته من السيرفر "
                        f"بسبب انتهاء فترة الاستضافة المحددة للباقة دون تجديد.",
                    )
                except Exception:
                    pass
        except Exception:
            logging.exception("Expiry worker error")

        await asyncio.sleep(60)


# =========================
# Subscription
# =========================
async def check_subscription(bot: Bot, user_id: int):
    missing = []
    for channel in await list_force_channels():
        try:
            member = await bot.get_chat_member(channel["chat_id"], user_id)
            if member.status in {"left", "kicked"}:
                missing.append(channel)
        except Exception:
            continue
    return missing


def subscription_kb(missing):
    b = InlineKeyboardBuilder()
    for ch in missing:
        cid = str(ch["chat_id"])
        url = f"https://t.me/{cid[1:]}" if cid.startswith("@") else f"https://t.me/{cid}"
        b.button(text=f"📢 {ch['title']}", url=url)
    b.button(text="✅ تأكيد الاشتراك", callback_data="check_sub")
    b.adjust(1)
    return b.as_markup()


# =========================
# Keyboards
# =========================
def user_menu():
    b = InlineKeyboardBuilder()
    b.button(text="🤖 رفع بوت", callback_data="user_upload_bot")
    b.button(text="🎁 الهدية اليومية", callback_data="user_daily")
    b.button(text="👥 الإحالة", callback_data="user_referral")
    b.button(text="📂 بوتاتي", callback_data="user_my_bots")
    b.button(text="⭐ شراء نقاط", callback_data="user_buy_points")
    if ADMIN_CONTACT_USERNAME:
        b.button(text="💬 تواصل مع الأدمن", url=f"https://t.me/{ADMIN_CONTACT_USERNAME}")
    b.adjust(2, 2, 2)
    return b.as_markup()


def back_user():
    b = InlineKeyboardBuilder()
    b.button(text="⬅️ رجوع", callback_data="user_menu")
    return b.as_markup()


def admin_menu():
    b = InlineKeyboardBuilder()
    b.button(text="📢 رسالة للجميع", callback_data="admin_broadcast")
    b.button(text="📌 إضافة قناة", callback_data="admin_add_channel")
    b.button(text="🗑 إزالة قناة", callback_data="admin_remove_channel")
    b.button(text="🎁 إعدادات الهدية", callback_data="admin_daily_settings")
    b.button(text="👥 سعر الإحالة", callback_data="admin_set_referral_price")
    b.button(text="📦 إدارة الباقات", callback_data="admin_packages")
    b.button(text="⭐ سعر النقاط", callback_data="admin_set_points_price")
    b.button(text="🔗 رابط نقاط", callback_data="admin_create_points_link")
    b.button(text="📥 طلبات الرفع", callback_data="admin_pending_bots")
    b.adjust(1, 2, 2, 2, 2)
    return b.as_markup()


def back_admin():
    b = InlineKeyboardBuilder()
    b.button(text="⬅️ لوحة الأدمن", callback_data="admin_menu")
    return b.as_markup()


def package_select(packages):
    b = InlineKeyboardBuilder()
    for p in packages:
        b.button(
            text=f"📦 {p['name']} | {p['price_points']} نقطة ({p['duration_days']} يوم)",
            callback_data=f"select_package:{p['id']}",
        )
    b.button(text="⬅️ رجوع", callback_data="user_menu")
    b.adjust(1)
    return b.as_markup()


def my_bots_kb(bots):
    b = InlineKeyboardBuilder()
    for bot in bots:
        emoji = {
            "running": "🟢",
            "stopped": "🔴",
            "approved": "🟡",
            "pending": "⏳",
            "crashed": "⚠️",
        }.get(bot["status"], "❔")
        b.button(text=f"{emoji} {bot['bot_name']}", callback_data=f"bot_manage:{bot['id']}")
    b.button(text="⬅️ رجوع", callback_data="user_menu")
    b.adjust(1)
    return b.as_markup()


def bot_manage_kb(record):
    b = InlineKeyboardBuilder()
    if record["status"] == "running":
        b.button(text="⏹ إيقاف", callback_data=f"bot_stop:{record['id']}")
        b.button(text="🔄 إعادة تشغيل", callback_data=f"bot_restart:{record['id']}")
    elif record["status"] in {"stopped", "approved", "crashed"}:
        b.button(text="▶️ تشغيل", callback_data=f"bot_start:{record['id']}")
        if record["status"] == "crashed":
            b.button(text="🔄 إعادة تشغيل", callback_data=f"bot_restart:{record['id']}")

    if record["status"] in {"approved", "running", "stopped", "crashed"}:
        b.button(
            text=f"🔁 تجديد ({record['price_points']} نقطة / {record['duration_days']} يوم)",
            callback_data=f"bot_renew:{record['id']}",
        )
        b.button(text="📄 Log", callback_data=f"bot_log:{record['id']}")

    b.button(text="🗑 حذف", callback_data=f"bot_delete:{record['id']}")
    b.button(text="⬅️ بوتاتي", callback_data="user_my_bots")
    b.adjust(2, 2, 1, 1)
    return b.as_markup()


def approval_kb(bot_id):
    b = InlineKeyboardBuilder()
    b.button(text="✅ قبول", callback_data=f"approve_bot:{bot_id}")
    b.button(text="❌ رفض", callback_data=f"reject_bot:{bot_id}")
    b.adjust(2)
    return b.as_markup()


def package_admin_kb(packages):
    b = InlineKeyboardBuilder()
    for p in packages:
        b.button(
            text=f"📦 {p['name']} ({p['price_points']} نقطة - {p['duration_days']} يوم)",
            callback_data=f"package_view:{p['id']}",
        )
    b.button(text="➕ إضافة باقة جديدة", callback_data="admin_add_package")
    b.button(text="⬅️ رجوع", callback_data="admin_menu")
    b.adjust(1)
    return b.as_markup()


# =========================
# States
# =========================
class AdminStates(StatesGroup):
    waiting_broadcast = State()
    waiting_channel_add = State()
    waiting_channel_remove = State()
    waiting_daily_amount = State()
    waiting_referral_price = State()
    waiting_points_price = State()
    waiting_points_link_amount = State()
    waiting_package_name = State()
    waiting_package_price = State()
    waiting_package_days = State()
    waiting_package_limits = State()


class UserStates(StatesGroup):
    waiting_bot_name = State()
    waiting_bot_token = State()
    waiting_main_filename = State()
    waiting_bot_file = State()
    waiting_buy_points_amount = State()


# =========================
# Admin Router
# =========================
admin_router = Router()
admin_router.message.filter(lambda m: is_admin(m.from_user.id))
admin_router.callback_query.filter(lambda c: is_admin(c.from_user.id))


@admin_router.message(Command("admin"))
async def admin_cmd(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("🛠 <b>لوحة تحكم الأدمن</b>", reply_markup=admin_menu())


@admin_router.callback_query(F.data == "admin_menu")
async def admin_menu_cb(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("🛠 <b>لوحة تحكم الأدمن</b>", reply_markup=admin_menu())


@admin_router.callback_query(F.data == "admin_broadcast")
async def admin_broadcast_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_broadcast)
    await callback.message.edit_text("📢 أرسل الرسالة التي تريد نشرها للجميع:", reply_markup=back_admin())


@admin_router.message(AdminStates.waiting_broadcast)
async def admin_broadcast(message: Message, state: FSMContext):
    await state.clear()
    sent = 0
    for uid in await get_all_user_ids():
        try:
            await message.copy_to(uid)
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            pass
    await message.answer(f"✅ تم الإرسال إلى {sent} مستخدم.", reply_markup=admin_menu())


@admin_router.callback_query(F.data == "admin_add_channel")
async def admin_add_channel_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_channel_add)
    await callback.message.edit_text("📌 أرسل معرف القناة (مثال: @mychannel):", reply_markup=back_admin())


@admin_router.message(AdminStates.waiting_channel_add)
async def admin_add_channel(message: Message, state: FSMContext, bot: Bot):
    cid = message.text.strip()
    try:
        chat = await bot.get_chat(cid)
        title = chat.title or cid
    except Exception:
        title = cid
    await add_force_channel(cid, title)
    await state.clear()
    await message.answer(f"✅ تمت إضافة: {html.escape(title)}", reply_markup=admin_menu())


@admin_router.callback_query(F.data == "admin_remove_channel")
async def admin_remove_channel_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_channel_remove)
    await callback.message.edit_text("🗑 أرسل معرف القناة المراد حذفها:", reply_markup=back_admin())


@admin_router.message(AdminStates.waiting_channel_remove)
async def admin_remove_channel(message: Message, state: FSMContext):
    await remove_force_channel(message.text.strip())
    await state.clear()
    await message.answer("✅ تم حذف القناة بنجاح.", reply_markup=admin_menu())


@admin_router.callback_query(F.data == "admin_daily_settings")
async def admin_daily_settings(callback: CallbackQuery):
    enabled = await get_setting("daily_reward_enabled", "1") == "1"
    b = InlineKeyboardBuilder()
    b.button(text="🔴 تعطيل" if enabled else "🟢 تفعيل", callback_data="admin_daily_toggle")
    b.button(text="✏️ تعديل القيمة", callback_data="admin_daily_amount")
    b.button(text="⬅️ رجوع", callback_data="admin_menu")
    b.adjust(1)
    await callback.message.edit_text(
        f"🎁 الهدية اليومية: {'مفعلة' if enabled else 'معطلة'}\n"
        f"القيمة: {await get_setting('daily_reward_amount','5')} نقطة",
        reply_markup=b.as_markup(),
    )


@admin_router.callback_query(F.data == "admin_daily_toggle")
async def admin_daily_toggle(callback: CallbackQuery):
    current = await get_setting("daily_reward_enabled", "1")
    await set_setting("daily_reward_enabled", "0" if current == "1" else "1")
    await callback.answer("تم التعديل.")
    await admin_daily_settings(callback)


@admin_router.callback_query(F.data == "admin_daily_amount")
async def admin_daily_amount_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_daily_amount)
    await callback.message.edit_text("🎁 أرسل عدد نقاط الهدية اليومية:", reply_markup=back_admin())


@admin_router.message(AdminStates.waiting_daily_amount)
async def admin_daily_amount(message: Message, state: FSMContext):
    if not message.text.isdigit() or not 0 <= int(message.text) <= 100000:
        await message.answer("⚠️ أدخل رقمًا صالحاً.")
        return
    await set_setting("daily_reward_amount", message.text)
    await state.clear()
    await message.answer("✅ تم تحديث قيمة الهدية.", reply_markup=admin_menu())


@admin_router.callback_query(F.data == "admin_set_referral_price")
async def admin_referral_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_referral_price)
    await callback.message.edit_text("👥 أرسل عدد نقاط مكافأة الإحالة الجديدة:\nمثال: 10", reply_markup=back_admin())


@admin_router.message(AdminStates.waiting_referral_price)
async def admin_referral(message: Message, state: FSMContext):
    if not message.text.strip().isdigit():
        await message.answer("⚠️ يرجى إدخال رقم صحيح فقط.")
        return
    await set_setting("referral_reward", message.text.strip())
    await state.clear()
    await message.answer(f"✅ تم تحديث مكافأة الإحالة إلى: {message.text.strip()} نقطة.", reply_markup=admin_menu())


@admin_router.callback_query(F.data == "admin_set_points_price")
async def admin_points_price_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_points_price)
    await callback.message.edit_text(
        "⭐ أرسل سعر النقطة الواحدة بنجوم تيليجرام (Stars):\nمثال: 1 (أي أن كل 1 نقطة تعادل 1 نجمة)",
        reply_markup=back_admin(),
    )


@admin_router.message(AdminStates.waiting_points_price)
async def admin_points_price(message: Message, state: FSMContext):
    try:
        val = float(message.text.strip())
        if val <= 0:
            raise ValueError
    except ValueError:
        await message.answer("⚠️ يرجى إدخال رقم صحيح أو عشري أكبر من 0 (مثال: 1 أو 0.5).")
        return
    await set_setting("stars_per_point", str(val))
    await state.clear()
    await message.answer(f"✅ تم تحديث سعر النقطة إلى: {val} نجمة.", reply_markup=admin_menu())


@admin_router.callback_query(F.data == "admin_create_points_link")
async def admin_points_link_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_points_link_amount)
    await callback.message.edit_text("🔗 أرسل عدد النقاط لإنشاء رابط هدية:\nمثال: 100", reply_markup=back_admin())


@admin_router.message(AdminStates.waiting_points_link_amount)
async def admin_points_link(message: Message, state: FSMContext, bot: Bot):
    if not message.text.isdigit() or int(message.text) <= 0:
        await message.answer("⚠️ أدخل رقمًا صحيحًا.")
        return

    points = int(message.text)
    code = uuid.uuid4().hex[:12]
    await create_points_link(code, points, message.from_user.id)
    me = await bot.get_me()

    await state.clear()
    await message.answer(
        f"✅ <b>تم إنشاء رابط النقاط بنجاح:</b>\n"
        f"https://t.me/{me.username}?start=points_{code}\n\n"
        f"⭐ القيمة: {points} نقطة",
        reply_markup=admin_menu(),
    )


@admin_router.callback_query(F.data == "admin_packages")
async def admin_packages_cb(callback: CallbackQuery):
    packages = await list_packages()
    await callback.message.edit_text("📦 <b>إدارة الباقات:</b>", reply_markup=package_admin_kb(packages))


@admin_router.callback_query(F.data == "admin_add_package")
async def admin_add_package_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_package_name)
    await callback.message.edit_text("📦 أرسل اسم الباقة الجديدة:", reply_markup=back_admin())


@admin_router.message(AdminStates.waiting_package_name)
async def admin_pkg_name(message: Message, state: FSMContext):
    name = message.text.strip()[:64]
    if not name:
        await message.answer("⚠️ الاسم مطلوب.")
        return
    await state.update_data(name=name)
    await state.set_state(AdminStates.waiting_package_price)
    await message.answer("💰 أرسل سعر الباقة بالنقاط:")


@admin_router.message(AdminStates.waiting_package_price)
async def admin_pkg_price(message: Message, state: FSMContext):
    if not message.text.isdigit() or int(message.text) < 0:
        await message.answer("⚠️ أدخل رقمًا صحيحًا.")
        return
    await state.update_data(price=int(message.text))
    await state.set_state(AdminStates.waiting_package_days)
    await message.answer("📅 أرسل مدة الباقة بالأيام (مثال: 30 أو 7):")


@admin_router.message(AdminStates.waiting_package_days)
async def admin_pkg_days(message: Message, state: FSMContext):
    if not message.text.isdigit() or int(message.text) <= 0:
        await message.answer("⚠️ أدخل عدد أيام صحيح (أكبر من 0).")
        return
    await state.update_data(duration_days=int(message.text))
    await state.set_state(AdminStates.waiting_package_limits)
    await message.answer(
        "📊 أرسل حدود الموارد بالترتيب مفصولة بمسافة:\n"
        "<code>RAM_MB CPU_PERCENT DISK_MB</code>\n"
        "مثال: <code>256 50 500</code>"
    )


@admin_router.message(AdminStates.waiting_package_limits)
async def admin_pkg_limits(message: Message, state: FSMContext):
    parts = message.text.split()
    if len(parts) != 3 or not all(x.isdigit() for x in parts):
        await message.answer("⚠️ صيغة غير صحيحة.")
        return

    ram, cpu, disk = map(int, parts)
    data = await state.get_data()
    await create_package(data["name"], data["price"], data["duration_days"], ram, cpu, disk)
    await state.clear()
    await message.answer("✅ تم إنشاء الباقة بنجاح.", reply_markup=admin_menu())


@admin_router.callback_query(F.data.startswith("package_view:"))
async def package_view(callback: CallbackQuery):
    package_id = int(callback.data.split(":")[1])
    package = await get_package(package_id)
    if not package:
        await callback.answer("❌ الباقة غير موجودة.", show_alert=True)
        return

    b = InlineKeyboardBuilder()
    b.button(text="🗑 حذف الباقة", callback_data=f"package_delete:{package_id}")
    b.button(text="⬅️ رجوع", callback_data="admin_packages")
    await callback.message.edit_text(
        f"📦 <b>{html.escape(package['name'])}</b>\n"
        f"💰 السعر: {package['price_points']} نقطة\n"
        f"📅 المدة: {package['duration_days']} يوم\n"
        f"🧠 RAM: {package['ram_mb']} MB\n"
        f"⚙️ CPU: {package['cpu_percent']}%\n"
        f"💾 Disk: {package['disk_mb']} MB",
        reply_markup=b.as_markup(),
    )


@admin_router.callback_query(F.data.startswith("package_delete:"))
async def package_delete(callback: CallbackQuery):
    package_id = int(callback.data.split(":")[1])
    await delete_package(package_id)
    await callback.answer("تم حذف الباقة.")
    await admin_packages_cb(callback)


@admin_router.callback_query(F.data == "admin_pending_bots")
async def admin_pending(callback: CallbackQuery):
    records = await get_pending_bots()
    if not records:
        await callback.answer("لا توجد طلبات معلقة.", show_alert=True)
        return

    await callback.message.edit_text(f"📥 يوجد {len(records)} طلب استضافة معلق.")
    for record in records:
        await callback.message.answer(
            f"📥 <b>طلب #{record['id']}</b>\n"
            f"👤 المستخدم: <code>{record['user_id']}</code>\n"
            f"🤖 البوت: {html.escape(record['bot_name'])}\n"
            f"💰 السعر: {record['price_points']} نقطة\n"
            f"📅 المدة: {record['duration_days']} يوم\n"
            f"📄 ملف التشغيل: {html.escape(record['main_file'])}",
            reply_markup=approval_kb(record["id"]),
        )


@admin_router.callback_query(F.data.startswith("approve_bot:"))
async def approve_bot(callback: CallbackQuery, bot: Bot):
    bot_id = int(callback.data.split(":")[1])
    record = await get_bot(bot_id)

    if not record or record["status"] != "pending":
        await callback.answer("❌ الطلب غير متاح.", show_alert=True)
        return

    user = await get_user(record["user_id"])
    if not user or user["points"] < record["price_points"]:
        await set_bot_status(bot_id, "rejected", None, None)
        await callback.answer("❌ نقاط المستخدم غير كافية.", show_alert=True)
        return

    await update_points(record["user_id"], -record["price_points"])
    expires = await activate_bot(bot_id)

    await callback.message.edit_text(f"✅ تمت الموافقة على البوت #{bot_id}، ينتهي في {expires[:10]}.")

    try:
        await bot.send_message(
            record["user_id"],
            f"✅ <b>تمت الموافقة على استضافة بوتك:</b> «{html.escape(record['bot_name'])}»\n"
            f"📅 ينتهي الاشتراك في: {expires[:10]}\n"
            f"يمكنك إدارته وتشغيله الآن من قائمة (📂 بوتاتي).",
        )
    except Exception:
        pass


@admin_router.callback_query(F.data.startswith("reject_bot:"))
async def reject_bot(callback: CallbackQuery):
    bot_id = int(callback.data.split(":")[1])
    record = await get_bot(bot_id)
    if record and record["status"] == "pending":
        await set_bot_status(bot_id, "rejected", None, None)
    await callback.message.edit_text("❌ تم رفض الطلب.")


# =========================
# User Router
# =========================
user_router = Router()


@user_router.message(CommandStart())
async def start_cmd(message: Message, bot: Bot, state: FSMContext):
    await state.clear()
    uid = message.from_user.id
    username = message.from_user.username or message.from_user.full_name

    payload = None
    parts = message.text.split(maxsplit=1)
    if len(parts) == 2:
        payload = parts[1].strip()

    referred_by = None
    if payload and payload.startswith("ref_"):
        try:
            referred_by = int(payload[4:])
            if referred_by == uid:
                referred_by = None
        except ValueError:
            referred_by = None

    is_new = await get_or_create_user(uid, username, referred_by)
    if is_new and referred_by:
        reward = int(await get_setting("referral_reward", "10"))
        await update_points(referred_by, reward)

    if payload and payload.startswith("points_"):
        code = payload[7:]
        result = await redeem_points_link(code, uid)
        if result is False:
            await message.answer("⚠️ لقد استخدمت هذا الرابط من قبل.")
        elif result is None:
            await message.answer("❌ رابط النقاط غير صالح.")
        else:
            await message.answer(f"🎉 تمت إضافة {result} نقطة إلى حسابك.")

    missing = await check_subscription(bot, uid)
    if missing:
        await message.answer("⚠️ يرجى الاشتراك في القنوات التالية أولاً لاستخدام البوت:", reply_markup=subscription_kb(missing))
        return

    user = await get_user(uid)
    await message.answer(
        f"👋 أهلاً بك يا <b>{html.escape(message.from_user.full_name)}</b>\n"
        f"⭐ رصيد نقاطك: <b>{user['points']}</b> نقطة",
        reply_markup=user_menu(),
    )


@user_router.callback_query(F.data == "check_sub")
async def check_sub_cb(callback: CallbackQuery, bot: Bot):
    missing = await check_subscription(bot, callback.from_user.id)
    if missing:
        await callback.answer("❌ لم تقم بالاشتراك في جميع القنوات بعد.", show_alert=True)
        return
    await callback.message.edit_text("✅ تم التحقق بنجاح.", reply_markup=user_menu())


@user_router.callback_query(F.data == "user_menu")
async def user_menu_cb(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("اختر من القائمة الرئيسية:", reply_markup=user_menu())


@user_router.callback_query(F.data == "user_daily")
async def user_daily(callback: CallbackQuery):
    if await get_setting("daily_reward_enabled", "1") != "1":
        await callback.answer("⚠️ الهدية اليومية معطلة حالياً.", show_alert=True)
        return

    amount = int(await get_setting("daily_reward_amount", "5"))
    if await claim_daily(callback.from_user.id, amount):
        await callback.answer(f"🎁 حصلت على {amount} نقطة كهدية يومية!", show_alert=True)
    else:
        await callback.answer("⏳ لقد استلمت هديتك اليومية بالفعل، عد غداً.", show_alert=True)


@user_router.callback_query(F.data == "user_referral")
async def user_referral(callback: CallbackQuery, bot: Bot):
    me = await bot.get_me()
    reward = await get_setting("referral_reward", "10")
    link = f"https://t.me/{me.username}?start=ref_{callback.from_user.id}"
    await callback.message.edit_text(
        f"👥 <b>نظام مشاركة الرابط (الإحالة):</b>\n"
        f"احصل على <b>{reward}</b> نقطة لكل مستخدم ينضم عبر رابطك!\n\n"
        f"🔗 رابط الدعوة الخاص بك:\n<code>{link}</code>",
        reply_markup=back_user(),
    )


@user_router.callback_query(F.data == "user_my_bots")
async def user_my_bots(callback: CallbackQuery):
    bots = await get_user_bots(callback.from_user.id)
    if not bots:
        await callback.message.edit_text("📂 ليس لديك أي بوتات مرفوعة حالياً.", reply_markup=back_user())
        return

    await callback.message.edit_text("📂 <b>قائمة بوتاتك المرفوعة:</b>", reply_markup=my_bots_kb(bots))


@user_router.callback_query(F.data.startswith("bot_manage:"))
async def bot_manage(callback: CallbackQuery):
    bot_id = int(callback.data.split(":")[1])
    record = await get_bot(bot_id)

    if not record or record["user_id"] != callback.from_user.id:
        await callback.answer("❌ البوت غير موجود أو تم حذفه لانتهاء الاشتراك.", show_alert=True)
        return

    await callback.message.edit_text(
        f"🤖 <b>{html.escape(record['bot_name'])}</b>\n"
        f"📌 الحالة: <b>{record['status']}</b>\n"
        f"📅 تاريخ الانتهاء: <b>{record['expires_at'][:10] if record['expires_at'] else 'بانتظار التفعيل'}</b>\n"
        f"⏱ مدة الباقة: {record['duration_days']} يوم\n"
        f"🧠 RAM: {record['ram_mb']}MB | ⚙️ CPU: {record['cpu_percent']}%\n\n"
        f"<i>ملاحظة: إذا انتهى التاريخ دون تجديد سيتم حذف البوت تلقائياً من السيرفر.</i>",
        reply_markup=bot_manage_kb(record),
    )


@user_router.callback_query(F.data.startswith("bot_start:"))
async def bot_start_cb(callback: CallbackQuery):
    bot_id = int(callback.data.split(":")[1])
    record = await get_bot(bot_id)
    if not record or record["user_id"] != callback.from_user.id:
        await callback.answer("❌ غير مصرح أو البوت غير موجود.", show_alert=True)
        return

    ok, msg = await start_bot(bot_id)
    await callback.answer(msg[:180], show_alert=not ok)
    new_record = await get_bot(bot_id)
    if new_record:
        await callback.message.edit_reply_markup(reply_markup=bot_manage_kb(new_record))


@user_router.callback_query(F.data.startswith("bot_stop:"))
async def bot_stop_cb(callback: CallbackQuery):
    bot_id = int(callback.data.split(":")[1])
    record = await get_bot(bot_id)
    if not record or record["user_id"] != callback.from_user.id:
        await callback.answer("❌ غير مصرح.", show_alert=True)
        return

    await stop_bot(bot_id)
    await callback.answer("⏹ تم إيقاف البوت بنجاح.")
    new_record = await get_bot(bot_id)
    if new_record:
        await callback.message.edit_reply_markup(reply_markup=bot_manage_kb(new_record))


@user_router.callback_query(F.data.startswith("bot_restart:"))
async def bot_restart_cb(callback: CallbackQuery):
    bot_id = int(callback.data.split(":")[1])
    record = await get_bot(bot_id)
    if not record or record["user_id"] != callback.from_user.id:
        await callback.answer("❌ غير مصرح.", show_alert=True)
        return

    await callback.answer("⏳ جاري إعادة التشغيل...")
    await stop_bot(bot_id)
    await asyncio.sleep(1)
    ok, msg = await start_bot(bot_id)
    new_record = await get_bot(bot_id)
    if new_record:
        await callback.message.edit_reply_markup(reply_markup=bot_manage_kb(new_record))


@user_router.callback_query(F.data.startswith("bot_renew:"))
async def bot_renew_cb(callback: CallbackQuery):
    bot_id = int(callback.data.split(":")[1])
    record = await get_bot(bot_id)
    if not record or record["user_id"] != callback.from_user.id:
        await callback.answer("❌ البوت غير موجود.", show_alert=True)
        return

    user = await get_user(callback.from_user.id)
    price = int(record["price_points"])

    if user["points"] < price:
        await callback.answer(f"❌ رصيد نقاطك غير كافٍ. تحتاج إلى {price} نقطة.", show_alert=True)
        return

    await update_points(callback.from_user.id, -price)
    expires = await renew_bot(bot_id)
    await callback.answer("✅ تم تجديد الاشتراك وتمديد المدة بنجاح!", show_alert=True)

    new_record = await get_bot(bot_id)
    await callback.message.edit_text(
        f"🤖 <b>{html.escape(new_record['bot_name'])}</b>\n"
        f"✅ تم التجديد حتى: <b>{expires[:10]}</b>\n"
        f"📌 الحالة: {new_record['status']}",
        reply_markup=bot_manage_kb(new_record),
    )


@user_router.callback_query(F.data.startswith("bot_log:"))
async def bot_log_cb(callback: CallbackQuery):
    bot_id = int(callback.data.split(":")[1])
    record = await get_bot(bot_id)
    if not record or record["user_id"] != callback.from_user.id:
        await callback.answer("❌ غير مصرح.", show_alert=True)
        return

    log_path = Path(record["file_path"]).parent / "bot.log"
    if not log_path.exists():
        await callback.answer("📄 لا يوجد سجل (Log) حتى الآن.", show_alert=True)
        return

    try:
        content = log_path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        content = ""

    tail = html.escape(content[-3500:] or "السجل فارغ.")
    await callback.message.answer(f"📄 <b>آخر أسطر السجل (Log):</b>\n<pre>{tail}</pre>")


@user_router.callback_query(F.data.startswith("bot_delete:"))
async def bot_delete_cb(callback: CallbackQuery):
    bot_id = int(callback.data.split(":")[1])
    record = await get_bot(bot_id)
    if not record or record["user_id"] != callback.from_user.id:
        await callback.answer("❌ غير مصرح.", show_alert=True)
        return

    await delete_bot_files(bot_id)
    await delete_bot_record(bot_id)
    await callback.answer("🗑 تم حذف البوت وملفاته من السيرفر نهائياً.", show_alert=True)
    await callback.message.edit_text("🗑 تم حذف البوت بنجاح.", reply_markup=back_user())


@user_router.callback_query(F.data == "user_upload_bot")
async def user_upload_cb(callback: CallbackQuery, state: FSMContext):
    packages = await list_packages()
    if not packages:
        await callback.message.edit_text("⚠️ لا توجد باقات استضافة متاحة حالياً.", reply_markup=back_user())
        return
    await callback.message.edit_text("📦 <b>اختر باقة الاستضافة المناسبة:</b>", reply_markup=package_select(packages))


@user_router.callback_query(F.data.startswith("select_package:"))
async def select_package_cb(callback: CallbackQuery, state: FSMContext):
    package_id = int(callback.data.split(":")[1])
    package = await get_package(package_id)
    user = await get_user(callback.from_user.id)

    if not package:
        await callback.answer("❌ الباقة غير موجودة.", show_alert=True)
        return

    if user["points"] < package["price_points"]:
        await callback.answer(f"❌ نقاطك لا تكفي، تحتاج {package['price_points']} نقطة.", show_alert=True)
        return

    await state.update_data(pkg=dict(package))
    await state.set_state(UserStates.waiting_bot_name)
    await callback.message.edit_text("🏷 أرسل اسماً للبوت الخاص بك:", reply_markup=back_user())


@user_router.message(UserStates.waiting_bot_name)
async def user_bot_name(message: Message, state: FSMContext):
    name = message.text.strip()[:64]
    if not name:
        await message.answer("⚠️ الاسم مطلوب.")
        return
    await state.update_data(name=name)
    await state.set_state(UserStates.waiting_bot_token)
    await message.answer("🔑 أرسل توكن البوت (لن يظهر لأي مستخدم آخر):")


@user_router.message(UserStates.waiting_bot_token)
async def user_bot_token(message: Message, state: FSMContext):
    token = message.text.strip()
    if not TOKEN_RE.match(token):
        await message.answer("⚠️ صيغة التوكن غير صحيحة، يرجى كتابة التوكن بشكل سليم.")
        return
    await state.update_data(token=token)
    await state.set_state(UserStates.waiting_main_filename)
    await message.answer("📄 أرسل اسم ملف التشغيل داخل الملف المضغوط (مثال: main.py):")


@user_router.message(UserStates.waiting_main_filename)
async def user_main_filename(message: Message, state: FSMContext):
    fn = message.text.strip()
    if not valid_main_file(fn):
        await message.answer("⚠️ يجب أن يكون الملف بصيغة .py وموجوداً في جذر المشروع (مثل main.py):")
        return

    await state.update_data(main_file=fn)
    await state.set_state(UserStates.waiting_bot_file)
    await message.answer(f"📁 أرسل مشروع البوت في ملف مضغوط بصيغة <b>ZIP</b> فقط (الحد الأقصى {MAX_ZIP_MB}MB):")


@user_router.message(UserStates.waiting_bot_file, F.document)
async def user_bot_zip(message: Message, state: FSMContext, bot: Bot):
    filename = message.document.file_name or ""
    if not filename.lower().endswith(".zip"):
        await message.answer("⚠️ يرجى إرسال ملف ZIP فقط.")
        return

    if message.document.file_size and message.document.file_size > MAX_ZIP_MB * 1024 * 1024:
        await message.answer(f"⚠️ حجم الملف أكبر من الحد المسموح ({MAX_ZIP_MB}MB).")
        return

    data = await state.get_data()
    pkg = data.get("pkg")
    if not pkg:
        await message.answer("❌ انتهت الجلسة، ابدأ من جديد.")
        await state.clear()
        return

    folder = UPLOADS_DIR / uuid.uuid4().hex
    folder.mkdir(parents=True, exist_ok=True)
    zip_path = folder / "upload.zip"

    try:
        tg_file = await bot.get_file(message.document.file_id)
        await bot.download_file(tg_file.file_path, destination=str(zip_path))

        await asyncio.to_thread(
            safe_extract_zip,
            zip_path,
            folder,
            MAX_ZIP_FILES,
            min(MAX_EXTRACTED_MB, int(pkg["disk_mb"])),
        )

        entry = folder / data["main_file"]
        if not entry.exists() or not entry.is_file():
            raise ValueError(f"الملف الرئيسي «{data['main_file']}» غير موجود في جذر ملف الـ ZIP.")

        try:
            zip_path.unlink()
        except OSError:
            pass

        size = await asyncio.to_thread(folder_size_mb, folder)
        if size > int(pkg["disk_mb"]):
            raise ValueError(f"حجم الملفات بعد الاستخراج ({size:.1f}MB) تجاوز حد الباقة ({pkg['disk_mb']}MB).")

        bot_id = await create_bot_upload(
            message.from_user.id,
            entry,
            safe_filename(filename),
            data["main_file"],
            data["name"],
            data["token"],
            pkg["id"],
            pkg["price_points"],
            pkg["duration_days"],
            pkg["ram_mb"],
            pkg["cpu_percent"],
            pkg["disk_mb"],
        )

        await state.clear()
        await message.answer(
            "✅ تم رفع مشروعك بنجاح وبانتظار موافقة الأدمن ليتم تفعيله.",
            reply_markup=back_user(),
        )

        for admin_id in ADMIN_IDS:
            try:
                await bot.send_message(
                    admin_id,
                    f"📥 <b>طلب استضافة بوت جديد #{bot_id}</b>\n"
                    f"👤 المستخدم: <code>{message.from_user.id}</code>\n"
                    f"🤖 الاسم: {html.escape(data['name'])}\n"
                    f"📦 الباقة: {html.escape(pkg['name'])}\n"
                    f"📅 المدة: {pkg['duration_days']} يوم\n"
                    f"💰 السعر: {pkg['price_points']} نقطة",
                    reply_markup=approval_kb(bot_id),
                )
            except Exception:
                pass

    except Exception as exc:
        logging.warning("Upload rejected: %s", exc)
        shutil.rmtree(folder, ignore_errors=True)
        await message.answer(f"❌ تعذر رفع وتشغيل الملف: {html.escape(str(exc))}")


# =========================
# Telegram Stars & Points Buying
# =========================
@user_router.callback_query(F.data == "user_buy_points")
async def buy_points_cb(callback: CallbackQuery, state: FSMContext):
    await state.set_state(UserStates.waiting_buy_points_amount)
    await callback.message.edit_text(
        "⭐ أرسل عدد النقاط التي تريد شراءها:",
        reply_markup=back_user(),
    )


@user_router.message(UserStates.waiting_buy_points_amount)
async def buy_points(message: Message, state: FSMContext, bot: Bot):
    if not message.text.isdigit():
        await message.answer("⚠️ أدخل رقمًا صحيحًا.")
        return

    points = int(message.text)
    if points <= 0 or points > 1_000_000:
        await message.answer("⚠️ العدد يجب أن يكون بين 1 و1,000,000.")
        return

    rate = float(await get_setting("stars_per_point", "1"))
    stars = max(1, round(points * rate))

    await state.clear()
    await bot.send_invoice(
        chat_id=message.chat.id,
        title=f"شراء {points} نقطة",
        description=f"إضافة {points} نقطة إلى رصيدك.",
        payload=f"pts:{points}:{message.from_user.id}:{uuid.uuid4().hex}",
        currency="XTR",
        prices=[LabeledPrice(label=f"{points} نقطة", amount=stars)],
    )


@user_router.pre_checkout_query()
async def pre_checkout(pre_checkout_q: PreCheckoutQuery, bot: Bot):
    payload = pre_checkout_q.invoice_payload.split(":")
    ok = (
        len(payload) == 4
        and payload[0] == "pts"
        and payload[2].isdigit()
        and int(payload[2]) == pre_checkout_q.from_user.id
    )
    await bot.answer_pre_checkout_query(
        pre_checkout_q.id,
        ok=ok,
        error_message=None if ok else "بيانات الدفع غير صالحة.",
    )


@user_router.message(F.successful_payment)
async def payment_success(message: Message):
    payment = message.successful_payment
    payload = payment.invoice_payload.split(":")

    if len(payload) != 4 or payload[0] != "pts":
        return

    try:
        points = int(payload[1])
        payload_user_id = int(payload[2])
    except ValueError:
        return

    if payload_user_id != message.from_user.id or points <= 0:
        return

    charge_id = payment.telegram_payment_charge_id
    stars = int(payment.total_amount)

    async with aiosqlite.connect(DB_PATH) as db:
        existing = await (await db.execute(
            "SELECT 1 FROM payments WHERE charge_id=?", (charge_id,)
        )).fetchone()

        if existing:
            return

        await db.execute(
            """INSERT INTO payments(charge_id,user_id,points,stars,created_at)
               VALUES(?,?,?,?,?)""",
            (charge_id, message.from_user.id, points, stars, now_iso()),
        )
        await db.execute(
            "UPDATE users SET points=points+? WHERE user_id=?",
            (points, message.from_user.id),
        )
        await db.commit()

    await message.answer(
        f"✅ تم إضافة <b>{points}</b> نقطة إلى رصيدك بنجاح!",
        reply_markup=back_user(),
    )


# =========================
# Main
# =========================
async def on_shutdown():
    logging.info("Stopping hosted processes...")
    for bot_id in list(_running_processes):
        try:
            await stop_bot(bot_id)
        except Exception:
            pass


async def main():
    if not BOT_TOKEN or BOT_TOKEN == "PUT_YOUR_BOT_TOKEN_HERE":
        raise RuntimeError("يرجى وضع BOT_TOKEN الخاص بالبوت.")

    await init_db()

    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(admin_router)
    dp.include_router(user_router)

    workers = [
        asyncio.create_task(expiry_worker(bot)),
        asyncio.create_task(process_monitor_worker()),
    ]

    await bot.delete_webhook(drop_pending_updates=True)

    try:
        await dp.start_polling(bot)
    finally:
        for task in workers:
            task.cancel()
        await on_shutdown()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
