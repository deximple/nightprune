"""End-to-end tests on throwaway repositories. A fake agent stands in for the coding agent."""
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/nightprune/scripts"))
from nplib import agents, checks, core, guard, leads, nightly, schedule, session, source  # noqa: E402

CALC = '''
def add(a, b):
    return a + b


def never_called(a):
    return a * 2


def other_dead(a):
    return a * 3
'''
TEST = '''
import unittest
from calc import add


class AddTest(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(1, 2), 3)

    def test_zero(self):
        self.assertEqual(add(0, 0), 0)
'''


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        env = mock.patch.dict(os.environ, {"NIGHTPRUNE_HOME": str(self.tmp / "home"), "GIT_CONFIG_GLOBAL": os.devnull,
                                           "GIT_CONFIG_NOSYSTEM": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.repo = self.tmp / "app"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        self.write("requirements.txt", "")
        self.write("calc.py", CALC)
        self.write("tests/test_calc.py", TEST)
        self.commit("first")

    def write(self, path, text, root=None):
        full = (root or self.repo) / path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(text.encode("utf-8"))

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.com"] + list(args),
                              check=True, stdout=subprocess.PIPE).stdout.decode("utf-8").strip()

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def configure(self, **values):
        self.write(".nightprune.json", json.dumps(values))
        self.commit("configure")

    def start(self, **kw):
        s = session.start(self.repo, **kw)
        self.tree = Path(s["checkout"])
        return s

    def cut(self, *names, path="calc.py"):
        """Remove top-level functions from the worktree's copy."""
        full = self.tree / path
        blocks = full.read_text(encoding="utf-8").strip().split("\n\n\n")
        full.write_bytes(("\n\n\n".join(b for b in blocks if not any("def %s(" % n in b for n in names)) + "\n").encode("utf-8"))


class SessionTest(Case):
    def test_a_large_source_file_counts_like_any_other(self):
        rows = "ROWS = [\n%s]\n" % "".join("    'street_%d',\n" % i for i in range(60000))
        self.assertGreater(len(rows), 1000000)
        self.write("rows.py", rows + "\n\ndef first_row():\n    return ROWS[0]\n\n\ndef row_count():\n    return never_called(1)\n")
        self.commit("rows")
        self.start()
        self.cut("first_row", path="rows.py")
        self.assertEqual(session.commit(self.repo)["problems"], [])
        self.cut("never_called")
        self.assertIn("`never_called` is still used in rows.py", session.commit(self.repo)["problems"][0])

    def test_a_file_too_large_to_read_stays(self):
        self.write("bundle.py", "x = '%s'\ny = 1\n" % ("a" * 1100000))
        self.commit("bundle")
        self.start()
        self.write("bundle.py", "x = '%s'\n" % ("a" * 1100000), self.tree)
        self.assertEqual(session.commit(self.repo)["problems"], ["bundle.py: cannot be read as text or is too large to judge, so it stays as it is."])

    def test_a_copy_replaced_by_a_renamed_import(self):
        self.write("sums.py", "def plus(a, b):\n    c = a + b\n    return c\n\n\ndef three():\n    return plus(1, 2)\n")
        self.commit("sums")
        self.start()
        self.write("sums.py", "from calc import add as plus\n\n\ndef three():\n    return plus(1, 2)\n", self.tree)
        self.assertEqual(session.commit(self.repo)["problems"], [])

    def test_a_renamed_import_that_was_there_before(self):
        text = "from app.fast import add as plus\n\n\ndef plus(a, b):\n    c = a + b\n    return c\n\n\ndef three():\n    return plus(1, 2)\n"
        self.write("app/sums.py", text)
        self.commit("sums")
        self.start()
        self.cut("plus", path="app/sums.py")
        self.assertIn("`plus` is still used in app/sums.py", session.commit(self.repo)["problems"][0])

    def test_a_large_file_is_no_home_for_a_name(self):
        """It can be a bundle, in any folder. What it loads by name counts all the same."""
        rows = "ROWS = [\n%s]\n" % "".join("    'street_%d',\n" % i for i in range(60000))
        self.write("public/all.py", rows + "\n\ndef never_called(a):\n    return ROWS[a]\n\n\nPAGES = {'reports': 1}\n")
        self.write("app.py", "from calc import never_called\n")
        self.write("reports.py", "x = 1\n")
        self.commit("bundle")
        self.start()
        self.cut("never_called")
        self.write(session.LEDGER, json.dumps({"delete": ["reports.py"]}), self.tree)
        problems = "\n".join(session.commit(self.repo)["problems"])
        self.assertIn("`never_called` is still used in app.py", problems)
        self.assertIn("reports.py: deleted, but its name still appears in public/all.py", problems)

    def test_dead_code_lands_on_its_own_branch(self):
        s = self.start()
        self.assertEqual(s["languages"], ["python"])
        self.cut("never_called")
        done = session.commit(self.repo, "refactor: drop never_called")
        self.assertTrue(done["ok"], done["problems"])
        self.assertEqual(done["names"], {"calc.py": ["never_called"]})
        report, outcome = session.finish(self.repo)
        self.assertIn("Ready on nightprune/", outcome)
        self.assertIn("never_called", report.read_text(encoding="utf-8"))
        self.assertIn("never_called", (self.repo / "calc.py").read_text())  # the user's branch is untouched
        self.assertFalse(self.tree.exists())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_breaking_change_is_rejected_and_edits_stay(self):
        self.start()
        self.cut("add")
        done = session.commit(self.repo)
        self.assertFalse(done["ok"])
        self.assertIn("`add` is still used in tests/test_calc.py", done["problems"][0])
        session.revert(self.repo)
        self.write("calc.py", CALC.replace("def never_called(a):\n    return a * 2\n\n\n", "").replace("a + b", "a"), self.tree)
        done = session.commit(self.repo)
        self.assertIn("fails after this change", done["problems"][0])
        self.assertNotIn("a + b", (self.tree / "calc.py").read_text())
        session.revert(self.repo)
        self.assertIn("def add", (self.tree / "calc.py").read_text())

    def test_tests_new_files_and_growth_are_rejected(self):
        self.start()
        self.write("tests/test_calc.py", "", self.tree)
        self.assertIn("tests stay as they are", session.commit(self.repo)["problems"][0])
        session.revert(self.repo)
        self.write("extra.py", "x = 1\n", self.tree)
        self.cut("never_called")
        self.assertIn("new files are not allowed", session.commit(self.repo)["problems"][0])
        session.revert(self.repo)
        self.assertFalse((self.tree / "extra.py").exists())
        self.write("calc.py", CALC + "\n\ndef more():\n    pass\n", self.tree)
        self.assertIn("has to shrink", session.commit(self.repo)["problems"][0])

    def test_deleted_file_that_is_named_somewhere_is_rejected(self):
        self.write("worker.py", "def work():\n    pass\n")
        self.write("deploy.yml", "run: python worker.py\n")
        self.commit("worker")
        self.start()
        (self.tree / "worker.py").unlink()
        self.assertIn("still appears in deploy.yml", session.commit(self.repo)["problems"][0])

    def test_ledger_deletes_only_tracked_files_inside(self):
        self.write("old.py", "def old():\n    pass\n")
        self.commit("old")
        outside = self.tmp / "precious.txt"
        outside.write_text("keep")
        self.start()
        self.write(session.LEDGER, json.dumps({"delete": ["old.py", "../../precious.txt", str(outside)]}), self.tree)
        done = session.commit(self.repo)
        self.assertEqual(len([p for p in done["problems"] if "cannot be deleted" in p]), 2)
        self.assertTrue(outside.exists())
        self.assertTrue((self.tree / "old.py").exists())  # a rejected round gets its files back
        self.write(session.LEDGER, json.dumps({"delete": ["old.py"]}), self.tree)
        self.assertEqual(session.commit(self.repo)["deleted"], {"old.py": []})

    def test_fewer_tests_is_a_failure(self):
        # A check that still passes while it runs fewer tests must not count as proof.
        self.write("runner.py", "import calc\nprint('%d passed' % (2 if hasattr(calc, 'never_called') else 1))\n")
        self.configure(checks=['"%s" runner.py' % sys.executable])
        self.start()
        self.cut("never_called")
        self.assertIn("Only 1 tests ran", session.commit(self.repo)["problems"][0])

    def test_blind_checks_mean_report_only(self):
        self.configure(checks=['"%s" -c "pass"' % sys.executable])
        s = self.start()
        self.assertFalse(s["editable"])
        self.assertIn("still pass when the code is broken", session.why_report_only(s))
        with self.assertRaises(core.Stop):
            session.commit(self.repo)

    def test_file_no_check_covers_is_named_in_the_report(self):
        self.write("jobs.py", "def used():\n    return 1\n\n\ndef unused_job():\n    return 2\n")
        self.commit("jobs")
        self.start()
        self.cut("unused_job", path="jobs.py")
        self.assertEqual(session.commit(self.repo)["unproven"], ["jobs.py"])
        report, _ = session.finish(self.repo)
        self.assertIn("Look at these by hand", report.read_text(encoding="utf-8"))

    def test_keep_holds_for_names_and_paths(self):
        self.write("app/[slug]/view.py", "def shown():\n    return 1\n\n\ndef db():\n    return 2\n")
        self.write("NOTES.md", "never_called and db are used by the plugin\n")
        self.configure(keep=["never_called", "./app/[slug]/*"])
        self.start()
        self.cut("never_called")
        self.cut("db", path="app/[slug]/view.py")
        problems = "\n".join(session.commit(self.repo)["problems"])
        self.assertIn('`never_called` is listed under "keep"', problems)
        self.assertIn('app/[slug]/view.py: listed under "keep"', problems)

    def test_emptied_file_counts_as_deleted(self):
        self.write("worker.py", "def work():\n    pass\n")
        self.write("CMakeLists.txt", "add_custom_target(w COMMAND python worker.py)\n")
        self.commit("worker")
        self.start()
        self.write("worker.py", "\n", self.tree)
        self.assertIn("still appears in CMakeLists.txt", session.commit(self.repo)["problems"][0])

    def test_notes_survive_a_rejection(self):
        self.start()
        self.cut("add")
        self.write(session.LEDGER, json.dumps({"message": "refactor: x", "changes": [{"path": "calc.py", "why": "unused"}]}), self.tree)
        self.assertFalse(session.commit(self.repo)["ok"])
        self.write("calc.py", CALC, self.tree)
        self.cut("never_called")
        self.assertEqual(session.commit(self.repo)["message"], "refactor: x")
        self.assertFalse((self.tree / session.LEDGER).exists())

    def test_malformed_notes_are_a_problem_and_no_crash(self):
        self.start()
        for bad in ('{"message": ["x"]}', '{"skipped": 3}', '{"changes": ["x"]}', '{"skipped": [{"path": ["a"]}]}', "[]", "{"):
            self.cut("never_called")
            self.write(session.LEDGER, bad, self.tree)
            self.assertIn(session.LEDGER, session.commit(self.repo)["problems"][0], bad)

    def test_an_unused_import_may_go(self):
        self.write("calc.py", "import os, sys\n" + CALC + "\n\nprint(sys.path[:0])\n")
        self.commit("import")
        self.start()
        self.write("calc.py", "import sys\n" + CALC + "\n\nprint(sys.path[:0])\n", self.tree)
        self.assertEqual(session.commit(self.repo)["problems"], [])
        self.write("calc.py", "import  sys\n" + CALC + "\n\nprint(sys.path[:0])\n", self.tree)
        self.assertIn("has to shrink", session.commit(self.repo)["problems"][0])

    def test_tests_can_go_together_with_their_function(self):
        self.write("tests/test_calc.py", TEST + "\n    def test_dead(self):\n        from calc import never_called\n        self.assertEqual(never_called(1), 2)\n")
        self.commit("test for a dead function")
        self.start()
        self.cut("never_called")
        self.write("tests/test_calc.py", TEST, self.tree)
        self.assertFalse(session.commit(self.repo)["ok"])
        self.assertEqual(session.commit(self.repo, allow={"tests"})["problems"], [])


class DeliveryTest(Case):
    """What happens to the branch, and to everything around the session."""

    def test_waits_for_review_then_remembers_a_refusal(self):
        self.start()
        self.cut("never_called")
        session.commit(self.repo)
        session.finish(self.repo)
        branch = session.load(self.repo)["last"]["branch"]
        with self.assertRaises(core.Stop) as stop:
            session.start(self.repo)
        self.assertIn("waits for your review", str(stop.exception))
        self.git("branch", "-D", branch)
        s = self.start()
        self.assertNotIn("`never_called`", "\n".join(nightly.look(s)[0]))
        self.cut("never_called")
        self.assertIn("turned that down", session.commit(self.repo)["problems"][0])

    def test_squash_merge_counts_as_accepted(self):
        self.start()
        self.cut("never_called")
        session.commit(self.repo)
        session.finish(self.repo)
        branch = session.load(self.repo)["last"]["branch"]
        self.git("merge", "-q", "--squash", branch)
        self.commit("squashed")
        self.assertEqual(self.start()["rejected"], {})

    def test_squash_merge_counts_although_main_moved_on(self):
        self.write("calc.py", "import os\n" + CALC)
        self.commit("import")
        self.start()
        self.write("calc.py", CALC, self.tree)
        self.assertEqual(session.commit(self.repo)["names"], {})
        session.finish(self.repo)
        self.git("merge", "-q", "--squash", session.load(self.repo)["last"]["branch"])
        self.commit("squashed")
        self.write("calc.py", CALC + "\n\ndef later():\n    return 1\n")
        self.commit("later")
        self.start()

    def publish(self):
        """Give the project a server, as a team has one."""
        server = self.tmp / "server.git"
        self.git("init", "-q", "--bare", str(server))
        self.git("remote", "add", "origin", str(server))
        self.git("push", "-q", "-u", "origin", "main")

    def test_a_merge_on_the_server_counts_before_the_user_pulls(self):
        self.publish()
        self.start()
        self.cut("never_called")
        session.commit(self.repo)
        session.finish(self.repo)
        branch = session.load(self.repo)["last"]["branch"]
        old = self.git("rev-parse", "main")
        self.git("merge", "-q", "--squash", branch)
        self.commit("squashed")
        merged = self.git("rev-parse", "main")
        self.git("push", "-q", "origin", "main")
        self.git("reset", "-q", "--hard", old)
        self.git("update-ref", "refs/remotes/origin/main", old)  # nothing here knows about the merge yet
        self.git("branch", "-m", branch, "Archive/" + branch)
        s = self.start()
        self.assertEqual((s["start"], s["rejected"]), (merged, {}))
        self.assertEqual(self.git("rev-parse", "main", "origin/main").split(), [old, old])  # the user's own view stays
        self.cut("other_dead")
        session.commit(self.repo)
        self.assertIn(" diff %s...nightprune/" % merged[:10], session.finish(self.repo)[1])

    def test_a_merge_on_the_server_next_to_local_commits(self):
        """The next branch starts from the local main, which still has the code. It must not remove the same again."""
        self.publish()
        self.start()
        self.cut("never_called")
        session.commit(self.repo)
        session.finish(self.repo)
        branch, old = session.load(self.repo)["last"]["branch"], self.git("rev-parse", "main")
        self.git("merge", "-q", "--squash", branch)
        self.commit("squashed")
        self.git("push", "-q", "origin", "main")
        self.git("reset", "-q", "--hard", old)
        self.git("branch", "-D", branch)
        self.write("mine.txt", "not pushed\n")
        self.commit("mine")
        s = self.start()
        self.assertEqual((s["start"], set(s["rejected"])), (self.git("rev-parse", "main"), {"calc.py: never_called"}))

    def test_local_commits_and_an_unreachable_server(self):
        self.publish()
        self.write("more.py", "x = 1\n")
        self.commit("not pushed")
        self.assertEqual(self.start()["start"], self.git("rev-parse", "main"))
        session.abort(self.repo)
        self.git("push", "-q", "origin", "main")
        self.git("reset", "-q", "--hard", "HEAD~1")
        self.git("remote", "set-url", "origin", str(self.tmp / "gone.git"))
        self.assertEqual(self.start()["start"], self.git("rev-parse", "origin/main"))  # what was fetched last is still newer

    def behind(self, path, text, **settings):
        """The server has one more commit than the user, with a change to `path`."""
        self.configure(**settings)
        self.publish()
        self.write(path, text)
        self.commit("by a teammate")
        self.git("push", "-q", "origin", "main")
        self.git("reset", "-q", "--hard", "HEAD~1")
        return self.git("rev-parse", "main"), self.git("rev-parse", "origin/main")

    def test_a_user_who_is_behind_the_server(self):
        """The old local state lacks the file, which does not mean that the user removed the function."""
        self.behind("extra.py", "def extra_one():\n    return 1\n\n\nx = 1\n")
        self.start()
        self.cut("extra_one", path="extra.py")
        self.assertEqual(session.commit(self.repo)["problems"], [])
        session.finish(self.repo)
        with self.assertRaisesRegex(core.Stop, "waits for your review"):
            self.start()
        self.git("branch", "-D", session.load(self.repo)["last"]["branch"])
        self.assertEqual(set(self.start()["rejected"]), {"extra.py: extra_one"})
        session.abort(self.repo)

    def test_a_merge_that_the_server_has_undone(self):
        self.publish()
        self.start()
        self.cut("never_called")
        session.commit(self.repo)
        session.finish(self.repo)
        self.git("merge", "-q", "--ff-only", session.load(self.repo)["last"]["branch"])
        self.git("revert", "--no-edit", "HEAD")
        self.git("push", "-q", "origin", "main")
        self.git("reset", "-q", "--hard", "HEAD~1")
        self.assertEqual(set(self.start()["rejected"]), {"calc.py: never_called"})

    def test_an_import_that_may_mean_the_edited_file_is_left_to_the_user(self):
        for path in ("lib/app/rows.py", "other.py"):
            self.write(path, "def street_rows():\n    return 1\n\n\nx = 1\n")
        self.write("main.py", "from app.rows import street_rows\n")
        self.configure(deliver="merge")
        self.start()
        self.cut("street_rows", path="lib/app/rows.py")
        self.assertEqual(session.commit(self.repo, allow=("unchecked",))["problems"], [])
        report, outcome = session.finish(self.repo)
        self.assertIn("Not merged", outcome)
        self.assertIn("- `street_rows`: `main.py`", report.read_text(encoding="utf-8"))

    def test_a_revert_after_a_later_night(self):
        self.configure(deliver="merge")
        for name in ("never_called", "other_dead"):
            self.start()
            self.cut(name)
            self.assertEqual(session.commit(self.repo)["problems"], [])
            self.assertIn("Merged into main", session.finish(self.repo)[1])
        self.git("revert", "--no-edit", "HEAD", "HEAD~1")
        self.assertEqual(set(self.start()["rejected"]), {"calc.py: never_called", "calc.py: other_dead"})
        session.abort(self.repo)
        self.assertEqual(set(self.start()["rejected"]), {"calc.py: never_called", "calc.py: other_dead"})

    def test_a_deleted_file_that_came_back_later(self):
        self.write("one.py", "x = 1\n")
        self.configure()
        self.start()
        self.write(session.LEDGER, json.dumps({"delete": ["one.py"]}), self.tree)
        self.assertEqual(session.commit(self.repo)["problems"], [])
        session.finish(self.repo)
        self.git("merge", "-q", "--ff-only", session.load(self.repo)["last"]["branch"])
        self.assertEqual(self.start()["rejected"], {})
        session.abort(self.repo)
        self.write("one.py", "x = 2\n")
        self.commit("still needed")
        self.assertEqual(set(self.start()["rejected"]), {"one.py", "one.py: x"})

    def test_a_merge_into_a_state_without_the_start(self):
        """The user merges without pulling first, so the local main never had the commit the session started from."""
        self.behind("extra.py", "x = 1\n")
        self.start()
        self.cut("never_called")
        session.commit(self.repo)
        session.finish(self.repo)
        branch = session.load(self.repo)["last"]["branch"]
        self.git("merge", "-q", "--squash", branch)
        self.commit("squashed here")
        state = session.load(self.repo)
        for gone in (False, True):
            session.save(self.repo, json.loads(json.dumps(state)))
            if gone:
                self.git("branch", "-D", branch)
            self.assertEqual(self.start()["rejected"], {})
            session.abort(self.repo)

    def test_a_commit_taken_without_pulling_first(self):
        self.behind("extra.py", "x = 1\n")
        self.start()
        self.cut("never_called")
        session.commit(self.repo)
        session.finish(self.repo)
        branch = session.load(self.repo)["last"]["branch"]
        self.git("cherry-pick", branch)
        self.git("branch", "-D", branch)
        self.assertEqual(self.start()["rejected"], {})

    def test_both_sides_have_commits_of_their_own(self):
        """Each state lacks something that nobody removed there, and together the branch changes nothing in one of them."""
        self.behind("extra.py", "def fresh_dead():\n    return 1\n", deliver="pr")
        self.write("local.txt", "not pushed\n")
        self.commit("local")
        self.start()
        self.write(session.LEDGER, json.dumps({"delete": ["extra.py"]}), self.tree)
        self.assertEqual(session.commit(self.repo)["problems"], [])
        session.finish(self.repo)
        with self.assertRaisesRegex(core.Stop, "waits for your review"):
            self.start()
        self.git("branch", "-D", session.load(self.repo)["last"]["branch"])
        self.assertIn("extra.py: fresh_dead", self.start()["rejected"])

    def test_a_squash_merge_of_a_start_that_only_the_user_has(self):
        self.publish()
        self.write("local.txt", "not pushed\n")
        self.commit("local")
        self.start()
        self.cut("never_called")
        session.commit(self.repo)
        session.finish(self.repo)
        self.git("checkout", "-q", "-b", "server", "origin/main")
        self.git("merge", "-q", "--squash", session.load(self.repo)["last"]["branch"])
        self.commit("squashed on the server")
        self.git("push", "-q", "origin", "server:main")
        self.git("checkout", "-q", "main")
        with self.assertRaisesRegex(core.Stop, "waits for your review"):  # the next branch would start from the local main, which still has the code
            self.start()
        self.git("pull", "-q", "--no-rebase", "--no-edit", "origin", "main")
        self.assertEqual(self.start()["rejected"], {})

    def test_commits_that_were_rewritten_after_the_merge(self):
        """The dead function came with a commit that was not pushed yet, and a rebase gave that commit another id."""
        self.publish()
        self.write("report.py", "def total():\n    return 1\n\n\ndef old_total():\n    return 2\n")
        self.write("tests/test_report.py", "import unittest\nfrom report import total\n\n\nclass T(unittest.TestCase):\n    def test_total(self):\n        self.assertTrue(total())\n")
        self.configure(deliver="merge")
        self.start()
        self.cut("old_total", path="report.py")
        self.assertEqual(session.commit(self.repo)["problems"], [])
        self.assertIn("Merged into main", session.finish(self.repo)[1])
        self.git("reset", "-q", "--soft", "origin/main")
        self.write("report.py", "def total():\n    return 3\n")
        self.commit("all of it")
        self.assertEqual(self.start()["rejected"], {})

    def test_a_cleaned_file_that_moved_later(self):
        for move in (["mv", "calc.py", "sums.py"], ["rm", "-q", "calc.py"]):
            self.start()
            self.cut("never_called")
            session.commit(self.repo)
            session.finish(self.repo)
            self.git("merge", "-q", "--squash", session.load(self.repo)["last"]["branch"])
            self.commit("squashed")
            self.git(*move)
            self.commit("move")
            self.assertEqual(self.start()["rejected"], {})
            session.abort(self.repo)
            self.git("reset", "-q", "--hard", "HEAD~2")
            core.state_path(self.repo).unlink()

    def test_the_start_goes_back_to_the_local_state(self):
        self.publish()
        self.start()
        self.cut("never_called")
        session.commit(self.repo)
        session.finish(self.repo)
        branch, old = session.load(self.repo)["last"]["branch"], self.git("rev-parse", "main")
        self.git("merge", "-q", "--squash", branch)
        self.commit("squashed")
        self.git("push", "-q", "origin", "main")
        self.git("reset", "-q", "--hard", old)
        self.git("branch", "-D", branch)
        self.assertEqual(self.start()["rejected"], {})
        session.abort(self.repo)
        self.write("mine.txt", "not pushed\n")
        self.commit("mine")
        self.assertEqual(set(self.start()["rejected"]), {"calc.py: never_called"})  # in this session only
        self.assertEqual(session.load(self.repo)["rejected"], {})

    def test_checks_that_a_teammate_has_changed(self):
        newer = {"checks": ['"%s" -m unittest discover -s tests' % sys.executable], "setup": "git --version"}
        self.behind(".nightprune.json", json.dumps(newer), checks=["gone"])
        s = self.start()
        self.assertEqual((s["editable"], s["config"]["setup"]), (True, "git --version"))
        session.abort(self.repo)
        self.write(".nightprune.json", json.dumps({"checks": ["mine"]}))  # the user's own edit wins
        self.assertEqual(self.start()["config"]["checks"], ["mine"])

    def test_settings_that_are_not_pushed_yet(self):
        mine = ['"%s" -m unittest discover -s tests' % sys.executable]
        self.publish()
        self.configure(deliver="pr", checks=mine)
        s = self.start()
        self.assertEqual((s["start"], s["config"]["checks"]), (self.git("rev-parse", "origin/main"), mine))
        session.abort(self.repo)
        self.git("push", "-q", "origin", "main")
        mine.append("git --version")
        self.configure(deliver="pr", checks=mine)
        self.assertEqual(self.start()["config"]["checks"], mine)

    def test_a_file_that_moved_was_not_cleaned(self):
        self.configure()
        self.publish()
        self.start()
        self.cut("never_called")
        session.commit(self.repo)
        session.finish(self.repo)
        self.git("mv", "calc.py", "sums.py")
        self.write("tests/test_calc.py", TEST.replace("calc", "sums"))
        self.commit("better name")
        with self.assertRaisesRegex(core.Stop, "waits for your review"):
            self.start()

    def test_a_commit_that_the_server_has_dropped(self):
        for how in ("pr", "branch"):
            self.configure(deliver=how)
            if how == "pr":
                self.publish()
            self.git("push", "-q", "origin", "main")
            good = self.git("rev-parse", "main")
            self.write("oops.txt", "a secret\n")
            self.commit("oops")
            self.git("push", "-q", "origin", "main")  # origin/main is here now
            self.git("reset", "-q", "--hard", good)
            subprocess.run(["git", "-C", str(self.tmp / "server.git"), "update-ref", "refs/heads/main", good], check=True)
            self.assertEqual(self.start()["start"], good, how)
            session.abort(self.repo)
            self.git("update-ref", "refs/remotes/origin/main", good)

    def test_pull_requests_start_from_the_server(self):
        """Even when packages changed there, because that is where they get merged."""
        server = self.behind("web/package-lock.json", "{}", deliver="pr")[1]
        self.assertEqual(self.start()["start"], server)

    def test_a_session_from_before_an_update(self):
        self.start()
        state = session.load(self.repo)
        del state["session"]["rewritten"]
        session.save(self.repo, state)
        self.cut("never_called")
        self.assertEqual(session.commit(self.repo)["problems"], [])

    def test_a_use_that_is_only_on_the_server(self):
        self.configure()
        self.publish()
        self.write("page.py", "from calc import never_called\n")
        self.write("web/package-lock.json", "{}")
        self.commit("by a teammate")
        self.git("push", "-q", str(self.tmp / "server.git"), "main")  # by its path, which leaves origin/main alone
        self.git("reset", "-q", "--hard", "HEAD~1")
        self.assertEqual(self.start()["start"], self.git("rev-parse", "main"))
        self.cut("never_called")
        self.assertIn("unfinished work (newer commits of main on origin)", session.commit(self.repo)["problems"][0])

    def test_packages_that_are_not_installed_here(self):
        local, server = self.behind("web/package-lock.json", "{}")
        self.assertEqual(self.start()["start"], local)
        session.abort(self.repo)
        self.write(".nightprune.json", json.dumps({"setup": "git --version"}))
        self.assertEqual(self.start()["start"], server)

    def test_a_teammate_protects_a_name(self):
        self.behind(".nightprune.json", json.dumps({"keep": ["never_called"]}), keep=["other_dead"])
        self.assertEqual(self.start()["config"]["keep"], ["other_dead", "never_called"])

    def test_a_refusal_holds_for_that_file_only(self):
        for name in ("one.py", "two.py"):
            self.write(name, "def factory():\n    return '%s'\n" % name)
        self.commit("scripts")
        self.start()
        self.write(session.LEDGER, json.dumps({"delete": ["one.py"]}), self.tree)
        self.assertEqual(session.commit(self.repo)["problems"], [])
        session.finish(self.repo)
        self.git("branch", "-D", session.load(self.repo)["last"]["branch"])
        self.assertEqual(set(self.start()["rejected"]), {"one.py", "one.py: factory"})
        self.write(session.LEDGER, json.dumps({"delete": ["two.py"]}), self.tree)
        self.assertEqual(session.commit(self.repo)["problems"], [])

    def test_a_check_that_passes_only_once_is_no_proof(self):
        self.write(".gitignore", "built\n")
        self.configure(checks=['"%s" -c "import os; os.mkdir(\'built\')"' % sys.executable])
        s = self.start()
        self.assertFalse(s["editable"])
        self.assertIn("fails when it runs again", s["baseline"][0]["note"])

    def unsteady(self, *failing):
        """A check that fails in the given runs."""
        runs = self.tmp / "runs"
        runs.write_text("")
        self.write("check.py", "import sys, pathlib\nruns = pathlib.Path(sys.argv[1])\n"
                               "runs.write_text(runs.read_text() + 'x')\nsys.exit(len(runs.read_text()) in %r)\n" % (failing,))
        self.configure(checks=['"%s" check.py "%s"' % (sys.executable, runs)])

    def test_a_check_that_fails_once_only_judges(self):
        for run in (1, 2):
            self.unsteady(run)
            s = self.start()
            self.assertEqual([c["unsteady"] for c in s["checks"]], [True], run)
            self.assertFalse(s["editable"])  # nothing else would notice a mistake
            self.assertEqual(s["failed_gates"], [s["checks"][0]["name"]])  # so that nothing is merged without the user
            session.abort(self.repo)
            self.git("reset", "-q", "--hard", "HEAD~1")

    def test_a_check_that_fails_twice_is_not_used(self):
        for failing in ((1, 2), (1, 3), (2, 3)):
            self.unsteady(*failing)
            self.assertEqual(self.start()["checks"], [], failing)
            session.abort(self.repo)
            self.git("reset", "-q", "--hard", "HEAD~1")

    def test_an_unsteady_check_can_turn_a_change_down(self):
        self.write("check.py", "import calc, pathlib, sys\nruns = pathlib.Path(sys.argv[1])\nruns.write_text(runs.read_text() + 'x')\n"
                               "calc.never_called\nsys.exit(len(runs.read_text()) == 1)\n")
        (self.tmp / "runs").write_text("")
        self.configure(checks=['"%s" check.py "%s"' % (sys.executable, self.tmp / "runs"), '"%s" -m unittest discover -s tests' % sys.executable])
        s = self.start()
        self.assertEqual([c["unsteady"] for c in s["checks"]], [True, False])
        self.assertEqual(s["languages"], ["python"])
        self.cut("never_called")
        self.assertIn("It also failed in one of three runs", session.commit(self.repo)["problems"][0])
        self.git("-C", str(self.tree), "checkout", "-q", "--", ".")
        self.cut("other_dead")
        self.assertEqual(session.commit(self.repo)["problems"], [])
        report = session.finish(self.repo)[0].read_text(encoding="utf-8")
        self.assertIn("(unsteady: before any change, it failed in one of three runs)", report)
        self.assertNotIn("Checks that already failed", report)

    def test_a_project_with_only_an_unsteady_check(self):
        self.unsteady(1)
        self.write("check.py", (self.repo / "check.py").read_text().replace("sys.exit(", "print('no answer from the port')\nsys.exit("))
        self.commit("say why")
        self.start()
        report = session.finish(self.repo)[0].read_text(encoding="utf-8")
        self.assertIn("## Unsteady checks", report)
        self.assertNotIn("They were not used", report)
        self.assertIn("It failed in one of three runs.", report)
        self.assertIn("no answer from the port", report)

    def test_a_check_that_repairs_the_edit(self):
        """What the tests see has to be what gets committed."""
        for unsteady in (False, True):
            runs = self.tmp / "runs"
            runs.write_text("")
            self.write("calc.py", "import math\n\n\ndef add(a, b):\n    return a + b + 0 * math.floor(1)\n\n\ndef never_called(a):\n    return a\n")
            self.write("fix.py", "import pathlib, sys\nruns, calc = pathlib.Path(sys.argv[1]), pathlib.Path('calc.py')\nruns.write_text(runs.read_text() + 'x')\n"
                                 "text = calc.read_text()\ncalc.write_bytes((text if 'import math' in text else 'import math\\n' + text).encode())\nsys.exit(%r and len(runs.read_text()) == 1)\n" % unsteady)
            tests = '"%s" -m unittest discover -s tests' % sys.executable
            self.configure(checks=[{"name": "lint --fix", "kind": "lint", "cmd": '"%s" fix.py "%s"' % (sys.executable, runs)}, tests])
            self.assertEqual([c["unsteady"] for c in self.start()["checks"]], [unsteady, False])
            self.write("calc.py", (self.tree / "calc.py").read_text().replace("import math\n\n\n", ""), self.tree)
            self.assertEqual(session.commit(self.repo)["problems"], [])
            self.assertIn("import math", self.git("show", session.load(self.repo)["session"]["branch"] + ":calc.py"))
            session.abort(self.repo)

    def test_a_check_that_undoes_the_edit(self):
        self.write("fix.py", "import pathlib\ncalc = pathlib.Path('calc.py')\ntext = calc.read_text()\n"
                             "calc.write_bytes((text if 'never_' in text else text + '\\n\\ndef never_' + 'called():\\n    return [\\n' + 9 * '        0,\\n' + '    ]\\n').encode())\n")
        self.configure(checks=[{"name": "fix", "kind": "lint", "cmd": '"%s" fix.py' % sys.executable}, '"%s" -m unittest discover -s tests' % sys.executable])
        self.start()
        self.cut("never_called")
        problems = session.commit(self.repo)["problems"]
        self.assertIn("It has to shrink the code", problems[0])
        self.assertIn("calc.py: a check rewrote this file while it ran", problems[-1])

    def test_tracked_output_stays_as_it_is(self):
        """Parts of it can be new files or source maps, and half of it is worse than output that is behind."""
        self.write("lib/calc.py", CALC)
        self.write("build.py", "import shutil\nshutil.copyfile('calc.py', 'lib/calc.py')\nopen('lib/chunk.py', 'w').close()\n")
        self.configure(checks=['"%s" build.py' % sys.executable, '"%s" -m unittest discover -s tests' % sys.executable])
        self.start()
        self.cut("never_called")
        self.assertEqual(session.commit(self.repo)["problems"], [])
        self.assertEqual(self.git("diff", "--name-only", "main", session.load(self.repo)["session"]["branch"]), "calc.py")

    def test_an_unformatted_file_and_a_look_at_the_difference(self):
        """The difference is there before any change, so it must not count against one."""
        self.write("old.py", "x = 1 \n")
        self.write("fmt.py", "import pathlib, sys\nold = pathlib.Path('old.py')\ntext = old.read_text()\n"
                             "if sys.argv[1:] == ['--check']:\n    sys.exit(' \\n' in text)\nold.write_text(text.replace(' \\n', '\\n'))\n")
        self.configure(checks=['"%s" fmt.py --check' % sys.executable, '"%s" fmt.py' % sys.executable, "git diff --exit-code", '"%s" -m unittest discover -s tests' % sys.executable])
        self.assertEqual([c["name"][-8:] for c in self.start()["checks"]], ['" fmt.py', "-s tests"])
        self.cut("never_called")
        self.assertEqual(session.commit(self.repo)["problems"], [])

    def test_a_check_that_looks_at_file_times(self):
        self.configure(checks=["git diff-files --quiet", '"%s" -m unittest discover -s tests' % sys.executable])
        self.start()
        self.cut("never_called")
        os.utime(str(self.tree / "calc.py"), (1, 1))
        self.assertEqual(session.commit(self.repo)["problems"], [])

    def test_a_test_that_reads_ignored_output_of_a_later_build(self):
        """It fails in a fresh checkout, and the build starts by deleting what it has made."""
        self.write(".gitignore", "out\n")
        self.write("build.py", "import os, shutil\nshutil.rmtree('out', ignore_errors=True)\nimport calc\nos.mkdir('out')\nshutil.copyfile('calc.py', 'out/calc.py')\n")
        self.write("try.py", "import sys\nsys.path.insert(0, 'out')\nsys.dont_write_bytecode = True\nimport os\nos.stat('out')\nimport calc\ncalc.add\n")
        self.configure(checks=['"%s" -B %s.py' % (sys.executable, n) for n in ("try", "build")])
        self.assertEqual([c["unsteady"] for c in self.start()["checks"]], [True, False])
        for name in ("never_called", "other_dead"):
            self.cut(name)
            self.assertEqual(session.commit(self.repo)["problems"], [])

    def formatted(self, text, *checks):
        self.write("calc.py", text)
        self.write("fmt.py", "import pathlib, sys\ncalc = pathlib.Path('calc.py')\ntext = calc.read_text()\nclean = text.replace(' \\n', '\\n')\n"
                             "if sys.argv[1:] == ['--check']:\n    sys.exit(text != clean)\ncalc.write_bytes(clean.encode())\n")
        self.configure(checks=[c.replace("python", '"%s"' % sys.executable) for c in checks + ("python -m unittest discover -s tests",)])
        self.start()
        self.write("calc.py", text[:text.index("def other_dead")] + "DONE = 1 \n", self.tree)
        return session.commit(self.repo)["problems"]

    def test_a_formatter_and_then_a_look_at_the_difference(self):
        self.assertIn("git diff --exit-code` fails", self.formatted(CALC, "python fmt.py", "git diff --exit-code")[0])

    def test_a_formatter_on_code_that_was_never_formatted(self):
        self.assertEqual(self.formatted(CALC.replace("a + b", "a + b "), "python fmt.py", "python fmt.py --check"), [])

    def test_a_linter_that_also_writes_generated_code(self):
        self.write("names.py", "NAMES = []\n")
        self.write("gen.py", "import pathlib\npathlib.Path('names.py').write_text('NAMES = %r\\n' % pathlib.Path('calc.py').read_text().count('def '))\n")
        self.write("tests/test_names.py", "import unittest\nfrom names import NAMES\n\n\nclass T(unittest.TestCase):\n    def test_names(self):\n        self.assertTrue(NAMES)\n")
        self.configure(checks=[{"name": "check", "kind": "lint", "cmd": '"%s" gen.py' % sys.executable}, '"%s" -m unittest discover -s tests' % sys.executable])
        self.assertTrue(self.start()["editable"])
        self.cut("never_called")
        self.assertEqual(session.commit(self.repo)["problems"], [])

    def test_a_test_that_reads_what_a_later_build_writes(self):
        """It fails in a fresh checkout, so it must not judge the changes, which are checked in the same order."""
        self.write("dist/calc.py", "old = 1\n")
        self.write("build.py", "import shutil, calc\nshutil.copyfile('calc.py', 'dist/calc.py')\n")
        self.write("try.py", "import sys\nsys.path.insert(0, 'dist')\nsys.dont_write_bytecode = True\nimport calc\ncalc.add\n")
        self.configure(checks=['"%s" -B %s.py' % (sys.executable, n) for n in ("try", "build")])
        self.assertEqual([c["name"][-8:] for c in self.start()["checks"]], ["build.py"])
        self.cut("never_called")
        self.assertEqual(session.commit(self.repo)["problems"], [])

    def test_an_unsteady_build_still_comes_before_its_test(self):
        """The test reads what the build makes of the code, and one of them cleans up afterwards."""
        runs = self.tmp / "runs"
        self.write(".gitignore", "out\n")
        self.write("build.py", "import os, pathlib, shutil, sys\nruns = pathlib.Path(sys.argv[1])\nruns.write_text(runs.read_text() + 'x')\n"
                               "os.makedirs('out', exist_ok=True)\nshutil.copyfile('calc.py', 'out/calc.py')\nsys.exit(len(runs.read_text()) == 2)\n")
        for clean in ("", "import shutil\nshutil.rmtree('out')\n"):
            runs.write_text("")
            self.write("try.py", "import sys\nsys.path.insert(0, 'out')\nsys.dont_write_bytecode = True\nimport calc\ncalc.never_called\n" + clean)
            self.configure(checks=[{"name": "build", "kind": "build", "cmd": '"%s" build.py "%s"' % (sys.executable, runs)}, '"%s" try.py' % sys.executable,
                                   '"%s" -m unittest discover -s tests' % sys.executable])
            self.assertEqual([c["unsteady"] for c in self.start()["checks"]], [True, False, False])
            self.cut("never_called")
            self.assertIn("try.py` fails after this change", session.commit(self.repo)["problems"][0])
            self.git("-C", str(self.tree), "checkout", "-q", "--", ".")
            self.cut("other_dead")
            self.assertEqual(session.commit(self.repo)["problems"], [])
            session.abort(self.repo)

    def test_the_same_bad_edit_again(self):
        """make takes the target that a failed recipe has left for finished."""
        self.write(".gitignore", "done\n")
        self.write("make.py", "import os, subprocess, sys\n"
                              "if not os.path.exists('done') or os.stat('done').st_mtime_ns < os.stat('calc.py').st_mtime_ns:\n    open('done', 'w').close()\n"
                              "    sys.exit(subprocess.call([sys.executable, '-m', 'unittest', 'discover', '-s', 'tests'], stderr=subprocess.DEVNULL))\n")
        self.configure(checks=['"%s" make.py' % sys.executable])
        self.start()
        self.write("calc.py", CALC.replace("return a + b", "return a"), self.tree)
        for _ in range(3):
            self.assertIn("make.py` fails after this change", session.commit(self.repo)["problems"][0])

    def test_a_check_that_passed_only_with_help(self):
        """The build fails once, so nobody can rely on what it leaves for the test."""
        self.write(".gitignore", "built\n")
        runs = self.tmp / "runs"
        runs.write_text("")
        self.write("build.py", "import os, pathlib, sys\nos.makedirs('built', exist_ok=True)\nruns = pathlib.Path(sys.argv[1])\n"
                               "runs.write_text(runs.read_text() + 'x')\nsys.exit(len(runs.read_text()) == 1)\n")
        self.configure(checks=[{"kind": "build", "cmd": '"%s" build.py "%s"' % (sys.executable, runs)}, '"%s" -c "import os; os.rmdir(\'built\')"' % sys.executable])
        s = self.start()
        self.assertEqual([c["unsteady"] for c in s["checks"]], [True, True])
        self.assertFalse(s["editable"])

    def test_a_check_that_reads_the_output_of_another(self):
        self.write(".gitignore", "built\n")
        reads = '"%s" -c "import os; os.stat(\'built\')"' % sys.executable
        makes = '"%s" -c "import os; os.makedirs(\'built\', exist_ok=True)"' % sys.executable
        for listed, steady in (([makes, reads], [True, True]), ([reads, makes], [False, True])):
            self.configure(checks=listed)
            self.assertEqual([not c["unsteady"] for c in self.start()["checks"]], steady)
            session.abort(self.repo)

    def built(self, committed):
        """A project whose test reads a tracked file that the build makes from calc.py."""
        self.write("dist/calc.py", committed)
        self.write("build.py", "import shutil, calc\nshutil.copyfile('calc.py', 'dist/calc.py')\n")
        self.write("try.py", "import sys\nsys.path.insert(0, 'dist')\nsys.dont_write_bytecode = True\nimport calc\ncalc.never_called\n")
        self.configure(checks=['"%s" -B %s.py' % (sys.executable, n) for n in ("build", "try")])
        self.start()
        self.cut("never_called")
        return session.commit(self.repo)["problems"]

    def test_a_test_that_needs_the_build_before_it_still_judges(self):
        for committed in (CALC, "old = 1\n"):
            self.assertIn("try.py` fails after this change", self.built(committed)[0])
            session.abort(self.repo)

    def test_new_file_in_the_index_is_still_new(self):
        self.start()
        self.write("extra.py", "x = 1\n", self.tree)
        subprocess.run(["git", "-C", str(self.tree), "add", "extra.py"], check=True)
        self.cut("never_called")
        self.assertIn("extra.py: new files are not allowed", session.commit(self.repo)["problems"][0])

    def test_a_refused_deletion_is_remembered(self):
        self.write("beacon.py", "print('ping')\n")
        self.commit("beacon")
        for expected in ([], ["beacon.py: was deleted before, and the user turned that down or merged it elsewhere."]):
            self.start()
            self.write(session.LEDGER, json.dumps({"delete": ["beacon.py"]}), self.tree)
            self.assertEqual(session.commit(self.repo)["problems"], expected)
            if not expected:
                session.finish(self.repo)
                self.git("branch", "-D", session.load(self.repo)["last"]["branch"])

    def test_merge_mode_moves_the_base_branch_only_when_clean(self):
        self.configure(deliver="merge")
        self.start()
        self.cut("never_called")
        session.commit(self.repo)
        self.assertIn("Merged into main", session.finish(self.repo)[1])
        self.assertNotIn("never_called", (self.repo / "calc.py").read_text())
        self.start()
        self.cut("other_dead")
        session.commit(self.repo)
        self.write("calc.py", "edited = 1\n")
        self.assertIn("uncommitted changes", session.finish(self.repo)[1])
        self.assertEqual((self.repo / "calc.py").read_text(), "edited = 1\n")

    def test_abort_leaves_nothing_behind(self):
        s = self.start()
        session.abort(self.repo)
        self.assertFalse(Path(s["checkout"]).exists())
        self.assertEqual(self.git("branch", "--list", "nightprune/*"), "")
        self.assertEqual(self.git("worktree", "list").count("\n"), 0)

    def test_unverified_commits_are_never_delivered_or_lost(self):
        s = self.start()
        self.cut("add")
        subprocess.run(["git", "-C", str(self.tree), "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "by hand"], check=True)
        with self.assertRaises(core.Stop) as stop:
            session.finish(self.repo)
        self.assertIn("did not check", str(stop.exception))
        self.write("calc.py", "x = 1\n", self.tree)
        with self.assertRaises(core.Stop):  # a later round must not carry the unchecked commit along
            session.commit(self.repo)
        self.assertTrue(session.abort(self.repo)["kept"])
        self.assertIn("by hand", self.git("log", "-1", "--format=%s", s["branch"]))

    def test_the_last_commit_can_be_dropped(self):
        self.start()
        for name in ("never_called", "other_dead"):
            self.cut(name)
            self.assertTrue(session.commit(self.repo)["ok"])
        subprocess.run(["git", "-C", str(self.tree), "reset", "-q", "--hard", "HEAD~1"], check=True)
        report, outcome = session.finish(self.repo)
        self.assertIn("Ready on", outcome)
        self.assertNotIn("other_dead", report.read_text(encoding="utf-8"))

    def test_code_that_others_still_use(self):
        self.write("orders.py", "import calc\n\n\ndef refund(rows):\n    return calc.other_dead(rows)\n")
        self.write("labels.json", '{"never_called": "text"}\n')
        self.configure(deliver="merge")
        self.start()
        self.cut("other_dead")
        self.assertIn("`other_dead` is still used in orders.py", session.commit(self.repo)["problems"][0])
        session.revert(self.repo)
        self.cut("never_called")
        self.assertEqual(session.commit(self.repo)["named"], {"never_called": ["labels.json"]})
        report, outcome = session.finish(self.repo)
        self.assertIn("still contain the removed names never_called", outcome)
        self.assertIn("- `never_called`: `labels.json`", report.read_text(encoding="utf-8"))

    def test_settings_in_a_subfolder_are_not_ignored(self):
        self.write("web/.nightprune.json", '{"keep": ["one"]}')
        self.commit("web")
        with self.assertRaises(core.Stop) as stop:
            session.start(self.repo / "web")
        self.assertIn("Move that file", str(stop.exception))

    def test_finish_names_the_edits_it_throws_away(self):
        self.start()
        self.cut("never_called")
        self.assertIn("thrown away: calc.py", session.finish(self.repo)[1])

    def test_two_sessions_on_one_day_have_two_reports(self):
        self.start()
        first, _ = session.finish(self.repo)
        self.start()
        second, _ = session.finish(self.repo)
        self.assertNotEqual(first, second)
        self.assertTrue(first.exists())

    def test_worktree_on_an_absent_disk_survives(self):
        disk = self.tmp / "disk"
        self.git("worktree", "add", "-q", "--detach", str(disk / "wt"))
        disk.rename(self.tmp / "away")
        self.start()
        session.abort(self.repo)
        (self.tmp / "away").rename(disk)
        subprocess.run(["git", "-C", str(disk / "wt"), "status"], check=True, stdout=subprocess.DEVNULL)

    def test_sparse_checkout_is_completed(self):
        self.write("other/use.py", "from calc import never_called\n")
        self.commit("other")
        self.git("sparse-checkout", "set", "tests")
        self.assertFalse((self.repo / "other").exists())
        self.start()
        self.assertTrue((self.tree / "other/use.py").exists())
        self.assertFalse((self.repo / "other").exists())

    def test_commands_from_inside_the_worktree_find_the_project(self):
        self.start()
        self.assertEqual(core.repo_root(self.tree / "tests"), self.repo)

    def test_merge_is_refused_without_full_proof(self):
        self.write("old.py", "def old():\n    pass\n")
        self.configure(deliver="merge", checks=[{"cmd": '"%s" -m unittest discover -s tests' % sys.executable, "name": "test"},
                                                {"cmd": '"%s" -c "raise SystemExit(1)"' % sys.executable, "name": "database"}])
        self.start()
        self.cut("never_called")
        session.commit(self.repo)
        self.assertIn("`database` already failed before the run", session.finish(self.repo)[1])
        self.git("branch", "-D", session.load(self.repo)["last"]["branch"])
        self.configure(deliver="merge")
        self.start()
        self.write(session.LEDGER, json.dumps({"delete": ["old.py"]}), self.tree)
        session.commit(self.repo)
        self.assertIn("whole files were deleted", session.finish(self.repo)[1])

    def test_merge_waits_for_a_rebase(self):
        self.write("a.txt", "1\n")
        self.configure(deliver="merge")
        self.git("checkout", "-q", "-b", "side")
        self.write("a.txt", "2\n")
        self.commit("side")
        self.git("checkout", "-q", "main")
        self.write("a.txt", "3\n")
        self.commit("main")
        self.start()
        self.cut("never_called")
        session.commit(self.repo)
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("rebase", "side")
        self.assertIn("Not merged", session.finish(self.repo)[1])

    def test_pull_request_text_has_no_check_output(self):
        self.configure(checks=[{"cmd": '"%s" -m unittest discover -s tests' % sys.executable, "name": "test"},
                               {"cmd": '"%s" -c "raise SystemExit(\'secret-value\')"' % sys.executable, "name": "broken"}])
        s = self.start()
        self.assertIn("secret-value", session.write_report(s, (), "").read_text(encoding="utf-8") if s.update(added=0, removed=0) is None else "")
        self.assertNotIn("secret-value", session.write_report(s, (), "", public=True).read_text(encoding="utf-8"))


class UnfinishedTest(Case):
    """Code that looks dead on the base branch, but is in use in work that is not there yet."""

    def refused(self, words):
        self.start()
        self.cut("never_called")
        problems = "\n".join(session.commit(self.repo)["problems"])
        self.assertIn(words, problems)

    @unittest.skipIf(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, "every file is readable")
    def test_a_file_that_cannot_be_read(self):
        self.write("wip.py", "from calc import never_called\n")
        (self.repo / "wip.py").chmod(0)
        self.start()
        self.cut("never_called")
        with self.assertRaisesRegex(core.Stop, "wip.py cannot be read"):
            session.commit(self.repo)

    def test_new_file(self):
        self.write("wip.py", "from calc import never_called\n")
        self.refused("unfinished work (new file wip.py)")

    def test_other_branch(self):
        self.git("checkout", "-q", "-b", "feature")
        self.write("feature.py", "from calc import never_called\n")
        self.commit("feature")
        self.git("checkout", "-q", "main")
        self.refused("branch feature")

    def feature(self, *names):
        self.git("checkout", "-q", "-b", "feature")
        for name in names:
            self.write(name + ".py", "from calc import never_called\n")
            (self.repo / (name + ".png")).write_bytes(b"\x89PNG\0" + name.encode())
            self.commit(name)
        self.git("checkout", "-q", "main")

    def accepted(self):
        for name in ("one.py", "two.py"):  # the branch's code is gone again, only the branch is left
            if (self.repo / name).exists():
                (self.repo / name).unlink()
        self.write("calc.py", CALC + "\n\ndef later():\n    return 1\n")
        self.commit("later")
        self.start()
        self.cut("never_called")
        self.assertEqual(session.commit(self.repo)["problems"], [])

    def test_squash_merged_branch_is_finished(self):
        self.feature("one", "two")
        self.write("other.txt", "main moved on\n")
        self.commit("other")
        self.git("merge", "-q", "--squash", "feature")
        self.commit("squashed")
        self.accepted()

    def test_reverted_branch_is_unfinished(self):
        self.feature("one")
        self.git("merge", "-q", "--squash", "feature")
        self.commit("squashed (#7)")
        self.git("revert", "--no-edit", "HEAD")
        self.git("commit", "-q", "--amend", "-m", "not yet")
        self.refused("branch feature")
        session.abort(self.repo)
        self.write("more.txt", "another change in the same commit\n")
        self.git("add", "more.txt")
        self.git("commit", "-q", "--amend", "-m", 'Revert "squashed (#7)" (#8)')
        self.refused(" took back)")

    def test_a_merged_and_reverted_branch_can_return(self):
        self.feature("one")
        self.git("merge", "-q", "--no-ff", "-m", "Merge pull request #12 from me/feature", "feature")
        self.git("revert", "--no-edit", "-m", "1", "HEAD")
        self.refused(" took back)")

    def test_the_server_state_of_a_former_base(self):
        self.feature("one")
        for base in ("main", "develop"):  # and there is no server any more
            self.git("update-ref", "refs/nightprune/" + base, "feature")
        self.git("branch", "-D", "feature")
        self.start()
        self.cut("never_called")
        self.assertEqual(session.commit(self.repo)["problems"], [])
        self.assertEqual(self.git("for-each-ref", "refs/nightprune"), "")

    def test_a_revert_that_differs_a_little(self):
        self.feature("one")
        self.git("merge", "-q", "--squash", "feature")
        self.commit("Add one (#12)")
        whole = self.git("rev-parse", "HEAD")
        self.git("rm", "-q", "one.py")  # not one.png, so this is not the exact reverse
        self.git("commit", "-q", "-m", "first")
        for message in ('Revert "Add one" (#14)', 'revert "Add one"', "revert: Add one (#12), Add z (#11)", "fix: revert the page", "Back out\n\nThis reverts commits %s and 1234567." % whole,
                        "Reverts #11 and #12", "Reverted #12", "Roll back #12", "This reverts merge request !12", "Back out the page for now",
                        'ABC-12 Revert "Add one" and more', "[ABC-12] Revert one", "Prepare 1.2 (#15)\n\n* Revert \"Add one (#12)\"\n* More", "Prepare 1.2 (reverts #12)"):
            self.git("commit", "-q", "--amend", "-m", message)
            self.assertIn("never_called", " ".join(t for l, t in source.Unfinished(self.repo, "HEAD").texts if l.endswith(" took back")), message)
        self.refused(" took back)")
        session.abort(self.repo)
        self.git("commit", "-q", "--amend", "-m", "Make reversals easy")
        self.accepted()

    def test_work_in_a_merge_commit_is_unfinished(self):
        self.write("use.txt", "")
        self.commit("use")
        self.feature("one")
        self.git("cherry-pick", "feature")
        self.git("checkout", "-q", "feature")
        self.git("merge", "-q", "--no-commit", "--no-ff", "-X", "ours", "main")
        self.write("merged.py", "from calc import never_called\n")
        self.commit("merge by hand")
        self.git("checkout", "-q", "main")
        self.git("rm", "-q", "one.py")
        self.commit("gone")
        self.refused("branch feature")

    def test_branch_names_and_settings_that_confuse_git(self):
        self.git("config", "log.follow", "true")
        self.write("docs/a.txt", "a\n")
        self.commit("docs")
        self.feature("one")
        self.git("branch", "-m", "feature", "docs")
        self.refused("branch docs")

    def test_partly_merged_branch_is_unfinished(self):
        self.feature("one", "two")
        self.git("cherry-pick", "feature~1")
        self.refused("branch feature")

    def test_a_mention_in_the_readme_changes_nothing(self):
        self.write("README.md", "Use never_called() to double a number.\n")
        self.commit("readme")
        self.write("wip.py", "from calc import never_called\n")
        self.refused("unfinished work")

    def test_new_file_that_is_no_source_code(self):
        self.write("deploy.sh", "python3 -c 'import calc; calc.never_called(1)'\n")
        self.refused("new file deploy.sh")

    def test_other_worktree(self):
        other = self.tmp / "other"
        self.git("worktree", "add", "-q", "--detach", str(other))
        self.write("calc_user.py", "from calc import never_called\n", other)
        self.refused("new file calc_user.py in ")

    def test_stash(self):
        self.write("calc.py", CALC + "\nprint(never_called(1))\n")
        self.git("stash", "-q")
        self.refused("stash@{0}")

    def test_new_file_in_a_stash(self):
        self.write("wip.py", "from calc import never_called\n")
        self.git("stash", "-q", "-u")
        self.refused("stash@{0}")

    def test_work_that_appears_while_the_session_is_open(self):
        self.start()
        self.write("late.py", "from calc import never_called\n")
        self.cut("never_called")
        self.assertIn("new file late.py", session.commit(self.repo)["problems"][0])

    def test_deleted_file(self):
        self.write("report_builder.py", "def build():\n    pass\n")
        self.commit("report")
        self.write("wip.py", "import report_builder\n")
        self.start()
        self.write(session.LEDGER, json.dumps({"delete": ["report_builder.py"]}), self.tree)
        self.assertIn("unfinished work names it (new file wip.py)", session.commit(self.repo)["problems"][0])

    def test_names_that_every_program_has_do_not_block(self):
        dead = "class Old:\n    def __init__(self):\n        pass\n\n    def run(self):\n        pass\n\n\ndef main():\n    pass\n"
        self.write("legacy.py", dead)
        self.commit("legacy")
        self.write("wip.py", "import subprocess\n\n\nclass New:\n    def __init__(self):\n        subprocess.run([])\n\n\ndef main():\n    pass\n")
        self.start()
        self.write(session.LEDGER, json.dumps({"delete": ["legacy.py"]}), self.tree)
        self.assertEqual(session.commit(self.repo)["problems"], [])

    def test_ordinary_names_that_can_be_imported_stay_protected(self):
        self.write("web.py", "def handler():\n    return 1\n")
        self.commit("web")
        self.write("wip.py", "from web import handler\n")
        self.start()
        self.write("web.py", "", self.tree)
        self.assertIn("`handler` is used by unfinished work", "\n".join(session.commit(self.repo)["problems"]))

    def test_ordinary_words_do_not_block(self):
        self.write("calc.py", CALC.replace("def never_called(a):", "def never_called(a):\n    # the result for an invoice\n    result = 1"))
        self.commit("comment")
        self.write("chart.py", "def draw(invoice):\n    result = invoice\n    return result  # the chart\n")
        self.start()
        self.cut("never_called")
        self.assertEqual(session.commit(self.repo)["problems"], [])


class NightlyTest(Case):
    """`agents.ask` is replaced by a function that edits the worktree the way an agent would."""

    def run_with(self, *steps):
        todo = list(steps)

        def ask(name, prompt, folder, timeout):
            self.tree = Path(folder)
            if todo:
                todo.pop(0)(prompt)
            return core.Result(0, "done", 0.1)
        with mock.patch.object(agents, "ask", ask), mock.patch.object(agents, "pick", lambda name=None: "claude"):
            return nightly.nightly([str(self.repo)])[0]

    def test_rejected_round_is_repaired(self):
        def bad(prompt):
            self.assertIn("`never_called` named nowhere else", prompt)
            self.cut("never_called", "add")

        def repair(prompt):
            self.assertIn("## Repair", prompt)
            full = self.tree / "calc.py"
            full.write_text("def add(a, b):\n    return a + b\n\n\n" + full.read_text())
        result = self.run_with(bad, repair)
        self.assertTrue(result["result"].startswith("Ready"), result)
        self.assertIn("other_dead", self.git("show", session.load(self.repo)["last"]["tip"] + ":calc.py"))

    def test_agent_hears_about_unfinished_work_first(self):
        self.write("wip.py", "from calc import never_called\n")

        def step(prompt):
            self.assertIn("Unfinished work uses these, so leave them: `never_called`", prompt)
            self.assertNotIn("`never_called` named nowhere else", prompt)
            self.cut("other_dead")
        self.assertTrue(self.run_with(step)["result"].startswith("Ready"))

    def test_hopeless_round_is_thrown_away(self):
        result = self.run_with(*[lambda p: self.cut("add")] * 9)
        self.assertIn("Nothing was changed", result["result"])
        self.assertIn("thrown away", result["result"])
        self.assertEqual(self.git("branch", "--list", "nightprune/*"), "")

    def test_quiet_night_is_not_repeated(self):
        self.assertIn("Nothing was changed", self.run_with()["result"])
        self.assertIn("Nothing new since the last run", self.run_with()["result"])

    def test_agent_failure_keeps_verified_commits(self):
        calls = []

        def ask(name, prompt, folder, timeout):
            self.tree = Path(folder)
            calls.append(prompt)
            if len(calls) > 1:
                return core.Result(1, "usage limit reached", 0.1)
            self.cut("never_called")
            return core.Result(0, "", 0.1)
        with mock.patch.object(agents, "ask", ask), mock.patch.object(agents, "pick", lambda name=None: "claude"):
            result = nightly.nightly([str(self.repo)])[0]
        self.assertTrue(result["result"].startswith("Ready"))
        self.assertIn("usage limit reached", result["result"])

    def test_one_broken_project_does_not_stop_the_rest(self):
        with mock.patch.object(agents, "ask", lambda *a: core.Result(0, "", 0.1)), mock.patch.object(agents, "pick", lambda name=None: "claude"):
            results = nightly.nightly([str(self.tmp / "missing"), str(self.repo)])
        self.assertIn("is not a folder", results[0]["result"])
        self.assertIn("Nothing was changed", results[1]["result"])

    def test_silent_agent_is_reported_without_touching_projects(self):
        core.save_settings({"projects": [str(self.repo)], "agent": None})
        core.write_json(core.home() / "last-run.json", {"started": 0, "results": []})
        told = []
        with mock.patch.object(agents, "pick", lambda name=None: "claude"), mock.patch.object(nightly, "notify", told.append), \
                mock.patch.object(agents, "ping", lambda name: (False, "not logged in")), mock.patch.object(nightly.time, "sleep", lambda s: None):
            result = nightly.nightly(if_due=True)[0]
        self.assertIn("claude does not answer: not logged in", result["result"])
        self.assertEqual(told, ["No run tonight. claude does not answer: not logged in"])
        core.write_json(core.home() / "last-run.json", {"started": 0, "results": []})
        with mock.patch.object(agents, "pick", lambda name=None: "claude"), mock.patch.object(nightly, "notify", told.append), \
                mock.patch.object(agents, "ping", lambda name: (True, "")), mock.patch.object(nightly, "blocked", lambda p: True):
            nightly.nightly(if_due=True)
        self.assertEqual(told[1:], ["Not allowed to read: app"])
        self.assertEqual(self.git("branch", "--list", "nightprune/*"), "")

    @unittest.skipUnless(hasattr(os, "nice"), "Task Scheduler sets the priority")
    def test_the_scheduled_run_lets_other_programs_go_first(self):
        with mock.patch.object(agents, "pick", lambda name=None: "claude"), mock.patch.object(nightly.os, "nice") as nice:
            nightly.nightly([])
            nice.assert_not_called()
            core.write_json(core.home() / "last-run.json", {"started": 0, "results": []})
            nightly.nightly(if_due=True)
            nice.assert_called_once_with(10)

    def test_due(self):
        at = lambda *a: datetime.datetime(2027, 1, *a)
        slot = at(2, 4, 17).timestamp()
        self.assertFalse(nightly.due("04:17", at(1, 12, 0).timestamp(), at(2, 3, 0)))
        self.assertTrue(nightly.due("04:17", at(1, 12, 0).timestamp(), at(2, 9, 0)))  # the machine was off at 04:17
        self.assertFalse(nightly.due("04:17", slot + 5, at(2, 9, 0)))
        self.assertEqual(nightly.due("01:30", at(1, 1, 31).timestamp(), at(1, 1, 45).replace(fold=1)), False)

    def test_inactive_project_is_skipped(self):
        self.assertIsNone(nightly.skip_reason(self.repo, 14))
        with mock.patch.object(nightly.time, "time", lambda: datetime.datetime(2100, 1, 1).timestamp()):
            self.assertIn("no commit in the last 14 days", nightly.skip_reason(self.repo, 14))


    def test_repair_sees_the_old_code(self):
        def repair(prompt):
            self.assertIn("-def add(a, b):", prompt)
        self.run_with(lambda p: self.cut("add"), repair)

    def test_last_run_is_written_as_it_goes(self):
        core.save_settings({"projects": [str(self.repo), str(self.tmp / "gone")], "agent": None})
        seen = []

        def prune(path, agent):
            seen.append(core.read_json(core.home() / "last-run.json", {}))
            return "Nothing was changed.", None
        with mock.patch.object(nightly, "prune", prune), mock.patch.object(agents, "pick", lambda name=None: "claude"):
            nightly.nightly()
        self.assertFalse(seen[0]["finished"])
        last = core.read_json(core.home() / "last-run.json", {})
        self.assertTrue(last["finished"])
        self.assertEqual(last["results"][1]["result"], "the folder is gone.")


class CommandTest(Case):
    """The real command line in its own process."""

    def cli(self, *args, **kw):
        cmd = [sys.executable, str(ROOT / "skills/nightprune/scripts/nightprune.py")] + list(args)
        return subprocess.Popen(cmd, cwd=str(self.repo), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)

    def ok(self, *args, code=0, **kw):
        p = self.cli(*args, **kw)
        out = p.communicate()[0].decode("utf-8").replace("\r\n", "\n")
        self.assertEqual(p.returncode, code, out)
        return out

    def test_clean_now(self):
        out = self.ok("start")
        data = json.loads(out[out.index("{\n"):])
        self.assertEqual((data["can_edit"], data["editable_languages"], data["used_by_unfinished_work"]), (True, ["python"], []))
        self.assertIn("never_called", Path(data["leads_file"]).read_text(encoding="utf-8"))
        self.tree = Path(data["worktree"])
        self.cut("never_called")
        self.assertIn('"ok": true', self.ok("commit", "-m", "refactor: 정리"))
        self.assertIn("Ready on nightprune/", self.ok("finish", env=dict(os.environ, PYTHONIOENCODING="cp1252")))
        self.assertIn("none yet", self.ok("status"))

    def test_errors_and_abort(self):
        self.assertIn("No open session", self.ok("commit", code=2))
        self.ok("start")
        self.assertIn("Session thrown away", self.ok("abort"))
        self.assertIn("No open session", self.ok("abort"))

    def test_projects(self):
        self.write("broken/.git/HEAD", "nonsense", self.tmp)
        self.assertIn("skipped:", self.ok("projects", "discover", str(self.tmp)))
        self.assertIn(str(self.repo), self.ok("projects", "add", str(self.repo)))
        self.assertIn("(registered)", self.ok("projects", "discover", str(self.tmp)))
        self.assertIn("is not registered", self.ok("projects", "remove", str(self.tmp / "other"), code=2))
        self.assertIn("No projects", self.ok("projects", "remove", str(self.repo / "tests")))
        core.save_settings({"projects": [str(self.tmp / "gone")]})
        self.assertIn("No projects", self.ok("projects", "remove", str(self.tmp / "gone")))

    def test_settings_written_by_hand(self):
        core.write_json(core.home() / "config.json", {"max_usd": 2})
        (core.home() / "last-run.json").write_text("")
        self.assertIn("none yet", self.ok("status"))
        self.ok("projects", "add")
        self.assertEqual(core.settings()["max_usd"], 2)

    def test_nightly_run_is_not_disturbed(self):
        session.start(self.repo, unattended=True)
        with nightly.Lock():
            for command in ("start", "commit", "finish", "abort"):
                self.assertIn("A nightly run is working on this project", self.ok(command, code=2))
        self.assertIn("Session thrown away", self.ok("abort"))

    def test_git_variables_of_a_hook_are_ignored(self):
        env = dict(os.environ, GIT_DIR=str(self.repo / ".git"), GIT_INDEX_FILE=str(self.repo / ".git/index"))
        out = self.ok("start", env=env)
        self.tree = Path(json.loads(out[out.index("{\n"):])["worktree"])
        self.cut("never_called")
        before = self.git("rev-parse", "main")
        self.ok("commit", env=env)
        self.assertEqual(self.git("rev-parse", "main"), before)
        self.assertEqual(self.git("status", "--porcelain"), "")

    @unittest.skipIf(os.name == "nt", "Windows has no SIGTERM")
    def test_a_killed_commit_leaves_no_canary(self):
        flag = self.tmp / "running"
        # Hangs as soon as calc.py is broken on purpose after the session has started.
        self.write("check.py", "import sys, time\nfrom pathlib import Path\ntry:\n    import calc\nexcept SyntaxError:\n    if Path(%r).exists():\n"
                               "        Path(%r).write_text('x')\n        time.sleep(60)\n    sys.exit(1)\n" % (str(self.tmp / "armed"), str(flag)))
        self.configure(checks=['"%s" check.py' % sys.executable])
        self.start()
        self.cut("never_called")
        (self.tmp / "armed").write_text("")
        p = self.cli("commit")
        deadline = time.time() + 30
        while not flag.exists() and time.time() < deadline:
            time.sleep(0.1)
        p.terminate()
        p.communicate()
        self.assertEqual(p.returncode, 143)
        self.assertNotIn("canary", (self.tree / "calc.py").read_text())

    def test_leftover_canary_is_removed(self):
        self.start()
        self.cut("never_called")
        full = self.tree / "calc.py"
        full.write_bytes(guard.CANARY.encode("utf-8") + full.read_bytes())
        self.assertEqual(session.commit(self.repo)["problems"], [])
        self.assertNotIn("canary", self.git("show", session.load(self.repo)["session"]["branch"] + ":calc.py"))

    def test_installer(self):
        env = dict(os.environ, HOME=str(self.tmp), USERPROFILE=str(self.tmp), CLAUDE_CONFIG_DIR="")
        run = lambda *a: subprocess.run([sys.executable, str(ROOT / "install.py")] + list(a), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        folder = self.tmp / ".agents/skills/nightprune"
        job = core.home() / "skill"
        self.assertEqual(run().returncode, 0)
        if os.name != "nt":  # one skills folder linked to the other
            shutil.rmtree(str(self.tmp / ".claude/skills"))
            os.symlink("../.agents/skills", str(self.tmp / ".claude/skills"))
            for args in ((), (), ("--remove",), ()):
                self.assertEqual(run(*args).returncode, 0)
        shutil.copytree(str(folder), str(job))
        (job / "SKILL.md").write_text("---\nname: nightprune\n---\nold")
        self.assertIn(b"daily job's copy", run().stdout)
        self.assertNotIn("old", (job / "SKILL.md").read_text(encoding="utf-8")[-4:])
        self.assertIn(b"schedule remove", run("--remove").stdout)
        self.assertFalse(folder.exists())
        self.write(".agents/skills/nightprune/SKILL.md", "name: something else", self.tmp)
        self.assertNotEqual(run().returncode, 0)


class PartsTest(Case):
    def test_candidates(self):
        names = {(c["name"], c["why"]) for c in source.Tree(self.repo).candidates()}
        self.assertEqual(names, {("add", "only tests or documentation name it"), ("never_called", "named nowhere else"), ("other_dead", "named nowhere else")})

    def test_definitions_per_language(self):
        samples = {"a.ts": "export const alpha = 1;", "b.go": "func (s *S) alpha() {", "c.rs": "pub fn alpha() {", "d.swift": "  func alpha() {",
                   "e.kt": "  fun alpha() {", "F.java": "  private static int alpha(int x) {", "g.dart": "  void alpha() {",
                   "h.php": "function alpha() {", "i.rb": "  def alpha", "J.cs": "  private int alpha(int x) {", "k.py": "alpha = 1",
                   "l.kt": "fun LocalDate.alpha() = 1", "m.kt": "enum class alpha { A }", "n.rs": "pub const fn alpha() {", "o.js": "  alpha(x) {"}
        for path, line in samples.items():
            m = source.DEFINITION[source.language(path)].search(line)
            self.assertTrue(m and "alpha" in m.groups(), path)

    def test_typescript_members(self):
        text = """export class Orders {
  constructor(private db: Db) {}
  total(): number {
    return this.rows.map((r) => {
      return r;
    });
  }
  public refund(id: string) {}
  async cancel(id: string, done: () => void): Promise<void> {
    setTimeout(() => {
    }, 1);
    register(
      "a",
    );
    describe("x", function () {
    });
  }
  handler = async (e: Event) => {
  };
  updateMany(
    ids: string[],
  ): Promise<number> {
  }
}
"""
        self.assertEqual(set(source.definitions("/** @type {X} */ const a = 1\n/* function b */\n", "js")), {"a"})
        self.assertEqual(source.definitions(text, "js"), {"Orders": {None}, **{n: {"Orders"} for n in ("total", "refund", "cancel", "handler", "updateMany")}})

    @unittest.skipIf(os.name == "nt", "modes of files")
    def test_remove_tree_opens_what_is_closed_and_leaves_links_alone(self):
        outside = self.tmp / "outside"
        outside.write_text("x")
        outside.chmod(0o644)
        for mode in (0o555, 0):
            folder = self.tmp / "gone/inner"
            folder.mkdir(parents=True)
            (folder / "file").write_text("x")
            (folder / "link").symlink_to(outside)
            folder.chmod(mode)
            self.assertTrue(core.remove_tree(self.tmp / "gone"), oct(mode))
            self.assertEqual(outside.stat().st_mode & 0o777, 0o644)
        inner = self.tmp / "gone/a/b/c"
        inner.mkdir(parents=True)
        os.link(str(outside), str(inner / "same"))
        inner.chmod(0o555)
        for folder in (inner.parent, inner.parent.parent):
            folder.chmod(0)
        self.assertTrue(core.remove_tree(self.tmp / "gone"))
        self.assertEqual(outside.stat().st_mode & 0o777, 0o644)
        deep = os.path.join(str(self.tmp / "gone"), *["d"] * 380)
        os.makedirs(deep)
        while len(deep) > len(str(self.tmp / "gone")):
            os.chmod(deep, 0)
            deep = os.path.dirname(deep)
        self.assertTrue(core.remove_tree(self.tmp / "gone"))

    def test_renamed_imports(self):
        for text in ("import { a as plus } from 'x'", "import {\r\n  b,\r\n  a as plus,\r\n} from 'x'", "from x import (b,\n    a as plus)", "import x.y as plus",
                     "import * as plus from 'x'", "from x import b, \\\n    a as plus"):
            self.assertTrue(source.renamed_import("plus", text), text)
        for text in ("import calc\n\n# the same result as plus\n", "import calc  # the same as plus", "import x\nwith x.y() as plus:\n", "import a.B\n\nval x = y as plus\n",
                     "select a\nfrom trades\n\nselect sum(a) as plus from t", "import { a as plusone } from 'x'", "import { a as plus$ } from 'x'", "use this module as plus"):
            self.assertFalse(source.renamed_import("plus", text), text)
        self.assertFalse(source.renamed_import("plus", "def f():\n    from x import a as plus\n"))  # counts only inside f
        began = time.process_time()
        source.renamed_import("plus", "import,2021,7,tonnes\n" * 50000 + "import { a, b\n" * 5000)
        self.assertLess(time.process_time() - began, 20)  # 0.3 s on a laptop, 2 s on a loaded Windows runner, minutes if every import rescans the text

    def leftovers(self, lost="calc.js", was="function addUp() {}\naddUp(1);\n", unsure=False, **files):
        for name, text in files.items():
            self.write(name.replace("__", "/").replace("_", "."), text)
        self.git("add", "-A")
        return guard.leftovers(source.Tree(self.repo), {"addUp": lost}, {lost: was})[unsure]

    def test_an_import_from_the_file_that_lost_the_name(self):
        """Another file that defines the name does not help, so the user gets to see it."""
        uses = "import { addUp } from '%s';\naddUp(1);\n"
        self.write("lib/other.js", "export function addUp() {}\n")
        for module, seen in (("./calc.js", 1), ("./calc", 1), ("@/calc", 1), ("./lib/other.js", 0), ("@/lib/other", 0), ("mathlib", 0), ("@x/lib/calc", 0)):
            self.assertEqual(self.leftovers(unsure=True, calc_js="x();\n", app_js=uses % module), {"addUp": ["app.js"]} if seen else {}, module)
            self.assertEqual(self.leftovers(), {}, module)
        self.write("app.js", uses % "./calc.js")
        for text in ("export { addUp } from './lib/other.js';\n", "export * from './lib/other.js';\n", "import { addUp } from './lib/other.js';\nexport { addUp };\n",
                     "export { default } from './lib/other.js';\n", "const a = require('./lib/other');\nmodule.exports = { ...a };\n", "exports.addUp = require('./lib/other').addUp;\n"):
            self.assertEqual(self.leftovers(unsure=True, calc_js=text), {}, text)
        self.assertEqual(self.leftovers(unsure=True, calc_js="import { addUp } from './lib/other.js';\naddUp(1);\n"), {"addUp": ["app.js"]})

    def test_a_python_import_from_the_file_that_lost_the_name(self):
        self.write("pkg/other.py", "def addUp():\n    pass\n")
        self.write("b/app/rows.py", "def addUp():\n    pass\n")
        for lost, user, text, seen in (
                ("pkg/rows.py", "pkg/app.py", "from .rows import addUp", 1), ("pkg/rows.py", "app.py", "from pkg.rows import addUp", 1),
                ("lib/pkg/rows.py", "app.py", "from pkg.rows import addUp", 1), ("pkg/rows.py", "pkg/sub/app.py", "from ..rows import addUp", 1),
                ("pkg/__init__.py", "pkg/app.py", "from . import addUp", 1), ("pkg/__init__.py", "app.py", "from pkg import addUp", 1),
                ("pkg/rows.py", "app.py", "from pkg.other import addUp", 0), ("rows.py", "app.py", "from arrows import addUp", 0),
                ("core/rows.py", "app.py", "from django.utils.rows import addUp", 0), ("a/app/rows.py", "b/app/main.py", "from app.rows import addUp", 0),
                ("a/app/rows.py", "a/app/main.py", "from app.rows import addUp", 1)):
            self.write(lost, "x = 1\n")
            self.write(user, text + "\n")
            self.assertEqual(self.leftovers(lost=lost, was="def addUp():\n    pass\n", unsure=True), {"addUp": [user]} if seen else {}, text)
            self.assertEqual(self.leftovers(lost=lost, was="def addUp():\n    pass\n"), {}, text)
            (self.repo / user).unlink()
            (self.repo / lost).unlink()

    def test_a_library_in_the_project_defines_its_names(self):
        self.assertEqual(self.leftovers(vendor__sums_js="function addUp() {}\n", app_js="addUp(1);\n"), {})

    def test_a_member_that_an_import_does_not_replace(self):
        for text in ("import { format as addUp } from './x.js';\nclass View {\n  title() {\n    return this.addUp(1);\n  }\n}\n", "import { format as addUp } from './x.js';\naddUp(1);\n"):
            self.assertEqual(self.leftovers(calc_js=text), {"addUp": ["calc.js"]} if "this" in text else {})

    def test_bundles_that_import_each_other(self):
        self.write("dist/calc.js", "export function addUp() {}\n")
        self.assertEqual(self.leftovers(lost="src/calc.js", dist__index_js="export { addUp } from './calc.js';\n"), {})

    def test_a_local_variable_in_the_file_that_lost_the_name(self):
        calc = "import { sum as addUp } from './sum.js';\nfunction label() {\n  const addUp = 1;\n  return addUp;\n}\n"
        self.assertEqual(self.leftovers(was=calc + "class Cart {\n  addUp() {\n  }\n}\n", calc_js=calc, app_js="new Cart().addUp();\n"), {"addUp": ["app.js"]})

    def test_a_renamed_import_in_an_indented_script(self):
        was = "<script>\n  function addUp(d) {\n  }\n  addUp(1);\n</script>\n"
        text = "<script>\n  import { sum as addUp } from './sum.js';\n  addUp(1);\n</script>\n"
        self.assertEqual(self.leftovers(lost="App.svelte", was=was, App_svelte=text), {})

    def test_an_import_from_a_large_file(self):
        rows = "".join("const street%d = %d;\n" % (i, i) for i in range(50000))
        self.assertEqual(self.leftovers(rows_js=rows + "export function addUp() {}\n", app_js="import { addUp } from './rows.js';\naddUp(1);\n"), {})

    def test_a_new_name_in_one_file_says_nothing_about_others(self):
        self.assertEqual(self.leftovers(other_js="import { plus as addUp } from 'mathlib';\naddUp(1);\n", app_js="import { addUp } from './calc.js';\naddUp(1);\n"),
                         {"addUp": ["app.js", "other.js"]})

    def test_a_fallback_import_is_a_use(self):
        self.assertEqual(self.leftovers(app_js="import { addUp } from './calc.js';\nimport { sum as addUp } from './slow.js';\naddUp(1);\n"), {"addUp": ["app.js"]})

    def test_the_file_that_had_its_own_copy(self):
        self.assertEqual(self.leftovers(calc_js="import { sum as addUp } from './sum.js';\naddUp(1);\n"), {})

    def test_a_script_in_a_build_folder_is_a_use(self):
        self.assertEqual(self.leftovers(build__pack_js="const { addUp } = require('../calc.js');\naddUp(1);\n"), {"addUp": ["build/pack.js"]})

    def test_a_bundle_defines_nothing(self):
        self.assertEqual(self.leftovers(dist__bundle_js="function addUp() {}\naddUp();\n", app_js="import { addUp } from './calc.js';\naddUp(1);\n"), {"addUp": ["app.js"]})

    def test_no_leads_from_a_huge_file(self):
        self.write("schema.py", "".join("class Query%dArguments:\n    pass\n\n\n" % i for i in range(30000)))
        self.commit("schema")
        self.assertEqual({c["path"] for c in source.Tree(self.repo).candidates() if c["name"]}, {"calc.py"})

    def test_pages_and_start_scripts_count_as_use(self):
        self.write("package.json", json.dumps({"main": "index.js", "scripts": {"start": "node --inspect server"}}))
        self.write("index.js", "module.exports = 1;\n")
        self.write("server.js", "console.log(1);\n")
        self.write("src/Chart.jsx", "export const Chart = 1;\n")
        self.write("src/Table.jsx", "export const Table = 1;\n")
        self.write("docs/intro.mdx", "import { Chart } from '../src/Chart'\n\n<Chart />\n")
        self.write("docs/more.md", "import { Table } from '../src/Table'\n\nThe never_called function.\n")
        self.commit("site")
        tree = source.Tree(self.repo)
        for path, user in (("index.js", "package.json"), ("server.js", "package.json"), ("src/Chart.jsx", "docs/intro.mdx"), ("src/Table.jsx", "docs/more.md")):
            self.assertEqual(tree.mentions_of_file(path)[0], [user])
        self.assertFalse({"Chart", "Table"} & {c["name"] for c in tree.candidates()})

    def test_tests_run(self):
        for text, count in (("5 passed in 0.1s", 5), ("Ran 7 tests in 0.0s", 7), ("00:01 +1: a\n00:02 +2: b\n00:02 +3: c", 3), ("ℹ pass 3\nℹ fail 0", 3), ("  12 passing (3s)", 12),
                            ("test result: ok. 2 passed; 0 failed\ntest result: ok. 4 passed; 0 failed", 6), ("nothing", 0)):
            self.assertEqual(checks.tests_run(text), count, text)

    def test_detects_node_scripts_and_package_manager(self):
        self.write("package.json", json.dumps({"scripts": {"test": "vitest", "lint": "eslint .", "build": "vite build"}}))
        self.write("pnpm-lock.yaml", "")
        self.commit("node")
        found = {c["name"]: c["cmd"] for c in checks.detect(self.repo)}
        self.assertEqual(found["test"], ["pnpm", "run", "test"])
        self.assertIn("unittest", found)

    def test_npm_placeholder_is_not_a_test(self):
        self.write("package.json", json.dumps({"scripts": {"test": 'echo "Error: no test specified" && exit 1'}}))
        self.commit("node")
        self.assertNotIn("test", [c["name"] for c in checks.detect(self.repo)])

    def test_installed_dependencies_reach_the_worktree(self):
        self.write(".gitignore", "node_modules\nsecret.env\n")
        self.commit("ignore")
        self.write("node_modules/dep/index.js", "x")
        self.write("secret.env", "KEY=1")
        self.start()
        self.assertTrue((self.tree / "node_modules/dep/index.js").exists())
        self.assertFalse((self.tree / "secret.env").exists())

    def test_timeout_stops_the_whole_process_tree(self):
        flag = self.tmp / "late"
        code = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',%r]); time.sleep(30)" % (
            "import time,pathlib; time.sleep(3); pathlib.Path(%r).write_text('x')" % str(flag))
        result = core.run([sys.executable, "-c", code], self.tmp, timeout=1)
        self.assertTrue(result.timed_out)
        time.sleep(3)
        self.assertFalse(flag.exists())

    def names(self):
        return {c["name"]: c for c in checks.detect(self.repo)}

    def test_each_folder_has_its_own_checks(self):
        self.write("api/package.json", json.dumps({"scripts": {"test": "jest --watchAll=false"}}))
        self.write("web/package.json", json.dumps({"scripts": {"test": "vitest --watch false", "start": "vite"}}))
        self.write("lib/package.json", json.dumps({"scripts": {"test": "jest --watch", "check": "biome check"}}))
        self.write("worker/requirements.txt", "")
        self.write("worker/tests/test_pack.py", TEST)
        self.commit("folders")
        self.assertEqual(set(self.names()), {"api: test", "web: test", "lib: check", "unittest", "worker: unittest"})

    def test_workspace_packages_fill_the_gaps_of_the_root(self):
        self.write("package.json", json.dumps({"workspaces": ["packages/*"], "scripts": {"typecheck": "tsc -b"}}))
        self.write("packages/core/package.json", json.dumps({"scripts": {"test": "vitest run", "typecheck": "tsc"}}))
        self.commit("workspace")
        self.assertEqual(set(self.names()), {"typecheck", "packages/core: test", "unittest"})

    def test_django(self):
        self.write("site/manage.py", "")
        self.write("site/orders/tests.py", "from django.test import TestCase\n")
        self.commit("django")
        with mock.patch.object(checks, "python_command", lambda *a: [sys.executable, "-S"]):  # without pytest
            found = self.names()
        self.assertEqual(found["site: django"]["cmd"][-2:], ["manage.py", "test"])
        self.assertTrue(source.is_test("site/orders/tests.py"))

    def test_unittest_folders(self):
        for path in ("unit/test_a.py", "integration/test_b.py", "package/__init__.py", "package/test_c.py"):
            self.write("more/tests/" + path, TEST if path.endswith(("a.py", "b.py", "c.py")) else "")
        self.write("more/setup.py", "")
        self.commit("tests")
        with mock.patch.object(checks, "python_command", lambda *a: [sys.executable, "-S"]):
            found = {n: c["cmd"][-1] for n, c in self.names().items() if n.startswith("more")}
        self.assertEqual(sorted(found.values()), ["tests/integration", "tests/package", "tests/unit"])

    @unittest.skipIf(os.name == "nt", "gradlew.bat needs no execute bit")
    def test_wrappers_run_without_the_execute_bit(self):
        self.write("gradlew", "echo $2\n")
        self.write("app/src/main/AndroidManifest.xml", "")
        self.commit("android")
        found = self.names()
        self.assertTrue(checks.run_check(found["gradle assembleDebug"], self.repo, 30)["ok"])
        self.assertIn("gradle testDebugUnitTest", found)

    def test_tsc_looks_into_the_projects_of_an_empty_root(self):
        self.write("node_modules/.bin/tsc" + (".cmd" if core.WINDOWS else ""), "")
        asked = lambda: [argv[argv.index("-p") + 1] for name, argv, _ in leads.commands(self.repo) if name == "tsc"]
        self.write("tsconfig.json", '{"include": ["src"], "references": [{"path": "./lib"}]}')
        self.assertEqual(asked(), ["tsconfig.json"])
        self.write("tsconfig.app.json", "{}")
        self.write("lib/tsconfig.json", '{"files": [], "references": [{"path": "./tsconfig.lib.json"}, {"path": ".."}]}')
        self.write("lib/tsconfig.lib.json", "{}")
        self.write("tsconfig.json", '{\n  "$schema": "https://json.schemastore.org/tsconfig",\n  "files": [],\n  "references": [{ "path": "./tsconfig.app.json" }, { "path": "./lib" },\n'
                                    '    // { "path": "./old" }\n    { "path": "./gone" }]\n}')
        self.assertEqual(asked(), ["tsconfig.json", "tsconfig.app.json", "lib/tsconfig.json", "lib/tsconfig.lib.json"])

    @unittest.skipIf(os.name == "nt", "launchers on Windows hold the path in a binary")
    def test_copied_environment_does_not_point_at_the_original(self):
        self.write(".gitignore", ".venv\n")
        self.commit("ignore")
        self.write(".venv/bin/pip", "#!%s/.venv/bin/python\n" % self.repo)
        self.start()
        self.assertEqual((self.tree / ".venv/bin/pip").read_text(), "#!%s/.venv/bin/python\n" % self.tree)
        self.assertIn(str(self.repo), (self.repo / ".venv/bin/pip").read_text())

    def test_virtual_environment_that_git_does_not_ignore(self):
        self.write(".venv/lib/x.py", "never_called = 1\n")
        s = self.start()
        self.assertTrue((self.tree / ".venv/lib/x.py").exists())
        self.assertEqual(s["untracked"], [])
        self.cut("never_called")
        self.assertEqual(session.commit(self.repo)["problems"], [])

    def test_files_that_a_platform_or_framework_loads(self):
        self.write("src/Button.ios.js", "export default 1;\n")
        self.write("src/App.js", "import B from './Button';\n")
        self.write("src/user.service.ts", "export const x = 1;\n")
        self.write("src/user.module.ts", "export const y = 1;\n")
        self.write("src/Card.tsx", "export const z = 1;\n")
        self.write("src/card.css", ".Card { color: red }\n")
        self.write("src/Main.ts", "import './user.module';\n")
        self.commit("files")
        tree = source.Tree(self.repo)
        self.assertEqual(tree.mentions_of_file("src/Button.ios.js")[0], ["src/App.js"])
        self.assertEqual(tree.mentions_of_file("src/user.service.ts")[0], [])
        self.assertEqual(tree.mentions_of_file("src/Card.tsx")[0], [])
        self.assertFalse(set(tree.editable()) & {"wait_linux.go"})

    def test_a_package_can_have_the_same_name(self):
        used = lambda text, path="src/dates.ts": source.is_used("format", text, path)
        self.assertFalse(used("import {\n  format,\n} from 'date-fns';\nformat(x);\n"))
        self.assertTrue(used("import {\n  format,\n} from './dates';\n"))
        self.assertTrue(used("const { format } = require('../dates');\n"))
        self.assertTrue(used("format(x);\n"))
        self.assertFalse(used("x.format(1);\n"))
        self.assertFalse(used("from babel.dates import format\nformat(1)\n", "shop/money.py"))
        self.assertTrue(used("from shop.money import (\n    format,\n)\n", "shop/money.py"))
        self.assertTrue(source.is_used("refund_total", "prices.refund_total(1)", "prices.py"))

    def test_no_leads_where_a_framework_calls(self):
        self.write("forms.py", "class F:\n    def clean_email(self):\n        pass\n\n    def really_dead(self):\n        pass\n")
        self.write("docs/conf.py", "html_theme = 'x'\n")
        self.write("db/knex_migrations/20230816_uptime.js", "exports.up = 1;\n")
        self.write("src/queue.ts", "// The `async` function turns a throw into a rejection.\n/** A class\n * of its own */\nrun(); // the function below\n")
        self.commit("framework")
        found = source.Tree(self.repo).candidates()
        self.assertEqual({c["name"] or c["path"] for c in found} - {"add", "never_called", "other_dead"}, {"really_dead", "forms.py", "src/queue.ts"})

    def test_export_lists_are_no_use(self):
        self.write("src/a.js", "function used() {}\nfunction unusedOne() {}\nmodule.exports = { used, unusedOne };\n")
        self.write("src/b.js", "const { used } = require('./a');\nused();\n")
        self.commit("lists")
        names = {c["name"] for c in source.Tree(self.repo).candidates()}
        self.assertIn("unusedOne", names)
        self.assertNotIn("used", names)

    def test_wrong_setting_types_are_named(self):
        for bad in ({"checks": "npm test"}, {"copy": ".env"}, {"max_files": "20"}, {"deliver": "push"}, {"keep": [1]},
                    {"checks": [{"command": "npm test"}]}, {"checks": [["npm", "test"]]}):
            self.write(".nightprune.json", json.dumps(bad))
            with self.assertRaises(core.Stop) as stop:
                core.project_config(self.repo)
            self.assertIn(list(bad)[0].rstrip("s"), str(stop.exception))

    def test_bad_settings_are_named(self):
        self.write(".nightprune.json", '{"kep": []}')
        with self.assertRaises(core.Stop) as stop:
            core.project_config(self.repo)
        self.assertIn("kep", str(stop.exception))

    def test_agent_does_not_inherit_the_calling_session(self):
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "x", "CLAUDE_CONFIG_DIR": "/c"}):
            env = agents.agent_env("claude")
        self.assertNotIn("CLAUDECODE", env)
        self.assertNotIn("CLAUDE_CODE_SESSION_ID", env)
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], "/c")

    def test_daily_job_reports_folders_it_cannot_read(self):
        core.save_settings({"projects": [str(self.repo), str(self.tmp / "private")], "agent": None})

        def trigger():
            with mock.patch.object(agents, "pick", lambda name=None: "claude"), mock.patch.object(agents, "ping", lambda name: (True, "")), \
                    mock.patch.object(nightly, "blocked", lambda p: p.endswith("private")):
                return nightly.answer_ping()
        with mock.patch.object(schedule, "trigger", trigger), mock.patch.object(schedule.time, "sleep", lambda s: None):
            self.assertEqual(schedule.test(), {"ok": True, "detail": "", "real": True, "blocked": [str(self.tmp / "private")]})

    @unittest.skipIf(os.name == "nt" or not hasattr(os, "getuid") or os.getuid() == 0, "needs a folder without read permission")
    def test_blocked_folder(self):
        self.assertFalse(nightly.blocked(str(self.repo)))
        self.assertFalse(nightly.blocked(str(self.tmp / "gone")))
        self.repo.chmod(0)
        self.addCleanup(self.repo.chmod, 0o755)
        self.assertTrue(nightly.blocked(str(self.repo)))

    @unittest.skipIf(os.name == "nt", "fnm makes such links on macOS and Linux")
    def test_job_path_outlives_the_terminal(self):
        lasting, link = Path(tempfile.mkdtemp(dir=str(Path.home()), prefix=".nightprune-test-")), self.tmp / "fnm_multishells"
        self.addCleanup(shutil.rmtree, str(lasting))
        link.symlink_to(lasting)
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([str(link), str(self.tmp)])}):
            self.assertEqual(schedule._capture_env()["PATH"], os.path.realpath(str(lasting)))

    def test_schedule_time_is_checked(self):
        with self.assertRaises(core.Stop):
            schedule.install("25:00")

    def test_the_named_python_runs_the_job_from_then_on(self):
        jobs = []
        with mock.patch.object(schedule, "kind", lambda: "launchd"), mock.patch.object(agents, "pick", lambda name=None: "claude"), \
                mock.patch.object(schedule, "_mac_install", lambda *at: jobs.append(schedule._job()[0])), mock.patch.object(schedule, "test", dict):
            schedule.install("04:17", python=sys.executable)
            schedule.install("05:00")
            with self.assertRaises(core.Stop):
                schedule.install("05:00", python=str(self.tmp / "nothing"))
        self.assertEqual(jobs, [sys.executable] * 2)

    def test_a_silent_job_does_not_blame_the_folders(self):
        core.save_settings({"projects": [str(self.repo)], "agent": None})
        for answer, blocked in ((None, []), ({"ok": True, "detail": ""}, [str(self.repo)])):  # the second one waits for a dialog
            def trigger():
                if answer:
                    core.write_json(core.home() / "ping.json", answer)
                return True
            with mock.patch.object(schedule, "trigger", trigger):
                self.assertEqual(schedule.test(wait=-59)["blocked"], blocked)

    @unittest.skipIf(os.name == "nt", "no crontab on Windows")
    def test_crontab_keeps_other_entries(self):
        written = []
        entry = "0 1 * * * r\xe9pertoire\n".encode("latin-1")  # not valid UTF-8
        old = entry + ("5 * * * * old %s\n" % schedule.CRON_TAG).encode()

        def crontab(cmd, input=b"", **_):
            written.append(input)
            return subprocess.CompletedProcess(cmd, 0, old, b"")
        with mock.patch.object(schedule.subprocess, "run", crontab):
            schedule._write_crontab("9 * * * * new " + schedule.CRON_TAG)
        self.assertEqual(written[-1], entry + ("9 * * * * new %s\n" % schedule.CRON_TAG).encode())


if __name__ == "__main__":
    unittest.main()
