"""No external models or personal state. Synthetic credentials and isolated repos."""
from contextlib import closing
import io,json,os,subprocess,tempfile,unittest,zipfile
from pathlib import Path
from unittest.mock import patch
import model_gateway as gw
from hub_store import HubStore
from workspace_editor import workspace_editor


class Models(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.h=HubStore(self.root/"test.db")
        self.h.get_or_create_room("R",cwd=str(self.root))
        self.h.update_room("R",commander="codex",swarmEnabled=True,codexSandbox="workspace-write")
        self.profile=dict(label="中文配置",base="http://localhost:9901/v1",model="local",protocol="chat",scope="none")

    def call(self,op,**opts):
        return gw.model_center(self.h,dict(roomId="R",operation=op,**opts))

    def test_keys_bound_to_original_service(self):
        if os.name!="nt": self.skipTest("DPAPI")
        k="synthetic-test-12345"
        saved=self.call("save",**self.profile,key=k)
        self.assertNotIn(k,str(saved))
        ident=saved["id"]
        self.assertTrue(gw._profile(self.h,ident)["credential"]!=k.encode())
        self.assertEqual(gw._protect(gw._profile(self.h,ident)["credential"],True),k.encode())
        with self.assertRaises(ValueError):
            self.call("save",**{**self.profile,"base":"https://elsewhere.invalid/v1"},id=ident)
        self.call("save",**self.profile,id=ident,clear=True)
        self.assertFalse(gw._profile(self.h,ident)["credential"])

    def test_history_and_team_cannot_change_service_in_place(self):
        ident=self.call("save",**self.profile)["id"]
        for changes in ({"base":"https://elsewhere.invalid/v1", "clear":True},
                        {"protocol":"responses", "key":"synthetic"}):
            with self.assertRaisesRegex(ValueError,"添加模型"):
                self.call("save",**{**self.profile,**changes},id=ident)
        self.assertEqual(gw._profile(self.h,ident)["base"],self.profile["base"])
        self.assertEqual(gw._profile(self.h,ident)["protocol"],"chat")

    def test_endpoint_validation(self):
        for base in ("ftp://localhost","http://remote.invalid","https://user@example.invalid/v1","https://example.invalid/v1?key=unsafe"):
            with self.assertRaises(ValueError):
                self.call("save",**{**self.profile,"base":base})
        self.assertIsNone(gw._NoFollow().redirect_request())

    def test_protocols_and_caching(self):
        for kind,body,pair in [
            ("responses",dict(output=[{"type":"message","content":[{"type":"output_text","text":"ok"}]}],
                   usage={"input_tokens":15,"output_tokens":10,"input_tokens_details":{"cached_tokens":7}}),(15,10,7)),
            ("chat",dict(choices=[{"message":{"content":"ok"}}],
                   usage={"prompt_tokens":15,"completion_tokens":10}),(15,10,0)),
            ("anthropic",dict(content=[{"type":"text","text":"ok"}],
                   usage={"input_tokens":8,"output_tokens":10,"cache_creation_input_tokens":1,"cache_read_input_tokens":6}),(15,10,6))]:
            with patch("model_gateway.urllib.request.build_opener") as client:
                request=client.return_value.open
                request.return_value=io.BytesIO(json.dumps(body).encode())
                reply=gw._post(dict(self.profile,credential=b"",protocol=kind),[{"role":"user","content":"hi"}])
                self.assertEqual(reply,("ok",*pair))
                self.assertTrue(request.call_args.args[0].full_url.endswith(gw._PROTOCOLS[kind]))

    def test_history_and_receipts(self):
        ident=self.call("save",**self.profile)["id"]
        with patch("model_gateway._post",return_value=("ok",15,10,4)):
            self.assertEqual(self.call("chat",id=ident,text="hi")["tokens"],25)
            self.call("chat",id=ident,text="hello")
        self.assertEqual(len(self.call("history",id=ident)["messages"]),4)
        self.assertEqual(sum(row["totalTokens"] for row in self.h.list_token_ledger(room_id="R")),50)
        self.h.get_or_create_room("S",cwd=str(self.root))
        self.assertFalse(gw.model_center(self.h,dict(operation="history",id=ident,roomId="S"))["messages"])
        with patch("model_gateway._post",side_effect=ValueError("bad")),self.assertRaises(ValueError):
            self.call("chat",id=ident,text="fail")
        self.assertEqual(self.h.list_recent_tasks("R")[0]["status"],"failed")

    def test_step_policy_and_api_team(self):
        ident=self.call("save",**self.profile)["id"]
        self.call("policy",policy="step")
        self.assertEqual(self.call("list")["policy"],"step")
        self.call("team",id=ident)
        bp=self.h.resolve_room_swarm_blueprint("R")["effective"]
        for role in ("planner","implementer","verifier","helpers"):
            self.assertEqual((bp[role]["vendor"],bp[role]["model"]),("api",ident))
        self.assertEqual(bp["implementer"]["permMode"],"readonly_plan")
        self.call("policy",policy="auto")
        self.assertEqual(self.h.get_room("R")["agOrchestrateMode"],"auto_orchestrate")

    def test_readonly_model_cannot_write(self):
        ident=self.call("save",**{**self.profile,"scope":"write"})["id"]
        sample={"name":"bob","model":ident,"role":"worker","workspaceMode":"inherit"}
        reply=json.dumps({"hub_tool":"save","path":"unsafe","text":"stop"})
        with patch("model_gateway._post",return_value=(reply,10,5,0)):
            for readonly in (True,False):
                with self.assertRaises(ValueError):
                    gw.run_api_worker(self.h,"R",sample,"request",self.root,readonly,lambda:False)
        self.assertFalse((self.root/"unsafe").exists())

    def test_isolated_worker_read_save_and_commit(self):
        self._run_worker("auto_review")

    def test_manual_worker_cannot_bypass_host_with_commit_tool(self):
        self._run_worker("manual")

    def _run_worker(self,policy):
        from swarm_worktree import ensure_worktree
        from swarm_engine import SwarmEngine
        from turn_control import set_commit_policy
        import threading
        from types import SimpleNamespace
        repo=self.root/"source"
        repo.mkdir()
        env=dict(GIT_CONFIG_GLOBAL=str(self.root/"config"),GIT_CONFIG_NOSYSTEM="1",GIT_CONFIG_COUNT="0",
                 GIT_AUTHOR_NAME="local",GIT_AUTHOR_EMAIL="test@invalid",GIT_COMMITTER_NAME="local",GIT_COMMITTER_EMAIL="test@invalid")
        self.enterContext(patch.dict(os.environ,env))
        def git(*args,cwd=repo):
            return subprocess.run(["git",*args],cwd=cwd,capture_output=True,check=True).stdout
        git("init","-q")
        (repo/"a.txt").write_text("original")
        git("add","a.txt")
        git("commit","-m","test")
        self.h.update_room("R",cwd=str(repo))
        wt=ensure_worktree(str(repo),"R","bob",self.root/"isolation")
        ident=self.call("save",**{**self.profile,"scope":"write"})["id"]
        self.h.upsert_swarm_member("R","bob",role="worker",vendor="api",model=ident,brief="write [files] a.txt",
            workspace_mode="share",workspace_path=wt["workspacePath"],workspace_branch=wt["workspaceBranch"],
            perm_mode="full_access",base_commit=wt["baseCommit"],state="waiting")
        self.h.upsert_swarm_member("R","qa",role="verifier",vendor="codex",engine="cli",perm_mode="readonly_plan",state="waiting")
        engine=SwarmEngine(self.h,None)
        with closing(self.h._connect()) as db:
            engine._reviews.assign(db,"R","bob","qa")
        set_commit_policy(self.h,"R",policy)
        def spawn(*,target,args,**kwargs):
            return SimpleNamespace(start=lambda:target(*args))
        replies=[json.dumps({"hub_tool":"read","path":"a.txt"}),json.dumps({"hub_tool":"save","path":"a.txt","text":"new"}),
                 "[commit] updated\n[files] a.txt" if policy=="auto_review" else json.dumps({"hub_tool":"commit","message":"updated"})]
        with patch("model_gateway._post",side_effect=[(v,15,10,0) for v in replies]),patch("swarm_engine.threading",wraps=threading) as threads:
            threads.Thread=spawn
            self.assertTrue(engine._launch_member_turn("R","bob",startup=True))
        error=self.h.get_swarm_member("R","bob")["lastError"]
        self.assertEqual((Path(wt["workspacePath"])/"a.txt").read_text(),"new",error)
        content=git("show","HEAD:a.txt",cwd=wt["workspacePath"])
        review=engine._reviews.get("R","bob")
        if policy=="auto_review":
            self.assertEqual(content,b"new",error)
            self.assertEqual((review["reviewStatus"],review["reviewer"]),("in_review","qa"))
            self.assertEqual(review["reviewHead"],git("rev-parse","HEAD",cwd=wt["workspacePath"]).decode().strip())
        else:
            self.assertEqual(content,b"original")
            self.assertIn("不允许该工具操作",error)
        self.assertEqual((repo/"a.txt").read_text(),"original")

    def test_archive_preview_search_limits(self):
        p=self.root/"目录";p.mkdir()
        with zipfile.ZipFile(p/"中文.zip","w") as z:
            z.writestr("文档.txt","文本")
            z.writestr("../不解压.txt","test")
        def call(op="preview",**args):
            return workspace_editor(self.root,operation=op,workspace=str(self.root),path="目录/中文.zip",**args)
        out=call()
        self.assertEqual(out["kind"],"zip")
        self.assertEqual(call(archive_index=0,revision=out["revision"])["text"],"文本")
        self.assertFalse(call(archive_index=0,revision="stale")["ok"])
        self.assertFalse((self.root/"不解压.txt").exists())
        self.assertEqual(call("search",query="中文")["entries"][0]["path"],"目录/中文.zip")
        for raw,kind in [(b"%PDF-1.7","pdf"),(b"\x89PNG\r\n\x1a\n","image")]:
            (p/"中文.zip").write_bytes(raw)
            self.assertEqual(call()["kind"],kind)
