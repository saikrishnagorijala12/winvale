import json
import io
import asyncio
import time
import logging
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, UploadFile, File, HTTPException, BackgroundTasks, status
from sqlalchemy.orm import Session
from redis.exceptions import RedisError
from fastapi.responses import StreamingResponse

from app.database import get_db, SessionLocal
from app.auth.dependencies import get_current_user
from app.services.pricelist import upload_cpl_service
from app.models.product_master import ProductMaster
from app.utils.cache import invalidate_keys, invalidate_pattern
from app.redis_client import redis_client
from app.utils.sse import event_generator, format_sse_event, redis_async

router = APIRouter(prefix="/cpl", tags=["CPL"])
logger = logging.getLogger(__name__)

ANALYSIS_STATUS_TTL = 60 * 60 * 24

# If a job's Redis status hasn't been touched by a heartbeat in this long
# while still "processing", the background worker is assumed dead (e.g.
# OOM-killed mid-run, which bypasses the except/finally in
# run_analysis_background entirely) and the job is flipped to "failed"
# instead of leaving clients stuck on an infinite spinner.
ANALYSIS_STALE_SECONDS = 5 * 60
# How often an open SSE connection re-checks staleness while otherwise
# idle, so a job that dies *while* a client is already connected still
# gets surfaced instead of only being caught on (re)connect.
STALE_RECHECK_INTERVAL_SECONDS = 30

class FileWrapper:
    """
    Small wrapper to mimic UploadFile behavior for background tasks
    after the original request has finished and files are closed.
    """
    def __init__(self, filename: str, content: bytes, content_type: str, size: int):
        self.filename = filename
        self._content = content
        self.content_type = content_type
        self.size = size

    @property
    def file(self):
        return io.BytesIO(self._content)

def _analysis_status_key(client_id: int) -> str:
    return f"analysis:client:{client_id}:latest"

def _analysis_status_job_key(job_id: int) -> str:
    return f"analysis:job:{job_id}"

def _set_analysis_status(client_id: int, payload: dict) -> None:
    try:
        redis_client.setex(
            _analysis_status_key(client_id),
            ANALYSIS_STATUS_TTL,
            json.dumps(payload),
        )
    except RedisError:
        pass

def _set_analysis_status_by_job(job_id: int, payload: dict) -> None:
    try:
        redis_client.setex(
            _analysis_status_job_key(job_id),
            ANALYSIS_STATUS_TTL,
            json.dumps(payload),
        )
    except RedisError:
        pass

def _get_analysis_status(client_id: int) -> dict | None:
    try:
        payload = redis_client.get(_analysis_status_key(client_id))
        return json.loads(payload) if payload else None
    except RedisError:
        return None

def _get_analysis_status_by_job(job_id: int) -> dict | None:
    try:
        payload = redis_client.get(_analysis_status_job_key(job_id))
        return json.loads(payload) if payload else None
    except RedisError:
        return None

def _parse_iso(ts: str | None):
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None

def _is_stale(payload: dict | None) -> bool:
    """A job is dead if it's still "processing" but its last heartbeat is
    older than ANALYSIS_STALE_SECONDS. A worker OOM-kill (SIGKILL) skips
    the except/finally in run_analysis_background entirely, so nothing
    ever writes "failed" - the last successful notify() call is what
    freezes here forever without this check.
    """
    if not payload or payload.get("status") != "processing":
        return False
    last_updated = _parse_iso(payload.get("last_updated_at"))
    if not last_updated:
        # No heartbeat timestamp recorded - can't judge staleness, so
        # don't guess (older statuses predating this field, etc.)
        return False
    age = (datetime.now(timezone.utc) - last_updated).total_seconds()
    return age > ANALYSIS_STALE_SECONDS

def _mark_job_stale_if_dead(job_id: int, payload: dict | None) -> dict | None:
    """If `payload` looks like a dead job, flip it to "failed" in Redis
    and publish that so any listening SSE clients unstick, returning the
    updated payload. Otherwise returns `payload` unchanged.
    """
    if not _is_stale(payload):
        return payload

    failed_payload = {
        **payload,
        "status": "failed",
        "message": (
            "Analysis appears to have stalled or crashed (no progress for "
            f"over {ANALYSIS_STALE_SECONDS // 60} minutes). Please retry the upload."
        ),
    }
    _set_analysis_status_by_job(job_id, failed_payload)
    client_id = payload.get("client_id")
    if client_id is not None:
        _set_analysis_status(client_id, failed_payload)
        try:
            redis_client.publish(f"events:analysis:{client_id}", format_sse_event(failed_payload))
        except RedisError:
            pass
    try:
        redis_client.publish(f"events:analysis:job:{job_id}", format_sse_event(failed_payload))
    except RedisError:
        pass
    logger.warning(
        "Marked stale analysis job_id=%s as failed (no heartbeat in over %ss)",
        job_id, ANALYSIS_STALE_SECONDS,
    )
    return failed_payload

def _get_product_upload_payload(client_id: int) -> dict | None:
    try:
        payload = redis_client.get(f"uploads:client:{client_id}:latest")
    except RedisError:
        return None

    if not payload:
        return None

    try:
        parsed_payload = json.loads(payload)
    except (TypeError, json.JSONDecodeError):
        return None

    return parsed_payload if isinstance(parsed_payload, dict) else None

@router.get("/{client_id}/events")
async def get_analysis_events(
    client_id: int,
    current_user=Depends(get_current_user),
):
    """
    SSE endpoint for real-time analysis progress updates.
    """
    channel = f"events:analysis:{client_id}"
    return StreamingResponse(
        event_generator(channel),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )

@router.get("/events/{job_id}")
async def get_analysis_events_by_job(
    job_id: int,
    current_user=Depends(get_current_user),
):
    """
    SSE endpoint for real-time analysis progress updates by job ID.
    """
    channel = f"events:analysis:job:{job_id}"

    # Retrieve cached status for job, catching a dead/stalled job right
    # at connect time (this is the common case: a client reconnects or
    # loads the page after the worker already died).
    status = _mark_job_stale_if_dead(job_id, _get_analysis_status_by_job(job_id))

    async def sse_wrapper():
        if status:
            yield f"data: {format_sse_event(status)}\n\n"
            if status.get("status") in ["completed", "failed"]:
                return

        # Also catch a job that dies *while* this connection is already
        # open: periodically re-check staleness in Redis instead of only
        # relying on a "failed" event ever being published, since a
        # SIGKILL'd worker never gets to publish one.
        last_stale_check = time.monotonic()
        pubsub = redis_async.pubsub()
        await pubsub.subscribe(channel)
        try:
            while True:
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if message:
                    yield f"data: {message['data']}\n\n"
                    try:
                        event_payload = json.loads(message["data"])
                    except (TypeError, json.JSONDecodeError):
                        event_payload = None
                    if event_payload and event_payload.get("status") in ("completed", "failed"):
                        return

                if time.monotonic() - last_stale_check >= STALE_RECHECK_INTERVAL_SECONDS:
                    last_stale_check = time.monotonic()
                    current = _get_analysis_status_by_job(job_id)
                    updated = _mark_job_stale_if_dead(job_id, current)
                    if updated and updated.get("status") == "failed" and (not current or current.get("status") != "failed"):
                        yield f"data: {format_sse_event(updated)}\n\n"
                        return

                await asyncio.sleep(0.1)
        finally:
            await pubsub.unsubscribe(channel)
            await pubsub.close()

    return StreamingResponse(
        sse_wrapper(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )

@router.post("/{client_id}/reset", status_code=status.HTTP_200_OK)
def reset_analysis_status(
    client_id: int,
    job_id: int | None = None,
    current_user=Depends(get_current_user),
):
    """
    Clears a stuck CPL analysis status for a client (and its job, if given).
    Use this if the server crashed or the background task was interrupted
    and the UI is stuck on "processing" with no failure ever reported.
    Mirrors POST /upload/{client_id}/reset for the product-upload flow.
    """
    try:
        redis_client.delete(_analysis_status_key(client_id))
        if job_id is not None:
            redis_client.delete(_analysis_status_job_key(job_id))
        return {"status": "reset", "message": f"Analysis status reset for client {client_id}"}
    except RedisError:
        logger.exception("Failed to reset analysis status for client_id=%s", client_id)
        raise HTTPException(status_code=500, detail="Database error while resetting status")

@router.post("/{client_id}")
async def upload_cpl(
    client_id: int,
    background_tasks: BackgroundTasks,
    files: list[UploadFile] = File(...),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not files or len(files) == 0:
        raise HTTPException(400, "No files uploaded")

    for file in files:
        if not file.filename.lower().endswith((".xlsx", ".xls")):
            raise HTTPException(400, f"Only Excel (.xlsx, .xls) files allowed. Invalid file: {file.filename}")

    product_upload = _get_product_upload_payload(client_id)
    product_upload_status = product_upload.get("status") if product_upload else None

    if product_upload_status == "processing":
        raise HTTPException(
            status_code=409,
            detail="Product upload is still in progress for this client. Please wait until it completes before uploading CPL.",
        )

    if product_upload_status == "failed":
        raise HTTPException(
            status_code=409,
            detail="The latest product upload for this client failed. Re-upload the products successfully before uploading CPL.",
        )

    if product_upload_status in {None, "idle"}:
        has_products = db.query(ProductMaster.product_id).filter(
            ProductMaster.client_id == client_id,
            ProductMaster.is_deleted.is_(False)
        ).first() is not None

        if not has_products:
            raise HTTPException(
                status_code=409,
                detail="Upload products for this client before uploading CPL.",
            )
        else:
            product_upload_status = "completed"

    if product_upload_status != "completed":
        raise HTTPException(
            status_code=409,
            detail=f"Product upload must be completed before uploading CPL. Current status: {product_upload_status}.",
        )

    from app.services.jobs import create_job

    job = create_job(db, client_id, current_user["email"])
    job_id = job.job_id

    invalidate_pattern(redis_client, "jobs:list:*")

    file_data = []
    for file in files:
        content = await file.read()
        file_data.append({
            "filename": file.filename,
            "content": content,
            "content_type": file.content_type,
            "size": file.size
        })

    initial_payload = {
        "status": "processing",
        "message": "Starting analysis...",
        "percent": 0,
        "job_id": job_id,
        "client_id": client_id,
        "last_updated_at": datetime.now(timezone.utc).isoformat(),
    }
    _set_analysis_status(client_id, initial_payload)
    _set_analysis_status_by_job(job_id, initial_payload)

    background_tasks.add_task(
        run_analysis_background,
        client_id,
        file_data,
        current_user["email"],
        job_id
    )

    return {"status": "processing", "message": "Analysis started in background", "job_id": job_id}

def run_analysis_background(client_id: int, file_data: list[dict], user_email: str, job_id: int):
    db = SessionLocal()
    try:
        wrapped_files = [
            FileWrapper(f["filename"], f["content"], f["content_type"], f["size"])
            for f in file_data
        ]

        def progress_callback(message: str, percent: int, **kwargs):
            payload = {
                "status": "processing",
                "message": message,
                "percent": percent,
                "job_id": job_id,
                "client_id": client_id,
                "last_updated_at": datetime.now(timezone.utc).isoformat(),
            }
            _set_analysis_status(client_id, payload)
            _set_analysis_status_by_job(job_id, payload)
            redis_client.publish(f"events:analysis:{client_id}", format_sse_event(payload))
            redis_client.publish(f"events:analysis:job:{job_id}", format_sse_event(payload))

        result = upload_cpl_service(
            db=db,
            client_id=client_id,
            files=wrapped_files,
            user_email=user_email,
            progress_callback=progress_callback,
            job_id=job_id
        )
        
        final_payload = {
            "status": "completed",
            "message": "Analysis completed successfully",
            "percent": 100,
            "job_id": job_id,
            "client_id": client_id,
            "last_updated_at": datetime.now(timezone.utc).isoformat(),
            "result": result.model_dump()
        }
        _set_analysis_status(client_id, final_payload)
        _set_analysis_status_by_job(job_id, final_payload)
        redis_client.publish(f"events:analysis:{client_id}", format_sse_event(final_payload))
        redis_client.publish(f"events:analysis:job:{job_id}", format_sse_event(final_payload))

        invalidate_pattern(redis_client, "products:all:*")
        invalidate_pattern(redis_client, f"products:client:{client_id}:*")
        invalidate_pattern(redis_client, "jobs:list:*")
        invalidate_pattern(redis_client, "clients:all:*")
        invalidate_keys(redis_client, "clients:approved", f"clients:id:{client_id}")

    except Exception as e:
        error_payload = {
            "status": "failed",
            "message": str(e),
            "percent": 0,
            "job_id": job_id,
            "client_id": client_id,
            "last_updated_at": datetime.now(timezone.utc).isoformat(),
        }
        _set_analysis_status(client_id, error_payload)
        _set_analysis_status_by_job(job_id, error_payload)
        redis_client.publish(f"events:analysis:{client_id}", format_sse_event(error_payload))
        redis_client.publish(f"events:analysis:job:{job_id}", format_sse_event(error_payload))
    finally:
        db.close()
