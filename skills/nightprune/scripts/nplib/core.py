"""Shared helpers: processes, git, config and state. Standard library only, Python 3.8+."""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

WINDOWS = os.name == "nt"
# The nightly job has no console on Windows. Without this flag every child would open one.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DEFAULTS = {
    "base": None,            # branch to clean; None = the repository's default branch
    "checks": None,          # list of commands; None = detect them
    "setup": None,           # command that prepares a fresh checkout, for example "npm ci"
    "copy": [],              # extra git-ignored paths the checks need
    "keep": [],              # globs or names that must never be touched
    "passes": ["dead", "simplify"],
    "max_files": 20,
    "max_lines": 800,
    "check_timeout": 900,    # seconds for one check
    "agent_timeout": 1800,   # seconds for one agent round
    "proof_budget": 600,     # seconds spent proving that checks cover the changed files
    "deliver": "branch",     # branch | pr | merge
    "allow_download": False, # let detectors be fetched with npx or uvx
    "language": None,        # language for the report's explanations
}


class Stop(Exception):
    """An expected reason to stop. The message is shown to the user as is."""


def home():
    return Path(os.environ.get("NIGHTPRUNE_HOME") or Path.home() / ".nightprune")


def long_path(path):
    """Windows limits ordinary paths to 260 characters. This prefix lifts the limit."""
    return "\\\\?\\" + os.path.abspath(str(path)) if WINDOWS else str(path)


def remove_tree(path):
    """Delete a folder without following links in it. Returns whether it is gone."""
    top = long_path(path)

    def retry(func, name, _):  # a read-only file stops the deletion on Windows
        try:
            if WINDOWS and not os.path.islink(name):
                os.chmod(name, 0o700)
                func(name)
        except OSError:
            pass
    if os.path.isdir(top) and not os.path.islink(top):
        shutil.rmtree(top, onerror=retry)
        if os.path.isdir(top) and not WINDOWS:  # a closed folder stops it elsewhere
            _open(top)
            for folder, names, _ in os.walk(top):
                for name in names:
                    _open(os.path.join(folder, name))
            shutil.rmtree(top, ignore_errors=True)
    return not os.path.exists(str(path))


def _open(folder):
    try:
        if not os.path.islink(folder):
            os.chmod(folder, 0o700)
    except OSError:
        pass


class Result:
    def __init__(self, code, out, secs, timed_out=False, missing=False):
        self.code, self.out, self.secs, self.timed_out, self.missing = code, out, secs, timed_out, missing

    @property
    def ok(self):
        return self.code == 0


def _kill_tree(proc):
    try:
        if WINDOWS:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass
    proc.wait()


def widen_path():
    """Schedulers and apps start with a short PATH. Add the usual install folders after the user's own."""
    have = os.environ.get("PATH", "").split(os.pathsep)
    usual = [] if WINDOWS else ["~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "~/.cargo/bin", "~/go/bin", "~/.bun/bin"]
    more = [p for p in map(os.path.expanduser, usual) if p not in have and os.path.isdir(p)]
    os.environ["PATH"] = os.pathsep.join([p for p in have if p] + more)
    # Windows looks in the current folder first, where a project could hold its own "git.exe".
    os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"


def run(cmd, cwd, timeout=None, env=None, stdin=None):
    """Run a list (no shell) or a string (shell). Kills the whole process tree on timeout."""
    if isinstance(cmd, (list, tuple)):
        cmd = [shutil.which(str(cmd[0]), path=(env or os.environ).get("PATH")) or str(cmd[0])] + [str(c) for c in cmd[1:]]
    started = time.time()
    # A file, not a pipe: a background process that keeps a pipe open would hang the run.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as inp:
        inp.write((stdin or "").encode("utf-8"))
        inp.seek(0)
        kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | NO_WINDOW} if WINDOWS else {"start_new_session": True}
        try:
            proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdin=inp, stdout=out,
                                    stderr=subprocess.STDOUT, shell=isinstance(cmd, str), **kwargs)
        except OSError as e:
            return Result(127, str(e), 0.0, missing=isinstance(e, FileNotFoundError) and os.path.isdir(str(cwd)))
        timed_out = False
        try:
            while proc.poll() is None and not timed_out:
                try:
                    proc.wait(timeout=0.5 if WINDOWS else timeout)  # Windows handles Ctrl+C only between waits
                except subprocess.TimeoutExpired:
                    timed_out = timeout is not None and time.time() - started >= timeout
            if timed_out:
                _kill_tree(proc)
        except BaseException:
            _kill_tree(proc)
            raise
        out.seek(0)
        text = out.read().decode("utf-8", "replace")
    return Result(124 if timed_out else proc.returncode, text, time.time() - started, timed_out)


def forget_git_env():
    """Git sets these for hooks. They would point every command here at the user's own checkout."""
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX"):
        os.environ.pop(key, None)


def git(root, *args, check=True):
    # quotepath=off keeps non-ASCII file names readable.
    cmd = ["git", "-C", str(root), "-c", "core.quotepath=off", "-c", "color.ui=false", "-c", "diff.ignoreSubmodules=dirty"] + (["-c", "core.longpaths=true"] if WINDOWS else [])
    cmd += [str(a) for a in args]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    out = p.stdout.decode("utf-8", "replace")
    if check and p.returncode != 0:
        raise Stop("git %s failed: %s" % (args[0], p.stderr.decode("utf-8", "replace").strip()))
    return out if check else (p.returncode, out)


def git_ok(root, *args):
    return git(root, *args, check=False)[0] == 0


def git_z(root, *args):
    """Run a git command that prints NUL-separated paths."""
    return [p for p in git(root, *args).split("\0") if p]


def repo_root(path):
    if not Path(path).is_dir():
        raise Stop("%s is not a folder." % path)
    try:
        out = git(path, "rev-parse", "--show-toplevel")
    except Stop as e:  # not a repository, or one that git refuses because another user owns it
        raise Stop("%s cannot be used as a git repository. %s" % (path, e))
    root = Path(out.strip())
    if (home() / "worktrees").resolve() in root.resolve().parents:  # called from inside a session's worktree
        for state in (home() / "state").glob("*.json"):
            session = read_json(state, {}).get("session") or {}
            if session and Path(session["checkout"]).resolve() == root.resolve():
                return Path(session["repo"])
    return root


def whole_repo(path):
    """The repository of `path`. Stops when a folder on the way has settings that would not be read."""
    root, folder = repo_root(path), Path(path).resolve()
    while root.resolve() in folder.parents:
        if (folder / ".nightprune.json").is_file():
            raise Stop("nightprune works on whole repositories, so it would ignore %s. Move that file to %s." % (folder / ".nightprune.json", root))
        folder = folder.parent
    return root


def common_dir(repo):
    """The .git folder that all worktrees of a repository share."""
    out = git(repo, "rev-parse", "--git-common-dir").strip()
    return (Path(repo) / out).resolve()


def slug(root):
    import hashlib
    digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:8]
    return "%s-%s" % (re.sub(r"[^A-Za-z0-9._-]+", "-", Path(root).name) or "repo", digest)


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except ValueError as e:
        raise Stop("%s is not valid JSON: %s" % (path, e))


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(str(tmp), "w", encoding="utf-8") as f:
        f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())  # a power cut must not leave an empty file
    os.replace(str(tmp), str(path))


def project_config(checkout):
    given = read_json(Path(checkout) / ".nightprune.json", {})
    if not isinstance(given, dict):
        raise Stop(".nightprune.json must hold one object: { ... }.")
    unknown = set(given) - set(DEFAULTS)
    if unknown:
        raise Stop(".nightprune.json has unknown keys: %s" % ", ".join(sorted(unknown)))
    cfg = dict(DEFAULTS, **given)
    for key in ("checks", "copy", "keep", "passes"):
        if not isinstance(cfg[key], list) and not (key == "checks" and cfg[key] is None):
            raise Stop('.nightprune.json: "%s" must be a list, for example ["..."].' % key)
        if key != "checks" and not all(isinstance(v, str) for v in cfg[key]):
            raise Stop('.nightprune.json: "%s" can hold only texts.' % key)
    for c in cfg["checks"] or []:
        if not isinstance(c, str) and not (isinstance(c, dict) and c.get("cmd") and set(c) <= {"name", "cmd", "cwd", "kind"}):
            raise Stop('.nightprune.json: a check is a command, or an object with "cmd" and, if needed, "name", "cwd" and "kind".')
    for key in ("max_files", "max_lines", "check_timeout", "agent_timeout", "proof_budget"):
        if isinstance(cfg[key], bool) or not isinstance(cfg[key], (int, float)):
            raise Stop('.nightprune.json: "%s" must be a number.' % key)
    if cfg["deliver"] not in ("branch", "pr", "merge"):
        raise Stop('.nightprune.json: "deliver" must be branch, pr or merge.')
    if not set(cfg["passes"]) <= {"dead", "simplify"}:
        raise Stop('.nightprune.json: "passes" can hold dead and simplify.')
    return cfg


def settings():
    path = home() / "config.json"
    given = read_json(path, {})
    if not isinstance(given, dict) or not isinstance(given.get("projects", []), list):
        raise Stop('%s must hold one object, with "projects" as a list.' % path)
    return dict({"projects": [], "agent": None, "active_days": 14}, **given)


def save_settings(data):
    write_json(home() / "config.json", data)


def state_path(root):
    return home() / "state" / (slug(root) + ".json")


def default_branch(root, cfg=None):
    if cfg and cfg.get("base"):
        return cfg["base"]
    code, out = git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
    names = [out.strip().split("/", 1)[-1]] if code == 0 else []
    for name in names + ["main", "master"]:
        if git_ok(root, "show-ref", "--verify", "--quiet", "refs/heads/" + name):
            return name
    code, out = git(root, "symbolic-ref", "--short", "HEAD", check=False)
    if code != 0:
        raise Stop('Could not tell which branch to clean. Set "base" in .nightprune.json.')
    return out.strip()


def log(message):
    print("[nightprune] " + message, file=sys.stderr, flush=True)
