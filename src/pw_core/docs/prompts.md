# Prompt Loader

Load prompt templates from YAML files and render them with variable substitution. Standardizes where prompts live and how they're loaded across projects.

> **Install:** imports on the base install. It depends only on pyyaml (a base dependency), so no extra is required — `pw_core.llm.prompts` (along with `router`, `url_check`, and `safe_apply`) imports without the client/HTTP or LLM stack.

Two YAML layouts are supported:

- **Flat multi-agent files** — one YAML listing every agent. Load with `load_prompts()`; caller looks up by key.
- **Per-agent spec files** — one YAML per agent with a required schema carrying `agent`, `version`, and `system`. Load with `load_prompt_spec()` + render with `render_spec()` to get a `(text, version)` tuple. Recommended for apps with many agents or long prompts that benefit from dedicated version tracking.

For DB-backed version tracking, pair the spec loader with `pw_core.llm.tracking.resolve_prompt_id()` — see below.

## Loading prompts

```python
from pw_core.llm.prompts import load_prompts

prompts = load_prompts("config/prompts.yaml")
```

Returns the parsed YAML as a dict. The expected structure is one key per prompt group, each with `system` and `user` sub-keys:

```yaml
# config/prompts.yaml
summarize:
  system: |
    You are a summarizer. Summarize the text.
    Output only valid JSON with these keys: ...
  user: |
    Max words: {max_words}
    Text: {text}

classify:
  system: |
    You classify text into a category.
  user: |
    Category options: {category}
    Text: {text}
```

### Raises

`ConfigurationError` if the file is missing, unparseable, or not a YAML mapping.

## Rendering templates

Two placeholder styles are supported. Choose based on what your prompts contain.

### Brace style (default)

Uses Python's `str.format_map` with `{variable}` placeholders. Literal curly braces must be escaped as `{{` and `}}`; an escaped word (`{{name}}`) renders as the literal `{name}` and needs no variable. `style="@@"` avoids the escaping in a template with many literal braces.

**Best for:** Simple prompts without JSON or code examples.

```python
from pw_core.llm.prompts import render

system = render(prompts["summarize"]["system"])
user = render(prompts["summarize"]["user"], text=text, max_words=50)

# Escaped braces for literal JSON in the template
render('Output JSON: {{"key": "{val}"}}', val="hello")
# → 'Output JSON: {"key": "hello"}'
```

### Token style (`@@VARIABLE@@`)

Uses plain string replacement with `@@VARIABLE@@` placeholders. No escaping needed for curly braces.

**Best for:** Prompts that contain JSON examples, code blocks, or other text heavy with `{` and `}`.

```python
from pw_core.llm.prompts import render

system = render(
    'You analyze @@SUBJECT@@. Output: {"label": "..."}',
    style="@@",
    SUBJECT="text",
)
# → 'You analyze text. Output: {"label": "..."}'

# No escaping needed — curly braces pass through untouched
render(
    '{"role": "@@ROLE@@", "items": []}',
    style="@@",
    ROLE="classifier",
)
# → '{"role": "classifier", "items": []}'
```

### Shared behavior

Both styles:
- Raise `InvalidInputError` if the template references a variable not provided
- Silently ignore extra variables not referenced in the template
- Convert non-string values to strings automatically

## Parameters

### `load_prompts(path)`

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `path` | `str \| Path` | (required) | Path to YAML file |

### `render(template, *, style="brace", **variables)`

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `template` | `str` | (required) | Template with placeholders |
| `style` | `str` | `"brace"` | `"brace"` for `{variable}`, `"@@"` for `@@VARIABLE@@` |
| `**variables` | `Any` | — | Values to substitute |

## When to use which style

| Scenario | Style | Why |
|----------|-------|-----|
| Simple prompts (summarize, classify) | `"brace"` | Familiar Python syntax, concise |
| Prompts with JSON examples | `"@@"` | No need to escape every `{` and `}` |
| Prompts with code blocks | `"@@"` | Code uses braces freely |
| Config-driven prompt builders | `"@@"` | Builders compose strings that may contain braces |

## YAML conventions

- Flat layout: one file per project: `config/prompts.yaml`
- Per-agent layout: one file per agent under `config/prompts/<agent>.yaml`
- Each prompt has `system` and optionally `user` keys (matching OpenRouter/OpenAI message roles)
- Use YAML block scalars (`|`) for multi-line prompts
- Variables use `{name}` or `@@NAME@@` syntax — document them in YAML comments
- With brace style, escape literal braces as `{{` and `}}`

## Per-agent spec files (recommended for large apps)

### The schema

```yaml
# config/prompts/summarizer.yaml
agent: summarizer                  # required; must match filename
version: 7                         # required; ≥ 1; bump on material change
system: |                          # required; the system prompt text
  You are a summarizer. Summarize the text.
  ...
user: |                            # optional; per-call user template
  Max words: {max_words}
  Text: {text}
changelog:                         # optional; human-readable history
  - "v1:Mar30 initial"
  - "v7:Apr21 tightened output format"
placeholders:                      # optional; documents the named slots
  - max_words
  - text
```

### Loading + rendering

```python
from pw_core.llm.prompts import load_prompt_spec, render_spec

spec = load_prompt_spec("config/prompts/summarizer.yaml", expected_agent="summarizer")
system_text, version = render_spec(spec)
# → ("You are a summarizer. Summarize the text.\n...", 7)
```

`render_spec()` returns a `(text, version)` tuple. With no variables it returns the part unrendered — `{{`/`}}` are not unescaped and placeholders are not checked. The version reaches a tracked run through its prompt id:

```python
from pw_core.llm.tracking import LlmRunRepo, resolve_agent_type_id, resolve_prompt_id

agent_type_id = resolve_agent_type_id("summarizer")
system_prompt_id = resolve_prompt_id(
    agent_type_id=agent_type_id, part="system", version=version, content=system_text
)
LlmRunRepo().record(
    agent_type="summarizer",
    model=model,
    system_prompt_id=system_prompt_id,
    rendered_prompts=(system_text, user_text),
)
```

### Slug-based loading — `load_prompt()`

When each agent's spec lives at `config/prompts/<slug>.yaml` (the standard layout), skip the path plumbing — `load_prompt(slug)` maps the slug to the filename, enforces `expected_agent=slug` (filename/content drift fails loud), and caches the parsed spec per process:

```python
from pw_core.llm.prompts import clear_prompt_cache, load_prompt

spec = load_prompt("summarizer")  # ./config/prompts/summarizer.yaml
spec = load_prompt("summarizer", dir=PROMPTS_DIR)  # fixed project directory
spec = load_prompt(  # packaged tool with overrides:
    "summarizer",
    env_dir_var="MYAPP_PROMPTS_DIR",  #   operator override dir →
    bundled_dir=Path(__file__).parent,  #   CWD config/prompts/ → bundled floor
)
```

`dir=` and `bundled_dir=` are mutually exclusive (fixed directory vs. override chain — the chain composes [`resolve_config_path`](https://github.com/phierceweb/pw-foundation/blob/main/src/pw_foundation/docs/config-path.md)). `cwd_subdir=` (default `config/prompts`) names the working-directory step of that chain. Pass `cache=False` to re-read on every call; `clear_prompt_cache()` resets the cache (tests that edit YAML in place).

### Registering in the DB

Use `resolve_prompt_id()` to upsert the prompt into `llm_prompts` so every `(agent, part, version)` triple has a canonical DB row:

```python
from pw_core.llm.tracking import resolve_agent_type_id, resolve_prompt_id

agent_id = resolve_agent_type_id("summarizer")
prompt_id = resolve_prompt_id(
    agent_type_id=agent_id,
    part="system",
    version=version,
    content=system_text,
)
# prompt_id → foreign key you can store on llm_runs.system_prompt_id
```

### Policy: what happens when content changes mid-version

`resolve_prompt_id(on_change=...)` controls what `version` means when the row at that version holds other text:

| Policy | What the YAML version is | When the row at that version holds other text | When to use |
|--------|--------------------------|-----------------------------------------------|-------------|
| `"keep_first"` (default) | The row's identity. | Return that row; the new text is not stored. | You manage versions deliberately; bump the YAML version when text changes. |
| `"update_unused"` | The label to use if the text is new and the label is free. | Return the row that already holds the text. Text no row holds replaces the text in place when no `llm_runs` row references the prompt, and otherwise goes in at `MAX(version)+1`. | You want automatic version tracking from text edits. |
| `"error"` | An assertion that this version holds this text. | Raise `ValueError`, naming the version that already holds the text or the next free one. | CI safety net — catches "edited prompt but forgot to bump version." |

Under `update_unused` a text is registered once per `(agent, part)`:

- When the row at the YAML's `version` does not hold the text and other rows do, the one with the **lowest version** is returned.
- Bumping the YAML version without changing the text adds no row. `keep_first` and `error` do add one, labelled with the new version.
- A YAML version below the table's highest is normal and is not logged.

Texts are compared exactly: case, accents and trailing whitespace all count, on every database.

Concurrent callers registering the same text get the same id. Several processes racing on the same new text under `update_unused` can leave an extra row; `merge_duplicate_prompts` removes it.

### Merging duplicate rows

`merge_duplicate_prompts()` leaves one `llm_prompts` row per `(agent, part, text)`. It keeps the lowest version, repoints `llm_runs.system_prompt_id` and `user_prompt_id` to it, and deletes the rest in one transaction. It is optional: `update_unused` adds no rows for a registered text, merged or not.

```python
from pw_core.llm.tracking import merge_duplicate_prompts

for group in merge_duplicate_prompts(dry_run=True):  # the same report, nothing written
    print(group)
# {'agent_type': 'summarizer', 'part': 'system', 'kept_version': 2, 'kept_id': 7,
#  'removed_rows': 41, 'repointed_runs': 96}

merge_duplicate_prompts()
```

- It merges **every** pair of rows with identical text, including a row a version bump made on purpose. Under `keep_first` or `error` the next call at a removed version adds its row back, so merge only where `update_unused` is the policy.
- Remaining versions keep their numbers; gaps are left.
- Run it while nothing is recording. A call that resolved its prompt id before the merge and records its run afterwards can reference a deleted row.
- Inside an Alembic data migration, pass the migration's connection: `merge_duplicate_prompts(conn=op.get_bind())`. The migration owns the transaction: let an error from the merge propagate so it rolls back.
- If your own table has a foreign key to `llm_prompts`, repoint that column first. Otherwise the delete fails with `IntegrityError` and the transaction rolls back.

### Parameters

#### `load_prompt_spec(path, *, expected_agent=None)`

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `path` | `str \| Path` | (required) | Path to per-agent YAML file |
| `expected_agent` | `str \| None` | `None` | If set, raises `ConfigurationError` when the file's `agent:` key doesn't match |

Returns the validated dict (at least `agent`, `version`, `system`).

#### `render_spec(spec, *, part="system", style="brace", **variables)`

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `spec` | `dict` | (required) | Spec returned by `load_prompt_spec` |
| `part` | `str` | `"system"` | Which section to render (`"system"`, `"user"`, …) |
| `style` | `str` | `"brace"` | Passed through to `render()` |
| `**variables` | `Any` | — | Substitution context |

Returns `(rendered_text, version)`.

#### `resolve_prompt_id(*, agent_type_id, part, version, content, on_change="keep_first")`

| Parameter | Type | Description |
|-----------|------|-------------|
| `agent_type_id` | `int` | Resolved via `resolve_agent_type_id(slug)` |
| `part` | `str` | `"system"`, `"user"`, or `"full"` |
| `version` | `int` | ≥ 1 — caller-authored cohort label; what it means depends on `on_change` |
| `content` | `str` | Prompt text to register |
| `on_change` | `str` | `"keep_first"` \| `"update_unused"` \| `"error"` — see [the policies](#policy-what-happens-when-content-changes-mid-version) |

Returns the `llm_prompts.id`, or `None` when `content` is empty. It also returns `None`, with a `prompt_id_unresolved` warning logged, when the row could not be registered after three attempts.

#### `merge_duplicate_prompts(*, dry_run=False, conn=None)`

| Parameter | Type | Description |
|-----------|------|-------------|
| `dry_run` | `bool` | Return the report without writing |
| `conn` | `Connection \| None` | Run inside this connection's transaction instead of opening one |

Returns one dict per merged group: `agent_type`, `part`, `kept_version`, `kept_id`, `removed_rows`, `repointed_runs`.

## Migrating a project

**Replacing a hand-rolled loader** — swap a local `load_prompts()` in your services:

```python
# Before
import yaml


def load_prompts() -> dict:
    path = project_root() / "config" / "prompts.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


# After
from pw_core.llm.prompts import load_prompts

prompts = load_prompts("config/prompts.yaml")
```

**Replacing a hand-rolled injector** — swap a `.replace()`-based prompt injector in your project:

```python
# Before
def _inject_settings(text: str) -> str:
    return (
        text.replace("@@APP_NAME@@", cfg.APP_NAME).replace("@@START_DATE@@", str(START_DATE))
        # ... more .replace() calls
    )


# After
from pw_core.llm.prompts import render


def _inject_settings(text: str) -> str:
    return render(
        text,
        style="@@",
        APP_NAME=cfg.APP_NAME,
        START_DATE=str(START_DATE),
        # ... all variables as keyword args
    )
```
