"""Album pipeline: prepare_album -> one process_photo task per photo (any worker) -> finish_album."""

import shutil
import zipfile
from pathlib import Path
from uuid import UUID

from celery import chord

from app.celery_app import celery
from app.config import get_settings
from app.database import SessionLocal
from app.models.job import Job, JobStatus
from app.services.album_images import (
    MAX_PHOTOS,
    AlbumError,
    discover_images,
    extract_zip,
    process_image,
)
from app.services.album_pdf import build_album_pdf
from app.services.progress import count_done, publish_progress

settings = get_settings()

ACTIVE = (JobStatus.queued, JobStatus.running)


def _load_job(job_id: UUID) -> Job:
    with SessionLocal() as db:
        job = db.get(Job, job_id)
        if not job:
            raise AlbumError(f"Job {job_id} not found")
        return job


def _emit(
    job_id: UUID,
    progress: int,
    stage: str,
    message: str,
    status: JobStatus = JobStatus.running,
    **fields,
) -> bool:
    """Save and publish progress. Returns False if the job was already cancelled, failed or completed."""
    message = message[:500]
    with SessionLocal() as db:
        updated = (
            db.query(Job)
            .filter(Job.id == job_id, Job.status.in_(ACTIVE))
            .update({"progress": progress, "stage": stage, "message": message, "status": status, **fields})
        )
        db.commit()
    if updated:
        publish_progress(job_id, progress=progress, stage=stage, message=message, status=status.value)
    return bool(updated)


def _retry_or_fail(task, job_id: UUID, exc: Exception):
    # A bad upload stays bad, so only retry unexpected errors.
    if isinstance(exc, AlbumError) or task.request.retries >= task.max_retries:
        _emit(job_id, 0, "failed", str(exc), JobStatus.failed, error=str(exc))
        raise exc
    raise task.retry(exc=exc, countdown=2)


def _build_zip(files: list[Path], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in files:
            zf.write(path, arcname=path.name)


@celery.task(bind=True, max_retries=1)
def prepare_album(self, job_id: str) -> None:
    uid = UUID(job_id)
    try:
        if not _emit(uid, 3, "validate", "Loading album job"):
            return
        payload = dict(_load_job(uid).payload)
        raw_dir = Path(payload["work_dir"]) / "raw"
        if not raw_dir.exists():
            raise AlbumError("Upload workspace missing")

        zips = sorted(p for p in raw_dir.iterdir() if p.suffix.lower() == ".zip")
        if zips:
            if not _emit(uid, 8, "extract", "Unpacking ZIP"):
                return
            unzipped = raw_dir / "unzipped"
            shutil.rmtree(unzipped, ignore_errors=True)  # left over if this task is being retried
            for n, path in enumerate(zips):
                extract_zip(path, unzipped / str(n))

        images = discover_images(raw_dir)
        if not images:
            raise AlbumError("No images found in upload (jpg, png, webp, gif, …)")
        if len(images) > MAX_PHOTOS:
            raise AlbumError(f"Too many photos: {len(images)} (max {MAX_PHOTOS})")

        payload["image_count"] = len(images)
        if not _emit(uid, 12, "process", f"Processing 0/{len(images)} photos", payload=payload):
            return
        chord(process_photo.s(job_id, i, str(src), len(images)) for i, src in enumerate(images))(
            finish_album.s(job_id)
        )
    except Exception as exc:
        _retry_or_fail(self, uid, exc)


@celery.task(bind=True, max_retries=1)
def process_photo(self, job_id: str, index: int, src: str, total: int) -> str | None:
    uid = UUID(job_id)
    try:
        job = _load_job(uid)
        if job.status not in ACTIVE:
            return None
        source = Path(src)
        out = process_image(
            source,
            Path(job.payload["work_dir"]) / "processed" / f"{index:04d}_{source.stem}.jpg",
            max_width=job.payload["max_width"],
            quality=job.payload["quality"],
            strip_exif=job.payload["strip_exif"],
        )
        done = count_done(uid, index)
        _emit(uid, 12 + int(done / total * 70), "process", f"Processing {done}/{total} photos")
        return str(out)
    except Exception as exc:
        _retry_or_fail(self, uid, exc)


@celery.task(bind=True, max_retries=1)
def finish_album(self, photos: list[str | None], job_id: str) -> None:
    uid = UUID(job_id)
    pdf_path = Path(settings.pdf_output_dir) / f"{job_id}.pdf"
    zip_path = Path(settings.pdf_output_dir) / f"{job_id}.zip"
    try:
        if not _emit(uid, 86, "pack", "Building compressed ZIP"):
            return
        files = [Path(p) for p in photos]
        _build_zip(files, zip_path)

        if _emit(uid, 92, "render_pdf", "Building album PDF"):
            job = _load_job(uid)
            build_album_pdf(
                files,
                pdf_path,
                title=job.title,
                layout=job.payload["layout"],
                grid_cols=job.payload["grid_cols"],
            )
            # Paths are saved together with the status, so "completed" always means downloadable.
            if _emit(
                uid,
                100,
                "finalize",
                "Album ready to download",
                JobStatus.completed,
                result_path=str(pdf_path),
                payload={**job.payload, "result_zip": str(zip_path)},
            ):
                return
        # Cancelled along the way.
        pdf_path.unlink(missing_ok=True)
        zip_path.unlink(missing_ok=True)
    except Exception as exc:
        _retry_or_fail(self, uid, exc)
