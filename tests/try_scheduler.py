"""Install, test and remove the daily job with this computer's real scheduler. A stand-in plays the agent.

This is for CI, or for trying a new system by hand. It stops when a daily job is already installed."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/nightprune/scripts"))
from nplib import schedule  # noqa: E402


def main():
    if schedule.installed():
        sys.exit("A daily job is already installed here. Nothing was changed.")
    # Not in the temporary folder, because `schedule install` leaves such folders out of the job's PATH.
    folder = Path(tempfile.mkdtemp(prefix=".nightprune-try-", dir=str(Path.home())))
    fake = folder / ("claude.cmd" if os.name == "nt" else "claude")
    fake.write_text("@echo OK\n" if os.name == "nt" else "#!/bin/sh\necho OK\n")
    fake.chmod(0o755)
    env = dict(os.environ, PATH=str(folder) + os.pathsep + os.environ["PATH"])

    def cli(*args):
        cmd = [sys.executable, str(ROOT / "skills/nightprune/scripts/nightprune.py"), "--home", str(folder / "home")] + list(args)
        p = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        text = p.stdout.decode("utf-8", "replace")
        print("$ nightprune %s\n%s" % (" ".join(args), text), flush=True)
        return p.returncode, text
    try:
        code, text = cli("schedule", "install", "--time", "04:17", "--agent", "claude")
        cli("status")
        removed, _ = cli("schedule", "remove")
        log = folder / "home/nightly.log"
        print(log.read_text(encoding="utf-8", errors="replace") if log.exists() else "(no log)")
        expected = "answers from here" if schedule.kind() == "cron" else "answers through the scheduler"
        if code or removed or expected not in text or schedule.installed():
            sys.exit("The daily job does not work with %s." % schedule.kind())
        print("The daily job works with %s." % schedule.kind())
    finally:
        shutil.rmtree(str(folder), ignore_errors=True)


if __name__ == "__main__":
    main()
