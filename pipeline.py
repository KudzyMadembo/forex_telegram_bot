"""
Pipeline: Step 1 -> Step 2 -> Step 3 -> Step 4

Runs preflight once, then starts Telegram listener.
On each new message:
  - store raw message
  - run parser (Step 3)
  - run executor (Step 4)
"""

import os
import json
import asyncio
import logging
from datetime import timezone

from dotenv import load_dotenv
from telethon import TelegramClient, events
from telethon.errors import SessionPasswordNeededError

import MetaTrader5 as mt5

import Step1_preflight as step1_preflight
import step3_parser as step3_parser
import step4_execute as step4_execute


# =========================
# Logging
# =========================
os.makedirs("logs", exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[
        logging.FileHandler("logs/pipeline.log"),
        logging.StreamHandler(),
    ],
)

log = logging.getLogger("pipeline")


# =========================
# Helpers (from Step 2)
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


async def run_step3_and_step4(lock: asyncio.Lock):
    """
    Run Step 3 + Step 4 sequentially, guarded by a lock
    so concurrent Telegram events don't overlap.
    """
    async with lock:
        try:
            await asyncio.to_thread(step3_parser.main)
        except Exception as e:
            log.error("❌ Step 3 failed: %s", e)
            return

        try:
            await asyncio.to_thread(step4_execute.main)
        except Exception as e:
            log.error("❌ Step 4 failed: %s", e)


# =========================
# Pipeline main
# =========================
async def main():
    load_dotenv()

    # ---- Step 1: Preflight ----
    log.info("▶️ Step 1: preflight")
    step1_preflight.main()
    try:
        mt5.shutdown()
    except Exception:
        pass

    # ---- Step 2: Telegram listener ----
    api_id = int(env_required("API_ID"))
    api_hash = env_required("API_HASH")
    phone = env_required("PHONE_NUMBER")
    channel_hint = env_required("CHANNEL_USERNAME")

    data_dir = "data"
    os.makedirs(data_dir, exist_ok=True)

    raw_messages_path = os.path.join(data_dir, "raw_messages.jsonl")
    processed_ids_path = os.path.join(data_dir, "processed_ids.json")

    processed_ids = load_processed_ids(processed_ids_path)
    run_lock = asyncio.Lock()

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
        log.info("📩 New message captured | id=%s | chars=%d", msg.id, len(msg.message or ""))

        # ---- Step 3 + Step 4 ----
        await run_step3_and_step4(run_lock)

    log.info("👂 Pipeline running (Ctrl+C to stop)")
    await client.run_until_disconnected()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("🛑 Pipeline stopped by user")
