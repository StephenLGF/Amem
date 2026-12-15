"""Versioned provenance and disagreement classification, independent of search backend."""
import hashlib
import json
import os
import re
import subprocess
import unicodedata
from pathlib import Path
from datetime import datetime, timezone

SCORES = {"code": 95, "official_doc": 90, "requirement": 90}
MIN_NODE_SCORE = 85

def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS source_trust (
        path TEXT, revision TEXT, source_id TEXT NOT NULL, score INTEGER NOT NULL,
        kind TEXT NOT NULL, basis TEXT NOT NULL, source_day TEXT NOT NULL, PRIMARY KEY(path,revision))""")
    db.execute("""CREATE TABLE IF NOT EXISTS trust_proof (
        path TEXT, revision TEXT, kind TEXT NOT NULL, basis TEXT NOT NULL,
        source_id TEXT NOT NULL, PRIMARY KEY(path,revision))""")
    db.execute("""CREATE TABLE IF NOT EXISTS evolving_claim (
        candidate TEXT PRIMARY KEY, topic TEXT NOT NULL, scope TEXT NOT NULL,
        value TEXT NOT NULL, historical INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS evolution_node (
        old TEXT NOT NULL, new TEXT NOT NULL, basis TEXT NOT NULL,
        PRIMARY KEY(old,new))""")
    db.execute("""CREATE TABLE IF NOT EXISTS distill_timing (
        id INTEGER PRIMARY KEY, path TEXT NOT NULL, revision TEXT NOT NULL,
        source_day TEXT NOT NULL, date_basis TEXT NOT NULL, recorded_at_utc TEXT NOT NULL)""")
    db.execute("""CREATE INDEX IF NOT EXISTS distill_timing_lookup ON distill_timing(path, revision, id)""")
    db.execute("""CREATE TABLE IF NOT EXISTS proof_timing(path TEXT, revision TEXT,
        effective_at TEXT NOT NULL, commit_id TEXT NOT NULL, PRIMARY KEY(path,revision))""")
    db.execute("""CREATE TABLE IF NOT EXISTS evolution_review (
        case_id TEXT NOT NULL, candidate TEXT NOT NULL, reason TEXT NOT NULL,
        PRIMARY KEY(case_id,candidate))""")

def key(*fields):
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False, separators=(",",":")).encode()).hexdigest()

def norm(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())

def rate(db, source, *, repo=None):
    schema(db)
    path, revision = source["path"], source["fingerprint"]
    from amem.source_id import source_id as stable_source_id
    existing=db.execute("SELECT 1 FROM source_trust WHERE path=? AND revision=?",(path,revision)).fetchone()
    if existing:
        return
    source_id = (stable_source_id(repo,path) if repo else None) or key(source["project"],path)
    kind = "reported"
    score = 25
    basis = "原文报告；来源未独立核验"
    proof = db.execute("SELECT kind,basis,source_id FROM trust_proof WHERE path=? AND revision=?",(path,revision)).fetchone()
    if proof:
        kind,basis,source_id = proof
        score = SCORES[kind]
    prior=db.execute("SELECT kind,score,basis FROM source_trust WHERE source_id=? AND revision=? LIMIT 1",
                     (source_id,revision)).fetchone()
    if prior:
        kind,score,basis=prior
    day = db.execute("SELECT source_day FROM source WHERE path=? AND fingerprint=?",(path,revision)).fetchone()
    db.execute("INSERT OR IGNORE INTO source_trust VALUES(?,?,?,?,?,?,?)",(path,revision,source_id,score,kind,basis,day[0] if day else ""))

def record_distill(db, repo, source):
    rate(db,source,repo=repo)
    path=source["path"]
    chronology="archive_day" if re.match(
        r"history/[^/]+/\d{4}-\d{2}-\d{2}-|tasks/(?:tb-|artifacts/pl-)\d{8}-",path
    ) else "observed_file_day"
    db.execute("""INSERT INTO distill_timing(path, revision, source_day, date_basis, recorded_at_utc)
                  VALUES(?,?,?,?,?)""",(path,source["fingerprint"],source["source_day"],chronology,
                  datetime.now(timezone.utc).isoformat(timespec="microseconds")))

def timing(db,path,revision):
    time=db.execute("""SELECT source_day,date_basis,recorded_at_utc
                       FROM distill_timing WHERE path=? AND revision=? ORDER BY id DESC LIMIT 1""",
                    (path,revision)).fetchone()
    git=db.execute("SELECT effective_at,commit_id FROM proof_timing WHERE path=? AND revision=?",
                   (path,revision)).fetchone()
    return {"source_day":time[0] if time else None,"source_day_basis":time[1] if time else None,
            "source_day_precision":"day" if time and time[0] else None,
            "distill_recorded_at_utc":time[2] if time else None,
            "verified_git_commit_time":git[0] if git else None,
            "verified_git_revision":git[1] if git else None}

def stage(db, candidate, source, fact):
    rate(db,source)
    parts = [fact.get(k) for k in ("topic","scope","value")]
    nature = fact.get("nature")
    if nature not in ("historical","evolving") or any(not isinstance(x,str) or not x.strip() or len(x)>160 for x in parts):
        return
    db.execute("INSERT OR IGNORE INTO evolving_claim VALUES(?,?,?,?,?)",
               (candidate,*(norm(p) for p in parts), int(nature=="historical")))

def _git(repo, *args):
    result = subprocess.run(["git","-C",str(repo),*args], capture_output=True, timeout=5, check=True)
    return result.stdout

def prove(db, source, checkout, commit, rel, kind):
    """Explicit operator registration: exact committed source bytes, not LLM metadata."""
    schema(db)
    if kind not in SCORES or not re.fullmatch(r"[a-f0-9]{40,64}",commit) or not rel or ":" in rel or rel.startswith("/") or ".." in Path(rel).parts:
        raise ValueError("需要明确来源类型、完整 Git 提交和仓库内相对路径")
    # Operator-owned configuration, never metadata from a candidate or Agent report.
    catalog = json.loads(os.getenv("AMEM_TRUSTED_GIT_SOURCES","{}"))
    entries = catalog.get(source["project"], [])
    canonical = Path(checkout).resolve()
    ref = next((entry["ref"] for entry in entries
                if Path(entry["checkout"]).resolve()==canonical and entry["file"]==rel
                and entry["kind"]==kind and isinstance(entry["ref"],str)
                and re.fullmatch(r"refs/(heads|tags|remotes)/[a-zA-Z0-9._/-]+",entry["ref"])),None)
    if not ref:
        raise ValueError("仓库、正式引用、文件和类型必须匹配可信项目来源配置")
    _git(checkout,"merge-base","--is-ancestor",commit,ref)
    if _git(checkout,"cat-file","-t",commit).strip() != b"commit":
        raise ValueError("来源不是 Git 提交")
    blob = _git(checkout,"show",f"{commit}:{rel}")
    revision = source["fingerprint"]
    raw_digest = hashlib.sha256(blob).hexdigest()
    from amem.redact import redact_text
    original = blob.decode("utf-8").replace("\r\n","\n").replace("\r","\n")
    wrapped = f"# {redact_text(Path(rel).name)}\n\n{redact_text(original).rstrip()}\n".encode("utf-8")
    # A permitted blob may be registered in-vault verbatim or via the exact
    # ingest transform. Arbitrarily wrapped contents cannot claim its identity.
    if revision not in {raw_digest,hashlib.sha256(wrapped).hexdigest()}:
        raise ValueError("提交文件与 AMem 原文指纹不一致")
    if db.execute("SELECT 1 FROM source_trust WHERE path=? AND revision=?",(source["path"],revision)).fetchone():
        raise ValueError("该来源版本已评分；不能覆写首次评分")
    canonical = Path(checkout).resolve()
    # git common-dir normalizes linked worktrees; keep local path out of basis.
    common = Path(_git(canonical,"rev-parse","--path-format=absolute","--git-common-dir").decode().strip()).resolve()
    db.execute("INSERT OR IGNORE INTO trust_proof VALUES(?,?,?,?,?)",
               (source["path"],revision,kind,f"{kind}:{commit}:{rel}:{raw_digest}",key(source["project"],str(common),rel)))
    stamp = _git(checkout,"show","--no-patch","--format=%cI",commit).decode().strip()
    datetime.fromisoformat(stamp.replace("Z","+00:00"))
    db.execute("INSERT OR IGNORE INTO proof_timing VALUES(?,?,?,?)",(source["path"],revision,stamp,commit))

def _rows(db, project, *, history=False):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='evolving_claim'").fetchone():
        return []
    current = "" if history else """ AND EXISTS(
                           SELECT 1 FROM source s WHERE s.path=c.source_path AND s.fingerprint=c.fingerprint
                           AND s.project=c.project AND s.state NOT IN ('pending','skipped'))
                           AND c.status NOT IN ('superseded','revoked')"""
    return db.execute("""SELECT c.id,c.source_path,c.fingerprint,m.topic,m.scope,m.value,m.historical,
                                t.source_id,t.score,t.kind,t.basis,t.source_day
                         FROM evolving_claim m
                         JOIN prepared_candidate c ON c.id=m.candidate
                         JOIN source_trust t ON t.path=c.source_path AND t.revision=c.fingerprint
                         WHERE c.project=?"""+current,(project,)).fetchall()

def examine(db, project, candidate):
    rows = _rows(db,project)
    current = next((x for x in rows if x[0]==candidate),None)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='evolution_node'").fetchone():
        return {"state":"not_eligible"}
    history = [{"before":r[0],"after":r[1],"reason":json.loads(r[2])}
               for r in db.execute("""SELECT n.old,n.new,n.basis FROM evolution_node n
                                     JOIN prepared_candidate c ON c.id=n.new AND c.project=?
                                     WHERE n.old=? OR n.new=?""",(project,candidate,candidate))]
    if current is None or current[6]:
        return {"state":"evolution","transitions":history} if history else {"state":"not_eligible"}
    peers = [r for r in rows if r[3:5]==current[3:5] and not r[6] and r[5]!=current[5]
             and r[7]!=current[7] and r[2]!=current[2]]
    if not peers:
        return {"state":"evolution","transitions":history} if history else {"state":"no_disagreement"}
    def explained(other):
        # A newer high-ranked source alone is not a transition; the exact
        # before/after values must first be bound by the operator to a change.
        return db.execute("""SELECT 1 FROM evolution_node
                          WHERE (old=? AND new=?) OR (old=? AND new=?)""",
                          (candidate,other[0],other[0],candidate)).fetchone() is not None
    archive = {r[0]:r for r in _rows(db,project,history=True)}
    windows = [(archive[a],archive[b]) for a,b in db.execute("SELECT old,new FROM evolution_node")
               if a in archive and b in archive and archive[a][3:5]==current[3:5]]
    def matching_timeline(other):
        for before,after in windows:
            def event_day(row):
                item=timing(db,row[1],row[2])
                if item["verified_git_commit_time"]:
                    return item["verified_git_commit_time"][:10]
                return item["source_day"] if item["source_day_basis"]=="archive_day" else None
            old_day,new_day=event_day(before),event_day(after)
            if not (old_day and new_day and old_day < new_day):
                continue
            for first,second in ((current,other),(other,current)):
                if first[5]==before[5] and second[5]==after[5] and event_day(first) and event_day(second) and event_day(first)<new_day<=event_day(second):
                    return True
        return False
    open_peers = [r[0] for r in peers if not explained(r) and not matching_timeline(r)]
    if not open_peers:
        return {"state":"evolution","related":sorted(r[0] for r in peers),"transitions":history}
    related = sorted([candidate,*open_peers])
    case_id = key(project,current[3],current[4],related)
    return {"state":"needs_exam","case_id":case_id,"related":related}

def accepted_anchors(db, project, case):
    scope_prefix = {"code":"implementation:", "official_doc":"policy:", "requirement":"requirement:"}
    rows = [r for r in _rows(db, project) if r[0] in case.get("related", ())
            and r[8]>=MIN_NODE_SCORE and r[4].startswith(scope_prefix.get(r[9],"\x00"))]
    return sorted(r[0] for r in rows) if len({r[5] for r in rows}) == 1 else []

def explicit_value_support(db, candidate, case, quote):
    """Conservative text check; not semantic inference. Unknown cases stay pending."""
    rows = {r[0]:r for r in db.execute(
        "SELECT candidate,topic,scope,value FROM evolving_claim")}
    a = rows.get(candidate)
    if not a:
        return False
    _,topic,scope,value=a
    evidence=norm(quote)
    scope_name=scope.split(":",1)[-1]
    if topic not in evidence or scope_name not in evidence or not value:
        return False
    if re.search(r"不再|并非|不是|不会|不应|尚未|计划|拟定|若|假设|not |never |planned",evidence):
        return False
    def count(text):
        return len(re.findall(r"(?<![0-9a-z])"+re.escape(text)+r"(?![0-9a-z])", evidence))
    # Require a recognized direct predicate, not a number elsewhere in the quote.
    name, area = re.escape(topic), re.escape(scope_name)
    relation = r"\s*(?:[:：=]|有|包含|为|是|共|has|is)\s*"+re.escape(value)+r"(?![0-9a-z])"
    scoped = (
        r"^(?:在\s*)?"+area+r"\s*(?:中|内)?\s*"+name+relation,
        r"^"+name+r"\s*在\s*"+area+r"\s*(?:中|内)?"+relation,
        r"^"+name+relation+r"[^，,。！？;；]{0,32}[，,]\s*(?:仅)?适用(?:于)?\s*"+area+r"$",
    )
    clauses = [part.strip() for part in re.split(r"[。；;！？!\n]",evidence)]
    if count(value)!=1 or not any(re.search(p,part) for part in clauses for p in scoped):
        return False
    return all(not count(rows[i][3]) for i in case.get("related",())
               if i in rows and rows[i][3]!=value)

def _verified_git_change(project, before, after):
    if before[8] < MIN_NODE_SCORE or before[7] != after[7] or before[9] != after[9]:
        return False
    pieces = [r[10].split(":") for r in (before,after)]
    if any(len(x)!=4 for x in pieces):
        return False
    old_kind,old_commit,old_file,_ = pieces[0]
    new_kind,new_commit,new_file,_ = pieces[1]
    if old_commit == new_commit or old_file != new_file or old_kind != new_kind:
        return False
    entries = json.loads(os.getenv("AMEM_TRUSTED_GIT_SOURCES","{}")).get(project,[])
    for entry in entries:
        if entry.get("file")==new_file and entry.get("kind")==new_kind:
            checkout = entry["checkout"]
            ref = entry["ref"]
            try:
                _git(checkout,"merge-base","--is-ancestor",old_commit,new_commit)
                _git(checkout,"merge-base","--is-ancestor",new_commit,ref)
                return True
            except (OSError, subprocess.SubprocessError):
                continue
    return False

def add_node(db, project, old, new, reason):
    rows = {r[0]:r for r in _rows(db,project,history=True)}
    a,b = rows.get(old),rows.get(new)
    scope_prefix = {"code":"implementation:", "official_doc":"policy:", "requirement":"requirement:"}
    if not (a and b and a[3:5]==b[3:5] and a[5]!=b[5] and not a[6] and not b[6]
            and b[8]>=MIN_NODE_SCORE and _verified_git_change(project,a,b)
            and b[4].startswith(scope_prefix.get(b[9], "\x00"))
            and isinstance(reason,str) and reason.strip() and len(reason)<=600):
        raise ValueError("需要同一主题和适用范围的不同结论，以及匹配范围、日期更晚的可核验来源")
    evidence = dict(db.execute("SELECT id,evidence FROM prepared_candidate WHERE id IN (?,?)",(old,new)))
    for candidate in (old,new):
        if not explicit_value_support(db,candidate,{"related":[old,new]},evidence.get(candidate,"")):
            raise ValueError("前后版本的引文必须分别明确区分变化前后的值")
    db.execute("INSERT OR IGNORE INTO evolution_node VALUES(?,?,?)",(old,new,json.dumps([b[10],reason],ensure_ascii=False)))
    return {"state":"evolution","before":old,"after":new}

def confirm(db, project, candidate, case_id, reason):
    case = examine(db,project,candidate)
    if (case.get("case_id")!=case_id or not isinstance(case_id,str)
        or candidate not in accepted_anchors(db, project, case)
        or not isinstance(reason,str) or not reason.strip() or len(reason)>600):
        raise ValueError("分歧已变化，或缺少有效裁决依据")
    existing = db.execute("SELECT candidate FROM evolution_review WHERE case_id=?",(case_id,)).fetchone()
    if existing and existing[0]!=candidate:
        raise ValueError("该分歧已有裁决；不能同时给矛盾结论加分")
    db.execute("INSERT OR IGNORE INTO evolution_review VALUES(?,?,?)",(case_id,candidate,reason))
    return {"state":"confirmed","candidate":candidate,"case_id":case_id,"certification_bonus":0.05}

def bonus(db,project,candidate):
    case = examine(db,project,candidate)
    case_id = case.get("case_id")
    return 0.05 if case_id and db.execute("SELECT 1 FROM evolution_review WHERE case_id=? AND candidate=?",(case_id,candidate)).fetchone() else 0.0


def cli(argv):
    import argparse
    from amem.knowledge import _index
    from amem.store import resolve_memory_repo
    p=argparse.ArgumentParser(prog="amem evolution")
    p.add_argument("action", choices=("prove","show","node","confirm"))
    p.add_argument("target", help="prove 用来源路径；其它操作用候选 ID")
    p.add_argument("--memory-repo")
    p.add_argument("--project",required=True)
    p.add_argument("--other",default="",help="node 用较旧候选 ID；confirm 用分歧 ID")
    p.add_argument("--reason",default="")
    p.add_argument("--checkout")
    p.add_argument("--commit")
    p.add_argument("--file")
    p.add_argument("--kind",choices=tuple(SCORES))
    a=p.parse_args(argv)
    try:
        with _index(Path(resolve_memory_repo(a.memory_repo))) as db:
            schema(db)
            db.execute("BEGIN IMMEDIATE")
            if a.action=="prove":
                source=db.execute("SELECT * FROM source WHERE path=? AND project=?",(a.target,a.project)).fetchone()
                if not source or not all((a.checkout,a.commit,a.file,a.kind)):
                    raise ValueError("来源未登记或缺少 Git 核验参数")
                prove(db,source,a.checkout,a.commit,a.file,a.kind)
                out={"state":"proof_registered"}
            elif a.action=="node":
                out=add_node(db,a.project,a.other,a.target,a.reason)
            elif a.action=="confirm":
                from amem.candidate_exam import _candidate, _source_row, _inspect_candidate
                candidate = _candidate(db,a.target)
                if not candidate or not _inspect_candidate(
                    Path(resolve_memory_repo(a.memory_repo)), candidate,
                    _source_row(db,candidate["source_path"])
                )["ok"]:
                    raise ValueError("认证依据原文不可核验")
                case=examine(db,a.project,a.target)
                if not explicit_value_support(db,a.target,case,candidate["evidence"]):
                    raise ValueError("请先提供能明确区分分歧的可信依据，未加认证分")
                out=confirm(db,a.project,a.target,a.other,a.reason)
            else:
                out=examine(db,a.project,a.target)
                out["certification_bonus"]=bonus(db,a.project,a.target)
                candidate=db.execute("SELECT source_path,fingerprint FROM prepared_candidate WHERE id=? AND project=?",
                                     (a.target,a.project)).fetchone()
                if candidate:
                    out["source_timing"]=timing(db,*candidate)
        print(json.dumps(out,ensure_ascii=False))
        return 0
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(json.dumps({"error":str(exc)},ensure_ascii=False))
        return 1
