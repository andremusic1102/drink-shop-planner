#!/usr/bin/env python3
"""Release the Worker from a tested commit on main through Cloudflare versions (docs/adr/0001).

  upload <commit>      export the commit, test and build it, `wrangler versions upload` (no traffic)
  deploy <version-id>  send 100% of traffic to an uploaded version   (needs Andre's go-ahead each time)
  rollback             redeploy what was live before the last deploy (needs Andre's go-ahead each time)
  status               read-only: live deployment and the last ledger entry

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
# Not passed to the snapshot's tests, so they cannot reach the real ledger, Cloudflare or checkout.
PRIVATE_ENV = ("DRINKSHOP_", "CLOUDFLARE_", "CF_", "WRANGLER_", "GIT_")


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


def upload(ref):
    found = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
    if found.returncode:
        raise SystemExit(f"unknown commit: {ref}")
    sha = found.stdout.strip()
    if git("merge-base", "--is-ancestor", sha, MAIN).returncode:
        raise SystemExit(f"{sha[:7]} is not on origin/main (fetch first, merge first)")
    with locked(), tempfile.TemporaryDirectory(prefix="dsp-release-") as tmp:
        snapshot = Path(tmp) / "snapshot"
        archive = Path(tmp) / "release.tar"
        if git("archive", "-o", str(archive), sha).returncode:
            raise SystemExit("git archive failed")
        with tarfile.open(archive) as tar:
            if hasattr(tarfile, "data_filter"):
                tar.extractall(snapshot, filter="data")
            else:  # Python without PEP 706; the archive is our own git archive.
                tar.extractall(snapshot)
        clean = {k: v for k, v in os.environ.items() if not k.startswith(PRIVATE_ENV)}
        test = json.loads((snapshot / ".claude-verify.json").read_text())["test"]
        if subprocess.run(test, check=False, shell=True, cwd=snapshot, env=clean).returncode:
            raise SystemExit(f"tests failed on {sha[:7]}; nothing uploaded")
        worker = snapshot / "worker"
        build = json.loads((worker / "package.json").read_text())["scripts"]["build"]
        if subprocess.run(build, check=False, shell=True, cwd=worker, env=clean).returncode:
            raise SystemExit(f"build failed on {sha[:7]}; nothing uploaded")
        output = Path(tmp) / "wrangler-output.jsonl"
        wrangler(["versions", "upload", "--tag", sha[:7], "--message", sha], worker,
                 output_file=output)
        ids = []
        if output.exists():
            rows = [json.loads(line) for line in output.read_text().splitlines() if line.strip()]
            ids = [r.get("version_id") for r in rows if r.get("type") == "version-upload"]
        if not ids or not ids[-1]:
            raise SystemExit("upload reported no version id; check `wrangler versions list`")
        record("uploaded", ids[-1], sha)
        print(f"uploaded {sha[:7]} as version {ids[-1]} (no traffic yet)")


def switch(event, target, sha):
    """Caller holds the lock. Record before acting so an ambiguous failure can still be undone."""
    previous = live()
    if previous == target:
        print(f"already live: {target}")
        return
    record(event, target, sha, previous=previous)
    wrangler(["versions", "deploy", f"{target}@100%", "-y", "--name", WORKER,
              "--message", sha or event], root())
    now = live()
    if now != target:
        raise SystemExit(f"readback mismatch: live is {now}, expected {target}")
    record("confirmed", target, sha)
    print(f"live: {target} (commit {sha or 'unknown'}), was {previous}")


def sha_of(version_id):
    return next((e["sha"] for e in reversed(events())
                 if e["event"] == "uploaded" and e["version_id"] == version_id), None)


def deploy(version_id):
    with locked():
        sha = sha_of(version_id)
        if not sha:
            raise SystemExit(f"version {version_id} was not uploaded by this script; run upload first")
        switch("deploy", version_id, sha)


def rollback():
    with locked():
        switched = [e for e in events() if e["event"] in ("deploy", "rollback")]
        if not switched:
            raise SystemExit("no previous deploy in releases.jsonl")
        target = switched[-1]["previous"]
        switch("rollback", target, sha_of(target))


def status():
    rows = events()
    print("last ledger entry:", json.dumps(rows[-1]) if rows else "none")
    cwd = root() if root().is_dir() else Path(tempfile.gettempdir())
    wrangler(["deployments", "status", "--name", WORKER], cwd)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("upload").add_argument("commit")
    commands.add_parser("deploy").add_argument("version_id")
    commands.add_parser("rollback")
    commands.add_parser("status")
    args = parser.parse_args()
    sys.stdout.reconfigure(line_buffering=True)
    if args.command == "upload":
        upload(args.commit)
    elif args.command == "deploy":
        deploy(args.version_id)
    elif args.command == "rollback":
        rollback()
    else:
        status()


if __name__ == "__main__":
    main()
