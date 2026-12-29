"""Runs the API and pipeline on a throwaway Postgres and a fake Redis server; needs no Docker."""
import io
import os
import tempfile
import threading

import pgserver
import pytest
from fakeredis import TcpFakeServer
from PIL import Image
from sqlalchemy.engine import make_url

# /tmp keeps the socket path under the OS length limit.
_pg = pgserver.get_server(tempfile.mkdtemp(prefix="pg", dir="/tmp"), cleanup_mode="delete")
_redis = TcpFakeServer(("127.0.0.1", 0), server_type="redis")
_redis.daemon_threads = True
_redis.handle_error = lambda *_: None  # clients hanging up is normal
threading.Thread(target=_redis.serve_forever, daemon=True).start()
_redis_url = f"redis://127.0.0.1:{_redis.server_address[1]}"
_data = tempfile.mkdtemp()

os.environ.update(
    DATABASE_URL=make_url(_pg.get_uri())
    .set(drivername="postgresql+psycopg2")
    .render_as_string(hide_password=False),
    REDIS_URL=f"{_redis_url}/0",
    CELERY_BROKER_URL=f"{_redis_url}/0",
    CELERY_RESULT_BACKEND=f"{_redis_url}/1",
    UPLOAD_DIR=f"{_data}/uploads",
    PDF_OUTPUT_DIR=f"{_data}/pdfs",
    RATE_LIMIT_PER_MINUTE="1000",
)


def photo(color="red", size=(600, 400)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return buf.getvalue()


@pytest.fixture(scope="session")
def client():
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        yield c
