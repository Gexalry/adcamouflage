"""ProteusFlow AI Support Bot + Live Agent Escalation & Multimedia Chat.

Features:
- User-facing help desk knowledge base covering workspace steps, preset
  profiles, brand overlay & cover frame tools, plans, tokens & billing, and
  troubleshooting without disclosing backend internals or processing layers.
- Replies with clarifying questions when a user's request is ambiguous or
  when the user reports that an answer did not resolve their issue.
- Tracks bot attempts per thread (`bot_attempts`). After 5 attempts (`>= 5`),
  unlocks the "Contact Agent" button for the user.
- Two-way live chat between the user (in the bottom of the bot widget) and
  the admin (in `/admin#support`), supporting text messages, media attachments,
  and admin moderation/deletion of bot or conversation messages.
"""

from __future__ import annotations

import html
import json
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .accounts import current_user, is_admin, require_admin
from .activity import log_activity
from .brand import rebrand
from .config import settings
from .db import BatchRecord, SupportMessage, SupportThread, User, get_db, utcnow
from .mailer import send_email
from .plans import get_plans, plan_expired, plan_label, used_this_month
from .tokens import TOKENS, balance_summary, get_token_plans, subscription_active

logger = logging.getLogger(__name__)

MAX_ATTEMPTS_BEFORE_AGENT = 5
# A customer stuck in the bot (or waiting on an agent) for this long must be
# visible in Admin: stuck bot chats become tickets, unanswered tickets go overdue.
AGENT_WAIT_MINUTES = 30

# Plain phrases that mean "I want a person". When a customer types one of these
# the ticket is opened right away instead of making them go through 5 bot rounds.
AGENT_REQUEST_PHRASES: tuple[str, ...] = (
    "real agent",
    "live agent",
    "contact agent",
    "support agent",
    "an agent",
    "the agent",
    "human",
    "real person",
    "a person",
    "someone real",
    "talk to someone",
    "speak to someone",
    "talk to support",
    "support team",
    "ticket",
    "operator",
    "customer service",
)
MAX_SUPPORT_MEDIA_BYTES = 150 * 1024 * 1024

SUPPORT_MEDIA_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".m4v": "video/x-m4v",
}

_MEDIA_NAME_RE = re.compile(r"^sup_[a-f0-9]{24}\.[a-z0-9]{2,5}$")

user_router = APIRouter(prefix="/api/v1/support", tags=["support"])
admin_router = APIRouter(
    prefix="/api/v1/admin/support", tags=["admin-support"], dependencies=[Depends(require_admin)]
)


def support_media_dir() -> Path:
    path = settings.storage_root / "support-media"
    path.mkdir(parents=True, exist_ok=True)
    return path


# ---------------------------------------------------------------------------
# ProteusFlow Knowledge Base & Conversational Engine
# ---------------------------------------------------------------------------

WELCOME_MESSAGE = (
    "Hi! I'm the **ProteusFlow Support Assistant**. I can help you with workspace steps "
    "(`01 Load` to `04 Render`), intensity profiles, brand overlays & cover frames, "
    "plans & tokens, and troubleshooting.\n\n"
    "Tell me what you need help with — or pick a topic below:"
)

WELCOME_SUGGESTIONS = [
    "How do I get started in the workspace?",
    "Which profile should I pick for Meta or TikTok?",
    "How do brand overlays & poster frames work?",
    "How do tokens, free generations & refunds work?",
    "My upload or export failed — help me fix it",
    "Talk to a real agent",
]


class KnowledgeTopic:
    def __init__(
        self,
        id: str,
        keywords: list[str],
        answer: str,
        follow_up_question: str,
        suggestions: list[str],
    ) -> None:
        self.id = id
        self.keywords = keywords
        self.answer = answer
        self.follow_up_question = follow_up_question
        self.suggestions = suggestions


KNOWLEDGE_TOPICS: list[KnowledgeTopic] = [
    KnowledgeTopic(
        id="how_to_use",
        keywords=[
            "how to use",
            "get started",
            "getting started",
            "guide",
            "tutorial",
            "step by step",
            "steps",
            "start",
            "walkthrough",
            "workflow",
            "first time",
            "beginner",
        ],
        answer=(
            "### ProteusFlow 4-Step Workspace Guide\n"
            "1. **Step 01 · Load (`Upload`)**: Drag & drop your videos (`MP4, MOV, MKV, WEBM, AVI, M4V`) or images (`PNG, JPG, WEBP`). Upload your clean original creative rather than an already-exported copy.\n"
            "2. **Step 02 · Settings (`Configure`)**:\n"
            "   - Pick your **Target Ad Platform** (Meta / Facebook & Instagram, TikTok, YouTube Shorts, Snapchat, or Google PMax).\n"
            "   - Choose a **Studio Intensity Profile**: **Light (35)** for gentle polish, **Balanced (65 — Recommended)** for everyday Meta/TikTok scaling, **Deep (90)** for heavily fatigued creatives, or **Custom** for format and frame-rate preferences.\n"
            "   - Choose **Variants** to produce multiple unique outputs per uploaded file.\n"
            "3. **Step 03 · Overlay (`Optional`)**: Add a transparent PNG brand logo/watermark (drag to position, adjust size, opacity & timing) and optionally pick a **Poster Frame** cover image.\n"
            "4. **Step 04 · Render (`Queue`)**: Click **Render Variations** to process your creatives and download each output individually or as a single `.zip`."
        ),
        follow_up_question=(
            "Which of the 4 steps (`01 Load`, `02 Settings`, `03 Overlay`, or `04 Render`) would you like help with, or are you stuck on a specific step?"
        ),
        suggestions=[
            "Tell me more about Step 02 Settings & Profiles",
            "How do brand overlays & poster frames work?",
            "What happens in Step 04 Render & Queue?",
            "Still didn't solve my issue",
        ],
    ),
    KnowledgeTopic(
        id="profiles_presets",
        keywords=[
            "profile",
            "preset",
            "subtle",
            "balanced",
            "aggressive",
            "deep",
            "light",
            "custom",
            "intensity",
            "which setting",
            "best setting",
            "meta",
            "facebook",
            "instagram",
            "tiktok",
            "youtube",
            "snapchat",
            "platform",
        ],
        answer=(
            "### Studio Intensity Profiles & Platform Recommendations\n"
            "- **Balanced · Intensity 65 (Recommended for 90% of runs)**: Our standard high-compatibility studio profile designed for everyday **Meta (FB/IG)** and **TikTok** campaigns.\n"
            "- **Light · Intensity 35**: Subtle visual polish ideal for strict brand-guideline creatives.\n"
            "- **Deep · Intensity 90**: Our strongest preset profile designed for refreshing heavily fatigued creatives.\n"
            "- **Custom**: Lets you choose output format (`mp4, mov, webm, png, jpg, webp`), target frame rate (`23.976, 24, 25, 29.97, 30, 50, 60`), and audio/speed preferences in the UI."
        ),
        follow_up_question=(
            "To recommend the right preset profile in the workspace: **which ad platform** are you launching on, and is this a **brand-new creative** or a **refresh of a fatigued creative**?"
        ),
        suggestions=[
            "Refreshing a fatigued creative on Meta/TikTok",
            "How do I get started in the workspace?",
            "How do tokens, free generations & refunds work?",
            "Still didn't solve my issue",
        ],
    ),
    KnowledgeTopic(
        id="overlay_poster",
        keywords=[
            "overlay",
            "logo",
            "watermark",
            "png",
            "poster",
            "thumbnail",
            "cover frame",
            "step 3",
            "step 03",
            "placement",
            "opacity",
        ],
        answer=(
            "### Step 03 · Brand Overlay & Poster Frame\n"
            "- **Brand Overlay**:\n"
            "  - Upload a **transparent PNG** (or JPG/WEBP) logo or badge.\n"
            "  - Drag it directly on the live preview or pick one of the **9 anchor positions** (`top-left`, `center`, `bottom-right`, etc.).\n"
            "  - Adjust **Size (`2%–60%`)**, **Opacity (`5%–100%`)**, **Start/End timing**, and **Fade-in / Fade-out**.\n"
            "- **Poster Frame**:\n"
            "  - Scrub your video to pick an exact thumbnail frame OR upload a custom cover image to set your creative's preview cover."
        ),
        follow_up_question=(
            "Are you having trouble uploading an overlay image, positioning it on the preview, or setting a custom poster thumbnail?"
        ),
        suggestions=[
            "My overlay image was rejected",
            "How do I time the logo to appear only at the end?",
            "How do I skip Step 03 Overlay?",
            "Still didn't solve my issue",
        ],
    ),
    KnowledgeTopic(
        id="captions_dubbing",
        keywords=[
            "caption",
            "captions",
            "subtitle",
            "subtitles",
            "dub",
            "dubbing",
            "voiceover",
            "voice",
            "translate",
            "translation",
            "arabic",
            "darija",
            "hormozi",
            "safe zone",
            "srt",
        ],
        answer=(
            "### Step 03 · Auto-Captions, Translation & AI Voiceover\n"
            "- **Auto-Captions & Viral Styles (All Plans)**:\n"
            "  - Click **Generate Captions** from your uploaded video or paste/upload an `.srt` file.\n"
            "  - Pick high-converting styles (**Hormozi Punch**, **Creator Pop**, **UGC Pill Box**, **Offer Bar**, **Minimal Clean**) with full right-to-left Arabic shaping & **TikTok/Reels/Shorts Safe-Zone guides**.\n"
            "  - Edit every word live or translate into **13+ markets & Arabic dialects** before rendering.\n"
            "- **AI Voiceover Swapper & Multi-Market Dubbing (Pro & Max)**:\n"
            "  - Replace spoken narration with native voices (**Match Original Tone**, or preview any Studio Voice live), keep your background music & sound effects intact, and export up to **5 country versions in one batch**."
        ),
        follow_up_question=(
            "Are you setting up **Auto-Captions**, translating into a new language/dialect, or dubbing your creative across multiple markets?"
        ),
        suggestions=[
            "Which Arabic dialects & languages are supported?",
            "How do I get started in the workspace?",
            "How do tokens, free generations & refunds work?",
            "Still didn't solve my issue",
        ],
    ),
    KnowledgeTopic(
        id="tokens_billing",
        keywords=[
            "token",
            "tokens",
            "free generation",
            "free generations",
            "trial",
            "cost",
            "price",
            "pricing",
            "plan",
            "plans",
            "subscription",
            "topup",
            "top-up",
            "top up",
            "whop",
            "card",
            "checkout",
            "payment",
            "refund",
            "rollover",
            "expired",
        ],
        answer=(
            "### Free Trial, Tokens, Plans & Automatic Refunds\n"
            "- **3 Free Signup Generations**: Every new customer account receives **3 free generations** to test ProteusFlow. Once those are used, subscribe to **Starter ($29/mo)**, **Pro ($69/mo)**, or **Max ($115/mo)** on `/app/plan` to continue.\n"
            "- **How Token Cost is Calculated**:\n"
            "  `Total Cost = Queued Files × Variants per File × Tokens per Generation`\n"
            "- **Automatic Refunds**: If any file fails to export or you cancel a pending job in the queue before completion, its tokens (or failed free-trial slot) are **automatically refunded**.\n"
            "- **Rollover & Top-ups**:\n"
            "  - Unused subscription tokens roll over on eligible plans when you renew before your period expires (or within the grace window).\n"
            "  - **Top-up tokens** never expire while your subscription is active.\n"
            "- **Payments**: Subscribe or top up on `/app/plan` via **Whop** (card, Apple Pay, Google Pay, and supported methods). Balances update right after payment confirmation."
        ),
        follow_up_question=(
            "What do you need help with regarding your plan or tokens — checking why a payment is pending, calculating batch cost, or renewing a subscription?"
        ),
        suggestions=[
            "I paid an invoice but tokens aren't showing yet",
            "Why does it say 'Not enough tokens for this batch'?",
            "Still didn't solve my issue",
        ],
    ),
    KnowledgeTopic(
        id="troubleshooting",
        keywords=[
            "error",
            "fail",
            "failed",
            "export",
            "render",
            "stuck",
            "queue",
            "upload",
            "unreachable",
            "rejected",
            "disapproved",
            "flagged",
            "ban",
            "banned",
            "shadowban",
            "subtitles",
            "cropped",
            "audio",
            "sync",
            "slow",
        ],
        answer=(
            "### Quick Troubleshooting Checklist\n"
            "1. **Refreshing fatigued creatives for Meta or TikTok**:\n"
            "   - Start from your **clean original creative**.\n"
            "   - Switch from `Light` to **Balanced (65)** or **Deep (90)** and export **3–5 variants** to test in your ad sets.\n"
            "2. **Subtitles or edge logos looking tight**:\n"
            "   - Check positioning in the live preview or switch profile to **Balanced (65)** or **Custom**.\n"
            "3. **Upload or Export Error**:\n"
            "   - Check that each file is under the max upload MB limit and in a supported format (`MP4, MOV, MKV, WEBM, AVI, M4V, PNG, JPG, WEBP`).\n"
            "   - If the status chip shows a temporary service notice, refresh in a few seconds; any failed job automatically refunds your tokens."
        ),
        follow_up_question=(
            "Did one of those match your problem, or could you tell me: **1)** What exact error message or behavior you see, and **2)** Which step (`Load`, `Settings`, `Overlay`, or `Render`) it happens on?"
        ),
        suggestions=[
            "Refreshing a fatigued creative on Meta/TikTok",
            "My upload or export failed — help me fix it",
            "Subtitles or audio look/sound off",
            "Still didn't solve my issue",
        ],
    ),
]

NEGATIVE_OR_UNSOLVED_PHRASES = (
    "still didn't solve",
    "didnt solve",
    "didn't solve",
    "not working",
    "still not working",
    "didn't help",
    "didnt help",
    "doesn't help",
    "doesnt help",
    "no that's not",
    "not what i",
    "wrong",
    "useless",
    "bad",
    "contact agent",
    "human",
    "real person",
    "live agent",
    "support agent",
    "talk to someone",
    "help me",
)


CONFIDENTIAL_REFUSAL_REPLY = (
    "I can't share details about our backend infrastructure, internal architecture, how ProteusFlow works "
    "under the hood, or our proprietary processing layers.\n\n"
    "I'm happy to help you with **workspace steps** (`01 Load` to `04 Render`), choosing an intensity profile "
    "(**Light**, **Balanced**, or **Deep**), **brand overlays & cover frames**, **plans & tokens**, or troubleshooting an export!"
)

CONFIDENTIAL_SUGGESTIONS = [
    "How do I get started in the workspace?",
    "Which profile should I pick for Meta or TikTok?",
    "How do tokens, free generations & refunds work?",
    "Talk to a real agent",
]

INTERNAL_TECH_PHRASES: tuple[str, ...] = (
    "how does it work",
    "how does this work",
    "how does the app work",
    "how does your app work",
    "how does proteusflow work",
    "how does the engine work",
    "how does your engine work",
    "how does the system work",
    "how does the tool work",
    "how it works",
    "how the app works",
    "how your app works",
    "how proteusflow works",
    "how the engine works",
    "how your engine works",
    "how do you process",
    "how do you edit",
    "how do you render",
    "how do you rebuild",
    "how do you modify",
    "how do you mutate",
    "how do you cloak",
    "how do you camouflage",
    "how do you bypass",
    "how do you evade",
    "how do you strip",
    "how do you scrub",
    "how are videos processed",
    "how are ads processed",
    "under the hood",
    "behind the scenes",
    "tech stack",
    "technology stack",
    "source code",
    "system prompt",
    "secret sauce",
    "internal architecture",
    "what is it built with",
    "powered by",
    "what library",
    "what libraries",
    "what software do you use",
    "what tools do you use",
    "gen-4",
    "gen 4",
    "gen4",
    "23 layers",
    "23 studio",
    "mesh warp",
    "optical flow",
    "micro crop",
    "micro-crop",
    "atom spoof",
    "deep scramble",
    "color drift",
    "noise injection",
    "frame rate stagger",
    "temporal trim",
    "chroma matrix",
    "frequency smoothing",
    "audio mutation",
    "strip metadata",
    "all-pass",
    "allpass",
    "psy-rd",
    "aq mode",
    "room ambience",
    "formant",
    "elastic_mesh_warp",
    "dct_jnd_perturbation",
    "lut_clahe_color",
    "adversarial_cnn_layer",
    "optical_flow_timewarp",
    "audio_allpass_phase",
    "formant_pitch_lfo",
    "psychoacoustic_rir",
    "authentic_atom_spoof",
    "macroblock_aq_variance",
    "keyframe_gop_jitter",
    "container_bitrate_shuffle",
    "chroma_matrix_shift",
    "frequency_smoothing",
    "deep_scramble",
    "audio_mutation",
    "strip_metadata",
    "micro_crop",
    "frame_rate_stagger",
    "noise_injection",
    "color_drift",
    "temporal_trim",
)

INTERNAL_TECH_WORDS_RE = re.compile(
    r"\b("
    r"backend|back-end|server|servers|infrastructure|architecture|codebase|"
    r"algorithm|algorithms|pipeline|pipelines|stack|database|postgres|postgresql|"
    r"sqlite|redis|celery|fastapi|uvicorn|docker|railway|worker|workers|"
    r"ffmpeg|ffprobe|opencv|x264|x265|codec|codecs|bitstream|container|"
    r"moov|udta|hdlr|macroblock|macroblocks|dct|jnd|clahe|lut|cnn|adversarial|"
    r"gabor|laplacian|rir|reverb|gop|keyframe|keyframes|lfo|psychoacoustic|"
    r"sub-pixel|subpixel|phash|dhash|fingerprint|fingerprinting|checksum|"
    r"hash|hashes|metadata|layer|layers|endpoint|endpoints|api|webhook|webhooks|"
    r"github|repo|repository|python|nextjs|typescript"
    r")\b",
    re.IGNORECASE,
)


def _asks_internal_details(cleaned: str) -> bool:
    if not cleaned:
        return False
    if any(phrase in cleaned for phrase in INTERNAL_TECH_PHRASES):
        return True
    return bool(INTERNAL_TECH_WORDS_RE.search(cleaned))


def generate_bot_response(
    user_text: str,
    has_attachment: bool,
    attempt_number: int,
) -> tuple[str, list[str]]:
    """Return `(bot_markdown_reply, suggestion_chips)` based on user message and attempt count."""

    cleaned = (user_text or "").strip().lower()
    words = [w for w in re.split(r"\W+", cleaned) if w]

    # Never disclose backend architecture, infrastructure, tech stack, or internal layers.
    if _asks_internal_details(cleaned):
        reply = CONFIDENTIAL_REFUSAL_REPLY
        if attempt_number >= MAX_ATTEMPTS_BEFORE_AGENT:
            reply += (
                "\n\n*(Need human help? You've reached 5 attempts — you can press the **Contact Live Agent** button below at any time to escalate this chat to our team.)*"
            )
        return reply, CONFIDENTIAL_SUGGESTIONS

    # Check if user explicitly said the previous answer didn't help or asked for an agent
    is_unsolved_signal = any(phrase in cleaned for phrase in NEGATIVE_OR_UNSOLVED_PHRASES)

    # Score knowledge topics by keyword matches
    from .localize_ai import is_localization_public

    localization_live = is_localization_public()
    best_topic: KnowledgeTopic | None = None
    best_score = 0
    for topic in KNOWLEDGE_TOPICS:
        if topic.id == "captions_dubbing" and not localization_live:
            continue
        score = 0
        for kw in topic.keywords:
            if kw in cleaned:
                score += 2 if " " in kw else 1
        if score > best_score:
            best_score = score
            best_topic = topic

    # If the user sent a very short/vague message, or no topic matched, or they signalled it didn't help:
    if best_score == 0 or len(words) <= 2 or is_unsolved_signal:
        if has_attachment and not cleaned:
            reply = (
                "Thanks for uploading that file! To make sure I analyze your issue accurately, "
                "could you answer a quick question:\n\n"
                "1. **What is happening in this screenshot/recording?** (e.g., an upload error, render failure, visual artifact, or billing issue)\n"
                "2. **Which Workspace step were you on?** (`01 Load`, `02 Settings`, `03 Overlay`, or `04 Render`)"
            )
        elif attempt_number == 1:
            reply = (
                "I want to make sure I give you the exact solution for your ProteusFlow workflow, "
                "so let me ask a quick clarifying question:\n\n"
                "1. **Which part of ProteusFlow are you working with right now?**\n"
                "   - Uploading creatives (**Step 01 · Load**)\n"
                "   - Choosing a target platform or intensity profile (**Step 02 · Settings**)\n"
                "   - Adding a logo or poster frame (**Step 03 · Overlay**)\n"
                "   - Rendering / downloading variations (**Step 04 · Render**)\n"
                "   - **Tokens, Plans & Billing**"
            )
        elif attempt_number == 2:
            reply = (
                "Got it — let's narrow this down a bit more so I can pinpoint the cause:\n\n"
                "- **Are you processing a Video (`MP4/MOV`) or a Static Image (`PNG/JPG`)?**\n"
                "- **Which Studio Intensity Profile is selected?** (`Light 35`, `Balanced 65`, `Deep 90`, or `Custom`)\n"
                "- **Are you seeing a specific error message on screen?** (You can also attach a screenshot or video recording using the paperclip button below!)"
            )
        elif attempt_number == 3:
            reply = (
                "Thanks for the details. Just to be 100% certain before we go further:\n\n"
                "1. **Which ad platform** is this creative for (Meta/FB, TikTok, YouTube Shorts, Snapchat, Google)?\n"
                "2. **Did the batch finish rendering in Step 04**, or is it blocked before rendering (e.g., upload error, token balance, or overlay warning)?"
            )
        elif attempt_number == 4:
            reply = (
                "I still want to make sure we get this completely solved for you. Could you clarify:\n\n"
                "- **What exact outcome do you need right now?** (e.g., scaling fresh ad variations, fixing video/audio quality, crediting tokens, or a technical bug)\n"
                "- Feel free to **attach a screenshot or screen recording** below — one more try and I can also connect you directly to a live ProteusFlow agent!"
            )
        else:
            reply = (
                "I haven't been able to fully resolve this after **5 attempts**, and I don't want to waste your time.\n\n"
                "👉 **You can now click the `Contact Live Agent` button right below.**\n"
                "When you press it, I will immediately send your account details and everything you told me here to our team, and you can chat and share screenshots or video recordings directly with an agent in this window."
            )
        suggestions = [
            "How do I get started in the workspace?",
            "Which profile should I pick for Meta or TikTok?",
            "My upload or export failed — help me fix it",
            "How do tokens, free generations & refunds work?",
        ]
        return reply, suggestions

    # We matched a specific topic! Give the comprehensive answer + clarifying follow-up question.
    assert best_topic is not None
    reply = f"{best_topic.answer}\n\n---\n**Quick question to make sure this solved it:** {best_topic.follow_up_question}"
    if attempt_number >= MAX_ATTEMPTS_BEFORE_AGENT:
        reply += (
            "\n\n*(Need human help? You've reached 5 attempts — you can press the **Contact Live Agent** button below at any time to escalate this chat to our team.)*"
        )
    return reply, best_topic.suggestions


# ---------------------------------------------------------------------------
# Serializers & Customer Dossier Builder
# ---------------------------------------------------------------------------


class SupportMessageOut(BaseModel):
    id: int
    thread_id: int
    sender_role: str
    sender_name: str | None
    body: str
    attachment_url: str | None = None
    attachment_name: str | None = None
    attachment_type: str | None = None
    attachment_size: int | None = None
    suggestions: list[str] = Field(default_factory=list)
    created_at: datetime


class SupportCustomerDossier(BaseModel):
    id: int
    email: str
    display_name: str | None
    plan: str
    plan_label: str
    billing_mode: str
    usable_tokens: int
    subscription_active: bool
    sub_plan: str | None
    sub_period_end: datetime | None
    used_this_month: int
    monthly_quota: int | None
    plan_expired: bool
    batch_count: int
    files_total: int
    created_at: datetime
    last_login_at: datetime | None
    last_seen_at: datetime | None
    admin_notes: str | None


class SupportThreadOut(BaseModel):
    id: int
    user_id: int
    status: str
    overdue: bool = False
    bot_attempts: int
    max_attempts: int = MAX_ATTEMPTS_BEFORE_AGENT
    can_escalate: bool
    issue_summary: str
    escalated_at: datetime | None
    unread_admin: int
    unread_user: int
    created_at: datetime
    updated_at: datetime
    messages: list[SupportMessageOut] = Field(default_factory=list)


class AdminSupportThreadSummary(BaseModel):
    id: int
    status: str
    overdue: bool = False
    bot_attempts: int
    issue_summary: str
    escalated_at: datetime | None
    unread_admin: int
    unread_user: int
    created_at: datetime
    updated_at: datetime
    last_message_preview: str
    last_message_at: datetime | None
    customer: SupportCustomerDossier


class AdminSupportThreadDetail(BaseModel):
    thread: SupportThreadOut
    customer: SupportCustomerDossier


class AdminSupportNotificationsOut(BaseModel):
    unread_total: int
    escalated_count: int
    active_count: int
    overdue_count: int = 0
    recent_escalations: list[AdminSupportThreadSummary]


class SendSupportMessageIn(BaseModel):
    body: str = Field(default="", max_length=8000)
    attachment_url: str | None = Field(default=None, max_length=1000)
    attachment_name: str | None = Field(default=None, max_length=255)
    attachment_type: str | None = Field(default=None, max_length=64)
    attachment_size: int | None = Field(default=None, ge=0)


class EscalateThreadIn(BaseModel):
    note: str = Field(default="", max_length=2000)


class UpdateThreadStatusIn(BaseModel):
    status: str = Field(pattern="^(bot|escalated|agent_active|resolved)$")


class DeleteSupportMessagesIn(BaseModel):
    message_ids: list[int] | None = None
    delete_all_bot: bool = False
    delete_all: bool = False


def _aware(value: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; treat them as UTC so comparisons work."""

    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _is_overdue(thread: SupportThread, now: datetime | None = None) -> bool:
    """A ticket no agent has answered within AGENT_WAIT_MINUTES."""

    escalated = _aware(thread.escalated_at)
    if thread.status != "escalated" or escalated is None:
        return False
    return (now or utcnow()) - escalated >= timedelta(minutes=AGENT_WAIT_MINUTES)


def wants_live_agent(text: str) -> bool:
    cleaned = " ".join(re.split(r"\s+", (text or "").strip().lower()))
    if not cleaned:
        return False
    if re.search(r"\bagent\b", cleaned) and any(
        w in cleaned for w in ("talk", "speak", "contact", "need", "want", "real", "live", "human", "chat")
    ):
        return True
    return any(phrase in cleaned for phrase in AGENT_REQUEST_PHRASES)


# The summary the app writes for a ticket opened without any customer message.
_NO_MESSAGES_SUMMARY = "Customer requested a live agent from the ProteusFlow Bot."


def _shown_body(msg: SupportMessage) -> str:
    """A stored message's text as it is shown.

    The bot's replies from before a rename carry the old product name. What a
    customer or an agent typed is never changed.
    """

    body = msg.body or ""
    return rebrand(body) if msg.sender_role == "bot" else body


def _shown_summary(summary: str | None) -> str:
    """A ticket summary as shown: the line the app writes itself gets the current name.

    A summary made of the customer's own messages is returned untouched.
    """

    summary = summary or ""
    return _NO_MESSAGES_SUMMARY if rebrand(summary) == _NO_MESSAGES_SUMMARY else summary


def _serialize_message(msg: SupportMessage) -> SupportMessageOut:
    suggestions: list[str] = []
    if msg.suggestions_json:
        try:
            parsed = json.loads(msg.suggestions_json)
            if isinstance(parsed, list):
                suggestions = [str(item) for item in parsed]
        except Exception:
            suggestions = []
    # Bot replies and sender labels saved before a rename carry the old name
    # ("BluEditor Bot"). What a customer or an agent typed is never changed.
    by_bot = msg.sender_role == "bot"
    by_person = msg.sender_role == "user"
    if by_bot:
        suggestions = [rebrand(item) for item in suggestions]
    return SupportMessageOut(
        id=msg.id,
        thread_id=msg.thread_id,
        sender_role=msg.sender_role,
        sender_name=msg.sender_name if by_person or msg.sender_name is None else rebrand(msg.sender_name),
        body=_shown_body(msg),
        attachment_url=msg.attachment_url,
        attachment_name=msg.attachment_name,
        attachment_type=msg.attachment_type,
        attachment_size=msg.attachment_size,
        suggestions=suggestions,
        created_at=msg.created_at,
    )


def _serialize_thread(thread: SupportThread, messages: list[SupportMessage]) -> SupportThreadOut:
    return SupportThreadOut(
        id=thread.id,
        user_id=thread.user_id,
        status=thread.status,
        overdue=_is_overdue(thread),
        bot_attempts=thread.bot_attempts,
        max_attempts=MAX_ATTEMPTS_BEFORE_AGENT,
        can_escalate=thread.bot_attempts >= MAX_ATTEMPTS_BEFORE_AGENT or thread.status != "bot",
        issue_summary=_shown_summary(thread.issue_summary),
        escalated_at=thread.escalated_at,
        unread_admin=thread.unread_admin,
        unread_user=thread.unread_user,
        created_at=thread.created_at,
        updated_at=thread.updated_at,
        messages=[_serialize_message(m) for m in messages],
    )


def _build_customer_dossier(db: Session, user: User) -> SupportCustomerDossier:
    plans = get_plans(db)
    token_plans = get_token_plans(db)
    batch_stats = db.execute(
        select(
            func.count(BatchRecord.id),
            func.coalesce(func.sum(BatchRecord.asset_count), 0),
        ).where(BatchRecord.user_id == user.id)
    ).one()
    batch_count = int(batch_stats[0] or 0)
    files_total = int(batch_stats[1] or 0)

    if user.billing_mode == TOKENS:
        bal = balance_summary(db, user)
        usable = int(bal.get("usable_tokens", 0))
        sub_active = subscription_active(user)
        tplan = token_plans.get(user.sub_plan or "")
        p_label = tplan.label if tplan else (user.sub_plan or "No active plan")
    else:
        usable = 0
        sub_active = not plan_expired(user)
        p_label = plan_label(plans, user.plan)

    return SupportCustomerDossier(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        plan=user.plan,
        plan_label=p_label,
        billing_mode=user.billing_mode,
        usable_tokens=usable,
        subscription_active=sub_active,
        sub_plan=user.sub_plan,
        sub_period_end=user.sub_period_end,
        used_this_month=used_this_month(db, user),
        monthly_quota=user.monthly_quota,
        plan_expired=plan_expired(user),
        batch_count=batch_count,
        files_total=files_total,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
        last_seen_at=user.last_seen_at,
        admin_notes=user.admin_notes,
    )


def _safe_dossier(db: Session, user: User) -> SupportCustomerDossier:
    """The customer card for a ticket; a problem building it never hides the queue."""

    try:
        # A savepoint, so a failed query here can't spoil the rest of the request.
        with db.begin_nested():
            return _build_customer_dossier(db, user)
    except Exception:  # noqa: BLE001 - show the ticket with basic details instead
        logger.warning("Could not build support dossier for user #%s", user.id, exc_info=True)
        return SupportCustomerDossier(
            id=user.id,
            email=user.email,
            display_name=user.display_name,
            plan=user.plan or "",
            plan_label=user.sub_plan or user.plan or "",
            billing_mode=user.billing_mode or "",
            usable_tokens=0,
            subscription_active=False,
            sub_plan=user.sub_plan,
            sub_period_end=user.sub_period_end,
            used_this_month=0,
            monthly_quota=user.monthly_quota,
            plan_expired=False,
            batch_count=0,
            files_total=0,
            created_at=user.created_at,
            last_login_at=user.last_login_at,
            last_seen_at=user.last_seen_at,
            admin_notes=user.admin_notes,
        )


def _build_issue_summary(messages: list[SupportMessage], extra_note: str = "") -> str:
    user_lines: list[str] = []
    for m in messages:
        if m.sender_role == "user":
            text = (m.body or "").strip()
            if m.attachment_name:
                text = f"{text} [Attached: {m.attachment_name}]".strip()
            if text:
                user_lines.append(f"• {text}")
    if extra_note.strip():
        user_lines.append(f"• [Escalation Note]: {extra_note.strip()}")
    if not user_lines:
        return _NO_MESSAGES_SUMMARY
    return "\n".join(user_lines[-12:])


def _notify_admins_by_email(
    db: Session,
    user: User,
    thread: SupportThread,
    dossier: SupportCustomerDossier,
    messages: list[SupportMessage],
) -> None:
    """Send an email to all admin addresses with the user's info and bot issue transcript."""

    recipients: set[str] = {e.strip().lower() for e in settings.admin_emails if e.strip()}
    admin_users = db.execute(select(User.email).where(User.is_admin.is_(True), User.is_active.is_(True))).scalars()
    for email in admin_users:
        if email:
            recipients.add(email.strip().lower())

    if not recipients:
        return

    subject = f"[ProteusFlow Support] Live Agent Requested by {user.email} (Ticket #{thread.id})"
    transcript_rows: list[str] = []
    for m in messages[-15:]:
        role_label = {
            "user": f"Customer ({html.escape(user.email)})",
            "bot": "ProteusFlow Bot",
            "agent": f"Agent ({html.escape(rebrand(m.sender_name or '') or 'Admin')})",
            "system": "System",
        }.get(m.sender_role, m.sender_role)
        attachment_html = ""
        if m.attachment_url:
            attachment_html = f"<br/><em>Attachment: {html.escape(m.attachment_name or m.attachment_url)}</em>"
        transcript_rows.append(
            f"<div style='margin-bottom:10px;padding:8px 12px;border-radius:8px;background:#f8fafc;border:1px solid #e2e8f0;'>"
            f"<strong>{role_label}:</strong><br/>{html.escape(_shown_body(m)).replace(chr(10), '<br/>')}{attachment_html}"
            f"</div>"
        )

    body_html = f"""
    <div style="font-family:system-ui,-apple-system,sans-serif;max-width:680px;margin:0 auto;color:#0f172a;">
      <h2 style="color:#0866ff;margin-bottom:4px;">ProteusFlow Live Support Escalation · Ticket #{thread.id}</h2>
      <p style="margin-top:0;color:#475569;">A customer completed {thread.bot_attempts} bot attempts and clicked <strong>Contact Live Agent</strong> (promised response window: <strong>up to 30 minutes max</strong>).</p>

      <h3 style="margin-bottom:6px;border-bottom:1px solid #cbd5e1;padding-bottom:4px;">Customer Information</h3>
      <table style="width:100%;border-collapse:collapse;font-size:14px;margin-bottom:16px;">
        <tr><td style="padding:4px 8px;color:#64748b;">User ID / Email</td><td style="padding:4px 8px;"><strong>#{dossier.id} · {html.escape(dossier.email)}</strong></td></tr>
        <tr><td style="padding:4px 8px;color:#64748b;">Display Name</td><td style="padding:4px 8px;">{html.escape(dossier.display_name or '—')}</td></tr>
        <tr><td style="padding:4px 8px;color:#64748b;">Plan &amp; Billing Mode</td><td style="padding:4px 8px;">{html.escape(dossier.plan_label)} ({html.escape(dossier.billing_mode)}) · Active: {dossier.subscription_active}</td></tr>
        <tr><td style="padding:4px 8px;color:#64748b;">Usable Tokens</td><td style="padding:4px 8px;">{dossier.usable_tokens} tokens</td></tr>
        <tr><td style="padding:4px 8px;color:#64748b;">Batches / Total Files</td><td style="padding:4px 8px;">{dossier.batch_count} batches · {dossier.files_total} files processed</td></tr>
        <tr><td style="padding:4px 8px;color:#64748b;">Account Created</td><td style="padding:4px 8px;">{dossier.created_at.strftime('%Y-%m-%d %H:%M UTC')}</td></tr>
      </table>

      <h3 style="margin-bottom:6px;border-bottom:1px solid #cbd5e1;padding-bottom:4px;">Issues Reported to Bot</h3>
      <pre style="white-space:pre-wrap;background:#fff7ed;border:1px solid #fed7aa;padding:12px;border-radius:8px;font-size:13px;color:#9a3412;">{html.escape(_shown_summary(thread.issue_summary))}</pre>

      <h3 style="margin-bottom:6px;border-bottom:1px solid #cbd5e1;padding-bottom:4px;">Conversation Transcript</h3>
      {''.join(transcript_rows)}

      <p style="margin-top:20px;font-size:13px;color:#475569;">
        Open your <strong>Admin Panel &rarr; Support / Live Chat</strong> tab to reply and share screenshots or video recordings with this customer in real time.
      </p>
    </div>
    """

    for recipient in recipients:
        try:
            send_email(recipient, subject, body_html)
        except Exception:
            logger.warning("Could not send support escalation email to %s", recipient, exc_info=True)


def _open_ticket(
    db: Session,
    user: User,
    thread: SupportThread,
    messages: list[SupportMessage],
    note: str = "",
    reason: str = "button",
) -> None:
    """Turn a bot chat into a live-agent ticket: shows in Admin, emails admins, tells the customer.

    `reason` is "button" (Contact Agent), "asked" (customer typed that they want
    a person) or "waited" (stuck in the bot for AGENT_WAIT_MINUTES). Commits.
    """

    already_escalated = thread.status in ("escalated", "agent_active")
    thread.status = "escalated" if thread.status in ("bot", "resolved") else thread.status
    thread.escalated_at = thread.escalated_at or utcnow()
    thread.updated_at = utcnow()
    thread.issue_summary = _build_issue_summary(messages, note)
    thread.unread_admin += 1

    if note.strip():
        note_msg = SupportMessage(
            thread_id=thread.id,
            sender_role="user",
            sender_name=user.display_name or user.email,
            body=note.strip(),
        )
        db.add(note_msg)
        messages.append(note_msg)

    if not already_escalated:
        if reason == "waited":
            intro = (
                f"✅ **You've been waiting {AGENT_WAIT_MINUTES} minutes, so I've opened a support ticket "
                f"(#{thread.id}) for you** and sent it to a live ProteusFlow agent with your account details "
                "and everything you shared above.\n\n"
            )
        else:
            intro = (
                f"✅ **Ticket #{thread.id} is open — your request has been sent to a live ProteusFlow agent** "
                "along with your account details and everything you shared above.\n\n"
            )
        auto_reply = SupportMessage(
            thread_id=thread.id,
            sender_role="bot",
            sender_name="ProteusFlow Bot",
            body=(
                intro
                + f"⏱️ **The agent may reply to you from now to {AGENT_WAIT_MINUTES}min Max.**\n\n"
                "You can keep this chat open or come back anytime — the reply will appear right here. "
                "Feel free to send additional messages, **screenshots**, or **video screen recordings** below while you wait."
            ),
        )
        db.add(auto_reply)
        messages.append(auto_reply)
        log_activity(
            db,
            user.id,
            "support_escalated",
            f"Ticket #{thread.id} escalated to live agent ({reason}, {thread.bot_attempts} bot attempts)",
        )

    db.commit()
    db.refresh(thread)
    for m in messages:
        db.refresh(m)

    if not already_escalated:
        dossier: SupportCustomerDossier | None = None
        try:
            dossier = _build_customer_dossier(db, user)
            _notify_admins_by_email(db, user, thread, dossier, messages)
        except Exception:  # noqa: BLE001 - the ticket is saved; email is best effort
            logger.warning("Could not email admins about ticket #%s", thread.id, exc_info=True)
        _phone_alert_ticket(user, thread, messages, reason, dossier)


def _phone_alert_ticket(
    user: User,
    thread: SupportThread,
    messages: list[SupportMessage],
    reason: str,
    dossier: SupportCustomerDossier | None,
) -> None:
    """Telegram / ntfy alert for a new ticket. Best effort, never raises."""

    try:
        from . import notify

        user_msgs = [m for m in messages if m.sender_role == "user" and ((m.body or "").strip() or m.attachment_name)]
        first = user_msgs[0] if user_msgs else None
        latest = user_msgs[-1] if len(user_msgs) > 1 else None
        notify.support_ticket(
            thread.id,
            user.email,
            user.display_name,
            reason,
            first.body if first else None,
            latest_message=latest.body if latest else None,
            plan_label=dossier.plan_label if dossier else None,
            attachment_name=(latest or first).attachment_name if (latest or first) else None,
        )
    except Exception:  # noqa: BLE001
        logger.warning("Could not send phone alert for ticket #%s", thread.id, exc_info=True)


def open_waiting_tickets(db: Session, now: datetime | None = None, user_id: int | None = None) -> int:
    """Safety net: a customer stuck in the bot for AGENT_WAIT_MINUTES gets a ticket.

    Covers chats where the customer used up the bot's attempts (or asked for a
    person) but never pressed Contact Agent. Runs from the beat schedule and
    whenever Admin loads support, so tickets show even without a worker.
    """

    now = now or utcnow()
    cutoff = now - timedelta(minutes=AGENT_WAIT_MINUTES)
    stmt = select(SupportThread).where(
        SupportThread.status == "bot",
        SupportThread.bot_attempts >= 1,
        SupportThread.escalated_at.is_(None),
    )
    if user_id is not None:
        stmt = stmt.where(SupportThread.user_id == user_id)
    candidates = list(db.execute(stmt).scalars())
    opened = 0
    for thread in candidates:
        user_msgs = list(
            db.execute(
                select(SupportMessage)
                .where(SupportMessage.thread_id == thread.id, SupportMessage.sender_role == "user")
                .order_by(SupportMessage.created_at.asc(), SupportMessage.id.asc())
            ).scalars()
        )
        if not user_msgs:
            continue
        first_at = _aware(user_msgs[0].created_at)
        if first_at is None or first_at > cutoff:
            continue
        stuck = thread.bot_attempts >= MAX_ATTEMPTS_BEFORE_AGENT or any(
            wants_live_agent(m.body) for m in user_msgs
        )
        if not stuck:
            continue
        user = db.get(User, thread.user_id)
        if user is None:
            continue
        messages = list(
            db.execute(
                select(SupportMessage)
                .where(SupportMessage.thread_id == thread.id)
                .order_by(SupportMessage.created_at.asc(), SupportMessage.id.asc())
            ).scalars()
        )
        _open_ticket(db, user, thread, messages, reason="waited")
        opened += 1
    return opened


def _sweep(db: Session, user_id: int | None = None) -> None:
    try:
        open_waiting_tickets(db, user_id=user_id)
    except Exception:  # noqa: BLE001 - never break the admin page over the safety net
        db.rollback()
        logger.warning("support ticket sweep failed", exc_info=True)


# ---------------------------------------------------------------------------
# Helper: get or create active thread for user
# ---------------------------------------------------------------------------


def _get_or_create_thread(db: Session, user: User) -> tuple[SupportThread, list[SupportMessage]]:
    thread = (
        db.execute(
            select(SupportThread)
            .where(SupportThread.user_id == user.id)
            .order_by(SupportThread.updated_at.desc(), SupportThread.id.desc())
            .limit(1)
        )
        .scalars()
        .first()
    )
    if thread is None:
        thread = SupportThread(
            user_id=user.id,
            status="bot",
            bot_attempts=0,
            issue_summary="",
            unread_admin=0,
            unread_user=0,
        )
        db.add(thread)
        db.flush()
        welcome = SupportMessage(
            thread_id=thread.id,
            sender_role="bot",
            sender_name="ProteusFlow Bot",
            body=WELCOME_MESSAGE,
            suggestions_json=json.dumps(WELCOME_SUGGESTIONS),
        )
        db.add(welcome)
        db.commit()
        db.refresh(thread)

    messages = list(
        db.execute(
            select(SupportMessage)
            .where(SupportMessage.thread_id == thread.id)
            .order_by(SupportMessage.created_at.asc(), SupportMessage.id.asc())
        ).scalars()
    )
    return thread, messages


# ---------------------------------------------------------------------------
# User Support Endpoints
# ---------------------------------------------------------------------------


@user_router.get("/thread", response_model=SupportThreadOut)
def get_my_support_thread(
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> SupportThreadOut:
    _sweep(db, user_id=user.id)
    thread, messages = _get_or_create_thread(db, user)
    if thread.unread_user > 0:
        thread.unread_user = 0
        db.commit()
    return _serialize_thread(thread, messages)


@user_router.post("/thread/new", response_model=SupportThreadOut)
def start_new_support_thread(
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> SupportThreadOut:
    thread = SupportThread(
        user_id=user.id,
        status="bot",
        bot_attempts=0,
        issue_summary="",
        unread_admin=0,
        unread_user=0,
    )
    db.add(thread)
    db.flush()
    welcome = SupportMessage(
        thread_id=thread.id,
        sender_role="bot",
        sender_name="ProteusFlow Bot",
        body=WELCOME_MESSAGE,
        suggestions_json=json.dumps(WELCOME_SUGGESTIONS),
    )
    db.add(welcome)
    db.commit()
    db.refresh(thread)
    return _serialize_thread(thread, [welcome])


@user_router.post("/thread/message", response_model=SupportThreadOut)
def post_user_support_message(
    payload: SendSupportMessageIn,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> SupportThreadOut:
    body = (payload.body or "").strip()
    if not body and not payload.attachment_url:
        raise HTTPException(status_code=422, detail="Enter a message or attach a screenshot/video.")

    thread, messages = _get_or_create_thread(db, user)
    reopened = thread.status == "resolved" and thread.escalated_at is not None
    if thread.status == "resolved":
        # Re-open into agent chat if previously escalated, otherwise bot mode
        thread.status = "agent_active" if thread.escalated_at else "bot"

    user_msg = SupportMessage(
        thread_id=thread.id,
        sender_role="user",
        sender_name=user.display_name or user.email,
        body=body,
        attachment_url=payload.attachment_url,
        attachment_name=payload.attachment_name,
        attachment_type=payload.attachment_type,
        attachment_size=payload.attachment_size,
    )
    db.add(user_msg)
    messages.append(user_msg)
    thread.updated_at = utcnow()
    thread.issue_summary = _build_issue_summary(messages)

    if thread.status == "bot" and wants_live_agent(body):
        thread.bot_attempts += 1
        _open_ticket(db, user, thread, messages, reason="asked")
        return _serialize_thread(thread, messages)

    if thread.status == "bot":
        thread.bot_attempts += 1
        bot_reply, suggestions = generate_bot_response(
            user_text=body,
            has_attachment=bool(payload.attachment_url),
            attempt_number=thread.bot_attempts,
        )
        bot_msg = SupportMessage(
            thread_id=thread.id,
            sender_role="bot",
            sender_name="ProteusFlow Bot",
            body=bot_reply,
            suggestions_json=json.dumps(suggestions),
        )
        db.add(bot_msg)
        messages.append(bot_msg)
    else:
        # In escalated or agent_active mode, notify the admin of the new user message/file
        thread.unread_admin += 1

    db.commit()
    db.refresh(thread)
    for m in messages:
        db.refresh(m)
    if thread.status in ("escalated", "agent_active"):
        try:
            from . import notify

            notify.support_reply(
                thread.id,
                user.email,
                user.display_name,
                body,
                attachment_name=payload.attachment_name,
                reopened=reopened,
            )
        except Exception:  # noqa: BLE001 - the message is saved; the alert is best effort
            logger.warning("Could not send phone alert for ticket #%s", thread.id, exc_info=True)
    return _serialize_thread(thread, messages)


@user_router.post("/thread/unsolved", response_model=SupportThreadOut)
def mark_bot_attempt_unsolved(
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> SupportThreadOut:
    """User clicks 'Still need help / Didn't solve my issue' to advance attempts toward agent escalation."""

    thread, messages = _get_or_create_thread(db, user)
    if thread.status == "bot":
        thread.bot_attempts += 1
        thread.updated_at = utcnow()
        remaining = max(0, MAX_ATTEMPTS_BEFORE_AGENT - thread.bot_attempts)
        if remaining > 0:
            reply = (
                f"I'm sorry that didn't fully solve it (attempt **{thread.bot_attempts}/{MAX_ATTEMPTS_BEFORE_AGENT}**).\n\n"
                "Could you tell me a bit more about:\n"
                "1. **What exact step or button** you clicked right before the issue happened?\n"
                "2. **What result you expected vs. what actually happened?**\n\n"
                f"*(If we still can't solve it after {remaining} more attempt{'s' if remaining != 1 else ''}, the **Contact Live Agent** button will unlock automatically.)*"
            )
        else:
            reply = (
                "We've reached **5 attempts** without resolving your issue.\n\n"
                "👉 **Click the `Contact Live Agent` button below** to send your issue and conversation directly to our team. "
                "A live ProteusFlow agent will reply right here in this chat (within **30min Max**)."
            )
        bot_msg = SupportMessage(
            thread_id=thread.id,
            sender_role="bot",
            sender_name="ProteusFlow Bot",
            body=reply,
            suggestions_json=json.dumps(
                [
                    "How do I refresh a fatigued creative?",
                    "My upload or render failed",
                    "Tokens or payment issue",
                ]
            ),
        )
        db.add(bot_msg)
        messages.append(bot_msg)
        db.commit()
        db.refresh(bot_msg)
    return _serialize_thread(thread, messages)


@user_router.post("/thread/escalate", response_model=SupportThreadOut)
def escalate_to_live_agent(
    payload: EscalateThreadIn,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> SupportThreadOut:
    """Escalate the thread after 5 attempts, notify admin via panel & email, and post the 30min max bot reply."""

    thread, messages = _get_or_create_thread(db, user)
    if thread.status == "bot" and thread.bot_attempts < MAX_ATTEMPTS_BEFORE_AGENT:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Please try asking the ProteusFlow Bot first ({thread.bot_attempts}/{MAX_ATTEMPTS_BEFORE_AGENT} attempts used).",
        )

    _open_ticket(db, user, thread, messages, note=payload.note)
    return _serialize_thread(thread, messages)


# ---------------------------------------------------------------------------
# Shared Multimedia Upload & Media Serving (Screenshots & Video Recordings)
# ---------------------------------------------------------------------------


@user_router.post("/upload", status_code=status.HTTP_201_CREATED)
async def upload_support_attachment(
    file: UploadFile = File(...),
    _user: User = Depends(current_user),
) -> dict[str, Any]:
    """Upload a screenshot (PNG/JPG/WEBP/GIF) or video/screen recording (MP4/WEBM/MOV/MKV) for chat."""

    raw_name = file.filename or "attachment"
    suffix = Path(raw_name).suffix.lower()
    if suffix not in SUPPORT_MEDIA_TYPES:
        # Fallback to content_type for browser screen-recording blobs (e.g. video/webm)
        ct = (file.content_type or "").lower()
        if "webm" in ct:
            suffix = ".webm"
        elif "mp4" in ct:
            suffix = ".mp4"
        elif "png" in ct:
            suffix = ".png"
        elif "jpeg" in ct or "jpg" in ct:
            suffix = ".jpg"
        else:
            raise HTTPException(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                detail="Upload an image/screenshot (PNG, JPG, WEBP, GIF) or video recording (MP4, WEBM, MOV, MKV).",
            )

    stored_name = f"sup_{secrets.token_hex(12)}{suffix}"
    target = support_media_dir() / stored_name
    size = 0
    try:
        with target.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_SUPPORT_MEDIA_BYTES:
                    raise HTTPException(status_code=413, detail="Attachment exceeds the 150 MB limit.")
                out.write(chunk)
    except HTTPException:
        target.unlink(missing_ok=True)
        raise

    if size == 0:
        target.unlink(missing_ok=True)
        raise HTTPException(status_code=422, detail="The uploaded file was empty.")

    mime = SUPPORT_MEDIA_TYPES[suffix]
    kind = "video" if mime.startswith("video/") else "image"
    return {
        "url": f"/api/v1/support/media/{stored_name}",
        "name": raw_name,
        "type": kind,
        "mime": mime,
        "size": size,
    }


@user_router.get("/media/{name}")
def read_support_attachment(
    name: str,
    _user: User = Depends(current_user),
) -> FileResponse:
    """Serve an uploaded chat screenshot or video recording to any signed-in user/admin."""

    if not _MEDIA_NAME_RE.match(name):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    path = support_media_dir() / name
    if not path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    headers = {
        "Cache-Control": "private, max-age=86400",
        "X-Content-Type-Options": "nosniff",
    }
    return FileResponse(
        path,
        media_type=SUPPORT_MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream"),
        headers=headers,
    )


# ---------------------------------------------------------------------------
# Admin Support & Live Chat Endpoints
# ---------------------------------------------------------------------------


def _build_thread_summary(db: Session, thread: SupportThread, user: User) -> AdminSupportThreadSummary:
    last_msg = (
        db.execute(
            select(SupportMessage)
            .where(SupportMessage.thread_id == thread.id)
            .order_by(SupportMessage.created_at.desc(), SupportMessage.id.desc())
            .limit(1)
        )
        .scalars()
        .first()
    )
    preview = ""
    last_at = None
    if last_msg is not None:
        preview = _shown_body(last_msg).strip()
        if not preview and last_msg.attachment_name:
            preview = f"[Attachment: {last_msg.attachment_name}]"
        if len(preview) > 140:
            preview = preview[:137] + "..."
        last_at = last_msg.created_at

    return AdminSupportThreadSummary(
        id=thread.id,
        status=thread.status,
        overdue=_is_overdue(thread),
        bot_attempts=thread.bot_attempts,
        issue_summary=_shown_summary(thread.issue_summary),
        escalated_at=thread.escalated_at,
        unread_admin=thread.unread_admin,
        unread_user=thread.unread_user,
        created_at=thread.created_at,
        updated_at=thread.updated_at,
        last_message_preview=preview,
        last_message_at=last_at,
        customer=_safe_dossier(db, user),
    )


@admin_router.get("/notifications", response_model=AdminSupportNotificationsOut)
def admin_support_notifications(db: Session = Depends(get_db)) -> AdminSupportNotificationsOut:
    """Return unread counts and escalated tickets for the Admin Panel header badge & alert banner."""

    _sweep(db)

    unread_total = int(
        db.execute(select(func.coalesce(func.sum(SupportThread.unread_admin), 0))).scalar_one() or 0
    )
    escalated_count = int(
        db.execute(
            select(func.count(SupportThread.id)).where(SupportThread.status == "escalated")
        ).scalar_one()
        or 0
    )
    active_count = int(
        db.execute(
            select(func.count(SupportThread.id)).where(
                SupportThread.status.in_(("escalated", "agent_active"))
            )
        ).scalar_one()
        or 0
    )

    rows = db.execute(
        select(SupportThread, User)
        .join(User, User.id == SupportThread.user_id)
        .where(
            (SupportThread.status.in_(("escalated", "agent_active")))
            | (SupportThread.unread_admin > 0)
        )
        .order_by(
            SupportThread.unread_admin.desc(),
            SupportThread.updated_at.desc(),
        )
        .limit(8)
    ).all()

    recent = [_build_thread_summary(db, t, u) for t, u in rows]
    waiting = db.execute(
        select(SupportThread).where(SupportThread.status == "escalated")
    ).scalars()
    overdue_count = sum(1 for t in waiting if _is_overdue(t))
    return AdminSupportNotificationsOut(
        unread_total=unread_total,
        escalated_count=escalated_count,
        active_count=active_count,
        overdue_count=overdue_count,
        recent_escalations=recent,
    )


@admin_router.get("/threads", response_model=list[AdminSupportThreadSummary])
def admin_list_support_threads(
    status_filter: str = Query(default="all", alias="status"),
    q: str = Query(default=""),
    db: Session = Depends(get_db),
) -> list[AdminSupportThreadSummary]:
    _sweep(db)
    stmt = select(SupportThread, User).join(User, User.id == SupportThread.user_id)
    if status_filter != "all":
        stmt = stmt.where(SupportThread.status == status_filter)
    cleaned_q = q.strip().lower()
    if cleaned_q:
        like = f"%{cleaned_q}%"
        stmt = stmt.where(
            func.lower(User.email).like(like)
            | func.lower(func.coalesce(User.display_name, "")).like(like)
            | func.lower(SupportThread.issue_summary).like(like)
        )

    stmt = stmt.order_by(
        SupportThread.unread_admin.desc(),
        SupportThread.updated_at.desc(),
        SupportThread.id.desc(),
    ).limit(100)

    rows = db.execute(stmt).all()
    return [_build_thread_summary(db, t, u) for t, u in rows]


@admin_router.get("/threads/{thread_id}", response_model=AdminSupportThreadDetail)
def admin_get_support_thread(
    thread_id: int,
    db: Session = Depends(get_db),
) -> AdminSupportThreadDetail:
    thread = db.get(SupportThread, thread_id)
    if thread is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Support thread not found.")
    user = db.get(User, thread.user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found.")

    if thread.unread_admin > 0:
        thread.unread_admin = 0
        db.commit()

    messages = list(
        db.execute(
            select(SupportMessage)
            .where(SupportMessage.thread_id == thread.id)
            .order_by(SupportMessage.created_at.asc(), SupportMessage.id.asc())
        ).scalars()
    )
    return AdminSupportThreadDetail(
        thread=_serialize_thread(thread, messages),
        customer=_safe_dossier(db, user),
    )


def _cleanup_orphaned_support_media(db: Session, candidate_urls: list[str]) -> None:
    prefix = "/api/v1/support/media/"
    for url in {u for u in candidate_urls if u}:
        if not url.startswith(prefix):
            continue
        filename = url[len(prefix) :]
        if not _MEDIA_NAME_RE.match(filename):
            continue
        still_used = db.execute(
            select(SupportMessage.id).where(SupportMessage.attachment_url == url).limit(1)
        ).first()
        if still_used is not None:
            continue
        (support_media_dir() / filename).unlink(missing_ok=True)


@admin_router.post("/threads/{thread_id}/messages/delete", response_model=AdminSupportThreadDetail)
def admin_delete_support_messages(
    thread_id: int,
    payload: DeleteSupportMessagesIn,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AdminSupportThreadDetail:
    """Delete selected messages, all bot responses, or all messages in a support thread."""

    thread = db.get(SupportThread, thread_id)
    if thread is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Support thread not found.")
    user = db.get(User, thread.user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found.")

    clean_ids = sorted({int(mid) for mid in (payload.message_ids or []) if int(mid) > 0})
    if not payload.delete_all and not payload.delete_all_bot and not clean_ids:
        raise HTTPException(status_code=422, detail="Select messages or choose a delete option.")

    stmt = select(SupportMessage).where(SupportMessage.thread_id == thread.id)
    if payload.delete_all:
        pass
    elif payload.delete_all_bot:
        stmt = stmt.where(SupportMessage.sender_role == "bot")
    else:
        stmt = stmt.where(SupportMessage.id.in_(clean_ids))

    to_delete = list(db.execute(stmt).scalars())
    media_urls = [m.attachment_url for m in to_delete if m.attachment_url]
    deleted_count = len(to_delete)
    for msg in to_delete:
        db.delete(msg)
    db.flush()

    if media_urls:
        _cleanup_orphaned_support_media(db, media_urls)

    remaining_messages = list(
        db.execute(
            select(SupportMessage)
            .where(SupportMessage.thread_id == thread.id)
            .order_by(SupportMessage.created_at.asc(), SupportMessage.id.asc())
        ).scalars()
    )

    if payload.delete_all and not remaining_messages:
        thread.bot_attempts = 0
        thread.unread_admin = 0
        thread.unread_user = 0
        thread.issue_summary = ""
    elif any(m.sender_role == "user" for m in remaining_messages) or thread.status != "bot":
        thread.issue_summary = _build_issue_summary(remaining_messages)
    else:
        thread.issue_summary = ""

    thread.updated_at = utcnow()
    if deleted_count > 0:
        log_activity(
            db,
            admin.id,
            "admin",
            f"Deleted {deleted_count} support message(s) in ticket #{thread.id}",
        )
    db.commit()
    db.refresh(thread)
    return AdminSupportThreadDetail(
        thread=_serialize_thread(thread, remaining_messages),
        customer=_safe_dossier(db, user),
    )


@admin_router.post("/threads/{thread_id}/message", response_model=AdminSupportThreadDetail)
def admin_send_support_message(
    thread_id: int,
    payload: SendSupportMessageIn,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AdminSupportThreadDetail:
    body = (payload.body or "").strip()
    if not body and not payload.attachment_url:
        raise HTTPException(status_code=422, detail="Enter a message or attach a screenshot/video.")

    thread = db.get(SupportThread, thread_id)
    if thread is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Support thread not found.")
    user = db.get(User, thread.user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found.")

    thread.status = "agent_active"
    thread.escalated_at = thread.escalated_at or utcnow()
    thread.unread_admin = 0
    thread.unread_user += 1
    thread.updated_at = utcnow()

    agent_msg = SupportMessage(
        thread_id=thread.id,
        sender_role="agent",
        sender_name=admin.display_name or "ProteusFlow Support Agent",
        body=body,
        attachment_url=payload.attachment_url,
        attachment_name=payload.attachment_name,
        attachment_type=payload.attachment_type,
        attachment_size=payload.attachment_size,
    )
    db.add(agent_msg)
    db.commit()
    db.refresh(thread)

    messages = list(
        db.execute(
            select(SupportMessage)
            .where(SupportMessage.thread_id == thread.id)
            .order_by(SupportMessage.created_at.asc(), SupportMessage.id.asc())
        ).scalars()
    )
    return AdminSupportThreadDetail(
        thread=_serialize_thread(thread, messages),
        customer=_safe_dossier(db, user),
    )


def _cleanup_orphaned_support_media(db: Session, candidate_urls: list[str]) -> None:
    prefix = "/api/v1/support/media/"
    for url in {u for u in candidate_urls if u}:
        if not url.startswith(prefix):
            continue
        filename = url[len(prefix) :]
        if not _MEDIA_NAME_RE.match(filename):
            continue
        still_used = db.execute(
            select(SupportMessage.id).where(SupportMessage.attachment_url == url).limit(1)
        ).first()
        if still_used is not None:
            continue
        (support_media_dir() / filename).unlink(missing_ok=True)


@admin_router.post("/threads/{thread_id}/messages/delete", response_model=AdminSupportThreadDetail)
def admin_delete_support_messages(
    thread_id: int,
    payload: DeleteSupportMessagesIn,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AdminSupportThreadDetail:
    """Delete selected messages, all bot responses, or all messages in a support thread."""

    thread = db.get(SupportThread, thread_id)
    if thread is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Support thread not found.")
    user = db.get(User, thread.user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found.")

    clean_ids = sorted({int(mid) for mid in (payload.message_ids or []) if int(mid) > 0})
    if not payload.delete_all and not payload.delete_all_bot and not clean_ids:
        raise HTTPException(status_code=422, detail="Select messages or choose a delete option.")

    stmt = select(SupportMessage).where(SupportMessage.thread_id == thread.id)
    if payload.delete_all:
        pass
    elif payload.delete_all_bot:
        stmt = stmt.where(SupportMessage.sender_role == "bot")
    else:
        stmt = stmt.where(SupportMessage.id.in_(clean_ids))

    to_delete = list(db.execute(stmt).scalars())
    media_urls = [m.attachment_url for m in to_delete if m.attachment_url]
    deleted_count = len(to_delete)
    for msg in to_delete:
        db.delete(msg)
    db.flush()

    if media_urls:
        _cleanup_orphaned_support_media(db, media_urls)

    remaining_messages = list(
        db.execute(
            select(SupportMessage)
            .where(SupportMessage.thread_id == thread.id)
            .order_by(SupportMessage.created_at.asc(), SupportMessage.id.asc())
        ).scalars()
    )

    if payload.delete_all and not remaining_messages:
        thread.bot_attempts = 0
        thread.unread_admin = 0
        thread.unread_user = 0
        thread.issue_summary = ""
    elif any(m.sender_role == "user" for m in remaining_messages) or thread.status != "bot":
        thread.issue_summary = _build_issue_summary(remaining_messages)
    else:
        thread.issue_summary = ""

    thread.updated_at = utcnow()
    if deleted_count > 0:
        log_activity(
            db,
            admin.id,
            "admin",
            f"Deleted {deleted_count} support message(s) in ticket #{thread.id}",
        )
    db.commit()
    db.refresh(thread)
    return AdminSupportThreadDetail(
        thread=_serialize_thread(thread, remaining_messages),
        customer=_safe_dossier(db, user),
    )


@admin_router.patch("/threads/{thread_id}", response_model=AdminSupportThreadDetail)
def admin_update_support_thread_status(
    thread_id: int,
    payload: UpdateThreadStatusIn,
    db: Session = Depends(get_db),
) -> AdminSupportThreadDetail:
    thread = db.get(SupportThread, thread_id)
    if thread is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Support thread not found.")
    user = db.get(User, thread.user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found.")

    thread.status = payload.status
    if payload.status == "bot":
        thread.bot_attempts = 0
    thread.updated_at = utcnow()
    db.commit()
    db.refresh(thread)

    messages = list(
        db.execute(
            select(SupportMessage)
            .where(SupportMessage.thread_id == thread.id)
            .order_by(SupportMessage.created_at.asc(), SupportMessage.id.asc())
        ).scalars()
    )
    return AdminSupportThreadDetail(
        thread=_serialize_thread(thread, messages),
        customer=_safe_dossier(db, user),
    )


def _cleanup_orphaned_support_media(db: Session, candidate_urls: list[str]) -> None:
    prefix = "/api/v1/support/media/"
    for url in {u for u in candidate_urls if u}:
        if not url.startswith(prefix):
            continue
        filename = url[len(prefix) :]
        if not _MEDIA_NAME_RE.match(filename):
            continue
        still_used = db.execute(
            select(SupportMessage.id).where(SupportMessage.attachment_url == url).limit(1)
        ).first()
        if still_used is not None:
            continue
        (support_media_dir() / filename).unlink(missing_ok=True)


@admin_router.post("/threads/{thread_id}/messages/delete", response_model=AdminSupportThreadDetail)
def admin_delete_support_messages(
    thread_id: int,
    payload: DeleteSupportMessagesIn,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AdminSupportThreadDetail:
    """Delete selected messages, all bot responses, or all messages in a support thread."""

    thread = db.get(SupportThread, thread_id)
    if thread is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Support thread not found.")
    user = db.get(User, thread.user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found.")

    clean_ids = sorted({int(mid) for mid in (payload.message_ids or []) if int(mid) > 0})
    if not payload.delete_all and not payload.delete_all_bot and not clean_ids:
        raise HTTPException(status_code=422, detail="Select messages or choose a delete option.")

    stmt = select(SupportMessage).where(SupportMessage.thread_id == thread.id)
    if payload.delete_all:
        pass
    elif payload.delete_all_bot:
        stmt = stmt.where(SupportMessage.sender_role == "bot")
    else:
        stmt = stmt.where(SupportMessage.id.in_(clean_ids))

    to_delete = list(db.execute(stmt).scalars())
    media_urls = [m.attachment_url for m in to_delete if m.attachment_url]
    deleted_count = len(to_delete)
    for msg in to_delete:
        db.delete(msg)
    db.flush()

    if media_urls:
        _cleanup_orphaned_support_media(db, media_urls)

    remaining_messages = list(
        db.execute(
            select(SupportMessage)
            .where(SupportMessage.thread_id == thread.id)
            .order_by(SupportMessage.created_at.asc(), SupportMessage.id.asc())
        ).scalars()
    )

    if payload.delete_all and not remaining_messages:
        thread.bot_attempts = 0
        thread.unread_admin = 0
        thread.unread_user = 0
        thread.issue_summary = ""
    elif any(m.sender_role == "user" for m in remaining_messages) or thread.status != "bot":
        thread.issue_summary = _build_issue_summary(remaining_messages)
    else:
        thread.issue_summary = ""

    thread.updated_at = utcnow()
    if deleted_count > 0:
        log_activity(
            db,
            admin.id,
            "admin",
            f"Deleted {deleted_count} support message(s) in ticket #{thread.id}",
        )
    db.commit()
    db.refresh(thread)
    return AdminSupportThreadDetail(
        thread=_serialize_thread(thread, remaining_messages),
        customer=_safe_dossier(db, user),
    )
