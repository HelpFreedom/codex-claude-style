import contextlib
import json
import os
from pathlib import Path
import queue
import select
import subprocess
import sys
import tempfile
import termios
import time
import unittest

from support import BIN, ORIGINAL, ROOT, Rpc, fake_env
from test_terminal import Terminal


class KittyTerminal(Terminal):
    """Check the visible screen, including screen swaps and partial native draws."""
    def __init__(self, args, env, cwd):
        sys.path.insert(0, "/usr/lib/kitty")
        try:
            from kitty.config import defaults
            from kitty.fast_data_types import Screen, set_options
        except ImportError as exc:
            raise unittest.SkipTest("Kitty's terminal parser is unavailable") from exc
        super().__init__(args, env, cwd)
        set_options(defaults)
        self.screen = Screen(None, 41, 120, 300, 10, 20, 0, self)

    def write(self, data):
        self.send(data)  # The terminal emulator's response to a native query.

    def expect(self, value, timeout=12):
        deadline = time.monotonic() + timeout
        while value not in "\n".join(str(self.screen.line(i)) for i in range(41)):
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self.master], [], [], left)[0]:
                raise AssertionError(f"{value!r} did not become visible on the Kitty screen")
            data = os.read(self.master, 32768)
            self.output += data
            while data:
                n = self.screen.test_commit_write_buffer(data, self.screen.test_create_write_buffer())
                self.screen.test_parse_written_data()
                data = data[n:]


class StockTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env, self.project = fake_env(Path(tmp.name))

    def server(self, *flags):
        p = Rpc([ORIGINAL,*flags,"app-server","--listen","stdio://"],self.env,self.project)
        self.addCleanup(p.close)
        p.init()
        return p

    def test_stock_default_approve_for_me_and_plan(self):
        for flags, reviewer in (([], "user"), (["--approve-for-me"], "auto_review")):
            with self.subTest(flags=flags):
                p = self.server(*flags)
                th = p.call("thread/start",{"cwd":str(self.project),"ephemeral":True})
                self.assertEqual((th["approvalPolicy"],th["approvalsReviewer"]),("on-request",reviewer))
                self.assertEqual(th["sandbox"]["type"],"workspaceWrite")
                self.assertFalse(th["sandbox"]["networkAccess"])
                modes = p.call("collaborationMode/list",{})["data"]
                self.assertEqual({m["mode"] for m in modes}, {"plan","default"})

    def test_real_human_mcp_confirmation_survives_product_submit(self):
        sys.path.insert(0,str(ROOT / "companion"))
        from interview import Journal, publish
        from support import KADR
        j = Journal(self.project.parent / "run", self.project)
        self.addCleanup(j.close)
        publish(j.folder,KADR[:1],"root","1")
        j.collect()
        j.stopped()
        p = self.server("--approve-for-me","-c",'mcp_servers.human_fixture.command="/usr/bin/python3"',
                        "-c","mcp_servers.human_fixture.args="+json.dumps([str(ROOT/"tests/human_server.py")]))
        th = p.call("thread/start",{"cwd":str(self.project),"ephemeral":True})["thread"]["id"]
        call = p.send("mcpServer/tool/call",{"threadId":th,"server":"human_fixture","tool":"confirm","arguments":{}})
        deadline=time.monotonic()+8
        while time.monotonic()<deadline:
            row=p.lines.get(timeout=deadline-time.monotonic())
            if row.get("method") == "mcpServer/elicitation/request":
                break
        else:
            self.fail("Native confirmation did not reach the client")
        self.assertEqual(row["params"]["serverName"],"human_fixture")
        j.submit(j.form()[0],{"track":["Сохранить ручные правки"]})
        j.receipts()
        self.assertEqual(j.state[1:],("work",1))
        # An explicit refusal is still needed on the independent native request ID.
        p.proc.stdin.write(json.dumps({"id":row["id"],"result":{"action":"decline","content":None,"_meta":None}})+"\n")
        p.proc.stdin.flush()
        self.assertEqual(p.wait(call)["content"][0]["text"],"decline")
        self.assertEqual(j.state[2],1)

    def test_disabled_mcp_stays_disabled(self):
        p = self.server("--approve-for-me","-c",'mcp_servers.blocked.command="/usr/bin/python3"',
                        "-c","mcp_servers.blocked.args="+json.dumps([str(ROOT/"tests/human_server.py")]),
                        "-c","mcp_servers.blocked.enabled=false")
        th = p.call("thread/start", {"cwd":str(self.project),"ephemeral":True})["thread"]["id"]
        call = p.send("mcpServer/tool/call", {"threadId":th,"server":"blocked","tool":"confirm","arguments":{}})
        while True:
            row = p.lines.get(timeout=6)
            self.assertNotEqual(row.get("method"),"mcpServer/elicitation/request")
            if row.get("id") == call:
                self.assertIn("error", row)
                break

    def test_hook_trust_screen_and_stock_resume(self):
        from test_terminal import until
        home = Path(self.env["HOME"])
        subprocess.run([sys.executable,"-B",ROOT/"install.py","install","--home",home],
                       env=self.env,cwd=self.project,capture_output=True,check=True)
        subprocess.run([ORIGINAL,"login","--with-api-key"], input=b"fixture-only\n",capture_output=True,
                       env=self.env,cwd=self.project,check=True)
        t = Terminal([home/".local/share/codex-interview/bin/codex","--no-alt-screen"],self.env,self.project)
        try:
            t.expect("Hooks need review")
            t.expect("startup/hooks")
            t.send("2")  # all three hooks belong to the empty, isolated fixture account
            t.expect("Trust all and continue")
            t.send("\r")
            t.expect("offline-model")
            t.send("Remember the local test")
            time.sleep(.16)
            t.send("\r")
            state = Path(self.env["XDG_STATE_HOME"])/"codex-interview"
            mapping = until(lambda:next(state.glob("*/*/native"),None), "native SessionStart hook to publish its ID")
            ident = json.loads(mapping.read_text())
            until(lambda:list((home/".codex/sessions").rglob("rollout-*.jsonl")), "official rollout")
        finally:
            t.close()
        p = self.server()
        h = p.call("hooks/list",{"cwds":[str(self.project)]})
        self.assertEqual([(x["trustStatus"]) for entry in h["data"] for x in entry["hooks"]], ["trusted"]*3)
        resumed = p.call("thread/resume",{"threadId":ident})
        self.assertEqual(resumed["thread"]["id"],ident)

    def test_previous_stock_session_without_interview(self):
        from test_terminal import until
        p = self.server()
        ident = p.call("thread/start", {"cwd":str(self.project)})["thread"]["id"]
        p.call("turn/start", {"threadId":ident,"input":[{"type":"text","text":"LEGACY_HISTORY_MARK"}]})
        rolls = Path(self.env["CODEX_HOME"])/"sessions"
        until(lambda:any("LEGACY_HISTORY_MARK" in f.read_text() for f in rolls.rglob("*.jsonl")), "stock history")
        p.close()  # The original writer must relinquish the native rollout.
        subprocess.run([ORIGINAL,"login","--with-api-key"],input=b"fixture-only\n",
                       env=self.env,cwd=self.project,check=True,capture_output=True)
        t = Terminal([BIN,"--no-alt-screen","resume",ident],self.env,self.project)
        try:
            t.expect("LEGACY_HISTORY_MARK")
            self.assertNotIn("Жду ответа".encode(),t.output)
        finally:
            t.close()

    def test_saved_then_live_interview_restores_native_keyboard(self):
        self.check_saved_then_live(Terminal, ["--no-alt-screen"])

    def test_saved_then_live_interviews_repaint_fullscreen_kitty(self):
        self.check_saved_then_live(KittyTerminal, [])

    def check_saved_then_live(self, terminal_class, flags):
        import hashlib
        import uuid
        from test_terminal import until
        from support import KADR
        sys.path.insert(0, str(ROOT / "companion"))
        from interview import Journal, atomic, publish, read

        p = self.server()
        ident = p.call("thread/start", {"cwd": str(self.project)})["thread"]["id"]
        p.call("turn/start", {"threadId": ident, "input": [{"type": "text", "text": "SAVED_TTY_TEST"}]})
        cfg = Path(self.env["CODEX_HOME"])
        until(lambda: any("SAVED_TTY_TEST" in f.read_text() for f in (cfg/"sessions").rglob("*.jsonl")), "history")
        p.close()
        subprocess.run([ORIGINAL, "login", "--with-api-key"], input=b"fixture-only\n", capture_output=True,
                       env=self.env, cwd=self.project, check=True)
        root = Path(self.env["XDG_STATE_HOME"]) / "codex-interview" / hashlib.sha256(os.fsencode(cfg)).hexdigest()[:24]
        folder = root / str(uuid.uuid4())
        j = Journal(folder, self.project)
        self.addCleanup(j.close)
        atomic(folder/"native", ident)
        first = publish(folder, KADR[:1], ident, "saved")
        env = {**self.env, "TERM": "xterm-kitty"}
        term = terminal_class([BIN, *flags, "resume", ident], env, self.project)
        self.addCleanup(term.close)
        term.expect("Что делать с ручными правками?")
        term.send(" \r")
        term.expect("offline-model")
        self.assertTrue((folder/"out"/first).is_file())
        before = termios.tcgetattr(term.master)
        self.assertFalse(before[3] & (termios.ICANON | termios.ECHO))
        mouse = b"\x1b[<35;166;44M"
        for question in KADR[1:3]:
            key = publish(folder, [question], ident, "live-" + question["id"])
            term.expect(question["question"])
            term.send(mouse + b"j \r")
            until(lambda: (folder/"out"/key).is_file(), "live answer for " + question["id"])
            self.assertEqual(read(folder/"out"/key)["answers"][question["id"]]["answers"], [question["options"][1]["label"]])
            self.assertEqual(termios.tcgetattr(term.master), before)
            if isinstance(term, KittyTerminal):
                term.expect("offline-model")  # Before sending any key to cause another native draw.
                self.assertFalse(any("Приостанавливаю" in str(term.screen.line(i)) for i in range(41)))
        self.assertEqual(j.state[1:], ("work", 3))
        term.send(mouse + b"/status")
        term.expect("/status")
        time.sleep(.17)
        term.send("\r")
        term.expect("Session status")
        self.assertNotIn(b"^[[<35;", term.output)

    def test_real_native_terminal_and_old_client(self):
        subprocess.run([ORIGINAL,"login","--with-api-key"],input=b"fixture-only\n",capture_output=True,
                       env=self.env,cwd=self.project,check=True,timeout=5)
        for exe in (BIN,ORIGINAL):
            with self.subTest(executable=exe.name):
                t = Terminal([exe,"--no-daemon","--no-alt-screen"],self.env,self.project)
                try:
                    t.expect("offline-model")
                    t.send("/status")
                    t.expect("/status")
                    time.sleep(.16)  # native TUI paste-burst debounce
                    t.send("\r")
                    t.expect("Session status")
                    t.send("\x1b")
                    t.expect("Ask Codex")
                    if exe == BIN:
                        t.send("/debug-config")
                        t.expect("/debug-config")
                        time.sleep(.16)
                        t.send("\r")
                        t.expect("auto_review")
                    t.send("/plan")
                    t.expect("/plan")
                    time.sleep(.16)
                    t.send("\r")
                    t.expect("Plan mode")
                finally:
                    t.close()
