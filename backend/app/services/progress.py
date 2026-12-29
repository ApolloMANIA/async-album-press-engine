import json
from typing import Any
from uuid import UUID

import redis

from app.config import get_settings

settings = get_settings()


def _client() -> redis.Redis:
    return redis.Redis.from_url(settings.redis_url, decode_responses=True)


def channel_for(job_id: UUID | str) -> str:
    return f"job:{job_id}"


def publish_progress(
    job_id: UUID | str,
    *,
    progress: int,
    stage: str,
    message: str,
    status: str,
) -> dict[str, Any]:
    event = {
        "job_id": str(job_id),
        "progress": progress,
        "stage": stage,
        "message": message,
        "status": status,
    }
    _client().publish(channel_for(job_id), json.dumps(event))
    return event


def count_done(job_id: UUID | str, index: int) -> int:
    """Record a finished photo and return how many are done. A redelivered task is counted once."""
    key = f"job:done:{job_id}"
    pipe = _client().pipeline()
    pipe.sadd(key, index)
    pipe.scard(key)
    pipe.expire(key, 3600)
    return pipe.execute()[1]
