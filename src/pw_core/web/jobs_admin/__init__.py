"""Mountable jobs dashboard + JSON API.

The jobs sibling of :mod:`pw_core.web.llm_admin`: list and detail pages
over the ``jobs`` tables plus a polling JSON bundle and a cancel endpoint,
mounted into a consumer app with one call::

    from pw_core.web.jobs_admin import make_jobs_router

    app.include_router(make_jobs_router(
        auth_dep=require_admin,            # required; allow_unauthenticated=True to run open
        kind_labels={"sync_pass": "sync"},
        describe=lambda job: {"label": project_label(job), "href": project_url(job)},
        describe_step=lambda step, job: {"label": step_label(step), "href": None},
        terminate_hook=terminate_job,      # subprocess-mode consumers only
    ))

The default pages are self-contained. To put them inside an app's own
layout, pass ``templates=`` with a ``jobs_list.html`` / ``job_detail.html``
that extends the app's base and includes ``pw_jobs/list_body.html`` /
``pw_jobs/detail_body.html``. Cancel is soft — transition the row, 409 on
an already-terminal job — with ``terminate_hook`` invoked first when the
consumer's jobs run as killable subprocesses.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Callable

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.templating import Jinja2Templates
from jinja2 import ChoiceLoader, FileSystemLoader
from pydantic import BaseModel

from pw_foundation.exceptions import ConfigurationError, PreconditionError
from pw_core.jobs.repo import JobRepo
from pw_core.web.json import safe_json_response
from pw_core.web.pagination import paginate_params

__all__ = ["make_jobs_router"]

_TEMPLATE_DIR = Path(__file__).parent / "templates"
_SORTS = {"id", "kind", "status", "created_at"}


class _CancelBody(BaseModel):
    reason: str | None = None


def _split_bundle(bundle: dict) -> dict:
    steps = bundle.get("steps") or []
    events = bundle.get("events") or []
    job = {k: v for k, v in bundle.items() if k not in ("steps", "events")}
    return {"job": job, "steps": steps, "events": events}


def _failure_summary(job: dict, steps: list[dict]) -> dict | None:
    """What the detail page's failure block says, or ``None`` when nothing failed."""
    if job.get("status") == "succeeded":
        return None
    reason = (job.get("error") or "").strip() or None
    if reason is None and job.get("error_class"):
        reason = f"{job['error_class']} (no message)"
    # A retry adds a row under the same name, so the last row says how the step stands.
    latest = {step["name"]: step for step in steps}
    failed = [step for step in latest.values() if step.get("status") == "failed"]
    if reason is None and not failed:
        if job.get("status") != "failed":
            return None
        reason = "No reason was recorded."
    first = failed[0] if failed else {}
    # An exception that escaped a step is recorded on both the step and the job.
    step_error = first.get("error") if first.get("error") != reason else None
    noun = "step" if len(latest) == 1 else "steps"
    return {
        "reason": reason,
        "steps": f"{len(failed)} of {len(latest)} {noun} failed" if failed else None,
        "step_name": first.get("label") or first.get("name"),
        "step_error": step_error,
    }


class _FallbackLoader(FileSystemLoader):
    """pw-core's job templates, searched after the consumer's own."""


def _add_fallback(templates: Jinja2Templates) -> None:
    env = templates.env
    loaders = env.loader.loaders if isinstance(env.loader, ChoiceLoader) else [env.loader]
    if any(isinstance(loader, _FallbackLoader) for loader in loaders):
        return
    fallback = _FallbackLoader(str(_TEMPLATE_DIR))
    env.loader = ChoiceLoader([env.loader, fallback]) if env.loader else fallback


def make_jobs_router(
    *,
    auth_dep: Callable | None = None,
    kind_labels: dict[str, str] | None = None,
    describe: Callable[[dict], dict | None] | None = None,
    describe_step: Callable[[dict, dict], dict | None] | None = None,
    terminate_hook: Callable[[int], bool] | None = None,
    templates: Jinja2Templates | None = None,
    prefix: str = "/jobs",
    allow_unauthenticated: bool = False,
) -> APIRouter:
    """Build the jobs dashboard router.

    The dashboard surfaces job inputs and errors and a state-changing
    ``POST {prefix}/api/{id}/cancel`` — which, with a ``terminate_hook``, kills
    the worker's process group. So it requires auth. Pass an ``auth_dep``; to
    run it open (local dev only) you must opt in with
    ``allow_unauthenticated=True``.

    Args:
        auth_dep: FastAPI dependency that protects every route.
        kind_labels: kind → human action label for the list/detail pages.
        describe: ``job_row -> {"label": str, "href": str} | None`` — the
            consumer's scope link (a project, a document, …).
        describe_step: ``(step_row, job_row) -> {"label": str, "href": str |
            None} | None`` — a readable name and link for a step. ``None``
            shows the step's own name. Called for every step on every poll,
            so keep it to string work on the two rows.
        terminate_hook: ``job_id -> bool`` invoked before the soft cancel;
            pass :func:`pw_core.jobs.workers.terminate_job` when jobs run
            as subprocesses. ``None`` for thread-mode consumers.
        templates: The consumer's environment. Its ``jobs_list.html`` and
            ``job_detail.html`` are used when present; pw-core's template
            directory is added to its loader as a fallback for the rest.
        prefix: Mount prefix for pages (``{prefix}``, ``{prefix}/{id}``) and
            API (``{prefix}/api/...``).
        allow_unauthenticated: Explicit opt-in to mount with no ``auth_dep``
            (dev only). Default ``False``.

    Raises:
        ConfigurationError: If ``auth_dep`` is ``None`` and
            ``allow_unauthenticated`` was not set — refuses to mount an
            unauthenticated dashboard by accident.
    """
    if auth_dep is None and not allow_unauthenticated:
        raise ConfigurationError(
            "make_jobs_router requires auth_dep; the dashboard exposes job "
            "inputs and errors and a state-changing cancel POST. Pass auth_dep, "
            "or set allow_unauthenticated=True to run it open (dev only)."
        )
    labels = kind_labels or {}
    if templates is None:
        templates = Jinja2Templates(directory=str(_TEMPLATE_DIR))
    else:
        _add_fallback(templates)
    templates.env.globals["jobs_prefix"] = prefix

    deps = [Depends(auth_dep)] if auth_dep is not None else []
    router = APIRouter(prefix=prefix, dependencies=deps, tags=["jobs-admin"])

    def _display(job: dict) -> dict:
        scope = describe(job) if describe is not None else None
        kind = job.get("kind")
        return {
            **job,
            "action": labels.get(kind, kind) if kind is not None else None,
            "scope": scope or {},
        }

    def _display_step(step: dict, job: dict) -> dict:
        described = (describe_step(step, job) if describe_step is not None else None) or {}
        label = described.get("label") or step["name"]
        return {**step, "label": label, "href": described.get("href")}

    @router.get("", response_model=None, name="jobs_admin_jobs_list")
    def jobs_list(
        request: Request,
        page: int = Query(1, ge=1),
        per_page: int = Query(50, ge=1, le=200),
        sort: str = Query("created_at"),
        dir: str = Query("desc"),
        partial: bool = Query(False),
    ):
        pg = paginate_params(
            page,
            per_page,
            sort,
            dir,
            allowed_sorts=_SORTS,
            default_sort="created_at",
            default_dir="desc",
        )
        rows, total = JobRepo().find_page(
            sort=pg["sort"],
            direction=pg["dir"],
            limit=pg["per_page"],
            offset=pg["offset"],
        )
        total_pages = max(1, math.ceil(total / pg["per_page"]))
        return templates.TemplateResponse(
            request,
            "pw_jobs/list_live.html" if partial else "jobs_list.html",
            {
                "jobs_prefix": prefix,
                "jobs": [_display(r) for r in rows],
                "total": total,
                "total_pages": total_pages,
                "page": pg["page"],
                "per_page": pg["per_page"],
                "sort": pg["sort"],
                "dir": pg["dir"],
                "has_prev": pg["page"] > 1,
                "has_next": pg["page"] < total_pages,
            },
        )

    @router.get("/api/{job_id}", name="jobs_admin_job_bundle")
    def job_bundle(job_id: int):
        bundle = JobRepo().get_with_steps(job_id)
        if bundle is None:
            raise HTTPException(404, f"job {job_id} not found")
        return safe_json_response(_split_bundle(bundle))

    @router.post("/api/{job_id}/cancel", name="jobs_admin_cancel_job")
    def cancel_job(job_id: int, body: _CancelBody | None = None):
        reason = (body.reason if body else None) or "canceled from web"
        repo = JobRepo()
        if repo.get(job_id) is None:
            raise HTTPException(404, f"job {job_id} not found")
        if terminate_hook is not None:
            terminate_hook(job_id)
        try:
            repo.cancel(job_id, reason=reason)
        except PreconditionError as exc:
            # Already terminal — 409 tells the UI to refresh, not retry.
            raise HTTPException(409, str(exc)) from exc
        bundle = repo.get_with_steps(job_id)
        if bundle is None:
            return safe_json_response({"ok": True})
        return safe_json_response(_split_bundle(bundle))

    @router.get("/{job_id}", response_model=None, name="jobs_admin_job_detail")
    def job_detail(request: Request, job_id: int, partial: bool = Query(False)):
        bundle = JobRepo().get_with_steps(job_id)
        if bundle is None:
            raise HTTPException(404, f"job {job_id} not found")
        parts = _split_bundle(bundle)
        steps = [_display_step(step, parts["job"]) for step in parts["steps"]]
        return templates.TemplateResponse(
            request,
            "pw_jobs/detail_live.html" if partial else "job_detail.html",
            {
                "jobs_prefix": prefix,
                "job": _display(parts["job"]),
                "steps": steps,
                "events": parts["events"],
                "failure": _failure_summary(parts["job"], steps),
            },
        )

    return router
