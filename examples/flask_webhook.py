"""A minimal Flask webhook endpoint for Seller 360.

Run: ``S360_SITE_KEY=... S360_WEBHOOK_SECRET=... flask --app flask_webhook run``
and set ``https://your-shop/seller360/webhook`` as the webhook URL in the panel.
"""

from __future__ import annotations

from typing import Tuple

from flask import Flask, request  # pip install flask (only for this example)
from site_setup import WEBHOOK_SECRET, make_site

from seller360_site import SignatureError

app = Flask(__name__)
site = make_site()


@app.post("/seller360/webhook")
def seller360_webhook() -> Tuple[str, int]:
    """Verify and handle one webhook; 2xx only when it was handled."""
    raw = request.get_data()  # the raw body: never request.json, the signature covers the bytes
    try:
        site.handle_webhook(raw, request.headers.get("S360-Signature", ""), WEBHOOK_SECRET)
    except SignatureError:
        return "bad signature", 400
    except Exception:  # noqa: BLE001
        app.logger.exception("seller360 webhook failed")
        return "error", 500  # Seller 360 delivers it again later
    return "ok", 200
