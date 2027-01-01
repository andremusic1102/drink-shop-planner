#!/usr/bin/env python3
"""Release the Worker from a tested commit on main through Cloudflare versions (docs/adr/0001).

  upload <commit>                 fetch origin, export the commit, test and build it,
                                  `wrangler versions upload` (no traffic)
  deploy <version-id> --approved  send 100% of traffic to an uploaded version. SWITCH STEP
  rollback --approved             redeploy what was live before the last successful switch. SWITCH STEP
  status                          read-only: live deployment and the last ledger entry

--approved only guards against an accidental run; the real gate is Andre's go-ahead each time.

Environment overrides: DRINKSHOP_RELEASE_ROOT (ledger directory, default
~/.claude/drink-shop-planner of the account, not of $HOME). Off that production root only, also
DRINKSHOP_WRANGLER (executable) and DRINKSHOP_CF_ACCOUNT_ID. Stdlib only.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import pwd
import subprocess
import sys
import tarfile
import tempfile
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
WORKER = "drink-shop-planner"
# The personal account that owns andremusic.dev. Always set explicitly: GOAL section 6 forbids
# inheriting whatever account the shell happens to point at.
ACCOUNT_ID = "639b345cf87fb5c385e13bcfe5f2fe09"
MAIN = "refs/remotes/origin/main"
# The only variables the snapshot's tests and build inherit, plus LC_* and a scratch HOME. Anything
# else could skip tests (PYTEST_*, PYTHON*, NODE_*, npm_config_*, VITEST*) or reach the real
# ledger, Cloudflare or checkout (DRINKSHOP_*, CLOUDFLARE_*).
TEST_ENV = ("PATH", "TMPDIR", "LANG", "USER", "LOGNAME", "PYTHONDONTWRITEBYTECODE")
# Tool overrides that only a lab root may use: on the production root they would let a fake
# wrangler or another account stand in for the real one.
OVERRIDES = ("DRINKSHOP_WRANGLER", "DRINKSHOP_CF_ACCOUNT_ID")


def account_home():
    """The account's home from the password database; $HOME is caller-controlled."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def default_root():
    return account_home() / ".claude" / WORKER


def root():
    return Path(os.environ.get("DRINKSHOP_RELEASE_ROOT") or default_root()).resolve()


def identity(path):
    status = os.stat(path)
    return status.st_dev, status.st_ino


def same_path(a, b):
    """Whether a and b name the same directory. Any doubt answers yes (the safe side)."""
    try:
        a, b = Path(a).resolve(), Path(b).resolve()
        if a.exists() and b.exists():
            return identity(a) == identity(b)
        # Not created yet: compare the names the way a case-insensitive APFS volume would.
        def norm(p):
            return unicodedata.normalize("NFD", str(p)).casefold()
        return norm(a) == norm(b)
    except OSError:
        return True


def guard_overrides():
    if not same_path(root(), default_root()):
        return
    used = [name for name in OVERRIDES if os.environ.get(name)]
    if used:
        raise SystemExit(f"{', '.join(used)} may not be set on the production release root "
                         f"{default_root()}; unset it, or point DRINKSHOP_RELEASE_ROOT at a lab root")


def ledger_path():
    return root() / "releases.jsonl"


def read_ledger():
    """(rows, torn): torn is an incomplete last line, which counts as never written."""
    path = ledger_path()
    if not path.exists():
        return [], b""
    *lines, torn = path.read_bytes().split(b"\n")
    rows = []
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if not isinstance(row, dict) or not well_formed(row):
            raise SystemExit(f"{path} line {number} is corrupt; nothing done. Fix it by hand "
                             "(move a copy to ~/.Trash first)")
        rows.append(row)
    return rows, torn


def events():
    return read_ledger()[0]


def well_formed(row):
    """Rows decide what gets live traffic, so one that says less than it should is corrupt."""
    def text(key):
        return isinstance(row.get(key), str) and bool(row[key])
    if not text("version_id"):
        return False
    if row.get("event") == "uploaded":
        return text("sha")
    # Only a rollback can target a version that predates this script and has no known SHA.
    return (row.get("event") in ("intent", "confirmed") and row.get("kind") in ("deploy", "rollback")
            and text("previous") and "sha" in row
            and (text("sha") or (row["kind"] == "rollback" and row["sha"] is None)))


def record(event, version_id, sha, **extra):
    """Append one row: a single write, then fsync. Caller holds the lock."""
    row = {"ts": datetime.now(timezone.utc).isoformat(), "event": event,
           "version_id": version_id, "sha": sha, **extra}
    if not well_formed(row):
        raise SystemExit(f"refusing to write an incomplete {event} row: {json.dumps(row)}")
    path = ledger_path()
    torn = read_ledger()[1]
    if torn:
        # Keep the fragment aside, then cut it off so the new row starts on its own line.
        with (root() / "releases.torn").open("ab") as aside:
            aside.write(torn + b"\n")
            aside.flush()
            os.fsync(aside.fileno())
        os.truncate(path, path.stat().st_size - len(torn))
    line = (json.dumps(row) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        if os.write(fd, line) != len(line):
            raise SystemExit(f"short write to {path}; check the disk, then rerun")
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def locked():
    root().mkdir(parents=True, exist_ok=True)
    with (root() / "release.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("release.lock busy") from None
        yield


def wrangler(args, cwd, capture=False, output_file=None):
    env = dict(os.environ)
    env["CLOUDFLARE_ACCOUNT_ID"] = env.get("DRINKSHOP_CF_ACCOUNT_ID") or ACCOUNT_ID
    if output_file:
        env["WRANGLER_OUTPUT_FILE_PATH"] = str(output_file)
    command = [env.get("DRINKSHOP_WRANGLER") or "wrangler", *args]
    try:
        result = subprocess.run(command, check=False, cwd=cwd, env=env, text=True,
                                stdout=subprocess.PIPE if capture else None)
    except OSError as exc:
        raise SystemExit(f"cannot run wrangler: {exc}") from None
    if result.returncode:
        raise SystemExit(f"wrangler {' '.join(args[:2])} failed with exit {result.returncode}")
    return result.stdout


def live():
    """Server-side readback: the single version that currently gets all traffic."""
    out = wrangler(["deployments", "status", "--name", WORKER, "--json"], root(), capture=True)
    try:
        versions = json.loads(out)["versions"]
        full = [v["version_id"] for v in versions if v["percentage"] == 100]
    except (ValueError, KeyError, TypeError):
        raise SystemExit("cannot parse `wrangler deployments status --json`") from None
    if len(versions) != 1 or len(full) != 1:
        raise SystemExit("live deployment is split between versions; resolve it by hand first")
    return full[0]


def git(*args):
    # Replacement refs would let the exported files differ from the commit the ledger names.
    env = {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"}
    return subprocess.run(["git", *args], check=False, cwd=REPO, text=True, capture_output=True,
                          env=env)


def export(sha, archive, destination):
    if git("archive", "-o", str(archive), sha).returncode:
        raise SystemExit("git archive failed")
    with tarfile.open(archive) as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(destination, filter="data")
        else:  # Python without PEP 706; the archive is our own git archive.
            tar.extractall(destination)


def test_env(home):
    """Allowlisted variables and a scratch HOME, so ~/.npmrc, ~/.claude and the like stay out.

    Only the user-site package directories are linked in, so a `pip --user` pytest still runs.
    """
    env = {k: v for k, v in os.environ.items() if k in TEST_ENV or k.startswith("LC_")}
    for relative in ("Library/Python", ".local/lib"):
        source = account_home() / relative
        if source.is_dir():
            (home / relative).parent.mkdir(parents=True, exist_ok=True)
            (home / relative).symlink_to(source, target_is_directory=True)
    home.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(home)
    return env


def upload(ref):
    # The local tracking ref may be stale or hand-edited; only what origin says now counts.
    if git("fetch", "--no-tags", "origin", f"+refs/heads/main:{MAIN}").returncode:
        raise SystemExit("git fetch failed; cannot tell what is on origin/main, nothing uploaded")
    found = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
    if found.returncode:
        raise SystemExit(f"unknown commit: {ref}")
    sha = found.stdout.strip()
    short = sha[:12]
    if git("merge-base", "--is-ancestor", sha, MAIN).returncode:
        raise SystemExit(f"{short} is not on origin/main (merge first)")
    with locked(), tempfile.TemporaryDirectory(prefix="dsp-release-") as tmp:
        events()  # a corrupt ledger must refuse before the upload, not after it
        archive = Path(tmp) / "release.tar"
        clean = test_env(Path(tmp) / "home")
        tested = Path(tmp) / "tested"
        export(sha, archive, tested)
        test = json.loads((tested / ".claude-verify.json").read_text())["test"]
        if subprocess.run(test, check=False, shell=True, cwd=tested, env=clean).returncode:
            raise SystemExit(f"tests failed on {short}; nothing uploaded")
        # A second export: whatever the tests wrote into theirs never gets uploaded.
        snapshot = Path(tmp) / "snapshot"
        export(sha, archive, snapshot)
        worker = snapshot / "worker"
        build = json.loads((worker / "package.json").read_text())["scripts"]["build"]
        if subprocess.run(build, check=False, shell=True, cwd=worker, env=clean).returncode:
            raise SystemExit(f"build failed on {short}; nothing uploaded")
        output = Path(tmp) / "wrangler-output.jsonl"
        wrangler(["versions", "upload", "--tag", short, "--message", sha], worker,
                 output_file=output)
        ids = []
        if output.exists():
            rows = [json.loads(line) for line in output.read_text().splitlines() if line.strip()]
            ids = [r.get("version_id") for r in rows if r.get("type") == "version-upload"]
        if not ids or not ids[-1]:
            raise SystemExit("upload reported no version id; check `wrangler versions list`")
        record("uploaded", ids[-1], sha)
        print(f"uploaded {short} as version {ids[-1]} (no traffic yet)")


def successes():
    """Switches that the server readback confirmed; only these define the rollback target."""
    return [e for e in events() if e["event"] == "confirmed"]


def pending(version_id):
    """The latest unconfirmed intent to switch to version_id since the last success, if any."""
    found = None
    for row in events():
        if row["event"] == "confirmed":
            found = None
        elif row["event"] == "intent" and row.get("version_id") == version_id:
            found = row
    return found


def confirm(attempt):
    record("confirmed", attempt["version_id"], attempt["sha"],
           kind=attempt["kind"], previous=attempt["previous"])
    print(f"live: {attempt['version_id']} (commit {attempt['sha'] or 'unknown'}), "
          f"was {attempt['previous']}")


def switch(kind, target, sha, previous):
    """Caller holds the lock. The intent (kind, target, expected previous) is logged first;
    success only after the readback."""
    record("intent", target, sha, kind=kind, previous=previous)
    wrangler(["versions", "deploy", f"{target}@100%", "-y", "--name", WORKER,
              "--message", sha or kind], root())
    now = live()
    if now != target:
        raise SystemExit(f"readback mismatch: live is {now}, expected {target}")
    confirm({"kind": kind, "version_id": target, "sha": sha, "previous": previous})


def sha_of(version_id):
    return next((e["sha"] for e in reversed(events())
                 if e["event"] == "uploaded" and e["version_id"] == version_id), None)


def require(approved, command):
    if not approved:
        raise SystemExit(f"{command} switches live traffic; pass --approved only after Andre says yes")


def deploy(version_id, approved):
    require(approved, "deploy")
    with locked():
        sha = sha_of(version_id)
        if not sha:
            raise SystemExit(f"version {version_id} was not uploaded by this script; run upload first")
        previous = live()
        if previous != version_id:
            switch("deploy", version_id, sha, previous)
            return
        # Already live: an earlier run may have switched without recording the success.
        attempt, done = pending(version_id), successes()
        if attempt and attempt["kind"] != "deploy":
            raise SystemExit(f"an unfinished {attempt['kind']} to {version_id} is pending; run "
                             f"`{attempt['kind']} --approved` to record it, nothing recorded")
        if attempt:
            confirm(attempt)
        elif done and done[-1]["version_id"] == version_id:
            print(f"already live: {version_id}")
        else:
            raise SystemExit(f"{version_id} is already live but this script did not switch to it; "
                             "nothing recorded")


def rollback(approved):
    require(approved, "rollback")
    with locked():
        if not any(e["event"] in ("intent", "confirmed") for e in events()):
            raise SystemExit("no previous deploy in releases.jsonl")
        now = live()
        attempt, done = pending(now), successes()
        last = done[-1] if done else None
        if last and last["kind"] == "rollback" and now == last["version_id"]:
            # Never swing back. The caller may be retrying a rollback whose success row was written
            # but reported as failed (fsync), and the version it left is the one that broke.
            raise SystemExit(f"already rolled back to {now}; nothing done. To go forward again, run "
                             f"`deploy {last['previous']} --approved`")
        if attempt and attempt["kind"] == "rollback":
            # An earlier rollback switched but was not recorded. It must be exactly the one the last
            # success defines; anything else means the ledger and the server disagree.
            expected = (last["version_id"], last["previous"]) if last else (None, None)
            if (attempt["previous"], now) != expected:
                raise SystemExit(f"unfinished rollback from {attempt['previous']} to {now}, but the "
                                 f"expected one is from {expected[0]} to {expected[1]}; "
                                 "resolve it by hand")
            confirm(attempt)
            return
        if not last:
            raise SystemExit("no successful deploy recorded; if a deploy moved traffic and then "
                             "failed, run `deploy <version-id> --approved` again to record it")
        if now != last["version_id"]:
            raise SystemExit(f"live version is {now} but the last recorded switch made "
                             f"{last['version_id']} live; refusing to guess. If a deploy of {now} "
                             f"failed midway, run `deploy {now} --approved` to record it; if someone "
                             "deployed outside this script, resolve it by hand")
        switch("rollback", last["previous"], sha_of(last["previous"]), now)


def status():
    rows, torn = read_ledger()
    print("last ledger entry:", json.dumps(rows[-1]) if rows else "none")
    if torn:
        print(f"incomplete last line ({len(torn)} bytes) ignored; the next write moves it to "
              "releases.torn")
    cwd = root() if root().is_dir() else Path(tempfile.gettempdir())
    wrangler(["deployments", "status", "--name", WORKER], cwd)


def main():
    # allow_abbrev=False everywhere: `--a` must never be read as `--approved`.
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("upload", allow_abbrev=False).add_argument("commit")
    deploying = commands.add_parser("deploy", allow_abbrev=False)
    deploying.add_argument("version_id")
    deploying.add_argument("--approved", action="store_true")
    commands.add_parser("rollback", allow_abbrev=False).add_argument("--approved", action="store_true")
    commands.add_parser("status", allow_abbrev=False)
    args = parser.parse_args()
    sys.stdout.reconfigure(line_buffering=True)
    guard_overrides()
    if args.command == "upload":
        upload(args.commit)
    elif args.command == "deploy":
        deploy(args.version_id, args.approved)
    elif args.command == "rollback":
        rollback(args.approved)
    else:
        status()


if __name__ == "__main__":
    main()
