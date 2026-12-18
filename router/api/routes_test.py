"""Admin-only Test chat: Auto routing or a fixed direct model.

Shares the peripheral data-plane executor with ``/v1/chat/completions``;
``use_requested_model=True`` is the only difference (Auto requests on the
public data plane keep ignoring the request ``model``).  ``auto`` goes through
the kernel decision exactly like the public data plane; any other model is a
fixed direct selection that resolves through the peripheral SQLite catalog
(``load_backends``) and calls the upstream directly without ever touching the
kernel.

Credential channel (spec §6.3): the test chat is a **public-style** entry —
Auto execution resolves the provider with ``sqlite_backend_for_decision``
(the preserved open-source SQLite Provider catalog), never the internal
``X-RoutePilot-Authorization`` passthrough.  The retired ``x-sr-department``
probe is gone with department selection: the shared executor rejects the header
(``400 department_removed``) exactly like the public data plane.
"""
import sqlite3

from fastapi import APIRouter, Depends, Request

from router.api.deps import get_conn
from router.api.routes_v1 import run_chat_completion

router = APIRouter()


@router.post("/test/chat/completions")
async def test_chat_completions(
    request: Request, conn: sqlite3.Connection = Depends(get_conn),
):
    return await run_chat_completion(
        request, use_requested_model=True, conn=conn,
    )
