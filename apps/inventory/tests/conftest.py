import os

# Must be set before app.main is imported (it builds its engine at import time).
os.environ["DATABASE_URL"] = "sqlite://"
os.environ.pop("REDIS_URL", None)
os.environ["FAULT_FILE"] = "/nonexistent/faults.json"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import main  # noqa: E402


@pytest.fixture()
def client():
    main.metadata.drop_all(main.engine)
    main.cache.delete(main.CATALOG_KEY)
    with TestClient(main.app) as c:  # runs startup (create + seed)
        yield c
