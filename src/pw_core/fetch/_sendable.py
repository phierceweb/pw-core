"""A URL made sendable for :mod:`pw_core.fetch`: host IDNA-encoded, the rest percent-encoded."""

from __future__ import annotations

import re
from urllib.parse import quote, urlsplit

from pw_core.fetch._host import encode_host
from pw_foundation.exceptions import InvalidInputError

_UNSENDABLE = re.compile(r"[^\x21-\x7e]")
_PRINTABLE_ASCII = "".join(map(chr, range(0x21, 0x7F)))
_AUTHORITY = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/?#]*)")


def _sendable(url: str) -> str:
    """``url`` trimmed, its host IDNA-encoded as a browser sends it (``_host.encode_host``), and each
    space, control or non-ASCII character after the host percent-encoded as UTF-8; escapes are kept.

    Raises:
        InvalidInputError: the host cannot be encoded as a browser would or holds a ``%``, the
            authority holds a space, control or non-ASCII character, the port is unreadable, or
            the URL holds a character UTF-8 cannot encode (a lone surrogate).
    """
    url = url.strip()
    match = _AUTHORITY.match(url)
    if match is None:
        return _percent_encode(url)
    scheme, authority = match[1], _sendable_authority(match[2])
    try:
        _ = urlsplit(scheme + authority).port
    except ValueError as exc:
        raise InvalidInputError(f"unreadable host or port in URL: {url[:200]!r}") from exc
    return scheme + authority + _percent_encode(url[match.end() :])


def _percent_encode(text: str) -> str:
    try:
        return _UNSENDABLE.sub(lambda m: quote(m[0], safe=""), text)
    except UnicodeEncodeError as exc:
        raise InvalidInputError(
            f"URL holds a character UTF-8 cannot encode: {text[:200]!r}"
        ) from exc


def _sendable_authority(authority: str) -> str:
    userinfo, at, hostport = authority.rpartition("@")
    if not hostport.isascii():
        host, colon, port = hostport.partition(":")
        hostport = encode_host(host) + colon + port
    if "%" in hostport and not hostport.startswith("["):
        raise InvalidInputError(f"host holds a percent-escape: {hostport[:100]!r}")
    authority = userinfo + at + hostport
    if _UNSENDABLE.search(authority):
        raise InvalidInputError(f"URL authority holds an unsendable character: {authority[:100]!r}")
    return authority


def _header_text(value: str) -> str:
    """A header value as UTF-8 text, or its bytes percent-encoded when they are not UTF-8;
    http.client hands it over decoded as latin-1."""
    try:
        raw = value.encode("latin-1")
    except UnicodeEncodeError:
        return value
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return quote(raw, safe=_PRINTABLE_ASCII)
