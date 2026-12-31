"""A pruning session: one branch in its own worktree, verified commits, one report."""
import datetime
import json
import os
from pathlib import Path

from . import checks, guard
from .core import (WINDOWS, Stop, common_dir, default_branch, git, git_ok, git_z, home, log, project_config, read_json,
                   remove_tree, run, slug, state_path, whole_repo, write_json)
from .guard import LEDGER
from .source import Tree, Unfinished, still_defined

# Hooks and signing can wait for input that never comes at night. The session runs the project's checks itself.
QUIET = ["-c", "core.hooksPath=" + os.devnull, "-c", "commit.gpgsign=false"]


def load(repo):
    return read_json(state_path(repo), {"session": None, "last": None, "rejected": {}, "nothing_at": None})


def save(repo, state):
    write_json(state_path(repo), state)


def open_session(repo):
    session = load(repo)["session"]
    if not session:
        raise Stop("No open session for %s. Run `start` first." % repo)
    if "editable" not in session:
        raise Stop("The last `start` for %s was cut off. Run `abort`, then `start` again." % repo)
    return session


def base_ref(repo, cfg):
    base = default_branch(repo, cfg)
    if cfg["deliver"] == "pr" and git_ok(repo, "fetch", "-q", "origin", base):
        return base, "origin/" + base
    return base, base


def branch_tip(repo, branch):
    code, out = git(repo, "rev-parse", "--verify", "-q", "refs/heads/" + branch, check=False)
    return out.strip() if code == 0 else None


def settle_previous(repo, state, cfg, ref):
    """Learn what the user did with the last branch. Returns a message while it still waits for review."""
    last = state["last"]
    if not last:
        return None
    left = still_defined(repo, ref, last["removed"])
    tip = branch_tip(repo, last["branch"])
    if tip:
        # The branch's own tip counts, so that dropping a commit before merging works.
        accepted = git_ok(repo, "merge-base", "--is-ancestor", tip, ref) or _contains(repo, ref, tip)
        accepted = accepted or bool(last["removed"]) and not left
        closed = False
        if not accepted and cfg["deliver"] == "pr":
            seen = run(["gh", "pr", "view", last["branch"], "--json", "state", "--jq", ".state"], repo, 60)
            closed = seen.ok and seen.out.strip() in ("CLOSED", "MERGED")
        if not accepted and not closed:
            return "%s waits for your review. Merge it, or delete the branch to turn it down." % last["branch"]
        git(repo, "branch", "-d", last["branch"], check=False)
    for name in left + [p for p in last.get("deleted", []) if git_ok(repo, "cat-file", "-e", "%s:%s" % (ref, p))]:
        state["rejected"][name] = last["branch"]
    state["last"] = None
    return None


def _contains(repo, ref, tip):
    """Is the whole change of `tip` in `ref`, for example after a squash merge? Then its reverse applies there."""
    code, fork = git(repo, "merge-base", ref, tip, check=False)
    patch = git(repo, "diff", "--binary", "--no-ext-diff", "--no-color", fork.strip(), tip) if code == 0 else ""
    if not patch:
        return code == 0
    index = home() / "index.tmp"
    env = dict(os.environ, GIT_INDEX_FILE=str(index))
    try:
        return run(["git", "read-tree", ref], repo, 60, env).ok and \
            run(["git", "apply", "--cached", "--check", "--reverse", "-"], repo, 60, env, patch).ok
    finally:
        if index.exists():
            index.unlink()


def drop_worktree(repo, session):
    """Remove the session's own worktree. `git worktree prune` would also forget the user's worktrees on absent disks."""
    checkout = Path(session["checkout"])
    if (home() / "worktrees").resolve() not in checkout.resolve().parents:
        return
    remove_tree(checkout)
    admin = common_dir(repo) / "worktrees"
    for entry in admin.iterdir() if admin.is_dir() else ():
        pointer = entry / "gitdir"
        # Newer versions of git can write a path relative to `entry`.
        if pointer.is_file() and (entry / pointer.read_text(encoding="utf-8").strip()).parent.resolve() == checkout.resolve():
            remove_tree(entry)


def abort(repo):
    """Throw the session away. Commits that nightprune did not make are kept on their branch."""
    state = load(repo)
    session = state["session"]
    if not session:
        return None
    tip = branch_tip(repo, session["branch"])
    known = [session["start"]] + [c["commit"] for c in session["commits"]]
    drop_worktree(repo, session)
    session["kept"] = bool(tip) and tip not in known
    if not session["kept"]:
        git(repo, "branch", "-D", session["branch"], check=False)
    state["session"] = None
    save(repo, state)
    return session


def expected_tip(repo, session):
    """The commit the session should be at. Dropping the last commits is fine, other commits were never checked."""
    commits = session["commits"]
    head = git(session["checkout"], "rev-parse", "HEAD", check=False)[1].strip()
    tip = branch_tip(repo, session["branch"])
    known = [session["start"]] + [c["commit"] for c in commits]
    if tip in known and head in (tip, ""):
        del commits[known.index(tip):]
        return tip
    raise Stop("%s has commits that nightprune did not check. In %s, run `git reset %s` and then `commit`, or run `abort`, which keeps the branch."
               % (session["branch"], session["checkout"], known[-1][:10]))


def start(path, unattended=False):
    repo = whole_repo(path)
    state = load(repo)
    old = state["session"]
    if old:
        if not (unattended and old["unattended"]):
            raise Stop("A session is already open in %s. Finish or abort it first." % old["checkout"])
        # Left behind by a night run that was cut off. What it had verified is worth keeping.
        if old["commits"]:
            revert(repo)
            finish(repo, notes=["That night's run was cut off."])
        else:
            abort(repo)
        state = load(repo)
    cfg = project_config(repo)
    base, ref = base_ref(repo, cfg)
    if not git_ok(repo, "rev-parse", "--verify", "-q", ref + "^{commit}"):
        raise Stop("The branch %s does not exist or has no commits yet." % base)
    waiting = settle_previous(repo, state, cfg, ref)
    save(repo, state)
    if waiting:
        raise Stop(waiting)
    tip = git(repo, "rev-parse", ref).strip()
    if unattended and state["nothing_at"] == tip:
        raise Stop("Nothing new since the last run, which found nothing to remove.")

    day, n = datetime.date.today().isoformat(), 1
    while True:
        name = day if n == 1 else "%s-%d" % (day, n)
        branch = "nightprune/" + name
        # Windows limits path lengths, so the folder name is short there.
        checkout = home() / "worktrees" / ("%s-%s" % (slug(repo)[-8:] if WINDOWS else slug(repo), name))
        if not branch_tip(repo, branch) and not checkout.exists() and not report_path(repo, name).exists():
            break
        n += 1
    checkout.parent.mkdir(parents=True, exist_ok=True)
    session = {"repo": str(repo), "checkout": str(checkout), "branch": branch, "base": base, "start": tip, "name": name,
               "config": cfg, "unattended": unattended, "commits": [], "skipped": [], "languages": [],
               "rejected": state["rejected"], "untracked": []}
    state["session"] = session
    save(repo, state)
    try:
        git(repo, *QUIET, "worktree", "add", "-q", "--no-track", "-b", branch, checkout, tip)
        _prepare(repo, session)
    except BaseException:
        abort(repo)
        raise
    save(repo, state)
    return session


def _prepare(repo, session):
    cfg, checkout = session["config"], session["checkout"]
    if git(checkout, "config", "--bool", "core.sparseCheckout", check=False)[1].strip() == "true":
        # Code outside the sparse folders would look as if it did not exist.
        git(checkout, "sparse-checkout", "disable")
        if git(checkout, "ls-files", "-v").startswith("S ") or "\nS " in git(checkout, "ls-files", "-v"):
            raise Stop("This sparse checkout could not be completed, so unused code cannot be told from missing code.")
    copied = checks.copy_ignored(repo, checkout, cfg["copy"], bool(cfg["setup"]))
    if copied:
        log("copied " + ", ".join(copied))
    if cfg["setup"]:
        done = run(cfg["setup"], checkout, cfg["check_timeout"], checks.check_env(checkout))
        if not done.ok:
            raise Stop("The setup command failed:\n" + checks.tail(done.out))
    session["lines_before"] = Tree(checkout).lines()
    found = checks.configured(cfg, checkout, repo)
    log("running %d checks twice on the untouched code" % len(found))
    baseline = checks.run_all(found, checkout, cfg["check_timeout"])
    git(checkout, "checkout", "-q", "--", ".")
    # Again, because a check that fails the second time, for example on its own output, would later blame every change.
    for i, r in enumerate(baseline):
        again = checks.run_check(found[i], checkout, cfg["check_timeout"]) if r["ok"] else r
        if not again["ok"] and r["ok"]:
            baseline[i] = dict(again, note="It passes in a fresh checkout and fails when it runs again.")
    session["baseline"] = baseline
    session["checks"] = [dict(c, tests=r["tests"]) for c, r in zip(found, baseline) if r["ok"]]
    session["failed_gates"] = [c["name"] for c, r in zip(found, baseline) if not r["ok"] and c["kind"] != "lint"]
    session["output_before"] = checks.output_size(checkout)
    git(checkout, "checkout", "-q", "--", ".")
    if gates(session):
        session["languages"] = checks.covered_languages(gates(session), checkout, cfg["keep"], cfg["check_timeout"])
        git(checkout, "checkout", "-q", "--", ".")
    session["untracked"] = sorted(guard.untracked(checkout))
    session["editable"] = bool(session["languages"])


def gates(session):
    """Checks that can judge a change. A linter alone cannot."""
    return [c for c in session["checks"] if c["kind"] != "lint"]


def why_report_only(session):
    if not session["baseline"]:
        return "no checks were found"
    if not gates(session):
        return "no build, type check or test passes on the untouched code"
    return "the checks still pass when the code is broken on purpose"


def _is_notes(value):
    if not isinstance(value, dict) or not isinstance(value.get("message") or "", str):
        return False
    lists = [value.get(k) or [] for k in ("delete", "changes", "skipped")]
    if not all(isinstance(rows, list) for rows in lists):
        return False
    text = lambda item: isinstance(item, dict) and all(isinstance(item.get(k) or "", str) for k in ("path", "name", "why"))
    return all(isinstance(p, str) for p in lists[0]) and all(text(i) for i in lists[1] + lists[2])


def read_ledger(checkout):
    """The round's notes, or a problem to report."""
    path = Path(checkout) / LEDGER
    if not path.is_file() or path.is_symlink():
        return {}, []
    try:
        notes = json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError as e:
        return {}, ["%s is not valid JSON (%s). Write it again." % (LEDGER, e)]
    if not _is_notes(notes):
        return {}, ['%s must be one object: "message" is text, "delete" a list of paths, "changes" and "skipped" lists of objects with the texts "path", "name" and "why".' % LEDGER]
    if WINDOWS:
        notes["delete"] = [p.replace("\\", "/") for p in notes.get("delete") or []]
    return notes, []


def commit(repo, message=None, allow=()):
    """Verify the edits and commit them. Returns {"ok", "problems"}.

    After a rejection the edits and the notes file stay, and files the notes deleted are back."""
    session = open_session(repo)
    if not session["editable"] and "unchecked" not in allow:
        raise Stop("This session only reports, because %s." % why_report_only(session))
    state = load(repo)
    session = state["session"]
    checkout, cfg = session["checkout"], session["config"]
    expected_tip(repo, session)
    git(checkout, "reset", "-q")  # a new file in the index would not look new
    ledger = Path(checkout) / LEDGER
    guard.clean_leftovers(checkout)
    notes, problems = read_ledger(checkout)
    known = {(i.get("path"), i.get("name")) for i in session["skipped"]}
    session["skipped"] += [i for i in notes.get("skipped") or [] if (i.get("path"), i.get("name")) not in known]
    deleted, refused = guard.apply_deletions(checkout, notes.get("delete") or [])
    problems += ["%s: cannot be deleted, because it is not a tracked file of this checkout." % p for p in refused]
    guard.drop_emptied(checkout)

    def reject(problems):
        git(checkout, "reset", "-q")
        if deleted:
            git(checkout, "checkout", "-q", "HEAD", "--", *deleted)
        if notes:
            named = [p for p in notes.get("delete") or [] if any(x.startswith(p + ":") for x in problems)]
            ledger.write_text(json.dumps(dict(notes, delete=[p for p in notes.get("delete") or [] if p not in named]),
                                         indent=2, ensure_ascii=False), encoding="utf-8")
        save(repo, state)
        return {"ok": False, "problems": problems}

    if not guard.changed(checkout) and not problems:
        save(repo, state)
        if ledger.exists():
            ledger.unlink()
        return {"ok": False, "empty": True, "problems": ["Nothing changed."]}
    new_files = guard.untracked(checkout) - set(session["untracked"])
    more, gone, named = guard.review(checkout, session, new_files, Unfinished(repo, session["start"]), allow)
    problems += more
    if problems:
        return reject(problems)

    tree = Tree(checkout)
    git(checkout, "add", "-u")
    if new_files:
        git(checkout, "add", "--", *sorted(new_files))
    added, removed = guard.counts(checkout)
    edits = guard.changed(checkout)
    results = checks.run_all(session["checks"], checkout, cfg["check_timeout"], stop_early=True)
    git(checkout, "checkout", "-q", "--", ".")  # drop whatever the checks wrote to tracked files
    session["untracked"] = sorted(guard.untracked(checkout))
    for check, r in zip(session["checks"], results):
        if r["ok"] and r["tests"] < (min(check["tests"], 1) if "tests" in allow else check["tests"]):
            r.update(ok=False, note="Only %d tests ran; there were %d before." % (r["tests"], check["tests"]))
    failed = [r for r in results if not r["ok"]]
    if failed:
        return reject(["Check `%s` fails after this change. %s\n%s" % (r["name"], r["note"], r["output"]) for r in failed])
    for check, r in zip(session["checks"], results):
        check["tests"] = r["tests"]
    session["output_after"] = checks.output_size(checkout)
    edited = [p for p, s in edits.items() if s != "D"]
    silent, untried = checks.prove(gates(session), checkout, edited, cfg["check_timeout"], cfg["proof_budget"])
    git(checkout, "checkout", "-q", "--", ".")

    message = (message or notes.get("message") or "refactor: remove unused code").strip()
    who = [] if git(checkout, "config", "user.email", check=False)[1].strip() else \
        ["-c", "user.name=nightprune", "-c", "user.email=nightprune@localhost"]
    git(checkout, *QUIET, *who, "commit", "-q", "-m", message)
    if ledger.exists():
        ledger.unlink()
    record = {"commit": git(checkout, "rev-parse", "HEAD").strip(), "message": message, "added": added, "removed": removed,
              "names": gone, "named": named, "unproven": silent, "untried": untried,
              "deleted": {p: guard.mentions(checkout, tree, p)[1] for p, s in edits.items() if s == "D"},
              "changes": notes.get("changes") or []}
    session["commits"].append(record)
    save(repo, state)
    return dict(record, ok=True, problems=[])


def open_edits(session):
    """Files with edits that were never committed."""
    checkout = session["checkout"]
    if not Path(checkout).is_dir():
        return []
    return sorted(set(guard.changed(checkout)) | (guard.untracked(checkout) - set(session["untracked"])))


def revert(repo):
    """Throw away uncommitted edits in the session's worktree."""
    session = open_session(repo)
    checkout = Path(session["checkout"])
    if not checkout.is_dir():
        return
    git(checkout, "reset", "-q", "--hard", "HEAD")
    for path in (guard.untracked(checkout) - set(session["untracked"])) | {LEDGER}:
        if (checkout / path).exists():
            (checkout / path).unlink()


def absorb_untracked(repo):
    """Accept files that tools have written, so that they do not count as the agent's new files."""
    state = load(repo)
    state["session"]["untracked"] = sorted(guard.untracked(state["session"]["checkout"]))
    save(repo, state)
    return state["session"]


def finish(repo, leads=(), notes=()):
    """Close the session, deliver the branch and write the report. Returns (report path, outcome)."""
    session = open_session(repo)
    state = load(repo)
    tip = expected_tip(repo, session)
    checkout, commits, notes = session["checkout"], session["commits"], list(notes)
    lost = open_edits(session)
    if lost:
        notes.append("Edits that were not committed were thrown away: %s." % ", ".join(lost[:10]))
    if commits:
        session["added"], session["removed"] = guard.counts(repo, session["start"] + ".." + tip)
        removed = {}
        for c in commits:
            for path, names in c["names"].items():
                removed[path] = sorted(set(removed.get(path, [])) | set(names))
        state["last"] = {"branch": session["branch"], "tip": tip, "removed": removed, "deleted": [p for c in commits for p in c["deleted"]]}
        state["nothing_at"] = None
    else:
        # After a failed round, or without working checks, the next night should try again.
        state["nothing_at"] = session["start"] if session["editable"] and not notes else None
    state["session"] = None
    save(repo, state)  # first, so that a run cut off below never costs the branch
    drop_worktree(repo, session)
    if commits:
        outcome = _deliver(repo, session, tip, write_report(session, (), "", public=True))
    else:
        git(repo, "branch", "-D", session["branch"], check=False)
        outcome = "Nothing was changed." if session["editable"] else "Report only, because %s." % why_report_only(session)
    return write_report(session, leads, outcome, notes), "\n".join([outcome] + notes)


def _deliver(repo, session, tip, report):
    branch, base, how = session["branch"], session["base"], session["config"]["deliver"]
    review = "Review: git -C \"%s\" diff %s...%s" % (repo, base, branch)
    if how == "pr":
        pushed = run(["git", "push", "-q", "-u", "origin", branch], repo, 300)
        if pushed.ok:
            made = run(["gh", "pr", "create", "--base", base, "--head", branch, "--title",
                        "nightprune: remove %d lines" % (session["removed"] - session["added"]), "--body-file", report], repo, 120)
            if made.ok:
                return "Opened " + made.out.strip().splitlines()[-1]
            return "Ready on %s, which is pushed. No pull request could be opened: %s" % (branch, checks.tail(made.out, 3))
        return "Ready on %s. It could not be pushed: %s\n%s" % (branch, checks.tail(pushed.out, 3), review)
    if how == "merge":
        reason = _merge(repo, session, tip)
        return "Merged into %s." % base if not reason else "Ready on %s. Not merged, because %s.\n%s" % (branch, reason, review)
    return "Ready on %s.\n%s" % (branch, review)


def _merge(repo, session, tip):
    """Fast-forward the base branch, or say why not."""
    base, commits = session["base"], session["commits"]
    unproven = sorted({p for c in commits for p in c["unproven"] + c["untried"]})
    if session["failed_gates"]:
        return "`%s` already failed before the run and could not judge the change" % session["failed_gates"][0]
    if unproven:
        return "no check is known to cover " + ", ".join(unproven[:5])
    if any(c["deleted"] for c in commits):
        return "whole files were deleted, and something outside the project could load them by path"
    named = sorted({n for c in commits for n in c["named"]})
    if named:
        return "other files still contain the removed names " + ", ".join(named[:5])
    if branch_tip(repo, base) != session["start"]:
        return base + " moved on during the run"
    current = git(repo, "symbolic-ref", "--short", "-q", "HEAD", check=False)[1].strip()
    if current == base:
        if git(repo, "status", "--porcelain", "--untracked-files=no").strip():
            return "%s has uncommitted changes" % base
        return "" if git_ok(repo, *QUIET, "merge", "-q", "--ff-only", tip) else "git refused the merge"
    # git refuses this while the branch is checked out in another worktree or in the middle of a rebase.
    try:
        git(repo, "branch", "-f", base, tip)
    except Stop as e:
        return str(e)
    return ""


def report_path(repo, name):
    return home() / "reports" / name[:10] / ("%s%s.md" % (slug(repo), name[10:]))


def _item(i):
    return "- `%s`%s: %s" % (i.get("path", "?"), " `%s`" % i["name"] if i.get("name") else "", i.get("why", ""))


def write_report(session, leads, outcome, notes=(), public=False):
    """The public version is the text of a pull request. It has no check output, which can hold paths and secrets."""
    commits = session["commits"]
    out = ["# nightprune: %s, %s" % (Path(session["repo"]).name, session["name"][:10]), "", outcome, ""]
    for note in notes:
        out += [note, ""]
    if commits:
        net = session["removed"] - session["added"]
        out += ["- Lines: %d fewer (%d removed, %d added) of %d" % (net, session["removed"], session["added"], session["lines_before"])]
        before, after = session.get("output_before"), session.get("output_after")
        if before and after:
            out += ["- Build output: %.1f KB before, %.1f KB after" % (before / 1024, after / 1024)]
        out += ["- Checks that passed after every commit: " + ", ".join(c["name"] for c in session["checks"]), ""]
        named = {n: files for c in commits for n, files in c["named"].items()}
        if named:
            out += ["## Names that other files still contain", "", "Nothing defines them any more. They may mean something else there:", ""]
            out += ["- `%s`: %s" % (n, ", ".join("`%s`" % f for f in files[:5])) for n, files in sorted(named.items())] + [""]
        for key, title in (("unproven", "No check noticed when these files were broken on purpose:"),
                           ("untried", "There was no time to test whether a check covers these files:")):
            paths = sorted({p for c in commits for p in c[key]})
            if paths:
                out += ["## Look at these by hand", "", title, ""] + ["- `%s`" % p for p in paths] + [""]
        deleted = {p: docs for c in commits for p, docs in c["deleted"].items()}
        if deleted:
            out += ["## Deleted files", "", "No code or configuration names them. Check that nothing outside the project loads them by path:", ""]
            out += ["- `%s`%s" % (p, " (mentioned in %s)" % ", ".join(docs[:5]) if docs else "") for p, docs in sorted(deleted.items())] + [""]
        out += ["## Changes", ""]
        for c in commits:
            out += ["### %s %s (-%d +%d)" % (c["commit"][:7], c["message"].splitlines()[0], c["removed"], c["added"]), ""]
            out += [_item(i) for i in c["changes"]] + [""]
    failed = [r for r in session["baseline"] if not r["ok"]]
    if failed:
        out += ["## Checks that already failed before any change", "",
                "They were not used. They ran in a fresh checkout without the files that git ignores. If one of those is missing, name it under `copy` or add a `setup` command in `.nightprune.json`.", ""]
        for r in failed:
            out += ["- `%s` %s" % (r["name"], r["note"])]
            out += ["      " + l for l in checks.tail(r["output"], 5, 600).splitlines()] if not public else []
        out += [""]
    if session["skipped"]:
        out += ["## Left alone", ""] + [_item(i) for i in session["skipped"]] + [""]
    if leads and not commits:
        out += ["## Leads, not verified", ""] + ["- " + l for l in leads[:100]] + [""]
        if len(leads) > 100:
            out += ["%d more leads are not shown." % (len(leads) - 100), ""]
    path = report_path(session["repo"], session["name"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
    return path
