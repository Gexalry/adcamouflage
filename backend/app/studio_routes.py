"""Studio localization endpoints: SRT parse, ASR transcription, ad translation, voice previews, and admin AI config."""

from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Annotated, Any

import aiofiles
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from . import localize_ai
from .accounts import require_admin, require_studio_user
from .activity import log_activity
from .captions import cues_to_srt, parse_subtitles, rechunk_cues
from .config import settings
from .db import User, get_db
from .plan_features import locked_features
from .schemas import AssetKind, CaptionCue, CaptionTemplate, DubQualityMode, new_id
from .storage import StorageError, classify, resolve_within, sanitize_filename

logger = logging.getLogger(__name__)

studio_router = APIRouter(prefix="/api/v1/studio", tags=["studio-localization"])
admin_ai_router = APIRouter(
    prefix="/api/v1/admin/ai",
    tags=["admin-ai"],
    dependencies=[Depends(require_admin)],
)

_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict[tuple[str, int], deque[float]] = defaultdict(deque)
_CHUNK_SIZE = 1024 * 1024


def _enforce_rate_limit(bucket: str, user_id: int, *, limit: int, window_seconds: int = 300) -> None:
    now = time.monotonic()
    key = (bucket, user_id)
    with _RATE_LOCK:
        q = _RATE_BUCKETS[key]
        cutoff = now - window_seconds
        while q and q[0] < cutoff:
            q.popleft()
        if len(q) >= limit:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many studio AI requests in a short window. Please wait a minute and retry.",
            )
        q.append(now)


def _reset_rate_limits_for_tests() -> None:
    with _RATE_LOCK:
        _RATE_BUCKETS.clear()


class ParseSrtIn(BaseModel):
    srt: str = Field(min_length=1, max_length=250_000)
    max_words_per_line: int = Field(default=3, ge=1, le=8)


class ExportSrtIn(BaseModel):
    cues: list[CaptionCue] = Field(default_factory=list, max_length=600)


class TranslateIn(BaseModel):
    cues: list[CaptionCue] = Field(min_length=1, max_length=600)
    target_languages: list[str] = Field(min_length=1, max_length=5)
    source_language: str | None = Field(default=None, max_length=24)
    brand_terms: list[str] = Field(default_factory=list, max_length=30)
    pacing_match: bool = True


class VoicePreviewIn(BaseModel):
    voice_id: str = Field(default="match_original", min_length=1, max_length=120)
    language: str = Field(default="en-US", min_length=2, max_length=24)
    text: str = Field(default="", max_length=320)
    style_hint: str = Field(default="", max_length=200)
    quality_mode: DubQualityMode = DubQualityMode.STUDIO


class AdminAiConfigUpdate(BaseModel):
    gemini_api_key: str | None = Field(default=None, max_length=400)
    clear_api_key: bool = False
    transcribe_model: str | None = Field(default=None, max_length=80)
    translate_model: str | None = Field(default=None, max_length=80)
    tts_model: str | None = Field(default=None, max_length=80)
    tts_lite_model: str | None = Field(default=None, max_length=80)
    vocal_split_enabled: bool | None = None
    public_enabled: bool | None = None


def _require_studio_public(db: Session, user: User) -> None:
    if not user.is_admin and not localize_ai.is_localization_public(db):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")


@studio_router.get("/capabilities")
def studio_capabilities(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Return non-secret localization capabilities, supported languages, templates & voices."""

    cfg = localize_ai.get_ai_config(db)
    if not cfg["public_enabled"]:
        return {
            "public_enabled": False,
            "configured": False,
            "languages": [],
            "templates": [],
            "curated_voices": [],
        }
    return {
        "public_enabled": True,
        "configured": cfg["configured"],
        "languages": [
            {
                "code": entry.code,
                "label": entry.label,
                "native_label": entry.native_label,
                "rtl": entry.rtl,
                "dialect_note": entry.dialect_note,
                "default_voice": entry.default_voice,
            }
            for entry in localize_ai.LANGUAGE_CATALOG
        ],
        "templates": [
            {"id": CaptionTemplate.HORMOZI.value, "label": "Hormozi Punch", "hint": "Bold word-by-word pop with high contrast"},
            {"id": CaptionTemplate.VIRAL_POP.value, "label": "Creator Pop", "hint": "Clean bright highlight for fast UGC hooks"},
            {"id": CaptionTemplate.UGC_PILL.value, "label": "UGC Pill Box", "hint": "Soft dark backdrop box over bright scenes"},
            {"id": CaptionTemplate.BOLD_HOOK.value, "label": "Offer Bar", "hint": "High-impact spotlight box for offer CTAs"},
            {"id": CaptionTemplate.MINIMAL_PRO.value, "label": "Minimal Clean", "hint": "Subtle luxury editorial captions"},
        ],
        "curated_voices": [dict(v) for v in localize_ai.CURATED_STUDIO_VOICES],
    }


@studio_router.get("/voices")
def studio_voices(
    user: User = Depends(require_studio_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Return curated voices plus Extended Voice Library entries when configured."""

    _require_studio_public(db, user)
    api_key = localize_ai.resolve_api_key(db)
    voices = localize_ai.list_extended_voices(api_key or None)
    return {"voices": voices, "extended_loaded": bool(api_key)}


@studio_router.post("/parse-srt")
def studio_parse_srt(
    payload: ParseSrtIn,
    user: User = Depends(require_studio_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Parse user-supplied ``.srt`` or ``.vtt`` captions into studio cues (no AI required)."""

    _require_studio_public(db, user)
    cues = parse_subtitles(payload.srt)
    if not cues:
        raise HTTPException(
            status_code=422,
            detail="Could not find valid timestamps in that subtitle file. Upload standard SRT or WebVTT text.",
        )
    chunked = rechunk_cues(cues, payload.max_words_per_line)
    return {"cues": [c.model_dump() for c in chunked]}


@studio_router.post("/export-srt")
def studio_export_srt(
    payload: ExportSrtIn,
    user: User = Depends(require_studio_user),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Convert studio cues back into standard downloadable SRT text."""

    _require_studio_public(db, user)
    return {"srt": cues_to_srt(payload.cues)}


@studio_router.post("/transcribe")
async def studio_transcribe(
    file: Annotated[UploadFile, File(description="Video clip to transcribe.")],
    language_hint: Annotated[str, Form()] = "original",
    max_words_per_line: Annotated[int, Form()] = 3,
    brand_terms: Annotated[str, Form()] = "",
    user: User = Depends(require_studio_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Extract compact audio and return editable word-timestamp captions + speaker profile."""

    _require_studio_public(db, user)
    _enforce_rate_limit("transcribe", user.id, limit=18, window_seconds=300)

    safe_name = sanitize_filename(file.filename or "clip.mp4")
    kind = classify(safe_name, file.content_type)
    if kind is not AssetKind.VIDEO:
        await file.close()
        raise HTTPException(status_code=422, detail="Upload a video clip to auto-transcribe audio.")

    temp_name = f"asr_{new_id('clip')}{Path(safe_name).suffix.lower() or '.mp4'}"
    temp_path = resolve_within(settings.work_dir, temp_name)
    written = 0
    try:
        async with aiofiles.open(temp_path, "wb") as handle:
            while True:
                chunk = await file.read(_CHUNK_SIZE)
                if not chunk:
                    break
                written += len(chunk)
                if written > settings.max_upload_bytes:
                    raise StorageError(f"file exceeds the {settings.max_upload_mb}MB limit")
                await handle.write(chunk)
        await file.close()
        if written == 0:
            raise HTTPException(status_code=422, detail="The uploaded clip was empty.")

        terms = [t.strip() for t in brand_terms.split(",") if t.strip()][:30]
        try:
            result = localize_ai.transcribe_media(
                temp_path,
                settings.work_dir,
                db=db,
                language_hint=language_hint,
                max_words_per_cue=max(1, min(8, int(max_words_per_line))),
                brand_terms=terms,
            )
        except localize_ai.LocalizationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return result
    finally:
        temp_path.unlink(missing_ok=True)


@studio_router.post("/translate")
def studio_translate(
    payload: TranslateIn,
    user: User = Depends(require_studio_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Translate timed cues into one or more target e-commerce markets & Arabic dialects."""

    _require_studio_public(db, user)
    _enforce_rate_limit("translate", user.id, limit=30, window_seconds=300)

    locked = locked_features(db, user)
    clean_targets: list[str] = []
    for code in payload.target_languages:
        cleaned = (code or "").strip()
        if cleaned and cleaned not in clean_targets:
            clean_targets.append(cleaned)
    if len(clean_targets) > 1 and "multi_platform" in locked:
        raise HTTPException(
            status_code=403,
            detail="Multi-market batch translation unlocks on Pro and Max plans. Starter translates one language at a time.",
        )

    translations: dict[str, list[dict[str, Any]]] = {}
    for target in clean_targets:
        try:
            res = localize_ai.translate_cues(
                payload.cues,
                target,
                db=db,
                source_language=payload.source_language,
                brand_terms=payload.brand_terms,
                pacing_match=payload.pacing_match,
            )
        except localize_ai.LocalizationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        translations[target] = [c.model_dump() for c in res]

    return {"translations": translations}


@studio_router.post("/voice-preview")
def studio_voice_preview(
    payload: VoicePreviewIn,
    user: User = Depends(require_studio_user),
    db: Session = Depends(get_db),
) -> Response:
    """Return a short WAV audition clip for a studio voice before spending render tokens."""

    _require_studio_public(db, user)
    _enforce_rate_limit("voice_preview", user.id, limit=40, window_seconds=300)
    try:
        wav_bytes = localize_ai.synthesize_voice_preview(
            payload.voice_id,
            payload.language,
            text=payload.text,
            style_hint=payload.style_hint,
            quality_mode=payload.quality_mode,
            db=db,
        )
    except localize_ai.LocalizationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return Response(content=wav_bytes, media_type="audio/wav")


@admin_ai_router.get("/config")
def admin_get_ai_config(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Inspect studio AI key presence and configured model choices (key never returned)."""

    return localize_ai.get_ai_config(db)


@admin_ai_router.put("/config")
def admin_put_ai_config(
    payload: AdminAiConfigUpdate,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Update studio AI key, model selection, or vocal stem separation toggle."""

    patch: dict[str, Any] = {}
    changes: list[str] = []
    if payload.clear_api_key:
        patch["gemini_api_key"] = None
        changes.append("cleared stored key")
    elif payload.gemini_api_key is not None and payload.gemini_api_key.strip():
        patch["gemini_api_key"] = payload.gemini_api_key.strip()
        changes.append("updated AI key")
    for field in ("transcribe_model", "translate_model", "tts_model", "tts_lite_model"):
        val = getattr(payload, field)
        if val is not None and val.strip():
            patch[field] = val.strip()
            changes.append(f"{field}={val.strip()}")
    if payload.vocal_split_enabled is not None:
        patch["vocal_split_enabled"] = payload.vocal_split_enabled
        changes.append(f"vocal_split={payload.vocal_split_enabled}")
    if payload.public_enabled is not None:
        patch["public_enabled"] = payload.public_enabled
        changes.append(f"public_enabled={payload.public_enabled}")

    out = localize_ai.save_ai_config(db, patch)
    if changes:
        log_activity(db, admin.id, "admin", f"Studio AI settings updated: {', '.join(changes)}")
    return out


@admin_ai_router.post("/test")
def admin_test_ai_config(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Verify the configured AI key with a tiny voice check and return safe diagnostic info."""

    try:
        wav = localize_ai.synthesize_voice_preview(
            "Kore",
            "en-US",
            text="Ready.",
            quality_mode=DubQualityMode.FAST,
            db=db,
        )
    except localize_ai.LocalizationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True, "sample_bytes": len(wav), "message": "Voice & Caption AI engine verified and ready."}
