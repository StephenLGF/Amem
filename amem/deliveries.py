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
CREATED = re.compile(r"已(?:经)?(?:成功)?(?:创建|新建|生成|发起|开出)|(?:创建|新建|生成|发起|新增|产出|开出)了|(?:创建|新建|发起)成功|\b(?:created|opened|generated)\b", re.I)
UPDATED = re.compile(r"已(?:经)?(?:成功)?(?:更新|同步|补齐|补充|回填|写入|修订)|(?:更新|同步|回填|补齐|修订|写入)了|已[^。\n]{0,12}写入了|\bupdated\b", re.I)
NEGATED = re.compile(
    r"未(?:成功)?(?:创建|新建|生成|发起|更新|回填|写入|同步|产出|搭建)"
    r"|没有(?:成功)?(?:创建|新建|生成|发起|更新|回填|写入|同步|产出|搭建)"
    r"|(?:不|无法|未能|没能|不曾|不会|不需要|无需|不用|尚未|还未|还没)\s*(?:创建|新建|生成|发起|更新|回填|写入|同步|产出|搭建)"
    r"|(?:待|拟|准备|计划|打算|将要|即将|会|需要|可以|尝试|正在)\s*(?:创建|新建|生成|发起|更新|回填|写入|同步|产出|搭建)"
    r"|(?:创建|新建|生成|发起|更新|回填|写入|同步|产出|搭建)(?:中|不了)"
    r"|\b(?:not|will|would|could|plan|planning|pending)\b", re.I)
FAILED = re.compile(
    r"(?:创建|新建|生成|发起|更新|回填|写入|同步|产出|搭建|开通)[^。！？；;\n]{0,8}?(?:失败|出错|报错|未成功|没有成功|不成功|中断|作废)"
    r"|(?:失败|未能|无法|没能|未成功|没有成功|不成功)[^。！？；;\n]{0,8}?(?:创建|新建|生成|发起|更新|回填|写入|同步|产出|搭建|开通)"
    r"|(?:创建|新建|生成|发起|更新|回填|写入|同步)(?:不了|未遂)", re.I)
REFERENCE = re.compile(
    r"(?:仅|只)(?:是)?(?:在)?[^。！？；;\n]{0,8}?(?:引用|提及|参考|核对|记录|列出|展示)"
    r"|仅供参考|(?:只|仅)(?:做|作|作为)?(?:引用|参考)", re.I)
THIRD_ACTOR = re.compile(
    r"(?:同事|对方|他人|别人|其他人|某人|用户|客户|同学|队友|第三方|外部(?:人员|团队)?|上游|合作方|负责人|开发者)"
    r"|\b(?:colleague|coworker|teammate|user|client|customer|they|third[- ]party)\b", re.I)
SELF_ACTOR = re.compile(r"(?:我|本人|我们|咱们|咱|你)(?:们)?|\b(?:i|we)\b", re.I)
VERB = re.compile(
    r"(?:已(?:经)?(?:成功)?)?(?:创建|新建|生成|发起|新增|产出|搭建|开通|开出|更新|同步|补齐|补充|回填|写入|修订)(?:了|成功)?"
    r"|\b(?:created|opened|generated|updated)\b", re.I)
CREATE_WORD = re.compile(r"创建|新建|生成|发起|新增|产出|搭建|开通|开出|created|opened|generated", re.I)
UPDATE_WORD = re.compile(r"更新|同步|补齐|补充|回填|写入|修订|updated", re.I)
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


def _verb_action(verb: str) -> str | None:
    if CREATE_WORD.search(verb):
        return "创建"
    if UPDATE_WORD.search(verb):
        return "更新"
    return None


CAUSATIVE = re.compile(r"(?:让|使|请|叫|帮|委托|要求|安排|指示|命令)")


def _actor_action(text: str, verb_start: int, verb: str) -> str | None:
    """Attribute the action to the actor nearest the verb.

    A third-party actor always means a citation.  When a third-party actor is
    followed by a causative word ("同事让我创建"), the action is still theirs.
    """
    last_third = None
    for match in THIRD_ACTOR.finditer(text[:verb_start]):
        last_third = match
    last_self = None
    for match in SELF_ACTOR.finditer(text[:verb_start]):
        last_self = match
    if last_self and (last_third is None or last_self.start() > last_third.start()):
        if last_third and CAUSATIVE.search(text[last_third.end():last_self.start()]):
            return "引用"
        return _verb_action(verb)
    if last_third:
        return "引用"
    return None


def _completed(verb: str, before: str) -> bool:
    if verb.startswith(("已", "成功")) or verb.endswith(("了", "成功")):
        return True
    if re.fullmatch(r"(?:created|opened|generated|updated)", verb, re.I):
        return True
    return bool(re.search(r"(?:已|已经|成功)[^。！？；，,;\n]{0,12}$", before))


def action_signal(text: str) -> str | None:
    """Return a locally supported action, or None when the text has no verb.

    Only the clause nearest the link is inspected.  A third-party subject,
    negation, failure or an unfinished action always degrades to a citation.
    """
    text = text.strip()
    if not text:
        return None
    last = None
    for match in VERB.finditer(text):
        last = match
    if last is None:
        return "引用" if REFERENCE.search(text) else None
    lead = text[max(0, last.start() - 6):last.start()]
    near = lead + last.group() + text[last.end():last.end() + 6]
    if REFERENCE.search(near) or FAILED.search(near) or NEGATED.search(near):
        return "引用"
    before = text[max(0, last.start() - 18):last.start()]
    actor = _actor_action(text, last.start(), last.group())
    if actor is not None:
        return actor
    if not _completed(last.group(), before):
        return "引用"
    return _verb_action(last.group())


def _last_sentence(text: str) -> str:
    return re.split(r"[。！？；;\n]", text)[-1]


def _last_clause(text: str) -> str:
    return re.split(r"[，,、]", text)[-1]


def _coordinated(text: str) -> bool:
    return bool(re.fullmatch(r"[\s和与及跟、并以及]*", text))


def _own_action_line(text: str) -> bool:
    """Whether a line can introduce the list immediately below it."""
    if THIRD_ACTOR.search(text) or REFERENCE.search(text) or FAILED.search(text) or NEGATED.search(text):
        return False
    return bool(CREATED.search(text) or UPDATED.search(text))


def action_for(kind: str, line: str, previous: str, *, markdown_link: bool,
               focus: str | None = None, intro: str = "") -> str:
    focus = focus if focus is not None else line
    sentence = _last_sentence(focus)
    clause = _last_clause(sentence)
    signal = action_signal(clause)
    if signal is None and _coordinated(clause):
        # "已创建 A 和/与/、 B" shares the action of the same sentence.
        signal = action_signal(sentence)
    evidence = clause
    if signal is None:
        # Use the previous line only when it is an explicit heading for links
        # directly below it, and never carry an intro across a blank line.
        heading = previous.strip()
        if heading.endswith((":", "：")) and not VERB.search(sentence):
            heading_signal = action_signal(heading)
            if heading_signal in ("创建", "更新") and KIND_TERMS[kind].search(heading):
                signal = heading_signal
                evidence = heading
            else:
                signal = "引用"
        else:
            signal = "引用"
    if signal in ("创建", "更新") and not markdown_link and kind != "本地产物" \
            and not KIND_TERMS[kind].search(evidence):
        signal = "引用"
    if signal == "引用" and intro:
        # A list intro is only valid inside its own contiguous list block.
        if kind == "仪表盘" and re.search(r"(?:新建|新增|创建|搭建).{0,40}仪表盘", intro):
            signal = "创建"
        elif kind == "表格" and re.search(r"(?:写入|回填|同步).{0,35}(?:多维表格|飞书表格|表格)", intro):
            signal = "更新"
    return signal or "引用"


def collect_artifacts(text: str, source: str) -> list[Artifact]:
    artifacts = []
    previous = ""
    block_intro = ""
    list_intro = ""
    in_list = False
    generated_files = False
    for line in redact_text(text).splitlines():
        stripped = line.strip()
        if not stripped:
            # A blank line ends both the paragraph and the list intro scope.
            previous = ""
            block_intro = ""
            list_intro = ""
            in_list = False
            continue
        if stripped.startswith("#"):
            generated_files = bool(re.search(r"生成的文档与产物|中间产物与核对报告", stripped))
            previous = ""
            block_intro = ""
            list_intro = ""
            in_list = False
        is_item = bool(re.match(r"^\s{0,3}(?:[-*+]|\d+\.)\s+", line))
        if is_item:
            if not in_list:
                in_list = True
                list_intro = block_intro
        elif not (in_list and line[:1].isspace()):
            if in_list:
                in_list = False
                list_intro = ""
            # A paragraph line between an action statement and a list ends the
            # intro scope; only the line immediately above a list may introduce it.
            block_intro = ""
        if _own_action_line(stripped):
            # Per-item actions stay with that item; they must not become the
            # intro for later links in the same list.
            block_intro = stripped
        for match in URL.finditer(line):
            classified = classify_url(match[0])
            if classified is None:
                continue
            kind, key, destination = classified
            title = LABEL.search(line[:match.start()])
            list_label = re.match(r"^-\s+\*\*(.*?)\*\*[:：]?\s*$", previous)
            label = title[1] if title else (list_label[1] if list_label else destination.split("?")[0].split("/")[-1])
            action = action_for(kind, line, previous, markdown_link=bool(title),
                                focus=line[:match.start()], intro=list_intro if in_list else "")
            artifacts.append(Artifact(kind, key, label, destination, action, source))
        for match in LOCAL.finditer(line):
            destination = unquote(match[1].removeprefix("file://"))
            if any(part.startswith(".") for part in destination.split("/") if part):
                if not re.match(r"^/Users/[^/]+/\.tb/artifacts/[^/]+/[^/]+$", destination):
                    continue
            action = action_for("本地产物", line, previous, markdown_link=bool(LABEL.search(line[:match.start(1)])),
                                focus=line[:match.start(1)], intro=list_intro if in_list else "")
            if action == "引用" and generated_files and re.match(r"^\s*- ", line) \
                    and action_signal(_last_clause(_last_sentence(line))) != "引用":
                action = "创建"
            if action != "引用":
                artifacts.append(Artifact("本地产物", destination, destination.rsplit("/", 1)[-1], destination, action, source))
        if stripped:
            previous = stripped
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
