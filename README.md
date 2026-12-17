# <img src="https://raw.githubusercontent.com/phierceweb/pw-core/main/.github/images/icon.png" alt="" width="32" height="32" align="absmiddle"> pw-core

[![PyPI](https://img.shields.io/pypi/v/pw-core)](https://pypi.org/project/pw-core/) · [Project page](https://phierceweb.com/projects/pw-core/)

Formerly published as pf-core (0.2.3–0.26.0); renamed at 0.27.0. The old PyPI releases remain but receive no updates.

A Python foundation for building LLM applications whose prompts and spend you can see: every prompt lives in versioned configuration, and every call is recorded — prompt version, model, provider, response, tokens, cost — and replayable, in your choice of SQLite, MySQL, or Postgres. The base install is dependency-light (structured logging, an exception hierarchy, config-from-env, a service/repo architecture); opt-in extras add the LLM clients, output validation, cost tracking and budgets, an eval harness, and a FastAPI + SQLAlchemy app framework. Capabilities compose orthogonally — the foundation alone, the LLM layer without a database, or the web layer without LLMs.

![pw-core's Cost by Agent page for one day: fifteen agents with their runs, total cost and average cost per run, the costliest first.](https://raw.githubusercontent.com/phierceweb/pw-core/main/.github/images/cost-by-agent.png)

<sub>One day of a real pipeline on pw-core's own Cost by Agent page: which step spent the money, and in how many calls. Each step's name is replaced by its role; the counts and costs are as recorded.</sub>

## Why pw-core

pw-core keeps prompts, calls, costs, validations and eval results in one schema, so a prompt version joins to the tokens it used and the validation it failed through the same run id.

It started as the shared core of several AI-assisted projects that fanned multithreaded LLM calls out to external providers. Each was built differently, with config, prompts, clients and methodology buried in whichever file the AI found closest. pw-core addresses the five problems those projects kept hitting:

1. **Prompts buried in code.** Every prompt lives in versioned YAML configuration — seen, diffed, and tuned. Change one materially and you bump its version; old and new both stay in the registry.
2. **Calls unrecorded.** Every call lands as one database row: prompt version, model, provider, sampling, response, tokens, cost. Each run links to the exact prompt version it used.
3. **Spend ungoverned.** Budgets are checked before the call — daily/monthly caps scoped by agent, job, or tag, with a kill-switch and projection — and a cache refuses to pay twice for identical work.
4. **Upgrades are guesses.** Approved runs promote into a golden set; a new model or prompt replays against it and shows its deltas before it ships — in CI, if you want a failing eval to block the merge.
5. **Long batch work dies and forgets.** Jobs resume after a crash by skipping already-succeeded steps, and every LLM call inside a job is attributed to it automatically — no job id threaded through function signatures.

Deep dives on each: [prompts](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/prompts.md), [llm-tracking](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/llm-tracking.md), [cost-budget](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/cost-budget.md), [llm-cache](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/llm-cache.md), [eval-harness](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/eval-harness.md), [jobs](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/jobs.md).

All five land in the same place: one `llm_runs` row per call, plus sidecar tables for payloads, validations, tags, metrics, and run-to-run links. The dashboard, the cache, the budget checks, and the eval harness all read those same tables — which is what makes prompt-and-model combinations tunable in aggregate: in a dozen-step pipeline, each step with its own prompt and model, every combination is queryable side by side.

In a complex data pipeline the stakes are higher, because prompts feed prompts: step 3 consumes what steps 1 and 2 produced, so an upstream prompt or model change ripples through everything downstream. The same tables answer that too. Every call in a pipeline run shares a job id, and every run records the exact prompt version and model it used — so whole pipeline runs can be grouped by their upstream configuration and compared on their downstream results. Concretely: run the pipeline with steps 1 and 2 on prompt v2 and one model, run it again with the same prompts on a different model, leave every later step unchanged, and compare the later steps' validations and metrics between the two groups. That shows which upstream choice produced better results three steps later, and the comparison is a query over the same tables.

Queries are SQLAlchemy constructs where one exists, the hand-written SQL that remains is parameterized, and the places where the databases genuinely differ are handled in a few modules (`pw_core.db.dialect`, `types`, `json_compat`, `upsert`, and the session setup in `connection`) — code built on pw-core need not branch on dialect. MySQL and Postgres sessions are pinned to UTC with cutoffs computed server-side. CI runs the full suite on SQLite across Python 3.12–3.14, then again against real PostgreSQL and MySQL servers with each test in its own schema or database, plus a bare-install job that proves the foundation imports with none of the extras present; provider clients are tested against mocked transports, not live APIs. Misconfiguration fails at deploy time: an unresolvable eval judge or an invalid router entry raises `ConfigurationError` rather than silently picking a default.

## One interface over multiple LLM backends — including Claude Code

OpenRouter (paid API), the Anthropic SDK, and Claude Code (a local Claude Max session, $0 per call) sit behind the same `chat(messages, model) -> (content, usage)` interface. A YAML model router assigns a backend per agent and falls back to the next available one; a registry accepts custom backends (Ollama, direct OpenAI, …). Because the clients are interchangeable and `pw_foundation.parallel` fans work across a thread pool, a batch of LLM calls can run concurrently and route anywhere — a large batch pushed onto a Claude Max subscription instead of spending API credits, or spread across providers — while every call is still tracked and budget-checked the same way.

## Output guards

LLMs return fenced, truncated, or not-quite-JSON output; pw-core recovers it (`pw_core.llm.parse`) and validates the result against a schema with optional semantic and cross-field checks (`pw_core.llm.validate`) — available without the client stack, so output from any transport can be guarded, and validation results are recorded on the run they judged.

## The database layer

One API over SQLite, MySQL, and PostgreSQL — develop on SQLite, deploy on a server database without query changes; a shared Alembic runner handles migrations. The tracking tables are written by parallel workers, and the write paths are shaped for that: reference-table lookups resolve in their own short transactions before the main write opens, sidecar writes are idempotent upserts rather than delete-then-insert, and worker claims use a portable SELECT-then-UPDATE that also runs on SQLite. MySQL and Postgres connections are pinned to UTC and time cutoffs are computed server-side, so timestamps agree across dialects. Details: **[docs/llm-tracking.md](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/llm-tracking.md)** and **[docs/database.md](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/database.md)**.

## The application framework

Apps built on pw-core follow a layered architecture — entry points → orchestrators → services → repositories, no layer importing from above — with a `Service` base class carrying config injection, logging, and repo access. Around that: a FastAPI app factory with self-contained error pages and content negotiation; a job tracker with a state machine, idempotent step history, and worker leases so multi-step work survives restarts; a mountable admin dashboard for runs, costs, and budgets; and pipeline helpers for run-records, baselines, and stage-cascade cache invalidation. See **[docs/modules.md](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/modules.md)** for the full index.

## Built for AI coding agents

The conventions that keep a codebase legible to an AI coding agent are enforced in CI, whether or not the project makes LLM calls: a build gate fails CI when a file grows past its line budget (small files stay within a model's working context and edit cleanly), a companion checker flags imports that cross the layered architecture the wrong way, and logging, errors, config, and data access each have one obvious way to do them — so generated code lands in the same shapes as hand-written code instead of drifting. The testing bootstrap ships in the framework itself as an auto-registered pytest plugin (fixtures, framework-table DDL, hermetic test env), and the consumer scaffold stamps a runnable smoke test into every new project.

## Install

```bash
pip install pw-foundation            # the foundation alone: logging, exceptions, config, utils, pw-guards
pip install pw-core                  # + pw-core's base (pulls pw-foundation) — no LLM, no DB, no web
pip install 'pw-core[validate]'      # + output guards (no clients/HTTP)
pip install 'pw-core[llm]'           # + LLM clients (includes [validate])
pip install 'pw-core[full,postgres]' # the whole app framework
```

pw-core follows semantic versioning from 1.0: pin `~=1.0` (`pip install "pw-core[llm]~=1.0"`) to take fixes and additive releases and stay below 2.0. The stable surface is what the [module index](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/modules.md) documents; [CONTRIBUTING.md](https://github.com/phierceweb/pw-core/blob/main/CONTRIBUTING.md#versioning--deprecations) has the policy. To track unreleased work, install from git instead — `main` is the development line and may contain work between releases:

```bash
pip install "pw-core[llm] @ git+https://github.com/phierceweb/pw-core.git@main"
```

Extras compose orthogonally (`[db]` without LLM, `[web]` without `[db]`, `[llm]` standalone); importing a gated module without its extra raises an `ImportError` naming the extra and the pip command. Full matrix and release/update flow: **[docs/INSTALLATION.md](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/INSTALLATION.md)**.

## Quickstart

Create the framework tables (tracking, jobs, cache, budgets) in a local SQLite file, then record one call:

```bash
pip install "pw-core[llm,db]~=1.0"
export DATABASE_URL=sqlite:///runs.db OPENROUTER_API_KEY=...
python -c "from pw_core.db import get_engine; from pw_core.llm.tracking import metadata; metadata.create_all(get_engine())"
```

```python
from pw_core.clients.openrouter import get_client
from pw_core.llm.tracking import track_run


@track_run(agent_type="summarizer", provider="openrouter")
def summarize(*, model, messages):
    return get_client().chat(model=model, messages=messages)


content, usage = summarize(
    model="anthropic/claude-sonnet-4.6",
    messages=[{"role": "user", "content": "Summarize the plot of Hamlet in one sentence."}],
)
print(usage["_llm_run_id"], usage.get("cost_usd"))
```

The call is now a row:

```bash
sqlite3 runs.db "SELECT r.id, m.name, r.prompt_tokens, r.completion_tokens, r.cost_usd FROM llm_runs r JOIN llm_models m ON m.id = r.model_id"
```

From there, [prompts](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/prompts.md) moves the prompt into versioned YAML and the [model router](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/model-router.md) moves the model choice into config.

## Documentation

- **[docs/INSTALLATION.md](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/INSTALLATION.md)** — extras matrix, install/release/update flows, verification
- **[docs/modules.md](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/modules.md)** — one-line-per-module index, grouped by concern
- **[docs/](https://github.com/phierceweb/pw-core/tree/main/src/pw_core/docs)** — per-module reference with usage and parameter detail
- **[CHANGELOG.md](https://github.com/phierceweb/pw-core/blob/main/CHANGELOG.md)** — release history

The docs are written to be read by AI assistants and ship inside the package (`pw_core/docs/` under site-packages), so an installed copy always matches its version — the links above render `main`. One command puts them where an in-repo assistant looks: `pw-setup`, installed with pw-foundation, links `docs/pw-core` to the bundled docs from any consumer's repo root — idempotent, and it refuses to touch a real file — while `pw-doctor` reports the link read-only (the `wiring.docs_link` row). New projects get the link from their first `bin/setup` after scaffolding (`bin/new-consumer <name> --layout {lib|app}` from a pw-core checkout). To just locate the installed docs:

```bash
python -c "import pw_core, pathlib; print(pathlib.Path(pw_core.__file__).parent / 'docs')"
```

<details>
<summary><b>All docs</b> — every file in <code>src/pw_core/docs/</code>, one link each</summary>

- [INSTALLATION](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/INSTALLATION.md)
- [alembic](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/alembic.md)
- [anthropic](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/anthropic.md)
- [article-fetch](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/article-fetch.md)
- [brave](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/brave.md)
- [cache](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/cache.md)
- [claude-code](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/claude-code.md)
- [cli-subcommands](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/cli-subcommands.md)
- [cli](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/cli.md)
- [config](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/config.md)
- [cost-budget](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/cost-budget.md)
- [database](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/database.md)
- [db-dialect](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/db-dialect.md)
- [db-ids](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/db-ids.md)
- [db-upsert](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/db-upsert.md)
- [doctor](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/doctor.md)
- [eval-harness](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/eval-harness.md)
- [export](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/export.md)
- [fetch](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/fetch.md)
- [fetch-images](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/fetch-images.md)
- [jobs](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/jobs.md)
- [jobs-admin](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/jobs-admin.md)
- [jobs-runtime](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/jobs-runtime.md)
- [json-recovery](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/json-recovery.md)
- [llm-admin](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/llm-admin.md)
- [llm-cache](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/llm-cache.md)
- [llm-parse](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/llm-parse.md)
- [llm-recording](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/llm-recording.md)
- [llm-safe-apply](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/llm-safe-apply.md)
- [llm-schema-validation](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/llm-schema-validation.md)
- [llm-step](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/llm-step.md)
- [llm-tracked](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/llm-tracked.md)
- [llm-tracking](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/llm-tracking.md)
- [llm-validation](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/llm-validation.md)
- [markdown](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/markdown.md)
- [model-router](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/model-router.md)
- [modules](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/modules.md)
- [openrouter](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/openrouter.md)
- [orchestrators](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/orchestrators.md) (experimental)
- [otel](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/otel.md) (experimental)
- [pagination](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/pagination.md)
- [parsers](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/parsers.md)
- [phash](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/phash.md)
- [pipeline](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/pipeline.md)
- [pricing](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/pricing.md)
- [project-portability](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/project-portability.md)
- [prompts](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/prompts.md)
- [relative-dates](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/relative-dates.md)
- [scaffold](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/scaffold.md)
- [similarity](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/similarity.md)
- [soft-delete](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/soft-delete.md)
- [test-migration](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/test-migration.md)
- [testing](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/testing.md)
- [urls](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/urls.md)
- [versioned-config](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/versioned-config.md)
- [vocab](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/vocab.md)
- [web](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/web.md)
- Recipes: [batch-llm-service](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/recipes/batch-llm-service.md) · [critic](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/recipes/critic.md) · [job-refs-bridge](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/recipes/job-refs-bridge.md) · [self-consistency](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/recipes/self-consistency.md)

</details>

## Development

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[full,otel,articles,anthropic,image-phash,dev]"   # everything, so the full suite runs
pre-commit install
pytest
python bin/verify-bare-install                                # confirm the base install stays dependency-light
```

Pytest fixtures auto-register as a plugin via the `pw_core` entry point — no `conftest.py` import needed in consumers. Contribution guidelines: **[CONTRIBUTING.md](https://github.com/phierceweb/pw-core/blob/main/CONTRIBUTING.md)**.

## Project history

pw-core was developed privately from early April 2026 and first published on June 14, 2026, with the pre-publication history squashed. Public releases are tagged (`v*`) and published to PyPI by CI via OIDC trusted publishing ([publish.yml](https://github.com/phierceweb/pw-core/blob/main/.github/workflows/publish.yml)); `main` is the development line and is pushed with each release.

## If pw-core stops being maintained

pw-core has one maintainer. A project built on it keeps two things if that changes. Its data is ordinary tables in its own database — `llm_runs` and its sidecars, documented in [llm-tracking.md](https://github.com/phierceweb/pw-core/blob/main/src/pw_core/docs/llm-tracking.md) — readable with any SQL client. The code is Apache-2.0 and has no hosted service behind it, so a pinned release keeps working; to keep changing it, fork it or vendor the packages you use. Importing the tracking and eval code loads parts of `pw_core.db`, `pw_core.jobs`, `pw_core.budget` and `pw_core.utils` as well, so vendoring them means copying those too. The build gate (`pw-guards`) is in pw-foundation.

## License

Apache-2.0 — see [LICENSE](https://github.com/phierceweb/pw-core/blob/main/LICENSE). Releases through v0.22.0 were published under the MIT license and stay MIT.
