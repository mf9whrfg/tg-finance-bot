#!/usr/bin/env python3
"""tg-finance-bot: lightweight Telegram finance tracker (SQLite + stdlib)."""

import csv
import datetime as dt
import io
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

import telebot
from telebot import types


# ---------------------------------------------------------------------------
# Environment loader (stdlib only, no python-dotenv needed)
# ---------------------------------------------------------------------------

def load_dotenv(path: Path = Path(".env")):
    if not path.is_file():
        return
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except Exception as e:
        print(f"warning: failed to read .env: {e}", flush=True)


load_dotenv()

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
DB_PATH = os.environ.get("DB_PATH", "finance.db").strip() or "finance.db"
DEFAULT_CURRENCY = os.environ.get("CURRENCY", "₴").strip() or "₴"

_raw_admin = os.environ.get("ADMIN_ID", "").strip()
ADMIN_ID = int(_raw_admin) if _raw_admin.isdigit() else None

ALLOWED_IDS = set()
for _part in os.environ.get("ALLOWED_IDS", "").replace(";", ",").split(","):
    _part = _part.strip()
    if _part.isdigit():
        ALLOWED_IDS.add(int(_part))
if ADMIN_ID is not None:
    ALLOWED_IDS.add(ADMIN_ID)

DB_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Categories & smart text parser
# ---------------------------------------------------------------------------

EXPENSE_CATEGORIES = [
    ("food", "🍔 Еда и продукты"),
    ("cafe", "☕ Кафе и кофе"),
    ("transport", "🚕 Транспорт"),
    ("home", "🏠 Дом и коммуналка"),
    ("health", "💊 Здоровье"),
    ("shop", "🛍 Покупки"),
    ("fun", "🎮 Развлечения"),
    ("subs", "📱 Подписки и связь"),
    ("other", "📦 Другое"),
]

INCOME_CATEGORIES = [
    ("salary", "💼 Зарплата"),
    ("freelance", "💻 Фриланс"),
    ("gift", "🎁 Подарок / кэшбэк"),
    ("income_other", "💰 Другой доход"),
]

CATEGORY_MAP = {k: label for k, label in EXPENSE_CATEGORIES + INCOME_CATEGORIES}

INCOME_KEYWORDS = {
    "зарплата", "зп", "аванс", "доход", "прибыль", "фриланс", "подработка",
    "кэшбэк", "кешбек", "кэшбек", "возврат", "подарок", "премия", "стипендия",
    "дивиденды", "продажа", "продал", "продала", "поступление", "перевод от",
    "salary", "income", "bonus", "refund", "cashback", "freelance", "gift",
}

EXPENSE_KEYWORD_MAP = [
    ("cafe", [
        "кофе", "кава", "кафе", "ресторан", "мак", "kfc", "шаурма", "пицца",
        "суши", "бургер", "бар", "ланч", "обед", "завтрак", "ужин", "выпечка",
        "круассан", "кофейня", "coffee", "cafe", "pizza", "sushi", "burger",
    ]),
    ("food", [
        "еда", "продукты", "продукти", "магазин", "супермаркет", "сильпо", "сільпо",
        "атб", "фора", "новус", "ашан", "метро", "хлеб", "молоко", "мясо", "овощи",
        "фрукты", "вода", "сыр", "яйца", "сладости", "шоколад", "food", "grocery",
    ]),
    ("transport", [
        "такси", "таксі", "uber", "bolt", "uklon", "метро", "автобус", "трамвай",
        "троллейбус", "маршрутка", "поезд", "потяг", "бензин", "дизель", "газ",
        "азс", "заправка", "парковка", "мойка", "авто", "проезд", "билет", "квиток",
        "taxi", "bus", "fuel", "gas", "metro",
    ]),
    ("home", [
        "аренда", "квартира", "жилье", "коммуналка", "комуналка", "свет", "світло",
        "вода", "отопление", "интернет", "інтернет", "ремонт", "мебель", "дом",
        "rent", "utilities", "internet", "home",
    ]),
    ("health", [
        "аптека", "лекарства", "ліки", "врач", "лікар", "анализы", "стоматолог",
        "клиника", "больница", "витамины", "спортзал", "зал", "фитнес", "тренировка",
        "health", "pharmacy", "doctor", "gym",
    ]),
    ("subs", [
        "подписка", "связь", "мобильный", "телефон", "тариф", "spotify", "youtube",
        "netflix", "telegram", "premium", "icloud", "google", "chatgpt", "vpn",
        "домен", "хостинг", "сервер", "киевстар", "водафон", "лайф", "kyivstar",
        "vodafone", "lifecell", "subscription",
    ]),
    ("fun", [
        "кино", "кіно", "игры", "ігри", "steam", "ps", "концерт", "театр", "отдых",
        "відпочинок", "путешествие", "барбер", "стрижка", "косметика", "книги",
        "movie", "game", "fun",
    ]),
    ("shop", [
        "одежда", "одяг", "обувь", "взуття", "куртка", "кроссовки", "техника",
        "наушники", "зарядка", "розетка", "rozetka", "prom", "aliexpress", "amazon",
        "подарок", "покупка", "товары", "shop", "clothes",
    ]),
]

INCOME_KEYWORD_MAP = [
    ("salary", ["зарплата", "зп", "аванс", "премия", "стипендия", "salary", "bonus"]),
    ("freelance", ["фриланс", "подработка", "заказ", "проект", "freelance"]),
    ("gift", ["подарок", "кэшбэк", "кешбек", "кэшбек", "возврат", "cashback", "refund", "gift"]),
]


def detect_entry_type_and_category(note: str, explicit_sign: str = ""):
    low = (note or "").lower()
    if explicit_sign == "+":
        kind = "income"
    elif explicit_sign == "-":
        kind = "expense"
    else:
        kind = "income" if any(kw in low for kw in INCOME_KEYWORDS) else "expense"

    if kind == "income":
        for cat_key, kws in INCOME_KEYWORD_MAP:
            if any(kw in low for kw in kws):
                return kind, cat_key
        return kind, "income_other"

    for cat_key, kws in EXPENSE_KEYWORD_MAP:
        if any(kw in low for kw in kws):
            return kind, cat_key
    return kind, "other"


_AMOUNT_RE = re.compile(r"([+\-−]?)\s*(\d+(?:[\s\u00a0]\d{3})*(?:[.,]\d{1,2})?)")


def parse_transaction_text(text: str):
    """Parse free-form text like 'кофе 120', '+25000 зарплата', '1 250.50 сильпо'.

    Returns (kind, amount, category_key, note) or None.
    """
    raw = (text or "").strip()
    if not raw or raw.startswith("/"):
        return None

    m = _AMOUNT_RE.search(raw)
    if not m:
        return None

    sign_raw = m.group(1)
    num_raw = m.group(2).replace(" ", "").replace("\u00a0", "").replace(",", ".")
    try:
        amount = round(float(num_raw), 2)
    except ValueError:
        return None
    if amount <= 0 or amount > 1_000_000_000:
        return None

    # Remove the matched amount from the note
    note = (raw[:m.start()] + " " + raw[m.end():]).strip()
    note = re.sub(r"\s+", " ", note).strip(" -–—,.;:")
    if not note:
        note = "Без описания"

    explicit_sign = "+" if sign_raw == "+" else ("-" if sign_raw in ("-", "−") else "")
    kind, cat_key = detect_entry_type_and_category(note, explicit_sign)
    return kind, amount, cat_key, note


# ---------------------------------------------------------------------------
# SQLite storage
# ---------------------------------------------------------------------------

def init_db():
    with DB_LOCK:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('income', 'expense')),
                    amount REAL NOT NULL,
                    category TEXT NOT NULL,
                    note TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tx_user_ts ON transactions(user_id, created_at)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_settings (
                    user_id INTEGER PRIMARY KEY,
                    currency TEXT NOT NULL,
                    monthly_limit REAL NOT NULL DEFAULT 0
                )
                """
            )
            conn.commit()


def db_get_user_settings(user_id: int) -> dict:
    with DB_LOCK:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT currency, monthly_limit FROM user_settings WHERE user_id = ?",
                (user_id,),
            ).fetchone()
    if row:
        return {"currency": row[0], "monthly_limit": float(row[1] or 0)}
    return {"currency": DEFAULT_CURRENCY, "monthly_limit": 0.0}


def db_set_currency(user_id: int, currency: str):
    with DB_LOCK:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                """
                INSERT INTO user_settings (user_id, currency, monthly_limit)
                VALUES (?, ?, 0)
                ON CONFLICT(user_id) DO UPDATE SET currency = excluded.currency
                """,
                (user_id, currency),
            )
            conn.commit()


def db_set_limit(user_id: int, limit_val: float):
    with DB_LOCK:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                """
                INSERT INTO user_settings (user_id, currency, monthly_limit)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET monthly_limit = excluded.monthly_limit
                """,
                (user_id, DEFAULT_CURRENCY, limit_val),
            )
            conn.commit()


def db_add_tx(user_id: int, kind: str, amount: float, category: str, note: str) -> int:
    now = int(time.time())
    with DB_LOCK:
        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.execute(
                """
                INSERT INTO transactions (user_id, kind, amount, category, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user_id, kind, amount, category, note[:200], now),
            )
            conn.commit()
            return cur.lastrowid


def db_get_tx(user_id: int, tx_id: int):
    with DB_LOCK:
        with sqlite3.connect(DB_PATH) as conn:
            return conn.execute(
                "SELECT id, kind, amount, category, note, created_at FROM transactions WHERE user_id = ? AND id = ?",
                (user_id, tx_id),
            ).fetchone()


def db_update_tx_category(user_id: int, tx_id: int, category: str) -> bool:
    with DB_LOCK:
        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.execute(
                "UPDATE transactions SET category = ? WHERE user_id = ? AND id = ?",
                (category, user_id, tx_id),
            )
            conn.commit()
            return cur.rowcount > 0


def db_delete_tx(user_id: int, tx_id: int):
    with DB_LOCK:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT id, kind, amount, category, note, created_at FROM transactions WHERE user_id = ? AND id = ?",
                (user_id, tx_id),
            ).fetchone()
            if row:
                conn.execute("DELETE FROM transactions WHERE user_id = ? AND id = ?", (user_id, tx_id))
                conn.commit()
            return row


def db_delete_last_tx(user_id: int):
    with DB_LOCK:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT id, kind, amount, category, note, created_at FROM transactions WHERE user_id = ? ORDER BY id DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            if row:
                conn.execute("DELETE FROM transactions WHERE id = ?", (row[0],))
                conn.commit()
            return row


def db_list_tx(user_id: int, start_ts: int = None, end_ts: int = None, limit: int = 50):
    query = "SELECT id, kind, amount, category, note, created_at FROM transactions WHERE user_id = ?"
    params = [user_id]
    if start_ts is not None:
        query += " AND created_at >= ?"
        params.append(start_ts)
    if end_ts is not None:
        query += " AND created_at < ?"
        params.append(end_ts)
    query += " ORDER BY created_at DESC, id DESC LIMIT ?"
    params.append(limit)
    with DB_LOCK:
        with sqlite3.connect(DB_PATH) as conn:
            return conn.execute(query, params).fetchall()


def db_totals(user_id: int, start_ts: int = None, end_ts: int = None):
    query = "SELECT kind, COALESCE(SUM(amount), 0) FROM transactions WHERE user_id = ?"
    params = [user_id]
    if start_ts is not None:
        query += " AND created_at >= ?"
        params.append(start_ts)
    if end_ts is not None:
        query += " AND created_at < ?"
        params.append(end_ts)
    query += " GROUP BY kind"
    with DB_LOCK:
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(query, params).fetchall()
    res = {"income": 0.0, "expense": 0.0}
    for kind, total in rows:
        res[kind] = float(total or 0)
    return res


def db_category_breakdown(user_id: int, kind: str, start_ts: int, end_ts: int):
    with DB_LOCK:
        with sqlite3.connect(DB_PATH) as conn:
            return conn.execute(
                """
                SELECT category, SUM(amount) AS total, COUNT(*) AS cnt
                FROM transactions
                WHERE user_id = ? AND kind = ? AND created_at >= ? AND created_at < ?
                GROUP BY category
                ORDER BY total DESC
                """,
                (user_id, kind, start_ts, end_ts),
            ).fetchall()


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def fmt_money(amount: float, currency: str) -> str:
    if abs(amount - round(amount)) < 0.005:
        s = f"{int(round(amount)):,}".replace(",", " ")
    else:
        s = f"{amount:,.2f}".replace(",", " ")
    return f"{s} {currency}"


def progress_bar(ratio: float, width: int = 10) -> str:
    r = max(0.0, min(1.0, ratio))
    filled = int(round(r * width))
    return "█" * filled + "░" * (width - filled)


def day_bounds_ts(ref_date: dt.date = None):
    d = ref_date or dt.date.today()
    start = int(dt.datetime(d.year, d.month, d.day).timestamp())
    return start, start + 86400


def month_bounds_ts(year: int = None, month: int = None):
    today = dt.date.today()
    y = year or today.year
    m = month or today.month
    start_d = dt.date(y, m, 1)
    if m == 12:
        end_d = dt.date(y + 1, 1, 1)
    else:
        end_d = dt.date(y, m + 1, 1)
    start_ts = int(dt.datetime(start_d.year, start_d.month, start_d.day).timestamp())
    end_ts = int(dt.datetime(end_d.year, end_d.month, end_d.day).timestamp())
    return start_ts, end_ts, f"{y:04d}-{m:02d}"


def build_summary_text(user_id: int, title: str, start_ts: int, end_ts: int) -> str:
    us = db_get_user_settings(user_id)
    cur = us["currency"]
    totals = db_totals(user_id, start_ts, end_ts)
    inc = totals["income"]
    exp = totals["expense"]
    net = inc - exp

    lines = [
        f"{title}",
        f"Доходы:  +{fmt_money(inc, cur)}",
        f"Расходы: −{fmt_money(exp, cur)}",
        f"Итого:   {'+' if net > 0 else ''}{fmt_money(net, cur)}",
    ]

    exp_cats = db_category_breakdown(user_id, "expense", start_ts, end_ts)
    if exp_cats and exp > 0:
        lines.append("\nРасходы по категориям:")
        for cat_key, total, cnt in exp_cats:
            pct = (total / exp) * 100
            bar = progress_bar(total / exp, width=8)
            label = CATEGORY_MAP.get(cat_key, cat_key)
            lines.append(f"{label}: {fmt_money(total, cur)} ({pct:.0f}%)")
            lines.append(f"  {bar}  ({cnt} оп.)")

    inc_cats = db_category_breakdown(user_id, "income", start_ts, end_ts)
    if inc_cats and inc > 0:
        lines.append("\nДоходы по категориям:")
        for cat_key, total, cnt in inc_cats:
            label = CATEGORY_MAP.get(cat_key, cat_key)
            lines.append(f"{label}: +{fmt_money(total, cur)} ({cnt} оп.)")

    if inc == 0 and exp == 0:
        lines.append("\nЗа этот период записей нет.")
    return "\n".join(lines)


def tx_action_keyboard(tx_id: int):
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(
        types.InlineKeyboardButton("🏷 Категория", callback_data=f"catmenu:{tx_id}"),
        types.InlineKeyboardButton("🗑 Отменить", callback_data=f"del:{tx_id}"),
    )
    return kb


def category_picker_keyboard(tx_id: int, kind: str):
    cats = INCOME_CATEGORIES if kind == "income" else EXPENSE_CATEGORIES
    kb = types.InlineKeyboardMarkup(row_width=2)
    buttons = [types.InlineKeyboardButton(label, callback_data=f"setcat:{tx_id}:{key}") for key, label in cats]
    for i in range(0, len(buttons), 2):
        kb.row(*buttons[i:i + 2])
    kb.row(types.InlineKeyboardButton("↩ Назад", callback_data=f"back:{tx_id}"))
    return kb


def format_tx_card(tx_row, cur: str) -> str:
    tx_id, kind, amount, cat_key, note, ts = tx_row
    sign = "+" if kind == "income" else "−"
    label = CATEGORY_MAP.get(cat_key, cat_key)
    when = dt.datetime.fromtimestamp(ts).strftime("%d.%m %H:%M")
    return f"{sign}{fmt_money(amount, cur)} • {label}\n{note}  ({when})"


# ---------------------------------------------------------------------------
# Bot initialization & access control
# ---------------------------------------------------------------------------

if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN не задан. Укажи BOT_TOKEN в .env или переменных окружения.")

init_db()
bot = telebot.TeleBot(BOT_TOKEN, threaded=True)


def is_allowed(user_id: int) -> bool:
    if not ALLOWED_IDS:
        return True
    return user_id in ALLOWED_IDS


def check_access(m) -> bool:
    uid = m.from_user.id if m.from_user else None
    if uid is None or not is_allowed(uid):
        bot.reply_to(m, "Доступ ограничен.")
        return False
    return True


HELP_TEXT = (
    "Личный трекер финансов\n\n"
    "Просто напиши расход или доход:\n"
    "• кофе 120\n"
    "• сильпо 640.50\n"
    "• +25000 зарплата\n"
    "• такси -180\n\n"
    "Команды:\n"
    "/balance — баланс, сегодня и месяц\n"
    "/today — операции за сегодня\n"
    "/week — сводка за 7 дней\n"
    "/month — сводка за месяц (или /month 2026-11)\n"
    "/history — последние 15 операций\n"
    "/undo — отменить последнюю запись\n"
    "/limit 15000 — месячный лимит расходов (0 — выкл)\n"
    "/currency ₴ — сменить валюту\n"
    "/export — выгрузить всё в CSV"
)

BOT_COMMANDS = [
    types.BotCommand("balance", "Баланс и итоги"),
    types.BotCommand("today", "Операции за сегодня"),
    types.BotCommand("week", "Сводка за 7 дней"),
    types.BotCommand("month", "Сводка за месяц"),
    types.BotCommand("history", "Последние операции"),
    types.BotCommand("undo", "Отменить последнюю запись"),
    types.BotCommand("limit", "Месячный лимит расходов"),
    types.BotCommand("currency", "Сменить валюту"),
    types.BotCommand("export", "Выгрузить в CSV"),
    types.BotCommand("help", "Примеры ввода и справка"),
]


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

@bot.message_handler(commands=["start", "help"])
def cmd_start(m):
    if not check_access(m):
        return
    bot.reply_to(m, HELP_TEXT)


@bot.message_handler(commands=["balance"])
def cmd_balance(m):
    if not check_access(m):
        return
    uid = m.from_user.id
    us = db_get_user_settings(uid)
    cur = us["currency"]
    lim = us["monthly_limit"]

    all_t = db_totals(uid)
    total_bal = all_t["income"] - all_t["expense"]

    d_start, d_end = day_bounds_ts()
    day_t = db_totals(uid, d_start, d_end)

    m_start, m_end, m_label = month_bounds_ts()
    mon_t = db_totals(uid, m_start, m_end)

    lines = [
        f"Баланс: {'+' if total_bal > 0 else ''}{fmt_money(total_bal, cur)}",
        "",
        "Сегодня:",
        f"  +{fmt_money(day_t['income'], cur)} / −{fmt_money(day_t['expense'], cur)}",
        "",
        f"Месяц ({m_label}):",
        f"  +{fmt_money(mon_t['income'], cur)} / −{fmt_money(mon_t['expense'], cur)}",
    ]
    if lim > 0:
        ratio = mon_t["expense"] / lim
        left = lim - mon_t["expense"]
        lines.append(f"  Лимит: {progress_bar(ratio)} {ratio * 100:.0f}% (остаток {fmt_money(left, cur)})")
    bot.reply_to(m, "\n".join(lines))


@bot.message_handler(commands=["today"])
def cmd_today(m):
    if not check_access(m):
        return
    uid = m.from_user.id
    cur = db_get_user_settings(uid)["currency"]
    d_start, d_end = day_bounds_ts()
    rows = db_list_tx(uid, d_start, d_end, limit=40)
    if not rows:
        bot.reply_to(m, "За сегодня операций пока нет.")
        return
    totals = db_totals(uid, d_start, d_end)
    lines = [f"Сегодня: +{fmt_money(totals['income'], cur)} / −{fmt_money(totals['expense'], cur)}", ""]
    for tx_id, kind, amount, cat_key, note, ts in reversed(rows):
        sign = "+" if kind == "income" else "−"
        when = dt.datetime.fromtimestamp(ts).strftime("%H:%M")
        label = CATEGORY_MAP.get(cat_key, cat_key)
        lines.append(f"#{tx_id} [{when}] {sign}{fmt_money(amount, cur)} — {note} ({label})")
    bot.reply_to(m, "\n".join(lines))


@bot.message_handler(commands=["week"])
def cmd_week(m):
    if not check_access(m):
        return
    uid = m.from_user.id
    today_start, today_end = day_bounds_ts()
    start_ts = today_start - 6 * 86400
    text = build_summary_text(uid, "Сводка за последние 7 дней", start_ts, today_end)
    bot.reply_to(m, text)


@bot.message_handler(commands=["month"])
def cmd_month(m):
    if not check_access(m):
        return
    uid = m.from_user.id
    parts = (m.text or "").split(maxsplit=1)
    y = mo = None
    if len(parts) > 1:
        arg = parts[1].strip()
        match = re.match(r"^(\d{4})-(\d{1,2})$", arg)
        if not match or not (1 <= int(match.group(2)) <= 12):
            bot.reply_to(m, "Формат: /month или /month 2026-11")
            return
        y, mo = int(match.group(1)), int(match.group(2))
    start_ts, end_ts, label = month_bounds_ts(y, mo)
    text = build_summary_text(uid, f"Сводка за {label}", start_ts, end_ts)
    bot.reply_to(m, text)


@bot.message_handler(commands=["history"])
def cmd_history(m):
    if not check_access(m):
        return
    uid = m.from_user.id
    cur = db_get_user_settings(uid)["currency"]
    rows = db_list_tx(uid, limit=15)
    if not rows:
        bot.reply_to(m, "История пока пуста.")
        return
    lines = ["Последние операции:", ""]
    for tx_id, kind, amount, cat_key, note, ts in rows:
        sign = "+" if kind == "income" else "−"
        when = dt.datetime.fromtimestamp(ts).strftime("%d.%m %H:%M")
        label = CATEGORY_MAP.get(cat_key, cat_key)
        lines.append(f"#{tx_id} [{when}] {sign}{fmt_money(amount, cur)} — {note} ({label})")
    bot.reply_to(m, "\n".join(lines))


@bot.message_handler(commands=["undo"])
def cmd_undo(m):
    if not check_access(m):
        return
    uid = m.from_user.id
    cur = db_get_user_settings(uid)["currency"]
    row = db_delete_last_tx(uid)
    if not row:
        bot.reply_to(m, "Удалять нечего — записей нет.")
        return
    sign = "+" if row[1] == "income" else "−"
    bot.reply_to(m, f"Удалена запись #{row[0]}: {sign}{fmt_money(row[2], cur)} — {row[4]}")


@bot.message_handler(commands=["limit"])
def cmd_limit(m):
    if not check_access(m):
        return
    uid = m.from_user.id
    us = db_get_user_settings(uid)
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) < 2:
        lim = us["monthly_limit"]
        msg = f"Текущий лимит: {fmt_money(lim, us['currency'])}" if lim > 0 else "Лимит не задан."
        bot.reply_to(m, f"{msg}\nУстановить: /limit 15000\nВыключить: /limit 0")
        return
    raw = parts[1].replace(" ", "").replace(",", ".")
    try:
        val = float(raw)
        if val < 0:
            raise ValueError()
    except ValueError:
        bot.reply_to(m, "Введи число, например: /limit 15000")
        return
    db_set_limit(uid, round(val, 2))
    if val == 0:
        bot.reply_to(m, "Месячный лимит выключен.")
    else:
        bot.reply_to(m, f"Месячный лимит установлен: {fmt_money(val, us['currency'])}")


@bot.message_handler(commands=["currency"])
def cmd_currency(m):
    if not check_access(m):
        return
    uid = m.from_user.id
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) < 2:
        cur = db_get_user_settings(uid)["currency"]
        bot.reply_to(m, f"Текущая валюта: {cur}\nСменить: /currency ₴ (или $, €, ₽, zł, UAH)")
        return
    new_cur = parts[1].strip()[:8]
    if not new_cur:
        bot.reply_to(m, "Укажи символ валюты, например: /currency ₴")
        return
    db_set_currency(uid, new_cur)
    bot.reply_to(m, f"Валюта изменена на: {new_cur}")


@bot.message_handler(commands=["export"])
def cmd_export(m):
    if not check_access(m):
        return
    uid = m.from_user.id
    rows = db_list_tx(uid, limit=10000)
    if not rows:
        bot.reply_to(m, "Нет данных для экспорта.")
        return
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "date", "kind", "amount", "category", "note"])
    for tx_id, kind, amount, cat_key, note, ts in reversed(rows):
        when = dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
        writer.writerow([tx_id, when, kind, f"{amount:.2f}", CATEGORY_MAP.get(cat_key, cat_key), note])
    data = buf.getvalue().encode("utf-8-sig")
    bio = io.BytesIO(data)
    bio.name = f"finance_{dt.date.today().isoformat()}.csv"
    bot.send_document(m.chat.id, bio, caption=f"Экспорт: {len(rows)} записей")


# ---------------------------------------------------------------------------
# Callback handlers (category switch & delete)
# ---------------------------------------------------------------------------

@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith(("catmenu:", "setcat:", "del:", "back:")))
def on_tx_callback(c):
    uid = c.from_user.id if c.from_user else None
    if uid is None or not is_allowed(uid):
        bot.answer_callback_query(c.id, "Доступ ограничен.")
        return
    cur = db_get_user_settings(uid)["currency"]
    parts = c.data.split(":")
    action = parts[0]
    tx_id = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0

    if action == "del":
        row = db_delete_tx(uid, tx_id)
        if not row:
            bot.answer_callback_query(c.id, "Запись уже удалена.")
            return
        bot.answer_callback_query(c.id, "Удалено")
        try:
            bot.edit_message_text(
                f"🗑 Удалено: {row[4]} ({fmt_money(row[2], cur)})",
                c.message.chat.id,
                c.message.message_id,
            )
        except Exception:
            pass
        return

    row = db_get_tx(uid, tx_id)
    if not row:
        bot.answer_callback_query(c.id, "Запись не найдена.")
        return

    if action == "catmenu":
        bot.answer_callback_query(c.id)
        try:
            bot.edit_message_reply_markup(
                c.message.chat.id,
                c.message.message_id,
                reply_markup=category_picker_keyboard(tx_id, row[1]),
            )
        except Exception:
            pass
        return

    if action == "back":
        bot.answer_callback_query(c.id)
        try:
            bot.edit_message_reply_markup(
                c.message.chat.id,
                c.message.message_id,
                reply_markup=tx_action_keyboard(tx_id),
            )
        except Exception:
            pass
        return

    if action == "setcat" and len(parts) == 3:
        new_cat = parts[2]
        if new_cat not in CATEGORY_MAP:
            bot.answer_callback_query(c.id, "Неизвестная категория.")
            return
        db_update_tx_category(uid, tx_id, new_cat)
        updated = db_get_tx(uid, tx_id)
        bot.answer_callback_query(c.id, f"Категория: {CATEGORY_MAP[new_cat]}")
        try:
            bot.edit_message_text(
                format_tx_card(updated, cur),
                c.message.chat.id,
                c.message.message_id,
                reply_markup=tx_action_keyboard(tx_id),
            )
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Free-form message handler
# ---------------------------------------------------------------------------

@bot.message_handler(func=lambda m: True, content_types=["text"])
def on_text(m):
    if not check_access(m):
        return
    parsed = parse_transaction_text(m.text)
    if not parsed:
        bot.reply_to(
            m,
            "Не понял сумму. Напиши например:\n• кофе 120\n• продукты 540.50\n• +25000 зарплата\n\nСправка: /help",
        )
        return

    uid = m.from_user.id
    kind, amount, cat_key, note = parsed
    tx_id = db_add_tx(uid, kind, amount, cat_key, note)
    tx_row = db_get_tx(uid, tx_id)
    us = db_get_user_settings(uid)
    cur = us["currency"]
    lim = us["monthly_limit"]

    msg = format_tx_card(tx_row, cur)

    if kind == "expense" and lim > 0:
        m_start, m_end, _ = month_bounds_ts()
        mon_exp = db_totals(uid, m_start, m_end)["expense"]
        if mon_exp >= lim:
            msg += f"\n\n⚠️ Превышен месячный лимит ({fmt_money(mon_exp, cur)} / {fmt_money(lim, cur)})"
        elif mon_exp >= lim * 0.8:
            pct = mon_exp / lim * 100
            msg += f"\n\nℹ️ Израсходовано {pct:.0f}% лимита ({fmt_money(mon_exp, cur)} / {fmt_money(lim, cur)})"

    bot.reply_to(m, msg, reply_markup=tx_action_keyboard(tx_id))


def register_commands():
    try:
        bot.set_my_commands(BOT_COMMANDS)
    except Exception as e:
        print(f"failed to register commands: {e}", flush=True)


def main():
    print("Starting tg-finance-bot...", flush=True)
    register_commands()
    bot.infinity_polling(timeout=30, long_polling_timeout=25, skip_pending=True)


if __name__ == "__main__":
    main()
