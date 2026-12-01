"""Shared pytest fixtures: isolated temp DB and an ASGI test client."""

import os
import tempfile

import pytest

_tmpdir = tempfile.mkdtemp(prefix="outage-test-")
os.environ["OUTAGE_DB_PATH"] = os.path.join(_tmpdir, "test.db")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c
