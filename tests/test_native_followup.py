"""Exercise the installed TUI, its hooks and the model tool dispatcher on loopback."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from support import ORIGINAL, ROOT, fake_env, options
from test_terminal import Terminal, until

sys.path.insert(0, str(ROOT / "companion"))
from interview import Journal, decision_context


def function(name, ident, args, namespace=None):
    item = {"type": "function_call", "id": ident, "call_id": ident, "name": name, "arguments": json.dumps(args)}
    if namespace:
        item["namespace"] = namespace
    return item


def decisions(ident):
    return {"type": "custom_tool_call", "id": ident, "call_id": ident, "name": "exec",
            "input": "text((await tools.mcp__local_interview__decisions({})).content)"}


def message(value):
    return {"type": "message", "id": "msg_" + value, "role": "assistant",
            "content": [{"type": "output_text", "text": value}]}


def output(request, ident):
    return next(item["output"] for item in request["input"] if item.get("call_id") == ident and "output" in item)


class FollowupTests(unittest.TestCase):
    def start_session(self, script):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env, project = fake_env(Path(temp.name))
        env.update(TERM="xterm-kitty", HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9",
                   ALL_PROXY="http://127.0.0.1:9", NO_PROXY="127.0.0.1")
        self.requests = {}
        self.root = None
        case = self

        class Fixture(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                if self.path != "/v1/responses":
                    self.send_error(404)
                    return
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                who = self.headers["thread-id"]
                if case.root is None:
                    case.root = who
                calls = case.requests.setdefault(who, [])
                calls.append(request)
                rid = f"resp_{who}_{len(calls)}"
                facts = {"id": rid, "object": "response", "model": request["model"]}
                events = [{"type": "response.created", "response": {**facts, "status": "in_progress"}}]
                items = script(who, calls)
                for i, item in enumerate(items):
                    for event in ("response.output_item.added", "response.output_item.done"):
                        events.append({"type": event, "output_index": i, "item": item})
                events.append({"type": "response.completed", "response": {**facts, "status": "completed", "output": items}})
                body = "".join("event: " + e["type"] + "\ndata: " + json.dumps(e) + "\n\n" for e in events).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        try:
            server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        except PermissionError:
            self.skipTest("the test needs a local loopback listening socket")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        cfg = Path(env["CODEX_HOME"]) / "config.toml"
        cfg.write_text(cfg.read_text().replace("127.0.0.1:9/v1", f"127.0.0.1:{server.server_port}/v1")
                       .replace('"offline-model"', '"gpt-6.2-astra"'))
        subprocess.run([sys.executable, "-B", ROOT/"install.py", "install", "--home", env["HOME"]],
                       env=env, cwd=project, check=True, capture_output=True)
        subprocess.run([ORIGINAL, "login", "--with-api-key"], env=env, cwd=project,
                       input=b"fixture-only\n", check=True, capture_output=True)
        launcher = Path(env["HOME"]) / ".local/share/codex-interview/bin/codex"
        self.term = Terminal([launcher, "--no-alt-screen"], env, project)
        self.addCleanup(self.term.close)
        self.term.expect("startup/hooks")
        self.term.send("2")
        self.term.expect("Trust all and continue")
        self.term.send("\r")
        self.term.expect("GPT-6.2-Astra")
        self.native_mode = termios.tcgetattr(self.term.master)
        self.term.send("Run the local followup fixture with the requested agents")
        time.sleep(.17)
        self.term.send("\r")
        state = Path(env["XDG_STATE_HOME"]) / "codex-interview"
        self.j = Journal(next(state.glob("*/*/journal.sqlite")).parent)
        self.addCleanup(self.j.close)
        self.rollouts = cfg.parent / "sessions"

    def test_native_async_question_stops_tree_before_native_queue(self):
        questions = [{"title": "Есть тестовый аккаунт?", "options": ["Сейчас нет", "Укажу отдельно"]},
                     {"title": "Как назвать отчёт?"}]

        def reply(who, calls):
            if len(calls) == 1:
                return [function("request_user_input_async", "fc_question", {"questions": questions})]
            if len(calls) == 2:
                return [decisions("fc_decisions")]
            return [message("FOLLOWUP_FIXTURE_DONE")]

        self.start_session(reply)
        self.term.expect("Есть тестовый аккаунт?")
        self.assertEqual(self.j.state[1:], ("waiting", 0))
        self.assertEqual(len(self.requests[self.root]), 1)
        self.term.send("\x1b[<35;166;44Mj \ttлокально\r\r")
        self.term.expect("FOLLOWUP_FIXTURE_DONE")
        self.assertEqual(self.j.state[1:], ("work", 1))
        self.assertEqual(termios.tcgetattr(self.term.master), self.native_mode)
        self.assertEqual([row["answers"] for row in decision_context(self.j.folder)], [["Укажу отдельно"], ["локально"]])
        calls = self.requests[self.root]
        self.assertIn("mcp__local_interview__decisions", str(output(calls[1], "fc_question")))
        self.assertIn("локально", str(output(calls[2], "fc_decisions")))
        self.assertNotIn(b"Queued follow-up inputs", self.term.output)
        roll = next(self.rollouts.rglob("rollout-*.jsonl"))
        events = [json.loads(line)["payload"] for line in roll.read_text().splitlines()]
        self.assertFalse(any(row.get("item", {}).get("delivery") == "async" for row in events))

    def test_native_spawned_question_blocks_parent_and_sibling(self):
        parent_busy, peer_busy, deliver = (threading.Event() for _ in range(3))
        sent = {name: threading.Event() for name in ("root", "peer")}
        roles = {}

        def reply(who, calls):
            if who == self.root:
                role = "root"
            else:
                if who not in roles:
                    roles[who] = "asker" if roles else "peer"
                role = roles[who]
            if role == "root" and len(calls) == 1:
                return [function("spawn_agent", "fc_" + tag,
                                 {"task_name": tag.lower(), "message": "FIXTURE_" + tag + "_TASK", "fork_turns": "none"},
                                 "collaboration") for tag in ("PEER", "ASKER")]
            if (role == "root" and len(calls) == 2) or (role == "peer" and len(calls) == 1):
                (parent_busy if role == "root" else peer_busy).set()
                deliver.wait(12)
                sent[role].set()
                return [decisions("read_" + role)]
            if role == "asker" and len(calls) == 1:
                parent_busy.wait(6)
                peer_busy.wait(6)
                qs = [{"id":"choice", "question":"Выбор дочернего агента?", "options":options("Один", "Два")},
                      {"id":"details", "question":"Уточнить второй вариант?", "options":options("Да", "Позже"),
                       "when":{"id":"choice", "includes":"Два"}}]
                arguments = json.dumps({"questions": qs}, ensure_ascii=False)
                return [{"type":"custom_tool_call", "id":"fc_child_question", "call_id":"fc_child_question",
                         "name":"exec", "input":"text((await tools.mcp__local_interview__ask(" + arguments + ")).content)"}]
            if role == "asker" and len(calls) == 2:
                return [decisions("read_asker")]
            return [message("FINISHED_" + role)]

        self.start_session(reply)
        self.addCleanup(deliver.set)
        self.term.expect("Выбор дочернего агента?")
        self.assertTrue(parent_busy.is_set() and peer_busy.is_set())
        self.assertEqual(set(roles.values()), {"asker", "peer"})
        self.assertEqual(self.j.state[1:], ("waiting", 0))
        counts = {k: len(v) for k, v in self.requests.items()}
        deliver.set()
        self.assertTrue(all(e.wait(2) for e in sent.values()))
        self.term.send("j \r")
        self.term.expect("Уточнить второй вариант?")
        self.assertEqual({k: len(v) for k, v in self.requests.items()}, counts)
        self.assertEqual(self.j.state[1:], ("waiting", 0))
        self.term.send(" \r")
        for who, role in [(self.root, "root"), *roles.items()]:
            calls = self.requests[who]
            until(lambda: any(m.get("call_id") == "read_" + role and "output" in m
                              for m in calls[-1]["input"]), "decision received by " + role)
            self.assertIn("Два", str(output(calls[-1], "read_" + role)))
        self.assertEqual(self.j.state[1:], ("work", 1))
