#!/usr/bin/env python3
"""Reusable FYERS v3 REST client (stdlib only).

Loads the cached daily token (from fyers_login.py), adds the
`Authorization: <app_id>:<access_token>` header, handles 429 backoff, and exposes
the common read endpoints plus a SAFE order-placement method that defaults to
dry-run.

This intentionally has no third-party deps so it runs anywhere. For WebSocket
streaming or the official ergonomics, use the `fyers-apiv3` SDK (see references).

Quick start:
    from scripts.fyers_client import FyersClient
    fc = FyersClient()                 # uses ~/.fyers/token.json
    print(fc.profile())
    print(fc.quotes(["NSE:SBIN-EQ"]))
    candles = fc.history("NSE:SBIN-EQ", "5", "2024-01-01", "2024-01-31")

CLI smoke test (read-only):
    python scripts/fyers_client.py profile
    python scripts/fyers_client.py quotes NSE:SBIN-EQ NSE:INFY-EQ
    python scripts/fyers_client.py killswitch      # kill switch status (never activates)
"""
from __future__ import annotations

import http.client
import json
import secrets
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from .fyers_login import API_BASE, USER_AGENT, load_token  # when imported as a package
except ImportError:  # when run as a script
    from fyers_login import API_BASE, USER_AGENT, load_token

DATA_BASE = "https://api-t1.fyers.in/data"


class FyersAuthError(RuntimeError):
    """Raised when the token is missing/expired — caller should re-login."""


ORDER_STATUS = {1: "cancelled", 2: "filled", 4: "in transit", 5: "rejected", 6: "pending",
                7: "expired"}
_KIND_TITLE = {"place": "Order", "cancel": "Cancel", "killswitch": "Kill switch"}


class FyersNotSent(RuntimeError):
    """A write never reached FYERS (DNS failure / connection refused). Safe to retry."""


class FyersReadError(RuntimeError):
    """A read used to check an outcome (order book, kill-switch status) FAILED — FYERS
    answered with s != "ok" or an unexpected body. Never treat it as "nothing found"."""


def _ok(resp, what: str) -> dict:
    """Return `resp` if it is a successful FYERS envelope, else raise FyersReadError.
    FYERS reports many API errors as HTTP 200 + {"s": "error", ...}, which _get returns."""
    if isinstance(resp, dict) and resp.get("s") == "ok":
        return resp
    detail = (f"code {resp.get('code')} {resp.get('message') or ''}".strip()
              if isinstance(resp, dict) else f"unexpected response {str(resp)[:80]}")
    raise FyersReadError(f"could not read the {what}: {detail}")


class _Ambiguous(Exception):
    """Internal: a write may or may not have been executed. _write() turns this into
    a checked result or a FyersOrderUnknown — callers never see it."""
    def __init__(self, http_code: int | None, server_said: str = "", reason: str = ""):
        super().__init__(reason or f"HTTP {http_code}")
        self.http_code, self.server_said = http_code, server_said
        self.cause = f"HTTP {http_code}" if http_code else reason


class FyersOrderUnknown(RuntimeError):
    """A write (place / cancel / kill switch) MAY have been executed; one automatic
    read-only check could not settle it. Never resend blindly."""
    def __init__(self, kind: str, payload: dict | None, http_code: int | None = None,
                 server_said: str = "", check_result: str = "", cause: str = "", *,
                 slices: list[dict] | None = None):
        p = payload or {}
        self.kind, self.payload, self.http_code = kind, payload, http_code
        self.order_tag = p.get("orderTag")
        self.check_result = check_result
        self.slices = slices or []
        cause = cause or (f"HTTP {http_code}" if http_code else "no response")
        if kind == "place":
            side = {1: "BUY", -1: "SELL"}.get(p.get("side"), "order")
            what = f"{side} {p.get('qty')} {p.get('symbol')} may have been placed."
            recheck = (f"fc.find_orders_by_tag('{self.order_tag}')" if self.order_tag
                       else "fc.orderbook()")
        elif kind == "cancel":
            what = f"order {p.get('id')} may already be cancelled."
            recheck = f"fc.find_order('{p.get('id')}')"
        else:
            what = "trading may already be blocked for today."
            recheck = "fc.killswitch_status()"
        lines = [f"{_KIND_TITLE.get(kind, 'Request')} status UNKNOWN ({cause}): {what}"]
        if check_result:
            lines.append(f"Checked once: {check_result}.")
        acknowledged = [str(s["id"]) for s in self.slices if s["outcome"] == "placed"]
        if acknowledged:
            lines.append(f"FYERS acknowledged slice IDs: {', '.join(acknowledged)}.")
        lines.append(f"Do not resend. Re-check: {recheck}")
        if server_said.strip():
            lines.append(f"Server said: {server_said.strip()}")
        super().__init__("\n".join(lines))


def _slices(result) -> list[dict] | None:
    """Per-slice outcomes of an auto-sliced order response, or None if it isn't one.

    FYERS (isSliceOrder): {"code":1101, "message":..., "data":[{"statusCode":200,
    "statusDescription":"OK", "body":{"s":"ok","code":1101,"id":"..."}}, ...]} — no top-level s.
    """
    d = result.get("data") if isinstance(result, dict) else None
    if not (isinstance(d, list) and d and
            all(isinstance(x, dict) and ("body" in x or "statusCode" in x) for x in d)):
        return None
    out = []
    for x in d:
        b = x.get("body") if isinstance(x.get("body"), dict) else {}
        sc = x.get("statusCode")
        if sc == 200 and b.get("s") == "ok" and b.get("id"):
            outcome = "placed"
        elif (sc is None or (isinstance(sc, int) and 400 <= sc < 500)) and b.get("s") == "error":
            outcome = "rejected"  # only a 4xx (or no status) slice error is a definite rejection
        else:
            outcome = "unclear"  # 5xx slice (may have gone through, whatever the body says),
            #                      missing body / id, unexpected status, unknown shape
        out.append({"id": b.get("id"), "outcome": outcome,
                    "message": b.get("message") or x.get("statusDescription")})
    return out


_LIVE = {2, 4, 6}  # filled, in transit, pending — the order (slice) is or was live
_EXECUTED = ("placed", "partially_filled")  # outcomes where some quantity is (or may be) live


def _qty(v) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _book_slice(o: dict) -> dict:
    """An orderbook entry in the same {id, outcome, message} shape as a slice response.
    An order that is cancelled / expired / rejected but has filledQty > 0 was partly
    EXECUTED — outcome "partially_filled", never a plain rejection."""
    st, filled = o.get("status"), _qty(o.get("filledQty"))
    if st in _LIVE:
        outcome = "placed"
    elif filled > 0:
        outcome = "partially_filled"
    else:
        outcome = ORDER_STATUS.get(st, "unclear")
    return {"id": o.get("id"), "outcome": outcome, "message": o.get("message") or "",
            "filledQty": filled, "qty": _qty(o.get("qty"))}


def _describe(o: dict) -> str:
    """'id (status, 50/100 filled)' for messages."""
    s = _book_slice(o)
    label = ORDER_STATUS.get(o.get("status"), o.get("status"))
    return f"{s['id']} ({label}" + (f", {s['filledQty']}/{s['qty']} filled" if s["filledQty"] else "") + ")"


def _slice_contract(slices: list[dict]) -> dict:
    """One result contract for sliced orders, however reached: `ids` = slices with executed
    or live quantity only, `id` = the first of those (never a rejected one), `slices` =
    every slice's outcome, `filledQty` = total filled when the order book reported it."""
    live = [s["id"] for s in slices if s["outcome"] in _EXECUTED]
    out = {"ids": live, "id": live[0] if live else None, "slices": slices}
    if any("filledQty" in s for s in slices):
        out["filledQty"] = sum(s.get("filledQty", 0) for s in slices)
    return out


def _tl():
    """trade_logger, imported lazily (works as package or as script)."""
    try:
        from . import trade_logger
    except ImportError:
        import trade_logger
    return trade_logger


def _b36(n: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    s = ""
    while n:
        n, r = divmod(n, 36)
        s = digits[r] + s
    return s or "0"


def unique_order_tag() -> str:
    """FYERS orderTag (alphanumeric, <=30 chars) unique to one order: "ai" + 16 chars."""
    return f"ai{_b36(int(time.time() * 1000))}{secrets.token_hex(4)}"


class FyersClient:
    def __init__(self, token: dict | None = None, max_retries: int = 3):
        tok = token or load_token()
        if not tok or not tok.get("access_token"):
            raise FyersAuthError(
                "No cached token. Run: python scripts/fyers_login.py"
            )
        self.app_id = tok["app_id"]
        self.access_token = tok["access_token"]
        self.max_retries = max_retries

    # --- core request with auth + 429 backoff ---------------------------------
    # 429 is retried for every method (request was rejected, not processed).
    # 5xx is retried for GET only. For writes (POST/PATCH/DELETE) every failure is
    # classified instead of retried: never reached FYERS -> FyersNotSent; anything
    # that may have been executed (5xx, timeout, dropped connection, garbled body)
    # -> _Ambiguous, which _write() settles with one read-only check.
    def _request(self, method: str, url: str, payload: dict | None = None) -> dict:
        headers = {
            "Authorization": f"{self.app_id}:{self.access_token}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        }
        data = json.dumps(payload).encode() if payload is not None else None
        attempt = 0
        while True:
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return json.loads(resp.read().decode())
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    raise FyersAuthError(
                        "401 Unauthorized — token expired. Re-run fyers_login.py"
                    ) from e
                if e.code == 429 and attempt < self.max_retries:
                    retry_ms = e.headers.get("X-Retry-After-Ms")
                    retry_s = e.headers.get("Retry-After")
                    delay = (
                        float(retry_ms) / 1000.0 if retry_ms
                        else float(retry_s) if retry_s
                        else 2 ** attempt
                    )
                    time.sleep(delay)
                    attempt += 1
                    continue
                is_5xx = 500 <= e.code < 600
                if is_5xx and method == "GET" and attempt < self.max_retries:
                    time.sleep(2 ** attempt)
                    attempt += 1
                    continue
                try:
                    body = e.read().decode(errors="ignore")
                except Exception:  # body lost mid-read; the status code alone decides
                    body = ""
                if is_5xx and method != "GET":
                    raise _Ambiguous(e.code, body) from e
                raise RuntimeError(f"HTTP {e.code} on {method} {url}: {body}") from e
            except (OSError, http.client.HTTPException, ValueError) as e:
                # OSError covers URLError, TimeoutError, socket.timeout, ConnectionReset,
                # RemoteDisconnected; HTTPException covers IncompleteRead; ValueError a bad body.
                if method == "GET":
                    raise
                reason = getattr(e, "reason", e)
                if isinstance(reason, (socket.gaierror, ConnectionRefusedError)):
                    raise FyersNotSent(
                        f"Not sent: could not reach FYERS ({reason}). Nothing was executed; "
                        f"safe to retry.") from e
                raise _Ambiguous(None, reason=f"no response: {type(e).__name__}") from e

    def _get(self, url: str) -> dict:
        return self._request("GET", url)

    # --- account --------------------------------------------------------------
    def profile(self) -> dict:
        return self._get(f"{API_BASE}/profile")

    def funds(self) -> dict:
        return self._get(f"{API_BASE}/funds")

    def holdings(self) -> dict:
        return self._get(f"{API_BASE}/holdings")

    def positions(self) -> dict:
        return self._get(f"{API_BASE}/positions")

    def orderbook(self) -> dict:
        return self._get(f"{API_BASE}/orders")

    def tradebook(self) -> dict:
        return self._get(f"{API_BASE}/tradebook")

    def find_orders_by_tag(self, tag: str) -> list[dict]:
        """Today's orders whose tag is `tag`. FYERS returns tags prefixed (`"1:<tag>"`),
        so the prefix is ignored. Empty does NOT prove the order was never placed (it
        may be in transit) — re-check shortly or ask the user before resubmitting.
        Raises FyersReadError if the order book can't be read (never returns [] for that).
        """
        return [o for o in self._orderbook_rows()
                if str(o.get("orderTag", "")).split(":", 1)[-1] == tag]

    def find_order(self, order_id: str) -> dict | None:
        """Today's order with this id, or None. Raises FyersReadError if the order book
        can't be read (never returns None for that)."""
        return next((o for o in self._orderbook_rows()
                     if str(o.get("id")) == str(order_id)), None)

    def _orderbook_rows(self) -> list[dict]:
        """Order book rows from a read that is known to have SUCCEEDED."""
        rows = _ok(self.orderbook(), "order book").get("orderBook") or []
        if not isinstance(rows, list):
            raise FyersReadError(f"could not read the order book: orderBook is {type(rows).__name__}")
        return rows

    # --- market data ----------------------------------------------------------
    def quotes(self, symbols: list[str]) -> dict:
        if len(symbols) > 50:
            raise ValueError("quotes: max 50 symbols per request")
        q = urllib.parse.urlencode({"symbols": ",".join(symbols)})
        return self._get(f"{DATA_BASE}/quotes?{q}")

    def depth(self, symbol: str, ohlcv: bool = True) -> dict:
        q = urllib.parse.urlencode({"symbol": symbol, "ohlcv_flag": 1 if ohlcv else 0})
        return self._get(f"{DATA_BASE}/depth?{q}")

    def history(self, symbol: str, resolution: str, range_from: str, range_to: str,
                date_format: int = 1, cont_flag: int = 1, oi_flag: int = 0) -> dict:
        q = urllib.parse.urlencode({
            "symbol": symbol, "resolution": resolution, "date_format": date_format,
            "range_from": range_from, "range_to": range_to,
            "cont_flag": cont_flag, "oi_flag": oi_flag,
        })
        return self._get(f"{DATA_BASE}/history?{q}")

    def option_chain(self, symbol: str, strikecount: int = 5, greeks: bool = False) -> dict:
        params = {"symbol": symbol, "strikecount": strikecount}
        if greeks:
            params["greeks"] = 1
        q = urllib.parse.urlencode(params)
        return self._get(f"{DATA_BASE}/options-chain-v3?{q}")

    def market_status(self) -> dict:
        return self._get(f"{DATA_BASE}/marketStatus")

    # --- orders (SAFE: dry-run by default) ------------------------------------
    def place_order(self, order: dict, dry_run: bool = True,
                    validate_symbol: bool = True) -> dict:
        """Place a regular order. dry_run=True (default) only logs the payload.

        Set dry_run=False to actually transmit — do this only with explicit user
        consent. See references/orders.md for required fields and enum codes.

        validate_symbol=True (default) confirms the symbol exists in the daily
        symbol master BEFORE the order is built/sent, catching typos and stale
        expiries that would otherwise fail live with code -300. This runs for
        dry-run too, so a dry-run faithfully proves the symbol is real.

        Works on a copy of `order` (the caller's dict is never changed). A supplied
        `orderTag` is sent unchanged; an untagged order gets a generated unique tag.
        The tag sent is returned as result["orderTag"]. An unclear outcome is settled
        automatically only for a generated tag (unique to this attempt); with your own
        tag it stays UNKNOWN and the matching orders are listed for you to check.
        """
        order = dict(order)
        required = {"symbol", "qty", "type", "side", "productType"}
        missing = required - order.keys()
        if missing:
            raise ValueError(f"order missing required fields: {sorted(missing)}")

        if validate_symbol:
            try:
                from .fyers_symbols import validate_symbol as _vsym
                from .helper import validate_lot_qty, is_expired, expiry_date
            except ImportError:
                from fyers_symbols import validate_symbol as _vsym
                from helper import validate_lot_qty, is_expired, expiry_date
            rec = _vsym(order["symbol"])  # raises ValueError if not a real symbol
            lot = rec.get("minLotSize", 1)
            validate_lot_qty(order["qty"], lot)
            exp = rec.get("expiryDate", "")
            if exp and is_expired(exp):
                raise ValueError(
                    f"{order['symbol']} expired on {expiry_date(exp)} — "
                    f"pick a later expiry"
                )
        order.setdefault("limitPrice", 0)
        order.setdefault("stopPrice", 0)
        order.setdefault("disclosedQty", 0)
        order.setdefault("validity", "DAY")
        order.setdefault("offlineOrder", False)
        # A supplied orderTag is sent exactly as given. Only an untagged order gets a
        # generated unique tag (FYERS: tags not allowed on BO/CO).
        tag_is_ours = not order.get("orderTag") and order["productType"] not in ("BO", "CO")
        if tag_is_ours:
            order["orderTag"] = unique_order_tag()
        tag = order.get("orderTag")

        if dry_run:
            print("[DRY-RUN] would POST /orders/sync with:")
            print(json.dumps(order, indent=2))
            result = {"s": "dry_run", "code": 0, "message": "dry-run; nothing sent",
                      "order": order, "orderTag": tag}
            _tl().log_order(order, result, dry_run=True, outcome="dry_run")
            return result

        result = self._write(
            "place", "POST", f"{API_BASE}/orders/sync", order,
            verify=lambda amb: self._verify_place(
                tag, tag_is_ours, is_slice=bool(order.get("isSliceOrder")),
                expected=len(getattr(amb, "slices", ())) or None),
            log=lambda outcome, res: _tl().log_order(order, res, dry_run=False, outcome=outcome))
        if isinstance(result, dict) and tag:
            result.setdefault("orderTag", tag)
        return result

    def cancel_order(self, order_id: str, dry_run: bool = True) -> dict:
        if dry_run:
            print(f"[DRY-RUN] would DELETE /orders/sync id={order_id}")
            return {"s": "dry_run", "code": 0, "message": "dry-run; nothing sent"}
        payload = {"id": order_id}
        return self._write("cancel", "DELETE", f"{API_BASE}/orders/sync", payload,
                           verify=lambda amb: self._verify_cancel(order_id),
                           log=self._event_log("cancel", payload))

    # --- the ONE write path: classify, check once, log, tell the user ---------
    def _write(self, kind: str, method: str, url: str, payload: dict, verify, log,
               verify_on_reject: bool = False) -> dict:
        """Send a write once and settle its outcome. Never resends.

        - Not sent (DNS / refused)       -> log "not_sent", raise FyersNotSent (safe to retry).
        - Accepted (s == "ok")           -> log "submitted", return.
        - Rejected (4xx / s == "error")  -> log "rejected"/"error", return / raise as is.
        - Sliced order (data = [{statusCode, body}], no top-level s): judged per slice —
              all placed -> "submitted" (s ok, ids); some rejected -> "partial" (NOTE);
              all rejected -> "rejected"; any slice unclear -> the check below.
        - UNCLEAR (5xx, timeout, dropped connection, garbled body, code 201, unclear slice)
                                         -> ONE read-only check via verify(amb):
              settled  -> print a NOTE, log "<verdict>_after_check", return
              unsettled-> log "unknown", raise FyersOrderUnknown (message has the check result).
        verify(amb) returns (verdict, data, text): verdict "confirmed" | "rejected" |
        "partial" | None.
        """
        rejection = None  # set when verify_on_reject: a rejection that may mean "already done"
        try:
            result = self._request(method, url, payload)
        except FyersNotSent as e:
            log("not_sent", e)
            raise
        except _Ambiguous as e:
            amb = e
        except FyersAuthError as e:
            log("error", e)
            raise
        except Exception as e:  # 4xx etc.: a definite rejection
            if not verify_on_reject:
                log("error", e)
                raise
            amb, rejection = _Ambiguous(None, reason=f"rejected: {e}"), e
        else:
            slices = _slices(result)
            if slices is not None:  # auto-sliced order: one outcome per slice
                done = self._settle_slices(result, slices, log)
                if done is not None:
                    return done
                unclear = sum(s["outcome"] == "unclear" for s in slices)
                amb = _Ambiguous(None, reason=f"{unclear} of {len(slices)} slices unclear")
                amb.slices = slices
            elif not isinstance(result, dict) or result.get("s") not in ("ok", "error"):
                # null / [] / unknown shape: the write may have gone through — never assume
                amb = _Ambiguous(None, reason=f"unexpected response: {str(result)[:80]}")
            elif result.get("code") == 201:  # request made, no acknowledgement
                amb = _Ambiguous(None, reason="no acknowledgement (code 201)")
            elif result.get("s") == "ok":
                log("submitted", result)
                return result
            elif not verify_on_reject:
                log("rejected", result)
                return result
            else:
                amb, rejection = _Ambiguous(None, reason=f"rejected: {result.get('message')}"), result

        try:
            verdict, data, text = verify(amb)
        except Exception as e:  # a failing check must never hide the original problem
            verdict, data, text = None, None, f"could not check ({type(e).__name__}: {e})"

        if verdict in ("confirmed", "rejected", "partial"):
            out = {"s": {"confirmed": "ok", "rejected": "error"}.get(verdict, "partial"),
                   "code": -99 if verdict == "rejected" else 200,
                   "message": f"{_KIND_TITLE[kind]} {verdict.upper()} after an unclear "
                              f"response ({amb.cause}): {text}",
                   "verified": True, "data": data}
            if isinstance(data, dict) and data.get("id") is not None:
                out["id"] = data["id"]  # same shape as a normal success
                if "filledQty" in data:
                    out["filledQty"] = _qty(data["filledQty"])
            elif isinstance(data, list):  # several orders (slices): same contract as a direct reply
                out.update(_slice_contract([_book_slice(o) for o in data]))
            print(f"NOTE: {out['message']}", file=sys.stderr)
            log(f"{verdict}_after_check", out)
            return out
        if rejection is not None:  # verify_on_reject, and the check shows it wasn't done
            if isinstance(rejection, dict):
                log("rejected", rejection)
                return rejection
            log("error", rejection)
            raise rejection
        exc = FyersOrderUnknown(kind, payload, amb.http_code, amb.server_said, text, amb.cause,
                                slices=getattr(amb, "slices", None))
        if exc.slices:
            log("unknown", {"s": "unknown", "message": str(exc), **_slice_contract(exc.slices)})
        else:
            log("unknown", exc)
        raise exc from amb

    @staticmethod
    def _settle_slices(result: dict, slices: list[dict], log) -> dict | None:
        """Definite slice outcomes -> normalized result (logged). Any unclear slice -> None."""
        if any(s["outcome"] == "unclear" for s in slices):
            return None
        placed = [s for s in slices if s["outcome"] == "placed"]
        out = {**result, **_slice_contract(slices)}
        if len(placed) == len(slices):
            out["s"] = "ok"
            log("submitted", out)
        elif placed:
            out["s"] = "partial"
            print(f"NOTE: Sliced order PARTIAL: {len(placed)} of {len(slices)} slices placed "
                  f"({', '.join(map(str, out['ids']))}); the rest were rejected — part of the "
                  f"quantity is live.", file=sys.stderr)
            log("partial", out)
        else:
            out["s"] = "error"
            log("rejected", out)
        return out

    def _event_log(self, event: str, payload: dict):
        return lambda outcome, res: _tl().log_event(
            event, {"payload": payload, "outcome": outcome, "result": res})

    def _verify_place(self, tag: str | None, tag_is_ours: bool, is_slice: bool = False,
                      expected: int | None = None):
        """Settle only when the match provably belongs to THIS attempt AND is complete.

        - A tag this call generated is unique to it; a caller's own tag may be shared with
          earlier orders, so it is listed, never settled.
        - A sliced order shows up as several orders with the same tag. It settles only when
          the slice count is known (`expected`, from the slice response) and every slice is
          in the order book — otherwise a slice still in transit could be missed and a
          resubmission would duplicate it. Unknown count (e.g. after a 502) -> never settled.
        - A non-sliced order is exactly one order."""
        if not tag:
            return None, None, "this order type has no tag, so it can't be matched — check fc.orderbook()"
        found = self.find_orders_by_tag(tag)
        listed = ", ".join(_describe(o) for o in found) or "none yet"
        if not tag_is_ours:
            return None, found or None, (f"tag {tag} is your own and may be reused, so this attempt "
                                         f"can't be proven — orders with it today: {listed}")
        if not found:
            return None, None, f"no order with tag {tag} in the order book yet (it may still be in transit)"
        need = expected or (None if is_slice else 1)
        if need is None:
            return None, found, (f"sliced order and the number of slices is unknown, so the "
                                 f"{len(found)} order(s) found with tag {tag} can't be proven to be "
                                 f"all of them: {listed} (others may still be in transit)")
        if len(found) != need:
            return None, found, (f"{len(found)} of {need} expected orders with tag {tag} in the "
                                 f"order book so far: {listed}"
                                 + (" (the rest may still be in transit)" if len(found) < need else ""))
        outcomes = [_book_slice(o)["outcome"] for o in found]
        if "unclear" in outcomes:
            return None, found, f"order status not recognised: {listed}"
        # A sliced order always gets the list (ids/slices) shape, even with one slice.
        data = found if (is_slice or expected) else found[0]
        executed = sum(x in _EXECUTED for x in outcomes)
        if executed == 0:
            reasons = "; ".join(f"order {o.get('id')} was {_book_slice(o)['outcome']}: "
                                f"{o.get('message') or 'no reason given'}" for o in found)
            return "rejected", data, reasons
        if executed < len(found) or "partially_filled" in outcomes:
            filled = sum(_book_slice(o)["filledQty"] for o in found)
            return "partial", data, (f"partly executed — {listed}; filled quantity so far: {filled}. "
                                     f"Do not resend the full quantity")
        return "confirmed", data, f"in the order book: {listed}"

    def _verify_cancel(self, order_id: str):
        o = self.find_order(order_id)
        if o is None:
            return None, None, f"order {order_id} is not in today's order book"
        st, filled = o.get("status"), _qty(o.get("filledQty"))
        if st == 1:
            return "confirmed", o, (f"order {order_id} is cancelled" +
                                    (f" — but {filled} of {_qty(o.get('qty'))} were filled before "
                                     f"the cancel (that quantity is executed)" if filled else ""))
        if st in (2, 5, 7):
            return "rejected", o, (f"order {order_id} is {ORDER_STATUS[st].upper()} — "
                                   f"there was nothing left to cancel")
        return None, o, f"order {order_id} is still OPEN ({ORDER_STATUS.get(st, st)})"

    def _verify_killswitch(self):
        s = _ok(self.killswitch_status(), "kill-switch status")
        if s.get("killswitch") is True:
            return "confirmed", s, "the kill switch is active"
        return None, s, "the kill switch is NOT active"

    # --- kill switch (SAFE: dry-run by default) -------------------------------
    def killswitch_status(self) -> dict:
        """{killswitch: bool, openPositions: int, pendingOrders: int, ...}."""
        return self._get(f"{API_BASE}/killswitch/status")

    def activate_killswitch(self, dry_run: bool = True) -> dict:
        """Pause trading on ALL segments until the next trading day. No API undoes it.

        Only with the user's explicit confirmation (SKILL.md rule 8). FYERS asks that
        open positions be closed and pending orders cancelled first — the user decides.
        An unclear outcome (error, lost response, "already active") is settled by
        re-reading killswitch_status(), never by sending the POST again.
        """
        if dry_run:
            print("[DRY-RUN] would POST /killswitch/activate (blocks trading until next trading day)")
            return {"s": "dry_run", "code": 0, "message": "dry-run; nothing sent",
                    "status": self.killswitch_status()}
        return self._write("killswitch", "POST", f"{API_BASE}/killswitch/activate", {},
                           verify=lambda amb: self._verify_killswitch(),
                           log=self._event_log("killswitch_activate", {}),
                           verify_on_reject=True)  # "already active" (e.g. 1500) = done


def _cli() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 0
    fc = FyersClient()
    cmd = sys.argv[1]
    if cmd == "profile":
        print(json.dumps(fc.profile(), indent=2))
    elif cmd == "funds":
        print(json.dumps(fc.funds(), indent=2))
    elif cmd == "positions":
        print(json.dumps(fc.positions(), indent=2))
    elif cmd == "quotes":
        print(json.dumps(fc.quotes(sys.argv[2:] or ["NSE:SBIN-EQ"]), indent=2))
    elif cmd == "status":
        print(json.dumps(fc.market_status(), indent=2))
    elif cmd == "killswitch":  # status only — activation is deliberately not on the CLI
        print(json.dumps(fc.killswitch_status(), indent=2))
    else:
        print(f"unknown command: {cmd}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
