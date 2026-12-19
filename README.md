# LINE 訂飲料 Webhook 中繼

無資料庫的 FastAPI 服務：接收 LINE Messaging API webhook，驗證簽章後把文字訊息轉發給 Grok Bot webhook。本服務不會呼叫 LINE reply / push API。

Render 啟動指令：

```bash
uvicorn bot.app:app --host 0.0.0.0 --port $PORT
```

## 環境變數

| 變數 | 用途 |
|---|---|
| `LINE_CHANNEL_SECRET` | 驗證 `X-Line-Signature` |
| `LINE_CHANNEL_ACCESS_TOKEN` | 查詢發送者 `displayName` |
| `GROK_WEBHOOK_URL` | Grok Bot webhook 網址 |
| `RELAY_SIGNING_SECRET` | 轉發時的 Stripe-style `X-Drink-Signature` 密鑰 |

不需要 `DATABASE_URL` 或 PostgreSQL。去重使用行程內記憶體 LRU。

## 行為

1. `POST /callback` 以 `LINE_CHANNEL_SECRET` 驗證 LINE 簽章。
2. LINE Verify 的空 `events` 回 `200 OK`。
3. 只轉發文字訊息；以 `webhookEventId` 去重。
4. 背景查詢 displayName，組成精簡 JSON，並以 `X-Drink-Signature: t=<unix>,v1=<hex HMAC-SHA256>` 簽章後 POST 到 `GROK_WEBHOOK_URL`。
5. webhook 立即回 `200`，不等待轉發完成。

健康檢查：`GET /` 與 `GET /health`。

## 測試

```bash
pip install -r requirements.txt
pytest tests/test_relay.py
```

## LINE Developers

1. Webhook URL 設為 `https://<host>/callback`。
2. 開啟 Use webhook。
3. 關閉自動回應（本服務不回覆 LINE）。
