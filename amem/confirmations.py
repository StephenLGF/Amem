"""Submit pending choices and match explicitly linked high-priority sessions."""
import json
import secrets
import subprocess
from pathlib import Path


def submit(request, *, dry_run=False):
    command = [str(Path.home() / ".local/bin/openclaw-confirm")]
    if dry_run:
        command.append("--dry-run")
    try:
        done = subprocess.run(command, input=json.dumps(request, ensure_ascii=False),
                              text=True, capture_output=True, timeout=60, check=True)
        receipt = json.loads(done.stdout)
        if (isinstance(receipt, dict) and receipt.get("ok") is True
                and receipt.get("dry_run") is dry_run
                and receipt.get("accepted") == len(request["items"])):
            return
    except (ValueError, OSError, subprocess.SubprocessError):
        pass
    raise RuntimeError("确认请求未收到有效回执")


def request(db, cases):
    from amem.conflicts import summary_text
    items = []
    for case in cases:
        db.execute("INSERT OR IGNORE INTO fact_callback(case_id,ref) VALUES(?,?)",
                   (case["id"], secrets.token_hex(16)))
        ref = db.execute("SELECT ref FROM fact_callback WHERE case_id=?", (case["id"],)).fetchone()[0]
        items.append({"id":ref, "text":summary_text(case)})
    return {"source":"amem", "items":items}


def apply_reply(repo, data):
    from amem.knowledge import _index
    from amem.conflicts import decide
    if (not isinstance(data, dict) or set(data) != {"id","choice"}
            or not isinstance(data["id"], str) or data["choice"] not in ("old","new","both")):
        raise ValueError("无效回调")
    with _index(repo) as db:
        case = db.execute("""SELECT c.case_id,c.choice,c.pending FROM fact_callback c
                          JOIN fact_review r ON c.case_id=r.id
                          WHERE c.ref=? AND r.notice IN ('sent','sending','unknown')""",
                          (data["id"],)).fetchone()
    if not case:
        raise ValueError("无匹配请求")
    if case["choice"]:
        if case["choice"] != data["choice"]:
            raise ValueError("已完成其他裁决")
        pending = bool(case["pending"])
    else:
        state = decide(repo, case["case_id"], data["choice"], callback_ref=data["id"])
        if state == "stale":
            raise ValueError("已过期")
        pending = state == "candidate"
    return dict(data, ok=True, pending=pending)
