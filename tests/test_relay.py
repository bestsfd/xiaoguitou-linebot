import base64
import hashlib
import hmac
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from bot import app as relay

LINE_SECRET = "test-line-secret"
RELAY_SECRET = "test-relay-secret"
GROK_URL = "https://grok.example.test/webhook"


def sign_line(body: bytes, secret: str = LINE_SECRET) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


def text_event(eid: str, text: str = "珍奶 微糖微冰", source: dict | None = None) -> dict:
    return {
        "type": "message",
        "webhookEventId": eid,
        "timestamp": 1766100000000,
        "replyToken": "rt-" + eid,
        "deliveryContext": {"isRedelivery": False},
        "source": source or {"type": "user", "userId": "U1234567890abcdef"},
        "message": {"type": "text", "id": "m-" + eid, "text": text},
    }


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("LINE_CHANNEL_SECRET", LINE_SECRET)
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "test-token")
    monkeypatch.setenv("GROK_WEBHOOK_URL", GROK_URL)
    monkeypatch.setenv("RELAY_SIGNING_SECRET", RELAY_SECRET)
    relay.deduper.clear()
    relay._pending.clear()
    yield


@pytest.fixture
def captured(monkeypatch):
    """攔截對外 HTTP：LINE profile 與 Grok webhook。"""
    calls = {"profile": [], "forward": []}
    state = {"profile_status": 200, "forward_status": 200}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.line.me":
            calls["profile"].append(str(request.url))
            if state["profile_status"] != 200:
                return httpx.Response(state["profile_status"], json={})
            return httpx.Response(200, json={"displayName": "小明", "userId": "x"})
        calls["forward"].append(request)
        return httpx.Response(state["forward_status"], json={"ok": True})

    real = httpx.AsyncClient

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    monkeypatch.setattr(relay.httpx, "AsyncClient", factory)
    calls["state"] = state
    return calls


@pytest.fixture
def client():
    return TestClient(relay.app)


def post(client, payload, signature=None):
    body = json.dumps(payload, ensure_ascii=False).encode()
    sig = sign_line(body) if signature is None else signature
    return client.post("/callback", content=body, headers={"X-Line-Signature": sig,
                                                             "Content-Type": "application/json"})


# ---- health
def test_health(client):
    for p in ("/", "/health"):
        r = client.get(p)
        assert r.status_code == 200
        assert r.json()["status"] == "ok"


# ---- LINE 簽章
def test_verify_line_signature_unit():
    body = b'{"events":[]}'
    assert relay.verify_line_signature(body, sign_line(body), LINE_SECRET)
    assert not relay.verify_line_signature(body, sign_line(body, "wrong"), LINE_SECRET)
    assert not relay.verify_line_signature(body + b" ", sign_line(body), LINE_SECRET)
    assert not relay.verify_line_signature(body, "", LINE_SECRET)


def test_invalid_signature_400(client, captured):
    r = post(client, {"events": [text_event("e1")]}, signature="bad")
    assert r.status_code == 400
    r = post(client, {"events": [text_event("e1")]}, signature="")
    assert r.status_code == 400
    assert captured["forward"] == []


# ---- Verify 空 events
def test_verify_empty_events(client, captured):
    r = post(client, {"destination": "Uxxx", "events": []})
    assert r.status_code == 200
    assert captured["forward"] == []


def test_non_text_events_ignored(client, captured):
    ev = {"type": "follow", "webhookEventId": "f1", "source": {"type": "user", "userId": "U1"}}
    sticker = text_event("s1")
    sticker["message"] = {"type": "sticker", "id": "x"}
    r = post(client, {"events": [ev, sticker]})
    assert r.status_code == 200
    assert r.json()["accepted"] == 0
    assert captured["forward"] == []


# ---- 轉發與 Stripe-style 簽章
def test_forward_text_with_signature(client, captured):
    r = post(client, {"events": [text_event("e10", "大苑子 芭樂檸檬 去冰")]})
    assert r.status_code == 200
    assert r.json()["accepted"] == 1
    assert len(captured["forward"]) == 1
    req = captured["forward"][0]
    assert str(req.url) == GROK_URL
    payload = json.loads(req.content)
    assert payload["text"] == "大苑子 芭樂檸檬 去冰"
    assert payload["display_name"] == "小明"
    assert payload["webhook_event_id"] == "e10"
    assert payload["source_type"] == "user"
    assert captured["profile"] == ["https://api.line.me/v2/bot/profile/U1234567890abcdef"]
    header = req.headers["X-Drink-Signature"]
    assert relay.verify_drink_signature(req.content, header, RELAY_SECRET)
    assert not relay.verify_drink_signature(req.content, header, "other-secret")


def test_group_profile_endpoint(client, captured):
    src = {"type": "group", "groupId": "Cgroup1", "userId": "Uabcdef123456"}
    post(client, {"events": [text_event("g1", source=src)]})
    assert captured["profile"] == ["https://api.line.me/v2/bot/group/Cgroup1/member/Uabcdef123456"]
    assert json.loads(captured["forward"][0].content)["group_id"] == "Cgroup1"


def test_profile_failure_fallback(client, captured):
    captured["state"]["profile_status"] = 404
    post(client, {"events": [text_event("p1")]})
    assert json.loads(captured["forward"][0].content)["display_name"] == "abcdef"


# ---- 去重
def test_dedupe_redelivery(client, captured):
    payload = {"events": [text_event("dup1")]}
    r1 = post(client, payload)
    r2 = post(client, payload)
    assert r1.json()["accepted"] == 1
    assert r2.json()["accepted"] == 0
    assert len(captured["forward"]) == 1


def test_lru_deduper_eviction():
    d = relay.LRUDeduper(maxsize=2)
    assert not d.seen_before("a")
    assert not d.seen_before("b")
    assert d.seen_before("a")
    assert not d.seen_before("c")  # 淘汰 b
    assert not d.seen_before("b")
    assert not d.seen_before(None)
    assert not d.seen_before(None)


def test_forward_failure_allows_retry(client, captured):
    captured["state"]["forward_status"] = 500
    relay_sleep = relay.asyncio.sleep

    async def fast(_):
        return None

    relay.asyncio.sleep = fast
    try:
        post(client, {"events": [text_event("fail1")]})
    finally:
        relay.asyncio.sleep = relay_sleep
    assert len(captured["forward"]) == relay.FORWARD_RETRIES
    assert "fail1" in relay._pending
    captured["state"]["forward_status"] = 200
    r = post(client, {"events": [text_event("fail1")]})  # LINE 重送
    assert r.json()["accepted"] == 1
    assert "fail1" not in relay._pending


# ---- Stripe-style 簽章格式
def test_stripe_style_signature_format():
    body = '{"text":"珍奶"}'.encode()
    h = relay.make_drink_signature(body, RELAY_SECRET, 1766100000)
    t, v1 = h.split(",")
    assert t == "t=1766100000"
    expected = hmac.new(RELAY_SECRET.encode(), b"1766100000." + body, hashlib.sha256).hexdigest()
    assert v1 == "v1=" + expected
    assert relay.verify_drink_signature(body, h, RELAY_SECRET, now=1766100100)
    assert not relay.verify_drink_signature(body, h, RELAY_SECRET, now=1766100900)  # 超過容差
    assert not relay.verify_drink_signature(body + b"x", h, RELAY_SECRET, now=1766100000)
    assert not relay.verify_drink_signature(body, "garbage", RELAY_SECRET)
