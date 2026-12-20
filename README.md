<div dir="rtl">

این کتابخانه‌ی پایتون سایت فروشگاهی شما را به‌عنوان یک کانال فروش به سلر ۳۶۰ وصل می‌کند: موجودی، رزرو سبد خرید، سفارش‌ها، قیمت‌ها و فرمان‌های سفارش. بیشتر کار اتصال (کلید تکرار، تلاش مجدد، امضای وب‌هوک، نسخه‌ها، تایید دریافت و بازیابی) را خود کتابخانه انجام می‌دهد و شما فقط چند تابع فروشگاه خود را به آن می‌دهید. راهنمای کامل فارسی در [docs.seller360_site.ir/site](https://docs.seller360_site.ir/site/) است.

</div>

# seller360-site (Python)

The Python SDK of the **Seller 360 site channel API** (`/v1/site/` on
`https://api.seller360_site.ir`). Python 3.9+, standard library only, fully typed.

* **Layer 1 – `Client`**: bearer key, idempotency keys, retries with backoff,
  `Retry-After`, typed errors.
* **Layer 2 – the full API**: one method per operation of
  [`spec/site.yaml`](spec/site.yaml) (the contract and the source of truth).
* **Layer 3 – `Site`**: wire a few callbacks to your shop; the helper handles
  chunking, holds, confirmation keys, webhooks (signature, duplicates,
  dispatch), versioned apply-then-ack, order commands and recovery.

> **Server-side only.** The site connection key («کلید اتصال سایت») and the
> webhook secret must never reach a browser, a mobile app or a public
> repository. Keep them in environment variables or your server's settings,
> and call this library only from your backend.

## Install

```bash
pip install git+https://github.com/mrahar/seller360-site-python
```

Pin a version with `@v0.2.0` at the end of the URL. There are no runtime
dependencies.

## Quick start

```python
import os
from seller360_site import Client

client = Client(os.environ["S360_SITE_KEY"])

me = client.me()
print(me["name"], "observe mode:", me["observe"])

# Tell Seller 360 what your site applies (and your shop's currency).
client.declare(["price", "order_command", "content"], currency="IRT")

# Sellable units of some rows (the site's allocation, not total stock).
print(client.availability_raw(["1201", "1202"]))
```

Money is always **integer rials**. Errors raise `ApiError` with the server's
formal Persian `message`, `code`, `status`, `request_id`, `context` and
`detail`; subclasses are `AuthenticationError` (401/403), `RateLimitError`
(429 after retries, `.retry_after`) and `ShortError` (`code == "short"`,
`.lines`). Network failures and non-JSON answers raise `TransportError`.
A product content answer over the API's limits raises `ContentLimitError`
before anything is sent.

Every `POST`/`PUT` (except availability) carries an `Idempotency-Key`; when
you do not pass one, a random key is generated once and reused for every
retry of that call. Network errors and HTTP 429/502/503/504 are retried up to
`max_retries` (default 3) with 0.5 s, 1 s, 2 s backoff (+ jitter), or the
server's `Retry-After` (capped at 60 s). A 409 with `Retry-After`
(`idempotency_in_progress`: the same key is still running) waits and repeats
the same key; any other 409 is not retried.

```python
Client(key, base_url="https://api.seller360_site.ir", timeout=15, max_retries=3, transport=None)
```

## The `Site` helper

```python
import os
from seller360_site import Client, FileStore, Refusal, Site, to_site_currency

def on_stock(row, quantity, version):          # required
    shop.set_stock(row, quantity)

def on_price(row, price, version):             # optional; amounts in rials, None = clear
    shop.set_price(
        row,
        regular=to_site_currency(price["regular_price"], "IRT"),
        sale=to_site_currency(price["sale_price"], "IRT"),
        sale_from=price["sale_from"],
        sale_to=price["sale_to"],
    )

def on_order_command(command):                 # optional
    # command = {"command", "order", "action": "ship" | "cancel", "lines": [...] | None}
    if shop.is_cancelled(command["order"]):
        raise Refusal("این سفارش پیش‌تر در سایت لغو شده است.")   # formal Persian, ≤ 300 chars
    shop.set_status(command["order"], command["action"])

def on_order_short(event):                     # optional; {"order", "lines"}
    shop.notify_short(event["order"], event["lines"])

def on_product_content(rows):                  # optional; see "Product content requests"
    return shop.product_content(rows)

site = Site(
    Client(os.environ["S360_SITE_KEY"]),
    FileStore("/var/lib/myshop/seller360"),
    on_stock=on_stock,
    on_price=on_price,
    on_order_command=on_order_command,
    on_order_short=on_order_short,
    on_product_content=on_product_content,
)
```

What it does for you:

| Method | Behaviour |
|---|---|
| `sync_rows(rows)` | Any iterable of rows, sent in chunks of 500; returns `{written, paired, conflict, unpaired, suggested}`: `written` summed over the calls, the other four for the whole site after the last call. |
| `available(rows)` | `{row: int or None}` (`None` = unknown, unpaired or independent stock); chunks of 500; optional cache with `availability_ttl=` seconds. |
| `hold_cart(cart, lines)` / `hold_checkout(cart, lines)` | `lines = [{"row", "quantity"}]`. Raises `ShortError` (with `.lines`) when a line is short. In observe mode the answer has `observe: True`. |
| `confirm(cart, order, lines, amounts)` | Key `confirm-<order>`: a doubled payment callback never confirms twice. Short lines come back with `short: True`. |
| `ship(order, ref, lines)` / `return_units(order, ref, lines)` | Keys `ship-<order>-<ref>` / `return-<order>-<ref>`; `ref` is your shipment/return id. |
| `cancel(order, lines=None, key=None)` | Pass a stable `key` (your own cancellation id). Without one a random key is used, so if *your* code retries the call after a lost answer the cancellation could be sent twice. |
| `handle_webhook(raw_body, signature_header, secret)` | Verifies the signature (`SignatureError`); under `store.lock("event:<id>")` skips an event id already seen (so two deliveries at once dispatch once), dispatches `site.stock`, `site.price`, `site.order_command`, `site.order_short`; ignores `site.ping` and unknown types; marks the id seen only after the dispatch succeeded. Returns the event. |
| `apply_stock(notice)` / `apply_price(data)` | Under a store lock, calls your callback only for a version newer than the one stored, then acknowledges (also stale versions, which is harmless). It does not move `last_notice`; only `recover()` does. |
| `run_command(data)` | Calls `on_order_command`; on `Refusal` reports `refused`; otherwise ships (`lines`, or all remaining units with ref `cmd-<command>`) or cancels, then reports `done`. Runs under `store.lock("command:<id>")` and stores `command_done:<id>` once your callback returned, so a retry after a failed report finishes the reports without calling your callback again. |
| `run_product_command(data)` | Dispatches by `action`; unknown actions are skipped. Under `store.lock("product_command:<id>")`: calls `on_product_content` with the rows (`send_content`; checks the limits of 100 products and 500 variants) or `on_create_product` with the payload and command ID (`create_product`), posts `done` (key `pcmd-result-<id>`) or `refused` on `Refusal` (key `pcmd-refused-<id>`). Returns the server's answer with `outcome`. |
| `recover()` | For cron: missed stock notices, all pending prices (read every page first, then apply), pending order commands, pending product commands of the actions whose callbacks are set. Returns `{stock, prices, commands, product_commands}`. |
| `push_order_history(orders)` | Past orders in requests of ≤ 50 orders and ≤ 500 lines; merged results. |

`to_site_currency(rials, currency)` converts rials to IRR (×1), IRT (÷10),
IRHR (÷1000) or IRHT (÷10000) with integer floor division: the remainder is
dropped (12,345 rials → 1,234 toman).

## Webhooks

Pass the **raw request body** exactly as received: the signature covers the
bytes, so a re-serialized JSON object will not verify. Answer 2xx only when
`handle_webhook` returned; answer 400 for `SignatureError` and 5xx for any
other error so Seller 360 delivers the event again.

### Flask

```python
from flask import Flask, request
from seller360_site import SignatureError

app = Flask(__name__)

@app.post("/seller360/webhook")
def seller360_webhook():
    raw = request.get_data()                       # raw bytes, not request.json
    try:
        site.handle_webhook(raw, request.headers.get("S360-Signature", ""), os.environ["S360_WEBHOOK_SECRET"])
    except SignatureError:
        return "bad signature", 400
    except Exception:
        app.logger.exception("seller360 webhook failed")
        return "error", 500
    return "ok", 200
```

### Django

```python
from django.conf import settings
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from seller360_site import SignatureError

@csrf_exempt
@require_POST
def seller360_webhook(request):
    raw = request.body                             # raw bytes, exactly as received
    try:
        site.handle_webhook(raw, request.headers.get("S360-Signature", ""), settings.S360_WEBHOOK_SECRET)
    except SignatureError:
        return HttpResponse("bad signature", status=400)
    except Exception:
        return HttpResponse("error", status=500)
    return HttpResponse("ok")
```

You can also verify a signature on its own with
`seller360_site.verify_signature(raw_body, header, secret, tolerance=300)`. Both
`v1` values are accepted during a secret rotation.

## Recovery (cron)

Webhooks can be missed (downtime, deploys). Run `recover()` every few minutes:

```python
# recover.py — */5 * * * * python /srv/myshop/recover.py
counts = site.recover()
print(counts)   # {"stock": 3, "prices": 0, "commands": 1, "product_commands": 0}
```

It continues after `last_notice` in the store, so it is cheap when there is
nothing to do. Only `recover()` moves `last_notice`, to each notice it read
and applied in order; a notice applied from a webhook does not move it, so a
lost earlier notice is still fetched (re-reading one already applied is
harmless: its version is stale, so it is only acknowledged again).

## Product content requests

In the panel the seller can ask for the full content of some of the site's
products («درخواست دریافت اطلاعات»). Declare `content` to receive these
requests. There is no webhook for them: `recover()` polls
`GET /v1/site/product-commands` and answers each pending one, so the cron
above is all you need.

```python
from seller360_site import Refusal

def on_product_content(rows):
    # rows: the requested row ids. Return one dict per product.
    if not shop.catalogue_available():
        raise Refusal("اطلاعات کالاها در حال حاضر در دسترس نیست.")
    return [
        # A simple product: "group" is the row's own id; no variants.
        {"group": "77", "title": "چسب برق", "brand": "برند نمونه",
         "images": ["https://shop.example.ir/77.jpg"], "weight": 40,
         "url": "https://shop.example.ir/product/77"},
        # A variable product: "group" is the product id, each variant a row.
        {"group": "120", "title": "کلید کولر", "categories": [["لوازم برقی", "کلید و پریز"]],
         "dimensions": {"length": 12, "width": 8, "height": 4},
         "variants": [
             {"id": "1201", "title": "کلید کولر سفید", "sku": "PE1", "attributes": {"رنگ": "سفید"}},
             {"id": "1202", "title": "کلید کولر مشکی", "sku": "PE2", "attributes": {"رنگ": "مشکی"}},
         ]},
    ]

site = Site(client, store, on_stock=on_stock, on_product_content=on_product_content)
client.declare(["price", "order_command", "content"])
```

One answer holds at most 100 products and 500 variants (and 30 images per
product), and the API does not allow splitting it: over the limits,
`run_product_command()` raises `ContentLimitError` before sending anything;
refuse such a request instead. The answer's `outcome` lists the rows
`collected`, the rows `missing`, and the fields `dropped` per row.

## Creating products from Seller 360

The seller can move a product from Seller 360 to the site («انتقال کالا»): the
site makes it as a **draft** (never published), one variant per item of
`payload["variants"]`. Declare `product_command` to receive these requests;
they arrive only while observe mode is off and editing the site from Seller
360 («ویرایش سایت از سلر ۳۶۰») is on, and they do not expire. Like content
requests they have no webhook: `recover()` polls for them.

```python
from seller360_site import Refusal, to_site_currency

def on_create_product(payload, command):
    # IDEMPOTENT PER COMMAND: a request read again after a lost answer must be
    # answered with the product already made for it, never a second product.
    existing = shop.find_product_by_meta("s360_command", command)
    if existing:
        return existing.answer()

    if not shop.can_create_products():
        raise Refusal("ساخت کالا در این سایت امکان‌پذیر نیست.")
    p = payload["product"]
    product = shop.create_draft(
        title=p["title"], description=p["description"], brand=p["brand"],
        categories=p["categories"],          # paths, top down
        images=p["images"],                  # full URLs, the first is the main one
        meta={"s360_command": command},      # keep the command ID on what you make
    )
    rows = []
    for v in payload["variants"]:
        variant = product.add_variant(
            title=v["title"], sku=v["sku"], barcode=v["barcode"], attributes=v["attributes"],
            image=v["image"], weight=v["weight"], dimensions=v["dimensions"],
            price=to_site_currency(v["regular_price"], "IRT"),  # rials -> shop currency; None stays None
        )
        rows.append({"key": v["key"], "id": variant.id})        # key: the Seller 360 variant code (SV)
    return {"product": {"group": product.id, "url": product.edit_url}, "rows": rows}

site = Site(client, store, on_stock=on_stock, on_create_product=on_create_product)
client.declare(["price", "order_command", "content", "product_command"])
```

**The callback must be idempotent per `command`.** Keep the command ID on the
product you make (a meta field, a column) and look it up first: if the answer
was lost and the same request is read again, return the product already made.
The helper runs the callback under `store.lock("product_command:<id>")` and
answers with key `pcmd-result-<id>` (`refused`: `pcmd-refused-<id>`), so two
runs at once do not overlap and the same answer gives the same result.

Return `{"product": {"group", "url"}, "rows": [{"key", "id"}]}`: `group` is
the made product's ID (the group of its rows), `url` its address (a draft's
edit page), and one row per variant `key`. Seller 360 pairs each row with its
variant; the answer's `outcome` lists `paired` rows, `held` rows (their
variant was paired with another row meanwhile, left for the seller) and the
`product`. A `key` that was not asked for is ignored. `regular_price` is in
rials (or `None`): convert it with `to_site_currency`. The raw call is
`client.post_product_command_result(command, "done", product=..., rows=..., key=...)`.

## Checkout: hold and confirm

```python
from seller360_site import ShortError

# When the buyer enters checkout:
try:
    answer = site.hold_checkout(cart_key, [{"row": "1201", "quantity": 2}])
except ShortError as exc:
    for line in exc.lines:                         # nothing was held
        print(line["row"], line["why"], line["available"])

# From the payment gateway callback (safe to run twice):
answer = site.confirm(
    cart_key, "1001",
    [{"row": "1201", "quantity": 2, "unit_price": 12500000}],
    {"total": 25100000, "shipping_total": 100000, "payment_method": "zarinpal"},
)
short = [line for line in answer["lines"] if line.get("short")]

# When you ship in your shop:
site.ship("1001", "ship-1001-1", [{"row": "1201", "quantity": 2}])
```

## Stores

The helper keeps a little state on your site: the last applied version of
each row's stock and price, the last stock notice id, seen webhook ids, and a
lock so two processes never apply the same row at once.

* `MemoryStore()` – one process only (tests, scripts).
* `FileStore(directory)` – a JSON file plus `fcntl.flock` lock files (Linux/macOS).
* `SQLiteStore(path)` – an SQLite file; `BEGIN IMMEDIATE` is the lock. If the
  `COMMIT` fails (for example `database is locked`), the transaction is rolled
  back before the error is raised.

`FileStore` writes its state to a temporary file in the same directory, syncs
it and renames it over `state.json`, so a crash never leaves a half-written
state. Its `flock` locks are released by the operating system when a process
dies, so a lock is never stale.

### Writing your own store

Subclass `Store` and implement three methods on your shop's database. `lock`
must allow a different key to be locked inside it (the webhook lock
`event:<id>` holds `stock:<row>`, `price:<row>` or `command:<id>` inside it); `seen`
and `mark_seen` have defaults built on `get`/`set` (keys `event:<id>`, value =
unix time; delete such keys older than 7 days now and then, or override them).

```python
from seller360_site import Store

class MySQLStore(Store):
    def __init__(self, conn):
        self.conn = conn   # table s360_state (k VARCHAR(191) PRIMARY KEY, v BIGINT)

    def get(self, key):
        with self.conn.cursor() as cur:
            cur.execute("SELECT v FROM s360_state WHERE k = %s", (key,))
            row = cur.fetchone()
            return None if row is None else int(row[0])

    def set(self, key, value):
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO s360_state (k, v) VALUES (%s, %s) ON DUPLICATE KEY UPDATE v = VALUES(v)",
                (key, int(value)),
            )

    def lock(self, key, fn):
        # Mutual exclusion across processes for the duration of fn; return fn's result.
        with self.conn.cursor() as cur:
            cur.execute("SELECT GET_LOCK(%s, 30)", ("s360:" + key,))
            try:
                return fn()
            finally:
                cur.execute("SELECT RELEASE_LOCK(%s)", ("s360:" + key,))
```

The helper nests locks only on different keys: `event:<id>` (a webhook) may
hold `stock:<row>`, `price:<row>` or `command:<id>` inside it, and the stores
lock their own state file separately. MySQL 5.7+ allows several `GET_LOCK`
names at once in one session. Inside `fn` it calls `get`, `set`, your callback
and the API.

## The full API

Every operation of `spec/site.yaml` has a method (`seller360_site.OPERATIONS` maps
operationId to method name):

`me()`, `declare(accepts, currency=None)`, `list_rows(status=None, page=None, size=None)`,
`put_rows(rows)`, `availability_raw(rows)`, `get_cart(cart)`,
`hold_raw(cart, stage, lines, key=None)`, `release(cart, rows=None, key=None)`,
`confirm_raw(cart, body, key=None)`, `get_order(ref)`,
`ship_raw(order, ref, lines, key=None)`, `return_raw(order, ref, lines, key=None)`,
`cancel_raw(order, lines=None, key=None)`, `list_stock_notices(after=0, limit=None)` →
`{"data", "has_more"}`, `ack_stock(row, version)`, `disconnect()`,
`list_prices(pending=None, page=None)` → `{"data", "pager"}`, `ack_price(row, version)`,
`put_order_history(orders)`, `list_order_commands(state=None)`,
`post_command_result(command, status, reason=None)`, `list_product_commands(state=None)`,
`post_product_command_result(command, status, products=None, reason=None, key=None)`.

`client.request(method, path, query=None, body=None, idempotency_key=None)` is
available for anything else.

## Testing your integration

`seller360_site.testing` has a `FakeTransport` and a `FakeSleeper`, so your tests
never touch the network or really sleep:

```python
from seller360_site import Client, MemoryStore, Site
from seller360_site.testing import FakeSleeper, FakeTransport

transport = FakeTransport().queue_ok({"applied": True, "current_version": 3})
site = Site(Client("test", transport=transport, sleep=FakeSleeper()), MemoryStore(), on_stock=my_on_stock)
site.apply_stock({"row": "1201", "version": 3, "quantity": 4, "notice_id": 77})
assert transport.requests[0].path == "/v1/site/stock-notices/ack"
```

Run this library's own tests with `python -m unittest discover -s tests`.

## Examples

See [`examples/`](examples/): `site_setup.py` (callbacks), `flask_webhook.py`,
`django_webhook.py`, `recover_cron.py` and `checkout.py`.

## License

MIT © Seller 360
