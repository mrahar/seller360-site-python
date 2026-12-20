"""Contract test: every operation of spec/site.yaml maps to a Client method and route."""

from __future__ import annotations

import os
import re
import unittest
from typing import Any, Dict, List, Tuple

from seller360_site import OPERATIONS, Client
from seller360_site.testing import FakeSleeper, FakeTransport
from seller360_site.transport import TransportResponse

SPEC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "spec", "site.yaml")

# Sample arguments for each method, and the values used for path parameters.
ARGS: Dict[str, Tuple[Any, ...]] = {
    "me": (),
    "declare": (["price"], "IRT"),
    "list_rows": ("paired",),
    "put_rows": ([{"id": "1"}],),
    "availability_raw": (["1"],),
    "get_cart": ("c1",),
    "hold_raw": ("c1", "cart", [{"row": "1", "quantity": 1}]),
    "release": ("c1",),
    "confirm_raw": ("c1", {"order": "1001", "lines": [{"row": "1", "quantity": 1}]}),
    "get_order": ("1001",),
    "ship_raw": ("1001", "s1", [{"row": "1", "quantity": 1}]),
    "return_raw": ("1001", "r1", [{"row": "1", "quantity": 1}]),
    "cancel_raw": ("1001",),
    "list_stock_notices": (0,),
    "ack_stock": ("1", 1),
    "disconnect": (),
    "list_prices": (True,),
    "ack_price": ("1", 1),
    "put_order_history": ([{"ref": "1"}],),
    "list_order_commands": (),
    "post_command_result": ("cmd_1", "done"),
    "list_product_commands": (),
    "post_product_command_result": ("cmd_1", "done", []),
}
PATH_VALUES = {"cart": "c1", "ref": "1001", "command": "cmd_1"}


def operations_from_spec() -> List[Tuple[str, str, str]]:
    """Line-based extraction of (operationId, HTTP method, path) from the YAML."""
    found: List[Tuple[str, str, str]] = []
    path = method = ""
    with open(SPEC, encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("webhooks:") or line.startswith("components:"):
                break
            m = re.match(r"^  (/\S+):\s*$", line)
            if m:
                path = m.group(1)
                continue
            m = re.match(r"^    (get|put|post|patch|delete):\s*$", line)
            if m:
                method = m.group(1).upper()
                continue
            m = re.match(r"^\s+operationId:\s*(\S+)\s*$", line)
            if m:
                found.append((m.group(1), method, path))
    return found


class ContractTests(unittest.TestCase):
    """SPEC §3: the operation map matches spec/site.yaml."""

    def test_every_operation_is_mapped(self) -> None:
        ops = operations_from_spec()
        self.assertEqual(len(ops), 23)
        ids = {op for op, _, _ in ops}
        self.assertEqual(ids, set(OPERATIONS))
        for op, name in OPERATIONS.items():
            self.assertTrue(callable(getattr(Client, name, None)), f"{op}: Client.{name} is missing")

    def test_every_method_calls_its_route(self) -> None:
        self.assertEqual(set(ARGS), set(OPERATIONS.values()))
        for op, method, path in operations_from_spec():
            name = OPERATIONS[op]
            transport = FakeTransport(
                responder=lambda req: TransportResponse(200, {}, b'{"status":"ok","data":{}}')
            )
            client = Client("sk_test", transport=transport, sleep=FakeSleeper())
            getattr(client, name)(*ARGS[name])
            req = transport.requests[0]
            expected = re.sub(r"\{(\w+)\}", lambda m: PATH_VALUES[m.group(1)], path)
            self.assertEqual((req.method, req.path), (method, expected), op)
            writes = method in ("POST", "PUT") and path != "/v1/site/availability"
            self.assertEqual("Idempotency-Key" in req.headers, writes, op)


if __name__ == "__main__":
    unittest.main()
