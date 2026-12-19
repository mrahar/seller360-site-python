# Changelog

All notable changes to this library are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/), and versions follow
[Semantic Versioning](https://semver.org/).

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
