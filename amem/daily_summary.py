"""Summarize the structured sections in a daily note without a model."""

from __future__ import annotations

import re
from collections import Counter

from amem.redact import redact_text


def _milestones(body: str) -> list[str]:
    groups: dict[str, list[tuple[str, str, str]]] = {}
    for line in body.splitlines():
        match = re.match(r"^- \[([xX/! ])\] (?:\*\*\[\[projects/([^\]]+)\]\]\*\* · )?(.+)", line)
        if not match:
            continue
        status, project, record = match.groups()
        record = re.sub(r" \x60\[[^\n]*\]\x60$", "", record)
        title, _, detail = record.partition(" — ")
        detail = re.sub(r"\(https?://[^)\s]+\)", "", detail)
        detail = detail.split("。", 1)[0].strip()
        if len(detail) > 135:
            boundary = max(detail.rfind(mark, 0, 135) for mark in ("；", "，", "、"))
            if boundary > 0:
                detail = detail[:boundary].strip()
        groups.setdefault(project or "通用", []).append((status.lower(), title, detail))
    lines = []
    for project, entries in groups.items():
        completed = next((entry for entry in reversed(entries) if entry[0] == "x"), None)
        pending = [entry for entry in reversed(entries) if entry[0] in {"/", "!", " "}]
        first = [completed] if completed else []
        for status, title, detail in first + pending[:2]:
            label = {"x": "", "/": "（进行中）", "!": "（阻塞）", " ": "（待办）"}[status]
            lines.append(f"- **{project}** {title}{label}" + (f"。{detail}。" if detail else ""))
        if len(pending) > 2:
            lines.append(f"- **{project}** 另有 {len(pending) - 2} 项未完事项，见日报。")
    return lines


def _git(body: str) -> list[str]:
    rows = []
    for line in body.splitlines():
        match = re.match(r"^- \*\*\[\[projects/([^\]]+)\]\]\*\*.*?：(.+)", line)
        if match:
            project, stats = match.groups()
            rows.append(f"- **{project}** · {stats}")
        elif line.startswith("  - commit "):
            entry = line.removeprefix("  - commit ")
            rows.append("  - " + re.sub(r" \x60\d{2}:\d{2}\x60 ", " ", entry, count=1).partition(" · \x60")[0])
    return rows


def _deliveries(body: str, day: str) -> list[str]:
    counts: dict[str, Counter] = {}
    links = []
    shown_local = 0
    for match in re.finditer(r"(?m)^- \*\*(创建|更新|引用) · ([^*]+)\*\* (\[[^\n]+?\]\(<[^>\n]+>\))", body):
        action, kind, link = match.groups()
        counts.setdefault(action, Counter())[kind] += 1
        if kind == "本地产物":
            if shown_local >= 3 or link.endswith(f"/daily/{day}.md>)"):
                continue
            shown_local += 1
        links.append(f"- {action} · {kind} {link}")
    recorded = [line for line in body.splitlines() if line.startswith(("**会话中明确记录创建", "**明确更新"))]
    if recorded:
        refs = counts.get("引用")
        if refs:
            recorded.append("引用 · " + "、".join(f"{kind} {n} 个" for kind, n in refs.items()))
        return [*recorded, *links]
    if not counts:
        return []
    all_kinds = ("PR", "文档", "表格", "仪表盘", "本地产物")
    created = counts.get("创建", Counter())
    totals = ["创建 " + "、".join(f"{kind} {created[kind]} 个" for kind in all_kinds)]
    for action in ("更新", "引用"):
        if counts.get(action):
            totals.append(action + " " + "、".join(f"{kind} {n} 个" for kind, n in counts[action].items()))
    return ["；".join(totals), *links]


def summarize_daily(day: str, evidence: list[dict]) -> tuple[str, list[int]]:
    if not evidence:
        return f"{day} 的日报暂无可用记录。", []
    lines = [f"**{day} 工作摘要**"]
    citations = []
    for item in evidence:
        heading, _, body = item["text"].partition("\n")
        if heading == "## 今日进展与里程碑":
            title, rows = "进展与阻塞", _milestones(body)
        elif heading == "## 代码改动与提交统计":
            title, rows = "代码与提交", _git(body)
            if rows:
                rows.insert(0, "本机 Git 可见范围，含其他分支和作者。未提交统计为采集时快照。")
        elif heading == "## 交付物清单":
            title, rows = "交付物", _deliveries(body, day)
        elif heading == "## 看了什么":
            titles = re.findall(r"\[\[docs/[^\]|]+\|([^\]]+)\]\]", body)
            title, rows = "阅读", ["、".join(dict.fromkeys(titles))] if titles else []
        elif heading == "## 学会了什么":
            title = "学到的内容"
            rows = ["- " + re.sub(r" \x60\[[^\n]*\]\x60$", "", line.split("纠正/结论：", 1)[1]).strip()
                    for line in body.splitlines() if "纠正/结论：" in line]
        else:
            continue
        if rows:
            lines.extend(("", f"**{title}**", *rows))
            citations.append(item["id"])
    text = "\n".join(lines) if citations else f"{day} 的日报暂无可汇总的进展。"
    return redact_text(text), citations
