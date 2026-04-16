"""
OpenAI-compatible API proxy that forwards to Nous inference.

Exposes:
  - POST /v1/chat/completions       (streaming + non-streaming)
  - POST /v1/completions            (legacy completions)
  - GET  /v1/models                 (model listing)
  - GET  /v1/auth/status            (auth diagnostics)
  - POST /v1/auth/login             (trigger device code flow)

Clients point at this proxy with:
  OPENAI_BASE_URL=http://localhost:8000/v1
  OPENAI_API_KEY=<anything> (proxy doesn't enforce its own auth by default)
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, AsyncIterator, Dict, Optional

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

logger = logging.getLogger(__name__)

app = FastAPI(
    title="Nous Proxy",
    description="Nous Portal OAuth → OpenAI-compatible API proxy",
    version="0.1.0",
)

# CORS for browser-based clients
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Global auth instance (set by __main__)
_auth = None
_proxy_api_key: Optional[str] = None


def set_auth(auth, proxy_key: Optional[str] = None) -> None:
    global _auth, _proxy_api_key
    _auth = auth
    _proxy_api_key = proxy_key


def _check_proxy_auth(request: Request) -> bool:
    """Check proxy API key if one is configured."""
    if not _proxy_api_key:
        return True
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:]
        return token == _proxy_api_key
    return False


def _get_nous_url() -> str:
    if not _auth:
        raise HTTPException(500, "Auth not initialized")
    return _auth.get_inference_url()


def _get_nous_key() -> str:
    if not _auth:
        raise HTTPException(500, "Auth not initialized")
    try:
        return _auth.get_api_key()
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))


async def _stream_from_nous(url: str, headers: dict, body: bytes) -> AsyncIterator[bytes]:
    """SSE stream passthrough from Nous API."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, read=120.0)) as client:
        async with client.stream("POST", url, headers=headers, content=body) as resp:
            if resp.status_code != 200:
                error_body = await resp.aread()
                raise HTTPException(
                    resp.status_code,
                    f"Nous API error: {error_body.decode(errors='replace')}",
                )
            async for chunk in resp.aiter_bytes():
                yield chunk


# ---------------------------------------------------------------------------
# OpenAI-compatible endpoints
# ---------------------------------------------------------------------------

@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    """Proxy chat completions to Nous inference API."""
    if not _check_proxy_auth(request):
        raise HTTPException(401, "Invalid API key")

    body = await request.body()
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        raise HTTPException(400, "Invalid JSON")

    url = f"{_get_nous_url()}/chat/completions"
    api_key = _get_nous_key()

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    # If streaming requested, stream back
    if payload.get("stream"):
        return StreamingResponse(
            _stream_from_nous(url, headers, body),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # Non-streaming: proxy directly
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
        resp = await client.post(url, headers=headers, content=body)
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
        )


@app.post("/v1/completions")
async def completions(request: Request):
    """Proxy legacy completions to Nous inference API."""
    if not _check_proxy_auth(request):
        raise HTTPException(401, "Invalid API key")

    body = await request.body()
    url = f"{_get_nous_url()}/completions"
    api_key = _get_nous_key()

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    payload = json.loads(body)
    if payload.get("stream"):
        return StreamingResponse(
            _stream_from_nous(url, headers, body),
            media_type="text/event-stream",
        )

    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
        resp = await client.post(url, headers=headers, content=body)
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
        )


@app.get("/v1/models")
async def list_models(request: Request):
    """Proxy model listing from Nous inference API."""
    if not _check_proxy_auth(request):
        raise HTTPException(401, "Invalid API key")

    url = f"{_get_nous_url()}/models"
    api_key = _get_nous_key()

    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as client:
        resp = await client.get(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
        )
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type="application/json",
        )


# ---------------------------------------------------------------------------
# Auth management endpoints
# ---------------------------------------------------------------------------

@app.get("/v1/auth/status")
async def auth_status():
    """Return current auth status."""
    if not _auth:
        return JSONResponse({"error": "Auth not initialized"}, status_code=500)
    return JSONResponse(_auth.get_status())


@app.post("/v1/auth/login")
async def trigger_login():
    """Not really usable via API — device code flow needs a terminal.
    Returns instructions instead."""
    return JSONResponse({
        "message": "Device code login requires a terminal. Run `nous-proxy --login` from the CLI.",
    })


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/")
async def root():
    return {
        "name": "Nous Proxy",
        "version": "0.1.0",
        "endpoints": [
            "POST /v1/chat/completions",
            "POST /v1/completions",
            "GET  /v1/models",
            "GET  /v1/auth/status",
            "GET  /health",
        ],
    }
