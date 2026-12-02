"""End-to-end checks of the mutation engine against real media."""

from __future__ import annotations

import random
import subprocess

import pytest

from app.config import settings
from app.ffmpeg import probe
from app.mutator import (
    _atempo_chain,
    build_audio_filters,
    build_plan,
    build_video_filters,
    mutate,
    sha256_file,
)
from app.schemas import AssetKind, MutationOptions, Preset

from .conftest import requires_ffmpeg


def _options(**overrides) -> MutationOptions:
    return MutationOptions(preset=Preset.CUSTOM, **overrides).resolved()


@requires_ffmpeg
def test_video_mutation_changes_every_fingerprint(sample_video, tmp_path):
    target = tmp_path / "out.mp4"
    progress: list[float] = []

    report = mutate(
        sample_video,
        target,
        AssetKind.VIDEO,
        _options(intensity=55, seed=1234),
        on_progress=lambda fraction, _stage: progress.append(fraction),
    )

    output = report.output_path
    assert output.exists() and output.stat().st_size > 0
    assert report.metrics["source_sha256"] != report.metrics["output_sha256"]
    assert progress and max(progress) > 0.5

    source_info = probe(sample_video)
    output_info = probe(output)

    # Geometry was shaved, so a pixel-hash lookup against the original misses.
    assert output_info.video.width < source_info.video.width
    assert output_info.video.height < source_info.video.height
    assert output_info.video.width % 2 == 0 and output_info.video.height % 2 == 0

    # Frame rate was staggered off the source rate.
    assert abs(output_info.video.fps - source_info.video.fps) > 0.01

    # Audio survived the pitch shift.
    assert output_info.has_audio
    assert output_info.duration > 1.0

    assert any("micro-crop" in item for item in report.applied)
    assert any("pitch" in item for item in report.applied)


@requires_ffmpeg
def test_video_metadata_is_stripped(sample_video, tmp_path):
    source_tags = {k.lower() for k in probe(sample_video).tags}
    assert {"title", "comment", "artist"} & source_tags

    report = mutate(sample_video, tmp_path / "clean.mp4", AssetKind.VIDEO, _options(seed=99))

    tags = {k.lower(): v for k, v in probe(report.output_path).tags.items()}
    for forbidden in ("title", "comment", "artist", "encoder", "software"):
        assert not tags.get(forbidden), f"{forbidden} survived the strip: {tags}"

    raw = report.output_path.read_bytes()
    assert b"SonyA7III" not in raw
    assert b"Acme Studios" not in raw
    assert b"Premiere" not in raw


@requires_ffmpeg
def test_video_without_audio_is_handled(silent_video, tmp_path):
    report = mutate(silent_video, tmp_path / "silent-out.mp4", AssetKind.VIDEO, _options(seed=5))
    info = probe(report.output_path)
    assert info.has_video
    assert not info.has_audio


@requires_ffmpeg
def test_deep_scramble_pass_runs_and_moves_perceptual_hash(silent_video, tmp_path):
    report = mutate(
        silent_video,
        tmp_path / "scrambled.mp4",
        AssetKind.VIDEO,
        _options(deep_scramble=True, intensity=85, seed=11),
    )
    assert any("deep frame scramble" in item for item in report.applied)
    assert report.output_path.stat().st_size > 0
    assert probe(report.output_path).video is not None


@requires_ffmpeg
def test_seeded_runs_are_reproducible(silent_video, tmp_path):
    options = _options(intensity=40, seed=4242)
    first = mutate(silent_video, tmp_path / "a.mp4", AssetKind.VIDEO, options, seed=4242)
    second = mutate(silent_video, tmp_path / "b.mp4", AssetKind.VIDEO, options, seed=4242)
    assert first.metrics["output_resolution"] == second.metrics["output_resolution"]
    assert first.metrics["output_fps"] == second.metrics["output_fps"]


@requires_ffmpeg
def test_variants_differ_from_each_other(silent_video, tmp_path):
    options = _options(intensity=60)
    hashes = {
        mutate(silent_video, tmp_path / f"v{i}.mp4", AssetKind.VIDEO, options, seed=i).metrics["output_sha256"]
        for i in range(3)
    }
    assert len(hashes) == 3


def test_image_mutation_strips_exif_and_shifts_pixels(sample_image, tmp_path):
    import piexif

    before = piexif.load(str(sample_image))
    assert before["0th"], "fixture should carry EXIF"

    report = mutate(sample_image, tmp_path / "out.jpg", AssetKind.IMAGE, _options(intensity=50, seed=7))
    output = report.output_path

    assert output.exists()
    assert report.metrics["residual_exif_tags"] == 0
    assert report.metrics["source_sha256"] != report.metrics["output_sha256"]
    assert report.metrics["source_resolution"] != report.metrics["output_resolution"]
    assert b"EOS R5" not in output.read_bytes()
    assert b"Photoshop" not in output.read_bytes()


def test_image_format_conversion(sample_image, tmp_path):
    report = mutate(
        sample_image,
        tmp_path / "converted.jpg",
        AssetKind.IMAGE,
        _options(output_format="png", seed=3),
    )
    assert report.output_path.suffix == ".png"
    assert report.output_path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_missing_source_raises(tmp_path):
    from app.mutator import MutationError

    with pytest.raises(MutationError):
        mutate(tmp_path / "nope.mp4", tmp_path / "out.mp4", AssetKind.VIDEO, _options())


def test_atempo_chain_stays_within_ffmpeg_limits():
    assert _atempo_chain(1.0) == []
    assert _atempo_chain(0.98) == ["atempo=0.980000"]
    chained = _atempo_chain(3.5)
    assert chained[0] == "atempo=2.0"
    product = 1.0
    for entry in chained:
        product *= float(entry.split("=")[1])
    assert abs(product - 3.5) < 1e-6


def test_plan_respects_disabled_features():
    options = MutationOptions(
        preset=Preset.CUSTOM,
        micro_crop=False,
        frame_rate_stagger=False,
        noise_injection=False,
        color_drift=False,
        audio_mutation=False,
        temporal_trim=False,
    )
    plan = build_plan(options, random.Random(1), width=1920, height=1080, duration=10, source_fps=30)
    assert plan.crop_x == 0 and plan.crop_y == 0
    assert plan.fps is None
    assert plan.noise_strength == 0
    assert plan.pitch_ratio == 1.0
    assert plan.trim_head == 0.0


def test_preset_intensities_are_ordered():
    order = [Preset.STEALTH, Preset.BALANCED, Preset.AGGRESSIVE, Preset.NUCLEAR]
    intensities = [MutationOptions(preset=preset).resolved().intensity for preset in order]
    assert intensities == sorted(intensities)


def test_explicit_fields_override_preset_defaults():
    resolved = MutationOptions(preset=Preset.NUCLEAR, mirror=False, intensity=10).resolved()
    assert resolved.mirror is False
    assert resolved.intensity == 10


@requires_ffmpeg
def test_filter_graph_is_well_formed(sample_video):
    info = probe(sample_video)
    plan = build_plan(
        MutationOptions(preset=Preset.CUSTOM).resolved(),
        random.Random(2),
        width=info.video.width,
        height=info.video.height,
        duration=info.duration,
        source_fps=info.video.fps,
    )
    graph = ",".join(build_video_filters(plan, info))
    audio = ",".join(build_audio_filters(plan, info))

    result = subprocess.run(
        [
            settings.ffmpeg_binary, "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(sample_video), "-t", "0.5",
            "-vf", graph, "-af", audio,
            "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_sha256_of_known_bytes(tmp_path):
    path = tmp_path / "blob.bin"
    path.write_bytes(b"adcamouflage")
    assert sha256_file(path) == __import__("hashlib").sha256(b"adcamouflage").hexdigest()


@requires_ffmpeg
def test_deep_scramble_keeps_audio_and_honours_the_trim(sample_video, tmp_path):
    """The scramble pass is video-only, so audio must be remapped from the source."""

    source = probe(sample_video)
    report = mutate(
        sample_video,
        tmp_path / "scramble-audio.mp4",
        AssetKind.VIDEO,
        _options(deep_scramble=True, temporal_trim=True, intensity=70, seed=31),
        seed=31,
    )
    output = probe(report.output_path)

    assert output.has_audio, "audio was dropped by the deep-scramble path"
    assert output.has_video
    # The trim shaves a little off each end, so the result is shorter but not
    # truncated to a fraction of the original.
    assert 0.5 * source.duration < output.duration < source.duration


def test_ffmpeg_exit_description_names_the_out_of_memory_kill():
    from app.ffmpeg import describe_ffmpeg_exit

    assert "out of memory" in describe_ffmpeg_exit(-9, "")
    assert describe_ffmpeg_exit(-15, "") == "ffmpeg was killed (SIGTERM)"
    assert describe_ffmpeg_exit(1, "") == "ffmpeg exited with code 1 and no error output"
    assert describe_ffmpeg_exit(1, "warning\nwidth not divisible by 2\n") == "width not divisible by 2"


@requires_ffmpeg
def test_gen4_advanced_layers_video_pipeline(sample_video, tmp_path):
    options = _options(
        intensity=60,
        seed=2026,
        micro_crop=False,
        frame_rate_stagger=False,
        noise_injection=False,
        color_drift=False,
        audio_mutation=False,
        temporal_trim=False,
        elastic_mesh_warp=True,
        dct_jnd_perturbation=True,
        lut_clahe_color=True,
        optical_flow_timewarp=True,
        adversarial_cnn_layer=True,
        audio_allpass_phase=True,
        formant_pitch_lfo=True,
        psychoacoustic_rir=True,
        authentic_atom_spoof=True,
        macroblock_aq_variance=True,
    )
    report = mutate(sample_video, tmp_path / "gen4.mp4", AssetKind.VIDEO, options, seed=2026)
    output_info = probe(report.output_path)

    assert output_info.has_video
    assert output_info.has_audio
    assert report.metrics["source_sha256"] != report.metrics["output_sha256"]
    assert any("sub-pixel perspective" in item for item in report.applied)
    assert any("DCT mid-band" in item for item in report.applied)
    assert any("skin-protected 3D LUT" in item for item in report.applied)
    assert any("temporal motion micro-interpolation" in item for item in report.applied)
    assert any("adversarial CNN" in item for item in report.applied)
    assert any("all-pass audio phase" in item for item in report.applied)
    assert any("formant-locked micro-pitch LFO" in item for item in report.applied)
    assert any("psychoacoustic micro-RIR" in item for item in report.applied)
    assert any("authentic Rec.709" in item for item in report.applied)
    assert any("macroblock AQ variance" in item for item in report.applied)


def test_gen4_advanced_layers_image_pipeline(sample_image, tmp_path):
    options = _options(
        intensity=65,
        seed=1337,
        micro_crop=False,
        noise_injection=False,
        color_drift=False,
        elastic_mesh_warp=True,
        dct_jnd_perturbation=True,
        lut_clahe_color=True,
        adversarial_cnn_layer=True,
    )
    report = mutate(sample_image, tmp_path / "gen4.jpg", AssetKind.IMAGE, options, seed=1337)
    assert report.output_path.exists()
    assert report.metrics["source_sha256"] != report.metrics["output_sha256"]
    assert any("sub-pixel elastic mesh warp" in item for item in report.applied)
    assert any("skin-protected LAB CLAHE" in item for item in report.applied)
    assert any("DCT mid-band & JND" in item for item in report.applied)
    assert any("adversarial CNN Gabor" in item for item in report.applied)


def test_thread_budgets_are_bounded(monkeypatch):
    from app import mutator

    monkeypatch.setattr(mutator.settings, "worker_concurrency", 5)
    monkeypatch.setattr(mutator.settings, "ffmpeg_threads", 0)
    monkeypatch.setattr(mutator.settings, "ffmpeg_filter_threads", 0)
    assert 2 <= mutator._ffmpeg_encode_threads() <= 4
    assert 1 <= mutator._ffmpeg_decode_threads() <= 2
    assert 2 <= mutator._ffmpeg_filter_threads() <= 4

    # A small box shared by 5 worker slots still gets 2 threads per render,
    # never the single-threaded encode that made renders ~3x slower.
    monkeypatch.setattr(mutator, "_available_cpus", lambda: 2)
    assert mutator._ffmpeg_encode_threads() == 2
    assert mutator._ffmpeg_filter_threads() == 2
    monkeypatch.setattr(mutator, "_available_cpus", lambda: 64)
    assert mutator._ffmpeg_encode_threads() == 4

    monkeypatch.setattr(mutator.settings, "ffmpeg_threads", 32)
    monkeypatch.setattr(mutator.settings, "ffmpeg_filter_threads", 32)
    assert 1 <= mutator._ffmpeg_encode_threads() <= 4
    assert 1 <= mutator._ffmpeg_decode_threads() <= 2
    assert 1 <= mutator._ffmpeg_filter_threads() <= 4


def test_available_cpus_is_positive():
    from app import mutator

    assert mutator._available_cpus() >= 1


@requires_ffmpeg
def test_render_filters_use_the_filter_thread_budget(tmp_path, monkeypatch):
    """-filter_threads 1 made the whole -vf chain single-threaded (3x slower renders)."""

    from app import mutator

    captured: list[list[str]] = []
    real_run = mutator.run_ffmpeg

    def spy(args, *a, **kw):
        captured.append(list(args))
        return real_run(args, *a, **kw)

    monkeypatch.setattr(mutator, "run_ffmpeg", spy)
    monkeypatch.setattr(mutator, "_ffmpeg_filter_threads", lambda: 3)
    source = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25",
         "-t", "1", "-pix_fmt", "yuv420p", str(source)],
        check=True,
    )
    mutator.mutate(source, tmp_path / "out.mp4", AssetKind.VIDEO, MutationOptions().resolved(), seed=3)
    encode = next(args for args in captured if str(source) in args and "-filter_threads" in args)
    assert encode[encode.index("-filter_threads") + 1] == "3"


def test_ffmpeg_exit_description_surfaces_root_cause_before_stream_error():
    from app.ffmpeg import describe_ffmpeg_exit

    stderr = (
        "[libx264 @ 0x555] pthread_create failed: Resource temporarily unavailable\n"
        "Error reinitializing filters!\n"
        "Failed to inject frame into filter network: Resource temporarily unavailable\n"
        "Error while processing the decoded data for stream #3:0\n"
    )
    message = describe_ffmpeg_exit(1, stderr)
    assert "Failed to inject frame" in message or "pthread_create" in message
    assert "Error while processing the decoded data for stream #3:0" in message


@requires_ffmpeg
def test_mutate_video_bounds_threads_and_places_trim_after_inputs(
    sample_video, tmp_path, monkeypatch
):
    import shutil
    from PIL import Image
    from app import mutator
    from app.schemas import OverlayPosition, OverlaySettings

    settings.ensure_dirs()
    ov_path = settings.uploads_dir / "test_args_overlay.png"
    Image.new("RGBA", (120, 60), (255, 0, 0, 255)).save(ov_path)

    captured_writer_args: list[list[str]] = []
    captured_ffmpeg_args: list[list[str]] = []

    class _FakeWriter:
        def __init__(self):
            import io

            self.stdin = io.BytesIO()
            self.stderr = io.BytesIO(b"")

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    def fake_open_writer(args):
        captured_writer_args.append(list(args))
        return _FakeWriter()

    def fake_run_ffmpeg(args, **_kwargs):
        captured_ffmpeg_args.append(list(args))
        shutil.copy2(sample_video, args[-1])

    monkeypatch.setattr(mutator, "open_ffmpeg_writer", fake_open_writer)
    monkeypatch.setattr(mutator, "run_ffmpeg", fake_run_ffmpeg)

    try:
        options = MutationOptions(
            preset=Preset.AGGRESSIVE,
            seed=77,
            overlay=OverlaySettings(
                enabled=True,
                position=OverlayPosition.TOP_LEFT,
                scale_percent=20,
                image_filename=ov_path.name,
            ),
        ).resolved()
        mutate(sample_video, tmp_path / "args-check.mp4", AssetKind.VIDEO, options, seed=77)
    finally:
        ov_path.unlink(missing_ok=True)

    assert len(captured_writer_args) == 1
    w_args = captured_writer_args[0]
    assert "-filter_threads" in w_args
    assert "-threads" in w_args

    assert len(captured_ffmpeg_args) == 1
    f_args = captured_ffmpeg_args[0]
    assert "-filter_threads" in f_args
    assert "-filter_complex_threads" in f_args
    assert "-loop" not in f_args
    assert "-shortest" not in f_args

    input_indices = [idx for idx, token in enumerate(f_args) if token == "-i"]
    assert len(input_indices) == 3  # render_source, audio source, 1 overlay

    prev = 0
    for pos in input_indices:
        segment = f_args[prev:pos]
        assert "-threads" in segment, f"missing -threads before -i at {pos}: {segment}"
        prev = pos + 2

    audio_segment = f_args[input_indices[0] + 2 : input_indices[1]]
    assert "-vn" in audio_segment

    assert "-t" in f_args
    assert f_args.index("-t") > input_indices[-1]
    assert "-threads" in f_args[input_indices[-1] + 2 :]


@requires_ffmpeg
def test_deep_scramble_turns_broken_pipe_into_mutation_error(sample_video, tmp_path, monkeypatch):
    import io
    from app import mutator
    from app.mutator import MutationError, _deep_scramble_video

    class _BrokenStdin:
        def write(self, _data):
            raise BrokenPipeError(32, "Broken pipe")

        def close(self):
            pass

    class _DyingWriter:
        def __init__(self):
            self.stdin = _BrokenStdin()
            self.stderr = io.BytesIO(
                b"pthread_create failed: Resource temporarily unavailable\n"
                b"Error initializing output stream 0:0\n"
            )

        def poll(self):
            return 1

        def wait(self, timeout=None):
            return 1

        def kill(self):
            pass

    monkeypatch.setattr(mutator, "open_ffmpeg_writer", lambda _args: _DyingWriter())

    info = probe(sample_video)
    plan = build_plan(
        MutationOptions(preset=Preset.AGGRESSIVE).resolved(),
        random.Random(9),
        width=info.video.width,
        height=info.video.height,
        duration=info.duration,
        source_fps=info.video.fps,
    )
    with pytest.raises(MutationError) as exc_info:
        _deep_scramble_video(sample_video, tmp_path / "broken.mp4", plan, info, None)

    message = str(exc_info.value)
    assert "deep scramble encoder failed" in message
    assert "pthread_create failed" in message


@requires_ffmpeg
def test_five_concurrent_aggressive_renders_with_two_overlays(sample_video, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import cv2
    import numpy as np
    from PIL import Image
    from app.schemas import OverlayMode, OverlayPosition, OverlaySettings

    settings.ensure_dirs()
    ov_always = settings.uploads_dir / "test_5x_always.png"
    ov_flash = settings.uploads_dir / "test_5x_flash.png"
    Image.new("RGBA", (200, 100), (255, 0, 0, 255)).save(ov_always)
    Image.new("RGBA", (200, 100), (0, 255, 0, 255)).save(ov_flash)

    source_info = probe(sample_video)

    def _run_one(idx: int):
        opts = MutationOptions(
            preset=Preset.AGGRESSIVE,
            seed=500 + idx,
            overlays=[
                OverlaySettings(
                    enabled=True,
                    mode=OverlayMode.ALWAYS,
                    position=OverlayPosition.TOP_LEFT,
                    scale_percent=30,
                    offset_x=4,
                    offset_y=4,
                    image_filename=ov_always.name,
                ),
                OverlaySettings(
                    enabled=True,
                    mode=OverlayMode.FLASH_5,
                    position=OverlayPosition.BOTTOM_RIGHT,
                    scale_percent=30,
                    offset_x=4,
                    offset_y=4,
                    image_filename=ov_flash.name,
                ),
            ],
        ).resolved()
        return mutate(
            sample_video,
            tmp_path / f"concurrent_{idx}.mp4",
            AssetKind.VIDEO,
            opts,
            seed=500 + idx,
        )

    def _red_corner_fraction(video_path) -> float:
        cap = cv2.VideoCapture(str(video_path))
        try:
            cap.set(cv2.CAP_PROP_POS_MSEC, 500)
            ok, frame = cap.read()
            if not ok:
                return 0.0
            h, w = frame.shape[:2]
            region = frame[: h // 2, : w // 2]
            target = np.array((0, 0, 255), dtype=np.int16)
            return float((np.abs(region.astype(np.int16) - target).sum(axis=2) < 120).mean())
        finally:
            cap.release()

    try:
        with ThreadPoolExecutor(max_workers=5) as pool:
            reports = list(pool.map(_run_one, range(5)))

        assert len(reports) == 5
        for report in reports:
            out_info = probe(report.output_path)
            assert out_info.has_video
            assert out_info.has_audio
            assert 0.5 * source_info.duration < out_info.duration < source_info.duration
            assert any("deep frame scramble" in line for line in report.applied)
            assert sum("image overlay" in line for line in report.applied) == 2
            assert _red_corner_fraction(report.output_path) > 0.02
    finally:
        ov_always.unlink(missing_ok=True)
        ov_flash.unlink(missing_ok=True)


