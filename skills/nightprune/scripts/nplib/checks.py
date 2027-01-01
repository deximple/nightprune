"""Find a project's own checks, run them, and prove that they notice broken code."""
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path, PurePosixPath

from .core import WINDOWS, git, git_z, log, long_path, run
from .guard import CANARY
from .source import ENTRY, INSTALLED, Tree, is_test, language, matches

SKIP_DIRS = ["*/node_modules/*", "*/examples/*", "*/example/*", "*/fixtures/*", "*/templates/*", "*/vendor/*",
             "*/test/*", "*/tests/*", "*/third_party/*"]
VENVS = {".venv", "venv"}
DEP_DIRS = INSTALLED | { "vendor", ".dart_tool", "Pods", "local.properties", ".yarn", ".pnp.cjs"}
PYTHON_MANIFESTS = {"pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "pytest.ini", "manage.py"}
# How runners report the number of tests. Cargo prints one line per crate, so lines add up; Dart rewrites one counter.
SUMMED = [r"(\d+) passed", r"(\d+) passing", r"^\S*\s*pass (\d+)$", r"^Ran (\d+) tests?", r"^OK \((\d+) tests?", r"Tests run: (\d+)"]
COUNTER = r"^\d+:\d+ \+(\d+)"


def tail(text, lines=60, chars=6000):
    return "\n".join(text.strip().splitlines()[-lines:])[-chars:]


def read(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def tests_run(text):
    """How many tests a check reports, or 0."""
    totals = [sum(int(n) for n in re.findall(p, text, re.M)) for p in SUMMED]
    progress = [int(n) for n in re.findall(COUNTER, text, re.M)]
    return max(totals + [max(progress or [0]), len(re.findall(r"^ok\s+\S+", text, re.M))])


def check_env(checkout, cwd="."):
    env = dict(os.environ, CI="1", PYTHONDONTWRITEBYTECODE="1", NO_COLOR="1", NEXT_TELEMETRY_DISABLED="1")
    env.pop("NoDefaultCurrentDirectoryInExePath", None)
    root = Path(checkout)
    # An editable install points at the original checkout, so put this checkout first.
    places = []
    for base in [root / cwd, root] + [p.parent for name in ("pyproject.toml", "setup.py") for p in list(root.glob("*/" + name)) + list(root.glob("*/*/" + name))]:
        src = base / "src"
        places += [base] if base in (root / cwd, root) else []
        places += [src] if src.is_dir() and not (src / "__init__.py").exists() else []
    paths = list(dict.fromkeys(str(p.resolve()) for p in places))
    env["PYTHONPATH"] = os.pathsep.join(paths + [p for p in [env.get("PYTHONPATH")] if p])
    return env


def _check(name, cmd, cwd, kind):
    return {"name": name if cwd == "." else "%s: %s" % (cwd, name), "cmd": cmd, "cwd": cwd, "kind": kind}


def _node(root, folder):
    try:
        scripts = json.loads(read(root / folder / "package.json")).get("scripts") or {}
    except (ValueError, AttributeError):
        return []
    pm = "npm"
    for lock, name in (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("bun.lock", "bun"), ("bun.lockb", "bun")):
        if (root / folder / lock).exists() or (root / lock).exists():
            pm = name
            break
    found = []
    for kind, names in (("types", ("typecheck", "type-check", "types", "tsc", "check-types", "check:types")),
                        ("lint", ("lint",)), ("lint", ("check",)),
                        ("test", ("test",)), ("build", ("build",))):
        for name in names:
            body = scripts.get(name)
            if isinstance(body, str) and "no test specified" not in body and not re.search(r"--watch(?:All)?(?![\w-]*[= ]false)\b", body):
                found.append(_check(name, [pm, "run", name], folder, kind))
                break
        else:
            if kind == "types" and (root / folder / "tsconfig.json").exists():
                exe = "tsc.cmd" if WINDOWS else "tsc"
                tsc = [b / "node_modules/.bin" / exe for b in (root / folder, root) if (b / "node_modules/.bin" / exe).exists()]
                if tsc:
                    found.append(_check("tsc", [str(tsc[0]), "--noEmit"], folder, "types"))
    return found


def _workspace_globs(root):
    """Package folders that the root's own scripts are responsible for."""
    globs = re.findall(r"^\s*-\s*['\"]?([^'\"\n#]+?)['\"]?\s*$", read(root / "pnpm-workspace.yaml"), re.M)
    try:
        listed = json.loads(read(root / "package.json") or "{}").get("workspaces") or []
        globs += listed.get("packages") or [] if isinstance(listed, dict) else listed
    except (ValueError, AttributeError):
        pass
    return [g.strip("./") for g in globs if isinstance(g, str) and not g.startswith("!")]


def python_command(root, folder=".", source=None):
    for base in (Path(root) / folder, Path(root)):
        for venv in sorted(VENVS):
            exe = base / venv / ("Scripts/python.exe" if WINDOWS else "bin/python")
            if exe.exists():
                return [str(exe)]
    if (Path(root) / folder / "poetry.lock").exists() and shutil.which("poetry"):
        # Poetry names its environments after the project's path, so ask in the original checkout.
        found = run(["poetry", "env", "info", "--executable"], Path(source or root) / folder, 60)
        exe = found.out.strip().splitlines()[-1:] or [""]
        if found.ok and Path(exe[0]).exists():
            return exe
    # Windows has a "python3" that only opens the Store, so try each one.
    for name in ("python", "python3") if WINDOWS else ("python3", "python"):
        if shutil.which(name) and run([name, "-c", ""], Path.home(), 30).ok:
            return [shutil.which(name)]
    return [sys.executable]


def _python(root, folder, files, source, nested):
    """`nested` are the folders below that are Python projects of their own."""
    where = root / folder
    tests = [f for f in files if f.endswith(".py") and is_test(f) and (folder == "." or f.startswith(folder + "/"))]
    if not tests:
        return []
    py, env = python_command(root, folder, source), check_env(root, folder)
    has = lambda module: run(py + ["-c", "import " + module], where, 60, env).ok
    config = "".join(read(where / n) for n in ("pyproject.toml", "setup.cfg", "mypy.ini", ".mypy.ini", "tox.ini", "pytest.ini"))
    found = []
    if "mypy" in config and has("mypy"):
        found.append(_check("mypy", py + ["-m", "mypy", "."], folder, "types"))
    django = (where / "manage.py").exists()
    if has("pytest") and not (django and "pytest" not in config):
        return found + [_check("pytest", py + ["-m", "pytest", "-q", "-p", "no:cacheprovider"], folder, "test")]
    if django:
        return found + [_check("django", py + ["manage.py", "test"], folder, "test")]
    own = [t for t in tests if not t.startswith(tuple(n + "/" for n in nested))]
    if any("unittest" in read(root / t) for t in own):
        return found + _unittest(root, folder, own, py)
    return found


def _unittest(root, folder, tests, py):
    """Discovery only enters packages, so test folders without __init__.py each need their own start."""
    base = PurePosixPath(folder)
    folders = {PurePosixPath(t).parent for t in tests if PurePosixPath(t).name.startswith("test")}

    def package(d, top):
        return d == top or ((root / d / "__init__.py").exists() and package(d.parent, top))
    found = [_check("unittest", py + ["-m", "unittest", "discover"], folder, "test")] if any(package(d, base) for d in folders) else []
    loose = sorted(d for d in folders if not package(d, base))
    starts = [d for d in loose if not any(o in d.parents and package(d, o) for o in loose)]
    for d in starts:
        rel = d.relative_to(base).as_posix() if folder != "." else d.as_posix()
        found.append(_check("unittest" if len(starts) == 1 and not found else "unittest " + rel, py + ["-m", "unittest", "discover", "-s", rel], folder, "test"))
    return found


def _wrapper(root, folder, name, windows_name):
    """A build wrapper script. Started through sh, because its execute bit is often missing."""
    path = root / folder / (windows_name if WINDOWS else name)
    return ([str(path)] if WINDOWS else ["sh", str(path)]) if path.exists() else None


def _make_targets(root):
    text = next((read(root / n) for n in ("Makefile", "makefile", "GNUmakefile") if (root / n).is_file()), "")
    names = set(re.findall(r"^([A-Za-z][\w-]*)\s*:(?!=)", text, re.M))
    return [_check("make " + n, ["make", n], ".", "test") for n in ("check", "test") if n in names][:1]


def detect(checkout, source=None):
    """The project's own checks, read from its manifests. Nothing is executed except import probes."""
    root = Path(checkout)
    files = git_z(root, "ls-files", "-z")
    folders = {}
    for f in files:
        p = PurePosixPath(f)
        if len(p.parts) <= 4 and not matches(f, SKIP_DIRS):
            folders.setdefault(p.parent.as_posix(), set()).add(p.name)
    found, workspace, root_covers, python_everywhere = [], [], set(), False
    for folder in sorted(folders, key=lambda d: (d != ".", d.count("/"), d)):
        names = folders[folder]
        if "package.json" in names:
            got = _node(root, folder)
            if folder == ".":
                workspace, root_covers = _workspace_globs(root), {c["kind"] for c in got}
            elif any(PurePosixPath(folder).match(g) for g in workspace):
                got = [c for c in got if c["kind"] not in root_covers]
            found += got
        if names & PYTHON_MANIFESTS and not python_everywhere:
            nested = [d for d in folders if d != "." and d != folder and folders[d] & PYTHON_MANIFESTS and (folder == "." or d.startswith(folder + "/"))]
            got = _python(root, folder, files, source, nested)
            found += got
            # pytest in the root collects every folder below, unless it is told where to look.
            python_everywhere = folder == "." and any(c["name"] == "pytest" for c in got) and \
                "testpaths" not in "".join(read(root / n) for n in ("pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini"))
        if "go.mod" in names:
            found += [_check("go vet", ["go", "vet", "./..."], folder, "types"), _check("go test", ["go", "test", "./..."], folder, "test")]
        if "Cargo.toml" in names and not any(c["cmd"][0] == "cargo" for c in found):
            found += [_check("cargo check", ["cargo", "check", "--all-targets"], folder, "types"), _check("cargo test", ["cargo", "test"], folder, "test")]
        if "Package.swift" in names:
            found += [_check("swift build", ["swift", "build"], folder, "build"), _check("swift test", ["swift", "test"], folder, "test")]
        gradle = "gradlew" in names and _wrapper(root, folder, "gradlew", "gradlew.bat")
        if gradle:
            android = any(f.endswith("AndroidManifest.xml") for f in files)
            for task, kind in (("assembleDebug", "build"), ("testDebugUnitTest", "test")) if android else (("check", "test"),):
                found.append(_check("gradle " + task, gradle + ["--console=plain", task], folder, kind))
        if "pubspec.yaml" in names:
            flutter = "sdk: flutter" in read(root / folder / "pubspec.yaml")
            tool = "flutter" if flutter else "dart"
            quiet = ["--no-fatal-infos", "--no-fatal-warnings"] if flutter else ["--no-fatal-warnings"]
            found.append(_check(tool + " analyze", [tool, "analyze"] + quiet, folder, "types"))
            if any(f.endswith("_test.dart") for f in files):
                found.append(_check(tool + " test", [tool, "test"], folder, "test"))
        if "pom.xml" in names and folder == ".":
            found.append(_check("mvn test", (_wrapper(root, folder, "mvnw", "mvnw.cmd") or ["mvn"]) + ["-q", "-B", "test"], folder, "test"))
        if any(n.endswith((".sln", ".slnx")) for n in names):
            found.append(_check("dotnet test", ["dotnet", "test"], folder, "test"))
        if "composer.json" in names and '"test"' in read(root / folder / "composer.json"):
            found.append(_check("composer test", ["composer", "test"], folder, "test"))
        if "Gemfile" in names:
            if (root / folder / "spec").is_dir():
                found.append(_check("rspec", ["bundle", "exec", "rspec"], folder, "test"))
            elif "Rakefile" in names and (root / folder / "test").is_dir():
                found.append(_check("rake test", ["bundle", "exec", "rake", "test"], folder, "test"))
    return found or _make_targets(root)


def configured(cfg, checkout, source=None):
    if cfg["checks"] is None:
        return detect(checkout, source)
    listed = [{"cmd": c} if isinstance(c, str) else c for c in cfg["checks"]]
    return [{"name": c.get("name") or (c["cmd"] if isinstance(c["cmd"], str) else " ".join(c["cmd"])), "cmd": c["cmd"],
             "cwd": c.get("cwd", "."), "kind": c.get("kind", "test")} for c in listed]


def run_check(check, checkout, timeout):
    result = run(check["cmd"], Path(checkout) / check["cwd"], timeout, check_env(checkout, check["cwd"]))
    note = ""
    if result.timed_out:
        note = "timed out after %ds" % timeout
    elif result.missing:
        note = "%s was not found on PATH" % check["cmd"][0]
    return {"name": check["name"], "ok": result.ok, "secs": round(result.secs, 1), "note": note, "tests": tests_run(result.out),
            "output": "" if result.ok else tail(result.out)}


def run_all(checks, checkout, timeout):
    return [run_check(check, checkout, timeout) for check in checks]


def judge(checks, checkout, timeout):
    """Run the checks on a change until a steady one fails. An unsteady one that fails gets a second chance after the others."""
    results = []
    for check in checks:
        results.append(run_check(check, checkout, timeout))
        if not results[-1]["ok"] and not check.get("unsteady"):
            return results
    for i, check in enumerate(checks):
        if not results[i]["ok"]:
            results[i] = run_check(check, checkout, timeout)
    return results


def rewritten(checkout):
    """Tracked files that the checks have changed since the last `git add` or checkout."""
    return set(git_z(checkout, "diff", "--name-only", "--no-renames", "-z"))


def baseline(checks, checkout, timeout):
    """Run the checks twice on the untouched code, and a third time if the two runs differ. Returns (results, files they rewrite).

    A check that fails in one of three runs is unsteady. It can still turn a change down, but its word proves nothing."""
    results = run_all(checks, checkout, timeout)
    written = rewritten(checkout)
    git(checkout, "checkout", "-q", "--", ".")
    # Again, because a check that fails the second time, for example on its own output, would later blame every change.
    # The ones that passed go first, so that they pass without help from a check that is not reliable.
    order = [i for i, r in sorted(enumerate(results), key=lambda r: not r[1]["ok"]) if r["ok"] or not r["note"]]  # not if it hung or its program is missing
    second = {i: run_check(checks[i], checkout, timeout) for i in order}
    git(checkout, "checkout", "-q", "--", ".")  # so that a check does not pass only because a later one has written a tracked file
    for i, first in enumerate(results):
        if i not in second or first["ok"] == second[i]["ok"]:
            continue
        third = run_check(checks[i], checkout, timeout)
        if third["ok"]:
            results[i] = dict(third, ok=False, unsteady=True, note="It failed in one of three runs.",
                              output=(second[i] if first["ok"] else first)["output"])
        elif first["ok"]:
            results[i] = dict(third, note="It passes in a fresh checkout and fails when it runs again.")
    return results, written


def broken(raw, path):
    """The file's content with a line that no language accepts."""
    canary = CANARY.encode("utf-8")
    if path.endswith(".php"):  # text before the opening tag would only be printed
        return re.sub(rb"<\?php\s", lambda m: m.group(0) + b"\n" + canary, raw, count=1)
    return canary + raw


def notices(checks, checkout, paths, timeout):
    """Break `paths` on purpose and report whether any check fails. Always restores the files."""
    saved = {}
    try:
        for path in paths:
            full = Path(checkout) / path
            saved[full] = full.read_bytes()
            full.write_bytes(broken(saved[full], path))
        # The check of the folder that holds the file is the likeliest to notice, so it goes first.
        near = sorted(checks, key=lambda c: c["cwd"] == "." or not paths[0].startswith(c["cwd"] + "/"))
        return any(not run_check(c, checkout, timeout)["ok"] for c in near)
    finally:
        for full, raw in saved.items():
            full.write_bytes(raw)


def covered_languages(checks, checkout, keep, timeout, most=50):
    """Languages in which the checks notice broken code. Only these may be edited."""
    tree = Tree(checkout)
    groups = {}
    for path in tree.editable(keep):
        groups.setdefault(language(path), []).append(path)
    covered = []
    for lang, paths in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        # Scripts and entry files last: checks often do not load them.
        ranked = sorted(paths, key=lambda p: (matches(p, ENTRY), -len(tree.mentions_of_file(p)[0]), -len(tree.texts[p])))
        caught = notices(checks, checkout, ranked[:most], timeout)
        log("checks %s broken %s code" % ("notice" if caught else "do NOT notice", lang))
        if caught:
            covered.append(lang)
    return covered


def prove(checks, checkout, paths, timeout, budget):
    """Break the changed files one at a time. Returns (files no check notices, files the time did not suffice for)."""
    deadline, silent = time.time() + budget, []
    for i, path in enumerate(paths):
        if time.time() >= deadline:
            return silent, paths[i:]
        if not notices(checks, checkout, [path], timeout):
            silent.append(path)
    return silent, []


def _copy_windows(src, dst, source, checkout):
    """Copy a folder and recreate its junctions. pnpm and workspaces link packages with them."""
    import _winapi
    os.makedirs(long_path(dst), exist_ok=True)
    for entry in os.scandir(long_path(src)):
        target = Path(dst) / entry.name
        tag = getattr(entry.stat(follow_symlinks=False), "st_reparse_tag", 0)
        if tag:
            link = os.readlink(entry.path)
            link = link[4:] if link.startswith("\\\\?\\") else link
            link = os.path.normpath(os.path.join(str(src), link))
            inside = os.path.normcase(link).startswith(os.path.normcase(str(source)) + os.sep)
            link = str(checkout) + link[len(str(source)):] if inside else link
            if entry.is_dir():
                _winapi.CreateJunction(link, str(target))
            else:
                shutil.copy2(entry.path, long_path(target))
        elif entry.is_dir(follow_symlinks=False):
            _copy_windows(Path(src) / entry.name, target, source, checkout)
        else:
            shutil.copy2(entry.path, long_path(target))


def copy_ignored(source, checkout, extra, setup=False):
    """Give a fresh worktree the installed dependencies git does not track, copy-on-write where possible."""
    ignored = git_z(source, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory")
    # Not every project ignores its virtual environment.
    untracked = git_z(source, "ls-files", "-z", "--others", "--exclude-standard", "--directory")
    wanted = [p.rstrip("/") for paths, names in ((ignored, DEP_DIRS), (untracked, INSTALLED)) for p in paths if PurePosixPath(p.rstrip("/")).name in names]
    if setup and WINDOWS:
        # Launchers in a copied environment still point at the original one, so a setup command would change that.
        wanted = [p for p in wanted if PurePosixPath(p).name not in VENVS]
    copied = []
    for rel in wanted + [e.strip("/") for e in extra]:
        src, dst = Path(source) / rel, Path(checkout) / rel
        if rel in copied or not src.exists() or dst.exists() or ".." in PurePosixPath(rel).parts:
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_file():
            shutil.copy2(str(src), str(dst))
        elif WINDOWS:
            _copy_windows(src, dst, Path(source), Path(checkout))
        else:
            clone = ["cp", "-cR"] if sys.platform == "darwin" else ["cp", "-a", "--reflink=auto"]
            if not run(clone + [src, dst], source).ok:
                if dst.is_dir():
                    shutil.rmtree(str(dst))
                shutil.copytree(str(src), str(dst), symlinks=True)
        if dst.name in VENVS:
            _own_scripts(src, dst)
        copied.append(rel)
    return copied


def _own_scripts(src, dst):
    """Scripts such as pip name their environment by its full path. Without this, the copy would change the original."""
    for script in (dst / "bin").glob("*"):
        if script.is_file() and not script.is_symlink():
            raw = script.read_bytes()
            if b"\0" not in raw[:4096] and str(src).encode("utf-8") in raw:
                script.write_bytes(raw.replace(str(src).encode("utf-8"), str(dst).encode("utf-8")))


def output_size(checkout):
    """Bytes in build output folders next to a package.json, to show whether the shipped bundle shrank."""
    root, total = Path(checkout), 0
    ignored = git_z(root, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory")
    for rel in ignored:
        folder = root / rel.rstrip("/")
        if folder.name in {"dist", "build", "out", ".output"} and (folder.parent / "package.json").exists():
            total += sum(f.stat().st_size for f in folder.rglob("*") if f.is_file() and not f.is_symlink())
    return total
