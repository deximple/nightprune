# nightprune

**Your coding agent removes dead code while you sleep. Your own tests decide what stays removed.**

nightprune is an [Agent Skill](https://agentskills.io) that cleans the projects you are working on. Every night it opens a separate branch in each active project, removes code that nothing uses, simplifies what is left, and runs your build and tests after every step. In the morning you review a small branch and merge it, or delete it.

[한국어](README.ko.md)

```text
# nightprune: shop, 2027-01-01

Ready on nightprune/2027-01-01.

- Lines: 23 fewer (25 removed, 2 added) of 74
- Build output: 1.5 KB before, 1.0 KB after
- Checks that passed after every commit: test, build

### refactor: remove unused helpers (-19 +0)
- `src/lib/price.js` `legacyTotal`: A search of the source, tests and build script found no reference.
- `src/lib/price.js` `applyLegacyTax, LEGACY_TAX`: Used only by legacyTotal, which is removed.

## Left alone
- `src/lib/handlers.js` `onRefunded`: dispatch builds the handler name from event.type.
- `src/lib/text.js` `truncateMiddle`: Unfinished work on feature/labels uses it.
```

This is from a real run on a small test project, shortened. In a trial on a copy of [boltons](https://github.com/mahmoud/boltons) (26,000 lines of Python) one run took under three minutes, ended 58 lines shorter with all tests passing, and left the unused-looking public functions alone.

## Install

You need git and Python 3.8 or newer. There is nothing else to install.

```bash
git clone https://github.com/deximple/nightprune
python3 nightprune/install.py        # Windows: py -3 nightprune\install.py
```

This puts the skill in `~/.claude/skills` and `~/.agents/skills`, where all supported agents find it. Two other ways:

```bash
npx skills add deximple/nightprune -g                                   # needs Node.js
claude plugin marketplace add deximple/nightprune && claude plugin install nightprune@nightprune
```

Then ask your agent:

> Use nightprune to clean this project.

> Set up nightprune to run every night on my active projects.

## How it avoids breaking your code

The agent only edits files. A script does everything that has to be reliable.

| Risk | What nightprune does |
| --- | --- |
| It changes files you are working on | It works in a separate git worktree and leaves a branch. Your checkout and your main branch stay as they are, unless you turn on automatic merging |
| Code looks dead, but your unfinished work needs it | It reads your uncommitted changes, new files, stashes, other worktrees and recent branches that are not merged yet, and rejects the removal of any function, class or file they use |
| The tests pass because they test nothing | Before it starts, it breaks files on purpose. If no check notices, it only writes a report |
| A changed file has no test | It breaks each changed file on purpose too, and lists the ones no check noticed, so you know where to look |
| The agent makes tests pass by changing them | Edits to tests are rejected, and so is a run with fewer tests than before |
| A framework calls code by name | The agent must rule out a list of hidden callers for each language. Removing a function that other code still calls, or a file that code or configuration still names, is rejected |
| The branch is too big to review | It stops at 20 files and 800 lines a night |
| Branches pile up | A project is skipped until you merge or delete its last branch. What you turned down, or put back later, is not suggested again |

It can still be wrong about code that is called from outside the project, such as a script that a server starts by name. Read the branch before you merge it.

## What runs at night

`nightprune schedule install` adds one daily job to the scheduler your system already has: launchd on macOS, a systemd user timer or cron on Linux, Task Scheduler on Windows. It needs no admin rights and runs with low priority. If the computer was asleep or off at that time, the job runs when it is back.

Each night starts with one very short call to see whether your agent answers. Projects without a commit in the last 14 days are skipped, and so are projects in which nothing changed since a run that found nothing. They cost nothing beyond that call.

Each run uses your own agent and its plan or API credit. For Claude Code there is a limit of $5 per call, which you can change. Your checks run twice before the first change, once after every round and again for each changed file, so a slow test suite makes a long night.

| Agent | Status |
| --- | --- |
| Claude Code | Full nightly run tested on macOS |
| OpenCode, Grok, Antigravity | Unattended editing tested on macOS |
| Codex | Written from its documentation and `--help`, not tested yet |

CI runs the test suite on macOS, Linux and Windows. It also installs the daily job with the real launchd, systemd and Task Scheduler, lets it answer once and removes it. Whole nights have only been tried on macOS so far, so please report problems.

`nightprune status` shows the last run, and `nightprune projects remove PATH` stops the cleaning of one project. On a Linux server, run `loginctl enable-linger` once, because a systemd user timer otherwise stops when you log out.

## Languages

It finds the checks of projects in JavaScript, TypeScript, Python, Go, Rust, Swift packages, Kotlin and Java with Gradle or Maven, Dart and Flutter, PHP, Ruby and .NET. For anything else, including Xcode projects, name your build or test command in `.nightprune.json`:

```json
{ "checks": ["xcodebuild -scheme App -destination 'platform=iOS Simulator,name=iPhone 17' test"] }
```

It uses knip, vulture, ruff, deadcode, staticcheck and Periphery for leads when they are already installed. Without them it relies on its own word count and the agent's reading.

All settings are in [config.md](skills/nightprune/references/config.md).

## Update

Use the line that matches how you installed it:

```bash
git -C nightprune pull && python3 nightprune/install.py              # installed from a clone
npx skills update nightprune -g
claude plugin update nightprune@nightprune
```

The daily job runs a separate copy. `install.py` renews it too. After the other two, ask your agent for the nightprune status once, which does the same.

## Remove it

First the daily job, then the skill, the way you installed it:

```bash
python3 ~/.nightprune/skill/scripts/nightprune.py schedule remove
# Windows PowerShell: py -3 "$HOME\.nightprune\skill\scripts\nightprune.py" schedule remove

python3 nightprune/install.py --remove
npx skills remove -g nightprune
claude plugin uninstall nightprune@nightprune
```

Reports and settings stay in `~/.nightprune` until you delete that folder.

## Development

```bash
python3 -m unittest discover -s tests
```

[MIT](LICENSE)
