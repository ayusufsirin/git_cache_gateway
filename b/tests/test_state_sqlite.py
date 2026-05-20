import time

from git_cache_gateway.state import SQLiteGatewayState
from git_cache_gateway.urlmap import RepoMapping


def mapping():
    return RepoMapping(
        provider="github.com",
        repo_path="openssl/openssl",
        remote_url="https://github.com/openssl/openssl.git",
        gitlab_full_path="mirror/github.com/openssl/openssl",
        gitlab_http_url="https://gitlab.example.local/mirror/github.com/openssl/openssl.git",
    )


def test_sqlite_state_records_failed_and_success_jobs(tmp_path):
    state = SQLiteGatewayState(tmp_path / "state.db")
    m = mapping()
    now = time.time()

    failed_id = state.record_job_submitted(m, reason="cache-miss", submitted_at=now)
    state.record_job_started(failed_id, started_at=now + 1)
    state.record_job_failed(failed_id, finished_at=now + 2, elapsed_seconds=1.0, error="boom")

    ok_id = state.record_job_submitted(m, reason="manual-retry", submitted_at=now + 3)
    state.record_job_started(ok_id, started_at=now + 4)
    state.record_job_completed(ok_id, finished_at=now + 5, elapsed_seconds=1.0, gitlab_url=m.gitlab_http_url)

    failed = state.list_failed_jobs(limit=10)
    assert len(failed) == 1
    assert failed[0].key == "github.com/openssl/openssl"
    assert failed[0].error == "boom"

    completed = state.list_completed_jobs(limit=10)
    assert len(completed) == 1
    assert completed[0].reason == "manual-retry"

    status = state.list_mirror_status(limit=10)
    assert len(status) == 1
    assert status[0].healthy is True
    assert status[0].last_success_at == now + 5
    state.close()


def test_sqlite_state_filters_failed_jobs(tmp_path):
    state = SQLiteGatewayState(tmp_path / "state.db")
    m = mapping()
    now = time.time()
    job_id = state.record_job_submitted(m, reason="cache-miss", submitted_at=now)
    state.record_job_failed(job_id, finished_at=now + 1, elapsed_seconds=1.0, error="boom")

    assert len(state.list_failed_jobs(limit=10, provider="github.com")) == 1
    assert len(state.list_failed_jobs(limit=10, provider="gitlab.com")) == 0
    assert len(state.list_failed_jobs(limit=10, key=m.cache_key)) == 1
    assert len(state.list_failed_jobs(limit=10, url=m.remote_url)) == 1
    state.close()


def test_sqlite_state_upserts_discovered_mirror(tmp_path):
    state = SQLiteGatewayState(tmp_path / "state.db")
    m = mapping()

    assert state.upsert_mirror_discovered(m, healthy=True, error=None) == "inserted"
    assert state.upsert_mirror_discovered(m, healthy=False, error="missing_advertised_head") == "updated"

    records = state.list_mirror_status(limit=10)
    assert len(records) == 1
    assert records[0].cache_key == "github.com/openssl/openssl"
    assert records[0].healthy is False
    assert records[0].last_reason == "sync-state"
    assert records[0].last_error == "missing_advertised_head"
    state.close()
