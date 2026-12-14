"""Render deterministic topic views; never discovers, admits, or writes facts."""
from dataclasses import dataclass
from pathlib import PurePosixPath
import re
import unicodedata
from typing import Iterable, Mapping

_TIER = {"admitted": "独立验收通过", "legacy-formal": "既有正式记录（未据此认定通过新考试）"}
_SLUG = re.compile(r"[a-z][a-z0-9._-]{0,79}")
_SHA = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class TopicFact:
    project: str
    fact_id: str
    summary: str
    source_path: str
    source_sha256: str
    current_source_sha256: str
    tier: str
    provenance_ref: str
    quarantined: bool = False


@dataclass(frozen=True)
class TopicProjection:
    pages: dict[str, str]
    aliases: dict[str, str]
    skipped: tuple[tuple[str, str], ...]


def normalize_alias(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _markdown(value: str) -> str:
    # No links, images, HTML, or nested block syntax from caller-provided strings.
    return re.sub(r"([\\`*_{}\[\]()<>!|#~])", r"\\\1", " ".join(value.split()))


def _relative_path(value: str) -> bool:
    return (
        bool(value)
        and "\\" not in value
        and not any(ord(ch) < 32 for ch in value)
        and not PurePosixPath(value).is_absolute()
        and all(part not in ("", ".", "..") and not part.startswith(".") for part in value.split("/"))
    )


def render_topics(
    facts: Iterable[TopicFact],
    project_aliases: Mapping[str, Iterable[str]],
) -> TopicProjection:
    """Render from caller-verified state only. Paths in pages are relative to the vault.

    The caller must derive tiers from formal admission state, validate source existence
    and pass its current digest. Never construct tiers from user/model claim labels.
    """
    aliases: dict[str, str] = {}
    groups: dict[str, dict[str, TopicFact]] = {}
    skipped: set[tuple[str, str]] = set()
    display_aliases: dict[str, tuple[str, ...]] = {}
    for project, values in sorted(project_aliases.items()):
        if not _SLUG.fullmatch(project) or ".." in project or project.endswith("."):
            raise ValueError("invalid project slug")
        if isinstance(values, str):
            raise ValueError("aliases must be a collection of strings")
        labels = tuple(sorted({normalize_alias(value) for value in values}))
        for key in (*labels, project):
            if not key or "/" in key or "\\" in key or (key in aliases and aliases[key] != project):
                raise ValueError("invalid or ambiguous project alias")
            aliases[key] = project
        display_aliases[project] = labels

    for fact in facts:
        if fact.quarantined:
            skipped.add((fact.fact_id, "quarantined"))
        elif fact.tier not in _TIER:
            skipped.add((fact.fact_id, "not_formal"))
        elif fact.project not in project_aliases:
            skipped.add((fact.fact_id, "unknown_project"))
        elif not _SHA.fullmatch(fact.source_sha256) or fact.source_sha256 != fact.current_source_sha256:
            skipped.add((fact.fact_id, "stale_or_invalid_source"))
        elif not _relative_path(fact.source_path) or not fact.fact_id.strip() or not fact.summary.strip() or not fact.provenance_ref.strip():
            skipped.add((fact.fact_id, "invalid_provenance"))
        else:
            group = groups.setdefault(fact.project, {})
            if fact.fact_id in group and group[fact.fact_id] != fact:
                raise ValueError("conflicting fact identity within project")
            group[fact.fact_id] = fact

    pages = {}
    for project, members in sorted(groups.items()):
        lines = [f"# {project}", "", "生成视图 · 不作为新的来源或证据。"]
        labels = tuple(label for label in display_aliases[project] if label != project)
        if labels:
            lines += ["", "别名：" + "、".join(_markdown(label) for label in labels)]
        for fact in sorted(members.values(), key=lambda item: (item.source_path, item.fact_id)):
            lines += [
                "",
                "- " + _markdown(fact.summary),
                f"  - 来源：{_markdown(fact.source_path)} · SHA-256 {fact.source_sha256}",
                f"  - 来源状态：{_TIER[fact.tier]} · {_markdown(fact.provenance_ref)}",
            ]
        pages[f"knowledge/topics/{project}.md"] = "\n".join(lines) + "\n"
    return TopicProjection(pages, dict(sorted(aliases.items())), tuple(sorted(skipped)))



def project_topics(repo, projects=(), aliases=None, max_per_project: int = 40) -> TopicProjection:
    """Read verified current formal rows and project a Markdown evidence view."""
    import hashlib
    import sqlite3
    from contextlib import closing
    from pathlib import Path

    root = Path(repo).expanduser().resolve()
    db_path = root / ".amem" / "knowledge.sqlite3"
    if not db_path.is_file() or db_path.resolve() != db_path:
        return TopicProjection({}, {}, ())
    if not 1 <= max_per_project <= 100:
        raise ValueError("each project view may include 1–100 facts")
    wanted = set(projects)
    if any(not _SLUG.fullmatch(p) or ".." in p for p in wanted):
        raise ValueError("invalid project filter")
    aliases = aliases or {}
    facts = []
    notes = {}
    rejected = []
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        rows = db.execute(
            """SELECT fact.id,fact.summary,fact.evidence,source.path,source.fingerprint,source.project
               FROM fact JOIN source USING(path) WHERE source.state='extracted'
               ORDER BY source.project,fact.id"""
        )
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        blocked = set()
        if "manual_batch_disposition" in tables:
            blocked = {(path, fingerprint) for path, fingerprint in db.execute(
                "SELECT path,fingerprint FROM manual_batch_disposition WHERE applied_state='review_quarantined'"
            )}
        if "evaluation_skip" in tables:
            blocked.update(db.execute("SELECT path,fingerprint FROM evaluation_skip"))
        for ident, summary, evidence, rel, fingerprint, project in rows:
            if wanted and project not in wanted:
                continue
            if not project or not _SLUG.fullmatch(project) or ".." in project or project.endswith("."):
                continue
            if (rel, fingerprint) in blocked or not _relative_path(rel) or not rel.endswith(".md"):
                rejected.append((str(ident), "excluded_source"))
                continue
            if not evidence.strip() or not summary.strip() or re.search(
                    r"(?i)-----BEGIN|(?:token|api[_ -]?key|password|secret)\s*[:=]", summary):
                rejected.append((str(ident), "missing_or_sensitive"))
                continue
            if rel not in notes:
                path = root / rel
                try:
                    if path.resolve() != path or not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
                        notes[rel] = None
                    else:
                        with path.open("rb") as stream:
                            raw = stream.read(2 * 1024 * 1024 + 1)
                        notes[rel] = ((hashlib.sha256(raw).hexdigest(), raw.decode("utf-8", errors="replace"))
                                      if len(raw) <= 2 * 1024 * 1024 else None)
                except OSError:
                    notes[rel] = None
            current = notes[rel]
            if current is None or current[0] != fingerprint or evidence not in current[1]:
                rejected.append((str(ident), "source_or_evidence_not_current"))
                continue
            facts.append(TopicFact(project, str(ident), summary, rel, fingerprint, current[0],
                                   "legacy-formal", "正式索引 #" + str(ident)))
    config = {f.project: aliases.get(f.project, ()) for f in facts}
    totals = {}
    selected = []
    for fact in sorted(facts, key=lambda f: (f.project, -int(f.fact_id))):
        totals[fact.project] = totals.get(fact.project, 0) + 1
        if totals[fact.project] <= max_per_project:
            selected.append(fact)
    view = render_topics(selected, config)
    pages = {}
    marker = "生成视图 · 不作为新的来源或证据。"
    for path, contents in view.pages.items():
        project = PurePosixPath(path).stem
        note = f"当前收录 {min(totals[project], max_per_project)} / {totals[project]} 条已核对来源的正式记录；其余按需检索。"
        pages[path] = contents.replace(marker, marker + "\n\n" + note, 1)
    return TopicProjection(pages, view.aliases, tuple(sorted(set(rejected) | set(view.skipped))))


def write_topic_pages(repo, projection: TopicProjection) -> int:
    """Only this view's own files may be replaced. Nothing is unlinked."""
    from pathlib import Path
    from amem.store import atomic_write_text

    root = Path(repo).expanduser().resolve()
    out = root / "knowledge" / "topics"
    count = 0
    marker = "生成视图 · 不作为新的来源或证据。"
    for rel, page in sorted(projection.pages.items()):
        file = root / rel
        if file.parent != out or file.resolve() != file or marker not in page:
            raise ValueError("refusing an unowned topic path")
        if file.exists():
            old = file.read_text(encoding="utf-8")
            if marker not in old:
                raise ValueError("refusing to replace a handwritten topic")
            if old == page:
                continue
        atomic_write_text(file, page)
        count += 1
    return count


def main(argv=None) -> int:
    import argparse
    import json
    from pathlib import Path
    parser = argparse.ArgumentParser(description="从已登记的正式事实生成项目主题视图，不导入新知识")
    parser.add_argument("--memory-repo", default=str(Path.home() / "agent-memory"))
    parser.add_argument("--project", action="append", default=[])
    parser.add_argument("--alias", action="append", default=[], metavar="PROJECT=ALIAS")
    parser.add_argument("--write", action="store_true", help="生成视图；省略只查看数量")
    parser.add_argument("--max-per-project", type=int, default=40)
    args = parser.parse_args(argv)
    aliases = {}
    for entry in args.alias:
        project, sep, alias = entry.partition("=")
        if not sep or not alias:
            parser.error("别名格式为 PROJECT=ALIAS")
        aliases.setdefault(project, []).append(alias)
    projection = project_topics(args.memory_repo, args.project, aliases, args.max_per_project)
    changed = write_topic_pages(args.memory_repo, projection) if args.write else 0
    print(json.dumps({"project_pages": len(projection.pages), "skipped_facts": len(projection.skipped),
                      "written": changed, "dry_run": not args.write}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
