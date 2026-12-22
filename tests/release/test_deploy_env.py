#!/usr/bin/env python3
"""Offline rows for scripts/deploy-env.sh and scripts/record.sh.

Same harness as test_release.py: a fake `gh` (fake_gh.py) on PATH, and a stub on 127.0.0.1 playing the Coolify API,
which the script reaches through COOLIFY_API. `curl` and `jq` are wrapped to record their argv. Nothing leaves the
machine.

Run: python3 tests/release/test_deploy_env.py     (needs python3 with PyYAML, bash, curl, jq, git)
"""
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_release as tr  # noqa: E402  (the stub, the fixtures and the shims are shared)

ROOT = os.path.join(HERE, "..", "..")
DEPLOY = os.path.join(ROOT, "scripts", "deploy-env.sh")
RECORD = os.path.join(ROOT, "scripts", "record.sh")
VER = tr.VER
FX = tr.FX
NOTES = "## What's Changed\n* feat: a change\n"


class Rec(tr.Stub):
    """The stub, plus a log of every request as (method, path), and when each arrived."""
    reqs = []
    stamps = []   # (method, time.time()), same order as reqs

    def log_request(self, code="-", size="-"):
        Rec.stamps.append((self.command, time.time()))
        Rec.reqs.append((self.command, self.path.split("?")[0] + ("?" + self.path.split("?")[1] if "?" in self.path else "")))


def run(port, argv, *, script_path, env=None, releases=None, script=None, fail=None, extra_state=None, cancel_after_polls=None,
        cancel_in_outcome=None, cancel_after_app_gets=None, cancel_in_hang=False):
    tr.Stub.script, tr.Stub.polls, tr.Stub.app, tr.Stub.patches = dict(script or {}), 0, {}, []
    tr.Stub.app_gets = 0
    Rec.reqs, Rec.stamps = [], []
    base = tempfile.mkdtemp()
    try:
        state = os.path.join(base, "gh-state.json")
        marker = os.path.join(base, "slow.marker")
        st0 = {"releases": releases or {}, "fail": fail or [], "fail_once": [], "calls": [], **(extra_state or {})}
        if cancel_in_outcome:
            # the pending edit is the first one; every edit after it is slow
            st0["slow_edit"] = {"after": 1, "secs": cancel_in_outcome, "marker": marker}
        if cancel_in_hang:
            st0["hang_marker"] = marker
        json.dump(st0, open(state, "w"))
        bindir = os.path.join(base, "bin")
        os.makedirs(bindir)
        shutil.copy(tr.FAKE_GH, os.path.join(bindir, "gh"))
        os.chmod(os.path.join(bindir, "gh"), 0o755)
        argv_log = os.path.join(base, "argv.log")
        open(argv_log, "w").close()
        for n, real in tr.REAL.items():
            with open(os.path.join(bindir, n), "w") as f:
                f.write(tr.SHIM % real)
            os.chmod(os.path.join(bindir, n), 0o755)
        rt = os.path.join(base, "rt")
        os.makedirs(rt)
        out_file = os.path.join(base, "gh-output")
        open(out_file, "w").close()
        e = {"PATH": bindir + os.pathsep + os.environ["PATH"], "HOME": base, "ARGV_LOG": argv_log,
             "FAKE_GH_STATE": state, "RUNNER_TEMP": rt, "GITHUB_OUTPUT": out_file,
             "GH_TOKEN": FX["GH_TOKEN"], "BEARER": FX["BEARER"], "CFID": FX["CFID"], "CFSEC": FX["CFSEC"],
             "COOLIFY_API": "http://127.0.0.1:%d/api/v1" % port, "POLL_INTERVAL": "0", "POLL_TIMEOUT": "5",
             "HEALTH_INTERVAL": "0", "HEALTH_TIMEOUT": "0",   # no re-reads unless a row sets HEALTH_TIMEOUT
             "RECORD_RETRY_SLEEP": "0"}
        e.update(env or {})
        e = {k: v for k, v in e.items() if v is not None}
        cmd = ["bash", "--noprofile", "--norc", "-eo", "pipefail", script_path, *argv]
        hung_at = ended_at = None
        if cancel_after_polls is None and cancel_after_app_gets is None and not cancel_in_outcome and not cancel_in_hang:
            r = subprocess.run(cmd, env=e, capture_output=True, text=True, cwd=base, timeout=60)
        else:
            # What a GitHub cancel does: SIGINT, then SIGTERM, once the script is waiting between polls.
            import signal
            import time
            pr = subprocess.Popen(cmd, env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=base)
            t0 = time.time()
            if cancel_in_outcome:
                # once the outcome edit is under way (it has landed and is slow to return)
                while not os.path.exists(marker) and time.time() - t0 < 30 and pr.poll() is None:
                    time.sleep(0.02)
                time.sleep(0.1)
            elif cancel_in_hang:
                # once a gh call has started to hang
                while not os.path.exists(marker) and time.time() - t0 < 30 and pr.poll() is None:
                    time.sleep(0.02)
                hung_at = time.time()
                time.sleep(0.2)
            elif cancel_after_app_gets is not None:
                while tr.Stub.app_gets < cancel_after_app_gets and time.time() - t0 < 30 and pr.poll() is None:
                    time.sleep(0.05)
                time.sleep(0.3)
            else:
                while tr.Stub.polls < cancel_after_polls and time.time() - t0 < 30 and pr.poll() is None:
                    time.sleep(0.05)
                time.sleep(0.3)
            for sig in (signal.SIGINT, signal.SIGTERM):
                if pr.poll() is None:
                    os.kill(pr.pid, sig)
                    time.sleep(0.05)
            try:
                o, _ = pr.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                pr.kill()
                o, _ = pr.communicate()
                o += "\n[test: the script did not exit after SIGINT and SIGTERM]"
            ended_at = time.time()
            r = subprocess.CompletedProcess(cmd, pr.returncode, o, "")
        st = json.load(open(state))
        return {"rc": r.returncode, "took": ended_at - hung_at if hung_at else None, "hung_at": hung_at,
                "stamps": list(Rec.stamps), "stdout": r.stdout, "out": r.stdout + r.stderr, "calls": st["calls"],
                "rel": st["releases"], "dep": st.get("dep_calls", []), "reqs": list(Rec.reqs),
                "argv": open(argv_log).read(), "output": open(out_file).read(), "left": sorted(os.listdir(rt))}
    finally:
        shutil.rmtree(base)


def deploy(port, env_name="test", extra=(), **kw):
    return run(port, ["--uuid", "app1uuid", "--version", VER, "--env", env_name, "--repo", "owner/repo",
                      *extra], script_path=DEPLOY, **kw)


def record(port, kind, env_name, version, detail=None, extra=(), **kw):
    argv = [*extra, kind, env_name, version] + ([detail] if detail is not None else [])
    return run(port, argv, script_path=RECORD, env={"GH_REPO": "owner/repo"}, **kw)


def body(r, tag=VER):
    return r["rel"][tag]["body"]


def lines(r, tag=VER):
    return [l for l in body(r, tag).split("\n") if l]


STATE_MARKS = ("⏳", "✅", "❌", "❔", "⏸", "↩")


def rel(text, latest=False):
    return {VER: {"body": text, "latest": latest}}


def rows(port):
    checks = []

    def add(name, ok, detail=""):
        checks.append((name, bool(ok), detail))

    ts = r"20\d\d-\d\d-\d\dT\d\d:\d\dZ"
    import re

    # ---- record.sh ----
    legacy = "✅ live in production 2026-12-02T17:03:15Z"
    r = record(port, "ok", "prod", VER, releases=rel(legacy + "\n" + NOTES, latest=True))
    ls = lines(r)
    add("ok-appends-not-replaces: the legacy line survives, the new prod line follows it, notes intact",
        r["rc"] == 0 and ls[0] == legacy and re.fullmatch("✅ prod " + ts, ls[1]) and body(r).endswith(NOTES.rstrip("\n") + "\n"),
        body(r) + r["out"])
    add("ok prod marks the Release --latest", r["rel"][VER]["latest"] and any("--latest" in c for c in r["calls"] if c[:2] == ["release", "edit"]),
        json.dumps(r["calls"]))
    r = record(port, "ok", "test", VER, releases=rel(legacy + "\n" + NOTES))
    add("ok test never touches Latest", r["rc"] == 0 and not r["rel"][VER]["latest"]
        and not any("--latest" in c for c in r["calls"]), json.dumps(r["calls"]))

    r1 = record(port, "pending", "test", VER, releases=rel(legacy + "\n⏳ prod deploying\n" + NOTES))
    add("pending appends at the end of the state block, before the notes",
        lines(r1)[:3] == [legacy, "⏳ prod deploying", "⏳ test deploying"] and body(r1).endswith(NOTES.rstrip("\n") + "\n"), body(r1))
    r2 = record(port, "ok", "test", VER, releases=r1["rel"])
    ls = lines(r2)
    marked = [l for l in ls if l.startswith(STATE_MARKS)]
    add("pending-replaced-by-outcome: one test line, the ✅, in the pending line's place; the prod pending untouched",
        len(marked) == 3 and marked[0] == legacy and marked[1] == "⏳ prod deploying" and re.fullmatch("✅ test " + ts, marked[2])
        and "⏳ test deploying" not in body(r2), body(r2))
    r3 = record(port, "ok", "prod", VER, releases=rel(legacy + "\n⏳ test deploying\n" + NOTES))
    marked = [l for l in lines(r3) if l.startswith(STATE_MARKS)]
    add("an outcome with no own pending line appends, and never replaces another env's pending",
        marked[:2] == [legacy, "⏳ test deploying"] and re.fullmatch("✅ prod " + ts, marked[2]), body(r3))

    r = record(port, "left", "prod", VER, "vB", releases=rel("✅ prod 2026-12-19T10:00Z\n" + NOTES))
    add("left-appends: left prod vA (now vB)",
        lines(r)[0] == "✅ prod 2026-12-19T10:00Z" and re.fullmatch("↩ left prod " + ts + r" \(now vB\)", lines(r)[1]) and body(r).endswith(NOTES.rstrip("\n") + "\n"),
        body(r) + r["out"])
    r = record(port, "left", "prod", VER, "vB", releases=rel("⏳ prod deploying\n" + NOTES))
    add("left never replaces a pending line", lines(r)[0] == "⏳ prod deploying" and lines(r)[1].startswith("↩ left prod "), body(r))
    r = record(port, "failed", "prod", VER, "health", releases=rel("⏳ prod deploying\n" + NOTES))
    add("failed replaces its own pending line: ❌ <env> deploy failed <ts> (<stage>)",
        re.fullmatch("❌ prod deploy failed " + ts + r" \(health\)", lines(r)[0]) and len(lines(r)) == 1 + len(NOTES.strip().split("\n")),
        body(r))
    r = record(port, "superseded", "prod", VER, "v9.9.9", releases=rel("⏳ prod deploying\n" + NOTES))
    add("superseded replaces its own pending line: ⏸ <env> superseded by <tag>", lines(r)[0] == "⏸ prod superseded by v9.9.9", body(r))
    r = record(port, "ok", "test", VER, releases=rel(NOTES))
    add("no state block: the new line becomes the first line", re.fullmatch("✅ test " + ts, lines(r)[0]) and body(r).endswith(NOTES.rstrip("\n") + "\n"), body(r))
    r = record(port, "ok", "test", VER, releases=rel("\n\n" + legacy + "\n" + NOTES + "\n\n"))
    add("edits never accumulate trailing blank lines", not body(r).endswith("\n\n"), repr(body(r)))
    r = record(port, "pending", "prod", VER)
    c = [x for x in r["calls"] if x[:2] == ["release", "create"]]
    add("no Release: created like the legacy writer does (same flags), line first",
        r["rc"] == 0 and len(c) == 1 and {"--verify-tag", "--generate-notes", "--latest=false"} <= set(c[0])
        and lines(r)[0] == "⏳ prod deploying" and not r["rel"][VER]["latest"], json.dumps(r["calls"]))
    r = record(port, "ok", "prod", VER)
    add("no Release + ok prod: created, then Latest", r["rc"] == 0 and r["rel"][VER]["latest"] and lines(r)[0].startswith("✅ prod "), json.dumps(r["calls"]))
    r = record(port, "unrecorded", "prod", VER, releases=rel("⏳ prod deploying\n⏳ test deploying\n⏳ prod deploying\n" + NOTES))
    marked = [l for l in lines(r) if l.startswith(STATE_MARKS)]
    add("unrecorded replaces its own pending line (further stale ones removed): ❔ <env> deploy outcome not recorded <ts>, not Latest",
        r["rc"] == 0 and len(marked) == 2 and re.fullmatch("❔ prod deploy outcome not recorded " + ts, marked[0])
        and marked[1] == "⏳ test deploying" and not r["rel"][VER]["latest"] and not any("--latest" in c for c in r["calls"]), body(r))
    r = record(port, "unrecorded", "prod", VER, releases=rel(legacy + "\n" + NOTES))
    add("unrecorded appends when there is no pending line",
        lines(r)[0] == legacy and re.fullmatch("❔ prod deploy outcome not recorded " + ts, lines(r)[1]) and not r["rel"][VER]["latest"], body(r))
    for bad in (("ok", "dev"), ("nope", "prod")):
        r = run(port, [*bad, VER], script_path=RECORD, env={"GH_REPO": "owner/repo"})
        add("record.sh refuses %s" % (bad,), r["rc"] == 2 and not r["calls"], r["out"])

    # ---- record.sh: stale pending lines, CRLF, lost edits ----
    r = record(port, "pending", "test", VER, releases=rel("⏳ test deploying\n" + NOTES))
    add("stale pending then pending: one ⏳ test line, not two",
        [l for l in lines(r) if l.startswith("⏳")] == ["⏳ test deploying"] and len(lines(r)) == 1 + len(NOTES.strip().split("\n")), body(r))
    r = record(port, "pending", "test", VER, releases=rel("⏳ prod deploying\n⏳ test deploying\n" + NOTES))
    add("pending replaces the test line in place and leaves the prod one", lines(r)[:2] == ["⏳ prod deploying", "⏳ test deploying"] and len(lines(r)) == 2 + len(NOTES.strip().split("\n")), body(r))
    for kind in ("ok", "failed", "superseded"):
        r = record(port, kind, "test", VER, "x", releases=rel("⏳ test deploying\n⏳ test deploying\n" + NOTES))
        marked = [l for l in lines(r) if l.startswith(STATE_MARKS)]
        add("two stale pending lines then %s: only the outcome is left" % kind, len(marked) == 1 and not marked[0].startswith("⏳"), body(r))
    r = record(port, "ok", "test", VER, releases=rel("⏳ test deploying\n⏳ prod deploying\n⏳ test deploying\n" + NOTES))
    marked = [l for l in lines(r) if l.startswith(STATE_MARKS)]
    add("further stale lines of the env are removed, another env's pending stays",
        len(marked) == 2 and re.fullmatch("✅ test " + ts, marked[0]) and marked[1] == "⏳ prod deploying", body(r))
    crlf = "✅ prod 2026-12-19T10:00Z\r\n⏳ test deploying\r\n" + NOTES.replace("\n", "\r\n")
    r = record(port, "ok", "test", VER, releases=rel(crlf))
    marked = [l for l in lines(r) if l.startswith(STATE_MARKS)]
    add("a CRLF body: the ⏳ line is matched and replaced, the state block is written with LF",
        len(marked) == 2 and marked[0] == "✅ prod 2026-12-19T10:00Z" and re.fullmatch("✅ test " + ts, marked[1])
        and "\r" not in "\n".join(body(r).split("\n")[:2]), repr(body(r)))
    r = record(port, "pending", "test", VER, releases=rel("⏳ test deploying\r\n" + NOTES))
    add("a CRLF body: pending finds its stale line", [l for l in lines(r) if l.startswith("⏳")] == ["⏳ test deploying"], repr(body(r)))
    r = record(port, "ok", "test", VER, releases=rel("⏳ test deploying\n" + NOTES), extra_state={"lose_edit": 1})
    add("a lost edit (another job's write replaced it) is redone: the second attempt lands",
        r["rc"] == 0 and re.fullmatch("✅ test " + ts, lines(r)[0]) and "⏳" not in body(r)
        and len([c for c in r["calls"] if c[:2] == ["release", "edit"]]) == 2, body(r) + r["out"])
    r = record(port, "ok", "test", VER, releases=rel("⏳ test deploying\n" + NOTES), extra_state={"lose_edit": 9})
    add("edits that keep being lost: three attempts, then a clear error and a non-zero exit",
        r["rc"] != 0 and len([c for c in r["calls"] if c[:2] == ["release", "edit"]]) == 3 and "did not land" in r["out"], r["out"])

    # ---- record.sh --deployments ----
    r = record(port, "pending", "prod", VER, extra=["--deployments"], releases=rel(NOTES))
    d = r["dep"]
    add("deployments: pending creates a production Deployment for the tag and sets in_progress, printing the id",
        r["rc"] == 0 and "deployment_id=4242" in r["stdout"].split("\n")
        and d[0][0] == "repos/owner/repo/deployments"
        and d[0][1] == {"ref": VER, "environment": "production", "auto_merge": False, "required_contexts": [],
                        "production_environment": True, "transient_environment": False}
        and d[1] == ["repos/owner/repo/deployments/4242/statuses", {"state": "in_progress"}], json.dumps(d) + r["out"])
    r = record(port, "pending", "test", VER, extra=["--deployments"], releases=rel(NOTES))
    add("deployments: a test Deployment is environment test, not production",
        r["dep"][0][1]["environment"] == "test" and r["dep"][0][1]["production_environment"] is False, json.dumps(r["dep"]))
    for kind, state in (("ok", "success"), ("failed", "failure"), ("superseded", "inactive")):
        r = record(port, kind, "test", VER, "x", extra=["--deployments", "--deployment-id", "77"], releases=rel("⏳ test deploying\n"))
        add("deployments: %s sets %s on the passed id" % (kind, state),
            r["dep"] == [["repos/owner/repo/deployments/77/statuses", {"state": state}]], json.dumps(r["dep"]) + r["out"])
    for kind in ("left", "unrecorded"):
        r = record(port, kind, "test", VER, "vB", extra=["--deployments", "--deployment-id", "77"], releases=rel(NOTES))
        add("deployments: %s changes no Deployment" % kind, r["rc"] == 0 and r["dep"] == [], json.dumps(r["dep"]) + r["out"])
    for kind in ("pending", "ok", "failed", "superseded", "left"):
        r = record(port, kind, "prod", VER, "x", releases=rel(NOTES))
        add("deployments: without the flag no Deployments call is made (%s)" % kind,
            r["dep"] == [] and not any("deployments" in " ".join(c) for c in r["calls"] if c[:1] == ["api"]), json.dumps(r["calls"]))
    r = record(port, "ok", "prod", VER, extra=["--deployments", "--deployment-id", "5"], releases=rel("⏳ prod deploying\n"),
               extra_state={"fail_deployments": True})
    add("deployments: a failing Deployments API leaves the Release line written and only warns",
        r["rc"] == 0 and lines(r)[0].startswith("✅ prod ") and "::warning::" in r["out"], r["out"] + body(r))

    # ---- deploy-env.sh ----
    pend = rel(NOTES)
    r = deploy(port, releases=pend, script={"deployments": [(200, "in_progress"), (200, "finished")],
                                            "app_override": {"status": "running:healthy"}})
    add("append finished + running:healthy: exit 0, ✅ replaces the pending line, calls in today's order",
        r["rc"] == 0 and re.fullmatch("✅ test " + ts, lines(r)[0]) and "⏳" not in body(r) and "stage=" not in r["out"]
        and [m for m, _ in r["reqs"]] == ["PATCH", "PATCH", "POST", "GET", "GET", "GET"]
        and r["reqs"][0][1].endswith("/applications/app1uuid/envs/bulk") and r["reqs"][1][1].endswith("/applications/app1uuid")
        and r["reqs"][2][1].endswith("/deploy?uuid=app1uuid") and r["reqs"][3][1].endswith("/deployments/dep-1")
        and r["reqs"][-1][1].endswith("/applications/app1uuid"), json.dumps(r["reqs"]) + r["out"] + body(r))
    add("append: a finished deploy leaves exactly one test state line and the notes",
        len([l for l in lines(r) if l.startswith(STATE_MARKS)]) == 1 and body(r).endswith(NOTES.rstrip("\n") + "\n"), body(r))
    add("append: only Coolify API paths are requested (the app itself is never contacted)",
        all(p.startswith("/api/v1/") for _, p in r["reqs"]), json.dumps(r["reqs"]))
    add("append: the tag PATCH carries the version and the APP_VERSION upsert names it",
        tr.Stub.patches[1] == {"docker_registry_image_tag": VER} and tr.Stub.patches[0]["data"][0]["value"] == VER, json.dumps(tr.Stub.patches))
    add("append: queued and deployment_uuid reach GITHUB_OUTPUT", "queued=true" in r["output"] and "deployment_uuid=dep-1" in r["output"], r["output"])
    # 3 s, not 1: the deadline is whole seconds, so a 1 s window can close before the first re-read under load.
    RETRY = {"HEALTH_TIMEOUT": "3", "HEALTH_INTERVAL": "0.5"}
    for st in ("exited", "running:unhealthy", "starting", "running (unhealthy)"):
        r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_override": {"status": st}}, env=RETRY)
        add("old-version-after-finish: finished but status %r: exit 1, last line stage=health, ❌ … (health), after re-reads" % st,
            r["rc"] == 1 and r["stdout"].rstrip("\n").split("\n")[-1] == "stage=health"
            and re.fullmatch("❌ test deploy failed " + ts + r" \(health\)", lines(r)[0]) and "⏳" not in body(r)
            and tr.Stub.app_gets > 1 and "re-reading in 0.5s" in r["out"], r["out"] + body(r))
    # Coolify's status lags a container swap: the first reads can still say unhealthy
    dep_fin = [(200, "finished")]
    r = deploy(port, releases=pend, script={"deployments": dep_fin, "app_statuses": ["running:unhealthy", "running:unhealthy", "running:healthy"]}, env=RETRY)
    add("health retry: unhealthy twice then healthy: exit 0, ✅, outcome=ok, only the 2 forward PATCHes, retry lines, 3 app reads",
        r["rc"] == 0 and re.fullmatch("✅ test " + ts, lines(r)[0]) and "outcome=ok" in r["output"].splitlines()
        and len(tr.Stub.patches) == 2 and tr.Stub.app_gets == 3 and r["out"].count("app status 'running:unhealthy', re-reading in 0.5s") == 2
        and "stage=" not in r["out"], r["out"] + body(r))
    r = deploy(port, releases=pend, script={"deployments": dep_fin, "app_codes": [500, 200], "app_override": {"status": "running:healthy"}},
               extra=["--previous", "v1.2.2"], env=RETRY)
    add("health retry: a non-200 app read then healthy: exit 0, no restore writes, the retry line says unreadable",
        r["rc"] == 0 and tr.Stub.app_gets == 2 and len(tr.Stub.patches) == 2 and "app status 'unreadable', re-reading" in r["out"], r["out"])
    r = deploy(port, releases=pend, script={"deployments": dep_fin, "app_statuses": ["running:unhealthy", "running:healthy"],
                                            "app_tag_seq": [VER, "v9.9.9"]}, extra=["--previous", "v1.2.2"], env=RETRY)
    add("health retry: the tag moves on while unhealthy: superseded, exit 0, no restore",
        r["rc"] == 0 and lines(r)[0] == "⏸ test superseded by v9.9.9" and len(tr.Stub.patches) == 2 and "outcome=superseded" in r["output"].splitlines(),
        r["out"] + body(r))
    r = deploy(port, releases=pend, script={"deployments": dep_fin, "app_raw": b"[1]"}, env=RETRY)
    add("health retry: a malformed record fails version at once, one app read",
        r["rc"] == 1 and tr.Stub.app_gets == 1 and r["stdout"].rstrip("\n").endswith("stage=version") and "re-reading" not in r["out"], r["out"])
    r = deploy(port, releases=pend, script={"deployments": [(200, "failed")], "app_override": {"status": "running:unhealthy"}}, env=RETRY)
    add("health retry: a deployment that did not finish gets one app read, no retry",
        r["rc"] == 1 and tr.Stub.app_gets == 1 and "re-reading" not in r["out"] and r["stdout"].rstrip("\n").endswith("stage=deploying"), r["out"])
    r = deploy(port, releases=pend, script={"deployments": [(200, "finished")]})
    add("append: a finished deploy whose app record has no status is not healthy",
        r["rc"] == 1 and r["stdout"].rstrip("\n").endswith("stage=health"), r["out"])
    for st in ("failed", "error", "cancelled-by-user"):
        r = deploy(port, releases=pend, script={"deployments": [(200, "in_progress"), (200, st)],
                                                "app_override": {"status": "running:healthy"}})
        add("deploy-failed: Coolify deployment %s: exit 1, stage=deploying last, ❌ line (deploying)" % st,
            r["rc"] == 1 and r["stdout"].rstrip("\n").split("\n")[-1] == "stage=deploying"
            and re.fullmatch("❌ test deploy failed " + ts + r" \(deploying\)", lines(r)[0]), r["out"] + body(r))
        r = deploy(port, releases=pend, script={"deployments": [(200, st)], "app_raw": b"<html>edge error</html>"})
        add("malformed-app: a %s deployment with a malformed app record still reports the failure (stage=deploying)" % st,
            r["rc"] == 1 and r["stdout"].rstrip("\n").split("\n")[-1] == "stage=deploying"
            and re.fullmatch("❌ test deploy failed " + ts + r" \(deploying\)", lines(r)[0]) and "✅" not in body(r),
            r["out"] + body(r))
    r = deploy(port, releases=pend, env={"POLL_TIMEOUT": "1", "POLL_INTERVAL": "1"}, script={"deployments": [(200, "in_progress")]})
    add("append timeout: stage=deploying", r["rc"] == 1 and r["stdout"].rstrip("\n").endswith("stage=deploying")
        and "(deploying)" in lines(r)[0], r["out"])
    r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_tag": "v9.9.9"})
    add("append superseded: ⏸ <env> superseded by <tag>, exit 0, no stage line",
        r["rc"] == 0 and lines(r)[0] == "⏸ test superseded by v9.9.9" and "stage=" not in r["out"], r["out"] + body(r))
    r = deploy(port, releases=pend, script={"deployments": [(200, "failed")], "app_tag": "v9.9.9"})
    add("append: a failed deploy while a newer tag is on the app is superseded too", r["rc"] == 0 and lines(r)[0] == "⏸ test superseded by v9.9.9", r["out"] + body(r))
    r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_code": 500})
    add("append: an unreadable app record after finished is stage=version, not live",
        r["rc"] == 1 and r["stdout"].rstrip("\n").endswith("stage=version") and "✅" not in body(r), r["out"] + body(r))
    r = deploy(port, releases=pend, script={"patch_code": 422, "fail_body": b'{"message":"nope"}'})
    add("append: a refused APP_VERSION upsert is stage=queued, ❌ line (queued)",
        r["rc"] == 1 and r["stdout"].rstrip("\n").endswith("stage=queued") and "(queued)" in lines(r)[0], r["out"] + body(r))
    r = deploy(port, releases=pend, script={"fail_patch_at": 1, "fail_body": b'{"message":"nope"}'})
    add("append: a refused image tag PATCH is stage=image, no /deploy call, ❌ line (image)",
        r["rc"] == 1 and r["stdout"].rstrip("\n").endswith("stage=image") and "(image)" in lines(r)[0]
        and not [x for x in r["reqs"] if x[1].startswith("/api/v1/deploy")]
        and len(tr.Stub.patches) == 2, r["out"] + body(r) + json.dumps(r["reqs"]))
    r = deploy(port, releases=pend, script={"deploy_code": 422, "fail_body": b'{"message":"nope"}'})
    add("append: a refused /deploy is stage=queued", r["rc"] == 1 and r["stdout"].rstrip("\n").endswith("stage=queued"), r["out"])
    r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_override": {"status": "running:healthy"}},
               extra=["--deployments"])
    add("append --deployments: the Deployment is created first, then set to success with the same id",
        [d[1].get("state") for d in r["dep"] if d[0].endswith("/statuses")] == ["in_progress", "success"]
        and all(d[0].endswith("/4242/statuses") for d in r["dep"] if d[0].endswith("/statuses")), json.dumps(r["dep"]) + r["out"])
    r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_override": {"status": "running:healthy"}})
    add("append without --deployments: no Deployments API call", r["dep"] == [], json.dumps(r["dep"]))
    r = deploy(port, env_name="prod", releases=rel("⏳ prod deploying\n" + NOTES),
               script={"deployments": [(200, "finished")], "app_override": {"status": "running:healthy"}})
    add("append prod finished marks Latest", r["rc"] == 0 and r["rel"][VER]["latest"], json.dumps(r["calls"]))

    # ---- no body leak, sanitising, cleanup ----
    planted = FX["PLANTED"]
    for key, kind in (("patch_code", "env"), ("deploy_code", "deploy")):
        for label, raw in (("json", json.dumps({"message": "refused-msg", "data": [{"key": "X", "value": planted}]}).encode()),
                           ("not-json", ("<html>" + planted + "</html>").encode()),
                           ("message-is-object", json.dumps({"message": {"value": planted}}).encode()),
                           ("multi-doc", b'{"message":"a"}{"message":"::add-mask::' + planted.encode() + b'"}')):
            r = deploy(port, releases=pend, script={key: 422, "fail_body": raw})
            blob = r["out"] + r["argv"] + json.dumps(r["calls"]) + json.dumps(r["rel"])
            add("no-body-leak: %s call, %s failure: code printed, no body, no response file left" % (kind, label),
                r["rc"] == 1 and "422" in r["out"] and planted not in blob and "\n::add-mask::" not in r["out"]
                and not [f for f in r["left"] if f.endswith(".json")] and (label != "json" or "refused-msg" in r["out"]), r["out"])
    for label, raw in (("json", json.dumps({"message": "refused-msg", "data": [{"key": "X", "value": planted}]}).encode()),
                       ("not-json", ("<html>" + planted + "</html>").encode()),
                       ("multi-doc", b'{"message":"a"}{"message":"::add-mask::' + planted.encode() + b'"}')):
        r = deploy(port, releases=pend, script={"fail_patch_at": 1, "fail_body": raw})
        blob = r["out"] + r["argv"] + json.dumps(r["calls"]) + json.dumps(r["rel"])
        add("no-body-leak: the tag PATCH, %s failure: code printed, no body" % label,
            r["rc"] == 1 and "422" in r["out"] and planted not in blob and "\n::add-mask::" not in r["out"]
            and (label != "json" or "refused-msg" in r["out"]), r["out"])

    # The message of a refused call reaches the log only capped, escaped and on one line.
    refused = (("env", {"fail_patch_at": 0}), ("tag", {"fail_patch_at": 1}), ("deploy", {"deploy_code": 422}))
    for call, how in refused:
        def say(text):
            return deploy(port, releases=pend, script=dict(how, fail_body=json.dumps({"message": text}).encode()))

        r = say("é" * 400)
        add("message-cap: %s caps a message at 300 characters without splitting one" % call,
            r["rc"] == 1 and "é" * 300 in r["out"] and "é" * 301 not in r["out"] and "\ufffd" not in r["out"], r["out"][:600])
        r = say("first%0A::warning::x%0Dy")
        add("refused-message: %s escapes percent-encoded line breaks" % call,
            r["rc"] == 1 and "%0A" not in r["out"] and "%0D" not in r["out"] and "first%250A" in r["out"], r["out"])
        for label, text in (("mid-line", "x ##[stop-commands]tok"), ("split by a newline", "x #\n#[add-mask]tok"),
                            ("after a hash", "x ###[add-mask]tok")):
            r = say(text)
            add("no-runner-command: %s neutralises a %s ##[ command" % (call, label),
                r["rc"] == 1 and "422" in r["out"] and "##[" not in r["out"], r["out"])
        r = say("first\n::warning::injected")
        add("refused-message: %s keeps a multi-line message on one log line" % call,
            r["rc"] == 1 and "first::warning::injected" in r["out"] and "\n::warning::" not in r["out"], r["out"])

    # ---- /deploy answers 200: the id and the message ----
    for bad in ("dep-1\nevil=1", "../x", "", "dep 1"):
        r = deploy(port, releases=pend, script={"deploy": {"deployments": [{"message": "q", "deployment_uuid": bad}]}})
        add("safe-output: deployment_uuid %r is refused: stage=queued, not written to GITHUB_OUTPUT, never polled" % bad,
            r["rc"] == 1 and r["stdout"].rstrip("\n").endswith("stage=queued") and "evil=1" not in r["output"]
            and "deployment_uuid=" not in r["output"] and not [p for _, p in r["reqs"] if "/deployments/" in p],
            r["out"] + r["output"])
    r = deploy(port, releases=pend, script={"deploy": {"deployments": [{"message": "queued"}]}})
    add("missing-uuid: /deploy 200 without a deployment_uuid fails at stage=queued, queued=true still recorded",
        r["rc"] == 1 and r["stdout"].rstrip("\n").endswith("stage=queued") and "queued=true" in r["output"].splitlines()
        and "deployment_uuid=" not in r["output"] and "(queued)" in lines(r)[0], r["out"] + r["output"] + body(r))
    r = deploy(port, releases=pend, script={"deploy": {"deployments": [
        {"message": "x ##[stop-commands]tok %0A\n::warning::y", "resource_uuid": planted, "deployment_uuid": "dep-1"}]},
        "app_override": {"status": "running:healthy"}})
    add("deploy-message: a successful /deploy prints its message sanitised and nothing else from the body",
        r["rc"] == 0 and "deploy -> 200: x # #[stop-commands]tok %250A::warning::y" in r["out"].splitlines()
        and "##[" not in r["out"] and "\n::warning::" not in r["out"]
        and planted not in r["out"] + r["output"] + json.dumps(r["calls"]) + json.dumps(r["rel"])
        and "deployment_uuid=dep-1" in r["output"].splitlines(), r["out"])

    # ---- the poll ----
    healthy = {"status": "running:healthy"}
    for label, seq, said in (("403 and 502 polls", [(403, "-"), (502, "-"), (200, "finished")], "HTTP 502, retrying"),
                             ("a non-JSON 200 poll", [(200, "<raw>"), (200, "finished")], "deployment dep-1: unknown")):
        r = deploy(port, releases=pend, script={"deployments": seq, "app_override": healthy})
        add("poll-retry: %s are retried, then ok" % label,
            r["rc"] == 0 and said in r["out"] and re.fullmatch("✅ test " + ts, lines(r)[0]) and "outcome=ok" in r["output"].splitlines(),
            r["out"] + body(r))
    r = deploy(port, releases=pend, script={"deployments": [(200, b'{"status":"running"}{"status":"::warning::injected"}'), (200, "finished")],
                                            "app_override": healthy})
    add("multi-doc: a polled status prints no line per document", r["rc"] == 0 and "\n::warning::" not in r["out"], r["out"])
    for label, status in (("several documents, each finished", b'{"status":"finished"}{"status":"finished"}'),
                          ("finished plus a newline", "finished\n")):
        r = deploy(port, releases=pend, script={"deployments": [(200, status)], "app_override": healthy},
                   env={"POLL_TIMEOUT": "1", "POLL_INTERVAL": "0.2"})
        add("exact-status: a polled status of %s is not terminal (timeout, stage=deploying, no ✅)" % label,
            r["rc"] == 1 and r["stdout"].rstrip("\n").endswith("stage=deploying") and "ended: timeout" in r["out"]
            and "✅" not in body(r) and "outcome=" not in r["output"], r["out"][-600:] + body(r))

    # ---- the app record after a finished deployment ----
    prod_pend = rel("⏳ prod deploying\n" + NOTES)
    latest_edits = lambda r: [c for c in r["calls"] if "--latest" in c]
    for label, tag in (("a control character", VER + "\u0007"), ("a trailing newline", VER + "\n"),
                       ("a C1 control", VER + "\u0085"), ("a 300+-character suffix", VER + "x" * 400)):
        r = deploy(port, env_name="prod", releases=prod_pend, script={"app_tag": tag, "app_override": healthy})
        add("live-check: a tag differing from the version by %s is superseded, not ok, no --latest" % label,
            r["rc"] == 0 and lines(r)[0].startswith("⏸ prod superseded by ") and "✅" not in body(r)
            and "outcome=superseded" in r["output"].splitlines() and not latest_edits(r) and not r["rel"][VER]["latest"],
            r["out"] + body(r))
    r = deploy(port, releases=pend, script={"app_tag": "\u0007"})
    add("superseded: a tag with nothing printable still reads 'superseded by a newer version'",
        r["rc"] == 0 and lines(r)[0] == "⏸ test superseded by a newer version" and "✅" not in body(r), r["out"] + body(r))
    good_doc = json.dumps({"docker_registry_image_tag": VER, "status": "running:healthy"}).encode()
    for label, raw in (("several documents", good_doc + good_doc),
                       ("trailing garbage", good_doc + b" garbage"),
                       ("truncated JSON", b'{"docker_registry_image_tag":"v9'),
                       ("an HTML page", b"<html>edge error</html>"), ("an empty body", b""),
                       ("a false tag", b'{"docker_registry_image_tag":false}'),
                       ("a numeric tag", b'{"docker_registry_image_tag":9}'),
                       ("an empty tag", b'{"docker_registry_image_tag":""}')):
        r = deploy(port, env_name="prod", releases=prod_pend, script={"app_raw": raw})
        add("malformed-app: %s on a 200 never marks ok or Latest (stage=version)" % label,
            r["rc"] == 1 and r["stdout"].rstrip("\n").endswith("stage=version") and "(version)" in lines(r)[0]
            and "✅" not in body(r) and "outcome=" not in r["output"] and not latest_edits(r) and not r["rel"][VER]["latest"],
            r["out"] + body(r))

    # ---- every Coolify call has a time limit: 30 s for a write, 15 s for a read ----
    r = deploy(port, releases=pend, script={"app_override": healthy})
    tok = r["argv"].split("\0")
    limits = [(tok[tok.index("-X", i) + 1], tok[i + 1]) for i, t in enumerate(tok) if t == "--max-time"]
    add("timeout: every curl call sets --max-time (30 for PATCH and POST, 15 for GET)",
        r["rc"] == 0 and limits == [("PATCH", "30"), ("PATCH", "30"), ("POST", "30"), ("GET", "15"), ("GET", "15")], str(limits))

    # ---- gh failing during the script ----
    ok_script = {"app_override": healthy}
    for label, releases, extra_state in (("edit", rel(NOTES), {"fail_once": ["edit"] * 3}),
                                         ("create", {}, {"fail_once": ["create"]})):
        r = deploy(port, releases=releases, script=ok_script, extra_state=extra_state)
        add("gh-fails: a pending write that fails (%s) only warns; the deploy still happens, exit 0, ✅" % label,
            r["rc"] == 0 and "::warning::could not write the Release line" in r["out"]
            and len([m for m, _ in r["reqs"] if m == "POST"]) == 1 and re.fullmatch("✅ test " + ts, lines(r)[0])
            and "outcome=ok" in r["output"].splitlines(), r["out"])
    r = deploy(port, env_name="prod", releases={}, script=ok_script, fail=["edit"])
    add("gh-fails: an ok write that fails only warns: exit 0, outcome=ok, Release stays ⏳ and not Latest (the caller confirms the Release)",
        r["rc"] == 0 and "::warning::could not write the Release line" in r["out"] and "outcome=ok" in r["output"].splitlines()
        and lines(r)[0] == "⏳ prod deploying" and "✅" not in body(r) and not r["rel"][VER]["latest"], r["out"] + body(r))
    # A Release write that hangs: cut off after RECORD_TIMEOUT, and the deploy goes on.
    t0 = time.time()
    r = deploy(port, releases=rel(NOTES), script=ok_script, extra_state={"hang_once": ["edit"]}, env={"RECORD_TIMEOUT": "1"})
    took = time.time() - t0
    add("gh-hangs: a pending write that hangs is cut off with a warning; the deploy still happens, exit 0, ✅, within seconds",
        r["rc"] == 0 and "::warning::could not write the Release line" in r["out"] and len([m for m, _ in r["reqs"] if m == "POST"]) == 1
        and re.fullmatch("✅ test " + ts, lines(r)[0]) and "outcome=ok" in r["output"].splitlines() and took < 15, "%.1fs " % took + r["out"])
    r = deploy(port, extra=["--deployments"], releases=rel(NOTES), script=ok_script,
               extra_state={"hang_dep_status_once": True}, env={"RECORD_TIMEOUT": "1"})
    statuses = [(d[0], d[1].get("state")) for d in r["dep"] if d[0].endswith("/statuses")]
    add("gh-hangs: a pending write cut off after creating the Deployment: what it printed is kept, and the outcome sets the status on that same id",
        r["rc"] == 0 and "deployment_id=4242" in r["stdout"].split("\n") and "::warning::could not write the Release line" in r["out"]
        and statuses == [("repos/owner/repo/deployments/4242/statuses", "in_progress"), ("repos/owner/repo/deployments/4242/statuses", "success")],
        json.dumps(r["dep"]) + r["out"])
    add("gh-hangs: the default time limit of a Release write is 60 s", "RECORD_TIMEOUT:-60" in open(DEPLOY).read())
    r = deploy(port, releases=pend, script={"deployments": [(200, "in_progress"), (200, "finished")], "app_override": {"status": "running:healthy"}})
    blob = r["out"] + r["argv"] + json.dumps(r["calls"]) + json.dumps(r["rel"])
    add("no-body-leak: a successful run leaks nothing from the Coolify bodies", planted not in blob, "planted value found")
    r = deploy(port, releases=pend, script={"deployments": [(200, "failed")]})
    add("no response file outlives a run (failure path)", not r["left"], str(r["left"]))
    r = deploy(port, releases=pend, script=ok_script)
    add("no response file outlives a run (success path)", r["rc"] == 0 and not r["left"], str(r["left"]) + r["out"])
    sent = r["argv"].split("\0")
    add("credentials: the bearer and the Access pair go on every Coolify call, and none of the three reaches the output",
        r["rc"] == 0 and r["reqs"] and all(sent.count(h) == len(r["reqs"]) for h in (
            "Authorization: Bearer " + FX["BEARER"], "CF-Access-Client-Id: " + FX["CFID"], "CF-Access-Client-Secret: " + FX["CFSEC"]))
        and not any(FX[k] in r["out"] for k in ("BEARER", "CFID", "CFSEC")), r["out"])
    r = deploy(port, releases=pend, script={"deployments": [(200, "failed")]}, fail=["edit", "create"])
    add("gh-fails: every Release write failing still leaves the deployment's outcome in the log (ended: failed)",
        r["rc"] == 1 and "deployment dep-1 ended: failed" in r["out"] and body(r) == pend[VER]["body"], r["out"] + body(r))
    hostile = "v ##[add-mask]tok %0A::warning::x\n::notice::y"
    clean = lambda out: "##[" not in out and "%0A" not in out and "\n::warning::" not in out and "\n::notice::" not in out
    r = deploy(port, releases=pend, script={"app_tag": hostile})
    add("safe-log: a hostile image tag is sanitised in the log and the Release", r["rc"] == 0 and clean(r["out"]) and clean(body(r)) and "superseded" in body(r), r["out"] + body(r))
    r = deploy(port, releases=pend, script={"deployments": [(200, hostile), (200, "finished")], "app_override": {"status": "running:healthy"}})
    add("safe-log: a hostile polled status is sanitised", r["rc"] == 0 and clean(r["out"]), r["out"])
    r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_override": {"status": hostile}})
    add("safe-log: a hostile app status is sanitised", r["rc"] == 1 and clean(r["out"]), r["out"])
    r = run(port, ["--uuid", "app1uuid", "--version", VER, "--env", "test", "--repo", "owner/repo"], script_path=DEPLOY, env={"BEARER": ""})
    add("missing Coolify secrets: exit 1 before any call, stage=queued last", r["rc"] == 1 and not r["reqs"] and r["stdout"].rstrip("\n").endswith("stage=queued"), r["out"])
    r = run(port, ["--uuid", "app1uuid", "--version", VER, "--env", "stage", "--repo", "owner/repo"], script_path=DEPLOY)
    add("a bad --env is refused before any call", r["rc"] == 2 and not r["reqs"], r["out"])

    # ---- a cancelled run ----
    slow = {"deployments": [(200, "in_progress")], "app_override": {"status": "running:healthy"}}
    r = deploy(port, releases=pend, script=slow, cancel_after_polls=2, env={"POLL_INTERVAL": "30", "POLL_TIMEOUT": "600"})
    add("cancel during the poll (SIGINT then SIGTERM): exit non-zero at once, ❌ (cancelled) on the Release, no ⏳ left, stage=deploying last",
        r["rc"] != 0 and re.fullmatch("❌ test deploy failed " + ts + r" \(cancelled\)", lines(r)[0]) and "⏳" not in body(r)
        and r["stdout"].rstrip("\n").split("\n")[-1] == "stage=deploying" and "outcome=" not in r["output"], str(r["rc"]) + r["out"] + body(r))
    r = deploy(port, extra=["--deployments"], releases=pend, script=slow, cancel_after_polls=2, env={"POLL_INTERVAL": "30", "POLL_TIMEOUT": "600"})
    add("cancel with --deployments: the Deployment ends failure",
        r["rc"] != 0 and [d[1]["state"] for d in r["dep"] if d[0].endswith("/statuses")] == ["in_progress", "failure"], json.dumps(r["dep"]) + r["out"])
    r = deploy(port, releases=rel("⏳ test deploying\n" + NOTES), script=slow, cancel_after_polls=2, env={"POLL_INTERVAL": "30", "POLL_TIMEOUT": "600"})
    add("cancel after an earlier cancelled run left a ⏳ line: still one outcome line, no ⏳",
        len([l for l in lines(r) if l.startswith(STATE_MARKS)]) == 1 and "⏳" not in body(r), body(r))

    # ---- a cancel that lands while the outcome line is being written ----
    fin = {"deployments": [(200, "finished")], "app_override": {"status": "running:healthy"}}
    r = deploy(port, releases=pend, script=fin, cancel_in_outcome=2)
    marked = [l for l in lines(r) if l.startswith(STATE_MARKS)]
    add("cancel during the ok line: one outcome line (the ✅), no cancelled line, exit 0, outcome=ok written",
        r["rc"] == 0 and len(marked) == 1 and re.fullmatch("✅ test " + ts, marked[0]) and "cancelled" not in body(r)
        and "outcome=ok" in r["output"].splitlines() and "stage=" not in r["out"], str(r["rc"]) + r["out"] + body(r))
    r = deploy(port, releases=pend, script={"deployments": [(200, "failed")]}, cancel_in_outcome=2)
    marked = [l for l in lines(r) if l.startswith(STATE_MARKS)]
    add("cancel during the failed line: one ❌ line with its own stage, no cancelled line, exit 1, stage=deploying last",
        r["rc"] == 1 and len(marked) == 1 and re.fullmatch("❌ test deploy failed " + ts + r" \(deploying\)", marked[0])
        and "cancelled" not in body(r) and r["stdout"].rstrip("\n").split("\n")[-1] == "stage=deploying", str(r["rc"]) + r["out"] + body(r))
    r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_tag": "v9.9.9"}, cancel_in_outcome=2)
    marked = [l for l in lines(r) if l.startswith(STATE_MARKS)]
    add("cancel during the superseded line: one ⏸ line, exit 0, outcome=superseded written",
        r["rc"] == 0 and marked == ["⏸ test superseded by v9.9.9"] and "outcome=superseded" in r["output"].splitlines(), str(r["rc"]) + r["out"] + body(r))

    # ---- a cancel that lands while a Release write hangs ----
    for label, releases, sub in (("edit", rel(NOTES), "edit"), ("create", {}, "create")):
        r = deploy(port, releases=releases, script=fin, extra_state={"hang_once": [sub]}, cancel_in_hang=True,
                   env={"RECORD_TIMEOUT": "30"})
        add("cancel while the pending write hangs (%s): exits at once, ❌ (cancelled) on the Release, no Coolify call, stage=queued last" % label,
            r["rc"] != 0 and r["took"] is not None and r["took"] < 5 and not r["reqs"]
            and re.fullmatch("❌ test deploy failed " + ts + r" \(cancelled\)", lines(r)[0]) and "⏳" not in body(r)
            and r["stdout"].rstrip("\n").split("\n")[-1] == "stage=queued" and "outcome=" not in r["output"],
            "%s rc=%s " % (r["took"], r["rc"]) + r["out"] + str(r["rel"]))

    r = deploy(port, extra=["--deployments"], releases=rel(NOTES), script=fin, extra_state={"hang_dep_status_once": True},
               cancel_in_hang=True, env={"RECORD_TIMEOUT": "30"})
    statuses = [(d[0], d[1].get("state")) for d in r["dep"] if d[0].endswith("/statuses")]
    add("cancel while the pending write's Deployment status hangs: ❌ (cancelled) on the Release, and that same Deployment ends failure",
        r["rc"] != 0 and r["took"] is not None and r["took"] < 5 and not r["reqs"]
        and re.fullmatch("❌ test deploy failed " + ts + r" \(cancelled\)", lines(r)[0]) and "⏳" not in body(r)
        and statuses == [("repos/owner/repo/deployments/4242/statuses", "in_progress"), ("repos/owner/repo/deployments/4242/statuses", "failure")]
        and "no --deployment-id" not in r["out"], "%s rc=%s " % (r["took"], r["rc"]) + json.dumps(r["dep"]) + r["out"])

    # The failed write hangs for RECORD_TIMEOUT: the restore must not wait for it.
    r = deploy(port, releases=pend, script={"deployments": [(200, "failed")]}, extra=["--previous", "v1.2.2"],
               extra_state={"hang_once": ["edit"], "hang_skip": 1}, cancel_in_hang=True, env={"RECORD_TIMEOUT": "3"})
    patched = [t - r["hung_at"] for m, t in r["stamps"] if m == "PATCH" and r["hung_at"] and t > r["hung_at"]]
    add("cancel while a failed outcome write hangs, with --previous: both restore PATCHes go out while it still hangs, "
        "then the write is waited for: exit 1, stage=deploying last, no cancelled line",
        r["rc"] == 1 and len(patched) == 2 and max(patched) < 2 and r["took"] is not None and 2 < r["took"] < 7
        and "restored the app's tag to v1.2.2" in r["out"] and "cancelled" not in body(r)
        and r["stdout"].rstrip("\n").split("\n")[-1] == "stage=deploying",
        "took=%s patched=%s rc=%s " % (r["took"], patched, r["rc"]) + r["out"] + body(r))

    # ---- a failed or cancelled deploy puts the app's tag back ----
    OLDV = "v1.2.2"

    def app_writes(skip=2):
        """The PATCHes after the forward ones: (tag, APP_VERSION) values written by a restore."""
        extra = tr.Stub.patches[skip:]
        tag = [b["docker_registry_image_tag"] for b in extra if "docker_registry_image_tag" in b]
        ver = [b["data"][0]["value"] for b in extra if "data" in b]
        return tag, ver

    no_deploy_after = lambda r: len([x for x in r["reqs"] if x[0] == "POST"]) == 1
    last = lambda r: r["stdout"].rstrip("\n").split("\n")[-1]
    fdep = {"deployments": [(200, "in_progress"), (200, "failed")]}
    r = deploy(port, releases=pend, script=fdep, extra=["--previous", OLDV])
    add("restore: failed at deploying with --previous writes the tag and APP_VERSION back, no extra deploy POST, stage= still last",
        r["rc"] == 1 and app_writes() == ([OLDV], [OLDV]) and no_deploy_after(r) and last(r) == "stage=deploying"
        and "restored the app's tag to " + OLDV in r["out"] and "(deploying)" in lines(r)[0], json.dumps(tr.Stub.patches) + r["out"])
    r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_override": {"status": "exited"}}, extra=["--previous", OLDV],
               env={"HEALTH_TIMEOUT": "3", "HEALTH_INTERVAL": "0.5"})
    add("restore: failed at health restores too (after re-reads)",
        r["rc"] == 1 and app_writes() == ([OLDV], [OLDV]) and last(r) == "stage=health" and "re-reading" in r["out"], r["out"])
    r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_override": {"status": "running:unhealthy"}},
               extra=["--previous", OLDV], cancel_after_app_gets=1, env={"HEALTH_INTERVAL": "30", "HEALTH_TIMEOUT": "600"})
    add("restore: a cancel while waiting in the health retry with the app running exits 1 at once, stage=health last, cancelled line, nothing put back",
        r["rc"] == 1 and last(r) == "stage=health" and "(health)" not in lines(r)[0] and "cancelled" in lines(r)[0]
        and len(tr.Stub.patches) == 2 and "leaving the app's tag and APP_VERSION on " + VER in r["out"]
        and "cancelled while in stage health" in r["out"] and "re-reading in 30s" in r["out"],
        str(r["rc"]) + json.dumps(tr.Stub.patches) + r["out"] + body(r))
    r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_override": {"status": "exited"}},
               extra=["--previous", OLDV], cancel_after_app_gets=1, env={"HEALTH_INTERVAL": "30", "HEALTH_TIMEOUT": "600"})
    add("restore: a cancel in the health retry with the app not running still restores",
        r["rc"] == 1 and last(r) == "stage=health" and app_writes() == ([OLDV], [OLDV]), str(r["rc"]) + json.dumps(tr.Stub.patches) + r["out"])
    # The swap has happened: the container that runs is this version, so the record must keep naming it.
    for st in ("running:unhealthy", "running (unhealthy)", "running"):
        r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_override": {"status": st}}, extra=["--previous", OLDV],
                   env={"HEALTH_TIMEOUT": "3", "HEALTH_INTERVAL": "0.5"})
        want_rc = 0 if st == "running" else 1
        add("restore: finished and status %r: nothing is put back (2 forward PATCHes only)%s" % (st, "" if want_rc == 0 else ", exit 1, stage=health, ❌ line, says so once"),
            r["rc"] == want_rc and len(tr.Stub.patches) == 2 and "restored" not in r["out"]
            and (want_rc == 0 or (last(r) == "stage=health" and "(health)" in lines(r)[0]
                                  and r["out"].count("leaving the app's tag and APP_VERSION on " + VER) == 1)),
            str(r["rc"]) + json.dumps(tr.Stub.patches) + r["out"] + body(r))
    r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_codes": [200, 500], "app_override": {"status": "running:unhealthy"}},
               extra=["--previous", OLDV], env={"HEALTH_TIMEOUT": "3", "HEALTH_INTERVAL": "0.5"})
    add("restore: running on the first read, later reads fail: the last read that answered decides, nothing put back",
        r["rc"] == 1 and len(tr.Stub.patches) == 2 and tr.Stub.app_gets > 1
        and "leaving the app's tag and APP_VERSION on " + VER in r["out"], str(r["rc"]) + json.dumps(tr.Stub.patches) + r["out"])
    r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_tag": None, "app_override": {"status": "running:healthy"}},
               extra=["--previous", OLDV])
    add("restore: finished and running but the record has no tag: the keep rule does not apply (the tag is what names the version)",
        r["rc"] == 1 and last(r) == "stage=version" and "leaving the app's tag" not in r["out"], str(r["rc"]) + r["out"])
    r = deploy(port, releases=pend, script={"deployments": [(200, "in_progress"), (200, "failed")], "app_override": {"status": "running:healthy"}},
               extra=["--previous", OLDV])
    add("restore: a FAILED deployment with the app running (the old container) still restores",
        r["rc"] == 1 and app_writes() == ([OLDV], [OLDV]) and last(r) == "stage=deploying", json.dumps(tr.Stub.patches) + r["out"])
    r = deploy(port, releases=pend, script=fdep)
    add("restore: no --previous, nothing is written back and no extra read",
        r["rc"] == 1 and len(tr.Stub.patches) == 2 and last(r) == "stage=deploying" and "restored" not in r["out"], json.dumps(tr.Stub.patches) + r["out"])
    r = deploy(port, releases=pend, script=fdep, extra=["--previous", VER])
    add("restore: --previous equal to this version restores nothing", r["rc"] == 1 and len(tr.Stub.patches) == 2, json.dumps(tr.Stub.patches))
    r = deploy(port, releases=pend, script={"fail_patch_at": 0, "fail_body": b'{"message":"nope"}', "app_tag_initial": OLDV},
               extra=["--previous", OLDV])
    add("restore: a refused APP_VERSION upsert with the tag still previous puts APP_VERSION back (the refusal may have applied), no tag write",
        r["rc"] == 1 and last(r) == "stage=queued" and app_writes(1) == ([], [OLDV]) and "restored APP_VERSION to " + OLDV in r["out"],
        json.dumps(tr.Stub.patches) + r["out"])
    r = deploy(port, releases=pend, script={"fail_patch_at": 0, "fail_body": b'{"message":"nope"}', "app_tag": "v9.9.9"}, extra=["--previous", OLDV])
    add("restore: a refused APP_VERSION upsert with the tag on a third version writes nothing",
        r["rc"] == 1 and last(r) == "stage=queued" and len(tr.Stub.patches) == 1 and "not touching it" in r["out"], json.dumps(tr.Stub.patches) + r["out"])
    r = deploy(port, releases=pend, script={"fail_patch_at": 1, "fail_body": b'{"message":"nope"}', "app_tag_initial": OLDV},
               extra=["--previous", OLDV])
    add("restore: a refused tag PATCH (tag still previous) puts APP_VERSION back and sends no tag PATCH back",
        r["rc"] == 1 and last(r) == "stage=image" and app_writes() == ([], [OLDV]) and len(tr.Stub.patches) == 3
        and "restored APP_VERSION to " + OLDV in r["out"] and "restored the app's tag" not in r["out"], json.dumps(tr.Stub.patches) + r["out"])
    r = deploy(port, releases=pend, script={"fail_patch_at": 1, "fail_body": b'{"message":"nope"}', "app_tag": "v9.9.9"}, extra=["--previous", OLDV])
    add("restore: a refused tag PATCH with the tag on a third version writes nothing more",
        r["rc"] == 1 and last(r) == "stage=image" and len(tr.Stub.patches) == 2, json.dumps(tr.Stub.patches) + r["out"])
    r = deploy(port, releases=pend, script=dict(fdep, app_tag_seq=[VER, "v9.9.9"]), extra=["--previous", OLDV])
    add("restore: the tag moved to someone else's version meanwhile: nothing is written",
        r["rc"] == 1 and len(tr.Stub.patches) == 2 and last(r) == "stage=deploying" and "restored" not in r["out"], json.dumps(tr.Stub.patches) + r["out"])
    r = deploy(port, releases=pend, script={"deployments": [(200, "failed")], "app_tag": "v9.9.9"}, extra=["--previous", OLDV])
    add("restore: a superseded deploy restores nothing", r["rc"] == 0 and len(tr.Stub.patches) == 2, json.dumps(tr.Stub.patches))
    r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_override": {"status": "running:healthy"}}, extra=["--previous", OLDV])
    add("restore: an ok deploy restores nothing", r["rc"] == 0 and len(tr.Stub.patches) == 2, json.dumps(tr.Stub.patches))
    r = deploy(port, releases=pend, script=dict(fdep, fail_patch_at=2, fail_body=b'{"message":"nope"}'), extra=["--previous", OLDV])
    add("restore: a refused tag write is a warning only: same exit code, APP_VERSION still tried, stage= last",
        r["rc"] == 1 and "::warning::could not put the app's image tag back to " + OLDV in r["out"] and "restored the app's tag" not in r["out"]
        and app_writes() == ([OLDV], [OLDV]) and last(r) == "stage=deploying", json.dumps(tr.Stub.patches) + r["out"])
    r = deploy(port, releases=pend, script=dict(fdep, fail_patch_at=3, fail_body=b'{"message":"nope"}'), extra=["--previous", OLDV])
    add("restore: a refused APP_VERSION write is a warning only, stage= last",
        r["rc"] == 1 and "::warning::could not put APP_VERSION back to " + OLDV in r["out"] and last(r) == "stage=deploying", json.dumps(tr.Stub.patches) + r["out"])
    r = deploy(port, releases=pend, script=dict(fdep, app_code=500), extra=["--previous", OLDV])
    add("restore: an unreadable app record means nothing is written", r["rc"] == 1 and len(tr.Stub.patches) == 2 and last(r) == "stage=deploying", r["out"])
    r = deploy(port, releases=pend, script=slow, cancel_after_polls=2, extra=["--previous", OLDV], env={"POLL_INTERVAL": "30", "POLL_TIMEOUT": "600"})
    add("restore: a cancel after the tag changed restores it, ❌ (cancelled), stage=deploying last",
        r["rc"] != 0 and app_writes() == ([OLDV], [OLDV]) and no_deploy_after(r) and last(r) == "stage=deploying"
        and re.fullmatch("❌ test deploy failed " + ts + r" \(cancelled\)", lines(r)[0]), str(r["rc"]) + json.dumps(tr.Stub.patches) + r["out"])
    r = deploy(port, releases=pend, script=slow, cancel_after_polls=2, env={"POLL_INTERVAL": "30", "POLL_TIMEOUT": "600"})
    add("restore: a cancel without --previous writes nothing back", r["rc"] != 0 and len(tr.Stub.patches) == 2, json.dumps(tr.Stub.patches))

    # ---- arguments are checked before any call ----
    base_args = {"--uuid": "app1uuid", "--version": VER, "--env": "test", "--repo": "owner/repo"}
    for flag, bad in (("--version", "1.2.3"), ("--version", "v1.2"), ("--version", "v1.2.3-rc1"), ("--version", 'v1.2.3","x":"y'),
                      ("--version", "v1.2.3\nv1.2.4"), ("--version", ""), ("--uuid", "App1uuid"), ("--uuid", "abc"), ("--uuid", "app1uuid/../x"),
                      ("--uuid", 'app1uuid"x'), ("--uuid", "a" * 65), ("--previous", "1.2.2"), ("--previous", "v1.2"), ("--previous", 'v1.2.2"}')):
        args = dict(base_args)
        args[flag] = bad
        argv = [x for k, v in args.items() for x in (k, v)] + ([] if flag == "--previous" else [])
        if flag == "--previous":
            argv += ["--previous", bad]
        r = run(port, argv, script_path=DEPLOY, releases=pend)
        add("argument check: %s %r is refused with exit 2 before any call" % (flag, bad),
            r["rc"] == 2 and not r["reqs"] and not r["calls"] and flag.lstrip("-") in r["out"].replace("--", ""), r["out"])
    r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_override": {"status": "running:healthy"}}, extra=["--previous", ""])
    add("an empty --previous is the same as none", r["rc"] == 0, r["out"])
    r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_override": {"status": "running:healthy"}}, extra=["--previous", OLDV])
    add("a good --previous changes nothing on an ok deploy", r["rc"] == 0 and "outcome=ok" in r["output"].splitlines(), r["out"])

    # ---- the outcome the workflow reads to decide whether to write the "left" line ----
    r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_override": {"status": "running:healthy"}})
    add("outcome=ok reaches GITHUB_OUTPUT on a good deploy", "outcome=ok" in r["output"].splitlines(), r["output"])
    r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_tag": "v9.9.9"})
    add("outcome=superseded when a newer tag took over (so no left line is written)", "outcome=superseded" in r["output"].splitlines()
        and "outcome=ok" not in r["output"], r["output"])
    r = deploy(port, releases=pend, script={"deployments": [(200, "failed")]})
    add("no outcome output on a failed deploy", "outcome=" not in r["output"], r["output"])

    return checks


def main():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Rec)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        checks = rows(server.server_address[1])
    finally:
        server.shutdown()
    failed = 0
    for name, ok, detail in checks:
        print("%s  %s%s" % ("ok  " if ok else "FAIL", name, "" if ok or not detail else " -- " + detail[:600]))
        failed += not ok
    print("%d rows, %d failed" % (len(checks), failed))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
