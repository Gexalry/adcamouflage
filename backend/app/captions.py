"""Direct-response subtitle formatting, SRT/VTT parsing, and ASS script rendering.

Generates viral high-CTR subtitle animations (Hormozi word-pop, Viral Creator Pop,
UGC Pill Box, Bold Hook Bar, Minimal Pro) with native RTL Arabic font shaping via
``libass`` + HarfBuzz + FriBidi and bundled static ExtraBold/Black weights.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Iterable

from .schemas import CaptionCue, CaptionPosition, CaptionSettings, CaptionTemplate, CaptionWord

FONTS_DIR = Path(__file__).resolve().parent / "fonts"

_ARABIC_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
_HEBREW_RE = re.compile(r"[\u0590-\u05FF]")
_SRT_TIME_RE = re.compile(
    r"(?P<h>\d{1,3}):(?P<m>\d{2}):(?P<s>\d{2})[,.](?P<ms>\d{1,3})"
)
_VTT_TIME_SHORT_RE = re.compile(
    r"(?P<m>\d{1,3}):(?P<s>\d{2})[.](?P<ms>\d{1,3})"
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def contains_rtl_text(text: str) -> bool:
    """True when the text contains Arabic or Hebrew characters."""

    return bool(_ARABIC_RE.search(text) or _HEBREW_RE.search(text))


def is_rtl_language(language_code: str | None) -> bool:
    code = (language_code or "").strip().lower()
    return code.startswith(("ar", "he", "fa", "ur"))


def hex_to_ass_color(hex_color: str, alpha: int = 0) -> str:
    """Convert ``#RRGGBB`` to ASS ``&HAABBGGRR`` color literal."""

    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) != 6:
        cleaned = "FFFFFF"
    r = cleaned[0:2].upper()
    g = cleaned[2:4].upper()
    b = cleaned[4:6].upper()
    a = f"{max(0, min(255, int(alpha))):02X}"
    return f"&H{a}{b}{g}{r}&"


def format_ass_time(seconds: float) -> str:
    """Format seconds as ``H:MM:SS.cs`` (centiseconds) required by ASS."""

    clamped = max(0.0, float(seconds))
    total_cs = int(round(clamped * 100.0))
    cs = total_cs % 100
    total_sec = total_cs // 100
    s = total_sec % 60
    total_min = total_sec // 60
    m = total_min % 60
    h = total_min // 60
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def format_srt_time(seconds: float) -> str:
    """Format seconds as ``HH:MM:SS,mmm`` required by SRT."""

    clamped = max(0.0, float(seconds))
    total_ms = int(round(clamped * 1000.0))
    ms = total_ms % 1000
    total_sec = total_ms // 1000
    s = total_sec % 60
    total_min = total_sec // 60
    m = total_min % 60
    h = total_min // 60
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _parse_timestamp_token(token: str) -> float | None:
    token = token.strip()
    m = _SRT_TIME_RE.match(token)
    if m:
        ms = m.group("ms").ljust(3, "0")[:3]
        return (
            int(m.group("h")) * 3600
            + int(m.group("m")) * 60
            + int(m.group("s"))
            + int(ms) / 1000.0
        )
    m_short = _VTT_TIME_SHORT_RE.match(token)
    if m_short:
        ms = m_short.group("ms").ljust(3, "0")[:3]
        return int(m_short.group("m")) * 60 + int(m_short.group("s")) + int(ms) / 1000.0
    return None


def parse_subtitles(raw_text: str) -> list[CaptionCue]:
    """Parse ``.srt`` or ``.vtt`` subtitle text into timed CaptionCues."""

    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    blocks = re.split(r"\n{2,}", normalized.strip())
    cues: list[CaptionCue] = []
    idx = 0
    for block in blocks:
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        if not lines:
            continue
        if lines[0].upper().startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue
        arrow_line_idx = next((i for i, line in enumerate(lines) if "-->" in line), -1)
        if arrow_line_idx < 0:
            continue
        timing_line = lines[arrow_line_idx]
        left, _, right = timing_line.partition("-->")
        right_time = right.strip().split()[0] if right.strip() else ""
        start = _parse_timestamp_token(left)
        end = _parse_timestamp_token(right_time)
        if start is None or end is None:
            continue
        body_lines = lines[arrow_line_idx + 1 :]
        text = " ".join(_HTML_TAG_RE.sub("", ln).strip() for ln in body_lines).strip()
        if not text:
            continue
        idx += 1
        cue = CaptionCue(
            id=f"cue_{idx}",
            start=round(start, 3),
            end=round(max(end, start + 0.2), 3),
            text=text,
        )
        cue.words = synthesize_word_timings(cue.text, cue.start, cue.end, speaker=cue.speaker)
        cues.append(cue)
    return cues


def cues_to_srt(cues: Iterable[CaptionCue]) -> str:
    """Serialize cues back to standard SRT format."""

    blocks: list[str] = []
    for index, cue in enumerate(cues, start=1):
        blocks.append(
            f"{index}\n{format_srt_time(cue.start)} --> {format_srt_time(cue.end)}\n{cue.text.strip()}"
        )
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def synthesize_word_timings(
    text: str,
    start: float,
    end: float,
    *,
    speaker: str | None = None,
) -> list[CaptionWord]:
    """Generate character-weighted per-word timings across ``[start, end]``."""

    tokens = [tok.strip() for tok in re.split(r"\s+", text.strip()) if tok.strip()]
    if not tokens:
        return []
    span = max(0.15, float(end) - float(start))
    weights = [max(2.0, float(len(re.sub(r"[^\w\u0600-\u06FF]", "", tok))) + 1.0) for tok in tokens]
    total_w = sum(weights) or float(len(tokens))
    words: list[CaptionWord] = []
    cursor = float(start)
    for idx, (tok, weight) in enumerate(zip(tokens, weights)):
        share = span * (weight / total_w)
        w_end = float(end) if idx == len(tokens) - 1 else min(float(end), cursor + share)
        words.append(
            CaptionWord(
                text=tok,
                start=round(cursor, 3),
                end=round(max(cursor + 0.04, w_end), 3),
                speaker=speaker,
            )
        )
        cursor = w_end
    return words


def group_words_into_cues(
    words: list[CaptionWord],
    *,
    max_words_per_cue: int = 3,
    max_gap_seconds: float = 0.45,
) -> list[CaptionCue]:
    """Chunk a flat stream of timed words into punchy short-form ad cues."""

    if not words:
        return []
    max_words = max(1, min(8, int(max_words_per_cue)))
    cues: list[CaptionCue] = []
    bucket: list[CaptionWord] = []

    def _flush() -> None:
        if not bucket:
            return
        joined = " ".join(w.text.strip() for w in bucket if w.text.strip()).strip()
        if joined:
            cues.append(
                CaptionCue(
                    id=f"cue_{len(cues) + 1}",
                    start=round(bucket[0].start, 3),
                    end=round(max(bucket[-1].end, bucket[0].start + 0.15), 3),
                    text=joined,
                    speaker=bucket[0].speaker,
                    words=list(bucket),
                )
            )
        bucket.clear()

    for word in words:
        if not word.text.strip():
            continue
        if bucket:
            gap = word.start - bucket[-1].end
            speaker_changed = (
                word.speaker is not None
                and bucket[-1].speaker is not None
                and word.speaker != bucket[-1].speaker
            )
            if gap > max_gap_seconds or speaker_changed or len(bucket) >= max_words:
                _flush()
        bucket.append(word)
        if word.text.rstrip().endswith((".", "!", "?", "؟", "…")) and len(bucket) >= 2:
            _flush()
    _flush()
    return cues


def rechunk_cues(cues: list[CaptionCue], max_words_per_line: int) -> list[CaptionCue]:
    """Split oversized cues by ``max_words_per_line`` while preserving word timings."""

    limit = max(1, min(8, int(max_words_per_line)))
    out: list[CaptionCue] = []
    for cue in cues:
        words = cue.words or synthesize_word_timings(cue.text, cue.start, cue.end, speaker=cue.speaker)
        if not words:
            continue
        if len(words) <= limit:
            out.append(cue.model_copy(update={"words": words}))
            continue
        for idx in range(0, len(words), limit):
            chunk = words[idx : idx + limit]
            text = " ".join(w.text for w in chunk).strip()
            out.append(
                CaptionCue(
                    id=f"{cue.id}_{idx // limit + 1}",
                    start=chunk[0].start,
                    end=max(chunk[-1].end, chunk[0].start + 0.12),
                    text=text,
                    speaker=cue.speaker,
                    words=chunk,
                )
            )
    return out


def escape_ffmpeg_filter_value(path: str | Path) -> str:
    """Escape a filesystem path for FFmpeg's ``-vf`` / ``-filter_complex`` option parser."""

    raw = str(path).replace("\\", "/")
    raw = raw.replace(":", r"\:")
    raw = raw.replace("'", r"\'")
    raw = raw.replace("[", r"\[").replace("]", r"\]")
    return raw


def _escape_ass_text(text: str) -> str:
    return (
        text.replace("\\", r"\\")
        .replace("{", r"\{")
        .replace("}", r"\}")
        .replace("\n", r"\N")
    )


def _target_y_px(settings: CaptionSettings, height: int) -> int:
    pct_map = {
        CaptionPosition.BOTTOM_SAFE: 74.0,
        CaptionPosition.CENTER: 50.0,
        CaptionPosition.TOP_SAFE: 18.0,
        CaptionPosition.CUSTOM: float(settings.y_percent),
    }
    pct = pct_map.get(settings.position, 74.0)
    return int(round(height * max(8.0, min(92.0, pct)) / 100.0))


def _style_definition(
    settings: CaptionSettings,
    width: int,
    height: int,
    rtl: bool,
) -> tuple[str, bool, int]:
    """Return (ASS V4+ Style line, word_pop_enabled, font_size)."""

    min_dim = max(360.0, float(min(width, height)))
    scale = min_dim / 1080.0
    user_scale = float(settings.font_scale)
    font_name = "Cairo" if rtl else "Montserrat ExtraBold"
    if rtl and not (FONTS_DIR / "Cairo-Black.ttf").exists():
        font_name = "Noto Sans Arabic"

    primary_hex = settings.text_color
    highlight_hex = settings.highlight_color
    box_hex = settings.box_color

    if settings.template is CaptionTemplate.HORMOZI:
        font_size = max(30, int(round(88 * scale * user_scale)))
        outline = max(3, int(round(7 * scale * user_scale)))
        shadow = max(2, int(round(5 * scale * user_scale)))
        border_style = 1
        primary = hex_to_ass_color(primary_hex, 0)
        outline_col = hex_to_ass_color("#000000", 0)
        back_col = hex_to_ass_color("#000000", 120)
        word_pop = True
        spacing = 0 if rtl else 1
    elif settings.template is CaptionTemplate.VIRAL_POP:
        font_size = max(28, int(round(82 * scale * user_scale)))
        outline = max(3, int(round(6 * scale * user_scale)))
        shadow = max(2, int(round(4 * scale * user_scale)))
        border_style = 1
        primary = hex_to_ass_color(primary_hex, 0)
        outline_col = hex_to_ass_color("#0A0D14", 0)
        back_col = hex_to_ass_color("#000000", 110)
        word_pop = True
        spacing = 0
    elif settings.template is CaptionTemplate.UGC_PILL:
        font_size = max(26, int(round(68 * scale * user_scale)))
        outline = max(8, int(round(16 * scale * user_scale)))
        shadow = 0
        border_style = 3
        primary = hex_to_ass_color(primary_hex, 0)
        outline_col = hex_to_ass_color(box_hex, 45)
        back_col = hex_to_ass_color(box_hex, 45)
        word_pop = True
        spacing = 0
    elif settings.template is CaptionTemplate.BOLD_HOOK:
        font_size = max(28, int(round(76 * scale * user_scale)))
        outline = max(8, int(round(18 * scale * user_scale)))
        shadow = 0
        border_style = 3
        primary = hex_to_ass_color(highlight_hex, 0)
        outline_col = hex_to_ass_color("#000000", 20)
        back_col = hex_to_ass_color("#000000", 20)
        word_pop = False
        spacing = 0 if rtl else 1
    else:  # MINIMAL_PRO
        font_size = max(24, int(round(62 * scale * user_scale)))
        outline = max(2, int(round(4 * scale * user_scale)))
        shadow = max(1, int(round(2 * scale * user_scale)))
        border_style = 1
        primary = hex_to_ass_color(primary_hex, 0)
        outline_col = hex_to_ass_color("#090D16", 20)
        back_col = hex_to_ass_color("#000000", 130)
        word_pop = False
        spacing = 0

    margin_lr = max(28, int(round(width * 0.06)))
    if rtl and word_pop:
        # For RTL ASS `\k` karaoke, PrimaryColour paints words as they are spoken
        # and SecondaryColour holds upcoming unspoken words without breaking FriBidi runs.
        style_primary = hex_to_ass_color(highlight_hex, 0)
        style_secondary = hex_to_ass_color(primary_hex, 0)
    else:
        style_primary = primary
        style_secondary = hex_to_ass_color(highlight_hex, 0)
    style = (
        f"Style: Default,{font_name},{font_size},{style_primary},{style_secondary},{outline_col},{back_col},"
        f"-1,0,0,0,100,100,{spacing},0,{border_style},{outline},{shadow},5,{margin_lr},{margin_lr},24,1"
    )
    return style, word_pop, font_size


def _format_cue_word(raw_word: str, *, uppercase: bool, rtl: bool) -> str:
    cleaned = raw_word.strip()
    if uppercase and not rtl and not contains_rtl_text(cleaned):
        return cleaned.upper()
    return cleaned


def build_ass_subtitles(
    cues: list[CaptionCue],
    width: int,
    height: int,
    settings: CaptionSettings,
    *,
    trim_head: float = 0.0,
    total_duration: float | None = None,
) -> str:
    """Compile timed CaptionCues into an ASS subtitle script tailored for `(width, height)`."""

    width = max(320, int(width))
    height = max(320, int(height))
    chunked = rechunk_cues(cues, settings.max_words_per_line)

    rtl = (
        settings.rtl
        if settings.rtl is not None
        else (
            is_rtl_language(settings.language)
            or any(contains_rtl_text(c.text) for c in chunked)
        )
    )
    style_line, word_pop, _font_size = _style_definition(settings, width, height, rtl)
    y_px = _target_y_px(settings, height)
    x_px = width // 2
    pos_tag = rf"\an5\pos({x_px},{y_px})"
    hl_ass = hex_to_ass_color(settings.highlight_color, 0)
    txt_ass = hex_to_ass_color(settings.text_color, 0)

    header = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "Collisions: Normal",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        style_line,
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    events: list[str] = []
    trim = max(0.0, float(trim_head))
    limit_dur = float(total_duration) if total_duration and total_duration > 0 else None

    for cue in chunked:
        rel_start = cue.start - trim
        rel_end = cue.end - trim
        if rel_end <= 0.02:
            continue
        rel_start = max(0.0, rel_start)
        if limit_dur is not None:
            if rel_start >= limit_dur:
                continue
            rel_end = min(limit_dur, rel_end)
        if rel_end - rel_start < 0.05:
            continue

        words = cue.words or synthesize_word_timings(cue.text, cue.start, cue.end, speaker=cue.speaker)
        if word_pop and len(words) > 0:
            if rtl:
                # Native ASS `\k` keeps FriBidi shaping and logical word order intact across RTL scripts.
                k_parts: list[str] = []
                for idx, tok in enumerate(words):
                    w_s = max(rel_start, tok.start - trim)
                    w_e = min(rel_end, tok.end - trim)
                    if idx == len(words) - 1:
                        w_e = rel_end
                    dur_cs = max(4, int(round((w_e - w_s) * 100.0)))
                    token_txt = _escape_ass_text(
                        _format_cue_word(tok.text, uppercase=settings.uppercase, rtl=rtl)
                    )
                    k_parts.append(rf"{{\k{dur_cs}}}{token_txt}")
                line_body = "\u202B" + " ".join(k_parts) + "\u202C"
                events.append(
                    f"Dialogue: 0,{format_ass_time(rel_start)},{format_ass_time(rel_end)},Default,,0,0,0,,{{{pos_tag}}}{line_body}"
                )
            else:
                # Emit non-overlapping step events across each word's active span so the
                # currently spoken word highlights sharply and pops cleanly in LTR scripts.
                for active_idx, active_word in enumerate(words):
                    w_start = max(rel_start, active_word.start - trim)
                    w_end = min(rel_end, active_word.end - trim)
                    if active_idx == 0:
                        w_start = rel_start
                    if active_idx == len(words) - 1:
                        w_end = rel_end
                    if w_end - w_start < 0.03:
                        continue

                    rendered_tokens: list[str] = []
                    for idx, tok in enumerate(words):
                        token_txt = _escape_ass_text(
                            _format_cue_word(tok.text, uppercase=settings.uppercase, rtl=rtl)
                        )
                        if idx == active_idx:
                            rendered_tokens.append(
                                rf"{{\1c{hl_ass}\fscx110\fscy110}}{token_txt}{{\1c{txt_ass}\fscx100\fscy100}}"
                            )
                        else:
                            rendered_tokens.append(token_txt)
                    line_body = " ".join(rendered_tokens)
                    pop_in = (
                        r"\t(0,65,\fscx103\fscy103)\t(65,130,\fscx100\fscy100)" if active_idx == 0 else ""
                    )
                    events.append(
                        f"Dialogue: 0,{format_ass_time(w_start)},{format_ass_time(w_end)},Default,,0,0,0,,{{{pos_tag}{pop_in}}}{line_body}"
                    )
        else:
            raw_line = _format_cue_word(cue.text, uppercase=settings.uppercase, rtl=rtl)
            body = _escape_ass_text(raw_line)
            if rtl:
                body = f"\u202B{body}\u202C"
            events.append(
                f"Dialogue: 0,{format_ass_time(rel_start)},{format_ass_time(rel_end)},Default,,0,0,0,,{{{pos_tag}}}{body}"
            )

    return "\n".join(header + events) + "\n"
