"""Integration helper tests: apply-then-ack, commands, recovery, chunking, webhooks."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from typing import Any, Dict, List
from urllib.parse import parse_qs

from seller360_site import (
    ApiError,
    Client,
    MemoryStore,
    Refusal,
    ShortError,
    SignatureError,
    Site,
    SQLiteStore,
    compute_signature,
    to_site_currency,
)
from seller360_site.testing import FakeSleeper, FakeTransport, RecordedRequest
from seller360_site.transport import TransportResponse

NOW = 1762930000
SECRET = "whsec_test_seller360"


def ok(data: Any, **extra: Any) -> TransportResponse:
    return TransportResponse(200, {}, json.dumps({"status": "ok", "data": data, **extra}).encode())


def err(status: int, code: str) -> TransportResponse:
    body = {"status": "error", "error": {"code": code, "message": "خطا", "doc_url": "", "request_id": "r"}}
    return TransportResponse(status, {}, json.dumps(body).encode())


class Harness:
    """A Site over a fake transport, recording every callback."""

    def __init__(self, with_price: bool = True, with_commands: bool = True) -> None:
        self.transport = FakeTransport()
        self.client = Client("sk_test", transport=self.transport, sleep=FakeSleeper(), jitter=lambda: 0.0)
        self.store = MemoryStore()
        self.stock: List[tuple] = []
        self.prices: List[tuple] = []
        self.commands: List[Dict[str, Any]] = []
        self.shorts: List[Dict[str, Any]] = []
        self.refuse_with: str = ""
        self.site = Site(
            self.client,
            self.store,
            on_stock=lambda row, qty, ver: self.stock.append((row, qty, ver)),
            on_price=(lambda row, price, ver: self.prices.append((row, price, ver))) if with_price else None,
            on_order_command=self._command if with_commands else None,
            on_order_short=self.shorts.append,
            clock=lambda: NOW,
        )

    def _command(self, command: Dict[str, Any]) -> None:
        self.commands.append(command)
        if self.refuse_with:
            raise Refusal(self.refuse_with)

    def calls(self) -> List[str]:
        return [f"{r.method} {r.path}" for r in self.transport.requests]


class ApplyStockTests(unittest.TestCase):
    """SPEC §4.7."""

    def test_newer_applies_and_acks(self) -> None:
        h = Harness()
        h.transport.queue_ok({"applied": True, "current_version": 3})
        applied = h.site.apply_stock({"row": "1201", "version": 3, "quantity": 4, "notice_id": 77})
        self.assertTrue(applied)
        self.assertEqual(h.stock, [("1201", 4, 3)])
        self.assertEqual(h.store.get("stock:1201"), 3)
        self.assertEqual(h.calls(), ["POST /v1/site/stock-notices/ack"])
        self.assertEqual(h.transport.requests[0].json, {"row": "1201", "version": 3})
        self.assertIsNone(h.store.get("last_notice"))  # only recover() moves the cursor

    def test_older_or_equal_does_not_apply_but_acks(self) -> None:
        h = Harness()
        h.store.set("stock:1201", 5)
        h.store.set("last_notice", 90)
        h.transport.queue_ok({"applied": False}).queue_ok({"applied": False})
        self.assertFalse(h.site.apply_stock({"row": "1201", "version": 4, "quantity": 9, "notice_id": 70}))
        self.assertFalse(h.site.apply_stock({"row": "1201", "version": 5, "quantity": 9, "notice_id": 95}))
        self.assertEqual(h.stock, [])
        self.assertEqual(h.store.get("stock:1201"), 5)
        self.assertEqual(h.calls(), ["POST /v1/site/stock-notices/ack"] * 2)
        self.assertEqual(h.store.get("last_notice"), 90)  # untouched outside recover()

    def test_apply_price(self) -> None:
        h = Harness()
        h.transport.queue_ok({"applied": True}).queue_ok({"applied": False})
        data = {
            "row": "1201",
            "version": 5,
            "regular_price": 12500000,
            "sale_price": None,
            "sale_from": None,
            "sale_to": None,
        }
        self.assertTrue(h.site.apply_price(data))
        self.assertFalse(h.site.apply_price(data))
        self.assertEqual(len(h.prices), 1)
        row, price, version = h.prices[0]
        self.assertEqual((row, version), ("1201", 5))
        self.assertEqual(
            price, {"regular_price": 12500000, "sale_price": None, "sale_from": None, "sale_to": None}
        )
        self.assertEqual(h.calls(), ["POST /v1/site/prices/ack"] * 2)

    def test_apply_price_without_callback_does_not_ack(self) -> None:
        h = Harness(with_price=False)
        self.assertFalse(h.site.apply_price({"row": "1", "version": 1}))
        self.assertEqual(h.calls(), [])


class RunCommandTests(unittest.TestCase):
    """SPEC §4.9."""

    def test_ship_with_null_lines_ships_remaining(self) -> None:
        h = Harness()
        h.transport.queue_ok(
            {
                "order": "1001",
                "short": False,
                "amounts": {},
                "lines": [
                    {"row": "1201", "quantity": 3, "shipped": 1, "cancelled": 0, "returned": 0},
                    {"row": "1202", "quantity": 2, "shipped": 1, "cancelled": 1, "returned": 0},
                    {"row": "1203", "quantity": 4, "shipped": 0, "cancelled": 1, "returned": 0},
                ],
            }
        )
        h.transport.queue_ok({"order": "1001", "ref": "cmd-cmd_1", "kind": "ship"})
        h.transport.queue_ok({"command": "cmd_1", "state": "done"})
        result = h.site.run_command({"command": "cmd_1", "order": "1001", "action": "ship", "lines": None})
        self.assertEqual(result, "done")
        self.assertEqual(h.commands, [{"command": "cmd_1", "order": "1001", "action": "ship", "lines": None}])
        self.assertEqual(
            h.calls(),
            [
                "GET /v1/site/orders/1001",
                "POST /v1/site/orders/1001/ship",
                "POST /v1/site/order-commands/cmd_1/result",
            ],
        )
        ship = h.transport.requests[1]
        self.assertEqual(
            ship.json,
            {"ref": "cmd-cmd_1", "lines": [{"row": "1201", "quantity": 2}, {"row": "1203", "quantity": 3}]},
        )
        self.assertEqual(ship.headers["Idempotency-Key"], "cmd-ship-cmd_1")
        self.assertEqual(h.transport.requests[2].json, {"status": "done"})

    def test_ship_with_lines(self) -> None:
        h = Harness()
        h.transport.queue_ok({}).queue_ok({})
        h.site.run_command(
            {"command": "c2", "order": "7", "action": "ship", "lines": [{"row": "9", "quantity": 1}]}
        )
        self.assertEqual(h.calls(), ["POST /v1/site/orders/7/ship", "POST /v1/site/order-commands/c2/result"])
        self.assertEqual(h.transport.requests[0].json["lines"], [{"row": "9", "quantity": 1}])

    def test_cancel(self) -> None:
        h = Harness()
        h.transport.queue_ok({"order": "7", "cancelled": {"9": 2}}).queue_ok({})
        h.site.run_command({"command": "c3", "order": "7", "action": "cancel", "lines": None})
        self.assertEqual(
            h.calls(), ["POST /v1/site/orders/7/cancel", "POST /v1/site/order-commands/c3/result"]
        )
        self.assertEqual(h.transport.requests[0].json, {})
        self.assertEqual(h.transport.requests[0].headers["Idempotency-Key"], "cmd-cancel-c3")

    def test_refusal_posts_refused(self) -> None:
        h = Harness()
        h.refuse_with = "این سفارش پیش‌تر در سایت لغو شده است."
        h.transport.queue_ok({"state": "refused"})
        result = h.site.run_command({"command": "c4", "order": "7", "action": "ship", "lines": None})
        self.assertEqual(result, "refused")
        self.assertEqual(h.calls(), ["POST /v1/site/order-commands/c4/result"])
        self.assertEqual(h.transport.requests[0].json, {"status": "refused", "reason": h.refuse_with})

    def test_refusal_reason_is_cut_to_300(self) -> None:
        self.assertEqual(len(Refusal("ا" * 400).reason), 300)

    def test_command_closed_is_tolerated(self) -> None:
        h = Harness()
        h.transport.queue_ok({}).queue_error(409, "command_closed")
        result = h.site.run_command({"command": "c5", "order": "7", "action": "cancel", "lines": None})
        self.assertEqual(result, "done")

    def test_result_keys_are_deterministic(self) -> None:
        h = Harness()
        h.transport.queue_ok({}).queue_ok({})
        h.site.run_command({"command": "c7", "order": "7", "action": "cancel", "lines": None})
        self.assertEqual(h.transport.requests[1].headers["Idempotency-Key"], "cmd-result-done-c7")
        h.refuse_with = "این سفارش پیش‌تر در سایت لغو شده است."
        h.transport.queue_ok({})
        h.site.run_command({"command": "c8", "order": "7", "action": "cancel", "lines": None})
        self.assertEqual(h.transport.requests[2].headers["Idempotency-Key"], "cmd-result-refused-c8")

    def test_failed_result_does_not_run_the_shop_action_again(self) -> None:
        h = Harness()
        command = {"command": "c9", "order": "7", "action": "ship", "lines": [{"row": "9", "quantity": 1}]}
        h.transport.queue_ok({}).queue_error(400, "invalid_parameter")
        with self.assertRaises(ApiError):
            h.site.run_command(command)
        self.assertEqual(h.store.get("command_done:c9"), 1)
        h.transport.queue_ok({}).queue_ok({})
        self.assertEqual(h.site.run_command(command), "done")
        self.assertEqual(len(h.commands), 1)  # the shop action ran once
        self.assertEqual(
            h.calls(),
            ["POST /v1/site/orders/7/ship", "POST /v1/site/order-commands/c9/result"] * 2,
        )
        keys = [r.headers["Idempotency-Key"] for r in h.transport.requests]
        self.assertEqual(keys, ["cmd-ship-c9", "cmd-result-done-c9"] * 2)

    def test_command_done_survives_a_failure_in_a_transactional_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness()
            h.store = SQLiteStore(os.path.join(tmp, "state.db"))
            h.site.store = h.store
            command = {"command": "c10", "order": "7", "action": "cancel", "lines": None}
            h.transport.queue_ok({}).queue_error(400, "invalid_parameter")
            with self.assertRaises(ApiError):
                h.site.run_command(command)
            self.assertEqual(h.store.get("command_done:c10"), 1)  # committed, not rolled back
            h.transport.queue_ok({}).queue_ok({})
            self.assertEqual(h.site.run_command(command), "done")
            self.assertEqual(len(h.commands), 1)
            h.store.close()

    def test_other_result_errors_raise(self) -> None:
        h = Harness()
        h.transport.queue_ok({}).queue_error(404, "command_not_found")
        with self.assertRaises(ApiError):
            h.site.run_command({"command": "c6", "order": "7", "action": "cancel", "lines": None})


class RecoverTests(unittest.TestCase):
    """SPEC §4.10."""

    def test_pages_until_has_more_false_and_prices_read_all_then_ack(self) -> None:
        h = Harness()

        def price(row: str, ver: int) -> Dict[str, Any]:
            return {
                "row": row,
                "version": ver,
                "regular_price": 100,
                "sale_price": None,
                "sale_from": None,
                "sale_to": None,
            }

        def responder(req: RecordedRequest) -> TransportResponse:
            q = {k: v[0] for k, v in parse_qs(req.query).items()}
            if req.path == "/v1/site/stock-notices":
                after = int(q["after"])
                self.assertEqual(q["limit"], "200")
                if after == 0:
                    return ok(
                        [
                            {"notice_id": 1, "row": "a", "version": 1, "quantity": 5, "acked": False},
                            {"notice_id": 2, "row": "b", "version": 1, "quantity": 6, "acked": False},
                        ],
                        has_more=True,
                    )
                if after == 2:
                    return ok(
                        [{"notice_id": 3, "row": "a", "version": 2, "quantity": 4, "acked": False}],
                        has_more=False,
                    )
                raise AssertionError(f"unexpected after={after}")
            if req.path == "/v1/site/prices":
                self.assertEqual(q["pending"], "1")
                page = int(q["page"])
                data = [price("a", 3)] if page == 1 else [price("b", 4)]
                return ok(data, pager={"page": page, "item_per_page": 1, "total_pages": 2, "total_rows": 2})
            if req.path == "/v1/site/order-commands":
                return ok(
                    [{"command": "c1", "order": "9", "action": "cancel", "lines": None, "state": "pending"}]
                )
            return ok({})

        h.transport.responder = responder
        counts = h.site.recover()
        self.assertEqual(counts, {"stock": 3, "prices": 2, "commands": 1, "product_commands": 0})
        self.assertEqual(h.stock, [("a", 5, 1), ("b", 6, 1), ("a", 4, 2)])
        self.assertEqual(h.store.get("last_notice"), 3)
        calls = h.calls()
        self.assertEqual(calls.count("GET /v1/site/stock-notices"), 2)
        # Both price pages are read before the first price ack.
        price_calls = [c for c in calls if "prices" in c]
        self.assertEqual(
            price_calls,
            [
                "GET /v1/site/prices",
                "GET /v1/site/prices",
                "POST /v1/site/prices/ack",
                "POST /v1/site/prices/ack",
            ],
        )
        self.assertEqual([p[0] for p in h.prices], ["a", "b"])
        self.assertEqual(
            calls[-2:], ["POST /v1/site/orders/9/cancel", "POST /v1/site/order-commands/c1/result"]
        )

    def test_a_webhook_does_not_move_the_cursor_past_a_lost_notice(self) -> None:
        h = Harness(with_price=False, with_commands=False)
        h.store.set("last_notice", 40)
        # Notice 41 (row A) was lost; notice 42 (row B) arrives by webhook.
        h.transport.queue_ok({"applied": True})
        h.site.apply_stock({"notice_id": 42, "row": "B", "version": 1, "quantity": 2})
        self.assertEqual(h.store.get("last_notice"), 40)

        def responder(req: RecordedRequest) -> TransportResponse:
            if req.path == "/v1/site/stock-notices":
                self.assertIn("after=40", req.query)
                return ok(
                    [
                        {"notice_id": 41, "row": "A", "version": 1, "quantity": 5, "acked": False},
                        {"notice_id": 42, "row": "B", "version": 1, "quantity": 2, "acked": True},
                    ],
                    has_more=False,
                )
            return ok({})

        h.transport.responder = responder
        self.assertEqual(h.site.recover()["stock"], 2)
        self.assertEqual(h.stock, [("B", 2, 1), ("A", 5, 1)])  # 42 is stale on the second read
        self.assertEqual(h.store.get("last_notice"), 42)

    def test_cursor_stops_at_the_last_applied_notice(self) -> None:
        h = Harness(with_price=False, with_commands=False)

        def responder(req: RecordedRequest) -> TransportResponse:
            if req.path == "/v1/site/stock-notices":
                return ok(
                    [
                        {"notice_id": 5, "row": "a", "version": 1, "quantity": 1},
                        {"notice_id": 6, "row": "b", "version": 1, "quantity": 1},
                    ],
                    has_more=False,
                )
            if req.path.endswith("/ack") and req.json["row"] == "b":
                return err(400, "invalid_parameter")
            return ok({})

        h.transport.responder = responder
        with self.assertRaises(ApiError):
            h.site.recover()
        self.assertEqual(h.store.get("last_notice"), 5)

    def test_recover_starts_after_last_notice_and_skips_optional_parts(self) -> None:
        h = Harness(with_price=False, with_commands=False)
        h.store.set("last_notice", 41)
        h.transport.queue_ok([], has_more=False)
        self.assertEqual(h.site.recover(), {"stock": 0, "prices": 0, "commands": 0, "product_commands": 0})
        self.assertEqual(h.calls(), ["GET /v1/site/stock-notices"])
        self.assertIn("after=41", h.transport.requests[0].query)


class RowsAndAvailabilityTests(unittest.TestCase):
    """SPEC §4.1, §4.2."""

    def test_sync_rows_chunks_1201_sums_written_keeps_last_counts(self) -> None:
        h = Harness()
        sizes: List[int] = []

        def responder(req: RecordedRequest) -> TransportResponse:
            n = len(req.json["rows"])
            sizes.append(n)
            return ok({"written": n, "paired": 1, "conflict": 2, "unpaired": n - 3, "suggested": 1})

        h.transport.responder = responder
        rows = ({"id": str(i), "title": f"row {i}"} for i in range(1201))  # any iterable
        totals = h.site.sync_rows(rows)
        self.assertEqual(sizes, [500, 500, 201])
        self.assertEqual(
            totals, {"written": 1201, "paired": 1, "conflict": 2, "unpaired": 198, "suggested": 1}
        )
        keys = {r.headers["Idempotency-Key"] for r in h.transport.requests}
        self.assertEqual(len(keys), 3)

    def test_available_maps_rows(self) -> None:
        h = Harness()
        h.transport.queue_ok(
            [
                {"row": "1", "known": True, "paired": True, "available": 4},
                {"row": "2", "known": False},
                {"row": "3", "known": True, "paired": False, "available": None},
                {"row": "4", "known": True, "paired": True, "available": None, "independent": True},
            ]
        )
        self.assertEqual(
            h.site.available(["1", "2", "3", "4", "1"]), {"1": 4, "2": None, "3": None, "4": None}
        )
        self.assertEqual(h.transport.requests[0].json, {"rows": ["1", "2", "3", "4"]})

    def test_available_chunks_and_caches(self) -> None:
        h = Harness()
        h.site.availability_ttl = 30
        h.transport.responder = lambda req: ok(
            [{"row": r, "known": True, "paired": True, "available": 1} for r in req.json["rows"]]
        )
        result = h.site.available(str(i) for i in range(501))
        self.assertEqual(len(result), 501)
        self.assertEqual([len(r.json["rows"]) for r in h.transport.requests], [500, 1])
        h.site.available(["0", "1"])
        self.assertEqual(len(h.transport.requests), 2)  # served from the cache


class CheckoutTests(unittest.TestCase):
    """SPEC §4.3 to §4.5."""

    def test_hold_checkout_and_observe(self) -> None:
        h = Harness()
        h.transport.queue_ok(
            {
                "held": False,
                "observe": True,
                "lines": [{"row": "1", "quantity": 2, "available": None, "why": ""}],
            }
        )
        answer = h.site.hold_checkout("c-1", [{"row": 1, "quantity": "2"}])
        self.assertTrue(answer["observe"])
        self.assertEqual(
            h.transport.requests[0].json, {"stage": "checkout", "lines": [{"row": "1", "quantity": 2}]}
        )
        self.assertEqual(h.transport.requests[0].path, "/v1/site/carts/c-1/hold")

    def test_hold_cart_short(self) -> None:
        h = Harness()
        h.transport.queue_error(409, "short", context={"lines": [{"row": "1", "why": "short"}]})
        with self.assertRaises(ShortError) as ctx:
            h.site.hold_cart("c-1", [{"row": "1", "quantity": 9}])
        self.assertEqual(ctx.exception.lines[0]["why"], "short")
        self.assertEqual(h.transport.requests[0].json["stage"], "cart")

    def test_confirm_key(self) -> None:
        h = Harness()
        h.transport.queue_ok({"order": "1001", "lines": [{"row": "1", "short": True}]})
        answer = h.site.confirm(
            "c-1", "1001", [{"row": "1", "quantity": 1, "unit_price": 1000}], {"total": 1000}
        )
        self.assertTrue(answer["lines"][0]["short"])
        req = h.transport.requests[0]
        self.assertEqual(req.headers["Idempotency-Key"], "confirm-1001")
        self.assertEqual(
            req.json,
            {
                "order": "1001",
                "lines": [{"row": "1", "quantity": 1, "unit_price": 1000}],
                "amounts": {"total": 1000},
            },
        )

    def test_ship_return_cancel_keys(self) -> None:
        h = Harness()
        h.transport.queue_ok({}).queue_ok({}).queue_ok({}).queue_ok({})
        h.site.ship("1001", "s1", [{"row": "1", "quantity": 1}])
        h.site.return_units("1001", "r1", [{"row": "1", "quantity": 1}])
        h.site.cancel("1001", key="shop-cancel-55")
        h.site.cancel("1001", [{"row": "1", "quantity": 1}])
        keys = [r.headers["Idempotency-Key"] for r in h.transport.requests]
        self.assertEqual(keys[:3], ["ship-1001-s1", "return-1001-r1", "shop-cancel-55"])
        self.assertEqual(len(keys[3]), 32)
        self.assertEqual(h.transport.requests[1].path, "/v1/site/orders/1001/return")


class WebhookTests(unittest.TestCase):
    """SPEC §4.6."""

    def deliver(self, h: Harness, event: Dict[str, Any], secret: str = SECRET) -> Dict[str, Any]:
        body = json.dumps(event, ensure_ascii=False).encode()
        header = f"t={NOW},v1={compute_signature(secret, NOW, body)}"
        return h.site.handle_webhook(body, header, SECRET)

    def test_stock_event_dispatch_and_duplicate(self) -> None:
        h = Harness()
        h.transport.queue_ok({"applied": True})
        event = {
            "id": "evt_1",
            "type": "site.stock",
            "created_at": "",
            "panel_id": 1,
            "livemode": True,
            "data": {"notice_id": 77, "row": "1201", "version": 3, "quantity": 4, "at": ""},
        }
        self.assertEqual(self.deliver(h, event)["id"], "evt_1")
        self.deliver(h, event)  # duplicate delivery: skipped
        self.assertEqual(h.stock, [("1201", 4, 3)])
        self.assertEqual(len(h.transport.requests), 1)
        self.assertTrue(h.store.seen("evt_1"))

    def test_other_events(self) -> None:
        h = Harness()
        h.transport.queue_ok({}).queue_ok({}).queue_ok({})
        self.deliver(
            h,
            {
                "id": "e2",
                "type": "site.price",
                "data": {
                    "row": "1",
                    "version": 2,
                    "regular_price": 5,
                    "sale_price": None,
                    "sale_from": None,
                    "sale_to": None,
                },
            },
        )
        self.deliver(
            h,
            {
                "id": "e3",
                "type": "site.order_command",
                "data": {"command": "c", "order": "1", "action": "cancel", "lines": None},
            },
        )
        self.deliver(h, {"id": "e4", "type": "site.order_short", "data": {"order": "1", "lines": []}})
        self.deliver(h, {"id": "e5", "type": "site.ping", "data": {"message": "پیام آزمایشی"}})
        self.deliver(h, {"id": "e6", "type": "site.future_thing", "data": {}})
        self.assertEqual(len(h.prices), 1)
        self.assertEqual(len(h.commands), 1)
        self.assertEqual(h.shorts, [{"order": "1", "lines": []}])
        self.assertEqual(len(h.transport.requests), 3)

    def test_bad_signature(self) -> None:
        h = Harness()
        with self.assertRaises(SignatureError):
            self.deliver(h, {"id": "e7", "type": "site.ping", "data": {}}, secret="whsec_wrong")
        self.assertFalse(h.store.seen("e7"))

    def test_duplicate_check_runs_inside_the_event_lock(self) -> None:
        h = Harness()
        locks: List[str] = []
        real_lock = h.store.lock

        def lock(key: str, fn: Any) -> Any:
            locks.append(key)
            if key == "event:e9":
                # Another delivery of the same event finished while this one waited.
                h.store.mark_seen("e9")
            return real_lock(key, fn)

        h.store.lock = lock  # type: ignore[method-assign]
        self.deliver(h, {"id": "e9", "type": "site.order_short", "data": {"order": "1", "lines": []}})
        self.assertEqual(h.shorts, [])
        self.assertEqual(locks, ["event:e9"])

    def test_concurrent_deliveries_dispatch_once(self) -> None:
        h = Harness()
        started = threading.Event()
        release = threading.Event()

        def short(data: Dict[str, Any]) -> None:
            h.shorts.append(data)
            started.set()
            release.wait(5)

        h.site.on_order_short = short
        event = {"id": "e10", "type": "site.order_short", "data": {"order": "1", "lines": []}}
        first = threading.Thread(target=self.deliver, args=(h, event))
        first.start()
        self.assertTrue(started.wait(5))
        second = threading.Thread(target=self.deliver, args=(h, event))
        second.start()
        second.join(0.2)
        self.assertTrue(second.is_alive())  # waits for the first delivery's lock
        release.set()
        first.join(5)
        second.join(5)
        self.assertEqual(len(h.shorts), 1)

    def test_failed_dispatch_is_not_marked_seen(self) -> None:
        h = Harness()
        h.transport.queue_error(400, "invalid_version")
        event = {
            "id": "e8",
            "type": "site.stock",
            "data": {"notice_id": 1, "row": "1", "version": 1, "quantity": 1},
        }
        with self.assertRaises(ApiError):
            self.deliver(h, event)
        self.assertFalse(h.store.seen("e8"))


class HistoryAndCurrencyTests(unittest.TestCase):
    """SPEC §4.11 and the price helper."""

    def test_push_order_history_chunks_by_orders_and_lines(self) -> None:
        h = Harness()
        batches: List[List[int]] = []

        def responder(req: RecordedRequest) -> TransportResponse:
            orders = req.json["orders"]
            batches.append([len(o["lines"]) for o in orders])
            return ok(
                {
                    "orders": [{"ref": o["ref"], "result": "saved"} for o in orders],
                    "counts": {"saved": len(orders), "invalid": 0},
                }
            )

        h.transport.responder = responder
        orders = [{"ref": str(i), "lines": [{}] * 2} for i in range(60)]  # 60 orders x 2 lines
        orders += [{"ref": "big", "lines": [{}] * 450}, {"ref": "big2", "lines": [{}] * 100}]
        merged = h.site.push_order_history(orders)
        self.assertEqual([len(b) for b in batches], [50, 11, 1])
        self.assertTrue(all(sum(b) <= 500 for b in batches))
        self.assertEqual(len(merged["orders"]), 62)
        self.assertEqual(merged["counts"], {"saved": 62, "invalid": 0})

    def test_to_site_currency(self) -> None:
        self.assertEqual(to_site_currency(12345678, "IRR"), 12345678)
        self.assertEqual(to_site_currency(12345678, "IRT"), 1234567)
        self.assertEqual(to_site_currency(12345678, "IRHR"), 12345)
        self.assertEqual(to_site_currency(12345678, "IRHT"), 1234)
        self.assertIsNone(to_site_currency(None, "IRT"))
        with self.assertRaises(ValueError):
            to_site_currency(1, "USD")


if __name__ == "__main__":
    unittest.main()
