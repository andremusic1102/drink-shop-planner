"""Drive scripts/release.py against a throwaway repo and a fake wrangler that logs real argv."""

import fcntl
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "release.py"

FAKE = """#!{python}
import json, os, sys
from pathlib import Path
base = Path({base!r})
args = sys.argv[1:]
with (base / "calls").open("a") as log:
    log.write(json.dumps({{"argv": args, "cwd": os.getcwd(),
                          "account": os.environ.get("CLOUDFLARE_ACCOUNT_ID"),
                          "built": Path("public/index.html").exists(),
                          "dirty": Path("dirty.txt").exists()}}) + "\\n")
live = base / "live"
if args[:2] == ["versions", "upload"]:
    number = base / "number"
    n = int(number.read_text()) + 1 if number.exists() else 1
    number.write_text(str(n))
    with open(os.environ["WRANGLER_OUTPUT_FILE_PATH"], "a") as out:
        out.write(json.dumps({{"type": "version-upload", "version_id": "ver-%d" % n}}) + "\\n")
elif args[:2] == ["deployments", "status"]:
    print(json.dumps({{"versions": [{{"version_id": live.read_text(), "percentage": 100}}]}}))
elif args[:2] == ["versions", "deploy"]:
    if (base / "fail").exists():
        sys.exit(1)
    live.write_text(args[2].split("@")[0])
"""


class Lab:
    def __init__(self, tmp_path):
        self.base = tmp_path
        self.repo = tmp_path / "repo"
        self.root = tmp_path / "release root"
        (self.repo / "scripts").mkdir(parents=True)
        (self.repo / "worker").mkdir()
        shutil.copy(SCRIPT, self.repo / "scripts")
        wrangler = tmp_path / "wrangler"
        wrangler.write_text(FAKE.format(python=sys.executable, base=str(tmp_path)))
        wrangler.chmod(0o755)
        (tmp_path / "live").write_text("ver-old")
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("DRINKSHOP_", "CLOUDFLARE_", "GIT_"))}
        self.env.update(HOME=str(tmp_path), DRINKSHOP_WRANGLER=str(wrangler),
                        DRINKSHOP_RELEASE_ROOT=str(self.root), CLOUDFLARE_ACCOUNT_ID="wrong-account")
        self.git("init", "-q")

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t", *args], cwd=self.repo,
                              env=self.env, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, test="true", on_main=True, build="mkdir -p public && echo x > public/index.html"):
        (self.repo / ".claude-verify.json").write_text(json.dumps({"test": test}))
        (self.repo / "worker/package.json").write_text(json.dumps({"scripts": {"build": build}}))
        self.git("add", "-A")
        self.git("commit", "-qm", "fixture", "--allow-empty")
        sha = self.git("rev-parse", "HEAD")
        if on_main:
            self.git("update-ref", "refs/remotes/origin/main", sha)
        return sha

    def cli(self, *args, error=None):
        result = subprocess.run([sys.executable, "scripts/release.py", *args], check=False,
                                cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=30)
        if error:
            assert result.returncode != 0 and error in result.stderr, result
        else:
            assert result.returncode == 0, result.stderr
        return result.stdout

    def calls(self, prefix=None):
        log = self.base / "calls"
        rows = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
        return [r for r in rows if prefix is None or r["argv"][:2] == prefix]

    def ledger(self):
        return [json.loads(x) for x in (self.root / "releases.jsonl").read_text().splitlines()]


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path.resolve())


def test_upload_sends_the_committed_snapshot(lab):
    sha = lab.commit()
    (lab.repo / "worker/dirty.txt").write_text("uncommitted")
    lab.cli("upload", "HEAD")
    call, = lab.calls()
    assert call["argv"] == ["versions", "upload", "--tag", sha[:7], "--message", sha]
    assert call["built"] and not call["dirty"]
    assert not call["cwd"].startswith(str(lab.repo))
    assert call["account"] == "639b345cf87fb5c385e13bcfe5f2fe09"
    assert [(e["event"], e["version_id"], e["sha"]) for e in lab.ledger()] == [("uploaded", "ver-1", sha)]


@pytest.mark.parametrize("kwargs, message", [
    ({"test": "false"}, "tests failed"),
    ({"build": "false"}, "build failed"),
    ({"on_main": False}, "not on origin/main"),
])
def test_upload_refuses(lab, kwargs, message):
    lab.commit()
    lab.commit(**kwargs)
    lab.cli("upload", "HEAD", error=message)
    assert not lab.calls()


def test_snapshot_tests_do_not_see_release_or_cloudflare_env(lab):
    lab.commit(test='test -z "$DRINKSHOP_RELEASE_ROOT$DRINKSHOP_WRANGLER$CLOUDFLARE_ACCOUNT_ID"')
    lab.cli("upload", "HEAD")


def test_deploy_then_rollback(lab):
    first = lab.commit()
    lab.cli("upload", "HEAD")
    lab.cli("deploy", "ver-9", error="was not uploaded")
    assert not lab.calls(["versions", "deploy"])
    lab.cli("deploy", "ver-1")
    assert lab.calls(["versions", "deploy"])[-1]["argv"] == [
        "versions", "deploy", "ver-1@100%", "-y", "--name", "drink-shop-planner", "--message", first]
    lab.commit()
    lab.cli("upload", "HEAD")
    lab.cli("deploy", "ver-2")
    assert "already live" in lab.cli("deploy", "ver-2")
    lab.cli("rollback")
    assert (lab.base / "live").read_text() == "ver-1"
    # A second rollback undoes the first one.
    lab.cli("rollback")
    assert (lab.base / "live").read_text() == "ver-2"
    assert lab.ledger()[-1]["event"] == "confirmed"


def test_first_deploy_rolls_back_to_the_previously_live_version(lab):
    lab.commit()
    lab.cli("upload", "HEAD")
    lab.cli("deploy", "ver-1")
    lab.cli("rollback")
    assert (lab.base / "live").read_text() == "ver-old"


def test_failed_deploy_is_not_confirmed(lab):
    lab.commit()
    lab.cli("upload", "HEAD")
    (lab.base / "fail").touch()
    lab.cli("deploy", "ver-1", error="failed with exit 1")
    assert [e["event"] for e in lab.ledger()] == ["uploaded", "deploy"]
    assert "already live" in lab.cli("rollback")


def test_rollback_without_history_and_status_is_read_only(lab):
    assert "last ledger entry: none" in lab.cli("status")
    assert not lab.root.exists()
    lab.cli("rollback", error="no previous deploy")
    assert not lab.calls(["versions", "deploy"])


def test_lock_conflict(lab):
    lab.commit()
    lab.root.mkdir()
    with (lab.root / "release.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lab.cli("upload", "HEAD", error="release.lock busy")
    assert not lab.calls()
