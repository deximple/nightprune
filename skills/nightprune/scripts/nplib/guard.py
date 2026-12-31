"""Rules that a round of edits must meet before the checks run. No judgement calls here."""
from collections import Counter
from pathlib import Path, PurePosixPath

from .core import git, git_z
from .source import (CODE_WORD, COMMON_NAMES, DOCS, PROTECTED, Tree, definitions, file_pattern, generated, is_kept, is_test, is_used, language,
                     matches, new_files, words)

LEDGER = ".nightprune-round.json"
CANARY = "<<<<<<< nightprune canary ((( {{{ \"\n"


def changed(checkout):
    """{path: status} against HEAD for tracked files; status is M, D or T."""
    parts = git_z(checkout, "diff", "HEAD", "--name-status", "--no-renames", "-z")
    return dict(zip(parts[1::2], parts[0::2]))


def untracked(checkout):
    return set(new_files(checkout)) - {LEDGER}


def counts(checkout, against="HEAD"):
    added = removed = 0
    for line in git(checkout, "diff", against, "--numstat", "--no-renames").splitlines():
        a, r, _ = line.split("\t", 2)
        added += int(a) if a.isdigit() else 0
        removed += int(r) if r.isdigit() else 0
    return added, removed


def before(checkout, path):
    return git(checkout, "show", "HEAD:" + path, check=False)[1]


def mentions(checkout, tree, path):
    """Files that name a deleted file, as (code and configuration, documentation)."""
    code, docs = map(set, tree.mentions_of_file(path))
    # Files too large for the tree still count. git grep has no size limit.
    for hit in git(checkout, "grep", "--no-color", "-lIwF", "-e", file_pattern(path)[1], check=False)[1].splitlines():
        if hit not in tree.texts and hit not in (path, ".nightprune.json"):
            (docs if matches(hit, DOCS) else code).add(hit)
    return sorted(code), sorted(docs)


def leftovers(tree, names):
    """{name: files} for removed names that other code still contains although nothing defines them any more."""
    code = Counter()
    for path in tree.texts:
        code.update({w: 1 for w in tree.words[path] if w in names})
    found = {}
    for name in names:
        files = [p for p in sorted(tree.texts) if name in tree.words[p] and name in words(tree.code(p))] if code[name] else []
        if files and not any(name in definitions(tree.texts[p], language(p), local=True) for p in files):
            found[name] = files
    return found


def review(checkout, session, created, unfinished, allow=()):
    """Return (problems, {path: names it no longer defines}, {such a name: files that still contain it})."""
    cfg, problems = session["config"], []
    edits = changed(checkout)
    tree = Tree(checkout)
    for path in sorted(created):
        if "new-files" not in allow:
            problems.append("%s: new files are not allowed; keep the code in existing files." % path)
    gone, defined, lost, vanished, size = {}, {}, set(), set(), 0
    in_code = {w for p in tree.texts for w in (words(tree.code(p)) if matches(p, DOCS) else tree.words[p])}
    for path, status in sorted(edits.items()):
        old, new = before(checkout, path), tree.texts.get(path, "")
        size += len("".join(new.split())) - len("".join(old.split()))  # so that a new layout alone does not count
        if is_kept(path, cfg["keep"]):
            problems.append('%s: listed under "keep" in .nightprune.json.' % path)
        elif is_test(path):
            if "tests" not in allow:
                problems.append("%s: tests stay as they are, because they judge this change." % path)
        elif matches(path, PROTECTED) or generated(old):
            problems.append("%s: generated, vendored, migration or configuration file." % path)
        elif language(path) not in session["languages"] and "unchecked" not in allow:
            problems.append("%s: no check notices when this kind of file breaks." % path)
        elif status == "T":
            problems.append("%s: file type changed." % path)
        if status == "D":
            users, _ = mentions(checkout, tree, path)
            if users:
                problems.append("%s: deleted, but its name still appears in %s." % (path, ", ".join(users[:5])))
            if unfinished.names_file(path):
                problems.append("%s: deleted, but unfinished work names it (%s)." % (path, unfinished.names_file(path)))
            if path in session["rejected"]:  # a file that defines no names
                problems.append("%s: was deleted before and the user turned that down." % path)
        owners, kept = definitions(old, language(path)), definitions(new, language(path))
        names = set(owners) - set(kept)
        if names:
            gone[path] = sorted(names)
        # When a whole class goes, its own name tells whether something uses it. Its members have names like `run` and `close`.
        defined.update({n: path for n in names if None in owners[n] or not owners[n] <= names})
        # Object keys, fields and enum cases have no definition pattern. They count when no file has them any more.
        vanished |= set(words(old)) - set(words(new))
        lost |= {w for w in set(words(old)) - set(words(new)) if w not in in_code and CODE_WORD.search(w) and not w.startswith("__")}
    added, removed = counts(checkout)
    if edits and (added > removed or (added == removed and size >= 0)):
        problems.append("The change adds %d lines and removes %d. It has to shrink the code." % (added, removed))
    total_added, total_removed = counts(checkout, session["start"])
    total_files = len(git_z(checkout, "diff", session["start"], "--name-only", "--no-renames", "-z"))
    if "size" not in allow:
        if total_files > cfg["max_files"]:
            problems.append("%d files changed in this session; the limit is %d. Undo the least certain ones." % (total_files, cfg["max_files"]))
        if total_added + total_removed > cfg["max_lines"]:
            problems.append("%d lines changed in this session; the limit is %d. Undo the least certain ones." % (total_added + total_removed, cfg["max_lines"]))
    named = leftovers(tree, defined)
    lost -= {n for names in gone.values() for n in names}
    for name in sorted(set(defined) | lost | (vanished & set(cfg["keep"]))):
        if name not in COMMON_NAMES and unfinished.uses_name(name):
            problems.append("`%s` is used by unfinished work (%s). Put it back." % (name, unfinished.uses_name(name)))
        elif name in cfg["keep"]:
            problems.append('`%s` is listed under "keep" in .nightprune.json. Put it back.' % name)
        elif "%s: %s" % (defined.get(name), name) in session["rejected"]:
            problems.append("`%s` was removed before and the user turned that down. Put it back." % name)
        elif name in named:
            users = [p for p in named[name] if is_used(name, tree.code(p), defined[name])]
            if users:
                problems.append("`%s` is still used in %s. Put it back, or remove that use as well." % (name, ", ".join(users[:5])))
    return problems, gone, named


def clean_leftovers(checkout):
    """Remove canary lines that an interrupted check left in tracked files."""
    for path in git(checkout, "grep", "--no-color", "-lF", "-e", CANARY.strip(), check=False)[1].splitlines():
        full = Path(checkout) / path
        raw = full.read_bytes()
        full.write_bytes(raw.replace(CANARY.encode("utf-8"), b"", 1))


def drop_emptied(checkout):
    """A file that a round emptied counts as deleted, so that the rules for deleted files apply."""
    for path, status in changed(checkout).items():
        full = Path(checkout) / path
        if status == "M" and full.name != "__init__.py" and full.is_file() and not full.is_symlink() and not full.read_bytes().strip():
            full.unlink()


def apply_deletions(checkout, paths):
    """Delete the files a round asked for. Only tracked files inside the checkout qualify."""
    root = Path(checkout).resolve()
    tracked = set(git_z(checkout, "ls-files", "-z"))
    done, refused = [], []
    for path in paths:
        full = root / path
        inside = root in full.parent.resolve().parents or full.parent.resolve() == root
        if path in tracked and inside and ".." not in PurePosixPath(path).parts:
            if full.exists() or full.is_symlink():
                full.unlink()
                done.append(path)
        else:
            refused.append(path)
    return done, refused
