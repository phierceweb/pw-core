"""``pw_jobs/live_script.html`` in a real browser: times, polling, swapping and cancel."""

from __future__ import annotations

import re
import socketserver
import threading
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.templating import Jinja2Templates
from playwright.sync_api import Dialog, Page, Request, Route, expect

from pw_core.db import transaction
from pw_core.jobs import Job, JobRepo
from pw_core.jobs.registry import register_kind
from pw_core.jobs._schema import job_events, jobs

pytestmark = pytest.mark.e2e

KIND = "e2e_probe"
LONG = "\n".join(f"line {n}" for n in range(200))
REGION = "[data-pw-jobs-live]"
NOTICE = "[data-pw-jobs-notice]"
PARTIAL = re.compile("partial=1")
CANCEL = re.compile("/cancel$")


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


@pytest.fixture
def dialogs(page: Page) -> list[str]:
    """Every dialog the page opens, accepted."""
    seen: list[str] = []

    def accept(dialog: Dialog) -> None:
        seen.append(f"{dialog.type}: {dialog.message}")
        dialog.accept()

    page.on("dialog", accept)
    return seen


@pytest.fixture
def stalled(page: Page) -> Iterator[Callable[[int], str]]:
    """URLs that answer with a status, headers and part of a body, and then nothing more."""
    over = threading.Event()

    class Stall(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            status = self.rfile.readline().split()[1].split(b"?")[0].strip(b"/")
            head = b"HTTP/1.1 " + status + b" Stalled\r\nContent-Type: text/html\r\n"
            self.wfile.write(head + b"Content-Length: 1000\r\n\r\n<p>")
            over.wait(60)

    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = True

    with Server(("127.0.0.1", 0), Stall) as server:
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        yield lambda status: f"http://127.0.0.1:{server.server_address[1]}/{status}?partial=1"
        page.goto("about:blank")  # drops the open request, which the browser would log
        over.set()
        server.shutdown()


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


def _next_poll(page: Page) -> None:
    """Advance the held clock to the poll that is due and wait until its reply has begun."""
    with page.expect_response(PARTIAL):
        page.clock.run_for(2000)


def _assert_no_more_polls(page: Page, polls: list[Request]) -> None:
    sent = len(polls)
    for _ in range(30):
        page.clock.run_for(2000)
        page.wait_for_timeout(20)
    assert len(polls) == sent


def _assert_failed_loads_only(problems: list[str]) -> None:
    """The browser logs each failed request itself; the script added nothing of its own."""
    assert all("Failed to load resource" in p for p in problems)
    problems.clear()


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
    @pytest.mark.parametrize("status", [None, 429, 500])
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
        expect(held.locator(NOTICE)).to_have_text("")
        held.unroute(re.compile("partial=1"))
        JobRepo().set_progress(job_id, current=2)
        _handle_polls(held, polls, 2)
        expect(held.locator(".pw-jobs")).to_contain_text("2/4")
        assert all("Failed to load resource" in p for p in console_problems)
        console_problems.clear()

    @pytest.mark.parametrize("stall", ["no reply", "no end to the body"])
    def test_a_poll_with_no_complete_reply_is_given_up_after_30_seconds(
        self, held, serve, polls, stalled, stall
    ):
        job_id = _running_job(current=1, total=4)
        held.goto(f"{serve()}/jobs/{job_id}")
        given_up: list[Request] = []
        held.on("requestfailed", given_up.append)
        if stall == "no reply":
            held.route(PARTIAL, lambda route: None)
            with held.expect_request(PARTIAL):
                held.clock.run_for(2000)
        else:
            held.route(PARTIAL, lambda route: route.continue_(url=stalled(200)))
            _next_poll(held)
        held.clock.run_for(29_900)
        held.wait_for_timeout(200)
        assert given_up == []
        with held.expect_event("requestfailed"):
            held.clock.run_for(100)
        assert given_up == polls and len(polls) == 1
        held.unroute(PARTIAL)
        JobRepo().set_progress(job_id, current=2)
        held.wait_for_timeout(200)  # the script arms the next timer
        held.clock.run_for(1999)
        held.wait_for_timeout(100)
        assert len(polls) == 1
        with held.expect_request(PARTIAL):
            held.clock.run_for(1)
        expect(held.locator(".pw-jobs")).to_contain_text("2/4")
        expect(held.locator(NOTICE)).to_have_text("")


class TestNotice:
    @pytest.mark.parametrize("path", ["/jobs", "/jobs/{id}"])
    def test_at_load_it_is_empty_and_takes_no_room(self, held, serve, path):
        held.goto(serve() + path.format(id=_running_job()))
        notice = held.locator(f".pw-jobs > {NOTICE}:first-child")
        expect(notice).to_have_text("")
        expect(notice).to_have_attribute("role", "status")
        assert notice.get_attribute("class") is None
        tops = "() => [...document.querySelectorAll('.pw-jobs *:not([role])')].map((el) => el.getBoundingClientRect().top)"
        drawn = held.evaluate(tops)
        notice.evaluate("(el) => el.remove()")
        assert held.evaluate(tops) == drawn

    @pytest.mark.parametrize(
        ("status", "path"), [(401, "/jobs"), (403, "/jobs/{id}"), (404, "/jobs/{id}")]
    )
    def test_a_refused_poll_stops_polling_and_says_so(
        self, held, serve, polls, console_problems, status, path
    ):
        held.goto(serve() + path.format(id=_running_job()))
        _mark(held)
        body = '<div data-pw-jobs-live="yes">from the refused reply</div>'
        held.route(
            PARTIAL,
            lambda route: route.fulfill(status=status, content_type="text/html", body=body),
        )
        _next_poll(held)
        notice = held.locator(NOTICE)
        expect(notice).to_have_text(
            f"Live updates stopped: the server answered {status}. Reload the page."
        )
        expect(notice).to_have_class("notice")
        expect(notice).to_have_css("position", "sticky")
        expect(notice).to_have_css("background-color", "rgb(244, 240, 217)")
        _assert_no_more_polls(held, polls)
        assert _marked(held)
        _assert_failed_loads_only(console_problems)

    def test_a_refused_poll_is_not_read_to_its_end(
        self, held, serve, polls, stalled, console_problems
    ):
        held.goto(f"{serve()}/jobs/{_running_job()}")
        held.route(PARTIAL, lambda route: route.continue_(url=stalled(404)))
        _next_poll(held)
        expect(held.locator(NOTICE)).to_contain_text("the server answered 404")
        _assert_no_more_polls(held, polls)
        _assert_failed_loads_only(console_problems)

    def test_a_job_deleted_while_its_page_is_open(self, held, serve, polls, console_problems):
        job_id = _running_job()
        held.goto(f"{serve()}/jobs/{job_id}")
        _handle_polls(held, polls)
        with transaction() as conn:
            conn.execute(job_events.delete().where(job_events.c.job_id == job_id))
            conn.execute(jobs.delete().where(jobs.c.id == job_id))
        _next_poll(held)
        expect(held.locator(NOTICE)).to_contain_text("the server answered 404")
        _assert_no_more_polls(held, polls)
        expect(held.locator(".pw-jobs h1 .badge")).to_have_text("running")
        _assert_failed_loads_only(console_problems)


class TestCancel:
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
        asked: list[str] = []
        held.on("dialog", lambda dialog: (asked.append(dialog.message), dialog.dismiss()))
        _mark(held)
        for _ in range(2):
            held.get_by_role("button", name="Cancel job").click()
            held.wait_for_timeout(200)
        assert asked == ["Cancel this job?"] * 2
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

    @pytest.mark.parametrize("status", [403, 404, 500])
    def test_a_refused_cancel_names_the_status(
        self, held, serve, polls, dialogs, console_problems, status
    ):
        job_id = _running_job()
        held.goto(f"{serve()}/jobs/{job_id}")
        held.route(CANCEL, lambda route: route.fulfill(status=status, body="{}"))
        for _ in range(2):  # the page asks again after a failure
            _assert_cancel_fails(held, f"The cancel request failed: the server answered {status}.")
        assert len(dialogs) == 4
        assert JobRepo().get(job_id)["status"] == "running"
        _handle_polls(held, polls)
        _assert_failed_loads_only(console_problems)

    def test_a_refused_cancel_is_not_read_to_its_end(
        self, held, serve, dialogs, stalled, console_problems
    ):
        held.goto(f"{serve()}/jobs/{_running_job()}")
        held.route(CANCEL, lambda route: route.continue_(url=stalled(500)))
        _assert_cancel_fails(held, "The cancel request failed: the server answered 500.")
        _assert_failed_loads_only(console_problems)

    def test_a_cancel_that_cannot_reach_the_server(
        self, held, serve, polls, dialogs, console_problems
    ):
        job_id = _running_job()
        held.goto(f"{serve()}/jobs/{job_id}")
        held.route(CANCEL, lambda route: route.abort())
        for _ in range(2):  # the page asks again after a failure
            _assert_cancel_fails(held, "The cancel request got no answer from the server.")
        assert [d.split(":")[0] for d in dialogs] == ["confirm", "alert"] * 2
        assert JobRepo().get(job_id)["status"] == "running"
        _handle_polls(held, polls)
        _assert_failed_loads_only(console_problems)

    def test_a_cancel_with_no_reply_is_given_up_after_30_seconds(self, held, serve, polls, dialogs):
        job_id = _running_job()
        held.goto(f"{serve()}/jobs/{job_id}")
        held.evaluate("window.sameDocument = true")
        held.route(CANCEL, lambda route: None)
        button = held.get_by_role("button", name="Cancel job")
        with held.expect_request(CANCEL):
            button.click()
        held.clock.run_for(29_900)
        held.wait_for_timeout(200)
        assert dialogs == ["confirm: Cancel this job?"]
        with held.expect_event("dialog"):
            held.clock.run_for(100)
        assert dialogs[1:] == ["alert: The cancel request got no answer from the server."]
        assert held.evaluate("window.sameDocument") is True
        expect(button).to_be_visible()
        assert JobRepo().get(job_id)["status"] == "running"
        _handle_polls(held, polls)

    def test_a_click_while_a_cancel_is_pending_does_nothing(
        self, held, serve, dialogs, console_problems
    ):
        held.goto(f"{serve()}/jobs/{_running_job()}")
        waiting: list[Route] = []
        held.route(CANCEL, waiting.append)
        button = held.get_by_role("button", name="Cancel job")
        with held.expect_request(CANCEL):
            button.click()
        button.click()
        held.wait_for_timeout(200)
        assert dialogs == ["confirm: Cancel this job?"]
        assert len(waiting) == 1
        with held.expect_event("dialog"):
            waiting[0].fulfill(status=500, body="{}")
        with held.expect_request(CANCEL):
            button.click()  # answered, so the next click asks again
        assert dialogs[2:] == ["confirm: Cancel this job?"]
        _assert_failed_loads_only(console_problems)


def _assert_cancel_fails(page: Page, message: str) -> None:
    """Click Cancel and confirm; the page then says ``message`` and stays as it is."""
    page.evaluate("window.sameDocument = true")
    button = page.locator("[data-pw-jobs-cancel]")
    with page.expect_event("dialog", lambda d: d.type == "alert") as alert:
        button.click()
    assert alert.value.message == message
    page.wait_for_timeout(200)
    assert page.evaluate("window.sameDocument") is True
    expect(button).to_be_visible()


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

    def test_a_failed_cancel_is_reported(self, held, serve, tmp_path, dialogs, console_problems):
        partial = {"pw_jobs/detail_live.html": self.PARTIAL % "{{ job.id }}"}
        held.goto(f"{serve(templates=_templates(tmp_path, partial))}/jobs/{_running_job()}")
        held.route(CANCEL, lambda route: route.fulfill(status=500, body="{}"))
        _assert_cancel_fails(held, "The cancel request failed: the server answered 500.")
        _assert_failed_loads_only(console_problems)

    def test_a_region_removed_after_load_ends_the_polling(self, held, serve, polls):
        held.goto(f"{serve()}/jobs/{_running_job()}")
        held.eval_on_selector(REGION, "(el) => el.remove()")
        held.clock.run_for(10_000)
        held.wait_for_timeout(200)
        assert polls == []
