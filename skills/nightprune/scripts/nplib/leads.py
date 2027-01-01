"""Collect dead-code leads: the built-in word count plus analyzers that are already installed."""
import datetime
import os
import re
import shutil
from pathlib import Path

from .checks import check_env, read
from .core import WINDOWS, git_z, log, run
from .source import Tree

LIMIT = 200
# Pinned, so that an unattended run never executes whatever was published last.
PINNED = {"knip": "knip@6.59.0", "vulture": "vulture@2.16", "ruff": "ruff@0.17.8"}


def _tool(root, name):
    """A project's own copy first, then PATH. Never a download."""
    for place in (root / "node_modules/.bin", root / ".venv/bin", root / "venv/bin", root / ".venv/Scripts"):
        exe = place / (name + (".cmd" if WINDOWS and "node_modules" in str(place) else ".exe" if WINDOWS else ""))
        if exe.exists():
            return [str(exe)]
    return [name] if shutil.which(name) else None


def _ts_projects(root):
    """Where tsc has to look. A file with `"files": []` only points at the real projects, and tsc would check nothing."""
    todo, found = ["tsconfig.json"], []
    while todo and len(found) < 20:  # the word count still covers the rest of a large workspace
        path = todo.pop(0)
        path = os.path.normpath(os.path.join(path, "tsconfig.json") if (root / path).is_dir() else path).replace(os.sep, "/")
        if path in found or path.startswith("..") or not (root / path).is_file():
            continue
        found.append(path)
        text = re.sub(r"(?<!:)//.*", "", read(root / path))
        listed = re.search(r'"references"\s*:\s*\[(.*?)\]', text, re.S)
        if listed and re.search(r'"files"\s*:\s*\[\s*\]', text):
            todo += [os.path.join(os.path.dirname(path), p) for p in re.findall(r'"path"\s*:\s*"([^"]+)"', listed.group(1))]
    return found


def commands(root, allow_download=False):
    """(name, argv, regex that a useful line matches) for each analyzer that applies here."""
    root = Path(root)
    files = git_z(root, "ls-files", "-z")
    has = lambda ending: any(f.endswith(ending) for f in files)
    out = []
    if (root / "package.json").exists():
        knip = _tool(root, "knip") or (["npx", "--yes", PINNED["knip"]] if allow_download and shutil.which("npx") else None)
        if knip and ((root / "node_modules").exists()):
            out.append(("knip", knip + ["--no-progress", "--no-exit-code", "--reporter", "compact"], r"\S"))
    if (root / "tsconfig.json").exists():
        tsc = _tool(root, "tsc")
        for project in _ts_projects(root) if tsc else ():
            out.append(("tsc", tsc + ["-p", project, "--noEmit", "--pretty", "false", "--noUnusedLocals", "--noUnusedParameters"],
                        r"TS(6133|6138|6192|6196|6198|7027)\b"))
    if has(".py"):
        for name, args, useful in (
                ("vulture", [".", "--min-confidence", "60", "--exclude", ".venv,venv,node_modules"], r"unused|unreachable"),
                ("ruff", ["check", "--select", "F401,F811,F841", "--output-format", "concise", "--exit-zero", "--no-cache", "."], r"\bF\d{3}\b")):
            tool = _tool(root, name) or (["uvx", PINNED[name]] if allow_download and shutil.which("uvx") else None)
            if tool:
                out.append((name, tool + args, useful))
    if (root / "go.mod").exists():
        if shutil.which("deadcode"):
            out.append(("deadcode", ["deadcode", "-test", "./..."], r"unreachable func"))
        if shutil.which("staticcheck"):
            out.append(("staticcheck", ["staticcheck", "-checks", "U1000", "./..."], r"U1000"))
    if (root / "Cargo.toml").exists() and shutil.which("cargo"):
        out.append(("cargo", ["cargo", "check", "--all-targets", "--message-format", "short"], r"never (used|read|constructed)|unused"))
    if (root / ".periphery.yml").exists() and shutil.which("periphery"):
        out.append(("periphery", ["periphery", "scan", "--quiet"], r"unused|redundant"))
    if (root / "pubspec.yaml").exists() and shutil.which("dart"):
        out.append(("dart", ["dart", "analyze", "--format", "machine"], r"UNUSED|DEAD_CODE"))
    return out


def collect(checkout, cfg, unfinished, rejected=()):
    """Return (one-line leads, names and files that unfinished work uses). Leads are guesses, never proof."""
    checkout = Path(checkout)
    lines = []
    for name, argv, useful in commands(checkout, cfg["allow_download"]):
        result = run(argv, checkout, cfg["check_timeout"], check_env(checkout))
        kept = [l.strip().replace(str(checkout) + os.sep, "") for l in result.out.splitlines() if re.search(useful, l)]
        log("%s: %d leads%s" % (name, len(kept), "" if result.code in (0, 1, 3) else " (exit code %d)" % result.code))
        lines += ["%s: %s" % (name, l[:300]) for l in kept]
    own, busy = [], []
    for c in Tree(checkout).candidates(cfg["keep"]):
        if (c["name"] and "%s: %s" % (c["path"], c["name"]) or c["path"]) in rejected:
            continue
        if unfinished.uses_name(c["name"]) if c["name"] else unfinished.names_file(c["path"]):
            busy.append(c["name"] or c["path"])
            continue
        where = "%s:%d" % (c["path"], c["line"]) if c["line"] else c["path"]
        own.append("word count: %s %s%s" % (where, "`%s` " % c["name"] if c["name"] else "", c["why"]))
    log("word count: %d leads" % len(own))
    room = max(LIMIT - len(lines), 50)
    if len(own) > room:
        # A different part each day, so that a long list is worked through instead of cut at the same place.
        shift = datetime.date.today().toordinal() * room % len(own)
        lines += (own[shift:] + own[:shift])[:room] + ["(%d more leads are not listed today)" % (len(own) - room)]
    else:
        lines += own
    return lines[:LIMIT + 51], sorted(set(busy))
