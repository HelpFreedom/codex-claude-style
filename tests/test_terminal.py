import contextlib
import errno
import fcntl
import json
import os
from pathlib import Path
import select
import shutil
import signal
import sqlite3
import struct
import subprocess
import tempfile
import termios
import time
import unittest

from support import BIN, KADR, ORIGINAL, ROOT, fake_env


def until(fn, description):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(.015)
    raise AssertionError("Timeout waiting for " + description)


def putfifo(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    try:
        os.write(fd,(value + "\n").encode())
    finally:
        os.close(fd)


class Terminal:
    def __init__(self, args, env, cwd):
        self.master, slave = os.openpty()
        self.slave_name = os.ttyname(slave)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 41, 120, 0, 0))
        def tty_session():
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        self.proc = subprocess.Popen(args,stdin=slave,stdout=slave,stderr=slave,
                                     env=env,cwd=cwd,preexec_fn=tty_session)
        os.close(slave)
        self.output = b""
        self.cursor = 0

    def send(self, data):
        os.write(self.master, data.encode() if isinstance(data,str) else data)

    def expect(self, value, timeout=12):
        needle = value.encode()
        until_time = time.monotonic() + timeout
        while self.output.find(needle, self.cursor) < 0:
            left = until_time - time.monotonic()
            if left <= 0 or not select.select([self.master], [], [], max(0,left))[0]:
                break
            try:
                data = os.read(self.master, 65536)
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise
                break
            if not data:
                break
            if b"\x1b[6n" in data:
                self.send(b"\x1b[1;1R")
            if b"\x1b[c" in data:
                self.send(b"\x1b[?1;2c")
            self.output += data
        index = self.output.find(needle, self.cursor)
        if index < 0:
            raise AssertionError(f"Missing {value!r}, rc={self.proc.poll()}: {self.output[-4000:]!r}")
        self.cursor = index + len(needle)

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=6)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        os.close(self.master)


class TerminalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.env, self.project = fake_env(self.base)
        bundle = self.base / "bundle"
        bundle.mkdir()
        self.exe = bundle / "codex"
        shutil.copy2(BIN, self.exe)
        shutil.copy(ROOT / "build/companion.pyz",bundle / "companion.pyz")
        (bundle / "original").write_text(str(ROOT / "tests/backend.py"))
        self.env.update(INTERVIEW_STOCK=str(ORIGINAL),INTERVIEW_LAUNCHER=str(self.exe))

    def launch(self, name, *args, **extra):
        ctl = self.base / name
        ctl.mkdir(exist_ok=True)
        t = Terminal([self.exe,*args], {**self.env,**extra,"INTERVIEW_FIXTURE_DIR":str(ctl)},self.project)
        self.addCleanup(t.close)
        return t,ctl

    def statefile(self, native):
        root = Path(self.env["XDG_STATE_HOME"]) / "codex-interview"
        return next(p.parent / "journal.sqlite" for p in root.glob("*/*/native") if json.loads(p.read_text()) == native)

    @staticmethod
    def state(db):
        with contextlib.closing(sqlite3.connect(db)) as c:
            return c.execute("SELECT phase,releases FROM task").fetchone()

    def start(self, name):
        t,ctl = self.launch(name)
        t.expect("FIXTURE-READY")
        until(lambda: (ctl / "request.fifo").exists(), "request FIFO")
        for actor in ["root-work","child-a","child-b","short"]:
            until(lambda: (ctl / (actor + ".pid")).exists(), actor)
        db = self.statefile((ctl / "thread").read_text())
        return t,ctl,db

    def test_mid_work_child_question_two_rounds_and_independent_session(self):
        t, ctl, db = self.start("main")
        other, free, _ = self.start("independent")
        self.assertEqual(json.loads((ctl/"policy").read_text()), ["on-request","auto_review","workspaceWrite"])
        putfifo(ctl/"child-b.fifo","exit-parent")
        until(lambda:(ctl/"adopted.pid").exists(),"orphan setsid grandchild")
        actors = ["root-work","child-a","adopted"]
        for name in actors:
            putfifo(ctl/(name+".fifo"),"before")
            until(lambda:(ctl/(name+".actions")).exists(),name+" initial work")
        putfifo(ctl/"short.fifo","quit")  # an exit competes with the hold notification
        putfifo(ctl/"request.fifo","ask")
        t.expect("Жду ответа")
        self.assertEqual(self.state(db),("waiting",0))
        self.assertIn("Приостанавливаю".encode(),t.output)
        for name in actors:
            pid = int((ctl/(name+".pid")).read_text())
            self.assertIn(Path(f"/proc/{pid}/stat").read_text().rsplit(")",1)[1].split()[0],("T","t"))
            putfifo(ctl/(name+".fifo"),"queued")
        putfifo(free/"root-work.fifo","independent")
        until(lambda:(free/"root-work.actions").exists(),"independent work while held")
        # Explicit selection, custom text, multiple values, back, change answer.
        t.send("\r")
        t.expect("Отметь ответ")
        t.send("j \t")   # initially choose a new track
        t.send("tПервые 30 секунд\r\t")
        t.send(" j ")
        t.send("hhk ")    # revisit Q1, change to preserve manual edits
        t.send("\r")
        t.expect("Как пересчитать таймкоды")
        self.assertEqual(self.state(db),("waiting",0))
        for name in actors:
            self.assertEqual((ctl/(name+".actions")).read_text(),"before\n")
        self.assertFalse((ctl/"receipt").exists())
        t.send(" \r")
        t.expect("FORM-RETURNED")
        self.assertEqual(self.state(db),("work",1))
        for name in actors:
            until(lambda:(ctl/(name+".actions")).read_text()=="before\nqueued\n",name+" resumed once")
        answers = json.loads((ctl/"receipt").read_text())["answers"]
        self.assertEqual(answers["outputs"]["answers"], ["Субтитры","Отчёт"])
        self.assertEqual(answers["area"]["answers"], ["Первые 30 секунд"])
        self.assertEqual(answers["track"]["answers"], ["Сохранить ручные правки"])
        putfifo(ctl/"request.fifo","finish")
        putfifo(free/"request.fifo","finish")
        self.assertEqual(t.proc.wait(6),0)
        self.assertEqual(other.proc.wait(6),0)

    def test_disconnect_resume_and_new_track(self):
        t, ctl, db = self.start("recover")
        putfifo(ctl/"request.fifo","ask")
        t.expect("Жду ответа")
        t.send("\x1b")
        self.assertEqual(t.proc.wait(6),2)
        self.assertEqual(self.state(db),("waiting",0))
        native = (ctl/"thread").read_text()
        headless = subprocess.run([self.exe,"resume",native],input=b"",capture_output=True,
                                  env=self.env,cwd=self.project,timeout=4)
        self.assertEqual(headless.returncode,2)
        self.assertIn(native.encode(),headless.stderr)
        piped = subprocess.run([self.exe,"exec","resume",native],input=b"",capture_output=True,
                               env=self.env,cwd=self.project,timeout=4)
        self.assertEqual(piped.returncode,2)
        self.assertIn(native.encode(),piped.stderr)
        resumed,_ = self.launch("recover","resume",native)
        resumed.expect("Жду ответа")
        resumed.send("j \t \t \r")
        resumed.expect("FIXTURE-RESUMED")
        self.assertEqual(resumed.proc.wait(6),0)
        self.assertEqual(self.state(db),("work",1))
        self.assertNotIn("Как пересчитать таймкоды".encode(),resumed.output)
        argv=json.loads((ctl/"resumed").read_text())
        self.assertEqual(argv[0],native)
        self.assertIn("mcp__local_interview__decisions",argv[1])
        self.assertNotIn("Создать новую дорожку",argv[1])
        again,_ = self.launch("recover","resume",native)
        again.expect("FIXTURE-RESUMED")
        self.assertEqual(again.proc.wait(5),0)
        self.assertEqual(json.loads((ctl/"resumed").read_text()),[native])

    def test_explicit_cancel(self):
        t, ctl, db = self.start("cancel")
        putfifo(ctl/"request.fifo","ask")
        t.expect("Жду ответа")
        t.send("\x18y")
        self.assertEqual(t.proc.wait(6),130)
        self.assertEqual(self.state(db),("cancelled",0))
        self.assertFalse((ctl/"receipt").exists())

    def test_mouse_reports_across_hold_and_two_rounds(self):
        self.env["TERM"] = "xterm-kitty"
        term, ctl, db = self.start("mouse")
        pid = term.proc.pid
        monitor = int(Path(f"/proc/{pid}/task/{pid}/children").read_text().split()[0])
        mouse = "\x1b[<35;43;35M"
        # Keep the acknowledgement pending until the input loop has read a whole
        # motion packet and the beginning of another one.
        os.kill(monitor, signal.SIGSTOP)
        try:
            putfifo(ctl / "request.fifo", "ask")
            term.expect("Приостанавливаю")
            term.send(mouse + "\x1b[I\x1b[3;5R\x1b[200~\x18y\r\x1b[201~\x18")
            term.expect("Нажми y")
            term.send("n\x1b[<35;42;")
        finally:
            os.kill(monitor, signal.SIGCONT)
        term.expect("\x1b[?2004$p")
        modes = {1: 1, 1049: 1, 1000: 2, 1002: 2, 1003: 1, 1004: 1, 2026: 2, 2004: 1}
        term.send("21M" + "".join(f"\x1b[?{n};{value}$y" for n, value in modes.items()))
        term.expect("Жду ответа")
        self.assertIn(b"\x1b[?1003l", term.output)
        term.send(mouse + "\x1b[O\x1b[?1;2c\x1b[27;1:3u\x1b[200~ \t \t \r\x1b[201~\r")
        term.expect("Отметь ответ")
        self.assertEqual(self.state(db), ("waiting", 0))
        term.send(" \x1b[Ct\x1b[200~Текст\x1b[201~" + mouse + "\r\t \r")
        term.expect("таймкоды?")
        term.send(mouse + "\x1b[<0;34;12m\x1b[I")
        self.assertEqual(self.state(db), ("waiting", 0))
        term.send(" \r" + mouse + "queued-text\r")
        term.expect("FORM-RETURNED")
        self.assertEqual(self.state(db), ("work", 1))
        receipt = json.loads((ctl / "receipt").read_text())
        self.assertEqual(receipt["answers"]["area"]["answers"], ["Текст"])
        with open(term.slave_name, "rb", buffering=0, opener=lambda path, flags: os.open(path, flags | os.O_NOCTTY)) as tty:
            self.assertEqual(struct.unpack("i", fcntl.ioctl(tty, termios.FIONREAD, bytes(4)))[0], 0)
        self.assertGreater(term.output.rfind(b"\x1b[?1003h"), term.output.rfind("таймкоды?".encode()))
        putfifo(ctl / "request.fifo", "finish")
        self.assertEqual(term.proc.wait(6), 0)

    def test_forced_detach_returns_clean_input_to_bash(self):
        ctl = self.base / "shell"
        ctl.mkdir()
        script = '"$1"\nprintf "BACK-IN-BASH\\n"\nIFS= read -r reply\nprintf "SHELL-READ=[%s]\\n" "$reply"'
        term = Terminal(["/bin/bash", "--noprofile", "--norc", "-c", script, "bash", str(self.exe)],
                        {**self.env, "INTERVIEW_FIXTURE_DIR": str(ctl)}, self.project)
        self.addCleanup(term.close)
        term.expect("FIXTURE-READY")
        until(lambda: (ctl / "request.fifo").exists(), "fixture control")
        putfifo(ctl / "request.fifo", "ask")
        term.expect("Жду ответа")
        # A real Kitty Escape press followed by a burst that is still in the tty queue.
        term.send("\x1b[27u" + "\x1b[<35;43;35M" * 64)
        term.expect("BACK-IN-BASH")
        for mode in (1000, 1002, 1003, 1004, 1006, 2004):
            reset = term.output.rfind(f"\x1b[?{mode}l".encode())
            self.assertGreater(reset, term.output.index("Жду ответа".encode()))
            self.assertLess(reset, term.output.rfind("Состояние сохранено".encode()))
        term.send("ok\r")
        term.expect("SHELL-READ=[ok]")
        self.assertEqual(term.proc.wait(5), 0)
        db = self.statefile((ctl / "thread").read_text())
        self.assertEqual(self.state(db), ("waiting", 0))

    def test_pending_question_at_worker_exit_prints_resume(self):
        terminal, control, db = self.start("exit-with-question")
        native = (control / "thread").read_text()
        controller = terminal.proc.pid
        children = Path(f"/proc/{controller}/task/{controller}/children")
        monitor = int(children.read_text().split()[0])
        monitor_stat = Path(f"/proc/{monitor}/stat")
        os.kill(controller, signal.SIGSTOP)
        try:
            until(lambda: Path(f"/proc/{controller}/stat").read_text().rsplit(")", 1)[1].split()[0] == "T",
                  "hold the terminal notification reader")
            event = {"session_id": native, "hook_event_name": "PreToolUse",
                     "tool_name": "mcp__local_interview__ask", "tool_input": {"questions": KADR}}
            subprocess.run([self.exe, "--interview-hook"], input=json.dumps(event), text=True,
                           env={**self.env, "LOCAL_CODEX_INTERVIEW_RUN": str(db.parent)},
                           check=True, capture_output=True)
            putfifo(control / "request.fifo", "finish")
            until(lambda: not monitor_stat.exists() or monitor_stat.read_text().rsplit(")", 1)[1].split()[0] == "Z",
                  "foreground client and monitor to exit")
        finally:
            os.kill(controller, signal.SIGCONT)
        terminal.expect(f"resume {native}")
        self.assertEqual(terminal.proc.wait(6), 2)
        self.assertEqual(self.state(db), ("stopping", 0))
        restored, _ = self.launch("exit-with-question", "resume", native)
        restored.expect("Жду ответа")
        restored.send("\x18y")
        self.assertEqual(restored.proc.wait(6), 130)

    def test_monitor_crash_cleans_adopted_workers(self):
        t, ctl, db = self.start("monitor-crash")
        marker = Path(f"/proc/{t.proc.pid}/task/{t.proc.pid}/children")
        monitor = int(marker.read_text().split()[0])
        pids = [int(f.read_text()) for f in ctl.glob("*.pid")]
        os.kill(monitor,signal.SIGKILL)
        self.assertNotEqual(t.proc.wait(6),0)
        for pid in pids:
            self.assertFalse(Path(f"/proc/{pid}").exists())
        self.assertEqual(self.state(db),("work",0))

    def test_ui_crash_keeps_pending_answers_and_cleans_workers(self):
        t, ctl, db = self.start("ui-crash")
        putfifo(ctl/"request.fifo","ask")
        t.expect("Жду ответа")
        pids = [int(f.read_text()) for f in ctl.glob("*.pid")]
        t.proc.kill()
        t.proc.wait(6)
        for pid in pids:
            until(lambda:not Path(f"/proc/{pid}").exists(),"worker cleanup after UI SIGKILL")
        self.assertEqual(self.state(db),("waiting",0))
        resumed,_ = self.launch("ui-crash","resume",(ctl/"thread").read_text())
        resumed.expect("Жду ответа")
        resumed.send("\x18y")
        self.assertEqual(resumed.proc.wait(6),130)

    def test_explicit_project_access_policy_is_preserved(self):
        config = Path(self.env["CODEX_HOME"])/"config.toml"
        config.write_text('sandbox_mode="read-only"\napproval_policy="never"\n' + config.read_text())
        t, ctl, _ = self.start("read-only")
        self.assertEqual(json.loads((ctl/"policy").read_text()), ["never","user","readOnly"])
        putfifo(ctl/"request.fifo","finish")
        self.assertEqual(t.proc.wait(6),0)

    def test_routine_mock_runs_local_tests(self):
        (self.project/"test_math.py").write_text("import unittest\nclass T(unittest.TestCase):\n def test_sum(self): self.assertEqual(1+2,3)\n")
        t, ctl = self.launch("routine", INTERVIEW_ROUTINE="1")
        t.expect("ROUTINE-DONE")
        self.assertEqual(t.proc.wait(8),0)
        self.assertNotIn("Жду ответа".encode(),t.output)
        self.assertIn(b"OK",t.output)
