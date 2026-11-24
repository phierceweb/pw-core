"""Tests for pw_core.web.llm_admin — mountable admin sub-app."""

from __future__ import annotations

import datetime as dt

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from pw_core.budget._schema import llm_budgets
from pw_core.budget.repo import BudgetSnapshotRepo
from pw_core.db.connection import transaction
from pw_core.jobs._schema import job_events, job_steps, jobs
from pw_core.llm.cache import cache_store
from pw_core.llm.tracking import (
    LlmRunRepo,
    clear_resolver_caches,
    metadata,
)
from pw_core.web.llm_admin import make_admin_router


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset():
    clear_resolver_caches()
    yield
    clear_resolver_caches()


@pytest.fixture()
def admin_db(pw_engine):
    metadata.create_all(pw_engine)
    yield pw_engine
    metadata.drop_all(pw_engine)


def _seed(with_jobs: bool = True, with_budgets: bool = True, with_cache: bool = True):
    """Populate a representative sample of rows across all admin domains."""
    run_repo = LlmRunRepo()

    # Happy path run
    r1 = run_repo.record(
        agent_type="drafter",
        model="claude-opus-4-7",
        usage={
            "cost_usd": 0.50,
            "prompt_tokens": 1200,
            "completion_tokens": 800,
            "duration_ms": 2100,
        },
        status="success",
        tags=["env:test"],
    )
    # Error run
    r2 = run_repo.record(
        agent_type="drafter",
        model="claude-opus-4-7",
        usage={"cost_usd": 0.05, "prompt_tokens": 500, "completion_tokens": 0, "duration_ms": 150},
        status="error",
        error="upstream timeout",
    )
    # Cache-hit run (zero-cost)
    r3 = run_repo.record(
        agent_type="classifier",
        model="openai/gpt-4o-mini",
        usage={"cost_usd": 0.0, "prompt_tokens": 0, "completion_tokens": 0, "duration_ms": 1},
        status="cache_hit",
    )

    if with_jobs:
        with transaction() as conn:
            res = conn.execute(
                jobs.insert().values(
                    kind="demo_draft",
                    status="running",
                    progress_total=10,
                    progress_current=3,
                    current_step="processing_item_5",
                )
            )
            jid = res.inserted_primary_key[0]
            conn.execute(
                job_events.insert().values(job_id=jid, event_type="started", message="job started")
            )

    if with_budgets:
        with transaction() as conn:
            res = conn.execute(
                llm_budgets.insert().values(
                    scope_kind="agent",
                    scope_value="drafter",
                    period="daily",
                    limit_usd=20.0,
                    action="block",
                    enabled=True,
                )
            )
            bid = res.inserted_primary_key[0]
        BudgetSnapshotRepo().upsert(
            budget_id=bid,
            period_start=dt.date.today(),
            spent_usd=2.5,
            run_count=5,
        )

    if with_cache:
        cache_store(
            agent_type="classifier",
            input_hash="a" * 64,
            source_run_id=r1,
            model="openai/gpt-4o-mini",
            parsed_output={"ok": True},
            raw_response='{"ok":true}',
        )

    return {"runs": [r1, r2, r3]}


def _make_client(admin_db, **kwargs):
    app = FastAPI()
    # These route tests exercise the admin open; opt into that explicitly
    # (make_admin_router now refuses to mount unauthenticated by default).
    kwargs.setdefault("allow_unauthenticated", True)
    app.include_router(make_admin_router(**kwargs))
    return TestClient(app, raise_server_exceptions=True)


def test_refuses_unauthenticated_by_default():
    from pw_foundation.exceptions import ConfigurationError

    with pytest.raises(ConfigurationError):
        make_admin_router()


def test_auth_dep_satisfies_requirement():
    # Passing an auth dependency mounts without needing the opt-in flag.
    make_admin_router(auth_dep=lambda: None)


def test_allow_unauthenticated_opt_in():
    make_admin_router(allow_unauthenticated=True)


# ---------------------------------------------------------------------------
# Basic mounting / routes
# ---------------------------------------------------------------------------


def test_dashboard_renders(admin_db):
    _seed()
    client = _make_client(admin_db)
    r = client.get("/admin/llm/")
    assert r.status_code == 200
    assert "Dashboard" in r.text


def test_runs_list_renders(admin_db):
    _seed()
    client = _make_client(admin_db)
    r = client.get("/admin/llm/runs")
    assert r.status_code == 200
    assert "drafter" in r.text


def test_run_detail_renders(admin_db):
    seeded = _seed()
    client = _make_client(admin_db)
    r = client.get(f"/admin/llm/run/{seeded['runs'][0]}")
    assert r.status_code == 200
    assert "Sampling" in r.text


def test_run_detail_shows_a_dash_for_unset_sampling_fields(admin_db):
    seeded = _seed()
    r = _make_client(admin_db).get(f"/admin/llm/run/{seeded['runs'][0]}")
    for field in ("temperature", "top_p", "max_tokens", "seed"):
        assert f"<th>{field}</th><td>—</td>" in r.text, field
    assert "<td>None</td>" not in r.text


def test_run_detail_shows_a_zero_sampling_value(admin_db):
    run_id = LlmRunRepo().record(
        agent_type="drafter",
        model="claude-opus-4-7",
        usage={"cost_usd": 0.0, "prompt_tokens": 1, "completion_tokens": 1, "duration_ms": 1},
        status="success",
        sampling={"temperature": 0.0, "seed": 0},
    )
    r = _make_client(admin_db).get(f"/admin/llm/run/{run_id}")
    assert "<th>temperature</th><td>0.0</td>" in r.text
    assert "<th>seed</th><td>0</td>" in r.text


def test_run_detail_404_when_missing(admin_db):
    client = _make_client(admin_db)
    r = client.get("/admin/llm/run/99999")
    assert r.status_code == 404


def test_cost_by_model_renders(admin_db):
    _seed()
    client = _make_client(admin_db)
    r = client.get("/admin/llm/cost-by-model")
    assert r.status_code == 200
    assert "claude-opus-4-7" in r.text


def test_cost_by_agent_renders(admin_db):
    _seed()
    client = _make_client(admin_db)
    r = client.get("/admin/llm/cost-by-agent")
    assert r.status_code == 200
    assert "drafter" in r.text


def test_jobs_list_renders(admin_db):
    _seed()
    client = _make_client(admin_db)
    r = client.get("/admin/llm/jobs")
    assert r.status_code == 200
    assert "demo_draft" in r.text


def test_job_detail_renders(admin_db):
    _seed()
    client = _make_client(admin_db)
    r = client.get("/admin/llm/job/1")
    assert r.status_code == 200
    assert "demo_draft" in r.text
    assert "job started" in r.text  # event rendered


def test_job_detail_404(admin_db):
    client = _make_client(admin_db)
    r = client.get("/admin/llm/job/99999")
    assert r.status_code == 404


def test_job_detail_public_shape(admin_db):
    from pw_core.web.llm_admin.queries import job_detail

    base = dt.datetime(2026, 1, 1)
    with transaction() as conn:
        jid = conn.execute(
            jobs.insert().values(kind="demo_draft", status="running")
        ).inserted_primary_key[0]
        for idx in (1, 0):
            conn.execute(job_steps.insert().values(job_id=jid, step_index=idx, name=f"s{idx}"))
        conn.execute(
            job_events.insert(),
            [
                {
                    "job_id": jid,
                    "event_type": "e",
                    "message": f"m{i}",
                    "created_at": base + dt.timedelta(seconds=i),
                }
                for i in range(201)
            ],
        )
    repo = LlmRunRepo()
    for cost in (0.25, 0.5):
        repo.record(agent_type="drafter", model="m", usage={"cost_usd": cost}, job_id=jid)
    repo.record(agent_type="drafter", model="m", usage={"cost_usd": 9.0})

    detail = job_detail(jid)
    assert detail["id"] == jid and detail["kind"] == "demo_draft"
    assert [s["step_index"] for s in detail["steps"]] == [0, 1]
    assert len(detail["events"]) == 200
    assert detail["events"][0]["message"] == "m200" and detail["events"][-1]["message"] == "m1"
    assert detail["runs_summary"]["runs"] == 2
    assert float(detail["runs_summary"]["total_cost"]) == pytest.approx(0.75)
    assert job_detail(jid + 1000) is None


def test_job_detail_breaks_event_time_ties_by_id(admin_db):
    from pw_core.web.llm_admin.queries import job_detail

    at = dt.datetime(2026, 1, 1)
    with transaction() as conn:
        jid = conn.execute(
            jobs.insert().values(kind="demo_draft", status="running")
        ).inserted_primary_key[0]
        for msg in ("first", "second"):
            conn.execute(
                job_events.insert().values(job_id=jid, event_type="e", message=msg, created_at=at)
            )
    assert [e["message"] for e in job_detail(jid)["events"]] == ["second", "first"]


def test_run_without_provider_shows_a_dash(admin_db):
    run_id = LlmRunRepo().record(agent_type="drafter", model="m", usage={})
    r = _make_client(admin_db).get(f"/admin/llm/run/{run_id}")
    assert r.status_code == 200
    assert "<th>provider</th><td>—</td>" in r.text


def test_cache_page_renders(admin_db):
    _seed()
    client = _make_client(admin_db)
    r = client.get("/admin/llm/cache")
    assert r.status_code == 200
    assert "classifier" in r.text


def test_cache_page_renders_effectiveness_stats(admin_db):
    _seed()
    client = _make_client(admin_db)
    r = client.get("/admin/llm/cache")
    assert r.status_code == 200
    assert "Cache effectiveness by agent" in r.text
    assert "Distinct hashes" in r.text
    # Seeded: drafter has success runs, classifier has the cache entry.
    assert "drafter" in r.text
    assert "classifier" in r.text


def test_budgets_page_renders(admin_db):
    _seed()
    client = _make_client(admin_db)
    r = client.get("/admin/llm/budgets")
    assert r.status_code == 200
    assert "drafter" in r.text


# ---------------------------------------------------------------------------
# JSON endpoints
# ---------------------------------------------------------------------------


def test_dashboard_json_shape(admin_db):
    _seed()
    client = _make_client(admin_db)
    r = client.get("/admin/llm/api/dashboard.json")
    assert r.status_code == 200
    data = r.json()
    assert "data" in data and "meta" in data
    assert "kpis" in data["data"]
    assert data["data"]["kpis"]["total_runs"] >= 3


def test_runs_json_pagination(admin_db):
    _seed()
    client = _make_client(admin_db)
    r = client.get("/admin/llm/api/runs.json?limit=2&offset=0")
    assert r.status_code == 200
    data = r.json()
    assert len(data["data"]) <= 2
    assert "total" in data["meta"]


def test_cost_by_model_json(admin_db):
    _seed()
    client = _make_client(admin_db)
    r = client.get("/admin/llm/api/cost-by-model.json")
    assert r.status_code == 200
    payload = r.json()
    models = {row["model"] for row in payload["data"]}
    assert "claude-opus-4-7" in models


def test_budgets_json(admin_db):
    _seed()
    client = _make_client(admin_db)
    r = client.get("/admin/llm/api/budgets.json")
    assert r.status_code == 200
    payload = r.json()
    assert len(payload["data"]) >= 1
    assert payload["data"][0]["scope_value"] == "drafter"


# ---------------------------------------------------------------------------
# Budget spend — must agree with the guard
# ---------------------------------------------------------------------------


def _insert_budget(
    *,
    limit_usd: float | None = None,
    limit_tokens: int | None = None,
    limit_calls: int | None = None,
    period: str = "daily",
) -> int:
    with transaction() as conn:
        res = conn.execute(
            llm_budgets.insert().values(
                scope_kind="agent",
                scope_value="drafter",
                period=period,
                limit_usd=limit_usd,
                limit_tokens=limit_tokens,
                limit_calls=limit_calls,
                action="block",
                enabled=True,
            )
        )
        return int(res.inserted_primary_key[0])


def test_budget_spend_counts_unsnapshotted_runs(admin_db):
    from pw_core.web.llm_admin.queries import list_budgets_with_spend

    _insert_budget(limit_usd=10.0)
    LlmRunRepo().record(
        agent_type="drafter",
        model="claude-opus-4-7",
        usage={"cost_usd": 9.5, "prompt_tokens": 100, "completion_tokens": 50},
        status="success",
    )

    row = list_budgets_with_spend()[0]
    assert row["spent_usd"] == pytest.approx(9.5)
    assert row["run_count"] == 1
    assert row["pct_of_limit"] == pytest.approx(0.95)


def test_budget_period_start_is_utc_not_host_local(admin_db, monkeypatch):
    import time

    from pw_core.budget import compute_period_start
    from pw_core.web.llm_admin.queries import list_budgets_with_spend

    utc_now = dt.datetime.now(dt.timezone.utc)
    # A zone whose local date is guaranteed to differ from UTC's right now.
    monkeypatch.setenv("TZ", "Etc/GMT+12" if utc_now.hour < 12 else "Etc/GMT-14")
    time.tzset()
    try:
        assert dt.date.today() != utc_now.date()
        bid = _insert_budget(limit_usd=10.0)
        BudgetSnapshotRepo().upsert(
            budget_id=bid,
            period_start=compute_period_start("daily"),
            spent_usd=4.0,
            run_count=2,
        )

        row = list_budgets_with_spend()[0]
        assert row["period_start"] == compute_period_start("daily")
        assert row["spent_usd"] == pytest.approx(4.0)
    finally:
        monkeypatch.undo()
        time.tzset()


def test_budget_spend_exposes_all_dimensions(admin_db):
    from pw_core.web.llm_admin.queries import list_budgets_with_spend

    _insert_budget(limit_usd=10.0, limit_tokens=1000)
    LlmRunRepo().record(
        agent_type="drafter",
        model="claude-opus-4-7",
        usage={"cost_usd": 1.0, "prompt_tokens": 600, "completion_tokens": 300},
        status="success",
    )

    row = list_budgets_with_spend()[0]
    assert row["spent_usd"] == pytest.approx(1.0)
    assert row["spent_tokens"] == 900
    assert row["run_count"] == 1
    assert row["pct_usd"] == pytest.approx(0.1)
    assert row["pct_tokens"] == pytest.approx(0.9)
    assert row["pct_calls"] is None  # calls limit unconfigured
    # Sort key is the max across configured dimensions — tokens here.
    assert row["pct_of_limit"] == pytest.approx(0.9)


def test_budgets_page_renders_token_limited_budget(admin_db):
    _insert_budget(limit_tokens=2_000_000, limit_calls=500)
    LlmRunRepo().record(
        agent_type="drafter",
        model="claude-opus-4-7",
        usage={"cost_usd": 0.0, "prompt_tokens": 100, "completion_tokens": 50},
        status="success",
    )
    client = _make_client(admin_db)
    r = client.get("/admin/llm/budgets")
    assert r.status_code == 200
    assert "2,000,000" in r.text  # token limit rendered
    assert "1 / 500" in r.text  # calls spent/limit
    assert "&mdash;" in r.text or "—" in r.text  # unconfigured USD limit


def test_run_detail_json(admin_db):
    seeded = _seed()
    client = _make_client(admin_db)
    r = client.get(f"/admin/llm/api/run/{seeded['runs'][0]}.json")
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["agent_type"] == "drafter"
    assert "payload" in data


# ---------------------------------------------------------------------------
# POST /api/job/{id}/cancel
# ---------------------------------------------------------------------------


def _seed_cancellable_job(*, status: str = "running") -> int:
    """Register a kind with the default state machine and insert one job
    in ``status`` (default ``running`` so cancel is allowed).
    """
    from pw_core.jobs import register_kind

    register_kind(kind="cancel_test_kind")
    with transaction() as conn:
        res = conn.execute(
            jobs.insert().values(
                kind="cancel_test_kind",
                status=status,
                progress_total=10,
                progress_current=3,
            )
        )
        return int(res.inserted_primary_key[0])


def test_cancel_job_succeeds_on_running(admin_db):
    job_id = _seed_cancellable_job()
    client = _make_client(admin_db)

    r = client.post(
        f"/admin/llm/api/job/{job_id}/cancel",
        json={"reason": "user clicked cancel"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["meta"]["job_id"] == job_id
    assert body["data"]["status"] == "canceled"


def test_cancel_job_writes_canceled_event(admin_db):
    job_id = _seed_cancellable_job()
    client = _make_client(admin_db)

    client.post(
        f"/admin/llm/api/job/{job_id}/cancel",
        json={"reason": "user clicked cancel"},
    )

    # The detail bundle includes events; the canceled event should be there
    detail = client.get(f"/admin/llm/api/job/{job_id}.json").json()["data"]
    events = detail.get("events") or []
    canceled = [e for e in events if e.get("event_type") == "canceled"]
    assert len(canceled) == 1
    assert "user clicked cancel" in (canceled[0].get("message") or "")


def test_cancel_job_404_when_missing(admin_db):
    client = _make_client(admin_db)
    r = client.post("/admin/llm/api/job/99999/cancel", json={"reason": "x"})
    assert r.status_code == 404


def test_cancel_job_409_when_already_terminal(admin_db):
    # Seed a job that's already in a terminal state. ``DEFAULT_TRANSITIONS``
    # has no transition out of ``succeeded``, so the second cancel hits the
    # "cannot transition" path.
    job_id = _seed_cancellable_job(status="succeeded")
    client = _make_client(admin_db)

    r = client.post(f"/admin/llm/api/job/{job_id}/cancel")
    assert r.status_code == 409
    assert "cannot transition" in r.json()["detail"].lower()


def test_cancel_job_default_reason_when_body_omitted(admin_db):
    job_id = _seed_cancellable_job()
    client = _make_client(admin_db)

    r = client.post(f"/admin/llm/api/job/{job_id}/cancel")
    assert r.status_code == 200

    detail = client.get(f"/admin/llm/api/job/{job_id}.json").json()["data"]
    events = detail.get("events") or []
    canceled = [e for e in events if e.get("event_type") == "canceled"]
    assert len(canceled) == 1
    # Default message wired into the route — useful for audit trails
    assert "canceled via admin" in canceled[0]["message"]


# ---------------------------------------------------------------------------
# Auth hook
# ---------------------------------------------------------------------------


def test_auth_dep_protects_routes(admin_db):
    _seed()

    def deny():
        raise HTTPException(status_code=403)

    app = FastAPI()
    app.include_router(make_admin_router(auth_dep=deny))
    client = TestClient(app, raise_server_exceptions=True)

    r = client.get("/admin/llm/")
    assert r.status_code == 403
    r = client.get("/admin/llm/api/dashboard.json")
    assert r.status_code == 403


def test_auth_dep_allows_when_passes(admin_db):
    _seed()

    def allow():
        return {"user": "admin"}

    app = FastAPI()
    app.include_router(make_admin_router(auth_dep=allow))
    client = TestClient(app, raise_server_exceptions=True)

    r = client.get("/admin/llm/")
    assert r.status_code == 200


# ---------------------------------------------------------------------------
# Empty state & prefix override
# ---------------------------------------------------------------------------


def test_empty_state_renders_friendly_message(admin_db):
    client = _make_client(admin_db)
    r = client.get("/admin/llm/runs")
    assert r.status_code == 200
    assert "No runs" in r.text


def test_custom_prefix(admin_db):
    _seed()
    app = FastAPI()
    app.include_router(make_admin_router(prefix="/ops/llm", allow_unauthenticated=True))
    client = TestClient(app, raise_server_exceptions=True)
    r = client.get("/ops/llm/")
    assert r.status_code == 200
    r = client.get("/admin/llm/")
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# Config resolver
# ---------------------------------------------------------------------------


def test_config_resolver_renders_readable_label(admin_db):
    run_repo = LlmRunRepo()
    run_id = run_repo.record(
        agent_type="drafter",
        model="claude-opus-4-7",
        configs={"report_config": 42},
    )

    resolvers = {"report_config": lambda cid: f"Report #{cid}"}
    client = _make_client(admin_db, config_resolvers=resolvers)

    r = client.get(f"/admin/llm/run/{run_id}")
    assert r.status_code == 200
    assert "Report #42" in r.text


def test_unresolved_config_falls_back_to_kind_colon_id(admin_db):
    run_repo = LlmRunRepo()
    run_id = run_repo.record(
        agent_type="drafter",
        model="claude-opus-4-7",
        configs={"unknown_kind": 7},
    )
    client = _make_client(admin_db)
    r = client.get(f"/admin/llm/run/{run_id}")
    assert r.status_code == 200
    assert "unknown_kind:7" in r.text


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------


def test_runs_filter_by_agent(admin_db):
    _seed()
    client = _make_client(admin_db)
    r = client.get("/admin/llm/api/runs.json?agent_type=classifier")
    assert r.status_code == 200
    data = r.json()["data"]
    assert all(row["agent_type"] == "classifier" for row in data)


def test_runs_filter_by_status(admin_db):
    _seed()
    client = _make_client(admin_db)
    r = client.get("/admin/llm/api/runs.json?status=error")
    assert r.status_code == 200
    data = r.json()["data"]
    assert all(row["status"] == "error" for row in data)


def test_cache_json_carries_the_same_stats_as_the_html_page(admin_db):
    """Every HTML page has a matching /api/*.json returning the same data."""
    _seed()
    client = _make_client(admin_db)
    r = client.get("/admin/llm/api/cache.json")
    assert r.status_code == 200
    assert "stats" in r.json()["data"]


def test_zero_limit_budget_does_not_render_as_unused(admin_db):
    """A zero limit admits nothing, so any usage against it is fully consumed —
    rendering 0% would show an exhausted budget as healthy."""
    from pw_core.web.llm_admin._queries_spend import list_budgets_with_spend

    _insert_budget(limit_usd=0.0)
    LlmRunRepo().record(
        agent_type="drafter",
        model="claude-opus-4-7",
        usage={"cost_usd": 0.25, "prompt_tokens": 10, "completion_tokens": 5},
        status="success",
    )
    row = next(r for r in list_budgets_with_spend() if r["scope_value"] == "drafter")
    assert row["pct_usd"] == 1.0
    assert row["pct_of_limit"] == 1.0
    assert row["pct_dimension"] == "usd"
