"""The HTTP transport: the single place where the library touches the network.

:class:`Transport` is a protocol; :class:`UrllibTransport` implements it with
the standard library. Tests (yours and ours) replace it with
:class:`seller360_site.testing.FakeTransport`.
"""

from __future__ import annotations

import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Dict, Mapping, Optional, Protocol

from .errors import TransportError


@dataclass
class TransportResponse:
    """One raw HTTP answer.

    Attributes:
        status: The HTTP status code.
        headers: Answer headers with lower-case names.
        body: The raw answer body.
    """

    status: int
    headers: Dict[str, str] = field(default_factory=dict)
    body: bytes = b""

    def header(self, name: str) -> Optional[str]:
        """Return a header value by case-insensitive name, or ``None``."""
        return self.headers.get(name.lower())


class Transport(Protocol):
    """Sends one HTTP request and returns the answer.

    An implementation returns a :class:`TransportResponse` for every HTTP
    answer, including 4xx and 5xx, and raises :class:`TransportError` only
    when no answer arrived (connection failure, timeout).
    """

    def send(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: Optional[bytes],
        timeout: float,
    ) -> TransportResponse:
        """Send the request and return the raw answer."""
        ...


class UrllibTransport:
    """A :class:`Transport` built on ``urllib.request`` (no dependencies)."""

    def send(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: Optional[bytes],
        timeout: float,
    ) -> TransportResponse:
        """Send the request with ``urllib`` and return the raw answer."""
        request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as answer:  # noqa: S310 (https URL)
                return TransportResponse(
                    status=answer.status,
                    headers={k.lower(): v for k, v in answer.headers.items()},
                    body=answer.read(),
                )
        except urllib.error.HTTPError as exc:
            try:
                payload = exc.read()
            finally:
                exc.close()
            return TransportResponse(
                status=exc.code,
                headers={k.lower(): v for k, v in (exc.headers or {}).items()},
                body=payload or b"",
            )
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
            raise TransportError(f"{method} {url} failed: {exc}") from exc
