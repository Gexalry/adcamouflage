/** Small Meta mark (the infinity loop) for "came from Meta ads" badges. */
export default function MetaLogo({ className = "h-3.5 w-3.5", title = "Meta ads" }: { className?: string; title?: string }) {
  return (
    <svg viewBox="0 0 36 24" className={className} role="img" aria-label={title}>
      <title>{title}</title>
      <path
        fill="none"
        stroke="#0866FF"
        strokeWidth="4"
        strokeLinecap="round"
        strokeLinejoin="round"
        d="M18 12c-3.2-5.2-5.8-8-8.6-8C6.3 4 4 7.6 4 12.3 4 16.6 6 20 9.1 20c2.6 0 4.6-2.4 8.9-8Zm0 0c3.2-5.2 5.8-8 8.6-8C29.7 4 32 7.6 32 12.3 32 16.6 30 20 26.9 20c-2.6 0-4.6-2.4-8.9-8Z"
      />
    </svg>
  );
}

/** "Meta ads" pill used in the admin lists. */
export function MetaBadge({ compact = false }: { compact?: boolean }) {
  return (
    <span
      className="inline-flex shrink-0 items-center gap-1 rounded-full border border-[#0866FF]/30 bg-[#0866FF]/10 px-1.5 py-0.5 text-[10px] font-semibold text-[#0866FF] dark:text-[#6ea8ff]"
      title="Signed up from a Meta (Facebook / Instagram) ad"
    >
      <MetaLogo className="h-3 w-3.5" />
      {compact ? null : "Meta ads"}
    </span>
  );
}
