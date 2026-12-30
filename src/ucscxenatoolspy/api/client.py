"""HTTP client for UCSC Xena API."""

from __future__ import annotations

import time
from typing import Any

import httpx

_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})


def _is_retryable_error(exc: Exception) -> bool:
    """Return True only for transient network or HTTP errors."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response is not None and exc.response.status_code in _RETRYABLE_STATUS_CODES
    return isinstance(
        exc,
        (
            httpx.TimeoutException,
            httpx.ConnectError,
            httpx.RemoteProtocolError,
            httpx.NetworkError,
        ),
    )


class XenaClient:
    """HTTP client for UCSC Xena data hubs.

    Mirrors R's .xena_post() function. Sends Datalog queries to
    the {host}/data/ endpoint.

    Args:
        timeout: Request read timeout in seconds, or an explicit ``httpx.Timeout``.
        max_retries: Maximum retry attempts for transient failures.
        verify: SSL certificate verification. Default False to match
            R package behavior. Set True for production use.
        connect_timeout: TCP/TLS connect timeout in seconds when ``timeout`` is a float.
        backoff_factor: Exponential backoff base delay in seconds between retries.

    Example:
        >>> client = XenaClient()
        >>> result = client.post("https://tcga.xenahubs.net", "(+ 1 2)")
    """

    def __init__(
        self,
        timeout: float | httpx.Timeout = 30.0,
        max_retries: int = 3,
        verify: bool = False,
        connect_timeout: float = 10.0,
        backoff_factor: float = 0.5,
    ):
        if max_retries < 1:
            raise ValueError("max_retries must be >= 1")
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        self.backoff_factor = backoff_factor
        self.max_retries = max_retries
        self.verify = verify
        if isinstance(timeout, httpx.Timeout):
            resolved_timeout = timeout
        else:
            read_timeout = float(timeout)
            resolved_timeout = httpx.Timeout(
                connect=min(float(connect_timeout), read_timeout),
                read=read_timeout,
                write=min(15.0, read_timeout),
                pool=min(10.0, read_timeout),
            )
        self._client = httpx.Client(
            verify=verify,
            timeout=resolved_timeout,
            follow_redirects=True,
        )

    def post(self, host: str, query: str) -> Any:
        """POST a Datalog query to {host}/data/.

        Args:
            host: Xena host URL (e.g. "https://tcga.xenahubs.net").
            query: Datalog query string.

        Returns:
            Parsed JSON response.

        Raises:
            RuntimeError: If a non-retryable error occurs or all retry attempts fail.
        """
        url = f"{host}/data/"

        for attempt in range(1, self.max_retries + 1):
            try:
                # Must send with empty Content-Type header, otherwise
                # Ring's wrap-params middleware consumes the body.
                # This matches httr::POST() behavior with raw string body.
                resp = self._client.post(
                    url,
                    content=query,
                    headers={"Content-Type": ""},
                )
                resp.raise_for_status()
                return resp.json()
            except Exception as e:
                if attempt < self.max_retries and _is_retryable_error(e):
                    delay = self.backoff_factor * (2 ** (attempt - 1))
                    if delay > 0:
                        time.sleep(delay)
                    continue
                raise RuntimeError(
                    f"Failed to query {url} after {attempt} attempt(s): {e}"
                ) from e

    def close(self):
        """Close the underlying HTTP client."""
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


# Global client (mirrors R's package-level state)
_global_client: XenaClient | None = None


def get_client() -> XenaClient:
    """Get or create the global XenaClient."""
    global _global_client
    if _global_client is None:
        _global_client = XenaClient()
    return _global_client


def xena_post(host: str, query: str) -> Any:
    """Convenience wrapper for the global client's POST method."""
    return get_client().post(host, query)
