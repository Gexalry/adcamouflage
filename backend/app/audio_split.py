"""Lightweight vocal/music separation and broadcast dubbing mixdown.

Preserves original music and ambient SFX ("Keep background audio") using:
1. Pure NumPy vectorized STFT/iSTFT + ``onnxruntime`` CPU inference against
   ``Kim_Vocal_2.onnx`` (lazily cached in ``settings.models_dir``; no PyTorch
   dependency), with
2. Automatic FFmpeg sidechain-ducking & mid-band suppression fallback when
   ``onnxruntime`` or network download is unavailable.
"""

from __future__ import annotations

import logging
import subprocess
import threading
import wave
from pathlib import Path
from typing import Any

import httpx
import numpy as np

from .config import settings
from .ffmpeg import MediaError, run_ffmpeg

logger = logging.getLogger(__name__)

# Kim_Vocal_2 MDX-Net ONNX architecture constants
_N_FFT = 7680
_HOP_LENGTH = 1024
_DIM_F = 3072
_DIM_T = 256
_SAMPLE_RATE = 44100
_COMPENSATE = 1.009
_N_BINS = _N_FFT // 2 + 1  # 3841
_CHUNK_SAMPLES = _HOP_LENGTH * (_DIM_T - 1)  # 261,120
_TRIM = _N_FFT // 2  # 3840

_SESSION_LOCK = threading.Lock()
_CACHED_SESSION: Any = None
_MODEL_DOWNLOAD_FAILED = False


def _ensure_vocal_onnx_model() -> Path | None:
    """Return local path to Kim_Vocal_2.onnx if present or downloadable."""

    global _MODEL_DOWNLOAD_FAILED
    if not settings.vocal_split_enabled:
        return None
    settings.models_dir.mkdir(parents=True, exist_ok=True)
    model_path = settings.models_dir / "Kim_Vocal_2.onnx"
    if model_path.is_file() and model_path.stat().st_size > 10_000_000:
        return model_path
    if _MODEL_DOWNLOAD_FAILED or not settings.vocal_model_url:
        return None

    tmp = model_path.with_suffix(".onnx.part")
    try:
        logger.info("Downloading vocal separation model to %s", model_path)
        with httpx.stream("GET", settings.vocal_model_url, follow_redirects=True, timeout=60.0) as resp:
            resp.raise_for_status()
            with tmp.open("wb") as handle:
                for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                    if chunk:
                        handle.write(chunk)
        if tmp.stat().st_size < 10_000_000:
            raise RuntimeError("downloaded vocal model looks incomplete")
        tmp.replace(model_path)
        return model_path
    except Exception:  # noqa: BLE001 - always degrade cleanly to FFmpeg ducking
        _MODEL_DOWNLOAD_FAILED = True
        tmp.unlink(missing_ok=True)
        logger.warning("Could not fetch ONNX vocal separator; falling back to FFmpeg bed preservation", exc_info=True)
        return None


def _get_onnx_session() -> tuple[Any, str] | None:
    global _CACHED_SESSION
    with _SESSION_LOCK:
        if _CACHED_SESSION is not None:
            return _CACHED_SESSION
        try:
            import onnxruntime as ort  # type: ignore[import-untyped]
        except ImportError:
            return None
        model_path = _ensure_vocal_onnx_model()
        if model_path is None:
            return None
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        session = ort.InferenceSession(str(model_path), opts, providers=["CPUExecutionProvider"])
        input_name = session.get_inputs()[0].name
        _CACHED_SESSION = (session, input_name)
        return _CACHED_SESSION


def _stft_center(signal: np.ndarray, window: np.ndarray) -> np.ndarray:
    """Vectorized centered STFT matching librosa output shape ``(N_BINS, DIM_T)``."""

    padded = np.pad(signal, (_TRIM, _TRIM), mode="reflect")
    frames = np.lib.stride_tricks.sliding_window_view(padded, _N_FFT)[::_HOP_LENGTH]
    # Trim or pad to exact _DIM_T frames expected by MDX-Net
    if len(frames) > _DIM_T:
        frames = frames[:_DIM_T]
    elif len(frames) < _DIM_T:
        extra = np.zeros((_DIM_T - len(frames), _N_FFT), dtype=np.float32)
        frames = np.concatenate([frames, extra], axis=0)
    windowed = frames.astype(np.float32) * window
    return np.fft.rfft(windowed, axis=1).T.astype(np.complex64)


def _istft_center(spec: np.ndarray, window: np.ndarray, length: int) -> np.ndarray:
    """Exact overlap-add centered iSTFT recovering ``length`` float32 samples."""

    frames_time = np.fft.irfft(spec.T, n=_N_FFT, axis=1).astype(np.float32)
    n_frames = frames_time.shape[0]
    win_sq = window * window
    out_len = _N_FFT + (n_frames - 1) * _HOP_LENGTH
    acc = np.zeros(out_len, dtype=np.float64)
    norm = np.zeros(out_len, dtype=np.float64)
    for i in range(n_frames):
        pos = i * _HOP_LENGTH
        acc[pos : pos + _N_FFT] += frames_time[i] * window
        norm[pos : pos + _N_FFT] += win_sq
    mask = norm > 1e-8
    acc[mask] /= norm[mask]
    trimmed = acc[_TRIM : _TRIM + length]
    return trimmed.astype(np.float32)


def _read_wav_stereo_44k(wav_path: Path) -> np.ndarray:
    with wave.open(str(wav_path), "rb") as wf:
        channels = wf.getnchannels()
        frames = wf.readframes(wf.getnframes())
    pcm = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if channels == 1:
        return np.stack([pcm, pcm], axis=0)
    stereo = pcm.reshape(-1, channels).T
    if channels > 2:
        stereo = stereo[:2]
    return stereo


def _write_wav_stereo(wav_path: Path, stereo: np.ndarray, sample_rate: int = _SAMPLE_RATE) -> None:
    clipped = np.clip(stereo.T, -1.0, 1.0)
    pcm16 = (clipped * 32767.0).astype(np.int16)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())


def extract_background_stem(
    source_media: Path,
    dest_bg_wav: Path,
    *,
    trim_head: float = 0.0,
    duration: float | None = None,
) -> bool:
    """Extract instrumental / ambient stem into ``dest_bg_wav`` (44.1 kHz stereo).

    Returns ``True`` when neural ONNX vocal separation succeeded, or ``False``
    when the lightweight FFmpeg background fallback was used.
    """

    raw_44k = dest_bg_wav.with_name(f"{dest_bg_wav.stem}.src44k.wav")
    extract_args = ["-vn"]
    if trim_head > 0:
        extract_args += ["-ss", f"{trim_head:.3f}"]
    extract_args += ["-i", str(source_media)]
    if duration and duration > 0:
        extract_args += ["-t", f"{duration:.3f}"]
    extract_args += ["-ar", str(_SAMPLE_RATE), "-ac", "2", "-c:a", "pcm_s16le", str(raw_44k)]

    try:
        run_ffmpeg(extract_args, stage="extract-audio")
    except MediaError:
        raw_44k.unlink(missing_ok=True)
        return False

    try:
        sess_tuple = _get_onnx_session()
        if sess_tuple is not None:
            session, input_name = sess_tuple
            audio = _read_wav_stereo_44k(raw_44k)
            n_samples = audio.shape[1]
            if n_samples > 0:
                gen_size = _CHUNK_SAMPLES - 2 * _TRIM
                pad_size = (gen_size - (n_samples % gen_size)) % gen_size
                audio_padded = np.pad(audio, ((0, 0), (_TRIM, _TRIM + pad_size)), mode="reflect")
                window = np.hanning(_N_FFT).astype(np.float32)

                vocals_l: list[np.ndarray] = []
                vocals_r: list[np.ndarray] = []
                cursor = 0
                while cursor < n_samples + pad_size:
                    chunk = audio_padded[:, cursor : cursor + _CHUNK_SAMPLES]
                    if chunk.shape[1] < _CHUNK_SAMPLES:
                        chunk = np.pad(chunk, ((0, 0), (0, _CHUNK_SAMPLES - chunk.shape[1])), mode="reflect")
                    spec_l = _stft_center(chunk[0], window)
                    spec_r = _stft_center(chunk[1], window)
                    tensor = np.stack(
                        [
                            spec_l.real[:_DIM_F, :_DIM_T],
                            spec_l.imag[:_DIM_F, :_DIM_T],
                            spec_r.real[:_DIM_F, :_DIM_T],
                            spec_r.imag[:_DIM_F, :_DIM_T],
                        ],
                        axis=0,
                    )[None, :, :, :].astype(np.float32)
                    pred = session.run(None, {input_name: tensor})[0][0]
                    pad_bins = _N_BINS - _DIM_F
                    c_l = np.pad(pred[0], ((0, pad_bins), (0, 0))) + 1j * np.pad(pred[1], ((0, pad_bins), (0, 0)))
                    c_r = np.pad(pred[2], ((0, pad_bins), (0, 0))) + 1j * np.pad(pred[3], ((0, pad_bins), (0, 0)))
                    wav_l = _istft_center(c_l, window, _CHUNK_SAMPLES)[_TRIM:-_TRIM]
                    wav_r = _istft_center(c_r, window, _CHUNK_SAMPLES)[_TRIM:-_TRIM]
                    vocals_l.append(wav_l)
                    vocals_r.append(wav_r)
                    cursor += gen_size

                full_l = np.concatenate(vocals_l)[:n_samples]
                full_r = np.concatenate(vocals_r)[:n_samples]
                vocals = np.stack([full_l, full_r], axis=0)
                instrumental = audio[:, :n_samples] - vocals * _COMPENSATE
                _write_wav_stereo(dest_bg_wav, instrumental, _SAMPLE_RATE)
                return True

        # Fallback: notch speech fundamentals (220Hz–3200Hz) slightly and keep ambient warmth.
        fallback_args = [
            "-i",
            str(raw_44k),
            "-af",
            "equalizer=f=320:t=q:w=1.0:g=-7,equalizer=f=1200:t=q:w=0.9:g=-11,equalizer=f=2800:t=q:w=1.1:g=-8,volume=0.45",
            "-ar",
            str(_SAMPLE_RATE),
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(dest_bg_wav),
        ]
        run_ffmpeg(fallback_args, stage="bg-fallback")
    except Exception:  # noqa: BLE001 - fall back cleanly if ONNX inference raises unexpectedly
        logger.warning("ONNX stem separation failed; using FFmpeg ambient bed fallback", exc_info=True)
        if not dest_bg_wav.exists() and raw_44k.exists():
            try:
                run_ffmpeg(
                    [
                        "-i",
                        str(raw_44k),
                        "-af",
                        "equalizer=f=320:t=q:w=1.0:g=-7,equalizer=f=1200:t=q:w=0.9:g=-11,equalizer=f=2800:t=q:w=1.1:g=-8,volume=0.45",
                        "-ar",
                        str(_SAMPLE_RATE),
                        "-ac",
                        "2",
                        "-c:a",
                        "pcm_s16le",
                        str(dest_bg_wav),
                    ],
                    stage="bg-fallback",
                )
            except MediaError:
                pass
    finally:
        raw_44k.unlink(missing_ok=True)
    return False


def mix_dub_with_background(
    dub_wav: Path,
    dest_mixed_wav: Path,
    *,
    source_media: Path | None = None,
    keep_background: bool = True,
    background_volume: float = 0.75,
    ducking_strength: float = 0.65,
    trim_head: float = 0.0,
    duration: float | None = None,
) -> bool:
    """Mix dubbed voice track with optional separated background bed + sidechain ducking."""

    bg_wav = dest_mixed_wav.with_name(f"{dest_mixed_wav.stem}.bg.wav")
    neural_used = False
    try:
        has_bg = False
        if keep_background and source_media is not None and background_volume > 0.01:
            neural_used = extract_background_stem(
                source_media, bg_wav, trim_head=trim_head, duration=duration
            )
            has_bg = bg_wav.is_file() and bg_wav.stat().st_size > 100

        if has_bg:
            ratio = round(2.0 + max(0.0, min(1.0, ducking_strength)) * 6.0, 2)
            bg_gain = max(0.05, min(1.5, float(background_volume)))
            # Sidechain duck music under spoken dubbing, then broadcast-level total output.
            filter_graph = (
                f"[0:a]aresample=44100,aformat=channel_layouts=stereo,volume=1.05,asplit=2[dub][sc];"
                f"[1:a]aresample=44100,aformat=channel_layouts=stereo,volume={bg_gain:.3f}[bg];"
                f"[bg][sc]sidechaincompress=threshold=0.025:ratio={ratio}:attack=18:release=260[bg_ducked];"
                f"[dub][bg_ducked]amix=inputs=2:duration=first:normalize=0,loudnorm=I=-14:TP=-1.5:LRA=11[aout]"
            )
            args = [
                "-i",
                str(dub_wav),
                "-i",
                str(bg_wav),
                "-filter_complex",
                filter_graph,
                "-map",
                "[aout]",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(dest_mixed_wav),
            ]
        else:
            args = [
                "-i",
                str(dub_wav),
                "-af",
                "aresample=44100,aformat=channel_layouts=stereo,loudnorm=I=-14:TP=-1.5:LRA=11",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(dest_mixed_wav),
            ]
        run_ffmpeg(args, stage="audio-mix")
    finally:
        bg_wav.unlink(missing_ok=True)
    return neural_used
