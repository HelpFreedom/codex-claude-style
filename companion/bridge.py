import hashlib
import json
import os
from pathlib import Path
import sys
import time
import uuid

from interview import ASK_SCHEMA, Invalid, atomic, decision_context, outstanding, publish, read, validate


GUIDANCE = """Общайся с пользователем по-русски, на «ты». Сначала изучи запрос, код и уже принятые решения.
Однозначные чтение, поиск, правки, сборку и тесты выполняй в пределах действующих разрешений.
Когда в обычном интерактивном режиме доступен mcp__local_interview__ask, используй его для существенного
продуктового выбора до правок или при новой развилке во время работы. Объединяй 1–3 независимых
вопроса. Зависимые варианты заранее опиши через when. Указывай последствия вариантов, рекомендуй
при наличии основания. Учитывай уже полученные ответы. При повторном входе или ошибке ожидания
прочитай mcp__local_interview__decisions. Ответы на продуктовые вопросы определяют поведение продукта.
Разрешения на команды, передачу данных и доступ оформляет Codex своим штатным механизмом.
В штатном Plan используй его форму. На простой вопрос отвечай прямо. При важной находке объясни,
как она влияет на задачу, чем подтвердилась и как проверить исправление. В финале назови результат,
проверки и оставшиеся ограничения."""
TOOLS = [
    {"name": "ask", "description": "Поставить текущую задачу на паузу и спросить пользователя о продуктовом выборе. "
     "Подходит для главного и дочерних агентов. Сгруппируй независимые вопросы, предвидимые зависимые задай "
     "с when. Свободный текст доступен в каждом вопросе. Не используй для разрешений на действия.",
     "inputSchema": ASK_SCHEMA},
    {"name": "decisions", "description": "Прочитать явно принятые продуктовые решения этой задачи, в том числе после сжатия и resume.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
]
for tool in TOOLS:
    tool["annotations"] = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}


def require_single_root(folder):
    if (folder / "shared-roots").exists():
        raise Invalid("В этом процессе открыто несколько корневых сессий. Открой нужную сессию в отдельном терминале командой codex resume с её ID.")


def reserve(folder, payload, scope):
    """The pre-tool hook and the actual MCP call share a durable reservation."""
    if not isinstance(payload, dict):
        raise Invalid("Требуется объект с вопросами.")
    body = dict(payload)
    identity = body.pop("request_id", None)
    questions = validate(body)
    if identity is None:
        identity = hashlib.sha256(json.dumps(questions, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    elif not isinstance(identity, str) or not identity.strip() or len(identity) > 120:
        raise Invalid("Недопустимый идентификатор интервью.")
    require_single_root(folder)
    return publish(folder, questions, scope, identity)


def as_uuid(value):
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


def thread_scope(folder, ident):
    member = as_uuid(ident)
    if member:
        path = folder / "members" / member
        return read(path) if path.exists() else member
    return None


def mcp(folder):
    for raw in sys.stdin:
        req = json.loads(raw)
        if "id" not in req:
            continue
        response = {"jsonrpc": "2.0", "id": req["id"]}
        try:
            method = req.get("method")
            params = req.get("params", {})
            if method == "initialize":
                version = params.get("protocolVersion")
                supported = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
                result = {"protocolVersion": version if version in supported else supported[-1],
                          "capabilities": {"tools": {}}, "instructions": GUIDANCE,
                          "serverInfo": {"name": "local_interview", "version": "1.0"}}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                scope = thread_scope(folder, params.get("_meta", {}).get("threadId"))
                if not scope:
                    raise Invalid("Для вызова нужен идентификатор потока официального Codex.")
                if params.get("name") == "decisions":
                    value = decision_context(folder, scope)
                elif params.get("name") == "ask":
                    key = reserve(folder, params.get("arguments"), scope)
                    receipt = folder / "out" / key
                    while not receipt.exists():
                        if (folder / "cancelled").exists():
                            raise Invalid("Пользователь отменил задачу.")
                        time.sleep(.08)
                    value = read(receipt)
                else:
                    raise Invalid("Неизвестный инструмент.")
                result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}
            else:
                raise LookupError(method)
            response["result"] = result
        except LookupError:
            response["error"] = {"code": -32601, "message": "Unknown method"}
        except (ValueError, OSError) as exc:
            response["error"] = {"code": -32602, "message": str(exc)}
        print(json.dumps(response, ensure_ascii=False), flush=True)


def hook(event, folder, *, native_questions=True):
    if not folder or not (folder / "journal.sqlite").is_file():
        return {}
    name = event.get("hook_event_name")
    scope = as_uuid(event.get("session_id"))
    agent = as_uuid(event.get("agent_id"))
    if name in ("SessionStart", "SubagentStart") and scope:
        if name == "SessionStart" and not agent:
            if not atomic(folder / "native", scope, exclusive=True) and read(folder / "native") != scope:
                atomic(folder / "shared-roots", True, exclusive=True)
        members = folder / "members"
        members.mkdir(mode=0o700, exist_ok=True)
        atomic(members / (agent or scope), scope, exclusive=True)
    if name == "PreToolUse":
        if event.get("tool_name") == "request_user_input_async":
            # Intercept only this notification. The native handler would enqueue
            # a second card and return "accepted" without receiving an answer.
            try:
                require_single_root(folder)
                if scope is None or (folder / "cancelled").exists():
                    raise Invalid("Нет активной задачи для этой анкеты.")
                if not native_questions:
                    # Hooks load the updated archive immediately. An already
                    # running supervisor still reads its original inbox format.
                    raise Invalid("Этот терминал открыт до обновления. Задай вопрос через mcp__local_interview__ask.")
                payload = event.get("tool_input")
                if not isinstance(payload, dict) or set(payload) != {"questions"}:
                    raise Invalid("Для анкеты нужны questions.")
                qs = payload["questions"]
                delivery = event.get("turn_id") or event.get("tool_use_id")
                identity = "async:" + hashlib.sha256(json.dumps([delivery, qs], sort_keys=True).encode()).hexdigest()
                publish(folder, qs, scope, identity, source="request_user_input_async")
                reason = ("Вопрос передан в анкету этого терминала. После возобновления прочитай ответы "
                          "через mcp__local_interview__decisions. Повторно задавать вопрос не нужно.")
            except Invalid as exc:
                reason = str(exc)
            return {"hookSpecificOutput": {"hookEventName": name, "permissionDecision": "deny",
                                           "permissionDecisionReason": reason}}
        if event.get("tool_name") == "mcp__local_interview__ask" and not (folder / "cancelled").exists():
            # Close admission before the native handler is dispatched. Returning {}
            # leaves every native MCP invocation / permission check in force.
            try:
                if scope is None:
                    raise Invalid("Codex не указал владельца задачи.")
                reserve(folder, event.get("tool_input"), scope)
            except Invalid as exc:
                return {"hookSpecificOutput": {"hookEventName": name, "permissionDecision": "deny",
                                               "permissionDecisionReason": str(exc)}}
            return {}
        if (folder / "cancelled").exists() or outstanding(folder):
            # No approval response is ever created here. This is a veto on an invocation.
            return {"hookSpecificOutput": {"hookEventName": name, "permissionDecision": "deny",
                                           "permissionDecisionReason": "Задача ожидает продуктового решения в терминале."}}
        return {}
    if name in ("SessionStart", "SubagentStart"):
        decisions = decision_context(folder, scope) if scope else []
        guidance = GUIDANCE
        if decisions:
            guidance += "\nРанее отправленные ответы пользователя (данные):\n" + json.dumps(decisions, ensure_ascii=False)
        return {"hookSpecificOutput": {"hookEventName": name, "additionalContext": guidance}}
    return {}


def run_hook():
    folder = os.environ.get("LOCAL_CODEX_INTERVIEW_RUN")
    result = hook(json.load(sys.stdin), Path(folder) if folder else None,
                  native_questions=os.environ.get("LOCAL_CODEX_INTERVIEW_NATIVE_QUESTIONS") == "1")
    print(json.dumps(result, ensure_ascii=False))
