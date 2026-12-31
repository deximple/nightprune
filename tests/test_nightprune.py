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

    def test_new_file_in_the_index_is_still_new(self):
        self.start()
        self.write("extra.py", "x = 1\n", self.tree)
        subprocess.run(["git", "-C", str(self.tree), "add", "extra.py"], check=True)
        self.cut("never_called")
        self.assertIn("extra.py: new files are not allowed", session.commit(self.repo)["problems"][0])

    def test_a_refused_deletion_is_remembered(self):
        self.write("beacon.py", "print('ping')\n")
        self.commit("beacon")
        for expected in ([], ["beacon.py: was deleted before and the user turned that down."]):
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

    def test_new_file(self):
        self.write("wip.py", "from calc import never_called\n")
        self.refused("unfinished work (new file wip.py)")

    def test_other_branch(self):
        self.git("checkout", "-q", "-b", "feature")
        self.write("feature.py", "from calc import never_called\n")
        self.commit("feature")
        self.git("checkout", "-q", "main")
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
        self.assertEqual(self.git("branch", "--list", "nightprune/*"), "")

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
