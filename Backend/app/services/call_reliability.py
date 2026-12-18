
import asyncio
import logging
from datetime import timedelta

from sqlalchemy.orm import Session

from livekit import api

from app.db.database import SessionLocal
from app.db.models.call_reliability import CallCleanupJob
from app.core.config import settings
from app.utils.timezone import now_ist


logger = logging.getLogger(__name__)

MAX_CLEANUP_ATTEMPTS = 10
CLEANUP_POLL_INTERVAL = 5


def _enqueue_cleanup_job(
    job_type: str,
    room_name: str,
    user_id: int | None = None,
) -> bool:
    """Persist a cleanup job and avoid duplicate pending jobs."""

    if not room_name:
        return False

    db: Session = SessionLocal()

    try:
        query = db.query(CallCleanupJob).filter(
            CallCleanupJob.job_type == job_type,
            CallCleanupJob.room_name == room_name,
            CallCleanupJob.status == "pending",
        )

        if job_type == "remove_participant":
            query = query.filter(CallCleanupJob.user_id == user_id)

        if query.first():
            logger.info(
                "Cleanup job already pending: type=%s room=%s user=%s",
                job_type,
                room_name,
                user_id,
            )
            return True

        job = CallCleanupJob(
            job_type=job_type,
            room_name=room_name,
            user_id=user_id,
            status="pending",
            attempts=0,
            next_retry_at=now_ist(),
        )

        db.add(job)
        db.commit()

        logger.info(
            "Cleanup job queued: type=%s room=%s user=%s",
            job_type,
            room_name,
            user_id,
        )
        return True

    except Exception:
        db.rollback()
        logger.exception(
            "Unable to enqueue cleanup job: type=%s room=%s user=%s",
            job_type,
            room_name,
            user_id,
        )
        return False

    finally:
        db.close()


def enqueue_room_cleanup(room_name: str) -> bool:
    """Persist a LiveKit room deletion job."""

    return _enqueue_cleanup_job(
        job_type="delete_room",
        room_name=room_name,
    )


def enqueue_participant_cleanup(
    room_name: str,
    user_id: int,
) -> bool:
    """Persist a LiveKit participant removal job."""

    if user_id is None:
        return False

    return _enqueue_cleanup_job(
        job_type="remove_participant",
        room_name=room_name,
        user_id=user_id,
    )


def _is_not_found_error(exc: Exception) -> bool:
    """
    Treat already-deleted rooms or participants as successful cleanup.
    """

    values = []

    for attr in ("code", "status", "status_code"):
        value = getattr(exc, attr, None)

        if callable(value):
            try:
                value = value()
            except Exception:
                value = None

        if value is not None:
            values.append(str(value).lower())

    values.append(str(exc).lower())

    error_text = " ".join(values)

    not_found_indicators = (
        "not_found",
        "not found",
        "does not exist",
        "no such room",
        "no such participant",
        "room_not_found",
        "participant_not_found",
    )

    return any(
        indicator in error_text
        for indicator in not_found_indicators
    )


async def _execute_cleanup_job(job: CallCleanupJob) -> None:
    """Execute one cleanup operation against LiveKit."""

    client = api.LiveKitAPI(
        settings.LIVEKIT_URL,
        settings.LIVEKIT_API_KEY,
        settings.LIVEKIT_API_SECRET,
    )

    try:
        if job.job_type == "delete_room":
            await client.room.delete_room(
                api.DeleteRoomRequest(room=job.room_name)
            )

        elif job.job_type == "remove_participant":
            if job.user_id is None:
                raise ValueError(
                    "user_id is required for participant cleanup"
                )

            await client.room.remove_participant(
                api.RoomParticipantIdentity(
                    room=job.room_name,
                    identity=str(job.user_id),
                )
            )

        else:
            raise ValueError(
                f"Unsupported cleanup job type: {job.job_type}"
            )

    except Exception as exc:
        if _is_not_found_error(exc):
            logger.info(
                "LiveKit resource already absent; cleanup considered successful: "
                "type=%s room=%s user=%s",
                job.job_type,
                job.room_name,
                job.user_id,
            )
            return

        raise

    finally:
        await client.aclose()


def _retry_delay_seconds(attempts: int) -> int:
    """Exponential retry delay capped at one hour."""

    return min(
        60 * (2 ** max(attempts - 1, 0)),
        3600,
    )


async def process_one_cleanup_job() -> bool:
    """
    Process one due cleanup job.

    The database row lock remains held while the LiveKit request runs.
    If the worker crashes, the uncommitted transaction is rolled back
    when the database session closes, allowing the job to be retried.
    """

    db: Session = SessionLocal()

    try:
        job = (
            db.query(CallCleanupJob)
            .filter(
                CallCleanupJob.status == "pending",
                CallCleanupJob.next_retry_at <= now_ist(),
            )
            .order_by(CallCleanupJob.id.asc())
            .with_for_update()
            .first()
        )

        if job is None:
            db.rollback()
            return False

        job_id = job.id

        # Execute the external LiveKit operation separately from DB updates.
        try:
            await _execute_cleanup_job(job)

        except asyncio.CancelledError:
            raise

        except Exception as exc:
            job.attempts += 1
            job.last_error = str(exc)[:4000]
            job.updated_at = now_ist()

            if job.attempts >= MAX_CLEANUP_ATTEMPTS:
                job.status = "failed"

                logger.error(
                    "Cleanup job %s permanently failed after %s attempts: %s",
                    job_id,
                    job.attempts,
                    exc,
                )

            else:
                job.status = "pending"
                job.next_retry_at = now_ist() + timedelta(
                    seconds=_retry_delay_seconds(job.attempts)
                )

                logger.warning(
                    "Cleanup job %s failed. Attempt %s/%s. Retry scheduled: %s",
                    job_id,
                    job.attempts,
                    MAX_CLEANUP_ATTEMPTS,
                    exc,
                )

            db.commit()
            return True

        # LiveKit operation succeeded.
        job.status = "completed"
        job.last_error = None
        job.updated_at = now_ist()

        db.commit()

        logger.info("Cleanup job %s completed successfully", job_id)
        return True

    except asyncio.CancelledError:
        db.rollback()
        raise

    except Exception:
        db.rollback()
        logger.exception("Cleanup worker database error")
        return False

    finally:
        db.close()


async def cleanup_retry_loop() -> None:
    """Continuously process pending LiveKit cleanup jobs."""

    logger.info("LiveKit cleanup retry worker started")

    while True:
        try:
            processed = await process_one_cleanup_job()

            if not processed:
                await asyncio.sleep(CLEANUP_POLL_INTERVAL)

        except asyncio.CancelledError:
            logger.info("LiveKit cleanup retry worker stopped")
            raise

        except Exception:
            logger.exception("Unexpected cleanup worker error")
            await asyncio.sleep(CLEANUP_POLL_INTERVAL)
