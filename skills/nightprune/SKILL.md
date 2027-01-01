---
name: nightprune
description: Removes dead code from projects in active development and simplifies what is left, with the project's own build and tests as proof, now or every night on a schedule. Use when the user wants to find or delete unused code, files, exports or imports, clean up or slim down a codebase, set up a daily or nightly cleanup routine, or review what the last nightprune run did. Also for requests such as "데드코드 제거", "안 쓰는 코드 정리", "프로젝트 전체 코드 간소화", "매일 자동으로 코드 정리". Not for editing a single function or file.
license: MIT
compatibility: Needs git and Python 3.8 or newer. Works on macOS, Linux and Windows. The nightly run needs Claude Code, Codex, OpenCode, Grok or Antigravity on PATH.
metadata:
  version: "0.1.2"
---

# nightprune

A helper script owns everything that must be reliable: it opens a separate worktree, runs the project's checks before and after, rejects unsafe edits and commits. You decide what is dead and edit files.

Run it as `python3 <this skill's folder>/scripts/nightprune.py` (`py -3` on Windows). It is written as `nightprune` below. `start`, `commit` and `nightly` run the project's checks several times and can take many minutes, so run them in the background or with a long timeout. Talk to the user in their language.

## Pick the task

- Clean this project now: follow "Clean now".
- Run every day: follow "Every night".
- What happened last night: run `nightprune status`, read the reports it names and summarize them.
- Settings, cloud runs or a check that was not detected: read [references/config.md](references/config.md).

## Clean now

1. Read [references/rules.md](references/rules.md).
2. Run `nightprune start PATH`. It works on the newest commit of the default branch, here or on `origin`, so uncommitted edits are not cleaned, only protected. The output has the worktree folder, the check results, a file with leads, the project's settings (`keep` must not be touched, write every `why` in `language`), and in `used_by_unfinished_work` and `turned_down_before` the names to leave alone.
3. If `can_edit` is false, no check would notice a mistake. Tell the user why (`why_report_only`), verify the best leads by reading the code, and report them without editing. Suggest the smallest check that would help. Close with `nightprune finish PATH`.
4. Dead code: read [references/pass-dead.md](references/pass-dead.md), edit files in the worktree, write the notes file, then run `nightprune commit PATH`. Keep each commit to one theme, so that the user can drop one without losing the rest.
5. If the commit is rejected, your edits and the notes file are still there, and files that the notes deleted are back. Fix or undo what the message names, correct the notes file to match, and commit again. Undo a removal rather than changing other code to make a check pass.
6. Repeat while removals expose more dead code. Then do the same with [references/pass-simplify.md](references/pass-simplify.md), unless the user only asked for dead code.
7. Run `nightprune finish PATH`. Tell the user what went, what you left alone and why, which files no check covers, and how to merge. If `tsc` or `ruff` lines in the leads were right, offer to turn that check on in the project (`noUnusedLocals`, `F401`), as a separate change after the merge. Merge or push only if they ask.

`nightprune abort PATH` throws a session away, for example when `start` was cut off or the user changes their mind.

Unused dependencies are outside the automatic edits, because lockfiles have to change with them. List them and offer to remove them with the project's package manager.

`commit --allow tests|new-files|size|unchecked` lifts one rule. Use it only after the user agreed to that exact exception.

## Every night

1. Find the projects: `nightprune projects discover FOLDER` lists repositories with a commit in the last 14 days. Show the list and let the user choose, unless they already named the projects.
2. Register them: `nightprune projects add PATH...`
3. Try one now, so that problems show up while the user is there: `nightprune nightly PATH`. This starts a separate agent and uses the user's plan or API credit. Show them the report.
4. Install the job: `nightprune schedule install --time 04:17`. It then tries the agent and every registered folder through the real scheduler, which has fewer permissions than a terminal. On macOS the user may have to click Allow in a dialog, so tell them before you start it. When no dialog appears and a folder stays closed, try `--python PATH` with another installed Python, because macOS decides for each one. If something fails, the nightly run would fail too, so solve it before you say it works. Run `nightprune schedule test` again after you add projects.
5. Tell the user what to expect: each morning a branch named `nightprune/DATE` per project, never a change on their own branch. A project is skipped while its last branch waits for review. Merging accepts it. Deleting the branch turns it down. Those names, and whatever they put back after a merge, are not suggested again.

`nightprune projects remove PATH` stops one project, and `nightprune schedule remove` removes the daily job.
