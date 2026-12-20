"""One-off cleanup of ``llm_prompts`` rows that hold the same text.

A deliberate operator decision — never called automatically.
"""

from __future__ import annotations

from sqlalchemy import func, or_, select
from sqlalchemy.engine import Connection

from pw_core.db.connection import transaction
from pw_core.llm.tracking import schema as s


def merge_duplicate_prompts(*, dry_run: bool = False, conn: Connection | None = None) -> list[dict]:
    """Leave one ``llm_prompts`` row per ``(agent_type, part, text)``: the lowest version.

    Every ``llm_runs`` row that cites a duplicate is repointed to the kept row, then the
    duplicates are deleted, in one transaction. Versions are not renumbered.

    Args:
        dry_run: Return the report without writing.
        conn: Run inside this connection's transaction (``op.get_bind()`` in an Alembic
            migration) and leave the commit to the caller.

    Returns:
        One dict per merged group: ``agent_type``, ``part``, ``kept_version``, ``kept_id``,
        ``removed_rows``, ``repointed_runs``.

    Raises:
        sqlalchemy.exc.IntegrityError: another table's foreign key still references a
            duplicate. The transaction rolls back; with ``conn``, that is the caller's to do.
    """
    if conn is not None:
        return _merge(conn, dry_run=dry_run)
    with transaction() as own:
        return _merge(own, dry_run=dry_run)


def _merge(conn: Connection, *, dry_run: bool) -> list[dict]:
    p, runs = s.llm_prompts.c, s.llm_runs
    rows = conn.execute(
        select(p.id, p.agent_type_id, s.llm_agent_types.c.slug, p.part, p.version, p.content)
        .join_from(s.llm_prompts, s.llm_agent_types)
        .order_by(s.llm_agent_types.c.slug, p.part, p.version)
    ).fetchall()

    # Grouped here, not in SQL: a case-insensitive collation would merge different texts.
    groups: dict[tuple[int, str, str], list] = {}
    for row in rows:
        groups.setdefault((row.agent_type_id, row.part, row.content), []).append(row)

    report = []
    for kept, *duplicates in groups.values():
        if not duplicates:
            continue
        ids = [row.id for row in duplicates]
        cites = [runs.c.system_prompt_id.in_(ids), runs.c.user_prompt_id.in_(ids)]
        repointed = conn.execute(
            select(func.count()).select_from(runs).where(or_(*cites))
        ).scalar_one()
        if not dry_run:
            for column in (runs.c.system_prompt_id, runs.c.user_prompt_id):
                conn.execute(runs.update().where(column.in_(ids)).values({column: kept.id}))
            conn.execute(s.llm_prompts.delete().where(p.id.in_(ids)))
        report.append(
            {
                "agent_type": kept.slug,
                "part": kept.part,
                "kept_version": kept.version,
                "kept_id": kept.id,
                "removed_rows": len(ids),
                "repointed_runs": repointed,
            }
        )
    return report
