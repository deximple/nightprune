#!/usr/bin/env python3
"""nightprune: remove dead code and simplify, verified by the project's own checks. See --help."""
import argparse
import json
import os
import signal
import sys
import time
from pathlib import Path

if sys.version_info < (3, 8):
    sys.exit("nightprune needs Python 3.8 or newer.")
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from nplib import VERSION, agents, nightly, schedule, session  # noqa: E402
from nplib.core import Stop, forget_git_env, home, repo_root, save_settings, settings, slug, whole_repo, widen_path  # noqa: E402


def show(data):
    print(json.dumps(data, indent=2, ensure_ascii=False))


def project(path):
    """The repository, unless a nightly run is working on it at this moment."""
    repo = repo_root(path)
    s = session.load(repo)["session"]
    if s and s["unattended"] and nightly.running():
        raise Stop("A nightly run is working on this project now. Wait until it is done; `status` shows it.")
    return repo


def cmd_start(a):
    s = session.start(project(a.path))
    lines, busy = nightly.look(s)
    s = session.absorb_untracked(Path(s["repo"]))
    file = home() / "leads" / (slug(s["repo"]) + ".txt")
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    cfg = s["config"]
    show({"repository": s["repo"], "worktree": s["checkout"], "branch": s["branch"], "base": s["base"], "can_edit": s["editable"],
          "why_report_only": None if s["editable"] else session.why_report_only(s),
          "editable_languages": s["languages"],
          "checks": [{"name": r["name"], "ok": r["ok"], "secs": r["secs"], "note": r["note"], "output": r["output"][-1500:]} for r in s["baseline"]],
          "leads_file": str(file), "leads": len(lines), "used_by_unfinished_work": busy, "turned_down_before": sorted(s["rejected"]),
          "settings": {k: cfg[k] for k in ("passes", "keep", "language", "max_files", "max_lines", "deliver")}})


def cmd_commit(a):
    done = session.commit(project(a.path), a.message, set(a.allow))
    show(done)
    return 0 if done["ok"] else 1


def cmd_finish(a):
    report, outcome = session.finish(project(a.path))
    print(outcome)
    print("Report: %s" % report)


def cmd_abort(a):
    s = session.abort(project(a.path))
    if not s:
        print("No open session.")
    elif s["kept"]:
        print("Session closed. The branch %s stays, because it has commits that nightprune did not make." % s["branch"])
    else:
        print("Session thrown away.")


def discover(roots, depth=4):
    """Git repositories below `roots`. Hidden folders and dependencies are skipped."""
    found = []
    for root in roots:
        root = Path(root).expanduser().resolve()
        for folder, dirs, _ in os.walk(str(root)):
            if ".git" in dirs:
                found.append(Path(folder))
                dirs[:] = []
                continue
            deep = len(Path(folder).relative_to(root).parts) >= depth
            dirs[:] = [] if deep else sorted(d for d in dirs if not d.startswith(".") and d not in ("node_modules", "Library", "vendor"))
    return found


def cmd_projects(a):
    conf = settings()
    if a.action == "discover":
        days, shown = conf.get("active_days", 14), 0
        for root in discover(a.paths or ["."]):
            try:
                if nightly.idle_reason(root, days):
                    continue
            except Stop as e:
                print("skipped: %s" % e, file=sys.stderr)
                continue
            shown += 1
            print("%s%s" % (root, "  (registered)" if str(root) in conf["projects"] else ""))
        if not shown:
            print("No repository with a commit in the last %d days was found there." % days)
        return
    if a.action == "add":
        for p in a.paths or ["."]:
            root = str(whole_repo(p))
            if root not in conf["projects"]:
                conf["projects"].append(root)
        save_settings(conf)
    elif a.action == "remove":
        known = {str(Path(p).resolve()): p for p in conf["projects"]}
        for p in a.paths or ["."]:
            folder = str(Path(p).expanduser().resolve())
            if folder not in known and os.path.isdir(folder):
                folder = str(repo_root(folder).resolve())
            if folder not in known:
                raise Stop("%s is not registered. Registered: %s." % (p, ", ".join(conf["projects"]) or "none"))
            conf["projects"].remove(known.pop(folder))
        save_settings(conf)
    print("\n".join(conf["projects"]) or "No projects are registered.")


def cmd_nightly(a):
    try:
        results = nightly.nightly(a.paths, a.agent, a.if_due)
    except Stop as e:
        if a.if_due:
            nightly.notify("No run tonight. %s" % e)
        raise
    for r in results:
        print("%s\n  %s" % (r["project"], r["result"].replace("\n", "\n  ")))
        if r["report"]:
            print("  Report: %s" % r["report"])


def cmd_schedule(a):
    if a.action == "remove":
        schedule.remove()
        print("The daily job is gone. Settings and reports stay in %s." % home())
        return 0
    if a.action == "install":
        how, agent, tried = schedule.install(a.time, a.agent, a.python)
        print("Daily job installed in %s at %s, with %s." % (how, a.time, agent))
        if schedule.advice(how):
            print(schedule.advice(how))
        if not settings()["projects"]:
            print("No projects are registered yet, so it has nothing to do. Add one with `projects add PATH`.")
    else:
        agent = agents.pick()
        tried = schedule.test()
    if tried["ok"] and tried["real"]:
        print("Tested: %s answers through the scheduler." % agent)
    elif tried["ok"]:
        print("%s answers from here. This scheduler cannot be tested now, so look at `status` tomorrow." % agent)
    else:
        print("PROBLEM: %s does not answer%s, so nightly runs will fail.\n%s" % (agent, " through the scheduler" if tried["real"] else "", tried["detail"]))
        if agent == "claude":
            print("If this is a login problem, run `claude setup-token`, save the token in %s and run `schedule test`." % (home() / "claude-token"))
    if tried["blocked"]:
        print("PROBLEM: the system does not let the daily job read these projects:\n  %s" % "\n  ".join(tried["blocked"]))
        if sys.platform == "darwin":
            print("Click Allow if macOS shows a dialog, or open System Settings, Privacy & Security, Files and Folders. Then run `schedule test`.\n"
                  "macOS decides this for each Python. One that may already read the folder can run the job: `schedule install --time HH:MM --python PATH`.")
    return 0 if tried["ok"] and not tried["blocked"] else 1


def cmd_status(a):
    conf, last = settings(), nightly.last_run()
    print("nightprune %s, data in %s" % (VERSION, home()))
    print("Daily job: %s" % ("on, at %s" % conf.get("time") if schedule.installed() else "off"))
    print("Agent: %s (found: %s)" % (conf.get("agent") or "first one found", ", ".join(agents.available()) or "none"))
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(last["started"]))
    print("Last nightly run: %s" % ("none yet" if "finished" not in last else when + ("" if last["finished"] else ", still running or cut off")))
    for r in last["results"]:
        print("  %s: %s" % (r["project"], r["result"].splitlines()[0]))
        if r["report"]:
            print("    " + r["report"])
    print("Projects: %s" % (", ".join(conf["projects"]) or "none"))


def prepare_process(folder):
    """Even out the differences between a terminal, a pipe, a git hook and the scheduled job."""
    if folder:
        os.environ["NIGHTPRUNE_HOME"] = str(Path(folder).expanduser().resolve())
    if sys.stderr is None:  # pythonw, which the Windows job uses, has no output at all
        home().mkdir(parents=True, exist_ok=True)
        sys.stdout = sys.stderr = open(str(home() / "nightly.log"), "a", encoding="utf-8", buffering=1)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")  # Windows pipes default to an old code page
    for name in ("SIGTERM", "SIGHUP"):
        # An exception lets `finally` restore files and stop running children. `nohup` ignores SIGHUP, which stays so.
        if hasattr(signal, name) and signal.getsignal(getattr(signal, name)) != signal.SIG_IGN:
            signal.signal(getattr(signal, name), lambda *_: sys.exit(143))
    forget_git_env()
    widen_path()


def main():
    p = argparse.ArgumentParser(prog="nightprune", description=__doc__)
    p.add_argument("--version", action="version", version=VERSION)
    p.add_argument("--home", help="data folder (default: ~/.nightprune, or $NIGHTPRUNE_HOME)")
    sub = p.add_subparsers(dest="command", required=True)

    def add(name, func, text):
        c = sub.add_parser(name, help=text, description=text)
        c.set_defaults(func=func)
        return c

    for name, func, text in (("start", cmd_start, "open a session: worktree, baseline checks, leads"),
                             ("commit", cmd_commit, "verify the edits in the worktree and commit them"),
                             ("finish", cmd_finish, "close the session and write the report"),
                             ("abort", cmd_abort, "throw the session away")):
        c = add(name, func, text)
        c.add_argument("path", nargs="?", default=".", help="the project (default: current folder)")
        if name == "commit":
            c.add_argument("-m", "--message")
            c.add_argument("--allow", action="append", default=[], choices=["tests", "new-files", "size", "unchecked"],
                           help="lift one rule, only when the user agreed")
    c = add("projects", cmd_projects, "projects for the nightly run")
    c.add_argument("action", choices=["list", "add", "remove", "discover"], nargs="?", default="list")
    c.add_argument("paths", nargs="*")
    c = add("nightly", cmd_nightly, "run unattended on the given or all registered projects")
    c.add_argument("paths", nargs="*")
    c.add_argument("--agent", choices=agents.ORDER)
    c.add_argument("--if-due", action="store_true", help=argparse.SUPPRESS)
    c = add("schedule", cmd_schedule, "the daily job")
    c.add_argument("action", choices=["install", "remove", "test"])
    c.add_argument("--time", default="04:17", help="HH:MM, local time (default 04:17)")
    c.add_argument("--agent", choices=agents.ORDER)
    c.add_argument("--python", metavar="PATH", help="the Python that runs the job, for example one that macOS already lets read the projects")
    add("status", cmd_status, "schedule, last run and projects")

    a = p.parse_args()
    prepare_process(a.home)
    try:
        if a.command != "nightly":
            schedule.refresh_copy()
        return a.func(a) or 0
    except Stop as e:
        print("nightprune: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
