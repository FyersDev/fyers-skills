# FYERS v3 Orders & Positions

> **Real money.** Default every order script to dry-run. Require explicit opt-in for live
> placement. Confirm with the user before any live place/modify/cancel. See the safety
> rules in `SKILL.md`. Enum codes are in `references/endpoints.md` — use them exactly.

## Before any order: validate the symbol (required)

Always confirm the symbol exists in the **daily symbol master** before building or
sending an order. A typo or stale expiry otherwise fails live with code `-300`, and the
master also gives you the lot size to validate `qty`.

```bash
python scripts/fyers_symbols.py info NSE_CM NSE:SBIN-EQ   # found → real symbol + lot/tick
```
```python
from fyers_symbols import validate_symbol
from helper import order_checks

rec = validate_symbol("NSE:BANKNIFTY26JUL65000CE")  # raises if symbol not real
result = order_checks("NSE:BANKNIFTY26JUL65000CE", qty=30, price=805.03, master_record=rec)
# result = {'qty': 30, 'price': 805.05, 'lot_size': 30, 'warnings': ['price rounded ...']}
```
`fyers_client.place_order()` runs symbol existence + lot-size + expiry checks automatically
(`validate_symbol=True` default) — including in dry-run. For full pre-flight (tick rounding,
DTE warnings), call `order_checks()` from `scripts/helper.py` before building the order.

## Place a regular order — POST `/api/v3/orders/sync`

```json
{ "symbol":"NSE:SBIN-EQ", "qty":1, "type":2, "side":1, "productType":"INTRADAY",
  "limitPrice":0, "stopPrice":0, "disclosedQty":0, "validity":"DAY",
  "offlineOrder":false, "stopLoss":0, "takeProfit":0, "orderTag":"mybot",
  "isSliceOrder":false }
```
Field rules:
- `type`: `1` Limit (needs `limitPrice`), `2` Market, `3` SL-M (needs `stopPrice`),
  `4` SL-L (needs `stopPrice` + `limitPrice`).
- SL-L: buy → `stopPrice < limitPrice`; sell → `stopPrice > limitPrice`.
- `productType`: `CNC` equity delivery · `INTRADAY` · `MARGIN` derivatives carry-forward
  · `CO` (stopLoss mandatory, in **points**, multiple of 0.05; validity DAY; disclosedQty 0)
  · `BO` (stopLoss + takeProfit mandatory, in **rupees**; validity DAY) · `MTF` (needs activation).
  ⚠️ **CO and BO are deprecated by FYERS** (changelog 02 Aug 2026) — don't use them in new
  code; for stop-loss/target on an open position use the positions SL/TP modify instead.
- `orderTag`: alphanumeric 1–30 chars; not for BO/CO; can't be the clientId or "Untagged".
- `isSliceOrder: true` auto-slices large F&O orders (NSE CM/NFO/BFO only, ≤10 slices). Each
  slice is a separate order with its own ID. The response has **no top-level `s`**:
  `{"code":1101,"message":"Order Slice placed successfully","data":[{"statusCode":200,
  "body":{"s":"ok","code":1101,"id":"…"}}, …]}`. `place_order()` judges each slice and returns
  `s` = `ok` (all placed) / `partial` (some rejected — part of the quantity is live) / `error`,
  plus `ids` (live slice IDs only), `id` (first live slice — never a rejected one) and
  `slices` (`[{id, outcome, message}]`). The same contract is used when the result is reached
  through the order-book check.
  - **Partial fills are executions, not rejections.** If the check finds an order (or slice)
    that is cancelled / expired / rejected but has `filledQty > 0`, the result is
    `s: "partial"` with `filledQty` and a "Do not resend the full quantity" message; that
    slice's outcome is `partially_filled` and its id is in `ids`. Only orders with no fill
    count as rejected.
  - A sliced order always returns `id` / `ids` / `slices`, even with a single slice.
  - A slice with a **5xx `statusCode` is unclear** even if its body says `error` — it may
    have gone through — so it goes to the check, not counted as rejected.
  - **A sliced order settles from the order book only when every slice is accounted for**:
    the slice count must be known from the response and all slices must be visible. After a
    502 / timeout with no slice response the count is unknown, so the outcome stays UNKNOWN
    (with the slices found so far listed) — never "rejected" or "confirmed" from a partial
    view, which could lead to resubmitting quantity that is still in transit.

Response: `{"s":"ok","code":1101,"message":"Order submitted... Ref. No.XXX","id":"XXX"}`.
Code `201` = request made but no ack → the client treats it as an unclear outcome (below).

### Unclear outcome — never resend blindly
Every write (`place_order`, `cancel_order`, `activate_killswitch`) goes through one path that
**never resends**:

| What happened | Client does | Logged `outcome` |
|---|---|---|
| Accepted (`s: ok`) | returns the response | `submitted` |
| Sliced order, every slice definite | returns `s` ok / partial / error with `ids`, `slices` | `submitted` / `partial` / `rejected` |
| Rejected (4xx / `s: error`) | returns / raises it unchanged | `rejected` / `error` |
| Never reached FYERS (DNS failure, connection refused) | raises `FyersNotSent` — safe to retry | `not_sent` |
| **Unclear**: 5xx, timeout, dropped connection, garbled body, code `201` | **one read-only check** (order book by tag / by id, or kill-switch status), then: | |
| → check settles it | prints `NOTE: …` to stderr, returns `{"verified": true, ...}` | `confirmed_after_check` / `rejected_after_check` |
| → still unclear | raises `FyersOrderUnknown`; the message says what may have happened, the check result, and what to re-check | `unknown` |

**Order tags:** `place_order()` works on a copy of your dict. **A tag you supply is sent
unchanged.** An untagged order gets a generated unique tag (`ai` + 16 chars; none on BO/CO).
The tag sent is returned as `result["orderTag"]` and `e.order_tag`. The orderbook returns
tags **prefixed**, e.g. `"orderTag": "1:mybot"` — `find_orders_by_tag()` ignores the prefix.
**Automatic confirmation only works for tags the client generates** (unique to that attempt).
If you set your own `orderTag`, an unclear outcome always stays UNKNOWN — your tag may be shared
with earlier orders, so a match can't be proven to be this one — and the orders carrying it
are listed for you to check. Leave `orderTag` unset to get automatic confirmation.
```python
try:
    r = fc.place_order(order, dry_run=False)          # r["orderTag"] = tag actually sent
except FyersOrderUnknown as e:
    print(e)                                           # show the user the full message
    try:
        found = fc.find_orders_by_tag(e.order_tag)     # [] may still mean "in transit"
    except FyersReadError as re:                       # the order book could NOT be read —
        print(re)                                      # this is not "no order"; check again later
    # resubmit only on the user's explicit go-ahead
except FyersNotSent as e:
    print(e)                                           # nothing reached FYERS; safe to retry
```
`find_orders_by_tag()` / `find_order()` raise `FyersReadError` when FYERS answers with
`s != "ok"` (FYERS often reports errors as HTTP 200 + `{"s":"error"}`) — they never return
`[]` / `None` for a failed read. The automatic check reports the same case as
`Checked once: could not check (FyersReadError: …)`, and the outcome stays UNKNOWN.
Audit: `python scripts/trade_logger.py summary` counts `unknown_orders` (may be live — check)
and `unknown_events` (cancel / kill switch).

### Modify — PATCH `/api/v3/orders/sync`
Body: `{"id":"<orderId>", "type":1, "limitPrice":..., "stopPrice":..., "qty":..., "disclosedQty":...}`.

### Cancel — DELETE `/api/v3/orders/sync`
Body: `{"id":"<orderId>"}`. Success code `1103`.

### Multi-order (basket, ≤10) — `/api/v3/multi-order/sync`
POST/PATCH/DELETE with a JSON **array** of order/modify/cancel objects.

### Async variants — `/api/v3/orders/async`, `/api/v3/multi-order/async`
Queued; the immediate response returns `id_fyers` (not final). Confirm via the order
WebSocket or by polling the orderbook. Use sync unless you need high throughput.

## Sync vs async — which to use
Use **sync** for almost everything (you get an immediate `id` and clear errors). Use
**async** only for high-frequency bursts where you'll reconcile via the order socket.

## GTT (Good-Till-Triggered) — `/api/v3/gtt/orders/sync`
```json
{ "side":1, "symbol":"NSE:SBIN-EQ", "productType":"CNC",
  "orderInfo": { "leg1": {"price":805, "triggerPrice":804.9, "qty":1} } }
```
- OCO: add `leg2`. Rule: leg1 trigger **above** LTP, leg2 trigger **below** LTP.
- `productType` ∈ CNC/MARGIN/MTF. Valid up to 1 year.
- Codes: place `1101`, modify `1102`, cancel `1103`. Modify=PATCH, Cancel=DELETE (body `{"id":...}`).
- Order book: GET `/api/v3/gtt/orders` (`gtt_oco_ind` 1=GTT/2=OCO; `ord_status` 1 Cancelled,
  2 Traded, 4 Transit, 5 Rejected, 6 Pending).

## Smart orders — `/api/v3/smart-order/{limit,trail,step,sip}`
Server-side managed orders (≤100/day). `flowtype`: 3 Step, 4 Limit, 5 Peg, 6 Trail, 7 SIP.
Modify/cancel/pause/resume take a `flowId`; most must be paused before modify (except Limit
and SIP). See `references/endpoints.md` for the full path list and field sets; only reach
for these if the user explicitly wants trailing/stepwise/SIP automation.

## Positions — `/api/v3/positions`
- Get: GET. Returns `netPositions[]` (netQty, avgPrice, side, productType, pl, realized/
  unrealized_profit, ltp, …) + `overall`.
- Exit all: DELETE `{"exit_all":1}`.
- Exit specific: DELETE `{"id":["NSE:SBIN-EQ-INTRADAY"]}`.
- Exit by filter: DELETE `{"segment":[10],"side":[1,-1],"productType":["INTRADAY"]}`.
- Convert: POST `{"symbol":"<posId>","overnight":1,"positionSide":1,"convertQty":1,
  "convertFrom":"INTRADAY","convertTo":"CNC"}`. CNC/CO/BO/MTF can't be converted; can't
  convert **to** CO/BO/MTF.

## Margin check before placing
`POST /api/v3/multiorder/margin` with `{"data":[{symbol,qty,side,type,productType,
limitPrice,...}]}` returns `margin_total`, `margin_new_order`, `margin_avail`. Check funds
(`/funds`) and margin before live placement.

## Order rate limit
≤10 order ops/sec (place+modify+cancel combined). HTTP 429 → read `Retry-After` (sec) and
`X-Retry-After-Ms` (ms) headers and back off.

## Kill switch — `/api/v3/killswitch/{status,activate}`
Source: https://fyers.in/api-docs/v3/api/account/kill-switch/
- **What it does:** "pauses trading across all segments on your account" — no new positions on
  any segment. Applies across API, web and app. "Trading resumes automatically on the next
  trading day." **There is no API to turn it off** — treat activation as irreversible for the day.
- **Before activating** FYERS asks that you close all open positions and cancel pending orders
  (pending GTT orders can stay). Show the user the status counts and let *them* decide — never
  exit positions or cancel orders automatically as part of activating.
- **Status** → `{"s":"ok","killswitch":false,"openPositions":2,"pendingOrders":1,"message":"Kill Switch is not activated."}`
- **Activate** → `{"s":"ok","code":200,"message":"Client placed on Break. "}`. Fails with
  "Kill Switch cannot be activated" for blocked / debarred / pending-closure accounts. On 502/504
  (`code -99`) the outcome is unknown — **re-read status, don't resend**.

```python
fc.killswitch_status()                      # read-only; CLI: python scripts/fyers_client.py killswitch
fc.activate_killswitch()                    # dry-run (default): prints, shows status, sends nothing
fc.activate_killswitch(dry_run=False)       # LIVE — only after explicit user confirmation (SKILL.md rule 8)
# SDK (fyers-apiv3 >= 3.3.0): fyers.get_killswitch_status(), fyers.activate_killswitch()
```
`activate_killswitch(dry_run=False)` settles an unclear result (error, lost response, "already
active") by re-reading the status once — never by resending — and logs every attempt to
`~/.fyers/trades.jsonl`, even when the status check itself fails.
