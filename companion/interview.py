"""A single writer owns the durable interview. Producers only publish immutable requests."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import tempfile
import unicodedata

ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,39}\Z")
KEY = re.compile(r"(?:async-)?[a-f0-9]{32}\Z")
QUESTION = {
    "type": "object", "additionalProperties": False,
    "required": ["id", "question", "options"],
    "properties": {
        "id": {"type": "string", "pattern": ID.pattern[:-2] + "$"},
        "question": {"type": "string"},
        "multi": {"type": "boolean", "description": "Можно выбрать несколько совместимых вариантов."},
        "options": {"type": "array", "minItems": 2, "maxItems": 5, "items": {
            "type": "object", "additionalProperties": False,
            "required": ["label", "description"], "properties": {
                "label": {"type": "string"}, "description": {"type": "string"}}}},
        "recommend": {"type": "string", "description": "Точная метка рекомендуемого варианта. Обоснование дай в его description."},
        "when": {"type": "object", "additionalProperties": False,
                 "required": ["id", "includes"], "properties": {
                     "id": {"type": "string"}, "includes": {"type": "string"}},
                 "description": "Только если ответ на предыдущий вопрос включает данную метку."},
    },
}
ASK_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["questions"],
              "properties": {"request_id": {"type": "string", "description": "Имя решения в задаче. Для нового обсуждения используй новое имя."},
                             "questions": {"type": "array", "minItems": 1, "maxItems": 18,
                                           "items": QUESTION}}}


class Invalid(ValueError):
    pass


def clean(value, limit=None):
    if (not isinstance(value, str) or not value.strip() or (limit is not None and len(value) > limit) or
            any(unicodedata.category(ch) in {"Cc", "Cs", "Cf"} for ch in value)):
        raise Invalid("Нужен непустой текст без управляющих символов.")
    return value


def validate(payload):
    if not isinstance(payload, dict) or set(payload) != {"questions"}:
        raise Invalid("Нужно передать questions.")
    qs = payload["questions"]
    if not isinstance(qs, list) or not 1 <= len(qs) <= 18:
        raise Invalid("В интервью допустимо от 1 до 18 вопросов, до трёх за раунд.")
    previous = {}
    for q in qs:
        if not isinstance(q, dict) or q.keys() - QUESTION["properties"].keys():
            raise Invalid("Неизвестное поле вопроса.")
        name = q.get("id")
        if not isinstance(name, str) or not ID.fullmatch(name) or name in previous:
            raise Invalid("Каждому вопросу нужен уникальный id.")
        clean(q.get("question"), 500)
        if not isinstance(q.get("multi", False), bool):
            raise Invalid("multi должен быть логическим значением.")
        opts = q.get("options")
        if not isinstance(opts, list) or not 2 <= len(opts) <= 5:
            raise Invalid("Нужны от двух до пяти вариантов.")
        labels = []
        for option in opts:
            if not isinstance(option, dict) or set(option) != {"label", "description"}:
                raise Invalid("Укажи label и description.")
            labels.append(clean(option["label"], 110))
            clean(option["description"], 320)
        if len(set(labels)) != len(labels) or ("recommend" in q and q["recommend"] not in labels):
            raise Invalid("Метки вариантов должны быть разными. Рекомендация должна им соответствовать.")
        if "when" in q:
            cond = q["when"]
            if (not isinstance(cond, dict) or set(cond) != {"id", "includes"} or
                    not isinstance(cond["id"], str) or cond["includes"] not in previous.get(cond["id"], [])):
                raise Invalid("Условие должно ссылаться на вариант ранее описанного вопроса.")
        previous[name] = labels
    return qs


def visible(questions, answers):
    return [q for q in questions if q["id"] not in answers and
            ("when" not in q or q["when"]["includes"] in answers.get(q["when"]["id"], []))][:3]


def atomic(path, data, *, exclusive=False):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=".new-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        if exclusive:
            try:
                os.link(tmp, path)
            except FileExistsError:
                return False
        else:
            os.replace(tmp, path)
        folder = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)
        return True
    finally:
        Path(tmp).unlink(missing_ok=True)


def read(path):
    return json.loads(Path(path).read_text())


def request_questions(request):
    qs = request["questions"]
    if request.get("source") != "request_user_input_async":
        return validate({"questions": qs})
    if not isinstance(qs, list) or not qs:
        raise Invalid("В запросе Codex нет вопросов.")
    def line(value):
        if isinstance(value, str):
            value = value.replace("\r\n", "\n").replace("\n", " ").replace("\t", " ")
        return clean(value)
    normalized = []
    for i, q in enumerate(qs, 1):
        if not isinstance(q, dict) or q.keys() - {"title", "options"}:
            raise Invalid("Для вопроса Codex нужны title и необязательные options.")
        suggestions = q.get("options")
        if suggestions is not None and (not isinstance(suggestions, list) or not suggestions):
            raise Invalid("В options нужен непустой список предложенных ответов.")
        labels = dict.fromkeys(line(s) for s in suggestions or [])
        normalized.append({"id": f"q{i}", "question": line(q.get("title")),
                           "options": [{"label": label, "description": ""} for label in labels]})
    return normalized


def publish(folder, questions, origin, call_id=None, *, source=None):
    request = {"questions": questions, "origin": origin}
    if source:
        request["source"] = source
    request_questions(request)
    key = (hashlib.sha256(json.dumps([origin, call_id]).encode()).hexdigest()[:32]
           if call_id else secrets.token_hex(16))
    if source == "request_user_input_async":
        # Previous releases can render normalized SQLite forms. Keep their
        # collector from attempting to parse a native notification as a local ask.
        key = "async-" + key
    file = folder / "in" / key
    if not atomic(file, request, exclusive=True) and read(file) != request:
        raise Invalid("Идентификатор вызова уже принадлежит другой анкете.")
    # A full wake pipe already holds a notification. On disconnect, the request
    # on disk survives until resume. EOF never publishes an answer.
    try:
        fd = os.open(folder / "wake", os.O_WRONLY | os.O_NONBLOCK)
        try:
            os.write(fd, b"+")
        finally:
            os.close(fd)
    except (FileNotFoundError, BlockingIOError):
        pass
    except OSError as exc:
        import errno
        if exc.errno != errno.ENXIO:
            raise
    return key


def outstanding(folder):
    return sorted(p.name for p in (folder / "in").iterdir()
                  if KEY.fullmatch(p.name) and not (folder / "out" / p.name).exists())


class Journal:
    def __init__(self, folder, cwd=None):
        self.folder = Path(folder)
        if cwd is not None:
            self.folder.mkdir(mode=0o700, parents=True, exist_ok=False)
            for sub in ("in", "out"):
                (self.folder / sub).mkdir(mode=0o700)
            os.mkfifo(self.folder / "wake", 0o600)
        self.db = sqlite3.connect(self.folder / "journal.sqlite")
        if cwd is not None:
            (self.folder / "journal.sqlite").chmod(0o600)
        if cwd is not None:
            with self.db:
                self.db.executescript("""
                    CREATE TABLE task(cwd TEXT NOT NULL, phase TEXT NOT NULL, releases INTEGER NOT NULL);
                    CREATE TABLE recovery(epoch INTEGER PRIMARY KEY);
                    CREATE TABLE forms(key TEXT PRIMARY KEY, questions TEXT NOT NULL, answers TEXT NOT NULL,
                                       round TEXT UNIQUE NOT NULL, done INTEGER NOT NULL DEFAULT 0);
                """)
                self.db.execute("INSERT INTO task VALUES (?, 'work', 0)", (str(cwd),))
            atomic(self.folder / "ready", True, exclusive=True)

    @property
    def state(self):
        return self.db.execute("SELECT cwd,phase,releases FROM task").fetchone()

    def collect(self):
        with self.db:
            for key in outstanding(self.folder):
                q = request_questions(read(self.folder / "in" / key))
                self.db.execute("INSERT OR IGNORE INTO forms VALUES (?,?, '{}',?,0)",
                                (key, json.dumps(q), secrets.token_hex(16)))
            if self.db.execute("SELECT 1 FROM forms WHERE done=0 LIMIT 1").fetchone():
                self.db.execute("UPDATE task SET phase='stopping' WHERE phase='work'")

    def stopped(self):
        with self.db:
            self.db.execute("UPDATE task SET phase='waiting' WHERE phase='stopping'")

    def form(self):
        if self.state[1] != "waiting":
            return None
        row = self.db.execute("SELECT round,questions,answers FROM forms WHERE done=0 ORDER BY rowid LIMIT 1").fetchone()
        if row is None:
            return None
        token, questions, answers = row
        return token, visible(json.loads(questions), json.loads(answers))

    def submit(self, token, selected, offline=False):
        """Only the interactive controller calls this. No MCP or approval RPC exposes it."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            current = self.form()
            if current is None or current[0] != token:
                raise Invalid("Этот раунд уже закрыт.")
            qs = current[1]
            if not isinstance(selected, dict) or set(selected) != {q["id"] for q in qs}:
                raise Invalid("Нужен явный ответ на каждый вопрос текущего раунда.")
            for q in qs:
                vals = selected[q["id"]]
                if not isinstance(vals, list) or not 1 <= len(vals) <= (len(q["options"]) + 1 if q.get("multi") else 1):
                    raise Invalid("Проверь число выбранных ответов.")
                for val in vals:
                    if val not in [option["label"] for option in q["options"]]:
                        clean(val, 1000)
                if len(vals) != len(set(vals)):
                    raise Invalid("Повторный вариант ответа.")
            questions, prior = self.db.execute("SELECT questions,answers FROM forms WHERE round=?", (token,)).fetchone()
            answers = {**json.loads(prior), **selected}
            done = not visible(json.loads(questions), answers)
            self.db.execute("UPDATE forms SET answers=?,round=?,done=? WHERE round=?",
                            (json.dumps(answers, ensure_ascii=False), secrets.token_hex(16), done, token))
            if not self.db.execute("SELECT 1 FROM forms WHERE done=0").fetchone():
                self.db.execute("UPDATE task SET phase='work', releases=releases+1 WHERE phase='waiting'")
                if offline:
                    self.db.execute("CREATE TABLE IF NOT EXISTS recovery(epoch INTEGER PRIMARY KEY)")
                    self.db.execute("INSERT INTO recovery SELECT releases FROM task")

    def recovery_epoch(self):
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE name='recovery'").fetchone():
            return None
        row = self.db.execute("SELECT epoch FROM recovery WHERE epoch=(SELECT releases FROM task)").fetchone()
        return row[0] if row else None

    def receipts(self):
        if self.state[1] != "work":
            return
        for key, answers in self.db.execute("SELECT key,answers FROM forms WHERE done=1"):
            if not (self.folder / "out" / key).exists():
                atomic(self.folder / "out" / key, {"answers": {k: {"answers": v}
                       for k, v in json.loads(answers).items()}}, exclusive=True)

    def cancel(self):
        with self.db:
            self.db.execute("UPDATE task SET phase='cancelled'")
        atomic(self.folder / "cancelled", True, exclusive=True)

    def close(self):
        self.db.close()


def decision_context(folder, scope=None):
    entries = []
    from contextlib import closing
    with closing(sqlite3.connect(folder / "journal.sqlite")) as db:
        for key, questions, answers in db.execute("SELECT key,questions,answers FROM forms WHERE done=1 ORDER BY rowid"):
            origin = read(folder / "in" / key)["origin"]
            member = folder / "members" / origin if isinstance(origin, str) and re.fullmatch(r"[0-9a-f-]{36}", origin) else None
            belongs = scope is None or origin == scope or (member and member.is_file() and read(member) == scope)
            if (folder / "out" / key).exists() and belongs:
                selected = json.loads(answers)
                entries.extend({"question": q["question"], "answers": selected[q["id"]]}
                               for q in json.loads(questions) if q["id"] in selected)
    return entries
