#!/usr/bin/env python3
"""Mock-only regression tests for fyers_client's write path (orders, cancels, kill switch).

Guards the duplicate-order fix: an unclear write is sent ONCE, settled by one read-only
check only when the match provably belongs to this attempt, always logged, and reported
to the user. No network, no credentials, never a live order.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""
import contextlib
import http.client
import io
import json
import socket
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "fyers-trading" / "scripts"))
import fyers_client  # noqa: E402
import trade_logger  # noqa: E402

ORDER = {"symbol": "NSE:SBIN-EQ", "qty": 1, "type": 2, "side": 1, "productType": "INTRADAY"}
OK = {"s": "ok", "code": 1101, "id": "26113000001"}
KS_OFF = {"s": "ok", "code": 200, "killswitch": False, "openPositions": 2, "pendingOrders": 1,
          "message": "Kill Switch is not activated."}
KS_ON = {**KS_OFF, "killswitch": True, "message": "Kill Switch is activated."}


# --- helpers ---------------------------------------------------------------
def _ok(body):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    r = io.BytesIO(raw)
    r.__enter__ = lambda *a: r
    r.__exit__ = lambda *a: None
    return r


def _http(code, headers=None, body=b"err"):
    return urllib.error.HTTPError("u", code, "x", headers or {}, io.BytesIO(body))


class _UnreadableHTTPError(urllib.error.HTTPError):
    """An HTTP error whose body read fails mid-way (connection dropped)."""
    def __init__(self, code, read_exc):
        super().__init__("u", code, "x", {}, io.BytesIO(b""))
        self._read_exc = read_exc

    def read(self, *a):
        raise self._read_exc


def book(*orders):
    return {"s": "ok", "code": 200, "orderBook": list(orders)}


def entry(tag, **kw):
    """Orderbook row as FYERS returns it: tag prefixed with '1:'."""
    return {"symbol": ORDER["symbol"], "side": ORDER["side"], "qty": ORDER["qty"],
            "orderTag": "1:" + tag, **kw}


class Fake:
    """urlopen stand-in: writes (POST/PATCH/DELETE) play `write`, GETs play `get`.
    A callable step gets the request (to read the generated tag). Records calls."""
    def __init__(self, write=(), get=()):
        self.write, self.get, self.calls = list(write), list(get), []

    def __call__(self, req, timeout=None):
        self.calls.append(req)
        step = (self.get if req.get_method() == "GET" else self.write).pop(0)
        if callable(step) and not isinstance(step, BaseException):
            step = step(req)
        if isinstance(step, BaseException):
            raise step
        return _ok(step)

    def n(self, method):
        return sum(1 for r in self.calls if r.get_method() == method)

    def sent(self):
        return json.loads(next(r for r in self.calls if r.get_method() != "GET").data)


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = Path(self.tmp.name) / "trades.jsonl"
        for p in (mock.patch.object(fyers_client.time, "sleep", lambda s: None),
                  mock.patch.object(trade_logger, "LOG_PATH", self.log)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.fc = fyers_client.FyersClient(token={"app_id": "T-100", "access_token": "x"})
        self.err = io.StringIO()

    def call(self, fake, fn):
        with mock.patch.object(fyers_client.urllib.request, "urlopen", fake), \
                contextlib.redirect_stderr(self.err), contextlib.redirect_stdout(io.StringIO()):
            return fn()

    def place(self, fake, order=None):
        return self.call(fake, lambda: self.fc.place_order(
            dict(order or ORDER), dry_run=False, validate_symbol=False))

    def last_log(self):
        return json.loads(self.log.read_text().splitlines()[-1])

    def remember_tag_then(self, step):
        """Write step that records the generated orderTag, then plays `step`."""
        def f(req):
            self.tag = json.loads(req.data)["orderTag"]
            return step
        return f


# --- placing orders --------------------------------------------------------
class PlaceOrderTests(_Base):
    def test_ambiguous_failures_never_resend(self):
        cases = {
            "502": _http(502),
            "timeout": urllib.error.URLError(TimeoutError("timed out")),
            "reset": ConnectionResetError("reset by peer"),
            "remote_disconnected": http.client.RemoteDisconnected("closed"),
            "incomplete_read": http.client.IncompleteRead(b"par"),
            "garbled_body": b"<html>gateway</html>",
            "5xx_body_unreadable_incomplete": _UnreadableHTTPError(502, http.client.IncompleteRead(b"")),
            "5xx_body_unreadable_reset": _UnreadableHTTPError(504, ConnectionResetError("reset")),
        }
        for name, step in cases.items():
            with self.subTest(name):
                fake = Fake(write=[step, OK], get=[book()])
                with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
                    self.place(fake)
                self.assertEqual((fake.n("POST"), fake.n("GET")), (1, 1))
                msg = str(cm.exception)
                self.assertIn("Order status UNKNOWN", msg)
                self.assertIn("Checked once: no order with tag", msg)
                self.assertIn("Do not resend", msg)
                self.assertEqual(self.last_log()["outcome"], "unknown")

    def test_unexpected_json_is_ambiguous(self):
        for body in (b"null", b"[]", {"weird": 1}, {"s": "maybe"}):
            with self.subTest(body=body):
                fake = Fake(write=[body], get=[book()])
                with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
                    self.place(fake)
                self.assertIn("unexpected response", str(cm.exception))
                self.assertEqual((fake.n("POST"), fake.n("GET")), (1, 1))
                self.assertEqual(self.last_log()["outcome"], "unknown")

    def test_201_is_checked_not_success(self):
        fake = Fake(write=[{"s": "ok", "code": 201}], get=[book()])
        with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
            self.place(fake)
        self.assertIn("no acknowledgement (code 201)", str(cm.exception))
        self.assertEqual(fake.n("GET"), 1)

    def test_unknown_message_text(self):
        fake = Fake(write=[_http(502, body=b'{"s":"error"}')], get=[book()])
        with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
            self.place(fake)
        e = cm.exception
        self.assertEqual((e.kind, e.http_code), ("place", 502))
        self.assertIn("(HTTP 502): BUY 1 NSE:SBIN-EQ may have been placed.", str(e))
        self.assertIn(f"Re-check: fc.find_orders_by_tag('{e.order_tag}')", str(e))
        self.assertIn('Server said: {"s":"error"}', str(e))

    def test_generated_tag_found_pending_is_confirmed_with_top_level_id(self):
        fake = Fake(write=[self.remember_tag_then(_http(504))],
                    get=[lambda req: book(entry(self.tag, id="9", status=6))])
        r = self.place(fake)
        self.assertEqual((r["s"], r["verified"], r["id"], r["data"]["id"]), ("ok", True, "9", "9"))
        self.assertEqual(r["orderTag"], self.tag)
        self.assertIn("NOTE: Order CONFIRMED", self.err.getvalue())
        self.assertEqual(self.last_log()["outcome"], "confirmed_after_check")
        self.assertEqual(fake.n("POST"), 1)

    def test_generated_tag_found_rejected_has_top_level_id(self):
        fake = Fake(write=[self.remember_tag_then(_http(502))],
                    get=[lambda req: book(entry(self.tag, id="9", status=5, message="RMS: margin"))])
        r = self.place(fake)
        self.assertEqual((r["s"], r["id"]), ("error", "9"))
        self.assertIn("order 9 was rejected: RMS: margin", r["message"])
        self.assertEqual(self.last_log()["outcome"], "rejected_after_check")

    def test_partial_fill_then_cancelled_is_partial_not_rejected(self):
        # Finding: an order partly filled before cancellation must never read as a rejection.
        for status in (1, 7, 5):  # cancelled / expired / rejected, each with a partial fill
            with self.subTest(status=status):
                fake = Fake(write=[self.remember_tag_then(_http(504))],
                            get=[lambda req, st=status: book(entry(
                                self.tag, id="9", status=st, qty=100, filledQty=50))])
                r = self.place(fake, dict(ORDER, qty=100))
                self.assertEqual((r["s"], r["id"], r["filledQty"]), ("partial", "9", 50))
                self.assertIn("50/100 filled", r["message"])
                self.assertIn("Do not resend the full quantity", r["message"])
                self.assertIn("NOTE: Order PARTIAL", self.err.getvalue())
                self.assertEqual(self.last_log()["outcome"], "partial_after_check")

    def test_unfilled_rejection_is_still_rejected(self):
        fake = Fake(write=[self.remember_tag_then(_http(504))],
                    get=[lambda req: book(entry(self.tag, id="9", status=5, filledQty=0))])
        r = self.place(fake)
        self.assertEqual((r["s"], r["filledQty"]), ("error", 0))
        self.assertEqual(self.last_log()["outcome"], "rejected_after_check")

    def test_supplied_tag_earlier_rejection_stays_unknown(self):
        # Earlier attempt with the same tag was rejected; THIS attempt is still in transit.
        # Must NOT report "rejected" (that would invite a duplicate resubmission).
        old = entry("mybot", id="1", status=5, message="RMS: margin")
        fake = Fake(write=[_http(502)], get=[book(old)])
        with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
            self.place(fake, dict(ORDER, orderTag="mybot"))
        msg = str(cm.exception)
        self.assertIn("tag mybot is your own and may be reused", msg)
        self.assertIn("1 (rejected)", msg)
        self.assertNotIn("Order REJECTED", self.err.getvalue())
        self.assertEqual(self.last_log()["outcome"], "unknown")

    def test_supplied_tag_single_match_still_unknown(self):
        fake = Fake(write=[_http(502)], get=[book(entry("mybot", id="5", status=6))])
        with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
            self.place(fake, dict(ORDER, orderTag="mybot"))
        self.assertIn("orders with it today: 5 (pending)", str(cm.exception))

    def test_supplied_tag_none_found(self):
        fake = Fake(write=[_http(502)], get=[book()])
        with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
            self.place(fake, dict(ORDER, orderTag="mybot"))
        self.assertIn("orders with it today: none yet", str(cm.exception))

    def test_check_itself_fails(self):
        fake = Fake(write=[_http(502)], get=[urllib.error.URLError("down")] * 4)
        with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
            self.place(fake)
        self.assertIn("could not check", str(cm.exception))
        self.assertEqual(self.last_log()["outcome"], "unknown")

    def test_not_sent(self):
        for reason in (socket.gaierror("dns"), ConnectionRefusedError("refused")):
            with self.subTest(type(reason).__name__):
                fake = Fake(write=[urllib.error.URLError(reason)])
                with self.assertRaises(fyers_client.FyersNotSent) as cm:
                    self.place(fake)
                self.assertIn("safe to retry", str(cm.exception))
                self.assertEqual(fake.n("GET"), 0)
                self.assertEqual(self.last_log()["outcome"], "not_sent")

    def test_success_and_rejection_unchanged(self):
        r = self.place(Fake(write=[OK]))
        self.assertEqual(r["id"], OK["id"])
        self.assertEqual(self.last_log()["outcome"], "submitted")
        r = self.place(Fake(write=[{"s": "error", "code": -50, "message": "bad"}]))
        self.assertEqual(r["code"], -50)
        self.assertEqual(self.last_log()["outcome"], "rejected")
        with self.assertRaises(RuntimeError):
            self.place(Fake(write=[_http(400)]))
        self.assertEqual(self.last_log()["outcome"], "error")

    def test_4xx_with_unreadable_body_is_plain_error(self):
        fake = Fake(write=[_UnreadableHTTPError(400, ConnectionResetError("reset"))])
        with self.assertRaises(RuntimeError) as cm:
            self.place(fake)
        self.assertNotIsInstance(cm.exception, fyers_client.FyersOrderUnknown)
        self.assertEqual(fake.n("GET"), 0)
        self.assertEqual(self.last_log()["outcome"], "error")

    def test_429_still_retried_and_get_5xx_still_retried(self):
        fake = Fake(write=[_http(429, {"Retry-After": "0"}), OK])
        self.assertEqual(self.place(fake)["id"], OK["id"])
        self.assertEqual(fake.n("POST"), 2)
        fake = Fake(get=[_http(502), _http(503), {"s": "ok", "data": 1}])
        self.assertEqual(self.call(fake, self.fc.profile)["data"], 1)
        self.assertEqual(fake.n("GET"), 3)

    def test_supplied_tag_sent_unchanged(self):
        tpl = dict(ORDER, orderTag="mybot")
        a = Fake(write=[OK])
        r = self.place(a, tpl)
        self.assertEqual((a.sent()["orderTag"], r["orderTag"]), ("mybot", "mybot"))
        self.assertEqual(tpl, dict(ORDER, orderTag="mybot"))  # caller's dict untouched

    def test_generated_tag_when_none(self):
        a, b = Fake(write=[OK]), Fake(write=[OK])
        self.place(a)
        self.place(b)
        ta, tb = a.sent()["orderTag"], b.sent()["orderTag"]
        self.assertNotEqual(ta, tb)
        for t in (ta, tb):
            self.assertTrue(t.startswith("ai") and t.isalnum() and len(t) <= 30)
        d = Fake(write=[OK])
        self.place(d, dict(ORDER, productType="BO"))
        self.assertNotIn("orderTag", d.sent())

    def test_find_orders_by_tag_plain_and_prefixed(self):
        b = book({"id": "1", "orderTag": "1:abc"}, {"id": "2", "orderTag": "abc"},
                 {"id": "3", "orderTag": "1:abcd"})
        r = self.call(Fake(get=[b]), lambda: self.fc.find_orders_by_tag("abc"))
        self.assertEqual([o["id"] for o in r], ["1", "2"])


# --- auto-sliced orders (isSliceOrder) -------------------------------------
def slice_ok(oid):
    return {"statusCode": 200, "statusDescription": "OK",
            "body": {"s": "ok", "code": 1101, "message": "Successfully placed order", "id": oid}}


def slice_rej(msg="RMS: margin"):
    return {"statusCode": 400, "statusDescription": "Bad Request",
            "body": {"s": "error", "code": -99, "message": msg}}


def sliced(*entries):
    """FYERS slice response: top-level code/message + data list, NO top-level s."""
    return {"code": 1101, "message": "Order Slice placed successfully", "data": list(entries)}


class SlicedOrderTests(_Base):
    SLICE_ORDER = dict(ORDER, qty=3150, isSliceOrder=True)

    def place_sliced(self, fake, **kw):
        return self.place(fake, dict(self.SLICE_ORDER, **kw))

    def test_all_slices_placed_is_submitted_with_every_id(self):
        fake = Fake(write=[sliced(slice_ok("372"), slice_ok("373"), slice_ok("374"))])
        r = self.place_sliced(fake)
        self.assertEqual((r["s"], r["id"], r["ids"]), ("ok", "372", ["372", "373", "374"]))
        self.assertEqual([s["outcome"] for s in r["slices"]], ["placed"] * 3)
        self.assertEqual((fake.n("POST"), fake.n("GET")), (1, 0))  # definite: no check
        self.assertEqual(self.last_log()["outcome"], "submitted")

    def test_all_placed_with_own_tag_is_not_unknown(self):
        # the reported bug: a supplied tag + slice response raised FyersOrderUnknown
        r = self.place_sliced(Fake(write=[sliced(slice_ok("1"), slice_ok("2"))]), orderTag="mybot")
        self.assertEqual((r["s"], r["ids"]), ("ok", ["1", "2"]))

    def test_some_slices_rejected_is_partial(self):
        r = self.place_sliced(Fake(write=[sliced(slice_ok("1"), slice_rej(), slice_ok("3"))]))
        self.assertEqual((r["s"], r["ids"]), ("partial", ["1", "3"]))
        self.assertEqual([s["outcome"] for s in r["slices"]], ["placed", "rejected", "placed"])
        self.assertIn("NOTE: Sliced order PARTIAL: 2 of 3 slices placed", self.err.getvalue())
        self.assertEqual(self.last_log()["outcome"], "partial")

    def test_all_slices_rejected(self):
        r = self.place_sliced(Fake(write=[sliced(slice_rej(), slice_rej())]))
        self.assertEqual((r["s"], r["ids"], r["id"]), ("error", [], None))
        self.assertEqual(self.last_log()["outcome"], "rejected")

    def test_unclear_slice_checked_and_all_found_is_confirmed(self):
        def found(req):
            return book(entry(self.tag, id="1", status=6), entry(self.tag, id="2", status=2))
        fake = Fake(write=[self.remember_tag_then(sliced(slice_ok("1"), {"statusCode": 504}))],
                    get=[found])
        r = self.place_sliced(fake)
        self.assertEqual((r["s"], r["verified"], r["ids"], r["id"]), ("ok", True, ["1", "2"], "1"))
        self.assertEqual(fake.n("POST"), 1)
        self.assertEqual(self.last_log()["outcome"], "confirmed_after_check")

    def test_unclear_slice_fewer_found_stays_unknown(self):
        def found(req):
            return book(entry(self.tag, id="1", status=6))
        fake = Fake(write=[self.remember_tag_then(sliced(slice_ok("1"), {"statusCode": 504}))],
                    get=[found])
        with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
            self.place_sliced(fake)
        msg = str(cm.exception)
        self.assertIn("1 of 2 slices unclear", msg)
        self.assertIn("1 of 2 expected orders with tag", msg)
        self.assertEqual(self.last_log()["outcome"], "unknown")

    def test_unknown_sliced_order_preserves_acknowledged_slice(self):
        fake = Fake(write=[sliced(slice_ok("ack-123"), {"statusCode": 504})], get=[book()])
        with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
            self.place_sliced(fake, orderTag="shared")

        self.assertIn("ack-123", str(cm.exception))
        self.assertIn("Do not resend", str(cm.exception))
        self.assertEqual([(s["id"], s["outcome"]) for s in cm.exception.slices],
                         [("ack-123", "placed"), (None, "unclear")])
        record = self.last_log()
        self.assertEqual(record["outcome"], "unknown")
        self.assertEqual(record["result"]["ids"], ["ack-123"])
        self.assertEqual(record["result"]["slices"], cm.exception.slices)
        self.assertEqual((fake.n("POST"), fake.n("GET")), (1, 1))

    def test_502_on_sliced_order_never_settles(self):
        # Finding: after a 502 the slice count is unknown. Neither a visible rejection nor
        # visible live slices prove the whole submission — others may still be in transit.
        for visible in ([("1", 5)], [("1", 6), ("2", 2)], [("1", 6), ("2", 5)]):
            with self.subTest(visible=visible):
                def found(req, visible=visible):
                    return book(*(entry(self.tag, id=i, status=s) for i, s in visible))
                fake = Fake(write=[self.remember_tag_then(_http(502))], get=[found])
                with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
                    self.place_sliced(fake)
                self.assertIn("number of slices is unknown", str(cm.exception))
                self.assertNotIn("REJECTED", self.err.getvalue())
                self.assertEqual(self.last_log()["outcome"], "unknown")

    def test_502_on_non_sliced_order_still_settles(self):
        fake = Fake(write=[self.remember_tag_then(_http(502))],
                    get=[lambda req: book(entry(self.tag, id="8", status=6))])
        r = self.place(fake)
        self.assertEqual((r["s"], r["id"]), ("ok", "8"))

    def test_slice_level_5xx_with_error_body_is_unclear(self):
        # Finding: a slice with statusCode 504 may have gone through even if body says error.
        bad = {"statusCode": 504, "statusDescription": "Gateway Timeout",
               "body": {"s": "error", "code": -99, "message": "timeout"}}
        fake = Fake(write=[sliced(slice_ok("1"), bad)], get=[book()])
        with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
            self.place_sliced(fake)
        self.assertIn("1 of 2 slices unclear", str(cm.exception))
        self.assertEqual(fake.n("GET"), 1)  # reconciled, not taken as a rejection

    def test_reconciled_partial_id_is_live_slice_even_if_rejected_listed_first(self):
        # Finding: both paths share one contract — ids = live slices only, id = first live.
        bad = {"statusCode": 504, "body": {"s": "error"}}
        def found(req):
            return book(entry(self.tag, id="1", status=5, message="RMS"), entry(self.tag, id="2", status=6))
        fake = Fake(write=[self.remember_tag_then(sliced(bad, slice_ok("2")))], get=[found])
        r = self.place_sliced(fake)
        self.assertEqual((r["s"], r["id"], r["ids"]), ("partial", "2", ["2"]))
        self.assertEqual([(s["id"], s["outcome"]) for s in r["slices"]], [("1", "rejected"), ("2", "placed")])
        self.assertEqual(self.last_log()["outcome"], "partial_after_check")

    def test_reconciled_one_slice_order_keeps_ids_and_slices(self):
        # Finding: a one-slice order settled by the check must still return ids/slices.
        fake = Fake(write=[self.remember_tag_then(sliced({"statusCode": 504}))],
                    get=[lambda req: book(entry(self.tag, id="1", status=6))])
        r = self.place_sliced(fake)
        self.assertEqual((r["s"], r["id"], r["ids"]), ("ok", "1", ["1"]))
        self.assertEqual([s["outcome"] for s in r["slices"]], ["placed"])

    def test_sliced_partial_fill_counts_as_executed(self):
        def found(req):
            return book(entry(self.tag, id="1", status=5, filledQty=0),
                        entry(self.tag, id="2", status=1, qty=1800, filledQty=900))
        fake = Fake(write=[self.remember_tag_then(sliced({"statusCode": 504}, {"statusCode": 504}))],
                    get=[found])
        r = self.place_sliced(fake)
        self.assertEqual((r["s"], r["id"], r["ids"], r["filledQty"]), ("partial", "2", ["2"], 900))
        self.assertEqual([s["outcome"] for s in r["slices"]], ["rejected", "partially_filled"])

    def test_direct_and_reconciled_results_share_the_contract(self):
        direct = self.place_sliced(Fake(write=[sliced(slice_rej(), slice_ok("2"))]))
        bad = {"statusCode": 504}
        def found(req):
            return book(entry(self.tag, id="1", status=5), entry(self.tag, id="2", status=6))
        rec = self.place_sliced(Fake(write=[self.remember_tag_then(sliced(bad, slice_ok("2")))], get=[found]))
        for key in ("id", "ids"):
            self.assertEqual(direct[key], rec[key], key)
        self.assertEqual([s["outcome"] for s in direct["slices"]], [s["outcome"] for s in rec["slices"]])

    def test_summary_counts_partial(self):
        self.place_sliced(Fake(write=[sliced(slice_ok("1"), slice_rej())]))
        self.assertEqual(trade_logger.summary()["partial_orders"], 1)


# --- cancelling ------------------------------------------------------------
class CancelTests(_Base):
    def cancel(self, fake):
        return self.call(fake, lambda: self.fc.cancel_order("7", dry_run=False))

    def test_500_then_cancelled_is_confirmed_with_top_level_id(self):
        r = self.cancel(Fake(write=[_http(500)], get=[book({"id": "7", "status": 1})]))
        self.assertEqual((r["s"], r["verified"], r["id"]), ("ok", True, "7"))
        self.assertEqual(self.last_log()["data"]["outcome"], "confirmed_after_check")

    def test_500_then_still_open_is_unknown(self):
        fake = Fake(write=[_http(500), {"s": "ok"}], get=[book({"id": "7", "status": 6})])
        with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
            self.cancel(fake)
        msg = str(cm.exception)
        self.assertIn("Cancel status UNKNOWN (HTTP 500): order 7 may already be cancelled.", msg)
        self.assertIn("still OPEN (pending)", msg)
        self.assertEqual(fake.n("DELETE"), 1)
        self.assertEqual(self.last_log()["data"]["outcome"], "unknown")

    def test_cancelled_after_partial_fill_reports_filled_qty(self):
        r = self.cancel(Fake(write=[_http(500)],
                             get=[book({"id": "7", "status": 1, "qty": 100, "filledQty": 40})]))
        self.assertEqual((r["s"], r["filledQty"]), ("ok", 40))
        self.assertIn("40 of 100 were filled before the cancel", r["message"])

    def test_success_logged(self):
        self.cancel(Fake(write=[{"s": "ok", "code": 1103, "id": "7"}]))
        self.assertEqual(self.last_log()["data"]["outcome"], "submitted")


# --- kill switch -----------------------------------------------------------
class KillSwitchTests(_Base):
    def activate(self, fake):
        return self.call(fake, lambda: self.fc.activate_killswitch(dry_run=False))

    def test_status(self):
        f = Fake(get=[KS_OFF])
        r = self.call(f, self.fc.killswitch_status)
        self.assertEqual((r["killswitch"], r["openPositions"], r["pendingOrders"]), (False, 2, 1))
        self.assertTrue(f.calls[0].full_url.endswith("/api/v3/killswitch/status"))

    def test_dry_run_sends_no_post(self):
        f = Fake(get=[KS_OFF])
        r = self.call(f, self.fc.activate_killswitch)
        self.assertEqual(r["s"], "dry_run")
        self.assertEqual(f.n("POST"), 0)
        self.assertFalse(self.log.exists())

    def test_live_success(self):
        f = Fake(write=[{"s": "ok", "code": 200, "message": "Client placed on Break. "}])
        r = self.activate(f)
        self.assertEqual(r["s"], "ok")
        self.assertEqual((f.n("POST"), f.n("GET")), (1, 0))
        self.assertTrue(f.calls[0].full_url.endswith("/api/v3/killswitch/activate"))
        self.assertEqual(self.last_log()["event_type"], "killswitch_activate")

    def test_timeout_but_active_is_confirmed(self):
        f = Fake(write=[urllib.error.URLError(TimeoutError("timed out"))], get=[KS_ON])
        r = self.activate(f)
        self.assertIn("Kill switch CONFIRMED", r["message"])
        self.assertEqual(f.n("POST"), 1)
        self.assertEqual(self.last_log()["data"]["outcome"], "confirmed_after_check")

    def test_already_active_rejection_is_confirmed(self):
        f = Fake(write=[{"s": "error", "code": 1500, "message": "already active"}], get=[KS_ON])
        self.assertEqual(self.activate(f)["s"], "ok")

    def test_5xx_then_active_is_confirmed_once(self):
        f = Fake(write=[_http(502)], get=[KS_ON])
        self.assertEqual(self.activate(f)["s"], "ok")
        self.assertEqual(f.n("POST"), 1)

    def test_timeout_and_status_check_fails_still_logged(self):
        f = Fake(write=[urllib.error.URLError(TimeoutError("timed out"))],
                 get=[urllib.error.URLError("down")] * 4)
        with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
            self.activate(f)
        msg = str(cm.exception)
        self.assertIn("Kill switch status UNKNOWN", msg)
        self.assertIn("trading may already be blocked for today", msg)
        self.assertIn("could not check", msg)
        self.assertIn("Re-check: fc.killswitch_status()", msg)
        self.assertNotIn("order book", msg)
        self.assertEqual(self.last_log()["data"]["outcome"], "unknown")

    def test_error_and_not_active_is_unknown(self):
        f = Fake(write=[urllib.error.URLError("conn reset")], get=[KS_OFF])
        with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
            self.activate(f)
        self.assertIn("the kill switch is NOT active", str(cm.exception))

    def test_rejected_and_not_active_returns_rejection(self):
        rej = {"s": "error", "code": -99, "message": "Kill Switch cannot be activated."}
        self.assertEqual(self.activate(Fake(write=[rej], get=[KS_OFF])), rej)
        self.assertEqual(self.last_log()["data"]["outcome"], "rejected")


# --- a FAILED check read is never "nothing found" ----------------------------
READ_FAILURES = {
    "s_error": {"s": "error", "code": -16, "message": "Could not authenticate"},
    "null": b"null",
    "no_envelope": {"orderBook": []},          # no s: not provably a successful read
    "orderBook_not_list": {"s": "ok", "orderBook": "oops"},
}


class FailedReadTests(_Base):
    def assert_could_not_check(self, exc, *forbidden):
        msg = str(exc)
        self.assertIn("could not check (FyersReadError: could not read the", msg)
        for f in forbidden:
            self.assertNotIn(f, msg)

    def test_place_check_read_fails(self):
        for name, bad in READ_FAILURES.items():
            with self.subTest(name):
                fake = Fake(write=[_http(502)], get=[bad])
                with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
                    self.place(fake)
                self.assert_could_not_check(cm.exception, "no order with tag", "in the order book yet")
                self.assertEqual(fake.n("POST"), 1)
                self.assertEqual(self.last_log()["outcome"], "unknown")

    def test_cancel_check_read_fails(self):
        fake = Fake(write=[_http(500)], get=[READ_FAILURES["s_error"]])
        with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
            self.call(fake, lambda: self.fc.cancel_order("7", dry_run=False))
        self.assert_could_not_check(cm.exception, "not in today's order book")
        self.assertIn("code -16 Could not authenticate", str(cm.exception))

    def test_killswitch_check_read_fails(self):
        for name in ("s_error", "null", "no_envelope"):
            with self.subTest(name):
                bad = {"killswitch": True} if name == "no_envelope" else READ_FAILURES[name]
                fake = Fake(write=[urllib.error.URLError(TimeoutError("timed out"))], get=[bad])
                with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
                    self.call(fake, lambda: self.fc.activate_killswitch(dry_run=False))
                self.assert_could_not_check(cm.exception, "NOT active", "CONFIRMED")
                self.assertIn("could not read the kill-switch status", str(cm.exception))

    def test_manual_lookups_raise_instead_of_empty(self):
        # what the error messages tell users to run: must never return [] / None for a failed read
        for name, bad in READ_FAILURES.items():
            with self.subTest(name):
                with self.assertRaises(fyers_client.FyersReadError):
                    self.call(Fake(get=[bad]), lambda: self.fc.find_orders_by_tag("abc"))
                with self.assertRaises(fyers_client.FyersReadError):
                    self.call(Fake(get=[bad]), lambda: self.fc.find_order("7"))

    def test_successful_empty_book_is_still_empty(self):
        self.assertEqual(self.call(Fake(get=[book()]), lambda: self.fc.find_orders_by_tag("abc")), [])
        self.assertEqual(self.call(Fake(get=[{"s": "ok", "code": 200}]),
                                   lambda: self.fc.find_order("7")), None)


# --- audit summary ---------------------------------------------------------
class SummaryTests(_Base):
    def test_summary_counts_new_outcomes(self):
        self.place(Fake(write=[OK]))
        with self.assertRaises(fyers_client.FyersOrderUnknown):
            self.place(Fake(write=[_http(502)], get=[book()]))
        with self.assertRaises(fyers_client.FyersOrderUnknown):
            self.call(Fake(write=[_http(500)], get=[book()]),
                      lambda: self.fc.cancel_order("7", dry_run=False))
        s = trade_logger.summary()
        self.assertEqual((s["submitted_orders"], s["unknown_orders"], s["unknown_events"]), (1, 1, 1))


if __name__ == "__main__":
    unittest.main()
