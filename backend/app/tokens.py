"""Token plans: pricing, balances, purchases and consumption.

A token plan is a paid 30-day period. Crypto cannot auto-charge, so every
purchase (subscribe, renew, change plan) starts a new period and grants the
plan's tokens; one generation (one uploaded file x one variant) costs the
plan's ``tokens_per_generation``. Extra tokens come from top-ups bought at
the plan's rate. Everything is a signed row in ``token_ledger`` split into
two buckets:

* ``subscription`` - granted each period, spent first, rolled over at the
  next purchase up to the plan's cap (``rollover_months`` x tokens) and
  written off beyond it, or entirely on a downgrade, after a cancellation or
  when the renewal comes later than the grace window.
* ``referral`` - reward tokens from the friend referral program (see
  affiliates.py): spent after the subscription bucket and before paid
  top-ups, never roll over and never expire while the account stays
  subscribed, and are written off when the subscription is cancelled or
  lapses past the grace window.
* ``topup`` - never expires, spent after the other buckets, and frozen
  (kept but unusable) while the subscription has lapsed.

The defaults below are the owner's price list; an admin can edit them from
the panel, which stores overrides in app settings (``token_plans``,
``token_topups`` and ``billing_rules``).

Accounts that predate token billing have ``billing_mode == 'legacy'`` and
keep the monthly file quota from ``plans.py`` until they buy a token plan.
"""

from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .activity import log_activity
from .app_settings import get_setting, set_setting
from .db import ActivityEvent, BatchRecord, Order, TokenLedger, User
from .plans import aware, check_allowance, plan_expired

logger = logging.getLogger(__name__)

SUBSCRIPTION = "subscription"
TOPUP = "topup"
REFERRAL = "referral"
# Order in which a batch spends the buckets.
SPEND_ORDER = (SUBSCRIPTION, REFERRAL, TOPUP)
LEGACY = "legacy"
TOKENS = "tokens"

PLAN_SETTING = "token_plans"
TOPUP_SETTING = "token_topups"
RULES_SETTING = "billing_rules"
PROMO_SETTING = "price_promo"
FREE_SIGNUP_GENERATIONS = 3


# --------------------------------------------------------------------------
# pricing
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TokenPlan:
    id: str
    label: str
    price: float  # per 30-day period, USD
    tokens: int  # granted each period
    tokens_per_generation: int
    rollover_months: int  # the cap is rollover_months x tokens
    topup_rate: int  # tokens per 1 USD on a top-up
    seats: int = 1  # people who can sign in and share this plan's tokens, owner included
    # Render-setting groups this plan may use (see plan_features.py). Off = the
    # matching workspace controls are locked and the render API turns them off.
    full_engine: bool = True
    metadata_wipe: bool = True
    multi_platform: bool = True
    # Limited-time offer (see ``get_price_promo``). ``price`` is always what a
    # checkout bills right now; ``launch_price`` is the price the admin typed,
    # and ``regular_price``/``offer_ends_at`` are set only while the offer runs.
    launch_price: float | None = None
    regular_price: float | None = None
    offer_ends_at: datetime | None = None

    @property
    def generations(self) -> int:
        return self.tokens // self.tokens_per_generation if self.tokens_per_generation else 0

    @property
    def price_per_generation(self) -> float:
        return round(self.price / self.generations, 2) if self.generations else 0.0

    @property
    def rollover_cap(self) -> int:
        return self.rollover_months * self.tokens

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "price": self.price,
            "tokens": self.tokens,
            "tokens_per_generation": self.tokens_per_generation,
            "generations": self.generations,
            "price_per_generation": self.price_per_generation,
            "rollover_months": self.rollover_months,
            "rollover_cap": self.rollover_cap,
            "topup_rate": self.topup_rate,
            "seats": self.seats,
            "features": {
                "full_engine": self.full_engine,
                "metadata_wipe": self.metadata_wipe,
                "multi_platform": self.multi_platform,
            },
            "launch_price": self.price if self.launch_price is None else self.launch_price,
            "regular_price": self.regular_price,
            "offer_ends_at": self.offer_ends_at.isoformat() if self.offer_ends_at else None,
        }


DEFAULT_PLANS: dict[str, TokenPlan] = {
    plan.id: plan
    for plan in (
        TokenPlan(
            "starter",
            "Starter",
            29.0,
            1500,
            100,
            0,
            40,
            full_engine=False,
            metadata_wipe=True,
            multi_platform=False,
        ),
        TokenPlan("pro", "Pro", 69.0, 4500, 90, 1, 50),
        TokenPlan("max", "Max", 115.0, 9600, 80, 2, 65, seats=5),
    )
}
PLAN_IDS = tuple(DEFAULT_PLANS)

# Top-up amounts in USD and the bonus tokens each amount earns per plan. The
# bonus follows the dollar amount on every purchase, the first one included.
DEFAULT_TOPUPS: dict[str, Any] = {
    "amounts": [20, 40, 80, 160, 240],
    "bonus": {
        "starter": {"20": 0, "40": 100, "80": 300, "160": 1000, "240": 1900},
        "pro": {"20": 0, "40": 100, "80": 400, "160": 1200, "240": 2400},
        "max": {"20": 0, "40": 150, "80": 500, "160": 1550, "240": 3100},
    },
}

DEFAULT_RULES: dict[str, int] = {"grace_days": 7, "period_days": 30}

# The launch offer: each plan's price (above, or as edited in the admin panel)
# is a launch price until ``ends_at``; from then on checkouts bill the regular
# price below. Plans whose regular price is not above the launch price are not
# on offer. Admin > Token plans edits all of it (``price_promo`` setting).
DEFAULT_PROMO: dict[str, Any] = {
    "enabled": True,
    "ends_at": "2026-11-08T23:59:59+00:00",
    "regular": {"starter": 59.0, "pro": 129.0, "max": 199.0},
}


def _parse_when(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        when = value
    elif isinstance(value, str) and value.strip():
        try:
            when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def get_price_promo(db: Session) -> dict[str, Any]:
    """The limited-time offer as stored, with defaults filled in."""

    stored = get_setting(db, PROMO_SETTING, None) or {}
    regular_in = {**DEFAULT_PROMO["regular"], **(stored.get("regular") or {})}
    ends_at = _parse_when(stored.get("ends_at", DEFAULT_PROMO["ends_at"]))
    return {
        "enabled": bool(stored.get("enabled", DEFAULT_PROMO["enabled"])) and ends_at is not None,
        "ends_at": ends_at,
        "regular": {plan_id: round(float(regular_in.get(plan_id) or 0), 2) for plan_id in PLAN_IDS},
    }


def save_price_promo(db: Session, promo: dict[str, Any]) -> None:
    current = get_price_promo(db)
    merged = {**current, **promo, "regular": {**current["regular"], **(promo.get("regular") or {})}}
    ends_at = merged["ends_at"]
    set_setting(
        db,
        PROMO_SETTING,
        {
            "enabled": bool(merged["enabled"]),
            "ends_at": ends_at.isoformat() if isinstance(ends_at, datetime) else ends_at,
            "regular": merged["regular"],
        },
    )


def promo_public(db: Session, now: datetime | None = None) -> dict[str, Any]:
    """What the pricing page needs: whether the offer runs and when it ends."""

    promo = get_price_promo(db)
    now = now or _now()
    active = promo["enabled"] and now < promo["ends_at"]
    return {
        "enabled": promo["enabled"],
        "active": active,
        "ends_at": promo["ends_at"].isoformat() if promo["ends_at"] else None,
        "server_time": now.isoformat(),
        "regular": promo["regular"],
    }


def get_token_plans(db: Session, now: datetime | None = None) -> dict[str, TokenPlan]:
    """The three plans with any admin edits and the launch offer applied.

    ``price`` is what a checkout bills at ``now``: the launch price while the
    offer runs, the regular price once it has ended.
    """

    overrides = get_setting(db, PLAN_SETTING, {}) or {}
    promo = get_price_promo(db)
    now = now or _now()
    plans: dict[str, TokenPlan] = {}
    for plan_id, base in DEFAULT_PLANS.items():
        edit = overrides.get(plan_id) or {}
        plans[plan_id] = replace(
            base,
            label=str(edit.get("label", base.label)),
            price=float(edit.get("price", base.price)),
            tokens=int(edit.get("tokens", base.tokens)),
            tokens_per_generation=int(edit.get("tokens_per_generation", base.tokens_per_generation)),
            rollover_months=int(edit.get("rollover_months", base.rollover_months)),
            topup_rate=int(edit.get("topup_rate", base.topup_rate)),
            seats=max(1, int(edit.get("seats", base.seats))),
            full_engine=bool((edit.get("features") or {}).get("full_engine", base.full_engine)),
            metadata_wipe=bool((edit.get("features") or {}).get("metadata_wipe", base.metadata_wipe)),
            multi_platform=bool((edit.get("features") or {}).get("multi_platform", base.multi_platform)),
        )
        plan = plans[plan_id]
        regular = promo["regular"].get(plan_id) or 0
        if promo["enabled"] and regular > plan.price:
            if now < promo["ends_at"]:
                plans[plan_id] = replace(
                    plan, launch_price=plan.price, regular_price=regular, offer_ends_at=promo["ends_at"]
                )
            else:
                plans[plan_id] = replace(plan, launch_price=plan.price, price=regular)
    return plans


def save_token_plans(db: Session, plans: dict[str, dict[str, Any]]) -> None:
    overrides = dict(get_setting(db, PLAN_SETTING, {}) or {})
    for plan_id, data in plans.items():
        overrides[plan_id] = {**(overrides.get(plan_id) or {}), **data}
    set_setting(db, PLAN_SETTING, overrides)


def ensure_starter_metadata_wipe(db: Session) -> None:
    """One-time backfill enabling Clean Container export in any stored Starter override."""

    key = "migration.starter_metadata_wipe_v1"
    if get_setting(db, key, False):
        return
    overrides = dict(get_setting(db, PLAN_SETTING, {}) or {})
    starter = dict(overrides.get("starter") or {})
    features = dict(starter.get("features") or {})
    if "metadata_wipe" in features and not features["metadata_wipe"]:
        features["metadata_wipe"] = True
        starter["features"] = features
        overrides["starter"] = starter
        set_setting(db, PLAN_SETTING, overrides)
    set_setting(db, key, True)
    db.commit()


def ensure_plan_prices_29_69_115(db: Session) -> None:
    """One-time backfill updating stored plan price overrides to $29 / $69 / $115."""

    key = "migration.plan_prices_29_69_115_v1"
    if get_setting(db, key, False):
        return
    overrides = dict(get_setting(db, PLAN_SETTING, {}) or {})
    changed = False
    for plan_id, new_price in (("starter", 29.0), ("pro", 69.0), ("max", 115.0)):
        if plan_id in overrides and isinstance(overrides[plan_id], dict) and "price" in overrides[plan_id]:
            entry = dict(overrides[plan_id])
            if float(entry["price"]) != new_price:
                entry["price"] = new_price
                overrides[plan_id] = entry
                changed = True
    if changed:
        set_setting(db, PLAN_SETTING, overrides)
    set_setting(db, key, True)
    db.commit()


def get_topups(db: Session) -> dict[str, Any]:
    """Allowed top-up amounts and the bonus table, as stored (string keys)."""

    stored = get_setting(db, TOPUP_SETTING, None) or {}
    amounts = [int(a) for a in (stored.get("amounts") or DEFAULT_TOPUPS["amounts"])]
    bonus: dict[str, dict[str, int]] = {}
    for plan_id in PLAN_IDS:
        table = (stored.get("bonus") or {}).get(plan_id) or DEFAULT_TOPUPS["bonus"][plan_id]
        bonus[plan_id] = {str(int(amount)): int(value) for amount, value in table.items()}
    return {"amounts": amounts, "bonus": bonus}


def save_topups(db: Session, topups: dict[str, Any]) -> None:
    set_setting(db, TOPUP_SETTING, topups)


def get_billing_rules(db: Session) -> dict[str, int]:
    stored = get_setting(db, RULES_SETTING, {}) or {}
    return {key: int(stored.get(key, default)) for key, default in DEFAULT_RULES.items()}


def save_billing_rules(db: Session, rules: dict[str, int]) -> None:
    set_setting(db, RULES_SETTING, {**get_billing_rules(db), **rules})


def topup_bonus(plan: TokenPlan, amount: int, topups: dict[str, Any] | None = None) -> int:
    table = (topups or DEFAULT_TOPUPS)["bonus"].get(plan.id) or {}
    return int(table.get(str(int(amount)), table.get(int(amount), 0)) or 0)


def topup_tokens(plan: TokenPlan, amount: int, topups: dict[str, Any] | None = None) -> int:
    """Tokens a top-up of ``amount`` USD credits on ``plan``, bonus included."""

    return int(amount) * plan.topup_rate + topup_bonus(plan, amount, topups)


def topup_options(plan: TokenPlan | None, topups: dict[str, Any]) -> list[dict[str, Any]]:
    """The top-up picker for one plan: amount, base tokens, bonus, total, generations."""

    if plan is None:
        return []
    options = []
    for amount in topups["amounts"]:
        bonus = topup_bonus(plan, amount, topups)
        total = amount * plan.topup_rate + bonus
        options.append(
            {
                "amount": amount,
                "tokens": amount * plan.topup_rate,
                "bonus": bonus,
                "total": total,
                "generations": total // plan.tokens_per_generation if plan.tokens_per_generation else 0,
            }
        )
    return options


# --------------------------------------------------------------------------
# state helpers
# --------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def subscription_active(user: User, now: datetime | None = None) -> bool:
    end = aware(user.sub_period_end)
    return end is not None and (now or _now()) < end


def grace_until(user: User, rules: dict[str, int]) -> datetime | None:
    end = aware(user.sub_period_end)
    return end + timedelta(days=rules["grace_days"]) if end else None


def in_grace(user: User, rules: dict[str, int], now: datetime | None = None) -> bool:
    """True between period_end and period_end + grace: lapsed, but a renewal keeps the rollover."""

    now = now or _now()
    until = grace_until(user, rules)
    return until is not None and not subscription_active(user, now) and now <= until


def days_left(user: User, now: datetime | None = None) -> int:
    end = aware(user.sub_period_end)
    if end is None:
        return 0
    seconds = (end - (now or _now())).total_seconds()
    return max(0, math.ceil(seconds / 86400))


def uses_tokens(user: User, now: datetime | None = None) -> bool:
    """Whether the token rules apply: tokens mode, or a legacy plan that has run out."""

    return user.billing_mode != LEGACY or plan_expired(user, now)


FREE_TRIAL_SETTING = "free_trial"
FREE_TRIAL_MAX = 20


def get_free_trial(db: Session) -> dict[str, Any]:
    """Admin > Settings > Free generations: whether new accounts get them, and how many."""

    saved = get_setting(db, FREE_TRIAL_SETTING, {}) or {}
    count = saved.get("count", FREE_SIGNUP_GENERATIONS) if isinstance(saved, dict) else FREE_SIGNUP_GENERATIONS
    try:
        count = max(0, min(FREE_TRIAL_MAX, int(count)))
    except (TypeError, ValueError):
        count = FREE_SIGNUP_GENERATIONS
    enabled = bool(saved.get("enabled", True)) if isinstance(saved, dict) else True
    return {"enabled": enabled, "count": count}


def save_free_trial(db: Session, *, enabled: bool, count: int) -> dict[str, Any]:
    set_setting(db, FREE_TRIAL_SETTING, {"enabled": bool(enabled), "count": max(0, min(FREE_TRIAL_MAX, int(count)))})
    return get_free_trial(db)


def signup_free_generations(db: Session, role: str = "customer", source: str = "") -> int:
    """Free generations a new account starts with.

    Only customers who came from Meta (Facebook / Instagram) ads get them, when
    Admin > Settings > Free generations is on. Everyone else starts with none;
    an admin can still give them by hand.
    """

    from .ad_source import META

    if role != "customer" or source != META:
        return 0
    trial = get_free_trial(db)
    return trial["count"] if trial["enabled"] else 0


def free_trial_candidates(db: Session):  # type: ignore[no-untyped-def]
    """Customer token accounts with no plan yet that were never given free generations."""

    used = select(BatchRecord.user_id).where(BatchRecord.free_generations_used > 0)
    return (
        select(User)
        .where(
            User.is_active.is_(True),
            User.is_admin.is_(False),
            User.account_role == "customer",
            User.billing_mode == TOKENS,
            User.sub_plan.is_(None),
            User.free_generations_granted == 0,
            User.free_generations == 0,
            User.id.not_in(used),
        )
    )


def count_free_trial_candidates(db: Session) -> int:
    return int(db.execute(select(func.count()).select_from(free_trial_candidates(db).subquery())).scalar_one())


def grant_free_trial_to_existing(db: Session) -> int:
    """One-time grant: give every waiting account its free generations. Safe to repeat. Commits."""

    count = get_free_trial(db)["count"]
    if count <= 0:
        return 0
    granted = 0
    for user in db.execute(free_trial_candidates(db)).scalars().all():
        changed = db.execute(
            update(User)
            .where(User.id == user.id, User.free_generations_granted == 0, User.sub_plan.is_(None))
            .values(free_generations=User.free_generations + count, free_generations_granted=count)
            .execution_options(synchronize_session=False)
        ).rowcount
        if changed == 1:
            granted += 1
            db.add(ActivityEvent(user_id=user.id, kind="trial_grant", detail=f"Given {count} free generations"))
    db.commit()
    return granted


def free_generations_available(user: User) -> int:
    """Complimentary signup generations usable right now (token accounts before first subscription)."""

    if user.billing_mode != TOKENS or user.sub_plan is not None:
        return 0
    return max(0, int(user.free_generations or 0))


def generation_cost(user: User, plans: dict[str, TokenPlan] | None = None) -> int:
    """Tokens one generation costs this user: the snapshot taken at purchase."""

    if user.sub_tokens_per_generation:
        return int(user.sub_tokens_per_generation)
    plan = (plans or DEFAULT_PLANS).get(user.sub_plan or "")
    return plan.tokens_per_generation if plan else 0


def bucket_totals(db: Session, user: User) -> dict[str, int]:
    """Every bucket's balance as the ledger sums them."""

    rows = db.execute(
        select(TokenLedger.bucket, func.coalesce(func.sum(TokenLedger.amount), 0))
        .where(TokenLedger.user_id == user.id)
        .group_by(TokenLedger.bucket)
    ).all()
    totals = {bucket: 0 for bucket in SPEND_ORDER}
    totals.update({bucket: int(total or 0) for bucket, total in rows})
    return totals


def balances(db: Session, user: User) -> tuple[int, int]:
    """(subscription tokens, extra tokens): extra is top-ups plus referral rewards."""

    totals = bucket_totals(db, user)
    return totals[SUBSCRIPTION], totals[TOPUP] + totals[REFERRAL]


def referral_balance(db: Session, user: User) -> int:
    return bucket_totals(db, user)[REFERRAL]


def write_off_referral(db: Session, user: User, reason: str) -> int:
    """Write off the user's referral reward tokens (cancelled or lapsed). Does not commit."""

    left = referral_balance(db, user)
    if left > 0:
        _entry(db, user.id, REFERRAL, "expire", -left, note=f"{left} referral reward tokens written off: {reason}")
        return left
    return 0


def usable_tokens(db: Session, user: User, now: datetime | None = None) -> int:
    """Tokens the user can spend right now: nothing unless the subscription is active."""

    if not subscription_active(user, now):
        return 0
    sub, top = balances(db, user)
    return max(0, sub + top)


def _entry(
    db: Session,
    user_id: int,
    bucket: str,
    kind: str,
    amount: int,
    *,
    batch_id: str | None = None,
    order_id: str | None = None,
    note: str = "",
) -> TokenLedger:
    row = TokenLedger(
        user_id=user_id,
        bucket=bucket,
        kind=kind,
        amount=int(amount),
        batch_id=batch_id,
        order_id=order_id,
        note=note[:500],
    )
    db.add(row)
    return row


# --------------------------------------------------------------------------
# allowance
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Quote:
    generations: int
    cost_per_generation: int
    cost: int
    available: int
    refusal: str | None

    @property
    def allowed(self) -> bool:
        return self.refusal is None


def quote_batch(db: Session, user: User, files: int, variants: int, now: datetime | None = None) -> Quote:
    """Price a batch of ``files`` x ``variants`` generations and say whether it may run."""

    now = now or _now()
    generations = max(0, files) * max(1, variants)
    per_generation = generation_cost(user, get_token_plans(db))
    cost = generations * per_generation

    if user.sub_plan is None:
        free_left = free_generations_available(user)
        if free_left > 0:
            if generations <= free_left:
                return Quote(generations, 0, 0, free_left, None)
            noun = "generation" if generations == 1 else "generations"
            free_noun = "generation" if free_left == 1 else "generations"
            return Quote(
                generations,
                0,
                0,
                free_left,
                f"This batch needs {generations} {noun}, but you have {free_left} free {free_noun} left. "
                "Subscribe to a plan to continue.",
            )
        return Quote(generations, per_generation, cost, 0, "Subscribe to a plan to start generating.")
    if not subscription_active(user, now):
        plans = get_token_plans(db)
        label = plans[user.sub_plan].label if user.sub_plan in plans else user.sub_plan
        ended = aware(user.sub_period_end)
        when = f"{ended:%d %b %Y}" if ended else "recently"
        return Quote(generations, per_generation, cost, 0, f"Your {label} period ended on {when}. Renew to continue.")

    sub, top = balances(db, user)
    available = max(0, sub + top)
    if cost > available:
        noun = "generation" if generations == 1 else "generations"
        return Quote(
            generations,
            per_generation,
            cost,
            available,
            f"This batch needs {cost} tokens ({generations} {noun}) but you have {available}. "
            "Top up or upgrade your plan.",
        )
    return Quote(generations, per_generation, cost, available, None)


def check_billing(db: Session, user: User, files: int, variants: int) -> str | None:
    """Why ``user`` may not run this batch, or None if they may.

    Legacy accounts whose plan has not run out keep the monthly file quota
    exactly as before; everyone else needs an active subscription and enough
    tokens. The message is shown to the user with a 402.
    """

    if not uses_tokens(user):
        return check_allowance(db, user, files * max(1, variants))
    return quote_batch(db, user, files, variants).refusal


class InsufficientTokens(Exception):
    """The deduction was refused because the balance changed since the batch was quoted."""

    def __init__(self, quote: Quote) -> None:
        super().__init__(quote.refusal or "Not enough tokens.")
        self.quote = quote


def _lock_user(db: Session, user: User) -> None:
    """Serialise ledger writes per user for the rest of the transaction.

    An UPDATE that changes nothing still takes the row lock on Postgres and
    the write lock on SQLite, so two requests for the same account cannot
    both read the balance before either has written its deduction. The
    lock is released by the caller's commit or rollback.
    """

    db.execute(
        update(User)
        .where(User.id == user.id)
        .values(token_version=User.token_version)
        .execution_options(synchronize_session=False)
    )


def consume_batch(db: Session, user: User, generations: int, batch_id: str) -> tuple[int, int]:
    """Charge ``generations`` to tokens or complimentary signup generations; commit and return ``(tokens_spent, free_used)``.

    The balance is read again under a per-user lock and the batch is refused
    with ``InsufficientTokens`` when it no longer covers the cost, so two
    batches submitted at once cannot both spend the same allowance.
    """

    if generations <= 0 or not uses_tokens(user):
        return 0, 0

    if user.sub_plan is None:
        try:
            _lock_user(db, user)
            updated = db.execute(
                update(User)
                .where(
                    User.id == user.id,
                    User.billing_mode == TOKENS,
                    User.sub_plan.is_(None),
                    User.free_generations >= generations,
                )
                .values(free_generations=User.free_generations - generations)
                .execution_options(synchronize_session=False)
            ).rowcount
            if updated != 1:
                db.refresh(user)
                quote = quote_batch(db, user, generations, 1)
                if quote.allowed:
                    quote = replace(quote, available=0, refusal="Subscribe to a plan to start generating.")
                raise InsufficientTokens(quote)
            db.commit()
            db.refresh(user)
        except BaseException:
            db.rollback()
            raise
        return 0, generations

    per_generation = generation_cost(user, get_token_plans(db))
    cost = generations * per_generation
    if cost <= 0:
        return 0, 0

    try:
        _lock_user(db, user)
        sub, top = balances(db, user)
        if not subscription_active(user) or cost > sub + top:
            quote = quote_batch(db, user, generations, 1)
            if quote.allowed:  # the period is live but the locked balance says no
                quote = replace(
                    quote,
                    available=max(0, sub + top),
                    refusal=(
                        f"This batch needs {cost} tokens but you have {max(0, sub + top)}. "
                        "Top up or upgrade your plan."
                    ),
                )
            raise InsufficientTokens(quote)
        totals = bucket_totals(db, user)
        noun = "generation" if generations == 1 else "generations"
        note = f"{generations} {noun} x {per_generation} tokens"
        remaining = cost
        for bucket in SPEND_ORDER:
            take = remaining if bucket == TOPUP else min(remaining, max(0, totals[bucket]))
            if take:
                _entry(db, user.id, bucket, "consume", -take, batch_id=batch_id, note=note)
                remaining -= take
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return cost, 0


def consume(db: Session, user: User, generations: int, batch_id: str) -> int:
    """Charge ``generations`` to the user, subscription bucket first, and commit.

    The balance is read again under a per-user lock and the batch is refused
    with ``InsufficientTokens`` when it no longer covers the cost, so two
    batches submitted at once cannot both spend the same tokens. Returns the
    tokens taken. Legacy accounts still on their quota pay nothing.
    """

    tokens_spent, _free_used = consume_batch(db, user, generations, batch_id)
    return tokens_spent


# --------------------------------------------------------------------------
# purchases
# --------------------------------------------------------------------------


def activate_period(
    db: Session,
    user: User,
    plan: TokenPlan,
    *,
    periods: int = 1,
    tokens: int | None = None,
    tokens_per_generation: int | None = None,
    order_id: str | None = None,
    note: str = "",
    now: datetime | None = None,
) -> dict[str, int]:
    """Start a new paid period on ``plan`` (subscribe, renew or change plan).

    The period runs ``period_days`` x ``periods`` from the later of now and
    the old end, so unused days are never lost. The subscription bucket is
    settled first: what is left rolls over up to the new plan's cap when the
    plan is the same or better, the previous one was not cancelled and the
    purchase is within the grace window; the rest is written off. Then the
    tokens are granted: ``tokens`` and ``tokens_per_generation`` as quoted on
    the order when given, else the plan's current figures. Does not commit;
    the caller does.
    """

    now = now or _now()
    rules = get_billing_rules(db)
    plans = get_token_plans(db)
    old_plan = plans.get(user.sub_plan or "")
    old_end = aware(user.sub_period_end)
    leftover, _top = balances(db, user)
    leftover = max(0, leftover)

    rollover = 0
    reason = ""
    if leftover and old_plan is None:
        reason = "no previous plan"
    elif leftover:
        if user.sub_cancelled_at is not None:
            reason = "previous period was cancelled"
        elif plan.price < old_plan.price:
            reason = f"downgrade from {old_plan.label}"
        elif old_end is not None and now > old_end + timedelta(days=rules["grace_days"]):
            reason = f"renewed more than {rules['grace_days']} days after the period ended"
        else:
            rollover = min(leftover, plan.rollover_cap)
            if rollover < leftover:
                reason = f"over the {plan.label} rollover cap of {plan.rollover_cap}"

    # Rolled-over tokens never leave the bucket, so the only ledger row is the
    # write-off of what was lost; the grant's note says what was kept.
    written_off = leftover - rollover
    if written_off:
        _entry(
            db,
            user.id,
            SUBSCRIPTION,
            "expire",
            -written_off,
            order_id=order_id,
            note=f"{written_off} of {leftover} left from the previous period written off"
            + (f": {reason}" if reason else ""),
        )

    # Referral rewards last only while the account stays subscribed.
    if old_plan is not None and (
        user.sub_cancelled_at is not None
        or (old_end is not None and now > old_end + timedelta(days=rules["grace_days"]))
    ):
        write_off_referral(
            db, user, "the previous period was cancelled" if user.sub_cancelled_at else "the subscription lapsed"
        )

    granted = int(tokens) if tokens else plan.tokens * max(1, periods)
    grant_note = (note or f"{plan.label} period") + (f" x{periods}" if periods > 1 else "")
    if rollover:
        grant_note += f" ({rollover} rolled over)"
    _entry(db, user.id, SUBSCRIPTION, "grant", granted, order_id=order_id, note=grant_note)

    base = old_end if old_end is not None and old_end > now else now
    user.billing_mode = TOKENS
    user.sub_plan = plan.id
    user.sub_period_start = now
    user.sub_period_end = base + timedelta(days=rules["period_days"] * max(1, periods))
    user.sub_cancelled_at = None
    user.sub_tokens_per_generation = int(tokens_per_generation or plan.tokens_per_generation)
    return {"granted": granted, "rollover": rollover, "expired": written_off}


def cancel_period(db: Session, user: User, *, immediately: bool, reason: str = "", now: datetime | None = None) -> dict[str, Any]:
    """Cancel the subscription, the same way a customer would or harder. Does not commit.

    * ``immediately=False`` - what the customer's own Cancel does: access runs
      to the end of the paid period and the next purchase gets no rollover.
    * ``immediately=True`` - the period ends now (for a refund). The
      subscription tokens left are written off, as the loss-on-cancel rule
      says; top-up tokens stay on the account but are frozen until the user
      buys a plan again, as they are for any lapsed subscription.
    """

    now = now or _now()
    if user.sub_cancelled_at is None:
        user.sub_cancelled_at = now
    written_off = 0
    if immediately:
        leftover, _top = balances(db, user)
        if leftover > 0:
            written_off = leftover
            _entry(
                db,
                user.id,
                SUBSCRIPTION,
                "expire",
                -leftover,
                note=f"{leftover} subscription tokens written off: cancelled now by admin"
                + (f" ({reason})" if reason else ""),
            )
        write_off_referral(db, user, "subscription cancelled now")
        end = aware(user.sub_period_end)
        if end is None or end > now:
            user.sub_period_end = now
    return {"expired": written_off, "period_end": aware(user.sub_period_end)}


def extend_period(user: User, days: int, now: datetime | None = None) -> datetime:
    """Add ``days`` to the paid period, from its end or from now if it already ended. Does not commit.

    No tokens are granted: the user keeps spending what is on the account.
    A period that had lapsed comes back to life with its subscription tokens,
    which are only written off at the next purchase.
    """

    now = now or _now()
    end = aware(user.sub_period_end)
    base = end if end is not None and end > now else now
    user.sub_period_end = base + timedelta(days=days)
    return user.sub_period_end


def grant_bonus(db: Session, user: User, amount: int, note: str) -> TokenLedger:
    """Give ``amount`` bonus tokens in the top-up bucket (never expire). Does not commit."""

    return _entry(db, user.id, TOPUP, "bonus", amount, note=note)


def apply_topup(
    db: Session,
    user: User,
    plan: TokenPlan,
    amount: int,
    *,
    tokens: int | None = None,
    bonus: int | None = None,
    order_id: str | None = None,
    note: str = "",
) -> dict[str, int]:
    """Credit a top-up of ``amount`` USD. Does not commit.

    ``tokens`` (bonus included) and ``bonus`` are what the order quoted at
    checkout; without them the current rate and bonus table are used.
    """

    if tokens is None:
        bonus = topup_bonus(plan, amount, get_topups(db))
        base = int(amount) * plan.topup_rate
    else:
        bonus = max(0, min(int(tokens), int(bonus or 0)))
        base = int(tokens) - bonus
    label = note or f"${amount:g} top-up on {plan.label}"
    _entry(db, user.id, TOPUP, "topup", base, order_id=order_id, note=label)
    if bonus:
        _entry(db, user.id, TOPUP, "bonus", bonus, order_id=order_id, note=f"bonus for the ${amount:g} top-up")
    return {"tokens": base, "bonus": bonus, "total": base + bonus}


def new_order(
    db: Session,
    user: User,
    kind: str,
    plan: TokenPlan,
    amount: float,
    tokens: int,
    *,
    bonus: int = 0,
    provider: str = "whop",
    coupon_code: str | None = None,
    discount: float = 0.0,
) -> Order:
    """Record a purchase with the credit it was quoted at, so a later settlement applies exactly that.

    ``provider`` names who takes the payment (``'whop'``).
    """

    order = Order(
        id=uuid.uuid4().hex,
        user_id=user.id,
        kind=kind,
        plan_id=plan.id,
        amount_usd=float(amount),
        tokens=int(tokens),
        bonus_tokens=int(bonus),
        tokens_per_generation=plan.tokens_per_generation,
        status="pending",
        provider=provider,
        coupon_code=coupon_code,
        discount_usd=float(discount or 0.0),
    )
    db.add(order)
    db.commit()
    return order


# Statuses a settlement may move to 'paid'. An expired or invalid order was
# never credited, so a payment confirmed after marking it expired/invalid is
# still applied once.
SETTLEABLE = ("pending", "expired", "invalid")


def settle_order(db: Session, order: Order, *, source: str = "Whop", note: str = "", periods: int = 1) -> bool:
    """Apply a paid order exactly once. Returns False when it was already paid.

    Shared by the webhook, the order poll and the admin grant so there is one
    place that moves tokens. The order is claimed with a conditional UPDATE
    (status still settleable -> paid) in the same transaction as the ledger
    rows and the user's period, so a webhook and a poll that overlap, or two
    deliveries of the same event, credit the order once: the second one's
    claim matches no row and it backs off.
    """

    if order.status not in SETTLEABLE:
        return False
    user = db.get(User, order.user_id)
    plans = get_token_plans(db)
    plan = plans.get(order.plan_id)
    if user is None or plan is None:
        void_order(db, order, "invalid", tell_customer=False)
        logger.warning("order %s cannot be applied: user or plan missing", order.id)
        return False

    now = _now()
    paid_late = order.status != "pending"
    # Had the subscription already ended (past the grace window) before this
    # purchase? A partner's commission stops there (see affiliates.py).
    returning = False
    if order.kind == "subscription" and user.sub_plan is not None:
        old_end = aware(user.sub_period_end)
        returning = old_end is not None and now > old_end + timedelta(days=get_billing_rules(db)["grace_days"])
    try:
        claimed = db.execute(
            update(Order)
            .where(Order.id == order.id, Order.status.in_(SETTLEABLE))
            .values(status="paid", paid_at=now, applied_at=now)
            .execution_options(synchronize_session=False)
        ).rowcount
        if claimed != 1:
            db.rollback()
            db.refresh(order)
            return False
        if order.kind == "subscription":
            activate_period(
                db,
                user,
                plan,
                periods=periods,
                tokens=order.tokens,
                tokens_per_generation=order.tokens_per_generation,
                order_id=order.id,
                note=note,
                now=now,
            )
            what = f"{plan.label} period" + (f" x{periods}" if periods > 1 else "")
        else:
            apply_topup(
                db,
                user,
                plan,
                int(round(order.amount_usd)),
                tokens=order.tokens,
                bonus=order.bonus_tokens,
                order_id=order.id,
                note=note,
            )
            what = f"a ${order.amount_usd:g} top-up on {plan.label}"
        db.commit()
    except BaseException:
        db.rollback()  # the claim goes too, so the order stays settleable
        raise
    db.refresh(order)

    if order.amount_usd:
        detail = f"Paid ${order.amount_usd:g} for {what} ({source})"
        if paid_late:
            detail += " - paid after the invoice had expired"
    else:
        detail = f"{what.capitalize()} {note or 'granted'} ({source})"
    log_activity(db, user.id, "payment", detail)
    if order.amount_usd and order.amount_usd > 0:
        # Real money confirmed by the payment provider: tell Meta (no-op unless set up).
        from . import meta_capi
        from .app_settings import currency

        try:
            meta_capi.purchase(order, user.email, currency(db))
        except Exception:  # noqa: BLE001 - tracking must never undo a payment
            logger.exception("Meta Purchase event for order %s failed", order.id)
        from . import notify

        notify.paid(order, user.email, plan.label, currency(db), source, name=user.display_name)
    if order.amount_usd and order.amount_usd > 0:
        # Referral reward clock / partner commission (see affiliates.py).
        from . import affiliates

        try:
            affiliates.on_order_paid(db, order, returning=returning)
        except Exception:  # noqa: BLE001 - the program must never undo a payment
            db.rollback()
            logger.exception("referral bookkeeping for order %s failed", order.id)
    from . import mailer

    if order.kind == "subscription":
        granted = order.tokens or plan.tokens * max(1, periods)
        mailer.plan_activated(db, user, plan.label, granted, order)
    elif order.amount_usd and order.amount_usd > 0:
        mailer.topup_receipt(db, user, order, plan.label)
    return True


def void_order(db: Session, order: Order, status: str, *, tell_customer: bool | None = None) -> bool:
    """Mark a pending order expired or invalid. Paid orders are left alone.

    The buyer gets the "payment did not go through" email when the order is
    marked invalid (provider says invalid, or the admin rejected it), or when
    ``tell_customer`` is True (a cancellation at the provider). A checkout
    that simply timed out unpaid sends nothing.
    """

    if order.status != "pending":
        return False
    order.status = status
    db.commit()
    if tell_customer if tell_customer is not None else status == "invalid":
        from . import mailer

        mailer.payment_failed(db, order)
    return True


# --------------------------------------------------------------------------
# refunds
# --------------------------------------------------------------------------


def refund_asset(asset_id: str) -> int:
    """Give back one generation's tokens for an asset that failed to render.

    Runs when a job fails or stalls on our side, so it opens its own session and
    never raises: a refund that cannot be made is logged and skipped. Jobs that
    were explicitly stopped by the user (`CANCELLED`) are never refunded. Each
    asset is refunded at most once (the ledger note ``refund <asset id>`` is
    the marker). Tokens go back to the bucket they were taken from, the
    subscription bucket first. Returns the tokens refunded.
    """

    try:
        from .db import get_session_factory
        from .schemas import JobStatus
        from .storage import get_store

        asset = get_store().get_asset(asset_id)
        if asset is None or asset.status is JobStatus.CANCELLED:
            return 0
        with get_session_factory()() as db:
            return _refund_in_session(db, asset.batch_id, asset_id)
    except Exception:  # noqa: BLE001 - a missed refund must never break a render
        logger.warning("could not refund tokens for asset %s", asset_id, exc_info=True)
        return 0


def _refund_in_session(db: Session, batch_id: str, asset_id: str) -> int:
    marker = f"refund {asset_id}"
    already = db.execute(
        select(func.count(TokenLedger.id)).where(TokenLedger.batch_id == batch_id, TokenLedger.note == marker)
    ).scalar_one()
    if already:
        return 0

    rows = db.execute(
        select(TokenLedger.user_id, TokenLedger.bucket, TokenLedger.kind, TokenLedger.amount).where(
            TokenLedger.batch_id == batch_id, TokenLedger.kind.in_(("consume", "refund"))
        )
    ).all()
    if not rows:
        record = db.get(BatchRecord, batch_id)
        free_used = int(getattr(record, "free_generations_used", 0) or 0) if record is not None else 0
        if record is None or free_used <= 0:
            return 0  # a legacy batch, or one that was never charged
        trial_marker = f"{batch_id}:{asset_id}"
        already_trial = db.execute(
            select(func.count(ActivityEvent.id)).where(
                ActivityEvent.user_id == record.user_id,
                ActivityEvent.kind == "trial_refund",
                ActivityEvent.detail == trial_marker,
            )
        ).scalar_one()
        if already_trial:
            return 0
        batch_refunds = db.execute(
            select(func.count(ActivityEvent.id)).where(
                ActivityEvent.user_id == record.user_id,
                ActivityEvent.kind == "trial_refund",
                ActivityEvent.detail.startswith(f"{batch_id}:"),
            )
        ).scalar_one()
        if batch_refunds >= free_used:
            return 0
        db.execute(
            update(User)
            .where(User.id == record.user_id)
            .values(free_generations=User.free_generations + 1)
            .execution_options(synchronize_session=False)
        )
        db.add(ActivityEvent(user_id=record.user_id, kind="trial_refund", detail=trial_marker))
        db.commit()
        return 1

    user_id = rows[0][0]
    consumed = {bucket: 0 for bucket in SPEND_ORDER}
    refunded = {bucket: 0 for bucket in SPEND_ORDER}
    for _uid, bucket, kind, amount in rows:
        if kind == "consume":
            consumed[bucket] += -int(amount)
        else:
            refunded[bucket] += int(amount)
    total = sum(consumed.values())

    record = db.get(BatchRecord, batch_id)
    generations = record.asset_count if record and record.asset_count else 0
    if not generations:
        from .storage import get_store

        generations = len(get_store().list_asset_ids(batch_id))
    per_generation = total // generations if generations else 0
    if per_generation <= 0:
        return 0

    remaining = per_generation
    for bucket in SPEND_ORDER:
        room = consumed[bucket] - refunded[bucket]
        give = min(remaining, max(0, room))
        if give:
            _entry(db, user_id, bucket, "refund", give, batch_id=batch_id, note=marker)
            remaining -= give
    db.commit()
    return per_generation - remaining


# --------------------------------------------------------------------------
# client payloads
# --------------------------------------------------------------------------


def subscription_summary(db: Session, user: User, now: datetime | None = None) -> dict[str, Any] | None:
    """The ``subscription`` block of the client payload, or None if never subscribed."""

    if user.sub_plan is None:
        return None
    now = now or _now()
    rules = get_billing_rules(db)
    plans = get_token_plans(db)
    plan = plans.get(user.sub_plan)
    return {
        "plan_id": user.sub_plan,
        "plan_label": plan.label if plan else user.sub_plan,
        "price": plan.price if plan else 0.0,
        "tokens_per_generation": generation_cost(user, plans),
        "period_start": aware(user.sub_period_start),
        "period_end": aware(user.sub_period_end),
        "active": subscription_active(user, now),
        "days_left": days_left(user, now),
        "cancelled": user.sub_cancelled_at is not None,
        "grace_until": grace_until(user, rules),
        "in_grace": in_grace(user, rules, now),
    }


def balance_summary(db: Session, user: User, now: datetime | None = None) -> dict[str, Any]:
    now = now or _now()
    totals = bucket_totals(db, user)
    sub, top, ref = totals[SUBSCRIPTION], totals[TOPUP], totals[REFERRAL]
    active = subscription_active(user, now)
    usable = max(0, sub + top + ref) if active else 0
    per_generation = generation_cost(user, get_token_plans(db))
    return {
        "subscription_tokens": sub,
        "topup_tokens": top,
        "referral_tokens": ref,
        "usable_tokens": usable,
        "generations_left": usable // per_generation if per_generation else 0,
        "frozen_topup": top > 0 and not active,
    }


def billing_alerts(db: Session, user: User, now: datetime | None = None) -> list[dict[str, str]]:
    """In-app reminders for the workspace banner and the plan page."""

    now = now or _now()
    if not uses_tokens(user, now):
        return []
    alerts: list[dict[str, str]] = []
    subscription = subscription_summary(db, user, now)
    if subscription is None:
        free_left = free_generations_available(user)
        if free_left > 0:
            noun = "generation" if free_left == 1 else "generations"
            alerts.append(
                {
                    "level": "info",
                    "code": "free_trial",
                    "text": (
                        f"You have {free_left} free {noun} left to test ProteusFlow. "
                        "Subscribe to Starter, Pro, or Max to unlock full monthly volume."
                    ),
                }
            )
        else:
            alerts.append(
                {"level": "danger", "code": "no_subscription", "text": "Subscribe to a plan to start generating."}
            )
        return alerts

    label = subscription["plan_label"]
    end = subscription["period_end"]
    if not subscription["active"]:
        until = subscription["grace_until"]
        grace_left = max(0, math.ceil((until - now).total_seconds() / 86400)) if until else 0
        text = f"Your {label} period ended on {end:%d %b %Y}."
        if grace_left:
            noun = "day" if grace_left == 1 else "days"
            text += f" Renew within {grace_left} {noun} to keep your rolled-over tokens."
        else:
            text += " Renew to continue."
        alerts.append({"level": "danger", "code": "ended", "text": text})
        return alerts

    if subscription["cancelled"]:
        alerts.append(
            {
                "level": "info",
                "code": "cancelled",
                "text": f"Your subscription is cancelled and ends on {end:%d %b %Y}. Buy a plan to keep going.",
            }
        )
    left = subscription["days_left"]
    if left <= 5:
        noun = "day" if left == 1 else "days"
        alerts.append(
            {
                "level": "warning",
                "code": "ends_soon",
                "text": f"Your {label} period ends in {left} {noun} ({end:%d %b %Y}). Renew to keep your tokens rolling over.",
            }
        )
    balance = balance_summary(db, user, now)
    if balance["generations_left"] < 2:
        alerts.append(
            {
                "level": "warning",
                "code": "low_tokens",
                "text": f"You have {balance['usable_tokens']} tokens left ({balance['generations_left']} generations). Top up or upgrade.",
            }
        )
    return alerts
