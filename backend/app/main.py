"""ProteusFlow HTTP API."""

from __future__ import annotations

import asyncio
import logging
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any

import aiofiles
from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from sqlalchemy.orm import Session

from . import __version__, affiliates, costs, localize_ai
from .accounts import ensure_admin_account, require_studio_user
from .activity import log_activity
from .admin_routes import router as admin_router
from .affiliate_routes import admin_router as affiliate_admin_router
from .affiliate_routes import router as affiliate_router
from .auth_routes import record_batch
from .auth_routes import router as auth_router
from .oauth import router as oauth_router
from .billing_routes import router as billing_router
from .refunds import admin_router as refunds_admin_router
from .refunds import router as refunds_router
from .config import settings
from .db import User, get_db, get_session_factory, init_db
from .live_activity import router as live_activity_router
from .mailer import router as email_router
from .broadcast import public_router as group_email_public_router
from .broadcast import router as group_email_router
from .meta_capi import router as meta_router
from .notify import router as notify_router
from .telegram_approve import router as telegram_approve_router
from .guides import admin_router as guides_admin_router
from .guides import public_router as guides_router
from .site_content import admin_router as site_content_admin_router
from .site_content import public_router as site_content_router
from .ffmpeg import ffmpeg_available, ffmpeg_version
from .mutator import IMAGE_CONTAINERS, VIDEO_CONTAINERS
from .app_settings import currency
from .plan_features import enforce_plan_features, locked_features, validate_plan_dubbing, validate_plan_platform
from .teams import billing_account
from .teams import router as team_router
from .tokens import (
    InsufficientTokens,
    check_billing,
    consume_batch,
    ensure_free_trial_backfill,
    ensure_plan_prices_29_69_115,
    ensure_starter_metadata_wipe,
    get_billing_rules,
    get_token_plans,
    get_topups,
    promo_public,
    refund_asset,
)
from .queue import broker_status, cancel_asset, enqueue_asset, queue_depth, worker_mode
from .tasks import reap_asset_if_stalled, reap_stalled_assets
from .schemas import (
    PRESET_DEFAULTS,
    AssetJob,
    AssetKind,
    Batch,
    BatchCreated,
    BatchStatus,
    HealthReport,
    JobStatus,
    MutationOptions,
    Preset,
    UploadRejection,
    new_id,
)
from .security import require_api_key, sign_download, verify_download
from .storage import StorageError, classify, display_filename, get_store, resolve_within, sanitize_filename
from .subscription_routes import router as subscription_router
from .studio_routes import admin_ai_router, studio_router
from .support_routes import admin_router as support_admin_router
from .support_routes import user_router as support_user_router

logging.basicConfig(
    level=logging.DEBUG if settings.debug else logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s :: %(message)s",
)
logger = logging.getLogger("adcamouflage.api")

CHUNK_SIZE = 1024 * 1024


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.ensure_dirs()
    init_db()
    with get_session_factory()() as db:
        ensure_admin_account(db)
        ensure_starter_metadata_wipe(db)
        ensure_plan_prices_29_69_115(db)
        ensure_free_trial_backfill(db)
        affiliates.ensure_friend_rewards_v2(db)
    store = get_store()
    if not ffmpeg_available():
        logger.error(
            "ffmpeg/ffprobe were not found on PATH - mutation jobs will fail until they are installed."
        )
    if store.using_memory and not settings.inline_worker:
        logger.error(
            "Redis is unreachable while running in Celery mode; the API and workers cannot share job state."
        )
    removed = await asyncio.to_thread(store.purge_expired)
    if removed:
        logger.info("startup purge removed %s stale files", removed)
    if settings.inline_worker:
        await asyncio.to_thread(reap_stalled_assets, inline_reset=True)
    yield


app = FastAPI(
    title="ProteusFlow API",
    version=__version__,
    description=(
        "Asset camouflage pipeline: micro-crop and resample geometry, inject temporal noise, "
        "stagger frame rates, shift audio pitch and strip every provenance tag from the container."
    ),
    lifespan=lifespan,
    docs_url="/api/docs",
    openapi_url="/api/openapi.json",
)

app.include_router(auth_router)
app.include_router(oauth_router)
app.include_router(admin_router)
app.include_router(subscription_router)
app.include_router(billing_router)
app.include_router(refunds_router)
app.include_router(refunds_admin_router)
app.include_router(team_router)
app.include_router(affiliate_router)
app.include_router(affiliate_admin_router)
app.include_router(site_content_router)
app.include_router(site_content_admin_router)
app.include_router(guides_router)
app.include_router(guides_admin_router)
app.include_router(live_activity_router)
app.include_router(meta_router)
app.include_router(notify_router)
app.include_router(email_router)
app.include_router(group_email_router)
app.include_router(group_email_public_router)
app.include_router(telegram_approve_router)
app.include_router(studio_router)
app.include_router(admin_ai_router)
app.include_router(support_user_router)
app.include_router(support_admin_router)

# Credentials must be allowed for the session cookie to reach the API from
# the browser; with credentials on, the origin list cannot be a wildcard.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)


@app.exception_handler(StorageError)
async def _storage_error_handler(_: Request, exc: StorageError) -> JSONResponse:
    return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"detail": str(exc)})


@app.exception_handler(Exception)
async def _unhandled_handler(_: Request, exc: Exception) -> JSONResponse:
    logger.exception("unhandled API error", exc_info=exc)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "An internal error occurred while handling the request."},
    )


# ---------------------------------------------------------------------------
# meta
# ---------------------------------------------------------------------------


@app.get("/api/v1/health", response_model=HealthReport, tags=["meta"])
async def health() -> HealthReport:
    store = get_store()
    redis_ok = await asyncio.to_thread(lambda: store.redis_healthy)
    ffmpeg_ok = await asyncio.to_thread(ffmpeg_available)
    version = await asyncio.to_thread(ffmpeg_version) if ffmpeg_ok else None
    active = await asyncio.to_thread(store.count_active)
    queue_ok, _reason = await asyncio.to_thread(broker_status)
    healthy = ffmpeg_ok and ((redis_ok and queue_ok) or settings.inline_worker)
    return HealthReport(
        status="ok" if healthy else "degraded",
        version=__version__,
        environment=settings.environment,
        ffmpeg=ffmpeg_ok,
        ffmpeg_version=version,
        redis=redis_ok,
        queue=queue_ok,
        worker_mode=worker_mode(),
        active_jobs=active,
        queue_depth=queue_depth(),
    )


@app.get("/api/v1/plans", tags=["meta"])
def public_plans(db: Session = Depends(get_db)) -> dict[str, Any]:
    """The token plans as the admin panel has them, for the public pricing section."""

    return {
        "currency": currency(db),
        "plans": [p.as_dict() for p in get_token_plans(db).values()],
        "topups": get_topups(db),
        "rules": get_billing_rules(db),
        # The limited-time launch offer, for the countdown above the cards.
        "promo": promo_public(db),
    }


@app.get("/api/v1/presets", tags=["meta"])
async def presets() -> dict[str, Any]:
    return {
        "presets": [
            {
                "id": preset.value,
                "label": preset.value.title(),
                "defaults": PRESET_DEFAULTS.get(preset, {}),
            }
            for preset in Preset
        ],
        "limits": {
            "max_upload_mb": settings.max_upload_mb,
            "max_batch_files": settings.max_batch_files,
            "max_batch_generations": settings.max_batch_generations,
            "max_video_seconds": settings.video_max_duration,
            "retention_hours": settings.retention_hours,
        },
        "formats": {
            "video": sorted(VIDEO_CONTAINERS),
            "image": sorted(IMAGE_CONTAINERS),
        },
    }


# ---------------------------------------------------------------------------
# batches
# ---------------------------------------------------------------------------


async def _persist_upload(upload: UploadFile, destination: Path) -> int:
    """Stream an upload to disk, aborting if it exceeds the configured cap."""

    written = 0
    try:
        async with aiofiles.open(destination, "wb") as handle:
            while True:
                chunk = await upload.read(CHUNK_SIZE)
                if not chunk:
                    break
                written += len(chunk)
                if written > settings.max_upload_bytes:
                    raise StorageError(f"file exceeds the {settings.max_upload_mb}MB limit")
                await handle.write(chunk)
    except StorageError:
        destination.unlink(missing_ok=True)
        raise
    except OSError as exc:
        destination.unlink(missing_ok=True)
        raise StorageError(f"could not write upload to disk: {exc}") from exc
    finally:
        await upload.close()
    return written


async def _store_overlay(upload: UploadFile) -> str:
    """Validate and persist one overlay image; return its stored filename."""

    overlay_name = sanitize_filename(upload.filename or "overlay")
    if classify(overlay_name, upload.content_type) is not AssetKind.IMAGE:
        raise HTTPException(
            status_code=422,
            detail="The overlay must be an image (PNG, JPG or WEBP). PNG keeps transparency.",
        )
    stored = f"overlay_{new_id('ov')}{Path(overlay_name).suffix.lower()}"
    destination = resolve_within(settings.uploads_dir, stored)
    try:
        written = await _persist_upload(upload, destination)
    except StorageError as exc:
        raise HTTPException(status_code=422, detail=f"Overlay image rejected: {exc}") from exc
    if written == 0:
        destination.unlink(missing_ok=True)
        raise HTTPException(status_code=422, detail="An overlay image was empty.")
    return stored


@app.post(
    "/api/v1/batches",
    response_model=BatchCreated,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_api_key)],
    tags=["batches"],
)
async def create_batch(
    files: Annotated[list[UploadFile], File(description="One or more media assets to camouflage.")],
    options: Annotated[str | None, Form(description="JSON-encoded MutationOptions.")] = None,
    overlay_image: Annotated[
        UploadFile | None,
        File(description="Optional image composited onto every asset in the batch."),
    ] = None,
    overlay_images: Annotated[
        list[UploadFile] | None,
        File(description="Additional overlay images, one per layer in options.overlays, in order."),
    ] = None,
    user: User = Depends(require_studio_user),
    db: Session = Depends(get_db),
) -> BatchCreated:
    if not files:
        raise HTTPException(status_code=400, detail="Upload at least one asset.")
    if len(files) > settings.max_batch_files:
        raise HTTPException(
            status_code=400,
            detail=f"A batch is limited to {settings.max_batch_files} files; received {len(files)}.",
        )

    try:
        parsed = MutationOptions.model_validate_json(options) if options else MutationOptions()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid options payload: {exc}") from exc

    resolved = parsed.resolved()
    if not user.is_admin and not localize_ai.is_localization_public(db):
        resolved.captions.enabled = False
        resolved.captions.cues = []
        resolved.dubbing.enabled = False
        resolved.dubbing.target_languages = []
        resolved.dubbing.translated_scripts = {}

    # Settings the paying plan does not include (Admin > Token plans) are
    # enforced here, so a direct API call cannot bypass plan restrictions.
    locked = locked_features(db, user)
    validate_plan_platform(resolved, locked)
    validate_plan_dubbing(resolved, locked)
    dropped = enforce_plan_features(resolved, locked)
    if dropped:
        logger.info("Batch for user %s: plan-locked options turned off: %s", user.id, ", ".join(dropped))

    # Checked before anything is written, so a user over their plan (or
    # without a subscription) never leaves files on disk. Every file counts
    # once per variant (and per target dub language on video clips); token
    # accounts are charged for the accepted ones below.
    dub_langs = (
        resolved.dubbing.target_languages
        if resolved.dubbing.enabled and resolved.dubbing.target_languages
        else []
    )
    planned_units = 0
    for f in files:
        kind_hint = classify(sanitize_filename(f.filename or "asset"), f.content_type)
        lang_mult = len(dub_langs) if (dub_langs and kind_hint is AssetKind.VIDEO) else 1
        planned_units += lang_mult * max(1, resolved.variants)

    payer = billing_account(db, user)
    refusal = check_billing(db, payer, max(1, planned_units), 1)
    if refusal:
        log_activity(db, user.id, "blocked", refusal)
        raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=refusal)

    if overlay_image is not None and overlay_image.filename:
        resolved.overlay.image_filename = await _store_overlay(overlay_image)
        resolved.overlay.enabled = True
    elif resolved.overlay.enabled and not resolved.overlay.image_filename:
        raise HTTPException(
            status_code=422,
            detail="Overlay is switched on but no overlay image was attached.",
        )

    # Additional, independently placed overlays. The frontend sends one image
    # per layer in options.overlays, in the same order.
    extra_images = [img for img in (overlay_images or []) if img is not None and img.filename]
    if extra_images:
        if len(extra_images) != len(resolved.overlays):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Received {len(extra_images)} overlay image(s) for "
                    f"{len(resolved.overlays)} overlay layer(s); attach exactly one per layer."
                ),
            )
        for layer, image in zip(resolved.overlays, extra_images):
            layer.image_filename = await _store_overlay(image)
            layer.enabled = True
    else:
        for layer in resolved.overlays:
            if layer.enabled and not layer.image_filename:
                raise HTTPException(
                    status_code=422,
                    detail="An overlay layer is switched on but no image was attached for it.",
                )

    batch = Batch(options=resolved, user_id=user.id)

    accepted: list[AssetJob] = []
    rejected: list[UploadRejection] = []
    stored: list[Path] = []
    store = get_store()

    for upload in files:
        # Two names. A flattened one decides the file type and the extension on
        # disk; the person's own is what the app shows and what the download is
        # named after ("<name>flow").
        safe_name = sanitize_filename(upload.filename or "asset")
        original = display_filename(upload.filename or "asset")
        kind = classify(safe_name, upload.content_type)
        if kind is None:
            rejected.append(
                UploadRejection(filename=original, reason="Unsupported file type - upload a video or an image.")
            )
            await upload.close()
            continue

        asset_id = new_id("asset")
        suffix = Path(safe_name).suffix.lower()
        stored_name = f"{asset_id}{suffix}"
        destination = resolve_within(settings.uploads_dir, stored_name)

        try:
            size = await _persist_upload(upload, destination)
        except StorageError as exc:
            rejected.append(UploadRejection(filename=original, reason=str(exc)))
            continue

        if size == 0:
            destination.unlink(missing_ok=True)
            rejected.append(UploadRejection(filename=original, reason="The file was empty."))
            continue
        stored.append(destination)

        target_langs: list[str | None] = (
            list(dub_langs) if (dub_langs and kind is AssetKind.VIDEO) else [None]
        )
        first_job = True
        for lang_code in target_langs:
            for variant_index in range(resolved.variants):
                job = AssetJob(
                    id=asset_id if first_job else new_id("asset"),
                    batch_id=batch.id,
                    original_filename=original,
                    stored_filename=stored_name,
                    kind=kind,
                    size_bytes=size,
                    variant_index=variant_index,
                    variants_total=resolved.variants,
                    target_language=lang_code,
                )
                first_job = False
                accepted.append(job)

    if not accepted:
        raise HTTPException(
            status_code=422,
            detail={"message": "No usable assets in this batch.", "rejected": [r.model_dump() for r in rejected]},
        )

    if len(accepted) > settings.max_batch_generations:
        for path in stored:
            path.unlink(missing_ok=True)
        maximum = settings.max_batch_generations
        raise HTTPException(
            status_code=422,
            detail=(
                f"Maximum {maximum} renders at once per batch for better results "
                f"(selected {len(accepted)}; keep total files × variants ≤ {maximum})."
            ),
        )

    # `accepted` already holds one job per variant, so it is the generation
    # count. The deduction re-reads the balance under a per-user lock, so a
    # second batch submitted while this one uploaded cannot spend the same
    # tokens; when it is refused, the uploads go and nothing is queued.
    try:
        token_cost, free_used = consume_batch(db, payer, len(accepted), batch.id)
    except InsufficientTokens as exc:
        for path in stored:
            path.unlink(missing_ok=True)
        log_activity(db, user.id, "blocked", str(exc))
        raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=str(exc)) from exc

    for job in accepted:
        store.save_asset(job)
    batch.asset_ids = [job.id for job in accepted]
    store.save_batch(batch)
    store.attach_assets(batch.id, batch.asset_ids)
    record_batch(
        db,
        batch.id,
        user.id,
        len(accepted),
        resolved,
        token_cost=token_cost,
        free_generations_used=free_used,
    )

    for job in accepted:
        try:
            task_id = await asyncio.to_thread(enqueue_asset, job.id)
        except Exception as exc:  # noqa: BLE001 - never lose tokens if dispatch raises unexpectedly
            logger.exception("enqueue raised unexpectedly for %s", job.id)
            store.update_asset(
                job.id,
                status=JobStatus.FAILED,
                stage="failed",
                finished_at=datetime.now(timezone.utc),
                error=f"Could not queue render ({type(exc).__name__}); your tokens have been refunded.",
            )
            await asyncio.to_thread(refund_asset, job.id)
            continue
        if task_id:
            store.update_asset(job.id, task_id=task_id)
            job.task_id = task_id

    logger.info("batch %s accepted %s assets (%s rejected)", batch.id, len(accepted), len(rejected))
    return BatchCreated(batch_id=batch.id, accepted=accepted, rejected=rejected, options=resolved)


def _owned_batch(batch_id: str, user: User) -> Batch:
    """Fetch a batch, or 404 if it is missing or belongs to someone else.

    Returning 404 rather than 403 keeps batch ids from being probed to learn
    which ones exist.
    """

    batch = get_store().get_batch(batch_id)
    if batch is None or batch.user_id != user.id:
        raise HTTPException(status_code=404, detail="Batch not found or expired.")
    return batch


def _output_exists(name: str | None) -> bool:
    """True while a rendered file is still on disk (not yet purged)."""

    if not name:
        return False
    try:
        return resolve_within(settings.outputs_dir, name).is_file()
    except (StorageError, OSError):
        return False


def _with_fresh_links(asset: AssetJob) -> AssetJob:
    """Sign an asset's download links when they are read, not when it rendered.

    The worker stores links as a render finishes, but those are signed once and
    stop working after ``download_token_ttl`` while the file itself lives for
    the whole retention window. In a long batch, or from History, the browser
    then saved the error reply as ``download.json`` instead of the video.
    Signing here means every link the API hands out is fresh, and a file that
    has already been purged gets no link at all.
    """

    if asset.status is not JobStatus.COMPLETED or not asset.output_filename:
        if asset.download_url or asset.poster_url:
            # A link left by an earlier run (cancel racing the finish, a task
            # that ran twice) points at a file the API will not serve.
            return asset.model_copy(update={"download_url": None, "poster_url": None})
        return asset

    token = sign_download(asset.id)
    links: dict[str, str | None] = {"download_url": None, "poster_url": None}
    if _output_exists(asset.output_filename):
        links["download_url"] = f"/api/v1/assets/{asset.id}/download?token={token}"
    if _output_exists(asset.poster_filename):
        links["poster_url"] = f"/api/v1/assets/{asset.id}/poster?token={token}"
    return asset.model_copy(update=links)


def _summarise(batch: Batch, assets: list[AssetJob]) -> BatchStatus:
    assets = [_with_fresh_links(asset) for asset in assets]
    total = len(assets)
    completed = sum(1 for a in assets if a.status is JobStatus.COMPLETED)
    failed = sum(1 for a in assets if a.status is JobStatus.FAILED)
    cancelled = sum(1 for a in assets if a.status is JobStatus.CANCELLED)
    progress = round(sum(a.progress for a in assets) / total, 2) if total else 0.0

    if total and completed + failed + cancelled == total:
        if completed:
            overall = JobStatus.COMPLETED
        elif failed:
            overall = JobStatus.FAILED
        else:
            overall = JobStatus.CANCELLED
    elif any(a.status is JobStatus.PROCESSING for a in assets):
        overall = JobStatus.PROCESSING
    else:
        overall = JobStatus.QUEUED

    # Offer the zip only while at least one finished file is still there to put in it.
    archive_url = None
    if any(a.download_url for a in assets):
        archive_url = f"/api/v1/batches/{batch.id}/archive?token={sign_download(batch.id)}"

    return BatchStatus(
        batch=batch,
        assets=assets,
        status=overall,
        progress=progress,
        completed=completed,
        failed=failed,
        total=total,
        archive_url=archive_url,
    )


@app.get("/api/v1/batches/{batch_id}", response_model=BatchStatus, tags=["batches"])
async def get_batch(batch_id: str, user: User = Depends(require_studio_user)) -> BatchStatus:
    store = get_store()
    batch = _owned_batch(batch_id, user)
    asset_ids = batch.asset_ids or store.list_asset_ids(batch_id)
    assets = await asyncio.to_thread(store.get_assets, asset_ids)
    if any(not asset.is_terminal for asset in assets):
        assets = await asyncio.to_thread(lambda: [reap_asset_if_stalled(asset) for asset in assets])
    return _summarise(batch, assets)


@app.get("/api/v1/assets/{asset_id}", response_model=AssetJob, tags=["assets"])
async def get_asset(asset_id: str, user: User = Depends(require_studio_user)) -> AssetJob:
    asset = get_store().get_asset(asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="Asset not found or expired.")
    _owned_batch(asset.batch_id, user)
    if not asset.is_terminal:
        asset = await asyncio.to_thread(reap_asset_if_stalled, asset)
    return _with_fresh_links(asset)


@app.post("/api/v1/assets/{asset_id}/cancel", tags=["assets"], dependencies=[Depends(require_api_key)])
async def cancel(asset_id: str, user: User = Depends(require_studio_user)) -> dict[str, str]:
    asset = get_store().get_asset(asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="Asset not found or expired.")
    _owned_batch(asset.batch_id, user)
    if not await asyncio.to_thread(cancel_asset, asset_id):
        raise HTTPException(status_code=409, detail="This asset has already finished or does not exist.")
    return {"asset_id": asset_id, "status": JobStatus.CANCELLED.value}


def _output_stem(asset: AssetJob) -> str:
    """The uploaded file's name with "flow" added: ``clip.mp4`` gives ``clipflow``.

    Multi-language dubbing adds the market tag (``clipflow_ar-SA``) and multiple
    variants add the copy index (``clipflow_ar-SA_v2``).
    """

    stem = Path(asset.original_filename).stem or "asset"
    lang_tag = f"_{asset.target_language}" if asset.target_language else ""
    marker = f"_v{asset.variant_index + 1}" if asset.variants_total > 1 else ""
    return f"{stem}flow{lang_tag}{marker}"


def _output_filename(asset: AssetJob) -> str:
    """Download name for a rendered file; keeps the rendered file's extension."""

    suffix = Path(asset.output_filename or asset.original_filename).suffix or ".bin"
    return f"{_output_stem(asset)}{suffix}"


@app.get("/api/v1/assets/{asset_id}/download", tags=["assets"])
async def download_asset(
    asset_id: str,
    token: Annotated[str, Query(description="Signed download token.")],
    user: User = Depends(require_studio_user),
) -> FileResponse:
    if not verify_download(token, asset_id):
        raise HTTPException(status_code=403, detail="This download link is invalid or has expired.")

    asset = get_store().get_asset(asset_id)
    if asset is None or asset.status is not JobStatus.COMPLETED or not asset.output_filename:
        raise HTTPException(status_code=404, detail="No mutated output is available for this asset.")
    _owned_batch(asset.batch_id, user)

    path = resolve_within(settings.outputs_dir, asset.output_filename)
    if not path.exists():
        raise HTTPException(status_code=410, detail="The output file has been purged by the retention policy.")

    # Download bandwidth is most of what a batch costs us; count it.
    with get_session_factory()() as cost_db:
        costs.record_download(cost_db, asset_id, path.stat().st_size)

    return FileResponse(
        path,
        filename=_output_filename(asset),
        media_type="application/octet-stream",
    )


@app.get("/api/v1/assets/{asset_id}/poster", tags=["assets"])
async def download_poster(
    asset_id: str,
    token: Annotated[str, Query(description="Signed download token.")],
    user: User = Depends(require_studio_user),
) -> FileResponse:
    if not verify_download(token, asset_id):
        raise HTTPException(status_code=403, detail="This poster link is invalid or has expired.")

    asset = get_store().get_asset(asset_id)
    if asset is None or not asset.poster_filename:
        raise HTTPException(status_code=404, detail="No poster frame is available for this asset.")
    _owned_batch(asset.batch_id, user)

    path = resolve_within(settings.outputs_dir, asset.poster_filename)
    if not path.exists():
        raise HTTPException(status_code=410, detail="The poster image has been purged by the retention policy.")

    return FileResponse(path, filename=f"{_output_stem(asset)}_poster.jpg", media_type="image/jpeg")


def _build_archive(assets: list[AssetJob], destination: Path) -> Path:
    """Zip every finished file of a batch. The zip holds the media files only."""

    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_STORED) as archive:
        used: set[str] = set()
        for asset in assets:
            if asset.status is not JobStatus.COMPLETED or not asset.output_filename:
                continue
            source = resolve_within(settings.outputs_dir, asset.output_filename)
            if not source.exists():
                continue
            name = _output_filename(asset)
            counter = 1
            while name in used:
                stem, _, suffix = name.rpartition(".")
                name = f"{stem}_{counter}.{suffix}" if suffix else f"{name}_{counter}"
                counter += 1
            used.add(name)
            archive.write(source, arcname=name)
    return destination


@app.get("/api/v1/batches/{batch_id}/archive", tags=["batches"])
async def download_archive(
    batch_id: str,
    token: Annotated[str, Query(description="Signed download token.")],
    background: BackgroundTasks = None,  # type: ignore[assignment]
    user: User = Depends(require_studio_user),
) -> FileResponse:
    if not verify_download(token, batch_id):
        raise HTTPException(status_code=403, detail="This download link is invalid or has expired.")

    store = get_store()
    batch = _owned_batch(batch_id, user)

    assets = await asyncio.to_thread(store.get_assets, batch.asset_ids or store.list_asset_ids(batch_id))
    if not any(a.status is JobStatus.COMPLETED for a in assets):
        raise HTTPException(status_code=409, detail="No assets in this batch have finished processing yet.")
    if not any(a.status is JobStatus.COMPLETED and _output_exists(a.output_filename) for a in assets):
        raise HTTPException(status_code=410, detail="The files in this batch have been purged by the retention policy.")

    destination = settings.work_dir / f"{batch_id}.zip"
    await asyncio.to_thread(_build_archive, assets, destination)

    if background is not None:
        background.add_task(destination.unlink, missing_ok=True)

    return FileResponse(
        destination,
        filename=f"proteusflow_{batch_id}.zip",
        media_type="application/zip",
        background=background,
    )


@app.delete("/api/v1/batches/{batch_id}", tags=["batches"], dependencies=[Depends(require_api_key)])
async def delete_batch(batch_id: str, user: User = Depends(require_studio_user)) -> dict[str, Any]:
    store = get_store()
    batch = _owned_batch(batch_id, user)

    asset_ids = batch.asset_ids or store.list_asset_ids(batch_id)
    assets = await asyncio.to_thread(store.get_assets, asset_ids)
    removed = 0
    for asset in assets:
        if not asset.is_terminal:
            await asyncio.to_thread(cancel_asset, asset.id)
        for directory, name in (
            (settings.uploads_dir, asset.stored_filename),
            (settings.outputs_dir, asset.output_filename),
        ):
            if not name:
                continue
            path = resolve_within(directory, name)
            if path.exists():
                path.unlink(missing_ok=True)
                removed += 1
        store.backend.delete(f"adcam:asset:{asset.id}")

    store.backend.delete(f"adcam:batch:{batch_id}", f"adcam:batch:{batch_id}:assets")
    (settings.work_dir / f"{batch_id}.zip").unlink(missing_ok=True)
    return {"batch_id": batch_id, "deleted_files": removed}


@app.get("/", include_in_schema=False)
async def root() -> dict[str, str]:
    return {"service": "ProteusFlow API", "version": __version__, "docs": "/api/docs"}
