"""A Django webhook view for Seller 360.

Add to urls.py: ``path("seller360/webhook", seller360_webhook)``.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from site_setup import make_site

from seller360_site import SignatureError

log = logging.getLogger(__name__)
site = make_site()


@csrf_exempt  # the signature replaces CSRF protection for this endpoint
@require_POST
def seller360_webhook(request: HttpRequest) -> HttpResponse:
    """Verify and handle one webhook; 2xx only when it was handled."""
    raw = request.body  # the raw bytes, exactly as received
    try:
        site.handle_webhook(raw, request.headers.get("S360-Signature", ""), settings.S360_WEBHOOK_SECRET)
    except SignatureError:
        return HttpResponse("bad signature", status=400)
    except Exception:  # noqa: BLE001
        log.exception("seller360 webhook failed")
        return HttpResponse("error", status=500)
    return HttpResponse("ok")
