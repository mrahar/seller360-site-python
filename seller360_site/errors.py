"""Exceptions raised by the Seller 360 site SDK.

Every exception derives from :class:`Seller360Error`. API answers with
``{"status": "error", ...}`` become :class:`ApiError` (or one of its
subclasses); network failures and non-JSON answers become
:class:`TransportError`.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional


class Seller360Error(Exception):
    """Base class of every error raised by this library."""


class TransportError(Seller360Error):
    """A network failure, a timeout or a non-JSON answer (after all retries)."""


class ApiError(Seller360Error):
    """An error answer from the Seller 360 API.

    Attributes:
        code: The machine-readable error code (for example ``invalid_lines``).
        message: The formal Persian message exactly as the server sent it.
        status: The HTTP status code.
        request_id: The server's request id; quote it when asking for support.
        doc_url: The documentation URL of the error.
        detail: An optional extra explanation.
        context: Optional structured details (for example ``lines`` in ``short``).
    """

    def __init__(
        self,
        code: str,
        message: str,
        status: int,
        request_id: Optional[str] = None,
        doc_url: Optional[str] = None,
        detail: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message
        self.status = status
        self.request_id = request_id
        self.doc_url = doc_url
        self.detail = detail
        self.context: Dict[str, Any] = context or {}

    def __str__(self) -> str:
        rid = f", request_id={self.request_id}" if self.request_id else ""
        return f"[{self.status} {self.code}{rid}] {self.message}"


class AuthenticationError(ApiError):
    """The key is missing, invalid or not allowed here (HTTP 401 or 403)."""


class RateLimitError(ApiError):
    """HTTP 429 still returned after every retry.

    Attributes:
        retry_after: Seconds the server asked to wait, when it said so.
    """

    def __init__(self, *args: Any, retry_after: Optional[float] = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.retry_after = retry_after


class ShortError(ApiError):
    """A hold was refused because a line is short (code ``short``).

    Attributes:
        lines: Each line's status from ``context.lines`` (``row``, ``quantity``,
            ``available``, ``why``). Nothing was held.
    """

    @property
    def lines(self) -> List[Dict[str, Any]]:
        """Each line's status, as sent in ``context.lines``."""
        lines = self.context.get("lines")
        return list(lines) if isinstance(lines, list) else []


class SignatureError(Seller360Error):
    """A webhook whose ``S360-Signature`` header does not verify."""


class ContentLimitError(Seller360Error):
    """A product content answer is over the API's limits; raised before anything is sent.

    One answer holds at most 100 products and 500 variants, and the API does
    not allow splitting it into several calls: refuse the request
    (:class:`Refusal`) or answer with fewer products.

    Attributes:
        products: Products in the answer.
        variants: Variants in the answer, summed over the products.
    """

    def __init__(self, message: str, products: int, variants: int) -> None:
        super().__init__(message)
        self.products = products
        self.variants = variants


class Refusal(Exception):
    """Raised by an ``on_order_command``, ``on_product_content`` or ``on_create_product`` callback to refuse a request.

    The reason is a formal Persian sentence shown to the seller in the panel;
    it is cut to 300 characters (the API's limit).
    """

    MAX_LENGTH = 300

    def __init__(self, reason: str) -> None:
        reason = (reason or "").strip()[: self.MAX_LENGTH]
        super().__init__(reason)
        self.reason = reason
