"""
sync_crm_events.py — сбор писем (INBOX + Sent) и постановка вопросов в Telegram.

НЕ создаёт заметки. Только:
  - проверяет правила (apply_rules) → если правило есть, действует (создаёт заметку)
  - иначе зовёт советчика (advise), кладёт в pending и шлёт кнопки в Telegram

Создание заметок по нажатию кнопок — в process_telegram_reply.py (Шаг 3).
"""

import email
import imaplib
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from email.header import decode_header
from pathlib import Path

import requests
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).parent))
import crm_helper as H

load_dotenv("/mnt/ai-ssd/hermes/.env")

TOKEN = os.getenv("MOYSKLAD_TOKEN")
MH = {"Authorization": f"Bearer {TOKEN}", "Accept-Encoding": "gzip"}
BASE = "https://api.moysklad.ru/api/remap/1.2"
OWNER_ID = "f689640d-f14b-11e3-753d-002590a28eca"
TARGET_TAGS = {"глазури", "кондитерка"}

MAIL_USER = "artem_s@chocoladovo.by"
SENT_FOLDER = "&BB4EQgQ,BEAEMAQyBDsENQQ9BD0ESwQ1-"


# --- 1. Клиенты: Самсонов + (глазури | кондитерка), кэш + параллельность ---
CACHE_PATH = Path("/mnt/ai-ssd/hermes/cache/clients_cache.json")


def _fetch_contacts(cp, headers):
    """Тянет email из contactpersons одного контрагента. Retry 2 раза."""
    href = cp.get("contactpersons", {}).get("meta", {}).get("href")
    if not href:
        return None
    for attempt in range(2):
        try:
            r = requests.get(href, headers=headers, timeout=60)
            if r.status_code == 200:
                for c in r.json().get("rows", []):
                    e = c.get("email")
                    if e and "@" in str(e):
                        return str(e).lower().strip()
                return None
        except Exception:
            if attempt == 0:
                time.sleep(2)
    return None


def get_clients(refresh=False):
    """Возвращает [{id, name, email}]. Кэш в CACHE_PATH, инкрементальное обновление."""
    old_cache = {}
    if CACHE_PATH.exists() and not refresh:
        try:
            old_cache = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        except Exception:
            old_cache = {}

    # Тянем всех контрагентов (пагинация, 1000 за 9 сек)
    all_cp = []
    offset = 0
    while True:
        url = f"{BASE}/entity/counterparty?limit=1000&offset={offset}&filter=archived=false"
        r = requests.get(url, headers=MH, timeout=60)
        if r.status_code != 200:
            print(f"⚠️ clients: {r.status_code}")
            break
        rows = r.json().get("rows", [])
        if not rows:
            break
        all_cp.extend(rows)
        offset += len(rows)
        if len(rows) < 1000:
            break

    # Фильтр: владелец Самсонов + тег глазури|кондитерка
    targets = []
    for cp in all_cp:
        owner_href = cp.get("owner", {}).get("meta", {}).get("href", "")
        if OWNER_ID not in owner_href:
            continue
        tags = {t.lower() for t in cp.get("tags", [])}
        if not (tags & TARGET_TAGS):
            continue
        targets.append(cp)

    print(f"Целевых контрагентов: {len(targets)}")
    if refresh or not old_cache:
        print("  полный перетяг контактов (параллельно, 8 потоков)...")
        need = targets
    else:
        need = []
        for cp in targets:
            size = cp.get("contactpersons", {}).get("meta", {}).get("size", 0)
            cached = old_cache.get(cp["id"])
            if not cached or cached.get("size") != size:
                need.append(cp)
        print(f"  кэш есть, к обновлению: {len(need)} контрагентов")

    # Параллельно тянем контакты для need
    new_emails = {}
    if need:
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = {ex.submit(_fetch_contacts, cp, MH): cp for cp in need}
            for f in as_completed(futs):
                cp = futs[f]
                email = f.result()
                new_emails[cp["id"]] = email

    # Собираем результат из кэша + новый
    result = []
    for cp in targets:
        cp_id = cp["id"]
        size = cp.get("contactpersons", {}).get("meta", {}).get("size", 0)
        if cp_id in new_emails:
            email = new_emails[cp_id]
        else:
            cached = old_cache.get(cp_id, {})
            email = cached.get("email")
        if email:
            result.append({"id": cp_id, "name": cp.get("name"), "email": email})

    # Сохраняем обновлённый кэш
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    cache_out = {}
    for cp in targets:
        cp_id = cp["id"]
        size = cp.get("contactpersons", {}).get("meta", {}).get("size", 0)
        if cp_id in new_emails:
            email = new_emails[cp_id]
        else:
            email = old_cache.get(cp_id, {}).get("email")
        cache_out[cp_id] = {"size": size, "email": email}
    CACHE_PATH.write_text(json.dumps(cache_out, ensure_ascii=False, indent=1), encoding="utf-8")

    return result


# --- 2. Почта: папка, за 2 дня ---
def get_emails(folder="INBOX", limit=50):
    secrets_path = Path.home() / ".config" / "rubit-mcp-mail" / "secrets.json"
    data = json.loads(secrets_path.read_text(encoding="utf-8"))
    password = data.get("password:mailru") or data.get("mailru")

    imap = imaplib.IMAP4_SSL("imap.mail.ru", timeout=120)
    imap.login(MAIL_USER, password)
    try:
        imap.select(folder)
    except Exception as e:
        print(f"⚠️ Не удалось открыть папку {folder!r}: {e}")
        imap.logout()
        return []

    since = time.strftime("%d-%b-%Y", time.localtime(time.time() - 2 * 86400))
    _, data = imap.search(None, "SINCE", since)
    ids = data[0].split()
    emails = []
    for eid in ids[-limit:]:
        _, msg_data = imap.fetch(eid, "(RFC822)")
        if not msg_data or not msg_data[0]:
            continue
        msg = email.message_from_bytes(msg_data[0][1])

        def hdr(name):
            v = msg.get(name, "")
            if not v:
                return ""
            try:
                parts = decode_header(v)
                return "".join(
                    p.decode(c or "utf-8", errors="ignore") if isinstance(p, bytes) else p
                    for p, c in parts
                )
            except Exception:
                return str(v)

        from_email = ""
        fh = hdr("From")
        if "<" in fh:
            from_email = fh.split("<")[1].split(">")[0].lower().strip()
        else:
            from_email = fh.lower().strip()

        subject = hdr("Subject")

        body = ""

        def decode_part(part):
            payload = part.get_payload(decode=True)
            if not payload:
                return ""
            charset = part.get_content_charset() or "utf-8"
            try:
                return payload.decode(charset, errors="ignore")
            except Exception:
                return payload.decode("utf-8", errors="ignore")

        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_type() == "text/plain":
                    body = decode_part(part)
                    if body:
                        break
        else:
            body = decode_part(msg)

        emails.append(
            {
                "from": from_email,
                "to": hdr("To"),
                "cc": hdr("Cc"),
                "bcc": hdr("Bcc"),
                "subject": subject,
                "body": body[:2000],
                "date": msg.get("Date", ""),
                "folder": folder,
            }
        )
    imap.logout()
    return emails


# --- 3. Парсинг получателей ---
def parse_addrs(*fields):
    out = []
    for f in fields:
        if not f:
            continue
        for m in re.finditer(r"[\w.+-]+@[\w-]+\.[\w.-]+", f):
            a = m.group(0).lower().strip()
            if a and a not in out:
                out.append(a)
    return out


def is_broadcast(msg):
    """Рассылка: есть Bcc и в нём >1 адреса."""
    bcc = parse_addrs(msg.get("bcc", ""))
    return len(bcc) > 1


def note_id_for(msg):
    return H.email_hash(msg["from"], msg["subject"], msg["body"])


# --- 4. Создание заметки (только когда правило сработало) ---
def create_note(cp_id, text):
    url = f"{BASE}/entity/counterparty/{cp_id}/notes"
    r = requests.post(url, headers=MH, json={"description": text}, timeout=30)
    return r.status_code in (200, 201)


# --- 5. Обработка одного письма ---
def process_single(msg, clients_by_email, stats):
    from_email = msg["from"]
    nid = note_id_for(msg)

    # уже спрашивали?
    if H.get_pending(nid):
        stats["already"] += 1
        return

    rule = H.apply_rules(from_email, msg["subject"], msg["body"])
    client = clients_by_email.get(from_email)

    if rule:
        # Правило есть — действуем
        if rule["action"] == "skip":
            stats["skip"] += 1
            print(f"  🚫 {from_email}: по правилу skip")
            return
        if rule["action"] == "create" and client:
            # Сжимаем и создаём заметку
            summary = summarize(msg["body"])
            if create_note(client["id"], f"Из письма: {summary}"):
                stats["created"] += 1
                print(f"  ✅ {client['name']}: по правилу create")
            else:
                stats["errors"] += 1
                print(f"  ❌ {client['name']}: ошибка создания")
            return
        # правило create, но клиента нет в списке — пропускаем
        stats["skip"] += 1
        return

    # Правила нет — спрашиваем человека
    if not client:
        # не из целевого списка — молча игнорируем
        stats["ignored"] += 1
        return

    advice = H.advise(from_email, msg["subject"], msg["body"])
    payload = {
        "kind": "single",
        "from_email": from_email,
        "subject": msg["subject"],
        "body": msg["body"],
        "client_id": client["id"],
        "client_name": client["name"],
        "folder": msg["folder"],
    }
    H.save_pending(nid, payload, "single")
    text = H.format_question(payload, advice)
    if H.send_telegram_buttons(text, nid, "single"):
        stats["asked"] += 1
        print(f"  ❓ {client['name']}: вопрос отправлен")
    else:
        stats["errors"] += 1


# --- 6. Обработка рассылки (BCC) ---
def process_broadcast(msg, clients_by_email, stats):
    all_recipients = parse_addrs(msg.get("to", ""), msg.get("cc", ""), msg.get("bcc", ""))
    found = []
    for e in all_recipients:
        c = clients_by_email.get(e)
        if c:
            found.append({"email": e, "id": c["id"], "name": c["name"]})

    if not found:
        stats["ignored"] += 1
        print("  ⏭ рассылка: ни один получатель не в целевом списке")
        return

    # note_id — по (from, subject, bcc) чтобы не дублировать одну рассылку
    nid = H.email_hash(msg["from"], msg["subject"], msg.get("bcc", ""))
    if H.get_pending(nid):
        stats["already"] += 1
        return

    rule = H.apply_rules(msg["from"], msg["subject"], msg["body"])
    if rule and rule["action"] == "skip":
        stats["skip"] += 1
        return

    advice = H.advise(msg["from"], msg["subject"], msg["body"])
    payload = {
        "kind": "broadcast",
        "from_email": msg["from"],
        "subject": msg["subject"],
        "body": msg["body"],
        "recipients": [f["email"] for f in found],
        "clients": found,
        "found_count": len(found),
        "total_count": len(all_recipients),
    }
    H.save_pending(nid, payload, "broadcast")
    text = H.format_question(payload, advice)
    if H.send_telegram_buttons(text, nid, "broadcast"):
        stats["asked"] += 1
        print(f"  ❓ рассылка: {len(found)} из {len(all_recipients)} — вопрос отправлен")
    else:
        stats["errors"] += 1


# --- 7. Сжатие (нужно для create по правилу) ---
def summarize(text):
    for marker in [
        "-----Original Message-----",
        "From:",
        "От:",
        "________________________________",
    ]:
        if marker in text:
            text = text.split(marker)[0]
    for marker in ["Best regards", "С уважением", "С уважением,"]:
        if marker in text:
            text = text.split(marker)[0]
    text = text.strip()
    if not text:
        return "Текст письма пуст."

    payload = {
        "model": "qwen3-coder-plus",
        "messages": [
            {
                "role": "system",
                "content": "Сожми суть письма до 1-2 предложений. Только конкретика. Без воды.",
            },
            {"role": "user", "content": text[:3000]},
        ],
        "temperature": 0.2,
        "max_tokens": 150,
    }
    for attempt in range(3):
        try:
            r = requests.post(
                "http://127.0.0.1:3001/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {os.getenv('HERMES_CUSTOM_127_0_0_1_3001_API_KEY')}"
                },
                json=payload,
                timeout=60,
            )
            if r.status_code == 200:
                return r.json()["choices"][0]["message"]["content"].strip()
            if r.status_code in (429, 502, 503):
                time.sleep(5)
                continue
            return "Не удалось сжать."
        except Exception:
            time.sleep(5)
    return "Не удалось сжать."


# --- 8. Main ---
def main():
    H.init_db()

    print("Загружаем клиентов (Самсонов + глазури|кондитерка)...")
    clients = get_clients()
    print(f"Клиентов в целевом списке: {len(clients)}")
    clients_by_email = {c["email"]: c for c in clients}

    stats = {"created": 0, "asked": 0, "skip": 0, "ignored": 0, "already": 0, "errors": 0}

    print("\n--- INBOX ---")
    inbox = get_emails("INBOX")
    print(f"Писем: {len(inbox)}")
    for msg in inbox:
        if is_broadcast(msg):
            process_broadcast(msg, clients_by_email, stats)
        else:
            process_single(msg, clients_by_email, stats)

    print("\n--- SENT ---")
    sent = get_emails(SENT_FOLDER)
    print(f"Писем: {len(sent)}")
    for msg in sent:
        if is_broadcast(msg):
            process_broadcast(msg, clients_by_email, stats)
        # исходящие без BCC пока не обрабатываем (позже, если надо)

    print("\n=== ИТОГО ===")
    print(f"  создано по правилам: {stats['created']}")
    print(f"  вопросов в TG:       {stats['asked']}")
    print(f"  пропущено по правилу: {stats['skip']}")
    print(f"  проигнорировано:      {stats['ignored']}")
    print(f"  уже в pending:        {stats['already']}")
    print(f"  ошибок:               {stats['errors']}")


if __name__ == "__main__":
    main()
