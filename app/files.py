"""Spec as a file: the PDF is stored by Telegram, not by our server.

The server computes SHA-256, the bot posts the file to a private service channel, the database keeps the file_id.
The file is not saved to the server disk.
Delivery - the bot sends the file to the private chat by file_id (no re-upload). The direct Telegram file link is never
given to the frontend: it contains the bot token.

Bot API limits (core.telegram.org/bots/api, version 10.4): a bot sends files up to 50 MB,
downloads up to 20 MB -> our limit is 20 MB (so the bot can download the file back if needed).
FILES_CHANNEL_ID - ID of the private channel where the bot is an admin (empty - file uploads are disabled).
"""
import hashlib
import os
import re

import httpx

from app.notifications import BOT_TOKEN

FILES_CHANNEL_ID = os.getenv("FILES_CHANNEL_ID", "").strip()
MAX_PDF_BYTES = 20 * 1024 * 1024
PDF_MAGIC = b"%PDF-"
TIMEOUT = httpx.Timeout(60.0, connect=10.0)


class FileError(Exception):
    """Error code for the frontend (errors.<code>)."""


def files_enabled() -> bool:
    return bool(FILES_CHANNEL_ID and BOT_TOKEN)


def clean_name(name: str | None) -> str:
    """File name for display: no path or control characters, at most 120 chars, always .pdf."""
    base = re.split(r"[\\/]", name or "")[-1]
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip() or "terms.pdf"
    if not base.lower().endswith(".pdf"):
        base += ".pdf"
    if len(base) > 120:
        base = base[:116] + ".pdf"
    return base


def check_pdf(data: bytes) -> str:
    """Check that this is a PDF of an allowed size; return the SHA-256 (hex)."""
    if not data:
        raise FileError("file_empty")
    if len(data) > MAX_PDF_BYTES:
        raise FileError("file_too_large")
    if not data.startswith(PDF_MAGIC):
        raise FileError("file_not_pdf")
    return hashlib.sha256(data).hexdigest()


def _api(method: str) -> str:
    return f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"


async def store_in_channel(data: bytes, name: str, caption: str) -> dict:
    """Send the PDF to the service channel. Return {file_id, file_unique_id, file_size}."""
    if not files_enabled():
        raise FileError("files_disabled")
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.post(_api("sendDocument"),
                                  data={"chat_id": FILES_CHANNEL_ID, "caption": caption[:1000],
                                        "disable_notification": "true"},
                                  files={"document": (name, data, "application/pdf")})
        body = r.json()
    except (httpx.HTTPError, ValueError) as e:
        # The request URL is not printed: it contains the bot token
        print(f"[FILES] failed to save to the channel: {type(e).__name__}")
        raise FileError("file_store_failed") from None
    if not body.get("ok"):
        print(f"[FILES] Telegram refused: {body.get('error_code')} {body.get('description')}")
        raise FileError("file_store_failed")
    doc = body["result"].get("document") or {}
    if not doc.get("file_id"):
        raise FileError("file_store_failed")
    return {"file_id": doc["file_id"], "file_unique_id": doc.get("file_unique_id"), "file_size": doc.get("file_size")}


XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


async def send_bytes_to_chat(chat_id: str, data: bytes, name: str, mime: str, caption: str) -> None:
    """Send a NEW in-memory file to a person's private chat (analytics export to Excel). Does not depend on the service
    channel (FILES_CHANNEL_ID): the file is stored nowhere except the recipient's chat."""
    if not BOT_TOKEN:
        raise FileError("files_disabled")
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.post(_api("sendDocument"), data={"chat_id": chat_id, "caption": caption[:1000]},
                                  files={"document": (name, data, mime)})
        body = r.json()
    except (httpx.HTTPError, ValueError) as e:
        print(f"[FILES] failed to send the file to chat {chat_id}: {type(e).__name__}")
        raise FileError("file_send_failed") from None
    if not body.get("ok"):
        print(f"[FILES] Telegram refused (chat {chat_id}): {body.get('error_code')} {body.get('description')}")
        raise FileError("bot_not_started" if body.get("error_code") == 403 else "file_send_failed")


async def send_to_chat(chat_id: str, file_id: str, caption: str) -> None:
    """Send a stored file to a person's private chat with the bot (by file_id, no re-upload)."""
    if not BOT_TOKEN:
        raise FileError("files_disabled")
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            r = await client.post(_api("sendDocument"),
                                  json={"chat_id": chat_id, "document": file_id, "caption": caption[:1000]})
        body = r.json()
    except (httpx.HTTPError, ValueError) as e:
        print(f"[FILES] failed to send to chat {chat_id}: {type(e).__name__}")
        raise FileError("file_send_failed") from None
    if not body.get("ok"):
        print(f"[FILES] Telegram refused (chat {chat_id}): {body.get('error_code')} {body.get('description')}")
        # 403 - the person has not started the bot or has blocked it: a bot cannot write first
        raise FileError("bot_not_started" if body.get("error_code") == 403 else "file_send_failed")
