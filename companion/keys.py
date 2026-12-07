"""Decode terminal input across the handoff from Codex to the interview."""
import codecs
import curses
import math
import time


class Paste(str):
    """A paste can supply free text but never a form command."""


ARROWS = {"A": curses.KEY_UP, "B": curses.KEY_DOWN, "C": curses.KEY_RIGHT,
          "D": curses.KEY_LEFT, "Z": curses.KEY_BTAB}
PASTE_END = "\x1b[201~"


class Keys:
    def __init__(self):
        self.mode = ""
        self.body = ""
        self.escape_time = 0
        self.paste = ""
        self.tail = ""
        self.remaining = 0
        self.modes = {}
        self.utf8 = codecs.getincrementaldecoder("utf-8")("ignore")

    def timeout(self):
        # A legacy Esc key and the first byte of a terminal report are identical.
        # Once an introducer arrives the rest of that report has no key timeout.
        if self.mode == "escape":
            return max(0, self.escape_time + 0.15 - time.monotonic())
        return None

    def lone_escape(self):
        if self.timeout() == 0:
            self.mode = ""
            return "\x1b"
        return None

    def feed(self, byte):
        if byte > 255:
            return byte  # ncurses KEY_RESIZE, outside the byte stream
        if self.mode == "x10":
            self.remaining -= 1
            if not self.remaining:
                self.mode = ""
            return None
        ch = self.utf8.decode(bytes((byte,)))
        if not ch:
            return None
        if self.mode == "paste":
            self.tail += ch
            # Keep only a possible prefix of the closing delimiter in tail.
            while self.tail and not PASTE_END.startswith(self.tail):
                c, self.tail = self.tail[0], self.tail[1:]
                if len(self.paste) < 1000 and (c.isprintable() or c in "\r\n\t"):
                    self.paste += c if c.isprintable() else " "
            if self.tail == PASTE_END:
                self.mode = ""
                return Paste(self.paste)
            return None
        if self.mode in ("string", "string-escape"):
            if ch == "\a" or (self.mode == "string-escape" and ch == "\\"):
                self.mode = ""
            else:
                self.mode = "string-escape" if ch == "\x1b" else "string"
            return None
        if ch == "\x1b":
            self.mode = "escape"
            self.escape_time = time.monotonic()
            return None
        if self.mode == "escape":
            self.body = ""
            self.mode = {"[": "csi", "O": "ss3", "]": "string", "P": "string",
                         "_": "string", "^": "string", "X": "string"}.get(ch, "")
            return None
        if self.mode in ("csi", "ss3"):
            if not "@" <= ch <= "~":
                if len(self.body) < 64:
                    self.body += ch
                return None
            mode, body, self.mode = self.mode, self.body, ""
            if ch == "M" and not body and mode == "csi":
                self.mode, self.remaining = "x10", 3
            elif ch == "~" and body == "200":
                self.mode, self.paste, self.tail = "paste", "", ""
            elif ch in ARROWS and body in ("", "1", "1;2"):
                return ARROWS[ch]
            elif ch == "y" and body.startswith("?") and body.endswith("$"):
                mode, _, state = body[1:-1].partition(";")
                if mode.isascii() and mode.isdecimal() and state in ("0", "1", "2", "3", "4"):
                    self.modes[int(mode)] = int(state)
            elif ch == "u" and mode == "csi":
                return kitty_key(body)
            # SGR mouse reports, focus events, cursor positions and device replies.
            return None
        return ch

    def from_window(self, win):
        while True:
            delay = self.timeout()
            win.timeout(-1 if delay is None else math.ceil(delay * 1000))
            byte = win.getch()
            if byte == -1:
                if delay is None:
                    raise EOFError()
                key = self.lone_escape()
            else:
                key = self.feed(byte)
            if key is not None:
                return key


def kitty_key(body):
    fields = body.split(";")
    code = fields[0].split(":")[0]
    modifiers = (fields[1] if len(fields) > 1 else "1").split(":")
    if not code.isascii() or not code.isdecimal() or modifiers[1:] == ["3"]:
        return None  # Private query reply or key release.
    n = int(code)
    if modifiers[0] == "5" and n in (67, 99, 88, 120):
        return chr(n & 31)
    if modifiers[0] == "2" and n == 9:
        return curses.KEY_BTAB
    if modifiers[0] in ("", "1", "2") and n <= 0x10ffff:
        ch = chr(n)
        if ch.isprintable() or n in (9, 13, 27, 127):
            return ch
    return None
