"""LINE 揪團訂飲料：無資料庫的輕量中繼服務。

LINE -> POST /callback（驗簽、去重）-> 背景轉發給 Grok Bot Webhook（Stripe-style 簽章）。
本服務不會呼叫 LINE 的 reply / push API，不會主動對外發任何 LINE 訊息。

環境變數：
  LINE_CHANNEL_SECRET        LINE 驗簽用
  LINE_CHANNEL_ACCESS_TOKEN  查 displayName 用
  GROK_WEBHOOK_URL           Grok Bot Webhook Routine 網址
  RELAY_SIGNING_SECRET       轉發簽章密鑰（與 Grok Bot routine 的 sender secret 相同）
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from typing import Any

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request

log = logging.getLogger("drink_relay")

LINE_API = "https://api.line.me"
PROFILE_TIMEOUT = 5.0
FORWARD_TIMEOUT = 15.0
FORWARD_RETRIES = 3
DEDUPE_MAX = 5000

app = FastAPI(title="drink-order relay", docs_url=None, redoc_url=None, openapi_url=None)


# ---------------------------------------------------------------- 去重（記憶體 LRU）
class LRUDeduper:
    def __init__(self, maxsize: int = DEDUPE_MAX) -> None:
        self.maxsize = maxsize
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.Lock()

    def seen_before(self, key: str | None) -> bool:
        """第一次看到回 False 並記下；之後再看到回 True。key 為空時不去重。"""
        if not key:
            return False
        with self._lock:
            if key in self._seen:
                self._seen.move_to_end(key)
                return True
            self._seen[key] = None
            if len(self._seen) > self.maxsize:
                self._seen.popitem(last=False)
            return False

    def forget(self, key: str | None) -> None:
        if not key:
            return
        with self._lock:
            self._seen.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._seen.clear()


deduper = LRUDeduper()

# 背景轉發失敗時保留事件，等 LINE 重送或之後人工補送
_pending: dict[str, dict[str, Any]] = {}


# ---------------------------------------------------------------- 簽章
def verify_line_signature(body: bytes, signature: str, secret: str) -> bool:
    if not signature or not secret:
        return False
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature)


def make_drink_signature(body: bytes, secret: str, timestamp: int | None = None) -> str:
    """Stripe-style: t=<unix_seconds>,v1=<hex HMAC-SHA256("{t}.{raw_body}")>"""
    t = int(time.time()) if timestamp is None else int(timestamp)
    signed = str(t).encode("ascii") + b"." + body
    v1 = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={t},v1={v1}"


def verify_drink_signature(body: bytes, header: str, secret: str, tolerance: int = 300,
                           now: int | None = None) -> bool:
    """供驗證端參考：檢查格式、HMAC 與時間容差。"""
    try:
        parts = dict(p.split("=", 1) for p in header.split(","))
        t = int(parts["t"])
        v1 = parts["v1"]
    except Exception:
        return False
    expected = make_drink_signature(body, secret, t).split("v1=", 1)[1]
    if not hmac.compare_digest(expected, v1):
        return False
    current = int(time.time()) if now is None else now
    return abs(current - t) <= tolerance


# ---------------------------------------------------------------- LINE Profile
def _fallback_name(user_id: str | None) -> str:
    return (user_id or "")[-6:] or "unknown"


async def fetch_display_name(source: dict[str, Any], client: httpx.AsyncClient | None = None) -> str:
    user_id = source.get("userId")
    stype = source.get("type")
    token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "")
    if not user_id or not token:
        return _fallback_name(user_id)
    if stype == "group" and source.get("groupId"):
        url = f"{LINE_API}/v2/bot/group/{source['groupId']}/member/{user_id}"
    elif stype == "room" and source.get("roomId"):
        url = f"{LINE_API}/v2/bot/room/{source['roomId']}/member/{user_id}"
    else:
        url = f"{LINE_API}/v2/bot/profile/{user_id}"
    own = client is None
    client = client or httpx.AsyncClient(timeout=PROFILE_TIMEOUT)
    try:
        r = await client.get(url, headers={"Authorization": f"Bearer {token}"})
        if r.status_code == 200:
            name = (r.json() or {}).get("displayName")
            if name:
                return str(name)
        log.warning("profile lookup failed status=%s", r.status_code)
    except Exception as exc:  # noqa: BLE001
        log.warning("profile lookup error: %s", type(exc).__name__)
    finally:
        if own:
            await client.aclose()
    return _fallback_name(user_id)


# ---------------------------------------------------------------- 轉發
def build_payload(event: dict[str, Any], display_name: str) -> dict[str, Any]:
    src = event.get("source") or {}
    msg = event.get("message") or {}
    return {
        "type": "line_text",
        "webhook_event_id": event.get("webhookEventId"),
        "timestamp": event.get("timestamp"),
        "is_redelivery": bool((event.get("deliveryContext") or {}).get("isRedelivery")),
        "source_type": src.get("type"),
        "group_id": src.get("groupId"),
        "room_id": src.get("roomId"),
        "user_id": src.get("userId"),
        "display_name": display_name,
        "message_id": msg.get("id"),
        "text": msg.get("text", ""),
        "reply_token": event.get("replyToken"),
    }


async def forward_event(event: dict[str, Any], client: httpx.AsyncClient | None = None) -> bool:
    event_id = event.get("webhookEventId")
    url = os.environ.get("GROK_WEBHOOK_URL", "")
    secret = os.environ.get("RELAY_SIGNING_SECRET", "")
    own = client is None
    client = client or httpx.AsyncClient(timeout=FORWARD_TIMEOUT)
    try:
        name = await fetch_display_name(event.get("source") or {}, client)
        payload = build_payload(event, name)
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if not url or not secret:
            log.error("GROK_WEBHOOK_URL or RELAY_SIGNING_SECRET not set; event %s kept pending", event_id)
            if event_id:
                _pending[event_id] = event
                deduper.forget(event_id)
            return False
        for attempt in range(1, FORWARD_RETRIES + 1):
            try:
                r = await client.post(
                    url,
                    content=body,
                    headers={
                        "Content-Type": "application/json; charset=utf-8",
                        "X-Drink-Signature": make_drink_signature(body, secret),
                    },
                )
                if 200 <= r.status_code < 300:
                    if event_id:
                        _pending.pop(event_id, None)
                    log.info("forwarded event %s status=%s", event_id, r.status_code)
                    return True
                log.warning("forward attempt %s event %s status=%s", attempt, event_id, r.status_code)
            except Exception as exc:  # noqa: BLE001
                log.warning("forward attempt %s event %s error=%s", attempt, event_id, type(exc).__name__)
            if attempt < FORWARD_RETRIES:
                await asyncio.sleep(2 ** (attempt - 1))
        # 全部失敗：保留並允許 LINE 重送時再處理
        if event_id:
            _pending[event_id] = event
            deduper.forget(event_id)
        return False
    finally:
        if own:
            await client.aclose()


# ---------------------------------------------------------------- 路由
@app.get("/")
@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "service": "drink-order-relay", "pending": len(_pending)}


def _is_text_message(ev: Any) -> bool:
    return (
        isinstance(ev, dict)
        and ev.get("type") == "message"
        and isinstance(ev.get("message"), dict)
        and ev["message"].get("type") == "text"
    )


@app.post("/callback")
async def callback(request: Request, background: BackgroundTasks):
    body = await request.body()
    secret = os.environ.get("LINE_CHANNEL_SECRET", "")
    if not secret:
        raise HTTPException(500, "LINE_CHANNEL_SECRET not set")
    if not verify_line_signature(body, request.headers.get("X-Line-Signature", ""), secret):
        raise HTTPException(400, "Invalid signature")
    try:
        data = json.loads(body.decode("utf-8") or "{}")
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    events = data.get("events") if isinstance(data, dict) else None
    if not events:  # LINE Webhook Verify 測試請求
        return "OK"
    accepted = 0
    for ev in events:
        if not _is_text_message(ev):
            continue
        if deduper.seen_before(ev.get("webhookEventId")):
            continue
        background.add_task(forward_event, ev)
        accepted += 1
    return {"status": "ok", "accepted": accepted}
