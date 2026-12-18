"""Upstream transport for the data plane (chat JSON/SSE, image JSON): POST, SSE relay.

This module is transport-only: it returns neutral results (``ProxyResult`` /
``ProxyStream``) and imports neither a web framework nor the API package.  The
route renders the framework response around them.

Resource ownership (one owner per resource, no guessing):

* ``send()`` (non-streaming) fully reads the upstream answer before returning
  and never returns an open upstream response.
* ``stream()`` hands the relay iterator off only for a successful upstream
  status.  That iterator owns the httpx response and closes it exactly once in
  its ``finally``.  Every ``stream()`` exit that does not return the iterator
  (transport failure, cancellation, 4xx/5xx status) closes in method scope.
* The scheduling lease belongs to the kernel decision endpoint, which releases
  it in its own scope; the transport has no release callback and no execution
  outcome record.
* Client-disconnect detection is an injected predicate (the route passes
  ``request.is_disconnected``), so this module stays framework-free.
"""
from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from router.reasoning import ReasoningError, apply_reasoning
from router.upstream.breaker import CircuitBreaker
from router.upstream.catalog import (
    Backend,
    InvalidUpstreamModel,
    is_valid_upstream_model,
)

logger = logging.getLogger(__name__)

STREAM_TIMEOUT = httpx.Timeout(60.0, read=None)

#: Injected client-disconnect probe; the route passes ``request.is_disconnected``.
DisconnectCheck = Callable[[], Awaitable[bool]]


@dataclass(frozen=True)
class ProxyResult:
    """Neutral non-streaming answer; the route renders it as the JSON response.

    ``content`` stays the decoded upstream payload (or the neutral error body)
    so the route can keep using the same ``JSONResponse`` renderer, which is
    what keeps the wire bytes identical to the pre-split handler.
    """

    status_code: int
    headers: dict[str, str]
    content: Any


@dataclass(frozen=True)
class ProxyStream:
    """Neutral streaming hand-off; the route wraps ``body`` exactly once.

    ``body`` is the only owner of the upstream response: whoever wraps it must
    never close the response.  ``status_code`` is 200 because the relay is
    handed off only for an upstream answer below 400, and a streamed data-plane
    response has always used 200 (a 3xx answer is not followed; its body is
    relayed as-is).
    """

    status_code: int
    headers: dict[str, str]
    media_type: str
    body: AsyncIterator[bytes]


def prepare_upstream_request(body: dict, backend: Backend, reasoning_level):
    """Apply the backend's upstream model name and (best-effort) reasoning body.

    A rejected reasoning injection degrades to a passthrough request with the
    ``unsupported`` warning; it never fails the request.

    Raises ``InvalidUpstreamModel`` (before touching ``body``) when the backend
    names a blank or ``auto`` upstream: writing such a model back into the
    request body would send an empty model or recurse into the router.
    """
    if not is_valid_upstream_model(backend.upstream_name):
        raise InvalidUpstreamModel("upstream_model_invalid")
    upstream_body = {**body, "model": backend.upstream_name}
    if reasoning_level is None:
        return upstream_body, None
    try:
        return apply_reasoning(upstream_body, backend.reasoning, reasoning_level), None
    except ReasoningError as exc:
        logger.warning("reasoning fallback model=%s level=%s: %s",
                       backend.upstream_name, reasoning_level, exc)
        return upstream_body, "unsupported"


def prepare_image_upstream_request(body: dict, backend: Backend, reasoning_level):
    """Rewrite only ``model`` for a synchronous image generation request.

    Image bodies keep every other field verbatim (unknown extensions and
    explicit ``0``/``false`` included): there is no reasoning injection and no
    synthesized ``messages``.  ``reasoning_level`` belongs to the chat contract
    and is deliberately ignored, so the shared executor needs no special case.

    Raises ``InvalidUpstreamModel`` (before touching ``body``) when the backend
    names a blank or ``auto`` upstream, exactly like the chat preparation.
    """
    del reasoning_level
    if not is_valid_upstream_model(backend.upstream_name):
        raise InvalidUpstreamModel("upstream_model_invalid")
    return {**body, "model": backend.upstream_name}, None


def _upstream_error(headers) -> ProxyResult:
    """Neutral 502 body; the route renders the same bytes the handler always did."""
    return ProxyResult(status_code=502, headers=headers,
                       content={"error": {"message": "upstream_error"}})


async def _is_disconnected(is_disconnected: DisconnectCheck | None) -> bool:
    if is_disconnected is None:
        return False
    try:
        return bool(await is_disconnected())
    except BaseException:
        return False


async def _close_upstream(response) -> None:
    try:
        await response.aclose()
    except Exception:
        logger.warning("upstream stream close failed", exc_info=True)


class UpstreamProxy:
    """One upstream exchange for one routed decision."""

    def __init__(self, client: httpx.AsyncClient, breaker: CircuitBreaker):
        self.client = client
        self.breaker = breaker

    async def send(self, *, backend: Backend, body: dict, headers: dict,
                   breaker_key: str,
                   timeout_seconds: float | None = None) -> ProxyResult:
        """Non-streaming POST; the response is fully read before returning.

        ``timeout_seconds`` is an optional per-request override: chat passes
        nothing and keeps the shared client timeout, while the synchronous image
        route passes ``Settings.image_upstream_timeout_seconds``.
        """
        request_options = {}
        if timeout_seconds is not None:
            request_options["timeout"] = timeout_seconds
        try:
            response = await self.client.post(
                backend.url, json=body, headers=backend.headers, **request_options)
            if response.status_code >= 500:
                self.breaker.failure(breaker_key)
                return _upstream_error(headers)
            if response.status_code < 400:
                self.breaker.success(breaker_key)
            try:
                content = response.json()
            except json.JSONDecodeError:
                content = {"raw": response.text}
            return ProxyResult(status_code=response.status_code, headers=headers,
                               content=content)
        except httpx.HTTPError:
            self.breaker.failure(breaker_key)
            return _upstream_error(headers)

    async def stream(self, *, backend: Backend, body: dict, headers: dict,
                     breaker_key: str,
                     is_disconnected: DisconnectCheck | None = None,
                     prefix: bytes | None = None,
                     ) -> ProxyResult | ProxyStream:
        """Streaming POST; a successful response hands ownership to the relay."""
        try:
            upstream_request = self.client.build_request(
                "POST", backend.url, json=body, headers=backend.headers,
                timeout=STREAM_TIMEOUT,
            )
            response = await self.client.send(upstream_request, stream=True)
            if response.status_code >= 400:
                try:
                    raw = await response.aread()
                    if response.status_code >= 500:
                        self.breaker.failure(breaker_key)
                        return _upstream_error(headers)
                    try:
                        content = json.loads(raw)
                    except (ValueError, TypeError):
                        content = {"raw": raw.decode("utf-8", "replace")}
                    return ProxyResult(status_code=response.status_code,
                                       headers=headers, content=content)
                finally:
                    # This method owns the response on the non-streaming exits.
                    await _close_upstream(response)
            self.breaker.success(breaker_key)
            return ProxyStream(
                status_code=200,
                headers=headers,
                media_type="text/event-stream",
                body=self._relay(
                    response, breaker_key=breaker_key,
                    is_disconnected=is_disconnected, prefix=prefix),
            )
        except httpx.HTTPError:
            self.breaker.failure(breaker_key)
            return _upstream_error(headers)

    async def _relay(self, response, *, breaker_key: str,
                     is_disconnected: DisconnectCheck | None,
                     prefix: bytes | None = None):
        """SSE relay; owns ``response`` and closes it exactly once here.

        ``prefix`` is one optional first frame the caller wants in front of the
        upstream body (the decision metadata chunk).  It is yielded **inside**
        this generator's ``try`` so an early client disconnect still unwinds the
        ``finally`` below: the response is closed exactly once.  A wrapper
        generator would break that ownership — closing an outer generator never
        closes an unstarted inner one.
        """
        try:
            if await _is_disconnected(is_disconnected):
                return
            if prefix:
                yield prefix
            async for chunk in response.aiter_raw():
                yield chunk
        except Exception:
            # An upstream stream that dies after headers is an upstream fault
            # (breaker); a client disconnect (GeneratorExit/CancelledError) is a
            # BaseException and never reaches this clause.
            self.breaker.failure(breaker_key)
            raise
        finally:
            await _close_upstream(response)
