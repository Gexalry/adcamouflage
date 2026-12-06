import { API_BASE } from "./api";

/**
 * Sign-ups from Meta (Facebook / Instagram) ads. The first ad visit is kept in
 * the `pf_src` cookie for 30 days; the server reads it at sign-up
 * (backend/app/ad_source.py) and only those accounts get the free generations.
 */
export const AD_COOKIE = "pf_src";
const MAX_AGE = 60 * 60 * 24 * 30;
const META_SOURCES = new Set([
  "facebook", "fb", "ig", "instagram", "meta", "msg", "messenger", "an", "audience_network", "facebook_ads", "fb_ads", "meta_ads",
]);
const UTM_KEYS = ["utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term"];

/** Fired after the cookie is written, so the popup can ask the server about the offer. */
export const AD_SOURCE_EVENT = "pf:ad-source";

function readCookie(name: string): string {
  if (typeof document === "undefined") return "";
  const hit = document.cookie.split("; ").find((part) => part.startsWith(`${name}=`));
  return hit ? hit.slice(name.length + 1) : "";
}

export function isMetaCookie(value: string): boolean {
  if (!value) return false;
  const params = new URLSearchParams(value.includes("=") ? value : decodeURIComponent(value));
  return Boolean(params.get("fbclid")) || META_SOURCES.has((params.get("utm_source") ?? "").toLowerCase());
}

/** True when this browser came from a Meta ad (now or in the last 30 days). */
export function cameFromMetaAd(): boolean {
  return isMetaCookie(readCookie(AD_COOKIE));
}

/**
 * Reads utm_* / fbclid from the current URL. A Meta ad visit is remembered
 * (first one wins); other tagged visits are kept only while nothing from Meta is.
 */
export function captureAdSource(): boolean {
  if (typeof window === "undefined") return false;
  const url = new URLSearchParams(window.location.search);
  const kept = new URLSearchParams();
  for (const key of UTM_KEYS) {
    const value = (url.get(key) ?? "").trim().slice(0, 80);
    if (value) kept.set(key, value);
  }
  if (url.get("fbclid")) kept.set("fbclid", "1");
  if (![...kept.keys()].length) return false;
  const value = kept.toString();
  const isMeta = isMetaCookie(value);
  if (cameFromMetaAd()) return false; // keep the first Meta visit
  const secure = window.location.protocol === "https:" ? "; Secure" : "";
  document.cookie = `${AD_COOKIE}=${value}; Max-Age=${MAX_AGE}; Path=/; SameSite=Lax${secure}`;
  window.dispatchEvent(new Event(AD_SOURCE_EVENT));
  return isMeta;
}

export interface AdOffer {
  source: string;
  /** Free generations this visitor gets at sign-up; 0 for none. */
  count: number;
}

export async function fetchAdOffer(): Promise<AdOffer> {
  try {
    const response = await fetch(`${API_BASE}/api/v1/auth/ad-offer`, { cache: "no-store", credentials: "include" });
    if (response.ok) return (await response.json()) as AdOffer;
  } catch {
    /* fall through */
  }
  return { source: "", count: 0 };
}
