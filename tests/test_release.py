"""Drive scripts/release.py against a throwaway repo and a fake wrangler that logs real argv."""

import fcntl
import importlib.util
import json
import os
import shlex
import shutil
import site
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
    if (base / "lock-ledger").exists():
        (base / "release root" / "releases.jsonl").chmod(0o444)
    if (base / "fail-after").exists():
        sys.exit(1)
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
        self.origin = tmp_path / "origin.git"
        self.git("init", "-q", "--bare", str(self.origin))
        self.git("remote", "add", "origin", str(self.origin))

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
            self.git("push", "-q", "origin", "HEAD:refs/heads/main")
        return sha

    def cli(self, *args, error=None):
        result = subprocess.run([sys.executable, "scripts/release.py", *args], check=False,
                                cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=180)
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
    assert call["argv"] == ["versions", "upload", "--tag", sha[:12], "--message", sha]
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
    lab.cli("deploy", "ver-9", "--approved", error="was not uploaded")
    assert not lab.calls(["versions", "deploy"])
    lab.cli("deploy", "ver-1", "--approved")
    assert lab.calls(["versions", "deploy"])[-1]["argv"] == [
        "versions", "deploy", "ver-1@100%", "-y", "--name", "drink-shop-planner", "--message", first]
    lab.commit()
    lab.cli("upload", "HEAD")
    lab.cli("deploy", "ver-2", "--approved")
    assert "already live" in lab.cli("deploy", "ver-2", "--approved")
    lab.cli("rollback", "--approved")
    assert (lab.base / "live").read_text() == "ver-1"
    # A second rollback never swings back to the version that was just left.
    lab.cli("rollback", "--approved", error="deploy ver-2 --approved")
    assert (lab.base / "live").read_text() == "ver-1"
    # Going forward again is an explicit deploy, and that can be rolled back too.
    lab.cli("deploy", "ver-2", "--approved")
    lab.cli("rollback", "--approved")
    assert (lab.base / "live").read_text() == "ver-1"
    assert lab.ledger()[-1]["event"] == "confirmed"


def test_first_deploy_rolls_back_to_the_previously_live_version(lab):
    lab.commit()
    lab.cli("upload", "HEAD")
    lab.cli("deploy", "ver-1", "--approved")
    lab.cli("rollback", "--approved")
    assert (lab.base / "live").read_text() == "ver-old"


def release(lab, count):
    """Commit and upload `count` versions (ver-1, ver-2, ...)."""
    for number in range(count):
        lab.commit()
        lab.cli("upload", "HEAD")


def switches(lab):
    return [c["argv"][2] for c in lab.calls(["versions", "deploy"])]


@pytest.mark.parametrize("args", [("deploy", "ver-1"), ("rollback",)])
def test_switching_needs_approval(lab, args):
    release(lab, 1)
    lab.cli("deploy", "ver-1", "--approved")
    (lab.base / "live").write_text("ver-1" if args[0] == "rollback" else "ver-old")
    before = len(lab.calls())
    lab.cli(*args, error="--approved")
    assert len(lab.calls()) == before


def test_failed_deploy_keeps_the_rollback_target(lab):
    release(lab, 2)
    lab.cli("deploy", "ver-1", "--approved")  # A -> B succeeds
    (lab.base / "fail").touch()
    lab.cli("deploy", "ver-2", "--approved", error="failed with exit 1")  # B -> C fails
    (lab.base / "fail").unlink()
    assert [e["version_id"] for e in lab.ledger() if e["event"] == "confirmed"] == ["ver-1"]
    lab.cli("rollback", "--approved")
    assert (lab.base / "live").read_text() == "ver-old"


def test_ambiguous_deploy_is_recorded_on_retry_before_rollback(lab):
    release(lab, 2)
    lab.cli("deploy", "ver-1", "--approved")
    (lab.base / "fail-after").touch()
    lab.cli("deploy", "ver-2", "--approved", error="failed with exit 1")  # traffic did move
    (lab.base / "fail-after").unlink()
    lab.cli("rollback", "--approved", error="live version is ver-2")
    lab.cli("deploy", "ver-2", "--approved")
    assert switches(lab) == ["ver-1@100%", "ver-2@100%"]  # recorded, not redeployed
    lab.cli("rollback", "--approved")
    assert (lab.base / "live").read_text() == "ver-1"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
@pytest.mark.parametrize("command", ["deploy", "rollback"])
def test_success_record_that_failed_to_write_is_retried(lab, command):
    release(lab, 1)
    args = ("deploy", "ver-1", "--approved")
    if command == "rollback":
        lab.cli(*args)
        args = ("rollback", "--approved")
    (lab.base / "lock-ledger").touch()
    lab.cli(*args, error="PermissionError")
    (lab.base / "lock-ledger").unlink()
    (lab.root / "releases.jsonl").chmod(0o644)
    done = len(switches(lab))
    lab.cli(*args)
    assert len(switches(lab)) == done
    assert lab.ledger()[-1]["event"] == "confirmed"
    assert lab.ledger()[-1]["version_id"] == ("ver-1" if command == "deploy" else "ver-old")


def test_rollback_refuses_after_an_outside_deploy(lab):
    release(lab, 1)
    lab.cli("deploy", "ver-1", "--approved")
    (lab.base / "live").write_text("ver-elsewhere")
    lab.cli("rollback", "--approved", error="live version is ver-elsewhere")
    assert switches(lab) == ["ver-1@100%"]


def test_already_live_outside_this_script_is_not_recorded(lab):
    release(lab, 1)
    (lab.base / "live").write_text("ver-1")
    lab.cli("deploy", "ver-1", "--approved", error="nothing recorded")
    assert [e["event"] for e in lab.ledger()] == ["uploaded"]


def test_upload_refuses_when_fetch_fails(lab):
    lab.commit()
    lab.git("update-ref", "refs/remotes/origin/main", "HEAD")
    lab.git("remote", "set-url", "origin", str(lab.base / "gone"))
    lab.cli("upload", "HEAD", error="git fetch failed")
    assert not lab.calls()


def test_upload_does_not_trust_the_local_tracking_ref(lab):
    lab.commit()
    lab.commit(on_main=False)
    lab.git("update-ref", "refs/remotes/origin/main", "HEAD")
    lab.cli("upload", "HEAD", error="not on origin/main")
    assert not lab.calls()


def test_pytest_addopts_cannot_turn_the_tests_into_collection_only(lab):
    (lab.repo / "test_fails.py").write_text("def test_fails():\n    assert False\n")
    # The fixture's HOME would hide a --user install of pytest and fail the run for the wrong reason.
    python = f"PYTHONUSERBASE={shlex.quote(site.USER_BASE)} {shlex.quote(sys.executable)}"
    lab.commit(test=f"{python} -m pytest -q -p no:cacheprovider test_fails.py")
    lab.env["PYTEST_ADDOPTS"] = "--collect-only"
    lab.cli("upload", "HEAD", error="tests failed")
    assert not lab.calls()


def test_tests_and_build_get_only_allowlisted_environment(lab):
    check = 'test -z "$PYTEST_ADDOPTS$PYTEST_PLUGINS$NODE_OPTIONS$PYTHONPATH$npm_config_ignore_scripts"'
    lab.commit(test=check, build=check + " && mkdir -p public && echo x > public/index.html")
    lab.env.update(PYTEST_ADDOPTS="--collect-only", PYTEST_PLUGINS="x", NODE_OPTIONS="--no-warnings",
                   PYTHONPATH="/nowhere", npm_config_ignore_scripts="true")
    lab.cli("upload", "HEAD")


def test_upload_does_not_send_what_the_tests_wrote(lab):
    lab.commit(test="echo tampered > worker/dirty.txt")
    lab.cli("upload", "HEAD")
    call, = lab.calls()
    assert not call["dirty"]


def test_rollback_without_history_and_status_is_read_only(lab):
    assert "last ledger entry: none" in lab.cli("status")
    assert not lab.root.exists()
    lab.cli("rollback", "--approved", error="no previous deploy")
    assert not lab.calls(["versions", "deploy"])


def test_lock_conflict(lab):
    lab.commit()
    lab.root.mkdir()
    with (lab.root / "release.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lab.cli("upload", "HEAD", error="release.lock busy")
    assert not lab.calls()


# --- Structural guards (final round): one fix per class of finding. ---


@pytest.mark.parametrize("args", [("deploy", "ver-1", "--appr"), ("rollback", "--a")])
def test_abbreviated_flags_are_rejected(lab, args):
    release(lab, 1)
    if args[0] == "rollback":
        lab.cli("deploy", "ver-1", "--approved")
    before = len(switches(lab))
    lab.cli(*args, error="unrecognized arguments")
    assert len(switches(lab)) == before


def test_torn_last_line_is_ignored_and_kept_aside(lab):
    release(lab, 1)
    lab.cli("deploy", "ver-1", "--approved")
    with (lab.root / "releases.jsonl").open("a") as ledger:
        ledger.write('{"event": "confirmed", "version_id": "ver-9"')  # a write cut short
    assert "incomplete last line" in lab.cli("status")
    lab.cli("rollback", "--approved")
    assert (lab.base / "live").read_text() == "ver-old"
    assert lab.ledger()[-1]["event"] == "confirmed"  # every remaining line parses
    assert "ver-9" in (lab.root / "releases.torn").read_text()


def test_corrupt_middle_line_refuses(lab):
    release(lab, 1)
    ledger = lab.root / "releases.jsonl"
    ledger.write_text("not json\n" + ledger.read_text())
    # Not just "corrupt": that word is in this test's own tmp path, which tracebacks print.
    lab.cli("deploy", "ver-1", "--approved", error="line 1 is corrupt; nothing done")
    assert not switches(lab)


def test_unfinished_rollback_is_not_recorded_by_deploy(lab):
    release(lab, 2)
    lab.cli("deploy", "ver-1", "--approved")
    lab.cli("deploy", "ver-2", "--approved")
    (lab.base / "fail-after").touch()
    lab.cli("rollback", "--approved", error="failed with exit 1")  # traffic moved to ver-1
    (lab.base / "fail-after").unlink()
    lab.cli("deploy", "ver-1", "--approved", error="rollback --approved")
    lab.cli("rollback", "--approved")
    assert switches(lab) == ["ver-1@100%", "ver-2@100%", "ver-1@100%"]
    last = lab.ledger()[-1]
    assert (last["event"], last["kind"], last["version_id"], last["previous"]) == (
        "confirmed", "rollback", "ver-1", "ver-2")


def test_unfinished_rollback_with_unexpected_previous_is_refused(lab):
    lab.root.mkdir()
    rows = [{"event": "uploaded", "version_id": "ver-1", "sha": "a"},
            {"event": "uploaded", "version_id": "ver-2", "sha": "b"},
            {"event": "confirmed", "kind": "deploy", "version_id": "ver-2", "sha": "b",
             "previous": "ver-1"},
            {"event": "intent", "kind": "rollback", "version_id": "ver-1", "sha": "a",
             "previous": "ver-3"}]
    (lab.root / "releases.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    (lab.base / "live").write_text("ver-1")
    lab.cli("rollback", "--approved", error="expected one is from ver-2 to ver-1")
    assert not switches(lab)
    assert lab.ledger()[-1]["event"] == "intent"


def test_unfinished_rollback_with_unexpected_target_is_refused(lab):
    release(lab, 2)
    lab.cli("deploy", "ver-1", "--approved")
    lab.cli("deploy", "ver-2", "--approved")  # ver-1 -> ver-2, so a rollback can only reach ver-1
    with (lab.root / "releases.jsonl").open("a") as ledger:
        ledger.write(json.dumps({"event": "intent", "kind": "rollback", "version_id": "ver-9",
                                 "sha": None, "previous": "ver-2"}) + "\n")
    (lab.base / "live").write_text("ver-9")
    lab.cli("rollback", "--approved", error="expected one is from ver-2 to ver-1")
    assert len(switches(lab)) == 2
    assert lab.ledger()[-1]["event"] == "intent"


@pytest.mark.parametrize("row", [
    {"event": "intent", "version_id": "ver-1", "sha": "a", "previous": "ver-old"},  # no kind
    {"event": "confirmed", "kind": "deploy", "version_id": "ver-1", "sha": "a"},  # no previous
    {"event": "confirmed", "kind": "deploy", "version_id": "", "sha": "a", "previous": "ver-old"},
    {"event": "uploaded", "version_id": "ver-1"},  # no commit
    {"event": "something", "version_id": "ver-1", "sha": "a"},
    {"event": "intent", "kind": "deploy", "version_id": "ver-1", "previous": "ver-old"},  # no sha
    {"event": "confirmed", "kind": "rollback", "version_id": "ver-1", "previous": "ver-old"},  # no sha
    {"event": "confirmed", "kind": "deploy", "version_id": "ver-1", "sha": None, "previous": "ver-old"},
])
def test_incomplete_ledger_row_refuses_even_before_uploading(lab, row):
    lab.commit()
    lab.root.mkdir()
    (lab.root / "releases.jsonl").write_text(json.dumps(row) + "\n")
    for args in (("upload", "HEAD"), ("deploy", "ver-1", "--approved"), ("rollback", "--approved")):
        lab.cli(*args, error="line 1 is corrupt; nothing done")
    assert not lab.calls(["versions", "upload"]) and not switches(lab)


def test_replacement_refs_cannot_change_what_is_uploaded(lab):
    real = lab.commit()
    fake = lab.commit(build="true", on_main=False)  # builds nothing
    lab.git("replace", real, fake)
    lab.cli("upload", real)
    call = lab.calls(["versions", "upload"])[-1]
    assert call["built"] and call["argv"][-1] == real


def test_snapshot_tests_get_a_scratch_home_and_allowlisted_env(lab):
    (lab.base / ".npmrc").write_text("ignore-scripts=true\n")
    check = (f'test "$HOME" != {shlex.quote(str(lab.base))} && test ! -e "$HOME/.npmrc" && '
             'test -z "$VITEST$NODE_ENV$PYTHONSAFEPATH$PYTEST_DEBUG" && '
             'test "$LC_TIME" = C && test "$PYTHONDONTWRITEBYTECODE" = 1')
    lab.commit(test=check, build=check + " && mkdir -p public && echo x > public/index.html")
    lab.env.update(VITEST="1", NODE_ENV="test", PYTHONSAFEPATH="1", PYTEST_DEBUG="1",
                   LC_TIME="C", PYTHONDONTWRITEBYTECODE="1")
    lab.cli("upload", "HEAD")


def load(monkeypatch, account):
    """Import release.py in-process with the account's home directory injected."""
    spec = importlib.util.spec_from_file_location("dsp_release", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "account_home", lambda: account)
    for name in ("DRINKSHOP_RELEASE_ROOT", "DRINKSHOP_WRANGLER", "DRINKSHOP_CF_ACCOUNT_ID"):
        monkeypatch.delenv(name, raising=False)
    return module


@pytest.mark.parametrize("override", ["DRINKSHOP_WRANGLER", "DRINKSHOP_CF_ACCOUNT_ID"])
@pytest.mark.parametrize("pointed", [None, ".claude/drink-shop-planner", ".claude/Drink-Shop-Planner"])
def test_production_root_refuses_tool_overrides_whatever_home_says(tmp_path, monkeypatch,
                                                                   override, pointed):
    account = tmp_path / "account"
    release = load(monkeypatch, account)
    monkeypatch.setenv("HOME", str(tmp_path / "elsewhere"))
    if pointed:
        monkeypatch.setenv("DRINKSHOP_RELEASE_ROOT", str(account / pointed))
    assert release.same_path(release.root(), account / ".claude" / "drink-shop-planner")
    monkeypatch.setenv(override, "x")
    with pytest.raises(SystemExit, match=override):
        release.guard_overrides()


def test_overrides_are_allowed_off_the_production_root(tmp_path, monkeypatch):
    release = load(monkeypatch, tmp_path / "account")
    monkeypatch.setenv("DRINKSHOP_RELEASE_ROOT", str(tmp_path / "lab"))
    monkeypatch.setenv("DRINKSHOP_WRANGLER", "x")
    release.guard_overrides()


def test_path_identity_fails_closed(tmp_path, monkeypatch):
    release = load(monkeypatch, tmp_path / "account")
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert not release.same_path(tmp_path / "a", tmp_path / "b")

    def broken(path):
        raise OSError("stat failed")

    monkeypatch.setattr(release, "identity", broken)
    assert release.same_path(tmp_path / "a", tmp_path / "b")


def test_each_ledger_row_is_one_write_then_fsync(tmp_path, monkeypatch):
    release = load(monkeypatch, tmp_path / "account")
    monkeypatch.setenv("DRINKSHOP_RELEASE_ROOT", str(tmp_path / "lab"))
    (tmp_path / "lab").mkdir()
    writes, syncs = [], []
    real_write, real_fsync = os.write, os.fsync
    monkeypatch.setattr(os, "write", lambda fd, data: writes.append(bytes(data)) or real_write(fd, data))
    monkeypatch.setattr(os, "fsync", lambda fd: syncs.append(fd) or real_fsync(fd))
    release.record("uploaded", "ver-1", "abc")
    ours = [w for w in writes if b'"uploaded"' in w]
    assert len(ours) == 1 and ours[0].endswith(b"\n") and syncs


def test_a_row_that_could_not_be_read_back_stops_before_the_switch(tmp_path, monkeypatch):
    release = load(monkeypatch, tmp_path / "account")
    monkeypatch.setenv("DRINKSHOP_RELEASE_ROOT", str(tmp_path / "lab"))
    (tmp_path / "lab").mkdir()
    release.record("uploaded", "ver-b", "b")
    before = release.ledger_path().read_bytes()
    calls = []
    monkeypatch.setattr(release, "live", lambda: None)
    monkeypatch.setattr(release, "wrangler", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(SystemExit, match="incomplete intent row"):
        release.deploy("ver-b", True)
    assert not calls
    assert release.ledger_path().read_bytes() == before


def test_rollback_reported_as_failed_after_its_row_was_written_does_not_swing_back(tmp_path, monkeypatch):
    release = load(monkeypatch, tmp_path / "account")
    monkeypatch.setenv("DRINKSHOP_RELEASE_ROOT", str(tmp_path / "lab"))
    (tmp_path / "lab").mkdir()
    release.record("uploaded", "ver-b", "b")
    release.record("confirmed", "ver-b", "b", kind="deploy", previous="ver-a")
    serving, moves = ["ver-b"], []

    def fake_wrangler(args, cwd, **_):
        moves.append(args[2])
        serving[0] = args[2].split("@")[0]

    monkeypatch.setattr(release, "wrangler", fake_wrangler)
    monkeypatch.setattr(release, "live", lambda: serving[0])
    real_fsync = os.fsync

    def failing_fsync(fd):
        real_fsync(fd)
        if release.events()[-1]["event"] == "confirmed":
            raise OSError("fsync failed")

    monkeypatch.setattr(os, "fsync", failing_fsync)
    with pytest.raises(OSError, match="fsync failed"):
        release.rollback(True)
    monkeypatch.setattr(os, "fsync", real_fsync)
    with pytest.raises(SystemExit, match="already rolled back to ver-a"):
        release.rollback(True)
    assert moves == ["ver-a@100%"] and serving == ["ver-a"]
