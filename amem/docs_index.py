"""Cross-project horizontal document & external artifact index (~/agent-memory/docs/INDEX.md)."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from amem.redact import redact_text
from amem.store import (
    DAILY_READING,
    _RepoLock,
    _commit_target_paths,
    _ensure_commit_targets_clean,
    _ensure_memory_index_link,
    _slugify,
    _upsert_section_block,
    atomic_write_text,
    one_line_summary,
    project_slug,
    record_daily_activity,
    resolve_memory_repo,
)

DOC_KINDS = (
    "feishu-doc",
    "feishu-base",
    "feishu-sheet",
    "feishu-wiki",
    "feishu-minutes",
    "feishu-slides",
    "local-doc",
    "pr",
    "link",
)

DOC_ROLES = ("output", "prd", "ref")

SECTION_FEISHU = "## 飞书文档与表格"
SECTION_INPUTS = "## 需求文档与外部参考"
SECTION_LOCAL = "## 本地技术文档与方案"
SECTION_PR = "## 重要 PR 与评审记录"
SECTION_OTHER = "## 其他外部链接"


def docs_index_path(memory_repo: Path | str | None = None) -> Path:
    return resolve_memory_repo(memory_repo) / "docs" / "INDEX.md"


def docs_refs_dir(memory_repo: Path | str | None = None) -> Path:
    return resolve_memory_repo(memory_repo) / "docs" / "refs"


def _default_docs_template() -> str:
    return (
        "---\n"
        'title: "开发文档与外部产物索引"\n'
        "tags:\n"
        "  - docs/index\n"
        "---\n\n"
        "# 开发文档与外部产物索引\n\n"
        "- 脱离项目的横向文档索引：集中登记自己产出的飞书文档/多维表格/本地技术方案/PR，以及需求文档（PRD）与外部参考资料。\n"
        "- 需求与外部参考采用「原链接 + 结构化要点（`docs/refs/`）」轻落盘，内容变更直接原地更新，由 Vault Git 留存演进记录。\n"
        "- 当被问「xxx 的技术文档/需求文档/表格/PR 在哪」时，优先查此索引（或调用 `docs_search` / `amem docs search`）。\n\n"
        f"{SECTION_FEISHU}\n\n"
        f"{SECTION_INPUTS}\n\n"
        f"{SECTION_LOCAL}\n\n"
        f"{SECTION_PR}\n\n"
        f"{SECTION_OTHER}\n"
    )


def infer_doc_kind(location: str) -> str:
    low = location.strip().lower()
    if low.startswith(("http://", "https://")):
        if any(dom in low for dom in ("feishu.cn", "larkoffice.com", "doubao.com")):
            if "/base/" in low or "/app/" in low:
                return "feishu-base"
            if "/sheets/" in low:
                return "feishu-sheet"
            if "/wiki/" in low:
                return "feishu-wiki"
            if "/minutes/" in low:
                return "feishu-minutes"
            if "/slides/" in low:
                return "feishu-slides"
            return "feishu-doc"
        if any(seg in low for seg in ("/pull_requests/", "/merge_requests/", "/pull/", "/pulls/")):
            return "pr"
        return "link"
    return "local-doc"


def _section_for_kind(kind: str, role: str = "output") -> str:
    if role in {"prd", "ref"}:
        return SECTION_INPUTS
    if kind.startswith("feishu-"):
        return SECTION_FEISHU
    if kind == "local-doc":
        return SECTION_LOCAL
    if kind == "pr":
        return SECTION_PR
    return SECTION_OTHER


def _normalize_location(location: str) -> str:
    raw = str(location or "").strip()
    if not raw:
        raise ValueError("location（URL 或本地路径）不能为空")
    if raw.startswith(("http://", "https://")):
        return redact_text(raw)
    return str(Path(raw).expanduser())


def register_doc(
    title: str,
    location: str,
    *,
    kind: str = "auto",
    role: str = "output",
    summary: str = "",
    body: str | None = None,
    aliases: str | list[str] | None = None,
    project: str | None = None,
    workspace: str | None = None,
    source: str | None = None,
    extra_links: list[str] | None = None,
    key: str | None = None,
    agent: str = "antigravity",
    memory_repo: Path | str | None = None,
    commit: bool = False,
) -> dict[str, Any]:
    """Register or update a document/Feishu/PRD/PR entry in ``~/agent-memory/docs/INDEX.md``.

    When ``body`` is supplied (Option A for PRDs/external specs), writes a redacted, living
    structured summary note under ``~/agent-memory/docs/refs/<slug>.md`` and links it from
    the index entry. Revisions update the same file in place so Git records its history.
    """
    import json

    repo = resolve_memory_repo(memory_repo)
    memory_file = repo / "MEMORY.md"

    clean_title = one_line_summary(redact_text(str(title or "").strip()), 100)
    if not clean_title:
        raise ValueError("title 不能为空")
    norm_loc = _normalize_location(location)
    resolved_kind = infer_doc_kind(norm_loc) if (not kind or kind == "auto") else str(kind).strip().lower()
    if resolved_kind not in DOC_KINDS:
        raise ValueError(f"kind 必须是 auto 或 {', '.join(DOC_KINDS)}")
    norm_role = str(role or "output").strip().lower()
    if norm_role not in DOC_ROLES:
        raise ValueError(f"role 必须是 {', '.join(DOC_ROLES)}")

    section = _section_for_kind(resolved_kind, norm_role)
    proj = project_slug(project) if project else project_slug(workspace)
    clean_summary = one_line_summary(redact_text(summary.strip()), 220) if summary else ""
    today = datetime.now().astimezone().strftime("%Y-%m-%d")

    if isinstance(aliases, list):
        alias_list = [one_line_summary(redact_text(str(a).strip()), 40) for a in aliases if str(a).strip()]
    elif isinstance(aliases, str):
        alias_list = [one_line_summary(redact_text(p.strip()), 40) for p in re.split(r"[,，;；]+", aliases) if p.strip()]
    else:
        alias_list = []

    ref_note_path: Path | None = None
    ref_note_text: str | None = None
    ref_link_part = ""
    if body and body.strip():
        ref_slug = _slugify(key or clean_title, 48)
        ref_note_path = docs_refs_dir(repo) / f"{ref_slug}.md"
        tags = ["docs/ref", f"docs/{norm_role}"]
        if proj:
            tags.append(f"project/{proj}")
        fm_lines = [
            "---",
            f"title: {json.dumps(clean_title, ensure_ascii=False)}",
            f"role: {json.dumps(norm_role, ensure_ascii=False)}",
            f"kind: {json.dumps(resolved_kind, ensure_ascii=False)}",
            f"location: {json.dumps(norm_loc, ensure_ascii=False)}",
            f"updated: {json.dumps(today, ensure_ascii=False)}",
        ]
        if proj:
            fm_lines.append(f"project: {json.dumps(proj, ensure_ascii=False)}")
        if alias_list:
            fm_lines.append("aliases:")
            fm_lines.extend([f"  - {json.dumps(a, ensure_ascii=False)}" for a in alias_list])
        fm_lines.append("tags:")
        fm_lines.extend([f"  - {t}" for t in tags])
        fm_lines.append("---")

        header_bits = [f"来源：{norm_loc}", f"角色：`{norm_role}`", f"更新：{today}", "[[docs/INDEX]]"]
        if proj:
            header_bits.append(f"[[projects/{proj}]]")
        ref_note_text = "\n".join([
            *fm_lines,
            "",
            f"# {clean_title}",
            "",
            "> " + " · ".join(header_bits),
            "",
            redact_text(body.strip()),
            "",
        ])
        rel_stem = ref_note_path.relative_to(repo).with_suffix("").as_posix()
        ref_link_part = f" · 要点：[[{rel_stem}]]"

    loc_part = f"链接：{norm_loc}" if norm_loc.startswith(("http://", "https://")) else f"路径：`{norm_loc}`"
    if extra_links:
        extras = [redact_text(str(item).strip()) for item in extra_links if str(item).strip()]
        if extras:
            loc_part += "｜" + "｜".join(extras[:6])

    meta_bits: list[str] = []
    if norm_role != "output":
        meta_bits.append(f"role: {norm_role}")
    if alias_list:
        meta_bits.append("aliases: " + ", ".join(alias_list))
    meta_bits.append(f"updated: {today}")
    if agent and agent.strip():
        meta_bits.append(f"agent: {agent.strip()}")
    if source and source.strip():
        meta_bits.append(f"source: {redact_text(source.strip())}")
    stable_key = f"key:{_slugify(key, 40)}" if (key and key.strip()) else ""
    if stable_key:
        meta_bits.append(stable_key)

    role_badge = f" · `{norm_role}`" if norm_role != "output" else ""
    proj_part = f" · [[projects/{proj}]]" if proj else ""
    desc_part = f" — {clean_summary}" if clean_summary else ""
    entry = f"- **{clean_title}** · `{resolved_kind}`{role_badge} · {loc_part}{ref_link_part}{desc_part}{proj_part} `[{'; '.join(meta_bits)}]`"

    idx_path = docs_index_path(repo)
    match_tokens = tuple(t for t in (stable_key, norm_loc) if t)
    commit_sha: str | None = None
    with _RepoLock(repo):
        idx_exists = idx_path.is_file()
        existing = idx_path.read_text(encoding="utf-8") if idx_exists else _default_docs_template()
        updated_text, replaced = _upsert_section_block(existing, section, [entry], match_tokens)
        index_changed = (not idx_exists) or updated_text != existing
        memory_index_needed = memory_file.is_file() and "[[docs/INDEX]]" not in memory_file.read_text(encoding="utf-8")

        if commit:
            targets: list[Path] = []
            if index_changed:
                targets.append(idx_path)
            if ref_note_text is not None and ref_note_path is not None:
                targets.append(ref_note_path)
            if memory_index_needed:
                targets.append(memory_file)
            _ensure_commit_targets_clean(repo, targets)

        if ref_note_text is not None and ref_note_path is not None:
            atomic_write_text(ref_note_path, ref_note_text)
        if index_changed:
            atomic_write_text(idx_path, updated_text)
        index_updated = (
            _ensure_memory_index_link(memory_file, "docs/INDEX", "跨项目文档与需求参考总索引（飞书表格/文档/PRD要点/本地方案/PR）。")
            if memory_file.is_file()
            else False
        )

        if commit:
            committed_paths: list[Path] = []
            if index_changed:
                committed_paths.append(idx_path)
            if ref_note_text is not None and ref_note_path is not None:
                committed_paths.append(ref_note_path)
            if index_updated:
                committed_paths.append(memory_file)
            commit_sha = _commit_target_paths(repo, committed_paths, f"docs({proj or 'index'}): index {clean_title}")

    daily_path = None
    if norm_role in {"prd", "ref"} and agent != "sync":
        document_id = stable_key or hashlib.sha256(norm_loc.encode("utf-8")).hexdigest()[:20]
        link = f"[[{rel_stem}|{clean_title}]]" if ref_note_path else f"[{clean_title}](<{norm_loc}>)"
        activity = record_daily_activity(
            f"read:{document_id}",
            clean_summary or ("需求文档" if norm_role == "prd" else "参考资料"),
            agent=agent,
            project=proj,
            link=link,
            section=DAILY_READING,
            date=today,
            memory_repo=repo,
        )
        daily_path = activity["path"]
    from amem.pipeline_log import record_event
    record_event(repo, "admit", agent=agent, project=proj or "", source=f"doc:{stable_key or norm_loc}",
                 source_day=today, backend="manual", outcome="direct_written" if index_changed else "no_new",
                 count=int(index_changed))
    return {
        "index_path": str(idx_path),
        "daily_path": daily_path,
        "note_path": str(ref_note_path) if ref_note_path else None,
        "section": section,
        "kind": resolved_kind,
        "role": norm_role,
        "title": clean_title,
        "location": norm_loc,
        "project": proj or None,
        "entry": entry,
        "updated_existing": replaced,
        "memory_index_updated": index_updated,
        "committed": bool(commit_sha),
        "commit_sha": commit_sha,
    }


def _match_query(haystack: str, query: str) -> bool:
    q = str(query or "").strip().lower()
    if not q:
        return True
    low = haystack.lower()
    terms = [t for t in q.split() if t]
    if all(t in low for t in terms):
        return True
    # Soft fallback for Chinese phrasing differences like "二轮漏洞扫描清单" vs "第二轮漏洞扫描清单".
    stripped = re.sub(r"[的之第与和及]", "", q)
    low_stripped = re.sub(r"[的之第与和及]", "", low)
    s_terms = [t for t in stripped.split() if t]
    return bool(s_terms) and all(t in low_stripped for t in s_terms)


def _has_document_highlights(line: str, note_path: Path | None) -> bool:
    # A locator is an asset, not evidence for a factual answer.
    desc = line.partition("** ·")[2].split(" `[", 1)[0]
    desc = desc.rsplit(" — ", 1)[-1].split(" · [[projects/", 1)[0].strip() if " — " in desc else ""
    placeholder = re.compile(r"^(?:暂无(?:要点|摘要)?|无(?:要点|摘要)?|待补充|N/?A|TBD|[-—–…]+)[。.]?$", re.I)
    if len(desc) >= 4 and not placeholder.fullmatch(desc):
        return True
    if note_path is None or not note_path.is_file():
        return False
    try:
        with note_path.open(encoding="utf-8", errors="replace") as stream:
            text = stream.read(16384)
    except OSError:
        return False
    if text.startswith("---\n"):
        _, sep, text = text[4:].partition("\n---\n")
        if not sep:
            return False
    for line in text.splitlines():
        clean = line.strip().lstrip("-* ").strip()
        if (len(clean) >= 6 and not clean.startswith(("#", ">", "[[", "http://", "https://", "来源："))
                and not placeholder.fullmatch(clean)):
            return True
    return False


def search_docs(
    *,
    query: str = "",
    kind: str = "all",
    role: str = "all",
    project: str = "",
    limit: int = 20,
    memory_repo: Path | str | None = None,
    evidence_only: bool = False,
) -> dict[str, Any]:
    repo = resolve_memory_repo(memory_repo)
    idx_path = docs_index_path(repo)
    if not idx_path.is_file():
        return {"index_path": str(idx_path), "count": 0, "entries": []}
    norm_kind = str(kind or "all").strip().lower()
    norm_role = str(role or "all").strip().lower()
    proj_filter = str(project or "").strip().lower()
    entries: list[dict[str, Any]] = []
    current_section = ""
    for line in idx_path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            current_section = stripped[3:].strip()
            continue
        if not stripped.startswith("- **"):
            continue
        kind_m = re.search(r"·\s*`([a-z0-9-]+)`\s*·", stripped)
        item_kind = kind_m.group(1) if kind_m else ""
        role_m = re.search(r"role:\s*(output|prd|ref)\b", stripped)
        if role_m:
            item_role = role_m.group(1)
        elif "· `prd` ·" in stripped:
            item_role = "prd"
        elif "· `ref` ·" in stripped or current_section == SECTION_INPUTS.lstrip("# "):
            item_role = "ref"
        else:
            item_role = "output"

        if norm_kind not in {"", "all"}:
            if norm_kind == "feishu":
                if not item_kind.startswith("feishu-"):
                    continue
            elif item_kind != norm_kind:
                continue
        if norm_role not in {"", "all"}:
            if norm_role == "input":
                if item_role not in {"prd", "ref"}:
                    continue
            elif item_role != norm_role:
                continue
        if proj_filter and proj_filter not in stripped.lower():
            continue

        note_m = re.search(r"\[\[(docs/refs/[^\]]+)\]\]", stripped)
        note_path = (repo / f"{note_m.group(1)}.md") if note_m else None
        if note_path and (note_path.resolve() != note_path.absolute()
                          or not note_path.resolve().is_relative_to(repo.resolve() / "docs" / "refs")):
            note_path = None
        if evidence_only and not _has_document_highlights(stripped, note_path):
            continue
        haystack = current_section + " " + stripped
        matched = _match_query(haystack, query)
        if not matched and note_path and note_path.is_file():
            note_body = note_path.read_text(encoding="utf-8", errors="replace")
            matched = _match_query(haystack + "\n" + note_body, query)
        if not matched:
            continue
        item_payload: dict[str, Any] = {
            "kind": item_kind or "doc",
            "role": item_role,
            "section": current_section,
            "entry": stripped,
            "path": str(idx_path),
        }
        if note_path and note_path.is_file():
            item_payload["note_path"] = str(note_path)
        entries.append(item_payload)
        if len(entries) >= limit:
            break
    return {
        "index_path": str(idx_path),
        "count": len(entries),
        "entries": entries,
    }


_HISTORY_URL_RE = re.compile(
    r"https?://[A-Za-z0-9\-._~:/?#@!$&'()*+,;=%]*(?:feishu\.cn/(?:base|docx|sheets|wiki|minutes|slides)/|larkoffice\.com/(?:base|docx|sheets|wiki)/|gitee\.work/[A-Za-z0-9\-._~/]*/(?:pull_requests|merge_requests)/\d+|github\.com/[A-Za-z0-9\-._~/]*/pull/\d+)[A-Za-z0-9\-._~:/?#&=%;+]*"
)


def sync_docs_from_history(
    *,
    memory_repo: Path | str | None = None,
) -> dict[str, Any]:
    """Scan archived history notes for Feishu docs/bases and PR URLs and register missing ones."""
    repo = resolve_memory_repo(memory_repo)
    hist_dir = repo / "history"
    idx_path = docs_index_path(repo)
    existing_text = idx_path.read_text(encoding="utf-8", errors="replace") if idx_path.is_file() else ""
    added = 0
    seen_base_urls: set[str] = set()

    if hist_dir.is_dir():
        for md in sorted(hist_dir.rglob("*.md"), reverse=True):
            if md.name == "INDEX.md":
                continue
            text = md.read_text(encoding="utf-8", errors="replace")
            title_h1 = next((ln.lstrip("# ").strip() for ln in text.splitlines() if ln.startswith("# ")), md.stem)
            proj_m = re.search(r'^project:\s*"?([^"\n]+)"?$', text, re.MULTILINE)
            proj = proj_m.group(1).strip() if proj_m else ""
            rel_stem = md.relative_to(repo).with_suffix("").as_posix()

            for url in _HISTORY_URL_RE.findall(text):
                url = url.rstrip(".,;:)]}>*`")
                base_key = url.split("?", 1)[0]
                if base_key in seen_base_urls or base_key in existing_text or url in existing_text:
                    continue
                seen_base_urls.add(base_key)
                kind = infer_doc_kind(url)
                pr_m = re.search(r"/(?:pull_requests|merge_requests|pull)/(\d+)", url)
                if kind == "pr" and pr_m:
                    doc_title = f"{proj or 'repo'} PR #{pr_m.group(1)} · {one_line_summary(title_h1, 50)}"
                else:
                    doc_title = one_line_summary(title_h1, 60)
                register_doc(
                    doc_title,
                    url,
                    kind=kind,
                    project=proj or None,
                    source=f"[[{rel_stem}]]",
                    agent="sync",
                    memory_repo=repo,
                )
                existing_text += "\n" + url
                added += 1

    return {
        "index_path": str(idx_path),
        "added": added,
    }
