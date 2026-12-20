"""The core client (layer 1) and one method per API operation (layer 2).

:meth:`Client.request` handles the key, idempotency keys, retries with
backoff, ``Retry-After``, answer unwrapping and errors. The other methods map
one-to-one onto the operations of ``spec/site.yaml`` (see :data:`OPERATIONS`).
"""

from __future__ import annotations

import json
import random
import time
import urllib.parse
import uuid
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Union, cast

from ._version import USER_AGENT
from .errors import (
    ApiError,
    AuthenticationError,
    RateLimitError,
    ShortError,
    TransportError,
)
from .transport import Transport, TransportResponse, UrllibTransport

JSON = Dict[str, Any]
Line = Mapping[str, Any]
QueryValue = Union[str, int, bool, None]

DEFAULT_BASE_URL = "https://api.seller360_site.ir"
RETRY_STATUSES = frozenset({429, 502, 503, 504})
MAX_RETRY_AFTER = 60.0
MAX_ROWS = 500

# operationId in spec/site.yaml -> Client method name (SPEC §3).
OPERATIONS: Dict[str, str] = {
    "getSiteMe": "me",
    "putSiteMe": "declare",
    "listSiteRows": "list_rows",
    "putSiteRows": "put_rows",
    "siteAvailability": "availability_raw",
    "getSiteCart": "get_cart",
    "holdSiteCart": "hold_raw",
    "releaseSiteCart": "release",
    "confirmSiteCart": "confirm_raw",
    "getSiteOrder": "get_order",
    "shipSiteOrder": "ship_raw",
    "returnSiteOrder": "return_raw",
    "cancelSiteOrder": "cancel_raw",
    "listSiteStockNotices": "list_stock_notices",
    "ackSiteStockNotice": "ack_stock",
    "disconnectSite": "disconnect",
    "listSitePrices": "list_prices",
    "ackSitePrice": "ack_price",
    "putSiteOrderHistory": "put_order_history",
    "listSiteOrderCommands": "list_order_commands",
    "postSiteOrderCommandResult": "post_command_result",
    "listSiteProductCommands": "list_product_commands",
    "postSiteProductCommandResult": "post_product_command_result",
}


def _segment(value: Any) -> str:
    """Percent-encode one URL path segment (``/`` included)."""
    return urllib.parse.quote(str(value), safe="")


def new_idempotency_key() -> str:
    """Return a fresh random idempotency key (UUID4 hex, 32 characters)."""
    return uuid.uuid4().hex


class Client:
    """Low-level client of the site channel API (``/v1/site/``).

    Args:
        key: The site connection key («کلید اتصال سایت»). Server-side only:
            never send it to a browser.
        base_url: API host, default ``https://api.seller360_site.ir``.
        timeout: Seconds per HTTP attempt (default 15).
        max_retries: Retries after the first attempt on network errors and
            HTTP 429/502/503/504 (default 3).
        transport: The :class:`~seller360_site.transport.Transport` to use
            (default :class:`~seller360_site.transport.UrllibTransport`).
        sleep: Function used to wait between retries (tests pass a fake).
        jitter: Function returning the extra random wait added to backoff
            (default up to 0.25 s).
    """

    def __init__(
        self,
        key: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 15.0,
        max_retries: int = 3,
        transport: Optional[Transport] = None,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Optional[Callable[[], float]] = None,
    ) -> None:
        if not key:
            raise ValueError("a site connection key is required")
        self.key = key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self.transport: Transport = transport if transport is not None else UrllibTransport()
        self._sleep = sleep
        self._jitter = jitter if jitter is not None else (lambda: random.uniform(0.0, 0.25))  # noqa: S311

    def __repr__(self) -> str:
        return f"Client(base_url={self.base_url!r}, key=***)"

    # --- Core request ---

    def request(
        self,
        method: str,
        path: str,
        query: Optional[Mapping[str, QueryValue]] = None,
        body: Optional[Any] = None,
        idempotency_key: Optional[str] = None,
    ) -> Any:
        """Send one API request and return its unwrapped answer.

        Every ``POST``/``PUT`` except ``POST /v1/site/availability`` carries an
        ``Idempotency-Key`` (generated once when not given, and reused for every
        retry of this call). Network errors and HTTP 429/502/503/504 are retried
        up to ``max_retries`` times.

        Returns:
            ``data`` of the answer; when the answer also carries ``has_more`` or
            ``pager``, a dict ``{"data": ..., "has_more"/"pager": ...}``.

        Raises:
            ApiError: (or a subclass) for an error answer.
            TransportError: for a network failure or a non-JSON answer.
        """
        method = method.upper()
        url = self.base_url + path
        if query:
            pairs = [(k, _query_value(v)) for k, v in query.items() if v is not None]
            if pairs:
                url += "?" + urllib.parse.urlencode(pairs)
        headers = {
            "Authorization": "Bearer " + self.key,
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        payload: Optional[bytes] = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if method in ("POST", "PUT") and path != "/v1/site/availability":
            headers["Idempotency-Key"] = idempotency_key or new_idempotency_key()

        attempt = 0
        while True:
            try:
                answer = self.transport.send(method, url, headers, payload, self.timeout)
            except TransportError:
                if attempt >= self.max_retries:
                    raise
                self._sleep(self._backoff(attempt))
                attempt += 1
                continue
            # A 409 with Retry-After is ``idempotency_in_progress``: the same key still runs.
            busy = answer.status == 409 and _retry_after(answer) is not None
            if (answer.status in RETRY_STATUSES or busy) and attempt < self.max_retries:
                wait = _retry_after(answer) if answer.status == 429 or busy else None
                self._sleep(wait if wait is not None else self._backoff(attempt))
                attempt += 1
                continue
            return _unwrap(answer, method, path)

    def _backoff(self, attempt: int) -> float:
        """Seconds to wait before retry number ``attempt + 1`` (0.5, 1, 2, ... + jitter)."""
        return 0.5 * float(1 << attempt) + float(self._jitter())

    def _obj(self, *args: Any, **kwargs: Any) -> JSON:
        """Call :meth:`request` for an operation whose ``data`` is an object."""
        return cast(JSON, self.request(*args, **kwargs))

    def _list(self, *args: Any, **kwargs: Any) -> List[JSON]:
        """Call :meth:`request` for an operation whose ``data`` is a list."""
        return cast(List[JSON], self.request(*args, **kwargs))

    # --- Site ---

    def me(self) -> JSON:
        """Retrieve the site, its hold settings, observe mode and counts (``GET /v1/site/me``)."""
        return self._obj("GET", "/v1/site/me")

    def declare(self, accepts: Sequence[str], currency: Optional[str] = None) -> JSON:
        """Declare what the site applies (``PUT /v1/site/me``).

        ``accepts`` holds ``price``, ``order_command``, ``content`` (the site
        answers product content requests) and/or ``product_command`` (it makes
        draft products on request); both arrive by :meth:`list_product_commands`.

        ``currency`` is IRR, IRT, IRHR or IRHT; omit it to keep the previous one,
        pass ``""`` to clear it.
        """
        body: JSON = {"accepts": list(accepts)}
        if currency is not None:
            body["currency"] = currency
        return self._obj("PUT", "/v1/site/me", body=body)

    def disconnect(self) -> JSON:
        """Disconnect the site; the key stops working afterwards (``POST /v1/site/disconnect``)."""
        return self._obj("POST", "/v1/site/disconnect", body={})

    # --- Rows ---

    def list_rows(
        self,
        status: Optional[str] = None,
        page: Optional[int] = None,
        size: Optional[int] = None,
    ) -> JSON:
        """List registered rows (``GET /v1/site/rows``).

        Args:
            status: ``"paired"`` or ``"unpaired"`` to filter.
            page: Page number (1-based).
            size: Rows per page (1 to 500).

        Returns:
            ``{"data": [rows], "pager": {...}}``.
        """
        answer = self.request("GET", "/v1/site/rows", query={"status": status, "page": page, "size": size})
        return _with_key(answer, "pager", {})

    def put_rows(self, rows: Sequence[Mapping[str, Any]]) -> JSON:
        """Register or update up to 500 rows (``PUT /v1/site/rows``).

        Returns the counts ``{written, paired, conflict, unpaired, suggested}``.
        Use :meth:`seller360_site.Site.sync_rows` for more than 500.
        """
        rows = list(rows)
        if len(rows) > MAX_ROWS:
            raise ValueError(f"put_rows accepts at most {MAX_ROWS} rows; use Site.sync_rows")
        return self._obj("PUT", "/v1/site/rows", body={"rows": rows})

    def availability_raw(self, rows: Sequence[str]) -> List[JSON]:
        """Get the site's sellable allocation of up to 500 rows (``POST /v1/site/availability``).

        Returns a list of ``{row, known, paired, available[, independent]}``.
        This read needs no idempotency key.
        """
        return self._list("POST", "/v1/site/availability", body={"rows": [str(r) for r in rows]})

    # --- Carts ---

    def get_cart(self, cart: str) -> JSON:
        """Retrieve a cart's holds (``GET /v1/site/carts/{cart}``)."""
        return self._obj("GET", f"/v1/site/carts/{_segment(cart)}")

    def hold_raw(self, cart: str, stage: str, lines: Sequence[Line], key: Optional[str] = None) -> JSON:
        """Hold a cart's units at ``stage`` ``"cart"`` or ``"checkout"`` (``POST .../hold``).

        Raises :class:`~seller360_site.errors.ShortError` when a line is short.
        """
        body = {"stage": stage, "lines": [dict(line) for line in lines]}
        return self._obj("POST", f"/v1/site/carts/{_segment(cart)}/hold", body=body, idempotency_key=key)

    def release(self, cart: str, rows: Optional[Sequence[str]] = None, key: Optional[str] = None) -> JSON:
        """Release some rows' holds, or all of the cart when ``rows`` is ``None`` (``POST .../release``)."""
        body: JSON = {} if rows is None else {"rows": [str(r) for r in rows]}
        return self._obj("POST", f"/v1/site/carts/{_segment(cart)}/release", body=body, idempotency_key=key)

    def confirm_raw(self, cart: str, body: Mapping[str, Any], key: Optional[str] = None) -> JSON:
        """Record a cart's payment with ``{order, lines, amounts}`` (``POST .../confirm``)."""
        return self._obj(
            "POST", f"/v1/site/carts/{_segment(cart)}/confirm", body=dict(body), idempotency_key=key
        )

    # --- Orders ---

    def get_order(self, ref: str) -> JSON:
        """Retrieve an order with each line's shipped, cancelled, returned and short (``GET /v1/site/orders/{ref}``)."""
        return self._obj("GET", f"/v1/site/orders/{_segment(ref)}")

    def ship_raw(self, order: str, ref: str, lines: Sequence[Line], key: Optional[str] = None) -> JSON:
        """Ship units of ``order``; ``ref`` is the site's shipment id (``POST .../ship``)."""
        body = {"ref": ref, "lines": [dict(line) for line in lines]}
        return self._obj("POST", f"/v1/site/orders/{_segment(order)}/ship", body=body, idempotency_key=key)

    def return_raw(self, order: str, ref: str, lines: Sequence[Line], key: Optional[str] = None) -> JSON:
        """Return shipped units of ``order``; ``ref`` is the site's return id (``POST .../return``)."""
        body = {"ref": ref, "lines": [dict(line) for line in lines]}
        return self._obj("POST", f"/v1/site/orders/{_segment(order)}/return", body=body, idempotency_key=key)

    def cancel_raw(
        self, order: str, lines: Optional[Sequence[Line]] = None, key: Optional[str] = None
    ) -> JSON:
        """Cancel unshipped units; all of them when ``lines`` is ``None`` (``POST .../cancel``)."""
        body: JSON = {} if lines is None else {"lines": [dict(line) for line in lines]}
        return self._obj("POST", f"/v1/site/orders/{_segment(order)}/cancel", body=body, idempotency_key=key)

    # --- Stock notices ---

    def list_stock_notices(self, after: int = 0, limit: Optional[int] = None) -> JSON:
        """List stock notices after notice id ``after`` (``GET /v1/site/stock-notices``).

        Returns ``{"data": [notices], "has_more": bool}``.
        """
        answer = self.request("GET", "/v1/site/stock-notices", query={"after": int(after), "limit": limit})
        return _with_key(answer, "has_more", False)

    def ack_stock(self, row: str, version: int) -> JSON:
        """Acknowledge that the site applied ``version`` of ``row``'s stock (``POST .../stock-notices/ack``)."""
        return self._obj(
            "POST", "/v1/site/stock-notices/ack", body={"row": str(row), "version": int(version)}
        )

    # --- Prices ---

    def list_prices(
        self, pending: Optional[Union[bool, int, str]] = None, page: Optional[int] = None
    ) -> JSON:
        """List announced prices; ``pending=True`` for unacknowledged ones (``GET /v1/site/prices``).

        Returns ``{"data": [prices], "pager": {...}}``.
        """
        flag: Optional[str] = None
        if pending is not None:
            flag = "1" if pending in (True, 1, "1") else "0"
        answer = self.request("GET", "/v1/site/prices", query={"pending": flag, "page": page})
        return _with_key(answer, "pager", {})

    def ack_price(self, row: str, version: int) -> JSON:
        """Acknowledge that the site applied ``version`` of ``row``'s price (``POST /v1/site/prices/ack``)."""
        return self._obj("POST", "/v1/site/prices/ack", body={"row": str(row), "version": int(version)})

    # --- Order history ---

    def put_order_history(self, orders: Sequence[Mapping[str, Any]]) -> JSON:
        """Import up to 50 past orders (≤ 500 lines) for display (``PUT /v1/site/order-history``).

        Use :meth:`seller360_site.Site.push_order_history` for any number of orders.
        """
        return self._obj("PUT", "/v1/site/order-history", body={"orders": [dict(o) for o in orders]})

    # --- Order commands ---

    def list_order_commands(self, state: Optional[str] = None) -> List[JSON]:
        """List order commands; the API lists ``pending`` ones (``GET /v1/site/order-commands``)."""
        return self._list("GET", "/v1/site/order-commands", query={"state": state})

    def post_command_result(
        self, command: str, status: str, reason: Optional[str] = None, key: Optional[str] = None
    ) -> JSON:
        """Report a command's result, ``"done"`` or ``"refused"`` with a Persian reason (``POST .../result``)."""
        body: JSON = {"status": status}
        if reason is not None:
            body["reason"] = reason
        return self._obj(
            "POST", f"/v1/site/order-commands/{_segment(command)}/result", body=body, idempotency_key=key
        )

    # --- Product commands ---

    def list_product_commands(self, state: Optional[str] = None) -> List[JSON]:
        """List product commands not answered yet (``GET /v1/site/product-commands``).

        Oldest first. Two actions: ``send_content`` (the full content of the
        products of the command's ``rows``; for a site that declared
        ``content``) and ``create_product`` (make one draft product from
        ``payload``; for a site that declared ``product_command``, only while
        observe mode is off and editing the site from Seller 360 is on).
        There is no webhook, so poll (see :meth:`seller360_site.Site.recover`).
        ``state`` is ``pending`` (the only value; the server's default).
        """
        return self._list("GET", "/v1/site/product-commands", query={"state": state})

    def post_product_command_result(
        self,
        command: str,
        status: str,
        products: Optional[Sequence[Mapping[str, Any]]] = None,
        reason: Optional[str] = None,
        key: Optional[str] = None,
        *,
        product: Optional[Mapping[str, Any]] = None,
        rows: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> JSON:
        """Answer a product command (``POST /v1/site/product-commands/{command}/result``).

        For ``send_content`` with ``"done"``, pass ``products``
        (``SiteProductContent``: ``group``, ``title``, ``description``,
        ``brand``, ``categories``, ``images``, ``attributes``, ``weight``,
        ``dimensions``, ``url``, ``variants``); at most 100 products and 500
        variants. For ``create_product`` with ``"done"``, pass ``product``
        (``{group, url}``: the made product) and ``rows`` (``[{key, id}]``:
        the row made for each variant ``key``). With ``"refused"``, pass the
        formal Persian ``reason``. Sending the same answer again with the same
        key returns the same result. Returns the command row with ``outcome``
        (``collected``, ``missing``, ``dropped``; for ``create_product``:
        ``paired``, ``held``, ``product``).
        """
        body: JSON = {"status": status}
        if products is not None:
            body["products"] = [dict(p) for p in products]
        if product is not None:
            body["product"] = dict(product)
        if rows is not None:
            body["rows"] = [dict(r) for r in rows]
        if reason is not None:
            body["reason"] = reason
        return self._obj(
            "POST", f"/v1/site/product-commands/{_segment(command)}/result", body=body, idempotency_key=key
        )


# --- Answer helpers ---


def _query_value(value: QueryValue) -> str:
    """Render one query value (booleans as ``1``/``0``)."""
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value)


def _retry_after(answer: TransportResponse) -> Optional[float]:
    """Seconds from a ``Retry-After`` header (capped at 60), or ``None``."""
    raw = answer.header("Retry-After")
    if raw is None:
        return None
    try:
        seconds = float(raw.strip())
    except ValueError:
        return None
    return max(0.0, min(seconds, MAX_RETRY_AFTER))


def _with_key(answer: Any, key: str, default: Any) -> JSON:
    """Make sure a list answer is the ``{"data": ..., key: ...}`` shape."""
    if isinstance(answer, dict) and "data" in answer and key in answer:
        return answer
    if isinstance(answer, dict) and "data" in answer:
        return {**answer, key: default}
    return {"data": answer, key: default}


def _unwrap(answer: TransportResponse, method: str, path: str) -> Any:
    """Turn a raw answer into data, or raise the matching error."""
    try:
        doc = json.loads(answer.body.decode("utf-8")) if answer.body else None
    except (ValueError, UnicodeDecodeError) as exc:
        raise TransportError(f"{method} {path}: non-JSON answer (HTTP {answer.status})") from exc
    if not isinstance(doc, dict):
        raise TransportError(f"{method} {path}: unexpected answer (HTTP {answer.status})")

    if doc.get("status") == "error" or answer.status >= 400:
        raise _error(doc, answer)

    extras = {k: doc[k] for k in ("has_more", "pager") if k in doc}
    if extras:
        return {"data": doc.get("data"), **extras}
    return doc.get("data")


def _error(doc: JSON, answer: TransportResponse) -> ApiError:
    """Build the :class:`ApiError` subclass for an error answer."""
    raw = doc.get("error")
    err: JSON = raw if isinstance(raw, dict) else {}
    code = str(err.get("code") or f"http_{answer.status}")
    kwargs: Dict[str, Any] = dict(
        code=code,
        message=str(err.get("message") or ""),
        status=answer.status,
        request_id=err.get("request_id"),
        doc_url=err.get("doc_url"),
        detail=err.get("detail"),
        context=err.get("context") if isinstance(err.get("context"), dict) else None,
    )
    if code == "short":
        return ShortError(**kwargs)
    if answer.status in (401, 403):
        return AuthenticationError(**kwargs)
    if answer.status == 429:
        return RateLimitError(**kwargs, retry_after=_retry_after(answer))
    return ApiError(**kwargs)


def chunked(items: Iterable[Any], size: int) -> Iterable[List[Any]]:
    """Yield lists of at most ``size`` items from any iterable."""
    batch: List[Any] = []
    for item in items:
        batch.append(item)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch
