#!/usr/bin/env python3
"""Wait until an Argo CD app has synced an apps-repo revision at or after a merge commit.

Usage: argo-wait-synced.py APP MERGE_SHA [--timeout SECONDS] [--interval SECONDS]
       argo-wait-synced.py --self-test

Passes when, on two polls in a row:
  - every apps-repo source revision in status.sync.revision(s) has MERGE_SHA as an ancestor
    (Argo syncs the latest main, not the merge itself; chart versions are ignored),
  - sync status is Synced,
  - the last operation phase is Succeeded (it may predate the merge when the merge renders
    no change for this app; the message says which),
  - health is Healthy.

Exit codes: 0 passed, 1 timed out, 2 usage or lookup error (incl. a commit not on origin/main), 3 sync operation failed at/after the merge.
Read-only: kubectl get and git fetch/merge-base in the apps checkout (never its working tree or HEAD).
"""
import argparse
import json
import os
import subprocess
import sys
import time

APPS_REPO = "github.com/starktastic-homelab/apps"
# lives in .github/scripts; ~/Projects/homelab/argo-wait-synced.py is a symlink to it
APPS_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "apps")


def is_apps_repo(url):
    return url.lower().removesuffix(".git").rstrip("/").endswith(APPS_REPO)


def apps_revisions(app):
    """Revisions of the app's apps-repo sources, single- or multi-source."""
    spec, sync = app.get("spec", {}), app.get("status", {}).get("sync", {})
    if spec.get("sources"):
        revs = (sync.get("revisions") or []) + [""] * len(spec["sources"])  # pad: not compared yet
        return [r for s, r in zip(spec["sources"], revs) if is_apps_repo(s.get("repoURL", ""))]
    if is_apps_repo(spec.get("source", {}).get("repoURL", "")):
        return [sync.get("revision", "")]
    return []


def op_revisions(app):
    res = app.get("status", {}).get("operationState", {}).get("syncResult", {})
    return [r for r in (res.get("revisions") or [res.get("revision", "")]) if r]


def evaluate(app, at_or_after):
    """Return (state, message); state is 'ok', 'wait', 'failed' or 'error'. at_or_after(sha) -> bool."""
    st = app.get("status", {})
    revs = apps_revisions(app)
    if not revs:
        return "error", "app has no apps-repo source; this helper cannot judge it"
    sync = st.get("sync", {}).get("status", "?")
    health = st.get("health", {}).get("status", "?")
    op = st.get("operationState", {})
    phase = op.get("phase", "none")
    op_new = any(at_or_after(r) for r in op_revisions(app) if len(r) == 40)
    short = ",".join(sorted({r[:8] or "<empty>" for r in revs}))
    desc = f"sync={sync} rev={short} op={phase} health={health}"
    if phase in ("Failed", "Error") and op_new:
        return "failed", f"{desc}: sync operation failed: {op.get('message', '')}"
    if not all(r and at_or_after(r) for r in revs):
        return "wait", f"{desc}: Argo has not compared a revision containing the merge yet"
    if sync != "Synced":
        return "wait", desc
    if phase != "Succeeded":
        return "wait", desc
    if health != "Healthy":
        return "wait", desc
    how = "operation ran at/after the merge" if op_new else "no new operation needed (merge renders no change)"
    return "ok", f"{desc}: {how}"


def git(*args):
    return subprocess.run(["git", "-C", APPS_DIR, *args], capture_output=True, text=True)


def make_ancestry(merge):
    cache = {}

    def at_or_after(rev):
        if rev not in cache:
            if git("cat-file", "-e", f"{rev}^{{commit}}").returncode != 0:
                git("fetch", "-q", "origin")
                if git("cat-file", "-e", f"{rev}^{{commit}}").returncode != 0:
                    return False  # unknown yet: not cached, retried next poll
            cache[rev] = git("merge-base", "--is-ancestor", merge, rev).returncode == 0
        return cache[rev]

    return at_or_after


def get_app(name):
    p = subprocess.run(["kubectl", "-n", "argocd", "get", "applications.argoproj.io", name, "-o", "json"],
                       capture_output=True, text=True)
    if p.returncode != 0:
        return None, p.stderr.strip()
    return json.loads(p.stdout), ""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("app", nargs="?")
    ap.add_argument("merge", nargs="?")
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--interval", type=int, default=10)
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    if not (a.app and a.merge):
        ap.print_usage(sys.stderr)
        return 2
    git("fetch", "-q", "origin")
    p = git("rev-parse", "--verify", f"{a.merge}^{{commit}}")
    if p.returncode != 0:
        print(f"ERROR: {a.merge} is not a commit in {APPS_DIR} (after fetch)", file=sys.stderr)
        return 2
    merge = p.stdout.strip()
    if git("merge-base", "--is-ancestor", merge, "origin/main").returncode != 0:
        print(f"ERROR: {merge[:8]} is not on origin/main: pass the merge commit, not the PR head", file=sys.stderr)
        return 2
    at_or_after = make_ancestry(merge)
    deadline, passes, last, first = time.monotonic() + a.timeout, 0, "", True
    while True:
        app, err = get_app(a.app)
        if app is None and first:
            print(f"ERROR: cannot read Application {a.app}: {err}", file=sys.stderr)
            return 2
        first = False
        state, msg = evaluate(app, at_or_after) if app else ("wait", f"kubectl failed, retrying: {err}")
        if state == "error":
            print(f"ERROR: {a.app}: {msg}", file=sys.stderr)
            return 2
        if msg != last:
            print(f"[{time.strftime('%H:%M:%S')}] {a.app}: {msg}", flush=True)
            last = msg
        if state == "failed":
            print(f"FAILED: {a.app} at merge {merge[:8]}: {msg}")
            return 3
        passes = passes + 1 if state == "ok" else 0
        if passes >= 2:  # two polls in a row, so health is not read stale just after a sync
            print(f"OK: {a.app} synced and Healthy at/after merge {merge[:8]}: {msg}")
            return 0
        if time.monotonic() >= deadline:
            print(f"TIMEOUT after {a.timeout}s: {a.app} at merge {merge[:8]}: {msg}")
            return 1
        time.sleep(a.interval)


def self_test():
    NEW, OLD, OP_OLD = "b" * 40, "a" * 40, "c" * 40
    after = {NEW}.__contains__
    apps = "https://github.com/Starktastic-Homelab/apps.git"
    chart = {"chart": "app-template", "repoURL": "https://bjw-s-labs.github.io/helm-charts"}

    def multi(rev, sync="Synced", phase="Succeeded", health="Healthy", op_rev=None):
        return {"spec": {"sources": [chart, {"ref": "values", "repoURL": apps}, {"path": "x", "repoURL": apps}]},
                "status": {"sync": {"status": sync, "revisions": ["5.4.0", rev, rev]},
                           "health": {"status": health},
                           "operationState": {"phase": phase, "message": "boom",
                                              "syncResult": {"revision": "", "revisions": ["5.4.0", op_rev or rev, op_rev or rev]}}}}

    single = {"spec": {"source": {"repoURL": apps, "path": "bootstrap"}},
              "status": {"sync": {"status": "Synced", "revision": NEW}, "health": {"status": "Healthy"},
                         "operationState": {"phase": "Succeeded", "syncResult": {"revision": NEW}}}}
    cases = [
        ("immich shape: status new, op older", multi(NEW, op_rev=OP_OLD), "ok"),
        ("old revision", multi(OLD), "wait"),
        ("OutOfSync at new revision", multi(NEW, sync="OutOfSync", op_rev=OLD), "wait"),
        ("operation Running", multi(NEW, phase="Running"), "wait"),
        ("Progressing", multi(NEW, health="Progressing"), "wait"),
        ("Degraded", multi(NEW, health="Degraded"), "wait"),
        ("op Failed at new revision", multi(NEW, sync="OutOfSync", phase="Failed"), "failed"),
        ("op Failed at old revision only", multi(OLD, sync="OutOfSync", phase="Failed"), "wait"),
        ("single-source ok", single, "ok"),
        ("single-source old", {**single, "status": {**single["status"], "sync": {"status": "Synced", "revision": OLD}}}, "wait"),
        ("chart-only app", {"spec": {"sources": [chart]}, "status": {}}, "error"),
        ("empty revisions", {"spec": {"sources": [chart, {"repoURL": apps}]}, "status": {"sync": {"revisions": []}}}, "wait"),
    ]
    bad = 0
    for name, app, want in cases:
        got = evaluate(app, after)[0]
        bad += got != want
        print(f"{'PASS' if got == want else 'FAIL'}: {name}: want {want}, got {got}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
