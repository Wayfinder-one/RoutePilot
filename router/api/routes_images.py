"""Synchronous OpenAI-compatible image generation data plane.

Both entries execute the *same* Auto decision chain as chat: the peripheral
extracts ``prompt`` as the single Core decision text, asks the kernel, then
executes the decided model against ``{provider.base_url}/images/generations``.
Only ``model`` is rewritten in the original upstream body: client extension
fields (including explicit ``0``/``false``) are forwarded verbatim, while no
synthesized ``messages``, no Core decision text and no chat reasoning injection
are added, and no chat metadata chunk is injected (the response stays the
provider's JSON).

The two entries differ only in their upstream credential channel (spec §6.3;
the channels never fall back to each other):

* the public standalone ``/v1`` entry resolves the decided provider against the
  peripheral SQLite catalog: the upstream credential is that Provider's stored
  ``api_key`` first, then the environment variable named by ``key_env``.  It
  never reads the caller's ``Authorization`` (nor ``X-RoutePilot-Authorization``)
  as a credential, and its decision uses the default graph;
* the trusted internal ``/internal/v1`` entry forwards the caller's
  ``X-RoutePilot-Authorization`` (filled by the token-factory ``auto`` channel),
  resolves its root identity exactly like the trusted chat entry, and restores
  that value verbatim as the upstream ``Authorization`` against the global JSON
  catalog.

This module intentionally mounts **only** the two explicit image routes: no
edits, variations, video, multipart or catch-all proxy.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from router.api.deps import get_conn
from router.api.request_facts import neutral_request_facts
from router.api.routes_v1 import (
    DataPlaneEndpoint,
    DataPlaneRequestError,
    run_data_plane,
)
from router.upstream.proxy import prepare_image_upstream_request

router = APIRouter()


def _image_decision_text(body: dict) -> str:
    """Validate a synchronous image request and return the Core decision text.

    ``prompt`` is forwarded verbatim (no trimming) and is the only body text the
    kernel sees — there is no synthesized message history and no request-body
    passthrough.  Truthy ``stream`` and a present ``callback_url`` are explicit
    contract errors: this release only supports synchronous JSON generation.
    """
    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise DataPlaneRequestError("prompt_required")
    if body.get("stream"):
        raise DataPlaneRequestError("image_stream_not_supported")
    if "callback_url" in body:
        raise DataPlaneRequestError("image_async_not_supported")
    return prompt


def _image_decision_facts(_body: dict) -> dict[str, bool]:
    """Image requests carry no message history: the neutral fact vector always.

    ``neutral_request_facts()`` is intentionally body-less (it is the
    "no history" constant); this adapter keeps the ``DataPlaneEndpoint``
    contract uniform (one callable receiving the request body).
    """
    return neutral_request_facts()


IMAGE_ENDPOINT = DataPlaneEndpoint(
    upstream_path="/images/generations",
    decision_text=_image_decision_text,
    decision_facts=_image_decision_facts,
    prepare_body=prepare_image_upstream_request,
    allow_stream=False,
)


async def run_image_generation(request: Request, *, resolve_identity: bool = False,
                               conn=None):
    """Run the shared executor for images with the dedicated non-streaming timeout.

    The public entry (``resolve_identity=False``) resolves the provider from the
    preserved open-source SQLite catalog (``conn``); the internal entry resolves
    the identity + credential from ``X-RoutePilot-Authorization`` only (global
    JSON catalog).  The two channels never fall back to each other (spec §6.3).
    """
    return await run_data_plane(
        request,
        endpoint=IMAGE_ENDPOINT,
        resolve_identity=resolve_identity,
        conn=conn,
        upstream_timeout_seconds=(
            request.app.state.settings.image_upstream_timeout_seconds),
    )


internal_router = APIRouter()


@router.post("/images/generations")
async def image_generations(request: Request, conn=Depends(get_conn)):
    return await run_image_generation(request, conn=conn)


@internal_router.post("/images/generations")
async def internal_image_generations(request: Request):
    return await run_image_generation(request, resolve_identity=True)
