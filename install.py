#!/usr/bin/env python3
"""Install the adjacent tested build for Bash. The npm-managed executable keeps its path."""
import argparse
import base64
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "companion"))
from bridge import GUIDANCE
from interview import Journal

SHELL_BEGIN, SHELL_END = "# >>> codex-interview >>>", "# <<< codex-interview <<<"
DOC_BEGIN, DOC_END = "<!-- codex-interview begin -->", "<!-- codex-interview end -->"


def content(path):
    return path.read_bytes() if path.exists() else None


def put(path, data, mode=0o600):
    if data is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            os.fchmod(fd, stat.S_IMODE(path.stat().st_mode) if path.exists() else mode)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
        parent = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        Path(name).unlink(missing_ok=True)


def block(old, begin, text, end):
    old = old or b""
    if begin.encode() in old or end.encode() in old:
        raise ValueError("Обнаружен существующий блок " + begin)
    addition = (("" if not old or old.endswith(b"\n") else "\n") +
                begin + "\n" + text + "\n" + end + "\n").encode()
    return old + addition, addition.decode()


def hooks(data, cmd, add):
    conf = json.loads(data or "{}")
    groups = conf.setdefault("hooks", {})
    for event in ("SessionStart", "SubagentStart", "PreToolUse"):
        entry = {"hooks": [{"type": "command", "command": cmd}]}
        entries = groups.setdefault(event, [])
        if add:
            if entry in entries:
                raise ValueError("Такой хук уже зарегистрирован.")
            entries.append(entry)
        else:
            if entries.count(entry) != 1:
                raise ValueError("Изменена запись хука " + event + ". Отмена остановлена до записи.")
            entries.remove(entry)
            if not entries:
                del groups[event]
    return (json.dumps(conf, ensure_ascii=False, indent=2) + "\n").encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def transaction(changes):
    applied = []
    try:
        for path, before, after in changes:
            if content(path) != before:
                raise ValueError("Параллельно изменён " + str(path))
            put(path, after)
            applied.append((path, before, after))
    except BaseException:
        for path, before, after in reversed(applied):
            if content(path) == after:
                put(path, before)
        raise


def prepare_pending_for_rollback(state_dir):
    # Old supervisors can resume native questions already collected in SQLite.
    # An interrupted handoff can leave only an inbox file. Adopt it under the
    # same owner lock as the supervisor, without answering or releasing anything.
    for folder in {p.parent.parent for p in state_dir.glob("*/*/in/async-*")
                   if not (p.parent.parent / "out" / p.name).exists()}:
        with (folder / "owner.lock").open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue  # The live owner is responsible for its current interview.
            with contextlib.closing(Journal(folder)) as journal:
                journal.collect()


def update_interface(prefix, marker, rollback, state_dir):
    if not marker.is_file():
        raise ValueError("Дополнение ещё не установлено.")
    target = prefix / "bin/companion.pyz"
    backup = prefix / "interface-backup.json"
    current = target.read_bytes()
    saved = json.loads(backup.read_bytes()) if backup.exists() else None
    previous = base64.b64decode(saved["previous"], validate=True) if saved else None
    if saved and current != previous and digest(current) != saved["after"]:
        raise ValueError("Установленный интерфейс изменён после обновления.")
    if rollback:
        if saved:
            prepare_pending_for_rollback(state_dir)
            put(target, previous)
            backup.unlink()
        print("Предыдущая версия интерфейса восстановлена." if saved else "Обновления для отката нет.")
        return
    # This update changes only the Python interface for the existing native launcher.
    if (prefix / "bin/codex").read_bytes() != (ROOT / "build/codex").read_bytes():
        raise ValueError("Установленный нативный компонент отличается от проверенной сборки.")
    new = (ROOT / "build/companion.pyz").read_bytes()
    if current == new:
        print("Проверенная версия интерфейса уже установлена.")
        return
    # Persist an undo record first. A crash on either side of replace is recoverable.
    put(backup, json.dumps({"previous": base64.b64encode(current).decode("ascii"),
                            "after": digest(new)}).encode())
    put(target, new)
    print("Интерфейс обновлён. Предыдущая версия сохранена для rollback-update.")


def run(args):
    home = Path(args.home).resolve()
    prefix = home / ".local/share/codex-interview"
    cfg = Path(args.codex_home).resolve() if args.codex_home else home / ".codex"
    files = [(home / ".bashrc").resolve(), (cfg / "AGENTS.md").resolve(), (cfg / "hooks.json").resolve()]
    marker = prefix / "installation.json"
    binary = prefix / "bin/codex"
    hook_cmd = shlex.quote(str(binary)) + " --interview-hook"
    if args.action in ("update", "rollback-update"):
        state_dir = Path(os.environ.get("XDG_STATE_HOME") or home / ".local/state") / "codex-interview"
        update_interface(prefix, marker, args.action == "rollback-update", state_dir)
        return
    if args.action == "uninstall":
        if not marker.exists():
            print("Установка отсутствует.")
            return
        m = json.loads(marker.read_text())
        if list(map(str, files)) != m["files"]:
            raise ValueError("Каталог настроек отличается от сохранённого.")
        changes = []
        for i, f in enumerate(files):
            old = content(f)
            if old is None:
                continue
            prior = (prefix / f"before-{i}").read_bytes() if m["existed"][i] else None
            if old == prior:
                continue  # A partially installed or already reverted file.
            if digest(old) == m["hashes"][i]:
                new = prior
            elif i < 2:
                addition = m["blocks"][i].encode()
                if old.count(addition) != 1:
                    raise ValueError("Изменён установленный блок в " + str(f))
                new = old.replace(addition, b"", 1)
            else:
                new = hooks(old, hook_cmd, False)
            changes.append((f, old, new))
        transaction(changes)
        # Remove only our known files. Keep user data and all session decisions.
        for i in range(3):
            (prefix / f"before-{i}").unlink(missing_ok=True)
        for name in ("codex", "companion.pyz", "original"):
            (prefix / "bin" / name).unlink(missing_ok=True)
        (prefix / "interface-backup.json").unlink(missing_ok=True)
        marker.unlink()
        for d in (prefix / "bin", prefix):
            with contextlib.suppress(OSError):
                d.rmdir()
        print("Откачено. Оригинал:", m["original"])
        return
    if marker.exists():
        m = json.loads(marker.read_text())
        for i, f in enumerate(files):
            current = content(f) or b""
            if i < 2:
                ok = m["blocks"][i].encode() in current
            else:
                try:
                    hooks(current, hook_cmd, False)
                    ok = True
                except ValueError:
                    ok = False
            if not ok:
                raise ValueError("Установка прервана либо изменена. Запусти uninstall перед повтором.")
        print("Уже установлено:", binary)
        return
    if prefix.exists():
        raise ValueError("Каталог установки уже занят: " + str(prefix))
    for name in ("codex", "original", "companion.pyz"):
        if not (ROOT / "build" / name).is_file():
            raise ValueError("Сначала выполни make test.")
    original = Path((ROOT / "build/original").read_text().strip()).resolve()
    version = subprocess.check_output([original, "--version"], text=True).strip()
    if version != "codex-cli 0.174.0":
        raise ValueError("Для этой сборки проверен релиз 0.174.0. Найден " + version)
    old = [content(f) for f in files]
    shell, b0 = block(old[0], SHELL_BEGIN, 'export PATH=' + shlex.quote(str(binary.parent)) + ':"$PATH"', SHELL_END)
    doc, b1 = block(old[1], DOC_BEGIN, GUIDANCE, DOC_END)
    after = [shell, doc, hooks(old[2], hook_cmd, True)]
    # Publish an intact executable bundle before adding it to any startup file.
    prefix.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".codex-interview-", dir=prefix.parent))
    published = False
    try:
        (stage / "bin").mkdir()
        for name in ("codex", "original", "companion.pyz"):
            shutil.copy2(ROOT / "build" / name, stage / "bin" / name)
        for i, data in enumerate(old):
            if data is not None:
                put(stage / f"before-{i}", data)
        meta = {"files": list(map(str, files)), "existed": [v is not None for v in old],
                "hashes": [digest(v) for v in after], "blocks": [b0, b1], "original": str(original)}
        put(stage / marker.name, json.dumps(meta).encode())
        stage.rename(prefix)
        published = True
        transaction(list(zip(files, old, after)))
    except BaseException:
        shutil.rmtree(prefix if published else stage)
        raise
    print("Установлено:", binary, "\nОригинал:", original)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["install", "update", "rollback-update", "uninstall"])
    parser.add_argument("--home", default=str(Path.home()), help="пользовательский каталог для установки или теста")
    parser.add_argument("--codex-home", help="каталог глобальных инструкций и hooks.json")
    args = parser.parse_args()
    if args.codex_home is None and Path(args.home).resolve() == Path.home().resolve():
        args.codex_home = os.environ.get("CODEX_HOME")
    # A directory descriptor provides a cross-process lock without a leftover lock file.
    lock = os.open(Path(args.home).resolve(), os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        run(args)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
    finally:
        os.close(lock)
