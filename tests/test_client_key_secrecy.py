"""The API key stays out of every error and log a failed client call leaves behind."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import logging
import math
import os
import re
import socketserver
import sys
import threading
import time
import traceback
from collections import defaultdict
from collections.abc import Callable
from typing import Any, NamedTuple
from unittest import mock

import httpcore
import httpx
import pytest

from pw_core.clients import _auth_header, anthropic
from pw_core.clients._auth_header import can_be_sent, clear_frames_holding
from pw_core.clients.anthropic import AnthropicClient, AnthropicError
from pw_core.clients.brave import BraveSearchClient, BraveSearchError
from pw_core.clients.openrouter import OpenRouterClient, OpenRouterError
from pw_foundation import log

HEAD, TAIL = "sk-or-v1-9f3b7c2e51ad", "5a81d6e04c7f2b93"
SECRET = HEAD + TAIL
ODD = [chr(c) for c in range(0x21)]
ODD += ["\x7f", "\x80", "\x85", "\xa0", "é", "“", " ", "﻿", "\U0001f511", "\ud800"]
ODD += ["\\", "'", '"', "\\'\"", "\r\n", " \n", "\t\t", "é\n"]
PLACES = {
    "start": lambda odd: odd + SECRET,
    "middle": lambda odd: HEAD + odd + TAIL,
    "end": lambda odd: SECRET + odd,
}
PIECES = {half[i : i + 8] for half in (HEAD, TAIL) for i in range(len(half) - 7)}
REPLY = b"""{"choices": [{"message": {"content": "ok"}}], "web": {"results": []}, "data": [],
"content": [{"type": "text", "text": "ok"}]}"""
MESSAGES = [{"role": "user", "content": "x"}]


def _anthropic_client(key: str, url: str) -> AnthropicClient:
    with mock.patch.dict(os.environ, {"ANTHROPIC_BASE_URL": url}):
        return AnthropicClient(api_key=key, retry=2)


class _Call(NamedTuple):
    client: Callable[[str, str], Any]
    run: Callable[..., Any]
    header: str
    before_key: str
    error: type[Exception]
    refused_context: dict[str, Any]


CALLS = {
    "openrouter chat": _Call(
        lambda key, url: OpenRouterClient(api_key=key, base_url=url, retry=2),
        lambda client, **kwargs: client.chat(MESSAGES, "m", **kwargs),
        "Authorization",
        "Bearer ",
        OpenRouterError,
        {"model": "m", "attempts": 1, "sent": False},
    ),
    "openrouter preflight": _Call(
        lambda key, url: OpenRouterClient(api_key=key, base_url=url),
        lambda client: client.preflight(),
        "Authorization",
        "Bearer ",
        OpenRouterError,
        {"preflight": True},
    ),
    "brave search": _Call(
        lambda key, url: BraveSearchClient(api_key=key, base_url=url),
        lambda client, **kwargs: client.search("x", **kwargs),
        "X-Subscription-Token",
        "",
        BraveSearchError,
        {"query": "x"},
    ),
    "anthropic chat": _Call(
        _anthropic_client,
        lambda client, **kwargs: client.chat(MESSAGES, "m", **kwargs),
        "X-Api-Key",
        "",
        AnthropicError,
        {"model": "m", "attempts": 1},
    ),
    "anthropic preflight": _Call(
        _anthropic_client,
        lambda client: client.preflight(),
        "X-Api-Key",
        "",
        AnthropicError,
        {"preflight": True},
    ),
}
needs_sdk = pytest.mark.skipif(
    importlib.util.find_spec("anthropic") is None, reason="requires the [anthropic] extra"
)
every_call = pytest.mark.parametrize(
    "call", [pytest.param(c, marks=needs_sdk if "anthropic" in c else ()) for c in CALLS]
)


def _quotes_key(text: str) -> bool:
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    return any(piece in text for piece in PIECES)


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    reply = b""
    on_request = staticmethod(lambda: None)

    def __init__(self):
        self.heads: list[bytes] = []
        super().__init__(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self.answer(200, REPLY)

    def answer(self, status: int, body: bytes) -> None:
        head = f"HTTP/1.1 {status} X\r\nContent-Length: {len(body)}\r\nConnection: close\r\n"
        head += "Content-Type: application/json\r\n\r\n"
        self.reply = head.encode() + body


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            try:
                line = self.rfile.readline()
            except ConnectionResetError:
                return
            if not line:
                return  # connected and sent nothing
            head += line
        length = re.search(rb"(?i)content-length: (\d+)", head)
        self.rfile.read(int(length[1]) if length else 0)
        self.server.heads.append(head)
        self.server.on_request()
        self.wfile.write(self.server.reply)


@pytest.fixture
def server():
    with _Server() as running:
        threading.Thread(target=running.serve_forever, args=(0.01,), daemon=True).start()
        yield running
        running.shutdown()


@pytest.fixture
def logged(tmp_path, monkeypatch):
    """Read and clear what pw-foundation's console and file logs hold, locals included."""
    root, path, console = logging.getLogger(), tmp_path / "log.jsonl", io.StringIO()
    level = root.level
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(log, "_installed_handlers", [])
    monkeypatch.setattr(sys, "stderr", console)
    monkeypatch.setenv("COLUMNS", "250")  # a narrow console cuts long values short
    log.setup_logging(level="DEBUG", log_file=str(path), traceback_locals=True)

    def read() -> str:
        text = console.getvalue() + path.read_text()
        console.seek(0)
        console.truncate()
        path.write_text("")
        return text

    yield read
    for handler in root.handlers:
        handler.close()
    root.setLevel(level)


@pytest.fixture(autouse=True)
def _plain_environment(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


def _error_of(run: Callable[..., Any], *args, **kwargs) -> Exception | None:
    """Catches here because the caller's locals, which a log prints too, may hold the key."""
    try:
        run(*args, **kwargs)
    except Exception as e:
        return e
    return None


def _chain(error: BaseException) -> list[BaseException]:
    """``error`` and everything reachable from it by ``__cause__`` and ``__context__``."""
    waiting, links = [error], []
    while waiting:
        link = waiting.pop()
        if link is not None and link not in links:
            links.append(link)
            waiting += [link.__cause__, link.__context__]
    return links


def _leaks(error: BaseException, logged) -> list[str]:
    """Where the key shows, after logging ``error`` every way pw-core does."""
    texts = defaultdict(str, {"log of the call": logged()})
    log.log_exception(error, message_prepend="call failed")
    texts["log_exception"] = logged()
    log.get_logger("job").error("job failed", exc_info=error)
    texts["log with exc_info"] = logged()
    texts["context"] = repr(getattr(error, "context", None))
    texts["traceback"] = "".join(traceback.format_exception(error))
    for link in _chain(error):
        texts[f"text of {type(link).__name__}"] += str(link) + repr(link)
        for frame, _ in traceback.walk_tb(link.__traceback__):
            with contextlib.suppress(AttributeError):  # httpx's half-built URL has no repr
                texts[f"locals of {frame.f_code.co_name}"] += repr(frame.f_locals)
    return [place for place, text in texts.items() if _quotes_key(text)]


@pytest.mark.parametrize("place", PLACES)
@every_call
def test_a_key_is_sent_whole_or_refused_without_being_quoted(server, logged, call, place):
    """Refused exactly when httpx refuses the header, whatever the odd character."""
    make, run, header, before_key, error_type, context = CALLS[call]
    wrong = {}
    for odd in ODD:
        key = PLACES[place](odd)
        try:
            httpx.get(server.url, headers={header: before_key + key})
            sendable = True
        except (httpx.LocalProtocolError, UnicodeEncodeError):
            sendable = False
        logged()
        server.heads.clear()
        error = _error_of(run, make(key, server.url))
        if error is None:
            line = f"\r\n{header}: {before_key}{key}\r\n".encode("latin-1", "replace")
            if not sendable or line not in server.heads[0]:
                wrong[odd] = "reported as sent"
            continue
        problems = _leaks(error, logged)
        if sendable or server.heads:
            problems.append("refused a key httpx sends")
        if type(error) is not error_type or "API key holds characters" not in str(error):
            problems.append(f"{type(error).__name__} does not name the API key")
        elif not context.items() <= error.context.items():
            problems.append("context")
        if problems:
            wrong[odd] = problems
    assert not wrong


FAILURES = {
    "refused connection": ("http://127.0.0.1:1", {}, "ConnectError"),
    "401": (None, {"status": 401}, None),
    "503 after retries": (None, {"status": 503}, None),
    "no URL scheme": ("api.example", {}, "UnsupportedProtocol"),
    "host that cannot be looked up": ("http://a..b", {}, "UnicodeError"),
    "redirect httpx cannot parse": (
        None,
        {"status": "302 X\r\nLocation: data:,x\r\nY:"},
        "InvalidURL",
    ),
    "refused by the host behind a proxy": (None, {"proxy": "http://127.0.0.1:1"}, "ConnectError"),
}


@pytest.mark.parametrize("failure", FAILURES)
@every_call
def test_a_failed_call_with_a_good_key_logs_without_it(server, logged, monkeypatch, call, failure):
    """The console log prints each frame's locals, and httpx passes the header through many."""
    url, setup, cause = FAILURES[failure]
    if "status" in setup:
        server.answer(setup["status"], b"no")
    if "proxy" in setup:
        monkeypatch.setenv("HTTP_PROXY", setup["proxy"])
    error = _error_of(CALLS[call].run, CALLS[call].client(SECRET, url or server.url))
    assert _leaks(error, logged) == []
    if cause is not None:
        names = {cls.__name__ for link in _chain(error) for cls in type(link).__mro__}
        assert cause in names
        assert "httpx/_client.py" in "".join(traceback.format_exception(error)).replace("\\", "/")


OPENROUTER_FAILURES = {
    "malformed URL": ({"base_url": "http://[::1"}, "InvalidURL"),
    "app name with a newline": ({"app_name": "App\n"}, "LocalProtocolError"),
    "non-ASCII app name": ({"app_name": "é"}, "UnicodeEncodeError"),
}


@pytest.mark.parametrize("failure", OPENROUTER_FAILURES)
@pytest.mark.parametrize("call", ["openrouter chat", "openrouter preflight"])
def test_a_request_that_cannot_be_built_logs_without_the_key(server, logged, call, failure):
    settings, cause = OPENROUTER_FAILURES[failure]
    client = OpenRouterClient(**{"api_key": SECRET, "base_url": server.url, **settings})
    error = _error_of(CALLS[call].run, client)
    assert _leaks(error, logged) == []
    assert cause in {type(link).__name__ for link in _chain(error)}


def test_a_reply_brave_cannot_read_logs_without_the_key(server, logged):
    for body in (b"<html>", b"[1]"):
        server.answer(200, body)
        client = BraveSearchClient(api_key=SECRET, base_url=server.url)
        error = _error_of(client.search, "x")
        assert error is not None
        assert _leaks(error, logged) == []


@needs_sdk
def test_a_message_the_sdk_cannot_encode_logs_without_the_key(server, logged):
    client = _anthropic_client(SECRET, server.url)
    error = _error_of(client.chat, [{"role": "user", "content": object()}], "m")
    assert isinstance(error.__cause__, TypeError)
    assert _leaks(error, logged) == []


@needs_sdk
@pytest.mark.parametrize("make", ["get_client", "new_client", "AnthropicClient"])
@pytest.mark.parametrize(
    "setting",
    [
        {"ANTHROPIC_BASE_URL": "http://[::1"},
        {"HTTP_PROXY": "ftp://127.0.0.1:1"},
        {"SSL_CERT_FILE": "/nonexistent/ca.pem"},
    ],
    ids=lambda setting: next(iter(setting)),
)
def test_a_client_the_sdk_cannot_build_logs_without_the_key(logged, monkeypatch, make, setting):
    anthropic.reset_client()
    for name, value in setting.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
    attempts = [lambda: getattr(anthropic, make)(api_key=SECRET)]
    if make != "AnthropicClient":
        attempts.append(getattr(anthropic, make))
    for attempt in attempts:
        error = _error_of(attempt)
        assert "anthropic/_client.py" in "".join(traceback.format_exception(error))
        assert _leaks(error, logged) == []


@pytest.mark.parametrize("make", ["get_client", "new_client", "AnthropicClient"])
def test_a_missing_sdk_is_logged_without_the_key(logged, monkeypatch, make):
    anthropic.reset_client()
    monkeypatch.setitem(sys.modules, "anthropic", None)
    error = _error_of(lambda: getattr(anthropic, make)(api_key=SECRET))
    assert isinstance(error, ImportError)
    assert _leaks(error, logged) == []


@pytest.mark.parametrize("call", ["brave search", pytest.param("anthropic chat", marks=needs_sdk)])
def test_a_key_given_as_bytes_is_still_sent(server, call):
    client = CALLS[call].client(SECRET.encode(), server.url)
    assert _error_of(CALLS[call].run, client) is None
    assert f"\r\n{CALLS[call].header}: {SECRET}\r\n".encode() in server.heads[0]


@needs_sdk
@pytest.mark.parametrize("call", ["anthropic chat", "anthropic preflight"])
def test_the_anthropic_key_that_counts_is_the_one_the_sdk_holds(server, logged, monkeypatch, call):
    client = _anthropic_client(SECRET, server.url)
    client.api_key = "another-key\n"
    assert _error_of(CALLS[call].run, client) is None
    assert f"\r\nX-Api-Key: {SECRET}\r\n".encode() in server.heads[0]
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    client = _anthropic_client(SECRET, "http://api.example")
    client.api_key = "another-key\n"
    assert _leaks(_error_of(CALLS[call].run, client), logged) == []


@pytest.mark.parametrize("body", [{"temperature": math.nan}, {"metadata": object()}])
def test_a_body_that_cannot_be_encoded_logs_without_the_key(server, logged, body):
    client = OpenRouterClient(api_key=SECRET, base_url=server.url)
    error = _error_of(client.chat, MESSAGES, "m", **body)
    assert isinstance(error, (OpenRouterError, TypeError))
    assert _leaks(error, logged) == []


def test_an_odd_key_that_is_sent_is_not_logged_either(logged):
    """``repr`` escapes a quote or a control character, so the locals do not hold the key as is."""
    wrong = {}
    for odd in ("\\", "'", '"', "\\'\"", "\x01", "\t", "\x7f"):
        client = OpenRouterClient(api_key=HEAD + odd + TAIL, base_url="http://127.0.0.1:1")
        error = _error_of(client.chat, MESSAGES, "m")
        log.log_exception(error)
        if _quotes_key(logged()):
            wrong[odd] = type(error.__cause__).__name__
    assert not wrong


@pytest.mark.parametrize("odd", ["", "'", '"', "\\", "\x01"])
@every_call
def test_a_write_that_times_out_is_logged_without_the_request_bytes(monkeypatch, server, call, odd):
    def send(buffer):
        raise OSError("timed out")

    def write(self, buffer, timeout=None):
        try:
            send(buffer)
        except OSError:
            raise httpcore.WriteTimeout("timed out")  # noqa: B904 - a __context__ and no __cause__

    monkeypatch.setattr("httpcore._backends.sync.SyncStream.write", write)
    client = CALLS[call].client(HEAD + odd + TAIL, server.url)
    client.app_name = """It's "Ours\""""
    error = _error_of(CALLS[call].run, client)
    assert any(isinstance(link, httpx.WriteTimeout) for link in _chain(error))
    frames = [frame for link in _chain(error) for frame, _ in traceback.walk_tb(link.__traceback__)]
    assert {"write", "send"} <= {frame.f_code.co_name for frame in frames}
    assert not [f.f_code.co_name for f in frames if _quotes_key(repr(f.f_locals))]


@every_call
@pytest.mark.parametrize("new_key", ["another-key", "another-key\n"])
def test_a_key_replaced_while_the_call_runs_is_not_logged(server, logged, call, new_key):
    client = CALLS[call].client(SECRET, server.url)
    server.on_request = lambda: setattr(client, "api_key", new_key)
    server.reply = b""
    error = _error_of(CALLS[call].run, client)
    assert any(isinstance(link, httpx.RemoteProtocolError) for link in _chain(error))
    assert _leaks(error, logged) == []


@pytest.mark.parametrize("call", ["openrouter chat", "brave search"])
def test_the_key_that_was_checked_is_the_one_sent(server, monkeypatch, call):
    _, run, header, before_key, _, _ = CALLS[call]
    client = CALLS[call].client(SECRET, server.url)

    def check_then_replace(value):
        client.api_key = f"{SECRET}\n"
        return can_be_sent(value)

    monkeypatch.setattr(_auth_header, "can_be_sent", check_then_replace)
    assert _error_of(run, client) is None
    assert f"\r\n{header}: {before_key}{SECRET}\r\n".encode() in server.heads[0]


@pytest.mark.parametrize("link", ["__cause__", "__context__"])
def test_frames_are_cleared_behind_either_kind_of_link(link):
    def hold(value):
        raise ValueError("inner")

    outer = RuntimeError("outer")
    try:
        hold(f"Bearer {SECRET}")
    except ValueError as e:
        setattr(outer, link, e)
        holder = e.__traceback__.tb_next.tb_frame
    assert _quotes_key(repr(holder.f_locals))
    clear_frames_holding(f"Bearer {SECRET}", outer)
    assert not _quotes_key(repr(holder.f_locals))


@pytest.mark.parametrize("links", [("__cause__", "__context__"), ("__context__", "__cause__")])
def test_frames_are_cleared_behind_both_links_of_one_exception(links):
    def hold(value):
        raise ValueError("inner")

    outer, error = RuntimeError("outer"), _error_of(hold, f"Bearer {SECRET}")
    setattr(outer, links[0], error)
    setattr(outer, links[1], KeyError("other"))
    outer.__suppress_context__ = False
    clear_frames_holding(f"Bearer {SECRET}", outer)
    frames = [frame for frame, _ in traceback.walk_tb(error.__traceback__)]
    assert not [f.f_code.co_name for f in frames if _quotes_key(repr(f.f_locals))]


def test_a_chain_of_causes_that_loops_ends():
    """``raise e from e`` makes one; a thread, so that a hang fails instead of blocking the suite."""
    one, other = ValueError("one"), ValueError("other")
    one.__cause__, other.__cause__ = other, one
    walk = threading.Thread(target=clear_frames_holding, args=("key", one), daemon=True)
    walk.start()
    walk.join(5)
    assert not walk.is_alive()


@pytest.mark.parametrize("call", ["openrouter chat", "openrouter preflight", "brave search"])
def test_a_call_that_is_interrupted_leaves_no_key_in_the_locals(server, monkeypatch, call):
    def read(self, max_bytes, timeout=None):
        raise KeyboardInterrupt

    monkeypatch.setattr("httpcore._backends.sync.SyncStream.read", read)
    client = CALLS[call].client(SECRET, server.url)
    with pytest.raises(KeyboardInterrupt) as caught:
        CALLS[call].run(client)
    frames = [frame for frame, _ in traceback.walk_tb(caught.value.__traceback__)]
    assert "request" in {frame.f_code.co_name for frame in frames}
    assert not [f.f_code.co_name for f in frames if _quotes_key(repr(f.f_locals))]


def test_a_key_the_caller_put_in_the_body_does_not_change_the_error():
    client = OpenRouterClient(api_key=SECRET, base_url="http://127.0.0.1:1")
    error = _error_of(client.chat, MESSAGES, "m", user=f"Bearer {SECRET}")
    assert isinstance(error.__cause__, httpx.ConnectError)


@every_call
def test_frames_that_never_held_the_key_keep_their_locals(call):
    error = _error_of(CALLS[call].run, CALLS[call].client(SECRET, "http://127.0.0.1:1"))
    frames = [frame for link in _chain(error) for frame, _ in traceback.walk_tb(link.__traceback__)]
    kept = {frame.f_code.co_name for frame in frames if frame.f_locals}
    assert "handle_request" in kept
