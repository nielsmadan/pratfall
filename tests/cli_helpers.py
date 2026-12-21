import fcntl
import json
import sys
from pathlib import Path

import pytest

LINUX = sys.platform == "linux"
PROMPT_FLAGS = {
    "Gemini": "--prompt=",
    "Copilot": "--prompt=",
    "Kimi Code": "--prompt=",
    "Warp": "--prompt=",
    "Grok Build": "--single=",
}


def argument_limit(agent: str) -> int:
    return 131071 - len(PROMPT_FLAGS.get(agent, "")) if LINUX else 1048576


def argument_limit_size(agent: str) -> str:
    return f"{argument_limit(agent)} bytes" if LINUX else "1 MiB"


def argument_limit_text(agent: str) -> str:
    reason = f"{agent} takes the prompt as an argument"
    if LINUX:
        return f"{argument_limit(agent)} bytes ({reason}; Linux limits one argument to 128 KiB)"
    return f"1 MiB ({reason})"


NOTIFY_ENV_KEYS = (
    "TMUX",
    "STY",
    "ZELLIJ",
    "TERM_PROGRAM",
    "TERM",
    "LC_TERMINAL",
    "ITERM_SESSION_ID",
    "KITTY_WINDOW_ID",
    "GHOSTTY_RESOURCES_DIR",
    "WEZTERM_PANE",
    "WEZTERM_EXECUTABLE",
    "KONSOLE_VERSION",
)


def isolate_notify_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    for key in NOTIFY_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


class UnreadInput:
    buffer: "UnreadInput"
    closed = False

    def __init__(self, *, terminal: bool = False) -> None:
        self.buffer = self
        self.terminal = terminal

    def isatty(self) -> bool:
        return self.terminal

    def fileno(self) -> int:
        raise OSError("no descriptor")

    def read(self, _size: int) -> bytes:
        raise AssertionError("stdin must not be read")


def write_agent(
    tmp_path: Path,
    agent: str,
    code: str,
    *,
    profile: str | None = None,
    command: list[str] | None = None,
    settings: str = "",
) -> Path:
    script = tmp_path / f"{agent}_fake.py"
    script.write_text(code, encoding="utf-8")
    executable = command or [sys.executable, str(script)]
    profile_text = ""
    if profile is not None:
        profile_text = f'\n[profiles.{profile}]\nagent="{agent}"\n{settings}'
    config = tmp_path / f"{agent}.toml"
    config.write_text(
        f"version=1\n[agents.{agent}]\ncommand={json.dumps(executable)}\n{profile_text}",
        encoding="utf-8",
    )
    return config


CLAUDE_SUCCESS = """import json, sys
prompt = sys.stdin.buffer.read().decode()
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "Claude: " + prompt, "usage": {"input_tokens": 2, "output_tokens": 3}}))
print("claude diagnostic", file=sys.stderr)
"""


def _lock_is_available(lock_path: Path) -> bool:
    with lock_path.open("a+b") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(stream, fcntl.LOCK_UN)
    return True
