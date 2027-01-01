"""Rules that a round of edits must meet before the checks run. No judgement calls here."""
import os
import re
from pathlib import Path, PurePosixPath

from .core import git, git_z
from .source import (CODE_WORD, COMMON_NAMES, DOCS, LARGE, OUTPUT, PROTECTED, Tree, definitions, file_pattern, generated, imported_from, is_kept,
                     is_test, is_used, language, loads, matches, new_files, passes_on, renamed_import, words)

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


def bundle(tree, path):
    """Can the file be a copy of the sources, made by a tool?"""
    return matches(path, OUTPUT) or len(tree.texts[path]) > LARGE


def leftovers(tree, names, old):
    """Removed names that other code still contains, as ({name: files} when nothing defines the name any more,
    {name: files} when another file does, but these seem to import it from the one that lost it).

    `names` has the file that lost each name, `old` what these files contained before."""
    having, defining = {n: [] for n in names}, {n: set() for n in names}
    for path in sorted(tree.texts):
        here = [n for n in names if n in tree.words[path]]
        code = words(tree.code(path)) if here and matches(path, DOCS) else tree.words[path]
        own = definitions(tree.texts[path], language(path), local=True) if here else ()
        for name in here:
            if name in code:
                having[name].append(path)
                defining[name] |= {path} if name in own else set()
    lacking, unsure = {}, {}
    for name, files in having.items():
        path, text = names[name], tree.texts.get(names[name], "")
        others = defining[name] - {path}
        # A bundle that defines the name does not define it for the others, except for those that import it from there.
        bundles = {p for p in others if bundle(tree, p)}
        if others == bundles:
            # What is left in the file itself is a local variable of that name, or an import that replaces its own copy.
            unindented = re.sub(r"^[ \t]+", "", text, flags=re.M) if path.endswith((".vue", ".svelte", ".astro")) else text
            member = re.search(r"\b(?:this|self|cls)\??(?:\.|->)%s(?![\w$])" % re.escape(name), text)
            if not member and (path in defining[name] or renamed_import(name, unindented) and not renamed_import(name, old[path])):
                files = [p for p in files if p != path]
            rest = [p for p in files if p not in bundles and not (bundles and _takes(name, tree, p, bundles, {path}))]
            if rest:
                lacking[name] = rest
        elif not passes_on(name, text, language(path)):
            users = [p for p in files if p != path and not bundle(tree, p) and _takes(name, tree, p, {path}, others)]
            if users:
                unsure[name] = users
    return lacking, unsure


def _takes(name, tree, user, sources, others):
    """Does `user` import `name` from one of `sources`? When the import fits one of `others` as well, the nearer file counts."""
    def best(paths, module):
        near = [len(os.path.commonprefix([PurePosixPath(p).parts, PurePosixPath(user).parts])) for p in paths if loads(name, module, user, p)]
        return max(near + [-1])
    return any(best(sources, m) > -1 and best(sources, m) >= best(others, m) for m in imported_from(name, tree.code(user)))


def review(checkout, session, created, unfinished, allow=()):
    """Return (problems, {path: names it no longer defines}, {such a name: files that still contain it})."""
    cfg, problems = session["config"], []
    edits = changed(checkout)
    tree = Tree(checkout)
    for path in sorted(created):
        if "new-files" not in allow:
            problems.append("%s: new files are not allowed; keep the code in existing files." % path)
    gone, defined, lost, vanished, size, was = {}, {}, set(), set(), 0, {}
    in_code = {w for p in tree.texts if not bundle(tree, p) for w in (words(tree.code(p)) if matches(p, DOCS) else tree.words[p])}
    for path, status in sorted(edits.items()):
        old, new = before(checkout, path), tree.texts.get(path, "")
        was[path] = old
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
        if status == "M" and path not in tree.texts:
            problems.append("%s: cannot be read as text or is too large to judge, so it stays as it is." % path)
            continue
        if status == "D":
            users, _ = mentions(checkout, tree, path)
            if users:
                problems.append("%s: deleted, but its name still appears in %s." % (path, ", ".join(users[:5])))
            if unfinished.names_file(path):
                problems.append("%s: deleted, but unfinished work names it (%s)." % (path, unfinished.names_file(path)))
            if path in session["rejected"]:  # a file that defines no names
                problems.append("%s: was deleted before, and the user turned that down or merged it elsewhere." % path)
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
    named, unsure = leftovers(tree, defined, was)
    lost -= {n for names in gone.values() for n in names}
    for name in sorted(set(defined) | lost | (vanished & set(cfg["keep"]))):
        if name not in COMMON_NAMES and unfinished.uses_name(name):
            problems.append("`%s` is used by unfinished work (%s). Put it back." % (name, unfinished.uses_name(name)))
        elif name in cfg["keep"]:
            problems.append('`%s` is listed under "keep" in .nightprune.json. Put it back.' % name)
        elif "%s: %s" % (defined.get(name), name) in session["rejected"]:
            problems.append("`%s` was removed before, and the user turned that down or merged it elsewhere. Put it back." % name)
        elif name in named:
            users = [p for p in named[name] if is_used(name, tree.code(p), defined[name])]
            if users:
                problems.append("`%s` is still used in %s. Put it back, or remove that use as well." % (name, ", ".join(users[:5])))
    return problems, gone, dict(unsure, **named)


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
