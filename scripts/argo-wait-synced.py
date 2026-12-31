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
  - health is Healthy,
  - no image the merge removed from this app's files still runs while one it added does not
    (Argo can compare the new revision against a stale render and call it Synced).

It stops early when the merge cannot go live without a person: a stale image runs as above,
or the app is OutOfSync while its ApplicationSet's RollingSync counts the same revision as done
(RollingSync re-rolls only on a new revision). Either needs a manual sync.

Exit codes: 0 passed, 1 timed out, 2 usage or lookup error (incl. a commit not on origin/main),
3 sync operation failed at/after the merge, 4 merge not live and RollingSync will not roll it (sync by hand).
Read-only: kubectl get and git fetch/merge-base/diff in the apps checkout (never its working tree or HEAD).
"""
import argparse
import json
import os
import re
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


def app_paths(app):
    """apps-repo paths the app renders from: source paths and $values/ value files."""
    out = set()
    for s in app.get("spec", {}).get("sources") or [app.get("spec", {}).get("source", {})]:
        if is_apps_repo(s.get("repoURL", "")) and s.get("path"):
            out.add(s["path"])
        out.update(f.removeprefix("$values/") for f in s.get("helm", {}).get("valueFiles", []) if f.startswith("$values/"))
    return sorted(out)


IMAGE_LINE = re.compile(r"""^([+-])\s*-?\s*(?:image|tag|newTag):\s*["']?([^\s"'#&*][^\s"'#]*)""")


def image_changes(diff):
    """(added, removed) image/tag values from a unified diff; non-image keys are harmless (see stale_images)."""
    added, removed = set(), set()
    for line in diff.splitlines():
        m = IMAGE_LINE.match(line)
        if m and not line.startswith(("+++", "---")):
            (added if m[1] == "+" else removed).add(m[2])
    return added - removed, removed - added


def runs(value, live):
    return any(i == value or i.endswith((":" + value, "/" + value)) or f":{value}@" in i for i in live)


def stale_images(added, removed, live):
    """Message when an image the merge removed still runs and one it added does not; else ''."""
    old = sorted(r for r in removed if runs(r, live))
    new = sorted(a for a in added if not runs(a, live))
    return f"still runs {', '.join(old)}; not running {', '.join(new)}" if old and new else ""


def op_revisions(app):
    res = app.get("status", {}).get("operationState", {}).get("syncResult", {})
    return [r for r in (res.get("revisions") or [res.get("revision", "")]) if r]


def evaluate(app, at_or_after, rollout=lambda: None, stale=lambda rev: ""):
    """Return (state, message); state is 'ok', 'wait', 'failed', 'stuck' or 'error'.

    at_or_after(sha) -> bool; rollout() -> the ApplicationSet's applicationStatus entry for the app or None;
    stale(rev) -> '' or why the merge, as of apps revision rev, is not what runs; None if the live read failed.
    """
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
        ro = rollout() or {}
        done = [r for r in ro.get("targetRevisions") or [] if len(r) == 40]
        if phase != "Running" and ro.get("status") == "Healthy" and sorted(done) == sorted(revs):
            return "stuck", (f"{desc}: RollingSync step {ro.get('step', '?')} already counts this revision as done, "
                             "so nothing will sync it (stale render or drift); sync the app by hand")
        return "wait", desc
    if phase != "Succeeded":
        return "wait", desc
    if health != "Healthy":
        return "wait", desc
    why = stale(revs[0])
    if why is None:
        return "wait", f"{desc}: cannot read the app's live workloads to check the merge's images"
    if why:
        return "stuck", (f"{desc}: Argo reports Synced but {why}; Argo compared a stale render and RollingSync "
                         "will not roll it; hard-refresh, then sync the app by hand")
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


def kget(*args):
    p = subprocess.run(["kubectl", "get", *args, "-o", "json"], capture_output=True, text=True)
    if p.returncode != 0:
        return None, p.stderr.strip()
    return json.loads(p.stdout), ""


def get_app(name):
    return kget("-n", "argocd", "applications.argoproj.io", name)


def make_rollout(app):
    def rollout():
        owner = next((o["name"] for o in app.get("metadata", {}).get("ownerReferences", [])
                      if o.get("kind") == "ApplicationSet"), None)
        appset = owner and kget("-n", "argocd", "applicationsets.argoproj.io", owner)[0]
        name = app["metadata"]["name"]
        return next((s for s in (appset or {}).get("status", {}).get("applicationStatus", [])
                     if s.get("application") == name), None)
    return rollout


WORKLOADS = {"Deployment", "StatefulSet", "DaemonSet", "CronJob"}


def live_images(app):
    """Images in the pod templates of the app's live workloads (kubectl, not Argo's cache); None if a read fails."""
    by_ns = {}
    for r in app.get("status", {}).get("resources", []):
        if r.get("kind") in WORKLOADS and r.get("namespace"):
            by_ns.setdefault(r["namespace"], []).append(f"{r['kind'].lower()}/{r['name']}")
    out = set()
    for ns, names in by_ns.items():
        got, _ = kget("-n", ns, *names)
        if got is None:
            return None
        for item in (got or {}).get("items", [got] if got and "spec" in got else []):
            spec = item.get("spec", {})
            pod = (spec.get("jobTemplate", {}).get("spec", spec)).get("template", {}).get("spec", {})
            out.update(c.get("image", "") for c in pod.get("containers", []) + pod.get("initContainers", []))
    return out


def make_stale(app, merge):
    paths, cache = app_paths(app), {}

    def stale(rev):
        if rev not in cache:  # net change since the merge's parent, so a later bump or revert counts
            diff = git("diff", "-U0", f"{merge}^", rev, "--", *paths).stdout if paths else ""
            cache[rev] = image_changes(diff)
        added, removed = cache[rev]
        if not (added and removed):
            return ""
        live = live_images(app)
        return None if live is None else stale_images(added, removed, live)
    return stale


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
    deadline, passes, stuck, last, first = time.monotonic() + a.timeout, 0, 0, "", True
    while True:
        app, err = get_app(a.app)
        if app is None and first:
            print(f"ERROR: cannot read Application {a.app}: {err}", file=sys.stderr)
            return 2
        first = False
        state, msg = (evaluate(app, at_or_after, make_rollout(app), make_stale(app, merge)) if app
                      else ("wait", f"kubectl failed, retrying: {err}"))
        if state == "error":
            print(f"ERROR: {a.app}: {msg}", file=sys.stderr)
            return 2
        if msg != last:
            print(f"[{time.strftime('%H:%M:%S')}] {a.app}: {msg}", flush=True)
            last = msg
        if state == "failed":
            print(f"FAILED: {a.app} at merge {merge[:8]}: {msg}")
            return 3
        stuck = stuck + 1 if state == "stuck" else 0
        if stuck >= 2:  # two polls in a row, like the OK below
            print(f"NOT LIVE: {a.app} at merge {merge[:8]}: {msg}")
            return 4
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
    # apps#2159 (merge 91117046): the real hunk, and what ran before the hand sync
    v40 = "v2.40.0@sha256:d8d5029228fea8cbb61feb0b1e1cc83d4efbf883912adf2c89faeb76cc8ea757"
    v41 = "v2.41.0@sha256:08ef0c00ff7d0d6b2bbd706944fdd3e0da30f317905426ffbc76c3d73d33cb90"
    hunk = ("--- a/services/operations/ntfy/values.yaml\n+++ b/services/operations/ntfy/values.yaml\n"
            "@@ -7 +7 @@ controllers:\n"
            f"-          tag: {v40}\n+          tag: {v41}\n")
    ntfy_changes = image_changes(hunk)
    live_old, live_new = {f"binwiederhier/ntfy:{v40}"}, {f"binwiederhier/ntfy:{v41}"}
    stale_ntfy = lambda rev: stale_images(*ntfy_changes, live_old)
    done = lambda revs: lambda: {"status": "Healthy", "step": "4", "targetRevisions": ["5.4.0", *revs]}
    waiting = lambda: {"status": "Waiting", "targetRevisions": ["5.4.0", NEW, NEW]}
    out_of_sync = multi(NEW, sync="OutOfSync", op_rev=OP_OLD)
    cases += [
        ("ntfy: Synced from a stale render, old image runs", multi(NEW, op_rev=OP_OLD), "stuck", {"stale": stale_ntfy}),
        ("ntfy: OutOfSync after refresh, RollingSync done", out_of_sync, "stuck", {"rollout": done([NEW, NEW])}),
        ("OutOfSync, RollingSync waiting to roll it", out_of_sync, "wait", {"rollout": waiting}),
        ("OutOfSync, RollingSync done at an older revision", out_of_sync, "wait", {"rollout": done([OLD, OLD])}),
        ("OutOfSync, RollingSync done, sync Running", multi(NEW, sync="OutOfSync", phase="Running", op_rev=OP_OLD),
         "wait", {"rollout": done([NEW, NEW])}),
        ("live workloads unreadable", multi(NEW, op_rev=OP_OLD), "wait", {"stale": lambda rev: None}),
        ("ntfy after the hand sync: new image runs", multi(NEW), "ok", {"stale": lambda rev: stale_images(*ntfy_changes, live_new)}),
    ]
    bad = 0
    for name, app, want, *kw in cases:
        got = evaluate(app, after, **(kw[0] if kw else {}))[0]
        bad += got != want
        print(f"{'PASS' if got == want else 'FAIL'}: {name}: want {want}, got {got}")

    def diff(*lines):
        return "\n".join(["--- a/v.yaml", "+++ b/v.yaml", *lines])
    q = "ghcr.io/x/q:v1.2.0@sha256:" + "1" * 64
    image_cases = [
        ("real 91117046 hunk parses", ntfy_changes, ({v41}, {v40})),
        ("ntfy stale is reported", stale_images(*ntfy_changes, live_old), f"still runs {v40}; not running {v41}"),
        ("true no-change merge (no image lines)", stale_images(*image_changes(diff("-a: 1", "+a: 2")), live_old), ""),
        ("superseded bump: net diff to the newer one, it runs",
         stale_images(*image_changes(diff(f"-  tag: {v40}", "+  tag: v2.42.0")), {"n:v2.42.0"}), ""),
        ("non-image tag key (qbit-manage)",
         stale_images(*image_changes(diff("-        tag: Kinozal", "+        tag: Kinozal2")), live_old), ""),
        ("one of two usages bumped, stale", stale_images({v41}, {v40}, live_old | {"other/ntfy:" + v40}) != "", True),
        ("full image ref, live", stale_images(*image_changes(diff("-    image: ghcr.io/x/q:v1.1.0", f'+    image: "{q}"')), {q}), ""),
        ("moved line is no change", image_changes(diff(f"-  tag: {v40}", f"+    tag: {v40}")), (set(), set())),
        ("YAML anchor/alias skipped", image_changes(diff("-  image: &a", "+  image: *a")), (set(), set())),
        ("app paths", app_paths(multi(NEW) | {"spec": {"sources": [
            {**chart, "helm": {"valueFiles": ["$values/templates/globals.yaml", "$values/services/x/values.yaml"]}},
            {"ref": "values", "repoURL": apps}, {"path": "services/x/manifests", "repoURL": apps}]}}),
         ["services/x/manifests", "services/x/values.yaml", "templates/globals.yaml"]),
    ]
    for name, got, want in image_cases:
        bad += got != want
        print(f"{'PASS' if got == want else 'FAIL'}: {name}: want {want!r}, got {got!r}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
