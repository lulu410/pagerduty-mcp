"""Thin async PagerDuty REST client: auth, retries, rate limits, pagination, errors.

Everything PagerDuty-protocol-specific lives here so the tool layer can stay
focused on shaping data for an LLM.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.pagerduty.com"
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class PagerDutyAPIError(Exception):
    """An API failure, phrased so an LLM can decide what to do next.

    `retryable` tells the caller (and ultimately the model) whether trying the
    same call again later could succeed. `retry_after` is seconds, when known.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retryable: bool = False,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.retry_after = retry_after


class NotFoundError(PagerDutyAPIError):
    pass


class PagerDutyClient:
    """Async client for the PagerDuty REST API v2.

    Retry policy (GETs only, so every retry is idempotent):
      * 429: wait for the server-provided reset (`Retry-After` or
        `ratelimit-reset`), else exponential backoff with jitter.
      * 5xx / timeouts / connection errors: exponential backoff with jitter.
      * If the server asks us to wait longer than `max_retry_wait`, fail fast
        with a retryable error instead of blocking the agent for a minute.
    A semaphore caps concurrent in-flight requests so fan-out (asyncio.gather)
    can't burst through the account's rate limit.
    """

    def __init__(
        self,
        token: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 10.0,
        max_retries: int = 3,
        backoff_base: float = 0.5,
        max_retry_wait: float = 20.0,
        max_concurrency: int = 5,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        if not token:
            raise ValueError("A PagerDuty API token is required")
        self._http = httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout,
            transport=transport,
            headers={
                "Authorization": f"Token token={token}",
                "Accept": "application/vnd.pagerduty+json;version=2",
                "User-Agent": "pagerduty-mcp/0.1",
            },
        )
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._max_retry_wait = max_retry_wait
        self._sem = asyncio.Semaphore(max_concurrency)
        self._sleep = sleep

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ core

    async def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """GET a path, returning parsed JSON or raising PagerDutyAPIError."""
        attempt = 0
        while True:
            try:
                async with self._sem:
                    resp = await self._http.get(path, params=params)
            except httpx.TransportError as exc:  # timeouts, DNS, connection resets
                if attempt >= self._max_retries:
                    raise PagerDutyAPIError(
                        f"Could not reach PagerDuty ({type(exc).__name__}) after "
                        f"{attempt + 1} attempts. Try again shortly.",
                        retryable=True,
                    ) from exc
                await self._backoff(attempt, None, f"{type(exc).__name__} on GET {path}")
                attempt += 1
                continue

            if resp.status_code < 400:
                return resp.json()

            if resp.status_code in RETRYABLE_STATUS and attempt < self._max_retries:
                server_wait = _server_retry_after(resp)
                if server_wait is not None and server_wait > self._max_retry_wait:
                    # Don't park the agent for a long time; tell it when to come back.
                    raise _error_for(resp, path, retry_after=server_wait)
                await self._backoff(attempt, server_wait, f"HTTP {resp.status_code} on GET {path}")
                attempt += 1
                continue

            raise _error_for(resp, path, retry_after=_server_retry_after(resp))

    async def paginate(
        self,
        path: str,
        key: str,
        params: dict[str, Any] | None = None,
        *,
        page_size: int = 100,
        max_items: int = 1000,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Walk PagerDuty classic (offset/limit/more) pagination.

        Returns (items, truncated). `truncated` is True if we stopped at
        `max_items` while the API still reported `more`. The cap keeps a single
        tool call from fanning out into hundreds of requests on large accounts.
        """
        items: list[dict[str, Any]] = []
        offset = 0
        base = dict(params or {})
        while True:
            limit = min(page_size, max_items - len(items))
            page = await self.get(path, {**base, "limit": limit, "offset": offset})
            batch = page.get(key, [])
            items.extend(batch)
            more = bool(page.get("more"))
            if not more or not batch:
                return items, False
            if len(items) >= max_items:
                return items, True
            offset += len(batch)

    # --------------------------------------------------------------- helpers

    async def _backoff(self, attempt: int, server_wait: float | None, reason: str) -> None:
        if server_wait is not None:
            delay = server_wait + random.uniform(0, 0.25)
        else:
            delay = self._backoff_base * (2**attempt) + random.uniform(0, self._backoff_base)
        delay = min(delay, self._max_retry_wait)
        log.warning("%s; retrying in %.2fs (attempt %d)", reason, delay, attempt + 1)
        await self._sleep(delay)


def _server_retry_after(resp: httpx.Response) -> float | None:
    """Seconds the server asked us to wait, from Retry-After or ratelimit-reset."""
    for header in ("retry-after", "ratelimit-reset"):
        value = resp.headers.get(header)
        if value is None:
            continue
        try:
            return max(0.0, float(value))
        except ValueError:
            continue
    return None


def _api_message(resp: httpx.Response) -> str:
    try:
        err = resp.json().get("error", {})
    except ValueError:
        return resp.text[:200]
    if not isinstance(err, dict):
        return str(err)[:200]
    message = err.get("message", "")
    details = err.get("errors") or []
    return f"{message} ({'; '.join(map(str, details))})" if details else message


def _error_for(resp: httpx.Response, path: str, retry_after: float | None) -> PagerDutyAPIError:
    status = resp.status_code
    detail = _api_message(resp)
    if status == 400:
        return PagerDutyAPIError(f"PagerDuty rejected the request to {path}: {detail}", status=status)
    if status == 401:
        return PagerDutyAPIError(
            "PagerDuty authentication failed: the API token is missing, invalid, or revoked. "
            "This is a configuration problem; retrying will not help. Tell the user.",
            status=status,
        )
    if status == 402:
        return PagerDutyAPIError(
            f"This PagerDuty account's plan does not include the feature behind {path}.",
            status=status,
        )
    if status == 403:
        return PagerDutyAPIError(
            f"The PagerDuty token is not permitted to read {path}. Tell the user; "
            "a token with broader read access is needed.",
            status=status,
        )
    if status == 404:
        return NotFoundError(f"Not found: {path} ({detail})", status=status)
    if status == 429:
        wait = f" Retry after about {int(retry_after) + 1} seconds." if retry_after else ""
        return PagerDutyAPIError(
            f"PagerDuty rate limit reached.{wait}",
            status=status,
            retryable=True,
            retry_after=retry_after,
        )
    if status >= 500:
        return PagerDutyAPIError(
            f"PagerDuty returned a server error (HTTP {status}) for {path}. Try again shortly.",
            status=status,
            retryable=True,
        )
    return PagerDutyAPIError(f"PagerDuty error HTTP {status} for {path}: {detail}", status=status)
