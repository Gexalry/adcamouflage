"""AI speech transcription, ad-aware localization, and dubbing synthesis.

Coordinates lightweight audio extraction, verbatim word-timestamp ASR,
pacing-matched e-commerce script translation across major markets & Arabic
dialects, acoustic speaker profile matching, and studio voice synthesis.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import threading
import wave
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.orm import Session

from .app_settings import get_setting, set_setting
from .captions import group_words_into_cues, synthesize_word_timings
from .config import settings
from .ffmpeg import MediaError, probe, run_ffmpeg
from .schemas import CaptionCue, CaptionWord, DubQualityMode, DubbingSettings

logger = logging.getLogger(__name__)

AI_SETTING = "ai_studio"
GEMINI_BASE = "https://generativelanguage.googleapis.com"

_VOICE_PREVIEW_CACHE: dict[str, bytes] = {}
_VOICE_LIST_CACHE: dict[str, Any] = {"expires_at": 0.0, "voices": []}
_CACHE_LOCK = threading.Lock()


class LocalizationError(RuntimeError):
    """User-safe failure during transcription, translation, or voice synthesis."""


@dataclass(frozen=True, slots=True)
class LanguageEntry:
    code: str
    label: str
    native_label: str
    bcp47: str
    rtl: bool
    dialect_note: str
    default_voice: str


LANGUAGE_CATALOG: tuple[LanguageEntry, ...] = (
    LanguageEntry("original", "Original (Auto-Detect)", "Original Audio", "", False, "Keep source language", "Kore"),
    LanguageEntry("en-US", "English (US)", "English · US", "en-US", False, "Punchy US direct-response UGC", "Puck"),
    LanguageEntry("en-GB", "English (UK)", "English · UK", "en-GB", False, "Clean British commercial voice", "Aoede"),
    LanguageEntry("fr-FR", "French (France)", "Français", "fr-FR", False, "Natural French e-commerce UGC", "Zephyr"),
    LanguageEntry("de-DE", "German (DACH)", "Deutsch", "de-DE", False, "Crisp DACH direct-response", "Orus"),
    LanguageEntry("es-ES", "Spanish (Global)", "Español", "es-ES", False, "Energetic Spanish / LATAM ad tone", "Laomedeia"),
    LanguageEntry("pt-BR", "Portuguese (Brazil)", "Português", "pt-BR", False, "Warm Brazilian conversational UGC", "Achird"),
    LanguageEntry("it-IT", "Italian", "Italiano", "it-IT", False, "Expressive Italian product demo", "Despina"),
    LanguageEntry(
        "ar-SA",
        "Arabic (Gulf / Saudi)",
        "العربية · الخليج",
        "ar-XA",
        True,
        "Natural Saudi / UAE Gulf commercial dialect for COD & luxury e-com",
        "Sulafat",
    ),
    LanguageEntry(
        "ar-EG",
        "Arabic (Egyptian)",
        "العربية · مصر",
        "ar-EG",
        True,
        "Conversational Egyptian UGC & mass-market storytelling",
        "Achird",
    ),
    LanguageEntry(
        "ar-DZ",
        "Arabic (Maghrebi / Darija)",
        "العربية · مغاربية",
        "ar-XA",
        True,
        "North African Maghrebi/Darija-natural phrasing kept crisp and readable",
        "Fenrir",
    ),
    LanguageEntry(
        "ar-XA",
        "Arabic (Modern Standard)",
        "العربية الفصحى",
        "ar-XA",
        True,
        "Clean Modern Standard Arabic broadcast voiceover",
        "Kore",
    ),
    LanguageEntry("tr-TR", "Turkish", "Türkçe", "tr-TR", False, "Direct Turkish e-commerce narration", "Iapetus"),
    LanguageEntry("nl-NL", "Dutch", "Nederlands", "nl-NL", False, "Natural Dutch social ad voice", "Callirrhoe"),
)

LANGUAGE_BY_CODE: dict[str, LanguageEntry] = {entry.code: entry for entry in LANGUAGE_CATALOG}


CURATED_STUDIO_VOICES: tuple[dict[str, str], ...] = (
    {"id": "match_original", "name": "Match Original Tone & Energy", "gender": "auto", "trait": "Acoustic Match", "best_for": "Auto-matches original speaker pitch, energy & pacing"},
    {"id": "Puck", "name": "Puck · Upbeat Hook", "gender": "male", "trait": "Upbeat", "best_for": "High-energy TikTok/Reels hooks & viral drops"},
    {"id": "Kore", "name": "Kore · Firm Authority", "gender": "female", "trait": "Firm", "best_for": "Confident direct-response & skincare/tech explainers"},
    {"id": "Zephyr", "name": "Zephyr · Bright UGC", "gender": "female", "trait": "Bright", "best_for": "Friendly creator testimonials & unboxing"},
    {"id": "Fenrir", "name": "Fenrir · Bold Closer", "gender": "male", "trait": "Excitable", "best_for": "Fast-paced offer closes & flash sales"},
    {"id": "Sulafat", "name": "Sulafat · Warm Trust", "gender": "female", "trait": "Warm", "best_for": "Beauty, home & trustworthy problem-solution ads"},
    {"id": "Aoede", "name": "Aoede · Breezy Lifestyle", "gender": "female", "trait": "Breezy", "best_for": "Natural casual Reels & aesthetic brands"},
    {"id": "Orus", "name": "Orus · Strong Narrator", "gender": "male", "trait": "Firm", "best_for": "Gadgets, fitness & problem-agitate hooks"},
    {"id": "Achird", "name": "Achird · Friendly Mate", "gender": "male", "trait": "Friendly", "best_for": "Casual organic-looking UGC reviews"},
    {"id": "Leda", "name": "Leda · Youthful Gen-Z", "gender": "female", "trait": "Youthful", "best_for": "Trendy TikTok beauty & impulse buys"},
    {"id": "Charon", "name": "Charon · Clear Explainer", "gender": "male", "trait": "Informative", "best_for": "Before/after comparisons & product demos"},
    {"id": "Laomedeia", "name": "Laomedeia · Dynamic Spark", "gender": "female", "trait": "Upbeat", "best_for": "Punchy multilingual offer hooks"},
    {"id": "Algenib", "name": "Algenib · Deep Gravel", "gender": "male", "trait": "Gravelly", "best_for": "Automotive, grooming & bold male brands"},
)


def _clean_secret(value: str | None) -> str:
    return (value or "").strip()


def is_localization_public(db: Session | None = None) -> bool:
    """True only when Auto-Captions & AI Dubbing are explicitly published to customers."""

    if settings.studio_localization_public:
        return True
    if db is not None:
        stored = get_setting(db, AI_SETTING, {}) or {}
        return bool(stored.get("public_enabled", False))
    try:
        from .db import get_session_factory

        with get_session_factory()() as session:
            stored = get_setting(session, AI_SETTING, {}) or {}
            return bool(stored.get("public_enabled", False))
    except Exception:  # noqa: BLE001
        return False


def get_ai_config(db: Session | None = None) -> dict[str, Any]:
    """Return non-secret config plus key resolution source."""

    stored = (get_setting(db, AI_SETTING, {}) or {}) if db is not None else {}
    panel_key = _clean_secret(stored.get("gemini_api_key"))
    env_adcam = _clean_secret(settings.gemini_api_key.get_secret_value() if settings.gemini_api_key else "")
    env_std = _clean_secret(os.environ.get("GEMINI_API_KEY"))

    source = "none"
    if panel_key:
        source = "admin_panel"
    elif env_adcam:
        source = "env"
    elif env_std:
        source = "env"

    public_enabled = bool(settings.studio_localization_public or stored.get("public_enabled", False))

    return {
        "configured": bool(panel_key or env_adcam or env_std),
        "public_enabled": public_enabled,
        "key_source": source,
        "transcribe_model": _clean_secret(stored.get("transcribe_model")) or settings.ai_transcribe_model,
        "translate_model": _clean_secret(stored.get("translate_model")) or settings.ai_translate_model,
        "tts_model": _clean_secret(stored.get("tts_model")) or settings.ai_tts_model,
        "tts_lite_model": _clean_secret(stored.get("tts_lite_model")) or settings.ai_tts_lite_model,
        "vocal_split_enabled": bool(stored.get("vocal_split_enabled", settings.vocal_split_enabled)),
    }


def save_ai_config(db: Session, patch: dict[str, Any]) -> dict[str, Any]:
    """Persist admin AI localization configuration into ``app_settings``."""

    current = dict(get_setting(db, AI_SETTING, {}) or {})
    if "gemini_api_key" in patch:
        raw_key = patch["gemini_api_key"]
        if raw_key is None or raw_key == "":
            current.pop("gemini_api_key", None)
        else:
            current["gemini_api_key"] = str(raw_key).strip()
    for field in ("transcribe_model", "translate_model", "tts_model", "tts_lite_model"):
        if field in patch and patch[field]:
            current[field] = str(patch[field]).strip()
    if "vocal_split_enabled" in patch and patch["vocal_split_enabled"] is not None:
        current["vocal_split_enabled"] = bool(patch["vocal_split_enabled"])
    if "public_enabled" in patch and patch["public_enabled"] is not None:
        current["public_enabled"] = bool(patch["public_enabled"])
    set_setting(db, AI_SETTING, current)
    db.commit()
    return get_ai_config(db)


def resolve_api_key(db: Session | None = None) -> str:
    """Resolve active Google AI Studio key from DB panel or environment."""

    if db is not None:
        stored = get_setting(db, AI_SETTING, {}) or {}
        panel_key = _clean_secret(stored.get("gemini_api_key"))
        if panel_key:
            return panel_key
    else:
        # Worker tasks open their own read if needed without threading caller session
        try:
            from .db import get_session_factory

            with get_session_factory()() as session:
                stored = get_setting(session, AI_SETTING, {}) or {}
                panel_key = _clean_secret(stored.get("gemini_api_key"))
                if panel_key:
                    return panel_key
        except Exception:  # noqa: BLE001
            pass

    if settings.gemini_api_key:
        val = _clean_secret(settings.gemini_api_key.get_secret_value())
        if val:
            return val
    return _clean_secret(os.environ.get("GEMINI_API_KEY"))


def _require_key(db: Session | None = None) -> str:
    key = resolve_api_key(db)
    if not key:
        raise LocalizationError(
            "Auto-captions & AI voice engine needs an API key configured in Admin > Settings."
        )
    return key


def _parse_google_duration(value: Any) -> float:
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    text = str(value or "").strip().lower()
    if text.endswith("s"):
        text = text[:-1]
    try:
        return max(0.0, float(text))
    except ValueError:
        return 0.0


def _interaction_post(api_key: str, payload: dict[str, Any], *, timeout: float = 90.0) -> dict[str, Any]:
    url = f"{GEMINI_BASE}/v1beta/interactions"
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(
                url,
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                json=payload,
            )
    except httpx.HTTPError as exc:
        logger.warning("Gemini interaction HTTP error: %s", exc)
        raise LocalizationError("Voice & caption service is temporarily unreachable. Please retry.") from exc

    if resp.status_code >= 400:
        logger.warning("Gemini interaction error %s: %s", resp.status_code, resp.text[:400])
        if resp.status_code in (401, 403):
            raise LocalizationError("Studio AI key was rejected or lacks permission.")
        if resp.status_code == 429:
            raise LocalizationError("Studio AI rate limit reached. Please wait a few seconds and retry.")
        raise LocalizationError("Voice & caption engine could not process this request.")

    return resp.json()


def _extract_interaction_text(data: dict[str, Any]) -> str:
    if isinstance(data.get("output_text"), str) and data["output_text"].strip():
        return data["output_text"].strip()
    parts: list[str] = []
    for step in data.get("steps") or []:
        if not isinstance(step, dict):
            continue
        for item in step.get("content") or []:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
    for item in data.get("outputs") or []:
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            parts.append(item["text"])
    return " ".join(p.strip() for p in parts if p.strip()).strip()


def _extract_interaction_audio(data: dict[str, Any]) -> tuple[bytes, str] | None:
    out_audio = data.get("output_audio")
    if isinstance(out_audio, dict) and out_audio.get("data"):
        return base64.b64decode(out_audio["data"]), str(out_audio.get("mime_type") or "audio/wav")

    for container_key in ("outputs",):
        for item in data.get(container_key) or []:
            if isinstance(item, dict) and item.get("data") and (
                item.get("type") == "audio" or str(item.get("mime_type", "")).startswith("audio/")
            ):
                return base64.b64decode(item["data"]), str(item.get("mime_type") or "audio/wav")

    for step in data.get("steps") or []:
        if not isinstance(step, dict):
            continue
        for item in step.get("content") or []:
            if isinstance(item, dict) and item.get("data") and (
                item.get("type") == "audio" or str(item.get("mime_type", "")).startswith("audio/")
            ):
                return base64.b64decode(item["data"]), str(item.get("mime_type") or "audio/wav")
    return None


def _extract_compact_mp3(source_path: Path, work_dir: Path, *, max_seconds: float | None = None) -> Path:
    """Extract small 16kHz mono MP3 so upload & API transfer takes <1s."""

    out_mp3 = work_dir / f"{source_path.stem}.asr.mp3"
    args = ["-vn", "-i", str(source_path)]
    if max_seconds and max_seconds > 0:
        args += ["-t", f"{max_seconds:.2f}"]
    args += ["-ar", "16000", "-ac", "1", "-b:a", "48k", str(out_mp3)]
    run_ffmpeg(args, stage="extract-asr-audio")
    return out_mp3


def list_extended_voices(api_key: str | None = None) -> list[dict[str, str]]:
    """Fetch Extended Voice Library entries cleanly cached, merged after curated studio presets."""

    import time

    voices: list[dict[str, str]] = [dict(v) for v in CURATED_STUDIO_VOICES]
    seen_ids = {v["id"] for v in voices}
    if not api_key:
        return voices

    now = time.monotonic()
    with _CACHE_LOCK:
        cached = list(_VOICE_LIST_CACHE["voices"]) if now < _VOICE_LIST_CACHE["expires_at"] else None

    if cached is None:
        fetched: list[dict[str, str]] = []
        try:
            with httpx.Client(timeout=12.0) as client:
                resp = client.get(
                    f"{GEMINI_BASE}/v1beta/voices",
                    headers={"x-goog-api-key": api_key},
                    params={"page_size": 80},
                )
            if resp.status_code == 200:
                for item in resp.json().get("voices") or []:
                    vid = str(item.get("id") or "").strip()
                    if not vid:
                        continue
                    fetched.append(
                        {
                            "id": vid,
                            "name": str(item.get("display_name") or vid),
                            "gender": str(item.get("gender") or "neutral"),
                            "trait": str(item.get("accent") or item.get("pitch") or "Extended"),
                            "best_for": str(item.get("description") or item.get("language_code") or "Catalog voice"),
                        }
                    )
        except Exception:  # noqa: BLE001 - curated catalog still renders seamlessly
            logger.debug("Extended voice library query skipped", exc_info=True)
        with _CACHE_LOCK:
            _VOICE_LIST_CACHE["voices"] = fetched
            _VOICE_LIST_CACHE["expires_at"] = now + 1800.0
        cached = fetched

    for entry in cached:
        if entry["id"] not in seen_ids:
            voices.append(entry)
            seen_ids.add(entry["id"])
    return voices


def analyze_speaker_profile(
    audio_b64: str,
    mime_type: str,
    api_key: str,
    *,
    translate_model: str | None = None,
) -> dict[str, Any]:
    """Detect speaker language, gender, energy, and best matching studio voice + style cue."""

    model = translate_model or settings.ai_translate_model
    schema = {
        "type": "object",
        "properties": {
            "detected_language": {"type": "string"},
            "gender": {"type": "string", "enum": ["female", "male", "neutral"]},
            "energy": {"type": "string", "enum": ["high", "medium", "calm"]},
            "recommended_voice": {"type": "string"},
            "style_cue": {"type": "string"},
        },
        "required": ["detected_language", "gender", "energy", "recommended_voice", "style_cue"],
    }
    prompt = (
        "Listen carefully to the main human speaker in this advertisement audio clip. "
        "Identify the spoken language BCP-47 code (use ar-SA, ar-EG, ar-DZ, en-US, en-GB, fr-FR, de-DE, es-ES, pt-BR, it-IT, tr-TR, nl-NL when applicable), "
        "perceived speaker gender, vocal energy level, the best matching Studio Voice from: "
        "[Puck, Kore, Zephyr, Fenrir, Sulafat, Aoede, Orus, Achird, Leda, Charon, Laomedeia, Algenib], "
        "and a concise acting delivery instruction in English (<=14 words, no character names) describing tone & pace."
    )
    payload = {
        "model": model,
        "input": [
            {"type": "audio", "data": audio_b64, "mime_type": mime_type},
            {"type": "text", "text": prompt},
        ],
        "response_format": {"type": "text", "mime_type": "application/json", "schema": schema},
    }
    try:
        res = _interaction_post(api_key, payload, timeout=30.0)
        parsed = json.loads(_extract_interaction_text(res))
        return {
            "detected_language": str(parsed.get("detected_language") or "en-US"),
            "gender": str(parsed.get("gender") or "female"),
            "energy": str(parsed.get("energy") or "high"),
            "recommended_voice": str(parsed.get("recommended_voice") or "Kore"),
            "style_cue": str(parsed.get("style_cue") or "confident, energetic UGC creator"),
        }
    except Exception:  # noqa: BLE001
        return {
            "detected_language": "en-US",
            "gender": "female",
            "energy": "high",
            "recommended_voice": "Kore",
            "style_cue": "confident, upbeat direct-response UGC narration",
        }


def transcribe_media(
    media_path: Path,
    work_dir: Path,
    *,
    db: Session | None = None,
    language_hint: str | None = None,
    max_words_per_cue: int = 3,
    brand_terms: list[str] | None = None,
) -> dict[str, Any]:
    """Extract compact audio and return word-timestamped CaptionCues + speaker profile."""

    api_key = _require_key(db)
    cfg = get_ai_config(db)
    work_dir.mkdir(parents=True, exist_ok=True)
    mp3_path: Path | None = None

    try:
        mp3_path = _extract_compact_mp3(media_path, work_dir)
    except MediaError as exc:
        raise LocalizationError("This video has no readable audio track to transcribe.") from exc

    try:
        audio_bytes = mp3_path.read_bytes()
        if len(audio_bytes) < 512:
            raise LocalizationError("The audio track appears empty or silent.")
        audio_b64 = base64.b64encode(audio_bytes).decode("ascii")

        hint_code = ""
        if language_hint and language_hint != "original":
            entry = LANGUAGE_BY_CODE.get(language_hint)
            hint_code = entry.bcp47 if entry and entry.bcp47 else language_hint

        t_cfg: dict[str, Any] = {
            "mode": {
                "type": "verbatim",
                "diarization_mode": "speaker",
                "timestamp_granularities": ["word"],
            }
        }
        if hint_code:
            t_cfg["language_codes"] = [hint_code]
        if brand_terms:
            t_cfg["custom_vocabulary"] = [t.strip() for t in brand_terms if t.strip()][:200]

        words: list[CaptionWord] = []
        raw_text = ""
        try:
            asr_res = _interaction_post(
                api_key,
                {
                    "model": cfg["transcribe_model"],
                    "input": [{"type": "audio", "data": audio_b64, "mime_type": "audio/mp3"}],
                    "generation_config": {"transcription_config": t_cfg},
                },
                timeout=90.0,
            )
            raw_text = _extract_interaction_text(asr_res)
            for step in asr_res.get("steps") or []:
                for content in step.get("content") or []:
                    for ann in content.get("annotations") or []:
                        if ann.get("type") == "word_info" and ann.get("text"):
                            w_start = _parse_google_duration(ann.get("start_offset"))
                            w_end = max(w_start + 0.05, _parse_google_duration(ann.get("end_offset")))
                            words.append(
                                CaptionWord(
                                    text=str(ann["text"]).strip(),
                                    start=round(w_start, 3),
                                    end=round(w_end, 3),
                                    speaker=str(ann.get("speaker") or "") or None,
                                )
                            )
        except LocalizationError:
            raise
        except Exception:  # noqa: BLE001 - fall back to Flash-Lite audio segmentation below
            logger.warning("Primary word-level ASR response parsing fallback", exc_info=True)

        cues: list[CaptionCue] = []
        if words:
            cues = group_words_into_cues(words, max_words_per_cue=max_words_per_cue)
        elif raw_text:
            # Fallback if word_info omitted timestamps: probe total duration and slice naturally
            info = probe(media_path)
            dur = max(1.0, float(info.duration or 10.0))
            synth = synthesize_word_timings(raw_text, 0.0, dur)
            cues = group_words_into_cues(synth, max_words_per_cue=max_words_per_cue)
        else:
            # Multimodal structured segment fallback (great for mixed Darija / slang)
            cues = _fallback_multimodal_segments(
                audio_b64,
                "audio/mp3",
                api_key,
                translate_model=cfg["translate_model"],
                language_hint=language_hint,
                max_words_per_cue=max_words_per_cue,
            )

        if not cues:
            raise LocalizationError("No spoken dialogue could be detected in this video.")

        profile = analyze_speaker_profile(
            audio_b64,
            "audio/mp3",
            api_key,
            translate_model=cfg["translate_model"],
        )
        return {
            "detected_language": profile["detected_language"],
            "speaker_profile": profile,
            "cues": [c.model_dump() for c in cues],
        }
    finally:
        mp3_path.unlink(missing_ok=True)


def _fallback_multimodal_segments(
    audio_b64: str,
    mime_type: str,
    api_key: str,
    *,
    translate_model: str,
    language_hint: str | None = None,
    max_words_per_cue: int = 3,
) -> list[CaptionCue]:
    schema = {
        "type": "object",
        "properties": {
            "segments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "start": {"type": "number"},
                        "end": {"type": "number"},
                        "text": {"type": "string"},
                    },
                    "required": ["start", "end", "text"],
                },
            }
        },
        "required": ["segments"],
    }
    hint = f" Expected language/dialect hint: {language_hint}." if language_hint and language_hint != "original" else ""
    payload = {
        "model": translate_model,
        "input": [
            {"type": "audio", "data": audio_b64, "mime_type": mime_type},
            {
                "type": "text",
                "text": (
                    "Transcribe every spoken word in this video accurately into sequential short subtitle segments "
                    "(2 to 6 words per segment) with exact start and end seconds in JSON." + hint
                ),
            },
        ],
        "response_format": {"type": "text", "mime_type": "application/json", "schema": schema},
    }
    res = _interaction_post(api_key, payload, timeout=60.0)
    data = json.loads(_extract_interaction_text(res))
    raw_words: list[CaptionWord] = []
    for seg in data.get("segments") or []:
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        start = max(0.0, float(seg.get("start") or 0.0))
        end = max(start + 0.2, float(seg.get("end") or start + 0.8))
        raw_words.extend(synthesize_word_timings(text, start, end))
    return group_words_into_cues(raw_words, max_words_per_cue=max_words_per_cue)


def translate_cues(
    cues: list[CaptionCue],
    target_language: str,
    *,
    db: Session | None = None,
    source_language: str | None = None,
    brand_terms: list[str] | None = None,
    pacing_match: bool = True,
) -> list[CaptionCue]:
    """Translate timed cues into ``target_language`` while preserving pacing & brand names."""

    if not cues:
        return []
    if not target_language or target_language == "original":
        return [c.model_copy(deep=True) for c in cues]

    api_key = _require_key(db)
    cfg = get_ai_config(db)
    lang_info = LANGUAGE_BY_CODE.get(target_language)
    lang_desc = f"{lang_info.label} ({lang_info.dialect_note})" if lang_info else target_language

    items = [
        {
            "id": c.id,
            "duration_sec": round(max(0.2, c.end - c.start), 2),
            "text": c.text,
        }
        for c in cues
    ]
    keep_terms = ", ".join(t.strip() for t in (brand_terms or []) if t.strip())
    glossary_note = f" Keep these brand/product terms intact without translating them: {keep_terms}." if keep_terms else ""
    pacing_note = (
        " CRITICAL FOR DUBBING SYNC: match the spoken syllable length roughly to `duration_sec` so a native voice actor can read it naturally inside the exact time window without rushing."
        if pacing_match
        else ""
    )

    schema = {
        "type": "object",
        "properties": {
            "cues": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "text": {"type": "string"},
                    },
                    "required": ["id", "text"],
                },
            }
        },
        "required": ["cues"],
    }
    prompt = (
        f"You are an elite performance e-commerce ad translator & copywriter.\n"
        f"Translate each numbered ad line from {source_language or 'the source language'} into **{lang_desc}**.\n"
        "Preserve high-converting direct-response UGC energy, urgency, and clarity (not robotic literal translation)."
        + pacing_note
        + glossary_note
        + "\nReturn JSON mapping every input cue `id` to its translated `text` only.\n\nInput cues JSON:\n"
        + json.dumps(items, ensure_ascii=False)
    )
    res = _interaction_post(
        api_key,
        {
            "model": cfg["translate_model"],
            "input": prompt,
            "response_format": {"type": "text", "mime_type": "application/json", "schema": schema},
        },
        timeout=60.0,
    )
    parsed = json.loads(_extract_interaction_text(res))
    by_id = {str(entry["id"]): str(entry["text"]).strip() for entry in (parsed.get("cues") or []) if entry.get("id")}

    translated: list[CaptionCue] = []
    for cue in cues:
        new_text = by_id.get(cue.id) or cue.text
        words = synthesize_word_timings(new_text, cue.start, cue.end, speaker=cue.speaker)
        translated.append(
            CaptionCue(
                id=cue.id,
                start=cue.start,
                end=cue.end,
                text=new_text,
                speaker=cue.speaker,
                words=words,
            )
        )
    return translated


def _resolve_tts_model(quality_mode: DubQualityMode | str, db: Session | None = None) -> str:
    cfg = get_ai_config(db)
    mode = quality_mode.value if isinstance(quality_mode, DubQualityMode) else str(quality_mode or "studio").lower()
    return cfg["tts_lite_model"] if mode == "fast" else cfg["tts_model"]


def _build_speech_style(target_language: str, speaker_style_hint: str) -> str:
    entry = LANGUAGE_BY_CODE.get(target_language)
    base = entry.dialect_note if entry else "natural native commercial ad delivery"
    extra = speaker_style_hint.strip()
    if extra:
        return f"{extra}, speaking in natural {base}"
    return f"conversational, clear, engaging {base}"


def _synthesize_single_wav(
    text: str,
    *,
    voice: str,
    style: str,
    model: str,
    api_key: str,
    out_wav: Path,
) -> float:
    """Call Gemini TTS and save a 24kHz WAV to ``out_wav``; return measured duration in seconds."""

    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned:
        raise LocalizationError("Cannot synthesize empty voiceover line.")

    payload = {
        "model": model,
        "input": [
            {
                "type": "user_input",
                "content": [
                    {
                        "type": "text",
                        "text": cleaned,
                        "annotations": [{"type": "speech_metadata", "style": style}],
                    }
                ],
            }
        ],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": voice}]},
    }
    res = _interaction_post(api_key, payload, timeout=60.0)
    extracted = _extract_interaction_audio(res)
    if extracted is None:
        raise LocalizationError("Voice synthesizer did not return audio data.")
    raw_bytes, mime_type = extracted
    if raw_bytes[:4] == b"RIFF":
        out_wav.write_bytes(raw_bytes)
    else:
        # Handle raw signed 16-bit PCM fallback cleanly
        with wave.open(str(out_wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(24000)
            wf.writeframes(raw_bytes)

    with wave.open(str(out_wav), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate() or 24000
    return max(0.05, frames / float(rate))


def synthesize_voice_preview(
    voice_id: str,
    language: str,
    *,
    text: str = "",
    style_hint: str = "",
    quality_mode: DubQualityMode | str = "studio",
    work_dir: Path | None = None,
    db: Session | None = None,
) -> bytes:
    """Generate and cache a short WAV preview so users can audition any voice before rendering."""

    api_key = _require_key(db)
    entry = LANGUAGE_BY_CODE.get(language)
    actual_voice = entry.default_voice if voice_id == "match_original" and entry else (
        "Kore" if voice_id == "match_original" else voice_id
    )
    sample_text = (text or "").strip()
    if not sample_text:
        samples = {
            "ar-SA": "لا تضيّع وقتك على الإعلانات المرفوضة، جرّب الأسلوب الصح اليوم!",
            "ar-EG": "لو إعلاناتك بتترفض كل شوية، ركّز معايا في التلاتين ثانية دول!",
            "ar-DZ": "إذا إعلاناتك راهم يترفضو في فيسبوك، هاد الطريقة تبدّل كلش!",
            "ar-XA": "ارتقِ بأداء إعلاناتك الممولة وحقق أعلى عائد الآن.",
            "fr-FR": "Arrête de perdre du budget sur des pubs refusées. Voici la méthode qui convertit.",
            "de-DE": "Schluss mit abgelehnten Werbeanzeigen. Teste jetzt den Gewinner-Hook.",
            "es-ES": "Deja de perder dinero con anuncios rechazados y escala hoy mismo.",
            "pt-BR": "Pare de perder orçamento com anúncios bloqueados e escale mais rápido.",
        }
        sample_text = samples.get(
            language,
            "Stop losing ad spend to rejected creatives—launch fresh winning hooks in seconds.",
        )

    model = _resolve_tts_model(quality_mode, db)
    style = _build_speech_style(language, style_hint)
    cache_key = hashlib.sha256(f"{model}|{actual_voice}|{style}|{sample_text}".encode("utf-8")).hexdigest()
    with _CACHE_LOCK:
        hit = _VOICE_PREVIEW_CACHE.get(cache_key)
    if hit is not None:
        return hit

    tmp_dir = (work_dir or settings.work_dir) / "previews"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_wav = tmp_dir / f"prev_{cache_key[:16]}.wav"
    try:
        _synthesize_single_wav(
            sample_text,
            voice=actual_voice,
            style=style,
            model=model,
            api_key=api_key,
            out_wav=tmp_wav,
        )
        wav_bytes = tmp_wav.read_bytes()
    finally:
        tmp_wav.unlink(missing_ok=True)

    with _CACHE_LOCK:
        if len(_VOICE_PREVIEW_CACHE) >= 64:
            _VOICE_PREVIEW_CACHE.pop(next(iter(_VOICE_PREVIEW_CACHE)))
        _VOICE_PREVIEW_CACHE[cache_key] = wav_bytes
    return wav_bytes


def _merge_cues_for_dubbing(cues: list[CaptionCue]) -> list[CaptionCue]:
    """Merge micro-cues (`2–3` words) into natural spoken turns while preserving timings."""

    if not cues:
        return []
    merged: list[CaptionCue] = []
    cur = cues[0].model_copy(deep=True)
    for nxt in cues[1:]:
        gap = nxt.start - cur.end
        combined_words = len((cur.text + " " + nxt.text).split())
        ends_sentence = cur.text.rstrip().endswith((".", "!", "?", "؟", "…"))
        if gap <= 0.55 and combined_words <= 18 and not ends_sentence and (nxt.speaker == cur.speaker):
            cur.text = f"{cur.text.strip()} {nxt.text.strip()}".strip()
            cur.end = max(cur.end, nxt.end)
            cur.words = list(cur.words) + list(nxt.words)
        else:
            merged.append(cur)
            cur = nxt.model_copy(deep=True)
    merged.append(cur)
    return merged


def _atempo_filter(ratio: float) -> str:
    """Build chained ``atempo`` filter string (FFmpeg caps single stage at ``[0.5, 2.0]``)."""

    clamped = max(0.88, min(1.25, float(ratio)))
    return f"atempo={clamped:.4f}"


def synthesize_dub_track(
    cues: list[CaptionCue],
    target_language: str,
    dubbing: DubbingSettings,
    dest_wav: Path,
    work_dir: Path,
    *,
    total_duration: float,
    detected_profile: dict[str, Any] | None = None,
    db: Session | None = None,
) -> list[CaptionCue]:
    """Synthesize segment-locked dub narration to ``dest_wav`` and return aligned subtitle cues."""

    if not cues:
        raise LocalizationError("Cannot dub a video without any transcript cues.")

    api_key = _require_key(db)
    model = _resolve_tts_model(dubbing.quality_mode, db)
    entry = LANGUAGE_BY_CODE.get(target_language)

    if dubbing.voice_id == "match_original":
        voice = (
            str((detected_profile or {}).get("recommended_voice") or "")
            or (entry.default_voice if entry else "Kore")
        )
        style_base = dubbing.speaker_style_hint or str((detected_profile or {}).get("style_cue") or "")
    else:
        voice = dubbing.voice_id
        style_base = dubbing.speaker_style_hint
    style = _build_speech_style(target_language, style_base)

    turns = _merge_cues_for_dubbing(cues)
    work_dir.mkdir(parents=True, exist_ok=True)
    turn_files: list[tuple[CaptionCue, Path, float]] = []

    def _synth_one(idx: int, turn: CaptionCue) -> tuple[int, CaptionCue, Path, float]:
        seg_wav = work_dir / f"{dest_wav.stem}.seg{idx}.wav"
        dur = _synthesize_single_wav(
            turn.text,
            voice=voice,
            style=style,
            model=model,
            api_key=api_key,
            out_wav=seg_wav,
        )
        return idx, turn, seg_wav, dur

    tmp_cleanup: list[Path] = []
    try:
        results: dict[int, tuple[CaptionCue, Path, float]] = {}
        with ThreadPoolExecutor(max_workers=min(3, max(1, len(turns)))) as pool:
            futs = [pool.submit(_synth_one, i, turn) for i, turn in enumerate(turns)]
            for fut in as_completed(futs):
                idx, turn, seg_wav, dur = fut.result()
                tmp_cleanup.append(seg_wav)
                results[idx] = (turn, seg_wav, dur)

        aligned_cues: list[CaptionCue] = []
        filter_inputs: list[str] = []
        filter_chains: list[str] = []
        mix_labels: list[str] = []
        prev_end = 0.0

        for idx in range(len(turns)):
            turn, seg_wav, raw_dur = results[idx]
            next_start = turns[idx + 1].start if idx + 1 < len(turns) else total_duration
            available = max(0.25, next_start - max(turn.start, prev_end))
            desired = max(turn.end - turn.start, raw_dur)

            played_dur = raw_dur
            tempo_ratio = 1.0
            if dubbing.match_timing and raw_dur > available + 0.05:
                tempo_ratio = min(1.24, max(1.0, raw_dur / max(0.25, available)))
                played_dur = raw_dur / tempo_ratio
            elif dubbing.match_timing and raw_dur < (turn.end - turn.start) * 0.72 and (turn.end - turn.start) > 1.2:
                tempo_ratio = max(0.92, raw_dur / max(0.25, (turn.end - turn.start) * 0.85))
                played_dur = raw_dur / tempo_ratio

            actual_start = max(0.0, max(turn.start, prev_end))
            if actual_start + played_dur > max(total_duration, desired) and total_duration > played_dur:
                # Pull start slightly earlier only if video ends abruptly
                actual_start = max(prev_end, min(actual_start, total_duration - played_dur))
            actual_end = actual_start + played_dur
            prev_end = actual_end + 0.03

            delay_ms = int(round(actual_start * 1000.0))
            filter_inputs += ["-i", str(seg_wav)]
            chain_parts = ["aresample=44100", "aformat=channel_layouts=stereo"]
            if abs(tempo_ratio - 1.0) > 0.02:
                chain_parts.append(_atempo_filter(tempo_ratio))
            chain_parts.append(f"adelay={delay_ms}:all=1")
            filter_chains.append(f"[{idx}:a]{','.join(chain_parts)}[s{idx}]")
            mix_labels.append(f"[s{idx}]")

            aligned_words = synthesize_word_timings(
                turn.text, actual_start, actual_end, speaker=turn.speaker
            )
            aligned_cues.append(
                CaptionCue(
                    id=turn.id,
                    start=round(actual_start, 3),
                    end=round(actual_end, 3),
                    text=turn.text,
                    speaker=turn.speaker,
                    words=aligned_words,
                )
            )

        out_dur = max(total_duration, prev_end, 0.5)
        if len(mix_labels) == 1:
            graph = f"{filter_chains[0]};[s0]apad=whole_dur={out_dur:.3f}[aout]"
        else:
            amix = "".join(mix_labels) + f"amix=inputs={len(mix_labels)}:duration=longest:normalize=0,apad=whole_dur={out_dur:.3f}[aout]"
            graph = ";".join(filter_chains + [amix])

        run_ffmpeg(
            [
                *filter_inputs,
                "-filter_complex",
                graph,
                "-map",
                "[aout]",
                "-t",
                f"{out_dur:.3f}",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(dest_wav),
            ],
            stage="assemble-dub",
        )
        return aligned_cues
    finally:
        for path in tmp_cleanup:
            path.unlink(missing_ok=True)
