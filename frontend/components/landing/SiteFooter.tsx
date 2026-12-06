"use client";

import { motion } from "framer-motion";
import Link from "next/link";
import { useRef } from "react";

import BrandLogo from "@/components/BrandLogo";
import { openCookieSettings } from "@/components/MetaPixel";
import { CmsLink, CmsSection, T } from "@/components/cms/Cms";
import { useCms } from "@/components/cms/ContentProvider";
import { EASE } from "@/components/landing/primitives";
import { FACEBOOK_URL, INSTAGRAM_URL, SUPPORT_EMAIL } from "@/lib/site";

const NAME = "ProteusFlow";

const COLUMNS: { title: string; links: ({ label: string; href: string } | null)[]; order?: number[] }[] = [
  {
    title: "Main pages",
    links: [
      { label: "Home", href: "#home" },
      // Removed sections keep their slot (null) so saved link lists still line up.
      null, // was "Features"
      null, // was "How it works"
      { label: "Pricing", href: "#pricing" },
      { label: "How To", href: "#proof" },
    ],
    order: [0, 4, 3], // Home, How To, Pricing
  },
  {
    title: "Account & help",
    links: [
      { label: "Log in", href: "/login" },
      { label: "Create account", href: "/signup" },
      { label: "FAQ", href: "#faq" },
    ],
  },
];

/**
 * The giant name across the top of the footer, filled with a moving
 * Meta-blue gradient. A brighter glint follows the pointer over it.
 */
function Wordmark() {
  const cms = useCms();
  const name = cms.text("footer.wordmark", NAME, "text", "Giant name");
  const ref = useRef<HTMLDivElement>(null);
  const size = "text-[15.5vw] lg:text-[14.2vw] 2xl:text-[13rem]";
  return (
    <motion.div
      ref={ref}
      className="group relative select-none"
      initial={{ opacity: 0, y: 40 }}
      whileInView={{ opacity: 1, y: 0 }}
      viewport={{ once: true, margin: "-40px" }}
      transition={{ duration: 1, ease: EASE }}
      onPointerMove={(e) => {
        const rect = ref.current?.getBoundingClientRect();
        if (!rect) return;
        ref.current?.style.setProperty("--mx", `${e.clientX - rect.left}px`);
        ref.current?.style.setProperty("--my", `${e.clientY - rect.top}px`);
      }}
      aria-hidden
    >
      <p
        className={`animate-shine whitespace-nowrap bg-clip-text text-center font-semibold leading-[0.9] tracking-[-0.065em] text-transparent ${size}`}
        style={{
          backgroundImage:
            "linear-gradient(100deg, #001433 0%, #003d99 18%, #0866ff 34%, #66a3ff 46%, #e7f0ff 50%, #66a3ff 54%, #0866ff 66%, #003d99 82%, #001433 100%)",
          backgroundSize: "250% 100%",
        }}
      >
        {name}
      </p>
      <p
        className={`pointer-events-none absolute inset-0 whitespace-nowrap text-center font-semibold leading-[0.9] tracking-[-0.065em] text-white opacity-0 transition-opacity duration-300 group-hover:opacity-90 ${size}`}
        style={{
          WebkitMaskImage: "radial-gradient(180px circle at var(--mx, 50%) var(--my, 50%), black, transparent 70%)",
          maskImage: "radial-gradient(180px circle at var(--mx, 50%) var(--my, 50%), black, transparent 70%)",
        }}
      >
        {name}
      </p>
    </motion.div>
  );
}

type SocialKind = "instagram" | "facebook";

function SocialIcon({ kind }: { kind: SocialKind }) {
  if (kind === "instagram") {
    return (
      <svg viewBox="0 0 24 24" className="h-5 w-5" fill="none" stroke="currentColor" strokeWidth={1.8} aria-hidden>
        <rect x="3" y="3" width="18" height="18" rx="5" />
        <circle cx="12" cy="12" r="4.2" />
        <circle cx="17.4" cy="6.6" r="1.1" fill="currentColor" stroke="none" />
      </svg>
    );
  }
  return (
    <svg viewBox="0 0 24 24" className="h-5 w-5" fill="currentColor" aria-hidden>
      <path d="M13.5 21v-7.6h2.6l.4-3h-3V8.5c0-.9.3-1.5 1.5-1.5h1.6V4.3c-.3 0-1.2-.1-2.3-.1-2.3 0-3.9 1.4-3.9 4v2.2H7.8v3h2.6V21h3.1Z" />
    </svg>
  );
}

/**
 * Instagram and Facebook icons. Each opens the page in a new tab. The address
 * can be changed in Admin > Landing page (Footer); an empty one hides its icon.
 */
function SocialLinks({ links }: { links: Record<SocialKind, string> }) {
  const cms = useCms();
  const items: { kind: SocialKind; label: string }[] = [
    { kind: "instagram", label: "Instagram" },
    { kind: "facebook", label: "Facebook" },
  ];
  const shown = items
    .map(({ kind, label }) => {
      const key = `footer.social.${kind}`;
      const value = cms.link(key, { href: links[kind], label }, `${label} page`);
      const href = (value.href || links[kind] || "").trim();
      return { kind, key, label: value.label || label, href };
    })
    .filter((item) => item.href && !cms.hidden(item.key));
  if (!shown.length) return null;
  return (
    <div className="mt-5 flex items-center gap-3">
      {shown.map((item) => (
        <a
          key={item.kind}
          href={item.href}
          target="_blank"
          rel="noopener noreferrer"
          aria-label={`ProteusFlow on ${item.label}`}
          title={item.label}
          {...cms.mark(item.key)}
          className="inline-flex h-10 w-10 items-center justify-center rounded-full border border-white/15 bg-white/5 text-white/75 transition hover:-translate-y-0.5 hover:border-meta-400 hover:bg-meta-500/20 hover:text-white"
        >
          <SocialIcon kind={item.kind} />
        </a>
      ))}
    </div>
  );
}

export function SiteFooter({ social }: { social?: Partial<Record<SocialKind, string>> } = {}) {
  const cms = useCms();
  const columns = cms.list("footer.columns", COLUMNS, "Link columns", COLUMNS.map((c) => c.title));
  const name = cms.text("brand.name", NAME, "text", "Brand name");
  return (
    <CmsSection k="footer" label="Footer" as="footer" className="relative isolate overflow-hidden bg-black pb-10 text-white">
      {/* Blue glow rising from the bottom edge */}
      <div className="pointer-events-none absolute inset-0 -z-10" aria-hidden>
        <div className="absolute -bottom-1/3 left-1/2 h-[70%] w-[120%] -translate-x-1/2 rounded-[50%] bg-meta-500/35 blur-[120px]" />
        <div className="absolute -bottom-1/2 left-1/2 h-[60%] w-[60%] -translate-x-1/2 animate-pulse-glow rounded-[50%] bg-[#00c6ff]/20 blur-[100px]" />
      </div>

      <div className="mx-auto max-w-7xl px-4 pt-16 sm:px-6 lg:px-8 lg:pt-20">
        {cms.hidden("footer.wordmark") ? null : <Wordmark />}

        <div className="mt-12 h-px w-full bg-gradient-to-r from-transparent via-meta-500/70 to-transparent" />

        <div className="mt-12 grid grid-cols-2 gap-10 md:grid-cols-[minmax(0,1.5fr)_minmax(0,1fr)_minmax(0,1fr)]">
          <div className="col-span-2 md:col-span-1">
            <Link href="/" className="inline-flex" aria-label="ProteusFlow home">
              <BrandLogo onDark />
            </Link>
            <T k="footer.tagline" long as="p" className="mt-4 max-w-xs text-sm leading-relaxed text-white/60">
              Seamless adaptation. Peak efficiency.
            </T>
            <p className="mt-3 text-sm text-white/60">
              Email us:{" "}
              <a href={`mailto:${SUPPORT_EMAIL}`} className="font-medium text-white underline-offset-4 hover:underline">
                {SUPPORT_EMAIL}
              </a>
            </p>
            <SocialLinks links={{ instagram: social?.instagram ?? INSTAGRAM_URL, facebook: social?.facebook ?? FACEBOOK_URL }} />
            <CmsLink
              k="footer.cta"
              href="/login"
              label="Get started"
              className="mt-6 inline-flex items-center rounded-full bg-gradient-to-r from-meta-600 via-meta-500 to-meta-400 px-5 py-2.5 text-sm font-semibold text-white shadow-[0_10px_30px_-10px_rgba(8,102,255,0.9)] transition hover:brightness-110"
            />
          </div>
          {columns.map(({ item: col, key, id }) => (
            <FooterColumn key={id} k={key} title={col.title} links={col.links} order={col.order} />
          ))}
        </div>

        <div className="mt-14 flex flex-col gap-3 border-t border-white/10 pt-6 text-xs text-white/45 sm:flex-row sm:items-center sm:justify-between">
          <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:gap-5">
            <p>
              © {new Date().getFullYear()} {name}. <T k="footer.rights">All rights reserved.</T>
            </p>
            {/* Fixed links: Meta and Google expect these on every page that runs ads. */}
            <nav aria-label="Legal" className="flex flex-wrap gap-4">
              <Link href="/affiliates" className="hover:text-white">Affiliates</Link>
              <Link href="/guides" className="hover:text-white">Guides</Link>
              <Link href="/privacy" className="hover:text-white">Privacy</Link>
              <Link href="/terms" className="hover:text-white">Terms</Link>
              <Link href="/refund-policy" className="hover:text-white">Refund policy</Link>
              <button type="button" onClick={openCookieSettings} className="hover:text-white">
                Cookie settings
              </button>
            </nav>
          </div>
          <T k="footer.status" as="p" className="max-w-xl sm:text-right">
            All Systems Operational — 99.9% Uptime
          </T>
        </div>
      </div>
    </CmsSection>
  );
}

function FooterColumn({
  k,
  title,
  links,
  order,
}: {
  k: string;
  title: string;
  links: ({ label: string; href: string } | null)[];
  order?: number[];
}) {
  const cms = useCms();
  const items = cms.list(`${k}.links`, links, `${title} links`, links.map((l) => l?.label ?? ""), false, order);
  return (
    <div>
      <T k={`${k}.title`} as="p" className="text-sm font-semibold text-white">
        {title}
      </T>
      <ul className="mt-4 space-y-3">
        {items.map(({ item: l, key, id }) => (
          <li key={id}>
            <CmsLink k={key} href={l.href} label={l.label} className="text-sm text-white/60 transition hover:text-meta-300" />
          </li>
        ))}
      </ul>
    </div>
  );
}

export default SiteFooter;
