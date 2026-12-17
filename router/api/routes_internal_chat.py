"""Trusted-gateway internal chat entry: no RoutePilot credential check.

The token-factory ``auto`` channel reaches this entry over the cluster network
and puts the **original** user credential into the dedicated
``X-RoutePilot-Authorization`` header (its channel ``header_override`` uses the
existing ``{client_header:Authorization}`` placeholder, so the channel's own
``Authorization`` stays untouched and no token-factory code changes).  RoutePilot
performs no user-request authentication: the only boundary is the network policy
/ Service boundary in front of the console listener that mounts ``/internal/v1``
(design §3.3) — the ingress must not expose this path to untrusted sources.

The entry therefore always mounts and only delegates to the shared data-plane
executor with ``resolve_identity=True``.  That flag enables automatic identity
resolution from ``X-RoutePilot-Authorization`` only: the entry never reads or
falls back to the channel ``Authorization``, and client selection headers are
rejected.  There is no bearer parsing, no shared service token and no 401/404
branch; the selected credential is restored as the standard ``Authorization``
for the provider call and is never logged, stored or sent to the kernel.
"""
from __future__ import annotations

from fastapi import APIRouter, Request

from router.api.routes_v1 import run_chat_completion

router = APIRouter()


@router.post("/chat/completions")
async def internal_chat_completions(request: Request):
    return await run_chat_completion(request, resolve_identity=True)
