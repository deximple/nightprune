# Rules for one round

You remove or simplify code in the current folder, a separate git worktree. You only edit files. Another program then checks your edits, runs the project's checks and commits. You have no need for git, installs or network access.

Removing live code costs the user far more than leaving dead code. When you are not sure, leave it and list it under `skipped`.

## What is rejected automatically

- A change that does not make the code shorter.
- New files.
- Edits to tests, generated or vendored code, migrations, config files or manifests.
- A deleted file that code or configuration still names, and a removed function that other code still calls.
- Removing a function, class or file that unfinished work uses (uncommitted edits, stashes, other worktrees and recent branches that are not merged).
- Any change after which one of the project's checks fails.

One rejected edit sends back the whole round, so leave out the doubtful ones.

## Notes file

End the round by writing one JSON object to `.nightprune-round.json` in the worktree. To delete a file, list it under `delete`; do not empty it.

```json
{
  "message": "refactor: remove unused export helpers",
  "delete": ["src/old/export.ts"],
  "changes": [
    {"path": "src/date.ts", "name": "formatLegacy", "why": "No reference in any file; the last caller went with the old export."}
  ],
  "skipped": [
    {"path": "src/jobs/sync.ts", "name": "runSync", "why": "Nothing calls it here, but a scheduler could start it by name."}
  ]
}
```

- `message`: a commit message for this round, in the style of the project's recent commits.
- `changes`: one entry per removal or simplification, with what you checked. The user reads this to decide whether to merge.
- `skipped`: things that look dead or complicated and that you left alone, with the reason. At most ten.

After a rejection this file is still there, and the files it deleted are back. Change it so that it matches your edits again.

If there is nothing worth changing, edit nothing and write no file.
