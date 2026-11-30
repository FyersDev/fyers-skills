#!/usr/bin/env python3
"""Mock-only tests for order retry safety. No network, no live trades.

Run: cd skills/fyers-trading && python3 -m unittest scripts/test_order_retry.py -v
"""
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fyers_client  # noqa: E402
import trade_logger  # noqa: E402

ORDER = {"symbol": "NSE:SBIN-EQ", "qty": 1, "type": 2, "side": 1, "productType": "INTRADAY"}


def _ok(body):
    r = io.BytesIO(json.dumps(body).encode())
    r.__enter__ = lambda *a: r
    r.__exit__ = lambda *a: None
    return r


def _http(code, headers=None):
    return urllib.error.HTTPError("u", code, "x", headers or {}, io.BytesIO(b"err"))


class Fake:
    """urlopen stand-in: plays `script` (exceptions raise, dicts return) and records calls."""
    def __init__(self, *script):
        self.script, self.calls = list(script), []

    def __call__(self, req, timeout=None):
        self.calls.append(req)
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return _ok(step)


class OrderRetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = Path(self.tmp.name) / "trades.jsonl"
        for p in (mock.patch.object(fyers_client.time, "sleep", lambda s: None),
                  mock.patch.object(trade_logger, "LOG_PATH", self.log)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.fc = fyers_client.FyersClient(token={"app_id": "T-100", "access_token": "x"})

    def place(self, fake, order=None):
        with mock.patch.object(fyers_client.urllib.request, "urlopen", fake):
            return self.fc.place_order(dict(order or ORDER), dry_run=False, validate_symbol=False)

    def test_post_5xx_is_not_retried(self):
        # The reported bug: broker accepted the order, response lost as 502 -> must NOT resend.
        fake = Fake(_http(502), {"s": "ok", "code": 1101, "id": "dup"})
        with self.assertRaises(fyers_client.FyersOrderUnknown) as cm:
            self.place(fake)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(cm.exception.http_code, 502)
        self.assertTrue(cm.exception.order_tag)

    def test_post_timeout_is_unknown(self):
        fake = Fake(urllib.error.URLError(TimeoutError("timed out")))
        with self.assertRaises(fyers_client.FyersOrderUnknown):
            self.place(fake)
        self.assertEqual(len(fake.calls), 1)

    def test_cancel_5xx_is_not_retried(self):
        fake = Fake(_http(500), {"s": "ok", "code": 1103})
        with mock.patch.object(fyers_client.urllib.request, "urlopen", fake):
            with self.assertRaises(fyers_client.FyersOrderUnknown):
                self.fc.cancel_order("123", dry_run=False)
        self.assertEqual(len(fake.calls), 1)

    def test_post_429_still_retried(self):
        fake = Fake(_http(429, {"Retry-After": "0"}), {"s": "ok", "code": 1101, "id": "1"})
        self.assertEqual(self.place(fake)["id"], "1")
        self.assertEqual(len(fake.calls), 2)

    def test_get_5xx_still_retried(self):
        fake = Fake(_http(502), _http(503), {"s": "ok", "data": 1})
        with mock.patch.object(fyers_client.urllib.request, "urlopen", fake):
            self.assertEqual(self.fc.profile()["data"], 1)
        self.assertEqual(len(fake.calls), 3)

    def test_201_flagged_unknown(self):
        res = self.place(Fake({"s": "ok", "code": 201}))
        self.assertTrue(res["status_unknown"])

    def test_order_tag(self):
        def sent(fake):
            return json.loads(fake.calls[0].data)
        f = Fake({"s": "ok", "code": 1101})
        self.place(f)
        tag = sent(f)["orderTag"]
        self.assertTrue(tag.isalnum() and len(tag) <= 30)
        f = Fake({"s": "ok", "code": 1101})
        self.place(f, {**ORDER, "orderTag": "mybot"})
        self.assertEqual(sent(f)["orderTag"], "mybot")
        f = Fake({"s": "ok", "code": 1101})
        self.place(f, {**ORDER, "productType": "BO"})
        self.assertNotIn("orderTag", sent(f))

    def test_find_orders_by_tag(self):
        book = {"s": "ok", "orderBook": [{"id": "1", "orderTag": "a"}, {"id": "2", "orderTag": "b"}]}
        with mock.patch.object(fyers_client.urllib.request, "urlopen", Fake(book)):
            self.assertEqual([o["id"] for o in self.fc.find_orders_by_tag("b")], ["2"])

    def test_unknown_logged_as_unknown(self):
        with self.assertRaises(fyers_client.FyersOrderUnknown):
            self.place(Fake(_http(504)))
        rec = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual(rec["outcome"], "unknown")


if __name__ == "__main__":
    unittest.main()
