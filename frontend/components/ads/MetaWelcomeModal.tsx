"use client";

import { Gift, Sparkles, X } from "lucide-react";
import { useEffect, useState } from "react";

import MetaLogo from "@/components/ads/MetaLogo";

/**
 * Shown once, on the first visit to the workspace, to an account that signed
 * up from a Meta ad and got free generations for it.
 */
export default function MetaWelcomeModal({
  userId,
  fromMeta,
  freeLeft,
}: {
  userId: number | null;
  fromMeta: boolean;
  freeLeft: number;
}) {
  const [open, setOpen] = useState(false);
  const key = userId ? `pf_meta_welcome:${userId}` : "";

  useEffect(() => {
    if (!key || !fromMeta || freeLeft <= 0) return;
    try {
      if (window.localStorage.getItem(key) === "1") return;
    } catch {
      return;
    }
    setOpen(true);
  }, [key, fromMeta, freeLeft]);

  if (!open) return null;

  const close = () => {
    try {
      window.localStorage.setItem(key, "1");
    } catch {
      /* ignore */
    }
    setOpen(false);
  };

  return (
    <div className="fixed inset-0 z-[80] flex items-center justify-center bg-black/50 p-4 backdrop-blur-sm" role="dialog" aria-modal="true" aria-labelledby="meta-welcome-title">
      <div className="relative w-full max-w-sm rounded-3xl border border-black/10 bg-white p-6 text-black shadow-2xl dark:border-white/10 dark:bg-slate-900 dark:text-slate-50">
        <button type="button" onClick={close} aria-label="Close" className="absolute right-3 top-3 rounded-lg p-1.5 opacity-60 hover:bg-black/5 hover:opacity-100 dark:hover:bg-white/10">
          <X className="h-4 w-4" aria-hidden />
        </button>
        <div className="mb-4 flex items-center gap-2">
          <span className="grid h-10 w-10 place-items-center rounded-2xl bg-[#0866FF]/10">
            <MetaLogo className="h-5 w-6" title="Meta" />
          </span>
          <span className="grid h-10 w-10 place-items-center rounded-2xl bg-emerald-50 dark:bg-emerald-500/15">
            <Gift className="h-5 w-5 text-emerald-600" aria-hidden />
          </span>
        </div>
        <h2 id="meta-welcome-title" className="text-xl font-semibold tracking-tight">
          Your {freeLeft} free {freeLeft === 1 ? "generation is" : "generations are"} ready
        </h2>
        <p className="mt-2 text-sm leading-relaxed opacity-75">
          A welcome gift for joining from our ad. Upload a video and export {freeLeft === 1 ? "it" : "them"} now, no plan
          needed. Subscribe to Starter, Pro, or Max anytime to keep going.
        </p>
        <button type="button" onClick={close} className="btn-primary mt-5 w-full justify-center">
          <Sparkles className="h-4 w-4" aria-hidden />
          Start my free generations
        </button>
      </div>
    </div>
  );
}
