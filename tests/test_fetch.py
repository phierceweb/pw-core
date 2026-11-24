"""Tests for pw_core.fetch — polite stdlib fetch core.

Hermetic: every request goes through the patched ``Fetcher._open`` seam and
DNS resolution is faked at ``socket.getaddrinfo``, so the SSRF guard runs
for real without live lookups.
"""

from __future__ import annotations

import gzip
import io
import http.client
import random
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
import zlib
from email.message import Message

import pytest

from pw_foundation.exceptions import ClientError, InvalidInputError
from pw_core.fetch import (
    Fetcher,
    browser_headers,
    fetch_bytes,
    fetch_bytes_meta,
    fetch_text,
    not_modified,
)
from pw_core.fetch._decode import decode_body

URL = "https://example.com/docs/page"

_PRIVATE_HOSTS = {"internal.example"}
_REAL_GETADDRINFO = socket.getaddrinfo


@pytest.fixture(autouse=True)
def _fake_dns(monkeypatch):
    """Resolve every hostname locally: public IP by default, private for _PRIVATE_HOSTS."""

    def fake_getaddrinfo(host, port, *args, **kwargs):
        ip = "10.0.0.5" if host in _PRIVATE_HOSTS else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


@pytest.fixture
def sleeps(monkeypatch):
    """Record retry sleeps instead of sleeping (fetch looks up time.sleep at call time)."""
    recorded: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda seconds: recorded.append(seconds))
    return recorded


def _headers(items: dict[str, str] | None = None) -> Message:
    msg = Message()
    for key, value in (items or {}).items():
        msg[key] = value
    return msg


class _Resp:
    """Minimal stand-in for the response objects ``_open`` returns."""

    def __init__(
        self, body: bytes = b"", headers: dict[str, str] | None = None, status: int = 200
    ) -> None:
        self.headers = _headers(headers)
        self.status = status
        self._body = body
        self.closed = False

    def read(self, amt: int | None = None) -> bytes:
        if amt is None:
            chunk, self._body = self._body, b""
        else:
            chunk, self._body = self._body[:amt], self._body[amt:]
        return chunk

    def close(self) -> None:
        self.closed = True


def _raw_deflate(data: bytes) -> bytes:
    """Deflate with no zlib wrapper — what servers that skip it send."""
    compressor = zlib.compressobj(wbits=-15)
    return compressor.compress(data) + compressor.flush()


def _fed_per_member(monkeypatch) -> list[list[int]]:
    """Spy on ``zlib.decompressobj``: per object, the size of each slice fed to it."""
    fed: list[list[int]] = []
    real = zlib.decompressobj

    class Spy:
        def __init__(self, *args, **kwargs):
            self._inner = real(*args, **kwargs)
            self._fed: list[int] = []
            fed.append(self._fed)

        def decompress(self, data, max_length=0):
            self._fed.append(len(data))
            return self._inner.decompress(data, max_length)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(zlib, "decompressobj", Spy)
    return fed


def _http_error(code: int, headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(URL, code, f"status {code}", _headers(headers), None)


def _script_open(monkeypatch, script: list):
    """Patch Fetcher._open to serve ``script`` items in order (exceptions are raised).

    Returns the recorded calls as ``(request, timeout_s)`` tuples.
    """
    calls: list[tuple[urllib.request.Request, float]] = []

    def fake_open(self, request, timeout_s):
        calls.append((request, timeout_s))
        item = script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(Fetcher, "_open", fake_open)
    return calls


def _sent_headers(request: urllib.request.Request) -> dict[str, str]:
    """Request headers with lowercased keys (urllib stores them capitalized)."""
    return {key.lower(): value for key, value in request.header_items()}


class TestRetryLoop:
    def test_permanent_4xx_raises_immediately_no_sleeps(self, monkeypatch, sleeps):
        err = _http_error(404)
        calls = _script_open(monkeypatch, [err])
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            Fetcher().get_text(URL)
        assert exc_info.value is err
        assert sleeps == []
        assert len(calls) == 1

    @pytest.mark.parametrize("code", [400, 401, 403, 404, 410, 422])
    def test_4xx_family_fails_fast(self, monkeypatch, sleeps, code):
        calls = _script_open(monkeypatch, [_http_error(code)])
        with pytest.raises(urllib.error.HTTPError):
            Fetcher().get_bytes(URL)
        assert sleeps == []
        assert len(calls) == 1

    def test_429_honors_retry_after(self, monkeypatch, sleeps):
        calls = _script_open(monkeypatch, [_http_error(429, {"Retry-After": "3"}), _Resp(b"ok")])
        _, body = Fetcher().get_bytes(URL)
        assert body == b"ok"
        assert sleeps == [3.0]
        assert len(calls) == 2

    def test_429_retry_after_capped_at_30(self, monkeypatch, sleeps):
        _script_open(monkeypatch, [_http_error(429, {"Retry-After": "600"}), _Resp(b"ok")])
        Fetcher().get_bytes(URL)
        assert sleeps == [30.0]

    def test_429_malformed_retry_after_uses_backoff(self, monkeypatch, sleeps):
        _script_open(monkeypatch, [_http_error(429, {"Retry-After": "soon"}), _Resp(b"ok")])
        Fetcher().get_bytes(URL)
        assert sleeps == [0.5]

    def test_429_without_retry_after_uses_backoff(self, monkeypatch, sleeps):
        _script_open(monkeypatch, [_http_error(429), _Resp(b"ok")])
        Fetcher().get_bytes(URL)
        assert sleeps == [0.5]

    def test_429_exhausted_reraises_last_raw(self, monkeypatch, sleeps):
        errors = [_http_error(429), _http_error(429)]
        _script_open(monkeypatch, list(errors))
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            Fetcher(retries=1).get_bytes(URL)
        assert exc_info.value is errors[-1]
        assert sleeps == [0.5]

    def test_5xx_backoff_schedule(self, monkeypatch, sleeps):
        calls = _script_open(monkeypatch, [_http_error(500), _http_error(503), _Resp(b"ok")])
        _, body = Fetcher(retries=2).get_bytes(URL)
        assert body == b"ok"
        assert sleeps == [0.5, 1.0]
        assert len(calls) == 3

    def test_408_is_retried(self, monkeypatch, sleeps):
        _script_open(monkeypatch, [_http_error(408), _Resp(b"ok")])
        Fetcher().get_bytes(URL)
        assert sleeps == [0.5]

    def test_exhausted_5xx_reraises_last_raw_no_final_sleep(self, monkeypatch, sleeps):
        errors = [_http_error(500), _http_error(502), _http_error(503)]
        calls = _script_open(monkeypatch, list(errors))
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            Fetcher(retries=2).get_bytes(URL)
        assert exc_info.value is errors[-1]
        assert sleeps == [0.5, 1.0]
        assert len(calls) == 3

    def test_network_error_retried_then_reraised_raw(self, monkeypatch, sleeps):
        last = urllib.error.URLError("connection reset")
        _script_open(monkeypatch, [urllib.error.URLError("timeout"), last])
        with pytest.raises(urllib.error.URLError) as exc_info:
            Fetcher(retries=1).get_bytes(URL)
        assert exc_info.value is last
        assert sleeps == [0.5]

    def test_retries_zero_single_attempt(self, monkeypatch, sleeps):
        calls = _script_open(monkeypatch, [_http_error(500)])
        with pytest.raises(urllib.error.HTTPError):
            Fetcher(retries=0).get_bytes(URL)
        assert sleeps == []
        assert len(calls) == 1

    @pytest.mark.parametrize("retries", [-1, -5])
    def test_negative_retries_rejected_at_construction(self, retries):
        with pytest.raises(InvalidInputError, match="retries"):
            Fetcher(retries=retries)

    def test_negative_retries_never_reaches_the_network(self, monkeypatch):
        calls = _script_open(monkeypatch, [_Resp(b"ok")])
        with pytest.raises(InvalidInputError):
            Fetcher(retries=-1).get_bytes(URL)
        assert calls == []

    @pytest.mark.parametrize("fn", [fetch_text, fetch_bytes, fetch_bytes_meta])
    def test_module_helpers_reject_negative_retries(self, fn):
        with pytest.raises(InvalidInputError, match="retries"):
            fn(URL, retries=-1)


class TestRedirects:
    def test_final_url_after_chain(self, monkeypatch):
        script = [
            _http_error(301, {"Location": "https://example.com/moved"}),
            _http_error(302, {"location": "assets-chart.png"}),  # relative + lowercase key
            _Resp(b"data"),
        ]
        calls = _script_open(monkeypatch, script)
        final_url, body = Fetcher().get_bytes(URL)
        assert final_url == "https://example.com/assets-chart.png"
        assert body == b"data"
        assert [call[0].full_url for call in calls] == [
            URL,
            "https://example.com/moved",
            "https://example.com/assets-chart.png",
        ]

    def test_303_continues_as_get(self, monkeypatch):
        script = [_http_error(303, {"Location": "https://example.com/result"}), _Resp(b"ok")]
        calls = _script_open(monkeypatch, script)
        final_url, _ = Fetcher().get_bytes(URL)
        assert final_url == "https://example.com/result"
        assert calls[1][0].get_method() == "GET"

    def test_max_redirects_exceeded_raises_last_3xx(self, monkeypatch):
        errors = [_http_error(301, {"Location": f"https://example.com/hop{i}"}) for i in range(3)]
        calls = _script_open(monkeypatch, list(errors))
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            Fetcher(max_redirects=2).get_bytes(URL)
        assert exc_info.value is errors[-1]
        assert len(calls) == 3  # initial request + 2 followed hops

    @pytest.mark.parametrize("code", [300, 304, 305])
    def test_a_non_redirect_3xx_raises_without_a_retry(self, monkeypatch, sleeps, code):
        calls = _script_open(monkeypatch, [_http_error(code)] * 3)
        with pytest.raises(urllib.error.HTTPError):
            Fetcher(retries=2).get_text(URL)
        assert (len(calls), sleeps) == (1, [])

    def test_redirect_without_location_raises(self, monkeypatch):
        err = _http_error(301)
        _script_open(monkeypatch, [err])
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            Fetcher().get_bytes(URL)
        assert exc_info.value is err


class TestUrlEncoding:
    """URLs go out trimmed, with an IDNA host and the rest percent-encoded as UTF-8."""

    def test_non_ascii_location_is_sent_percent_encoded(self, monkeypatch):
        # http.client decodes header bytes as latin-1, so a UTF-8 Location arrives as mojibake.
        wire = "/doc/\u00fc/a b".encode().decode("latin-1")
        calls = _script_open(monkeypatch, [_http_error(302, {"Location": wire}), _Resp(b"ok")])
        final_url, _ = Fetcher().get_bytes(URL)
        assert calls[1][0].full_url == "https://example.com/doc/%C3%BC/a%20b"
        assert final_url == "https://example.com/doc/%C3%BC/a%20b"

    def test_non_ascii_url_is_sent_percent_encoded_with_escapes_kept(self, monkeypatch):
        calls = _script_open(monkeypatch, [_Resp(b"ok")])
        final_url, _ = Fetcher().get_bytes(
            "https://example.com/r\u00e9sum\u00e9%2F?q=\u00fc#\u00e9"
        )
        sent = "https://example.com/r%C3%A9sum%C3%A9%2F?q=%C3%BC#%C3%A9"
        assert (calls[0][0].full_url, final_url) == (sent, sent)

    def test_a_conditional_get_sends_a_non_ascii_url_encoded(self, monkeypatch):
        calls = _script_open(monkeypatch, [_http_error(304)])
        assert Fetcher().not_modified("https://example.com/\u00fc", etag='"v1"', last_modified=None)
        assert calls[0][0].full_url == "https://example.com/%C3%BC"

    @pytest.mark.parametrize("url", [URL + "\n", URL + " ", " " + URL])
    def test_surrounding_whitespace_is_dropped_not_encoded(self, monkeypatch, url):
        calls = _script_open(monkeypatch, [_Resp(b"ok")])
        final_url, _ = Fetcher().get_bytes(url)
        assert (calls[0][0].full_url, final_url) == (URL, URL)

    def test_a_location_that_is_not_utf8_keeps_its_bytes(self, monkeypatch):
        wire = b"/caf\xe9".decode("latin-1")
        calls = _script_open(monkeypatch, [_http_error(302, {"Location": wire}), _Resp(b"ok")])
        final_url, _ = Fetcher().get_bytes(URL)
        assert (calls[1][0].full_url, final_url) == ("https://example.com/caf%E9",) * 2

    def test_control_characters_are_sent_percent_encoded(self, monkeypatch):
        calls = _script_open(monkeypatch, [_Resp(b"ok")])
        Fetcher().get_bytes("https://example.com/a\tb\x7fc\x00d")
        assert calls[0][0].full_url == "https://example.com/a%09b%7Fc%00d"

    @pytest.mark.parametrize(
        "url",
        ["https://example.com ", "https://example.com\u00a0", "\u00a0https://example.com"],
    )
    def test_the_guard_checks_the_trimmed_url(self, monkeypatch, url):
        real = socket.getaddrinfo

        def strict(host, *args, **kwargs):
            if host != host.strip():
                raise socket.gaierror("untrimmed host")
            return real(host, *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", strict)
        calls = _script_open(monkeypatch, [_Resp(b"ok"), _http_error(304)])
        Fetcher().get_bytes(url)
        assert Fetcher().not_modified(url, etag='"v1"', last_modified=None)
        assert [c[0].full_url for c in calls] == ["https://example.com"] * 2

    def test_a_padded_location_is_trimmed(self, monkeypatch):
        script = [_http_error(302, {"Location": " /next/a b "}), _Resp(b"ok")]
        calls = _script_open(monkeypatch, script)
        Fetcher().get_bytes(URL)
        assert calls[1][0].full_url == "https://example.com/next/a%20b"

    @pytest.mark.parametrize(
        ("url", "sent"),
        [
            ("https://b\u00fccher.example/\u00fc", "https://xn--bcher-kva.example/%C3%BC"),
            ("https://B\u00dcCHER.example:8443/", "https://xn--bcher-kva.example:8443/"),
            ("https://\u4f8b\u3048.test/ok", "https://xn--r8jz45g.test/ok"),
            ("https://B\u00fccher.EXAMPLE/", "https://xn--bcher-kva.example/"),
            ("https://\U0001f4a9.example/", "https://xn--ls8h.example/"),
        ],
    )
    def test_a_non_ascii_host_is_sent_idna_encoded(self, monkeypatch, url, sent):
        calls = _script_open(monkeypatch, [_Resp(b"ok")])
        final_url, _ = Fetcher().get_bytes(url)
        assert (calls[0][0].full_url, final_url) == (sent, sent)

    @pytest.mark.parametrize(
        "host",
        [
            "stra\u00dfe.de",  # a browser keeps the sharp s; the codec sends strasse.de
            "fa\u00df.de",
            "\u03c3\u03bf\u03c2.example",  # final sigma
            "a\u200db.example",  # zero-width joiner
            "\u2488example.com",  # one label that NFKC turns into two
            "a\u3164b.example",  # Hangul filler
            "a\u1dc0b.example",  # a mark newer than Unicode 3.2
            "a\u1806b.example",  # Mongolian soft hyphen: the codec drops it
            "\uab70.example",  # Cherokee small letter: the codec keeps it, a browser maps it
            "\u1d2c.example",
            "\u023a.example",
        ],
    )
    def test_a_host_a_browser_could_send_elsewhere_is_refused(self, monkeypatch, host):
        calls = _script_open(monkeypatch, [])
        with pytest.raises(InvalidInputError, match="browser"):
            Fetcher().get_bytes(f"https://{host}/a")
        assert calls == []

    @pytest.mark.parametrize(
        "host",
        [
            "good.example\uff0f.evil.test",  # fullwidth solidus encodes to "/"
            "trusted.example\uff20internal.test",  # fullwidth "@"
            "a\u2047b.example",  # "??"
            "127.0.0.1\uff1a8080",  # fullwidth colon
            "[\uff1a\uff1a1]",
            "a\u3000b.example",  # ideographic space
            "a\u00a0b.example",
        ],
    )
    def test_a_host_that_encodes_to_a_delimiter_or_space_is_refused(self, monkeypatch, host):
        calls = _script_open(monkeypatch, [])
        with pytest.raises(InvalidInputError, match="DNS name"):
            Fetcher().get_bytes(f"https://{host}/a")
        assert calls == []

    def test_non_ascii_outside_the_host_is_not_held_to_host_rules(self, monkeypatch):
        calls = _script_open(monkeypatch, [_Resp(b"ok")])
        Fetcher().get_bytes("https://example.com/stra\u00dfe?q=\u03c3\u03bf\u03c2")
        assert calls[0][0].full_url == "https://example.com/stra%C3%9Fe?q=%CF%83%CE%BF%CF%82"

    def test_a_lone_surrogate_raises_invalid_input_before_any_request(self, monkeypatch):
        calls = _script_open(monkeypatch, [])
        with pytest.raises(InvalidInputError):
            Fetcher().get_bytes("https://example.com/a\ud800")
        assert calls == []

    @pytest.mark.parametrize(
        "url",
        [
            "https://u\ud800@example.com/a",  # surrogate in the userinfo
            "https://u\x00@example.com/a",  # control character in the userinfo
            "https://exa\tmple.com/a",  # tab in an ASCII host
            "https://exa mple.com/a",
            "https://example.com/a?q=\ud800",
            "https://example.com/a#\ud800",
        ],
    )
    def test_an_unsendable_character_raises_invalid_input_before_any_request(
        self, monkeypatch, url
    ):
        calls = _script_open(monkeypatch, [])
        with pytest.raises(InvalidInputError):
            Fetcher().get_bytes(url)
        assert calls == []

    @pytest.mark.parametrize(
        ("url", "sent"),
        [
            ("https://ä_x.example./", "https://xn--_x-uia.example./"),
            ("https://Ä.Example/", "https://xn--4ca.example/"),
        ],
    )
    def test_the_dns_name_check_accepts_underscores_trailing_dots_and_case(
        self, monkeypatch, url, sent
    ):
        calls = _script_open(monkeypatch, [_Resp(b"ok")])
        Fetcher().get_bytes(url)
        assert calls[0][0].full_url == sent

    def test_a_location_naming_such_a_host_is_refused_not_followed(self, monkeypatch):
        wire = "https://fa\u00df.de/x".encode().decode("latin-1")
        calls = _script_open(monkeypatch, [_http_error(302, {"Location": wire})])
        with pytest.raises(InvalidInputError, match="browser"):
            Fetcher().get_bytes(URL)
        assert len(calls) == 1

    def test_a_non_ascii_host_in_a_location_is_sent_idna_encoded(self, monkeypatch):
        wire = "https://\u4f8b\u3048.test/ok".encode().decode("latin-1")
        calls = _script_open(monkeypatch, [_http_error(302, {"Location": wire}), _Resp(b"ok")])
        Fetcher().get_bytes(URL)
        assert calls[1][0].full_url == "https://xn--r8jz45g.test/ok"

    @pytest.mark.parametrize(
        "url",
        [
            "https://example.com:99999/a",
            "https://example.com:abc/a",
            "https://b\u00fc..example/a",
            "https://caf%E9.example/a",
        ],
    )
    def test_an_unsendable_host_or_port_raises_before_any_request(self, monkeypatch, url):
        calls = _script_open(monkeypatch, [])
        with pytest.raises(InvalidInputError):
            Fetcher().get_bytes(url)
        assert calls == []

    @pytest.mark.parametrize(
        "location",
        [
            "//[bad/x",
            "https://example.com:99999/x",
            "https://example.com:abc/x",
            b"https://caf\xe9.example/x".decode("latin-1"),
        ],
    )
    def test_an_unreadable_location_raises_invalid_input(self, monkeypatch, location):
        _script_open(monkeypatch, [_http_error(302, {"Location": location})])
        with pytest.raises(InvalidInputError, match="Location"):
            Fetcher().get_bytes(URL)

    def test_an_unreadable_location_is_quoted_short(self, monkeypatch):
        _script_open(monkeypatch, [_http_error(302, {"Location": "//[" + "a" * 10_000})])
        with pytest.raises(InvalidInputError) as exc_info:
            Fetcher().get_bytes(URL)
        assert len(str(exc_info.value)) < 300


class TestSsrfGuard:
    def test_initial_private_url_blocked_before_any_request(self, monkeypatch):
        calls = _script_open(monkeypatch, [])
        with pytest.raises(InvalidInputError):
            Fetcher().get_text("https://internal.example/status")
        assert calls == []

    def test_redirect_to_private_host_blocked(self, monkeypatch):
        script = [_http_error(302, {"Location": "https://internal.example/latest"})]
        calls = _script_open(monkeypatch, script)
        with pytest.raises(InvalidInputError):
            Fetcher().get_bytes(URL)
        assert len(calls) == 1  # the private hop is never fetched

    def test_require_public_false_skips_guard(self, monkeypatch):
        calls = _script_open(monkeypatch, [_Resp(b"ok")])
        _, body = Fetcher(require_public=False).get_bytes("https://internal.example/status")
        assert body == b"ok"
        assert len(calls) == 1


class TestTextDecoding:
    def test_encoding_kwarg_wins_over_charset_header(self, monkeypatch):
        body = "café".encode("latin-1")
        _script_open(monkeypatch, [_Resp(body, {"Content-Type": "text/html; charset=utf-8"})])
        _, text = Fetcher().get_text(URL, encoding="latin-1")
        assert text == "café"

    def test_charset_header_used_when_no_kwarg(self, monkeypatch):
        body = "café".encode("latin-1")
        _script_open(monkeypatch, [_Resp(body, {"Content-Type": "text/html; charset=latin-1"})])
        _, text = Fetcher().get_text(URL)
        assert text == "café"

    def test_utf8_default_with_replacement_never_raises(self, monkeypatch):
        _script_open(monkeypatch, [_Resp(b"ok \xff")])
        _, text = Fetcher().get_text(URL)
        assert text == "ok �"

    @pytest.mark.parametrize("charset", ["utf8mb4", "binary", "base64"])
    def test_charset_without_a_text_codec_decodes_as_utf8(self, monkeypatch, charset):
        body = "café".encode() + b"\xff"
        _script_open(monkeypatch, [_Resp(body, {"Content-Type": f"text/html; charset={charset}"})])
        _, text = Fetcher().get_text(URL)
        assert text == "café\ufffd"

    def test_unknown_encoding_kwarg_raises(self, monkeypatch):
        _script_open(monkeypatch, [_Resp(b"ok")])
        with pytest.raises(LookupError):
            Fetcher().get_text(URL, encoding="utf8mb4")


class TestContentEncoding:
    def test_gzip_body_decoded(self, monkeypatch):
        _script_open(monkeypatch, [_Resp(gzip.compress(b"payload"), {"Content-Encoding": "gzip"})])
        _, raw = Fetcher().get_bytes(URL)
        assert raw == b"payload"

    def test_deflate_zlib_body_decoded(self, monkeypatch):
        _script_open(
            monkeypatch, [_Resp(zlib.compress(b"payload"), {"Content-Encoding": "deflate"})]
        )
        _, raw = Fetcher().get_bytes(URL)
        assert raw == b"payload"

    def test_deflate_reads_one_stream_and_ignores_what_follows(self):
        headers = _headers({"Content-Encoding": "deflate"})
        assert decode_body(zlib.compress(b"hello") + b"junk", headers, None, URL) == b"hello"
        two = zlib.compress(b"first") + zlib.compress(b"second")
        assert decode_body(two, headers, None, URL) == b"first"

    def test_raw_deflate_fallback(self, monkeypatch):
        compressor = zlib.compressobj(wbits=-15)
        body = compressor.compress(b"payload") + compressor.flush()
        _script_open(monkeypatch, [_Resp(body, {"Content-Encoding": "deflate"})])
        _, raw = Fetcher().get_bytes(URL)
        assert raw == b"payload"

    def test_no_accept_encoding_in_default_headers(self, monkeypatch):
        calls = _script_open(monkeypatch, [_Resp(b"ok")])
        Fetcher().get_bytes(URL)
        assert "accept-encoding" not in _sent_headers(calls[0][0])

    def test_multi_member_gzip_decoded(self, monkeypatch):
        body = gzip.compress(b"part1-") + gzip.compress(b"part2")
        _script_open(monkeypatch, [_Resp(body, {"Content-Encoding": "gzip"})])
        _, raw = Fetcher().get_bytes(URL)
        assert raw == b"part1-part2"

    @pytest.mark.parametrize("trailer", [b"\x00" * 8, b"\x00"])
    def test_nul_padded_gzip_decoded(self, monkeypatch, trailer):
        # gzip.decompress lstrips NUL padding between members; so must we.
        _script_open(
            monkeypatch,
            [_Resp(gzip.compress(b"payload") + trailer, {"Content-Encoding": "gzip"})],
        )
        _, raw = Fetcher().get_bytes(URL)
        assert raw == b"payload"

    @pytest.mark.parametrize("padding", [b"", b"\x00"], ids=["bare", "nul-padded"])
    def test_many_empty_gzip_members_are_each_fed_little(self, monkeypatch, padding):
        member = gzip.compress(b"", mtime=0) + padding
        count = 2 * 1024 * 1024 // len(member)
        body = member * count + gzip.compress(b"tail", mtime=0)
        fed = _fed_per_member(monkeypatch)
        _script_open(monkeypatch, [_Resp(body, {"Content-Encoding": "gzip"})])
        _, raw = Fetcher().get_bytes(URL)
        assert raw == b"tail"
        members = [slices for slices in fed if slices]
        assert len(members) == count + 1
        assert sum(map(sum, members)) <= 2 * len(body) + 256 * len(members)

    @pytest.mark.parametrize("padding", [b"", b"\x00"], ids=["bare", "nul-padded"])
    def test_each_member_is_fed_from_its_own_offset(self, monkeypatch, padding):
        rng = random.Random(0)
        first, second = rng.randbytes(200_000), rng.randbytes(200_000)
        body = gzip.compress(first, mtime=0) + padding + gzip.compress(second, mtime=0)
        fed = _fed_per_member(monkeypatch)
        _script_open(monkeypatch, [_Resp(body, {"Content-Encoding": "gzip"})])
        _, raw = Fetcher().get_bytes(URL)
        assert raw == first + second
        assert len([member for member in fed if member]) >= 2
        assert sum(map(sum, fed)) <= len(body) + 64 * 1024

    def test_one_large_member_is_fed_in_slices_that_reach_64_kib(self, monkeypatch):
        body = gzip.compress(random.Random(0).randbytes(200_000), mtime=0)
        fed = _fed_per_member(monkeypatch)
        decode_body(body, _headers({"Content-Encoding": "gzip"}), None, URL)
        (slices,) = fed
        assert max(slices) == 64 * 1024

    @pytest.mark.parametrize(
        "body, encoding",
        [
            (b"not gzip at all", "gzip"),  # was gzip.BadGzipFile
            (gzip.compress(b"payload" * 100)[:20], "gzip"),  # was EOFError
            (b"\x00\x01\x02garbage", "deflate"),  # was zlib.error
        ],
    )
    def test_undecodable_body_raises_client_error(self, monkeypatch, body, encoding):
        _script_open(monkeypatch, [_Resp(body, {"Content-Encoding": encoding})])
        with pytest.raises(ClientError) as exc_info:
            Fetcher().get_bytes(URL)
        assert exc_info.value.context["url"] == URL

    def test_corrupt_gzip_payload_raises_client_error(self, monkeypatch):
        # Corruption in the deflate payload, not the header — the gzip branch's
        # own zlib.error, which a deflate-only guard would miss.
        good = gzip.compress(bytes(range(256)) * 40)
        mid = len(good) // 2
        body = good[:mid] + bytes([good[mid] ^ 0xFF]) + good[mid + 1 :]
        _script_open(monkeypatch, [_Resp(body, {"Content-Encoding": "gzip"})])
        with pytest.raises(ClientError):
            Fetcher().get_bytes(URL)

    def test_decode_failure_is_not_retried(self, monkeypatch):
        calls = _script_open(
            monkeypatch,
            [_Resp(b"garbage", {"Content-Encoding": "deflate"}), _Resp(b"ok")],
        )
        with pytest.raises(ClientError):
            Fetcher().get_bytes(URL)
        assert len(calls) == 1  # decode runs outside the retry loop, deliberately


class TestMaxBytes:
    def test_overrun_raises_client_error_with_context(self, monkeypatch):
        _script_open(monkeypatch, [_Resp(b"x" * 11)])
        with pytest.raises(ClientError) as exc_info:
            Fetcher(max_bytes=10).get_bytes(URL)
        assert exc_info.value.context == {"url": URL, "max_bytes": 10}

    def test_body_at_limit_passes(self, monkeypatch):
        _script_open(monkeypatch, [_Resp(b"x" * 10)])
        _, raw = Fetcher(max_bytes=10).get_bytes(URL)
        assert raw == b"x" * 10

    def test_default_is_unlimited(self, monkeypatch):
        _script_open(monkeypatch, [_Resp(b"x" * 4096)])
        _, raw = Fetcher().get_bytes(URL)
        assert len(raw) == 4096

    @pytest.mark.parametrize(
        "encoding, compress",
        [
            ("gzip", gzip.compress),
            ("deflate", zlib.compress),
            ("deflate", _raw_deflate),  # the except-zlib.error fallback path
        ],
    )
    def test_decompression_bomb_over_cap_raises(self, monkeypatch, encoding, compress):
        body = compress(b"\0" * (2 * 1024 * 1024))
        cap = 64 * 1024
        assert len(body) < cap, "wire body must fit under the cap or this proves nothing"
        inflated: list[int] = []
        real = zlib.decompressobj

        class Spy:
            def __init__(self, *args, **kwargs):
                self._inner = real(*args, **kwargs)

            def decompress(self, data, max_length=0):
                out = self._inner.decompress(data, max_length)
                inflated.append(len(out))
                return out

            def __getattr__(self, name):
                return getattr(self._inner, name)

        monkeypatch.setattr(zlib, "decompressobj", Spy)
        _script_open(monkeypatch, [_Resp(body, {"Content-Encoding": encoding})])
        with pytest.raises(ClientError) as exc_info:
            Fetcher(max_bytes=cap).get_bytes(URL)
        assert exc_info.value.context == {"url": URL, "max_bytes": cap}
        assert inflated and sum(inflated) <= cap + 1

    def test_decoded_body_at_cap_passes(self, monkeypatch):
        payload = b"\0" * 1000
        _script_open(monkeypatch, [_Resp(gzip.compress(payload), {"Content-Encoding": "gzip"})])
        _, raw = Fetcher(max_bytes=1000).get_bytes(URL)
        assert raw == payload

    def test_max_bytes_none_still_decodes_compressed_body(self, monkeypatch):
        payload = b"\0" * (1024 * 1024)
        _script_open(monkeypatch, [_Resp(gzip.compress(payload), {"Content-Encoding": "gzip"})])
        _, raw = Fetcher().get_bytes(URL)
        assert raw == payload

    @pytest.mark.parametrize("max_bytes", [sys.maxsize, 2**63, 2**64])
    def test_max_bytes_past_the_platform_word_still_decodes(self, max_bytes):
        headers = _headers({"Content-Encoding": "gzip"})
        assert decode_body(gzip.compress(b"payload"), headers, max_bytes, URL) == b"payload"

    def test_incomplete_read_raises_client_error(self, monkeypatch):
        class _Truncated(_Resp):
            def read(self, amt: int | None = None) -> bytes:
                raise http.client.IncompleteRead(b"abc", 99996)

        _script_open(monkeypatch, [_Truncated()])
        with pytest.raises(ClientError) as exc_info:
            Fetcher().get_bytes(URL)
        assert exc_info.value.context == {"url": URL, "read": 3}

    def test_short_read_under_cap_is_not_an_error(self, monkeypatch):
        _script_open(monkeypatch, [_Resp(b"short")])
        _, raw = Fetcher(max_bytes=10_000).get_bytes(URL)
        assert raw == b"short"


class TestValidators:
    def test_get_bytes_meta_returns_validators(self, monkeypatch):
        stamp = "Mon, 01 Jan 2024 00:00:00 GMT"
        _script_open(monkeypatch, [_Resp(b"data", {"ETag": '"abc"', "Last-Modified": stamp})])
        final_url, raw, validators = Fetcher().get_bytes_meta(URL)
        assert final_url == URL
        assert raw == b"data"
        assert validators == {"etag": '"abc"', "last_modified": stamp}

    def test_get_bytes_meta_absent_validators_are_none(self, monkeypatch):
        _script_open(monkeypatch, [_Resp(b"data")])
        _, _, validators = Fetcher().get_bytes_meta(URL)
        assert validators == {"etag": None, "last_modified": None}


class TestBody:
    def test_get_body_keeps_bytes_charset_and_validators(self, monkeypatch):
        stamp = "Mon, 01 Jan 2024 00:00:00 GMT"
        raw = "caf\u00e9".encode("latin-1")
        headers = {
            "Content-Type": "text/html; charset=ISO-8859-1",
            "ETag": '"e"',
            "Last-Modified": stamp,
        }
        _script_open(monkeypatch, [_Resp(raw, headers)])
        body = Fetcher().get_body(URL)
        assert (body.final_url, body.data, body.charset) == (URL, raw, "iso-8859-1")
        assert body.validators == {"etag": '"e"', "last_modified": stamp}
        assert body.text() == "caf\u00e9"
        assert body.text("utf-8") == "caf\ufffd"

    def test_body_text_decodes_as_get_text_does(self, monkeypatch):
        raw = b"\xe2\x9c\x93 ok \xff"
        _script_open(monkeypatch, [_Resp(raw), _Resp(raw)])
        assert Fetcher().get_body(URL).text() == Fetcher().get_text(URL)[1]


_FORM_TYPE = "application/x-www-form-urlencoded; charset=UTF-8"


class TestPostForm:
    def test_posts_the_fields_urlencoded_and_returns_a_body(self, monkeypatch):
        resp = _Resp(b"ok", {"Content-Type": "text/html; charset=utf-8", "ETag": '"e"'})
        calls = _script_open(monkeypatch, [resp])
        body = Fetcher().post_form(URL, {"q": "café pumps", "page": "2"})
        request, timeout_s = calls[0]
        assert request.get_method() == "POST"
        assert request.data == b"q=caf%C3%A9+pumps&page=2"
        assert _sent_headers(request)["content-type"] == _FORM_TYPE
        assert timeout_s == 30.0
        assert (body.final_url, body.data, body.charset) == (URL, b"ok", "utf-8")
        assert body.validators == {"etag": '"e"', "last_modified": None}
        assert resp.closed

    def test_sends_the_fetchers_user_agent_and_headers(self, monkeypatch):
        calls = _script_open(monkeypatch, [_Resp(b"ok")])
        Fetcher(user_agent="kwarg-agent/1.0", headers={"X-Custom": "1"}).post_form(URL, {"a": "1"})
        sent = _sent_headers(calls[0][0])
        assert (sent["user-agent"], sent["x-custom"]) == ("kwarg-agent/1.0", "1")

    @pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
    def test_never_follows_a_redirect(self, monkeypatch, code):
        err = _http_error(code, {"Location": "https://example.com/next"})
        calls = _script_open(monkeypatch, [err])
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            Fetcher().post_form(URL, {"a": "1"})
        assert exc_info.value is err
        assert len(calls) == 1

    def test_a_retry_resends_the_form(self, monkeypatch, sleeps):
        calls = _script_open(monkeypatch, [_http_error(503), _Resp(b"ok")])
        Fetcher().post_form(URL, {"a": "1"})
        assert [(c[0].get_method(), c[0].data) for c in calls] == [("POST", b"a=1")] * 2
        assert sleeps == [0.5]

    @pytest.mark.parametrize("code", [300, 304, 305])
    def test_a_non_redirect_3xx_raises_without_resending(self, monkeypatch, sleeps, code):
        calls = _script_open(monkeypatch, [_http_error(code)] * 3)
        with pytest.raises(urllib.error.HTTPError):
            Fetcher(retries=2).post_form(URL, {"a": "1"})
        assert (len(calls), sleeps) == (1, [])

    def test_permanent_4xx_fails_fast(self, monkeypatch, sleeps):
        calls = _script_open(monkeypatch, [_http_error(422)])
        with pytest.raises(urllib.error.HTTPError):
            Fetcher().post_form(URL, {"a": "1"})
        assert (len(calls), sleeps) == (1, [])

    def test_max_bytes_caps_the_response(self, monkeypatch):
        _script_open(monkeypatch, [_Resp(b"x" * 11)])
        with pytest.raises(ClientError) as exc_info:
            Fetcher(max_bytes=10).post_form(URL, {"a": "1"})
        assert exc_info.value.context == {"url": URL, "max_bytes": 10}

    def test_ssrf_guard_blocks_a_private_url_before_any_request(self, monkeypatch):
        calls = _script_open(monkeypatch, [])
        with pytest.raises(InvalidInputError):
            Fetcher().post_form("https://internal.example/search", {"a": "1"})
        assert calls == []

    def test_throttle_acquired_before_every_attempt(self, monkeypatch, sleeps):
        throttle = _CountingThrottle()
        _script_open(monkeypatch, [_http_error(500), _Resp(b"ok")])
        Fetcher(throttle=throttle).post_form(URL, {"a": "1"})
        assert throttle.acquired == 2

    def test_a_later_get_on_the_same_fetcher_is_a_plain_get(self, monkeypatch):
        calls = _script_open(monkeypatch, [_Resp(b"ok"), _Resp(b"ok")])
        fetcher = Fetcher()
        fetcher.post_form(URL, {"a": "1"})
        fetcher.get_bytes(URL)
        assert (calls[1][0].get_method(), calls[1][0].data) == ("GET", None)
        assert "content-type" not in _sent_headers(calls[1][0])

    def test_module_post_form_passes_timeout_and_retries(self, monkeypatch, sleeps):
        from pw_core.fetch import post_form

        calls = _script_open(monkeypatch, [_http_error(503)])
        with pytest.raises(urllib.error.HTTPError):
            post_form(URL, {"a": "1"}, timeout_s=5.0, retries=0)
        assert (len(calls), calls[0][1], sleeps) == (1, 5.0, [])

    def test_an_open_override_still_sees_every_request(self, monkeypatch):
        calls = _script_open(monkeypatch, [_Resp(b"ok")])

        class _Poster(Fetcher):
            def _open(self, request, timeout_s):
                request.data = b"a=1"
                return super()._open(request, timeout_s)

        assert _Poster(max_redirects=0).get_text(URL) == (URL, "ok")
        assert (calls[0][0].get_method(), calls[0][0].data) == ("POST", b"a=1")


class TestNotModified:
    def test_definitive_304_true_and_sends_etag(self, monkeypatch):
        calls = _script_open(monkeypatch, [_http_error(304)])
        assert Fetcher().not_modified(URL, etag='"abc"', last_modified=None) is True
        assert _sent_headers(calls[0][0])["if-none-match"] == '"abc"'

    def test_sends_if_modified_since(self, monkeypatch):
        calls = _script_open(monkeypatch, [_http_error(304)])
        stamp = "Mon, 01 Jan 2024 00:00:00 GMT"
        assert Fetcher().not_modified(URL, etag=None, last_modified=stamp) is True
        assert _sent_headers(calls[0][0])["if-modified-since"] == stamp

    def test_200_false(self, monkeypatch):
        _script_open(monkeypatch, [_Resp(b"changed")])
        assert Fetcher().not_modified(URL, etag='"abc"', last_modified=None) is False

    def test_200_with_the_same_strong_etag_true_and_closed(self, monkeypatch):
        resp = _Resp(b"unchanged", {"ETag": '"abc"'})
        _script_open(monkeypatch, [resp])
        assert Fetcher().not_modified(URL, etag='"abc"', last_modified=None) is True
        assert resp.closed

    @pytest.mark.parametrize("status", [202, 203, 204, 206])
    def test_other_2xx_with_the_same_strong_etag_false(self, monkeypatch, status):
        resp = _Resp(b"", {"ETag": '"abc"'}, status=status)
        _script_open(monkeypatch, [resp])
        assert Fetcher().not_modified(URL, etag='"abc"', last_modified=None) is False
        assert resp.closed

    def test_require_304_ignores_a_strong_etag_match(self, monkeypatch):
        resp = _Resp(b"unchanged", {"ETag": '"abc"'})
        _script_open(monkeypatch, [resp, _http_error(304)])
        fetcher = Fetcher()
        probe = {"etag": '"abc"', "last_modified": None, "require_304": True}
        assert fetcher.not_modified(URL, **probe) is False
        assert resp.closed
        assert fetcher.not_modified(URL, **probe) is True

    @pytest.mark.parametrize(
        ("sent", "served"),
        [
            ('W/"abc"', 'W/"abc"'),
            ('"abc"', 'W/"abc"'),
            ('"abc"', '"abd"'),
            (None, '"abc"'),
            ("", ""),
        ],
        ids=["weak-both", "weak-served", "different", "none-sent", "empty"],
    )
    def test_200_without_a_strong_etag_match_false(self, monkeypatch, sent, served):
        stamp = "Mon, 01 Jan 2024 00:00:00 GMT"
        resp = _Resp(b"body", {"ETag": served, "Last-Modified": stamp})
        _script_open(monkeypatch, [resp])
        assert Fetcher().not_modified(URL, etag=sent, last_modified=stamp) is False
        assert resp.closed

    @pytest.mark.parametrize(
        "item", [urllib.error.URLError("boom"), _http_error(500), _http_error(404)]
    )
    def test_error_false_never_raises(self, monkeypatch, item):
        _script_open(monkeypatch, [item])
        assert Fetcher().not_modified(URL, etag='"abc"', last_modified=None) is False

    def test_no_validators_no_request(self, monkeypatch):
        calls = _script_open(monkeypatch, [])
        assert Fetcher().not_modified(URL, etag=None, last_modified=None) is False
        assert calls == []


class _CountingThrottle:
    def __init__(self) -> None:
        self.acquired = 0

    def acquire(self) -> float:
        self.acquired += 1
        return 0.0


class TestThrottle:
    def test_acquired_before_every_request_including_retries_and_hops(self, monkeypatch, sleeps):
        throttle = _CountingThrottle()
        script = [
            _http_error(500),
            _http_error(301, {"Location": "https://example.com/moved"}),
            _Resp(b"ok"),
        ]
        calls = _script_open(monkeypatch, script)
        Fetcher(throttle=throttle, retries=1).get_bytes(URL)
        assert throttle.acquired == 3
        assert len(calls) == 3

    def test_not_modified_acquires(self, monkeypatch):
        throttle = _CountingThrottle()
        _script_open(monkeypatch, [_http_error(304)])
        Fetcher(throttle=throttle).not_modified(URL, etag='"x"', last_modified=None)
        assert throttle.acquired == 1


class TestUserAgent:
    def test_kwarg_beats_env(self, monkeypatch):
        monkeypatch.setenv("PW_FETCH_UA", "env-agent/2.0")
        calls = _script_open(monkeypatch, [_Resp(b"ok")])
        Fetcher(user_agent="kwarg-agent/1.0").get_bytes(URL)
        assert _sent_headers(calls[0][0])["user-agent"] == "kwarg-agent/1.0"

    def test_env_beats_default(self, monkeypatch):
        monkeypatch.setenv("PW_FETCH_UA", "env-agent/2.0")
        calls = _script_open(monkeypatch, [_Resp(b"ok")])
        Fetcher().get_bytes(URL)
        assert _sent_headers(calls[0][0])["user-agent"] == "env-agent/2.0"

    def test_default_identifies_pf_core(self, monkeypatch):
        monkeypatch.delenv("PW_FETCH_UA", raising=False)
        calls = _script_open(monkeypatch, [_Resp(b"ok")])
        Fetcher().get_bytes(URL)
        user_agent = _sent_headers(calls[0][0])["user-agent"]
        assert user_agent.startswith("pw-core-fetch/")
        assert "+https://github.com/phierceweb/pw-core" in user_agent


class TestHeaders:
    def test_defaults_sent(self, monkeypatch):
        calls = _script_open(monkeypatch, [_Resp(b"ok")])
        Fetcher().get_bytes(URL)
        sent = _sent_headers(calls[0][0])
        assert sent["accept"] == "*/*"
        assert sent["accept-language"] == "en-US,en;q=0.9"

    def test_headers_kwarg_merges_over_defaults(self, monkeypatch):
        calls = _script_open(monkeypatch, [_Resp(b"ok")])
        Fetcher(headers={"Accept": "text/html", "X-Custom": "1"}).get_bytes(URL)
        sent = _sent_headers(calls[0][0])
        assert sent["accept"] == "text/html"
        assert sent["x-custom"] == "1"
        assert "user-agent" in sent

    def test_default_timeouts_passed_to_open(self, monkeypatch):
        calls = _script_open(monkeypatch, [_Resp(b"a"), _Resp(b"b")])
        Fetcher().get_text(URL)
        Fetcher().get_bytes(URL)
        assert calls[0][1] == 30.0
        assert calls[1][1] == 180.0


class TestBrowserHeaders:
    def test_fresh_dict_each_call(self):
        first = browser_headers()
        first["X-Mutated"] = "1"
        assert "X-Mutated" not in browser_headers()

    def test_fingerprint_keys(self):
        headers = browser_headers()
        for key in ("Sec-Fetch-Dest", "Sec-Fetch-Mode", "Sec-Fetch-Site", "Sec-Fetch-User"):
            assert key in headers
        assert headers["Upgrade-Insecure-Requests"] == "1"
        assert "Chrome/120.0.0.0" in headers["User-Agent"]

    def test_accept_encoding_gzip_deflate_never_br(self):
        assert browser_headers()["Accept-Encoding"] == "gzip, deflate"


class TestModuleFunctions:
    def test_fetch_text(self, monkeypatch):
        _script_open(monkeypatch, [_Resp(b"body")])
        assert fetch_text(URL) == (URL, "body")

    def test_fetch_bytes_passes_retries(self, monkeypatch, sleeps):
        calls = _script_open(monkeypatch, [_http_error(500)])
        with pytest.raises(urllib.error.HTTPError):
            fetch_bytes(URL, retries=0)
        assert sleeps == []
        assert len(calls) == 1

    def test_fetch_bytes_meta(self, monkeypatch):
        _script_open(monkeypatch, [_Resp(b"d", {"ETag": '"e"'})])
        _, raw, validators = fetch_bytes_meta(URL)
        assert raw == b"d"
        assert validators["etag"] == '"e"'

    def test_not_modified(self, monkeypatch):
        _script_open(monkeypatch, [_http_error(304)])
        assert not_modified(URL, etag='"e"', last_modified=None) is True

    def test_not_modified_passes_require_304(self, monkeypatch):
        _script_open(monkeypatch, [_Resp(b"d", {"ETag": '"e"'}), _Resp(b"d", {"ETag": '"e"'})])
        assert not_modified(URL, etag='"e"', last_modified=None) is True
        assert not_modified(URL, etag='"e"', last_modified=None, require_304=True) is False


class TestTlsVerification:
    """`URL_CHECK_VERIFY_TLS` reaches every Fetcher in the process, not just the
    `[http]` URL-inspection helpers its name implies — so the base-install
    download path needs its own knob and its own coverage."""

    def _verify_mode(self, fetcher: Fetcher):
        handler = next(h for h in fetcher._opener.handlers if hasattr(h, "_context"))
        return handler._context.verify_mode

    def test_verifies_by_default(self):
        assert self._verify_mode(Fetcher()) == ssl.CERT_REQUIRED

    def test_kwarg_disables_for_one_fetcher_only(self):
        assert self._verify_mode(Fetcher(verify_tls=False)) == ssl.CERT_NONE
        assert self._verify_mode(Fetcher()) == ssl.CERT_REQUIRED

    @pytest.mark.parametrize("var", ["PW_VERIFY_TLS", "URL_CHECK_VERIFY_TLS"])
    def test_env_disables(self, monkeypatch, var):
        monkeypatch.setenv(var, "0")
        assert self._verify_mode(Fetcher()) == ssl.CERT_NONE

    def test_kwarg_beats_env(self, monkeypatch):
        monkeypatch.setenv("PW_VERIFY_TLS", "0")
        assert self._verify_mode(Fetcher(verify_tls=True)) == ssl.CERT_REQUIRED

    def test_new_name_beats_legacy(self, monkeypatch):
        monkeypatch.setenv("URL_CHECK_VERIFY_TLS", "0")
        monkeypatch.setenv("PW_VERIFY_TLS", "1")
        assert self._verify_mode(Fetcher()) == ssl.CERT_REQUIRED

    @pytest.mark.parametrize("var", ["PW_VERIFY_TLS", "URL_CHECK_VERIFY_TLS"])
    def test_unrecognized_value_fails_safe(self, monkeypatch, var):
        monkeypatch.setenv(var, "maybe")
        assert self._verify_mode(Fetcher()) == ssl.CERT_REQUIRED


class TestRedirectsOverTheWire:
    """Through urllib's real handler chain, not the patched ``_open``."""

    @pytest.fixture
    def server(self, tmp_path, monkeypatch):
        import http.server
        import threading

        monkeypatch.setattr(socket, "getaddrinfo", _REAL_GETADDRINFO)
        secret = tmp_path / "secret.txt"
        secret.write_text("LOCAL-FILE-CONTENTS")
        locations = {
            "/bad-host": "//[：：1]/",
            "/bad-ipv6": "//[abc]/",
            "/file": secret.as_uri(),
        }

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", locations[self.path])
                self.end_headers()

            def send_header(self, key, value):
                if key == "Location":  # raw UTF-8, as a real server sends it
                    self._headers_buffer.append(f"{key}: ".encode() + value.encode() + b"\r\n")
                    return
                super().send_header(key, value)

            def log_message(self, *args):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{srv.server_port}"
        srv.shutdown()

    @pytest.mark.parametrize("path", ["/bad-host", "/bad-ipv6"])
    def test_an_unreadable_location_raises_invalid_input(self, server, path):
        with pytest.raises(InvalidInputError, match="Location"):
            Fetcher(require_public=False, retries=0).get_bytes(server + path)

    def test_a_redirect_to_a_non_http_url_is_refused(self, server):
        with pytest.raises(InvalidInputError, match="non-HTTP"):
            Fetcher(require_public=False, retries=0).get_text(server + "/file")


class TestBodyRead:
    """The body is read in bounded slices, so the cap itself is never handed to ``read()``."""

    @staticmethod
    def _buffered(body: bytes) -> _Resp:
        resp = _Resp(body)
        resp.read = io.BufferedReader(io.BytesIO(body)).read  # refuses amt >= sys.maxsize
        return resp

    def test_a_cap_at_sys_maxsize_reads_the_body(self, monkeypatch):
        _script_open(monkeypatch, [self._buffered(b"ok")])
        _, raw = Fetcher(max_bytes=sys.maxsize).get_bytes(URL)
        assert raw == b"ok"

    def test_a_cap_below_the_body_still_raises(self, monkeypatch):
        _script_open(monkeypatch, [self._buffered(b"x" * 20)])
        with pytest.raises(ClientError, match="exceeded max_bytes"):
            Fetcher(max_bytes=10).get_bytes(URL)

    def test_the_body_is_read_in_bounded_slices(self, monkeypatch):
        body = b"x" * (3 * 1024 * 1024)
        resp = _Resp(body)
        real_read, sizes = resp.read, []

        def spy(amt=None):
            sizes.append(amt)
            return real_read(amt)

        resp.read = spy
        _script_open(monkeypatch, [resp])
        _, raw = Fetcher(max_bytes=10 * 1024 * 1024).get_bytes(URL)
        assert raw == body
        assert max(sizes) <= 1024 * 1024


class TestEncodeHost:
    def test_is_part_of_the_public_surface(self):
        import pw_core.fetch as fetch

        assert "encode_host" in fetch.__all__

    @pytest.mark.parametrize(
        ("host", "sent"),
        [("bücher.example", "xn--bcher-kva.example"), ("EXAMPLE.com", "example.com")],
    )
    def test_encodes_a_host_as_the_fetcher_sends_it(self, host, sent):
        from pw_core.fetch import encode_host

        assert encode_host(host) == sent

    def test_refuses_a_host_a_browser_could_send_elsewhere(self):
        from pw_core.fetch import encode_host

        with pytest.raises(InvalidInputError, match="may not encode as a browser sends it"):
            encode_host("groß.de")
