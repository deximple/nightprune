"""Start a coding agent without a person present. It may edit files in one folder and nothing else.

Git, installs and the project's checks stay with nightprune, so no agent needs a free shell."""
import json
import os
import re
import shutil
from pathlib import Path

from .core import Stop, home, run, settings

PROMPT_FILE = ".nightprune-prompt.md"
READ_PROMPT = "Read the file %s in the current folder and do exactly what it says." % PROMPT_FILE
ORDER = ["claude", "codex", "opencode", "grok", "agy"]
KEPT_ENV = ["PATH", "USER", "LOGNAME", "LANG", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
            "JAVA_HOME", "ANDROID_HOME", "ANDROID_SDK_ROOT", "GOPATH", "DEVELOPER_DIR"]
SESSION_ENV = {"CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "CLAUDE_AGENT_SDK_VERSION", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT",
               "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_CHILD_NOTES_DIR", "CLAUDE_CODE_EXECPATH",
               "CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS", "CLAUDE_CODE_STARTER_READS_FOLDER_SETTINGS"}
OPENCODE_RULES = [
    {"action": "*", "resource": "*", "effect": "deny"},
    {"action": "read", "resource": "*", "effect": "allow"},
    {"action": "read", "resource": "*.env", "effect": "deny"},
    {"action": "read", "resource": "*.env.*", "effect": "deny"},
    {"action": "glob", "resource": "*", "effect": "allow"},
    {"action": "grep", "resource": "*", "effect": "allow"},
    {"action": "edit", "resource": "*", "effect": "allow"},
    {"action": "external_directory", "resource": "*", "effect": "deny"},
]


def available():
    return [name for name in ORDER if shutil.which(name)]


def pick(name=None):
    name = name or settings().get("agent")
    if name:
        if name not in ORDER:
            raise Stop("Unknown agent %s. Choose one of: %s." % (name, ", ".join(ORDER)))
        if not shutil.which(name):
            raise Stop("%s is not on PATH." % name)
        return name
    found = available()
    if not found:
        raise Stop("No supported agent on PATH. Install one of: %s." % ", ".join(ORDER))
    return found[0]


def _command(name, model, max_usd):
    """Return (argv, prompt goes to stdin)."""
    extra = ["--model", model] if model else []
    if name == "claude":
        argv = ["claude", "-p", "--tools", "Read,Edit,Write,Glob,Grep", "--permission-mode", "acceptEdits",
                "--strict-mcp-config", "--no-session-persistence", "--max-budget-usd", str(max_usd)]
        known = run(["claude", "--help"], home(), 60).out
        # Restricted mode has no shell, stays inside the folder and ignores the repository's own settings and hooks.
        argv += ["--restricted"] if "--restricted" in known else ["--setting-sources", "user"]
        argv += ["--permission-prompts", "none"] if "--permission-prompts" in known else []
        return argv + extra, True
    if name == "codex":
        return ["codex", "exec", "--sandbox", "workspace-write", "--ephemeral", "--color", "never"] + extra + ["-"], True
    if name == "opencode":
        return ["opencode", "run", "--standalone"] + extra + [READ_PROMPT], False
    if name == "grok":
        return ["grok", "--permission-mode", "dontAsk", "--allow", "Read", "--allow", "Grep", "--allow", "Edit", "--deny", "Bash",
                "--sandbox", "workspace", "--disable-web-search", "--no-subagents"] + extra + ["--prompt-file", PROMPT_FILE], False
    return ["agy", "--mode", "accept-edits", "--sandbox"] + extra + ["-p", READ_PROMPT], False


def agent_env(name):
    env = dict(os.environ, **settings().get("env", {}))
    for key in list(env):
        # A run started from inside an agent session must not look like a part of that session.
        if key in SESSION_ENV or key.startswith("CLAUDE_CODE_MESSAGING_"):
            del env[key]
    env.pop("NoDefaultCurrentDirectoryInExePath", None)
    token = home() / "claude-token"
    if name == "claude" and token.is_file():
        raw = token.read_bytes()  # Windows PowerShell writes UTF-16
        env["CLAUDE_CODE_OAUTH_TOKEN"] = raw.decode("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig").strip()
    if name == "opencode":
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps({"permissions": OPENCODE_RULES})
    return env


def ask(name, prompt, folder, timeout):
    home().mkdir(parents=True, exist_ok=True)
    conf = settings()
    argv, by_stdin = _command(name, conf.get("model"), conf.get("max_usd", 5))
    note = Path(folder) / PROMPT_FILE
    try:
        if not by_stdin:
            if note.is_symlink() or note.exists():
                note.unlink()  # never write through a link that the repository holds
            note.write_text(prompt, encoding="utf-8")
        return run(argv, folder, timeout, agent_env(name), prompt if by_stdin else None)
    finally:
        if note.exists():
            note.unlink()


def ping(name, timeout=120):
    """Can this agent answer at all from here? Catches missing logins before the first night."""
    import tempfile
    with tempfile.TemporaryDirectory() as folder:
        run(["git", "init", "-q"], folder)  # Codex refuses to run outside a repository
        result = ask(name, "Reply with exactly: OK", folder, timeout)
    good = result.ok and bool(re.search(r"\bOK\b", result.out))
    detail = "" if good else "no answer within %ds" % timeout if result.timed_out else \
        "\n".join(result.out.strip().splitlines()[-3:]) or "exit code %d" % result.code
    return good, detail
