"""
crm_helper.py — ядро логики обучаемой системы автозаметок в МойСкладе.

Содержит:
  - работу с правилами (learned rules) в SQLite
  - очередь pending (письма, ожидающие ответа человека)
  - отправку Telegram-кнопок и ответ на callback
  - ИИ-советчика (advise) — только советует, никогда не действует сам
  - лог советов (advice_log) для статистики

Ключи берутся из /mnt/ai-ssd/hermes/.env. Значения не логируются.
"""

import hashlib
import json
import logging
import os
import re
import sqlite3
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import UTC, datetime

from dotenv import load_dotenv

load_dotenv("/mnt/ai-ssd/hermes/.env")

# --- Конфигурация ---
DB_PATH = "/mnt/ai-ssd/hermes/cache/crm_state.db"
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
TELEGRAM_ALLOWED_USERS = os.getenv("TELEGRAM_ALLOWED_USERS", "")
FREELMM_BASE = "http://127.0.0.1:3001"
FREELMM_KEY = os.getenv("HERMES_CUSTOM_127_0_0_1_3001_API_KEY")
ADVISOR_MODEL = "nvidia/nemotron-4-340b-instruct"  # дешёвая модель для советчика

CONFIDENCE_THRESHOLD = 3  # после 3 одинаковых ответов правило фиксируется

logger = logging.getLogger("crm_helper")


# --- SQLite ---
@contextmanager
def db():
    """Соединение с WAL, одна транзакция на блок."""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    """Создаёт таблицы, если их нет. Идемпотентно."""
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            match_type TEXT NOT NULL,          -- 'keyword' | 'sender'
            pattern TEXT NOT NULL,             -- нормализованный ключ
            action TEXT NOT NULL,              -- 'create' | 'skip'
            confidence INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(match_type, pattern, action)
        );
        CREATE INDEX IF NOT EXISTS idx_rules_lookup
            ON rules(match_type, pattern);

        CREATE TABLE IF NOT EXISTS pending (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            note_id TEXT NOT NULL UNIQUE,      -- хэш письма
            payload TEXT NOT NULL,             -- JSON с данными письма
            kind TEXT NOT NULL,                -- 'single' | 'broadcast'
            created_at TEXT NOT NULL,
            answered INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_pending_unanswered
            ON pending(answered);

        CREATE TABLE IF NOT EXISTS advice_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email_hash TEXT NOT NULL,
            decision TEXT,                     -- 'create' | 'skip' | NULL (ошибка)
            reason TEXT,
            model TEXT,
            human_decision TEXT,               -- 'create' | 'skip' | NULL
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_advice_hash
            ON advice_log(email_hash);
        """)


def now_iso():
    return datetime.now(UTC).isoformat()


# --- Нормализация ---
def normalize_text(text):
    """Lowercase, схлопнутые пробелы. Для матчинга ключевых слов."""
    if not text:
        return ""
    return re.sub(r"\s+", " ", text.lower()).strip()


def email_hash(from_email, subject, body):
    """Стабильный хэш письма (для note_id и advice-кэша)."""
    raw = f"{from_email}\x00{subject or ''}\x00{normalize_text(body)[:2000]}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


# --- Правила ---
def load_rules(match_type=None):
    """Возвращает список правил (опционально — только нужного типа)."""
    with db() as conn:
        if match_type:
            rows = conn.execute(
                "SELECT * FROM rules WHERE match_type = ?", (match_type,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM rules").fetchall()
        return [dict(r) for r in rows]


def apply_rules(from_email, subject, body):
    """
    Ищет первое подходящее правило с confidence >= порога.
    Приоритет: keyword > sender (ключевое слово точнее).
    Возвращает dict правила или None.
    """
    text = normalize_text(f"{subject or ''}\n{body or ''}")
    sender = (from_email or "").lower().strip()

    with db() as conn:
        # 1) keyword
        rules = conn.execute(
            "SELECT * FROM rules WHERE match_type='keyword' AND confidence >= ? "
            "ORDER BY confidence DESC, updated_at DESC",
            (CONFIDENCE_THRESHOLD,),
        ).fetchall()
        for r in rules:
            if r["pattern"] in text:
                return dict(r)

        # 2) sender
        rules = conn.execute(
            "SELECT * FROM rules WHERE match_type='sender' AND confidence >= ? "
            "ORDER BY confidence DESC, updated_at DESC",
            (CONFIDENCE_THRESHOLD,),
        ).fetchall()
        for r in rules:
            if r["pattern"] == sender:
                return dict(r)

    return None


def add_rule(match_type, pattern, action):
    """
    Инкрементирует confidence для (match_type, pattern, action).
    Возвращает новое значение confidence.
    """
    pattern = normalize_text(pattern) if match_type == "keyword" else pattern.lower().strip()
    ts = now_iso()
    with db() as conn:
        row = conn.execute(
            "SELECT id, confidence FROM rules WHERE match_type=? AND pattern=? AND action=?",
            (match_type, pattern, action),
        ).fetchone()
        if row:
            new_conf = row["confidence"] + 1
            conn.execute(
                "UPDATE rules SET confidence=?, updated_at=? WHERE id=?",
                (new_conf, ts, row["id"]),
            )
        else:
            new_conf = 1
            conn.execute(
                "INSERT INTO rules (match_type, pattern, action, confidence, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?)",
                (match_type, pattern, action, new_conf, ts, ts),
            )
        return new_conf


# --- Pending ---
def save_pending(note_id, payload, kind):
    """Сохраняет письмо, ожидающее ответа. Перезапись по note_id."""
    with db() as conn:
        conn.execute(
            "INSERT INTO pending (note_id, payload, kind, created_at, answered) "
            "VALUES (?,?,?,?,0) "
            "ON CONFLICT(note_id) DO UPDATE SET "
            "payload=excluded.payload, kind=excluded.kind, "
            "created_at=excluded.created_at, answered=0",
            (note_id, json.dumps(payload, ensure_ascii=False), kind, now_iso()),
        )


def get_pending(note_id):
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM pending WHERE note_id=? AND answered=0", (note_id,)
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["payload"] = json.loads(d["payload"])
        return d


def remove_pending(note_id):
    with db() as conn:
        conn.execute("UPDATE pending SET answered=1 WHERE note_id=?", (note_id,))


def list_pending():
    with db() as conn:
        rows = conn.execute("SELECT * FROM pending WHERE answered=0 ORDER BY created_at").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d["payload"])
            out.append(d)
        return out


# --- Telegram ---
def _tg(method, params):
    """Вызов Telegram Bot API. Возвращает dict или None при ошибке."""
    if not TELEGRAM_BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN не задан")
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    data = urllib.parse.urlencode(params).encode("utf-8")
    try:
        with urllib.request.urlopen(url, data=data, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        logger.error("Telegram %s failed: %s", method, e)
        return None


def send_telegram_buttons(text, note_id, kind="single"):
    """
    Отправляет сообщение с 4 кнопками.
    callback_data = "<action>:<note_id>", где action in yes/no/always/never.
    Возвращает message_id или None.
    """
    if not TELEGRAM_CHAT_ID:
        logger.error("TELEGRAM_CHAT_ID не задан")
        return None

    keyboard = {
        "inline_keyboard": [
            [
                {"text": "✅ Да", "callback_data": f"yes:{note_id}"},
                {"text": "❌ Нет", "callback_data": f"no:{note_id}"},
                {"text": "🔁 Всегда", "callback_data": f"always:{note_id}"},
                {"text": "🚫 Никогда", "callback_data": f"never:{note_id}"},
            ]
        ]
    }
    resp = _tg(
        "sendMessage",
        {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "reply_markup": json.dumps(keyboard, ensure_ascii=False),
            "disable_web_page_preview": "true",
        },
    )
    if resp and resp.get("ok"):
        return resp["result"]["message_id"]
    return None


def answer_callback(callback_id, text=""):
    """Отвечает на нажатие кнопки (убирает 'часики' у клиента)."""
    return _tg("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})


def edit_message_reply_markup(chat_id, message_id):
    """Убирает кнопки у сообщения после ответа."""
    return _tg(
        "editMessageReplyMarkup",
        {
            "chat_id": chat_id,
            "message_id": message_id,
            "reply_markup": json.dumps({"inline_keyboard": []}),
        },
    )


def is_allowed_user(user_id):
    """Проверка по TELEGRAM_ALLOWED_USERS (список id через запятую)."""
    if not TELEGRAM_ALLOWED_USERS:
        return True  # если список пуст — не блокируем (доверяем чату)
    allowed = {x.strip() for x in TELEGRAM_ALLOWED_USERS.split(",") if x.strip()}
    return str(user_id) in allowed


# --- ИИ-советчик ---
def advise(from_email, subject, body):
    """
    Спрашивает LLM: это письмо заслуживает заметки в CRM или нет?
    Возвращает {decision, reason, model} или None при ошибке/таймауте.
    НИКОГДА не действует сам — только советует человеку.
    """
    if not FREELMM_KEY:
        return None

    # Кэш: если по этому письму уже был совет — не гоняем LLM снова
    h = email_hash(from_email, subject, body)
    with db() as conn:
        row = conn.execute(
            "SELECT decision, reason, model FROM advice_log "
            "WHERE email_hash=? AND decision IS NOT NULL "
            "ORDER BY id DESC LIMIT 1",
            (h,),
        ).fetchone()
        if row:
            return {"decision": row["decision"], "reason": row["reason"], "model": row["model"]}

    prompt = (
        "Ты — помощник CRM. Реши, заслуживает ли это письмо заметки в карточке клиента.\n"
        "Заметка нужна, если в письме есть: заказ, договорённость, важное событие, "
        "запрос клиента, коммерческое предложение по существу.\n"
        "Заметка НЕ нужна, если это: технический мусор, GUID/ID, автоответ, "
        "рассылка без адресности, спам, служебное уведомление.\n\n"
        f"От: {from_email}\n"
        f"Тема: {subject or ''}\n"
        f"Тело:\n{normalize_text(body)[:3000]}\n\n"
        "Ответь СТРОГО в формате JSON без пояснений:\n"
        '{"decision": "create" | "skip", "reason": "<кратко, до 120 символов>"}'
    )

    payload = json.dumps(
        {
            "model": ADVISOR_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.0,
            "max_tokens": 200,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        f"{FREELMM_BASE}/v1/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {FREELMM_KEY}",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        content = raw["choices"][0]["message"]["content"].strip()
        # Извлекаем JSON (модель может обернуть в ```json ... ```)
        m = re.search(r"\{.*\}", content, re.DOTALL)
        if not m:
            return None
        parsed = json.loads(m.group(0))
        decision = parsed.get("decision")
        reason = (parsed.get("reason") or "")[:120]
        if decision not in ("create", "skip"):
            return None
    except Exception as e:
        logger.warning("advise failed: %s", e)
        return None

    # Лог совета (human_decision заполнится позже)
    with db() as conn:
        conn.execute(
            "INSERT INTO advice_log (email_hash, decision, reason, model, created_at) "
            "VALUES (?,?,?,?,?)",
            (h, decision, reason, ADVISOR_MODEL, now_iso()),
        )

    return {"decision": decision, "reason": reason, "model": ADVISOR_MODEL}


def log_human_decision(note_id, human_decision):
    """После ответа человека — привязывает его решение к последнему совету по этому письму."""
    # note_id — это хэш письма; human_decision: 'create' | 'skip'
    with db() as conn:
        conn.execute(
            "UPDATE advice_log SET human_decision=? WHERE email_hash=? AND human_decision IS NULL",
            (human_decision, note_id),
        )


# --- Утилита: форматирование вопроса ---
def format_question(payload, advice=None):
    """
    payload: {from_email, subject, kind, recipients?}
    advice: {decision, reason} или None
    Возвращает текст сообщения для Telegram.
    """
    kind = payload.get("kind", "single")
    from_email = payload.get("from_email", "?")
    subject = payload.get("subject", "")

    if kind == "broadcast":
        rec = payload.get("recipients", [])
        found = payload.get("found_count", 0)
        total = payload.get("total_count", 0)
        text = (
            f"📤 Массовая рассылка ({found} из {total} клиентов найдено)\n"
            f"Тема: {subject}\n"
            f"Получатели: {', '.join(rec[:5])}" + ("…" if len(rec) > 5 else "") + "\n\n"
        )
    else:
        text = f"📧 Письмо от: {from_email}\nТема: {subject or '(без темы)'}\n\n"

    if advice:
        emoji = "✅" if advice["decision"] == "create" else "🚫"
        text += f"🤖 Советчик: {emoji} {advice['decision']} ({advice.get('reason', '')})\n\n"

    text += "Фиксируем?"
    return text


# --- Самопроверка при запуске как скрипта ---
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    init_db()
    print("DB инициализирована:", DB_PATH)
    print("Правил:", len(load_rules()))
    print("В pending:", len(list_pending()))
    print("Telegram токен:", "есть" if TELEGRAM_BOT_TOKEN else "НЕТ")
    print("Telegram chat_id:", "есть" if TELEGRAM_CHAT_ID else "НЕТ")
    print("FreeLLM ключ:", "есть" if FREELMM_KEY else "НЕТ")
