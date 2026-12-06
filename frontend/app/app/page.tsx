"use client";

import clsx from "clsx";
import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  Check,
  Coins,
  Crown,
  Eye,
  Film,
  Globe,
  Lightbulb,
  Lock,
  Megaphone,
  ImagePlus,
  Radar,
  Rocket,
  Sparkles,
  Subtitles,
  X,
} from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { CmsSection, T } from "@/components/cms/Cms";
import ThemeDock from "@/components/ThemeDock";
import WorkspaceShell from "@/components/WorkspaceShell";
import WelcomeTour from "@/components/help/WelcomeTour";
import HelpDrawer from "@/components/help/HelpDrawer";
import CoachMark from "@/components/help/CoachMark";
import SupportBotWidget from "@/components/help/SupportBotWidget";
import WorkspaceCaseStudySection from "@/components/help/WorkspaceCaseStudySection";
import WorkspaceTutorialSection from "@/components/help/WorkspaceTutorialSection";
import FirstRenderTrialModal from "@/components/FirstRenderTrialModal";
import MetaWelcomeModal from "@/components/ads/MetaWelcomeModal";
import LocalizationPanel from "@/components/LocalizationPanel";
import OverlayPanel, { createOverlayLayer } from "@/components/OverlayPanel";
import OverlayPreview from "@/components/OverlayPreview";
import PosterPicker from "@/components/PosterPicker";
import JobQueue from "@/components/JobQueue";
import NeonCard from "@/components/NeonCard";
import OptionsPanel from "@/components/OptionsPanel";
import { applyPlanLocks, type PlanFeatureId } from "@/lib/plan-features";
import PlatformPicker from "@/components/PlatformPicker";
import BillingAlerts from "@/components/plan/BillingAlerts";
import ProgressBar from "@/components/ProgressBar";
import UploadZone from "@/components/UploadZone";
import { HELP_STORAGE, HELP_STRIPS, type HelpStepId } from "@/lib/helpContent";
import {
  ApiError,
  cancelAsset,
  createBatch,
  deleteBatch,
  getBatch,
  getHealth,
  getPresets,
  getStudioCapabilities,
} from "@/lib/api";
import { formatBytes, formatTokens, plural } from "@/lib/format";
import { fetchMe, fetchMyBatches, fetchSubscription, signOut, type Subscription, type UserProfile } from "@/lib/auth";
import type {
  BatchStatus,
  HealthReport,
  MutationOptions,
  OverlayLayer,
  PosterSettings,
  PresetCatalogue,
} from "@/lib/types";

/** A queued file is treated as a video by its extension (matches the API's own classifier). */
function isVideoFile(file: File): boolean {
  return /\.(mp4|mov|mkv|webm|avi|m4v)$/i.test(file.name) || file.type.startsWith("video/");
}

const DEFAULT_OPTIONS: MutationOptions = {
  platform: "meta",
  preset: "aggressive",
  intensity: 85,
  micro_crop: true,
  frame_rate_stagger: true,
  noise_injection: true,
  color_drift: true,
  audio_mutation: true,
  strip_metadata: true,
  keyframe_gop_jitter: true,
  container_bitrate_shuffle: true,
  chroma_matrix_shift: true,
  frequency_smoothing: true,
  deep_scramble: true,
  mirror: false,
  temporal_trim: true,
  elastic_mesh_warp: true,
  dct_jnd_perturbation: true,
  lut_clahe_color: true,
  optical_flow_timewarp: true,
  adversarial_cnn_layer: true,
  audio_allpass_phase: true,
  formant_pitch_lfo: true,
  psychoacoustic_rir: true,
  authentic_atom_spoof: true,
  macroblock_aq_variance: true,
  target_fps: null,
  audio_pitch_ratio: null,
  output_format: null,
  seed: null,
  variants: 1,
  overlay: {
    enabled: false,
    mode: "always",
    position: "bottom_right",
    offset_x: 24,
    offset_y: 24,
    scale_percent: 18,
    opacity: 1,
    intro_seconds: 3,
    ranges: [],
    flash_on_frames: 5,
    flash_off_frames: 5,
    flash_start_frame: 0,
  },
  overlays: [],
  poster: { enabled: false, timestamp: 0 },
  captions: {
    enabled: false,
    template: "hormozi",
    language: "original",
    position: "bottom_safe",
    y_percent: 74,
    font_scale: 1,
    highlight_color: "#FACC15",
    text_color: "#FFFFFF",
    box_color: "#090D16",
    uppercase: true,
    max_words_per_line: 3,
    rtl: null,
    cues: [],
  },
  dubbing: {
    enabled: false,
    target_languages: [],
    voice_id: "match_original",
    quality_mode: "studio",
    keep_background_audio: true,
    background_volume: 0.75,
    ducking_strength: 0.65,
    match_timing: true,
    speaker_style_hint: "",
    sync_captions_to_dub: true,
    brand_terms: [],
    translated_scripts: {},
  },
  quality: "auto",
  keep_resolution: false,
  upscale_to: null,
};

/** The workspace runs as four steps, one card at a time. */
const STEPS = [
  { id: "upload", label: "Load", title: "Load assets", hint: "" },
  {
    id: "configure",
    label: "Settings",
    title: "Settings",
    hint: "Pick a profile and intensity, then fine-tune each layer and the output quality.",
  },
  {
    id: "overlay",
    label: "Overlay",
    title: "Overlay & poster",
    hint: "Add a logo overlay, pick or upload a poster frame — both optional.",
  },
  {
    id: "run",
    label: "Render",
    title: "Render",
    hint: "Start the run and follow every file in the queue. Downloads appear here.",
  },
] as const;

const POLL_INTERVAL_MS = 1200;
const HEALTH_INTERVAL_MS = 15000;

export default function WorkspacePage() {
  const [files, setFiles] = useState<File[]>([]);
  const [step, setStep] = useState(0);
  const [overlayLayers, setOverlayLayers] = useState<OverlayLayer[]>([createOverlayLayer()]);
  const [user, setUser] = useState<UserProfile | null>(null);
  /** Token balance, per-generation cost and reminders; only loaded for token accounts. */
  const [billing, setBilling] = useState<Subscription | null>(null);
  const [options, setOptions] = useState<MutationOptions>(DEFAULT_OPTIONS);
  const [catalogue, setCatalogue] = useState<PresetCatalogue | null>(null);
  const [health, setHealth] = useState<HealthReport | null>(null);
  const [healthError, setHealthError] = useState<string | null>(null);

  const [batch, setBatch] = useState<BatchStatus | null>(null);
  const [backgroundBatches, setBackgroundBatches] = useState<BatchStatus[]>([]);
  const [uploading, setUploading] = useState(false);
  const [uploadProgress, setUploadProgress] = useState(0);
  const [submitError, setSubmitError] = useState<string | null>(null);
  /** Set with the message when the API refused the batch for billing reasons (402). */
  const [paymentError, setPaymentError] = useState<string | null>(null);
  const [pollError, setPollError] = useState<string | null>(null);
  const [polling, setPolling] = useState(false);

  // --- Workspace Help System (Welcome Tour, Help Drawer, Step Coach-Marks) ---
  const [tourOpen, setTourOpen] = useState(false);
  const [helpOpen, setHelpOpen] = useState(false);
  const [helpUnread, setHelpUnread] = useState(false);
  const [coachActive, setCoachActive] = useState(false);
  const [tourMode, setTourMode] = useState(false);
  const [postAgreement, setPostAgreement] = useState(false);
  const [activationGuideDismissed, setActivationGuideDismissed] = useState(false);
  const [firstRenderOpen, setFirstRenderOpen] = useState(false);
  const [firstRenderCompleted, setFirstRenderCompleted] = useState(1);
  const [studioLocalizationPublic, setStudioLocalizationPublic] = useState(false);
  const [studioTab, setStudioTab] = useState<"captions" | "dubbing" | "overlay">("captions");
  const [seekSignal, setSeekSignal] = useState<{ seconds: number; nonce: number } | null>(null);

  const stepsList = useMemo(
    () =>
      studioLocalizationPublic
        ? STEPS.map((item) =>
            item.id === "overlay"
              ? {
                  id: "overlay",
                  label: "Studio & Overlay",
                  title: "Captions, Dubbing & Overlay",
                  hint: "Add word-synced captions (RTL Arabic included), dub voices across up to 5 markets, and add brand logos or cover frames — all optional.",
                }
              : item,
          )
        : STEPS,
    [studioLocalizationPublic],
  );

  const currentStepId = STEPS[step].id as HelpStepId;

  useEffect(() => {
    try {
      const params = new URLSearchParams(window.location.search);
      const seenDrawer = window.localStorage.getItem(HELP_STORAGE.drawerSeen) === "1";
      setHelpUnread(!seenDrawer);
      if (window.sessionStorage.getItem("proteusflow:post_agreement_guide") === "1") {
        setPostAgreement(true);
      }
      if (window.sessionStorage.getItem("proteusflow:activation_guide_dismissed") === "1") {
        setActivationGuideDismissed(true);
      }
      if (params.get("help") === "1") {
        setHelpOpen(true);
        setHelpUnread(false);
        window.localStorage.setItem(HELP_STORAGE.drawerSeen, "1");
      } else if (params.get("tour") === "1") {
        setTourOpen(true);
      }
    } catch {
      /* Storage or window access blocked — skip auto-popups gracefully. */
    }
  }, []);

  useEffect(() => {
    // Keep focus on the main workspace card whenever switching steps or returning to the studio.
    void tourMode;
    setCoachActive(false);
    try {
      document.getElementById(currentStepId)?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    } catch {
      /* Ignore scroll errors on older browsers. */
    }
  }, [currentStepId, tourMode]);

  const openHelpDrawer = useCallback(() => {
    setCoachActive(false);
    setHelpOpen(true);
    setHelpUnread(false);
    try {
      window.localStorage.setItem(HELP_STORAGE.drawerSeen, "1");
    } catch {
      /* ignore */
    }
  }, []);

  const handleStartTour = useCallback(() => {
    setTourOpen(false);
    setHelpOpen(false);
    setTourMode(true);
    setCoachActive(true);
    try {
      window.localStorage.setItem(HELP_STORAGE.tourDone, "1");
    } catch {
      /* ignore */
    }
  }, []);

  const handleSkipTour = useCallback(() => {
    setTourOpen(false);
    try {
      window.localStorage.setItem(HELP_STORAGE.tourDone, "1");
    } catch {
      /* ignore */
    }
  }, []);

  const handleCloseCoach = useCallback(() => {
    setCoachActive(false);
    try {
      window.localStorage.setItem(HELP_STORAGE.tipsSeen(currentStepId), "1");
    } catch {
      /* ignore */
    }
  }, [currentStepId]);

  const handleReplayTour = useCallback(() => {
    setHelpOpen(false);
    setCoachActive(false);
    try {
      for (const s of STEPS) {
        window.localStorage.removeItem(HELP_STORAGE.tipsSeen(s.id as HelpStepId));
      }
    } catch {
      /* ignore */
    }
    setStep(0);
    setTourOpen(true);
  }, []);

  const handleJumpStep = useCallback((stepIndex: number) => {
    if (stepIndex >= 0 && stepIndex < STEPS.length) {
      setStep(stepIndex);
      setHelpOpen(false);
    }
  }, []);

  const batchIdRef = useRef<string | null>(null);
  const lastRefundSyncRef = useRef<{ batchId: string; failed: number; settled: boolean } | null>(null);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // Token accounts also need the subscription payload: the per-generation
  // cost for the preview and the reminders for the banner.
  const loadBilling = useCallback(async (profile: UserProfile) => {
    if (profile.billing_mode !== "tokens") {
      setBilling(null);
      return;
    }
    try {
      const subscription = await fetchSubscription();
      if (mountedRef.current) setBilling(subscription);
    } catch {
      /* The paywall and chip still work from the profile alone. */
    }
  }, []);

  const refreshActiveBatches = useCallback(async (profileId: number, currentBatchId: string | null) => {
    try {
      const summaries = (await fetchMyBatches()).slice(0, 6);
      if (!mountedRef.current || summaries.length === 0) return;
      const settledList = await Promise.all(
        summaries.map((row) => getBatch(row.id).catch(() => null)),
      );
      if (!mountedRef.current) return;
      const liveBatches = settledList.filter((item): item is BatchStatus => item !== null);
      const isActive = (item: BatchStatus) =>
        item.assets.some((asset) => asset.status === "queued" || asset.status === "processing");
      const activeRuns = liveBatches.filter(isActive);

      let activePrimaryId = currentBatchId;
      if (!activePrimaryId) {
        let savedId: string | null = null;
        try {
          savedId = window.sessionStorage.getItem(`proteusflow:active_batch:${profileId}`);
        } catch {
          savedId = null;
        }
        const preferred =
          (savedId && liveBatches.find((item) => item.batch.id === savedId)) ||
          activeRuns[0] ||
          null;
        if (preferred) {
          activePrimaryId = preferred.batch.id;
          batchIdRef.current = preferred.batch.id;
          setBatch(preferred);
        }
      }
      setBackgroundBatches(activeRuns.filter((item) => item.batch.id !== activePrimaryId));
    } catch {
      /* Recent batch lookup is best-effort background continuity. */
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    fetchMe()
      .then((profile) => {
        if (cancelled || !mountedRef.current) return;
        // The middleware already gated this route on the cookie being present.
        // If the API rejects it (expired, or signed with an old secret), clear
        // it first, then go back to the landing page to sign in again.
        if (!profile) {
          void signOut()
            .catch(() => undefined)
            .finally(() => window.location.assign("/"));
          return;
        }
        if (profile.account_role === "affiliate") {
          window.location.assign("/affiliates/dashboard");
          return;
        }
        setUser(profile);
        void loadBilling(profile);
        void refreshActiveBatches(profile.id, batchIdRef.current);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [loadBilling, refreshActiveBatches]);

  // --- health + presets ---------------------------------------------------
  useEffect(() => {
    let cancelled = false;

    const check = async () => {
      try {
        const report = await getHealth();
        if (cancelled || !mountedRef.current) return;
        setHealth(report);
        setHealthError(null);
      } catch (error) {
        if (cancelled || !mountedRef.current) return;
        setHealth(null);
        setHealthError(error instanceof Error ? error.message : "Engine unreachable");
      }
    };

    check();
    const timer = setInterval(check, HEALTH_INTERVAL_MS);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    getPresets()
      .then((data) => {
        if (!cancelled && mountedRef.current) setCatalogue(data);
      })
      .catch(() => {
        /* The UI ships with sensible fallbacks, so a missing catalogue is not fatal. */
      });
    getStudioCapabilities()
      .then((caps) => {
        if (!cancelled && mountedRef.current) {
          setStudioLocalizationPublic(Boolean(caps.public_enabled));
        }
      })
      .catch(() => {
        /* Localization stays hidden unless explicitly published in Admin settings. */
      });
    return () => {
      cancelled = true;
    };
  }, []);

  // --- batch polling ------------------------------------------------------
  const refresh = useCallback(async (batchId: string) => {
    try {
      const status = await getBatch(batchId);
      if (!mountedRef.current || batchIdRef.current !== batchId) return status;
      setBatch(status);
      setPollError(null);
      return status;
    } catch (error) {
      if (!mountedRef.current) return null;
      if (error instanceof ApiError && error.status === 404) {
        setPollError("This batch expired and its files were purged.");
        batchIdRef.current = null;
        return null;
      }
      setPollError(error instanceof Error ? error.message : "Could not refresh the batch.");
      return null;
    }
  }, []);

  const syncAccount = useCallback(() => {
    void fetchMe()
      .then((profile) => {
        if (profile && mountedRef.current) {
          setUser(profile);
          void loadBilling(profile);
        }
      })
      .catch(() => undefined);
  }, [loadBilling]);

  useEffect(() => {
    if (!batch) return;
    const settled =
      batch.assets.length > 0
        ? batch.assets.every(
            (asset) => asset.status === "completed" || asset.status === "failed" || asset.status === "cancelled",
          )
        : batch.completed + batch.failed >= batch.total;
    const prev = lastRefundSyncRef.current;
    const batchChanged = !prev || prev.batchId !== batch.batch.id;
    const newFailure = !batchChanged && batch.failed > prev.failed;
    const justSettled = (!batchChanged ? !prev.settled : true) && settled;
    lastRefundSyncRef.current = { batchId: batch.batch.id, failed: batch.failed, settled };
    if (newFailure || justSettled) {
      syncAccount();
    }
    if (settled) {
      setPolling(false);
      return;
    }

    const batchId = batch.batch.id;
    setPolling(true);
    const timer = setTimeout(() => {
      void refresh(batchId);
    }, POLL_INTERVAL_MS);

    return () => clearTimeout(timer);
  }, [batch, refresh, syncAccount]);

  // Show the celebratory upgrade popup once right after a free-trial account's first render finishes.
  useEffect(() => {
    if (!user || user.billing_mode !== "tokens" || user.subscription_active) return;
    if (billing?.subscription) return;
    if ((billing?.free_generations_total ?? 0) <= 0) return; // never given free generations
    const seenKey = `proteusflow:first_render_popup_seen:${user.id}`;
    try {
      if (window.localStorage.getItem(seenKey) === "1") return;
    } catch {
      return;
    }

    const completed = batch?.completed ?? 0;
    const currentBatchSettled = Boolean(
      batch &&
        (batch.assets.length > 0
          ? batch.assets.every(
              (asset) => asset.status === "completed" || asset.status === "failed" || asset.status === "cancelled",
            )
          : batch.completed + batch.failed >= batch.total),
    );
    const finishedCurrentBatch = Boolean(currentBatchSettled && completed > 0);
    const priorTrialActivity = Boolean(
      !batch &&
        billing &&
        billing.batches_total >= 1 &&
        (billing.free_generations ?? 0) < (billing.free_generations_total ?? 0),
    );
    if (!finishedCurrentBatch && !priorTrialActivity) return;

    const timer = window.setTimeout(
      () => {
        try {
          if (window.localStorage.getItem(seenKey) === "1") return;
          window.localStorage.setItem(seenKey, "1");
        } catch {
          return;
        }
        setFirstRenderCompleted(finishedCurrentBatch ? completed : 1);
        setFirstRenderOpen(true);
      },
      finishedCurrentBatch ? 650 : 200,
    );
    return () => window.clearTimeout(timer);
  }, [batch, billing, polling, user]);

  // --- actions ------------------------------------------------------------
  const handleSubmit = useCallback(async () => {
    if (files.length === 0 || uploading) return;
    setUploading(true);
    setUploadProgress(0);
    setSubmitError(null);
    setPaymentError(null);
    setPollError(null);

    try {
      // Only layers with an image are sent; each image rides alongside its
      // layer settings, in order.
      const activeLayers = overlayLayers.filter((layer) => layer.image);
      const payload: MutationOptions = {
        ...applyPlanLocks(options, billing?.locked_features ?? []),
        overlays: activeLayers.map((layer) => ({ ...layer.settings, enabled: true })),
      };
      const overlayImages = activeLayers.map((layer) => layer.image as File);

      const created = await createBatch(
        files,
        payload,
        setUploadProgress,
        undefined,
        null,
        overlayImages,
      );
      batchIdRef.current = created.batch_id;
      if (user) {
        try {
          window.sessionStorage.setItem(`proteusflow:active_batch:${user.id}`, created.batch_id);
        } catch {
          /* ignore */
        }
        void refreshActiveBatches(user.id, created.batch_id);
      }
      setFiles([]);

      if (created.rejected.length > 0) {
        setSubmitError(
          `Skipped ${created.rejected.length} file(s): ${created.rejected
            .map((entry) => `${entry.filename} — ${entry.reason}`)
            .join("; ")}`,
        );
      }

      await refresh(created.batch_id);
    } catch (error) {
      // 402: no subscription, period over or not enough tokens. The API's
      // message says which; the plan page is where it gets fixed.
      if (error instanceof ApiError && error.status === 402) {
        setPaymentError(error.message);
      } else {
        setSubmitError(error instanceof Error ? error.message : "The upload failed.");
      }
    } finally {
      if (mountedRef.current) {
        setUploading(false);
        setUploadProgress(0);
      }
      // Keeps the token / plan usage readout in the header current.
      syncAccount();
    }
  }, [billing, files, options, overlayLayers, refresh, refreshActiveBatches, syncAccount, uploading, user]);

  const handleCancel = useCallback(
    async (assetId: string) => {
      try {
        await cancelAsset(assetId);
      } catch (error) {
        setPollError(error instanceof Error ? error.message : "Could not cancel that asset.");
      }
      if (batchIdRef.current) await refresh(batchIdRef.current);
      if (user) void refreshActiveBatches(user.id, batchIdRef.current);
    },
    [refresh, refreshActiveBatches, user],
  );

  const handleDiscard = useCallback(async () => {
    const batchId = batchIdRef.current;
    if (!batchId) return;
    batchIdRef.current = null;
    if (user) {
      try {
        window.sessionStorage.removeItem(`proteusflow:active_batch:${user.id}`);
      } catch {
        /* ignore */
      }
    }
    setBatch(null);
    setPolling(false);
    try {
      await deleteBatch(batchId);
    } catch {
      /* The retention sweep removes it regardless; nothing useful to surface here. */
    }
    if (user) void refreshActiveBatches(user.id, null);
  }, [refreshActiveBatches, user]);

  const handleRefresh = useCallback(() => {
    if (batchIdRef.current) void refresh(batchIdRef.current);
  }, [refresh]);

  // --- derived ------------------------------------------------------------
  const limits = catalogue?.limits;
  const maxFiles = limits?.max_batch_files ?? 5;
  const maxSizeMb = limits?.max_upload_mb ?? 2048;
  const maxGenerations = limits?.max_batch_generations ?? 5;
  const retentionHours = limits?.retention_hours ?? 48;

  const queuedBytes = useMemo(() => files.reduce((sum, file) => sum + file.size, 0), [files]);

  // First queued video, used by the poster picker as a scrub preview.
  const firstVideo = useMemo(() => files.find(isVideoFile) ?? null, [files]);
  const queuedVideos = useMemo(() => files.filter(isVideoFile), [files]);

  // Mirrors the API's own validation, so an avoidable 422 never leaves the page.
  const overlayProblem = useMemo(() => {
    const active = overlayLayers.filter((layer) => layer.image);
    for (let i = 0; i < active.length; i += 1) {
      const { settings } = active[i];
      const prefix = active.length > 1 ? `Logo ${i + 1}: ` : "";
      if (settings.mode === "ranges") {
        if (settings.ranges.length === 0) return `${prefix}add at least one frame range.`;
        const bad = settings.ranges.findIndex((r) => r.end_frame < r.start_frame);
        if (bad >= 0) return `${prefix}range ${bad + 1} ends before it starts.`;
      }
    }
    if (studioLocalizationPublic && options.dubbing.enabled && options.dubbing.target_languages.length === 0) {
      return "AI Voiceover & Dubbing is switched on — select at least 1 target language in Studio, or switch it off.";
    }
    return null;
  }, [options.dubbing.enabled, options.dubbing.target_languages.length, overlayLayers, studioLocalizationPublic]);

  const outputsReady = batch?.completed ?? 0;
  const engineBlocked = Boolean(health) && !health?.ffmpeg;

  // --- token billing & free signup trial ---------------------------------
  const tokenMode = user?.billing_mode === "tokens";
  // Once the plan is known, switch off what it does not include so the panel
  // never shows a locked option as on.
  const lockedKey = (billing?.locked_features ?? []).join(",");
  useEffect(() => {
    if (!lockedKey) return;
    setOptions((current) => applyPlanLocks(current, lockedKey.split(",") as PlanFeatureId[]));
  }, [lockedKey]);

  const hasSubscription = Boolean(user?.subscription_active);
  const freeGenerations =
    tokenMode && !hasSubscription ? Math.max(0, billing?.free_generations ?? user?.free_generations ?? 0) : 0;
  const freeTotal = Math.max(freeGenerations, billing?.free_generations_total ?? 0);
  const inFreeTrial = Boolean(user && tokenMode && !hasSubscription && freeGenerations > 0);
  // No active period and no free signup generations left: subscribe or renew to generate.
  const paywalled = Boolean(user && tokenMode && !hasSubscription && !inFreeTrial);
  const exhaustedTrial = Boolean(
    paywalled && !billing?.subscription && (billing?.batches_total ?? 0) > 0 && (billing?.free_generations_total ?? 0) > 0,
  );
  const perGeneration = billing?.subscription?.tokens_per_generation ?? 0;
  const usableTokens = billing?.balance.usable_tokens ?? user?.tokens_usable ?? 0;
  const dubLangCount =
    studioLocalizationPublic && options.dubbing.enabled && options.dubbing.target_languages.length > 0
      ? options.dubbing.target_languages.length
      : 1;
  const perVariantOutputs =
    queuedVideos.length * dubLangCount + (files.length - queuedVideos.length);
  const generations = Math.max(0, perVariantOutputs) * Math.max(1, options.variants);
  const maxVariantsForFiles =
    perVariantOutputs > 0 ? Math.max(1, Math.floor(maxGenerations / perVariantOutputs)) : maxGenerations;
  const overMaximum = files.length > 0 && generations > maxGenerations;
  const batchCost = perGeneration * generations;
  const shortOfTokens = tokenMode && !paywalled && !inFreeTrial && perGeneration > 0 && batchCost > usableTokens;
  const shortOfFreeGenerations = inFreeTrial && files.length > 0 && generations > freeGenerations;
  // The paywall / trial card already covers no_subscription, ended, and free_trial.
  const bannerAlerts = (billing?.alerts ?? []).filter(
    (alert) =>
      alert.level !== "info" &&
      !(inFreeTrial && alert.code === "free_trial") &&
      !(paywalled && (alert.code === "no_subscription" || alert.code === "ended")),
  );

  const plan = user
    ? {
        label: user.plan_label,
        used: user.used_this_month,
        quota: user.monthly_quota,
        low:
          user.plan_expired ||
          (user.monthly_quota !== null &&
            user.monthly_quota - user.used_this_month <= Math.max(1, user.monthly_quota * 0.2)),
      }
    : null;

  return (
    <WorkspaceShell
      deck
      user={user}
      health={health}
      healthError={healthError}
      onOpenHelp={openHelpDrawer}
      helpUnread={helpUnread}
    >
      <div className="mx-auto flex w-full max-w-7xl gap-5 px-4 pb-40 pt-6 sm:px-6 sm:pt-8 md:pb-28 lg:px-8">
        {/* Step Flow: one step at a time in a single framed console ---- */}
        <main className="relative flex min-w-0 flex-1 flex-col gap-4">
          {user?.announcement ? (
            <div className="flex items-start gap-3 rounded-xl border border-meta-500/30 bg-meta-50 px-4 py-3 dark:bg-meta-500/10">
              <Megaphone
                className="mt-0.5 h-4 w-4 shrink-0 text-meta-600 dark:text-meta-300"
                aria-hidden
              />
              <p className="whitespace-pre-line text-sm leading-relaxed text-meta-900 dark:text-meta-100">
                {user.announcement}
              </p>
            </div>
          ) : null}

          {inFreeTrial ? (
            <NeonCard padding="md" radius="lg" glow>
              <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                <div className="min-w-0 space-y-1.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="inline-flex items-center gap-1.5 rounded-full border border-emerald-400/40 bg-emerald-500/15 px-2.5 py-0.5 font-mono text-[10px] font-semibold uppercase tracking-wider text-emerald-700 dark:text-emerald-300">
                      <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" aria-hidden />
                      Free Trial · {freeGenerations} of {freeTotal} left
                    </span>
                    <div className="flex items-center gap-1" aria-hidden>
                      {Array.from({ length: freeTotal }, (_, index) => {
                        const used = index < freeTotal - freeGenerations;
                        return (
                          <span
                            key={index}
                            className={clsx(
                              "h-1.5 w-5 rounded-full",
                              used ? "bg-emerald-500" : "bg-black/15 dark:bg-white/20",
                            )}
                          />
                        );
                      })}
                    </div>
                  </div>
                  <p className="text-sm font-semibold text-black dark:text-slate-50">
                    You have {freeGenerations} free {freeGenerations === 1 ? "generation" : "generations"} left to test
                    ProteusFlow
                  </p>
                  <p className="text-xs leading-relaxed text-ink-muted dark:text-slate-400">
                    Run {freeGenerations} complimentary {freeGenerations === 1 ? "export" : "exports"} right now with
                    full studio settings. Once used, subscribe to a{" "}
                    <strong className="font-semibold text-black dark:text-white">Starter, Pro, or Max</strong> plan to
                    unlock monthly volume.
                  </p>
                </div>
                <Link href="/app/plan" className="btn-primary shrink-0 !text-xs">
                  <Crown className="h-3.5 w-3.5" aria-hidden />
                  View plans &amp; subscribe
                  <ArrowRight className="h-3.5 w-3.5" aria-hidden />
                </Link>
              </div>
            </NeonCard>
          ) : paywalled ? (
            !activationGuideDismissed ? (
              <NeonCard padding="md" radius="lg" glow>
                <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                  <div className="min-w-0 space-y-1.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="inline-flex items-center gap-1 rounded-full bg-meta-500/15 px-2.5 py-0.5 font-mono text-[10px] font-semibold uppercase tracking-wider text-meta-700 dark:text-meta-300">
                        <Sparkles className="h-3 w-3" aria-hidden />
                        {exhaustedTrial
                          ? `${plural(freeTotal, "Free Generation")} Used`
                          : postAgreement
                            ? "Account & agreement complete"
                            : "Quick start guide"}
                      </span>
                      <span className="text-[11px] font-medium text-ink-faint dark:text-slate-400">
                        1 · Account ready ✓ → 2 · Pick a plan → 3 · Rebuild rejected ads
                      </span>
                    </div>
                    <p className="text-sm font-semibold text-black dark:text-slate-50">
                      {billing?.subscription
                        ? "Renew your plan to keep rebuilding rejected ads"
                        : exhaustedTrial
                          ? `You've used all ${plural(freeTotal, "free generation")} — subscribe to keep rendering`
                          : "Activate a plan to fix rejected & policy-flagged video ads"}
                    </p>
                    <p className="text-xs leading-relaxed text-ink-muted dark:text-slate-400">
                      {billing?.subscription
                        ? "Your previous period ended. Renew any plan so our AI Layer Engine can process and export new variations."
                        : exhaustedTrial
                          ? "Pick Starter, Pro, or Max below to unlock full monthly volume, token rollover, and uninterrupted exports—100% auto-refund on failed server renders."
                          : "You can preview the studio below right away, and rendering starts as soon as you pick Starter, Pro, or Max—unlocking the AI Layer Engine that makes aggressive Meta, TikTok & YouTube ads pass review and convert better."}
                    </p>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <Link href="/app/plan" className="btn-primary !text-xs">
                      <Crown className="h-3.5 w-3.5" aria-hidden />
                      {billing?.subscription ? "Renew plan" : "See plans & subscribe"}
                      <ArrowRight className="h-3.5 w-3.5" aria-hidden />
                    </Link>
                    <button
                      type="button"
                      aria-label="Hide guide"
                      onClick={() => {
                        setActivationGuideDismissed(true);
                        try {
                          window.sessionStorage.setItem("proteusflow:activation_guide_dismissed", "1");
                        } catch {
                          /* ignore */
                        }
                      }}
                      className="rounded-lg p-1.5 text-ink-muted transition hover:bg-black/5 hover:text-black dark:text-slate-400 dark:hover:bg-white/10 dark:hover:text-white"
                    >
                      <X className="h-4 w-4" aria-hidden />
                    </button>
                  </div>
                </div>
              </NeonCard>
            ) : (
              <NeonCard tone="danger" padding="md" radius="lg">
                <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                  <div className="flex items-start gap-3">
                    <span className="grid h-10 w-10 shrink-0 place-items-center rounded-xl bg-red-100 text-red-700 dark:bg-red-500/20 dark:text-red-200">
                      <Lock className="h-5 w-5" aria-hidden />
                    </span>
                    <div>
                      <p className="text-sm font-semibold text-black dark:text-slate-50">
                        {billing?.subscription
                          ? "Renew your plan to keep generating"
                          : exhaustedTrial
                            ? `All ${plural(freeTotal, "free generation")} used — subscribe to continue`
                            : "Subscribe to start generating"}
                      </p>
                      <p className="mt-0.5 text-xs leading-relaxed text-ink-muted dark:text-slate-400">
                        {billing?.alerts.find((a) => a.code === "ended" || a.code === "no_subscription")?.text ??
                          "Pick a plan on the plan page; tokens are added as soon as the payment is confirmed."}
                      </p>
                    </div>
                  </div>
                  <Link href="/app/plan" className="btn-primary shrink-0 !text-xs">
                    <Crown className="h-3.5 w-3.5" aria-hidden />
                    {billing?.subscription ? "Renew" : "See plans"}
                  </Link>
                </div>
              </NeonCard>
            )
          ) : null}

          {bannerAlerts.length > 0 ? <BillingAlerts alerts={bannerAlerts} linkToPlan /> : null}

          {engineBlocked ? (
            <NeonCard tone="danger" padding="md" radius="lg">
              <div className="flex items-start gap-3">
                <AlertTriangle
                  className="mt-0.5 h-4 w-4 shrink-0 text-red-600 dark:text-red-400"
                  aria-hidden
                />
                <p className="text-xs leading-relaxed text-red-700 dark:text-red-300">
                  The API is up but <span className="font-mono">ffmpeg</span> is missing on the
                  worker host. Renders will fail until it is installed — see the README for the
                  one-line install per platform.
                </p>
              </div>
            </NeonCard>
          ) : null}

          {/* Stepper ------------------------------------------------- */}
          <CmsSection
            k="workspace.stepper"
            label="Step bar"
            as="nav"
            aria-label="Workspace steps"
            className="rounded-2xl border border-black/[0.08] bg-white/80 px-3 py-2.5 backdrop-blur-xl dark:border-white/10 dark:bg-slate-900/60 sm:px-4"
          >
            <ol data-tour="stepper" className="flex items-center gap-2 sm:gap-3">
              {stepsList.map(({ label }, index) => {
                const done = index < step;
                const current = index === step;
                const locked = index > 0 && files.length === 0 && !batch;
                return (
                  <li
                    key={label}
                    className="flex min-w-0 flex-1 items-center gap-2 last:flex-none sm:gap-3"
                  >
                    <button
                      type="button"
                      onClick={() => setStep(index)}
                      disabled={locked}
                      aria-current={current ? "step" : undefined}
                      className="group flex shrink-0 items-center gap-2 rounded-full focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-meta-500 disabled:cursor-not-allowed disabled:opacity-50"
                    >
                      <span
                        className={clsx(
                          "grid h-7 w-7 place-items-center rounded-full border font-mono text-xs tabular-nums transition",
                          current || done
                            ? "border-meta-500 bg-meta-500 text-white shadow-[0_0_14px_-3px_rgb(8_102_255/0.8)]"
                            : "border-black/15 text-ink-muted group-hover:border-meta-500 dark:border-white/15 dark:text-slate-400",
                        )}
                      >
                        {done ? <Check className="h-3.5 w-3.5" aria-hidden /> : index + 1}
                      </span>
                      <span
                        className={clsx(
                          "hidden text-sm sm:inline",
                          current
                            ? "font-medium text-black dark:text-slate-50"
                            : "text-ink-muted dark:text-slate-400",
                        )}
                      >
                        {label}
                      </span>
                    </button>
                    {index < stepsList.length - 1 ? (
                      <span
                        className={clsx(
                          "h-[3px] min-w-[1rem] flex-1 rounded-full transition-colors",
                          done ? "bg-meta-500" : "bg-black/10 dark:bg-white/10",
                        )}
                        aria-hidden
                      />
                    ) : null}
                  </li>
                );
              })}
            </ol>
          </CmsSection>

          {/* Status strip: plan, files, layers, engine, outputs --------- */}
          <CmsSection k="workspace.status" label="Status chips" as="div" className="flex flex-wrap items-center gap-2 font-mono text-[11px]">
            {user && tokenMode ? (
              <Link
                href="/app/plan"
                className={clsx(
                  "chip !font-mono hover:!border-meta-500/60",
                  inFreeTrial &&
                    "!border-emerald-400/50 !text-emerald-700 dark:!text-emerald-300",
                  (paywalled || (!inFreeTrial && usableTokens <= 0)) &&
                    "!border-red-400/50 !text-red-700 dark:!text-red-300",
                )}
                title={inFreeTrial ? "Free trial & plans" : "Plan & tokens"}
              >
                <Coins className="h-3.5 w-3.5" aria-hidden />
                {inFreeTrial
                  ? `Free trial · ${freeGenerations}/${freeTotal} left`
                  : paywalled
                    ? exhaustedTrial
                      ? "Trial used · Subscribe"
                      : "No subscription"
                    : `${billing?.subscription?.plan_label ?? "Plan"} · ${formatTokens(usableTokens)} tokens`}
              </Link>
            ) : plan ? (
              <Link
                href="/app/plan"
                className={clsx(
                  "chip !font-mono hover:!border-meta-500/60",
                  plan.low && "!border-red-400/50 !text-red-700 dark:!text-red-300",
                )}
                title="Plan & usage"
              >
                <Crown className="h-3.5 w-3.5" aria-hidden />
                {plan.label} · {plan.used}
                {plan.quota === null ? "" : `/${plan.quota}`} files
                {user?.plan_expired ? " · expired" : ""}
              </Link>
            ) : null}
            <span className="chip !font-mono">
              Queued {files.length}
              {files.length ? ` · ${formatBytes(queuedBytes)}` : ` · max ${maxFiles}`}
            </span>
            <span className="chip !font-mono">
              {options.preset} · {options.intensity}
            </span>
            <span
              className={clsx(
                "chip !font-mono",
                healthError && "!border-red-400/50 !text-red-700 dark:!text-red-300",
              )}
            >
              Engine{" "}
              {health
                ? `${health.worker_mode} · ${health.active_jobs} active`
                : healthError
                  ? "unreachable"
                  : "connecting"}
            </span>
            <button
              type="button"
              onClick={() => setStep(STEPS.length - 1)}
              disabled={!batch}
              className={clsx(
                "chip !font-mono disabled:cursor-default",
                outputsReady > 0 && "!border-meta-500/60 !text-meta-700 dark:!text-meta-200",
              )}
            >
              {polling ? <Radar className="h-3.5 w-3.5 animate-spin" aria-hidden /> : null}
              Ready {outputsReady}
              {batch ? `/${batch.total}` : ""}
            </button>
            {backgroundBatches.length > 0 ? (
              <Link
                href="/app/history"
                className="chip !border-meta-500/50 !bg-meta-500/10 !font-mono !text-meta-700 hover:!border-meta-500 dark:!text-meta-200"
              >
                <Radar className="h-3.5 w-3.5 animate-spin" aria-hidden />
                {backgroundBatches.length} more running in History →
              </Link>
            ) : null}
          </CmsSection>

          {/* The one step card ------------------------------------------ */}
          <NeonCard glow padding="lg" radius="xl" id={stepsList[step].id}>
            <div className="flex min-h-[52vh] flex-col">
              <div className="mb-4 flex items-start justify-between gap-4">
                <div className="min-w-0">
                  <h1 className="font-display text-3xl font-normal leading-none text-black dark:text-slate-50 sm:text-4xl">
                    {stepsList[step].title}
                  </h1>
                  <p className="mt-2 max-w-2xl text-sm text-ink-muted dark:text-slate-400">
                    {step === 0
                      ? `Maximum ${maxGenerations} outputs at once (e.g. 1 file × 1 variant, up to ${maxFiles} files × 1 or 1 × ${maxGenerations} variants) for better results. Rendered files delete ${retentionHours} hours after rendering.`
                      : stepsList[step].hint}
                  </p>
                </div>
                <span className="shrink-0 font-mono text-xs tabular-nums text-ink-faint dark:text-slate-500">
                  {String(step + 1).padStart(2, "0")} / {String(stepsList.length).padStart(2, "0")}
                </span>
              </div>

              {/* Inline "How this step works" strip ---------------------- */}
              <CmsSection
                k={`help.strip.${currentStepId}`}
                label={`Step ${step + 1} help strip`}
                as="div"
                className="mb-6 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-meta-500/25 bg-meta-500/[0.06] px-3.5 py-2.5 text-xs dark:border-meta-400/25 dark:bg-meta-500/10"
              >
                <div className="flex min-w-0 flex-1 items-start gap-2.5 text-slate-700 dark:text-slate-200">
                  <Lightbulb className="mt-0.5 h-3.5 w-3.5 shrink-0 text-meta-600 dark:text-meta-300" aria-hidden />
                  <p className="min-w-0 leading-relaxed">
                    <strong className="font-semibold text-black dark:text-white">
                      <T k="help.strip.prefix" label="Help strip prefix">
                        How this step works:
                      </T>
                    </strong>{" "}
                    <T k={`help.strip.${currentStepId}.text`} label="Step help text" multiline>
                      {HELP_STRIPS[currentStepId]}
                    </T>
                  </p>
                </div>
                <div className="flex shrink-0 items-center gap-2 font-mono text-[11px]">
                  <button
                    type="button"
                    onClick={() => setCoachActive(true)}
                    className="rounded-lg border border-meta-500/30 bg-white/80 px-2.5 py-1 text-meta-700 transition hover:border-meta-500 hover:bg-white dark:bg-slate-900/70 dark:text-meta-200 dark:hover:bg-slate-900"
                  >
                    <T k="help.strip.tipsBtn" label="Show tips button">
                      Show tips
                    </T>
                  </button>
                  <button
                    type="button"
                    onClick={openHelpDrawer}
                    className="rounded-lg px-2 py-1 font-medium text-meta-700 transition hover:bg-meta-500/10 dark:text-meta-300"
                  >
                    <T k="help.strip.guideBtn" label="Open guide button">
                      Open guide →
                    </T>
                  </button>
                </div>
              </CmsSection>

              <div className="min-w-0 flex-1">
                {step === 0 ? (
                  <div className="space-y-4">
                    <div data-tour="load.drop">
                      <UploadZone
                        files={files}
                        onFilesChange={setFiles}
                        maxFiles={maxFiles}
                        maxSizeMb={maxSizeMb}
                        maxGenerations={maxGenerations}
                        disabled={uploading}
                      />
                    </div>
                    <div
                      className={clsx(
                        "flex flex-col gap-2 rounded-xl border px-3.5 py-2.5 text-xs sm:flex-row sm:items-center sm:justify-between",
                        overMaximum
                          ? "border-amber-400/60 bg-amber-50 text-amber-900 dark:border-amber-400/35 dark:bg-amber-500/10 dark:text-amber-200"
                          : "border-black/[0.08] bg-black/[0.02] text-ink-muted dark:border-white/10 dark:bg-white/[0.03] dark:text-slate-300",
                      )}
                    >
                      <p className="leading-relaxed">
                        {overMaximum
                          ? `Selected ${files.length} file${files.length === 1 ? "" : "s"} × ${options.variants} ${options.variants === 1 ? "variant" : "variants"} = ${generations} outputs, exceeding the maximum of ${maxGenerations} renders at once for better results. Remove some files or set variants to ${maxVariantsForFiles}.`
                          : `Maximum batch limit: up to ${maxGenerations} renders at once for better results (1 file × 1 variant works too, up to ${maxGenerations} total outputs). Renders run in the background if you change pages or start a new batch, and files auto-delete ${retentionHours} hours after rendering.`}
                      </p>
                      {overMaximum ? (
                        <button
                          type="button"
                          onClick={() => setOptions((current) => ({ ...current, variants: maxVariantsForFiles }))}
                          className="shrink-0 rounded-lg border border-meta-500/50 bg-white px-3 py-1.5 text-[11px] font-semibold text-meta-700 transition hover:bg-meta-50 dark:bg-slate-900 dark:text-meta-200 dark:hover:bg-meta-500/20"
                        >
                          Set {maxVariantsForFiles} {maxVariantsForFiles === 1 ? "variant" : "variants"} per file
                        </button>
                      ) : null}
                    </div>
                  </div>
                ) : null}

                {step === 1 ? (
                  <div className="space-y-6">
                    <div data-tour="settings.platform">
                      <PlatformPicker
                        value={options.platform ?? "meta"}
                        onChange={(platform) => setOptions((current) => ({ ...current, platform }))}
                        disabled={uploading}
                        lockedFeatures={billing?.locked_features ?? []}
                      />
                    </div>
                    <OptionsPanel
                      options={options}
                      onChange={setOptions}
                      catalogue={catalogue}
                      disabled={uploading}
                      fileCount={files.length}
                      maxGenerations={maxGenerations}
                      lockedFeatures={billing?.locked_features ?? []}
                    />
                  </div>
                ) : null}

                {step === 2 ? (
                  <div className="grid gap-8 lg:grid-cols-[minmax(0,1.25fr)_minmax(0,1fr)]">
                    <div data-tour="overlay.logo" className="min-w-0 space-y-5">
                      {studioLocalizationPublic ? (
                        <>
                          <div className="flex flex-wrap gap-1.5 rounded-xl border border-black/[0.08] bg-black/[0.02] p-1.5 dark:border-white/10 dark:bg-white/[0.03]">
                            <button
                              type="button"
                              onClick={() => setStudioTab("captions")}
                              className={clsx(
                                "flex flex-1 items-center justify-center gap-1.5 rounded-lg px-3 py-2 text-xs font-semibold transition",
                                studioTab === "captions"
                                  ? "bg-white text-black shadow-sm dark:bg-slate-900 dark:text-white"
                                  : "text-ink-muted hover:text-black dark:text-slate-400 dark:hover:text-white",
                              )}
                            >
                              <Subtitles className="h-3.5 w-3.5 text-meta-500" aria-hidden />
                              Auto-Captions
                              {options.captions.enabled ? (
                                <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" aria-hidden />
                              ) : null}
                            </button>
                            <button
                              type="button"
                              onClick={() => setStudioTab("dubbing")}
                              className={clsx(
                                "flex flex-1 items-center justify-center gap-1.5 rounded-lg px-3 py-2 text-xs font-semibold transition",
                                studioTab === "dubbing"
                                  ? "bg-white text-black shadow-sm dark:bg-slate-900 dark:text-white"
                                  : "text-ink-muted hover:text-black dark:text-slate-400 dark:hover:text-white",
                              )}
                            >
                              <Globe className="h-3.5 w-3.5 text-meta-500" aria-hidden />
                              AI Dubbing
                              {options.dubbing.enabled ? (
                                <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" aria-hidden />
                              ) : null}
                            </button>
                            <button
                              type="button"
                              onClick={() => setStudioTab("overlay")}
                              className={clsx(
                                "flex flex-1 items-center justify-center gap-1.5 rounded-lg px-3 py-2 text-xs font-semibold transition",
                                studioTab === "overlay"
                                  ? "bg-white text-black shadow-sm dark:bg-slate-900 dark:text-white"
                                  : "text-ink-muted hover:text-black dark:text-slate-400 dark:hover:text-white",
                              )}
                            >
                              <ImagePlus className="h-3.5 w-3.5 text-meta-500" aria-hidden />
                              Brand Logo
                              {overlayLayers.some((l) => l.image) ? (
                                <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" aria-hidden />
                              ) : null}
                            </button>
                          </div>

                          {studioTab === "overlay" ? (
                            <CmsSection k="workspace.overlayTool" label="Brand overlay tool" as="div" className="min-w-0">
                              <p className="label mb-3 flex items-center gap-1.5">
                                <ImagePlus className="h-3.5 w-3.5" aria-hidden />
                                Brand overlay · optional
                              </p>
                              <OverlayPanel
                                layers={overlayLayers}
                                onChange={setOverlayLayers}
                                disabled={uploading}
                              />
                            </CmsSection>
                          ) : (
                            <LocalizationPanel
                              mode={studioTab}
                              captions={options.captions}
                              dubbing={options.dubbing}
                              onChangeCaptions={(captions) => setOptions((curr) => ({ ...curr, captions }))}
                              onChangeDubbing={(dubbing) => setOptions((curr) => ({ ...curr, dubbing }))}
                              firstVideo={firstVideo}
                              onSeekPreview={(seconds) => setSeekSignal({ seconds, nonce: Date.now() })}
                              dubLocked={(billing?.locked_features ?? []).includes("multi_platform")}
                              disabled={uploading}
                            />
                          )}
                        </>
                      ) : (
                        <CmsSection k="workspace.overlayTool" label="Brand overlay tool" as="div" className="min-w-0">
                          <p className="label mb-3 flex items-center gap-1.5">
                            <ImagePlus className="h-3.5 w-3.5" aria-hidden />
                            Overlay · optional
                          </p>
                          <OverlayPanel
                            layers={overlayLayers}
                            onChange={setOverlayLayers}
                            disabled={uploading}
                          />
                        </CmsSection>
                      )}
                    </div>
                    <div className="min-w-0 space-y-8 border-t border-black/[0.07] pt-6 dark:border-white/10 lg:border-l lg:border-t-0 lg:pl-8 lg:pt-0">
                    <CmsSection k="workspace.overlayPreview" label="Overlay preview" as="div" className="min-w-0">
                      <p className="label mb-3 flex items-center gap-1.5">
                        <Eye className="h-3.5 w-3.5" aria-hidden />
                        {studioLocalizationPublic
                          ? "Live Studio Preview · safe zones, captions & logos"
                          : "Preview · placement & timing"}
                      </p>
                      <OverlayPreview
                        layers={overlayLayers}
                        onChange={setOverlayLayers}
                        videos={queuedVideos}
                        disabled={uploading}
                        studioEnabled={studioLocalizationPublic}
                        captions={options.captions}
                        seekSignal={seekSignal}
                        onChangeCaptions={(patch) =>
                          setOptions((curr) => ({ ...curr, captions: { ...curr.captions, ...patch } }))
                        }
                      />
                    </CmsSection>
                    <div data-tour="overlay.poster" className="min-w-0">
                      <CmsSection k="workspace.posterTool" label="Poster frame tool" as="div" className="min-w-0 border-t border-black/[0.07] pt-6 dark:border-white/10">
                        <p className="label mb-3 flex items-center gap-1.5">
                          <Film className="h-3.5 w-3.5" aria-hidden />
                          Poster frame · optional
                        </p>
                        <PosterPicker
                          poster={options.poster}
                          onChange={(poster: PosterSettings) => setOptions({ ...options, poster })}
                          video={firstVideo}
                          disabled={uploading}
                        />
                      </CmsSection>
                    </div>
                    </div>
                  </div>
                ) : null}

                {step === 3 ? (
                  <div className="grid gap-8 lg:grid-cols-[minmax(0,0.85fr)_minmax(0,1.15fr)]">
                    <div data-tour="render.run" className="min-w-0 space-y-4">
                      <button
                        type="button"
                        onClick={handleSubmit}
                        disabled={
                          files.length === 0 ||
                          overMaximum ||
                          uploading ||
                          paywalled ||
                          shortOfFreeGenerations ||
                          shortOfTokens ||
                          Boolean(healthError) ||
                          Boolean(overlayProblem)
                        }
                        className="btn-primary w-full !py-3 !text-sm"
                      >
                        {uploading ? (
                          <>
                            <Radar className="h-4 w-4 animate-spin" aria-hidden />
                            Uploading… {Math.round(uploadProgress * 100)}%
                          </>
                        ) : (
                          <>
                            <Rocket className="h-4 w-4" aria-hidden />
                            Render {generations || files.length || "0"} {generations === 1 ? "output" : "outputs"}
                            {studioLocalizationPublic && options.dubbing.enabled && options.dubbing.target_languages.length > 0
                              ? ` (${options.dubbing.target_languages.length} market${options.dubbing.target_languages.length === 1 ? "" : "s"})`
                              : options.variants > 1
                                ? ` · ${options.variants} variants`
                                : ""}
                          </>
                        )}
                      </button>

                      {overMaximum ? (
                        <div className="flex flex-col gap-2 rounded-lg border border-amber-400/50 bg-amber-50 px-3 py-2 text-[11px] leading-relaxed text-amber-800 dark:border-amber-400/35 dark:bg-amber-500/10 dark:text-amber-200">
                          <p>
                            Maximum batch size is {maxGenerations} outputs at once for better results
                            (currently {generations}). Remove{" "}
                            {Math.max(1, files.length - Math.floor(maxGenerations / Math.max(1, options.variants)))}{" "}
                            {files.length - Math.floor(maxGenerations / Math.max(1, options.variants)) === 1
                              ? "file"
                              : "files"}{" "}
                            in Load, or set variants to {maxVariantsForFiles}.
                          </p>
                          <button
                            type="button"
                            onClick={() => setOptions((current) => ({ ...current, variants: maxVariantsForFiles }))}
                            className="w-fit rounded-md border border-meta-500/50 bg-white px-2.5 py-1 font-semibold text-meta-700 transition hover:bg-meta-50 dark:bg-slate-900 dark:text-meta-200"
                          >
                            Set {maxVariantsForFiles} {maxVariantsForFiles === 1 ? "variant" : "variants"} per file ({files.length * maxVariantsForFiles} outputs)
                          </button>
                        </div>
                      ) : null}

                      {uploading ? (
                        <ProgressBar value={uploadProgress * 100} active label="Upload progress" />
                      ) : null}

                      {tokenMode && inFreeTrial ? (
                        <p
                          className={clsx(
                            "flex items-start gap-2 rounded-lg border px-3 py-2 text-[11px] leading-relaxed",
                            shortOfFreeGenerations
                              ? "border-red-200 bg-red-50 text-red-700 dark:border-red-500/30 dark:bg-red-500/10 dark:text-red-300"
                              : "border-emerald-300/70 bg-emerald-50/80 text-emerald-900 dark:border-emerald-500/30 dark:bg-emerald-500/10 dark:text-emerald-100",
                          )}
                          aria-live="polite"
                        >
                          <Coins className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
                          <span>
                            {files.length === 0
                              ? `Free trial: ${freeGenerations} of ${plural(freeTotal, "free generation")} remaining.`
                              : `${plural(generations, "generation")} queued — uses ${generations} of ${plural(freeGenerations, "remaining free generation")}.`}
                            {shortOfFreeGenerations ? (
                              <>
                                {" "}
                                Only {plural(freeGenerations, "free generation")} left — reduce
                                files/variants or{" "}
                                <Link href="/app/plan" className="font-semibold underline">
                                  subscribe to a plan
                                </Link>
                                .
                              </>
                            ) : (
                              <>
                                {" "}
                                <Link href="/app/plan" className="font-semibold underline">
                                  Subscribe to a plan
                                </Link>{" "}
                                anytime to unlock monthly tokens.
                              </>
                            )}
                          </span>
                        </p>
                      ) : null}

                      {tokenMode && !paywalled && !inFreeTrial && perGeneration > 0 ? (
                        <p
                          className={clsx(
                            "flex items-start gap-2 rounded-lg border px-3 py-2 text-[11px] leading-relaxed",
                            shortOfTokens
                              ? "border-red-200 bg-red-50 text-red-700 dark:border-red-500/30 dark:bg-red-500/10 dark:text-red-300"
                              : "border-meta-500/30 bg-meta-50 text-meta-900 dark:bg-meta-500/10 dark:text-meta-100",
                          )}
                          aria-live="polite"
                        >
                          <Coins className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
                          <span>
                            {files.length === 0
                              ? `Each generation costs ${perGeneration} tokens. You have ${formatTokens(usableTokens)}.`
                              : `${plural(generations, "generation")} = ${formatTokens(batchCost)} tokens (you have ${formatTokens(usableTokens)}).`}
                            {shortOfTokens ? (
                              <>
                                {" "}
                                Not enough for this batch:{" "}
                                <Link href="/app/plan" className="font-semibold underline">
                                  top up or upgrade
                                </Link>
                                , or remove some files.
                              </>
                            ) : null}
                          </span>
                        </p>
                      ) : null}

                      {paywalled ? (
                        <p className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[11px] leading-relaxed text-red-700 dark:border-red-500/30 dark:bg-red-500/10 dark:text-red-300">
                          {exhaustedTrial ? (
                            <>
                              You&apos;ve used all {freeTotal} free generations.{" "}
                              <Link href="/app/plan" className="font-semibold underline">
                                Subscribe to Starter, Pro, or Max
                              </Link>{" "}
                              to keep generating.
                            </>
                          ) : (
                            <>
                              Generating is paused until you{" "}
                              <Link href="/app/plan" className="font-semibold underline">
                                {billing?.subscription ? "renew your plan" : "subscribe to a plan"}
                              </Link>
                              .
                            </>
                          )}
                        </p>
                      ) : null}

                      {paymentError ? (
                        <p
                          role="alert"
                          className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[11px] leading-relaxed text-red-700 dark:border-red-500/30 dark:bg-red-500/10 dark:text-red-300"
                        >
                          {paymentError}{" "}
                          <Link href="/app/plan" className="font-semibold underline">
                            Go to Plan &amp; tokens
                          </Link>
                        </p>
                      ) : null}

                      {overlayProblem ? (
                        <p className="rounded-lg border border-amber-400/50 bg-amber-50 px-3 py-2 text-[11px] leading-relaxed text-amber-700 dark:bg-amber-500/10 dark:text-amber-300">
                          {overlayProblem}
                        </p>
                      ) : null}

                      {healthError ? (
                        <p className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-[11px] leading-relaxed text-red-700 dark:border-red-500/30 dark:bg-red-500/10 dark:text-red-300">
                          {healthError}
                        </p>
                      ) : null}

                      {submitError ? (
                        <p className="rounded-lg border border-amber-400/50 bg-amber-50 px-3 py-2 text-[11px] leading-relaxed text-amber-700 dark:bg-amber-500/10 dark:text-amber-300">
                          {submitError}
                        </p>
                      ) : null}

                      <p className="text-[11px] leading-relaxed text-ink-faint dark:text-slate-500">
                        Renders keep running in the background if you scroll, switch pages, or start a
                        new batch — track every rendering &amp; finished file in{" "}
                        <Link href="/app/history" className="font-medium text-meta-600 underline dark:text-meta-300">
                          History
                        </Link>
                        . Output files are deleted {retentionHours} hours after rendering finishes.
                      </p>
                      {backgroundBatches.length > 0 ? (
                        <p className="rounded-lg border border-meta-500/35 bg-meta-500/10 px-3 py-2 text-[11px] leading-relaxed text-meta-800 dark:text-meta-200">
                          {backgroundBatches.length} earlier batch
                          {backgroundBatches.length === 1 ? " is" : "es are"} still rendering in the
                          background.{" "}
                          <Link href="/app/history" className="font-semibold underline">
                            Open History
                          </Link>{" "}
                          to watch live progress or download completed files.
                        </p>
                      ) : null}
                    </div>
                    <div id="queue" data-tour="render.queue" className="min-w-0">
                      <p className="label mb-3 flex items-center gap-1.5">
                        <Radar className="h-3.5 w-3.5" aria-hidden />
                        Render queue
                      </p>
                      <div className="max-h-[60vh] overflow-y-auto rounded-2xl pr-1">
                        <JobQueue
                          batch={batch}
                          polling={polling}
                          error={pollError}
                          onCancel={handleCancel}
                          onRefresh={handleRefresh}
                          onDiscard={handleDiscard}
                        />
                      </div>
                    </div>
                  </div>
                ) : null}
              </div>

              {/* Back / Next, inside the frame like the mock ------------ */}
              <div className="mt-8 flex items-center justify-between gap-3 border-t border-black/[0.07] pt-5 dark:border-white/10">
                {step > 0 ? (
                  <button type="button" onClick={() => setStep(step - 1)} className="btn-ghost">
                    <ArrowLeft className="h-4 w-4" aria-hidden />
                    Back
                  </button>
                ) : (
                  <span />
                )}
                {step < STEPS.length - 1 ? (
                  <button
                    type="button"
                    onClick={() => setStep(step + 1)}
                    disabled={files.length === 0 && !batch}
                    className="btn-primary"
                  >
                    Next · {STEPS[step + 1].label}
                    <ArrowRight className="h-4 w-4" aria-hidden />
                  </button>
                ) : null}
              </div>
            </div>
          </NeonCard>

          <WorkspaceCaseStudySection />

          <WorkspaceTutorialSection compact />

          <CmsSection k="workspace.footer" label="Footer" as="footer" className="mt-6 flex flex-col items-start justify-between gap-3 text-[11px] text-ink-faint dark:text-slate-500 sm:flex-row sm:items-center">
            <p>
              ProteusFlow {health?.version ? `v${health.version}` : ""} · Cloud Creative Studio · FastAPI · Celery · FFmpeg
            </p>
            <p>
              Use only on creatives you own or are licensed to distribute, and within the terms of
              the platforms you publish to.
            </p>
          </CmsSection>
        </main>
      </div>
      <WelcomeTour
        open={tourOpen}
        activeStep={step}
        onStartTour={handleStartTour}
        onSkip={handleSkipTour}
        onJumpStep={(index) => setStep(index)}
      />
      <HelpDrawer
        open={helpOpen}
        currentStep={step}
        onClose={() => setHelpOpen(false)}
        onJumpStep={handleJumpStep}
        onReplayTour={handleReplayTour}
      />
      <CoachMark
        active={coachActive}
        stepId={currentStepId}
        stepNumber={step + 1}
        totalSteps={STEPS.length}
        onFinish={handleCloseCoach}
      />
      <FirstRenderTrialModal
        open={firstRenderOpen}
        freeRemaining={freeGenerations}
        freeTotal={freeTotal}
        plans={billing?.token_plans ?? []}
        currency={billing?.currency ?? "USD"}
        completedCount={firstRenderCompleted}
        onClose={() => setFirstRenderOpen(false)}
      />
      <MetaWelcomeModal userId={user?.id ?? null} fromMeta={user?.signup_source === "meta"} freeLeft={freeGenerations} />
      <SupportBotWidget onOpenGuide={openHelpDrawer} />
      <ThemeDock />
    </WorkspaceShell>
  );
}
