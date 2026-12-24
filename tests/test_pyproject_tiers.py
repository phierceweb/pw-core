"""Guard the dependency-tier invariants of the foundation split.

These assert the *packaging* contract the foundation split delivers: the base
install is dependency-light, and the LLM/HTTP/CLI stacks live behind extras
that compose correctly. If someone re-adds httpx (etc.) to the base
``dependencies``, or breaks the ``[tracking] -> [llm]`` chain that consumer
projects depend on, these fail.

The actual "bare install really is lean" proof is the clean-venv smoke test in
CI (see docs/INSTALLATION.md) — this only checks the declared metadata.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

_PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def _meta() -> dict:
    return tomllib.loads(_PYPROJECT.read_text())


def _dist_name(requirement: str) -> str:
    """Bare distribution name from a requirement string.

    'json-repair>=0.40' -> 'json-repair'; 'pw-core[db,llm]' -> 'pw-core';
    'uvicorn[standard]>=0.30' -> 'uvicorn'.
    """
    name = requirement.strip()
    for sep in ("[", ">", "<", "=", "!", "~", " ", "@"):
        name = name.split(sep, 1)[0]
    return name.strip().lower()


# Deps that must NOT be in the base install — the whole point of the split.
_BANNED_FROM_BASE = {"httpx", "pydantic", "typer", "click", "json-repair", "tenacity"}
# The base install is pw-foundation (which carries dotenv, structlog, nanoid and rich) plus
# pyyaml for pw-core's own YAML loaders.
_REQUIRED_IN_BASE = {"pw-foundation", "pyyaml"}
# Served by pw-foundation; declaring them here again would let the two pins drift apart.
_VIA_FOUNDATION = {"python-dotenv", "structlog", "nanoid", "rich"}


def test_base_dependencies_are_foundation_only() -> None:
    base = {_dist_name(d) for d in _meta()["project"]["dependencies"]}
    assert _BANNED_FROM_BASE.isdisjoint(base), (
        f"LLM/HTTP/CLI deps leaked into base dependencies: {sorted(_BANNED_FROM_BASE & base)}"
    )
    assert _REQUIRED_IN_BASE <= base, (
        f"foundation deps missing from base: {sorted(_REQUIRED_IN_BASE - base)}"
    )
    assert _VIA_FOUNDATION.isdisjoint(base), (
        f"pw-foundation already brings: {sorted(_VIA_FOUNDATION & base)}"
    )


# tests/test_foundation_floor.py fails on anything older.
_FOUNDATION_FLOOR = (1, 3)


def test_pw_foundation_requirement_is_not_below_the_floor() -> None:
    from packaging.requirements import Requirement
    from packaging.version import Version

    (line,) = [d for d in _meta()["project"]["dependencies"] if _dist_name(d) == "pw-foundation"]
    (spec,) = Requirement(line).specifier
    assert spec.operator == "~=", line
    assert Version(spec.version).release >= _FOUNDATION_FLOOR, line


def _extra(name: str) -> list[str]:
    return _meta()["project"]["optional-dependencies"][name]


def test_http_extra_carries_httpx() -> None:
    assert "httpx" in {_dist_name(d) for d in _extra("http")}


def test_cli_extra_carries_typer() -> None:
    assert "typer" in {_dist_name(d) for d in _extra("cli")}


def test_validate_extra_is_guards_without_the_client_stack() -> None:
    # The anti-slop output guards (parse + json-repair, pydantic validation)
    # must be installable WITHOUT httpx/clients/tenacity. This is the whole
    # point of the [validate] extra.
    names = {_dist_name(d) for d in _extra("validate")}
    assert {"json-repair", "pydantic"} <= names
    assert "httpx" not in names
    assert "tenacity" not in names


def test_llm_extra_composes_validate_http_and_retry() -> None:
    llm = _extra("llm")
    refs = {d.replace(" ", "") for d in llm}
    names = {_dist_name(d) for d in llm}
    # [llm] ⊇ [validate] (guards) + [http] (clients need httpx); tenacity direct.
    # Same dependency closure as before, so [llm]/[full]/[tracking] consumers
    # are unchanged — mirrors the [tracking] = [db,llm] superset relationship.
    assert "pw-core[validate,http]" in refs
    assert "tenacity" in names


@pytest.mark.parametrize("extra", ["llm", "articles"])
def test_tenacity_floor_admits_9_1(extra: str) -> None:
    from packaging.requirements import Requirement

    (tenacity,) = [d for d in _extra(extra) if _dist_name(d) == "tenacity"]
    assert Requirement(tenacity).specifier.contains("9.1.4")


@pytest.mark.parametrize(
    "extra, must_reference",
    [
        # A consumer that declares only [image-phash,tracking] stays green
        # ONLY because [tracking] pulls [llm]. This is the load-bearing
        # invariant.
        ("tracking", "pw-core[db,llm]"),
        # [jobs] must pull [tracking]: jobs._schema imports llm.tracking.schema at
        # module scope, so without it `import pw_core.jobs` raises ImportError.
        ("jobs", "pw-core[db,cli,tracking]"),
        # pw-export imports pw_core.cli (typer) and reads llm_runs.
        ("otel", "pw-core[tracking,cli]"),
    ],
)
def test_extra_references_required_subextra(extra: str, must_reference: str) -> None:
    refs = {d.replace(" ", "") for d in _extra(extra)}
    assert must_reference in refs, f"[{extra}] must reference {must_reference}; got {refs}"


def test_full_includes_llm_and_cli() -> None:
    refs = {d.replace(" ", "") for d in _extra("full")}
    assert "pw-core[llm]" in refs
    assert "pw-core[cli]" in refs


def test_otel_extra_carries_the_sdk_and_otlp_http_exporter() -> None:
    names = {_dist_name(d) for d in _extra("otel")}
    assert {
        "opentelemetry-api",
        "opentelemetry-sdk",
        "opentelemetry-exporter-otlp-proto-http",
    } <= names


def test_full_leaves_otel_export_opt_in() -> None:
    refs = {d.replace(" ", "") for d in _extra("full")}
    assert not any("otel" in ref for ref in refs)
