#!/usr/bin/python3
"""Scripted terminal worker. All JSON-RPC traffic uses the installed OpenAI app-server over stdio."""
import json
import os
from pathlib import Path
import subprocess
import sys

from support import KADR, Rpc

CONTROL = Path(os.environ["INTERVIEW_FIXTURE_DIR"])


def actor(name):
    fifo = CONTROL / (name + ".fifo")
    os.mkfifo(fifo, 0o600)
    with os.fdopen(os.open(fifo, os.O_RDWR), "r") as src:
        (CONTROL / (name + ".pid")).write_text(str(os.getpid()))
        for cmd in src:
            if cmd.strip() == "quit":
                return
            if cmd.strip() == "exit-parent":
                if os.fork():
                    os._exit(0)
                os.setsid()
                actor("adopted")
                return
            with (CONTROL / (name + ".actions")).open("a") as out:
                out.write(cmd)


if sys.argv[1:2] == ["actor"]:
    actor(sys.argv[2])
    sys.exit(0)

if "app-server" in sys.argv:
    stock = os.environ["INTERVIEW_STOCK"]
    os.execv(stock, [stock, *sys.argv[1:]])

if "resume" in sys.argv:
    (CONTROL / "resumed").write_text(json.dumps(sys.argv[sys.argv.index("resume")+1:], ensure_ascii=False))
    print("FIXTURE-RESUMED",flush=True)
    sys.exit(0)

flags = sys.argv[1:]
original = os.environ["INTERVIEW_STOCK"]
rpc = Rpc([original, *flags, "app-server", "--listen", "stdio://"], os.environ, Path.cwd())
workers = []
try:
    rpc.init()
    root = rpc.call("thread/start", {"cwd":os.getcwd(),"ephemeral":False})
    (CONTROL / "thread").write_text(root["thread"]["id"])
    (CONTROL / "policy").write_text(json.dumps([root["approvalPolicy"],root["approvalsReviewer"],root["sandbox"]["type"]]))
    # The test driver explicitly supplies a native SessionStart event. Live hook trust is tested separately.
    hook = {"session_id":root["thread"]["id"],"hook_event_name":"SessionStart"}
    subprocess.run([os.environ["INTERVIEW_LAUNCHER"],"--interview-hook"],input=json.dumps(hook),text=True,
                   stdout=subprocess.DEVNULL,check=True)
    if os.environ.get("INTERVIEW_ROUTINE") == "1":
        subprocess.run([sys.executable, "-B", "-m", "unittest", "test_math"],check=True)
        print("ROUTINE-DONE",flush=True)
    else:
        for name in ("root-work", "child-a", "child-b", "short"):
            workers.append(subprocess.Popen([sys.executable, __file__, "actor", name]))
        print("FIXTURE-READY",flush=True)
        fifo = CONTROL / "request.fifo"
        os.mkfifo(fifo, 0o600)
        with os.fdopen(os.open(fifo, os.O_RDWR), "r") as request:
            trigger = request.readline().strip()
        if trigger == "ask":
            # A separate official thread issues the MCP call. No model, account or network is involved.
            child = rpc.call("thread/start", {"cwd":os.getcwd(),"ephemeral":True})["thread"]["id"]
            bound = {"session_id":root["thread"]["id"],"agent_id":child,"hook_event_name":"SubagentStart"}
            subprocess.run([os.environ["INTERVIEW_LAUNCHER"],"--interview-hook"],input=json.dumps(bound),
                           text=True,stdout=subprocess.DEVNULL,check=True)
            call = rpc.send("mcpServer/tool/call", {"threadId":child,"server":"local_interview","tool":"ask",
                              "arguments":{"questions":KADR}})
            result = rpc.wait(call, timeout=None)
            assert not result.get("isError"), result
            (CONTROL / "receipt").write_text(result["content"][0]["text"])
            print("FORM-RETURNED",flush=True)
            with os.fdopen(os.open(fifo, os.O_RDWR), "r") as request:
                request.readline()
finally:
    for child in workers:
        if child.poll() is None:
            child.terminate()
        child.wait()
    rpc.close()
