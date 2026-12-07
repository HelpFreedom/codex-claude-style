from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest

from support import ROOT, ORIGINAL, fake_env


class InstallTests(unittest.TestCase):
    def test_rollback_collects_an_undisplayed_native_question(self):
        import contextlib
        import hashlib
        import uuid
        sys.path.insert(0, str(ROOT))
        from install import prepare_pending_for_rollback
        from interview import Journal, publish, decision_context
        with tempfile.TemporaryDirectory() as d:
            state = Path(d)
            folder = state / hashlib.sha256(b"test").hexdigest()[:24] / str(uuid.uuid4())
            with contextlib.closing(Journal(folder, state)) as j:
                key = publish(folder, [{"title":"Имя?"}], "root", "one", source="request_user_input_async")
                self.assertFalse((folder/"out"/key).exists())
            prepare_pending_for_rollback(state)
            with contextlib.closing(Journal(folder)) as j:
                self.assertEqual(j.state[1:], ("stopping", 0))
                j.stopped()
                token, qs = j.form()
                self.assertEqual(qs, [{"id":"q1", "question":"Имя?", "options":[]}])
                self.assertEqual(decision_context(folder), [])
                j.submit(token, {"q1":["Тест"]})
                j.receipts()
                self.assertEqual(decision_context(folder)[0]["answers"], ["Тест"])

    def test_update_and_rollback_interface_preserve_user_files(self):
        with tempfile.TemporaryDirectory() as d:
            env, project = fake_env(Path(d))
            home = Path(env["HOME"])
            cfg = Path(env["CODEX_HOME"])
            def invoke(action):
                return subprocess.run([sys.executable, "-B", ROOT / "install.py", action, "--home", home],
                                      env=env, cwd=project, capture_output=True, check=True)
            invoke("install")
            prefix = home / ".local/share/codex-interview"
            target = prefix / "bin/companion.pyz"
            new = target.read_bytes()
            old = b"previous interface"
            target.write_bytes(old)
            with (cfg / "AGENTS.md").open("a") as f:
                f.write("\nМоя дополнительная инструкция.\n")
            files = [cfg / "AGENTS.md", cfg / "config.toml", cfg / "hooks.json", home / ".bashrc",
                     prefix / "installation.json", prefix / "bin/codex", prefix / "bin/original"]
            before = [f.read_bytes() for f in files]
            invoke("update")
            self.assertEqual(target.read_bytes(), new)
            invoke("update")
            invoke("rollback-update")
            self.assertEqual(target.read_bytes(), old)
            invoke("update")
            target.write_bytes(old)  # interruption between saving the undo record and replace
            invoke("update")
            self.assertEqual(target.read_bytes(), new)
            self.assertEqual([f.read_bytes() for f in files], before)
            invoke("uninstall")
            self.assertFalse(prefix.exists())
            self.assertIn("Моя дополнительная инструкция.", (cfg / "AGENTS.md").read_text())

    def test_new_shell_rollback_and_unrelated_edits(self):
        with tempfile.TemporaryDirectory() as d:
            env, project = fake_env(Path(d))
            home = Path(env["HOME"])
            cfg = Path(env["CODEX_HOME"])
            original_config = (cfg / "config.toml").read_bytes()
            hooks = {"hooks":{"PreToolUse":[{"matcher":"Bash","hooks":[{"type":"command","command":"true"}]}]}}
            (cfg / "hooks.json").write_text(json.dumps(hooks))
            (cfg / "AGENTS.md").write_text("Инструкции владельца.\n")
            (home / ".bashrc").write_text('export PATH=' + str(ORIGINAL.parent) + ':"$PATH"\n')
            def cmd(action):
                return subprocess.run(["python3","-B",str(ROOT / "install.py"),action,"--home",str(home)],
                                      env=env,cwd=project,check=True,capture_output=True,text=True)
            def path():
                r = subprocess.run(["/bin/bash", "--noprofile", "--rcfile", str(home / ".bashrc"), "-ic",
                                    "command -v codex"],env=env,cwd=project,check=True,capture_output=True,text=True)
                return Path(r.stdout.strip())
            before = path()
            cmd("install")
            installed = path()
            self.assertEqual(installed, home / ".local/share/codex-interview/bin/codex")
            for exe in (installed, ORIGINAL):
                self.assertEqual(subprocess.check_output([exe,"--version"],env=env,cwd=project,text=True,
                                                        stderr=subprocess.DEVNULL).strip(),"codex-cli 0.174.0")
            cmd("install")
            with (home / ".bashrc").open("a") as f:
                f.write("export MY_LOCAL_CHANGE=kept\n")
            with (cfg / "AGENTS.md").open("a") as f:
                f.write("Моя следующая правка.\n")
            changed = json.loads((cfg / "hooks.json").read_text())
            changed["hooks"]["Stop"] = [{"hooks":[{"type":"command","command":"true"}]}]
            (cfg / "hooks.json").write_text(json.dumps(changed))
            cmd("uninstall")
            self.assertEqual(path(),before)
            self.assertFalse(installed.exists())
            self.assertIn("MY_LOCAL_CHANGE", (home / ".bashrc").read_text())
            self.assertEqual((cfg / "AGENTS.md").read_text(), "Инструкции владельца.\nМоя следующая правка.\n")
            restored = json.loads((cfg / "hooks.json").read_text())["hooks"]
            self.assertEqual(restored, {**hooks["hooks"],"Stop": changed["hooks"]["Stop"]})
            self.assertEqual((cfg / "config.toml").read_bytes(),original_config)

    def test_rollback_after_interrupted_install(self):
        with tempfile.TemporaryDirectory() as d:
            env, project = fake_env(Path(d))
            home = Path(env["HOME"])
            cfg = Path(env["CODEX_HOME"])
            (cfg/"hooks.json").write_text('{"hooks":{"Stop":[]}}')
            (cfg/"AGENTS.md").write_text("Существующие инструкции")
            def invoke(action):
                return subprocess.run([sys.executable,"-B",str(ROOT/"install.py"),action,"--home",str(home)],
                                      env=env,cwd=project,capture_output=True,text=True)
            self.assertEqual(invoke("install").returncode,0)
            # This is the on-disk state after a crash between .bashrc and the next file.
            (cfg/"hooks.json").write_text('{"hooks":{"Stop":[]}}')
            (cfg/"AGENTS.md").write_text("Существующие инструкции")
            self.assertNotEqual(invoke("install").returncode,0)
            self.assertEqual(invoke("uninstall").returncode,0)
            self.assertEqual((cfg/"AGENTS.md").read_text(),"Существующие инструкции")
            self.assertFalse((home/".bashrc").exists())
