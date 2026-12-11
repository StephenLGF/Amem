"""Build auditable daily artifact lists from already collected conversation text."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from amem.redact import redact_text

URL = re.compile(r"https?://[^\s<>\"'\x60\[\]）)]+")
LABEL = re.compile(r"\[([^\]\n]{1,100})\]\(<?$")
LOCAL = re.compile(r"(?:\]\(<?|`)((?:file://)?(?:/Users/|/mnt/data/)[^\n`)>]+?\.(?:md|docx|xlsx|csv|pdf|html|pptx|json|zip|svg|png|txt))(?:>?\)|`)", re.I)
CREATED = re.compile(r"已(?:成功)?(?:创建|新建|生成|发起|开出)|(?:创建|新建|生成|发起|新增|产出|开)了|(?:创建|新建|发起)成功|\b(?:created|opened|generated)\b", re.I)
UPDATED = re.compile(r"已(?:成功)?(?:更新|同步|补齐|补充|回填|写入|修订)|(?:更新|同步|回填)了|已[^。\n]{0,12}写入了|\bupdated\b", re.I)
NEGATED = re.compile(r"未(?:成功)?(?:创建|生成|发起|更新)|没有(?:创建|生成|发起|更新)|不(?:会|需要)?(?:创建|生成|发起|更新)|(?:待|拟|准备|计划|可以|会去|需要)\s*(?:创建|新建|生成|发起)|\b(?:not|will|would|could)\b", re.I)
KIND_TERMS = {
    "PR": re.compile(r"\b(?:pr|mr|pull request|merge request)\b|合并请求", re.I),
    "文档": re.compile(r"文档|知识库|wiki|说明|报告|\bdoc(?:ument)?\b", re.I),
    "表格": re.compile(r"表格|多维|\bbase\b|清单|表单", re.I),
    "仪表盘": re.compile(r"仪表盘|看板|dashboard", re.I),
    "本地产物": re.compile(r"本地|文件|文档|表格|报告|清单|产物|\b(?:file|report)\b", re.I),
}


@dataclass(frozen=True)
class Artifact:
    kind: str
    key: str
    label: str
    destination: str
    action: str
    source: str


def classify_url(raw: str) -> tuple[str, str, str] | None:
    parsed = urlsplit(raw.rstrip("，。、；：.,;:"))
    if not parsed.hostname or parsed.username or parsed.password:
        return None
    host = parsed.hostname.lower()
    path = parsed.path.rstrip("/")
    repo_match = re.match(r"(.+?)/(?:pulls?|pull_requests|merge_requests)/(\d+)(?:/.*)?$", path)
    if repo_match and any(fragment in host for fragment in ("gitee", "github", "gitlab")):
        repo_path, number = repo_match.groups()
        kind = "PR"
        canonical = f"{repo_path.removesuffix('/-')}/pr/{number}"
    elif any(host == domain or host.endswith("." + domain) for domain in (
        "feishu.cn", "larksuite.com", "larkoffice.com", "doubao.com",
    )):
        match = re.fullmatch(r"/(?:[^/]+/)?(docx|docs|wiki|base|sheets)/([^/]+)", path)
        if not match:
            return None
        route, token = match.groups()
        kind = "表格" if route in {"base", "sheets"} else "文档"
        params = dict(parse_qsl(parsed.query))
        canonical = f"/{route}/{token}"
        table = params.get("table", "")
        if route == "base" and table.startswith(("tbl", "blk")):
            canonical += "/" + table
            if table.startswith("blk"):
                kind = "仪表盘"
    else:
        return None
    query = urlencode([(key, value) for key, value in parse_qsl(parsed.query)
                       if key in {"table", "view", "sheet", "sheet_id"} and re.fullmatch(r"[A-Za-z0-9_-]+", value)])
    destination = urlunsplit((parsed.scheme, parsed.netloc, path, query, ""))
    return kind, host + canonical, destination


def action_for(kind: str, line: str, previous: str, *, markdown_link: bool) -> str:
    # Use the previous line only when it is an explicit heading for links directly below it.
    if not (CREATED.search(line) or UPDATED.search(line)) and previous.rstrip().endswith((":", "：")):
        line = previous
    if NEGATED.search(line):
        return "引用"
    if CREATED.search(line) and (markdown_link or KIND_TERMS[kind].search(line)):
        return "创建"
    if UPDATED.search(line) and (markdown_link or KIND_TERMS[kind].search(line)):
        return "更新"
    return "引用"


def collect_artifacts(text: str, source: str) -> list[Artifact]:
    artifacts = []
    previous = ""
    artifact_intro = ""
    generated_files = False
    for line in redact_text(text).splitlines():
        if (CREATED.search(line) or UPDATED.search(line)) and not NEGATED.search(line):
            artifact_intro = line
        if line.lstrip().startswith("###"):
            generated_files = bool(re.search(r"生成的文档与产物|中间产物与核对报告", line))
            if re.search(r"入口|产物|交付", line):
                previous = ""
        for match in URL.finditer(line):
            classified = classify_url(match[0])
            if classified is None:
                continue
            kind, key, destination = classified
            title = LABEL.search(line[:match.start()])
            list_label = re.match(r"^-\s+\*\*(.*?)\*\*[:：]?\s*$", previous)
            label = title[1] if title else (list_label[1] if list_label else destination.split("?")[0].split("/")[-1])
            action = action_for(kind, line, previous, markdown_link=bool(title))
            if action == "引用" and list_label and artifact_intro:
                if kind == "仪表盘" and re.search(r"(?:新建|新增|创建|搭建).{0,40}仪表盘", artifact_intro):
                    action = "创建"
                if kind == "表格" and re.search(r"(?:写入|回填|同步).{0,35}(?:多维表格|飞书表格)", artifact_intro):
                    action = "更新"
            artifacts.append(Artifact(kind, key, label, destination, action, source))
        for match in LOCAL.finditer(line):
            destination = unquote(match[1].removeprefix("file://"))
            if any(part.startswith(".") for part in destination.split("/") if part):
                if not re.match(r"^/Users/[^/]+/\.tb/artifacts/[^/]+/[^/]+$", destination):
                    continue
            action = action_for("本地产物", line, previous, markdown_link=bool(LABEL.search(line[:match.start(1)])))
            if action == "引用" and generated_files and re.match(r"^\s*- ", line):
                action = "创建"
            if action != "引用":
                artifacts.append(Artifact("本地产物", destination, destination.rsplit("/", 1)[-1], destination, action, source))
        if line.strip():
            previous = line.strip()
    return artifacts


def render_artifacts(items: list[Artifact]) -> str:
    best = {}
    priority = {"创建": 2, "更新": 1, "引用": 0}
    for item in items:
        current = best.get(item.key)
        if current is None or priority[item.action] > priority[current.action]:
            best[item.key] = item
    rows = sorted(best.values(), key=lambda item: (-priority[item.action], item.kind, item.label))
    counts = Counter(item.kind for item in rows if item.action == "创建")
    totals = " · ".join(f"{kind} {counts[kind]} 个" for kind in ("PR", "文档", "表格", "仪表盘", "本地产物"))
    updated = Counter(item.kind for item in rows if item.action == "更新")
    updates = " · ".join(f"{kind} {updated[kind]} 个" for kind in ("PR", "文档", "表格", "仪表盘", "本地产物") if updated[kind])
    body = [
        "**会话中明确记录创建且有地址** · " + totals,
        "**明确更新** · " + (updates or "没有带地址的更新记录"),
        "按产物地址去重。只提及或核对的链接列为引用；云端创建记录以会话所载证据为准。",
        "",
    ]
    for item in rows:
        label = item.label.translate(str.maketrans("[]", "［］"))
        body.append(f"- **{item.action} · {item.kind}** [{label}](<{item.destination}>) · [[{item.source}|会话证据]]")
    return "\n".join(body)
