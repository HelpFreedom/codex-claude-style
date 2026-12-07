"""Resolve an ambiguous native resume only when a saved interview might be selected."""
import json
import os
from pathlib import Path
import selectors
import subprocess
import time
import unicodedata


def threads(original, cwd, all_dirs=False, include_exec=False, name=None):
    filters = {"limit": 50, "sortKey": "updated_at", "sortDirection": "desc"}
    if not all_dirs:
        filters["cwd"] = str(cwd)
    if include_exec:
        filters["sourceKinds"] = ["cli", "vscode", "exec", "appServer"]
    if name:
        filters["searchTerm"] = name
    return native_read(original, cwd, "thread/list", filters)["data"]


def native_read(original, cwd, method, params):
    p = subprocess.Popen([str(original), "app-server", "--listen", "stdio://"], cwd=cwd,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    buf = b""
    try:
        with selectors.DefaultSelector() as events:
            events.register(p.stdout, selectors.EVENT_READ)
            def send(msg):
                p.stdin.write(json.dumps(msg).encode() + b"\n")
            def call(i, method, params):
                nonlocal buf
                send({"id": i, "method": method, "params": params})
                end = time.monotonic() + 6
                while True:
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        row = json.loads(line)
                        if row.get("id") == i and "method" not in row:
                            if "error" in row:
                                raise RuntimeError("Codex не смог прочитать список сессий. Укажи UUID.")
                            return row["result"]
                    if not events.select(max(0, end - time.monotonic())):
                        raise RuntimeError("Codex не ответил на запрос списка сессий. Укажи UUID.")
                    chunk = os.read(p.stdout.fileno(), 65536)
                    if not chunk:
                        raise RuntimeError("Список сессий недоступен. Укажи UUID.")
                    buf += chunk
            call(1, "initialize", {"clientInfo":{"name":"codex-interview-picker","version":"1"},
                                   "capabilities":{"experimentalApi":True}})
            send({"method":"initialized"})
            return call(2, method, params)
    finally:
        p.stdin.close()
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        p.stdout.close()


def root_thread(original, cwd, initial):
    seen = set()
    ident = initial
    while ident not in seen:
        seen.add(ident)
        row = native_read(original, cwd, "thread/read", {"threadId":ident, "includeTurns":False})["thread"]
        if row.get("id") != ident:
            raise RuntimeError("Несовпадение ID потока в ответе Codex.")
        parent = row.get("parentThreadId")
        if parent is None:
            return ident
        ident = parent
    raise RuntimeError("Цикл в списке родительских потоков Codex.")


def label(s):
    return "".join(ch if unicodedata.category(ch)[0] != "C" else " " for ch in (s or ""))[:90]


def choose(rows, saved):
    choices = dict.fromkeys(saved)
    choices.update({r["id"]: label(r.get("name") or r.get("preview")) for r in rows})
    print("Какую сессию открыть?")
    for i, (ident, title) in enumerate(choices.items(), 1):
        print(f"{i}. {ident}  {'· сохранённая анкета' if ident in saved else ''}  {title or ''}")
    value = input("Номер, UUID или название сессии (Enter — выйти) > ").strip()
    if not value:
        return None
    if value.isdecimal() and 1 <= int(value) <= len(choices):
        return list(choices)[int(value)-1]
    return value
