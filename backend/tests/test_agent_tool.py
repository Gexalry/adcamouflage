"""The local agent tool: presets, overlay wiring, a still render, and MCP framing."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

from app.agent_tool import RenderRequest, ToolError, parse_ranges, presets_payload, render
from app.mcp_server import handle, write_message

ROOT = Path(__file__).resolve().parents[2]


def test_presets_do_not_invent_a_logo():
    payload = presets_payload()
    names = {row["id"] for row in payload["presets"]}
    assert names == {"stealth", "balanced", "aggressive", "nuclear"}
    assert "logo" in payload["limits"]["note"].lower()
    assert payload["limits"]["max_video_seconds"] > 0


def test_frame_ranges_reject_a_bare_number():
    parsed = parse_ranges("0-29, 90-120")
    assert [(item.start_frame, item.end_frame) for item in parsed] == [(0, 29), (90, 120)]
    with pytest.raises(ToolError):
        parse_ranges("12")


def test_render_still_with_overlay_uses_preset_and_writes_flow_name(tmp_path: Path):
    source = tmp_path / "frame.png"
    Image.new("RGB", (64, 48), (20, 40, 80)).save(source)
    logo = tmp_path / "logo.png"
    Image.new("RGBA", (16, 16), (255, 0, 0, 180)).save(logo)

    result = render(
        RenderRequest(
            source=source,
            preset="stealth",
            seed=7,
            overlay=logo,
            overlay_mode="intro",
            intro_seconds=1.5,
        )
    )

    output = Path(result["outputs"][0]["path"])
    assert result["preset"] == "stealth"
    assert output.name == "frameflow.png"
    assert output.is_file() and output.stat().st_size > 0
    assert any("overlay" in line for line in result["outputs"][0]["applied"])


def test_render_refuses_to_replace_an_existing_file(tmp_path: Path):
    source = tmp_path / "frame.png"
    Image.new("RGB", (32, 32), (1, 2, 3)).save(source)
    target = tmp_path / "done.png"
    target.write_bytes(b"already")
    with pytest.raises(ToolError, match="overwrite"):
        render(RenderRequest(source=source, output=target, preset="stealth", seed=1))


def test_mcp_lists_tools_and_rejects_a_missing_file():
    init = handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        }
    )
    assert init is not None
    assert init["result"]["serverInfo"]["name"] == "proteusflow"
    assert handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

    listed = handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert listed is not None
    names = {tool["name"] for tool in listed["result"]["tools"]}
    assert names == {"proteusflow_presets", "proteusflow_probe", "proteusflow_mutate"}

    missing = handle(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "proteusflow_probe", "arguments": {"path": "/no/such/file.mp4"}},
        }
    )
    assert missing is not None
    assert missing["result"]["isError"] is True


def _read_frame(stream) -> dict:
    headers: dict[str, str] = {}
    while True:
        line = stream.readline()
        if not line:
            raise AssertionError("server closed stdout before a frame")
        if line in (b"\r\n", b"\n"):
            break
        key, value = line.decode().split(":", 1)
        headers[key.strip().lower()] = value.strip()
    length = int(headers["content-length"])
    return json.loads(stream.read(length))


def test_mcp_framing_round_trip():
    backend = ROOT / "backend"
    process = subprocess.Popen(
        [sys.executable, "-m", "app.mcp_server"],
        cwd=backend,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdin is not None and process.stdout is not None
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}
    ).encode()
    process.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
    process.stdin.flush()
    try:
        reply = _read_frame(process.stdout)
    finally:
        process.kill()
        process.wait(timeout=10)

    assert reply["id"] == 1
    assert reply["result"]["protocolVersion"] == "2024-11-05"


def test_write_message_is_content_length_framed(capsys: pytest.CaptureFixture[str]):
    write_message({"jsonrpc": "2.0", "id": 4, "result": {}})
    raw = capsys.readouterr().out
    assert raw.startswith("Content-Length:")
    assert '"id": 4' in raw
