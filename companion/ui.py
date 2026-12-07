import curses
from contextlib import contextmanager
import locale
import os
import select
import termios
import textwrap
import time
import tty

from keys import Paste


class Detached(Exception):
    pass


class Cancelled(Exception):
    pass


def _form(win, qs, keys):
    win.clearok(True)
    pos = 0
    choice = [0] * len(qs)
    answers = {q["id"]: [] for q in qs}
    customs = [""] * len(qs)
    note = ""
    editing = False
    confirming = False
    while True:
        height, width = win.getmaxyx()
        width = max(12, width - 2)
        q = qs[pos]
        vals = answers[q["id"]]
        current = choice[pos]
        opts = q["options"]
        win.erase()
        lines = []
        def add(s, attr=0):
            lines.extend((line, attr) for line in (textwrap.wrap(s, width=width, replace_whitespace=True) or [""]))
        remains = sum(not a for a in answers.values())
        add("Жду ответа · работа на паузе", curses.A_BOLD)
        add(f"Вопрос {pos+1} из {len(qs)} · осталось ответить {remains}")
        add(q["question"], curses.A_BOLD)
        if opts:
            add("Можно отметить несколько вариантов." if q.get("multi") else "Выбери один вариант.")
        else:
            add("Введи свой ответ клавишей t или пробелом.")
        focusline = 0
        for i, opt in enumerate([*opts, {"label": customs[pos] or "Свой текст", "description": ""}]):
            focus = current == i
            if focus:
                focusline = len(lines)
            label = opt["label"]
            suffix = " · рекомендация" if i < len(opts) and q.get("recommend") == label else ""
            add(("› " if focus else "  ") + ("[✓] " if label in vals else "[ ] ") + label + suffix,
                curses.A_REVERSE if focus else 0)
            if opt["description"]:
                add("    " + opt["description"])
        footer = ["↑↓ вариант · пробел выбрать · t свой текст", "←→ или Tab вопрос · Enter отправить весь раунд",
                  "Esc сохранить и выйти · Ctrl+X отменить задачу"]
        if editing:
            footer = ["Свой текст · Enter сохранить · Esc вернуться", customs[pos] + "▏"]
        elif confirming:
            footer = ["Отменить всю задачу? Нажми y для отмены, Esc для возврата."]
        if note:
            footer.append(note)
        # Keep the focused option visible on short terminals.
        body = max(1, height - len(footer) - 1)
        top = max(0, min(focusline - body + 2, len(lines) - body))
        for i, (s, attr) in enumerate(lines[top:top+body]):
            try:
                win.addnstr(i, 0, s, width, attr)
            except curses.error:
                pass
        for i, s in enumerate(footer):
            try:
                win.addnstr(body+i, 0, s, width)
            except curses.error:
                pass
        win.refresh()
        key = keys.from_window(win)
        if isinstance(key, Paste):
            if editing:
                customs[pos] = (customs[pos] + key)[:1000]
            continue
        if key == curses.KEY_RESIZE:
            continue
        if confirming:
            if key in ("y", "Y", "д", "Д"):
                raise Cancelled()
            confirming = False
            continue
        if editing:
            if key in ("\n", "\r", curses.KEY_ENTER):
                custom = customs[pos].strip()
                if not custom:
                    note = "Введи свой ответ."
                    continue
                if q.get("multi"):
                    if custom not in vals:
                        vals.append(custom)
                else:
                    vals[:] = [custom]
                editing = False
            elif key == "\x1b":
                customs[pos] = old_custom
                vals[:] = saved_vals
                editing = False
            elif key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                customs[pos] = customs[pos][:-1]
            elif isinstance(key, str) and key.isprintable() and len(customs[pos]) < 1000:
                customs[pos] += key
            continue
        note = ""
        if key == "\x1b" or key == "\x03":
            raise Detached()
        if key == "\x18":
            confirming = True
        elif key in (curses.KEY_UP, "k"):
            choice[pos] = (current - 1) % (len(opts) + 1)
        elif key in (curses.KEY_DOWN, "j"):
            choice[pos] = (current + 1) % (len(opts) + 1)
        elif key in (curses.KEY_RIGHT, "\t", "l"):
            pos = (pos + 1) % len(qs)
        elif key in (curses.KEY_LEFT, curses.KEY_BTAB, "h"):
            pos = (pos - 1) % len(qs)
        elif key == "t" or (key == " " and current == len(opts)):
            choice[pos] = len(opts)
            saved_vals, old_custom = list(vals), customs[pos]
            if old_custom in vals:
                vals.remove(old_custom)
            editing = True
        elif key == " ":
            label = opts[current]["label"]
            if q.get("multi"):
                if label in vals:
                    vals.remove(label)
                else:
                    vals.append(label)
            else:
                vals[:] = [label]
        elif key in ("\r", "\n", curses.KEY_ENTER):
            if not all(answers.values()):
                note = "Отметь ответ пробелом. Подсветка сама по себе ничего не выбирает."
                pos = next(i for i, item in enumerate(qs) if not answers[item["id"]])
                continue
            return answers


MOUSE_TRACKING = (1000, 1002, 1003, 1004)


def private_modes(numbers, suffix):
    return b"".join(b"\x1b[?" + str(n).encode() + suffix for n in numbers)


def restore_shell():
    # Killing a stopped TUI bypasses its normal screen and mouse cleanup.
    # Restore the emulator as well as the line discipline before Bash gets stdin.
    stop_reports = private_modes((*MOUSE_TRACKING, 1005, 1006, 1015, 1016, 2004), b"l")
    os.write(1, stop_reports + b"\x1b[?1049l" + stop_reports +
             b"\x1b[?1l\x1b>\x1b[=0u\x1b[0m\x1b[?25h")
    termios.tcdrain(1)


@contextmanager
def raw_input():
    original = termios.tcgetattr(0)
    try:
        tty.setraw(0, termios.TCSANOW)
        yield
    finally:
        termios.tcsetattr(0, termios.TCSANOW, original)


def native_modes(keys):
    # Ask the terminal for the modes that the form may temporarily change.
    # On terminals without DECRQM, keep mouse reporting as-is and filter events.
    wanted = (1, 1049, *MOUSE_TRACKING, 2026, 2004)
    with raw_input():
        os.write(1, private_modes(wanted, b"$p"))
        deadline = time.monotonic() + 0.12
        while any(n not in keys.modes for n in wanted):
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([0], [], [], left)[0]:
                break
            data = os.read(0, 4096)
            if not data:
                raise Detached()
            for b in data:
                if keys.feed(b) in ("\x1b", "\x03"):
                    raise Detached()
    return {n for n in wanted if keys.modes.get(n) == 1}


def _rounds(win, j, keys, offline):
    curses.raw()
    curses.noecho()
    win.keypad(False)  # Let the same decoder see complete reports on both sides of the hold.
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    while current := j.form():
        # Ignore keys queued before this round was visible. Preserve partial reports.
        win.timeout(0)
        for _ in range(4096):
            byte = win.getch()
            if byte == -1:
                break
            keys.feed(byte)
        token, questions = current
        j.submit(token, _form(win, questions, keys), offline=offline)


@contextmanager
def question_screen(fullscreen):
    if fullscreen:
        # 47 switches buffers without clearing the native fullscreen frame.
        # Keep the primary screen's existing lines in terminal scrollback.
        rows = os.get_terminal_size(1).lines
        os.write(1, b"\x1b7\x1b[?47l" + f"\x1b[{rows};1H".encode() + b"\r\n" * rows)
    else:
        os.write(1, b"\x1b[?1049h")
    try:
        yield
    finally:
        os.write(1, b"\x1b[0m\x1b[H\x1b[2J\x1b[?47h\x1b8" if fullscreen else b"\x1b[?1049l")


def interview(j, keys, offline):
    if not os.isatty(0) or not os.isatty(1):
        raise Detached()
    locale.setlocale(locale.LC_ALL, "")
    active = set() if offline else native_modes(keys)
    muted = [n for n in MOUSE_TRACKING if offline or n in active]
    if 2026 in active:
        muted.insert(0, 2026)
    os.write(1, private_modes(muted, b"l") + b"\x1b[?2004h")
    # ncurses remembers the shell mode from the first initscr() in this process.
    # On resume that may precede Codex starting and switching this tty to raw.
    owner_mode = termios.tcgetattr(0)
    owner_term = os.environ.get("TERM")
    with question_screen(1049 in active):
        try:
            # The parent owns the buffer switch. The standard ANSI terminfo entry
            # supplies cursor positioning and styling without smcup/rmcup of its own.
            os.environ["TERM"] = "ansi"
            curses.wrapper(_rounds, j, keys, offline)
        finally:
            if owner_term is None:
                os.environ.pop("TERM", None)
            else:
                os.environ["TERM"] = owner_term
            # Drop form typeahead before making the native frame visible.
            # Anything typed after the swap belongs to Codex.
            termios.tcsetattr(0, termios.TCSAFLUSH, owner_mode)
    restore = [n for n in (1, *MOUSE_TRACKING, 2026) if n in active]
    os.write(1, private_modes(restore, b"h"))
    if offline or keys.modes.get(2004) == 2:
        os.write(1, b"\x1b[?2004l")
    termios.tcdrain(1)
