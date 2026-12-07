import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from support import KADR, ROOT
sys.path.insert(0, str(ROOT / "companion"))
import interview as iv
from bridge import hook

FIXTURE_SESSION_ID = "00000000-0000-4000-8000-000000000001"


class InterviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / "task"
        self.j = iv.Journal(self.folder, "/tmp/project")
        self.addCleanup(lambda: self.j.close())

    def ask(self, qs=KADR, agent=FIXTURE_SESSION_ID, call="one"):
        key = iv.publish(self.folder, qs, agent, call)
        self.j.collect()
        return key

    def answers(self, keep=True):
        return {"track": [KADR[0]["options"][0 if keep else 1]["label"]], "area": ["Первые 30 секунд"],
                "outputs": ["Субтитры", "Метки"]}

    def test_rounds_are_one_hold_and_a_single_release(self):
        key = self.ask()
        self.assertEqual(self.j.state[1:], ("stopping", 0))
        self.assertIsNone(self.j.form())
        self.j.stopped()
        r1, questions = self.j.form()
        self.assertEqual([q["id"] for q in questions], ["track", "area", "outputs"])
        with self.assertRaises(iv.Invalid):
            self.j.submit(r1, {})
        self.j.submit(r1, self.answers())
        r2, qs = self.j.form()
        self.assertEqual([q["id"] for q in qs], ["timing"])
        self.assertNotEqual(r1, r2)
        self.assertEqual(self.j.state[1:], ("waiting", 0))
        with self.assertRaises(iv.Invalid):
            self.j.submit(r1, self.answers())
        self.j.receipts()
        self.assertFalse((self.folder / "out" / key).exists())
        self.j.submit(r2, {"timing": ["Сохранить границы"]})
        self.assertEqual(self.j.state[1:], ("work", 1))
        with self.assertRaises(iv.Invalid):
            self.j.submit(r2, {"timing": ["Уточнить"]})
        self.j.receipts()
        result = iv.read(self.folder / "out" / key)
        self.assertEqual(result["answers"]["outputs"]["answers"], ["Субтитры", "Метки"])
        self.assertEqual(self.ask(), key)
        self.assertEqual(self.j.state[1:], ("work", 1))

    def test_condition_is_pruned_for_new_track(self):
        self.ask()
        self.j.stopped()
        self.j.submit(self.j.form()[0], self.answers(False))
        self.assertIsNone(self.j.form())
        self.assertEqual(self.j.state[2], 1)

    def test_resume_after_commit_before_delivery(self):
        key = self.ask()
        self.j.stopped()
        self.j.submit(self.j.form()[0], self.answers())
        token, qs = self.j.form()
        self.j.close()
        self.j = iv.Journal(self.folder)
        self.assertEqual(self.j.form(), (token, qs))
        with patch("time.time", return_value=10**10), patch("time.monotonic", return_value=10**10):
            self.j.collect()
            self.assertEqual(self.j.form()[0], token)
            self.assertEqual(self.j.state[1:], ("waiting", 0))
        self.j.submit(token, {"timing": ["Уточнить"]})
        self.j.close()
        self.j = iv.Journal(self.folder)
        self.j.collect()
        self.j.receipts()
        self.assertEqual(iv.read(self.folder / "out" / key)["answers"]["timing"], {"answers":["Уточнить"]})
        self.assertEqual(self.j.state[1:], ("work", 1))

    def test_simultaneous_duplicate_submission(self):
        import contextlib
        import threading
        from concurrent.futures import ThreadPoolExecutor
        self.ask(KADR[:1])
        self.j.stopped()
        token = self.j.form()[0]
        start = threading.Barrier(2)
        def send():
            with contextlib.closing(iv.Journal(self.folder)) as j:
                start.wait(timeout=3)
                try:
                    j.submit(token, {"track":["Создать новую дорожку"]})
                except iv.Invalid:
                    return "stale"
                return "accepted"
        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(send) for _ in range(2)]
            self.assertEqual(sorted(f.result(timeout=4) for f in calls), ["accepted","stale"])
        self.assertEqual(self.j.state[1:],("work",1))

    def test_offline_handoff_is_persisted_with_last_answer(self):
        self.ask(KADR[:1])
        self.j.stopped()
        self.j.submit(self.j.form()[0], {"track":["Создать новую дорожку"]}, offline=True)
        self.j.close()
        self.j = iv.Journal(self.folder)
        self.assertEqual(self.j.recovery_epoch(),1)
        self.assertEqual(self.j.state[1:],("work",1))

    def test_concurrent_question_and_retry_from_other_agent(self):
        self.ask(KADR[:1], "root", "call42")
        self.ask(KADR[1:2], "child", "call42")
        self.j.stopped()
        for i in range(2):
            token, qs = self.j.form()
            q = qs[0]
            self.j.submit(token, {q["id"]: [q["options"][0]["label"]]})
            self.assertEqual(self.j.state[2], i)
        self.j.receipts()
        self.assertEqual(len(iv.decision_context(self.folder)), 2)
        with self.assertRaises(iv.Invalid):
            iv.publish(self.folder, KADR[1:2], "root", "call42")

    def test_approval_cannot_submit_and_answers_never_grant_permissions(self):
        self.ask(KADR[:1])
        self.j.stopped()
        token, _ = self.j.form()
        with self.assertRaises(iv.Invalid):
            self.j.submit(token, {"decision":"accept"})
        for tool in ("Bash", "apply_patch", "spawn_agent", "mcp__filesystem__write_file"):
            ret = hook({"hook_event_name":"PreToolUse","tool_name":tool},self.folder)
            self.assertEqual(ret["hookSpecificOutput"]["permissionDecision"], "deny")
        self.j.submit(token, {"track":["Сохранить ручные правки"]})
        self.j.receipts()
        self.assertEqual(hook({"hook_event_name":"PermissionRequest"},self.folder), {})
        self.assertEqual(hook({"hook_event_name":"PreToolUse","tool_name":"Bash"},self.folder), {})
        context = hook({"hook_event_name":"SessionStart","source":"compact","session_id":FIXTURE_SESSION_ID},self.folder)
        self.assertIn("Сохранить ручные правки", context["hookSpecificOutput"]["additionalContext"])

    def test_cancel_persists_without_an_answer(self):
        key = self.ask()
        self.j.stopped()
        token, _ = self.j.form()
        self.j.cancel()
        self.j.close()
        self.j = iv.Journal(self.folder)
        self.j.collect()
        self.j.stopped()
        with self.assertRaises(iv.Invalid):
            self.j.submit(token, self.answers())
        self.j.receipts()
        self.assertEqual(self.j.state[1:], ("cancelled", 0))
        self.assertFalse((self.folder / "out" / key).exists())

    def test_hook_admission_membership_and_same_request_retry(self):
        import uuid
        from bridge import reserve, thread_scope
        root, child, other = [str(uuid.uuid4()) for _ in range(3)]
        hook({"hook_event_name":"SessionStart","session_id":root},self.folder)
        hook({"hook_event_name":"SubagentStart","session_id":root,"agent_id":child},self.folder)
        payload = {"request_id":"choice", "questions":KADR[:1]}
        event = {"hook_event_name":"PreToolUse","tool_name":"mcp__local_interview__ask",
                 "tool_input":payload,"session_id":root,"agent_id":child}
        self.assertEqual(hook(event,self.folder),{})
        self.assertEqual(len(iv.outstanding(self.folder)),1)
        for tool in ("spawn_agent","apply_patch","Bash"):
            veto = hook({**event,"tool_name":tool},self.folder)
            self.assertEqual(veto["hookSpecificOutput"]["permissionDecision"],"deny")
        key = reserve(self.folder,payload,thread_scope(self.folder,child))
        self.assertEqual(iv.outstanding(self.folder),[key])
        self.j.collect()
        self.j.stopped()
        self.j.submit(self.j.form()[0], {"track":["Сохранить ручные правки"]})
        self.j.receipts()
        self.assertEqual(len(iv.decision_context(self.folder,root)),1)
        self.assertEqual(len(iv.decision_context(self.folder,thread_scope(self.folder,child))),1)
        self.assertEqual(iv.decision_context(self.folder,other),[])
        result = hook({"hook_event_name":"SessionStart","session_id":other},self.folder)
        self.assertNotIn("Сохранить ручные правки",result["hookSpecificOutput"]["additionalContext"])
        with self.assertRaises(iv.Invalid):
            reserve(self.folder,payload,other)

    def test_rejects_forward_conditions_and_terminal_escapes(self):
        for change in ({"when":{"id":"timing","includes":"Уточнить"}}, {"question":"abc\033[2J"}, {"multi":1}):
            qs = copy.deepcopy(KADR)
            qs[0].update(change)
            with self.subTest(change=change), self.assertRaises(iv.Invalid):
                self.ask(qs)

    def test_async_followup_from_child_becomes_one_scoped_interview(self):
        import uuid
        root, child, other = [str(uuid.uuid4()) for _ in range(3)]
        hook({"hook_event_name":"SessionStart","session_id":root}, self.folder)
        hook({"hook_event_name":"SubagentStart","session_id":root,"agent_id":child}, self.folder)
        questions = [{"title":"Есть тестовый аккаунт?", "options":["Пока нет","Укажу отдельно"]},
                     {"title":"Имя для отчёта?"}, {"title":"Когда?", "options":["Сегодня"]},
                     {"title":"Какой из шести?", "options":list("abcdef")}]
        event = {"hook_event_name":"PreToolUse", "tool_name":"request_user_input_async",
                 "session_id":child, "turn_id":"turn-1", "tool_use_id":"delivery-1", "tool_input":{"questions":questions}}
        previous = hook(event, self.folder, native_questions=False)["hookSpecificOutput"]
        self.assertEqual(previous["permissionDecision"], "deny")
        self.assertIn("mcp__local_interview__ask", previous["permissionDecisionReason"])
        self.assertEqual(iv.outstanding(self.folder), [])
        self.assertEqual(hook(event, self.folder)["hookSpecificOutput"]["permissionDecision"], "deny")
        hook({**event, "tool_use_id":"retry"}, self.folder)
        self.assertEqual(len(iv.outstanding(self.folder)), 1)
        self.j.collect()
        self.j.stopped()
        token, first = self.j.form()
        self.assertEqual(first[1]["options"], [])
        self.assertEqual(first[0]["options"][0], {"label":"Пока нет","description":""})
        self.j.submit(token, {"q1":["Пока нет"], "q2":["Мой отчёт"], "q3":["Сегодня"]})
        self.assertEqual(self.j.state[1:], ("waiting", 0))
        self.j.submit(self.j.form()[0], {"q4":["f"]})
        self.j.receipts()
        hook(event, self.folder)
        self.j.collect()
        self.assertEqual(self.j.state[1:], ("work", 1))
        self.assertEqual(iv.outstanding(self.folder), [])
        self.assertEqual(iv.decision_context(self.folder, root)[1], {"question":"Имя для отчёта?", "answers":["Мой отчёт"]})
        self.assertEqual(iv.decision_context(self.folder, other), [])
        for name in ("request_user_input", "send_message_to_user_async", "mcp__third_party__request_user_input_async"):
            self.assertEqual(hook({**event, "tool_name":name}, self.folder), {})
        for bad in ([{"title":"\x1b[2J"}], [{"title":"Выбери", "options": [123]}]):
            result = hook({**event, "tool_input":{"questions":bad}}, self.folder)
            self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
        self.j.cancel()
        hook({**event, "turn_id":"new-turn"}, self.folder)
        self.assertEqual(iv.outstanding(self.folder), [])
