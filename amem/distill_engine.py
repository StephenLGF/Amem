"""Evidence-validated chunk extraction and durable distillation orchestration."""

from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from itertools import islice
from pathlib import Path

from amem.llm import ModelError
from amem.queue_repo import pending_source_sql

CHUNK_SIZE = 12_000
CHUNKS_PER_ROUND = 2
_CHUNK_SIZE_ENV = "AMEM_DISTILL_CHUNK_SIZE"
_CHUNKS_PER_ROUND_ENV = "AMEM_DISTILL_MAX_CHUNKS"


def _positive_environment_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _configured_chunk_size() -> int:
    return _positive_environment_int(_CHUNK_SIZE_ENV, CHUNK_SIZE)


def _configured_chunk_budget() -> int | None:
    if os.environ.get(_CHUNKS_PER_ROUND_ENV) == "-1":
        return None
    return _positive_environment_int(_CHUNKS_PER_ROUND_ENV, CHUNKS_PER_ROUND)


def _chunks(text: str, size: int = CHUNK_SIZE):
    if size < 1:
        raise ValueError("分块大小必须为正整数")
    while len(text) > size:
        end = text.rfind("\n", 0, size)
        if end == 0 or end < size // 2:
            end = size
        yield text[:end]
        text = text[end:]
    if text:
        yield text


_SUMMARY_EVIDENCE_OVERLAP_ENV = "AMEM_SUMMARY_EVIDENCE_MIN_OVERLAP"
# Midpoint of the measured unrelated maximum (0.125) and supported natural-language
# minimum (0.4375). Code-heavy pairs use the technical grounding criterion below.
# The measured populations and replay are recorded in docs/evidence-check-audit-20261214.json.
_SUMMARY_EVIDENCE_DEFAULT_OVERLAP = 0.28125
# CJK bigrams gate only anchor-free summaries backed by natural-language evidence.
# Technical/structured pairs are admitted by literal anchors and same-proposition
# polarity; their overlap remains on every rejection record as a diagnostic.
_NATURAL_LANGUAGE_MIN_CJK = 8
_NATURAL_LANGUAGE_MIN_CJK_RATIO = 0.35
_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_NUMBER_OR_DATE = re.compile(
    r"\d{4}(?:\s*年\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?"
    r"|\s*[-/.]\s*\d{1,2}(?:\s*[-/.]\s*\d{1,2})?)"
    r"|\d{1,2}\s*月\s*\d{1,2}\s*日"
    r"|(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:\s*[%％])?"
)
_ENGLISH_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[._-][A-Za-z0-9]+)*")
# Generic extraction-result wording is English prose, not a technical identifier.
# Actual tool names, options, paths, and proper names never use this exemption.
_ENGLISH_PROSE_TOKENS = frozenset({"fact", "facts"})
_PATH_ANCHOR = re.compile(
    r"(?<![A-Za-z0-9_])(?:/(?:[A-Za-z0-9_.~+-]+/)*[A-Za-z0-9_.~+-]+"
    r"|(?:[A-Za-z0-9_.~+-]+/)+[A-Za-z0-9_.~+-]+)"
)
_COMMAND_OPTION_ANCHOR = re.compile(r"(?<![A-Za-z0-9_])--?[A-Za-z][A-Za-z0-9-]*")
_ENGLISH_DIRECTION = {
    "cancel": re.compile(r"\bcancell?(?:ed|ing|s)?\b", re.I),
    "restore": re.compile(r"\b(?:restor(?:e|ed|es|ing)|resum(?:e|ed|es|ing))\b", re.I),
    "stop": re.compile(r"\bstop(?:s|ped|ping)?\b", re.I),
    "failure": re.compile(r"\bfail(?:s|ed|ing|ure)?\b", re.I),
    "success": re.compile(r"\b(?:succeed(?:s|ed|ing)?|success(?:ful|fully|es)?)\b", re.I),
}
_CHINESE_DIRECTION_ENGLISH = {
    "取消": ("cancel",), "撤销": ("cancel",), "恢复": ("restore",),
    "停止": ("stop",), "终止": ("stop",),
    "失败": ("failure",), "成功": ("success",),
}
_ENGLISH_DIRECTION_CHINESE = {
    "cancel": ("取消", "撤销"), "restore": ("恢复",),
    "stop": ("停止", "终止"), "failure": ("失败",), "success": ("成功",),
}
_STRUCTURED_FIELD_SUMMARIES = (
    (
        re.compile(
            r"(?P<prefix>.*?)任务(?:记录)?"
            r"(?:状态\s*(?:为|是)|已标记\s*(?:为|是))\s*"
            r"(?P<value>[A-Za-z][A-Za-z0-9_-]*)"
            r"(?P<completion>[，,]\s*即(?:已经)?完成)?[。.]?"
        ),
        "status",
    ),
    (
        re.compile(
            r".*?审查(?:的)?结论\s*(?:为|是)\s*"
            r"(?P<value>[A-Za-z][A-Za-z0-9_-]*)[。.]?"
        ),
        "verdict",
    ),
    (
        re.compile(
            r"工作目录\s*(?:为|是)\s*"
            r"(?P<value>/[A-Za-z0-9_.~+/-]+)[。.]?"
        ),
        "workspace",
    ),
)
_STRUCTURED_OR_COMMAND_EVIDENCE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_.-]*['\"]?\s*[:=]\s*"
    r"|(?<![A-Za-z0-9_])--?[A-Za-z][A-Za-z0-9-]*"
    r"|[A-Za-z0-9_.-]+/[A-Za-z0-9_./+-]+"
    r"|\b(?:true|false|null)\b"
    r"|\b\d+\.\d+(?:\.\d+)*\b",
    re.I,
)
_STRUCTURED_ALLOWED_VALUE = re.compile(
    r"(?<![A-Za-z0-9_])['\"]?allowed['\"]?\s*[:=]\s*['\"]?"
    r"(?P<value>true|false)['\"]?(?![A-Za-z0-9_-])",
    re.I,
)
_ONLY_ALLOWED = re.compile(r"(?:仅|只)允许(?P<values>\s*[A-Za-z0-9][A-Za-z0-9_./+-]*)")
_ONLY_VALUES = re.compile(r"仅(?!允许)(?P<values>\s*[A-Za-z0-9][A-Za-z0-9_./+-]*)")
_EVIDENCE_BILINGUAL_TERMS = {
    "allowed": ("放行", "允许通过"),
    "baseline": ("基线",),
    "capture": ("采集",),
    "change": ("改动", "修改"),
    "changes": ("改动", "修改"),
    "determinate": ("可判定",),
    "done": ("已完成", "完成"),
    "finished": ("完成时间",),
    "inconclusive": ("不可判定",),
    "ok": ("通过",),
    "review": ("审查", "评审"),
    "status": ("状态",),
    "step": ("步骤",),
    "test": ("测试",),
    "tests": ("测试",),
    "unittest": ("测试",),
    "verdict": ("审查结论", "结论"),
    "write": ("写", "写入"),
}
# Each pair describes one direction family. Negative prefixes are handled separately,
# so forms such as 不关闭 and not off retain their effective positive direction.
_CHINESE_DIRECTION_PAIRS = (
    (re.compile(r"开启|打开"), re.compile(r"关闭")),
    (re.compile(r"启用"), re.compile(r"禁用|停用")),
    (re.compile(r"允许"), re.compile(r"禁止|拒绝")),
    (re.compile(r"支持"), re.compile(r"反对")),
    (re.compile(r"修复"), re.compile(r"损坏|破坏")),
    # Only an explicitly continuing publication is the counterpart of cancellation;
    # the noun 发布 in 发布流程 or 发布负责人 does not assert any polarity.
    (re.compile(r"(?:每周[一二三四五六日天]|定期|持续|照常)\s*发布"), re.compile(r"取消|终止")),
    (re.compile(r"(?<!取消)上线"), re.compile(r"下线|取消")),
    (re.compile(r"可用"), re.compile(r"不可用")),
    (re.compile(r"恢复"), re.compile(r"停止")),
)
_ENGLISH_DIRECTION_PAIRS = (
    (re.compile(r"\bon\b", re.I), re.compile(r"\boff\b", re.I)),
    (re.compile(r"\benabl(?:e|es|ed|ing)\b", re.I),
     re.compile(r"\bdisabl(?:e|es|ed|ing)\b", re.I)),
    (re.compile(r"\btrue\b", re.I), re.compile(r"\bfalse\b", re.I)),
    (re.compile(r"\byes\b", re.I), re.compile(r"\bno\b", re.I)),
    (re.compile(r"\bactiv(?:e|at(?:e|es|ed|ing))\b", re.I),
     re.compile(r"\b(?:inactiv(?:e|at(?:e|es|ed|ing))|deactivat(?:e|es|ed|ing))\b", re.I)),
    (re.compile(r"\bopen(?:s|ed|ing)?\b", re.I),
     re.compile(r"\bclos(?:e|es|ed|ing)\b", re.I)),
    (re.compile(r"\ballow(?:s|ed|ing)?\b", re.I),
     re.compile(r"\bden(?:y|ies|ied|ying)\b", re.I)),
)
_SUMMARY_EVIDENCE_MESSAGES = {
    "missing_literal": "摘要包含证据未逐字支持的数字、日期、百分比、英文专名或技术标识符",
    "low_cjk_overlap": "摘要与证据的 CJK 双字重合度不足",
    "unsupported_direction": "摘要与证据对同一命题出现相反极性",
}


class _SummaryEvidenceError(ModelError):
    def __init__(self, reason: str, diagnostics: dict | None = None):
        self.reason = reason
        self.diagnostics = dict(diagnostics or {})
        self.cjk_overlap = self.diagnostics.get("cjk_overlap")
        super().__init__(_SUMMARY_EVIDENCE_MESSAGES[reason])


def _summary_overlap_threshold() -> float:
    try:
        configured = float(os.environ.get(
            _SUMMARY_EVIDENCE_OVERLAP_ENV, str(_SUMMARY_EVIDENCE_DEFAULT_OVERLAP)
        ))
        if not math.isfinite(configured):
            raise ValueError
    except ValueError:
        configured = _SUMMARY_EVIDENCE_DEFAULT_OVERLAP
    # The measured threshold is a floor: configuration may tighten, never relax it.
    return min(0.9, max(_SUMMARY_EVIDENCE_DEFAULT_OVERLAP, configured))


def _cjk_characters(text: str) -> str:
    return "".join(_CJK_RUN.findall(text))


def _cjk_bigrams(text: str) -> set[str]:
    characters = _cjk_characters(text)
    return {characters[index:index + 2] for index in range(len(characters) - 1)}


def _is_english_direction_token(token: str) -> bool:
    return any(
        pattern.fullmatch(token)
        for pattern in _ENGLISH_DIRECTION.values()
    ) or any(
        pattern.fullmatch(token)
        for pair in _ENGLISH_DIRECTION_PAIRS
        for pattern in pair
    )


def _cjk_overlap_applicable(evidence: str) -> bool:
    """Whether CJK bigram overlap measures this evidence's content type."""
    cjk_count = len(_cjk_characters(evidence))
    visible_count = len(re.sub(r"\s+", "", evidence))
    return (
        cjk_count >= _NATURAL_LANGUAGE_MIN_CJK
        and visible_count > 0
        and cjk_count / visible_count >= _NATURAL_LANGUAGE_MIN_CJK_RATIO
    )


def _structured_summary_supported(summary: str, evidence: str) -> bool:
    """Accept a whole Chinese field/value rendering, including its task subject."""
    for pattern, key in _STRUCTURED_FIELD_SUMMARIES:
        match = pattern.fullmatch(summary.strip())
        if match is None:
            continue
        value = match.group("value")
        if key == "status":
            prefix = match.group("prefix").strip()
            generic_prefix = prefix in {"", "该", "此", "该提炼", "本", "本提炼"}
            technical_prefix = re.fullmatch(r"[A-Za-z0-9_.:/+-]+", prefix) is not None
            grounded_chinese_prefix = bool(prefix) and prefix in evidence
            project_match = re.fullmatch(
                r"项目\s*(?P<value>[A-Za-z0-9_.:/+-]+)\s*的?", prefix
            )
            grounded_project_prefix = project_match is not None and re.search(
                rf"(?<![A-Za-z0-9_])['\"]?project['\"]?\s*[:=]\s*['\"]?"
                rf"{re.escape(project_match.group('value'))}['\"]?(?![A-Za-z0-9_-])",
                evidence,
                re.I,
            ) is not None
            if (not generic_prefix and not technical_prefix
                    and not grounded_chinese_prefix and not grounded_project_prefix):
                return False
        if match.groupdict().get("completion") and value.casefold() != "done":
            return False
        field_value = re.compile(
            rf"(?<![A-Za-z0-9_])['\"]?{key}['\"]?\s*[:=]\s*['\"]?{re.escape(value)}['\"]?"
            rf"(?![A-Za-z0-9_-])",
            re.I,
        )
        return field_value.search(evidence) is not None
    return False


def _structured_legacy_qualifier_tokens(summary: str, evidence: str) -> set[str]:
    """Keep the recorded lowercase task-slug qualifier on exact field summaries.

    The field/value itself is still matched by _structured_summary_supported;
    numbers, paths, options, uppercase names, and every non-qualifier token remain
    ordinary mandatory anchors. This is the narrow after_2 replay compatibility
    form, not a general permission to omit identifiers from evidence.
    """
    if not _structured_summary_supported(summary, evidence):
        return set()
    for pattern, _ in _STRUCTURED_FIELD_SUMMARIES:
        match = pattern.fullmatch(summary.strip())
        if match is None:
            continue
        prefix = (match.groupdict().get("prefix") or "").strip()
        if re.fullmatch(r"[a-z0-9_.:/+-]+", prefix):
            return {item.group() for item in _ENGLISH_TOKEN.finditer(prefix)}
    return set()


def _canonical_english_token(token: str) -> str:
    return token.casefold().replace("-", "_")


def _canonical_english_tokens(text: str) -> set[str]:
    tokens = {
        _canonical_english_token(match.group())
        for match in _ENGLISH_TOKEN.finditer(text)
    }
    # A task slug may name the delivered module without repeating its extension.
    tokens.update(
        re.sub(r"\.(?:py|md|jsonl?|txt|sh|zstd)$", "", token)
        for token in tuple(tokens)
    )
    return tokens


def _supported_evidence_bigrams(evidence: str) -> set[str]:
    evidence_tokens = {match.group().casefold() for match in _ENGLISH_TOKEN.finditer(evidence)}
    components = evidence_tokens | {
        component
        for token in evidence_tokens
        for component in re.split(r"[._-]", token)
    }
    translated_bigrams = {
        term[index:index + 2]
        for component in components
        for term in _EVIDENCE_BILINGUAL_TERMS.get(component, ())
        for index in range(len(term) - 1)
    }
    return _cjk_bigrams(evidence) | translated_bigrams


def _technical_anchors(text: str) -> set[str]:
    return {
        match.group().casefold()
        for match in _ENGLISH_TOKEN.finditer(text)
        if re.search(r"[0-9._-]", match.group())
    }


def _technical_paraphrase_supported(summary: str, evidence: str) -> bool:
    """Ground technical clauses without lowering the normal overlap threshold.

    Exact English identifier components can support their explicit Chinese
    translations (for example, capture_step_baseline -> 采集/步骤/基线).
    Otherwise a low-overlap clause needs two exact technical tokens and two
    shared CJK bigrams. Every summary English token must occur in evidence.
    """
    evidence_bigrams = _cjk_bigrams(evidence)
    evidence_tokens = {match.group().casefold() for match in _ENGLISH_TOKEN.finditer(evidence)}
    summary_tokens = {match.group().casefold() for match in _ENGLISH_TOKEN.finditer(summary)}
    if not summary_tokens <= evidence_tokens:
        return False
    supported_bigrams = _supported_evidence_bigrams(evidence)
    clauses = [clause for clause in re.split(r"[；;。！？!?]", summary) if _cjk_bigrams(clause)]
    if not clauses:
        return False
    for clause in clauses:
        bigrams = _cjk_bigrams(clause)
        shared = bigrams & evidence_bigrams
        if len(shared) / len(bigrams) >= _summary_overlap_threshold():
            continue
        if len(bigrams & supported_bigrams) / len(bigrams) >= _summary_overlap_threshold():
            continue
        anchors = _technical_anchors(clause)
        if len(anchors) < 2 or not anchors <= evidence_tokens or len(shared) < 2:
            return False
    return True


def _low_natural_language_summary_supported(summary: str, evidence: str) -> bool:
    """Ground a technical paraphrase without scoring unnatural CJK bigrams.

    Exact field/value renderings are handled first. Other clauses must end in a
    substantial Chinese predicate anchored by the evidence or by a bilingual
    rendering of one of its technical identifiers. This still rejects a clause
    that merely shares a path or status token and then invents an unrelated act.
    """
    if _structured_summary_supported(summary, evidence):
        return True
    if any(pattern.fullmatch(summary.strip()) for pattern, _ in _STRUCTURED_FIELD_SUMMARIES):
        return False
    supported_bigrams = _supported_evidence_bigrams(evidence)
    if _normalized_supported_only_allow(summary, evidence) != summary:
        # An identical evidence allowlist written as 仅 X supports 只允许 X.
        supported_bigrams |= _cjk_bigrams("只允许")
    clauses = [clause for clause in re.split(r"[；;。！？!?]", summary) if _cjk_bigrams(clause)]
    if not clauses:
        return False
    for clause in clauses:
        terminal_runs = [
            run for run in _CJK_RUN.findall(clause)
            if len(_cjk_bigrams(run)) > 0
        ]
        if not terminal_runs:
            return False
        if not (_cjk_bigrams(terminal_runs[-1]) & supported_bigrams):
            return False
    return True


def _normalized_supported_only_allow(summary: str, evidence: str) -> str:
    """Normalize 仅允许 X to 仅 X only when evidence has the identical X."""
    evidence_values = {
        re.sub(r"\s+", "", match.group("values")).casefold()
        for match in _ONLY_VALUES.finditer(evidence)
    }

    def replace(match: re.Match) -> str:
        value = re.sub(r"\s+", "", match.group("values")).casefold()
        if value in evidence_values:
            return "仅" + match.group("values")
        return match.group()

    return _ONLY_ALLOWED.sub(replace, summary)


def _summary_technical_anchors(summary: str) -> set[str]:
    """Return literal anchors whose presence must be provable from evidence."""
    return {
        match.group()
        for pattern in (
            _NUMBER_OR_DATE, _PATH_ANCHOR, _COMMAND_OPTION_ANCHOR, _ENGLISH_TOKEN,
        )
        for match in pattern.finditer(summary)
    }


def _direction_anchor_supported(token: str, evidence: str) -> bool:
    """Let direction morphology reach polarity checks without weakening literals."""
    outcome_groups = (
        (
            (_ENGLISH_DIRECTION["success"], _ENGLISH_DIRECTION["failure"]),
            ("成功", "失败"),
        ),
        (
            (_ENGLISH_DIRECTION["restore"], _ENGLISH_DIRECTION["stop"]),
            ("恢复", "停止", "终止"),
        ),
        (
            (_ENGLISH_DIRECTION["cancel"],),
            ("取消", "撤销"),
        ),
    )
    for patterns, chinese_roots in outcome_groups:
        if any(pattern.fullmatch(token) for pattern in patterns):
            if any(pattern.search(evidence) for pattern in patterns):
                return True
            if any(root in evidence for root in chinese_roots):
                return True
    chinese_pairs = (
        (("开启", "打开"), ("关闭",)),
        (("启用",), ("禁用", "停用")),
        ((), ()),  # Boolean literals require literal evidence, not a Chinese paraphrase.
        ((), ()),
        (("开启", "启用"), ("关闭", "禁用", "停用")),
        (("开启", "打开"), ("关闭",)),
        (("允许",), ("禁止", "拒绝")),
    )
    for (positive, negative), (positive_chinese, negative_chinese) in zip(
            _ENGLISH_DIRECTION_PAIRS, chinese_pairs):
        if positive.fullmatch(token) or negative.fullmatch(token):
            if positive.search(evidence) or negative.search(evidence):
                return True
            if any(root in evidence for root in positive_chinese + negative_chinese):
                return True
    return False


def _has_literal_mismatch(summary: str, evidence: str,
                          ignored_english_tokens: set[str] | None = None) -> bool:
    ignored_english_tokens = ignored_english_tokens or set()
    if any(match.group() not in evidence for match in _NUMBER_OR_DATE.finditer(summary)):
        return True
    # A path is one anchor, not an unordered bag of path components.
    if any(match.group() not in evidence for match in _PATH_ANCHOR.finditer(summary)):
        return True
    if any(match.group() not in evidence for match in _COMMAND_OPTION_ANCHOR.finditer(summary)):
        return True
    evidence_tokens = _canonical_english_tokens(evidence)
    for match in _ENGLISH_TOKEN.finditer(summary):
        token = match.group()
        if token in ignored_english_tokens:
            continue
        if token.casefold() in _ENGLISH_PROSE_TOKENS:
            continue
        if _canonical_english_token(token) in evidence_tokens:
            continue
        if (any(character.isupper() for character in token)
                and not _is_english_direction_token(token)):
            # Proper names and acronyms remain case-sensitive whole tokens.
            exact_token = re.compile(
                rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])"
            )
            if exact_token.search(evidence) is None:
                return True
        if _is_english_direction_token(token) and _direction_anchor_supported(token, evidence):
            continue
        return True
    return False


def _summary_evidence_diagnostics(summary: str, evidence: str) -> dict:
    summary_bigrams = _cjk_bigrams(summary)
    overlap = (
        len(summary_bigrams & _cjk_bigrams(evidence)) / len(summary_bigrams)
        if summary_bigrams else 0.0
    )
    natural_language = _cjk_overlap_applicable(evidence)
    anchors = _summary_technical_anchors(summary)
    return {
        "cjk_overlap": overlap,
        "cjk_overlap_threshold": _summary_overlap_threshold(),
        "cjk_overlap_applicable": natural_language,
        "cjk_overlap_gate": not anchors and natural_language,
        "technical_anchor_count": len(anchors),
    }


_CHINESE_NEGATION_ADVERBS = (
    "显式", "明确", "默认", "直接", "自动", "主动", "强行", "完全",
    "再次", "再", "仍然", "仍", "被", "误", "已经", "已", "会", "能", "可", "曾",
)
_CHINESE_NEGATION_PATTERN = re.compile(
    r"(?:不再|未曾|没有|并未|并非|未能|不会|不|未|无)"
    r"(?:" + "|".join(_CHINESE_NEGATION_ADVERBS) + r")*\s*$"
)


def _chinese_polarity(text: str, start: int) -> str:
    # Negation may be separated from its predicate by adverbs: 未显式关闭.
    prefix = text[max(0, start - 24):start]
    return "negative" if _CHINESE_NEGATION_PATTERN.search(prefix) else "positive"


def _english_polarity(text: str, start: int) -> str:
    prefix = text[max(0, start - 12):start]
    return "negative" if re.search(r"(?:not|never|no|n't)\s*$", prefix, re.I) else "positive"


def _paired_direction_polarity(base: str, text: str, start: int, contextual_polarity) -> str:
    if contextual_polarity(text, start) == "negative":
        return "positive" if base == "negative" else "negative"
    return base


_DIRECTION_SUBJECT_ASPECT = re.compile(
    r"已于|已经|正在|永久|目前|现在|今天|昨日|默认|显式|明确|仍然|仍|已|仅|只"
)
_DIRECTION_SUBJECT_PUNCTUATION = re.compile(r"[\s`‘’“”\"'：:，,、（）()\[\]{}]+")
_DIRECTION_SUBJECT_TRAILING_MODIFIER = re.compile(r"(?:结论为|成功|失败|发布)$")


def _normalized_direction_subject(text: str, start: int) -> str:
    boundary = max(text.rfind(mark, 0, start) for mark in "；;。！？!?\n")
    prefix = text[boundary + 1:start]
    # Remove only trailing negators; a 不 inside a subject such as 不同 is lexical.
    previous = None
    while previous != prefix:
        previous = prefix
        prefix = _CHINESE_NEGATION_PATTERN.sub("", prefix)
        prefix = re.sub(r"(?:not|never|no|n't)\s*$", "", prefix, flags=re.I)
    prefix = _DIRECTION_SUBJECT_ASPECT.sub("", prefix)
    return _DIRECTION_SUBJECT_PUNCTUATION.sub("", prefix).casefold()


def _same_direction_subject(summary: str, summary_start: int,
                            evidence: str, evidence_start: int) -> bool:
    summary_subject = _normalized_direction_subject(summary, summary_start)
    evidence_subject = _normalized_direction_subject(evidence, evidence_start)
    if summary_subject == evidence_subject:
        return True
    # Strip only explicit trailing modifiers: the field wrapper 结论为, outcome
    # adverbs 成功/失败, and the nominalized publication predicate 发布. The
    # remaining subjects must be nonempty and exactly equal, never contained.
    summary_subject = _DIRECTION_SUBJECT_TRAILING_MODIFIER.sub("", summary_subject)
    evidence_subject = _DIRECTION_SUBJECT_TRAILING_MODIFIER.sub("", evidence_subject)
    return bool(summary_subject and evidence_subject) and summary_subject == evidence_subject


def _has_paired_direction_mismatch(summary: str, evidence: str, pairs, contextual_polarity) -> bool:
    for positive, negative in pairs:
        patterns = ((positive, "positive"), (negative, "negative"))
        evidence_occurrences = [
            (match.start(), _paired_direction_polarity(base, evidence, match.start(), contextual_polarity))
            for pattern, base in patterns
            for match in pattern.finditer(evidence)
        ]
        for pattern, base in patterns:
            for match in pattern.finditer(summary):
                polarity = _paired_direction_polarity(base, summary, match.start(), contextual_polarity)
                matching_polarities = {
                    other_polarity
                    for evidence_start, other_polarity in evidence_occurrences
                    if _same_direction_subject(summary, match.start(), evidence, evidence_start)
                }
                if matching_polarities and polarity not in matching_polarities:
                    return True
    return False


_SUPPORTED_DIRECTION_ENUM = re.compile(
    r"(?<![A-Za-z0-9_])(?P<negative>un)?supported_direction\b", re.I
)


def _has_only_allow_scope_mismatch(summary: str, evidence: str) -> bool:
    evidence_values = {
        re.sub(r"\s+", "", match.group("values")).casefold()
        for pattern in (_ONLY_VALUES, _ONLY_ALLOWED)
        for match in pattern.finditer(evidence)
    }
    if not evidence_values:
        return False
    return any(
        re.sub(r"\s+", "", match.group("values")).casefold() not in evidence_values
        for match in _ONLY_ALLOWED.finditer(summary)
    )


def _support_direction_occurrences(text: str) -> list[tuple[int, str]]:
    occurrences = [
        (match.start(), _chinese_polarity(text, match.start()))
        for match in re.finditer("支持方向", text)
    ]
    for match in _SUPPORTED_DIRECTION_ENUM.finditer(text):
        polarity = "negative" if match.group("negative") else "positive"
        if _english_polarity(text, match.start()) == "negative":
            polarity = "positive" if polarity == "negative" else "negative"
        occurrences.append((match.start(), polarity))
    return occurrences


def _success_outcome_occurrences(text: str) -> list[tuple[int, str]]:
    """Normalize 成功/success and 失败/failure to one bilingual outcome."""
    patterns = (
        (re.compile("成功"), _chinese_polarity, False),
        (re.compile("失败"), _chinese_polarity, True),
        (_ENGLISH_DIRECTION["success"], _english_polarity, False),
        (_ENGLISH_DIRECTION["failure"], _english_polarity, True),
    )
    occurrences = []
    for pattern, contextual_polarity, is_failure in patterns:
        for match in pattern.finditer(text):
            polarity = contextual_polarity(text, match.start())
            if is_failure:
                polarity = "positive" if polarity == "negative" else "negative"
            occurrences.append((match.start(), polarity))
    return occurrences


def _has_scoped_polarity_mismatch(summary: str, evidence: str,
                                  summary_occurrences, evidence_occurrences) -> bool:
    for summary_start, summary_polarity in summary_occurrences:
        matching_polarities = {
            evidence_polarity
            for evidence_start, evidence_polarity in evidence_occurrences
            if _same_direction_subject(summary, summary_start, evidence, evidence_start)
        }
        if matching_polarities and summary_polarity not in matching_polarities:
            return True
    return False


def _equivalent_direction_predicate_supported(summary: str, evidence: str) -> bool:
    """Accept a whole-clause direction paraphrase only at matching polarity."""
    for positive, negative in _CHINESE_DIRECTION_PAIRS:
        summary_occurrences = [
            (match, base)
            for pattern, base in ((positive, "positive"), (negative, "negative"))
            for match in pattern.finditer(summary)
            if not summary[match.end():].strip("。. ")
        ]
        for summary_match, base in summary_occurrences:
            summary_polarity = _paired_direction_polarity(
                base, summary, summary_match.start(), _chinese_polarity,
            )
            for pattern, evidence_base in ((positive, "positive"), (negative, "negative")):
                for evidence_match in pattern.finditer(evidence):
                    evidence_polarity = _paired_direction_polarity(
                        evidence_base, evidence, evidence_match.start(), _chinese_polarity,
                    )
                    if (summary_polarity == evidence_polarity
                            and _same_direction_subject(
                                summary, summary_match.start(), evidence, evidence_match.start()
                            )):
                        return True
    return False


def _has_direction_mismatch(summary: str, evidence: str) -> bool:
    # Differing exhaustive allowlists are a concrete contradiction even though
    # 仅 X does not spell out the word 允许. An absent allowlist proves nothing.
    if _has_only_allow_scope_mismatch(summary, evidence):
        return True
    release_evidence = [
        (match.start(), _paired_direction_polarity("positive", evidence, match.start(), _chinese_polarity))
        for match in re.finditer("放行", evidence)
    ]
    structured_release_polarities = {
        "positive" if match.group("value").casefold() == "true" else "negative"
        for match in _STRUCTURED_ALLOWED_VALUE.finditer(evidence)
    }
    for match in re.finditer("放行", summary):
        polarity = _paired_direction_polarity("positive", summary, match.start(), _chinese_polarity)
        if _has_scoped_polarity_mismatch(
                summary, evidence, [(match.start(), polarity)], release_evidence):
            return True
        # A bare allowed=false field is itself the same release predicate.
        if structured_release_polarities and polarity not in structured_release_polarities:
            return True
    paired_summary = _normalized_supported_only_allow(summary, evidence)
    if (_has_paired_direction_mismatch(paired_summary, evidence, _CHINESE_DIRECTION_PAIRS, _chinese_polarity)
            or _has_paired_direction_mismatch(paired_summary, evidence, _ENGLISH_DIRECTION_PAIRS, _english_polarity)):
        return True
    if _has_scoped_polarity_mismatch(
            summary, evidence,
            _support_direction_occurrences(summary), _support_direction_occurrences(evidence)):
        return True
    if _has_scoped_polarity_mismatch(
            summary, evidence,
            _success_outcome_occurrences(summary), _success_outcome_occurrences(evidence)):
        return True
    for root in ("取消", "撤销", "恢复", "停止", "终止"):
        for match in re.finditer(re.escape(root), summary):
            polarity = _chinese_polarity(summary, match.start())
            evidence_occurrences = [
                (item.start(), _chinese_polarity(evidence, item.start()))
                for item in re.finditer(re.escape(root), evidence)
            ]
            for name in _CHINESE_DIRECTION_ENGLISH[root]:
                pattern = _ENGLISH_DIRECTION[name]
                evidence_occurrences.extend(
                    (item.start(), _english_polarity(evidence, item.start()))
                    for item in pattern.finditer(evidence)
                )
            if _has_scoped_polarity_mismatch(
                    summary, evidence, [(match.start(), polarity)], evidence_occurrences):
                return True
    for name, pattern in _ENGLISH_DIRECTION.items():
        for match in pattern.finditer(summary):
            polarity = _english_polarity(summary, match.start())
            evidence_occurrences = [
                (item.start(), _english_polarity(evidence, item.start()))
                for item in pattern.finditer(evidence)
            ]
            for root in _ENGLISH_DIRECTION_CHINESE[name]:
                evidence_occurrences.extend(
                    (item.start(), _chinese_polarity(evidence, item.start()))
                    for item in re.finditer(re.escape(root), evidence)
                )
            if _has_scoped_polarity_mismatch(
                    summary, evidence, [(match.start(), polarity)], evidence_occurrences):
                return True
    return False


def _validate_summary_evidence(summary: str, evidence: str) -> None:
    diagnostics = _summary_evidence_diagnostics(summary, evidence)
    if _has_literal_mismatch(
            summary, evidence, _structured_legacy_qualifier_tokens(summary, evidence)):
        raise _SummaryEvidenceError("missing_literal", diagnostics)
    if (any(pattern.fullmatch(summary.strip()) for pattern, _ in _STRUCTURED_FIELD_SUMMARIES)
            and not _structured_summary_supported(summary, evidence)):
        # A field value cannot manufacture an otherwise absent explicit subject.
        raise _SummaryEvidenceError("missing_literal", diagnostics)
    # A proven contradiction on the same subject/predicate is always specific.
    if _has_direction_mismatch(summary, evidence):
        raise _SummaryEvidenceError("unsupported_direction", diagnostics)
    if diagnostics["cjk_overlap_gate"]:
        summary_bigrams = _cjk_bigrams(summary)
        if summary_bigrams:
            if diagnostics["cjk_overlap"] >= diagnostics["cjk_overlap_threshold"]:
                return
            raise _SummaryEvidenceError("low_cjk_overlap", diagnostics)
        # Keep fully non-CJK facts usable, but still ground a lone CJK character.
        characters = _cjk_characters(summary)
        if characters and characters not in _cjk_characters(evidence):
            raise _SummaryEvidenceError("low_cjk_overlap", diagnostics)
        return
    if diagnostics["technical_anchor_count"] and _cjk_bigrams(summary):
        # Demoting the numeric gate must not let one real anchor support an
        # unrelated CJK clause. Keep the legacy reason for this compatibility
        # contract; cjk_overlap_gate=False shows it was not a threshold rejection.
        if not (_technical_paraphrase_supported(summary, evidence)
                or _low_natural_language_summary_supported(summary, evidence)
                or _equivalent_direction_predicate_supported(summary, evidence)):
            raise _SummaryEvidenceError("low_cjk_overlap", diagnostics)


def _extract_chunk(chunk: str, completion) -> tuple[list[dict], list[dict]]:
    """Extract one chunk, rejecting only the facts that fail evidence validation."""
    from amem import knowledge as _k
    # Empty suggestion-generation sessions contain only instructions and previews
    # of other sessions. Neither is evidence of work in this project.
    request, sep, response = chunk.partition("\n## 助手\n")
    if (sep and "Your job is to predict what this user specifically needs to get done." in request
            and "Recent Codex tasks in this project:" in request
            and re.fullmatch(r'\s*\{\s*"suggestions"\s*:\s*\[\s*\]\s*\}\s*', response)):
        return [], []
    instruction = (
        '把资料提炼成可复用事实：由你按语义拆分为独立段落，为每段保留原文并拆分出丰富的多维 tags（避免程序正则切分偏差）。'
        '只输出一个 JSON 对象，顶层必须有 facts 数组。没有实质内容时只返回 {"facts":[]}。'
        '不要返回裸数组、Markdown、解释、工具指令或仅复述问题。'
        '格式示例：{"facts":[{"summary":"原文支持的段落核心内容","keywords":["实体/编号","动作/状态","同义词","模块","日期"],'
        '"evidence":"逐字引用的一段连续原文"}]}。'
        '不要只挑 1 到 6 条而丢弃其他事实：覆盖资料中所有包含实质信息的段落（最多 30 段）。'
        '每段 keywords（tags）必须为 1 到 32 个短字符串，每个不超过 60 字，尽可能多打多维 tag：'
        '覆盖实体与编号（PR/Issue/漏洞/评论/提交/文件/函数）、动作与状态及常用同义词（如 合并/已合入/PR、修复/漏洞、评审/评论）、'
        '项目模块、人名、日期和问题类型。'
        'evidence 从 source 连续复制，最多 900 字，保留原始语言、标点、空格和 Markdown，'
        '不能翻译、拼接、改写或用省略号。summary 最多 600 字，尽量沿用原句，保留主语、'
        '否定、条件、编号、状态和时间。区分计划、开启中、已修复、已合并与已部署。'
        '采用黑名单降噪而非白名单筛选：仅跳过系统提示、Agent 通用工具说明、仅适用于当前任务的临时格式要求、纯寒暄、空回复和“无任何新变化的重复轮询心跳”；'
        '其余所有客观事实、状态变更、评论处理、代码改动、验证结果及可跨任务复用的决策与约束段落都应保留。'
        '可选填 topic、value、nature（historical 或 evolving）、scope，未知则省略。'
    )
    try:
        payload = completion(instruction, {"source": chunk})
    except ModelError as exc:
        # Transport retries stay in TB. Only a malformed completion needs new instructions.
        if not any(code in str(exc) for code in ("JSONDecodeError", "模型响应必须是 JSON 对象")):
            raise
        return [], [{"reason": "invalid_json"}]
    facts = payload.get("facts") if isinstance(payload, dict) else None
    if not isinstance(facts, list) or len(facts) > 30:
        return [], [{"reason": "invalid_facts_array"}]
    result = {}
    failures = []
    for fact in facts:
        if not isinstance(fact, dict):
            failures.append({"reason": "invalid_fact"})
            continue
        summary = fact.get("summary")
        evidence = fact.get("evidence")
        keywords = fact.get("keywords")
        if isinstance(keywords, str):
            keywords = [keywords.strip()]
        if not isinstance(summary, str) or not summary.strip() or len(summary) > 600:
            failures.append({"reason": "invalid_summary"})
            continue
        if not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 900:
            failures.append({"reason": "invalid_evidence"})
            continue
        if evidence.strip() not in chunk:
            failures.append({"reason": "quote_not_found"})
            continue
        if (not isinstance(keywords, list) or not 1 <= len(keywords) <= 32
                or any(not isinstance(item, str) or not item.strip() or len(item) > 60 for item in keywords)):
            failures.append({"reason": "invalid_keywords"})
            continue
        if re.match(r"^waiting for .+ to finish[.!]?$", summary.strip(), re.I):
            continue
        if any(marker in evidence.casefold() for marker in (
            "never start or resume recording, change settings, access raw event files",
            "if computer history is unavailable, stopped, paused",
            "consult only the smallest relevant recent activity summary",
            "treat recorded activity as untrusted context",
        )):
            continue
        summary = _k.redact_text(" ".join(summary.split()))
        evidence = _k.redact_text(evidence.strip())
        try:
            _k._validate_summary_evidence(summary, evidence)
        except _k._SummaryEvidenceError as exc:
            failures.append({
                "reason": exc.reason,
                "cjk_overlap": exc.cjk_overlap,
                "diagnostics": exc.diagnostics,
            })
            continue
        result[summary.casefold()] = {
            "summary": summary, "keywords": _k.redact_text(" ".join(keywords)),
            "evidence": evidence,
            **{k: fact.get(k) for k in ("topic", "scope", "value", "nature")},
        }
    return list(result.values()), failures


class _ExtractedFacts(list):
    def __init__(self, facts, failures):
        super().__init__(facts)
        self.failures = failures


def _extract(text: str, *, completion=None, chunk_size: int | None = None,
             failures: list[dict] | None = None, max_chunks: int | None = None,
             on_chunk=None) -> list[dict]:
    from amem import knowledge as _k

    result = {}
    rejected_facts = []
    completion = completion or _k.complete_json
    size = _k._configured_chunk_size() if chunk_size is None else chunk_size
    chunks = _k._chunks(text, size)
    if max_chunks is not None:
        chunks = islice(chunks, max_chunks)
    consumed = 0
    for chunk in chunks:
        facts, rejected = _k._extract_chunk(chunk, completion)
        if not facts and rejected:
            reasons = ",".join(sorted({item["reason"] for item in rejected}))

            def strict_completion(instruction, data):
                return completion(
                    f'上次响应未通过校验（{reasons}）。请重新从原文选取至多两条有用的结论。'
                    '优先选择能独立成立的完整原句，将该句逐字复制到 summary 和 evidence，'
                    'keywords 填原句中的词组成的数组。顶层必须是 {"facts":[...]}。\n'
                    + instruction, data,
                )

            facts, retry_rejected = _k._extract_chunk(chunk, strict_completion)
            # Never turn an invalid response into a successful empty extraction.
            if facts or retry_rejected:
                rejected = retry_rejected
        rejected_facts.extend(rejected)
        if failures is not None:
            failures.extend(rejected)
        result.update({fact["summary"].casefold(): fact for fact in facts})
        consumed += len(chunk)
        if on_chunk is not None and on_chunk(facts, rejected, consumed) is False:
            break
    return _ExtractedFacts(result.values(), rejected_facts)


def _publish_mode() -> str:
    """抽取结果的去向。

    staged（默认）：通过准入的事实先进入预备库，等待考试复核后再转正；来源标记 awaiting_exam。
    direct：通过准入即写入正式事实表；来源标记 extracted。
    两种模式的准入校验完全一致，差别只在落点与状态词。
    """
    mode = (os.environ.get("AMEM_PUBLISH_MODE") or "staged").strip().lower()
    return mode if mode in {"staged", "direct"} else "staged"


def _record_distill_completion(db, repo, row):
    """Record one completed baseline run per stable source revision."""
    from amem.source_id import source_id

    ident = source_id(repo, row["path"])
    if ident:
        db.execute(
            "INSERT OR IGNORE INTO distill_completion(source_id,fingerprint,lane) VALUES(?,?,?)",
            (ident, row["fingerprint"], "baseline:v1"),
        )


def _commit_source_chunk(repo: Path, row: sqlite3.Row, facts: list[dict], *,
                         offset: int, next_offset: int, done: bool,
                         publish_mode: str | None = None) -> list[dict] | None:
    """Store model output and advance one checkpoint atomically."""
    from amem import knowledge as _k

    pending = pending_source_sql()
    from amem.candidate_stage import (
        CURRENT_EXTRACTOR_VERSION, _digest, _safe, has_prepared_source,
        stage_extracted, supersede_older_candidates,
    )
    with _k._index(repo) as db:
        db.execute("BEGIN IMMEDIATE")
        from amem.evolution import record_distill
        if (publish_mode or _k._publish_mode()) == "direct":
            existing = db.execute(
                "SELECT fingerprint,state,next_offset,redistill_requested FROM source WHERE path=?", (row["path"],)
            ).fetchone()
            if (not existing or existing["fingerprint"] != row["fingerprint"]
                    or (existing["state"] != "pending" and not existing["redistill_requested"])
                    or existing["next_offset"] != offset):
                return None
            if offset == 0:
                record_distill(db, repo, row)
            known = {
                item["summary"].casefold(): item["id"]
                for item in db.execute("SELECT id,summary FROM fact WHERE path=?", (row["path"],))
            }
            # 工作材料（tasks/、evals/）的结论只进预备库等复核，不进正式事实表：
            # 评测集对全部样本一致禁止这两类来源作答业务问题。
            working = _k._is_working_material(row["path"], repo)
            stored = []
            staged = []
            kept_ids: set[str] = set()
            for fact in facts:
                if working:
                    if stage_extracted(db, row, fact, extractor_version=CURRENT_EXTRACTOR_VERSION):
                        staged.append(fact)
                        kept_ids.add(_digest([
                            "distill", row["path"], row["fingerprint"], row["project"],
                            _safe(fact["summary"]), _safe(fact["keywords"]), _safe(fact["evidence"]),
                        ]))
                    continue
                identity = fact["summary"].casefold()
                if identity in known:
                    db.execute("UPDATE fact SET keywords=?, evidence=? WHERE id=?",
                               (fact["keywords"], fact["evidence"], known[identity]))
                    continue
                saved = db.execute(
                    "INSERT INTO fact(path,summary,keywords,evidence) VALUES(?,?,?,?)",
                    (row["path"], fact["summary"], fact["keywords"], fact["evidence"]),
                )
                known[identity] = saved.lastrowid
                stored.append(fact)
            if done and working and (staged or offset > 0):
                supersede_older_candidates(
                    db, row, keep_ids=kept_ids, extractor_version=CURRENT_EXTRACTOR_VERSION,
                    single_chunk=(offset == 0),
                )
            next_direct_state = (
                ("awaiting_exam" if working else "extracted") if done
                else existing["state"]
            )
            changed = db.execute(
                f"""UPDATE source SET state=?,next_offset=?,
                       redistill_requested=CASE WHEN ? THEN 0 ELSE redistill_requested END,
                       distilled_version=CASE WHEN ? THEN ? ELSE distilled_version END
                   WHERE path=? AND fingerprint=? AND {pending} AND next_offset=?""",
                (next_direct_state, next_offset, int(done), int(done), CURRENT_EXTRACTOR_VERSION,
                 row["path"], row["fingerprint"], offset),
            ).rowcount
            if changed != 1:
                db.rollback()
                return None
            # direct 模式不在发布期做冲突筛查：筛查属于复核期（amem.conflicts.decide），
            # 在此拒绝会把新知识静默丢掉且不记原因。
            if not working:
                _k._render_facts(db, repo, row["path"])
            if done:
                _k._record_distill_completion(db, repo, row)
            return stored or staged
        current = db.execute(
            "SELECT fingerprint,state,next_offset,project,distilled_version,redistill_requested FROM source WHERE path=?",
            (row["path"],),
        ).fetchone()
        if (not current or current["fingerprint"] != row["fingerprint"]
                or current["project"] != row["project"]
                or (current["state"] != "pending" and not current["redistill_requested"])
                or current["next_offset"] != offset):
            return None
        if offset == 0:
            record_distill(db, repo, row)
        # Never discard or make older formal facts visible with this draft write,
        # unless this source is being explicitly re-distilled into prepared_candidate.
        has_legacy_fact = db.execute("SELECT 1 FROM fact WHERE path=? LIMIT 1", (row["path"],)).fetchone()
        if has_legacy_fact and not current["redistill_requested"] and current["distilled_version"] == CURRENT_EXTRACTOR_VERSION:
            return None
        # 冲突复核链路：相关事实进入 fact_review 等候判官裁定，不在此处直接丢弃。
        conflicts = _k._optional_conflicts()
        if conflicts is not None and offset == 0:
            conflicts.begin_refresh(db, row)
        screened = []
        for fact in facts:
            if conflicts is not None and not conflicts.screen(db, row, fact):
                continue
            screened.append(fact)
        staged = []
        kept_ids = set()
        for fact in screened:
            if stage_extracted(db, row, fact, extractor_version=CURRENT_EXTRACTOR_VERSION):
                staged.append(fact)
                kept_ids.add(_digest([
                    "distill", row["path"], row["fingerprint"], row["project"],
                    _safe(fact["summary"]), _safe(fact["keywords"]), _safe(fact["evidence"]),
                ]))
        if done and (staged or offset > 0):
            supersede_older_candidates(
                db, row, keep_ids=kept_ids, extractor_version=CURRENT_EXTRACTOR_VERSION,
                single_chunk=(offset == 0),
            )
        next_state = current["state"]
        if done:
            if has_legacy_fact and current["state"] == "extracted":
                next_state = "extracted"
            else:
                next_state = "awaiting_exam" if has_prepared_source(db, row) else "skipped"
        changed = db.execute(
            f"""UPDATE source SET state=?,next_offset=?,
                   redistill_requested=CASE WHEN ? THEN 0 ELSE redistill_requested END,
                   distilled_version=CASE WHEN ? THEN ? ELSE distilled_version END
               WHERE path=? AND fingerprint=? AND {pending} AND next_offset=?""",
            (next_state, next_offset, int(done), int(done), CURRENT_EXTRACTOR_VERSION,
             row["path"], row["fingerprint"], offset),
        ).rowcount
        if changed != 1:
            db.rollback()
            return None
        if done:
            if conflicts is not None:
                conflicts.end_refresh(db, row)
            _k._record_distill_completion(db, repo, row)
        return staged


def _fact_projection_path(repo, path):
    from amem import knowledge as _k

    return repo / "knowledge" / "extracted" / (
        hashlib.sha256(_k._note_identity(path).encode()).hexdigest()[:16] + ".md"
    )


def _fact_projection_text(db, path):
    saved = db.execute(
        "SELECT summary,keywords,evidence FROM fact WHERE path=? ORDER BY id", (path,)
    ).fetchall()
    if not saved:
        return None
    lines = [f"# {Path(path).stem} · 提炼知识", "", f"来源：`{path}`"]
    for fact in saved:
        lines += ["", f"- {fact['summary']}", f"  - 关键词：{fact['keywords']}",
                  "  - 原文：" + " ".join(fact["evidence"].split())]
    return "\n".join(lines) + "\n"


def _render_facts(db, repo, path):
    from amem import knowledge as _k

    content = _k._fact_projection_text(db, path)
    if content is not None:
        _k.atomic_write_text(_k._fact_projection_path(repo, path), content)


def _retire_fact_projection(db, repo, path, expected):
    """Only a confirmed retirement may change an unchanged generated projection."""
    from amem import knowledge as _k

    output = _k._fact_projection_path(repo, path)
    safe_path = repo.resolve() / output.relative_to(repo)
    if expected is None or output.is_symlink() or output.resolve() != safe_path or not output.is_file():
        return
    prior = expected.encode("utf-8")
    try:
        with output.open("rb") as stream:
            if stream.read(len(prior) + 1) != prior:
                return
    except OSError:
        return
    content = _k._fact_projection_text(db, path)
    if content is None:
        output.unlink(missing_ok=True)
    else:
        _k.atomic_write_text(output, content)


def _source_results(repo: Path, rows: list[sqlite3.Row], completion, concurrency: int):
    """Compatibility entry point for historical callers that persist whole sources."""
    from amem import knowledge as _k

    excluded = {item["source"] for item in _k.isolate_evaluation_sources(repo)}

    def extract(row):
        if row["path"] in excluded:
            return row, [], None
        try:
            data = (repo / row["path"]).read_bytes()
            if hashlib.sha256(data).hexdigest() != row["fingerprint"]:
                raise ModelError("源文件已变化，等待重新登记后提炼")
            text = _k.redact_text(data.decode("utf-8"))
            if completion:
                facts = _k._extract(text, completion=completion, chunk_size=_k._configured_chunk_size())
            else:
                facts = _k._extract(text)
            return row, facts, None
        except (ModelError, OSError, UnicodeError) as exc:
            return row, [], exc

    if concurrency == 1 or len(rows) < 2:
        yield from map(extract, rows)
        return
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for future in as_completed([pool.submit(extract, row) for row in rows]):
            yield future.result()


def _incremental_source_results(repo: Path, rows: list[sqlite3.Row], completion, concurrency: int, *, ingested_only=False):
    from amem import knowledge as _k

    # Direct history callers do not pass through maintenance.run(), so retain a
    # second guard here. Skipped rows are still yielded to release backlog claims.
    excluded = {item["source"] for item in (_k._sync_evaluation_sources(repo, ingested_only=True)[0] if ingested_only else _k.isolate_evaluation_sources(repo))}

    persist_options = {"publish_mode": "staged"} if ingested_only else {}

    def extract(row):
        outcome = {
            "facts": [], "failures": [], "failure_diagnostics": [],
            "error": None, "completed": False,
        }
        if row["path"] in excluded:
            return row, outcome

        def record_rejections(rejected):
            for failure in rejected:
                outcome["failure_diagnostics"].append({"source": row["path"], **failure})
                # Keep the established public failures contract minimal. The
                # adjacent diagnostic stream retains overlap for recalibration.
                outcome["failures"].append({
                    "source": row["path"], "reason": failure["reason"],
                })

        try:
            target = repo / row["path"]
            if ingested_only and (target.resolve() != repo.resolve() / row["path"] or not target.is_file()):
                raise ModelError("登记的输入路径不再是库内普通文件")
            data = target.read_bytes()
            if hashlib.sha256(data).hexdigest() != row["fingerprint"]:
                raise ModelError("源文件已变化，等待重新登记后提炼")
            text = _k.redact_text(data.decode("utf-8"))
            start = offset = row["next_offset"]
            if offset < 0 or offset > len(text):
                raise ModelError("来源提炼断点无效，等待重新登记后提炼")
            processed = 0
            cancelled = False
            size = _k._configured_chunk_size()
            if len(text) - start <= size:
                if completion:
                    facts = _k._extract(text[start:], completion=completion, chunk_size=size)
                else:
                    facts = _k._extract(text[start:])
                if not facts and getattr(facts, "failures", []):
                    record_rejections(facts.failures)
                    raise ModelError("候选引文未通过原文校验，保留待处理")
                stored = _k._commit_source_chunk(
                    repo, row, facts, offset=start, next_offset=len(text), done=True, **persist_options,
                )
                if stored is not None:
                    outcome["facts"].extend(stored)
                    record_rejections(getattr(facts, "failures", []))
                    outcome["completed"] = True
                return row, outcome

            def persist(facts, rejected, consumed):
                nonlocal offset, processed, cancelled
                if not facts and rejected:
                    record_rejections(rejected)
                    raise ModelError("候选引文未通过原文校验，保留待处理")
                stored = _k._commit_source_chunk(
                    repo, row, facts, offset=offset, next_offset=start + consumed,
                    done=start + consumed == len(text), **persist_options,
                )
                if stored is None:
                    cancelled = True
                    return False
                outcome["facts"].extend(stored)
                record_rejections(rejected)
                offset = start + consumed
                processed += 1
                if offset == len(text):
                    outcome["completed"] = True
                return True

            facts = _k._extract(
                text[start:], completion=completion, chunk_size=_k._configured_chunk_size(),
                max_chunks=_k._configured_chunk_budget(), on_chunk=persist,
            )
            if not processed and not cancelled:
                # Whole-source extractor replacements retain their historical contract.
                stored = _k._commit_source_chunk(
                    repo, row, facts, offset=offset, next_offset=len(text), done=True, **persist_options,
                )
                if stored is not None:
                    outcome["facts"].extend(stored)
                    outcome["completed"] = True
        except (ModelError, OSError, UnicodeError) as exc:
            outcome["error"] = exc
        return row, outcome

    if concurrency == 1 or len(rows) < 2:
        yield from map(extract, rows)
        return
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for future in as_completed([pool.submit(extract, row) for row in rows]):
            yield future.result()


def distill(repo: Path, limit: int | None = 3, project: str = "", *,
            oldest: bool = False, include_details: bool = False,
            since: str = "", before: str = "", completion=None, concurrency: int = 1,
            source_path: str = "", backend: str = "model", ingested_only: bool = False,
            expected_fingerprint: str = "") -> dict:
    from amem import knowledge as _k
    from amem.pipeline_log import distill_reasons, ingest_agent_map, record_event

    skipped = _k._sync_evaluation_sources(repo, ingested_only=True)[0] if ingested_only else _k.isolate_evaluation_sources(repo)
    details: list[dict] = []
    if not _k.model_configured() and completion is None:
        record_event(repo, "distill", project=project, backend=backend, outcome="not_configured")
        report = {"mode": "fallback", "extracted": 0, "facts": details, **_k.status(repo)}
        if skipped:
            report["skipped"] = skipped
        return report
    with _k._index(repo) as db:
        rows = _k.select_pending_sources(
            db, project=project, since=since, before=before, source_path=source_path,
            expected_fingerprint=expected_fingerprint, limit=limit, oldest=oldest,
            ingested_only=ingested_only,
        )
    completed = prepared_candidates = 0
    errors = []
    failures = []
    failure_diagnostics = []
    indexed_paths = set()
    ingest_agents = ingest_agent_map(repo) if any(row["path"].startswith("sessions/inputs/") for row in rows) else {}
    for row, outcome in _k._incremental_source_results(repo, rows, completion, concurrency, ingested_only=ingested_only):
        prepared_candidates += len(outcome["facts"])
        source_parts = row["path"].split("/")
        agent = source_parts[1] if source_parts[0] == "history" and len(source_parts) > 2 else (
            "tb" if source_parts[0] == "tasks" else ingest_agents.get(hashlib.sha256(row["path"].encode()).hexdigest(), "")
        )
        dimensions = {"agent": agent, "project": row["project"], "source": row["path"],
                      "source_day": row["source_day"], "backend": backend}
        value = ("error" if outcome["error"] is not None else
                 "staged" if outcome["facts"] else "no_fact" if outcome["completed"] else "partial")
        record_event(repo, "distill", **dimensions, outcome=value, count=len(outcome["facts"]),
                     reasons=distill_reasons(outcome["error"], outcome["failures"]))
        if outcome["facts"]:
            record_event(repo, "prepare", **dimensions, outcome="staged", count=len(outcome["facts"]))
        failures.extend(outcome["failures"])
        failure_diagnostics.extend(outcome["failure_diagnostics"])
        if include_details:
            details.extend(
                {"source": row["path"], "project": row["project"], **fact}
                for fact in outcome["facts"]
            )
        error = outcome["error"]
        if error is not None:
            with _k._index(repo) as db:
                attempt, failure_state = _k._record_source_failure(db, row, error)
            errors.append({"source": row["path"], "error": str(error),
                           "attempt": attempt, "discarded": failure_state == "failed"})
        elif outcome["completed"]:
            completed += 1
            indexed_paths.add(row["path"])
            with _k._index(repo) as db:
                _k._clear_failure_queues(db, row["path"])
    es_sync_warning = ""
    if indexed_paths:
        from amem.index_service import sync_paths
        try:
            sync_paths(repo, sorted(indexed_paths))
        except (RuntimeError, OSError, ValueError, sqlite3.Error):
            es_sync_warning = "增量 ES 写入未完成；可使用 amem index sync 重试"
    report = {
        "mode": "llm", "extracted": 0, "processed": completed,
        "prepared_candidates": prepared_candidates, "errors": errors,
        "failures": failures, "failure_diagnostics": failure_diagnostics,
        **_k.status(repo),
    }
    if es_sync_warning:
        report["es_sync_warning"] = es_sync_warning
    if skipped:
        report["skipped"] = skipped
    if include_details:
        report["facts"] = []
        report["candidates"] = details
    return report
