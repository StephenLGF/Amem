"""Read-only retrieval self-exam for a local Agent Memory Repo.

Only the standard library and amem's read-only ``search_memory`` API are used.
Evaluation data, reports, and baselines must live outside the Vault.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from amem.knowledge import (SOURCE_TIERS, SOURCE_WEIGHTS,
                           search_memory_with_source_weights as search_memory)

SCHEMA_VERSION = 1
DEFAULT_EVALUATION_MARKERS = (
    "amem/self_exam.py",
    "tests/test_self_exam.py",
    "retrieval_queries.json",
    "retrieval_baseline.json",
    "建立真实问题评测集与知识自考试系统",
    "知识自考试系统",
)
BUSINESS_PREFIXES = ("projects/", "daily/", "history/", "docs/", "sessions/", "knowledge/")
METRIC_DIRECTIONS = {
    "hit_rate": "higher",
    "negative_pass_rate": "higher",
    "source_diversity": "higher",
    "avg_unique_sources": "higher",
    "avg_rank": "lower",
    "zero_hit_rate": "lower",
    "business_dilution_rate": "lower",
    "negative_false_hit_count": "lower",
    "evaluation_dialog_top_count": "lower",
    "evaluation_dialog_top_rate": "lower",
    "task_pipeline_top_count": "lower",
    "forbidden_top_count": "lower",
}


class ExamError(ValueError):
    """Invalid evaluation input or an unsafe output location."""


def _rate(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 6) if denominator else 0.0


def _mean(values: list[float]) -> float:
    return round(sum(values) / len(values), 6) if values else 0.0


def _outside_vault(path: Path, repo: Path, label: str) -> Path:
    resolved = path.expanduser().resolve()
    if resolved.is_relative_to(repo):
        raise ExamError(f"{label} 必须与 Vault 物理分离: {resolved}")
    return resolved


def _string_list(value: object, field: str, sample_id: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ExamError(f"样本 {sample_id} 的 {field} 必须是非空字符串数组")
    return [item.strip() for item in value]


def load_dataset(path: Path | str) -> dict[str, Any]:
    source = Path(path).expanduser().resolve()
    payload = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
        raise ExamError("评测集 schema_version 必须为 1")
    raw_queries = payload.get("queries")
    if not isinstance(raw_queries, list) or not raw_queries:
        raise ExamError("评测集 queries 不能为空")
    markers = payload.get("evaluation_markers", [])
    if not isinstance(markers, list) or any(not isinstance(item, str) for item in markers):
        raise ExamError("evaluation_markers 必须是字符串数组")

    queries = []
    seen: set[str] = set()
    for raw in raw_queries:
        if not isinstance(raw, dict):
            raise ExamError("每个评测样本必须是对象")
        sample_id = raw.get("id")
        if not isinstance(sample_id, str) or not sample_id.strip() or sample_id in seen:
            raise ExamError(f"样本 id 缺失或重复: {sample_id!r}")
        sample_id = sample_id.strip()
        seen.add(sample_id)
        query = raw.get("query")
        project = raw.get("project")
        if not isinstance(query, str) or not query.strip():
            raise ExamError(f"样本 {sample_id} 缺少 query")
        if not isinstance(project, str) or not project.strip():
            raise ExamError(f"样本 {sample_id} 缺少 project")
        max_rank = raw.get("max_rank")
        if type(max_rank) is not int or not 1 <= max_rank <= 25:
            raise ExamError(f"样本 {sample_id} 的 max_rank 必须在 1–25")
        tags = _string_list(raw.get("tags"), "tags", sample_id)
        expected = _string_list(raw.get("expected_sources"), "expected_sources", sample_id)
        forbidden = _string_list(raw.get("forbidden_sources"), "forbidden_sources", sample_id)
        expect_empty = raw.get("expect_empty", False)
        if type(expect_empty) is not bool:
            raise ExamError(f"样本 {sample_id} 的 expect_empty 必须是布尔值")
        if expect_empty and expected:
            raise ExamError(f"负例 {sample_id} 的 expected_sources 必须为空")
        if not expect_empty:
            if not expected:
                raise ExamError(f"正例 {sample_id} 至少要有条业务 expected_sources")
            if not any(item.startswith(BUSINESS_PREFIXES) for item in expected):
                raise ExamError(f"正例 {sample_id} 缺少业务证据路径或前缀")
        for prefix in [*expected, *forbidden]:
            normalized = prefix.replace("\\", "/")
            if normalized.startswith("/") or ".." in Path(normalized).parts:
                raise ExamError(f"样本 {sample_id} 的来源必须是 Vault 相对路径或前缀")
        forbidden_content = raw.get("forbidden_content", [])
        if not isinstance(forbidden_content, list) or any(
            not isinstance(item, str) or not item.strip() for item in forbidden_content
        ):
            raise ExamError(f"样本 {sample_id} 的 forbidden_content 必须是字符串数组")
        queries.append({
            "id": sample_id,
            "query": query,
            "project": project.strip(),
            "tags": tags,
            "expected_sources": expected,
            "forbidden_sources": forbidden,
            "forbidden_content": [item.strip() for item in forbidden_content],
            "max_rank": max_rank,
            "expect_empty": expect_empty,
        })
    return {
        "schema_version": SCHEMA_VERSION,
        "queries": queries,
        "evaluation_markers": [item for item in markers if item.strip()],
    }


def _normalize_source(raw: object, repo: Path) -> str:
    value = str(raw or "").strip().replace("\\", "/")
    if not value:
        return ""
    path = Path(value).expanduser()
    if path.is_absolute():
        try:
            value = path.resolve().relative_to(repo).as_posix()
        except ValueError:
            return ""
    while value.startswith("./"):
        value = value[2:]
    return value.lstrip("/")


def _hit_source(hit: dict[str, Any], repo: Path) -> str:
    return _normalize_source(hit.get("note_path") or hit.get("source") or hit.get("path"), repo)


def _matches(source: str, prefix: str) -> bool:
    normalized = prefix.replace("\\", "/").lstrip("./")
    return bool(source and normalized and source.startswith(normalized))


def _hit_text(hit: dict[str, Any]) -> str:
    return "\n".join(str(hit.get(key) or "") for key in ("entry", "text", "quote")).casefold()


def _is_evaluation_dialog(source: str, text: str, markers: list[str]) -> bool:
    lowered = source.casefold()
    if lowered.startswith("evals/") or any(
        marker in lowered for marker in ("self-exam", "self_exam", "retrieval_queries", "retrieval_baseline")
    ):
        return True
    return any(marker.casefold() in text for marker in markers if marker)


def _is_task_pipeline(source: str) -> bool:
    return source == "tasks" or source.startswith("tasks/")


def _source_family(source: str) -> str:
    return source.split("/", 1)[0] if "/" in source else "root"


def _evaluate_sample(
    sample: dict[str, Any],
    hits: list[dict[str, Any]],
    repo: Path,
    dataset_markers: list[str],
) -> dict[str, Any]:
    max_rank = sample["max_rank"]
    markers = list(dict.fromkeys([*DEFAULT_EVALUATION_MARKERS, *dataset_markers, *sample["forbidden_content"]]))
    normalized_hits = []
    expected_rank = None
    for rank, hit in enumerate(hits, 1):
        source = _hit_source(hit, repo)
        text = _hit_text(hit)
        expected = any(_matches(source, prefix) for prefix in sample["expected_sources"])
        evaluation = _is_evaluation_dialog(source, text, markers)
        task_pipeline = _is_task_pipeline(source)
        forbidden = (
            any(_matches(source, prefix) for prefix in sample["forbidden_sources"])
            or any(marker.casefold() in text for marker in sample["forbidden_content"] if marker)
            or evaluation
        )
        if expected and expected_rank is None:
            expected_rank = rank
        normalized_hits.append({
            "rank": rank,
            "source": source,
            "expected": expected,
            "evaluation_dialog": evaluation,
            "task_pipeline": task_pipeline,
            "forbidden": forbidden,
        })

    top = normalized_hits[:max_rank]
    expect_empty = sample["expect_empty"]
    negative_pass = not normalized_hits if expect_empty else None
    hit = bool(not expect_empty and expected_rank is not None and expected_rank <= max_rank)
    diluted = bool(not expect_empty and normalized_hits and not hit)
    evaluation_ranks = [item["rank"] for item in top if item["evaluation_dialog"]]
    task_ranks = [item["rank"] for item in top if item["task_pipeline"]]
    forbidden_ranks = [item["rank"] for item in top if item["forbidden"]]
    failure_reasons: list[str] = []
    if expect_empty:
        if normalized_hits:
            failure_reasons.append("negative_returned_results")
    elif not normalized_hits:
        failure_reasons.append("empty_result")
    elif not hit:
        failure_reasons.append(
            "expected_below_max_rank" if expected_rank is not None else "expected_source_missing"
        )
    if evaluation_ranks:
        failure_reasons.append("evaluation_dialog_in_top_n")
    if task_ranks:
        failure_reasons.append("task_pipeline_in_top_n")
    if any(item["forbidden"] and not item["evaluation_dialog"] and not item["task_pipeline"] for item in top):
        failure_reasons.append("forbidden_source_in_top_n")

    return {
        **sample,
        "hit": hit,
        "rank": expected_rank,
        "returned_count": len(normalized_hits),
        "empty": not normalized_hits,
        "negative_pass": negative_pass,
        "diluted": diluted,
        "evaluation_dialog_top": bool(evaluation_ranks),
        "evaluation_dialog_ranks": evaluation_ranks,
        "task_pipeline_top": bool(task_ranks),
        "task_pipeline_ranks": task_ranks,
        "forbidden_top": bool(forbidden_ranks),
        "forbidden_ranks": forbidden_ranks,
        "unique_sources": len({item["source"] for item in top if item["source"]}),
        "source_families": sorted({_source_family(item["source"]) for item in top if item["source"]}),
        "failure_reasons": failure_reasons,
        "top_hits": top,
    }


def _metrics(samples: list[dict[str, Any]]) -> dict[str, Any]:
    positive = [item for item in samples if not item["expect_empty"]]
    negative = [item for item in samples if item["expect_empty"]]
    hits = [item for item in positive if item["hit"]]
    zero_hits = len(positive) - len(hits)
    diluted = sum(bool(item["diluted"]) for item in positive)
    negative_false = sum(item["negative_pass"] is False for item in negative)
    evaluation_top = sum(bool(item["evaluation_dialog_top"]) for item in samples)
    task_top = sum(bool(item["task_pipeline_top"]) for item in samples)
    forbidden_top = sum(bool(item["forbidden_top"]) for item in samples)
    return {
        "total": len(samples),
        "positive_total": len(positive),
        "negative_total": len(negative),
        "hit_count": len(hits),
        "hit_rate": _rate(len(hits), len(positive)),
        "zero_hit_count": zero_hits,
        "zero_hit_rate": _rate(zero_hits, len(positive)),
        "empty_result_count": sum(bool(item["empty"]) for item in samples),
        "empty_result_rate": _rate(sum(bool(item["empty"]) for item in samples), len(samples)),
        "negative_false_hit_count": negative_false,
        "negative_pass_rate": _rate(len(negative) - negative_false, len(negative)),
        "business_dilution_count": diluted,
        "business_dilution_rate": _rate(diluted, len(positive)),
        "evaluation_dialog_top_count": evaluation_top,
        "evaluation_dialog_top_rate": _rate(evaluation_top, len(samples)),
        "task_pipeline_top_count": task_top,
        "forbidden_top_count": forbidden_top,
        "avg_rank": _mean([float(item["rank"]) for item in hits]),
        "source_diversity": _mean([float(len(item["source_families"])) for item in samples]),
        "avg_unique_sources": _mean([float(item["unique_sources"]) for item in samples]),
        "failed_sample_count": sum(bool(item["failure_reasons"]) for item in samples),
    }


def run_exam(memory_repo: Path | str, queries_path: Path | str) -> dict[str, Any]:
    repo = Path(memory_repo).expanduser().resolve()
    if not repo.is_dir() or not (repo / "MEMORY.md").is_file():
        raise ExamError(f"不是有效的 Agent Memory Repo: {repo}")
    query_file = _outside_vault(Path(queries_path), repo, "评测集")
    dataset = load_dataset(query_file)
    sample_results = []
    for sample in dataset["queries"]:
        # Fetch beyond N so an expected source just below the cut-off remains visible.
        retrieval_limit = max(1, min(50, sample["max_rank"] * 2))
        response = search_memory(
            query=sample["query"],
            workspace=sample["project"],
            scope="all",
            limit=retrieval_limit,
            memory_repo=repo,
        )
        sample_results.append(_evaluate_sample(
            sample, response["entries"], repo, dataset["evaluation_markers"],
        ))

    projects: dict[str, Any] = {}
    for project in sorted({item["project"] for item in sample_results}):
        rows = [item for item in sample_results if item["project"] == project]
        projects[project] = {
            "metrics": _metrics(rows),
            "failures": [item for item in rows if item["failure_reasons"]],
        }
    return {
        "schema_version": SCHEMA_VERSION,
        "dataset_sha256": hashlib.sha256(query_file.read_bytes()).hexdigest(),
        "memory_repo": str(repo),
        "retrieval": {
            "backend": "amem.knowledge.search_memory_with_source_weights",
            "scope": "all",
            "use_model": False,
            "read_only": True,
            "limit": "2 * max_rank (capped at 50)",
            "source_weights": dict(SOURCE_WEIGHTS),
            "source_tiers": dict(SOURCE_TIERS),
            "ranking": ("tier first (working material such as tasks/, evals/ ranks below "
                       "business knowledge), then source_weight / (original_rank + 1); "
                       "stable original-order ties"),
            "recall": "backend entries are reranked without filtering or changing the limit",
        },
        "metrics": _metrics(sample_results),
        "projects": projects,
        "samples": sample_results,
    }


def compare_reports(baseline: dict[str, Any], current: dict[str, Any]) -> list[str]:
    differences = []
    if baseline.get("dataset_sha256") != current.get("dataset_sha256"):
        differences.append("dataset_sha256 已变化；样本集变化必须显式 update-baseline")

    def compare_metrics(prefix: str, old: dict[str, Any], new: dict[str, Any]) -> None:
        for metric, direction in METRIC_DIRECTIONS.items():
            before = old.get(metric)
            after = new.get(metric)
            if not isinstance(before, (int, float)) or not isinstance(after, (int, float)):
                continue
            worse = after < before if direction == "higher" else after > before
            if worse:
                differences.append(f"{prefix}{metric}: {before} -> {after} (期望{direction}更优)")

    compare_metrics("overall.", baseline.get("metrics", {}), current.get("metrics", {}))
    old_projects = baseline.get("projects", {})
    new_projects = current.get("projects", {})
    for project in sorted(set(old_projects) | set(new_projects)):
        if project not in old_projects or project not in new_projects:
            differences.append(f"project.{project}: 项目分组发生变化")
            continue
        compare_metrics(f"project.{project}.", old_projects[project].get("metrics", {}), new_projects[project].get("metrics", {}))

    old_samples = {item["id"]: item for item in baseline.get("samples", [])}
    new_samples = {item["id"]: item for item in current.get("samples", [])}
    for sample_id in sorted(set(old_samples) | set(new_samples)):
        before = old_samples.get(sample_id)
        after = new_samples.get(sample_id)
        if before is None or after is None:
            differences.append(f"sample.{sample_id}: 样本被新增或删除")
            continue
        if not before.get("expect_empty"):
            if before.get("hit") and not after.get("hit"):
                differences.append(f"sample.{sample_id}.hit: True -> False")
            elif before.get("hit") and after.get("hit") and after.get("rank", 0) > before.get("rank", 0):
                differences.append(f"sample.{sample_id}.rank: {before.get('rank')} -> {after.get('rank')}")
        elif before.get("negative_pass") and not after.get("negative_pass"):
            differences.append(f"sample.{sample_id}.negative_pass: True -> False")
        for flag in ("evaluation_dialog_top", "task_pipeline_top", "forbidden_top"):
            if not before.get(flag) and after.get(flag):
                differences.append(f"sample.{sample_id}.{flag}: False -> True")
    return differences


def current_gaps(report: dict[str, Any]) -> list[str]:
    metrics = report["metrics"]
    samples = report["samples"]
    gaps = []
    groups = [
        ("zero_hit_count", "正例未在前 N 位命中业务证据", lambda item: not item["expect_empty"] and not item["hit"]),
        ("business_dilution_count", "有返回但业务证据被稀释", lambda item: bool(item["diluted"])),
        ("negative_false_hit_count", "负例未返回空", lambda item: item["expect_empty"] and not item["negative_pass"]),
        ("evaluation_dialog_top_count", "评测对话进入前 N 位", lambda item: bool(item["evaluation_dialog_top"])),
        ("task_pipeline_top_count", "任务流水进入前 N 位", lambda item: bool(item["task_pipeline_top"])),
    ]
    for key, label, predicate in groups:
        if metrics.get(key):
            ids = [item["id"] for item in samples if predicate(item)]
            gaps.append(f"{label}（{metrics[key]} 个）：{', '.join(ids)}")
    return gaps


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _emit(path: Path | None, report: dict[str, Any]) -> None:
    if path is None:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        return
    _write_json(path, report)
    metrics = report["metrics"]
    print(
        f"self-exam: {metrics['total']} samples; hit_rate={metrics['hit_rate']:.6f}; "
        f"zero_hit_rate={metrics['zero_hit_rate']:.6f}; "
        f"business_dilution_rate={metrics['business_dilution_rate']:.6f}; "
        f"evaluation_dialog_top_count={metrics['evaluation_dialog_top_count']}\nreport: {path}"
    )


def _queries_path(args: argparse.Namespace) -> Path:
    if args.queries:
        return Path(args.queries).expanduser().resolve()
    sibling = Path(args.baseline).expanduser().resolve().with_name("retrieval_queries.json")
    if sibling.is_file():
        return sibling
    return Path(__file__).resolve().parents[1] / "evals" / "retrieval_queries.json"


def _reason(value: str) -> str:
    cleaned = value.strip()
    if len(cleaned) < 3 or len(cleaned) > 500:
        raise argparse.ArgumentTypeError("--reason 必须为 3–500 字的显式更新原因")
    return cleaned


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m amem.self_exam")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("run", "check", "update-baseline"):
        sub = subparsers.add_parser(command)
        sub.add_argument("--memory-repo", required=True)
        sub.add_argument("--baseline", required=True)
        sub.add_argument("--queries", help="评测集路径；默认取 baseline 同目录的 retrieval_queries.json")
        if command in {"run", "check"}:
            sub.add_argument("--output")
        if command == "update-baseline":
            sub.add_argument("--reason", required=True, type=_reason)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        repo = Path(args.memory_repo).expanduser().resolve()
        baseline_path = _outside_vault(Path(args.baseline), repo, "基线")
        query_path = _queries_path(args)
        output_path = _outside_vault(Path(args.output), repo, "报告") if getattr(args, "output", None) else None
        if output_path is not None and output_path == baseline_path:
            raise ExamError("run/check 不得写基线；只有 update-baseline --reason 可以更新")
        report = run_exam(repo, query_path)
        from amem.pipeline_log import record_event
        if args.command == "run":
            record_event(repo, "exam", backend="retrieval_regression", outcome="complete")
            _emit(output_path, report)
            return 0
        if args.command == "check":
            if not baseline_path.is_file():
                raise ExamError(f"基线不存在: {baseline_path}")
            baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
            baseline_report = baseline.get("report") if isinstance(baseline, dict) else None
            if not isinstance(baseline_report, dict):
                raise ExamError("基线缺少 report 对象")
            differences = compare_reports(baseline_report, report)
            _emit(output_path, report)
            record_event(repo, "exam", backend="retrieval_regression", outcome="failed" if differences else "passed", count=len(differences))
            if differences:
                print("SELF-EXAM REGRESSION", file=sys.stderr)
                for difference in differences:
                    print(f"- {difference}", file=sys.stderr)
                return 1
            print("SELF-EXAM OK: 未出现基线回归")
            return 0

        baseline = {
            "schema_version": SCHEMA_VERSION,
            "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "reason": args.reason,
            "dataset_sha256": report["dataset_sha256"],
            "current_gaps": current_gaps(report),
            "report": report,
        }
        _write_json(baseline_path, baseline)
        print(f"baseline updated: {baseline_path}\nreason: {args.reason}")
        return 0
    except (ExamError, OSError, json.JSONDecodeError) as exc:
        print(f"self-exam error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
