"use client";

import clsx from "clsx";
import {
  Check,
  Download,
  FileText,
  Globe,
  Languages,
  Loader2,
  Mic,
  Music2,
  Play,
  Plus,
  Sparkles,
  Square,
  Trash2,
  Upload,
  Wand2,
} from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";

import { UpgradeHint } from "@/components/OptionsPanel";
import {
  exportStudioSrt,
  fetchVoicePreviewUrl,
  getStudioCapabilities,
  getStudioVoices,
  parseStudioSrt,
  transcribeVideo,
  translateStudioCues,
} from "@/lib/api";
import type {
  CaptionCue,
  CaptionPosition,
  CaptionSettings,
  CaptionTemplate,
  CaptionWord,
  DubQualityMode,
  DubbingSettings,
  StudioCapabilities,
  StudioLanguage,
  StudioVoice,
} from "@/lib/types";

interface LocalizationPanelProps {
  mode: "captions" | "dubbing";
  captions: CaptionSettings;
  dubbing: DubbingSettings;
  onChangeCaptions: (next: CaptionSettings) => void;
  onChangeDubbing: (next: DubbingSettings) => void;
  firstVideo: File | null;
  onSeekPreview: (seconds: number) => void;
  dubLocked?: boolean;
  disabled?: boolean;
  upgradeHref?: string;
}

const FALLBACK_LANGUAGES: StudioLanguage[] = [
  { code: "original", label: "Original (Auto-Detect)", native_label: "Original Audio", rtl: false, dialect_note: "Keep source language", default_voice: "Kore" },
  { code: "en-US", label: "English (US)", native_label: "English · US", rtl: false, dialect_note: "Punchy US direct-response UGC", default_voice: "Puck" },
  { code: "en-GB", label: "English (UK)", native_label: "English · UK", rtl: false, dialect_note: "Clean British commercial voice", default_voice: "Aoede" },
  { code: "fr-FR", label: "French (France)", native_label: "Français", rtl: false, dialect_note: "Natural French e-commerce UGC", default_voice: "Zephyr" },
  { code: "de-DE", label: "German (DACH)", native_label: "Deutsch", rtl: false, dialect_note: "Crisp DACH direct-response", default_voice: "Orus" },
  { code: "es-ES", label: "Spanish (Global)", native_label: "Español", rtl: false, dialect_note: "Energetic Spanish / LATAM ad tone", default_voice: "Laomedeia" },
  { code: "pt-BR", label: "Portuguese (Brazil)", native_label: "Português", rtl: false, dialect_note: "Warm Brazilian conversational UGC", default_voice: "Achird" },
  { code: "it-IT", label: "Italian", native_label: "Italiano", rtl: false, dialect_note: "Expressive Italian product demo", default_voice: "Despina" },
  { code: "ar-SA", label: "Arabic (Gulf / Saudi)", native_label: "العربية · الخليج", rtl: true, dialect_note: "Natural Gulf commercial dialect", default_voice: "Sulafat" },
  { code: "ar-EG", label: "Arabic (Egyptian)", native_label: "العربية · مصر", rtl: true, dialect_note: "Conversational Egyptian UGC", default_voice: "Achird" },
  { code: "ar-DZ", label: "Arabic (Maghrebi / Darija)", native_label: "العربية · مغاربية", rtl: true, dialect_note: "Natural Maghrebi phrasing", default_voice: "Fenrir" },
  { code: "ar-XA", label: "Arabic (Modern Standard)", native_label: "العربية الفصحى", rtl: true, dialect_note: "Clean Modern Standard Arabic", default_voice: "Kore" },
  { code: "tr-TR", label: "Turkish", native_label: "Türkçe", rtl: false, dialect_note: "Direct Turkish e-commerce", default_voice: "Iapetus" },
  { code: "nl-NL", label: "Dutch", native_label: "Nederlands", rtl: false, dialect_note: "Natural Dutch social ad voice", default_voice: "Callirrhoe" },
];

const FALLBACK_VOICES: StudioVoice[] = [
  { id: "match_original", name: "Match Original Tone & Energy", gender: "auto", trait: "Acoustic Match", best_for: "Auto-matches original speaker tone & pacing" },
  { id: "Puck", name: "Puck · Upbeat Hook", gender: "male", trait: "Upbeat", best_for: "High-energy TikTok/Reels hooks" },
  { id: "Kore", name: "Kore · Firm Authority", gender: "female", trait: "Firm", best_for: "Direct-response & product explainers" },
  { id: "Zephyr", name: "Zephyr · Bright UGC", gender: "female", trait: "Bright", best_for: "Friendly testimonials & unboxing" },
  { id: "Fenrir", name: "Fenrir · Bold Closer", gender: "male", trait: "Excitable", best_for: "Flash sales & urgent offers" },
  { id: "Sulafat", name: "Sulafat · Warm Trust", gender: "female", trait: "Warm", best_for: "Beauty, home & problem-solution" },
  { id: "Aoede", name: "Aoede · Breezy Lifestyle", gender: "female", trait: "Breezy", best_for: "Casual organic Reels" },
  { id: "Orus", name: "Orus · Strong Narrator", gender: "male", trait: "Firm", best_for: "Gadgets & fitness hooks" },
];

const TEMPLATES: { id: CaptionTemplate; label: string; hint: string }[] = [
  { id: "hormozi", label: "Hormozi Punch", hint: "Word pop + heavy contrast" },
  { id: "viral_pop", label: "Creator Pop", hint: "Clean highlight bounce" },
  { id: "ugc_pill", label: "UGC Pill Box", hint: "Dark rounded box" },
  { id: "bold_hook", label: "Offer Bar", hint: "High-impact promo spotlight" },
  { id: "minimal_pro", label: "Minimal Clean", hint: "Editorial subtle look" },
];

const COLOR_SWATCHES = [
  { hex: "#FACC15", label: "Yellow" },
  { hex: "#22F57A", label: "Emerald" },
  { hex: "#0866FF", label: "Meta Blue" },
  { hex: "#FF3366", label: "Hot Coral" },
  { hex: "#38BDF8", label: "Sky" },
  { hex: "#FFFFFF", label: "White" },
];

function recalcWords(text: string, start: number, end: number, speaker?: string | null): CaptionWord[] {
  const tokens = text.trim().split(/\s+/).filter(Boolean);
  if (tokens.length === 0) return [];
  const span = Math.max(0.15, end - start);
  const weights = tokens.map((t) => Math.max(2, t.length + 1));
  const totalW = weights.reduce((a, b) => a + b, 0) || tokens.length;
  let cursor = start;
  return tokens.map((tok, i) => {
    const share = span * (weights[i] / totalW);
    const wEnd = i === tokens.length - 1 ? end : Math.min(end, cursor + share);
    const word: CaptionWord = {
      text: tok,
      start: Number(cursor.toFixed(3)),
      end: Number(Math.max(cursor + 0.04, wEnd).toFixed(3)),
      speaker: speaker ?? undefined,
    };
    cursor = wEnd;
    return word;
  });
}

export function LocalizationPanel({
  mode,
  captions,
  dubbing,
  onChangeCaptions,
  onChangeDubbing,
  firstVideo,
  onSeekPreview,
  dubLocked = false,
  disabled = false,
  upgradeHref = "/app/plan",
}: LocalizationPanelProps) {
  const [caps, setCaps] = useState<StudioCapabilities | null>(null);
  const [voices, setVoices] = useState<StudioVoice[]>(FALLBACK_VOICES);
  const [extendedLoaded, setExtendedLoaded] = useState(false);

  const [transcribing, setTranscribing] = useState(false);
  const [translating, setTranslating] = useState(false);
  const [previewBusy, setPreviewBusy] = useState(false);
  const [previewPlaying, setPreviewPlaying] = useState(false);
  const [srtImportOpen, setSrtImportOpen] = useState(false);
  const [srtDraft, setSrtDraft] = useState("");
  const [translateTarget, setTranslateTarget] = useState("ar-SA");
  const [activeDubScriptLang, setActiveDubScriptLang] = useState<string>("");
  const [brandTermsText, setBrandTermsText] = useState(() => dubbing.brand_terms.join(", "));
  const [statusMsg, setStatusMsg] = useState<{ ok: boolean; text: string } | null>(null);

  const srtInputRef = useRef<HTMLInputElement | null>(null);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const previewUrlRef = useRef<string | null>(null);

  useEffect(() => {
    getStudioCapabilities()
      .then((data) => {
        setCaps(data);
        if (data.curated_voices?.length) setVoices(data.curated_voices);
      })
      .catch(() => {
        /* Fallback defaults stay active silently */
      });
    return () => {
      if (previewUrlRef.current) URL.revokeObjectURL(previewUrlRef.current);
      audioRef.current?.pause();
    };
  }, []);

  const languages = caps?.languages?.length ? caps.languages : FALLBACK_LANGUAGES;
  const targetLangOptions = useMemo(() => languages.filter((l) => l.code !== "original"), [languages]);

  useEffect(() => {
    if (dubbing.target_languages.length > 0 && !dubbing.target_languages.includes(activeDubScriptLang)) {
      setActiveDubScriptLang(dubbing.target_languages[0]);
    }
  }, [dubbing.target_languages, activeDubScriptLang]);

  const setCap = (patch: Partial<CaptionSettings>) => onChangeCaptions({ ...captions, ...patch });
  const setDub = (patch: Partial<DubbingSettings>) => onChangeDubbing({ ...dubbing, ...patch });

  const parseBrandTerms = (raw: string): string[] =>
    raw
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean)
      .slice(0, 30);

  const handleTranscribe = async (): Promise<CaptionCue[] | null> => {
    if (!firstVideo) {
      setStatusMsg({ ok: false, text: "Upload a video in Step 01 Load first to transcribe speech." });
      return null;
    }
    setTranscribing(true);
    setStatusMsg(null);
    try {
      const res = await transcribeVideo(firstVideo, {
        languageHint: captions.language || "original",
        maxWordsPerLine: captions.max_words_per_line,
        brandTerms: parseBrandTerms(brandTermsText),
      });
      onChangeCaptions({
        ...captions,
        enabled: true,
        language: res.detected_language || captions.language,
        cues: res.cues,
      });
      if (res.speaker_profile?.style_cue && !dubbing.speaker_style_hint) {
        setDub({ speaker_style_hint: res.speaker_profile.style_cue });
      }
      setStatusMsg({
        ok: true,
        text: `Transcribed ${res.cues.length} timed lines (${res.detected_language || "auto"}). Edit any word below before rendering.`,
      });
      return res.cues;
    } catch (err) {
      setStatusMsg({ ok: false, text: err instanceof Error ? err.message : "Could not transcribe video audio." });
      return null;
    } finally {
      setTranscribing(false);
    }
  };

  const handleImportSrt = async (raw: string) => {
    if (!raw.trim()) return;
    setStatusMsg(null);
    try {
      const res = await parseStudioSrt(raw, captions.max_words_per_line);
      setCap({ enabled: true, cues: res.cues });
      setSrtImportOpen(false);
      setSrtDraft("");
      setStatusMsg({ ok: true, text: `Imported ${res.cues.length} subtitle lines from SRT/VTT.` });
    } catch (err) {
      setStatusMsg({ ok: false, text: err instanceof Error ? err.message : "Invalid SRT/VTT file." });
    }
  };

  const handleDownloadSrt = async () => {
    if (!captions.cues.length) return;
    try {
      const { srt } = await exportStudioSrt(captions.cues);
      const blob = new Blob([srt], { type: "text/plain;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `proteusflow_captions_${captions.language || "original"}.srt`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (err) {
      setStatusMsg({ ok: false, text: err instanceof Error ? err.message : "Could not export SRT." });
    }
  };

  const handleTranslateCaptions = async () => {
    let baseCues = captions.cues;
    if (!baseCues.length) {
      const transcribed = await handleTranscribe();
      if (!transcribed?.length) return;
      baseCues = transcribed;
    }
    setTranslating(true);
    setStatusMsg(null);
    try {
      const res = await translateStudioCues({
        cues: baseCues,
        targetLanguages: [translateTarget],
        sourceLanguage: captions.language,
        brandTerms: parseBrandTerms(brandTermsText),
        pacingMatch: false,
      });
      const localized = res.translations[translateTarget];
      if (localized?.length) {
        const entry = languages.find((l) => l.code === translateTarget);
        setCap({
          enabled: true,
          language: translateTarget,
          rtl: entry ? entry.rtl : null,
          cues: localized,
        });
        setStatusMsg({
          ok: true,
          text: `Translated ${localized.length} lines to ${entry?.label ?? translateTarget}. Preview updated live!`,
        });
      }
    } catch (err) {
      setStatusMsg({ ok: false, text: err instanceof Error ? err.message : "Translation failed." });
    } finally {
      setTranslating(false);
    }
  };

  const handlePrepareDubScripts = async () => {
    const targets = dubbing.target_languages;
    if (!targets.length) {
      setStatusMsg({ ok: false, text: "Pick at least 1 target dub language first." });
      return;
    }
    let baseCues = captions.cues;
    if (!baseCues.length) {
      const transcribed = await handleTranscribe();
      if (!transcribed?.length) return;
      baseCues = transcribed;
    }
    setTranslating(true);
    setStatusMsg(null);
    try {
      const res = await translateStudioCues({
        cues: baseCues,
        targetLanguages: targets,
        sourceLanguage: captions.language,
        brandTerms: parseBrandTerms(brandTermsText),
        pacingMatch: dubbing.match_timing,
      });
      const mergedScripts = { ...dubbing.translated_scripts, ...res.translations };
      setDub({ enabled: true, translated_scripts: mergedScripts });
      setActiveDubScriptLang(targets[0]);
      setStatusMsg({
        ok: true,
        text: `Localized timing-locked scripts ready for ${targets.length} market${targets.length === 1 ? "" : "s"}. Review lines below before rendering.`,
      });
    } catch (err) {
      setStatusMsg({ ok: false, text: err instanceof Error ? err.message : "Could not localize scripts." });
    } finally {
      setTranslating(false);
    }
  };

  const handlePlayVoicePreview = async (voiceIdOverride?: string) => {
    if (previewPlaying && audioRef.current) {
      audioRef.current.pause();
      setPreviewPlaying(false);
      return;
    }
    setPreviewBusy(true);
    setStatusMsg(null);
    try {
      const previewLang = activeDubScriptLang || dubbing.target_languages[0] || translateTarget || "en-US";
      const sampleLine =
        dubbing.translated_scripts[previewLang]?.[0]?.text ||
        captions.cues[0]?.text ||
        "";
      const url = await fetchVoicePreviewUrl({
        voiceId: voiceIdOverride || dubbing.voice_id,
        language: previewLang,
        text: sampleLine,
        styleHint: dubbing.speaker_style_hint,
        qualityMode: dubbing.quality_mode,
      });
      if (previewUrlRef.current) URL.revokeObjectURL(previewUrlRef.current);
      previewUrlRef.current = url;
      const audio = new Audio(url);
      audioRef.current = audio;
      audio.onended = () => setPreviewPlaying(false);
      audio.onerror = () => setPreviewPlaying(false);
      setPreviewPlaying(true);
      await audio.play();
    } catch (err) {
      setStatusMsg({ ok: false, text: err instanceof Error ? err.message : "Voice preview failed." });
      setPreviewPlaying(false);
    } finally {
      setPreviewBusy(false);
    }
  };

  const handleLoadExtendedVoices = async () => {
    try {
      const res = await getStudioVoices();
      if (res.voices?.length) setVoices(res.voices);
      setExtendedLoaded(true);
    } catch {
      /* Keep curated list */
    }
  };

  const updateCueText = (listKey: "captions" | string, index: number, newText: string) => {
    if (listKey === "captions") {
      const next = captions.cues.map((c, i) =>
        i === index ? { ...c, text: newText, words: recalcWords(newText, c.start, c.end, c.speaker) } : c,
      );
      setCap({ cues: next });
      return;
    }
    const existing = dubbing.translated_scripts[listKey] ?? [];
    const next = existing.map((c, i) =>
      i === index ? { ...c, text: newText, words: recalcWords(newText, c.start, c.end, c.speaker) } : c,
    );
    setDub({ translated_scripts: { ...dubbing.translated_scripts, [listKey]: next } });
  };

  const deleteCue = (index: number) => {
    setCap({ cues: captions.cues.filter((_, i) => i !== index) });
  };

  const addBlankCue = () => {
    const lastEnd = captions.cues.length ? captions.cues[captions.cues.length - 1].end : 0;
    const start = Number((lastEnd + 0.1).toFixed(2));
    const end = Number((start + 2.0).toFixed(2));
    const text = captions.language.startsWith("ar") ? "أضف النص هنا" : "New hook line";
    setCap({
      enabled: true,
      cues: [
        ...captions.cues,
        { id: `cue_${Date.now()}`, start, end, text, words: recalcWords(text, start, end) },
      ],
    });
  };

  const toggleTargetLang = (code: string) => {
    if (disabled || dubLocked) return;
    const current = dubbing.target_languages;
    if (current.includes(code)) {
      setDub({ target_languages: current.filter((c) => c !== code) });
    } else if (current.length < 5) {
      setDub({ enabled: true, target_languages: [...current, code] });
    } else {
      setStatusMsg({ ok: false, text: "Select up to 5 target markets per batch." });
    }
  };

  if (mode === "captions") {
    return (
      <div className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-black/[0.08] bg-black/[0.02] px-3.5 py-2.5 dark:border-white/10 dark:bg-white/[0.03]">
          <label className="flex cursor-pointer items-center gap-2.5 text-sm font-semibold text-black dark:text-slate-100">
            <input
              type="checkbox"
              className="h-4 w-4 accent-meta-500"
              checked={captions.enabled}
              disabled={disabled}
              onChange={(e) => setCap({ enabled: e.target.checked })}
            />
            Burn Auto-Captions onto rendered videos
          </label>
          {caps && !caps.configured ? (
            <span className="rounded-full border border-amber-400/50 bg-amber-50 px-2 py-0.5 font-mono text-[10px] font-medium text-amber-800 dark:bg-amber-500/10 dark:text-amber-300">
              SRT manual ready · AI key needed for auto-ASR
            </span>
          ) : (
            <span className="rounded-full border border-emerald-400/40 bg-emerald-500/10 px-2 py-0.5 font-mono text-[10px] font-medium text-emerald-700 dark:text-emerald-300">
              Word-sync &amp; RTL Arabic Ready
            </span>
          )}
        </div>

        {/* Action Strip: Generate / Import SRT / Translate */}
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            className="btn-primary !px-3 !py-2 !text-xs"
            disabled={disabled || transcribing || !firstVideo}
            onClick={() => void handleTranscribe()}
          >
            {transcribing ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden /> : <Wand2 className="h-3.5 w-3.5" aria-hidden />}
            {captions.cues.length ? "Re-transcribe video" : "Generate Captions from Video"}
          </button>

          <button
            type="button"
            className="btn-ghost !px-2.5 !py-2 !text-xs"
            disabled={disabled}
            onClick={() => setSrtImportOpen((o) => !o)}
          >
            <Upload className="h-3.5 w-3.5" aria-hidden />
            Import .SRT
          </button>

          {captions.cues.length > 0 ? (
            <button
              type="button"
              className="btn-ghost !px-2.5 !py-2 !text-xs"
              disabled={disabled}
              onClick={() => void handleDownloadSrt()}
            >
              <Download className="h-3.5 w-3.5" aria-hidden />
              Export .SRT
            </button>
          ) : null}
        </div>

        {srtImportOpen ? (
          <div className="space-y-2 rounded-xl border border-meta-500/30 bg-meta-50/40 p-3 dark:bg-meta-500/10">
            <div className="flex items-center justify-between gap-2">
              <span className="text-xs font-semibold text-black dark:text-slate-100">Paste or upload .SRT / .VTT</span>
              <input
                ref={srtInputRef}
                type="file"
                accept=".srt,.vtt,.txt"
                className="hidden"
                onChange={(e) => {
                  const file = e.target.files?.[0];
                  if (file) void file.text().then((txt) => void handleImportSrt(txt));
                  e.target.value = "";
                }}
              />
              <button
                type="button"
                className="btn-ghost !px-2 !py-1 !text-[11px]"
                onClick={() => srtInputRef.current?.click()}
              >
                <FileText className="h-3 w-3" aria-hidden />
                Pick .SRT file
              </button>
            </div>
            <textarea
              rows={4}
              value={srtDraft}
              onChange={(e) => setSrtDraft(e.target.value)}
              placeholder={"1\n00:00:00,100 --> 00:00:02,000\nStop wasting budget on rejected ads"}
              className="field font-mono text-[11px]"
            />
            <button
              type="button"
              className="btn-primary !py-1.5 !text-xs"
              onClick={() => void handleImportSrt(srtDraft)}
            >
              Apply subtitles
            </button>
          </div>
        ) : null}

        {/* 1-Click Translate Bar */}
        <div className="flex flex-wrap items-end gap-2 rounded-xl border border-black/[0.08] p-3 dark:border-white/10">
          <label className="min-w-[190px] flex-1">
            <span className="label flex items-center gap-1">
              <Languages className="h-3 w-3 text-meta-500" aria-hidden />
              Translate Captions (13+ Markets &amp; Arabic Dialects)
            </span>
            <select
              className="field mt-1 text-xs"
              value={translateTarget}
              disabled={disabled}
              onChange={(e) => setTranslateTarget(e.target.value)}
            >
              {targetLangOptions.map((lang) => (
                <option key={lang.code} value={lang.code}>
                  {lang.label} — {lang.native_label}
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            className="btn-ghost !border-meta-500/40 !py-2 !text-xs !text-meta-700 dark:!text-meta-300"
            disabled={disabled || translating}
            onClick={() => void handleTranslateCaptions()}
          >
            {translating ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden /> : <Sparkles className="h-3.5 w-3.5" aria-hidden />}
            Translate now
          </button>
        </div>

        {/* Visual Style Templates */}
        <div>
          <p className="label mb-2">Direct-Response Style Template</p>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
            {TEMPLATES.map((t) => {
              const active = captions.template === t.id;
              return (
                <button
                  key={t.id}
                  type="button"
                  disabled={disabled}
                  onClick={() => setCap({ enabled: true, template: t.id })}
                  className={clsx(
                    "rounded-xl border p-2.5 text-left transition",
                    active
                      ? "border-meta-500 bg-meta-50/70 ring-1 ring-meta-500/40 dark:bg-meta-500/15"
                      : "border-black/10 hover:border-meta-500/40 dark:border-white/10",
                  )}
                >
                  <p className="text-xs font-semibold text-black dark:text-slate-100">{t.label}</p>
                  <p className="mt-0.5 text-[10px] text-ink-faint dark:text-slate-400">{t.hint}</p>
                </button>
              );
            })}
          </div>
        </div>

        {/* Highlight Color, Placement, Size & RTL Controls */}
        <div className="grid gap-3 rounded-xl border border-black/[0.08] p-3 sm:grid-cols-2 dark:border-white/10">
          <div>
            <span className="label">Highlight Color</span>
            <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
              {COLOR_SWATCHES.map((sw) => (
                <button
                  key={sw.hex}
                  type="button"
                  title={sw.label}
                  onClick={() => setCap({ highlight_color: sw.hex })}
                  className={clsx(
                    "h-6 w-6 rounded-full border transition",
                    captions.highlight_color.toUpperCase() === sw.hex
                      ? "scale-110 ring-2 ring-meta-500 ring-offset-1 dark:ring-offset-slate-900"
                      : "border-black/20 dark:border-white/25",
                  )}
                  style={{ backgroundColor: sw.hex }}
                />
              ))}
              <input
                type="color"
                value={captions.highlight_color}
                onChange={(e) => setCap({ highlight_color: e.target.value.toUpperCase() })}
                className="h-6 w-7 cursor-pointer rounded border border-black/10 bg-transparent p-0"
                aria-label="Custom highlight color"
              />
            </div>
          </div>

          <label className="block">
            <span className="label">Vertical Placement</span>
            <select
              className="field mt-1 text-xs"
              value={captions.position}
              onChange={(e) => setCap({ position: e.target.value as CaptionPosition })}
            >
              <option value="bottom_safe">Bottom Safe Zone (above TikTok/Reels CTA)</option>
              <option value="center">Center Impact (Middle Hook)</option>
              <option value="top_safe">Top Safe Zone</option>
              <option value="custom">Custom Height Slider ({Math.round(captions.y_percent)}%)</option>
            </select>
          </label>

          <label className="block">
            <span className="label">Size ({Math.round(captions.font_scale * 100)}%)</span>
            <input
              type="range"
              min={0.65}
              max={1.55}
              step={0.05}
              value={captions.font_scale}
              onChange={(e) => setCap({ font_scale: Number(e.target.value) })}
              className="mt-2 w-full accent-meta-500"
            />
          </label>

          <label className="block">
            <span className="label">Words per beat ({captions.max_words_per_line})</span>
            <input
              type="range"
              min={1}
              max={6}
              step={1}
              value={captions.max_words_per_line}
              onChange={(e) => setCap({ max_words_per_line: Number(e.target.value) })}
              className="mt-2 w-full accent-meta-500"
            />
          </label>

          <div className="flex flex-wrap items-center gap-4 sm:col-span-2">
            <label className="flex items-center gap-2 text-xs text-black/80 dark:text-slate-200">
              <input
                type="checkbox"
                className="h-4 w-4 accent-meta-500"
                checked={captions.uppercase}
                onChange={(e) => setCap({ uppercase: e.target.checked })}
              />
              Uppercase Punch (Latin)
            </label>
            <label className="flex items-center gap-2 text-xs text-black/80 dark:text-slate-200">
              <input
                type="checkbox"
                className="h-4 w-4 accent-meta-500"
                checked={captions.rtl ?? captions.language.startsWith("ar")}
                onChange={(e) => setCap({ rtl: e.target.checked })}
              />
              Right-to-Left Arabic Shaping
            </label>
          </div>
        </div>

        {statusMsg ? (
          <p
            className={clsx(
              "rounded-lg border px-3 py-2 text-xs leading-relaxed",
              statusMsg.ok
                ? "border-emerald-300 bg-emerald-50 text-emerald-800 dark:border-emerald-500/30 dark:bg-emerald-500/10 dark:text-emerald-200"
                : "border-red-300 bg-red-50 text-red-700 dark:border-red-500/30 dark:bg-red-500/10 dark:text-red-300",
            )}
          >
            {statusMsg.text}
          </p>
        ) : null}

        {/* Script / Cue Live Editor */}
        <div className="space-y-2">
          <div className="flex items-center justify-between">
            <p className="label">Script Lines ({captions.cues.length}) · click timestamp to jump</p>
            <button type="button" className="btn-ghost !px-2 !py-1 !text-[11px]" onClick={addBlankCue}>
              <Plus className="h-3 w-3" aria-hidden />
              Add line
            </button>
          </div>

          {captions.cues.length === 0 ? (
            <p className="rounded-xl border border-dashed border-black/15 px-3.5 py-4 text-center text-xs text-ink-faint dark:border-white/15 dark:text-slate-400">
              Click <strong>Generate Captions from Video</strong> above, or import an .SRT / add a manual line.
            </p>
          ) : (
            <div className="max-h-60 space-y-1.5 overflow-y-auto pr-1">
              {captions.cues.map((cue, idx) => (
                <div key={cue.id || idx} className="flex items-center gap-2 rounded-lg border border-black/[0.08] bg-white/70 px-2.5 py-1.5 dark:border-white/10 dark:bg-slate-900/50">
                  <button
                    type="button"
                    onClick={() => onSeekPreview(cue.start)}
                    className="shrink-0 rounded bg-meta-500/10 px-1.5 py-0.5 font-mono text-[10px] font-medium text-meta-700 hover:bg-meta-500/20 dark:text-meta-300"
                    title="Jump preview video to this line"
                  >
                    {cue.start.toFixed(1)}s
                  </button>
                  <input
                    dir={captions.rtl || captions.language.startsWith("ar") ? "rtl" : "ltr"}
                    value={cue.text}
                    onChange={(e) => updateCueText("captions", idx, e.target.value)}
                    className="min-w-0 flex-1 bg-transparent text-xs text-black focus:outline-none dark:text-slate-100"
                  />
                  <button
                    type="button"
                    onClick={() => deleteCue(idx)}
                    className="p-1 text-ink-faint hover:text-red-500"
                    aria-label="Remove line"
                  >
                    <Trash2 className="h-3.5 w-3.5" aria-hidden />
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>
    );
  }

  // --- AI Voiceover & Multi-Market Dubbing Tab ----------------------------
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-black/[0.08] bg-black/[0.02] px-3.5 py-2.5 dark:border-white/10 dark:bg-white/[0.03]">
        <label className="flex cursor-pointer items-center gap-2.5 text-sm font-semibold text-black dark:text-slate-100">
          <input
            type="checkbox"
            className="h-4 w-4 accent-meta-500"
            checked={dubbing.enabled}
            disabled={disabled || dubLocked}
            onChange={(e) => setDub({ enabled: e.target.checked })}
          />
          Replace Voiceover &amp; Dub Across Markets
        </label>
        {dubLocked ? (
          <UpgradeHint href={upgradeHref} />
        ) : (
          <span className="rounded-full border border-emerald-400/40 bg-emerald-500/10 px-2 py-0.5 font-mono text-[10px] font-medium text-emerald-700 dark:text-emerald-300">
            1 Ad → {Math.max(1, dubbing.target_languages.length)} Market{dubbing.target_languages.length > 1 ? "s" : ""}
          </span>
        )}
      </div>

      {dubLocked ? (
        <p className="rounded-xl border border-amber-400/40 bg-amber-50 px-3.5 py-2.5 text-xs leading-relaxed text-amber-900 dark:border-amber-400/30 dark:bg-amber-500/10 dark:text-amber-200">
          AI Voiceover &amp; Multi-Market Dubbing is included on <strong>Pro ($69)</strong> and <strong>Max ($115)</strong>. Auto-Captions,
          translation &amp; Safe-Zone preview are already unlocked on your current plan.
        </p>
      ) : null}

      {/* Target Market Multi-Selector (VEED only does 1 language at a time) */}
      <div className={clsx(dubLocked && "pointer-events-none opacity-60")}>
        <div className="mb-2 flex items-center justify-between">
          <span className="label flex items-center gap-1.5">
            <Globe className="h-3.5 w-3.5 text-meta-500" aria-hidden />
            Translate &amp; Dub To (pick 1–5 countries at once)
          </span>
          <span className="font-mono text-[10px] text-ink-faint dark:text-slate-400">
            {dubbing.target_languages.length}/5 selected
          </span>
        </div>
        <div className="flex flex-wrap gap-1.5">
          {targetLangOptions.map((lang) => {
            const selected = dubbing.target_languages.includes(lang.code);
            return (
              <button
                key={lang.code}
                type="button"
                disabled={disabled || dubLocked}
                onClick={() => toggleTargetLang(lang.code)}
                className={clsx(
                  "inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-[11px] font-medium transition",
                  selected
                    ? "border-meta-500 bg-meta-500 text-white shadow-sm"
                    : "border-black/10 bg-white/70 text-black/80 hover:border-meta-500/50 dark:border-white/10 dark:bg-slate-900/50 dark:text-slate-200",
                )}
              >
                {selected ? <Check className="h-3 w-3" aria-hidden /> : null}
                <span>{lang.label}</span>
              </button>
            );
          })}
        </div>
      </div>

      {/* Voice Persona Selector + Live Waveform Audition */}
      <div className={clsx("space-y-3 rounded-xl border border-black/[0.08] p-3.5 dark:border-white/10", dubLocked && "pointer-events-none opacity-60")}>
        <div className="flex flex-wrap items-end gap-2">
          <label className="min-w-[200px] flex-1">
            <span className="label flex items-center gap-1.5">
              <Mic className="h-3.5 w-3.5 text-meta-500" aria-hidden />
              AI Voice Persona
            </span>
            <select
              className="field mt-1 text-xs"
              value={dubbing.voice_id}
              disabled={disabled || dubLocked}
              onChange={(e) => setDub({ enabled: true, voice_id: e.target.value })}
            >
              {voices.map((v) => (
                <option key={v.id} value={v.id}>
                  {v.name} {v.trait ? `· ${v.trait}` : ""}
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            className="btn-primary !py-2 !text-xs"
            disabled={previewBusy || disabled || dubLocked}
            onClick={() => void handlePlayVoicePreview()}
          >
            {previewBusy ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden />
            ) : previewPlaying ? (
              <Square className="h-3.5 w-3.5" aria-hidden />
            ) : (
              <Play className="h-3.5 w-3.5" aria-hidden />
            )}
            {previewPlaying ? "Stop sample" : "Audition voice"}
          </button>
          {!extendedLoaded ? (
            <button
              type="button"
              className="btn-ghost !py-2 !text-[11px]"
              disabled={disabled || dubLocked}
              onClick={() => void handleLoadExtendedVoices()}
            >
              More voices
            </button>
          ) : null}
        </div>

        <label className="block">
          <span className="label">Acting / Delivery Style Cue (optional)</span>
          <input
            className="field mt-1 text-xs"
            placeholder="e.g. Fast-paced enthusiastic UGC creator, urgent hook, warm delivery"
            value={dubbing.speaker_style_hint}
            disabled={disabled || dubLocked}
            onChange={(e) => setDub({ speaker_style_hint: e.target.value })}
          />
        </label>

        {/* Background Music Preservation & Timing Controls */}
        <div className="grid gap-3 pt-1 sm:grid-cols-2">
          <label className="flex items-start gap-2 text-xs text-black/85 dark:text-slate-200">
            <input
              type="checkbox"
              className="mt-0.5 h-4 w-4 accent-meta-500"
              checked={dubbing.keep_background_audio}
              disabled={disabled || dubLocked}
              onChange={(e) => setDub({ keep_background_audio: e.target.checked })}
            />
            <span>
              <strong className="inline-flex items-center gap-1 font-semibold">
                <Music2 className="h-3 w-3 text-meta-500" aria-hidden />
                Keep background audio
              </strong>
              <span className="block text-[10px] text-ink-faint dark:text-slate-400">
                Isolates music &amp; sound effects and ducks automatically under the dubbed narrator.
              </span>
            </span>
          </label>

          <label className="flex items-start gap-2 text-xs text-black/85 dark:text-slate-200">
            <input
              type="checkbox"
              className="mt-0.5 h-4 w-4 accent-meta-500"
              checked={dubbing.sync_captions_to_dub}
              disabled={disabled || dubLocked}
              onChange={(e) => setDub({ sync_captions_to_dub: e.target.checked })}
            />
            <span>
              <strong className="font-semibold">Sync Captions to Dubbed Voice</strong>
              <span className="block text-[10px] text-ink-faint dark:text-slate-400">
                Locks localized subtitles (and Arabic RTL) right onto the new voice track.
              </span>
            </span>
          </label>

          {dubbing.keep_background_audio ? (
            <label className="block">
              <span className="label">Background music level ({Math.round(dubbing.background_volume * 100)}%)</span>
              <input
                type="range"
                min={0}
                max={1.2}
                step={0.05}
                value={dubbing.background_volume}
                disabled={disabled || dubLocked}
                onChange={(e) => setDub({ background_volume: Number(e.target.value) })}
                className="mt-1.5 w-full accent-meta-500"
              />
            </label>
          ) : null}

          <label className="block">
            <span className="label">Voice Engine Quality</span>
            <select
              className="field mt-1 text-xs"
              value={dubbing.quality_mode}
              disabled={disabled || dubLocked}
              onChange={(e) => setDub({ quality_mode: e.target.value as DubQualityMode })}
            >
              <option value="studio">Studio Expressive (Best dialects &amp; emotion)</option>
              <option value="fast">Turbo Fast (Ultra-fast multi-market batch)</option>
            </select>
          </label>

          <label className="block sm:col-span-2">
            <span className="label">Brand Terms to Keep Untouched (comma separated)</span>
            <input
              className="field mt-1 text-xs"
              placeholder="e.g. ProteusFlow, Shopify, COD"
              value={brandTermsText}
              disabled={disabled || dubLocked}
              onChange={(e) => {
                setBrandTermsText(e.target.value);
                setDub({ brand_terms: parseBrandTerms(e.target.value) });
              }}
            />
          </label>
        </div>
      </div>

      {/* Pre-Render Script Localization & Edit Flow */}
      <div className={clsx("space-y-3 rounded-xl border border-black/[0.08] p-3.5 dark:border-white/10", dubLocked && "pointer-events-none opacity-60")}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <p className="text-xs font-semibold text-black dark:text-slate-100">
              Review &amp; Polish Market Scripts Before Rendering
            </p>
            <p className="text-[11px] text-ink-faint dark:text-slate-400">
              Pacing-locked translations fit naturally into each cut. Polish any offer or CTA before spending tokens.
            </p>
          </div>
          <button
            type="button"
            className="btn-primary !px-3 !py-1.5 !text-xs"
            disabled={disabled || dubLocked || translating || transcribing || dubbing.target_languages.length === 0}
            onClick={() => void handlePrepareDubScripts()}
          >
            {translating || transcribing ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden />
            ) : (
              <Wand2 className="h-3.5 w-3.5" aria-hidden />
            )}
            Prepare all scripts
          </button>
        </div>

        {statusMsg ? (
          <p
            className={clsx(
              "rounded-lg border px-3 py-2 text-xs leading-relaxed",
              statusMsg.ok
                ? "border-emerald-300 bg-emerald-50 text-emerald-800 dark:border-emerald-500/30 dark:bg-emerald-500/10 dark:text-emerald-200"
                : "border-red-300 bg-red-50 text-red-700 dark:border-red-500/30 dark:bg-red-500/10 dark:text-red-300",
            )}
          >
            {statusMsg.text}
          </p>
        ) : null}

        {dubbing.target_languages.length > 0 ? (
          <div className="space-y-2">
            <div className="flex flex-wrap gap-1.5">
              {dubbing.target_languages.map((code) => (
                <button
                  key={code}
                  type="button"
                  onClick={() => setActiveDubScriptLang(code)}
                  className={clsx(
                    "rounded-md border px-2 py-1 font-mono text-[10px] font-semibold transition",
                    activeDubScriptLang === code
                      ? "border-meta-500 bg-meta-500/15 text-meta-700 dark:text-meta-200"
                      : "border-black/10 text-ink-faint dark:border-white/10 dark:text-slate-400",
                  )}
                >
                  {code}
                  {dubbing.translated_scripts[code]?.length ? ` (${dubbing.translated_scripts[code].length})` : ""}
                </button>
              ))}
            </div>

            {activeDubScriptLang && (dubbing.translated_scripts[activeDubScriptLang] ?? []).length > 0 ? (
              <div className="max-h-52 space-y-1.5 overflow-y-auto pr-1">
                {(dubbing.translated_scripts[activeDubScriptLang] ?? []).map((cue, idx) => (
                  <div key={`${activeDubScriptLang}-${cue.id || idx}`} className="flex items-center gap-2 rounded-lg border border-black/[0.08] bg-white/70 px-2.5 py-1.5 dark:border-white/10 dark:bg-slate-900/50">
                    <button
                      type="button"
                      onClick={() => onSeekPreview(cue.start)}
                      className="shrink-0 rounded bg-meta-500/10 px-1.5 py-0.5 font-mono text-[10px] font-medium text-meta-700 dark:text-meta-300"
                    >
                      {cue.start.toFixed(1)}s
                    </button>
                    <input
                      dir={activeDubScriptLang.startsWith("ar") ? "rtl" : "ltr"}
                      value={cue.text}
                      onChange={(e) => updateCueText(activeDubScriptLang, idx, e.target.value)}
                      className="min-w-0 flex-1 bg-transparent text-xs text-black focus:outline-none dark:text-slate-100"
                    />
                  </div>
                ))}
              </div>
            ) : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}

export default LocalizationPanel;
