"""
Step 2: Telegram Listener
- Connects to Telegram
- Resolves target channel
- Listens to NEW messages only
- Stores raw messages safely
- No parsing, no trading
"""

import os
import json
import asyncio
import logging
from datetime import timezone

from dotenv import load_dotenv
from telethon import TelegramClient, events
from telethon.errors import SessionPasswordNeededError


# =========================
# Logging
# =========================
os.makedirs("logs", exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[
        logging.FileHandler("logs/telegram.log"),
        logging.StreamHandler(),
    ],
)

log = logging.getLogger("telegram_listener")


# =========================
# Helpers
# =========================
def env_required(name: str) -> str:
    v = os.getenv(name)
    if not v:
        raise ValueError(f"Missing env var: {name}")
    return v.strip()


def load_processed_ids(path: str) -> set:
    if not os.path.exists(path):
        return set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            return set(json.load(f).get("processed_ids", []))
    except Exception:
        return set()


def save_processed_ids(path: str, ids: set):
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"processed_ids": list(ids)}, f, indent=2)


def append_raw_message(path: str, payload: dict):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=False) + "\n")


# =========================
# Main Listener
# =========================
async def main():
    load_dotenv()

    api_id = int(env_required("API_ID"))
    api_hash = env_required("API_HASH")
    phone = env_required("PHONE_NUMBER")
    channel_hint = env_required("CHANNEL_USERNAME")

    data_dir = "data"
    os.makedirs(data_dir, exist_ok=True)

    raw_messages_path = os.path.join(data_dir, "raw_messages.jsonl")
    processed_ids_path = os.path.join(data_dir, "processed_ids.json")

    processed_ids = load_processed_ids(processed_ids_path)

    client = TelegramClient("tg_session", api_id, api_hash)

    log.info("🚀 Starting Telegram client...")
    await client.connect()

    if not await client.is_user_authorized():
        log.info("🔐 Telegram login required")
        await client.send_code_request(phone)
        code = input("Enter Telegram login code: ").strip()
        try:
            await client.sign_in(phone=phone, code=code)
        except SessionPasswordNeededError:
            pw = input("Two-step password: ").strip()
            await client.sign_in(password=pw)

    # Resolve channel (username OR exact title)
    entity = None
    try:
        entity = await client.get_entity(channel_hint)
    except Exception:
        async for dialog in client.iter_dialogs():
            if (dialog.name or "").strip().lower() == channel_hint.lower():
                entity = dialog.entity
                break

    if entity is None:
        raise RuntimeError(f"Could not resolve channel: {channel_hint}")

    log.info("✅ Listening to channel: %s", channel_hint)
    log.info("📦 Loaded processed IDs: %d", len(processed_ids))

    @client.on(events.NewMessage(chats=entity))
    async def handler(event):
        msg = event.message

        if msg.id in processed_ids:
            return

        processed_ids.add(msg.id)
        save_processed_ids(processed_ids_path, processed_ids)

        payload = {
            "message_id": msg.id,
            "date_utc": msg.date.astimezone(timezone.utc).isoformat() if msg.date else None,
            "channel": channel_hint,
            "sender_id": msg.sender_id,
            "text": msg.message,
            "raw": True,
        }

        append_raw_message(raw_messages_path, payload)

        log.info("📩 New message captured | id=%s | chars=%d",
                 msg.id, len(msg.message or ""))

    log.info("👂 Telegram listener running (Ctrl+C to stop)")
    await client.run_until_disconnected()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("🛑 Listener stopped by user")
