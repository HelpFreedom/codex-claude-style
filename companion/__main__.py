import contextlib
import ctypes
import curses
import fcntl
import hashlib
import json
import os
from pathlib import Path
import select
import selectors
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import termios
import struct
import tomllib
import uuid

from bridge import as_uuid, mcp, run_hook
import catalog
from interview import Invalid, Journal, atomic, outstanding, read
from keys import Keys, Paste
import ui

SELF = Path(sys.argv[1]).resolve()
ARGS = sys.argv[2:]
SUBCOMMANDS = set("agents exec e review login logout mcp plugin app-server remote-control completion update doctor sandbox debug apply resume queue archive delete migrate-rollouts migrate-nfs-db unarchive fork cloud exec-server features help".split())
VALUE_FLAGS = {"-c", "--config", "-C", "--cd", "-p", "--profile", "-m", "--model", "-i", "--image",
               "-s", "--sandbox", "-a", "--ask-for-approval", "--enable", "--disable", "--remote",
               "--remote-auth-token-env", "--env", "--add-dir", "--local-provider"}
POLICY_FLAGS = {"-p", "--profile", "-s", "--sandbox", "-a", "--ask-for-approval", "--approve-for-me",
                "--dangerously-bypass-approvals-and-sandbox", "--yolo"}
POLICY_KEYS = {"approval_policy", "approvals_reviewer", "default_permissions", "sandbox_mode", "profile"}


def cli_shape(args):
    positional = []
    cwd = Path.cwd()
    custom_policy = remote = help_version = last = False
    options = True
    i = 0
    while i < len(args):
        opt, sep, value = args[i].partition("=")
        if options and opt == "--":
            options = False
        elif options and opt.startswith("-"):
            if not sep and len(opt) > 2 and opt[:2] in VALUE_FLAGS and not opt.startswith("--"):
                opt, value, sep = opt[:2], opt[2:], "="
            if opt in VALUE_FLAGS and not sep and i + 1 < len(args):
                i += 1
                value = args[i]
            if opt in POLICY_FLAGS or (opt in ("-c", "--config") and value.partition("=")[0].strip() in POLICY_KEYS):
                custom_policy = True
            if opt in ("--remote", "--cloud", "--env"):
                remote = True
            if opt in ("--help", "-h", "-V", "--version"):
                help_version = True
            if opt == "--last":
                last = True
            if opt in ("-C", "--cd"):
                cwd = Path(value).expanduser().resolve()
        else:
            positional.append((i, args[i]))
        i += 1
    command = positional[0][1] if positional and positional[0][1] in SUBCOMMANDS else None
    return command, positional, cwd, custom_policy, remote, help_version, last


def state_root():
    codex_dir = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
    profile = hashlib.sha256(os.fsencode(codex_dir)).hexdigest()[:24]
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "codex-interview" / profile


def has_access_config(cwd):
    user_dir = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    files = [user_dir / "config.toml", Path("/etc/codex/config.toml")]
    files.extend(base / ".codex/config.toml" for base in (cwd, *cwd.parents))
    for path in dict.fromkeys(files):
        try:
            with path.open("rb") as f:
                cfg = tomllib.load(f)
        except FileNotFoundError:
            continue
        except (PermissionError, tomllib.TOMLDecodeError):
            return True  # Let Codex resolve and diagnose its own access settings.
        if POLICY_KEYS.intersection(cfg):
            return True
    return False


def native_id(folder):
    return read(folder / "native") if (folder / "native").exists() else None


def resume_hint(folder):
    entry = shutil.which("codex")
    exe = "codex" if entry and os.path.samefile(entry, SELF) else shlex.quote(str(SELF))
    return f"{exe} resume {native_id(folder) or folder.name}"


def recover_binding(j, original):
    if native_id(j.folder) or original is None:
        return
    origins = {read(j.folder / "in" / key)["origin"] for key in outstanding(j.folder)}
    if not origins or not all(as_uuid(ident) for ident in origins):
        return
    try:
        roots = {catalog.root_thread(original, j.state[0], ident) for ident in origins}
    except (OSError, KeyError, ValueError, RuntimeError):
        return  # Keep a durable local ID if the official history is unavailable.
    if len(roots) == 1:
        root = roots.pop()
        atomic(j.folder / "native", root, exclusive=True)
        members = j.folder / "members"
        members.mkdir(mode=0o700, exist_ok=True)
        for ident in origins:
            atomic(members / ident, root, exclusive=True)


def matches(root, value, cwd):
    if not root.exists():
        return []
    result = []
    for db in root.glob("*/journal.sqlite"):
        folder = db.parent
        if not (folder / "ready").exists():
            continue
        if value and value not in (folder.name, native_id(folder)):
            continue
        with contextlib.closing(Journal(folder)) as j:
            active = j.state[1] != "work" or bool(outstanding(folder))
            if value or (active and (cwd is None or j.state[0] == str(cwd))):
                result.append(folder)
    return result


class Worker:
    def __init__(self, original, args, folder, owner_fd):
        self.folder = folder
        command_in, self.command_fd = os.pipe()
        status_in, status_out = os.pipe()
        self.reader = os.fdopen(status_in, "rb", buffering=0)
        env = {**os.environ, "CODEX_INTERVIEW_CONTROL_FD": str(command_in),
               "CODEX_INTERVIEW_STATUS_FD": str(status_out), "CODEX_INTERVIEW_OWNER_FD": str(owner_fd), "LOCAL_CODEX_INTERVIEW_RUN": str(folder)}
        env["LOCAL_CODEX_INTERVIEW_NATIVE_QUESTIONS"] = "1"
        try:
            self.proc = subprocess.Popen([str(SELF), "--interview-worker", str(original), *args],
                                         pass_fds=(command_in, status_out, owner_fd), env=env)
        except BaseException:
            self.reader.close()
            os.close(self.command_fd)
            raise
        finally:
            os.close(command_in)
            os.close(status_out)
        if self.reader.readline() != b"ready\n":
            self.close()
            raise RuntimeError("Не удалось запустить изолированное дерево Codex.")

    def command(self, op, keys=None):
        os.write(self.command_fd, op.encode() + b"\n")
        if op == "hold":
            self.wait_for_stop(keys)

        reply = self.reader.readline()
        if reply != op.encode() + b"\n":
            raise RuntimeError(f"Надзор за процессами прерван. Вернуться: {resume_hint(self.folder)} "
                               + reply.decode(errors="replace").strip())

    def wait_for_stop(self, keys):
        # A blocking filesystem operation can delay SIGSTOP. Keep the UI
        # interruptible until the monitor confirms every thread is quiescent.
        confirmed = False
        notice = "Приостанавливаю работу главного агента и дочерних процессов… Esc — выйти, Ctrl+X — отменить."
        cancel_notice = "Отменить задачу? Нажми y для отмены."
        with ui.raw_input(), contextlib.ExitStack() as display:
            # The native process may still be drawing and reading this tty.
            # A title update reports progress without changing its frame or
            # introducing terminal replies that might go to the wrong reader.
            os.write(1, b"\x1b[22;2t\x1b]2;" + notice.encode() + b"\x1b\\")
            display.callback(os.write, 1, b"\x1b[23;2t")
            with selectors.DefaultSelector() as events:
                events.register(self.reader, selectors.EVENT_READ)
                events.register(0, selectors.EVENT_READ)
                while True:
                    ready = events.select(keys.timeout())
                    if any(key.fileobj == self.reader for key, _ in ready):
                        return
                    if ready:
                        data = os.read(0, 4096)
                        if not data:
                            raise ui.Detached()
                        inputs = (keys.feed(b) for b in data)
                    else:
                        inputs = (keys.lone_escape(),)
                    for char in inputs:
                        if char is None or isinstance(char, Paste):
                            continue
                        if char in ("\x1b", "\x03"):
                            raise ui.Detached()
                        if confirmed and char in ("y", "Y"):
                            raise ui.Cancelled()
                        confirmed = char == "\x18"
                        label = (cancel_notice if confirmed else notice).encode()
                        os.write(1, b"\x1b]2;" + label + b"\x1b\\")

    def close(self):
        self.reader.close()
        os.close(self.command_fd)
        self.proc.wait()


def official_args(args, custom_policy, folder):
    result = [] if "--no-daemon" in args else ["--no-daemon"]
    if not custom_policy:
        result.append("--approve-for-me")
    table = "mcp_servers.local_interview."
    for key, value in (("command", str(SELF)), ("args", ["--interview-mcp", str(folder)])):
        result.extend(["-c", table + key + "=" + json.dumps(value, ensure_ascii=False)])
    return result + args


def round_loop(j, worker=None, original=None, wake_fd=None):
    j.collect()
    if j.state[1] == "cancelled":
        raise ui.Cancelled()
    if j.state[1] == "work":
        j.receipts()
        return False
    keys = Keys()
    if worker is not None:
        worker.command("hold", keys)
    # Writers already in transit at the hold boundary have now stopped.
    j.collect()
    j.stopped()
    recover_binding(j, original)
    ui.interview(j, keys, offline=worker is None)
    j.receipts()
    if worker is not None:
        if keys.modes.get(1049) in (1, 2):
            worker.command("release")
            return True
        # Codex reflows its transcript on a column change. Two immediate
        # SIGWINCHs can coalesce and leave the old diff buffer on a blank screen.
        try:
            size = fcntl.ioctl(0, termios.TIOCGWINSZ, bytes(8))
            rows, cols, x, y = struct.unpack("HHHH", size)
            reflow = struct.pack("HHHH", rows, cols - 1 if cols > 1 else 2, x, y)
            fcntl.ioctl(0, termios.TIOCSWINSZ, reflow)
        except OSError:
            worker.command("release")
        else:
            try:
                worker.command("release")
                # Let the native event loop draw at that width. A new question
                # or an exiting worker wakes us immediately.
                select.select([wake_fd, worker.reader], [], [], .18)
            finally:
                with contextlib.suppress(OSError):
                    if fcntl.ioctl(0, termios.TIOCGWINSZ, bytes(8)) == reflow:
                        fcntl.ioctl(0, termios.TIOCSWINSZ, size)
    return True


def supervise(j, original, args, custom_policy, resume_index=None, existing=False):
    with (j.folder / "owner.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Эта задача уже открыта в другом терминале.")
        previous = termios.tcgetattr(0)
        worker = None
        normal_exit = False
        notice = None
        try:
            handled = round_loop(j, original=original)
            if existing:
                native = native_id(j.folder)
                if native is None and (handled or (resume_index is not None and args[resume_index] == j.folder.name)):
                    print("Ответы сохранены. У Codex нет привязанного ID исходной сессии. "
                          "Открой её через штатный выбор resume. Решения доступны в " + str(j.folder / "out"), file=sys.stderr)
                    return 2
                if native and resume_index is not None:
                    args[resume_index] = native
                epoch = j.recovery_epoch()
                if epoch is not None and native:
                    # A user submission on an offline form is the sole trigger for this continuation.
                    # Mark before launch. After an ambiguous crash a plain resume never replays it.
                    if atomic(j.folder / f"continued-{epoch}", True, exclusive=True):
                        if resume_index is not None and len(cli_shape(args)[1]) == 2:
                            args.append("Продолжи исходную задачу. Прочитай отправленные продуктовые решения через mcp__local_interview__decisions.")
            # A second subreaper adopts the workers if the native monitor itself dies.
            libc = ctypes.CDLL(None, use_errno=True)
            if libc.prctl(36, 1, 0, 0, 0) != 0:
                raise OSError(ctypes.get_errno(), "PR_SET_CHILD_SUBREAPER")
            worker = Worker(original, official_args(args, custom_policy, j.folder), j.folder, lock.fileno())
            fd = os.open(j.folder / "wake", os.O_RDWR | os.O_NONBLOCK)
            try:
                with selectors.DefaultSelector() as events:
                    events.register(fd, selectors.EVENT_READ)
                    events.register(worker.reader, selectors.EVENT_READ)
                    while worker.proc.poll() is None:
                        round_loop(j, worker, original, fd)
                        if any(key.fileobj == worker.reader for key, _ in events.select()):
                            break
                        os.read(fd, 4096)
                status = worker.proc.wait()
                # A writer can durably publish just as the foreground client exits.
                j.collect()
                if j.state[1] in ("stopping", "waiting"):
                    notice = f"Анкета сохранена. Вернуться: {resume_hint(j.folder)}"
                    return 2
                normal_exit = status == 0
                return 128 - status if status < 0 else status
            finally:
                os.close(fd)
        except ui.Cancelled:
            j.cancel()
            notice = "Задача отменена."
            return 130
        except (ui.Detached, KeyboardInterrupt, curses.error, EOFError, BrokenPipeError):
            notice = f"Состояние сохранено. Вернуться: {resume_hint(j.folder)}"
            return 2
        finally:
            if worker:
                worker.close()
            try:
                if not normal_exit:
                    ui.restore_shell()
                termios.tcsetattr(0, termios.TCSADRAIN if normal_exit else termios.TCSAFLUSH, previous)
            except (OSError, termios.error):
                pass
            if notice:
                print("\n" + notice, file=sys.stderr, flush=True)
            # exec retains both our PID (adopted children) and the journal owner
            # lock, so a concurrent resume cannot race orphan cleanup.
            if worker and any(p.read_text().strip() for p in Path("/proc/self/task").glob("*/children")):
                os.set_inheritable(lock.fileno(), True)
                sys.stderr.flush()
                os.execv(SELF, [str(SELF), "--interview-cleanup"])


def main():
    if ARGS[:1] == ["--interview-mcp"] and len(ARGS) == 2:
        mcp(Path(ARGS[1]))
        return 0
    if ARGS == ["--interview-hook"]:
        run_hook()
        return 0
    original = Path((SELF.parent / "original").read_text().strip())
    if not original.is_absolute() or not original.is_file() or os.path.samefile(original, SELF):
        raise RuntimeError("Не найден сохранённый официальный клиент Codex.")
    cmd, pos, cwd, policy, remote, info, last = cli_shape(ARGS)
    root = state_root()
    interactive = os.isatty(0) and os.isatty(1)
    args = list(ARGS)
    is_exec_resume = cmd in ("exec", "e") and len(pos) > 1 and pos[1][1] == "resume"
    is_resume = cmd == "resume" or is_exec_resume
    ident_pos = 2 if is_exec_resume else 1
    resume_index = pos[ident_pos][0] if is_resume and len(pos) > ident_pos else None
    resume_arg = args[resume_index] if resume_index is not None else None
    candidates = []
    if is_resume and not info and not remote:
        # UUIDs address persisted decisions directly, including across directories.
        scope = None if "--all" in args else cwd
        candidates = matches(root, resume_arg, scope)
        pending = candidates if resume_arg is None else []
        if resume_arg and not candidates:
            try:
                uuid.UUID(resume_arg)
            except ValueError:
                pending = matches(root, None, scope)
        if pending:
            saved = [native_id(f) or f.name for f in pending]
            if not interactive and not last and not resume_arg:
                print("Сохранённая анкета. Вернуться: codex resume " + saved[0], file=sys.stderr)
                return 2
            rows = catalog.threads(original, cwd, "--all" in args, is_exec_resume or "--include-non-interactive" in args, resume_arg)
            if last and not resume_arg:
                resume_arg = rows[0]["id"] if rows else saved[0]
            elif resume_arg is None:
                if not interactive:
                    return 2
                resume_arg = catalog.choose(rows, saved)
                if resume_arg is None:
                    return 0
            named = next((row for row in rows if row.get("name") == resume_arg), None)
            if named:
                resume_arg = named["id"]
            if resume_index is None:
                if "--last" in args:
                    args.remove("--last")
                args.append(resume_arg)
                resume_index = len(args) - 1
            args[resume_index] = resume_arg
            candidates = matches(root, resume_arg, scope)
    if len(candidates) > 1:
        raise RuntimeError("Указана неоднозначная сессия. Используй ID сохранённой анкеты.")
    folder = candidates[0] if candidates else None
    if not interactive or info or remote or cmd not in (None, "resume"):
        if folder and not info:
            with contextlib.closing(Journal(folder)) as j:
                if j.state[1] != "work" or outstanding(folder):
                    print(f"Анкета сохранена. Открой в терминале: {resume_hint(folder)}",
                          file=sys.stderr)
                    return 2
        os.execv(original, [str(original), *args])
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    j = Journal(folder) if folder else Journal(root / str(uuid.uuid4()), cwd)
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, lambda *_: (_ for _ in ()).throw(ui.Detached()))
    # Let the native foreground client process Ctrl+C while it owns the terminal.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        return supervise(j, original, args, policy or has_access_config(cwd), resume_index, bool(folder))
    finally:
        j.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Invalid, OSError, RuntimeError, sqlite3.Error) as exc:
        sys.exit("codex-interview: " + str(exc))
