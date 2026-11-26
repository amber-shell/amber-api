import os
import hmac
import hashlib
from urllib.parse import parse_qsl
import json
from fastapi import HTTPException, Request, Security
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
import dotenv
import time

dotenv.load_dotenv()
security = HTTPBearer()

def validate_init_data(init_data: str, max_age: int = 24 * 3600) -> dict:
    # if init_data == "test_init_data" and os.getenv("ENV") == "dev":
    #     return {"id": "123456789", "first_name": "Test User"}

    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not bot_token:
        raise ValueError("Bot token not configured")

    parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        raise ValueError("Missing hash")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    computed = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(computed, received_hash):
        raise ValueError("Invalid signature")

    if time.time() - int(parsed.get("auth_date", 0)) > max_age:
        raise ValueError("initData expired")

    if "user" not in parsed:
        raise ValueError("No user in initData")
    user = json.loads(parsed["user"])
    # GROW-03: the launch link parameter (startapp=...) - in the signed data, cannot be forged. The key starts with "_"
    # so it is not confused with Telegram user fields; read only by upsert_user when creating the user.
    user["_start_param"] = parsed.get("start_param")
    return user

def verify_telegram_init_data(request: Request, credentials: HTTPAuthorizationCredentials = Security(security)) -> dict:
    try:
        user = validate_init_data(credentials.credentials)
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Authentication error: {e}")
    # SEC-12: per-user request rate - only after the signature check (a Telegram ID cannot be forged,
    # otherwise an attacker could "eat" someone else's bucket). Heavy actions - a separate, smaller bucket.
    from app import ratelimit
    uid = str(user.get("id"))
    ok, retry = ratelimit.user_limiter.allow(uid)
    if ok and ratelimit.is_heavy(request.method, request.url.path):
        ok, retry = ratelimit.heavy_limiter.allow(uid)
    if not ok:
        print(f"[RATE] user {uid}: too many requests ({request.method} {request.url.path})")
        raise HTTPException(status_code=429, detail="rate_limited", headers={"Retry-After": str(retry)})
    return user