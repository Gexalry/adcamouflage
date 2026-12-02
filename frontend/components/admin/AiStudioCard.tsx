"use client";

import { CheckCircle2, KeyRound, Loader2, Save, Sparkles, Volume2 } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import NeonCard from "@/components/NeonCard";
import { getAiConfig, testAiConfig, updateAiConfig, type AdminAiConfig } from "@/lib/admin";

export default function AiStudioCard() {
  const [config, setConfig] = useState<AdminAiConfig | null>(null);
  const [publicEnabled, setPublicEnabled] = useState(false);
  const [apiKeyDraft, setApiKeyDraft] = useState("");
  const [transcribeModel, setTranscribeModel] = useState("gemini-3.5-transcribe");
  const [translateModel, setTranslateModel] = useState("gemini-3.5-flash-lite");
  const [ttsModel, setTtsModel] = useState("gemini-3.8-flash-tts");
  const [ttsLiteModel, setTtsLiteModel] = useState("gemini-3.8-flash-lite-tts");
  const [vocalSplit, setVocalSplit] = useState(true);
  const [busy, setBusy] = useState<"save" | "clear" | "test" | null>(null);
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);

  const load = useCallback(async () => {
    try {
      const data = await getAiConfig();
      setConfig(data);
      setPublicEnabled(Boolean(data.public_enabled));
      setTranscribeModel(data.transcribe_model);
      setTranslateModel(data.translate_model);
      setTtsModel(data.tts_model);
      setTtsLiteModel(data.tts_lite_model);
      setVocalSplit(data.vocal_split_enabled);
    } catch (err) {
      setNote({ ok: false, text: err instanceof Error ? err.message : "Could not load AI studio config." });
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const handleSave = async () => {
    setBusy("save");
    setNote(null);
    try {
      const next = await updateAiConfig({
        public_enabled: publicEnabled,
        ...(apiKeyDraft.trim() ? { gemini_api_key: apiKeyDraft.trim() } : {}),
        transcribe_model: transcribeModel.trim(),
        translate_model: translateModel.trim(),
        tts_model: ttsModel.trim(),
        tts_lite_model: ttsLiteModel.trim(),
        vocal_split_enabled: vocalSplit,
      });
      setConfig(next);
      setPublicEnabled(Boolean(next.public_enabled));
      setApiKeyDraft("");
      setNote({ ok: true, text: "Studio AI settings saved." });
    } catch (err) {
      setNote({ ok: false, text: err instanceof Error ? err.message : "Could not save AI settings." });
    } finally {
      setBusy(null);
    }
  };

  const handleClearKey = async () => {
    setBusy("clear");
    setNote(null);
    try {
      const next = await updateAiConfig({ clear_api_key: true });
      setConfig(next);
      setApiKeyDraft("");
      setNote({ ok: true, text: "Stored panel key cleared. Falling back to server env if set." });
    } catch (err) {
      setNote({ ok: false, text: err instanceof Error ? err.message : "Could not clear key." });
    } finally {
      setBusy(null);
    }
  };

  const handleTest = async () => {
    setBusy("test");
    setNote(null);
    try {
      const res = await testAiConfig();
      setNote({ ok: true, text: `${res.message} (${Math.round(res.sample_bytes / 1024)} KB test clip)` });
    } catch (err) {
      setNote({ ok: false, text: err instanceof Error ? err.message : "Test connection failed." });
    } finally {
      setBusy(null);
    }
  };

  return (
    <NeonCard padding="lg" radius="xl">
      <div className="mb-1 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Sparkles className="h-4 w-4 text-meta-500" aria-hidden />
          <h2 className="text-sm font-semibold tracking-tight text-black dark:text-slate-100">
            Auto-Captions &amp; AI Voiceover Engine
          </h2>
        </div>
        {config ? (
          <span
            className={
              config.configured
                ? "inline-flex items-center gap-1 rounded-full border border-emerald-400/40 bg-emerald-500/10 px-2.5 py-0.5 font-mono text-[10px] font-semibold text-emerald-700 dark:text-emerald-300"
                : "inline-flex items-center gap-1 rounded-full border border-amber-400/40 bg-amber-500/10 px-2.5 py-0.5 font-mono text-[10px] font-semibold text-amber-700 dark:text-amber-300"
            }
          >
            {config.configured ? <CheckCircle2 className="h-3 w-3" aria-hidden /> : <KeyRound className="h-3 w-3" aria-hidden />}
            {config.configured
              ? `Ready (${config.key_source === "admin_panel" ? "Admin key saved" : "Server env var"})`
              : "Needs Google AI Studio Key"}
          </span>
        ) : null}
      </div>

      <p className="mb-4 text-xs leading-relaxed text-ink-faint dark:text-slate-400">
        Powers auto-transcription, multi-language ad translation (13+ markets &amp; Arabic dialects), studio voice synthesis,
        and tone matching. You can paste a Google AI Studio key here or set{" "}
        <span className="font-mono">ADCAM_GEMINI_API_KEY</span> / <span className="font-mono">GEMINI_API_KEY</span> on Railway.
      </p>

      {!config ? (
        <Loader2 className="h-4 w-4 animate-spin text-ink-faint" aria-hidden />
      ) : (
        <div className="space-y-4">
          <label className="flex items-start gap-2.5 rounded-lg border border-meta-500/30 bg-meta-500/5 p-3 text-xs text-black/85 dark:text-slate-100">
            <input
              type="checkbox"
              className="mt-0.5 h-4 w-4 accent-meta-500"
              checked={publicEnabled}
              onChange={(e) => setPublicEnabled(e.target.checked)}
            />
            <span>
              <strong className="font-semibold">Publish Auto-Captions &amp; AI Voiceover in customer workspace</strong>
              <span className="block text-[11px] text-ink-faint dark:text-slate-400">
                Keep unchecked while waiting for your Google AI Studio API key. When checked, customers see Auto-Captions,
                Translation, Safe-Zone Guides, and AI Voiceover Dubbing in Step 03 and support/pricing cards.
              </span>
            </span>
          </label>

          <div className="grid gap-3 md:grid-cols-2">
            <label className="block md:col-span-2">
              <span className="label">Google AI Studio API Key (write-only)</span>
              <input
                type="password"
                autoComplete="off"
                placeholder={config.configured ? "Key stored — enter a new key only to replace it" : "AIzaSy..."}
                className="field mt-1 font-mono text-xs"
                value={apiKeyDraft}
                onChange={(e) => setApiKeyDraft(e.target.value)}
              />
            </label>

            <label className="block">
              <span className="label">Studio Expressive Voice Model (Pro/Max default)</span>
              <input
                className="field mt-1 font-mono text-xs"
                value={ttsModel}
                onChange={(e) => setTtsModel(e.target.value)}
              />
            </label>
            <label className="block">
              <span className="label">Turbo Cost-Saver Voice Model</span>
              <input
                className="field mt-1 font-mono text-xs"
                value={ttsLiteModel}
                onChange={(e) => setTtsLiteModel(e.target.value)}
              />
            </label>
            <label className="block">
              <span className="label">Transcription Model</span>
              <input
                className="field mt-1 font-mono text-xs"
                value={transcribeModel}
                onChange={(e) => setTranscribeModel(e.target.value)}
              />
            </label>
            <label className="block">
              <span className="label">Translation &amp; Tone Match Model</span>
              <input
                className="field mt-1 font-mono text-xs"
                value={translateModel}
                onChange={(e) => setTranslateModel(e.target.value)}
              />
            </label>
          </div>

          <label className="flex items-start gap-2.5 text-xs text-black/80 dark:text-slate-200">
            <input
              type="checkbox"
              className="mt-0.5 h-4 w-4 accent-meta-500"
              checked={vocalSplit}
              onChange={(e) => setVocalSplit(e.target.checked)}
            />
            <span>
              <strong className="font-semibold">Neural Music &amp; SFX Separation</strong>
              <span className="block text-[11px] text-ink-faint dark:text-slate-400">
                Cleanly isolates background music &amp; sound effects on CPU before laying dubbed voices over the video (falls back cleanly if offline).
              </span>
            </span>
          </label>

          {note ? (
            <p
              className={
                note.ok
                  ? "rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs text-emerald-700 dark:border-emerald-500/30 dark:bg-emerald-500/10 dark:text-emerald-300"
                  : "rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700 dark:border-red-500/30 dark:bg-red-500/10 dark:text-red-300"
              }
            >
              {note.text}
            </p>
          ) : null}

          <div className="flex flex-wrap items-center gap-2">
            <button type="button" className="btn-primary !text-xs" disabled={busy !== null} onClick={handleSave}>
              {busy === "save" ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden /> : <Save className="h-3.5 w-3.5" aria-hidden />}
              Save AI config
            </button>
            <button
              type="button"
              className="btn-ghost !text-xs"
              disabled={busy !== null || !config.configured}
              onClick={handleTest}
            >
              {busy === "test" ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden /> : <Volume2 className="h-3.5 w-3.5" aria-hidden />}
              Test voice engine
            </button>
            {config.key_source === "admin_panel" ? (
              <button type="button" className="btn-ghost !text-xs text-red-600" disabled={busy !== null} onClick={handleClearKey}>
                Clear stored key
              </button>
            ) : null}
          </div>
        </div>
      )}
    </NeonCard>
  );
}
