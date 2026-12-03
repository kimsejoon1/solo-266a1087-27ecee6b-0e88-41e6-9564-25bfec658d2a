"""FastAPI block-disk API on top of the RAID4 storage engine."""
from __future__ import annotations

import json

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response

from . import config
from .storage import (
    DegradedWriteError,
    InsufficientDisksError,
    RaidStorage,
    SliceBoundaryError,
    StorageError,
)

app = FastAPI(
    title="RAID4 block-disk API",
    description=(
        "Two data disks plus one XOR parity disk simulated by local files. "
        "Writes are journaled, all-or-nothing transactions; reads survive "
        "the loss of any single disk."
    ),
    version="1.0.0",
)
storage = RaidStorage()


@app.exception_handler(StorageError)
async def _storage_handler(_request: Request, exc: StorageError):
    status = {
        SliceBoundaryError: 400,
        DegradedWriteError: 409,
        InsufficientDisksError: 503,
    }
    code = 500
    for err_type, status_code in status.items():
        if isinstance(exc, err_type):
            code = status_code
            break
    return JSONResponse(status_code=code, content={"error": str(exc)})


@app.get("/health")
async def health():
    return storage.health()


@app.get("/info")
async def info():
    return {
        "stripe_size": config.STRIPE_SIZE,
        "num_stripes": config.NUM_STRIPES,
        "slice_bytes": config.SLICE_BYTES,
        "logical_capacity": config.LOGICAL_CAPACITY,
        "disks": dict(config.DISK_FILES),
        "journal_glob": config.JOURNAL_GLOB,
        **storage.health(),
    }


@app.get("/blocks")
async def read_blocks(
    offset: int = Query(..., ge=0, description="byte offset"),
    length: int = Query(..., gt=0, description="bytes to read"),
    format: str = Query("raw", pattern="^(raw|json)$"),
):
    try:
        data, sources = storage.read(offset, length)
    except SliceBoundaryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if format == "json":
        return {
            "offset": offset,
            "length": length,
            "hex": data.hex(),
            "sources": sources,
        }
    headers = {
        "X-RAID4-Sources": json.dumps(sources, separators=(",", ":")),
        "X-RAID4-Mode": storage.health()["mode"],
    }
    return Response(content=data, media_type="application/octet-stream",
                    headers=headers)


@app.put("/blocks")
async def write_blocks(request: Request, offset: int = Query(..., ge=0)):
    content_type = request.headers.get("content-type", "")
    if content_type.split(";")[0].strip() == "application/json":
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="invalid JSON body") from exc
        if "hex" not in payload or not isinstance(payload["hex"], str):
            raise HTTPException(
                status_code=400,
                detail='JSON body must contain a hex string field "hex"',
            )
        try:
            data = bytes.fromhex(payload["hex"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid hex string") from exc
    else:
        data = await request.body()
    try:
        result = storage.write(offset, data)
    except SliceBoundaryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return result


@app.get("/stripes/{stripe_id}")
async def stripe_view(stripe_id: int):
    try:
        return storage.stripe_view(stripe_id)
    except SliceBoundaryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except InsufficientDisksError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/")
async def root():
    return {
        "service": "raid4-block-disk",
        "docs": "/docs",
        "endpoints": [
            "GET  /health",
            "GET  /info",
            "GET  /blocks?offset=&length=&format=raw|json",
            "PUT  /blocks?offset=   (raw bytes or {\"hex\": \"...\"})",
            "GET  /stripes/{stripe_id}",
        ],
    }
