import type {
  AssetJob,
  BatchCreated,
  BatchStatus,
  CaptionCue,
  DubQualityMode,
  HealthReport,
  MutationOptions,
  PresetCatalogue,
  StudioCapabilities,
  StudioVoice,
} from "./types";

/**
 * Empty by default: requests go to this app's own origin and next.config.js
 * proxies /api to the backend. That keeps the session cookie first-party.
 * Set NEXT_PUBLIC_API_URL only when pointing the browser straight at a
 * separately hosted API, which then needs CORS and SameSite=None cookies.
 */
export const API_BASE = (process.env.NEXT_PUBLIC_API_URL ?? "").replace(/\/+$/, "");

const API_KEY = process.env.NEXT_PUBLIC_API_KEY;

export class ApiError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

function authHeaders(): Record<string, string> {
  return API_KEY ? { "X-API-Key": API_KEY } : {};
}

/** Pull a human-readable message out of FastAPI's varied error shapes. */
async function readError(response: Response): Promise<string> {
  let detail: unknown;
  try {
    detail = (await response.json())?.detail;
  } catch {
    return `${response.status} ${response.statusText}`;
  }

  if (typeof detail === "string") return detail;

  if (detail && typeof detail === "object") {
    const record = detail as Record<string, unknown>;
    if (typeof record.message === "string") {
      const rejected = record.rejected;
      if (Array.isArray(rejected) && rejected.length > 0) {
        const reasons = rejected
          .map((entry) => {
            const item = entry as { filename?: string; reason?: string };
            return `${item.filename ?? "file"}: ${item.reason ?? "rejected"}`;
          })
          .join("; ");
        return `${record.message} ${reasons}`;
      }
      return record.message;
    }
  }

  if (Array.isArray(detail)) {
    // Pydantic validation errors.
    return detail
      .map((entry) => {
        const item = entry as { loc?: unknown[]; msg?: string };
        const field = Array.isArray(item.loc) ? item.loc.slice(-1)[0] : "input";
        return `${String(field)}: ${item.msg ?? "invalid"}`;
      })
      .join("; ");
  }

  return `${response.status} ${response.statusText}`;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      ...init,
      cache: "no-store",
      credentials: "include",
      headers: { ...authHeaders(), ...(init?.headers ?? {}) },
    });
  } catch {
    throw new ApiError(
      `Cannot reach the mutation engine at ${API_BASE || "this site"}. Is the API running?`,
      0,
    );
  }

  if (!response.ok) {
    throw new ApiError(await readError(response), response.status);
  }
  return (await response.json()) as T;
}

export function getHealth(): Promise<HealthReport> {
  return request<HealthReport>("/api/v1/health");
}

export function getPresets(): Promise<PresetCatalogue> {
  return request<PresetCatalogue>("/api/v1/presets");
}

export function getBatch(batchId: string): Promise<BatchStatus> {
  return request<BatchStatus>(`/api/v1/batches/${batchId}`);
}

/** One asset with freshly signed download links (they are signed on every read). */
export function getAsset(assetId: string): Promise<AssetJob> {
  return request<AssetJob>(`/api/v1/assets/${assetId}`);
}

export function cancelAsset(assetId: string): Promise<{ status: string }> {
  return request(`/api/v1/assets/${assetId}/cancel`, { method: "POST" });
}

export function deleteBatch(batchId: string): Promise<{ deleted_files: number }> {
  return request(`/api/v1/batches/${batchId}`, { method: "DELETE" });
}

/**
 * Upload a batch with real progress. `fetch` cannot report upload progress, so
 * this uses XMLHttpRequest, which does.
 */
export function createBatch(
  files: File[],
  options: MutationOptions,
  onUploadProgress?: (fraction: number) => void,
  signal?: AbortSignal,
  overlayImage?: File | null,
  overlayImages?: File[],
): Promise<BatchCreated> {
  return new Promise((resolve, reject) => {
    const form = new FormData();
    files.forEach((file) => form.append("files", file, file.name));
    form.append("options", JSON.stringify(options));
    if (overlayImage) {
      form.append("overlay_image", overlayImage, overlayImage.name);
    }
    // One image per layer in options.overlays, in the same order.
    (overlayImages ?? []).forEach((image) => form.append("overlay_images", image, image.name));

    const xhr = new XMLHttpRequest();
    xhr.open("POST", `${API_BASE}/api/v1/batches`);
    // Send the session cookie with the upload.
    xhr.withCredentials = true;
    Object.entries(authHeaders()).forEach(([key, value]) =>
      xhr.setRequestHeader(key, value),
    );

    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable && onUploadProgress) {
        onUploadProgress(event.loaded / event.total);
      }
    };

    xhr.onload = () => {
      let payload: unknown;
      try {
        payload = JSON.parse(xhr.responseText);
      } catch {
        payload = null;
      }

      if (xhr.status >= 200 && xhr.status < 300) {
        onUploadProgress?.(1);
        resolve(payload as BatchCreated);
        return;
      }

      const detail = (payload as { detail?: unknown } | null)?.detail;
      let message = `Upload failed (${xhr.status})`;
      if (typeof detail === "string") {
        message = detail;
      } else if (detail && typeof detail === "object") {
        const record = detail as { message?: string; rejected?: unknown[] };
        if (record.message) {
          const reasons = (record.rejected ?? [])
            .map((entry) => {
              const item = entry as { filename?: string; reason?: string };
              return `${item.filename ?? "file"}: ${item.reason ?? "rejected"}`;
            })
            .join("; ");
          message = reasons ? `${record.message} ${reasons}` : record.message;
        }
      } else if (Array.isArray(detail)) {
        message = detail.map((e) => (e as { msg?: string }).msg ?? "invalid").join("; ");
      }
      reject(new ApiError(message, xhr.status));
    };

    xhr.onerror = () =>
      reject(new ApiError(`Cannot reach the mutation engine at ${API_BASE || "this site"}.`, 0));
    xhr.ontimeout = () => reject(new ApiError("The upload timed out.", 0));
    xhr.onabort = () => reject(new ApiError("Upload cancelled.", 0));

    signal?.addEventListener("abort", () => xhr.abort(), { once: true });
    xhr.send(form);
  });
}

/** Turn a relative API download path into an absolute URL. */
export function absoluteUrl(path: string): string {
  return path.startsWith("http") ? path : `${API_BASE}${path}`;
}

// --- studio captions & AI voiceover localization ---------------------------

export function getStudioCapabilities(): Promise<StudioCapabilities> {
  return request<StudioCapabilities>("/api/v1/studio/capabilities");
}

export function getStudioVoices(): Promise<{ voices: StudioVoice[]; extended_loaded: boolean }> {
  return request<{ voices: StudioVoice[]; extended_loaded: boolean }>("/api/v1/studio/voices");
}

export function parseStudioSrt(srt: string, maxWordsPerLine = 3): Promise<{ cues: CaptionCue[] }> {
  return request<{ cues: CaptionCue[] }>("/api/v1/studio/parse-srt", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ srt, max_words_per_line: maxWordsPerLine }),
  });
}

export function exportStudioSrt(cues: CaptionCue[]): Promise<{ srt: string }> {
  return request<{ srt: string }>("/api/v1/studio/export-srt", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ cues }),
  });
}

export interface TranscribeResponse {
  detected_language: string;
  speaker_profile: {
    detected_language: string;
    gender: string;
    energy: string;
    recommended_voice: string;
    style_cue: string;
  };
  cues: CaptionCue[];
}

export function transcribeVideo(
  file: File,
  params: { languageHint?: string; maxWordsPerLine?: number; brandTerms?: string[] } = {},
  signal?: AbortSignal,
): Promise<TranscribeResponse> {
  const form = new FormData();
  form.append("file", file, file.name);
  form.append("language_hint", params.languageHint || "original");
  form.append("max_words_per_line", String(params.maxWordsPerLine ?? 3));
  form.append("brand_terms", (params.brandTerms ?? []).join(","));
  return request<TranscribeResponse>("/api/v1/studio/transcribe", {
    method: "POST",
    body: form,
    signal,
  });
}

export function translateStudioCues(params: {
  cues: CaptionCue[];
  targetLanguages: string[];
  sourceLanguage?: string;
  brandTerms?: string[];
  pacingMatch?: boolean;
}): Promise<{ translations: Record<string, CaptionCue[]> }> {
  return request<{ translations: Record<string, CaptionCue[]> }>("/api/v1/studio/translate", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      cues: params.cues,
      target_languages: params.targetLanguages,
      source_language: params.sourceLanguage || undefined,
      brand_terms: params.brandTerms ?? [],
      pacing_match: params.pacingMatch ?? true,
    }),
  });
}

export async function fetchVoicePreviewUrl(params: {
  voiceId: string;
  language: string;
  text?: string;
  styleHint?: string;
  qualityMode?: DubQualityMode;
}): Promise<string> {
  const response = await fetch(`${API_BASE}/api/v1/studio/voice-preview`, {
    method: "POST",
    credentials: "include",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify({
      voice_id: params.voiceId,
      language: params.language,
      text: params.text ?? "",
      style_hint: params.styleHint ?? "",
      quality_mode: params.qualityMode ?? "studio",
    }),
  });
  if (!response.ok) {
    throw new ApiError(await readError(response), response.status);
  }
  const blob = await response.blob();
  return URL.createObjectURL(blob);
}
