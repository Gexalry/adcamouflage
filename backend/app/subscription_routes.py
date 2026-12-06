"""What a signed-in client sees about their own plan: usage, history and options.

Token accounts (see app/tokens.py) get their subscription, balance, the plan
cards and the top-up picker here; purchases go through app/billing_routes.py.
Legacy accounts keep the monthly-quota fields, and may still ask the admin
for another legacy plan, which only records a request in the activity log.
"""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .accounts import require_studio_user
from .activity import log_activity
from .app_settings import currency
from .billing_routes import available_providers, provider_label
from .config import settings
from .db import ActivityEvent, BatchRecord, User, get_db
from .plans import (
    aware,
    get_plans,
    month_start,
    plan_expired,
    plan_label,
    usage_window_start,
    used_this_month,
)
from .teams import TeamOut, team_summary, billing_account
from .plan_features import locked_features
from .tokens import (
    balance_summary,
    billing_alerts,
    free_generations_available,
    get_billing_rules,
    get_token_plans,
    get_topups,
    subscription_summary,
    topup_options,
)

router = APIRouter(prefix="/api/v1/auth", tags=["subscription"])

DAILY_DAYS = 30
HISTORY_MONTHS = 6
REQUEST_KIND = "plan_request"
# A second request for the same plan inside this window is not logged again.
REQUEST_COOLDOWN = timedelta(hours=24)


class PlanOption(BaseModel):
    id: str
    label: str
    monthly_quota: int | None
    price: float


class DayUsage(BaseModel):
    day: date
    value: int


class MonthUsage(BaseModel):
    month: str  # "2026-10"
    files: int
    batches: int


class PlanRequestOut(BaseModel):
    plan_id: str
    plan_label: str
    created_at: datetime


class TokenSubscription(BaseModel):
    plan_id: str
    plan_label: str
    price: float
    tokens_per_generation: int
    period_start: datetime | None
    period_end: datetime | None
    active: bool
    days_left: int
    cancelled: bool
    grace_until: datetime | None
    in_grace: bool


class TokenBalance(BaseModel):
    subscription_tokens: int
    topup_tokens: int
    usable_tokens: int
    generations_left: int
    # Top-up tokens are kept but unusable while the subscription has lapsed.
    frozen_topup: bool


class TokenPlanCard(BaseModel):
    id: str
    label: str
    price: float
    tokens: int
    tokens_per_generation: int
    generations: int
    price_per_generation: float
    rollover_months: int
    rollover_cap: int
    topup_rate: int
    seats: int = 1
    # Render-setting groups the plan includes (full_engine, metadata_wipe).
    features: dict[str, bool] = {}


class TopupOption(BaseModel):
    amount: int
    tokens: int
    bonus: int
    total: int
    generations: int


class Topups(BaseModel):
    amounts: list[int]
    # For the user's current plan; empty until they have one.
    options: list[TopupOption]


class Alert(BaseModel):
    level: str  # info | warning | danger
    code: str  # no_subscription | ends_soon | ended | low_tokens | cancelled
    text: str


class PaymentProvider(BaseModel):
    id: str  # whop
    label: str


class Subscription(BaseModel):
    plan: PlanOption
    # The limit on this account, which an admin may have set apart from the plan's.
    monthly_quota: int | None
    currency: str
    used_this_month: int
    left_this_month: int | None
    # Where this month's count started (the 1st, or a manual reset by support).
    window_start: datetime
    resets_at: datetime
    # A straight-line guess at the month's total from the pace so far.
    projected_this_month: int
    plan_expires_at: datetime | None
    plan_expired: bool
    member_since: datetime
    files_total: int
    batches_total: int
    favourite_preset: str | None
    daily: list[DayUsage]
    monthly: list[MonthUsage]
    plans: list[PlanOption]
    pending_request: PlanRequestOut | None
    retention_hours: int
    # --- token billing ------------------------------------------------------
    billing_mode: str = "legacy"
    subscription: TokenSubscription | None = None
    balance: TokenBalance
    token_plans: list[TokenPlanCard]
    topups: Topups
    # The providers the owner has set up, in the order to offer them; the
    # plan page shows a picker when there is more than one.
    payment_providers: list[PaymentProvider]
    payments_enabled: bool
    grace_days: int
    alerts: list[Alert]
    # Seats and members; a member's subscription, balance and alerts above are the owner's.
    team: TeamOut | None = None
    # Render-setting groups the paying plan does not include; the workspace
    # shows their controls locked and the render API switches them off.
    locked_features: list[str] = []
    # Complimentary (admin-given) generations usable before a user's first paid plan.
    free_generations: int = 0
    free_generations_total: int = 0


class PlanRequestIn(BaseModel):
    plan_id: str = Field(max_length=32)
    note: str = Field(default="", max_length=500)


def _next_month(start: datetime) -> datetime:
    return (start + timedelta(days=32)).replace(day=1)


def _month_key(value: datetime) -> str:
    return f"{value.year:04d}-{value.month:02d}"


def _pending_request(db: Session, user: User) -> PlanRequestOut | None:
    since = datetime.now(timezone.utc) - REQUEST_COOLDOWN
    row = db.execute(
        select(ActivityEvent)
        .where(ActivityEvent.user_id == user.id, ActivityEvent.kind == REQUEST_KIND)
        .order_by(ActivityEvent.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    if row is None or aware(row.created_at) < since:
        return None
    # The detail starts with the plan id in brackets, e.g. "[pro] Asked for ...".
    plan_id = row.detail[1 : row.detail.find("]")] if row.detail.startswith("[") else ""
    # Once the admin has moved them there, the request is settled.
    if not plan_id or (plan_id == user.plan and not plan_expired(user)):
        return None
    return PlanRequestOut(
        plan_id=plan_id,
        plan_label=plan_label(get_plans(db), plan_id),
        created_at=aware(row.created_at),
    )


@router.get("/subscription", response_model=Subscription)
def subscription(user: User = Depends(require_studio_user), db: Session = Depends(get_db)) -> Subscription:
    now = datetime.now(timezone.utc)
    plans = get_plans(db)
    current = plans.get(user.plan)
    plan = (
        PlanOption(id=current.id, label=current.label, monthly_quota=current.monthly_quota, price=current.price)
        if current
        else PlanOption(id=user.plan, label=user.plan, monthly_quota=user.monthly_quota, price=0)
    )

    used = used_this_month(db, user, now)
    left = None if user.monthly_quota is None else max(0, user.monthly_quota - used)
    window = usage_window_start(user, now)
    resets = _next_month(month_start(now))

    elapsed_days = max(1.0, (now - month_start(now)).total_seconds() / 86400)
    month_days = (resets - month_start(now)).days
    projected = round(used / elapsed_days * month_days) if used else 0

    history_start = month_start(now)
    for _ in range(HISTORY_MONTHS - 1):
        history_start = month_start(history_start - timedelta(days=1))
    today = now.date()
    daily_start = today - timedelta(days=DAILY_DAYS - 1)

    rows = db.execute(
        select(BatchRecord.asset_count, BatchRecord.preset, BatchRecord.created_at).where(
            BatchRecord.user_id == user.id
        )
    ).all()

    per_day: Counter[date] = Counter()
    month_files: Counter[str] = Counter()
    month_batches: Counter[str] = Counter()
    presets: Counter[str] = Counter()
    files_total = 0
    for count, preset, created in rows:
        created = aware(created)
        files_total += count
        presets[preset] += 1
        if created >= history_start:
            key = _month_key(created)
            month_files[key] += count
            month_batches[key] += 1
        if created.date() >= daily_start:
            per_day[created.date()] += count

    monthly: list[MonthUsage] = []
    cursor = history_start
    for _ in range(HISTORY_MONTHS):
        key = _month_key(cursor)
        monthly.append(MonthUsage(month=key, files=month_files[key], batches=month_batches[key]))
        cursor = _next_month(cursor)

    return Subscription(
        plan=plan,
        monthly_quota=user.monthly_quota,
        currency=currency(db),
        used_this_month=used,
        left_this_month=left,
        window_start=window,
        resets_at=resets,
        projected_this_month=projected,
        plan_expires_at=aware(user.plan_expires_at),
        plan_expired=plan_expired(user, now),
        member_since=aware(user.created_at),
        files_total=files_total,
        batches_total=len(rows),
        favourite_preset=presets.most_common(1)[0][0] if presets else None,
        daily=[
            DayUsage(day=daily_start + timedelta(days=offset), value=per_day[daily_start + timedelta(days=offset)])
            for offset in range(DAILY_DAYS)
        ],
        monthly=monthly,
        plans=[
            PlanOption(id=p.id, label=p.label, monthly_quota=p.monthly_quota, price=p.price) for p in plans.values()
        ],
        pending_request=_pending_request(db, user),
        retention_hours=settings.retention_hours,
        **_token_fields(db, user, now),
    )


def _token_fields(db: Session, user: User, now: datetime) -> dict[str, Any]:
    token_plans = get_token_plans(db)
    topups = get_topups(db)
    # A seated team member sees (and spends) the owner's plan and tokens.
    payer = billing_account(db, user)
    current = token_plans.get(payer.sub_plan or "")
    providers = [{"id": p, "label": provider_label(p)} for p in available_providers()]
    return {
        "billing_mode": payer.billing_mode,
        "subscription": subscription_summary(db, payer, now),
        "balance": balance_summary(db, payer, now),
        "token_plans": [p.as_dict() for p in token_plans.values()],
        "topups": {"amounts": topups["amounts"], "options": topup_options(current, topups)},
        "payment_providers": providers,
        "payments_enabled": bool(providers),
        "grace_days": get_billing_rules(db)["grace_days"],
        "alerts": billing_alerts(db, payer, now),
        "team": team_summary(db, user),
        "locked_features": locked_features(db, user),
        "free_generations": free_generations_available(payer),
        # What this account was actually given (new sign-ups get none).
        "free_generations_total": max(int(payer.free_generations_granted or 0), free_generations_available(payer)),
    }


@router.post("/plan-request", response_model=PlanRequestOut, status_code=status.HTTP_201_CREATED)
def request_plan(
    payload: PlanRequestIn,
    user: User = Depends(require_studio_user),
    db: Session = Depends(get_db),
) -> PlanRequestOut:
    plans = get_plans(db)
    target = plans.get(payload.plan_id)
    if target is None:
        raise HTTPException(status_code=422, detail="That plan does not exist.")
    if target.id == user.plan and not plan_expired(user):
        raise HTTPException(status_code=409, detail="You are already on this plan.")

    pending = _pending_request(db, user)
    if pending and pending.plan_id == target.id:
        return pending

    verb = "renew" if target.id == user.plan else "move to"
    note = " ".join(payload.note.split())
    detail = f"[{target.id}] Asked to {verb} {target.label} (from {plan_label(plans, user.plan)})"
    if note:
        detail += f": {note}"
    log_activity(db, user.id, REQUEST_KIND, detail)
    return PlanRequestOut(plan_id=target.id, plan_label=target.label, created_at=datetime.now(timezone.utc))
