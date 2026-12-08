"""stdio MCP server so a local agent can render media without the website.

Speak the Model Context Protocol on stdin/stdout (Content-Length framing).
Logs and errors stay on stderr; stdout is reserved for protocol messages.

    python3 scripts/proteusflow_mcp.py
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(name)s: %(message)s")

from .agent_tool import (  # noqa: E402
    OVERLAY_MODES,
    PRESET_SUMMARY,
    RenderRequest,
    ToolError,
    presets_payload,
    probe_media,
    render,
)
from .schemas import OverlayPosition, QualityTier  # noqa: E402

SERVER_NAME = "proteusflow"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")

INSTRUCTIONS = (
    "ProteusFlow renders a new local copy of a video or image you already have. "
    "Call proteusflow_probe first if you need duration or size. "
    "Call proteusflow_mutate with an absolute source path. "
    "Presets do not include a logo: pass overlay only when the user supplied an image file. "
    "Videos longer than the reported max_video_seconds are rejected. "
    "Do not start the website; this server renders on its own."
)


def _tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": required, "additionalProperties": False},
    }


def tool_definitions() -> list[dict[str, Any]]:
    return [
        _tool(
            "proteusflow_presets",
            "List camouflage presets, overlay timing modes, and the video length limit.",
            {},
            [],
        ),
        _tool(
            "proteusflow_probe",
            "Read one local video or image: duration, pixel size, and whether it is short enough to render.",
            {"path": {"type": "string", "description": "Absolute path to a video or image on this computer."}},
            ["path"],
        ),
        _tool(
            "proteusflow_mutate",
            (
                "Render a camouflaged copy of a local video or image. "
                "Returns the output path and the mutations that were applied. "
                "Omit overlay unless you have a logo file. "
                "Flash modes blink and can be a seizure risk; prefer always or intro."
            ),
            {
                "source": {"type": "string", "description": "Absolute path of the video or image to render."},
                "output": {"type": "string", "description": "Absolute output path. Default: the source name with 'flow' inserted before the extension."},
                "preset": {"type": "string", "enum": sorted(PRESET_SUMMARY), "description": "Camouflage preset. Default balanced."},
                "intensity": {"type": "integer", "minimum": 0, "maximum": 100},
                "seed": {"type": "integer", "description": "Repeat a render by passing the same seed."},
                "variants": {"type": "integer", "minimum": 1, "maximum": 5, "description": "How many distinct copies to write."},
                "overlay": {"type": "string", "description": "Absolute path of a PNG, JPG, or WEBP logo. Omit for no logo."},
                "overlay_mode": {"type": "string", "enum": sorted(OVERLAY_MODES)},
                "overlay_position": {"type": "string", "enum": [item.value for item in OverlayPosition]},
                "overlay_scale_percent": {"type": "number", "minimum": 1, "maximum": 100, "description": "Logo width as a percent of the frame. Default 18."},
                "overlay_opacity": {"type": "number", "minimum": 0.05, "maximum": 1},
                "intro_seconds": {"type": "number", "description": "Used when overlay_mode is intro. Default 3."},
                "overlay_ranges": {"type": "string", "description": "Used when overlay_mode is ranges. Example: 0-29,90-120."},
                "flash_on_frames": {"type": "integer"},
                "flash_off_frames": {"type": "integer"},
                "flash_start_frame": {"type": "integer"},
                "offset_x": {"type": "integer"},
                "offset_y": {"type": "integer"},
                "keep_resolution": {"type": "boolean"},
                "quality": {"type": "string", "enum": [item.value for item in QualityTier]},
                "output_format": {"type": "string", "description": "mp4, mov, webm, mkv, jpg, png, or webp."},
                "overwrite": {"type": "boolean", "description": "Replace an output that already exists."},
            },
            ["source"],
        ),
    ]


def handle(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    if not isinstance(method, str):
        return _error(message.get("id"), -32600, "invalid request")
    if method.startswith("notifications/"):
        return None

    request_id = message.get("id")
    params = message.get("params") or {}
    if method == "initialize":
        requested = str(params.get("protocolVersion") or "")
        version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[-1]
        return _result(
            request_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": INSTRUCTIONS,
            },
        )
    if method == "ping":
        return _result(request_id, {})
    if method == "tools/list":
        return _result(request_id, {"tools": tool_definitions()})
    if method == "tools/call":
        return _result(request_id, _call_tool(str(params.get("name") or ""), params.get("arguments") or {}))
    return _error(request_id, -32601, f"method not found: {method}")


def _call_tool(name: str, arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        return _tool_error("arguments must be an object")
    try:
        if name == "proteusflow_presets":
            payload = presets_payload()
        elif name == "proteusflow_probe":
            payload = probe_media(Path(str(arguments.get("path") or "")))
        elif name == "proteusflow_mutate":
            payload = render(_request_from_arguments(arguments))
        else:
            return _tool_error(f"unknown tool: {name}")
    except ToolError as exc:
        return _tool_error(str(exc))
    except (TypeError, ValueError) as exc:
        return _tool_error(str(exc))
    return {"content": [{"type": "text", "text": json.dumps(payload, indent=2, default=str)}], "isError": False}


def _given(arguments: dict[str, Any], key: str, default: Any, cast: Any) -> Any:
    if key not in arguments or arguments[key] is None:
        return default
    return cast(arguments[key])


def _request_from_arguments(arguments: dict[str, Any]) -> RenderRequest:
    source = arguments.get("source")
    if not source:
        raise ToolError("source is required")
    output = arguments.get("output")
    overlay = arguments.get("overlay")
    return RenderRequest(
        source=Path(str(source)),
        output=Path(str(output)) if output else None,
        preset=_given(arguments, "preset", "balanced", str),
        intensity=_given(arguments, "intensity", None, int),
        seed=_given(arguments, "seed", None, int),
        variants=_given(arguments, "variants", 1, int),
        overlay=Path(str(overlay)) if overlay else None,
        overlay_mode=_given(arguments, "overlay_mode", "always", str),
        overlay_position=_given(arguments, "overlay_position", "bottom_right", str),
        overlay_scale_percent=_given(arguments, "overlay_scale_percent", 18.0, float),
        overlay_opacity=_given(arguments, "overlay_opacity", 1.0, float),
        intro_seconds=_given(arguments, "intro_seconds", 3.0, float),
        overlay_ranges=_given(arguments, "overlay_ranges", "", str),
        flash_on_frames=_given(arguments, "flash_on_frames", 5, int),
        flash_off_frames=_given(arguments, "flash_off_frames", 5, int),
        flash_start_frame=_given(arguments, "flash_start_frame", 0, int),
        offset_x=_given(arguments, "offset_x", 24, int),
        offset_y=_given(arguments, "offset_y", 24, int),
        keep_resolution=_given(arguments, "keep_resolution", False, bool),
        quality=_given(arguments, "quality", "auto", str),
        output_format=_given(arguments, "output_format", None, str),
        overwrite=_given(arguments, "overwrite", False, bool),
    )


def _tool_error(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": True}


def _result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def read_message() -> dict[str, Any] | None:
    line = sys.stdin.buffer.readline()
    if not line:
        return None
    if line.lstrip().startswith(b"{"):
        return json.loads(line)
    headers: dict[str, str] = {}
    while line and line not in (b"\r\n", b"\n"):
        decoded = line.decode("ascii", "replace")
        if ":" in decoded:
            key, value = decoded.split(":", 1)
            headers[key.strip().lower()] = value.strip()
        line = sys.stdin.buffer.readline()
        if not line:
            return None
    length = int(headers.get("content-length", "0"))
    if length <= 0:
        return None
    body = sys.stdin.buffer.read(length)
    if len(body) < length:
        return None
    return json.loads(body)


def write_message(payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    sys.stdout.buffer.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii"))
    sys.stdout.buffer.write(body)
    sys.stdout.buffer.flush()


def serve() -> None:
    while True:
        try:
            message = read_message()
        except json.JSONDecodeError as exc:
            write_message(_error(None, -32700, f"parse error: {exc}"))
            continue
        if message is None:
            return
        response = handle(message)
        if response is not None:
            write_message(response)


if __name__ == "__main__":
    serve()
