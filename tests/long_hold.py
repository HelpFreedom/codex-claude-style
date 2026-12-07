"""Wall-clock complement to the controlled clock regression. Uses only the fixture profile."""
import json
import threading
import time

from test_terminal import TerminalTests, putfifo

case = TerminalTests("test_explicit_cancel")
case.setUp()
try:
    terminal, control, db = case.start("long")
    putfifo(control / "request.fifo", "ask")
    terminal.expect("Жду ответа")
    start = time.monotonic()
    putfifo(control / "root-work.fifo", "queued")
    threading.Event().wait(125)
    case.assertEqual(case.state(db), ("waiting", 0))
    case.assertFalse((control / "root-work.actions").exists())
    case.assertFalse((control / "receipt").exists())
    terminal.send(" \t \t \r")
    terminal.expect("таймкоды?")
    case.assertEqual(case.state(db), ("waiting", 0))
    case.assertFalse((control / "root-work.actions").exists())
    terminal.send(" \r")
    terminal.expect("FORM-RETURNED")
    case.assertEqual(case.state(db), ("work", 1))
    case.assertIn("timing", json.loads((control / "receipt").read_text())["answers"])
    print(f"{time.monotonic()-start:.1f} s. Два раунда, один переход к работе, ответ получен через MCP.")
finally:
    case.doCleanups()
