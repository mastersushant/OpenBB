"""FastAPI app for the advisor UX demo.

Endpoints: ``/health``, ``/widgets.json``, ``/apps.json``, ``/agents.json``,
``/v1/query`` (advisor agent, SSE: LiteLLM model, or canned text when
``ADVISOR_AGENT_MODE=mock``) and one ``/w/<widget_id>`` per widget.

Every route except ``/health`` needs the bearer token (see :mod:`.access`);
``/v1/query`` is also rate limited per client and has a body size limit.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse

from . import access, agent, apps, pdfs, settings_status, widgets


def _configure_logging() -> logging.Logger:
    """Send this package's INFO records (model, status, tokens) to stderr.

    uvicorn configures only its own loggers, so the agent's one metadata line
    per model call (``advisor_llm ...``, #1489) was dropped at the root's
    WARNING level.
    """
    log = logging.getLogger("advisor_demo")
    log.setLevel(logging.INFO)
    if not any(getattr(h, "_advisor_demo", False) for h in log.handlers):
        handler = logging.StreamHandler()
        handler._advisor_demo = True  # type: ignore[attr-defined]  # pylint: disable=protected-access
        handler.setFormatter(logging.Formatter("%(levelname)s: %(name)s %(message)s"))
        log.addHandler(handler)
    return log


_configure_logging()

app = FastAPI(title="Advisor UX demo (synthetic)", docs_url=None, redoc_url=None)

_origins = [
    o.strip()
    for o in os.environ.get(
        "ADVISOR_DEMO_ALLOWED_ORIGINS", "http://127.0.0.1:1420,http://localhost:1420"
    ).split(",")
    if o.strip()
]


_GATE_DETAIL = {
    401: "authorization required",
    403: "authorized connection required",
    503: "advisor demo token not configured",
}


@app.middleware("http")
async def token_gate(request: Request, call_next):  # type: ignore[no-untyped-def]
    """Fail-closed bearer-token gate (PR #1491 F1); /health stays open."""
    status = access.check(request)
    if status:
        return JSONResponse({"detail": _GATE_DETAIL[status]}, status)
    return await call_next(request)


# Added after the gate, so CORS wraps it and a 401/403 still carries the
# CORS headers the browser needs to read it.
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


async def _read_body(request: Request, limit: int) -> bytes:
    """Read at most ``limit`` bytes of the body, else answer 413."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=413, detail="request body too large")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(status_code=413, detail="request body too large")
        chunks.append(chunk)
    return b"".join(chunks)


@app.get("/health")
def health() -> dict[str, Any]:
    """Liveness plus a manifest summary."""
    return {
        "status": "ok",
        "synthetic": True,
        "agent_mode": agent.agent_mode(),
        "widgets": len(widgets.REGISTRY),
        "apps": len(apps.build_apps()),
    }


@app.get("/widgets.json")
def widgets_json() -> JSONResponse:
    """Widget catalogue: the mocks the app places (real widgets live elsewhere)."""
    placed = apps.placed_mock_ids()
    manifest = widgets.widgets_manifest()
    return JSONResponse({k: v for k, v in manifest.items() if k in placed})


@app.get("/apps.json")
def apps_json() -> JSONResponse:
    """App template (one app; Advanced tabs behind the header switch)."""
    return JSONResponse(apps.build_apps())


@app.get("/agents.json")
def agents_json() -> JSONResponse:
    """Agent descriptor (names the DEMO mock mode when it is on)."""
    return JSONResponse(agent.agents_manifest())


@app.post("/v1/query")
async def query(request: Request) -> StreamingResponse:
    """Agent query: stream the answer as Workspace SSE frames."""
    if not access.QUERY_LIMITER.allow(access.client_key(request)):
        raise HTTPException(
            status_code=429,
            detail="too many assistant requests; wait a minute",
            headers={"Retry-After": "60"},
        )
    raw = await _read_body(request, access.max_body_bytes())
    try:
        body = json.loads(raw or b"{}")
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="invalid JSON") from exc
    if not isinstance(body, dict) or not body.get("messages"):
        raise HTTPException(status_code=422, detail="messages required")
    return StreamingResponse(agent.stream_answer(body), media_type="text/event-stream")


@app.get("/ops/settings/{section}")
def ops_settings(section: str) -> JSONResponse:
    """Read-only stack status (#1515): access, models, backup or feedback.

    Secrets are reported as present or absent only; a down dependency is an
    ``unavailable`` row, never a 500 (see :mod:`.settings_status`).
    """
    if section not in settings_status.SECTIONS:
        raise HTTPException(status_code=404, detail="unknown settings section")
    return JSONResponse(settings_status.section(section))


@app.get("/docs/{doc_id}.pdf")
def doc_pdf(doc_id: str) -> Response:
    """Serve a synthetic sample PDF (generated, never a real document)."""
    if doc_id not in pdfs.DOCS:
        raise HTTPException(status_code=404, detail="unknown document")
    return Response(
        pdfs.build_pdf(doc_id),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{doc_id}.pdf"'},
    )


@app.get("/w/{widget_id}")
def widget_data(widget_id: str, request: Request):
    """Serve one widget's synthetic data."""
    spec = widgets.REGISTRY.get(widget_id)
    if spec is None:
        raise HTTPException(status_code=404, detail="unknown widget")
    params = dict(request.query_params)
    result = spec.render(params)
    if isinstance(result, bytes):  # pdf widgets: raw application/pdf bytes
        return Response(result, media_type="application/pdf")
    return JSONResponse(result)
