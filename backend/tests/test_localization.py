"""Tests for Auto-Captions, RTL Arabic subtitle burning, vocal mixdown, and AI Voiceover Dubbing."""

from __future__ import annotations

import base64
import io
import json
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import audio_split, localize_ai, studio_routes
from app.app_settings import set_setting
from app.captions import (
    build_ass_subtitles,
    contains_rtl_text,
    cues_to_srt,
    parse_subtitles,
)
from app.config import settings
from app.db import get_session_factory
from app.main import app
from app.mutator import mutate
from app.schemas import (
    AssetKind,
    CaptionCue,
    CaptionPosition,
    CaptionSettings,
    CaptionTemplate,
    DubbingSettings,
    MutationOptions,
    Preset,
)

from .conftest import requires_ffmpeg
from .test_billing import _clear_setting, _database, _grant, _reset_limiter, _signed_in, address, admin  # noqa: F401


def _make_wav_b64(seconds: float = 0.8, rate: int = 24000) -> str:
    buf = io.BytesIO()
    n_frames = max(1200, int(seconds * rate))
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x01\x00" * n_frames)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_srt_and_vtt_parsing_roundtrip():
    srt_in = (
        "1\n"
        "00:00:00,200 --> 00:00:01,800\n"
        "Stop wasting budget today\n\n"
        "2\n"
        "00:00:02,000 --> 00:00:03,400\n"
        "وقف تضيع فلوسك اليوم\n"
    )
    cues = parse_subtitles(srt_in)
    assert len(cues) == 2
    assert cues[0].start == pytest.approx(0.2, abs=0.01)
    assert cues[0].words and len(cues[0].words) == 4
    assert contains_rtl_text(cues[1].text)
    exported = cues_to_srt(cues)
    assert "00:00:00,200 --> 00:00:01,800" in exported
    assert "وقف تضيع فلوسك اليوم" in exported

    vtt_in = "WEBVTT\n\n00:01.000 --> 00:02.500\nLaunch <b>every</b> market cleanly\n"
    vtt_cues = parse_subtitles(vtt_in)
    assert len(vtt_cues) == 1
    assert vtt_cues[0].text == "Launch every market cleanly"


@pytest.mark.parametrize("template", list(CaptionTemplate))
def test_build_ass_all_templates_ltr_and_arabic_rtl(template: CaptionTemplate):
    cues_en = [CaptionCue(id="1", start=0.2, end=1.8, text="Stop losing ad spend")]
    cfg_en = CaptionSettings(enabled=True, template=template, language="en-US", highlight_color="#FACC15")
    ass_en = build_ass_subtitles(cues_en, 1080, 1920, cfg_en)
    assert "PlayResX: 1080" in ass_en
    assert "PlayResY: 1920" in ass_en
    assert "Dialogue:" in ass_en

    cues_ar = [CaptionCue(id="1", start=0.1, end=1.7, text="وقف تضيع ميزانيتك فالإعلانات")]
    cfg_ar = CaptionSettings(enabled=True, template=template, language="ar-SA", position=CaptionPosition.BOTTOM_SAFE)
    ass_ar = build_ass_subtitles(cues_ar, 1080, 1920, cfg_ar)
    assert "Cairo" in ass_ar or "Noto Sans Arabic" in ass_ar
    assert "\u202B" in ass_ar and "\u202C" in ass_ar
    if template in (CaptionTemplate.HORMOZI, CaptionTemplate.VIRAL_POP, CaptionTemplate.UGC_PILL):
        assert r"\k" in ass_ar


@requires_ffmpeg
def test_real_ffmpeg_render_with_captions_and_background_mix(sample_video, tmp_path):
    target = tmp_path / "captioned.mp4"
    cues = [
        CaptionCue(id="c1", start=0.1, end=1.3, text="Test Hormozi Pop"),
        CaptionCue(id="c2", start=1.4, end=2.6, text="وقف تضيع ميزانيتك"),
    ]
    opts = MutationOptions(
        preset=Preset.STEALTH,
        temporal_trim=False,
        captions=CaptionSettings(
            enabled=True,
            template=CaptionTemplate.HORMOZI,
            language="ar-SA",
            cues=cues,
        ),
    ).resolved()
    report = mutate(sample_video, target, AssetKind.VIDEO, opts, seed=42)
    assert target.is_file() and target.stat().st_size > 5_000
    assert any("captions burned" in item for item in report.applied)

    # Test audio_split fallback mixer offline without external model download
    dub_wav = tmp_path / "dub.wav"
    mixed_wav = tmp_path / "mixed.wav"
    dub_wav.write_bytes(base64.b64decode(_make_wav_b64(1.0)))
    orig_flag = settings.vocal_split_enabled
    settings.vocal_split_enabled = False
    try:
        neural = audio_split.mix_dub_with_background(
            dub_wav,
            mixed_wav,
            source_media=sample_video,
            keep_background=True,
            background_volume=0.8,
            ducking_strength=0.7,
        )
        assert neural is False
        assert mixed_wav.is_file() and mixed_wav.stat().st_size > 10_000
    finally:
        settings.vocal_split_enabled = orig_flag


def test_studio_api_endpoints_and_admin_key_privacy(admin, sample_video, monkeypatch):
    studio_routes._reset_rate_limits_for_tests()
    try:
        # While hidden by default (public_enabled=False), customers see no studio features
        email = address("studio-user")
        client = _signed_in(email)
        _grant(email, "starter")

        hidden_caps = client.get("/api/v1/studio/capabilities")
        assert hidden_caps.status_code == 200
        assert hidden_caps.json()["public_enabled"] is False
        assert hidden_caps.json()["languages"] == []
        assert client.post("/api/v1/studio/parse-srt", json={"srt": "1\n00:00:00,000 --> 00:00:01,000\nHi\n"}).status_code == 404

        # Admin can save AI key + publish flag cleanly without exposing raw secret back in GET
        put_res = admin.put(
            "/api/v1/admin/ai/config",
            json={
                "gemini_api_key": "test-secret-ai-key-1234",
                "vocal_split_enabled": False,
                "public_enabled": True,
            },
        )
        assert put_res.status_code == 200
        assert put_res.json()["configured"] is True
        assert put_res.json()["public_enabled"] is True
        assert put_res.json()["key_source"] == "admin_panel"
        assert "test-secret-ai-key-1234" not in put_res.text

        get_res = admin.get("/api/v1/admin/ai/config")
        assert get_res.status_code == 200
        assert get_res.json()["public_enabled"] is True
        assert "test-secret-ai-key-1234" not in get_res.text

        # Non-admin user gets capabilities + offline SRT parsing once published
        caps = client.get("/api/v1/studio/capabilities")
        assert caps.status_code == 200
        assert caps.json()["public_enabled"] is True
        codes = {l["code"] for l in caps.json()["languages"]}
        assert {"ar-SA", "ar-EG", "ar-DZ", "fr-FR", "en-US", "de-DE"}.issubset(codes)

        parsed = client.post(
            "/api/v1/studio/parse-srt",
            json={"srt": "1\n00:00:00,000 --> 00:00:01,500\nFree shipping today\n", "max_words_per_line": 3},
        )
        assert parsed.status_code == 200
        assert len(parsed.json()["cues"]) == 1

        # Starter is blocked from translating >1 target language in batch
        blocked_tr = client.post(
            "/api/v1/studio/translate",
            json={"cues": parsed.json()["cues"], "target_languages": ["fr-FR", "ar-SA"]},
        )
        assert blocked_tr.status_code == 403

        # Starter CANNOT view admin AI config (404 per require_admin contract)
        assert client.get("/api/v1/admin/ai/config").status_code == 404

        # Mock Gemini interaction endpoint cleanly and verify Pro transcribe/translate/voice-preview
        _grant(email, "pro")
        wav_b64 = _make_wav_b64(0.6)

        def fake_post(api_key: str, payload: dict, *, timeout: float = 60.0):
            assert api_key == "test-secret-ai-key-1234"
            model = str(payload.get("model") or "")
            if "transcribe" in model:
                return {
                    "output_text": "Stop losing sales",
                    "steps": [
                        {
                            "content": [
                                {
                                    "type": "text",
                                    "text": "Stop losing sales",
                                    "annotations": [
                                        {"type": "word_info", "text": "Stop", "speaker": "spk_1", "start_offset": "0.100s", "end_offset": "0.400s"},
                                        {"type": "word_info", "text": "losing", "speaker": "spk_1", "start_offset": "0.450s", "end_offset": "0.800s"},
                                        {"type": "word_info", "text": "sales", "speaker": "spk_1", "start_offset": "0.850s", "end_offset": "1.200s"},
                                    ],
                                }
                            ]
                        }
                    ],
                }
            if "tts" in model:
                return {"output_audio": {"data": wav_b64, "mime_type": "audio/wav"}}
            # Speaker profile or translation JSON
            prompt_blob = json.dumps(payload)
            if "detected_language" in prompt_blob:
                return {
                    "output_text": json.dumps(
                        {
                            "detected_language": "en-US",
                            "gender": "female",
                            "energy": "high",
                            "recommended_voice": "Kore",
                            "style_cue": "energetic UGC hook",
                        }
                    )
                }
            return {
                "output_text": json.dumps(
                    {"cues": [{"id": "cue_1", "text": "وقف تضيع المبيعات"}]}
                )
            }

        monkeypatch.setattr(localize_ai, "_interaction_post", fake_post)

        asr = client.post(
            "/api/v1/studio/transcribe",
            files={"file": ("ad.mp4", sample_video.read_bytes(), "video/mp4")},
            data={"language_hint": "original", "max_words_per_line": "3"},
        )
        assert asr.status_code == 200, asr.text
        assert asr.json()["detected_language"] == "en-US"
        assert asr.json()["cues"][0]["text"] == "Stop losing sales"

        tr = client.post(
            "/api/v1/studio/translate",
            json={"cues": asr.json()["cues"], "target_languages": ["ar-SA", "fr-FR"]},
        )
        assert tr.status_code == 200, tr.text
        assert set(tr.json()["translations"].keys()) == {"ar-SA", "fr-FR"}

        prev = client.post(
            "/api/v1/studio/voice-preview",
            json={"voice_id": "match_original", "language": "ar-SA", "text": "مرحبا"},
        )
        assert prev.status_code == 200
        assert prev.headers["content-type"] == "audio/wav"
        assert prev.content[:4] == b"RIFF"
    finally:
        _clear_setting("ai_studio")


@requires_ffmpeg
def test_multi_market_dubbing_batch_expansion_and_plan_gating(admin, sample_video, monkeypatch):
    studio_routes._reset_rate_limits_for_tests()
    try:
        with get_session_factory()() as db:
            set_setting(
                db,
                "ai_studio",
                {"gemini_api_key": "test-batch-ai-key", "vocal_split_enabled": False, "public_enabled": True},
            )
            db.commit()

        wav_b64 = _make_wav_b64(0.8)

        def fake_post(api_key: str, payload: dict, *, timeout: float = 60.0):
            model = str(payload.get("model") or "")
            if "tts" in model:
                return {"output_audio": {"data": wav_b64, "mime_type": "audio/wav"}}
            return {"output_text": json.dumps({"cues": [{"id": "c1", "text": "خطاف قوي"}]})}

        monkeypatch.setattr(localize_ai, "_interaction_post", fake_post)

        # Starter blocked from AI Dubbing, but allowed Captions
        starter_email = address("starter-dub-gate")
        starter_client = _signed_in(starter_email)
        _grant(starter_email, "starter")
        blocked = starter_client.post(
            "/api/v1/batches",
            files=[("files", ("ad.mp4", sample_video.read_bytes(), "video/mp4"))],
            data={
                "options": json.dumps(
                    {
                        "preset": "balanced",
                        "dubbing": {"enabled": True, "target_languages": ["ar-SA"]},
                    }
                )
            },
        )
        assert blocked.status_code == 403

        # Pro can submit 1 video across 2 target markets -> creates 2 jobs and deducts 2 generations
        pro_email = address("pro-multi-dub")
        pro_client = _signed_in(pro_email)
        _grant(pro_email, "pro")
        before_tokens = pro_client.get("/api/v1/auth/subscription").json()["balance"]["usable_tokens"]

        res = pro_client.post(
            "/api/v1/batches",
            files=[("files", ("promo.mp4", sample_video.read_bytes(), "video/mp4"))],
            data={
                "options": json.dumps(
                    {
                        "preset": "stealth",
                        "temporal_trim": False,
                        "captions": {
                            "enabled": True,
                            "template": "hormozi",
                            "cues": [{"id": "c1", "start": 0.1, "end": 1.4, "text": "Fast hook line"}],
                        },
                        "dubbing": {
                            "enabled": True,
                            "target_languages": ["ar-SA", "fr-FR"],
                            "voice_id": "Kore",
                            "keep_background_audio": True,
                            "translated_scripts": {
                                "ar-SA": [{"id": "c1", "start": 0.1, "end": 1.4, "text": "جرّب العرض اليوم"}],
                                "fr-FR": [{"id": "c1", "start": 0.1, "end": 1.4, "text": "Testez cette offre"}],
                            },
                        },
                    }
                )
            },
        )
        assert res.status_code == 202, res.text
        body = res.json()
        assert len(body["accepted"]) == 2
        langs = sorted(job["target_language"] for job in body["accepted"])
        assert langs == ["ar-SA", "fr-FR"]

        after_tokens = pro_client.get("/api/v1/auth/subscription").json()["balance"]["usable_tokens"]
        assert before_tokens - after_tokens == 180  # Pro = 90 tokens/gen * 2 languages

        # Wait for inline worker completion & verify download names carry language codes
        from app.queue import shutdown_inline_workers

        shutdown_inline_workers(wait=True, timeout=60)
        status_res = pro_client.get(f"/api/v1/batches/{body['batch_id']}").json()
        assert status_res["completed"] == 2, status_res
        for job in status_res["assets"]:
            assert job["download_url"]
            dl = pro_client.get(job["download_url"])
            assert dl.status_code == 200
            assert f"promoflow_{job['target_language']}.mp4" in dl.headers.get("content-disposition", "")
    finally:
        _clear_setting("ai_studio")
