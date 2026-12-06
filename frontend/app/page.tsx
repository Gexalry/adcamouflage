import type { Metadata } from "next";

import { CmsOrder, CmsSection } from "@/components/cms/Cms";
import { ContentProvider } from "@/components/cms/ContentProvider";

import BeforeAfter from "@/components/landing/BeforeAfter";
import AffiliateSection from "@/components/landing/AffiliateSection";
import ClosingCta from "@/components/landing/ClosingCta";
import CursorRing from "@/components/landing/CursorRing";
import Faq from "@/components/landing/Faq";
import OurStory from "@/components/landing/OurStory";
import Hero from "@/components/landing/Hero";
import ReviewsSection from "@/components/landing/ReviewsSection";
import SiteFooter from "@/components/landing/SiteFooter";
import LandingNav from "@/components/LandingNav";
import PricingSection from "@/components/PricingSection";
import SiteHeader from "@/components/SiteHeader";
import { loadPublicAffiliateProgram } from "@/lib/referrals";
import { loadPublishedContent } from "@/lib/siteContent";
import { publishedFaqs } from "@/components/landing/faqData";
import { jsonLd, siteUrl } from "@/lib/seo";
import type { SiteContent } from "@/lib/siteContent";
import { SITE_DESCRIPTION, SITE_NAME, SITE_SLOGAN, SITE_TITLE, SUPPORT_EMAIL, sharePreview, socialLinks, socialProfiles } from "@/lib/site";
import type { PublicPricing, TokenPlanCard, TopupTable } from "@/lib/types";

// Admin > Landing page > Tab & SEO can replace the title, description and tab icon.
// The same title and description go into the link preview (WhatsApp,
// Facebook, X), so a shared link never shows different text from the tab.
export async function generateMetadata(): Promise<Metadata> {
  const meta = (await loadPublishedContent("landing")).meta ?? {};
  const title = savedMeta(meta.title) || SITE_TITLE;
  const description = savedMeta(meta.description) || SITE_DESCRIPTION;
  return {
    title: { absolute: title },
    description,
    alternates: { canonical: "/" },
    ...sharePreview(title, description, "/"),
    ...(saved(meta.favicon) ? { icons: { icon: saved(meta.favicon) } } : {}),
  };
}

/** A value saved in Admin, or "" when the field was left empty. */
function saved(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

// A title or description saved before the studio cleanup is ignored, so the
// built-in text shows instead.
const LEGACY_META = /fingerprint|hash|cloak|camouflage|bypass|mutate|duplicate|scanner|algorithm|\$37\.50|variation/i;

function savedMeta(value: unknown): string {
  const text = saved(value);
  return text && !LEGACY_META.test(text) ? text : "";
}

// Shown only if the API cannot be reached or sends a price list this page
// cannot show; normally the admin panel's price list is used.
const FALLBACK_PRICING: PublicPricing = {
  currency: "USD",
  plans: [
    { id: "starter", label: "Starter", price: 29, tokens: 1500, tokens_per_generation: 100, generations: 15, price_per_generation: 1.93, rollover_months: 0, rollover_cap: 0, topup_rate: 40, seats: 1 },
    { id: "pro", label: "Pro", price: 69, tokens: 4500, tokens_per_generation: 90, generations: 50, price_per_generation: 1.38, rollover_months: 1, rollover_cap: 4500, topup_rate: 50, seats: 1 },
    { id: "max", label: "Max", price: 115, tokens: 9600, tokens_per_generation: 80, generations: 120, price_per_generation: 0.96, rollover_months: 2, rollover_cap: 19200, topup_rate: 65, seats: 5 },
  ],
  topups: {
    amounts: [20, 40, 80, 160, 240],
    bonus: {
      starter: { "20": 0, "40": 100, "80": 300, "160": 1000, "240": 1900 },
      pro: { "20": 0, "40": 100, "80": 400, "160": 1200, "240": 2400 },
      max: { "20": 0, "40": 150, "80": 500, "160": 1550, "240": 3100 },
    },
  },
};

// The numbers each pricing card prints. An API still on the old monthly-file
// price list (for example while it redeploys after the web service) sends
// plans without them, and printing those took the whole page down.
const PLAN_NUMBERS = [
  "price",
  "tokens",
  "tokens_per_generation",
  "generations",
  "price_per_generation",
  "rollover_months",
  "topup_rate",
] as const;

function isTokenPlan(plan: unknown): plan is TokenPlanCard {
  if (!plan || typeof plan !== "object") return false;
  const fields = plan as Record<string, unknown>;
  return (
    typeof fields.id === "string" &&
    typeof fields.label === "string" &&
    PLAN_NUMBERS.every((key) => typeof fields[key] === "number" && Number.isFinite(fields[key]))
  );
}

function isTopupTable(table: unknown): table is TopupTable {
  if (!table || typeof table !== "object") return false;
  const { amounts, bonus } = table as Record<string, unknown>;
  return (
    Array.isArray(amounts) &&
    amounts.every((amount) => typeof amount === "number" && Number.isFinite(amount)) &&
    !!bonus &&
    typeof bonus === "object"
  );
}

async function loadPricing(): Promise<PublicPricing> {
  // Server-side, so talk to the API service directly rather than through the /api rewrite.
  const origin = (process.env.API_ORIGIN || "http://127.0.0.1:8000").replace(/\/+$/, "");
  try {
    const response = await fetch(`${origin}/api/v1/plans`, {
      cache: "no-store",
      signal: AbortSignal.timeout(2500),
    });
    if (response.ok) {
      const data = (await response.json()) as Partial<PublicPricing>;
      if (data.plans?.length && data.plans.every(isTokenPlan)) {
        return {
          currency: data.currency || "USD",
          plans: data.plans,
          topups: isTopupTable(data.topups) ? data.topups : FALLBACK_PRICING.topups,
          rules: data.rules,
          promo: data.promo && typeof data.promo === "object" ? data.promo : undefined,
        };
      }
    }
  } catch {
    // Fall through to the defaults.
  }
  return FALLBACK_PRICING;
}

function structuredData(pricing: PublicPricing, content: SiteContent, description: string): string {
  const base = siteUrl();
  const faqs = publishedFaqs(content);
  const sameAs = socialProfiles();
  const graph: Record<string, unknown>[] = [
    {
      "@type": "Organization",
      "@id": `${base}/#org`,
      name: SITE_NAME,
      url: `${base}/`,
      slogan: SITE_SLOGAN,
      logo: { "@type": "ImageObject", url: `${base}/brand/proteusflow-mark.png` },
      email: SUPPORT_EMAIL,
      contactPoint: { "@type": "ContactPoint", contactType: "customer support", email: SUPPORT_EMAIL, availableLanguage: ["English"] },
      ...(sameAs.length ? { sameAs } : {}),
    },
    {
      "@type": "WebSite",
      "@id": `${base}/#website`,
      name: SITE_NAME,
      url: `${base}/`,
      inLanguage: "en",
      publisher: { "@id": `${base}/#org` },
    },
    {
      "@type": "SoftwareApplication",
      "@id": `${base}/#app`,
      name: SITE_NAME,
      url: `${base}/`,
      applicationCategory: "MultimediaApplication",
      applicationSubCategory: "Online video formatting and batch export studio",
      operatingSystem: "Web browser",
      description,
      publisher: { "@id": `${base}/#org` },
      featureList: [
        "Batch export of up to 5 files at once",
        "Colour and framing polish",
        "Brand logo overlays",
        "Cover frame picker",
        "H.264 / H.265 export",
        "Cloud rendering in the browser",
      ],
      // Real prices only; no ratings or reviews markup (Google requires those to be genuine and verifiable).
      offers: pricing.plans.map((plan) => ({
        "@type": "Offer",
        name: `${plan.label} plan`,
        price: plan.price.toFixed(2),
        priceCurrency: pricing.currency,
        // The launch price is valid until the offer ends (date part, as schema.org expects).
        ...(plan.offer_ends_at ? { priceValidUntil: plan.offer_ends_at.slice(0, 10) } : {}),
        url: `${base}/#pricing`,
        category: "subscription",
      })),
    },
  ];
  if (faqs.length) {
    graph.push({
      "@type": "FAQPage",
      "@id": `${base}/#faq`,
      mainEntity: faqs.map((f) => ({
        "@type": "Question",
        name: f.q,
        acceptedAnswer: { "@type": "Answer", text: f.a },
      })),
    });
  }
  return jsonLd({ "@context": "https://schema.org", "@graph": graph });
}

export default async function LandingPage() {
  // Everyone sees the visitor version of this page; start buttons send new
  // ad visitors directly into account creation (with a Sign in toggle below).
  const startHref = "/signup";
  const [pricing, content, affiliateProgram] = await Promise.all([
    loadPricing(),
    loadPublishedContent("landing"),
    loadPublicAffiliateProgram(true),
  ]);

  return (
    <ContentProvider namespace="landing" initial={content}>
      <script
        type="application/ld+json"
        // Structured data: lets Google show the product, its prices and the brand.
        dangerouslySetInnerHTML={{ __html: structuredData(pricing, content, savedMeta(content.meta?.description) || SITE_DESCRIPTION) }}
      />
      <SiteHeader floating nav={<LandingNav variant="header" />} />
      <CursorRing />

      <main className="overflow-x-clip">
        <CmsOrder
          k="page.sections"
          label="Sections (order and visibility)"
          items={[
            { id: "hero", label: "Hero", node: <Hero startHref={startHref} /> },
            // Removed sections keep their slot (null) so saved section orders still line up.
            null, // was "How it works"
            null, // was "Features"
            { id: "proof", label: "Media showcase", node: <BeforeAfter /> },
            { id: "reviews", label: "Reviews", node: <ReviewsSection /> },
            {
              id: "pricing",
              label: "Pricing",
              node: (
                <CmsSection k="pricing" label="Pricing" id="pricing" className="scroll-mt-24 bg-black py-20 text-white sm:py-28">
                  <div className="mx-auto max-w-7xl px-4 sm:px-6 lg:px-8">
                    <PricingSection
                      plans={pricing.plans}
                      topups={pricing.topups}
                      currency={pricing.currency}
                      ctaHref={startHref}
                      promo={pricing.promo}
                    />
                  </div>
                </CmsSection>
              ),
            },
            { id: "faq", label: "FAQ", node: <Faq /> },
            { id: "get-started", label: "Closing call to action", node: <ClosingCta startHref={startHref} /> },
          ]}
        />
        {/* Outside the ordered list, so it shows even when a section order was already saved in Admin. */}
        <OurStory />
        <AffiliateSection program={affiliateProgram} />
      </main>
      <SiteFooter social={socialLinks()} />
    </ContentProvider>
  );
}
