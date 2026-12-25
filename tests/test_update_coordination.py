"""A second installer must never touch Git or the service during a Hub action."""
import fcntl
import os
from pathlib import Path
import subprocess


def test_update_waits_for_other_apps_and_releases_the_gate(tmp_path):
    script = Path(__file__).parents[1] / "termux/auto-deploy.sh"
    (tmp_path / ".git").mkdir()
    git = tmp_path / "git"
    git.write_text('#!/bin/sh\necho called >> "$HOME/git-calls"\necho dirty\n')
    git.chmod(0o700)
    env = dict(os.environ, HOME=str(tmp_path), EXPENSE_APP_DIR=str(tmp_path),
               PATH=str(tmp_path) + os.pathsep + os.environ["PATH"])
    env.pop("AYCF_HUB_UPDATE_TARGET", None)
    gate = tmp_path / ".local/state/termux-apps/change.lock"
    gate.parent.mkdir(parents=True)

    def attempt():
        return subprocess.run(["bash", str(script), "--once"], env=env,
                              capture_output=True, text=True, timeout=5)

    with gate.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert attempt().returncode == 75
        assert not (tmp_path / "git-calls").exists()
        # A delegated one-shot may use the parent's existing lock.
        env["AYCF_HUB_UPDATE_TARGET"] = "expenses"
        assert attempt().returncode == 1
        (tmp_path / "git-calls").unlink()
    env.pop("AYCF_HUB_UPDATE_TARGET")
    assert attempt().returncode == 1
    assert (tmp_path / "git-calls").exists()
    with gate.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
