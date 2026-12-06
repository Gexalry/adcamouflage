"use client";

import clsx from "clsx";
import {
  Ban,
  BellRing,
  CheckSquare,
  Coins,
  Crown,
  KeyRound,
  LogIn,
  Receipt,
  Rocket,
  ShieldCheck,
  Trash2,
  UserPlus,
  type LucideIcon,
} from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import { MetaBadge } from "@/components/ads/MetaLogo";
import NeonCard from "@/components/NeonCard";
import type { ActivityEvent } from "@/lib/admin";
import { timeAgo } from "@/lib/format";

const KINDS: Record<string, { icon: LucideIcon; tone: string }> = {
  signup: { icon: UserPlus, tone: "text-emerald-600 dark:text-emerald-300 bg-emerald-50 dark:bg-emerald-500/10" },
  login: { icon: LogIn, tone: "text-meta-600 dark:text-meta-300 bg-meta-50 dark:bg-meta-500/10" },
  batch: { icon: Rocket, tone: "text-meta-600 dark:text-meta-300 bg-meta-50 dark:bg-meta-500/10" },
  plan_request: { icon: Crown, tone: "text-meta-700 dark:text-meta-300 bg-meta-100 dark:bg-meta-500/20" },
  blocked: { icon: Ban, tone: "text-red-600 dark:text-red-400 bg-red-50 dark:bg-red-500/10" },
  admin: { icon: ShieldCheck, tone: "text-amber-700 dark:text-amber-300 bg-amber-50 dark:bg-amber-500/10" },
  password: { icon: KeyRound, tone: "text-ink-muted dark:text-slate-300 bg-black/[0.04] dark:bg-white/[0.04]" },
  // Token billing: a checkout started, a payment settled, a cancel/resume, a reminder sent.
  checkout: { icon: Receipt, tone: "text-meta-600 dark:text-meta-300 bg-meta-50 dark:bg-meta-500/10" },
  payment: { icon: Coins, tone: "text-emerald-600 dark:text-emerald-300 bg-emerald-50 dark:bg-emerald-500/10" },
  subscription: { icon: Crown, tone: "text-meta-700 dark:text-meta-300 bg-meta-100 dark:bg-meta-500/20" },
  reminder: { icon: BellRing, tone: "text-amber-700 dark:text-amber-300 bg-amber-50 dark:bg-amber-500/10" },
};

/** The menu and dialog render on <body>, so they copy the admin's dark-theme wrapper class. */
function themeOf(node: Element | null): string {
  if (node?.closest(".deck-fixed")) return "deck-fixed";
  if (node?.closest(".deck")) return "deck";
  return "";
}

const LONG_PRESS_MS = 500;
const MENU_W = 190;
const MENU_H = 96;

interface ActivityFeedProps {
  events: ActivityEvent[];
  /** Hide the email on each line, e.g. inside one user's panel. */
  hideEmail?: boolean;
  onSelectUser?: (userId: number) => void;
  /**
   * Turns on the right-click / long-press menu (Delete, Select multiple).
   * It only removes log lines; it never undoes what the line describes.
   */
  onDelete?: (ids: number[]) => Promise<void>;
}

interface MenuState {
  id: number;
  x: number;
  y: number;
}

export function ActivityFeed({ events, hideEmail = false, onSelectUser, onDelete }: ActivityFeedProps) {
  const [menu, setMenu] = useState<MenuState | null>(null);
  const [selecting, setSelecting] = useState(false);
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [confirmIds, setConfirmIds] = useState<number[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [mounted, setMounted] = useState(false);
  const [theme, setTheme] = useState("");
  const listRef = useRef<HTMLUListElement>(null);

  const pressTimer = useRef<number | null>(null);
  const pressStart = useRef<{ x: number; y: number } | null>(null);
  const longPressed = useRef(false);

  useEffect(() => setMounted(true), []);

  // Forget selected lines that are no longer on screen (filter change, refresh).
  useEffect(() => {
    setSelected((prev) => {
      const visible = new Set(events.map((e) => e.id));
      const next = new Set([...prev].filter((id) => visible.has(id)));
      return next.size === prev.size ? prev : next;
    });
  }, [events]);

  // Close the menu on any outside click, scroll, resize or Escape.
  useEffect(() => {
    if (!menu) return;
    const close = () => setMenu(null);
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setMenu(null);
    };
    window.addEventListener("pointerdown", close);
    window.addEventListener("scroll", close, true);
    window.addEventListener("resize", close);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("pointerdown", close);
      window.removeEventListener("scroll", close, true);
      window.removeEventListener("resize", close);
      window.removeEventListener("keydown", onKey);
    };
  }, [menu]);

  useEffect(() => {
    setError("");
    if (!confirmIds) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !busy) setConfirmIds(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [confirmIds, busy]);

  const openMenu = useCallback((id: number, x: number, y: number) => {
    setTheme(themeOf(listRef.current));
    const maxX = window.innerWidth - MENU_W - 8;
    const maxY = window.innerHeight - MENU_H - 8;
    setMenu({ id, x: Math.max(8, Math.min(x, maxX)), y: Math.max(8, Math.min(y, maxY)) });
  }, []);

  const toggle = (id: number) =>
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const stopSelecting = () => {
    setSelecting(false);
    setSelected(new Set());
  };

  const cancelPress = () => {
    if (pressTimer.current !== null) window.clearTimeout(pressTimer.current);
    pressTimer.current = null;
    pressStart.current = null;
  };

  const runDelete = async () => {
    if (!confirmIds || !onDelete) return;
    setBusy(true);
    setError("");
    try {
      await onDelete(confirmIds);
      setConfirmIds(null);
      if (selecting) stopSelecting();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not delete. Try again.");
    } finally {
      setBusy(false);
    }
  };

  if (events.length === 0) {
    return <p className="py-6 text-center text-xs text-ink-faint dark:text-slate-500">No activity yet.</p>;
  }

  const allSelected = selected.size === events.length;

  return (
    <>
      {selecting ? (
        <div className="sticky top-0 z-10 -mx-1 mb-1 flex flex-wrap items-center gap-2 rounded-lg border border-black/[0.06] bg-white/95 px-2 py-2 backdrop-blur dark:border-white/10 dark:bg-slate-900/95">
          <span className="text-xs font-semibold text-black dark:text-slate-100">{selected.size} selected</span>
          <button
            type="button"
            className="chip"
            onClick={() => setSelected(allSelected ? new Set() : new Set(events.map((e) => e.id)))}
          >
            {allSelected ? "Clear all" : "Select all"}
          </button>
          <div className="ml-auto flex items-center gap-1.5">
            <button type="button" className="chip" onClick={stopSelecting}>
              Cancel
            </button>
            <button
              type="button"
              disabled={selected.size === 0}
              onClick={() => {
                setTheme(themeOf(listRef.current));
                setConfirmIds([...selected]);
              }}
              className="chip !border-red-500/40 !text-red-600 disabled:opacity-40 dark:!text-red-400"
            >
              <Trash2 className="mr-1 inline h-3 w-3" aria-hidden />
              Delete selected
            </button>
          </div>
        </div>
      ) : null}

      <ul ref={listRef} className="divide-y divide-black/[0.06] dark:divide-white/10">
        {events.map((event) => {
          const kind = KINDS[event.kind] ?? KINDS.password;
          const Icon = kind.icon;
          const isSelected = selected.has(event.id);
          return (
            <li
              key={event.id}
              className={clsx(
                "flex items-start gap-3 py-2.5",
                onDelete && "select-none [-webkit-touch-callout:none] sm:select-text",
                selecting && "cursor-pointer",
                isSelected && "-mx-1 rounded-lg bg-meta-50 px-1 dark:bg-meta-500/10",
                menu?.id === event.id && "-mx-1 rounded-lg bg-black/[0.04] px-1 dark:bg-white/[0.05]",
              )}
              onContextMenu={
                onDelete
                  ? (e) => {
                      e.preventDefault();
                      if (longPressed.current) return; // the long-press already opened it
                      openMenu(event.id, e.clientX, e.clientY);
                    }
                  : undefined
              }
              onTouchStart={
                onDelete
                  ? (e) => {
                      const t = e.touches[0];
                      longPressed.current = false;
                      pressStart.current = { x: t.clientX, y: t.clientY };
                      pressTimer.current = window.setTimeout(() => {
                        longPressed.current = true;
                        const at = pressStart.current ?? { x: t.clientX, y: t.clientY };
                        openMenu(event.id, at.x, at.y);
                        pressTimer.current = null;
                      }, LONG_PRESS_MS);
                    }
                  : undefined
              }
              onTouchMove={
                onDelete
                  ? (e) => {
                      const t = e.touches[0];
                      const start = pressStart.current;
                      if (start && Math.hypot(t.clientX - start.x, t.clientY - start.y) > 10) cancelPress();
                    }
                  : undefined
              }
              onTouchEnd={
                onDelete
                  ? (e) => {
                      cancelPress();
                      if (longPressed.current) e.preventDefault(); // no click after a long press
                    }
                  : undefined
              }
              onTouchCancel={onDelete ? cancelPress : undefined}
              onClickCapture={(e) => {
                if (longPressed.current) {
                  longPressed.current = false;
                  e.preventDefault();
                  e.stopPropagation();
                  return;
                }
                if (selecting) {
                  e.preventDefault();
                  e.stopPropagation();
                  toggle(event.id);
                }
              }}
            >
              {selecting ? (
                <input
                  type="checkbox"
                  checked={isSelected}
                  readOnly
                  tabIndex={-1}
                  aria-label={`Select ${event.email}: ${event.detail}`}
                  className="mt-2 h-4 w-4 shrink-0 accent-meta-600"
                />
              ) : null}
              <span className={`mt-0.5 grid h-7 w-7 shrink-0 place-items-center rounded-lg ${kind.tone}`}>
                <Icon className="h-3.5 w-3.5" aria-hidden />
              </span>
              <div className="min-w-0 flex-1">
                {hideEmail ? (
                  event.source === "meta" ? <MetaBadge /> : null
                ) : (
                  <div className="flex min-w-0 items-center gap-1.5">
                    {onSelectUser ? (
                      <button
                        type="button"
                        onClick={() => onSelectUser(event.user_id)}
                        className="block min-w-0 max-w-full truncate text-left text-xs font-semibold text-black dark:text-slate-100 hover:text-meta-600 dark:hover:text-meta-300"
                      >
                        {event.email}
                      </button>
                    ) : (
                      <p className="min-w-0 truncate text-xs font-semibold text-black dark:text-slate-100">{event.email}</p>
                    )}
                    {event.source === "meta" ? <MetaBadge /> : null}
                  </div>
                )}
                <p className="text-xs leading-relaxed text-ink-muted dark:text-slate-300 [overflow-wrap:anywhere]">
                  {event.detail.replace(/^\[[^\]]*\]\s*/, "")}
                </p>
              </div>
              <time
                className="shrink-0 whitespace-nowrap text-[11px] text-ink-faint dark:text-slate-500"
                dateTime={event.created_at}
                title={new Date(event.created_at).toLocaleString()}
              >
                {timeAgo(event.created_at)}
              </time>
            </li>
          );
        })}
      </ul>

      {mounted && menu
        ? createPortal(
            <div
              role="menu"
              aria-label="Activity entry"
              className={clsx(
                theme,
                "fixed z-[60] overflow-hidden rounded-xl border border-black/10 !bg-white py-1 shadow-xl ![background-image:none] dark:border-white/10 dark:!bg-slate-900",
              )}
              style={{ left: menu.x, top: menu.y, width: MENU_W }}
              onPointerDown={(e) => e.stopPropagation()}
            >
              <button
                type="button"
                role="menuitem"
                className="flex w-full items-center gap-2 px-3 py-2 text-left text-sm text-red-600 hover:bg-red-50 dark:text-red-400 dark:hover:bg-red-500/10"
                onClick={() => {
                  setConfirmIds([menu.id]);
                  setMenu(null);
                }}
              >
                <Trash2 className="h-4 w-4" aria-hidden />
                Delete
              </button>
              <button
                type="button"
                role="menuitem"
                className="flex w-full items-center gap-2 px-3 py-2 text-left text-sm text-black hover:bg-black/[0.04] dark:text-slate-100 dark:hover:bg-white/[0.06]"
                onClick={() => {
                  setSelecting(true);
                  setSelected((prev) => new Set(prev).add(menu.id));
                  setMenu(null);
                }}
              >
                <CheckSquare className="h-4 w-4" aria-hidden />
                Select multiple
              </button>
            </div>,
            document.body,
          )
        : null}

      {mounted && confirmIds
        ? createPortal(
            <div className={clsx(theme, "fixed inset-0 z-[70] grid place-items-center p-4 !bg-transparent ![background-image:none]")} role="dialog" aria-modal="true" aria-label="Delete activity">
              <button
                type="button"
                className="absolute inset-0 bg-black/30 backdrop-blur-[2px]"
                aria-label="Close"
                onClick={() => !busy && setConfirmIds(null)}
              />
              <NeonCard padding="lg" radius="xl" className="relative w-full max-w-sm">
                <h2 className="text-base font-semibold text-black dark:text-slate-100">
                  {confirmIds.length === 1 ? "Delete this entry?" : `Delete ${confirmIds.length} entries?`}
                </h2>
                <p className="mt-2 text-sm text-ink-muted dark:text-slate-300">
                  They are removed from the activity history for good. Tokens, payments and batches stay as they are.
                </p>
                {error ? <p className="mt-2 text-sm text-red-600 dark:text-red-400">{error}</p> : null}
                <div className="mt-5 flex justify-end gap-2">
                  <button type="button" className="btn-ghost" disabled={busy} onClick={() => setConfirmIds(null)}>
                    Cancel
                  </button>
                  <button
                    type="button"
                    autoFocus
                    disabled={busy}
                    onClick={runDelete}
                    className="btn-primary !bg-red-600 hover:!bg-red-700"
                  >
                    {busy ? "Deleting…" : "Delete"}
                  </button>
                </div>
              </NeonCard>
            </div>,
            document.body,
          )
        : null}
    </>
  );
}

export default ActivityFeed;
