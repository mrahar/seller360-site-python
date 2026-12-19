"""Test doubles for code that uses this library: a fake transport and sleeper.

Use them in your own tests so they never touch the network or really sleep::

    transport = FakeTransport()
    transport.queue_ok({"applied": True, "current_version": 3})
    client = Client("test-key", transport=transport, sleep=FakeSleeper())
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Union

from .errors import TransportError
from .transport import TransportResponse


@dataclass
class RecordedRequest:
    """One request seen by :class:`FakeTransport`."""

    method: str
    url: str
    headers: Dict[str, str]
    body: Optional[bytes]
    timeout: float

    @property
    def path(self) -> str:
        """The URL path without host and query."""
        rest = self.url.split("://", 1)[-1]
        path = "/" + rest.split("/", 1)[1] if "/" in rest else "/"
        return path.split("?", 1)[0]

    @property
    def query(self) -> str:
        """The raw query string ('' when none)."""
        return self.url.split("?", 1)[1] if "?" in self.url else ""

    @property
    def json(self) -> Any:
        """The decoded JSON body, or ``None``."""
        return json.loads(self.body.decode("utf-8")) if self.body else None


Responder = Callable[[RecordedRequest], Union[TransportResponse, Exception]]


@dataclass
class FakeTransport:
    """A :class:`~seller360_site.transport.Transport` that answers from a queue.

    Queue answers with :meth:`queue` / :meth:`queue_ok` / :meth:`queue_error`
    / :meth:`queue_failure`, or set ``responder`` to compute each answer.
    Every request is recorded in ``requests``.
    """

    responses: List[Union[TransportResponse, Exception]] = field(default_factory=list)
    requests: List[RecordedRequest] = field(default_factory=list)
    responder: Optional[Responder] = None

    def send(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: Optional[bytes],
        timeout: float,
    ) -> TransportResponse:
        """Record the request and return (or raise) the next queued answer."""
        request = RecordedRequest(method, url, dict(headers), body, timeout)
        self.requests.append(request)
        if self.responder is not None:
            answer = self.responder(request)
        elif self.responses:
            answer = self.responses.pop(0)
        else:
            raise AssertionError(f"FakeTransport: no answer queued for {method} {url}")
        if isinstance(answer, Exception):
            raise answer
        return answer

    def queue(
        self, status: int, payload: Any, headers: Optional[Mapping[str, str]] = None
    ) -> "FakeTransport":
        """Queue an answer with a JSON (or raw bytes) body."""
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        hdrs = {k.lower(): v for k, v in (headers or {}).items()}
        self.responses.append(TransportResponse(status, hdrs, body))
        return self

    def queue_ok(self, data: Any, **extra: Any) -> "FakeTransport":
        """Queue ``{"status": "ok", "data": data, **extra}`` with HTTP 200."""
        return self.queue(200, {"status": "ok", "data": data, **extra})

    def queue_error(
        self,
        status: int,
        code: str,
        message: str = "خطا",
        context: Optional[Dict[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
    ) -> "FakeTransport":
        """Queue an error answer in the API's error shape."""
        error: Dict[str, Any] = {
            "code": code,
            "message": message,
            "doc_url": "https://docs.seller360_site.ir/errors",
            "request_id": "req_test",
        }
        if context is not None:
            error["context"] = context
        return self.queue(status, {"status": "error", "error": error}, headers)

    def queue_failure(self, message: str = "connection refused") -> "FakeTransport":
        """Queue a network failure."""
        self.responses.append(TransportError(message))
        return self


@dataclass
class FakeSleeper:
    """Records requested sleeps instead of sleeping."""

    calls: List[float] = field(default_factory=list)

    def __call__(self, seconds: float) -> None:
        """Record ``seconds`` and return at once."""
        self.calls.append(seconds)
