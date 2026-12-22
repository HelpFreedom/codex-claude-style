# Codex in the style of Claude Code

[Русский](README.md)

<p>
  <a href="https://www.youtube.com/@Black_Triangle"><img src=".github/channels/youtube.svg" alt="YouTube · Black Triangle" width="132" height="36"></a>
  <a href="https://t.me/black_triangle_tg"><img src=".github/channels/telegram.svg" alt="Telegram · Black Triangle" width="132" height="36"></a>
  <a href="https://max.ru/black_triangle_tg"><img src=".github/channels/max.svg" alt="MAX · Black Triangle" width="132" height="36"></a>
  <a href="https://vkvideo.ru/@club236684424"><img src=".github/channels/vk-video-en.svg" alt="VK Video · Black Triangle" width="132" height="36"></a>
</p>

An add-on for Codex CLI 0.174.0 on Arch Linux. When an agent needs a product decision, it opens a questionnaire in the same terminal. The add-on pauses the process tree for the current local run while you answer. Submitted answers persist across runs. The official Codex CLI manages history, tools, authentication, and permissions.

![Codex interview flow from asking a question to pausing local processes, saving the answer in SQLite, and resuming work](assets/codex-interview-flow.png)

The diagram uses Russian labels.

## Build and run

You need Linux with pidfd support, Bash, GNU Make, Go 1.26 or later, and Python 3.11 or later with `curses` at `/usr/bin/python3`. The add-on was tested on Arch Linux with the official Codex CLI 0.174.0. [Codex release](https://github.com/openai/codex/releases/tag/rust-v0.174.0)

From the repository root, run the following commands.

```bash
make all
./build/codex
```

The build looks for the official client at `$HOME/.local/bin/codex`. If yours is elsewhere, supply the absolute path to the original client with `make all ORIGINAL=...`. If `build/original` already exists, run `make clean` before changing the path.

## Install for Bash

```bash
python3 -B install.py install
bash -ic 'command -v codex && codex --version'
```

The installer puts the launcher in `~/.local/share/codex-interview/bin`, adds it to the path in `~/.bashrc`, and adds instructions and the `SessionStart`, `SubagentStart`, and `PreToolUse` hooks to the Codex configuration directory. That directory defaults to `~/.codex` and can be set with `CODEX_HOME`. If the launcher comes first on your path, run it with `codex` in a new Bash shell.

Check the new entries in `/hooks` on first launch. Codex prompts you to trust the command ending in `--interview-hook`. Trusted hooks associate child threads with the session and block supported local tool calls after a question is published. [Codex hooks](https://learn.chatgpt.com/docs/hooks)

## Answer an interview

The form accepts questions from the local `mcp__local_interview__ask` tool. In interactive sessions, a trusted hook also routes the built-in `request_user_input_async` tool to this form. Plan mode uses the built-in Codex form. Each round shows up to three questions, and submitted answers can unlock follow-up questions.

| Key | Action |
| --- | --- |
| ↑ / ↓, Space | Move the highlight and select an option |
| ← / → or Tab | Switch questions in the current round |
| `t`, then Enter | Enter and save your own answer |
| Enter | Submit answers for the whole round |
| Esc | Close the form and retain pending questions and submitted rounds |
| Ctrl+X, then `y` | Cancel the task |

To return to the interview, run `codex resume ID` with the ID shown in the terminal. To use the local build, run `./build/codex resume ID` from the repository root. The agent reads submitted answers through `mcp__local_interview__decisions`.

## Update, uninstall, and test

| Command | Result |
| --- | --- |
| `make all`, then `python3 -B install.py update` | Updates the Python interface if the Go launcher matches the installed build |
| `python3 -B install.py rollback-update` | Restores the previous interface |
| `python3 -B install.py uninstall` | Removes the add-on and its managed configuration entries |
| `make test` | Builds the project and runs tests, including the official Codex CLI in a pseudoterminal |
| `make test-long` | Checks a 125-second wait and resumes work after the answers are submitted |

Start a new process to pick up an interface update. Decision journals remain in `${XDG_STATE_HOME:-$HOME/.local/state}/codex-interview` after uninstall. Two integration tests require permission to bind a local socket on `127.0.0.1`.

## What the pause covers

The waiting status appears after the add-on confirms that the managed process tree has stopped. Previously admitted calls can run before that point. Independent sessions, remote executors, and operations already submitted to an external service or the kernel can continue. If a process contains multiple root chats, open the intended session separately with `codex resume ID`. See the [technical report in Russian](TECHNICAL_REPORT.md) for implementation and recovery details.

## Contributors

- **Black Triangle** — repository owner and project author.
- **Codex** — co-author.
