"""Seller 360 site channel SDK for Python.

Connect a shop's website to Seller 360 (``/v1/site/`` on
``https://api.seller360_site.ir``). Three layers:

* :class:`Client` - authenticated requests with idempotency keys, retries and
  typed errors, plus one method per API operation;
* :class:`Site` - the integration helper: chunked row sync, availability,
  holds, confirmation, webhooks, apply-then-ack, order commands, product
  content requests and recovery;
* stores (:class:`MemoryStore`, :class:`FileStore`, :class:`SQLiteStore`) that
  keep the helper's state on the site.

Server-side only: the site connection key must never reach a browser.
"""

from ._version import USER_AGENT, __version__
from .client import OPERATIONS, Client, new_idempotency_key
from .errors import (
    ApiError,
    AuthenticationError,
    ContentLimitError,
    RateLimitError,
    Refusal,
    Seller360Error,
    ShortError,
    SignatureError,
    TransportError,
)
from .signature import HEADER as SIGNATURE_HEADER
from .signature import compute_signature, verify_signature
from .site import Site, to_site_currency
from .store import FileStore, MemoryStore, SQLiteStore, Store
from .transport import Transport, TransportResponse, UrllibTransport

__all__ = [
    "__version__",
    "USER_AGENT",
    "OPERATIONS",
    "Client",
    "Site",
    "Store",
    "MemoryStore",
    "FileStore",
    "SQLiteStore",
    "Transport",
    "TransportResponse",
    "UrllibTransport",
    "Seller360Error",
    "ApiError",
    "AuthenticationError",
    "ContentLimitError",
    "RateLimitError",
    "ShortError",
    "TransportError",
    "SignatureError",
    "Refusal",
    "SIGNATURE_HEADER",
    "compute_signature",
    "verify_signature",
    "to_site_currency",
    "new_idempotency_key",
]
