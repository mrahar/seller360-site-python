"""Product content requests: raw calls, run_product_command and recovery."""

from __future__ import annotations

import json
import unittest
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence
from urllib.parse import parse_qs

from seller360_site import (
    ApiError,
    Client,
    ContentLimitError,
    MemoryStore,
    Refusal,
    Seller360Error,
    Site,
)
from seller360_site.testing import FakeSleeper, FakeTransport, RecordedRequest
from seller360_site.transport import TransportResponse


def ok(data: Any, **extra: Any) -> TransportResponse:
    return TransportResponse(200, {}, json.dumps({"status": "ok", "data": data, **extra}).encode())


def err(status: int, code: str) -> TransportResponse:
    body = {"status": "error", "error": {"code": code, "message": "خطا", "doc_url": "", "request_id": "r"}}
    return TransportResponse(status, {}, json.dumps(body).encode())


def done_row(command: str, rows: List[str], collected: List[str]) -> Dict[str, Any]:
    return {
        "command": command,
        "action": "send_content",
        "rows": rows,
        "state": "done",
        "reason": None,
        "outcome": {"collected": collected, "missing": [r for r in rows if r not in collected], "dropped": {}},
        "created_at": "2026-12-20T10:02:11+03:30",
    }


class LockRecordingStore(MemoryStore):
    """A MemoryStore that records the keys it was locked with."""

    def __init__(self) -> None:
        super().__init__()
        self.locks: List[str] = []

    def lock(self, key: str, fn: Callable[[], Any]) -> Any:
        self.locks.append(key)
        return super().lock(key, fn)


def make_client(transport: FakeTransport) -> Client:
    return Client("sk_test", transport=transport, sleep=FakeSleeper(), jitter=lambda: 0.0)


def content_site(
    transport: FakeTransport,
    content: Optional[Callable[[List[str]], Sequence[Mapping[str, Any]]]],
    store: Optional[MemoryStore] = None,
) -> Site:
    return Site(
        make_client(transport),
        store if store is not None else MemoryStore(),
        on_stock=lambda row, qty, ver: None,
        on_product_content=content,
    )


SIMPLE = {"group": "77", "title": "چسب برق", "images": ["https://shop.example.ir/77.jpg"], "weight": 40}
VARIABLE = {
    "group": "120",
    "title": "کلید کولر",
    "categories": [["لوازم برقی", "کلید و پریز"]],
    "dimensions": {"length": 12, "width": 8, "height": 4},
    "variants": [
        {"id": "1201", "title": "سفید", "attributes": {"رنگ": "سفید"}},
        {"id": "1202", "title": "مشکی", "attributes": {"رنگ": "مشکی"}},
    ],
}


class RawProductCommandTests(unittest.TestCase):
    """Layer 2: list_product_commands and post_product_command_result."""

    def test_list_reads_the_route_with_an_optional_state(self) -> None:
        row = {"command": "pcmd_1", "action": "send_content", "rows": ["1201"], "state": "pending",
               "reason": None, "outcome": None, "created_at": "2026-12-20T10:02:11+03:30"}
        t = FakeTransport().queue_ok([row]).queue_ok([])
        c = make_client(t)
        self.assertEqual(c.list_product_commands(), [row])
        c.list_product_commands("pending")
        self.assertEqual((t.requests[0].method, t.requests[0].path), ("GET", "/v1/site/product-commands"))
        self.assertEqual(t.requests[0].query, "")
        self.assertEqual(parse_qs(t.requests[1].query), {"state": ["pending"]})
        self.assertNotIn("Idempotency-Key", t.requests[0].headers)

    def test_post_sends_products_or_reason_with_the_given_key(self) -> None:
        t = FakeTransport().queue_ok({}).queue_ok({}).queue_ok({})
        c = make_client(t)
        c.post_product_command_result("pcmd/1", "done", [{"group": "120", "title": "کلید"}], key="k-done")
        c.post_product_command_result("pcmd_2", "refused", reason="اطلاعات این کالاها در سایت موجود نیست.", key="k-r")
        c.post_product_command_result("pcmd_3", "done", [])
        self.assertEqual(t.requests[0].method, "POST")
        self.assertEqual(t.requests[0].path, "/v1/site/product-commands/pcmd%2F1/result")
        self.assertEqual(t.requests[0].json, {"status": "done", "products": [{"group": "120", "title": "کلید"}]})
        self.assertEqual(t.requests[0].headers["Idempotency-Key"], "k-done")
        self.assertEqual(
            t.requests[1].json, {"status": "refused", "reason": "اطلاعات این کالاها در سایت موجود نیست."}
        )
        self.assertEqual(t.requests[1].headers["Idempotency-Key"], "k-r")
        self.assertEqual(t.requests[2].json, {"status": "done", "products": []})
        self.assertRegex(t.requests[2].headers["Idempotency-Key"], r"^[0-9a-f]{32}$")


class RunProductCommandTests(unittest.TestCase):
    """Layer 3: Site.run_product_command."""

    def test_simple_and_variable_products_are_posted_done(self) -> None:
        t = FakeTransport().queue_ok(done_row("pcmd_a", ["77", "1201", "1202"], ["77", "1201", "1202"]))
        store = LockRecordingStore()
        seen: List[List[str]] = []

        def content(rows: List[str]) -> List[Dict[str, Any]]:
            seen.append(rows)
            return [SIMPLE, VARIABLE]

        site = content_site(t, content, store)
        answer = site.run_product_command(
            {"command": "pcmd_a", "action": "send_content", "rows": ["77", 1201, "1202"], "state": "pending"}
        )
        self.assertEqual(seen, [["77", "1201", "1202"]])
        self.assertEqual(store.locks, ["product_command:pcmd_a"])
        self.assertEqual(len(t.requests), 1)
        req = t.requests[0]
        self.assertEqual((req.method, req.path), ("POST", "/v1/site/product-commands/pcmd_a/result"))
        self.assertEqual(req.json, {"status": "done", "products": [SIMPLE, VARIABLE]})
        self.assertEqual(req.headers["Idempotency-Key"], "pcmd-result-pcmd_a")
        assert answer is not None
        self.assertEqual(answer["state"], "done")
        self.assertEqual(answer["outcome"]["collected"], ["77", "1201", "1202"])

    def test_refusal_posts_refused_with_its_own_key(self) -> None:
        t = FakeTransport().queue_ok({"command": "pcmd_r", "state": "refused", "reason": "x", "outcome": None})

        def content(rows: List[str]) -> List[Dict[str, Any]]:
            raise Refusal("ک" * 320)

        answer = content_site(t, content).run_product_command(
            {"command": "pcmd_r", "action": "send_content", "rows": ["1"]}
        )
        self.assertEqual(t.requests[0].json, {"status": "refused", "reason": "ک" * 300})
        self.assertEqual(t.requests[0].headers["Idempotency-Key"], "pcmd-refused-pcmd_r")
        assert answer is not None
        self.assertEqual(answer["state"], "refused")

    def test_command_closed_is_success_other_errors_raise(self) -> None:
        t = FakeTransport()
        t.responses.extend([err(409, "command_closed"), err(400, "invalid_result")])
        site = content_site(t, lambda rows: [{"group": "1"}])
        self.assertIsNone(site.run_product_command({"command": "pcmd_c", "action": "send_content", "rows": ["1"]}))
        with self.assertRaises(ApiError) as caught:
            site.run_product_command({"command": "pcmd_x", "action": "send_content", "rows": ["1"]})
        self.assertEqual(caught.exception.code, "invalid_result")

    def test_limits_raise_before_any_request(self) -> None:
        t = FakeTransport()
        many = [{"group": str(i)} for i in range(101)]
        with self.assertRaises(ContentLimitError) as caught:
            content_site(t, lambda rows: many).run_product_command({"command": "pcmd_l", "rows": ["1"]})
        self.assertEqual(caught.exception.products, 101)

        variants = [{"id": str(i)} for i in range(501)]
        two = [{"group": "a", "variants": variants[:300]}, {"group": "b", "variants": variants[300:]}]
        with self.assertRaises(ContentLimitError) as caught:
            content_site(t, lambda rows: two).run_product_command({"command": "pcmd_v", "rows": ["1"]})
        self.assertEqual(caught.exception.variants, 501)
        self.assertIsInstance(caught.exception, Seller360Error)
        self.assertEqual(t.requests, [], "nothing sent")

        # Exactly at the limits is allowed.
        t.queue_ok(done_row("pcmd_ok", ["1"], ["1"]))
        at_limit = [{"group": "a", "variants": variants[:500]}]
        answer = content_site(t, lambda rows: at_limit).run_product_command({"command": "pcmd_ok", "rows": ["1"]})
        assert answer is not None
        self.assertEqual(answer["state"], "done")

    def test_without_callback_or_for_another_action_nothing_is_done(self) -> None:
        t = FakeTransport()
        self.assertIsNone(content_site(t, None).run_product_command({"command": "pcmd_n", "rows": ["1"]}))
        called: List[List[str]] = []
        site = content_site(t, lambda rows: called.append(rows) or [])
        self.assertIsNone(site.run_product_command({"command": "pcmd_f", "action": "future_action", "rows": ["1"]}))
        self.assertEqual(called, [])
        self.assertEqual(t.requests, [])


class RecoverProductCommandTests(unittest.TestCase):
    """recover() polls product commands when on_product_content is set."""

    def test_recover_answers_pending_product_commands_and_counts_them(self) -> None:
        asked: List[List[str]] = []

        def responder(req: RecordedRequest) -> TransportResponse:
            if req.path == "/v1/site/stock-notices":
                return ok([], has_more=False)
            if req.path == "/v1/site/product-commands":
                self.assertEqual(parse_qs(req.query), {"state": ["pending"]})
                return ok(
                    [
                        {"command": "pcmd_1", "action": "send_content", "rows": ["1201"], "state": "pending"},
                        {"command": "pcmd_2", "action": "send_content", "rows": ["1202"], "state": "done"},
                        {"command": "pcmd_3", "action": "later_action", "rows": ["1203"], "state": "pending"},
                    ]
                )
            if req.path == "/v1/site/product-commands/pcmd_1/result":
                return ok(done_row("pcmd_1", ["1201"], ["1201"]))
            raise AssertionError(f"unexpected {req.method} {req.path}")

        t = FakeTransport(responder=responder)

        def content(rows: List[str]) -> List[Dict[str, Any]]:
            asked.append(rows)
            return [{"group": "120", "variants": [{"id": "1201"}]}]

        counts = content_site(t, content).recover()
        self.assertEqual(counts, {"stock": 0, "prices": 0, "commands": 0, "product_commands": 1})
        self.assertEqual(asked, [["1201"]])
        paths = [f"{r.method} {r.path}" for r in t.requests]
        self.assertEqual(
            paths,
            [
                "GET /v1/site/stock-notices",
                "GET /v1/site/product-commands",
                "POST /v1/site/product-commands/pcmd_1/result",
            ],
        )

    def test_recover_skips_product_commands_without_the_callback(self) -> None:
        t = FakeTransport().queue_ok([], has_more=False)
        counts = content_site(t, None).recover()
        self.assertEqual(counts["product_commands"], 0)
        self.assertEqual([r.path for r in t.requests], ["/v1/site/stock-notices"])


PAYLOAD: Dict[str, Any] = {
    "product": {
        "title": "کلید کولر نمونه",
        "description": "کلید کولر با بدنه‌ی پلی‌کربنات و قاب فلزی.",
        "brand": "برند نمونه",
        "categories": [["لوازم برقی", "کلید و پریز"]],
        "images": ["https://dkstatic.example/1.jpg"],
        "status": "draft",
    },
    "variants": [
        {"key": "SV-7K2M9Q", "title": "سفید", "sku": "PE1", "barcode": "6260000000011",
         "attributes": {"رنگ": "سفید"}, "image": "", "weight": 120,
         "dimensions": {"length": 12, "width": 8, "height": 4}, "regular_price": 1250000},
        {"key": "SV-8L3N0R", "title": "مشکی", "sku": "PE2", "barcode": "6260000000028",
         "attributes": {"رنگ": "مشکی"}, "image": "", "weight": 120,
         "dimensions": {"length": 12, "width": 8, "height": 4}, "regular_price": None},
    ],
}


def create_command(command: str) -> Dict[str, Any]:
    return {"command": command, "action": "create_product", "rows": [], "state": "pending", "reason": None,
            "outcome": None, "payload": PAYLOAD, "created_at": "2026-12-20T10:05:40+03:30"}


def create_site(
    transport: FakeTransport,
    create: Optional[Callable[[Dict[str, Any], str], Mapping[str, Any]]],
    store: Optional[MemoryStore] = None,
    content: Optional[Callable[[List[str]], Sequence[Mapping[str, Any]]]] = None,
) -> Site:
    return Site(
        make_client(transport),
        store if store is not None else MemoryStore(),
        on_stock=lambda row, qty, ver: None,
        on_product_content=content,
        on_create_product=create,
    )


class CreateProductTests(unittest.TestCase):
    """create_product: raw answer body, run_product_command dispatch and recovery."""

    def test_raw_post_sends_product_and_rows_and_keeps_the_older_shapes(self) -> None:
        t = FakeTransport().queue_ok({}).queue_ok({})
        c = make_client(t)
        product = {"group": "120", "url": "https://shop.example.ir/wp-admin/post.php?post=120"}
        rows = [{"key": "SV-7K2M9Q", "id": "1201"}]
        c.post_product_command_result("pcmd_m", "done", product=product, rows=rows, key="k-made")
        c.post_product_command_result("pcmd_n", "done", None, None, "k-n", product={"group": "7"})
        self.assertEqual(t.requests[0].json, {"status": "done", "product": product, "rows": rows})
        self.assertEqual(t.requests[0].headers["Idempotency-Key"], "k-made")
        self.assertEqual(t.requests[1].json, {"status": "done", "product": {"group": "7"}})

    def test_two_variants_are_made_and_posted_by_key(self) -> None:
        outcome = {"paired": ["1201", "1202"], "held": [], "product": {"group": "120"}}
        t = FakeTransport().queue_ok({**create_command("pcmd_m"), "state": "done", "outcome": outcome})
        store = LockRecordingStore()
        calls: List[Any] = []

        def create(payload: Dict[str, Any], command: str) -> Dict[str, Any]:
            calls.append((payload, command))
            return {
                "product": {"group": 120, "url": "https://shop.example.ir/p/120"},
                "rows": [{"key": v["key"], "id": 1201 + i} for i, v in enumerate(payload["variants"])],
            }

        answer = create_site(t, create, store).run_product_command(create_command("pcmd_m"))
        self.assertEqual(calls, [(PAYLOAD, "pcmd_m")], "the callback receives the payload and the command ID")
        self.assertEqual(store.locks, ["product_command:pcmd_m"])
        req = t.requests[0]
        self.assertEqual((req.method, req.path), ("POST", "/v1/site/product-commands/pcmd_m/result"))
        self.assertEqual(
            req.json,
            {
                "status": "done",
                "product": {"group": "120", "url": "https://shop.example.ir/p/120"},
                "rows": [{"key": "SV-7K2M9Q", "id": "1201"}, {"key": "SV-8L3N0R", "id": "1202"}],
            },
        )
        self.assertEqual(req.headers["Idempotency-Key"], "pcmd-result-pcmd_m")
        assert answer is not None
        self.assertEqual(answer["outcome"]["paired"], ["1201", "1202"])

    def test_a_command_read_again_is_answered_with_the_same_product(self) -> None:
        t = FakeTransport().queue_ok({"state": "done"}).queue_ok({"state": "done"})
        made: Dict[str, Dict[str, Any]] = {}  # command ID -> product, as a shop keeps it on the product.
        creations: List[str] = []

        def create(payload: Dict[str, Any], command: str) -> Dict[str, Any]:
            if command not in made:
                creations.append(command)
                made[command] = {
                    "product": {"group": "300"},
                    "rows": [{"key": v["key"], "id": f"30{i}"} for i, v in enumerate(payload["variants"])],
                }
            return made[command]

        site = create_site(t, create)
        site.run_product_command(create_command("pcmd_i"))
        site.run_product_command(create_command("pcmd_i"))
        self.assertEqual(creations, ["pcmd_i"])
        self.assertEqual(t.requests[0].json, t.requests[1].json)
        self.assertEqual([r.headers["Idempotency-Key"] for r in t.requests], ["pcmd-result-pcmd_i"] * 2)

    def test_refusal_posts_refused_with_its_own_key(self) -> None:
        t = FakeTransport().queue_ok({"state": "refused"})

        def create(payload: Dict[str, Any], command: str) -> Dict[str, Any]:
            raise Refusal("ساخت کالا در این سایت امکان‌پذیر نیست.")

        answer = create_site(t, create).run_product_command(create_command("pcmd_q"))
        self.assertEqual(
            t.requests[0].json, {"status": "refused", "reason": "ساخت کالا در این سایت امکان‌پذیر نیست."}
        )
        self.assertEqual(t.requests[0].headers["Idempotency-Key"], "pcmd-refused-pcmd_q")
        assert answer is not None
        self.assertEqual(answer["state"], "refused")

    def test_command_closed_is_success_and_a_return_without_group_raises(self) -> None:
        t = FakeTransport()
        t.responses.append(err(409, "command_closed"))
        site = create_site(t, lambda payload, command: {"product": {"group": "1"}, "rows": []})
        self.assertIsNone(site.run_product_command(create_command("pcmd_cc")))
        with self.assertRaises(ValueError):
            create_site(t, lambda payload, command: {"rows": []}).run_product_command(create_command("pcmd_bad"))
        self.assertEqual(len(t.requests), 1, "nothing sent for the bad return")

    def test_dispatch_runs_each_callback_only_for_its_action_and_skips_unknown(self) -> None:
        t = FakeTransport()

        def content(rows: List[str]) -> List[Dict[str, Any]]:
            raise AssertionError("not for create_product")

        self.assertIsNone(content_site(t, content).run_product_command(create_command("pcmd_1")))
        created: List[str] = []
        site = create_site(t, lambda payload, command: created.append(command) or {})
        self.assertIsNone(site.run_product_command({"command": "pcmd_2", "action": "send_content", "rows": ["1"]}))
        self.assertIsNone(site.run_product_command({"command": "pcmd_3", "action": "future_action", "rows": []}))
        self.assertEqual(created, [])
        self.assertEqual(t.requests, [])

    def test_recover_runs_both_actions_whose_callbacks_are_set(self) -> None:
        def responder(req: RecordedRequest) -> TransportResponse:
            if req.path == "/v1/site/stock-notices":
                return ok([], has_more=False)
            if req.path == "/v1/site/product-commands":
                return ok(
                    [
                        {"command": "pcmd_1", "action": "send_content", "rows": ["1201"], "state": "pending"},
                        create_command("pcmd_2"),
                        {"command": "pcmd_3", "action": "later_action", "rows": [], "state": "pending"},
                    ]
                )
            if req.path.startswith("/v1/site/product-commands/"):
                return ok({"state": "done"})
            raise AssertionError(f"unexpected {req.method} {req.path}")

        t = FakeTransport(responder=responder)
        site = create_site(
            t, lambda payload, command: {"product": {"group": "9"}, "rows": []},
            content=lambda rows: [{"group": "120"}],
        )
        self.assertEqual(site.recover(), {"stock": 0, "prices": 0, "commands": 0, "product_commands": 2})

        # With only on_create_product, send_content commands are left alone.
        t2 = FakeTransport(responder=responder)
        counts = create_site(t2, lambda payload, command: {"product": {"group": "9"}, "rows": []}).recover()
        self.assertEqual(counts["product_commands"], 1)
        self.assertEqual(
            [r.path for r in t2.requests if r.method == "POST"], ["/v1/site/product-commands/pcmd_2/result"]
        )


if __name__ == "__main__":
    unittest.main()
