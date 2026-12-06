"use client";

import { Gift, X } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useState } from "react";

import MetaLogo from "@/components/ads/MetaLogo";
import { captureAdSource, cameFromMetaAd, fetchAdOffer } from "@/lib/adSource";

const SEEN_KEY = "pf_meta_offer_seen";

/**
 * Remembers visitors who arrive from a Meta (Facebook / Instagram) ad and shows
 * them the sign-up gift once per visit. Everyone else sees nothing.
 */
export default function AdSourceCapture() {
  const pathname = usePathname() ?? "/";
  const [count, setCount] = useState(0);

  useEffect(() => {
    captureAdSource();
    if (!cameFromMetaAd()) return;
    try {
      if (window.sessionStorage.getItem(SEEN_KEY) === "1") return;
    } catch {
      /* private mode: just show it */
    }
    let cancelled = false;
    let timer: number | undefined;
    void fetchAdOffer().then((offer) => {
      // A short pause so the page paints first.
      if (!cancelled) timer = window.setTimeout(() => setCount(offer.count), 1200);
    });
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, []);

  // Not inside the app, the admin, or on the auth pages (the sign-up form shows its own note).
  const hidden = /^\/(app|admin|partner|login|signup|verify|reset|forgot)(\/|$)/.test(pathname);
  if (count <= 0 || hidden) return null;

  const dismiss = () => {
    try {
      window.sessionStorage.setItem(SEEN_KEY, "1");
    } catch {
      /* ignore */
    }
    setCount(0);
  };

  return (
    <div className="fixed inset-0 z-[70] flex items-end justify-center bg-black/40 p-4 backdrop-blur-sm sm:items-center" role="dialog" aria-modal="true" aria-labelledby="meta-offer-title">
      <div className="relative w-full max-w-sm rounded-3xl border border-black/10 bg-white p-6 text-black shadow-2xl">
        <button type="button" onClick={dismiss} aria-label="Close" className="absolute right-3 top-3 rounded-lg p-1.5 text-black/50 hover:bg-black/5 hover:text-black">
          <X className="h-4 w-4" aria-hidden />
        </button>
        <div className="mb-4 flex items-center gap-2">
          <span className="grid h-10 w-10 place-items-center rounded-2xl bg-[#0866FF]/10">
            <MetaLogo className="h-5 w-6" title="Meta" />
          </span>
          <span className="grid h-10 w-10 place-items-center rounded-2xl bg-emerald-50">
            <Gift className="h-5 w-5 text-emerald-600" aria-hidden />
          </span>
        </div>
        <h2 id="meta-offer-title" className="text-xl font-semibold tracking-tight">
          {count} free {count === 1 ? "generation" : "generations"} for you
        </h2>
        <p className="mt-2 text-sm leading-relaxed text-black/70">
          Thanks for coming from our ad. Create your account now and try ProteusFlow with {count} free{" "}
          {count === 1 ? "generation" : "generations"}, no plan or card needed.
        </p>
        <div className="mt-5 flex flex-col gap-2">
          <Link href="/signup" onClick={dismiss} className="btn-primary justify-center">
            Sign up and claim them
          </Link>
          <button type="button" onClick={dismiss} className="text-xs font-medium text-black/50 hover:text-black">
            Maybe later
          </button>
        </div>
      </div>
    </div>
  );
}
