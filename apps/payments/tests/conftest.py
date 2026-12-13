import os

os.environ["DATABASE_URL"] = "sqlite://"
os.environ.pop("REDIS_URL", None)
os.environ["FAULT_FILE"] = "/nonexistent/faults.json"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import main  # noqa: E402
from shopcommon.cache import Cache  # noqa: E402


@pytest.fixture()
def client():
    main.metadata.drop_all(main.engine)
    main.idempotency = Cache("", namespace="payments", required=True)
    with TestClient(main.app) as c:
        yield c
