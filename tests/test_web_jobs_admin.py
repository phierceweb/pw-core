"""Tests for the mountable jobs dashboard (web.jobs_admin)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

import pw_core.web.jobs_admin as jobs_admin
from pw_foundation.exceptions import ConfigurationError
from pw_core.jobs import Job, JobRepo
from pw_core.jobs.registry import register_kind
from pw_core.web.jobs_admin import make_jobs_router

KIND = "dash_probe"


@pytest.fixture
def pw_schema():
    from pw_core.testing.db_fixtures import framework_ddl

    return framework_ddl()


@pytest.fixture(autouse=True)
def _kind(pw_tables):
    register_kind(kind=KIND, description="dashboard test kind")


def _client(**router_kwargs) -> TestClient:
    app = FastAPI()
    # These route tests exercise the dashboard open; opt into that explicitly
    # (make_jobs_router now refuses to mount unauthenticated by default).
    router_kwargs.setdefault("allow_unauthenticated", True)
    app.include_router(make_jobs_router(**router_kwargs))
    return TestClient(app)


def _make_job(status: str = "pending") -> int:
    repo = JobRepo()
    job_id = repo.create(kind=KIND, created_by="test")
    if status in ("running", "succeeded"):
        repo.transition(job_id, "running")
    if status == "succeeded":
        repo.transition(job_id, "succeeded")
    return job_id


class TestListPage:
    def test_lists_jobs_with_labels_and_scope(self):
        job_id = _make_job()
        client = _client(
            kind_labels={KIND: "Nightly sync"},
            describe=lambda job: {"label": "scope-x", "href": "/x"},
        )
        r = client.get("/jobs")
        assert r.status_code == 200
        assert f"#{job_id}" in r.text
        assert "Nightly sync" in r.text
        assert "scope-x" in r.text

    def test_invalid_sort_falls_back(self):
        _make_job()
        r = _client().get("/jobs?sort=inputs")
        assert r.status_code == 200

    @pytest.mark.parametrize(
        ("page", "links"),
        [(1, ["Next:2"]), (2, ["Prev:1", "Next:3"]), (3, ["Prev:2"])],
    )
    def test_pager_links_only_to_pages_that_exist(self, page, links):
        for _ in range(3):
            _make_job()
        html = _client().get(f"/jobs?sort=id&dir=asc&per_page=1&page={page}").text
        pager = html.split('class="pager"')[1]
        found = re.findall(
            r'href="/jobs\?page=(\d)&per_page=1&sort=id&dir=asc">\W*(?:larr; )?(Prev|Next)', pager
        )
        assert [f"{label}:{number}" for number, label in found] == links

    @pytest.mark.parametrize(("dir_", "flipped"), [("asc", "desc"), ("desc", "asc")])
    def test_the_sorted_column_links_to_the_other_direction(self, dir_, flipped):
        html = _client().get(f"/jobs?sort=id&dir={dir_}").text
        assert f"sort=id&dir={flipped}" in html
        assert "sort=kind&dir=desc" in html

    def test_pagination_math(self):
        for _ in range(3):
            _make_job()
        r = _client().get("/jobs?per_page=2&page=2")
        assert r.status_code == 200
        assert "page 2 of 2" in r.text


class TestDetailAndApi:
    def test_detail_page_renders(self):
        job_id = _make_job("running")
        r = _client().get(f"/jobs/{job_id}")
        assert r.status_code == 200
        assert f"#{job_id}" in r.text
        assert "running" in r.text

    def test_detail_404(self):
        assert _client().get("/jobs/999999").status_code == 404

    def test_api_bundle_shape(self):
        job_id = _make_job("running")
        r = _client().get(f"/jobs/api/{job_id}")
        assert r.status_code == 200
        data = r.json()
        assert data["job"]["id"] == job_id
        assert isinstance(data["steps"], list)
        assert isinstance(data["events"], list)

    def test_api_404(self):
        assert _client().get("/jobs/api/999999").status_code == 404


class TestCancel:
    def test_cancel_pending_job(self):
        job_id = _make_job()
        r = _client().post(f"/jobs/api/{job_id}/cancel", json={"reason": "test"})
        assert r.status_code == 200
        assert JobRepo().get(job_id)["status"] == "canceled"

    def test_cancel_terminal_returns_409(self):
        job_id = _make_job("succeeded")
        r = _client().post(f"/jobs/api/{job_id}/cancel")
        assert r.status_code == 409

    def test_cancel_unknown_job_returns_404(self):
        r = _client().post("/jobs/api/999999/cancel")
        assert r.status_code == 404

    def test_terminate_hook_is_not_called_for_an_unknown_job(self):
        killed: list[int] = []
        client = _client(terminate_hook=lambda jid: killed.append(jid) or True)
        assert client.post("/jobs/api/999999/cancel").status_code == 404
        assert killed == []

    def test_terminate_hook_called_first(self):
        killed: list[int] = []
        job_id = _make_job("running")
        client = _client(terminate_hook=lambda jid: killed.append(jid) or True)
        r = client.post(f"/jobs/api/{job_id}/cancel")
        assert r.status_code == 200
        assert killed == [job_id]
        assert JobRepo().get(job_id)["status"] == "canceled"


class TestFindPage:
    def test_rejects_unknown_sort_and_direction(self):
        from pw_foundation.exceptions import InvalidInputError

        repo = JobRepo()
        with pytest.raises(InvalidInputError):
            repo.find_page(sort="inputs")
        with pytest.raises(InvalidInputError):
            repo.find_page(direction="sideways")

    def test_returns_rows_and_total(self):
        ids = [_make_job() for _ in range(3)]
        rows, total = JobRepo().find_page(sort="id", direction="asc", limit=2)
        assert total == 3
        assert [r["id"] for r in rows] == sorted(ids)[:2]


class TestAuth:
    def test_refuses_unauthenticated_by_default(self):
        with pytest.raises(ConfigurationError):
            make_jobs_router()

    def test_explicit_auth_dep_none_still_refuses(self):
        # The shape a consumer writes when deferring auth — it must not mount.
        with pytest.raises(ConfigurationError):
            make_jobs_router(auth_dep=None, prefix="/jobs")

    def test_auth_dep_satisfies_requirement(self):
        make_jobs_router(auth_dep=lambda: None)  # no opt-in flag needed

    def test_allow_unauthenticated_opt_in(self):
        make_jobs_router(allow_unauthenticated=True)

    def test_auth_dep_guards_every_route(self):
        def deny():
            raise HTTPException(403, "no")

        job_id = _make_job()
        client = _client(auth_dep=deny)
        assert client.get("/jobs").status_code == 403
        assert client.get(f"/jobs/{job_id}").status_code == 403
        assert client.get(f"/jobs/api/{job_id}").status_code == 403
        assert client.post(f"/jobs/api/{job_id}/cancel").status_code == 403


def _consumer_templates(tmp_path: Path, files: dict[str, str]) -> Jinja2Templates:
    for name, body in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return Jinja2Templates(directory=str(tmp_path))


BASE = (
    "<!DOCTYPE html><html><head>{% block head %}{% endblock %}</head>"
    "<body><nav>Example App</nav>{% block body %}{% endblock %}</body></html>"
)
DETAIL_SHELL = (
    '{% extends "shared/base.html" %}'
    '{% block head %}{% include "pw_jobs/styles.html" %}{% endblock %}'
    '{% block body %}{% include "pw_jobs/detail_body.html" %}{% endblock %}'
)
LIST_SHELL = DETAIL_SHELL.replace("detail_body", "list_body")


def _failed_by_exception(exc: Exception) -> int:
    job_id = JobRepo().create(kind=KIND, created_by="test")
    with pytest.raises(type(exc)), Job(job_id) as job:
        job.transition("running")
        raise exc
    return job_id


def _finished_with_failed_steps(status: str) -> int:
    """Failures absorbed per item, then a final transition that passes no ``error=``."""
    job_id = JobRepo().create(kind=KIND, created_by="test")
    with Job(job_id) as job:
        job.transition("running")
        for name, error in (("sync_a", None), ("sync_b", "schema mismatch"), ("sync_c", "timeout")):
            with job.step(name) as step:
                step.error = error
        job.transition(status)
    return job_id


class TestFailureReason:
    def test_exception_message(self):
        job_id = _failed_by_exception(RuntimeError("provider returned 529"))
        assert "provider returned 529" in _client().get(f"/jobs/{job_id}").text

    def test_exception_without_a_message_names_its_class(self):
        job_id = _failed_by_exception(TimeoutError())
        assert "TimeoutError (no message)" in _client().get(f"/jobs/{job_id}").text

    @pytest.mark.parametrize("status", ["failed", "partial"])
    def test_absorbed_step_failures(self, status):
        html = _client().get(f"/jobs/{_finished_with_failed_steps(status)}").text
        assert "2 of 3 steps failed" in html
        block = html.split('class="error"')[1].split("<h2>")[0]
        assert "sync_b" in block and "schema mismatch" in block
        assert "timeout" not in block

    def test_every_failed_step_shows_its_error_in_the_table(self):
        html = _client().get(f"/jobs/{_finished_with_failed_steps('failed')}").text
        table = html.split("<h2>Steps")[1].split("<h2>Events")[0]
        assert "schema mismatch" in table and "timeout" in table

    def test_a_retried_job_that_succeeded_shows_no_failure(self):
        repo = JobRepo()
        job_id = _finished_with_failed_steps("failed")
        repo.retry(job_id)
        with Job(job_id, repo=repo) as job:
            job.transition("running")
            for name in ("sync_b", "sync_c"):
                with job.step(name):
                    pass
            job.transition("succeeded")
        html = _client().get(f"/jobs/{job_id}").text
        assert 'class="error"' not in html
        assert "schema mismatch" in html.split("<h2>Steps")[1]

    def test_a_step_that_passed_on_retry_is_not_counted(self):
        repo = JobRepo()
        job_id = _finished_with_failed_steps("failed")
        repo.retry(job_id)
        with Job(job_id, repo=repo) as job:
            job.transition("running")
            with job.step("sync_b"):
                pass
            html = _client().get(f"/jobs/{job_id}").text
        block = html.split('class="error"')[1].split("<h2>")[0]
        assert "1 of 3 steps failed. First: sync_c: timeout" in block

    def test_errors_are_escaped(self):
        job_id = _failed_by_exception(RuntimeError("<script>alert(1)</script>"))
        client = _client()
        for url in (f"/jobs/{job_id}", "/jobs"):
            html = client.get(url).text
            assert "<script>alert(1)" not in html
            assert "&lt;script&gt;alert(1)" in html

    @pytest.mark.parametrize("status", ["failed", "partial", "canceled"])
    def test_list_row_carries_the_first_line_of_the_error(self, status):
        repo = JobRepo()
        job_id = _make_job("running")
        repo.transition(job_id, status, error="quota exceeded\nsecond line " + "x" * 300)
        html = _client().get("/jobs").text
        assert "quota exceeded" in html
        assert "second line" not in html

    def test_list_row_of_a_succeeded_job_carries_no_error(self):
        repo = JobRepo()
        repo.transition(_make_job("running"), "succeeded", error="2 items skipped")
        assert "2 items skipped" not in _client().get("/jobs").text

    def test_list_row_truncates_a_long_first_line(self):
        repo = JobRepo()
        repo.transition(_make_job("running"), "failed", error="x" * 5000)
        assert "x" * 200 not in _client().get("/jobs").text


class TestFailureSummary:
    OK = {"name": "fetch", "status": "succeeded", "error": None}
    BAD = {"name": "parse", "status": "failed", "error": "bad header"}

    def _summary(self, steps=(), **job):
        return jobs_admin._failure_summary(
            {"status": "failed", "error": None, "error_class": None, **job}, list(steps)
        )

    def test_nothing_failed(self):
        assert self._summary([self.OK], status="running") is None
        assert self._summary(status="succeeded") is None

    def test_message_wins_over_class(self):
        got = self._summary(error="boom", error_class="RuntimeError")
        assert got == {"reason": "boom", "steps": None, "step_name": None, "step_error": None}

    @pytest.mark.parametrize("error", [None, "", "  \n"])
    def test_class_without_a_message(self, error):
        got = self._summary(error=error, error_class="TimeoutError")
        assert got["reason"] == "TimeoutError (no message)"

    def test_first_failed_step(self):
        later = {**self.BAD, "name": "store", "error": "disk full"}
        assert self._summary([self.OK, self.BAD, later], status="partial") == {
            "reason": None,
            "steps": "2 of 3 steps failed",
            "step_name": "parse",
            "step_error": "bad header",
        }

    def test_a_single_step(self):
        assert self._summary([self.BAD])["steps"] == "1 of 1 step failed"

    def test_step_error_that_repeats_the_reason_is_not_shown_twice(self):
        got = self._summary([self.BAD], error="bad header")
        assert got["reason"] == "bad header"
        assert got["step_name"] == "parse"
        assert got["step_error"] is None

    def test_failed_with_nothing_recorded(self):
        assert self._summary([self.OK])["reason"] == "No reason was recorded."

    def test_succeeded_never_has_one(self):
        assert self._summary([self.BAD], status="succeeded") is None

    def test_only_the_latest_row_of_a_name_counts(self):
        passed = {**self.BAD, "status": "succeeded", "error": None}
        running = {**passed, "status": "running"}
        for latest in (passed, running):
            assert self._summary([self.OK, self.BAD, latest], status="running") is None

    def test_a_name_that_passed_later_leaves_the_other_failure(self):
        passed = {**self.BAD, "status": "succeeded", "error": None}
        other = {**self.BAD, "name": "store", "error": "disk full"}
        got = self._summary([self.BAD, other, passed])
        assert got["steps"] == "1 of 2 steps failed"
        assert (got["step_name"], got["step_error"]) == ("store", "disk full")

    def test_a_step_that_failed_again_counts_once_with_its_latest_error(self):
        again = {**self.BAD, "error": "bad footer"}
        got = self._summary([self.OK, self.BAD, again])
        assert got["steps"] == "1 of 2 steps failed"
        assert got["step_error"] == "bad footer"


class TestLivePartials:
    def test_both_pages_declare_a_viewport(self):
        job_id = _make_job()
        client = _client()
        for url in ("/jobs", f"/jobs/{job_id}"):
            assert '<meta name="viewport" content="width=device-width' in client.get(url).text

    def test_detail_partial_follows_a_step_as_it_finishes(self):
        repo = JobRepo()
        job_id = _make_job("running")
        step_id = repo.start_step(job_id, name="sync_a")
        client = _client()
        url = f"/jobs/{job_id}?partial=1"

        before = client.get(url).text
        assert client.get(url).text == before
        repo.finish_step(step_id, status="failed", error="schema mismatch")
        repo.start_step(job_id, name="sync_b")
        after = client.get(url).text

        for html in (before, after):
            assert "<html" not in html and "<script" not in html and "<style" not in html
        assert "sync_b" not in before and "schema mismatch" not in before
        assert "sync_b" in after and "schema mismatch" in after
        assert "b-failed" in after and "b-failed" not in before
        # The page carries the same region the poll swaps.
        assert after.strip() in client.get(f"/jobs/{job_id}").text

    def test_each_scrolling_box_has_its_own_key(self):
        repo = JobRepo()
        repo.start_step(_make_job("running"), name="of_another_job")
        job_id = _make_job("running")
        ids = [repo.start_step(job_id, name=name) for name in ("sync_a", "sync_b")]
        for step_id in ids:
            repo.finish_step(step_id, status="failed", error="schema mismatch")
        client = _client()
        html = client.get(f"/jobs/{job_id}?partial=1").text
        assert re.findall(r'data-pw-jobs-scroll="([^"]+)"', html) == [
            "failure",
            "steps",
            *(f"step-{step_id}" for step_id in ids),
            "events",
        ]
        assert 'data-pw-jobs-scroll="jobs"' in client.get("/jobs?partial=1").text

    def test_list_partial_keeps_the_pages_query(self):
        ids = [_make_job("running") for _ in range(3)]
        html = _client().get("/jobs?sort=id&dir=asc&per_page=2&page=2&partial=1").text
        assert "<html" not in html
        assert f"#{ids[2]}<" in html
        assert f"#{ids[0]}<" not in html
        assert "partial" not in html

    @pytest.mark.parametrize(
        ("status", "live"),
        [
            ("pending", True),
            ("running", True),
            ("succeeded", False),
            ("failed", False),
            ("partial", False),
            ("canceled", False),
        ],
    )
    def test_only_pending_and_running_are_polled(self, status, live):
        job_id = _make_job("pending" if status == "pending" else "running")
        if status not in ("pending", "running"):
            JobRepo().transition(job_id, status)
        client = _client()
        marker = f'data-pw-jobs-live="{"yes" if live else "no"}"'
        assert marker in client.get(f"/jobs/{job_id}?partial=1").text
        assert marker in client.get("/jobs?partial=1").text
        assert ("Cancel job" in client.get(f"/jobs/{job_id}").text) is live

    def test_detail_partial_404(self):
        assert _client().get("/jobs/999999?partial=1").status_code == 404

    def test_progress_is_rendered_by_the_server(self):
        job_id = _make_job("running")
        JobRepo().set_progress(job_id, current=2, total=3, step="sync_c")
        html = _client().get(f"/jobs/{job_id}?partial=1").text
        assert "2/3 — sync_c" in html
        assert "width: 67%" in html

    def test_timestamps_are_utc_time_elements(self):
        job_id = _make_job("running")
        JobRepo().add_event(job_id, event_type="note", message="halfway")
        client = _client()
        for url in ("/jobs", f"/jobs/{job_id}"):
            times = re.findall(r'<time datetime="([^"]*)">([^<]*)</time>', client.get(url).text)
            assert times
            for value, shown in times:
                assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", value)
                assert shown == value

    def test_two_routers_on_one_environment_link_to_their_own_prefix(self, tmp_path):
        job_id = _make_job("running")
        templates = _consumer_templates(tmp_path, {})
        app = FastAPI()
        for prefix in ("/jobs", "/ops/jobs"):
            app.include_router(
                make_jobs_router(templates=templates, prefix=prefix, allow_unauthenticated=True)
            )
        client = TestClient(app)
        for prefix, other in (("/jobs", "/ops/jobs"), ("/ops/jobs", "/jobs")):
            for url in (prefix, f"{prefix}/{job_id}"):
                html = client.get(url).text
                assert f'href="{prefix}' in html
                assert f'"{other}' not in html
            assert f'"{prefix}/api/{job_id}/cancel"' in client.get(f"{prefix}/{job_id}").text


class TestDescribeStep:
    @staticmethod
    def _job() -> int:
        repo = JobRepo()
        job_id = _make_job("running")
        repo.finish_step(
            repo.start_step(job_id, name="sync_42"), status="failed", error="schema mismatch"
        )
        repo.start_step(job_id, name="finalize")
        return job_id

    def test_label_and_link_on_the_page_and_in_the_partial(self):
        job_id = self._job()
        seen = []

        def describe_step(step: dict, job: dict) -> dict | None:
            seen.append((step["name"], step["status"], job["id"], job["kind"]))
            if step["name"] == "finalize":
                return None
            return {"label": "Account <42>", "href": f"/accounts/42?job={job['id']}"}

        client = _client(describe_step=describe_step)
        for url in (f"/jobs/{job_id}", f"/jobs/{job_id}?partial=1"):
            seen.clear()
            html = client.get(url).text
            table = html.split("<h2>Steps")[1].split("<h2>Events")[0]
            assert f'<a href="/accounts/42?job={job_id}">Account &lt;42&gt;</a>' in table
            assert '<span class="mono muted">sync_42</span>' in table
            assert table.count("finalize") == 1
            assert "First: Account &lt;42&gt;: schema mismatch" in html
            assert seen == [
                ("sync_42", "failed", job_id, KIND),
                ("finalize", "running", job_id, KIND),
            ]

    def test_label_without_a_link(self):
        job_id = self._job()
        client = _client(describe_step=lambda step, job: {"label": "Account 42", "href": None})
        table = client.get(f"/jobs/{job_id}").text.split("<h2>Steps")[1]
        assert "Account 42" in table
        assert "<a " not in table.split("</section>")[0]

    @pytest.mark.parametrize("described", [None, {}, {"label": None, "href": None}])
    def test_without_a_label_the_step_name_is_shown(self, described):
        job_id = self._job()
        client = _client(describe_step=lambda step, job: described)
        table = client.get(f"/jobs/{job_id}").text.split("<h2>Steps")[1].split("</section>")[0]
        assert table.count("sync_42") == 1
        assert "None" not in table

    def test_without_a_callable_the_label_is_the_step_name(self, tmp_path):
        job_id = self._job()
        templates = _consumer_templates(
            tmp_path,
            {"job_detail.html": "{% for s in steps %}[{{ s.label }}|{{ s.href }}]{% endfor %}"},
        )
        assert _client(templates=templates).get(f"/jobs/{job_id}").text == (
            "[sync_42|None][finalize|None]"
        )
        table = _client().get(f"/jobs/{job_id}").text.split("<h2>Steps")[1].split("</section>")[0]
        assert table.count("sync_42") == 1

    def test_the_json_bundle_stays_raw(self):
        job_id = self._job()
        client = _client(describe_step=lambda step, job: {"label": "Account 42", "href": "/a"})
        for step in client.get(f"/jobs/api/{job_id}").json()["steps"]:
            assert "label" not in step and "href" not in step


class TestConsumerLayout:
    def test_shells_wrap_the_bodies_in_the_consumers_base(self, tmp_path):
        job_id = _make_job("running")
        templates = _consumer_templates(
            tmp_path,
            {
                "shared/base.html": BASE,
                "job_detail.html": DETAIL_SHELL,
                "jobs_list.html": LIST_SHELL,
            },
        )
        client = _client(templates=templates)

        for url in ("/jobs", f"/jobs/{job_id}"):
            html = client.get(url).text
            assert "<nav>Example App</nav>" in html
            assert 'class="pw-jobs"' in html
            assert f"#{job_id}" in html
            assert html.count("<html") == 1

    def test_environment_without_job_templates_renders_the_default_pages(self, tmp_path):
        job_id = _make_job("running")
        templates = _consumer_templates(tmp_path, {"home.html": "home"})

        for url in ("/jobs", f"/jobs/{job_id}"):
            response = _client(templates=templates).get(url)
            assert response.status_code == 200
            assert response.text == _client().get(url).text

    def test_one_shell_leaves_the_other_page_at_its_default(self, tmp_path):
        job_id = _make_job("running")
        templates = _consumer_templates(
            tmp_path, {"shared/base.html": BASE, "job_detail.html": DETAIL_SHELL}
        )
        client = _client(templates=templates)
        assert "Example App" in client.get(f"/jobs/{job_id}").text
        assert "Example App" not in client.get("/jobs").text

    def test_wholesale_override_still_gets_its_context(self, tmp_path):
        repo = JobRepo()
        job_id = _make_job("running")
        repo.finish_step(repo.start_step(job_id, name="fetch"), status="succeeded")
        repo.add_event(job_id, event_type="note", message="halfway")
        templates = _consumer_templates(
            tmp_path,
            {
                "job_detail.html": (
                    "mine {{ job.id }} {{ job.action }} {{ jobs_prefix }} "
                    "{% for s in steps %}{{ s.name }}={{ s.status }}{% endfor %} "
                    "{% for e in events %}{{ e.message }}{% endfor %}"
                )
            },
        )
        html = _client(templates=templates).get(f"/jobs/{job_id}").text
        assert html == f"mine {job_id} {KIND} /jobs fetch=succeeded halfway"

    def test_the_fallback_is_added_once_per_environment(self, tmp_path):
        templates = _consumer_templates(tmp_path, {})
        own = templates.env.loader
        make_jobs_router(templates=templates, allow_unauthenticated=True)
        make_jobs_router(templates=templates, allow_unauthenticated=True, prefix="/more")

        loaders = templates.env.loader.loaders
        assert loaders[0] is own
        assert len(loaders) == 2

    def test_styles_cannot_reach_outside_the_wrapper(self):
        path = Path(jobs_admin.__file__).parent / "templates" / "pw_jobs" / "styles.html"
        css = path.read_text(encoding="utf-8")
        css = css.split("<style>")[1].split("</style>")[0]
        css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        selectors = [
            selector.strip()
            for group in re.findall(r"([^{}]+)\{", css)
            if not group.strip().startswith("@")
            for selector in group.split(",")
        ]
        assert selectors
        unscoped = [s for s in selectors if not re.match(r"\.pw-jobs(?![\w-])", s)]
        assert unscoped == []
