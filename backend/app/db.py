"""Database engine, session handling and ORM models.

SQLite is the default so the app runs with no setup at all; production points
``ADCAM_DATABASE_URL`` at Postgres and nothing else changes.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Iterator

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    func,
    inspect,
    text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker

from .config import settings

logger = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Stored lower-cased and unique, so sign-in is case-insensitive.
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Bumped on password change so every existing session token stops
    # validating - this is what makes "sign out everywhere" work.
    token_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # --- admin & subscription ------------------------------------------------
    # Admins can open /admin. ADCAM_ADMIN_EMAILS also grants it, which is how
    # the very first admin is created.
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # "customer" gets full studio access; "affiliate" only gets their partner dashboard.
    account_role: Mapped[str] = mapped_column(String(24), default="customer", nullable=False)
    # A label from plans.PLANS; the quota below is what is actually enforced.
    plan: Mapped[str] = mapped_column(String(32), default="unlimited", nullable=False)
    # Files a user may process per calendar month. None means unlimited.
    monthly_quota: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # After this moment the user cannot start new batches until it is extended.
    plan_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Usage is counted from the later of this and the start of the month, so an
    # admin can hand back a user's allowance mid-month.
    usage_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Private notes the admin keeps about this customer.
    admin_notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    # --- token billing (see app/tokens.py) -----------------------------------
    # 'legacy' keeps the monthly file quota above; 'tokens' is the paid
    # 30-day subscription with a token balance. Accounts that predate token
    # billing stay legacy until they buy a plan; new sign-ups start on tokens.
    billing_mode: Mapped[str] = mapped_column(String(16), default="legacy", nullable=False)
    # The plan of the current (or last) paid period; None = never subscribed.
    sub_plan: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sub_period_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The subscription is active while now < sub_period_end.
    sub_period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set when the user cancels; access runs to sub_period_end, then no rollover.
    sub_cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Snapshot of the plan's tokens_per_generation at purchase, used to price
    # every batch for the rest of the period even if the admin reprices plans.
    sub_tokens_per_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Whop recurring membership id (`mem_...`) from the customer's subscription checkout.
    whop_membership_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    # Complimentary generations an admin gave this account before its first paid plan (sign-ups get none).
    free_generations: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    # Free generations ever granted to this account (sign-up plus the one-time
    # grant to existing accounts), so a grant is never given twice.
    free_generations_granted: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    # Where the account came from at sign-up: "meta" (Facebook / Instagram ads) or "" (see app/ad_source.py),
    # plus the ad's UTM tags for the admin.
    signup_source: Mapped[str] = mapped_column(String(24), default="", server_default="", nullable=False, index=True)
    signup_utm: Mapped[str] = mapped_column(String(300), default="", server_default="", nullable=False)

    # Set when the user unsubscribes from group emails (Admin > Customer
    # emails > Send to a group). Account emails (welcome, receipts,
    # reminders) still go out.
    email_opt_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- sign-in ---------------------------------------------------------------
    # False until the owner types the code we emailed them. Accounts that
    # existed before verification was added are treated as verified (the added
    # column defaults to TRUE); new sign-ups start unverified and the ORM
    # always writes this column, so the database default never applies to them.
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    batches: Mapped[list["BatchRecord"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", lazy="selectin"
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<User {self.id} {self.email}>"


class AuthCode(Base):
    """A one-time 6-digit code sent by email (sign-up, password reset, changes).

    Only a keyed hash of the code is kept. A code works once, for a few
    minutes, and only for a handful of wrong guesses.
    """

    __tablename__ = "auth_codes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    # verify | reset | password | email
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # For an email change: the new address the code was sent to.
    target: Mapped[str | None] = mapped_column(String(320), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OAuthIdentity(Base):
    """A Google account that can sign in to a user."""

    __tablename__ = "oauth_identities"
    __table_args__ = (UniqueConstraint("provider", "subject", name="uq_oauth_identity"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)  # google
    # The provider's stable id for the person ("sub"); emails can change.
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class KnownDevice(Base):
    """A browser + system a user has signed in from, for the new sign-in alert."""

    __tablename__ = "known_devices"
    __table_args__ = (UniqueConstraint("user_id", "fingerprint", name="uq_known_device"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    label: Mapped[str] = mapped_column(String(200), default="", nullable=False)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class BatchRecord(Base):
    """A durable record of a submitted batch.

    Live progress lives in Redis and expires with the retention window; this
    table is what lets a signed-in user still see their history afterwards.
    """

    __tablename__ = "batches"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    asset_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    preset: Mapped[str] = mapped_column(String(32), default="balanced", nullable=False)
    options_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    free_generations_used: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False, index=True
    )

    user: Mapped[User] = relationship(back_populates="batches")


class TeamMember(Base):
    """A seat on another account's plan: the member spends the owner's tokens.

    The owner adds people by email, so a seat can be filled before the
    person signs up; it takes effect as soon as an account with that email
    exists. One email belongs to at most one team. Each member keeps their
    own sign-in, batches and history; only the token balance is shared.
    """

    __tablename__ = "team_members"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # Lower-cased, like users.email.
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False
    )


class AppSetting(Base):
    """Settings an admin changes from the panel, stored as JSON per key."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class TokenLedger(Base):
    """One signed movement of tokens. A user's balance is the sum per bucket.

    ``bucket`` is 'subscription' (granted each period, subject to rollover) or
    'topup' (bought extra, never expires, frozen while the subscription lapses).
    ``kind`` says why: grant, rollover, expire, topup, bonus, consume, refund
    or admin. Nothing in this table is ever updated or deleted, so the history
    an admin sees is exactly what happened.
    """

    __tablename__ = "token_ledger"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    bucket: Mapped[str] = mapped_column(String(16), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    batch_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    order_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    note: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False, index=True
    )


class Order(Base):
    """A purchase: a subscription period or a top-up, paid through BTCPay or Volet.

    ``status`` moves pending -> paid, or pending -> expired / invalid when
    the invoice lapses or the provider reports a cancellation; a payment the
    provider confirms late still moves it to paid. A paid order is applied
    to the ledger exactly once: settlement claims the row with a conditional
    UPDATE in the same transaction as the ledger rows, so a notification
    delivered twice, or a webhook and a poll that overlap, credit it once.
    """

    __tablename__ = "orders"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # subscription | topup
    plan_id: Mapped[str] = mapped_column(String(32), nullable=False)
    amount_usd: Mapped[float] = mapped_column(Float, nullable=False)
    # What the buyer was quoted at checkout and is credited at settlement,
    # whatever the admin changes in between: tokens (bonus included), the
    # bonus part of that, and the per-generation price of the period.
    tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    bonus_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    tokens_per_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False, index=True)
    btcpay_invoice_id: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)
    # Which payment provider takes the money (currently 'whop'). Legacy rows
    # may carry older provider names and remain readable.
    provider: Mapped[str] = mapped_column(String(16), default="whop", server_default="whop", nullable=False)
    # The provider's own id for the payment (Whop payment id `pay_...`).
    provider_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Whop membership id (`mem_...`) when the payment is for a subscription.
    whop_membership_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    # Whop plan/variant id (`plan_...`) actually presented at checkout (base or discounted).
    whop_plan_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # JSON: the buyer's Meta attribution data from checkout, so the Purchase
    # sent when the payment is confirmed can be matched to the ad click.
    tracking: Mapped[str | None] = mapped_column(Text, nullable=True)
    checkout_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False, index=True
    )
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When the order poll last asked BTCPay about this invoice (throttles the poll).
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Referral / partner coupon applied at checkout (first payment only):
    # the code, and how much came off the list price. ``amount_usd`` is
    # what the customer actually pays.
    coupon_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # Hash of the payer's account when the provider tells us (Volet's wallet),
    # so a referrer paying for their own "friend" is caught.
    payer_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    discount_usd: Mapped[float] = mapped_column(Float, default=0.0, server_default="0", nullable=False)


class RefundRequest(Base):
    """A customer asking for their money back on one paid order (see app/refunds.py).

    The app never moves money: the owner refunds through the payment provider,
    then Approve here marks the order refunded and takes back what it gave.
    ``status`` is pending -> approved | rejected, or withdrawn by the customer.
    """

    __tablename__ = "refund_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[str] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), index=True, nullable=False
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    reason: Mapped[str] = mapped_column(String(40), nullable=False)
    details: Mapped[str] = mapped_column(Text, default="", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False, index=True)
    # Tokens from this order the customer had already used when they asked.
    tokens_used: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Unused tokens remaining on the account from this order when requested,
    # and the prorated USD refund owed strictly for those remaining tokens.
    tokens_remaining: Mapped[int | None] = mapped_column(Integer, nullable=True)
    refund_amount_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    # What the owner wrote back (shown to the customer on a rejection).
    admin_note: Mapped[str] = mapped_column(Text, default="", nullable=False)
    tokens_removed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Where the customer wants the money back: refunds.NETWORKS id + wallet.
    refund_network: Mapped[str | None] = mapped_column(String(32), nullable=True)
    refund_address: Mapped[str | None] = mapped_column(String(120), nullable=True)
    # The transaction hash / reference of the refund the owner sent.
    refund_tx: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False, index=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(320), nullable=True)


# --------------------------------------------------------------------------
# referral and partner program (see app/affiliates.py)
# --------------------------------------------------------------------------


class ReferralCode(Base):
    """A link/coupon code. ``channel`` is 'friend' (any subscriber) or 'partner' (approved creator)."""

    __tablename__ = "referral_codes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    code: Mapped[str] = mapped_column(String(40), unique=True, index=True, nullable=False)
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    # active | disabled
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AffiliatePartner(Base):
    """A creator's partner application and, once approved, their partnership."""

    __tablename__ = "affiliate_partners"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    # pending | approved | rejected | suspended
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False, index=True)
    full_name: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    contact_email: Mapped[str] = mapped_column(String(254), default="", nullable=False)
    social_links_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    requested_code: Mapped[str] = mapped_column(String(40), default="", nullable=False)
    affiliate_link: Mapped[str] = mapped_column(String(500), default="", nullable=False)
    audience: Mapped[str] = mapped_column(Text, default="", nullable=False)
    payout_method: Mapped[str] = mapped_column(String(40), default="", nullable=False)
    payout_address: Mapped[str] = mapped_column(String(300), default="", nullable=False)
    admin_note: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ReferralClick(Base):
    __tablename__ = "referral_clicks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code_id: Mapped[int] = mapped_column(ForeignKey("referral_codes.id", ondelete="CASCADE"), index=True, nullable=False)
    device_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    ip_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False, index=True)


class Referral(Base):
    """One referred customer. Each customer belongs to one referral (one channel) only.

    ``status``: signed_up -> waiting (paid, reward on hold) -> rewarded, for
    friends; signed_up -> active (paying) for partner customers. Or blocked
    (self-referral check), capped (over the monthly reward cap), void.
    """

    __tablename__ = "referrals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    referred_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True, index=True, nullable=False
    )
    referrer_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    code_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    code: Mapped[str] = mapped_column(String(40), nullable=False)
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="signed_up", nullable=False, index=True)
    # 'link' or 'coupon' - how the attribution was made.
    source: Mapped[str] = mapped_column(String(16), default="link", nullable=False)
    flags: Mapped[str] = mapped_column(Text, default="", nullable=False)
    device_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    ip_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    first_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    first_paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reward_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reward_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reward_given_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The sign-up reward: paid once per referred friend (when their email is
    # confirmed), to whoever referred them at that moment.
    signup_reward_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    signup_reward_given_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    signup_reward_referrer_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    void_reason: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class AffiliateCommission(Base):
    """A partner's share of one paid order. Negative rows claw back a refunded, already paid commission.

    ``status``: pending (inside the hold) / payable (computed from
    ``payable_at``) / paid / void. The rate comes from the partner's tier
    for the order's month; ``commission_usd`` is fixed when it is paid out.
    """

    __tablename__ = "affiliate_commissions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    partner_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    referral_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    customer_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    order_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), default="sale", nullable=False)  # sale | clawback
    amount_usd: Mapped[float] = mapped_column(Float, nullable=False)
    month: Mapped[str] = mapped_column(String(7), index=True, nullable=False)  # YYYY-MM of the payment
    rate_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    commission_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False, index=True)
    payable_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    payout_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    void_reason: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AffiliatePayout(Base):
    """Money the owner sent a partner by hand, recorded from Admin > Affiliates."""

    __tablename__ = "affiliate_payouts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    partner_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    amount_usd: Mapped[float] = mapped_column(Float, nullable=False)
    method: Mapped[str] = mapped_column(String(40), default="", nullable=False)
    reference: Mapped[str] = mapped_column(String(300), default="", nullable=False)
    note: Mapped[str] = mapped_column(Text, default="", nullable=False)
    admin_email: Mapped[str] = mapped_column(String(320), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AffiliatePayoutRequest(Base):
    """A partner's withdrawal request once payable earnings reach the minimum threshold."""

    __tablename__ = "affiliate_payout_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    partner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    amount_usd: Mapped[float] = mapped_column(Float, nullable=False)
    method: Mapped[str] = mapped_column(String(40), default="", nullable=False)
    address: Mapped[str] = mapped_column(String(300), default="", nullable=False)
    note: Mapped[str] = mapped_column(Text, default="", nullable=False)
    # pending | paid | rejected | cancelled
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False, index=True)
    payout_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    reference: Mapped[str] = mapped_column(String(300), default="", nullable=False)
    admin_note: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UserDevice(Base):
    """A browser (random id kept in local storage) and network an account used, hashed. For the self-referral check."""

    __tablename__ = "user_devices"
    __table_args__ = (UniqueConstraint("user_id", "device_hash", "ip_hash", name="uq_user_device"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    device_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False, index=True)
    ip_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False, index=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class RenderStat(Base):
    """What one rendered output cost us to make and deliver: worker time and bytes sent."""

    __tablename__ = "render_stats"

    asset_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    user_id: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    kind: Mapped[str] = mapped_column(String(16), default="video", nullable=False)
    resolution: Mapped[str] = mapped_column(String(24), default="", nullable=False)
    duration_seconds: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    render_seconds: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    output_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    downloads: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    downloaded_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False, index=True)


class ActivityEvent(Base):
    """One line in the admin activity feed: a sign-up, sign-in, batch or change."""

    __tablename__ = "activity"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    detail: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False, index=True
    )


class AdminAudit(Base):
    """One admin action on a customer's plan or tokens: who did what, to whom, when.

    Ids are plain integers (no foreign keys) and the emails are copied in, so
    the trail survives the account being deleted and never blocks a delete.
    """

    __tablename__ = "admin_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    admin_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    admin_email: Mapped[str] = mapped_column(String(320), default="", nullable=False)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    user_email: Mapped[str] = mapped_column(String(320), default="", nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    detail: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False, index=True
    )


class EmailCampaign(Base):
    """One group email an admin sent: who it went to and how far sending got.

    ``status`` is sending -> done, or cancelled when the admin stops it. The
    per-person rows in ``email_recipients`` are the source of truth; the
    counts here are refreshed as sending moves on.
    """

    __tablename__ = "email_campaigns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    admin_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    admin_email: Mapped[str] = mapped_column(String(320), default="", nullable=False)
    audience: Mapped[str] = mapped_column(Text, default="", nullable=False)
    subject: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    button: Mapped[str] = mapped_column(String(60), default="", server_default="", nullable=False)
    # Draw the button large and full width (the free-trial follow-up email).
    big_button: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="sending", nullable=False, index=True)
    total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sent: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    skipped: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False, index=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class EmailRecipient(Base):
    """One person in a group email. (campaign, user) is unique, so nobody gets it twice."""

    __tablename__ = "email_recipients"
    __table_args__ = (UniqueConstraint("campaign_id", "user_id", name="uq_email_recipient"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    campaign_id: Mapped[int] = mapped_column(
        ForeignKey("email_campaigns.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # No foreign key: the row stays when the account is deleted.
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    # pending | sending | sent | failed | skipped
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False, index=True)
    error: Mapped[str] = mapped_column(String(300), default="", nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)


class SupportThread(Base):
    """A conversation between a signed-in user, the ProteusFlow AI bot, and a live admin agent."""

    __tablename__ = "support_threads"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # 'bot' | 'escalated' | 'agent_active' | 'resolved'
    status: Mapped[str] = mapped_column(String(24), default="bot", nullable=False, index=True)
    bot_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    issue_summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    escalated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    unread_admin: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    unread_user: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False, index=True
    )


class SupportMessage(Base):
    """One message (text and/or screenshot/video recording) inside a support thread."""

    __tablename__ = "support_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    thread_id: Mapped[int] = mapped_column(
        ForeignKey("support_threads.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # 'user' | 'bot' | 'agent' | 'system'
    sender_role: Mapped[str] = mapped_column(String(16), nullable=False)
    sender_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    body: Mapped[str] = mapped_column(Text, default="", nullable=False)
    attachment_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    attachment_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    attachment_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attachment_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    suggestions_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now(), nullable=False, index=True
    )



_engine: Engine | None = None
_SessionFactory: sessionmaker[Session] | None = None


def _build_engine() -> Engine:
    url = settings.resolved_database_url
    connect_args: dict[str, object] = {}
    kwargs: dict[str, object] = {"pool_pre_ping": True, "future": True}

    if url.startswith("sqlite"):
        # FastAPI serves requests from a thread pool, so the connection must be
        # allowed to move between threads.
        connect_args["check_same_thread"] = False
        settings.storage_root.mkdir(parents=True, exist_ok=True)
    else:
        kwargs["pool_size"] = 5
        kwargs["max_overflow"] = 10
        # Fail a stuck connect fast so the startup retry loop can take over
        # rather than hanging past the platform healthcheck window. psycopg and
        # most other DBAPI drivers accept connect_timeout (in seconds).
        connect_args["connect_timeout"] = settings.db_connect_timeout

    engine = create_engine(url, connect_args=connect_args, **kwargs)

    if url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_connection, _record):  # type: ignore[no-untyped-def]
            cursor = dbapi_connection.cursor()
            # WAL keeps reads from blocking writes; foreign keys are off by
            # default in SQLite and the cascade delete depends on them.
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.close()

    return engine


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = _build_engine()
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    global _SessionFactory
    if _SessionFactory is None:
        _SessionFactory = sessionmaker(bind=get_engine(), autoflush=False, expire_on_commit=False)
    return _SessionFactory


# Columns added to tables that already exist in deployed databases. create_all
# only creates missing tables, so these are added by hand on start. Each entry
# is (table, column, SQL type and default).
_ADDED_COLUMNS: list[tuple[str, str, str]] = [
    ("users", "is_admin", "BOOLEAN NOT NULL DEFAULT FALSE"),
    # Accounts that existed before plans were introduced keep working as they
    # did: unlimited, until an admin moves them onto a plan.
    ("users", "plan", "VARCHAR(32) NOT NULL DEFAULT 'unlimited'"),
    ("users", "monthly_quota", "INTEGER"),
    ("users", "plan_expires_at", "TIMESTAMP WITH TIME ZONE"),
    ("users", "usage_reset_at", "TIMESTAMP WITH TIME ZONE"),
    ("users", "last_seen_at", "TIMESTAMP WITH TIME ZONE"),
    ("users", "admin_notes", "TEXT"),
    # Token billing. Rows that exist before the upgrade are legacy accounts and
    # keep their monthly quota; the register route puts new sign-ups on tokens.
    ("users", "billing_mode", "VARCHAR(16) NOT NULL DEFAULT 'legacy'"),
    ("users", "sub_plan", "VARCHAR(32)"),
    ("users", "sub_period_start", "TIMESTAMP WITH TIME ZONE"),
    ("users", "sub_period_end", "TIMESTAMP WITH TIME ZONE"),
    ("users", "sub_cancelled_at", "TIMESTAMP WITH TIME ZONE"),
    ("users", "sub_tokens_per_generation", "INTEGER"),
    ("orders", "bonus_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("orders", "tokens_per_generation", "INTEGER"),
    ("orders", "checked_at", "TIMESTAMP WITH TIME ZONE"),
    # Second payment provider (Volet). Every order before it was a BTCPay one.
    ("orders", "provider", "VARCHAR(16) NOT NULL DEFAULT 'btcpay'"),
    ("orders", "provider_ref", "VARCHAR(128)"),
    # Meta ad attribution captured at checkout (consent, _fbp/_fbc, ip, agent).
    ("orders", "tracking", "TEXT"),
    # Unsubscribed from group emails.
    ("users", "email_opt_out_at", "TIMESTAMP WITH TIME ZONE"),
    ("email_campaigns", "button", "VARCHAR(60) NOT NULL DEFAULT ''"),
    # Everyone who signed up before email codes existed counts as verified.
    ("users", "email_verified", "BOOLEAN NOT NULL DEFAULT TRUE"),
    ("orders", "coupon_code", "VARCHAR(40)"),
    ("orders", "discount_usd", "FLOAT NOT NULL DEFAULT 0"),
    ("orders", "payer_hash", "VARCHAR(64)"),
    ("users", "whop_membership_id", "VARCHAR(128)"),
    ("orders", "whop_membership_id", "VARCHAR(128)"),
    ("orders", "whop_plan_id", "VARCHAR(128)"),
    ("users", "account_role", "VARCHAR(24) NOT NULL DEFAULT 'customer'"),
    ("affiliate_partners", "full_name", "VARCHAR(120) NOT NULL DEFAULT ''"),
    ("affiliate_partners", "contact_email", "VARCHAR(254) NOT NULL DEFAULT ''"),
    ("affiliate_partners", "social_links_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("affiliate_partners", "affiliate_link", "VARCHAR(500) NOT NULL DEFAULT ''"),
    ("refund_requests", "tokens_remaining", "INTEGER"),
    ("refund_requests", "refund_amount_usd", "FLOAT"),
    ("users", "free_generations", "INTEGER NOT NULL DEFAULT 0"),
    ("batches", "free_generations_used", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "free_generations_granted", "INTEGER NOT NULL DEFAULT 0"),
    ("referrals", "signup_reward_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("referrals", "signup_reward_given_at", "TIMESTAMP WITH TIME ZONE"),
    ("referrals", "signup_reward_referrer_id", "INTEGER"),
    ("email_campaigns", "big_button", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("users", "signup_source", "VARCHAR(24) NOT NULL DEFAULT ''"),
    ("users", "signup_utm", "VARCHAR(300) NOT NULL DEFAULT ''"),
]


def _add_missing_columns(engine: Engine) -> None:
    for table, column, ddl in _ADDED_COLUMNS:
        existing = {col["name"] for col in inspect(engine).get_columns(table)}
        if column in existing:
            continue
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
            logger.info("added column %s.%s", table, column)
        except Exception:  # noqa: BLE001 - another process may have just added it
            if column not in {col["name"] for col in inspect(engine).get_columns(table)}:
                raise


def _wait_for_database(engine: Engine) -> None:
    """Block until the database accepts a connection, retrying with backoff.

    On Railway the api container can start before its managed Postgres is
    ready, so a single connection attempt would raise, kill application
    startup and (after the restart cap) leave the service down. Retrying a
    light ``SELECT 1`` lets a database that is still coming up - or one that
    hiccups during a deploy - be picked up on a later attempt instead. SQLite
    is always local, so it needs no wait.
    """

    url = settings.resolved_database_url
    if url.startswith("sqlite"):
        return

    attempts = max(1, settings.db_connect_max_attempts)
    delay = 1.0
    for attempt in range(1, attempts + 1):
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            if attempt > 1:
                logger.info("database reachable after %s attempt(s)", attempt)
            return
        except OperationalError as exc:
            if attempt == attempts:
                logger.error(
                    "database still unreachable after %s attempts: %s", attempts, exc
                )
                raise
            logger.warning(
                "database not ready (attempt %s/%s), retrying in %.1fs",
                attempt,
                attempts,
                delay,
            )
            time.sleep(delay)
            delay = min(delay * 2, 10.0)


def init_db() -> None:
    """Create any missing tables and columns. Safe to call on every start."""

    engine = get_engine()
    _wait_for_database(engine)
    Base.metadata.create_all(bind=engine)
    _add_missing_columns(engine)
    logger.info("database ready at %s", settings.resolved_database_url.split("@")[-1])


def get_db() -> Iterator[Session]:
    """FastAPI dependency yielding a session that always closes."""

    session = get_session_factory()()
    try:
        yield session
    finally:
        session.close()


def reset_engine() -> None:
    """Drop the cached engine. Used by tests that switch database URLs."""

    global _engine, _SessionFactory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionFactory = None
