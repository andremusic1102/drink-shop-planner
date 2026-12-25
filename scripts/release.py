#!/usr/bin/env python3
"""Release the Worker from a tested commit on main through Cloudflare versions (docs/adr/0001).

  upload <commit>                 fetch origin, export the commit, test and build it,
                                  `wrangler versions upload` (no traffic)
  deploy <version-id> --approved  send 100% of traffic to an uploaded version. SWITCH STEP
  rollback --approved             redeploy what was live before the last successful switch. SWITCH STEP
  status                          read-only: live deployment and the last ledger entry

--approved only guards against an accidental run; the real gate is Andre's go-ahead each time.

Environment overrides: DRINKSHOP_WRANGLER (executable), DRINKSHOP_RELEASE_ROOT (ledger directory,
default ~/.claude/drink-shop-planner), DRINKSHOP_CF_ACCOUNT_ID. Stdlib only.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
WORKER = "drink-shop-planner"
# The personal account that owns andremusic.dev. Always set explicitly: GOAL section 6 forbids
# inheriting whatever account the shell happens to point at.
ACCOUNT_ID = "639b345cf87fb5c385e13bcfe5f2fe09"
MAIN = "refs/remotes/origin/main"
# The only variables the snapshot's tests and build inherit. Anything else could skip tests
# (PYTEST_ADDOPTS, NODE_OPTIONS, npm_config_*) or reach the real ledger, Cloudflare or checkout.
TEST_ENV = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "USER", "LOGNAME")


def root():
    default = Path.home() / ".claude" / WORKER
    return Path(os.environ.get("DRINKSHOP_RELEASE_ROOT") or default).resolve()


def events():
    ledger = root() / "releases.jsonl"
    if not ledger.exists():
        return []
    return [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]


def record(event, version_id, sha, **extra):
    row = {"ts": datetime.now(timezone.utc).isoformat(), "event": event,
           "version_id": version_id, "sha": sha, **extra}
    with (root() / "releases.jsonl").open("a") as ledger:
        ledger.write(json.dumps(row) + "\n")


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
    return subprocess.run(["git", *args], check=False, cwd=REPO, text=True, capture_output=True)


def export(sha, archive, destination):
    if git("archive", "-o", str(archive), sha).returncode:
        raise SystemExit("git archive failed")
    with tarfile.open(archive) as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(destination, filter="data")
        else:  # Python without PEP 706; the archive is our own git archive.
            tar.extractall(destination)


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
        archive = Path(tmp) / "release.tar"
        clean = {k: os.environ[k] for k in TEST_ENV if k in os.environ}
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
    """The latest unconfirmed switch to version_id since the last success, if any."""
    found = None
    for row in events():
        if row["event"] == "confirmed":
            found = None
        elif row["event"] in ("deploy", "rollback") and row["version_id"] == version_id:
            found = row
    return found


def confirm(attempt):
    record("confirmed", attempt["version_id"], attempt["sha"],
           previous=attempt["previous"], action=attempt["event"])
    print(f"live: {attempt['version_id']} (commit {attempt['sha'] or 'unknown'}), "
          f"was {attempt['previous']}")


def switch(event, target, sha, previous):
    """Caller holds the lock. The attempt is logged first; success only after the readback."""
    record(event, target, sha, previous=previous)
    wrangler(["versions", "deploy", f"{target}@100%", "-y", "--name", WORKER,
              "--message", sha or event], root())
    now = live()
    if now != target:
        raise SystemExit(f"readback mismatch: live is {now}, expected {target}")
    confirm({"event": event, "version_id": target, "sha": sha, "previous": previous})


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
        if not any(e["event"] in ("deploy", "rollback", "confirmed") for e in events()):
            raise SystemExit("no previous deploy in releases.jsonl")
        now = live()
        attempt = pending(now)
        if attempt and attempt["event"] == "rollback":
            confirm(attempt)  # an earlier rollback switched but was not recorded
            return
        done = successes()
        if not done:
            raise SystemExit("no successful deploy recorded; if a deploy moved traffic and then "
                             "failed, run `deploy <version-id> --approved` again to record it")
        last = done[-1]
        if now != last["version_id"]:
            raise SystemExit(f"live version is {now} but the last recorded switch made "
                             f"{last['version_id']} live; refusing to guess. If a deploy of {now} "
                             f"failed midway, run `deploy {now} --approved` to record it; if someone "
                             "deployed outside this script, resolve it by hand")
        switch("rollback", last["previous"], sha_of(last["previous"]), now)


def status():
    rows = events()
    print("last ledger entry:", json.dumps(rows[-1]) if rows else "none")
    cwd = root() if root().is_dir() else Path(tempfile.gettempdir())
    wrangler(["deployments", "status", "--name", WORKER], cwd)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("upload").add_argument("commit")
    deploying = commands.add_parser("deploy")
    deploying.add_argument("version_id")
    deploying.add_argument("--approved", action="store_true")
    commands.add_parser("rollback").add_argument("--approved", action="store_true")
    commands.add_parser("status")
    args = parser.parse_args()
    sys.stdout.reconfigure(line_buffering=True)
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
