# Jobs admin dashboard

Mountable jobs list/detail pages plus a polling JSON API and cancel endpoint — the jobs sibling of [llm-admin](llm-admin.md). Not to be confused with the `pw-jobs` CLI ([jobs](jobs.md)), which is the same operations surface for terminals.

---

## Table of Contents

- [Mounting](#mounting)
- [Auth](#auth)
- [Routes](#routes)
- [What the pages show](#what-the-pages-show)
- [Cancel semantics](#cancel-semantics)
- [Customization](#customization)

## Mounting

```python
from pw_core.web.jobs_admin import make_jobs_router
from pw_core.jobs.workers import terminate_job

app.include_router(
    make_jobs_router(
        auth_dep=require_admin,  # required — see Auth below
        kind_labels={"sync_pass": "sync"},
        describe=lambda job: {"label": project_label(job), "href": project_url(job)},
        describe_step=lambda step, job: {"label": step_label(step), "href": None},
        terminate_hook=terminate_job,  # only when jobs run as subprocesses
        prefix="/jobs",
    )
)
```

`describe` receives the job row and returns the consumer's scope link (`{"label", "href"}`) or `None`; `kind_labels` maps kinds to human action names. Both default to raw values. `describe` runs for every job shown, on every poll of a live page, so keep it cheap. `describe_step` does the same for a step — see [Step names](#step-names).

## Auth

pw-core does not bundle authentication. Supply a FastAPI dependency via `auth_dep` — the same pattern as [`llm_admin.make_admin_router`](llm-admin.md#auth).

`auth_dep` is **required**: `make_jobs_router()` raises `ConfigurationError` if called with neither `auth_dep` nor `allow_unauthenticated=True`, so an unauthenticated dashboard can never be mounted by accident. An explicit `auth_dep=None` raises too. To run it open for local development, opt in with `allow_unauthenticated=True` — never in production: the dashboard exposes job inputs and errors, and its cancel POST invokes `terminate_hook`, which for subprocess-mode consumers is a process-group SIGTERM/SIGKILL.

| Parameter | Purpose |
|---|---|
| `auth_dep` | FastAPI dependency that runs on every route. **Required.** |
| `allow_unauthenticated` | Explicit opt-in to mount with no `auth_dep` (local dev only). Default `False`. |

## Routes

| Route | What |
|---|---|
| `GET {prefix}` | Sortable, paginated list (`sort` ∈ id/kind/status/created_at — backed by `JobRepo.find_page`, a fixed allowlist because the sort key arrives from the URL). |
| `GET {prefix}/{id}` | Detail page: status, progress bar, failure reason, steps, events. |
| `GET {prefix}?partial=1`, `GET {prefix}/{id}?partial=1` | The page's live region alone, as HTML. The list takes the same `page`, `per_page`, `sort` and `dir` as the page. |
| `GET {prefix}/api/{id}` | JSON bundle `{job, steps, events}` (404 unknown). |
| `POST {prefix}/api/{id}/cancel` | Body `{"reason": "..."}` optional. See below. |

For `url_path_for`, the routes are named, in order, `jobs_admin_jobs_list`, `jobs_admin_job_detail`, `jobs_admin_job_bundle` and `jobs_admin_cancel_job`. The prefix keeps them apart from the [LLM admin](llm-admin.md#pages)'s routes and the consumer's own.

## What the pages show

**Live updates.** While a job on the page is `pending` or `running`, the page fetches its own URL with `partial=1` every 2 seconds and swaps the region when the HTML changed. Status, progress, the failure block, steps and events all update in place. Polling stops when nothing on the page is live; a `partial` job can resume but nothing is running, so it is not polled. A poll answered 401, 403 or 404 also stops it, until the page is reloaded, and a line at the top of the page says so with the status. Any other failure is retried at the next poll: another status, a network error, or no complete reply within 30 seconds. The list does not pick up jobs created while it is idle — reload it.

**Why a job failed.** The detail page's failure block says, in this order:

| Recorded | Shown |
|---|---|
| `jobs.error` | The message. |
| Only `jobs.error_class` (the exception had no message) | `TimeoutError (no message)` |
| One or more `failed` steps | `2 of 3 steps failed`, and the first failed step. Shown as well as either line above. |
| Status `failed` and none of these | `No reason was recorded.` |

A retry keeps the earlier step rows and adds a new one under the same name, so steps are counted by name and only each name's latest row decides whether it failed. A `succeeded` job has no failure block; its earlier failures stay in the step table.

A step's error also sits in a row under it. On the list, a `failed`, `partial` or `canceled` row carries the first line of `jobs.error`, shortened; it does not look at steps. To put a reason there, pass `error=` to the transition — assigning `job.error` on a `Job` records nothing:

```python
job.transition("failed", error=f"{failed} item(s) failed")
```

**Times** are rendered as UTC in `<time datetime="…">` and rewritten by the page's script in the viewer's own time zone and locale, with the UTC value in the tooltip.

## Cancel semantics

Cancel is soft: the row transitions to `canceled` (a `canceled` event is recorded); an already-terminal job returns **409** — the UI treats that as "refresh state", not an error. An unknown id returns **404**, as in [llm-admin](llm-admin.md), and `terminate_hook` is not called for it; the default reason is `canceled from web`. When `terminate_hook` is provided it is invoked *first*, so subprocess-mode consumers (see [jobs-runtime](jobs-runtime.md)) also kill the process; the runtime's canceled-check keeps the two paths from fighting over the terminal state. Thread-mode consumers pass no hook — their in-flight step finishes and the worker exits on its next transition.

When the cancel request fails, the page is not reloaded and a browser dialog says which status the server answered, or that no answer came: a network error, or 30 seconds without a reply. The job may have been canceled all the same. While a request is pending, pressing Cancel does nothing; pressing it after a failure sends a new request, so `terminate_hook` can be called for a job it has already stopped.

## Customization

The default pages are self-contained: no base template or CSS of yours is assumed. There are two ways to change them, both through `templates=`.

### In your own layout

Supply a shell for each page that extends your base template and includes pw-core's body. You keep receiving changes to the body.

```jinja
{# templates/job_detail.html #}
{% extends "shared/base.html" %}
{% block head %}{% include "pw_jobs/styles.html" %}{% endblock %}
{% block body %}{% include "pw_jobs/detail_body.html" %}{% endblock %}
```

```jinja
{# templates/jobs_list.html #}
{% extends "shared/base.html" %}
{% block head %}{% include "pw_jobs/styles.html" %}{% endblock %}
{% block body %}{% include "pw_jobs/list_body.html" %}{% endblock %}
```

```python
templates = setup_templates(app, "app/templates")
app.include_router(make_jobs_router(auth_dep=require_admin, templates=templates))
```

The block names are your base template's own. `make_jobs_router` adds pw-core's template directory to the environment's loader as a fallback: your files win, and anything you do not define comes from pw-core. So you can supply both shells, one, or none. Your base template needs `<meta name="viewport" content="width=device-width, initial-scale=1">` for the pages to fit a phone.

These names are stable through 1.x:

| Name | What |
|---|---|
| `pw_jobs/list_body.html`, `pw_jobs/detail_body.html` | The page bodies: the `.pw-jobs` wrapper, the live region, and the script that polls and converts times. |
| `pw_jobs/styles.html` | One `<style>` block. Every rule is scoped under `.pw-jobs`, so it cannot restyle your layout. Leave it out to style the classes yourself. |
| `pw-jobs`, `badge`, `b-<status>`, `notice` | Classes: the wrapper, a status badge, the badge's status (`b-failed`, `b-running`, …), and the line that says live updates have stopped. The line sticks to the top of the window; under a sticky header of your own, set its `top` to the header's height. |

### Your own page

Supply a complete `jobs_list.html` or `job_detail.html`. It is rendered as it is, and you own its markup and script from then on. The `?partial=1` routes and the JSON bundle are there for it to poll.

### Context

Both ways receive the same context:

| Page | Keys |
|---|---|
| Detail | `job` (the row plus `action` and `scope`), `steps` (each row plus `label` and `href`), `events`, `failure`, `jobs_prefix` |
| List | `jobs` (each row plus `action` and `scope`), `total`, `total_pages`, `page`, `per_page`, `sort`, `dir`, `has_prev`, `has_next`, `jobs_prefix` |

`failure` is `None` when nothing failed or the job succeeded, else a dict of `reason`, `steps` (`"2 of 3 steps failed"`), `step_name` and `step_error`, each `None` when it does not apply.

### Step names

`describe_step(step_row, job_row)` returns `{"label": str, "href": str | None}`, or `None` to show the step's own name:

```python
def describe_step(step: dict, job: dict) -> dict | None:
    if not step["name"].startswith("sync_"):
        return None
    account = step["name"].removeprefix("sync_")
    return {"label": f"Account {account}", "href": f"/accounts/{account}"}
```

The page shows the label, linked when there is an `href`, with the raw step name beside it. It runs for every step on every poll, so keep it to string work on the two rows it is given. The JSON bundle carries the raw rows, without labels.
