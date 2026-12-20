"""The integration helper (layer 3): :class:`Site`.

A shop wires a few callbacks (write stock, write a price, change an order's
status, tell about a short order, give a product's content); :class:`Site`
does the rest: chunking, availability, holds, confirmation keys, webhooks
(signature, duplicates, dispatch), versioned apply-then-ack, order commands,
product content requests and recovery.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, TypeVar, Union

from .client import Client, chunked, new_idempotency_key
from .errors import ApiError, ContentLimitError, Refusal
from .signature import DEFAULT_TOLERANCE, verify_signature
from .store import Store

JSON = Dict[str, Any]
T = TypeVar("T")
Line = Mapping[str, Any]

StockCallback = Callable[[str, int, int], None]
PriceCallback = Callable[[str, Dict[str, Any], int], None]
CommandCallback = Callable[[Dict[str, Any]], None]
ShortCallback = Callable[[Dict[str, Any]], None]
ContentCallback = Callable[[List[str]], Sequence[Mapping[str, Any]]]

ROWS_PER_REQUEST = 500
HISTORY_ORDERS_PER_REQUEST = 50
HISTORY_LINES_PER_REQUEST = 500
NOTICES_PER_PAGE = 200
CONTENT_PRODUCTS_PER_ANSWER = 100
CONTENT_VARIANTS_PER_ANSWER = 500
SEND_CONTENT = "send_content"
ROW_COUNTS = ("written", "paired", "conflict", "unpaired", "suggested")

# Rials per one unit of each shop currency.
CURRENCY_DIVISORS: Dict[str, int] = {"IRR": 1, "IRT": 10, "IRHR": 1000, "IRHT": 10000}


def to_site_currency(rials: Optional[int], currency: str) -> Optional[int]:
    """Convert integer rials to the shop's currency, or ``None`` for ``None``.

    IRR ×1, IRT ÷10, IRHR ÷1000, IRHT ÷10000 with integer (floor) division:
    the remainder is dropped, so 12,345 rials is 1,234 toman. API amounts are
    whole rials, so IRT is normally exact.

    Raises:
        ValueError: for an unknown currency.
    """
    if rials is None:
        return None
    try:
        divisor = CURRENCY_DIVISORS[currency.upper()]
    except KeyError:
        raise ValueError(f"unknown currency {currency!r}; expected one of IRR, IRT, IRHR, IRHT") from None
    return int(rials) // divisor


class Site:
    """The integration helper around a :class:`~seller360_site.client.Client`.

    Args:
        client: The low-level client.
        store: Where versions, the last notice id and seen events are kept.
        on_stock: ``(row, quantity, version)``: write the row's stock on the site. Required.
        on_price: ``(row, price, version)``: write the price; ``price`` is
            ``{regular_price, sale_price, sale_from, sale_to}`` in rials
            (``None`` = clear). Use :func:`to_site_currency`.
        on_order_command: ``(command)``: ``command`` is
            ``{command, order, action ("ship"|"cancel"), lines|None}``; change the
            order's status and return, or raise :class:`~seller360_site.errors.Refusal`.
        on_order_short: ``(event)``: the ``site.order_short`` data
            ``{order, lines}``; notify the seller/buyer.
        on_product_content: ``(rows)``: the row ids of a product content
            request; return the products' content (``SiteProductContent``
            dicts: ``group``, ``title``, ``description``, ``brand``,
            ``categories``, ``images``, ``attributes``, ``weight``,
            ``dimensions``, ``url``, ``variants``), or raise
            :class:`~seller360_site.errors.Refusal`. Declare ``content``
            (:meth:`Client.declare`) to receive them.
        availability_ttl: Seconds to cache :meth:`available` answers (0 = off).
        clock: Function returning the unix time (for tests).
    """

    def __init__(
        self,
        client: Client,
        store: Store,
        on_stock: StockCallback,
        on_price: Optional[PriceCallback] = None,
        on_order_command: Optional[CommandCallback] = None,
        on_order_short: Optional[ShortCallback] = None,
        on_product_content: Optional[ContentCallback] = None,
        availability_ttl: float = 0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if on_stock is None:
            raise ValueError("on_stock is required")
        self.client = client
        self.store = store
        self.on_stock = on_stock
        self.on_price = on_price
        self.on_order_command = on_order_command
        self.on_order_short = on_order_short
        self.on_product_content = on_product_content
        self.availability_ttl = availability_ttl
        self._clock = clock
        self._cache: Dict[str, Tuple[float, Optional[int]]] = {}

    # --- Rows and availability ---

    def sync_rows(self, rows: Iterable[Mapping[str, Any]]) -> Dict[str, int]:
        """Register any number of rows in chunks of 500.

        Returns ``{written, paired, conflict, unpaired, suggested}``: ``written``
        summed over the calls; the other counts are the whole site's after the
        last call (the server reports them per site, not per chunk).
        """
        totals = {name: 0 for name in ROW_COUNTS}
        for batch in chunked(rows, ROWS_PER_REQUEST):
            answer = self.client.put_rows(batch) or {}
            for name in ROW_COUNTS:
                value = int(answer.get(name) or 0)
                totals[name] = totals[name] + value if name == "written" else value
        return totals

    def available(self, rows: Iterable[str]) -> Dict[str, Optional[int]]:
        """Return ``row -> units the site may sell``, ``None`` when unknown or unpaired.

        A row with independent stock («موجودی مستقل») also maps to ``None``:
        the site's own stock is authoritative for it.
        """
        wanted = list(dict.fromkeys(str(row) for row in rows))
        result: Dict[str, Optional[int]] = {}
        now = self._clock()
        missing: List[str] = []
        for row in wanted:
            cached = self._cache.get(row) if self.availability_ttl > 0 else None
            if cached is not None and cached[0] > now:
                result[row] = cached[1]
            else:
                missing.append(row)
        for batch in chunked(missing, ROWS_PER_REQUEST):
            for item in self.client.availability_raw(batch) or []:
                row = str(item.get("row"))
                value = item.get("available")
                ok = bool(item.get("known")) and bool(item.get("paired"))
                result[row] = int(value) if ok and value is not None else None
                if self.availability_ttl > 0:
                    self._cache[row] = (now + self.availability_ttl, result[row])
            for row in batch:
                result.setdefault(row, None)
        return {row: result.get(row) for row in wanted}

    # --- Checkout ---

    def hold_cart(self, cart: str, lines: Sequence[Line]) -> JSON:
        """Hold ``lines`` (``[{row, quantity}]``) when they are added to the cart.

        Raises :class:`~seller360_site.errors.ShortError` (``.lines`` has each line's
        status) when a line is short. In observe mode the answer has
        ``observe: True`` and nothing is held.
        """
        return self.client.hold_raw(cart, "cart", _lines(lines))

    def hold_checkout(self, cart: str, lines: Sequence[Line]) -> JSON:
        """Hold ``lines`` when the buyer enters checkout; see :meth:`hold_cart`."""
        return self.client.hold_raw(cart, "checkout", _lines(lines))

    def confirm(
        self,
        cart: str,
        order: str,
        lines: Sequence[Line],
        amounts: Optional[Mapping[str, Any]] = None,
    ) -> JSON:
        """Record the cart's payment as ``order``.

        The idempotency key is ``confirm-<order>``, so a doubled payment
        callback never confirms twice. Lines sold out meanwhile come back with
        ``short: True`` in the answer (and a ``site.order_short`` webhook).
        """
        body: JSON = {"order": str(order), "lines": [dict(line) for line in lines]}
        if amounts is not None:
            body["amounts"] = dict(amounts)
        return self.client.confirm_raw(cart, body, key=f"confirm-{order}")

    def ship(self, order: str, ref: str, lines: Sequence[Line]) -> JSON:
        """Ship units; ``ref`` is your shipment id (key ``ship-<order>-<ref>``)."""
        return self.client.ship_raw(order, ref, _lines(lines), key=f"ship-{order}-{ref}")

    def return_units(self, order: str, ref: str, lines: Sequence[Line]) -> JSON:
        """Return shipped units; ``ref`` is your return id (key ``return-<order>-<ref>``)."""
        return self.client.return_raw(order, ref, _lines(lines), key=f"return-{order}-{ref}")

    def cancel(self, order: str, lines: Optional[Sequence[Line]] = None, key: Optional[str] = None) -> JSON:
        """Cancel unshipped units (all when ``lines`` is ``None``).

        Pass a stable ``key`` (for example your own cancellation id): without
        one a random key is used, so a retried call of yours could cancel twice.
        """
        return self.client.cancel_raw(
            order, None if lines is None else _lines(lines), key=key or new_idempotency_key()
        )

    # --- Webhooks ---

    def handle_webhook(
        self,
        raw_body: Union[bytes, str],
        signature_header: str,
        secret: str,
        tolerance: int = DEFAULT_TOLERANCE,
    ) -> JSON:
        """Verify, deduplicate and dispatch one webhook; return the event.

        Pass the raw request body exactly as received. Answer HTTP 2xx when
        this returns; any exception means the event was not handled (answer
        5xx so it is delivered again; 400 for
        :class:`~seller360_site.errors.SignatureError`).

        The duplicate check, the dispatch and marking the id seen run under
        ``store.lock("event:<id>")``, so two deliveries of the same event at
        once dispatch it only once. The id is marked seen only after the
        dispatch succeeded, so a failed handler is retried on the next delivery.
        """
        verify_signature(raw_body, signature_header, secret, tolerance=tolerance, now=self._clock())
        text = raw_body.decode("utf-8") if isinstance(raw_body, (bytes, bytearray)) else raw_body
        event = json.loads(text)
        if not isinstance(event, dict):
            raise ValueError("webhook body is not a JSON object")
        event_id = str(event.get("id") or "")
        if not event_id:
            self._dispatch(event)
            return event

        def handle() -> None:
            if self.store.seen(event_id):
                return
            self._dispatch(event)
            self.store.mark_seen(event_id)

        self._locked("event:" + event_id, handle)
        return event

    def _dispatch(self, event: Mapping[str, Any]) -> None:
        """Call the handler for the event's type."""
        raw_data = event.get("data")
        data: JSON = raw_data if isinstance(raw_data, dict) else {}
        kind = event.get("type")
        if kind == "site.stock":
            self.apply_stock(data)
        elif kind == "site.price":
            self.apply_price(data)
        elif kind == "site.order_command":
            self.run_command(data)
        elif kind == "site.order_short":
            if self.on_order_short is not None:
                self.on_order_short(data)
        # site.ping and unknown types: nothing to do (forward compatible).

    def _locked(self, key: str, fn: Callable[[], T]) -> T:
        """Run ``fn`` under ``store.lock(key)``, raising its error only after the lock is released.

        A transactional store (:class:`~seller360_site.store.SQLiteStore`, a
        database store of your own) rolls back what ``fn`` wrote when ``fn``
        raises. The values written here record work already done on the shop
        (an applied version, a command whose callback ran), so they must stay:
        the error is carried out of the lock, which then commits, and raised
        afterwards.
        """
        failure: List[BaseException] = []

        def guarded() -> Optional[T]:
            try:
                return fn()
            except Exception as exc:  # noqa: BLE001 - raised again below
                failure.append(exc)
                return None

        result = self.store.lock(key, guarded)
        if failure:
            raise failure[0]
        return result  # type: ignore[return-value]

    def apply_stock(self, notice: Mapping[str, Any]) -> bool:
        """Apply one stock notice ``{row, version, quantity, notice_id}`` and acknowledge it.

        Under ``store.lock("stock:<row>")`` it calls ``on_stock`` only for a
        version newer than the stored one, then acknowledges (also a stale one,
        which is harmless). Returns whether ``on_stock`` was called.

        It does not move ``last_notice``: only :meth:`recover` does, after it
        applied a notice it read in order. A webhook may arrive while an
        earlier notice was lost; moving the cursor past it would make
        :meth:`recover` skip the lost one.
        """
        row = str(notice["row"])
        version = int(notice["version"])
        quantity = int(notice["quantity"])
        key = "stock:" + row

        def apply() -> bool:
            current = self.store.get(key)
            if current is not None and version <= current:
                return False
            self.on_stock(row, quantity, version)
            self.store.set(key, version)
            return True

        applied = self.store.lock(key, apply)
        self.client.ack_stock(row, version)
        return applied

    def _advance_last_notice(self, notice_id: int) -> None:
        """Raise ``last_notice`` to ``notice_id`` if it is larger."""

        def advance() -> None:
            current = self.store.get("last_notice")
            if current is None or notice_id > current:
                self.store.set("last_notice", notice_id)

        self.store.lock("last_notice", advance)

    def apply_price(self, data: Mapping[str, Any]) -> bool:
        """Apply one price ``{row, version, regular_price, sale_price, sale_from, sale_to}`` and acknowledge it.

        Same pattern as :meth:`apply_stock` with ``price:<row>``. Without an
        ``on_price`` callback nothing is applied or acknowledged. Returns
        whether ``on_price`` was called.
        """
        if self.on_price is None:
            return False
        on_price = self.on_price
        row = str(data["row"])
        version = int(data["version"])
        price = {
            "regular_price": data.get("regular_price"),
            "sale_price": data.get("sale_price"),
            "sale_from": data.get("sale_from"),
            "sale_to": data.get("sale_to"),
        }
        key = "price:" + row

        def apply() -> bool:
            current = self.store.get(key)
            if current is not None and version <= current:
                return False
            on_price(row, price, version)
            self.store.set(key, version)
            return True

        applied = self.store.lock(key, apply)
        self.client.ack_price(row, version)
        return applied

    def run_command(self, data: Mapping[str, Any]) -> Optional[str]:
        """Carry out one order command ``{command, order, action, lines}``.

        Calls ``on_order_command``; on :class:`~seller360_site.errors.Refusal` reports
        ``refused`` with its reason. Otherwise ships (``lines`` given, or every
        line's remaining units when ``None``; ref ``cmd-<command>``) or cancels,
        then reports ``done``. A ``command_closed`` answer counts as success.

        The whole command runs under ``store.lock("command:<command>")``. Once
        the callback returned, ``command_done:<command>`` is stored; a later
        run (webhook retry or :meth:`recover`) after a failed report skips the
        callback and only finishes the reports, with the same idempotency keys
        (``cmd-ship-<command>``, ``cmd-cancel-<command>``,
        ``cmd-result-<status>-<command>``).

        Returns ``"done"``, ``"refused"``, or ``None`` without ``on_order_command``.
        """
        if self.on_order_command is None:
            return None
        command = str(data["command"])
        order = str(data["order"])
        action = str(data.get("action") or "")
        raw_lines = data.get("lines")
        lines = [dict(line) for line in raw_lines] if raw_lines else None
        on_order_command = self.on_order_command
        done_key = "command_done:" + command

        def run() -> str:
            if self.store.get(done_key) is None:
                try:
                    on_order_command({"command": command, "order": order, "action": action, "lines": lines})
                except Refusal as refusal:
                    self._post_result(command, "refused", refusal.reason)
                    return "refused"
                self.store.set(done_key, 1)
            if action == "ship":
                to_ship = lines if lines is not None else self._remaining(order)
                if to_ship:
                    self.client.ship_raw(order, f"cmd-{command}", to_ship, key=f"cmd-ship-{command}")
            elif action == "cancel":
                self.client.cancel_raw(order, lines, key=f"cmd-cancel-{command}")
            self._post_result(command, "done")
            return "done"

        return self._locked("command:" + command, run)

    def _remaining(self, order: str) -> List[JSON]:
        """Each order line's units not yet shipped or cancelled (> 0)."""
        detail = self.client.get_order(order) or {}
        out: List[JSON] = []
        for line in detail.get("lines") or []:
            left = (
                int(line.get("quantity") or 0)
                - int(line.get("shipped") or 0)
                - int(line.get("cancelled") or 0)
            )
            if left > 0:
                out.append({"row": str(line["row"]), "quantity": left})
        return out

    def _post_result(self, command: str, status: str, reason: Optional[str] = None) -> None:
        """Post a command result (key ``cmd-result-<status>-<command>``); ``command_closed`` is success."""
        try:
            self.client.post_command_result(command, status, reason, key=f"cmd-result-{status}-{command}")
        except ApiError as exc:
            if exc.code != "command_closed":
                raise

    # --- Product commands ---

    def run_product_command(self, data: Mapping[str, Any]) -> Optional[JSON]:
        """Answer one product command (an item of :meth:`Client.list_product_commands`).

        Under ``store.lock("product_command:<command>")``, calls
        ``on_product_content`` with the command's ``rows`` and posts ``done``
        with the returned products (key ``pcmd-result-<command>``); a
        :class:`~seller360_site.errors.Refusal` posts ``refused`` with its
        reason (key ``pcmd-refused-<command>``). Before sending, only the hard
        limits are checked: more than 100 products or 500 variants raises
        :class:`~seller360_site.errors.ContentLimitError` and nothing is sent
        (the API does not allow splitting an answer). A ``command_closed``
        answer counts as success.

        There are no product command webhooks: :meth:`recover` polls for them.

        Returns the server's command row (with ``outcome`` after ``done``), or
        ``None`` when the command was already closed, without
        ``on_product_content``, or for an action other than ``send_content``.
        """
        if self.on_product_content is None or not _is_send_content(data):
            return None
        on_product_content = self.on_product_content
        command = str(data["command"])
        rows = [str(row) for row in data.get("rows") or []]

        def run() -> Optional[JSON]:
            try:
                products = [dict(p) for p in on_product_content(list(rows)) or []]
            except Refusal as refusal:
                return self._post_product_result(
                    command, "refused", reason=refusal.reason, key=f"pcmd-refused-{command}"
                )
            _check_content_limits(products)
            return self._post_product_result(command, "done", products=products, key=f"pcmd-result-{command}")

        return self._locked("product_command:" + command, run)

    def _post_product_result(
        self,
        command: str,
        status: str,
        products: Optional[List[JSON]] = None,
        reason: Optional[str] = None,
        key: Optional[str] = None,
    ) -> Optional[JSON]:
        """Post a product command answer; ``command_closed`` is success (``None``)."""
        try:
            return self.client.post_product_command_result(command, status, products, reason, key=key)
        except ApiError as exc:
            if exc.code != "command_closed":
                raise
            return None

    # --- Recovery ---

    def recover(self) -> Dict[str, int]:
        """Catch up on everything a missed webhook would have delivered (run from cron).

        * stock: pages ``list_stock_notices`` after ``last_notice`` until
          ``has_more`` is false, applying each notice; ``last_notice`` moves
          to each notice's id once it is applied (only here, never from a
          webhook), so a failure resumes at the first notice not applied;
        * prices (with ``on_price``): reads **all** pages of pending prices first,
          then applies each (acknowledging shrinks the list, so paging while
          acknowledging would skip rows);
        * commands (with ``on_order_command``): runs each pending command;
        * product commands (with ``on_product_content``): answers each pending
          product command (they have no webhook; this is how they arrive).

        Returns the counts ``{stock, prices, commands, product_commands}``.
        """
        counts = {"stock": 0, "prices": 0, "commands": 0, "product_commands": 0}

        after = int(self.store.get("last_notice") or 0)
        while True:
            page = self.client.list_stock_notices(after=after, limit=NOTICES_PER_PAGE)
            notices = page.get("data") or []
            for notice in notices:
                self.apply_stock(notice)
                counts["stock"] += 1
                notice_id = int(notice.get("notice_id") or 0)
                if notice_id > after:
                    after = notice_id
                    self._advance_last_notice(notice_id)
            if not page.get("has_more") or not notices:
                break

        if self.on_price is not None:
            prices: List[JSON] = []
            number = 1
            while True:
                answer = self.client.list_prices(pending=True, page=number)
                items = answer.get("data") or []
                prices.extend(items)
                total_pages = int((answer.get("pager") or {}).get("total_pages") or 1)
                if not items or number >= total_pages:
                    break
                number += 1
            for price in prices:
                self.apply_price(price)
                counts["prices"] += 1

        if self.on_order_command is not None:
            for command in self.client.list_order_commands() or []:
                if command.get("state", "pending") != "pending":
                    continue
                self.run_command(command)
                counts["commands"] += 1

        if self.on_product_content is not None:
            for command in self.client.list_product_commands("pending") or []:
                if command.get("state", "pending") != "pending" or not _is_send_content(command):
                    continue
                self.run_product_command(command)
                counts["product_commands"] += 1

        return counts

    # --- Order history ---

    def push_order_history(self, orders: Iterable[Mapping[str, Any]]) -> JSON:
        """Import any number of past orders in requests of ≤ 50 orders and ≤ 500 lines.

        Returns ``{"orders": [per-order results], "counts": {result: total}}``.
        An order with more than 500 lines is sent alone (the API marks it invalid).
        """
        merged: JSON = {"orders": [], "counts": {}}
        batch: List[JSON] = []
        lines_in_batch = 0

        def flush() -> None:
            answer = self.client.put_order_history(batch) or {}
            merged["orders"].extend(answer.get("orders") or [])
            for name, value in (answer.get("counts") or {}).items():
                merged["counts"][name] = merged["counts"].get(name, 0) + int(value or 0)

        for order in orders:
            size = len(order.get("lines") or [])
            if batch and (
                len(batch) >= HISTORY_ORDERS_PER_REQUEST or lines_in_batch + size > HISTORY_LINES_PER_REQUEST
            ):
                flush()
                batch, lines_in_batch = [], 0
            batch.append(dict(order))
            lines_in_batch += size
        if batch:
            flush()
        return merged


def _is_send_content(command: Mapping[str, Any]) -> bool:
    """Whether a product command asks for content (``send_content``, also when ``action`` is absent)."""
    return command.get("action", SEND_CONTENT) == SEND_CONTENT


def _check_content_limits(products: Sequence[Mapping[str, Any]]) -> None:
    """Raise :class:`ContentLimitError` when products are over 100 or variants over 500."""
    # A product without variants is one variant (its own row), as the server counts it.
    variants = sum(len(p.get("variants") or []) or 1 for p in products)
    count = len(products)
    advice = "The API does not allow splitting it: refuse the request or send fewer products."
    if count > CONTENT_PRODUCTS_PER_ANSWER:
        raise ContentLimitError(
            f"A product content answer holds at most {CONTENT_PRODUCTS_PER_ANSWER} products; "
            f"this one has {count}. {advice}",
            count,
            variants,
        )
    if variants > CONTENT_VARIANTS_PER_ANSWER:
        raise ContentLimitError(
            f"A product content answer holds at most {CONTENT_VARIANTS_PER_ANSWER} variants; "
            f"this one has {variants}. {advice}",
            count,
            variants,
        )


def _lines(lines: Sequence[Line]) -> List[JSON]:
    """Normalize ``[{row, quantity}]`` lines (row as text, quantity as int)."""
    return [{**dict(line), "row": str(line["row"]), "quantity": int(line["quantity"])} for line in lines]
