"""Notifications shared by the web API and the operator worker.

- Telegram bot (`send_bot_message`) - any process can send, only TELEGRAM_BOT_TOKEN is needed.
- "Refresh the screen" (WebSocket event deal_updated) - sockets live only in the web API. Other processes (worker)
  signal via Postgres: `signal_deal_updated(db, deal_id)` -> `pg_notify('deal_updated', deal_id)`.
  The signal is delivered only after the transaction commits (if it rolls back - no signal); the web API listens to
  the channel (main.py, deal_updates_listener) and forwards the event to the deal participants.
- Message language - per recipient (app/bot_texts.py): code passes Msg(key, **values), the string is built here.
"""
import asyncio
import os

import httpx
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot_texts import Msg, button_label, lang_for, render
from app.database import async_session_maker

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
MINI_APP_LINK = os.getenv("MINI_APP_LINK", "https://t.me/ambershell_bot/AmberShellApp")
DEAL_UPDATED_CHANNEL = "deal_updated"
BOT_ATTEMPTS = 3


async def user_lang(chat_id: str) -> str:
    """Recipient's message language (bot_texts.lang_for). Database error - Russian."""
    from app.models import User   # imported here: models imports database, and many modules import notifications
    try:
        async with async_session_maker() as db:
            row = (await db.execute(select(User.language, User.language_code)
                                    .where(User.telegram_id == str(chat_id)))).first()
        return lang_for(row[0], row[1]) if row else lang_for(None, None)
    except Exception as e:
        print(f"[BOT] could not read the language of recipient {chat_id}: {type(e).__name__}")
        return lang_for(None, None)


async def build_message(chat_id: str, text_, deal_id: str | None, start: tuple[str, str] | None = None) -> dict:
    """sendMessage body in the recipient's language: text (Msg or string) and a button.
    Button: "Open deal" (deal_id set) / "Open AmberShell" (deal_id=None) /
    start = (caption key from bot_texts.BUTTONS, startapp parameter) - custom, e.g. ("open_control", "control")."""
    lang = await user_lang(chat_id)
    if start:
        button = {"text": button_label(start[0], lang), "url": f"{MINI_APP_LINK}?startapp={start[1]}"}
    elif deal_id:
        button = {"text": button_label("open_deal", lang), "url": f"{MINI_APP_LINK}?startapp=deal_{deal_id}"}
    else:
        button = {"text": button_label("open_app", lang), "url": MINI_APP_LINK}
    return {"chat_id": chat_id, "text": render(text_, lang), "reply_markup": {"inline_keyboard": [[button]]}}


async def send_bot_message(chat_id: str, text_: "Msg | str", deal_id: str | None,
                           start: tuple[str, str] | None = None):
    """Bot message to the recipient in their language (see build_message)."""
    if not BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = await build_message(chat_id, text_, deal_id, start)
    # Retry only when the message definitely did NOT go out: connection failed or Telegram answered 429
    # ("too many requests"). A response timeout is not retried - Telegram may have delivered it already, and the person
    # would get a duplicate. Logged: only the error kind and chat_id: the request URL contains the bot token, never print it.
    for attempt in range(1, BOT_ATTEMPTS + 1):
        retry_in = None
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(url, json=payload)
            if resp.status_code == 200:
                return
            if resp.status_code == 429:
                try:
                    retry_in = int(resp.json().get("parameters", {}).get("retry_after", 1))
                except Exception:
                    retry_in = 1
            print(f"[BOT] sendMessage to {chat_id} failed (attempt {attempt}):", resp.status_code, resp.text)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as e:
            retry_in = 2 * attempt
            print(f"[BOT] send to {chat_id} failed (attempt {attempt}): {type(e).__name__} {e}")
        except Exception as e:
            print(f"[BOT] send to {chat_id} failed (attempt {attempt}, not retried): {type(e).__name__} {e}")
        if retry_in is None or attempt == BOT_ATTEMPTS:
            return
        await asyncio.sleep(min(retry_in, 30))


async def signal_deal_updated(db: AsyncSession, deal_id: str) -> None:
    """"Deal changed" signal for the participants' screens. Delivered after this transaction commits."""
    await db.execute(text("SELECT pg_notify(:channel, :deal_id)"), {"channel": DEAL_UPDATED_CHANNEL, "deal_id": deal_id})
