# Settings

## Per project: `.nightprune.json` in the project's root folder

Everything is optional. Without this file nightprune detects the checks and uses the defaults below.

```json
{
  "base": "main",
  "checks": ["npm run typecheck", {"name": "app", "cmd": "./gradlew testDebugUnitTest", "cwd": "android", "kind": "build"}],
  "setup": "npm ci --prefer-offline",
  "copy": [".env.test", "app/google-services.json"],
  "keep": ["src/legacy/*", "onPushReceived"],
  "passes": ["dead", "simplify"],
  "max_files": 20,
  "max_lines": 800,
  "deliver": "branch",
  "language": "ko"
}
```

| Key | Meaning | Default |
| --- | --- | --- |
| `base` | Branch to clean. When the local branch has nothing of its own, the run starts from the newer commit on `origin`, unless the dependencies changed there and no `setup` installs them. `deliver: merge` always uses the local branch, and `deliver: pr` the one on `origin` | The repository's default branch |
| `checks` | Commands that decide whether a change is safe. `kind` is `test`, `build`, `types` or `lint` | Detected |
| `setup` | Prepares a fresh checkout. Runs after installed dependencies such as `node_modules` and `.venv` were copied. On Windows a virtual environment is not copied when `setup` is set | None |
| `copy` | Files git ignores but the checks need. The agent can read them, so do not list real secrets | None |
| `keep` | Paths, globs or names. A path stops every edit, a name stops its removal. In globs only `*` and `?` are special, so `app/[slug]/*` works as written | None |
| `passes` | `dead`, `simplify` or both | Both |
| `max_files`, `max_lines` | Size limit for one night, so that you can review it | 20 and 800 |
| `check_timeout`, `agent_timeout` | Seconds for one check and one agent round | 900 and 1800 |
| `proof_budget` | Seconds spent testing whether the checks cover each changed file | 600 |
| `deliver` | `branch` leaves a local branch. `pr` pushes it and opens a pull request with `gh`. `merge` fast-forwards the base branch, but only when every check passed before the run, the checks cover every changed file, no whole file was deleted and there are no uncommitted changes. Otherwise it leaves the branch | `branch` |
| `allow_download` | Let `npx` and `uvx` fetch fixed versions of knip, vulture and ruff when they are not installed | `false` |
| `language` | Language of the explanations in the report | English |

`checks` and `setup` run as shell commands, like the scripts in `package.json`. The checks run many times in one night, so leave out slow ones that add little. A check that fails when it runs again on the same code is not used. One that fails in only one of three runs can still turn a change down, but a pass proves nothing and `merge` leaves the branch to you. If tests time out on a busy computer, give them more time in the command, as in `npx vitest run --testTimeout=30000`.

## For the machine: `~/.nightprune/config.json`

`schedule install` and `projects add` write this file.

| Key | Meaning | Default |
| --- | --- | --- |
| `projects` | Folders for the nightly run | None |
| `agent` | `claude`, `codex`, `opencode`, `grok` or `agy` | The first one found |
| `model` | Passed to the agent | The agent's own default |
| `max_usd` | Spending limit in US dollars for one call, Claude Code only | 5 |
| `active_days` | A project with no commit for this many days is skipped | 14 |
| `time` | Time of the daily run. Change it with `schedule install --time HH:MM`; editing it here does not move the job | 04:17 |
| `python` | The Python that runs the daily job. Set it with `schedule install --python PATH` | The system's own |
| `env` | PATH and the agents' config folders, captured by `schedule install` | |

Reports are in `~/.nightprune/reports/DATE/`. The log on macOS and with cron is `~/.nightprune/nightly.log`; with systemd use `journalctl --user -u nightprune`.

## Running without this computer

The daily job needs the computer to be on, or to wake up later that day. To run in the cloud instead, commit this skill to the repository under `.claude/skills/nightprune` and create a scheduled task in Claude Code with `/schedule` and the prompt "Use the nightprune skill on this repository and open a pull request". A cloud run cannot see uncommitted work or branches that were never pushed, so it cannot protect them.
