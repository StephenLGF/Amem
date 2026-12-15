import sqlite3
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
import unittest
from amem import evolution as evo

class EvolutionTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE source(path,fingerprint,project,source_day,state)")
        self.db.execute("CREATE TABLE prepared_candidate(id,source_path,fingerprint,project,status,evidence)")
        evo.schema(self.db)

    def add(self, ident, value, *, topic="phases", scope="implementation:tb", nature="evolving",
            trusted=False, day="2026-12-14", fingerprint=None):
        fp=fingerprint or ident
        self.db.execute("INSERT INTO source VALUES(?,?,?,?,?)",(ident,fp,"demo",day,"awaiting_exam"))
        self.db.execute("INSERT INTO prepared_candidate VALUES(?,?,?,?,?,?)",(ident,ident,fp,"demo","awaiting_exam",f"{topic}: {value}，适用 {scope.split(chr(58),1)[-1]}"))
        if trusted:
            self.db.execute("INSERT INTO trust_proof VALUES(?,?,?,?,?)",(ident,fp,"code","real-example",ident))
        evo.stage(self.db,ident,{"path":ident,"fingerprint":fp,"project":"demo"},
                   dict(topic=topic,scope=scope,value=value,nature=nature))

    def test_disagree_then_review(self):
        self.add("a","2 phases",trusted=True)
        self.add("b","99 phases")
        self.add("c","2 phases",topic="workers")
        self.add("h","99 phases",nature="historical")
        result=evo.examine(self.db,"demo","a")
        self.assertEqual(result["related"],["a","b"])
        self.assertEqual(evo.examine(self.db,"demo","h")["state"],"not_eligible")
        self.assertEqual(evo.examine(self.db,"demo","c")["state"],"no_disagreement")
        self.assertEqual(evo.bonus(self.db,"demo","a"),0)
        evo.confirm(self.db,"demo","a",result["case_id"],"已核对部署版本")
        self.assertEqual(evo.bonus(self.db,"demo","a"),.05)
        self.assertEqual(evo.bonus(self.db,"demo","b"),0)
        with self.assertRaises(ValueError): evo.confirm(self.db,"demo","b",result["case_id"],"错误反向裁决")
        self.db.execute("UPDATE source SET fingerprint='changed' WHERE path='b'")
        self.assertEqual(evo.bonus(self.db,"demo","a"),0)

    def test_transition_requires_proof(self):
        self.add("old","2 phases")
        self.add("chat","99 phases",day="2026-12-15")
        self.add("new","99 phases",trusted=True,day="2026-12-15")
        with self.assertRaises(ValueError): evo.add_node(self.db,"demo","old","chat","聊天宣称完成")
        with patch.object(evo,"_verified_git_change",return_value=True):
            evo.add_node(self.db,"demo","old","new","代码分支已变更")
        self.assertEqual(evo.examine(self.db,"demo","new")["state"],"evolution")
        self.assertEqual(evo.examine(self.db,"demo","chat")["state"],"needs_exam")
        self.db.execute("UPDATE source SET fingerprint='next' WHERE path='old'")
        self.assertEqual(evo.examine(self.db,"demo","old")["transitions"][0]["after"],"new")
        self.assertEqual(evo.bonus(self.db,"demo","new"),0)

    def test_late_distill_does_not_move_source_event_forward(self):
        path="history/codex/2024-01-01-example.md"
        self.db.execute("INSERT INTO source VALUES(?,?,?,?,?)",(path,"fp","demo","2024-01-01","pending"))
        evo.record_distill(self.db,Path("."),{"path":path,"fingerprint":"fp","project":"demo","source_day":"2024-01-01"})
        t=evo.timing(self.db,path,"fp")
        self.assertEqual(t["source_day"],"2024-01-01")
        self.assertEqual(t["source_day_basis"],"archive_day")
        self.assertEqual(t["source_day_precision"],"day")
        self.assertGreater(t["distill_recorded_at_utc"][:10],t["source_day"])

    def test_no_implicit_trust_and_no_wrong_topic_or_number(self):
        self.add("a","2",topic="蓝莓发布",scope="implementation:生产环境",trusted=True)
        self.add("b","99",topic="蓝莓发布",scope="implementation:生产环境")
        case=evo.examine(self.db,"demo","a")
        self.assertFalse(evo.explicit_value_support(self.db,"a",case,"草莓发布在生产环境有 2 个阶段"))
        self.assertFalse(evo.explicit_value_support(self.db,"a",case,"蓝莓发布在生产环境有 99 个阶段"))
        self.assertFalse(evo.explicit_value_support(self.db,"a",case,"蓝莓发布适用于生产环境，草莓有 2 个阶段"))
        self.assertFalse(evo.explicit_value_support(self.db,"a",case,"蓝莓发布在生产环境有 2 或 99 个阶段"))
        self.assertTrue(evo.explicit_value_support(self.db,"a",case,"蓝莓发布在生产环境有 2 个阶段"))
        with self.assertRaises(ValueError):
            evo.prove(self.db,{"project":"unconfigured","path":"bogus","fingerprint":"fake"},
                      "/tmp", "a"*40,"evil.md","official_doc")
        with self.assertRaises(ValueError):
            evo.confirm(self.db,"demo","b",case["case_id"],"不能只凭聊天")

    def test_native_ingest_and_git_proof_with_exact_transformed_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            checkout=root/"project"
            vault=root/"vault"
            checkout.mkdir()
            vault.mkdir()
            def git(*args):
                return subprocess.check_output(["git","-C",str(checkout),*args],stderr=subprocess.DEVNULL).decode().strip()
            def cli(*args):
                result=subprocess.run([sys.executable,"-m","amem",*args,"--memory-repo",str(vault)],
                                      check=True,capture_output=True,text=True)
                return json.loads(result.stdout)
            git("init","-b","main")
            doc=checkout/"rule.md"
            doc.write_bytes("生产环境蓝莓发布有 2 个阶段。\n".encode())
            git("add","rule.md")
            git("-c","user.name=Test","-c","user.email=test@example.invalid","commit","-m","rule")
            revision=git("rev-parse","HEAD")
            stored=cli("ingest",str(doc),"--project","demo","--agent","codex","--json")
            path=Path(stored["path"]).relative_to(vault).as_posix()
            self.assertNotEqual(hashlib.sha256(doc.read_bytes()).hexdigest(),
                                hashlib.sha256(Path(stored["path"]).read_bytes()).hexdigest())
            config={"demo":[{"checkout":str(checkout),"ref":"refs/heads/main",
                             "file":"rule.md","kind":"official_doc"}]}
            with patch.dict(os.environ,{"AMEM_TRUSTED_GIT_SOURCES":json.dumps(config)}):
                result=cli("evolution","prove",path,"--project","demo","--checkout",str(checkout),
                           "--commit",revision,"--file","rule.md","--kind","official_doc")
            self.assertEqual(result["state"],"proof_registered")
            with sqlite3.connect(vault/".amem/knowledge.sqlite3") as db:
                self.assertEqual(db.execute("SELECT kind FROM trust_proof WHERE path=?",(path,)).fetchone()[0],"official_doc")
            from amem.knowledge import distill
            chat=checkout/"chat.md"
            chat.write_text("蓝莓发布在生产环境有 99 个阶段。",encoding="utf-8")
            chat_stored=cli("ingest",str(chat),"--project","demo","--agent","codex","--json")
            def extract(_instruction,payload):
                value="99" if "99" in payload["source"] else "2"
                evidence="蓝莓发布在生产环境有 99 个阶段。" if value=="99" else "生产环境蓝莓发布有 2 个阶段。"
                return {"facts":[{"summary":evidence,"keywords":["蓝莓发布","生产环境"],"evidence":evidence,
                                  "topic":"蓝莓发布","scope":"policy:生产环境","value":value,"nature":"evolving"}]}
            self.assertEqual(distill(vault,limit=2,project="demo",completion=extract)["prepared_candidates"],2)
            chat_path=Path(chat_stored["path"]).relative_to(vault).as_posix()
            with sqlite3.connect(vault/".amem/knowledge.sqlite3") as db:
                target=db.execute("SELECT id FROM prepared_candidate WHERE source_path=?",(chat_path,)).fetchone()[0]
                expected=db.execute("SELECT id FROM prepared_candidate WHERE source_path=?",(path,)).fetchone()[0]
            info=cli("evolution","show",expected,"--project","demo")
            self.assertEqual(info["source_timing"]["verified_git_revision"],revision)
            self.assertEqual(info["source_timing"]["source_day_basis"],"observed_file_day")
            self.assertEqual(info["source_timing"]["source_day_precision"],"day")
            self.assertTrue(info["source_timing"]["distill_recorded_at_utc"].endswith("+00:00"))
            result=cli("exam","run",target,"--project","demo","--json")
            self.assertEqual(result["candidate"],expected)
            self.assertEqual(result["certification_bonus"],.05)

    def test_reused_fingerprint_or_scope_does_not_create_case(self):
        self.add("a","2",fingerprint="same")
        self.add("copy","99",fingerprint="same")
        self.add("other","99",scope="requirement:tb")
        self.assertEqual(evo.examine(self.db,"demo","a")["state"],"no_disagreement")
        self.db.execute("INSERT INTO trust_proof VALUES('a','same','code','late proof','a')")
        evo.rate(self.db,{"path":"a","fingerprint":"same","project":"demo"})
        self.assertEqual(self.db.execute("SELECT score FROM source_trust WHERE path='a'").fetchone()[0],25)
