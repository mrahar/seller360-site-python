"""Checkout: hold the cart at checkout, then confirm after payment.

Call ``enter_checkout`` when the buyer opens the checkout page and
``payment_succeeded`` from your payment gateway's callback.
"""

from __future__ import annotations

from typing import Any, Dict, List

from site_setup import make_site

from seller360_site import ShortError

site = make_site()


def enter_checkout(cart_key: str, items: List[Dict[str, Any]]) -> List[str]:
    """Hold the cart's units; return Persian messages for short lines (empty when all is fine)."""
    lines = [{"row": item["row"], "quantity": item["quantity"]} for item in items]
    try:
        answer = site.hold_checkout(cart_key, lines)
    except ShortError as exc:
        # Nothing was held; exc.lines has each line's status.
        return [
            f"«{line['row']}»: فقط {line.get('available') or 0} عدد موجود است."
            for line in exc.lines
            if line.get("why")
        ]
    if answer.get("observe"):
        pass  # observe mode: nothing is held and nothing is refused
    return []


def payment_succeeded(
    cart_key: str, order_number: str, items: List[Dict[str, Any]], total_rials: int
) -> None:
    """Record the payment. Safe to call twice: the key is ``confirm-<order>``."""
    lines = [{"row": i["row"], "quantity": i["quantity"], "unit_price": i["unit_price_rials"]} for i in items]
    answer = site.confirm(cart_key, order_number, lines, {"total": total_rials})
    short = [line for line in answer.get("lines", []) if line.get("short")]
    if short:
        print(f"order {order_number} is short on {[line['row'] for line in short]}")


def order_shipped(order_number: str, shipment_id: str, items: List[Dict[str, Any]]) -> None:
    """Report a shipment made in your shop (key ``ship-<order>-<shipment>``)."""
    site.ship(order_number, shipment_id, [{"row": i["row"], "quantity": i["quantity"]} for i in items])
