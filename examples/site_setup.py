"""Shared setup for the examples: one Site wired to (placeholder) shop functions.

Replace the ``shop_*`` functions with your shop's own code. The key and the
webhook secret come from the environment; never put them in code or send them
to a browser.
"""

from __future__ import annotations

import os
from typing import Any, Dict

from seller360_site import Client, FileStore, Refusal, Site, to_site_currency

SHOP_CURRENCY = "IRT"  # the currency you declared with client.declare(...)
WEBHOOK_SECRET = os.environ.get("S360_WEBHOOK_SECRET", "")


def shop_set_stock(row: str, quantity: int) -> None:
    """Write a product/variation's stock in your shop (placeholder)."""
    print(f"stock of {row} -> {quantity}")


def shop_set_price(row: str, regular: Any, sale: Any, sale_from: Any, sale_to: Any) -> None:
    """Write a product/variation's prices in your shop (placeholder)."""
    print(f"price of {row} -> {regular} / {sale} ({sale_from} .. {sale_to})")


def on_stock(row: str, quantity: int, version: int) -> None:
    """Seller 360 announced a new stock for ``row``."""
    shop_set_stock(row, quantity)


def on_price(row: str, price: Dict[str, Any], version: int) -> None:
    """Seller 360 announced a new price for ``row`` (amounts in rials)."""
    shop_set_price(
        row,
        to_site_currency(price["regular_price"], SHOP_CURRENCY),
        to_site_currency(price["sale_price"], SHOP_CURRENCY),
        price["sale_from"],
        price["sale_to"],
    )


def on_order_command(command: Dict[str, Any]) -> None:
    """The seller pressed Shipped or Cancel in the panel; change the order's status."""
    order_is_cancelled = False  # look the order up in your shop
    if command["action"] == "ship" and order_is_cancelled:
        raise Refusal("این سفارش پیش‌تر در سایت لغو شده است.")
    print(f"order {command['order']}: {command['action']}")


def on_order_short(event: Dict[str, Any]) -> None:
    """A paid order is short of stock; tell the seller and the buyer."""
    print(f"order {event['order']} is short: {event['lines']}")


def make_site() -> Site:
    """Build the Site used by every example."""
    client = Client(os.environ["S360_SITE_KEY"])
    store = FileStore(os.environ.get("S360_STATE_DIR", "/var/lib/myshop/seller360"))
    return Site(
        client,
        store,
        on_stock=on_stock,
        on_price=on_price,
        on_order_command=on_order_command,
        on_order_short=on_order_short,
    )
