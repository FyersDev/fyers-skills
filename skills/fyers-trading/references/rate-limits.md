# FYERS v3 Rate Limits & Error Handling

## Rate limits

Limits depend on the user's **API plan** and the **API type**
(source: https://fyers.in/api-docs/v3/getting-started/plans-and-limits/):

| API type | Standard | Prime |
|---|---|---|
| Data (quotes, depth, history, option chain) | 5/s · 50/min · 5,000/day | 10/s · 500/min · 5,00,000/day |
| Transactions & user info (orders, positions, funds, …) | 10/s · 200/min · 1,00,000/day | 10/s · 500/min · 5,00,000/day |
| Order ops (place + modify + cancel combined) | 10/s | 10/s |

**Ask the user which plan they're on. If unknown, assume Standard.**

- Exceed → **HTTP 429** / code `-429` (Standard plan: `-360`). Order ops return
  `Retry-After` (seconds) and `X-Retry-After-Ms` (ms) headers — honor them.
- Breaching the **per-minute** cap **more than 3 times in a day** gets the user **blocked
  for the rest of the day**. Build conservative pacing.
- **Don't poll for live prices** — use the data WebSocket (see `references/websocket.md`).
- WebSocket symbol limits are **per user, across all your connections** to that socket — a
  second connection does not add quota. Data socket **Standard 100 / Prime 5,000** symbols;
  TBT socket **Standard 1 / Prime 15** (Prime: up to 3 connections × 5 symbols). Going over the
  limit means the connection is not established.

### Practical pacing
**Enforce every window, not just per-second** — the per-minute cap is usually the one that
binds, and breaching it >3×/day blocks the user for the day. Pace to the tightest window:

| Calls | Standard: sustained pace | Prime: sustained pace |
|---|---|---|
| Data (quotes, history, option chain) | **≤1 request every 1.3 s** (≈46/min < 50/min; bursts ≤5/s) | ≤8 req/s (≈480/min < 500/min) |
| Transactions & user info | ≤3 req/s (≈180/min < 200/min) | ≤8 req/s |
| Order ops | also ≤10/s | also ≤10/s |

Use a limiter that tracks each window (e.g. one token bucket per window, or a sliding log of
timestamps checked against 1 s / 60 s / day), plus exponential backoff on 429. Count the
**daily** budget too: Standard data allows 5,000/day, so a backtest's history-chunk loop
should cache candles to disk instead of re-downloading. `scripts/fyers_client.py` handles 429
but does not pace for you.

## HTTP status codes
`200` OK · `400` bad request · `401` auth error · `403` permission error · `429` rate
limited (possibly blocked) · `500` server error.

## Common API error codes
| Code | Meaning | Action |
|---|---|---|
| -8 | Token expired | Re-login |
| -15 | Invalid token | Re-login |
| -16 | Server can't authenticate token | Re-login |
| -17 | Token invalid or expired | Re-login |
| -50 | One or more invalid params | Fix payload (see `message`) |
| -51 | Invalid order ID | Check id |
| -53 | Invalid position ID | Check id |
| -99 | Order rejected | Read rejection `message` |
| -300 | Invalid symbol | URL-encode specials (`M&M`→`M%26M`); verify vs master |
| -352 | Invalid App ID / no position to exit | Check creds / state |
| -360 | Standard-plan API rate limit exceeded | Back off; Prime has higher limits |
| -429 | API rate limit exceeded | Back off |

## Success codes
`200` info · `201` request made, no ack (poll orderbook) · `1101` order placed · `1102`
modified · `1103` cancelled · `1605` socket subscribed.

## Retry policy (recommended)
- `401` / negative auth codes (`-8/-15/-16/-17`) → **re-login once**, then surface the error.
  Don't retry-loop with a dead token.
- `429` → back off per `Retry-After`/`X-Retry-After-Ms`, then retry with exponential backoff.
  Safe for orders too: a rate-limited request was rejected, not processed.
- `5xx` on a **read** (GET: quotes, history, orderbook, positions…) → retry a few times with
  backoff + jitter.
- `5xx`, timeout, dropped connection or garbled response on a **write** (place / modify /
  cancel order, kill switch) → **never auto-retry.** The exchange may already have accepted
  it; a resend can create a duplicate live order. Treat the outcome as UNKNOWN: check once
  (orderbook by `orderTag` / order id, or kill-switch status), show the user the result, and
  let them decide. Code `201` (no ack) is also unknown — same check. `fyers_client.py` does
  this for you and raises `FyersOrderUnknown` if the check can't settle it
  (`references/orders.md` → Unclear outcome).
- Write that **never reached FYERS** (DNS failure, connection refused) → safe to retry;
  `fyers_client.py` raises `FyersNotSent`.
- `-50` / `-300` / `-99` → **do not retry**; the request is wrong — fix and report.
