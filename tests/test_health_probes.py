"""Liveness and readiness under their own names and the conventional aliases
(`/health`, `/healthz`, `/health/ready`, `/readyz`), in every state the app can start in."""

import pytest
from starlette.testclient import TestClient

from scoped_drive_mcp.server import build_app
from scoped_drive_mcp.store import MemoryStore
from tests.conftest import build_tree, make_settings

LIVE = ("/health", "/healthz")
READY = ("/health/ready", "/readyz")


class DownStore(MemoryStore):
    """A store whose reads fail while `down` is set, with a secret in the error text."""

    down = False

    def get(self, key: str) -> str | None:
        if self.down:
            raise ConnectionError("postgresql://user:hunter2@db.example/prod is unreachable")
        return super().get(key)


def app_with(store):
    return build_app(make_settings(), build_tree(), store=store)


@pytest.mark.parametrize("path", LIVE + READY)
def test_every_probe_answers_ok_when_all_is_well(path: str) -> None:
    r = TestClient(app_with(MemoryStore())).get(path)
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    assert r.headers["x-request-id"]


def test_readiness_is_503_under_both_names_when_the_store_is_down(caplog) -> None:
    store = DownStore()
    store.down = True
    c = TestClient(app_with(store))
    for path in READY:
        r = c.get(path)
        assert r.status_code == 503 and r.json() == {"status": "unavailable"}, path
        assert "hunter2" not in r.text
    # Liveness does not look at the store: a platform must not restart a healthy process.
    for path in LIVE:
        assert c.get(path).status_code == 200, path
    assert "hunter2" not in caplog.text and "ConnectionError" in caplog.text


def test_readiness_recovers_when_the_store_comes_back(monkeypatch) -> None:
    from scoped_drive_mcp import ops

    monkeypatch.setattr(ops, "READY_TTL", 0.0)
    store = DownStore()
    c = TestClient(app_with(store))
    assert c.get("/readyz").status_code == 200
    store.down = True
    assert c.get("/readyz").status_code == 503
    store.down = False
    assert c.get("/readyz").status_code == 200


def test_both_readiness_names_share_one_cached_check() -> None:
    reads = []

    class Counting(MemoryStore):
        def get(self, key: str) -> str | None:
            reads.append(key)
            return super().get(key)

    c = TestClient(app_with(Counting()))
    for _ in range(10):
        for path in READY:
            assert c.get(path).status_code == 200
    assert len(reads) == 1


@pytest.mark.parametrize("path", LIVE + READY)
def test_a_misconfigured_server_says_so_on_every_probe_without_details(
    monkeypatch, caplog, path: str
) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "not-a-fernet-key-hunter2")
    monkeypatch.setenv("OWNER_EMAIL", "owner@example.com")
    monkeypatch.delenv("VERCEL", raising=False)
    c = TestClient(build_app())
    r = c.get(path)
    assert r.status_code == 503
    assert r.json() == {"status": "unavailable", "reason": "misconfigured"}
    assert "hunter2" not in r.text and "ENCRYPTION_KEY" not in r.text
    assert r.headers["x-request-id"]
    # The setting's name is in the log for the operator; its value is not.
    assert "hunter2" not in caplog.text


@pytest.mark.parametrize("path", LIVE + READY)
def test_no_store_on_vercel_says_so_on_every_probe(monkeypatch, path: str) -> None:
    monkeypatch.setenv("VERCEL", "1")
    settings = make_settings()
    if settings.redis_configured or settings.postgres_configured:
        pytest.skip("this environment configures a store")
    r = TestClient(build_app(settings, build_tree())).get(path)
    assert r.status_code == 503
    assert r.json() == {"status": "unavailable", "reason": "storage_missing"}


def test_probes_are_get_only() -> None:
    c = TestClient(app_with(MemoryStore()), follow_redirects=False)
    for path in LIVE + READY:
        assert c.post(path).status_code == 405, path
