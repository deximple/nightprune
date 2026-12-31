#!/usr/bin/env python3
"""Install the nightprune skill for every coding agent of this user. Run it again to update."""
import argparse
import os
import shutil
from pathlib import Path

SOURCE = Path(__file__).resolve().parent / "skills" / "nightprune"


def targets():
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    # ~/.agents/skills is read by Codex, OpenCode, Grok, Antigravity, Gemini CLI and GitHub Copilot CLI.
    folders = [Path.home() / ".agents" / "skills", claude / "skills"]
    if os.path.realpath(str(folders[0])) == os.path.realpath(str(folders[1])):  # many people link one to the other
        folders.pop()
    return [f / "nightprune" for f in folders]


def is_ours(path):
    skill = path / "SKILL.md"
    return skill.is_file() and "name: nightprune" in skill.read_text(encoding="utf-8")


def is_link(path):
    """A symlink, or a junction, which some installers create on Windows."""
    return os.path.realpath(str(path)) != os.path.join(os.path.realpath(str(path.parent)), path.name)


def put(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(str(SOURCE), str(path), ignore=shutil.ignore_patterns("__pycache__"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--remove", action="store_true", help="remove the skill again")
    remove = parser.parse_args().remove
    found = [p for p in targets() if os.path.lexists(str(p))]
    for path in found:
        if not is_link(path) and not is_ours(path):
            raise SystemExit("%s exists and is not nightprune. Nothing was changed." % path)
    for path in found:
        os.unlink(str(path)) if is_link(path) else shutil.rmtree(str(path))
        if remove:
            print("Removed %s" % path)
    # The daily job runs a copy of its own, which has to be updated too.
    job = Path(os.environ.get("NIGHTPRUNE_HOME") or Path.home() / ".nightprune") / "skill"
    if remove:
        if is_ours(job):
            print("The daily job is separate. If you still have it, remove it with:\n  %s \"%s\" schedule remove" % ("py -3" if os.name == "nt" else "python3", job / "scripts" / "nightprune.py"))
        return
    for path in targets():
        put(path)
        print("Installed %s" % path)
    if is_ours(job):
        shutil.rmtree(str(job))
        put(job)
        print("Updated the daily job's copy in %s" % job)


if __name__ == "__main__":
    main()
