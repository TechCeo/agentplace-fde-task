import os

os.environ["APP_FACTORY_ONLY"] = "1"  # don't build the module-level app during tests

from datetime import datetime, timedelta  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.store import Store  # noqa: E402
from app.upstream import MockUpstream  # noqa: E402


def next_open_slot(settings: Settings, days: int = 3) -> str:
    """A slot that is always valid: N days out, 10:00 business time, skipping Sunday."""
    d = datetime.now(settings.timezone) + timedelta(days=days)
    if d.weekday() == 6:
        d += timedelta(days=1)
    return d.replace(hour=10, minute=0, second=0, microsecond=0).isoformat()


@pytest.fixture
def env(tmp_path):
    settings = Settings()
    settings.api_key = "test-key"
    settings.db_path = str(tmp_path / "test.db")
    settings.down_mode = False
    settings.upstream_max_attempts = 3
    upstream = MockUpstream()
    sleeps: list[float] = []
    app = create_app(settings, upstream=upstream, store=Store(settings.db_path), sleep=sleeps.append)
    client = TestClient(app, headers={"X-API-Key": "test-key"})
    return {"client": client, "upstream": upstream, "settings": settings, "sleeps": sleeps}


@pytest.fixture
def good(env):
    return {
        "service_id": "plumbing-repair",
        "name": "Ada Lovelace",
        "email": "Ada@Example.com",
        "phone": "+1 (415) 555-0100",
        "preferred_time": next_open_slot(env["settings"]),
        "notes": "Kitchen sink leaking",
    }
