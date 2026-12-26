"""Scoped FastAPI routes for local video streaming (HTTP Range) and JPEG frame preview."""

import mimetypes
import os
import re

from fastapi import HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from nicegui import app, run
from pydantic import BaseModel

from core.models import FileOverride, SubtitleStyle
from core.preview import PreviewRegistry, extract_frame_jpeg, extract_subtitle_preview_jpeg


class SubtitlePreviewPayload(BaseModel):
    timestamp: float = 0.0
    subtitle_path: str = ""
    subtitle_mode: str = "hard"
    burn_embedded_index: int | None = None
    subtitle_offset: float = 0.0
    subtitle_encoding: str = ""
    font_name: str = ""
    font_size: int = 20
    primary_color: str = "#FFFFFF"
    outline_color: str = "#000000"
    outline_width: float = 2.0
    shadow_depth: float = 1.0
    box_enabled: bool = False
    box_color: str = "#000000"
    box_opacity: float = 0.6
    margin_v: int = 24
    subtitle_streams: list = []

RANGE_HEADER_RE = re.compile(r"bytes=(\d*)-(\d*)")
CHUNK_SIZE = 1024 * 512  # 512 KB


def _iter_file_range(path: str, start: int, end: int):
    with open(path, "rb") as handle:
        handle.seek(start)
        remaining = end - start + 1
        while remaining > 0:
            chunk = handle.read(min(CHUNK_SIZE, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def register_preview_routes(registry: PreviewRegistry) -> None:
    """Mount token-scoped preview endpoints on the NiceGUI FastAPI app."""

    @app.get("/api/preview/video/{token}")
    async def preview_video(token: str, request: Request):
        path = registry.resolve(token)
        if not path or not os.path.isfile(path):
            raise HTTPException(status_code=404, detail="Video not found")

        file_size = os.path.getsize(path)
        content_type, _ = mimetypes.guess_type(path)
        if not content_type:
            content_type = "video/mp4"

        range_header = request.headers.get("range")
        if range_header:
            match = RANGE_HEADER_RE.match(range_header.strip())
            if not match:
                raise HTTPException(status_code=416, detail="Invalid Range header")
            start_str, end_str = match.groups()
            start = int(start_str) if start_str else 0
            end = int(end_str) if end_str else file_size - 1
            if start >= file_size or end >= file_size or start > end:
                raise HTTPException(status_code=416, detail="Range not satisfiable")
            headers = {
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Accept-Ranges": "bytes",
                "Content-Length": str(end - start + 1),
                "Cache-Control": "no-store",
            }
            return StreamingResponse(
                _iter_file_range(path, start, end),
                status_code=206,
                media_type=content_type,
                headers=headers,
            )

        headers = {
            "Accept-Ranges": "bytes",
            "Content-Length": str(file_size),
            "Cache-Control": "no-store",
        }
        return StreamingResponse(
            _iter_file_range(path, 0, file_size - 1),
            status_code=200,
            media_type=content_type,
            headers=headers,
        )

    @app.get("/api/preview/frame/{token}")
    async def preview_frame(
        token: str, t: float = Query(default=0.0, ge=0.0)
    ):
        path = registry.resolve(token)
        if not path or not os.path.isfile(path):
            raise HTTPException(status_code=404, detail="Video not found")
        try:
            jpeg_bytes = await run.io_bound(extract_frame_jpeg, path, t, 640)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return Response(
            content=jpeg_bytes,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/preview/subtitle-frame/{token}")
    async def preview_subtitle_frame(token: str, payload: SubtitlePreviewPayload):
        path = registry.resolve(token)
        if not path or not os.path.isfile(path):
            raise HTTPException(status_code=404, detail="Video not found")
        override = FileOverride(
            subtitle_path=payload.subtitle_path,
            subtitle_mode=payload.subtitle_mode,
            burn_embedded_index=payload.burn_embedded_index,
            subtitle_offset=payload.subtitle_offset,
            subtitle_encoding=payload.subtitle_encoding,
            subtitle_style=SubtitleStyle(
                font_name=payload.font_name,
                font_size=payload.font_size,
                primary_color=payload.primary_color,
                outline_color=payload.outline_color,
                outline_width=payload.outline_width,
                shadow_depth=payload.shadow_depth,
                box_enabled=payload.box_enabled,
                box_color=payload.box_color,
                box_opacity=payload.box_opacity,
                margin_v=payload.margin_v,
            ),
        )
        try:
            jpeg_bytes = await run.io_bound(
                extract_subtitle_preview_jpeg,
                path,
                payload.timestamp,
                override,
                payload.subtitle_streams,
                640,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return Response(
            content=jpeg_bytes,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )
