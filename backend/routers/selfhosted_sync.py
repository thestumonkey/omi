"""[fork-only] Phone and desktop recording uploads without the batch pipeline.

Upstream's upload route only hands recordings to its batch pipeline (GPU workers and
Google Cloud Tasks) and answers 409 when that is off. Here the upload is stored,
answered with 202, and processed in this process by utils/sync/selfhosted_pipeline.py.
The app then polls upstream's GET /v2/sync-local-files/{job_id}, which still works.

The tail of routers/sync.py calls replace_upload_routes(). Upstream's own handler stays
in its file, unused, so an upstream change to it cannot conflict with the fork.
"""

import dataclasses
import logging
import shutil
import time
import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse

from database.sync_jobs import (
    SyncLedgerFenceMode,
    create_sync_job,
    delete_sync_job,
    get_sync_ledger_fence_mode,
    mark_job_completed,
    mark_job_failed,
    release_job_run_lock,
    try_acquire_job_run_lock,
    try_acquire_sync_job_run_lock,
)
from database.sync_ledger import claim_sync_content, release_sync_content_claim
from models.geolocation import geolocation_from_private_header
from models.sync_contract import SYNC_LOCAL_FILES_V2_RESPONSES
from models.sync_job_status import SyncJobStartResponse
from utils.byok import has_byok_keys
from utils.capture import shared_receipt_http
from utils.client_device import resolve_client_device
from utils.executors import db_executor, run_blocking, start_background_task, sync_executor
from utils.multipart import SYNC_AUDIO_MAX_PART_SIZE, max_part_size
from utils.other import endpoints as auth
from utils.other.storage import archive_mobile_batch_raw_files
from utils.request_validation import parse_sync_filename_timestamp
from utils.sync.admission_responses import owner_cancelled_response, sync_content_in_progress_response
from utils.sync.capture_clock import (
    INVALID_CAPTURE_TIME_CODE,
    INVALID_CAPTURE_TIME_DETAIL,
    SyncCaptureTimeRejected,
    capture_clock_offset,
    is_early_capture_time,
)
from utils.sync.capture_manifest import manifest_claims_match_paths, verify_capture_manifest
from utils.sync.content_id import compute_sync_content_id
from utils.sync.empty_upload import EmptySyncUpload, nonempty_manifest_claims, prepare_sync_uploads
from utils.sync.files import detect_source_from_filenames, get_timestamp_from_path
from utils.sync.lanes import SyncLane, classify_sync_lane
from utils.sync.recording_lineage import parse_s1_upload_claims
from utils.sync.selfhosted_pipeline import (
    SyncJobRunLeaseLost,
    bind_or_converge_sync_ledger_completion,
    run_full_pipeline_background_async,
)
from utils.sync.upload_staging import _retrieve_file_paths_v2

logger = logging.getLogger(__name__)

UPLOAD_PATHS = ('/v2/capture-receipts/upload', '/v2/sync-local-files')
# A claimed end may pass the last file's start by one live-capture chunk.
SESSION_CLAIM_TRAILING_SLACK_SECONDS = 60.0


def _has_valid_timestamp(filename: Optional[str]) -> bool:
    if not filename or not filename.endswith('.bin') or '_' not in filename:
        return True  # Not a timestamp problem: staging answers 400 for it.
    try:
        parse_sync_filename_timestamp(filename)
    except ValueError:
        return False
    return True


def without_bad_timestamps(files: List[UploadFile]) -> List[UploadFile]:
    """Leave out files with an impossible time, unless every file has one.

    A pendant with a bad clock can name a file far in the future. Upstream refuses the
    whole batch for it, and the app then marks every recording in it as rejected.
    """
    valid = [file for file in files if _has_valid_timestamp(file.filename)]
    if not valid or len(valid) == len(files):
        return files
    logger.warning(
        'event=sync_invalid_timestamp_files outcome=skipped skipped=%d kept=%d', len(files) - len(valid), len(valid)
    )
    return valid


def _server_clock_bounds(paths: List[str], start: Optional[float], end: Optional[float]):
    """Shift the client's recording bounds to the server clock; reset clocks prove none."""
    if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
        return start, end
    starts = [float(get_timestamp_from_path(path)) for path in paths]
    if any(is_early_capture_time(value) for value in starts):
        return None, None
    end = min(float(end), max(starts) + SESSION_CLAIM_TRAILING_SLACK_SECONDS)
    offset = max(0.0, capture_clock_offset(max(starts)))
    return float(start) - offset, end - offset


def _accepted(job_id: str, status: str, total_files: int, lane: str, total_segments: int = 0) -> JSONResponse:
    return JSONResponse(
        status_code=202,
        content={
            'job_id': job_id,
            'status': status,
            'total_files': total_files,
            'total_segments': total_segments,
            'poll_after_ms': 3000 if status == 'queued' else 0,
            'lane': lane,
        },
    )


@max_part_size(SYNC_AUDIO_MAX_PART_SIZE)
async def sync_local_files_v2(
    files: List[UploadFile] = File(...),
    uid: str = Depends(auth.get_current_user_uid),
    conversation_id: Optional[str] = Query(None),
    recording_session_id: Optional[str] = Query(None),
    audio_start_seconds: Optional[float] = Query(None),
    audio_end_seconds: Optional[float] = Query(None),
    repair_job_id: Optional[str] = Query(None),
    x_app_platform: Optional[str] = Header(None, alias='X-App-Platform'),
    x_device_id_hash: Optional[str] = Header(None, alias='X-Device-Id-Hash'),
    x_app_version: Optional[str] = Header(None, alias='X-App-Version'),
    x_omi_sync_capture_manifest: Optional[str] = Header(None, alias='X-Omi-Sync-Capture-Manifest'),
    x_omi_capture_evidence: Optional[str] = Header(None, alias='X-Omi-Capture-Evidence'),
    x_omi_firmware_version: Optional[str] = Header(None, alias='X-Omi-Firmware-Version'),
    x_omi_device_model: Optional[str] = Header(None, alias='X-Omi-Device-Model'),
    x_omi_conversation_geolocation: Optional[str] = Header(None, alias='X-Omi-Conversation-Geolocation'),
):
    """Store the files, answer 202, then process them in the background."""
    if repair_job_id:
        # Repairs belong to a batch job, and this server never makes one.
        return JSONResponse(
            status_code=409,
            content={'code': 'sync_repair_bundle_changed', 'detail': 'Retain the original complete local upload'},
        )
    received_at = time.time()
    upload_filenames = [file.filename or '' for file in files]
    try:
        files = await run_blocking(sync_executor, prepare_sync_uploads, files, uid)
    except EmptySyncUpload:
        return JSONResponse(status_code=200, content={'new_memories': [], 'updated_memories': []})

    fence_mode = await run_blocking(db_executor, get_sync_ledger_fence_mode)
    if fence_mode is SyncLedgerFenceMode.STANDBY:
        return JSONResponse(
            status_code=503,
            headers={'Retry-After': '60'},
            content={'code': 'sync_ledger_fence_cutover', 'detail': 'Sync is paused; local audio was not consumed'},
        )
    fenced = fence_mode is SyncLedgerFenceMode.ACTIVE

    device = resolve_client_device(
        x_app_platform=x_app_platform, x_device_id_hash=x_device_id_hash, x_app_version=x_app_version
    )
    geolocation = geolocation_from_private_header(x_omi_conversation_geolocation)
    recording_session_id = (recording_session_id or '').strip() or None
    manifest_claims = nonempty_manifest_claims(
        verify_capture_manifest(
            x_omi_sync_capture_manifest, uid, device.client_device_id, conversation_id, upload_filenames
        ),
        [file.filename or '' for file in files],
    )
    if manifest_claims is None:
        # A signed manifest covers the exact file list, so only drop files without one.
        files = without_bad_timestamps(files)
    filenames = [file.filename or '' for file in files]
    capture_claims = parse_s1_upload_claims(x_omi_capture_evidence, filenames)

    decision = classify_sync_lane(filenames, client_device_id=None)
    if not decision.automatic_recovery_allowed:
        return JSONResponse(
            status_code=422,
            content={
                'code': 'backfill_lookback_exceeded',
                'detail': 'Recording is older than the automatic recovery window; local audio was not consumed',
                'lane': decision.lane.value,
            },
        )
    # Upstream runs old recordings on a separate queue. There is one lane here.
    decision = dataclasses.replace(decision, lane=SyncLane.FRESH)
    lane = decision.lane.value
    source = detect_source_from_filenames(filenames)

    job_id = str(uuid.uuid4())
    job_dir = f'syncing/{uid}/{job_id}'
    content_id = None
    claimed = False
    handed_over = False
    try:
        try:
            paths = await run_blocking(sync_executor, _retrieve_file_paths_v2, files, uid, job_id)
        except SyncCaptureTimeRejected:
            logger.info('sync_upload_refused uid=%s status=400 reason=invalid_capture_time', uid)
            return JSONResponse(
                status_code=400, content={'code': INVALID_CAPTURE_TIME_CODE, 'detail': INVALID_CAPTURE_TIME_DETAIL}
            )
        if manifest_claims is not None and not await run_blocking(
            sync_executor, manifest_claims_match_paths, manifest_claims, paths
        ):
            return JSONResponse(
                status_code=422,
                content={
                    'code': 'capture_manifest_mismatch',
                    'detail': 'Fresh capture manifest did not match the uploaded audio',
                },
            )
        early = any(is_early_capture_time(get_timestamp_from_path(path)) for path in paths)
        audio_start_seconds, audio_end_seconds = _server_clock_bounds(paths, audio_start_seconds, audio_end_seconds)
        content_id = await run_blocking(sync_executor, compute_sync_content_id, uid, paths)

        # Keep the original bytes before decode. A failure here leaves them on the phone.
        archive_paths = await run_blocking(
            sync_executor,
            archive_mobile_batch_raw_files,
            uid,
            paths,
            {
                'app_version': device.app_version,
                'firmware': x_omi_firmware_version,
                'device_model': x_omi_device_model,
                'conversation_id': conversation_id,
                'sync_job_id': job_id,
            },
        )

        await run_blocking(
            db_executor,
            create_sync_job,
            uid,
            total_files=len(files),
            total_segments=0,
            job_id=job_id,
            recording_ids=[recording_session_id] if recording_session_id else [],
            target_conversation_id=conversation_id,
            lane=lane,
            capture_time_trust=decision.trust.value,
            recording_age_seconds=decision.maximum_age_seconds,
            content_id=content_id,
            dispatch_mode='inline',
            ledger_fence_mode=fence_mode.value,
        )
        claim = await run_blocking(db_executor, claim_sync_content, uid, content_id, job_id, lane)
        outcome = claim.get('outcome')
        if outcome == 'owner_cancelled':
            await run_blocking(db_executor, mark_job_failed, job_id, 'Owner cancelled', reason_code='owner_cancelled')
            return owner_cancelled_response(claim.get('job_id'), total_files=len(files), lane=lane)
        if outcome in {'completed', 'held'}:
            result = claim.get('result') or {}
            await run_blocking(db_executor, mark_job_completed, job_id, result)
            return _accepted(job_id, 'completed', len(files), lane, result.get('total_segments', 0))
        if outcome == 'capped':
            # 202 with a failed job: the app retries this content with its own per-file budget.
            await run_blocking(
                db_executor,
                mark_job_failed,
                job_id,
                'Repeated content failure paused',
                reason_code='sync_repeat_failure_paused',
            )
            return _accepted(job_id, 'failed', len(files), lane)
        if outcome == 'busy':
            await run_blocking(db_executor, delete_sync_job, job_id)
            return sync_content_in_progress_response(claim.get('job_id'))
        claimed = True

        acquire = try_acquire_sync_job_run_lock if fenced else try_acquire_job_run_lock
        lock_token = await run_blocking(db_executor, acquire, job_id)
        if not lock_token:
            # Nothing would run the job, so do not answer 202. The handler below frees the claim.
            raise RuntimeError('sync run lock unavailable')
        if fenced:
            try:
                done = await run_blocking(
                    db_executor,
                    bind_or_converge_sync_ledger_completion,
                    job_id=job_id,
                    uid=uid,
                    content_id=content_id,
                    run_lock_token=lock_token,
                )
            except SyncJobRunLeaseLost:
                claimed = False  # A newer worker owns this content now.
                await run_blocking(db_executor, release_job_run_lock, job_id, lock_token)
                return _accepted(job_id, 'queued', len(files), lane)
            if done is not None:
                await run_blocking(db_executor, release_job_run_lock, job_id, lock_token)
                return _accepted(job_id, 'completed', len(files), lane, done.get('total_segments', 0))

        start_background_task(
            run_full_pipeline_background_async(
                job_id,
                uid,
                list(paths),
                source,
                False,  # should_lock: a self-hosted server has no paid limits
                job_dir,
                conversation_id,
                geolocation=geolocation,
                client_device_id=device.client_device_id,
                client_platform=device.platform,
                sync_lane=lane,
                content_id=content_id,
                run_lock_token=lock_token if fenced else None,
                inline_run_lock_token=lock_token,
                content_run_bound=fenced,
                ledger_fence_active=fenced,
                raw_capture_paths=archive_paths or None,
                capture_evidence_claims=capture_claims or None,
                recording_session_id=recording_session_id,
                audio_start_seconds=audio_start_seconds,
                audio_end_seconds=audio_end_seconds,
                capture_received_at=received_at if early else None,
            ),
            name=f'sync_pipeline:{job_id}',
        )
        handed_over = True
        logger.info(
            'event=selfhosted_sync_upload outcome=queued uid=%s job_id=%s files=%d reason=%s byok=%s',
            uid,
            job_id,
            len(files),
            decision.reason,
            has_byok_keys(),
        )
        return _accepted(job_id, 'queued', len(files), lane)
    except HTTPException as error:
        if error.status_code != 400:
            raise
        code = error.detail.get('code', 'server_refused') if isinstance(error.detail, dict) else 'server_refused'
        logger.info('sync_upload_refused uid=%s status=400 reason=%s', uid, code)
        return JSONResponse(status_code=400, content={'code': code, 'detail': 'Invalid sync file format'})
    except Exception as error:
        logger.error('event=sync_ingest outcome=failed exception_type=%s', type(error).__name__)
        if claimed:
            try:
                await run_blocking(db_executor, release_sync_content_claim, uid, content_id, job_id)
            except Exception as release_error:
                logger.error(
                    'event=sync_ingest outcome=claim_release_failed exception_type=%s', type(release_error).__name__
                )
        raise HTTPException(
            status_code=500, detail='Sync upload could not be accepted; local audio remains available.'
        ) from error
    finally:
        if not handed_over:
            await run_blocking(sync_executor, shutil.rmtree, job_dir, True)


def replace_upload_routes(router: APIRouter) -> None:
    """Take upstream's upload handler off its two paths and serve them from here."""
    found = {r.path for r in router.routes if r.path in UPLOAD_PATHS and 'POST' in r.methods}
    if found != set(UPLOAD_PATHS):
        raise RuntimeError(f'upstream moved the upload routes; expected {UPLOAD_PATHS}, found {sorted(found)}')
    router.routes[:] = [r for r in router.routes if not (r.path in UPLOAD_PATHS and 'POST' in r.methods)]
    for path in UPLOAD_PATHS:
        router.add_api_route(
            path,
            sync_local_files_v2,
            methods=['POST'],
            status_code=202,
            response_model=SyncJobStartResponse,
            responses=SYNC_LOCAL_FILES_V2_RESPONSES,
            dependencies=[Depends(shared_receipt_http.expand_upload)] if 'receipts' in path else [],
        )
