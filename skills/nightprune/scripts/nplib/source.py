"""Reading source trees: languages, path rules, word counts, dead-code candidates and unfinished work."""
import fnmatch
import functools
import posixpath
import re
import subprocess
import time
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath

from .core import NO_WINDOW, Stop, git, git_ok, git_z, home

LANGS = {
    "js": ".js .jsx .ts .tsx .mjs .cjs .mts .cts .vue .svelte .astro",
    "python": ".py",
    "go": ".go",
    "rust": ".rs",
    "swift": ".swift .m .mm",
    "jvm": ".kt .java .scala",
    "dart": ".dart",
    "php": ".php",
    "ruby": ".rb",
    "dotnet": ".cs",
    "c": ".c .cc .cpp .cxx .h .hpp",
}
EXT_LANG = {ext: lang for lang, exts in LANGS.items() for ext in exts.split()}

INSTALLED = {"node_modules", ".venv", "venv"}

# Matched against "/" + path in lower case, so "*/x/*" also covers x at the top level.
TESTS = ["*/test/*", "*/tests/*", "*/__tests__/*", "*/spec/*", "*/e2e/*", "*/androidtest/*", "*test/java/*",
         "*test/kotlin/*", "*/*tests/*.swift", "*/*.tests/*", "*.test.*", "*.spec.*", "*_test.*", "*/test_*.py", "*/tests.py", "*/test.py", "*.test-d.ts",
         "*/conftest.py", "*test.kt", "*test.java", "*tests.swift", "*tests.cs", "*test.cs", "*/__mocks__/*", "*/fixtures/*"]
OUTPUT = ["*/dist/*", "/build/*", "/out/*", "*.min.*"]
BUILT = OUTPUT + ["*/vendor/*", "*/third_party/*", "*/node_modules/*", "*/pods/*"]
PROTECTED = BUILT + ["*migrations/*", "*/migration/*", "*/migrate/*", "*/alembic/*", "*/generated/*", "*/__generated__/*",
                     "*.generated.*", "*.g.dart", "*.freezed.dart", "*.pb.*", "*_pb2*.py", "*/setup.py", "*/package.swift",
                     "*.config.*", "*.conf.*", "*/doc*/conf.py", "*.d.ts", "*/.*", "*/[0-9][0-9][0-9]*"] + \
            ["*_%s.go" % s for s in "linux windows darwin freebsd unix js wasm amd64 arm64 386 arm".split()]
GENERATED = re.compile(r"DO NOT EDIT|should not be edited|@generated|\bauto-?generated", re.I)
LARGE = 1000000
# The message of a commit that takes something back, as git, servers and people write it.
TAKES_BACK = r"(^[-*+ ]*|[]):(] *|this |^[a-z][a-z0-9]*-[0-9]+ +)(revert(s|ed|ing)?|roll(s|ed|ing)? ?back|back(s|ed|ing)? ?out|undo(es|ing)?)([^a-z]|$)"
DOCS = ["*.md", "*.rst", "*/changelog*"]
# Documentation sites run the imports in their pages. A usage example names the package, not a relative path.
DOC_CODE = re.compile(r"^\s*import\b.*['\"]\.{1,2}/.*$", re.M)
# Button.ios.js is loaded through "./Button".
VARIANTS = ["ios", "android", "native", "web", "windows", "macos", "stories"]
# Files that a framework or a tool loads by name, so nothing in the code mentions them.
ENTRY = ["*/index.*", "*/main.*", "*/mod.rs", "*/lib.rs", "*/build.rs", "*/__init__.py", "*/__main__.py",
         "*/manage.py", "*/wsgi.py", "*/asgi.py", "*/settings.py", "*/settings/*", "*/urls.py", "*/admin.py", "*/apps.py",
         "*/page.*", "*/layout.*", "*/route.*", "*/loading.*", "*/error.*", "*/global-error.*", "*/not-found.*",
         "*/template.*", "*/default.*", "*/icon.*", "*/apple-icon.*", "*/manifest.*", "*/middleware.*", "*/proxy.*",
         "*/instrumentation*", "*/sitemap.*", "*/robots.*", "*/opengraph-image.*", "*/twitter-image.*", "*/pages/*",
         "*/routes/*", "*/app/api/*", "*/+*", "*/bin/*", "*/scripts/*", "*/cmd/*", "*/appdelegate.*", "*/scenedelegate.*",
         "*app.swift", "*activity.*", "*application.*", "*/management/commands/*", "*/examples/*", "*/program.cs",
         "*/service-worker.*", "*/sw.*"] + ["*.%s.*" % s for s in VARIANTS]
# Names that a framework looks up in a file.
FRAMEWORK_NAMES = set("""main init setup teardown default constructor urlpatterns metadata viewport revalidate runtime dynamic
    generateStaticParams generateMetadata generateViewport loader action config middleware proxy handler GET POST PUT PATCH DELETE
    HEAD OPTIONS app application componentDidMount componentDidUpdate componentWillUnmount connectedCallback
    disconnectedCallback attributeChangedCallback render""".split())
# Names that almost every program has, so sharing one says nothing about which code uses which.
COMMON_NAMES = set("""main build body createState initState dispose toString hashCode equals onCreate onCreateView onDestroy viewDidLoad
    viewWillAppear componentDidMount componentDidUpdate componentWillUnmount""".split())
# Methods that a Python framework finds by their prefix: form validators, visitors, request handlers.
FRAMEWORK_METHOD = re.compile(r"^\s+(?:async\s+)?def\s+(?:clean|validate|visit|depart|do|handle)_")
KEYWORDS = {"return", "if", "for", "while", "switch", "catch", "function", "with", "else", "new", "throw", "case", "sizeof",
            "defined", "do", "try", "in", "of", "is", "as", "class", "func", "fn"}

WORD = re.compile(r"[^\W\d][\w$]*")
# Looks like a name from code, not like a word from a sentence: snake_case, camelCase, CONSTANT, name2.
CODE_WORD = re.compile(r"_|\d|[a-z][A-Z]|^[A-Z]{3,}$")
JS_MEMBER = r"^\s+(?:(?:public|private|protected|static|async|readonly|override|abstract|accessor|get|set)\s+|\*\s*)*#?([A-Za-z_$][\w$]*)"
JS_IMPORT = re.compile(r"\b(?:import|export|const|let|var)\s+([^;'\"=()]*?)\s*(?:\bfrom\s*|=\s*(?:await\s+)?(?:require|import)\s*\(\s*)['\"]([^'\"\n]+)['\"]")
PY_IMPORT = re.compile(r"^\s*from\s+(\S+)\s+import\s+(\([^)]*\)|[^\n]*)", re.M)
PATH_IMPORT = re.compile(r"^\s*(?:pub\s+)?(?:use|import)\s+(?:static\s+)?([\w.:\\]+)\s*;?\s*$", re.M)
JS_OPEN = re.compile(JS_MEMBER + r"\s*(?:<[^()]*>)?\(\s*$")  # the parameters are on the next lines
NAME_PART = re.compile(r"[\w-]+")  # what file names are made of, between dots, slashes and brackets
DOLLAR_WORD = re.compile(r"\$[^\W\d][\w$]*")
DEFINITION = {
    "js": r"\b(?:function\s*\*?|class|const|let|var|interface|type|enum)\s+([A-Za-z_$][\w$]*)"
          r"|" + JS_MEMBER + r"\s*(?:<[^()]*>)?\((?!.*\bfunction\b).*\)\s*(?::[^=;]+?)?\{"  # total(): number {
          r"|" + JS_MEMBER + r"\s*(?::[^=]+)?=\s*(?:async\s+)?(?:function\b|\([^()]*\)\s*(?::[^=]+)?=>|[\w$]+\s*=>)",  # total = () => {
    "python": r"^\s*(?:async\s+)?(?:def|class)\s+(\w+)|^([A-Za-z_]\w*)\s*(?::[^=]+)?=[^=]",
    "go": r"^\s*(?:func\s+(?:\([^)]*\)\s*)?|type\s+|var\s+|const\s+)(\w+)",
    "rust": r"\b(?:const\s+(?:unsafe\s+)?fn|fn|struct|enum|trait|const|static|type)\s+(\w+)|\bmacro_rules!\s+(\w+)",
    "swift": r"\b(?:class\s+func|class\s+var|func|class|struct|enum|protocol|typealias|let|var)\s+(\w+)",
    "jvm": r"\bfun\s+(?:<[^>]*>\s*)?(?:[\w<>?, ]+\.)?(\w+)\s*\(|\b(?:class|object|interface|val|var|enum(?!\s+class))\s+(\w+)"
           r"|^\s*(?:public|private|protected|static|final)[\w<>\[\], ?]*\s(\w+)\s*[(=;]",
    "dart": r"\b(?:class|enum|mixin|extension|typedef)\s+(\w+)|^\s*(?:static\s+|final\s+|const\s+|late\s+)*[A-Z_a-z][\w<>?, ]*\s(\w+)\s*(?:\(|=[^=])",
    "php": r"\b(?:function|class|trait|interface|const)\s+&?(\w+)",
    "ruby": r"^\s*(?:def\s+(?:self\.)?|class\s+|module\s+)(\w+)",
    "dotnet": r"\b(?:class|struct|interface|enum|record)\s+(\w+)|^\s*(?:public|private|protected|internal|static)[\w<>\[\], ?]*\s(\w+)\s*[({=;]",
    "c": r"^\s*#define\s+(\w+)|^(?:static\s+)?[\w*]+[\w\s*]*\s\*?(\w+)\s*\(",
}
DEFINITION = {k: re.compile(v) for k, v in DEFINITION.items()}
COMMENT = re.compile(r"^\s*(?://|/\*(?!.*\*/\s*\S)|\*(?:\s|/|$))")
MEMBER_LANGS = {"swift", "jvm", "dart", "dotnet"}  # class members are indented once there
VARIABLE = re.compile(r"^\s*(?:(?:export|public|private|internal|protected|static|late)\s+)*(?:const|let|var|val|final)\b")
STATEMENT = re.compile(r"^\s*(?:return|await|throw|else|new|case|yield|if|for|while|switch|assert|import|package|using|from)\b")
CALLED_BY_NAME = re.compile(r"@\w+|\boverride\b|#\[|\bexport\s+default\b|\b(?:AppConfig|Migration|BaseCommand|ModelAdmin|TestCase)\s*\)")
# Being listed as an export is not a use. `export {...} from` is one: that file has to change as well.
EXPORT_LIST = re.compile(r"\bmodule\.exports\s*=\s*\{[^{}]*\}|\bexport\s*(?:type\s*)?\{[^{}]*\}(?!\s*from)"
                         r"|^__all__\s*=\s*[\[(][^\])]*[\])]|\bexports\.\w+\s*=\s*\w+\s*(?:;|$)", re.M)


def words(text):
    """Word counts. `$name` counts both as `$name` and as `name`, because some languages interpolate that way."""
    found = Counter(WORD.findall(text))
    found.update(DOLLAR_WORD.findall(text))
    return found


def matches(path, patterns):
    probe = "/" + path.lower()
    return any(fnmatch.fnmatchcase(probe, p) for p in patterns)


def language(path):
    return EXT_LANG.get(PurePosixPath(path).suffix.lower())


def is_test(path):
    return matches(path, TESTS)


def is_kept(path, keep):
    """User patterns: a path, a folder, or a glob with * and ?. Brackets are literal, as in app/[slug]."""
    for k in keep:
        k = (k[2:] if k.startswith("./") else k).strip("/").replace("[", "[[]")
        if k and (fnmatch.fnmatchcase(path, k) or fnmatch.fnmatchcase(path, k + "/*")):
            return True
    return False


def generated(text):
    return bool(GENERATED.search("\n".join(text[:3000].splitlines()[:10])))


def defined_on(line, lang):
    """The name that a line defines, or None."""
    if lang not in ("python", "ruby"):
        line = "" if COMMENT.match(line) else line.split(" // ")[0]
    m = None if STATEMENT.match(line) else DEFINITION[lang].search(line)
    name = next((g for g in m.groups() if g), None) if m else None
    return None if name in KEYWORDS else name


def place(path):
    """The path under which other files load a file: without its extension, and the folder for an index file."""
    p = PurePosixPath(path)
    stem = p.stem if language(path) else p.name
    stem = stem.rpartition(".")[0] if stem.rpartition(".")[2] in VARIANTS else stem
    return p.parent if stem in ("index", "__init__", "mod") else p.parent / stem


def loads(name, module, user, path):
    """Can `user`, which imports `name` from `module`, load the file `path`? Where the search for a module starts is not known."""
    target, python = place(path), language(user) == "python"
    if module.startswith("."):
        if python:
            above = len(module) - len(module.lstrip("."))
            module = "../" * (above - 1) + "./" + module[above:].replace(".", "/")
        return place(posixpath.normpath((PurePosixPath(user).parent / module).as_posix())) == target
    if language(user) == "js":
        parts = list(place(re.sub(r"^\W+", "", module)).parts)  # without the sign of an alias, as in "@/lib/calc"
    else:
        parts = [p for p in re.split(r"[.:\\]+", module) if p]
        if parts[-1:] == [name] and not python:  # import static shop.Prices.total
            parts.pop()
    return bool(parts) and target.parts[-len(parts):] == tuple(parts)


def passes_on(name, text, lang):
    """Can others perhaps still import `name` from a file with this text, which no longer defines it?"""
    if re.search(r"\bexport\s*\*|\bimport\s+\*(?!\s*as\b)|\buse\b[^;\n]*\*|\bmodule\.exports\b|\bexport\b[^;\n]*\bdefault\b", text):
        return True
    return name in text and re.search(r"%s(?<![\w$])%s(?![\w$])" % (r"\bexports?\b[^;]*" if lang == "js" else "", re.escape(name)), text) is not None


def renamed_import(name, text):
    """Does `text` import something for the whole file under the new name `name`, as in `import { other as name }`?"""
    # Not indented, because an import inside a function counts only there. A statement goes on after a line end only inside brackets or after a backslash.
    statement = r"^(?:import|from[ \t]+[\w.]+[ \t]+import)\b(?:[^;'\"=\n{(#/]|\\\r?\n)*(?:[{(][^;'\"=})#/]{0,5000}?)?\bas\s+%s(?![\w$])"
    return re.search(statement % re.escape(name), text, re.M) is not None


def definitions(text, lang, local=False):
    """Names that `text` defines for other code: functions, types, members and top-level values, and on request local variables.

    Returns {name: what it is defined in, or None at the top level}."""
    names, lines, owner, depth = {}, text.splitlines() if lang else [], None, 0
    for number, line in enumerate(lines):
        name = defined_on(line, lang) or (lang == "js" and _opened_on(lines, number))
        wide = line.expandtabs(4)
        indent = len(wide) - len(wide.lstrip())
        if owner and line.strip() and indent <= depth and not re.match(r"\s*[)}\]]", line):
            owner = None
        if name and not name.startswith("__") and name != "constructor":
            inner = indent > 8 or (indent > 4 and VARIABLE.match(line)) if lang in MEMBER_LANGS else indent and VARIABLE.match(line)
            if local or not inner:
                names.setdefault(name, set()).add(owner)
            if not owner:
                owner, depth = name, indent
    return names


def _opened_on(lines, number):
    """The method whose parameters start on the next line. A call looks the same until its closing bracket."""
    m = JS_OPEN.match(lines[number])
    if not m or m.group(1) in KEYWORDS:
        return None
    indent = re.match(r"\s*", lines[number]).group(0)
    end = next((l for l in lines[number + 1:number + 40] if l.startswith(indent + ")")), "")
    return m.group(1) if re.search(r"^\s*\)\s*(?::.*)?\{\s*$", end) else None


def imported_from(name, text):
    """The modules from which `text` imports `name`."""
    n = re.compile(r"(?<![\w$])%s(?![\w$])" % re.escape(name))
    found = [m.group(2) for m in JS_IMPORT.finditer(text) if n.search(m.group(1))]
    found += [m.group(1) for m in PY_IMPORT.finditer(text) if n.search(m.group(2))]
    return found + [m.group(1) for m in PATH_IMPORT.finditer(text) if re.split(r"[.:\\]+", m.group(1))[-1] == name]


def is_used(name, text, path):
    """Does `text` call, import or render `name` from the file `path`? A plain mention can mean something else."""
    modules = imported_from(name, text)
    if modules:  # a package can have the same name, as in `from urllib import parse`
        parts = {p.lower() for p in re.split(r"[^\w]+", path)}
        return any(m.startswith((".", "@/", "~")) or parts & {p.lower() for p in re.split(r"[^\w]+", m) if p} for m in modules)
    n = re.escape(name)
    pattern = r"(?<![\w.$])%s\s*\(|<%s\b" % (n, n)
    if CODE_WORD.search(name):
        pattern += r"|\.%s\s*\(" % n
    return re.search(pattern, text, re.M) is not None


def file_pattern(path):
    """(parts to look up, stem, function that tells whether a text refers to the file `path`)."""
    p, lang = PurePosixPath(path), language(path)
    stem = p.parent.name if p.stem in ("index", "__init__", "mod") and p.parent.name else p.stem
    if lang == "js" and stem.rpartition(".")[2] in VARIANTS:
        stem = stem.rpartition(".")[0]
    name = re.escape(stem)
    if lang == "go":
        pattern = r"(?<![\w-])%s\.go\b" % name  # Go imports packages, never files
    elif lang == "dart" or lang == "js" and p.suffix != ".vue":
        # Imported by path: a slash or quote before it, or its extension after it. A CSS class or a word in prose is neither.
        pattern = r"[/'\"`]%s(?=['\"`./?#\s)]|$)|(?<![\w-])%s(?:\.\w+)?\.(?:[cm]?[jt]sx?|svelte|astro|dart)\b" \
                  r"|\b(?:node|nodemon|tsx|ts-node|bun|deno|pm2)(?:\s+(?:run|start|watch|-\S+))*\s+%s(?![\w.-])" % (name, name, name)
    else:
        pattern = r"(?<![\w-])%s(?![\w-])" % name
    pattern = re.compile(pattern)

    def refers(text):
        """Only looks at lines that contain the name, because the pattern alone is slow on large files."""
        at = text.find(stem)
        while at >= 0:
            end = text.find("\n", at)
            end = len(text) if end < 0 else end
            if pattern.search(text[text.rfind("\n", 0, at) + 1:end]):
                return True
            at = text.find(stem, end)
        return False
    return NAME_PART.findall(stem), stem, refers


def text_of(full):
    """A text file's content. None for other files, for data above 1 MB and for huge or minified code."""
    if full.is_symlink() or not full.is_file() or full.stat().st_size > (20 if language(full.name) else 1) * LARGE:
        return None
    raw = full.read_bytes()
    if b"\0" in raw[:4096] or len(raw) > LARGE and len(raw) > 5000 * raw.count(b"\n"):
        return None
    return raw.decode("utf-8", "replace")


class Tree:
    """Every tracked text file of a checkout, with word counts and an index for names of files."""

    def __init__(self, checkout):
        self.root = Path(checkout)
        self.texts = {}
        for path in git_z(checkout, "ls-files", "-z"):
            try:
                text = None if path == ".nightprune.json" else text_of(self.root / path)
            except OSError:
                continue
            if text is not None:
                self.texts[path] = text
        self.words = {p: words(t) for p, t in self.texts.items()}
        self.total = Counter()
        self.where = defaultdict(set)
        for path, counts in self.words.items():
            self.total.update(counts)
            for part in set(NAME_PART.findall(self.texts[path])):
                self.where[part].add(path)

    def code(self, path):
        """The part of a file that a program reads. In documentation these are only imports of project files."""
        return "\n".join(DOC_CODE.findall(self.texts[path])) if matches(path, DOCS) else self.texts[path]

    def sources(self):
        return [p for p in self.texts if language(p)]

    def editable(self, keep=()):
        return [p for p in self.sources() if not is_test(p) and not matches(p, PROTECTED) and not is_kept(p, keep)
                and not generated(self.texts[p])]

    def lines(self):
        return sum(self.texts[p].count("\n") for p in self.sources())

    def candidates(self, keep=()):
        """Names defined once and used nowhere, then files that nothing names. Leads, not proof."""
        names, files = [], []
        in_code, listed = Counter(), Counter()
        for path, counts in self.words.items():
            if not is_test(path) and not matches(path, BUILT):
                in_code.update(words(self.code(path)) if matches(path, DOCS) else counts)
                if language(path) in ("js", "python"):
                    for block in EXPORT_LIST.findall(self.texts[path]):
                        listed.update(words(block))
        for path in self.editable(keep):
            if len(self.texts[path]) > LARGE:  # mostly generated, and its thousands of names would crowd out the others
                continue
            lang, previous = language(path), ""
            for number, line in enumerate(self.texts[path].splitlines(), 1):
                name = defined_on(line, lang)
                skip = (not name or len(name) < 3 or name.startswith("__") or name in keep or name in FRAMEWORK_NAMES
                        or CALLED_BY_NAME.search(line) or CALLED_BY_NAME.match(previous.strip())
                        or (lang == "python" and FRAMEWORK_METHOD.match(line))
                        or (matches(path, ["*/settings.py", "*/settings/*"]) and name.isupper()))
                if not skip and in_code[name] - min(listed[name], in_code[name] - 1) <= 1:
                    # The file itself is no lead yet, so its own docs and tests may still mention the name.
                    elsewhere = self.total[name] > in_code[name]
                    names.append({"path": path, "line": number, "name": name,
                                  "why": "only tests or documentation name it" if elsewhere else "named nowhere else"})
                if line.strip():
                    previous = line
            if lang != "go" and not matches(path, ENTRY) and not self.mentions_of_file(path)[0]:
                files.append({"path": path, "line": 0, "name": None, "why": "no other file names this file"})
        return names + files

    def mentions_of_file(self, path):
        """Files that seem to refer to the file `path`, as (code and configuration, documentation)."""
        tokens, _, refers = file_pattern(path)
        possible = set.intersection(*[self.where.get(t, set()) for t in tokens]) if tokens else set()
        found = [p for p in sorted(possible) if p != path and refers(self.texts[p])]
        code = [p for p in found if refers(self.code(p))]
        return code, [p for p in found if p not in code]


def still_defined(repo, ref, removed):
    """Of {path: [names]}, the ones that the commit `ref` still defines in the same file, as "path: name"."""
    left = set()
    for path, names in removed.items():
        code, text = git(repo, "show", "%s:%s" % (ref, path), check=False)
        if code == 0:
            left |= {"%s: %s" % (path, n) for n in set(names) & set(definitions(text, language(path)))}
    return sorted(left)


def worktrees(repo):
    """Every checkout of this repository that is on disk now, except nightprune's own."""
    own = (home() / "worktrees").resolve()
    found = [Path(l[9:]) for l in git(repo, "worktree", "list", "--porcelain").splitlines() if l.startswith("worktree ")]
    return [p for p in found if p.is_dir() and own not in p.resolve().parents]


def new_files(checkout):
    """Files git does not track, without installed packages, which not every project ignores."""
    skip = [":(exclude,glob)**/%s/**" % d for d in sorted(INSTALLED)]
    return git_z(checkout, "ls-files", "-z", "--others", "--exclude-standard", "--", ".", *skip)


def patch_ids(repo, command, *args):
    """{id: commit} of what `git diff` or `git log -p` changes. The ids do not depend on line numbers."""
    base = ["git", "-C", str(repo), "-c", "log.follow=false"]
    # One process feeds the other, because the history of a large generated file does not fit into memory.
    diff = subprocess.Popen(base + [command, "--no-ext-diff", "--no-color", "--full-index"] + list(args), stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
    ids = subprocess.run(base + ["patch-id", "--stable"], stdin=diff.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
    diff.stdout.close()
    if diff.wait() or ids.returncode:
        raise Stop("git %s failed while looking for merged branches." % command)
    return dict(l.split()[:2] for l in ids.stdout.decode("ascii", "replace").splitlines())


@functools.lru_cache(maxsize=None)
def squashed(repo, base, fork, tip):
    """Is the whole change from `fork` to `tip` one commit of `base`, and still in effect there? All three are commit ids."""
    files = git_z(repo, "diff", "--name-only", "--no-renames", "-z", fork, tip)
    if not files:
        return True
    later = patch_ids(repo, "log", "-p", "--full-diff", "--no-merges", "--format=commit %H", "%s..%s" % (fork, base), "--", ":(literal)" + files[0])
    whole = [later.get(i) for i in patch_ids(repo, "diff", fork, tip)]
    return bool(whole) and None not in whole and not set(patch_ids(repo, "diff", tip, fork)) & set(later)


class Unfinished:
    """Work that is not on the base branch yet: edits, new files, stashes and recent branches, in every worktree.

    Code can look dead on the base branch and already be in use there. A branch that was squash-merged is done.
    What was taken back lately can return, whatever way it had been merged."""

    def __init__(self, repo, base, days=30):
        self.repo, self.base = repo, git(repo, "rev-parse", "--verify", base + "^{commit}").strip()
        self.texts, self.owner, self.parts = [], {}, set()
        for place in worktrees(repo):
            code, head = git(place, "rev-parse", "--verify", "-q", "HEAD", check=False)
            if code != 0:
                continue
            where = "" if place.resolve() == Path(repo).resolve() else " in " + str(place)
            self._ahead(head.strip(), "the checked-out commit" + where)
            self._diff(git(place, "diff", "HEAD", "--no-ext-diff", "--no-color"), "uncommitted changes" + where)
            for path in new_files(place):
                self._file(place / path, path, "new file " + path + where)
        for entry in git(repo, "stash", "list", "--format=%gd", check=False)[1].split()[:20]:
            self._diff(git(repo, "stash", "show", "-p", "--no-color", entry, check=False)[1], entry)
            # `stash -u` keeps new files in a third parent, which `stash show` leaves out.
            self._diff(git(repo, "show", "--format=", "--no-ext-diff", "--no-color", entry + "^3", check=False)[1], entry)
        for commit in git(repo, "log", "-i", "-E", "--grep=" + TAKES_BACK, "--since=%d.days" % days, "--format=%H", self.base).split():
            code, diff = git(repo, "diff", "--no-ext-diff", "--no-color", commit, commit + "^", "--", check=False)
            self._diff(diff if code == 0 else "", "what %s took back" % commit[:10])
        refs = git(repo, "for-each-ref", "--format=%(committerdate:unix) %(refname)", "refs/heads", "refs/remotes", "refs/nightprune")
        for line in refs.splitlines():
            stamp, name = line.split(" ", 1)
            if name.startswith("refs/nightprune/"):  # fetched at the start of a session, which can still have started from an older commit
                self._ahead(name, "newer commits of %s on origin" % name.split("/", 2)[2])
            elif float(stamp or 0) > time.time() - days * 86400 and not re.search(r"/HEAD$|^refs/(?:heads|remotes/[^/]+)/nightprune/", name):
                self._ahead(name, "branch " + name.split("/", 2)[2])

    def _ahead(self, ref, label):
        code, tip = git(self.repo, "rev-parse", "--verify", "-q", ref + "^{commit}", check=False)
        tip = tip.strip()  # a branch can have the name of a folder, a commit id cannot
        fork = git(self.repo, "merge-base", self.base, tip, check=False)[1].strip() if code == 0 else ""
        if fork and fork != tip and not squashed(self.repo, self.base, fork, tip):
            self._diff(git(self.repo, "diff", "--no-ext-diff", "--no-color", fork, tip), label)

    def _diff(self, diff, label):
        path, added = "", defaultdict(list)
        for line in diff.splitlines():
            if line.startswith("+++ "):
                path = line[4:].strip('"')[2:]
            elif line.startswith("+"):
                added[path].append(line[1:])
        for path, lines in added.items():
            self._text(path, "\n".join(lines), label)

    def _file(self, full, path, label):
        try:
            text = text_of(full)
        except FileNotFoundError:
            return
        except OSError as e:
            raise Stop("%s cannot be read, so nobody knows what it still uses: %s" % (full, e.strerror))
        if text is not None:
            self._text(path, text, label)

    def _text(self, path, text, label):
        if matches(path, DOCS):  # prose shares ordinary words with code
            text = "\n".join(DOC_CODE.findall(text))
        self.texts.append((label, text))
        self.parts.update(NAME_PART.findall(text))
        for word in words(text):
            self.owner.setdefault(word, label)

    def uses_name(self, name):
        return self.owner.get(name)

    def names_file(self, path):
        tokens, _, refers = file_pattern(path)
        if tokens and self.parts.issuperset(tokens):
            for label, text in self.texts:
                if refers(text):
                    return label
        return None
