from pathlib import Path
import json
import os
import queue
import subprocess
import threading

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "build/codex"
ORIGINAL = Path((ROOT / "build/original").read_text().strip())

def fake_env(base):
    home = base / "home"
    cfg = home / ".codex"
    project = base / "project"
    cfg.mkdir(parents=True, exist_ok=True)
    project.mkdir(exist_ok=True)
    (cfg / "config.toml").write_text('model = "offline-model"\nmodel_provider = "offline"\n'
        '[model_providers.offline]\nname="local test fixture"\nbase_url="http://127.0.0.1:9/v1"\n'
        'env_key="LOCAL_TEST_TOKEN"\nwire_api="responses"\nsupports_websockets=false\nrequest_max_retries=0\nstream_max_retries=0\n'
        f'[projects.{json.dumps(str(project))}]\ntrust_level="trusted"\n')
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "CODEX_HOME": str(cfg),
           "XDG_STATE_HOME": str(home / ".local/state"), "XDG_CACHE_HOME": str(home / ".cache"),
           "XDG_CONFIG_HOME": str(home / ".config"), "XDG_DATA_HOME": str(home / ".local/share"),
           "TERM": "xterm-256color", "LANG": "C.UTF-8", "LOCAL_TEST_TOKEN": "fixture-only",
           "OPENAI_API_KEY": "fixture-only", "CODEX_SQLITE_HOME": str(cfg), "NO_COLOR": "1",
           "PYTHONDONTWRITEBYTECODE": "1", "SHELL": "/bin/bash"}
    return env, project


class Rpc:
    def __init__(self, args, env, cwd):
        self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     env=env, cwd=cwd, text=True, bufsize=1)
        self.lines = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.seq = 0

    def _read(self):
        for line in self.proc.stdout:
            self.lines.put(json.loads(line))
        self.lines.put(None)

    def send(self, method, params=None, expect=True):
        row = {"method": method}
        if params is not None:
            row["params"] = params
        if expect:
            self.seq += 1
            row["id"] = self.seq
        self.proc.stdin.write(json.dumps(row) + "\n")
        self.proc.stdin.flush()
        return self.seq

    def wait(self, seq, timeout=12):
        while True:
            row = self.lines.get(timeout=timeout)
            if row is None:
                raise AssertionError("app-server exited")
            if row.get("id") == seq:
                if "error" in row:
                    raise AssertionError(row["error"]["message"])
                return row["result"]

    def call(self, method, params=None):
        return self.wait(self.send(method, params))

    def init(self):
        r = self.call("initialize", {"clientInfo":{"name":"local-interview-tests","version":"1"},
                                   "capabilities":{"experimentalApi": True}})
        self.send("initialized", expect=False)
        return r

    def close(self):
        if self.proc.stdout.closed:
            return
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.reader.join(timeout=2)
        self.proc.stdout.close()

def options(*items):
    return [{"label": label, "description": "Последствие " + label} for label in items]

KADR = [
    {"id":"track","question":"Что делать с ручными правками?", "options":options("Сохранить ручные правки", "Создать новую дорожку")},
    {"id":"area","question":"Что распознавать повторно?", "options":options("Выделение", "Всё видео")},
    {"id":"outputs","question":"Какие результаты сохранить?", "multi": True, "options":options("Субтитры", "Отчёт", "Метки")},
    {"id":"timing","question":"Как пересчитать таймкоды?", "options":options("Сохранить границы", "Уточнить"),
     "when":{"id":"track","includes":"Сохранить ручные правки"}},
]
