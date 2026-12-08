"""Local render tool for an agent or a shell.

This calls the mutation engine directly. It does not start the website, the
account system, Redis, or Celery. A logo is never invented: pass a local image
or the render has no overlay.

Stdout is JSON for ``presets``, ``probe`` and ``mutate``. Errors go to stderr.
"""

from __future__ import annotations

import argparse
import json
import random
import shutil
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .config import settings
from .ffmpeg import MediaError, probe
from .mutator import MutationError, mutate
from .schemas import (
    PRESET_DEFAULTS,
    AssetKind,
    FrameRange,
    MutationOptions,
    OverlayMode,
    OverlayPosition,
    OverlaySettings,
    Preset,
    QualityTier,
)
from .storage import classify

PRESET_SUMMARY: dict[str, str] = {
    "stealth": "Smallest visible change. Breaks file hashes and strips provenance. No grain and no deep scramble.",
    "balanced": "Default. Crop, grain, color, pitch, and the mid-strength picture layers.",
    "aggressive": "Adds the per-frame deep scramble, frame blending, and the stronger signal layers.",
    "nuclear": "Everything on, including a horizontal mirror. Visible when the creative has text or a logo.",
}

OVERLAY_MODES: dict[str, str] = {
    "always": "On every frame. This is the default.",
    "intro": "Only the opening seconds (intro_seconds, default 3).",
    "ranges": "Only the source-frame ranges you list, like 0-29,90-120.",
    "flash_5": "5 source frames on, 5 off, repeating. Fast flashes can be a seizure risk.",
    "flash_3": "3 source frames on, 3 off, repeating. At 30fps that is 5 blinks a second.",
    "flash_custom": "Your own on and off frame counts, starting at flash_start_frame.",
}


class ToolError(Exception):
    """A problem the caller can fix, reported without a traceback."""


@dataclass
class RenderRequest:
    source: Path
    output: Path | None = None
    preset: str = "balanced"
    intensity: int | None = None
    seed: int | None = None
    variants: int = 1
    overlay: Path | None = None
    overlay_mode: str = "always"
    overlay_position: str = "bottom_right"
    overlay_scale_percent: float = 18.0
    overlay_opacity: float = 1.0
    intro_seconds: float = 3.0
    overlay_ranges: str = ""
    flash_on_frames: int = 5
    flash_off_frames: int = 5
    flash_start_frame: int = 0
    offset_x: int = 24
    offset_y: int = 24
    keep_resolution: bool = False
    quality: str = "auto"
    output_format: str | None = None
    overwrite: bool = False


def presets_payload() -> dict[str, Any]:
    rows = []
    for preset, defaults in PRESET_DEFAULTS.items():
        if preset.value not in PRESET_SUMMARY:
            continue
        rows.append({"id": preset.value, "summary": PRESET_SUMMARY[preset.value], "defaults": defaults})
    return {
        "presets": rows,
        "overlay_modes": [{"id": key, "summary": text} for key, text in OVERLAY_MODES.items()],
        "overlay_positions": [item.value for item in OverlayPosition],
        "limits": {
            "max_video_seconds": settings.video_max_duration,
            "variants_min": 1,
            "variants_max": 5,
            "overlay_formats": ["png", "jpg", "jpeg", "webp"],
            "note": (
                "Presets never include a logo. Pass an overlay image or the output has none. "
                "Overlay width is a percentage of the frame, not the image's pixel size. "
                "A logo is a still and is held for the whole clip."
            ),
        },
    }


def parse_ranges(text: str) -> list[FrameRange]:
    """Parse ``0-29,90-120`` into inclusive source-frame ranges."""

    ranges: list[FrameRange] = []
    for part in text.split(","):
        piece = part.strip()
        if not piece:
            continue
        start_text, separator, end_text = piece.partition("-")
        if not separator or not start_text.strip() or not end_text.strip():
            raise ToolError(f"frame range {piece!r} must look like 0-29")
        try:
            ranges.append(FrameRange(start_frame=int(start_text), end_frame=int(end_text)))
        except (TypeError, ValueError) as exc:
            raise ToolError(f"frame range {piece!r} must be two integers") from exc
    return ranges


def probe_media(path: Path) -> dict[str, Any]:
    source = _existing_file(path, "source")
    kind = classify(source.name)
    payload: dict[str, Any] = {
        "path": str(source),
        "kind": kind.value if kind else None,
        "size_bytes": source.stat().st_size,
        "max_video_seconds": settings.video_max_duration,
    }
    if kind is AssetKind.IMAGE:
        from PIL import Image

        with Image.open(source) as handle:
            payload["width"], payload["height"] = handle.size
        payload["duration_seconds"] = None
        return payload

    try:
        info = probe(source)
    except MediaError as exc:
        raise ToolError(str(exc)) from exc
    payload["duration_seconds"] = info.duration
    payload["has_audio"] = info.has_audio
    payload["format"] = info.format_name
    if info.video:
        payload["width"] = info.video.width
        payload["height"] = info.video.height
        payload["fps"] = info.video.fps
        payload["kind"] = AssetKind.VIDEO.value
    return payload


def render(request: RenderRequest) -> dict[str, Any]:
    source = _existing_file(request.source, "source")
    kind = classify(source.name)
    if kind is None:
        raise ToolError(f"{source.name} is not a video or image this tool can render")
    if request.variants < 1 or request.variants > 5:
        raise ToolError("variants must be from 1 to 5")

    options = _build_options(request)
    outputs = _output_paths(source, request.output, request.variants)
    if not request.overwrite:
        existing = [path for path in outputs if path.exists()]
        if existing:
            listed = ", ".join(str(path) for path in existing)
            raise ToolError(f"output already exists (pass overwrite to replace): {listed}")
    for path in outputs:
        path.parent.mkdir(parents=True, exist_ok=True)

    base_seed = request.seed if request.seed is not None else random.SystemRandom().randrange(2**31)
    rendered: list[dict[str, Any]] = []
    for index, target in enumerate(outputs):
        try:
            report = mutate(source, target, kind, options, seed=base_seed + index)
        except (MutationError, MediaError) as exc:
            raise ToolError(str(exc)) from exc
        rendered.append(
            {
                "path": str(report.output_path),
                "variant": index + 1,
                "seed": base_seed + index,
                "applied": report.applied,
                "metrics": report.metrics,
            }
        )
    return {
        "source": str(source),
        "kind": kind.value,
        "preset": options.preset.value,
        "overlay": str(request.overlay) if request.overlay else None,
        "outputs": rendered,
    }


def _build_options(request: RenderRequest) -> MutationOptions:
    try:
        preset = Preset(request.preset)
    except ValueError as exc:
        raise ToolError(f"unknown preset {request.preset!r}; use stealth, balanced, aggressive, or nuclear") from exc
    try:
        quality = QualityTier(request.quality)
    except ValueError as exc:
        raise ToolError(f"unknown quality {request.quality!r}; use auto, high, balanced, or compact") from exc

    overlay = OverlaySettings(enabled=False)
    if request.overlay is not None:
        overlay_path = _existing_file(request.overlay, "overlay")
        if classify(overlay_path.name) is not AssetKind.IMAGE:
            raise ToolError("the overlay must be a PNG, JPG, or WEBP")
        try:
            overlay = OverlaySettings(
                enabled=True,
                mode=OverlayMode(request.overlay_mode),
                position=OverlayPosition(request.overlay_position),
                offset_x=request.offset_x,
                offset_y=request.offset_y,
                scale_percent=request.overlay_scale_percent,
                opacity=request.overlay_opacity,
                intro_seconds=request.intro_seconds,
                ranges=parse_ranges(request.overlay_ranges),
                flash_on_frames=request.flash_on_frames,
                flash_off_frames=request.flash_off_frames,
                flash_start_frame=request.flash_start_frame,
            )
        except (ValueError, ValidationError) as exc:
            raise ToolError(str(exc)) from exc
        overlay.image_filename = _stage_overlay(overlay_path)

    kwargs: dict[str, Any] = {
        "preset": preset,
        "overlay": overlay,
        "keep_resolution": request.keep_resolution,
        "quality": quality,
    }
    if request.intensity is not None:
        kwargs["intensity"] = request.intensity
    if request.seed is not None:
        kwargs["seed"] = request.seed
    if request.output_format:
        kwargs["output_format"] = request.output_format
    try:
        return MutationOptions(**kwargs).resolved()
    except ValidationError as exc:
        raise ToolError(str(exc)) from exc


def _stage_overlay(path: Path) -> str:
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    stored = f"overlay_{uuid.uuid4().hex}{path.suffix.lower()}"
    shutil.copyfile(path, settings.uploads_dir / stored)
    return stored


def _output_paths(source: Path, output: Path | None, variants: int) -> list[Path]:
    base = output if output is not None else source.with_name(f"{source.stem}flow{source.suffix}")
    base = base.expanduser().resolve()
    paths = [base]
    for index in range(2, variants + 1):
        paths.append(base.with_name(f"{base.stem}-{index}{base.suffix}"))
    return paths


def _existing_file(path: Path, label: str) -> Path:
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise ToolError(f"{label} file not found: {resolved}")
    return resolved


def _emit(payload: dict[str, Any]) -> None:
    json.dump(payload, sys.stdout, indent=2, default=str)
    sys.stdout.write("\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="proteusflow",
        description="Render a camouflaged copy of a local video or image. No website required.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("presets", help="List camouflage presets and overlay timing modes.")

    probe = sub.add_parser("probe", help="Report duration, size, and resolution for one file.")
    probe.add_argument("source", type=Path)

    mutate_cmd = sub.add_parser("mutate", help="Render one file. Prints JSON with the output paths.")
    mutate_cmd.add_argument("source", type=Path)
    mutate_cmd.add_argument("-o", "--output", type=Path, help="Output path. Default is the source name plus 'flow'.")
    mutate_cmd.add_argument("--preset", default="balanced", choices=sorted(PRESET_SUMMARY))
    mutate_cmd.add_argument("--intensity", type=int, help="0 to 100. Omit to use the preset's intensity.")
    mutate_cmd.add_argument("--seed", type=int)
    mutate_cmd.add_argument("--variants", type=int, default=1)
    mutate_cmd.add_argument("--overlay", type=Path, help="Logo image. PNG keeps transparency. Omit for no logo.")
    mutate_cmd.add_argument("--overlay-mode", default="always", choices=sorted(OVERLAY_MODES))
    mutate_cmd.add_argument("--overlay-position", default="bottom_right", choices=[item.value for item in OverlayPosition])
    mutate_cmd.add_argument("--overlay-scale", type=float, default=18.0, help="Logo width as a percent of the frame.")
    mutate_cmd.add_argument("--overlay-opacity", type=float, default=1.0)
    mutate_cmd.add_argument("--intro-seconds", type=float, default=3.0)
    mutate_cmd.add_argument("--overlay-ranges", default="", help="Inclusive source frames, like 0-29,90-120.")
    mutate_cmd.add_argument("--flash-on", type=int, default=5)
    mutate_cmd.add_argument("--flash-off", type=int, default=5)
    mutate_cmd.add_argument("--flash-start", type=int, default=0)
    mutate_cmd.add_argument("--offset-x", type=int, default=24)
    mutate_cmd.add_argument("--offset-y", type=int, default=24)
    mutate_cmd.add_argument("--keep-resolution", action="store_true")
    mutate_cmd.add_argument("--quality", default="auto", choices=[item.value for item in QualityTier])
    mutate_cmd.add_argument("--format", dest="output_format", default=None)
    mutate_cmd.add_argument("--overwrite", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "presets":
            _emit(presets_payload())
            return 0
        if args.command == "probe":
            _emit(probe_media(args.source))
            return 0
        _emit(
            render(
                RenderRequest(
                    source=args.source,
                    output=args.output,
                    preset=args.preset,
                    intensity=args.intensity,
                    seed=args.seed,
                    variants=args.variants,
                    overlay=args.overlay,
                    overlay_mode=args.overlay_mode,
                    overlay_position=args.overlay_position,
                    overlay_scale_percent=args.overlay_scale,
                    overlay_opacity=args.overlay_opacity,
                    intro_seconds=args.intro_seconds,
                    overlay_ranges=args.overlay_ranges,
                    flash_on_frames=args.flash_on,
                    flash_off_frames=args.flash_off,
                    flash_start_frame=args.flash_start,
                    offset_x=args.offset_x,
                    offset_y=args.offset_y,
                    keep_resolution=args.keep_resolution,
                    quality=args.quality,
                    output_format=args.output_format,
                    overwrite=args.overwrite,
                )
            )
        )
        return 0
    except ToolError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
