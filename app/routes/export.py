from fastapi import APIRouter, Depends, BackgroundTasks, HTTPException, UploadFile, File
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from app.auth.dependencies import get_current_user
from app.database import get_db, SessionLocal
from app.services.export import export_products_excel, export_price_modifications_excel, get_master_filename
from io import BytesIO
from typing import List, Optional
from fastapi import Query
from datetime import datetime, timezone
import asyncio
import time
import uuid
import json
import logging
from app.redis_client import redis_client
from app.utils.sse import event_generator, format_sse_event, redis_async
from app.utils.s3_upload import upload_export, generate_presigned_url
from app.models.client_profiles import ClientProfile
from app.models.client_contracts import ClientContracts
from app.models.jobs import Job
from app.models.modification_action import ModificationAction
from app.models.product_master import ProductMaster



logger = logging.getLogger(__name__)

router = APIRouter(prefix="/export", tags=["Export"])

EXPORT_TASK_TTL = 60 * 60 * 24

# Same rationale as ANALYSIS_STALE_SECONDS in routes/pricelist.py: export
# also runs as an in-process BackgroundTask, so an OOM-killed worker
# skips the except block entirely and never writes "failed" - the last
# successful notify() just freezes there without this check.
EXPORT_STALE_SECONDS = 5 * 60
STALE_RECHECK_INTERVAL_SECONDS = 30

def _export_status_key(task_id: str) -> str:
    return f"export:task:{task_id}"

def _set_export_status(task_id: str, payload: dict) -> None:
    redis_client.setex(_export_status_key(task_id), EXPORT_TASK_TTL, json.dumps(payload))

def _get_export_status(task_id: str) -> dict | None:
    payload = redis_client.get(_export_status_key(task_id))
    return json.loads(payload) if payload else None

def _parse_iso(ts: str | None):
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None

def _is_export_stale(payload: dict | None) -> bool:
    if not payload or payload.get("status") != "processing":
        return False
    last_updated = _parse_iso(payload.get("last_updated_at"))
    if not last_updated:
        return False
    age = (datetime.now(timezone.utc) - last_updated).total_seconds()
    return age > EXPORT_STALE_SECONDS

def _mark_export_stale_if_dead(task_id: str, payload: dict | None) -> dict | None:
    """If `payload` looks like a dead export task, flip it to "failed" in
    Redis and publish that so any listening SSE client unsticks, returning
    the updated payload. Otherwise returns `payload` unchanged.
    """
    if not _is_export_stale(payload):
        return payload

    failed_payload = {
        **payload,
        "status": "failed",
        "message": (
            "Export appears to have stalled or crashed (no progress for "
            f"over {EXPORT_STALE_SECONDS // 60} minutes). Please try again."
        ),
    }
    _set_export_status(task_id, failed_payload)
    try:
        redis_client.publish(f"events:export:{task_id}", format_sse_event(failed_payload))
    except Exception:
        pass
    logger.warning(
        "Marked stale export task_id=%s as failed (no heartbeat in over %ss)",
        task_id, EXPORT_STALE_SECONDS,
    )
    return failed_payload

def _get_modifications_cache_key(job_id: Optional[int], types: Optional[List[str]]) -> str:
    sorted_types = ",".join(sorted(types)) if types else "all"
    return f"export:cache:modifications:{job_id}:{sorted_types}"

def _get_products_cache_key(client_id: Optional[int]) -> str:
    id_str = client_id if client_id is not None else "all"
    return f"export:cache:products:{id_str}"


@router.get("/events/{task_id}")
async def get_export_events(task_id: str, current_user=Depends(get_current_user)):
    channel = f"events:export:{task_id}"

    # Catch a dead/stalled export right at connect time.
    status = _mark_export_stale_if_dead(task_id, _get_export_status(task_id))

    async def sse_wrapper():
        if status:
            yield f"data: {format_sse_event(status)}\n\n"
            if status.get("status") in ["completed", "failed"]:
                return

        # Also catch a task that dies *while* this connection is already
        # open - see the equivalent loop in routes/pricelist.py for why a
        # periodic re-check (rather than only relying on a "failed" event
        # ever being published) is needed for a SIGKILL'd worker.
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
                    current = _get_export_status(task_id)
                    updated = _mark_export_stale_if_dead(task_id, current)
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


@router.get("/download/{task_id}")
def download_export(task_id: str, current_user=Depends(get_current_user)):
    status = _get_export_status(task_id)
    if not status or status.get("status") != "completed":
        raise HTTPException(404, "Export not found or still processing")

    s3_key = status.get("s3_key")
    filename = status.get("filename")
    url = generate_presigned_url(s3_key, filename=filename)
    return {"url": url, "filename": filename}


@router.post("/price-modifications")
def start_export_price_modifications(
    background_tasks: BackgroundTasks,
    client_id: Optional[int] = Query(None),
    job_id: Optional[int] = Query(None),
    types: Optional[List[str]] = Query(None),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # Check cache
    cache_key = _get_modifications_cache_key(job_id, types)
    cached_task_id = redis_client.get(cache_key)
    if cached_task_id:
        if isinstance(cached_task_id, bytes):
            cached_task_id = cached_task_id.decode("utf-8")
        status = _get_export_status(cached_task_id)
        if status and status.get("status") == "completed":
            return {"task_id": cached_task_id}

    exists_query = db.query(ModificationAction.action_id)
    if types:
        exists_query = exists_query.filter(ModificationAction.action_type.in_(types))
    if client_id:
        exists_query = exists_query.filter(ModificationAction.client_id == client_id)
    if job_id:
        exists_query = exists_query.filter(ModificationAction.job_id == job_id)
    
    if not exists_query.first():
        raise HTTPException(status_code=404, detail="No price modifications found for the specified filters.")


    task_id = str(uuid.uuid4())
    _set_export_status(task_id, {
        "status": "processing",
        "percent": 0,
        "message": "Starting export...",
        "last_updated_at": datetime.now(timezone.utc).isoformat(),
    })

    background_tasks.add_task(
        run_export_modifications_background,
        task_id,
        client_id,
        job_id,
        types,
        current_user["email"]
    )
    return {"task_id": task_id}


@router.post("/")
def start_export_products(
    background_tasks: BackgroundTasks,
    client_id: Optional[int] = Query(None),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if client_id is None:
        raise HTTPException(status_code=400, detail="Client ID is required for product export.")

    # Check cache
    cache_key = _get_products_cache_key(client_id)
    cached_task_id = redis_client.get(cache_key)
    if cached_task_id:
        if isinstance(cached_task_id, bytes):
            cached_task_id = cached_task_id.decode("utf-8")
        status = _get_export_status(cached_task_id)
        if status and status.get("status") == "completed":
            return {"task_id": cached_task_id}

    # Verify products exist before starting background task
    product_exists = db.query(ProductMaster.product_id).filter(
        ProductMaster.client_id == client_id,
        ProductMaster.is_deleted.is_(False)
    ).first()
    
    if not product_exists:
        raise HTTPException(status_code=404, detail="No products found for this client to export.")


    task_id = str(uuid.uuid4())
    _set_export_status(task_id, {
        "status": "processing",
        "percent": 0,
        "message": "Starting export...",
        "last_updated_at": datetime.now(timezone.utc).isoformat(),
    })

    background_tasks.add_task(
        run_export_products_background,
        task_id,
        client_id,
        current_user["email"]
    )
    return {"task_id": task_id}


def run_export_modifications_background(task_id, client_id, job_id, types, user_email):
    db = SessionLocal()
    try:
        def notify(message, percent):
            payload = {
                "status": "processing",
                "percent": percent,
                "message": message,
                "last_updated_at": datetime.now(timezone.utc).isoformat(),
            }
            _set_export_status(task_id, payload)
            redis_client.publish(f"events:export:{task_id}", format_sse_event(payload))

        total_query = db.query(ModificationAction).filter(ModificationAction.action_type.in_(types if types else []))
        if client_id: total_query = total_query.filter(ModificationAction.client_id == client_id)
        if job_id: total_query = total_query.filter(ModificationAction.job_id == job_id)
        total_rows = total_query.count()

        def progress_callback(processed):
            if total_rows > 0:
                percent = 20 + int(50 * (processed / total_rows))
                notify(f"Generating Excel (Row {processed:,} / {total_rows:,})...", percent)

        notify("Preparing data...", 10)
        wb = export_price_modifications_excel(db, client_id, job_id, types, progress_callback=progress_callback)
        
        notify("Saving file...", 70)
        stream = BytesIO()
        wb.save(stream)

        stream.seek(0)
        
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        filename = f"modifications_{date_str}.xlsx"
        
        try:
            if not client_id and job_id:
                job = db.query(Job).filter_by(job_id=job_id).first()
                if job:
                    client_id = job.client_id

            client = db.query(ClientProfile).filter_by(client_id=client_id).first()
            if client:
                clean_name = "".join(c if c.isalnum() else "_" for c in client.company_name)
                contract = db.query(ClientContracts).filter_by(client_id=client_id).first()
                contract_num = contract.contract_number if contract else "NoContract"
                filename = f"{clean_name}_{contract_num}_modifications_{date_str}.xlsx"
        except Exception as e:
            logger.error(f"Error generating descriptive filename: {e}")


        s3_key = upload_export(stream, filename, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        
        final_payload = {
            "status": "completed",
            "percent": 100,
            "message": "Export ready",
            "s3_key": s3_key,
            "filename": filename,
            "last_updated_at": datetime.now(timezone.utc).isoformat(),
        }
        _set_export_status(task_id, final_payload)
        redis_client.publish(f"events:export:{task_id}", format_sse_event(final_payload))

        # Update cache
        cache_key = _get_modifications_cache_key(job_id, types)
        redis_client.setex(cache_key, EXPORT_TASK_TTL, task_id)


    except Exception as e:
        error_payload = {
            "status": "failed",
            "message": str(e),
            "last_updated_at": datetime.now(timezone.utc).isoformat(),
        }
        _set_export_status(task_id, error_payload)
        redis_client.publish(f"events:export:{task_id}", format_sse_event(error_payload))
    finally:
        db.close()

def run_export_products_background(task_id, client_id, user_email):
    db = SessionLocal()
    try:
        def notify(message, percent):
            payload = {
                "status": "processing",
                "percent": percent,
                "message": message,
                "last_updated_at": datetime.now(timezone.utc).isoformat(),
            }
            _set_export_status(task_id, payload)
            redis_client.publish(f"events:export:{task_id}", format_sse_event(payload))

        # Count total rows for progress tracking
        total_query = db.query(ProductMaster).filter(ProductMaster.is_deleted.is_(False))
        if client_id is not None:
            total_query = total_query.filter(ProductMaster.client_id == client_id)
        total_rows = total_query.count()

        def progress_callback(processed):
            if total_rows > 0:
                percent = 20 + int(50 * (processed / total_rows))
                notify(f"Generating Excel (Row {processed:,} / {total_rows:,})...", percent)

        notify("Preparing data...", 10)
        wb = export_products_excel(db, client_id, progress_callback=progress_callback)
        
        notify("Saving file...", 70)
        stream = BytesIO()
        wb.save(stream)

        stream.seek(0)
        
        filename = get_master_filename(db, client_id)
        
        s3_key = upload_export(stream, filename, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        
        final_payload = {
            "status": "completed",
            "percent": 100,
            "message": "Export ready",
            "s3_key": s3_key,
            "filename": filename,
            "last_updated_at": datetime.now(timezone.utc).isoformat(),
        }
        _set_export_status(task_id, final_payload)
        redis_client.publish(f"events:export:{task_id}", format_sse_event(final_payload))

        # Update cache
        cache_key = _get_products_cache_key(client_id)
        redis_client.setex(cache_key, EXPORT_TASK_TTL, task_id)


    except Exception as e:

        error_payload = {
            "status": "failed",
            "message": str(e),
            "last_updated_at": datetime.now(timezone.utc).isoformat(),
        }
        _set_export_status(task_id, error_payload)
        redis_client.publish(f"events:export:{task_id}", format_sse_event(error_payload))
    finally:
        db.close()

