import io
import json
import zipfile
from uuid import UUID

import pytest
from conftest import photo

from app.api import jobs
from app.celery_app import celery
from app.models.job import JobStatus
from app.tasks import album_press


@pytest.fixture
def queued(monkeypatch):
    """Hold jobs instead of running them, so a test decides when the pipeline starts."""
    ids = []

    class Result:
        id = "task"

    monkeypatch.setattr(jobs.prepare_album, "delay", lambda job_id: ids.append(job_id) or Result)
    monkeypatch.setattr(celery.control, "revoke", lambda *a, **k: None)
    return ids


@pytest.fixture(autouse=True)
def eager():
    celery.conf.task_always_eager = True
    yield
    celery.conf.task_always_eager = False


def upload(client, *files, **form):
    res = client.post("/api/jobs", files=[("files", f) for f in files], data=form)
    assert res.status_code == 202, res.text
    return res.json()["id"]


def make_zip(**entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name.replace("__", "/") + ".jpg", data)
    return buf.getvalue()


def run(client, job_id):
    album_press.prepare_album.apply(args=[job_id])
    return client.get(f"/api/jobs/{job_id}").json()


def download_names(client, job_id):
    res = client.get(f"/api/jobs/{job_id}/download?kind=zip")
    return zipfile.ZipFile(io.BytesIO(res.content)).namelist()


@pytest.mark.parametrize("layout", ["page", "grid"])
def test_album_is_downloadable_the_moment_it_completes(client, queued, monkeypatch, layout):
    events, downloads = [], []
    publish = album_press.publish_progress

    def spy(job_id, **event):
        publish(job_id, **event)
        events.append((event["stage"], event["progress"]))
        if event["status"] == "completed":
            downloads.extend(client.get(f"/api/jobs/{job_id}/download?kind={k}") for k in ("pdf", "zip"))

    monkeypatch.setattr(album_press, "publish_progress", spy)
    job_id = upload(client, *[(f"{i}.jpg", photo()) for i in range(3)], layout=layout)
    job = run(client, job_id)

    assert (job["status"], job["progress"], job["image_count"], job["has_zip"]) == ("completed", 100, 3, True)
    assert [d.status_code for d in downloads] == [200, 200]
    assert downloads[0].content.startswith(b"%PDF")
    assert [p for _, p in events] == sorted(p for _, p in events)
    assert [s for s, _ in events] == ["validate"] + ["process"] * 4 + ["pack", "render_pdf", "finalize"]


def test_photos_with_the_same_name_are_all_kept(client, queued):
    days = make_zip(day1__IMG_1=photo("red"), day2__IMG_1=photo("blue"))
    more = make_zip(IMG_1=photo("green"))
    job_id = upload(client, ("a.zip", days), ("b.ZIP", more), ("IMG_1.jpg", photo()), ("IMG_1.jpg", photo()))
    assert run(client, job_id)["image_count"] == 5
    assert len(set(download_names(client, job_id))) == 5


@pytest.mark.parametrize(
    "file, error",
    [
        (("bad.jpg", b"not an image"), "Cannot read image: bad.jpg"),
        (("bad.zip", b"not a zip"), "Upload is not a valid ZIP file"),
        (("empty.zip", make_zip()), "No images found"),
        (("many.zip", make_zip(**{f"p{i}": b"x" for i in range(201)})), "Too many photos: 201"),
    ],
)
def test_bad_uploads_fail_with_a_reason(client, queued, file, error):
    job_id = upload(client, file)
    job = run(client, job_id)
    assert job["status"] == "failed"
    assert error in job["error"]
    assert client.get(f"/api/jobs/{job_id}/download").status_code == 409


def test_unexpected_errors_are_retried_then_reported(client, queued, monkeypatch):
    calls = []

    def flaky(fail_times):
        def build(*args, **kwargs):
            calls.append(1)
            if len(calls) <= fail_times:
                raise RuntimeError("disk full " + "x" * 600)
            return real(*args, **kwargs)

        return build

    real = album_press.build_album_pdf
    monkeypatch.setattr(album_press, "build_album_pdf", flaky(1))
    assert run(client, upload(client, ("a.jpg", photo())))["status"] == "completed"

    calls.clear()
    monkeypatch.setattr(album_press, "build_album_pdf", flaky(99))
    job = run(client, upload(client, ("a.jpg", photo())))
    assert (job["status"], len(calls)) == ("failed", 2)
    assert job["error"].startswith("disk full")


@pytest.mark.parametrize("stage", ["queued", "process", "pack", "render_pdf"])
def test_cancel_sticks_at_every_stage(client, queued, monkeypatch, stage):
    job_id = upload(client, *[(f"{i}.jpg", photo()) for i in range(3)])
    publish = album_press.publish_progress

    def cancel_at_stage(uid, **event):
        publish(uid, **event)
        if event["stage"] == stage:
            client.post(f"/api/jobs/{job_id}/cancel")

    if stage == "queued":
        client.post(f"/api/jobs/{job_id}/cancel")
    monkeypatch.setattr(album_press, "publish_progress", cancel_at_stage)
    assert run(client, job_id)["status"] == "cancelled"
    assert client.get(f"/api/jobs/{job_id}/download").status_code == 409


def test_finished_job_cannot_be_cancelled(client, queued):
    job_id = upload(client, ("a.jpg", photo()))
    run(client, job_id)
    assert client.post(f"/api/jobs/{job_id}/cancel").json()["status"] == "completed"


def test_events_start_with_current_state_and_end_when_done(client, queued):
    job_id = upload(client, ("a.jpg", photo()))
    seen = []
    # Finish the job while the stream is opening: the update must not be lost.
    real = jobs.SessionLocal

    def finish_first():
        if not seen:
            seen.append(1)
            album_press._emit(UUID(job_id), 100, "finalize", "done", JobStatus.completed)
        return real()

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(jobs, "SessionLocal", finish_first)
        body = client.get(f"/api/jobs/{job_id}/events").text
    assert json.loads(body.split("data: ")[1].split("\n")[0])["status"] == "completed"
    assert client.get("/api/jobs/00000000-0000-0000-0000-000000000000/events").status_code == 404


def test_rejects_unusable_uploads(client, queued):
    def status(*files):
        return client.post("/api/jobs", files=[("files", f) for f in files]).status_code

    assert status(("a.txt", b"x")) == 400
    assert status(("a.jpg", b"")) == 400
    assert status(*[(f"{i}.jpg", b"x") for i in range(201)]) == 400
    assert queued == []
