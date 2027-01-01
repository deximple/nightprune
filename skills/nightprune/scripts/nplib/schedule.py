"""A daily job in the user's own scheduler: launchd, systemd, cron or Task Scheduler. No admin rights."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import agents
from .core import WINDOWS, Stop, home, read_json, run, save_settings, settings, write_json

LABEL = "dev.nightprune.daily"
CRON_TAG = "# nightprune-daily"
SOURCE = Path(__file__).resolve().parents[2]


def installed_skill():
    return home() / "skill"


def sync_skill():
    """The job runs a private copy: plugin and package managers move or delete their own folders."""
    target = installed_skill()
    if SOURCE == target.resolve():
        return
    fresh = target.with_name("skill.new")
    shutil.rmtree(str(fresh), ignore_errors=True)
    shutil.copytree(str(SOURCE), str(fresh), ignore=shutil.ignore_patterns("__pycache__"))
    shutil.rmtree(str(target), ignore_errors=True)
    os.replace(str(fresh), str(target))


def refresh_copy():
    """Keep the job's copy equal to the skill the user just ran."""
    files = lambda root: {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts}
    if installed_skill().is_dir() and files(installed_skill()) != files(SOURCE):
        sync_skill()


def _works(exe):
    return run([exe, "-c", "import sys; sys.exit(sys.version_info < (3, 8))"], Path.home(), 30).ok


def _python():
    """An interpreter path that survives upgrades and removed virtual environments, or the one the user named."""
    chosen = settings().get("python")
    if chosen and _works(chosen):
        return chosen
    if WINDOWS:
        quiet = Path(sys.executable).with_name("pythonw.exe")
        return str(quiet if quiet.exists() else sys.executable)
    for exe in ("/usr/bin/python3", shutil.which("python3"), sys.executable):
        if exe and _works(exe):
            return exe
    raise Stop("Python 3.8 or newer is needed.")


def _job():
    return [_python(), str(installed_skill() / "scripts/nightprune.py"), "--home", str(home()), "nightly", "--if-due"]


def _capture_env():
    env = {k: os.environ[k] for k in agents.KEPT_ENV if os.environ.get(k)}
    temp = os.path.realpath(tempfile.gettempdir())
    kept = []
    for folder in env.get("PATH", "").split(os.pathsep):
        if "fnm_multishells" in folder:  # a link that lasts as long as one terminal
            folder = os.path.realpath(folder)
        gone_soon = os.path.realpath(folder).startswith(temp)
        if folder and folder not in kept and os.path.isdir(folder) and not gone_soon:
            kept.append(folder)
    env["PATH"] = os.pathsep.join(kept)
    return env


# --- macOS ---------------------------------------------------------------------------------------------------------

def _plist():
    return Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")


def _launchctl(*args):
    return run(["launchctl"] + list(args), Path.home(), 60)


def _mac_install(hour, minute):
    import plistlib
    target = "gui/%d" % os.getuid()
    _plist().parent.mkdir(parents=True, exist_ok=True)
    with open(str(_plist()), "wb") as f:
        plistlib.dump({
            "Label": LABEL, "ProgramArguments": ["/usr/bin/caffeinate", "-i"] + _job(),
            "StartCalendarInterval": {"Hour": hour, "Minute": minute},
            "RunAtLoad": True,  # catches up after a night with the power off; exits at once when nothing is due
            "StandardOutPath": str(home() / "nightly.log"), "StandardErrorPath": str(home() / "nightly.log"),
        }, f)
    _launchctl("bootout", target + "/" + LABEL)
    _launchctl("enable", target + "/" + LABEL)
    done = _launchctl("bootstrap", target, str(_plist()))
    if not done.ok:
        raise Stop("launchd refused the job: " + done.out.strip())


def _mac_remove():
    _launchctl("bootout", "gui/%d/%s" % (os.getuid(), LABEL))
    if _plist().exists():
        _plist().unlink()


# --- Linux ---------------------------------------------------------------------------------------------------------

def _units():
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user"


def _systemctl(*args):
    return run(["systemctl", "--user"] + list(args), Path.home(), 60)


def _has_systemd():
    return bool(shutil.which("systemctl")) and _systemctl("show-environment").ok


def _systemd_quote(word):
    return '"%s"' % word.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")


def _systemd_install(hour, minute):
    _units().mkdir(parents=True, exist_ok=True)
    (_units() / "nightprune.service").write_text(
        "[Unit]\nDescription=nightprune daily run\n\n[Service]\nType=oneshot\nExecStart=%s\n" % " ".join(map(_systemd_quote, _job())), encoding="utf-8")
    (_units() / "nightprune.timer").write_text(
        "[Unit]\nDescription=nightprune daily run\n\n[Timer]\nOnCalendar=*-*-* %02d:%02d:00\nPersistent=true\n\n[Install]\nWantedBy=timers.target\n" % (hour, minute), encoding="utf-8")
    for args in (["daemon-reload"], ["enable", "--now", "nightprune.timer"]):
        done = _systemctl(*args)
        if not done.ok:
            raise Stop("systemd refused the job: " + done.out.strip())


def _crontab():
    """The user's crontab as bytes, so that entries in any encoding survive the rewrite."""
    p = subprocess.run(["crontab", "-l"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0 and b"no crontab" not in p.stderr.lower():
        raise Stop("Could not read the crontab, so it was left alone: " + p.stderr.decode("utf-8", "replace").strip())
    return p.stdout if p.returncode == 0 else b""


def _write_crontab(line):
    kept = [l for l in _crontab().splitlines() if not l.endswith(CRON_TAG.encode())]
    p = subprocess.run(["crontab", "-"], input=b"\n".join(kept + ([line.encode("utf-8")] if line else [])) + b"\n",
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if p.returncode != 0:
        raise Stop("crontab refused the job: " + p.stdout.decode("utf-8", "replace").strip())


def _cron_install(minute):
    import shlex
    # Hourly, because plain cron does not catch up on missed runs. The job exits at once when nothing is due.
    command = " ".join(shlex.quote(a) for a in _job()).replace("%", "\\%")
    _write_crontab("%d * * * * %s >>%s 2>&1 %s" % (minute, command, shlex.quote(str(home() / "nightly.log")).replace("%", "\\%"), CRON_TAG))


# --- Windows -------------------------------------------------------------------------------------------------------

def _powershell(script):
    return run(["powershell", "-NoProfile", "-NonInteractive", "-Command", "$ErrorActionPreference='Stop';" + script], Path.home(), 120)


def _ps_quote(text):
    return "'" + text.replace("'", "''") + "'"


def _windows_install(hour, minute):
    job = _job()
    done = _powershell(
        "$a=New-ScheduledTaskAction -Execute %s -Argument %s;"
        "$t=New-ScheduledTaskTrigger -Daily -At '%02d:%02d';"
        "$s=New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew;"
        "Register-ScheduledTask -TaskName nightprune -Action $a -Trigger $t -Settings $s -Force | Out-Null"
        % (_ps_quote(job[0]), _ps_quote(subprocess.list2cmdline(job[1:])), hour, minute))
    if not done.ok:
        raise Stop("Task Scheduler refused the job: " + done.out.strip())


# --- Common --------------------------------------------------------------------------------------------------------

def kind():
    if sys.platform == "darwin":
        return "launchd"
    if WINDOWS:
        return "Task Scheduler"
    if _has_systemd():
        return "systemd"
    if shutil.which("crontab"):
        return "cron"
    raise Stop("No scheduler found. Run `nightprune.py nightly --if-due` every hour with a tool of your choice.")


def trigger():
    """Start the job now. Returns False where the scheduler cannot do that."""
    how = kind()
    if how == "launchd":
        return _launchctl("kickstart", "gui/%d/%s" % (os.getuid(), LABEL)).ok
    if how == "systemd":
        return _systemctl("start", "--no-block", "nightprune.service").ok
    if how == "Task Scheduler":
        return _powershell("Start-ScheduledTask -TaskName nightprune").ok
    return False


def test(wait=150):
    """Try the agent and the project folders through the real scheduler, where logins, PATH and permissions can differ.

    Returns {"ok": the agent answered, "detail", "real": the scheduler itself was used, "blocked": folders it cannot read}."""
    result = home() / "ping.json"
    if result.exists():
        result.unlink()
    (home() / "ping-request").write_text("", encoding="utf-8")
    if not trigger():
        (home() / "ping-request").unlink()
        ok, detail = agents.ping(agents.pick())
        return {"ok": ok, "detail": detail, "real": False, "blocked": []}
    projects = settings()["projects"]
    answer, deadline = {}, time.time() + wait + 60 * len(projects)
    while "blocked" not in answer and time.time() < deadline:
        time.sleep(1)
        answer = read_json(result, {})
    if (home() / "ping-request").exists():
        (home() / "ping-request").unlink()
    # Without the second part of the answer, the job still waits for a dialog about a folder.
    return dict({"ok": False, "detail": "the scheduled job gave no answer", "blocked": projects if answer else []}, real=True, **answer)


def install(at, agent=None, python=None):
    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", at):
        raise Stop("Give the time as HH:MM, for example 04:17.")
    if python and not _works(python):
        raise Stop("%s is not a Python of version 3.8 or newer." % python)
    hour, minute = map(int, at.split(":"))
    how = kind()
    conf = settings()
    conf.update({"python": os.path.abspath(python)} if python else {})
    conf.update(time=at, env=_capture_env(), agent=agents.pick(agent or conf.get("agent")))
    save_settings(conf)
    if not (home() / "last-run.json").exists():
        write_json(home() / "last-run.json", {"started": time.time(), "results": []})
    sync_skill()
    if how == "launchd":
        _mac_install(hour, minute)
    elif how == "systemd":
        _systemd_install(hour, minute)
    elif how == "cron":
        _cron_install(minute)
    else:
        _windows_install(hour, minute)
    return how, conf["agent"], test()


def advice(how):
    """What the user still has to know about this scheduler."""
    if how == "systemd" and shutil.which("loginctl"):
        linger = run(["loginctl", "show-user", str(os.getuid()), "--property=Linger"], Path.home(), 30)
        if "Linger=no" in linger.out:
            return "The job only runs while you are logged in. To run it without a login: loginctl enable-linger"
    return None


def _in_crontab():
    try:
        return bool(shutil.which("crontab")) and CRON_TAG.encode() in _crontab()
    except Stop:
        return False


def installed():
    if sys.platform == "darwin":
        return _launchctl("print", "gui/%d/%s" % (os.getuid(), LABEL)).ok
    if WINDOWS:
        return _powershell("Get-ScheduledTask -TaskName nightprune | Out-Null").ok
    # Both, because the choice at install time depends on how the user was logged in then.
    return (_units() / "nightprune.timer").exists() or _in_crontab()


def remove():
    if sys.platform == "darwin":
        _mac_remove()
    elif WINDOWS:
        _powershell("Unregister-ScheduledTask -TaskName nightprune -Confirm:$false")
    else:
        if (_units() / "nightprune.timer").exists():
            _systemctl("disable", "--now", "nightprune.timer")
            for name in ("nightprune.service", "nightprune.timer"):
                if (_units() / name).exists():
                    (_units() / name).unlink()
            _systemctl("daemon-reload")
        if _in_crontab():
            _write_crontab(None)
    if installed():
        raise Stop("The scheduler refused to remove the job. It may belong to an administrator.")
