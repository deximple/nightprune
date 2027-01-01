"""A pruning session: one branch in its own worktree, verified commits, one report."""
import datetime
import json
import os
from pathlib import Path

from . import checks, guard
from .core import (WINDOWS, Stop, common_dir, default_branch, git, git_ok, git_z, home, log, project_config, read_json,
                   remove_tree, run, slug, state_path, whole_repo, write_json)
from .guard import LEDGER
from .source import Tree, Unfinished, matches, still_defined

# Hooks and signing can wait for input that never comes at night. The session runs the project's checks itself.
QUIET = ["-c", "core.hooksPath=" + os.devnull, "-c", "commit.gpgsign=false"]

# When one of these differs, the packages that are installed in the user's checkout can be the wrong ones.
DEPENDENCIES = ["*/package.json", "*.lock", "*.lockb", "*-lock.*", "*/requirements*.txt", "*/pyproject.toml",
                "*/setup.py", "*/setup.cfg", "*/environment.y*ml", "*/composer.json", "*/gemfile"]


def load(repo):
    return read_json(state_path(repo), {"session": None, "last": None, "rejected": {}, "accepted": [], "nothing_at": None})


def save(repo, state):
    write_json(state_path(repo), state)


def open_session(repo):
    session = load(repo)["session"]
    if not session:
        raise Stop("No open session for %s. Run `start` first." % repo)
    if "editable" not in session:
        raise Stop("The last `start` for %s was cut off. Run `abort`, then `start` again." % repo)
    return session


def _within(repo, old, new):
    return git_ok(repo, "merge-base", "--is-ancestor", old, new)


def base_ref(repo, cfg):
    """(base branch, where to start). Teams merge on the server, so the local branch is often behind it."""
    base = default_branch(repo, cfg)
    fetched, tracked = "refs/nightprune/" + base, "refs/remotes/origin/" + base
    server = cfg["deliver"] != "merge" and git_ok(repo, "remote", "get-url", "origin")
    for old in git(repo, "for-each-ref", "--format=%(refname)", "refs/nightprune").splitlines():
        if not server or old != fetched:  # from a time with other settings, so nothing renews it
            git(repo, "update-ref", "-d", old, check=False)
    if not server:
        return base, base
    # Into a ref of its own, because moving origin/BASE would weaken the user's `git push --force-with-lease`.
    # Without a terminal and with a time limit, so that a question for a password or a dead line cannot stop the run.
    patient = ["-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=60"]
    reached = run(["git", "-C", repo] + patient + ["fetch", "-q", "--no-tags", "--refmap=", "origin", "+refs/heads/%s:%s" % (base, fetched)],
                  repo, 900, dict(os.environ, GIT_TERMINAL_PROMPT="0")).ok
    if not reached:
        log("could not fetch %s from origin, so the last known state counts" % base)
    known = [r for r in (fetched, tracked) if git_ok(repo, "rev-parse", "--verify", "-q", r + "^{commit}")]
    if not known:
        return base, base
    newest = tracked if not reached and known[-1] == tracked and (len(known) == 1 or _within(repo, fetched, tracked)) else known[0]
    if cfg["deliver"] == "pr":
        return base, newest
    if not _within(repo, base, newest):  # the user has commits that are not on the server
        return base, base
    if not cfg["setup"] and any(matches(p, DEPENDENCIES) for p in git_z(repo, "diff", "--name-only", "--no-renames", "-z", base, newest, "--")):
        log("starting from the local %s, because the packages installed here do not fit the newer one. A `setup` command would install them." % base)
        return base, base
    return base, newest


def branch_tip(repo, branch):
    code, out = git(repo, "rev-parse", "--verify", "-q", "refs/heads/" + branch, check=False)
    return out.strip() if code == 0 else None


def _has(repo, commit, removed, deleted):
    """Which of these names and files the commit still has, or has again."""
    return set(still_defined(repo, commit, removed)) | {p for p in deleted if git_ok(repo, "cat-file", "-e", "%s:%s" % (commit, p))}


def _keys(removed, deleted=()):
    return {"%s: %s" % (p, n) for p, names in removed.items() for n in names} | set(deleted)


def _fork(repo, one, other):
    return git(repo, "merge-base", one, other, check=False)[1].strip()


def _moved(repo, now, tip, removed):
    """Names that are gone from their file only because the whole file has a new path."""
    fork, still = _fork(repo, now, tip), set()
    parts = git_z(repo, "diff", "--name-status", "-M", "--diff-filter=R", "-z", fork, now) if fork else []
    for old, new in zip(parts[1::3], parts[2::3]):
        if old in removed and still_defined(repo, now, {new: removed[old]}):
            still |= _keys({old: removed[old]})
    return still


def _never_there(repo, now, tip, removed, deleted, base):
    """What the branch has from the server and `now` has not, because the user is behind. That it is missing says nothing."""
    fork, known = _fork(repo, now, tip), set()
    for server in ("refs/nightprune/" + base, "refs/remotes/origin/" + base):
        shared = _fork(repo, server, tip)
        known |= _has(repo, shared, removed, deleted) if shared and not _within(repo, shared, fork) else set()
    return known - _has(repo, fork, removed, deleted) if known and fork else known


def settle_previous(repo, state, cfg, base, ref):
    """Learn from `ref`, where the next branch would start, what the user did with the last one. Returns a message while it still waits for review."""
    now = git(repo, "rev-parse", ref + "^{commit}").strip()
    accepted = state.setdefault("accepted", [])
    for old in accepted:
        paths = [":(literal)" + p for p in list(old["removed"]) + old["deleted"]]
        # Whoever puts something back after a later night turns it down as well.
        if _within(repo, old["at"], now) and not git_ok(repo, "diff", "--quiet", "--no-ext-diff", old["at"], now, "--", *paths):
            state["rejected"].update(dict.fromkeys(_has(repo, now, old["removed"], old["deleted"]), old["branch"]))
    last = state["last"]
    if not last:
        return None
    removed, deleted = last["removed"], last.get("deleted", [])
    branch = branch_tip(repo, last["branch"])
    # The branch's own tip counts, so that dropping a commit before merging works.
    tip = branch or last["tip"]
    merged = git_ok(repo, "cat-file", "-e", tip + "^{commit}") and (_within(repo, tip, now) or _contains(repo, now, tip))
    left = _has(repo, now, removed, deleted)
    if not merged:
        left |= _moved(repo, now, tip, removed) | _never_there(repo, now, tip, removed, deleted, base)
    if branch:
        waits, closed = not merged and bool(left or not _keys(removed, deleted)), False
        if waits and cfg["deliver"] == "pr":
            seen = run(["gh", "pr", "view", last["branch"], "--json", "state", "--jq", ".state"], repo, 60)
            closed = seen.ok and seen.out.strip() in ("CLOSED", "MERGED")
        if waits and not closed:
            return "%s waits for your review. Merge it, or delete the branch to turn it down." % last["branch"]
        git(repo, "branch", "-d", last["branch"], check=False)
    state["rejected"].update(dict.fromkeys(sorted(left), last["branch"]))
    names = {p: [n for n in names if "%s: %s" % (p, n) not in left] for p, names in removed.items()}
    accepted.append({"branch": last["branch"], "at": now, "removed": {p: n for p, n in names.items() if n}, "deleted": [p for p in deleted if p not in left]})
    state["accepted"] = [old for old in accepted if old["removed"] or old["deleted"]][-200:]
    state["last"] = None
    return None


def _contains(repo, ref, tip):
    """Is the whole change of `tip` in `ref`, for example after a squash merge? Then its reverse applies there."""
    code, fork = git(repo, "merge-base", ref, tip, check=False)
    patch = git(repo, "diff", "--binary", "--no-ext-diff", "--no-color", fork.strip(), tip) if code == 0 else ""
    if not patch:  # it only takes back what a commit that is not in `ref` has added
        return False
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
    waiting = settle_previous(repo, state, cfg, base, ref)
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
               "rejected": dict(state["rejected"]), "untracked": []}
    for old in state["accepted"]:
        if not _within(repo, old["at"], tip):  # removed in a commit that this one lacks, so do not remove it a second time
            session["rejected"].update(dict.fromkeys(_has(repo, tip, old["removed"], old["deleted"]), old["branch"]))
    state["session"] = session
    save(repo, state)
    try:
        git(repo, *QUIET, "worktree", "add", "-q", "--no-track", "-b", branch, checkout, tip)
        if ref != base:  # a teammate can have protected something that is not pulled yet, or changed the checks along with the code
            newer, own, fork = project_config(checkout), ".nightprune.json", _fork(repo, base, tip)
            if git_ok(repo, "cat-file", "-e", "%s:%s" % (fork, own)) and git_ok(repo, "diff", "--quiet", fork, "--", own):
                cfg.update({k: newer[k] for k in ("checks", "setup", "copy")})
            cfg["keep"] = list(dict.fromkeys(cfg["keep"] + newer["keep"]))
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
    baseline, written = checks.baseline(found, checkout, cfg["check_timeout"])
    session["baseline"], session["rewritten"] = baseline, sorted(written)
    session["checks"] = [dict(c, tests=r["tests"], unsteady=not r["ok"]) for c, r in zip(found, baseline) if r["ok"] or r.get("unsteady")]
    session["failed_gates"] = [c["name"] for c, r in zip(found, baseline) if not r["ok"] and c["kind"] != "lint"]
    session["output_before"] = checks.output_size(checkout)
    git(checkout, "checkout", "-q", "--", ".")
    if gates(session):
        session["languages"] = checks.covered_languages(gates(session), checkout, cfg["keep"], cfg["check_timeout"])
        git(checkout, "checkout", "-q", "--", ".")
    session["untracked"] = sorted(guard.untracked(checkout))
    session["editable"] = bool(session["languages"])


def gates(session):
    """Checks whose pass says that a change is good. A linter alone cannot say that, and neither can an unsteady test."""
    return [c for c in session["checks"] if c["kind"] != "lint" and not c.get("unsteady")]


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


def commit(repo, message=None, allow=(), again=False):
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
    edited = [p for p, s in edits.items() if s != "D"]
    for path in edited:  # newer than anything a failed check has left, so that make does not take that for finished
        if not (Path(checkout) / path).is_symlink():
            os.utime(str(Path(checkout) / path))
    git(checkout, "update-index", "-q", "--refresh", check=False)  # some git commands look only at the time
    results = checks.judge(session["checks"], checkout, cfg["check_timeout"])
    # `lint --fix` can repair an edit on disk. Then the tests pass for code that is not what gets committed.
    fixed = checks.rewritten(checkout) & set(edited) - set(session.get("rewritten") or [])
    fixed = {p: (Path(checkout) / p).read_bytes() for p in fixed if (Path(checkout) / p).is_file()}
    git(checkout, "checkout", "-q", "--", ".")  # drop whatever the checks wrote to tracked files
    session["untracked"] = sorted(guard.untracked(checkout))
    for check, r in zip(session["checks"], results):
        if r["ok"] and r["tests"] < (min(check["tests"], 1) if "tests" in allow else check["tests"]):
            r.update(ok=False, note="Only %d tests ran; there were %d before." % (r["tests"], check["tests"]))
    failed = [r for r in results if not r["ok"]]
    if failed:
        shaky = {c["name"] for c in session["checks"] if c.get("unsteady")}
        return reject(["Check `%s` fails after this change. %s%s\n%s" % (
            r["name"], r["note"], "It also failed in one of three runs before any change, so the change may be innocent." if r["name"] in shaky else "",
            r["output"]) for r in failed])
    if fixed:
        for path, raw in fixed.items():
            (Path(checkout) / path).write_bytes(raw)
        told = ["%s: a check rewrote this file while it ran. Its version is in place now." % p for p in sorted(fixed)]
        rejected = reject(told)
        if again:
            return rejected
        done = commit(repo, message, allow, again=True)  # with that version, so that the checks see what gets committed
        return done if done["ok"] else dict(done, problems=done["problems"] + told)
    for check, r in zip(session["checks"], results):
        check["tests"] = r["tests"]
    session["output_after"] = checks.output_size(checkout)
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
    review = "Review: git -C \"%s\" diff %s...%s" % (repo, session["start"][:10], branch)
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
        out += ["- Checks that passed after every commit: " + ", ".join(
            c["name"] + (" (unsteady: before any change, it failed in one of three runs)" if c.get("unsteady") else "") for c in session["checks"]), ""]
        named = {n: files for c in commits for n, files in c["named"].items()}
        if named:
            out += ["## Names that other files still contain", "", "They may mean something else there:", ""]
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
    for title, text, failed in (
            ("Checks that already failed before any change",
             "They were not used. They ran in a fresh checkout without the files that git ignores. If one of those is missing, name it under `copy` or add a `setup` command in `.nightprune.json`.",
             [r for r in session["baseline"] if not r["ok"] and not r.get("unsteady")]),
            ("Unsteady checks", "They could turn a change down, but not show that one is good.", [r for r in session["baseline"] if r.get("unsteady") and not commits])):
        if failed:
            out += ["## " + title, "", text, ""]
        for r in failed:
            out += ["- `%s` %s" % (r["name"], r["note"])]
            out += ["      " + l for l in checks.tail(r["output"], 15, 1500).splitlines()] if not public else []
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
