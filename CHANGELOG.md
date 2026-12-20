# Changelog

All notable changes to this library are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/), and versions follow
[Semantic Versioning](https://semver.org/).

## [0.2.0] - 2026-12-20

### Added

- Product content requests (`send_content`): `Client.list_product_commands()`
  and `Client.post_product_command_result()` for the new contract operations
  `listSiteProductCommands` and `postSiteProductCommandResult`.
- `Site` callback `on_product_content(rows)` and `Site.run_product_command()`:
  under `lock("product_command:<id>")` it posts `done` (key
  `pcmd-result-<id>`) or, on `Refusal`, `refused` (key `pcmd-refused-<id>`);
  `command_closed` counts as success.
- `ContentLimitError`, raised before sending an answer over 100 products or
  500 variants (the API does not allow splitting one).
- `recover()` answers pending product commands (there is no webhook for them)
  and reports `product_commands` in its counts.
- `declare()` accepts `content`; `spec/site.yaml` updated to the new contract.
- Draft products made on request (`create_product`): `declare()` accepts
  `product_command`; `Site` keyword argument `on_create_product(payload,
  command)`, which must be idempotent per command, returns `{"product":
  {"group", "url"}, "rows": [{"key", "id"}]}` or raises `Refusal`.
  `run_product_command()` dispatches by `action` (unknown actions are skipped)
  and posts with the same keys (`pcmd-result-<id>`, `pcmd-refused-<id>`);
  `recover()` runs both actions when their callbacks are set.
  `Client.post_product_command_result()` takes keyword arguments `product`
  and `rows` for the `create_product` answer.

## [0.1.1] - 2026-12-19

### Fixed

- Recovery no longer skips a lost stock notice: only `recover()` moves
  `last_notice` (to each notice it read and applied in order); a notice
  applied from a webhook leaves it alone.
- An order command whose callback succeeded but whose report failed no longer
  calls `on_order_command` again: the command runs under
  `store.lock("command:<id>")`, `command_done:<id>` is stored after the
  callback, and a retry only finishes the reports with the same keys. The
  result is posted with the key `cmd-result-<status>-<command>`.
- Site locks commit what they recorded even when a later step fails, so a
  transactional store (`SQLiteStore`) no longer rolls back an applied version
  or a finished command callback.
- `SQLiteStore.lock` rolls the transaction back when `COMMIT` fails, so the
  next lock does not fail inside a transaction left open.
- `FileStore` syncs its temporary state file before renaming it over
  `state.json`.
- `handle_webhook` checks for a duplicate, dispatches and marks the event seen
  under `store.lock("event:<id>")`, so two deliveries of the same event at
  once dispatch it only once.

## [0.1.0] - 2026-12-19

### Added

- `Client`: bearer key, `Idempotency-Key` on every write (generated once and
  reused on retries; none on `POST /v1/site/availability`), retries with
  backoff on network errors and HTTP 429/502/503/504, `Retry-After` (capped at
  60 s), typed errors (`ApiError`, `AuthenticationError`, `RateLimitError`,
  `ShortError`, `TransportError`).
- One method per operation of the site channel API (21 operations of
  `spec/site.yaml`, API version 1.0.0).
- `Site` integration helper: chunked `sync_rows`, `available` with an optional
  cache, `hold_cart` / `hold_checkout`, `confirm` (key `confirm-<order>`),
  `ship` / `return_units` / `cancel`, `handle_webhook` (signature, duplicates,
  dispatch), `apply_stock` / `apply_price` (apply-then-ack by version),
  `run_command`, `recover` and `push_order_history`.
- Webhook signatures with secret rotation (`verify_signature`).
- Stores: `MemoryStore`, `FileStore` (`fcntl.flock`), `SQLiteStore`
  (`BEGIN IMMEDIATE`), and the `Store` base class for your own database.
- `seller360_site.testing`: `FakeTransport` and `FakeSleeper` for your tests.
