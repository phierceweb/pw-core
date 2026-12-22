"""``pw_jobs/live_script.html`` in a real browser: times, polling, swapping and cancel."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.templating import Jinja2Templates
from playwright.sync_api import Dialog, Page, Request, Route, expect

from pw_core.jobs import Job, JobRepo
from pw_core.jobs.registry import register_kind

pytestmark = pytest.mark.e2e

KIND = "e2e_probe"
LONG = "\n".join(f"line {n}" for n in range(200))
REGION = "[data-pw-jobs-live]"


@pytest.fixture(autouse=True)
def _kind(pw_tables):
    register_kind(kind=KIND, description="browser test kind")


@pytest.fixture
def polls(page: Page) -> list[Request]:
    """Every poll request the page sends."""
    seen: list[Request] = []
    page.on("request", lambda r: seen.append(r) if "partial=" in r.url else None)
    return seen


@pytest.fixture
def held(page: Page) -> Page:
    """The page with its timers stopped: a poll is sent when the test advances the clock."""
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    page.clock.install(time=start)
    page.clock.pause_at(start)
    return page


def _running_job(**progress) -> int:
    repo = JobRepo()
    job_id = repo.create(kind=KIND, created_by="test")
    repo.transition(job_id, "running")
    if progress:
        repo.set_progress(job_id, **progress)
    return job_id


def _fail_step(job_id: int, name: str, error: str) -> None:
    with pytest.raises(RuntimeError), Job(job_id).step(name):
        raise RuntimeError(error)


def _handle_polls(page: Page, polls: list[Request], count: int = 1) -> None:
    """Advance the held clock until ``count`` more replies are handled.

    The script arms the next poll once it is done with a reply, so request ``count + 1`` shows it.
    """
    wanted = len(polls) + count + 1
    for _ in range(200):
        if len(polls) >= wanted:
            return
        page.clock.run_for(2000)
        page.wait_for_timeout(20)
    raise AssertionError(f"{len(polls)} polls sent, expected {wanted}")


def _mark(page: Page, selector: str = REGION) -> None:
    page.eval_on_selector(selector, "(el) => { el.marked = true; }")


def _marked(page: Page, selector: str = REGION) -> bool:
    return page.eval_on_selector(selector, "(el) => el.marked === true")


def _shown(iso: str) -> str:
    at = datetime.fromisoformat(iso).astimezone(ZoneInfo("Asia/Tokyo"))
    return at.strftime("%d/%m/%Y, %H:%M:%S")


def _assert_local_times(page: Page, selector: str) -> None:
    times = page.locator(f"{selector} time")
    assert times.count() > 0
    for n in range(times.count()):
        iso = times.nth(n).get_attribute("datetime")
        assert iso is not None
        expect(times.nth(n)).to_have_text(_shown(iso))
        expect(times.nth(n)).to_have_attribute("title", iso)


def _templates(tmp_path: Path, files: dict[str, str]) -> Jinja2Templates:
    for name, body in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return Jinja2Templates(directory=str(tmp_path))


class TestLocalTimes:
    def test_the_list_and_the_job_page_show_the_viewer_s_time(self, page, serve):
        job_id = _running_job()
        JobRepo().add_event(job_id, event_type="note", message="hello")
        base = serve()
        for path in ("/jobs", f"/jobs/{job_id}"):
            page.goto(base + path)
            _assert_local_times(page, ".pw-jobs")

    def test_an_unparsable_time_and_one_outside_the_pages_body_are_left_alone(
        self, page, serve, tmp_path
    ):
        templates = _templates(
            tmp_path,
            {
                "job_detail.html": '<time id="outside" datetime="2026-01-02T03:04:05+00:00">out</time>'
                '{% include "pw_jobs/detail_body.html" %}',
                "pw_jobs/detail_live.html": '<div data-pw-jobs-live="no">'
                '<time id="bad" datetime="soon">soon</time>'
                '<time id="good" datetime="2026-01-02T03:04:05+00:00">in</time></div>',
            },
        )
        page.goto(f"{serve(templates=templates)}/jobs/{_running_job()}")
        expect(page.locator("#good")).to_have_text("02/01/2026, 12:04:05")
        for name, text in (("#bad", "soon"), ("#outside", "out")):
            expect(page.locator(name)).to_have_text(text)
            assert page.locator(name).get_attribute("title") is None


class TestPolling:
    def test_a_change_appears_with_no_reload(self, page, serve):
        """Real timers, unlike the rest."""
        job_id = _running_job(current=1, total=4)
        page.goto(f"{serve()}/jobs/{job_id}")
        page.evaluate("window.sameDocument = true")
        expect(page.locator(".pw-jobs")).to_contain_text("1/4")
        JobRepo().set_progress(job_id, current=3)
        expect(page.locator(".pw-jobs")).to_contain_text("3/4")
        assert page.evaluate("window.sameDocument") is True

    def test_the_first_poll_is_sent_two_seconds_after_load(self, held, serve, polls):
        held.goto(f"{serve()}/jobs/{_running_job()}")
        held.clock.run_for(1999)
        held.wait_for_timeout(100)
        assert polls == []
        with held.expect_request(lambda r: "partial=1" in r.url):
            held.clock.run_for(1)

    def test_later_polls_are_two_seconds_apart(self, held, serve, polls):
        held.goto(f"{serve()}/jobs/{_running_job()}")
        _handle_polls(held, polls)
        reply = polls[-1].response()
        assert reply is not None
        reply.finished()
        held.wait_for_timeout(300)  # the script handles it and arms the next timer
        before = len(polls)
        held.clock.run_for(1999)
        held.wait_for_timeout(100)
        assert len(polls) == before
        with held.expect_request(lambda r: "partial=1" in r.url):
            held.clock.run_for(1)

    def test_the_next_poll_waits_for_a_slow_reply(self, held, serve, polls):
        waiting: list[Route] = []
        held.route(re.compile("partial=1"), waiting.append)
        held.goto(f"{serve()}/jobs/{_running_job()}")
        with held.expect_request(lambda r: "partial=1" in r.url):
            held.clock.run_for(2000)
        held.clock.run_for(10_000)
        held.wait_for_timeout(200)
        assert len(polls) == len(waiting) == 1
        waiting[0].continue_()
        held.unroute(re.compile("partial=1"))
        _handle_polls(held, polls)

    def test_the_request_is_the_page_s_own_url_with_partial_1_and_no_cache(
        self, held, serve, polls
    ):
        for _ in range(3):
            _running_job()
        base = serve()
        query = "page=2&per_page=1&sort=id&dir=asc"
        held.goto(f"{base}/jobs?{query}")
        _handle_polls(held, polls)
        assert polls[0].url == f"{base}/jobs?{query}&partial=1"
        assert polls[0].method == "GET"
        assert polls[0].all_headers()["cache-control"] == "no-cache"

    @pytest.mark.parametrize("path", ["/jobs", "/jobs/{id}"])
    def test_a_page_with_nothing_live_sends_none(self, held, serve, polls, path):
        job_id = _running_job()
        JobRepo().transition(job_id, "succeeded")
        held.goto(serve() + path.format(id=job_id))
        expect(held.locator(".pw-jobs .badge")).to_have_text("succeeded")
        held.clock.run_for(10_000)
        held.wait_for_timeout(200)
        assert polls == []

    @pytest.mark.parametrize("path", ["/jobs", "/jobs/{id}"])
    def test_polling_stops_when_the_job_finishes(self, held, serve, polls, path):
        job_id = _running_job()
        held.goto(serve() + path.format(id=job_id))
        _handle_polls(held, polls)
        JobRepo().transition(job_id, "succeeded")
        for _ in range(50):
            held.clock.run_for(2000)
            held.wait_for_timeout(20)
        expect(held.locator(".pw-jobs .badge")).to_have_text("succeeded")
        sent = len(polls)
        held.clock.run_for(10_000)
        held.wait_for_timeout(200)
        assert len(polls) == sent < 10


class TestSwap:
    def test_an_equal_reply_replaces_nothing_before_and_after_a_change(self, held, serve, polls):
        job_id = _running_job(current=1, total=4)
        JobRepo().add_event(job_id, event_type="note", message="hello")
        held.goto(f"{serve()}/jobs/{job_id}")
        _mark(held)
        _handle_polls(held, polls, 2)
        assert _marked(held)
        JobRepo().set_progress(job_id, current=2)
        _handle_polls(held, polls, 2)
        expect(held.locator(".pw-jobs")).to_contain_text("2/4")
        assert not _marked(held)
        _mark(held)
        _handle_polls(held, polls, 2)
        assert _marked(held)

    def test_local_times_are_applied_to_the_new_region(self, held, serve, polls):
        job_id = _running_job()
        held.goto(f"{serve()}/jobs/{job_id}")
        assert held.locator(".pw-jobs time").count() == 0
        JobRepo().add_event(job_id, event_type="note", message="hello")
        _handle_polls(held, polls, 2)
        _assert_local_times(held, REGION)

    def test_a_200_reply_with_no_region_leaves_the_page_alone(self, held, serve, polls):
        job_id = _running_job(current=1, total=4)
        held.goto(f"{serve()}/jobs/{job_id}")
        _mark(held)
        held.route(
            re.compile("partial=1"),
            lambda route: route.fulfill(content_type="text/html", body="<h1>Sign in</h1>"),
        )
        _handle_polls(held, polls, 2)
        assert _marked(held)
        held.unroute(re.compile("partial=1"))
        JobRepo().set_progress(job_id, current=2)
        _handle_polls(held, polls, 2)
        expect(held.locator(".pw-jobs")).to_contain_text("2/4")

    def test_each_keyed_box_keeps_its_own_scroll(self, held, serve, polls):
        job_id = _running_job(current=1, total=4)
        _fail_step(job_id, "second", LONG)
        JobRepo().add_event(job_id, event_type="note", message="hello")
        held.set_viewport_size({"width": 200, "height": 600})
        held.goto(f"{serve()}/jobs/{job_id}")
        step = held.locator('[data-pw-jobs-scroll^="step-"]').get_attribute("data-pw-jobs-scroll")
        places = {"failure": [0, 50], step: [0, 70], "steps": [30, 0], "events": [20, 0]}
        assert _scrolls(held, places) == places
        _mark(held)
        # The new step's box has no saved place and comes before the events box.
        _fail_step(job_id, "third", LONG)
        JobRepo().set_progress(job_id, current=2)
        _handle_polls(held, polls, 2)
        assert not _marked(held)
        expect(held.locator('[data-pw-jobs-scroll^="step-"]')).to_have_count(2)
        now = _scrolls(held)
        assert {key: now[key] for key in places} == places
        (new,) = set(now) - set(places)
        assert now[new] == [0, 0]


def _scrolls(page: Page, places: dict[str, list[int]] | None = None) -> dict[str, list[int]]:
    """Scroll the keyed boxes to ``places`` when given; return where every box is."""
    return page.evaluate(
        """(places) => Object.fromEntries(
            [...document.querySelectorAll("[data-pw-jobs-scroll]")].map((el) => {
                const key = el.dataset.pwJobsScroll;
                if (places) [el.scrollLeft, el.scrollTop] = places[key];
                return [key, [el.scrollLeft, el.scrollTop]];
            }))""",
        places,
    )


class TestFailure:
    @pytest.mark.parametrize("status", [None, 500])
    def test_polling_goes_on_after_a_failed_request(
        self, held, serve, polls, console_problems, status
    ):
        job_id = _running_job(current=1, total=4)
        held.goto(f"{serve()}/jobs/{job_id}")
        _mark(held)
        body = '<div data-pw-jobs-live="yes">from the failed reply</div>'
        held.route(
            re.compile("partial=1"),
            lambda route: (
                route.fulfill(status=status, content_type="text/html", body=body)
                if status
                else route.abort()
            ),
        )
        _handle_polls(held, polls, 2)
        assert _marked(held)
        held.unroute(re.compile("partial=1"))
        JobRepo().set_progress(job_id, current=2)
        _handle_polls(held, polls, 2)
        expect(held.locator(".pw-jobs")).to_contain_text("2/4")
        assert all("Failed to load resource" in p for p in console_problems)
        console_problems.clear()


class TestCancel:
    @pytest.fixture
    def dialogs(self, page: Page) -> list[str]:
        seen: list[str] = []

        def accept(dialog: Dialog) -> None:
            seen.append(f"{dialog.type}: {dialog.message}")
            dialog.accept()

        page.on("dialog", accept)
        return seen

    def test_confirm_then_a_json_post_then_a_reload(self, held, serve, polls, dialogs):
        job_id = _running_job(current=1, total=4)
        base = serve()
        held.goto(f"{base}/jobs/{job_id}")
        # The button in a swapped-in region works as the first one did.
        JobRepo().set_progress(job_id, current=2)
        _handle_polls(held, polls, 2)
        expect(held.locator(".pw-jobs")).to_contain_text("2/4")
        with (
            held.expect_request(lambda r: r.method == "POST") as posted,
            held.expect_event("load"),
        ):
            held.get_by_role("button", name="Cancel job").click()
        assert dialogs == ["confirm: Cancel this job?"]
        assert posted.value.url == f"{base}/jobs/api/{job_id}/cancel"
        assert posted.value.headers["content-type"] == "application/json"
        assert posted.value.post_data_json == {"reason": "canceled from web"}
        expect(held.locator(".pw-jobs h1 .badge")).to_have_text("canceled")
        assert JobRepo().get(job_id)["status"] == "canceled"

    def test_a_dismissed_confirm_sends_nothing(self, held, serve):
        job_id = _running_job()
        held.goto(f"{serve()}/jobs/{job_id}")
        sent: list[str] = []
        held.on("request", lambda r: sent.append(r.url))
        held.on("dialog", lambda dialog: dialog.dismiss())
        _mark(held)
        held.get_by_role("button", name="Cancel job").click()
        held.wait_for_timeout(200)
        assert sent == []
        assert _marked(held)
        assert JobRepo().get(job_id)["status"] == "running"

    def test_a_click_elsewhere_asks_nothing(self, held, serve, dialogs):
        held.goto(f"{serve()}/jobs/{_running_job()}")
        held.locator(".pw-jobs h1").click()
        held.wait_for_timeout(100)
        assert dialogs == []

    def test_a_job_that_finished_meanwhile_is_shown_as_it_is(
        self, held, serve, dialogs, console_problems
    ):
        job_id = _running_job()
        held.goto(f"{serve()}/jobs/{job_id}")
        JobRepo().transition(job_id, "succeeded")
        with held.expect_event("load"):
            held.get_by_role("button", name="Cancel job").click()
        expect(held.locator(".pw-jobs h1 .badge")).to_have_text("succeeded")
        assert ["409" in p for p in console_problems] == [True]
        console_problems.clear()


class TestNoLiveRegion:
    """A consumer's own ``*_live.html`` that carries no ``data-pw-jobs-live``."""

    PARTIAL = (
        '<p id="mine"><time datetime="2026-01-02T03:04:05+00:00">raw</time></p>'
        '<button data-pw-jobs-cancel="/jobs/api/%s/cancel"><span>Stop it</span></button>'
    )

    @pytest.mark.parametrize(
        ("partial", "path", "job"),
        [
            ("pw_jobs/list_live.html", "/jobs", "{{ jobs[0].id }}"),
            ("pw_jobs/detail_live.html", "/jobs/{id}", "{{ job.id }}"),
        ],
    )
    def test_times_and_cancel_work_and_nothing_is_polled(
        self, held, serve, polls, tmp_path, partial, path, job
    ):
        job_id = _running_job()
        templates = _templates(tmp_path, {partial: self.PARTIAL % job})
        held.goto(serve(templates=templates) + path.format(id=job_id))
        expect(held.locator("#mine time")).to_have_text("02/01/2026, 12:04:05")
        held.clock.run_for(10_000)
        held.wait_for_timeout(200)
        assert polls == []
        held.on("dialog", lambda dialog: dialog.accept())
        with held.expect_event("load"):
            held.get_by_text("Stop it").click()
        assert JobRepo().get(job_id)["status"] == "canceled"

    def test_a_region_removed_after_load_ends_the_polling(self, held, serve, polls):
        held.goto(f"{serve()}/jobs/{_running_job()}")
        held.eval_on_selector(REGION, "(el) => el.remove()")
        held.clock.run_for(10_000)
        held.wait_for_timeout(200)
        assert polls == []
