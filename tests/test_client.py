"""Core client tests: headers, idempotency, retries, answers and errors."""

from __future__ import annotations

import unittest

from seller360_site import (
    USER_AGENT,
    ApiError,
    AuthenticationError,
    Client,
    RateLimitError,
    ShortError,
    TransportError,
)
from seller360_site.testing import FakeSleeper, FakeTransport

PERSIAN = "پارامتر نامعتبر است."


def make(max_retries: int = 3):
    transport = FakeTransport()
    sleeper = FakeSleeper()
    client = Client(
        "sk_site_test", transport=transport, sleep=sleeper, max_retries=max_retries, jitter=lambda: 0.1
    )
    return client, transport, sleeper


class RequestTests(unittest.TestCase):
    """SPEC §2 and §7: request behaviour."""

    def test_headers_and_url(self) -> None:
        client, transport, _ = make()
        transport.queue_ok({"panel_id": 42})
        self.assertEqual(client.me(), {"panel_id": 42})
        req = transport.requests[0]
        self.assertEqual(req.method, "GET")
        self.assertEqual(req.url, "https://api.seller360_site.ir/v1/site/me")
        self.assertEqual(req.headers["Authorization"], "Bearer sk_site_test")
        self.assertEqual(req.headers["Accept"], "application/json")
        self.assertEqual(req.headers["User-Agent"], USER_AGENT)
        self.assertEqual(USER_AGENT, "seller360-site-python/0.2.0")
        self.assertNotIn("Idempotency-Key", req.headers)
        self.assertEqual(req.timeout, 15.0)

    def test_idempotency_key_on_writes(self) -> None:
        client, transport, _ = make()
        transport.queue_ok({"applied": True}).queue_ok({"applied": True})
        client.ack_stock("1201", 3)
        client.ack_stock("1201", 3)
        first = transport.requests[0].headers["Idempotency-Key"]
        second = transport.requests[1].headers["Idempotency-Key"]
        self.assertEqual(len(first), 32)
        self.assertNotEqual(first, second)
        self.assertEqual(transport.requests[0].json, {"row": "1201", "version": 3})
        self.assertEqual(transport.requests[0].headers["Content-Type"], "application/json")

    def test_given_key_is_sent(self) -> None:
        client, transport, _ = make()
        transport.queue_ok({"released": 1})
        client.release("c-1", ["1201"], key="release-c-1-x")
        self.assertEqual(transport.requests[0].headers["Idempotency-Key"], "release-c-1-x")

    def test_put_has_key(self) -> None:
        client, transport, _ = make()
        transport.queue_ok({"accepts": ["price"]})
        client.declare(["price"], "IRT")
        self.assertIn("Idempotency-Key", transport.requests[0].headers)
        self.assertEqual(transport.requests[0].json, {"accepts": ["price"], "currency": "IRT"})

    def test_no_key_on_availability(self) -> None:
        client, transport, _ = make()
        transport.queue_ok([{"row": "1201", "known": True, "paired": True, "available": 4}])
        answer = client.availability_raw(["1201"])
        self.assertEqual(answer[0]["available"], 4)
        self.assertNotIn("Idempotency-Key", transport.requests[0].headers)

    def test_key_reused_on_retry_after_503(self) -> None:
        client, transport, sleeper = make()
        transport.queue_error(503, "unavailable").queue_ok({"applied": True, "current_version": 3})
        self.assertEqual(client.ack_stock("1201", 3), {"applied": True, "current_version": 3})
        self.assertEqual(len(transport.requests), 2)
        keys = {r.headers["Idempotency-Key"] for r in transport.requests}
        self.assertEqual(len(keys), 1)
        self.assertEqual(sleeper.calls, [0.6])  # 0.5 s backoff + 0.1 jitter

    def test_409_in_progress_waits_retry_after_with_the_same_key(self) -> None:
        client, transport, sleeper = make()
        transport.queue_error(409, "idempotency_in_progress", headers={"Retry-After": "2"})
        transport.queue_ok({"applied": True, "current_version": 3})
        self.assertEqual(client.ack_stock("1201", 3), {"applied": True, "current_version": 3})
        self.assertEqual(sleeper.calls, [2.0])
        keys = {r.headers["Idempotency-Key"] for r in transport.requests}
        self.assertEqual(len(keys), 1)

    def test_plain_409_is_not_retried(self) -> None:
        client, transport, sleeper = make()
        transport.queue_error(409, "key_reused")
        with self.assertRaises(ApiError) as caught:
            client.ack_stock("1201", 3)
        self.assertEqual(caught.exception.code, "key_reused")
        self.assertEqual(sleeper.calls, [])

    def test_backoff_doubles_on_network_errors(self) -> None:
        client, transport, sleeper = make()
        transport.queue_failure().queue_failure().queue_error(502, "bad_gateway").queue_ok({})
        client.me()
        self.assertEqual(sleeper.calls, [0.6, 1.1, 2.1])

    def test_network_failure_after_retries(self) -> None:
        client, transport, sleeper = make()
        for _ in range(4):
            transport.queue_failure()
        with self.assertRaises(TransportError):
            client.me()
        self.assertEqual(len(transport.requests), 4)
        self.assertEqual(len(sleeper.calls), 3)

    def test_429_honours_retry_after(self) -> None:
        client, transport, sleeper = make()
        transport.queue_error(429, "rate_limited", headers={"Retry-After": "7"}).queue_ok({"ok": 1})
        self.assertEqual(client.me(), {"ok": 1})
        self.assertEqual(sleeper.calls, [7.0])

    def test_retry_after_is_capped(self) -> None:
        client, transport, sleeper = make()
        transport.queue_error(429, "rate_limited", headers={"Retry-After": "600"}).queue_ok({})
        client.me()
        self.assertEqual(sleeper.calls, [60.0])

    def test_429_after_retries_raises_rate_limit(self) -> None:
        client, transport, sleeper = make(max_retries=1)
        transport.queue_error(429, "rate_limited", headers={"Retry-After": "2"})
        transport.queue_error(429, "rate_limited", headers={"Retry-After": "3"})
        with self.assertRaises(RateLimitError) as ctx:
            client.me()
        self.assertEqual(ctx.exception.retry_after, 3.0)
        self.assertEqual(ctx.exception.status, 429)
        self.assertEqual(sleeper.calls, [2.0])

    def test_400_is_not_retried_and_keeps_persian_message(self) -> None:
        client, transport, sleeper = make()
        transport.queue_error(400, "invalid_parameter", message=PERSIAN)
        with self.assertRaises(ApiError) as ctx:
            client.list_rows(status="paired")
        err = ctx.exception
        self.assertEqual(err.code, "invalid_parameter")
        self.assertEqual(err.message, PERSIAN)
        self.assertEqual(err.status, 400)
        self.assertEqual(err.request_id, "req_test")
        self.assertEqual(err.doc_url, "https://docs.seller360_site.ir/errors")
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(sleeper.calls, [])

    def test_short_error_has_lines(self) -> None:
        client, transport, _ = make()
        lines = [{"row": "1201", "quantity": 3, "available": 1, "why": "short"}]
        transport.queue_error(409, "short", message="موجودی کافی نیست.", context={"lines": lines})
        with self.assertRaises(ShortError) as ctx:
            client.hold_raw("c-1", "checkout", [{"row": "1201", "quantity": 3}])
        self.assertEqual(ctx.exception.lines, lines)
        self.assertEqual(ctx.exception.context, {"lines": lines})
        self.assertIsInstance(ctx.exception, ApiError)

    def test_authentication_errors(self) -> None:
        for status in (401, 403):
            client, transport, _ = make()
            transport.queue_error(status, "invalid_api_key")
            with self.assertRaises(AuthenticationError):
                client.me()

    def test_non_json_answer(self) -> None:
        client, transport, _ = make()
        transport.queue(200, b"<html>oops</html>")
        with self.assertRaises(TransportError):
            client.me()

    def test_non_json_502_after_retries(self) -> None:
        client, transport, _ = make(max_retries=1)
        transport.queue(502, b"Bad Gateway").queue(502, b"Bad Gateway")
        with self.assertRaises(TransportError):
            client.me()

    def test_has_more_and_pager_answers(self) -> None:
        client, transport, _ = make()
        transport.queue_ok([{"notice_id": 1}], has_more=True)
        transport.queue_ok([{"row": "1"}], pager={"page": 1, "total_pages": 2})
        notices = client.list_stock_notices(after=5, limit=200)
        self.assertEqual(notices, {"data": [{"notice_id": 1}], "has_more": True})
        self.assertEqual(transport.requests[0].query, "after=5&limit=200")
        prices = client.list_prices(pending=True, page=2)
        self.assertEqual(prices["pager"]["total_pages"], 2)
        self.assertEqual(transport.requests[1].query, "pending=1&page=2")

    def test_has_more_defaults_to_false(self) -> None:
        client, transport, _ = make()
        transport.queue_ok([])
        self.assertEqual(client.list_stock_notices(), {"data": [], "has_more": False})

    def test_path_parameters_are_encoded(self) -> None:
        client, transport, _ = make()
        transport.queue_ok({})
        client.get_order("10/01 x")
        self.assertEqual(transport.requests[0].path, "/v1/site/orders/10%2F01%20x")

    def test_put_rows_limit(self) -> None:
        client, _, _ = make()
        with self.assertRaises(ValueError):
            client.put_rows([{"id": str(i)} for i in range(501)])

    def test_key_required_and_hidden(self) -> None:
        with self.assertRaises(ValueError):
            Client("")
        self.assertNotIn("sk_site_test", repr(make()[0]))


if __name__ == "__main__":
    unittest.main()
