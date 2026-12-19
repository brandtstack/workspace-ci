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

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_release as tr  # noqa: E402  (the stub, the fixtures and the shims are shared)

ROOT = os.path.join(HERE, "..", "..")
DEPLOY = os.path.join(ROOT, "scripts", "deploy-env.sh")
RECORD = os.path.join(ROOT, "scripts", "record.sh")
WORKFLOW = os.path.join(ROOT, ".github", "workflows", "release.yml")
VER = tr.VER
FX = tr.FX
NOTES = "## What's Changed\n* feat: a change\n"


class Rec(tr.Stub):
    """The stub, plus a log of every request as (method, path)."""
    reqs = []

    def log_request(self, code="-", size="-"):
        Rec.reqs.append((self.command, self.path.split("?")[0] + ("?" + self.path.split("?")[1] if "?" in self.path else "")))


def run(port, argv, *, script_path, env=None, releases=None, script=None, fail=None, extra_state=None):
    tr.Stub.script, tr.Stub.polls, tr.Stub.app, tr.Stub.patches = dict(script or {}), 0, {}, []
    Rec.reqs = []
    base = tempfile.mkdtemp()
    try:
        state = os.path.join(base, "gh-state.json")
        json.dump({"releases": releases or {}, "fail": fail or [], "fail_once": [], "calls": [], **(extra_state or {})},
                  open(state, "w"))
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
             "COOLIFY_API": "http://127.0.0.1:%d/api/v1" % port, "POLL_INTERVAL": "0", "POLL_TIMEOUT": "5"}
        e.update(env or {})
        e = {k: v for k, v in e.items() if v is not None}
        r = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", script_path, *argv],
                           env=e, capture_output=True, text=True, cwd=base, timeout=60)
        st = json.load(open(state))
        return {"rc": r.returncode, "stdout": r.stdout, "out": r.stdout + r.stderr, "calls": st["calls"],
                "rel": st["releases"], "dep": st.get("dep_calls", []), "reqs": list(Rec.reqs),
                "argv": open(argv_log).read(), "output": open(out_file).read(), "left": sorted(os.listdir(rt))}
    finally:
        shutil.rmtree(base)


def deploy(port, mode="append", env_name="test", extra=(), **kw):
    return run(port, ["--uuid", "app1uuid", "--version", VER, "--env", env_name, "--repo", "owner/repo",
                      "--record", mode, *extra], script_path=DEPLOY, **kw)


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
    for bad in (("ok", "dev"), ("nope", "prod")):
        r = run(port, [*bad, VER], script_path=RECORD, env={"GH_REPO": "owner/repo"})
        add("record.sh refuses %s" % (bad,), r["rc"] == 2 and not r["calls"], r["out"])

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
    r = record(port, "left", "test", VER, "vB", extra=["--deployments", "--deployment-id", "77"], releases=rel(NOTES))
    add("deployments: left changes no Deployment", r["dep"] == [], json.dumps(r["dep"]))
    for kind in ("pending", "ok", "failed", "superseded", "left"):
        r = record(port, kind, "prod", VER, "x", releases=rel(NOTES))
        add("deployments: without the flag no Deployments call is made (%s)" % kind,
            r["dep"] == [] and not any("deployments" in " ".join(c) for c in r["calls"] if c[:1] == ["api"]), json.dumps(r["calls"]))
    r = record(port, "ok", "prod", VER, extra=["--deployments", "--deployment-id", "5"], releases=rel("⏳ prod deploying\n"),
               extra_state={"fail_deployments": True})
    add("deployments: a failing Deployments API leaves the Release line written and only warns",
        r["rc"] == 0 and lines(r)[0].startswith("✅ prod ") and "::warning::" in r["out"], r["out"] + body(r))

    # ---- deploy-env.sh, append mode ----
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
    for st in ("exited", "running:unhealthy", "starting", "running (unhealthy)"):
        r = deploy(port, releases=pend, script={"deployments": [(200, "finished")], "app_override": {"status": st}})
        add("old-version-after-finish: finished but status %r: exit 1, last line stage=health, ❌ … (health)" % st,
            r["rc"] == 1 and r["stdout"].rstrip("\n").split("\n")[-1] == "stage=health"
            and re.fullmatch("❌ test deploy failed " + ts + r" \(health\)", lines(r)[0]) and "⏳" not in body(r), r["out"] + body(r))
    r = deploy(port, releases=pend, script={"deployments": [(200, "finished")]})
    add("append: a finished deploy whose app record has no status is not healthy",
        r["rc"] == 1 and r["stdout"].rstrip("\n").endswith("stage=health"), r["out"])
    for st in ("failed", "error", "cancelled-by-user"):
        r = deploy(port, releases=pend, script={"deployments": [(200, "in_progress"), (200, st)],
                                                "app_override": {"status": "running:healthy"}})
        add("deploy-failed: Coolify deployment %s: exit 1, stage=deploying last, ❌ line (deploying)" % st,
            r["rc"] == 1 and r["stdout"].rstrip("\n").split("\n")[-1] == "stage=deploying"
            and re.fullmatch("❌ test deploy failed " + ts + r" \(deploying\)", lines(r)[0]), r["out"] + body(r))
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

    # ---- deploy-env.sh, legacy mode: the Release text and the calls release.yml's inline steps produced ----
    dep = rel("⏳ deploying\n" + NOTES)

    def first(r):
        return body(r).split("\n", 1)[0]

    r = deploy(port, "legacy", releases=dep, script={"deployments": [(200, "in_progress"), (200, "finished")], "app_override": {"status": "exited"}})
    add("legacy-single-target-unchanged finished: ✅ live line + Latest, notes kept, the status field not consulted",
        r["rc"] == 0 and first(r).startswith("✅ live in production 20") and r["rel"][VER]["latest"] and body(r).split("\n", 1)[1].strip() == NOTES.strip()
        and re.fullmatch(r"✅ live in production \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", first(r)), r["out"] + body(r))
    add("legacy: same Coolify calls in the same order",
        [m for m, _ in r["reqs"]] == ["PATCH", "PATCH", "POST", "GET", "GET", "GET"]
        and r["reqs"][1][1].endswith("/applications/app1uuid") and r["reqs"][3][1].endswith("/deployments/dep-1")
        and r["reqs"][-1][1].endswith("/applications/app1uuid")
        and r["reqs"][0][1].endswith("/envs/bulk") and r["reqs"][2][1].endswith("/deploy?uuid=app1uuid"), json.dumps(r["reqs"]))
    r = deploy(port, "legacy", releases=dep, script={"deployments": [(200, "failed")]})
    add("legacy-single-target-unchanged failed: ❌ deploy failed (failed), not Latest, exit 1, stage=deploying last",
        r["rc"] == 1 and first(r) == "❌ deploy failed (failed)" and not r["rel"][VER]["latest"]
        and r["stdout"].rstrip("\n").endswith("stage=deploying"), r["out"] + body(r))
    r = deploy(port, "legacy", releases=dep, env={"POLL_TIMEOUT": "1", "POLL_INTERVAL": "1"}, script={"deployments": [(200, "in_progress")]})
    add("legacy-single-target-unchanged timeout: ❔ deploy state unknown (timeout), exit 1",
        r["rc"] == 1 and first(r) == "❔ deploy state unknown (timeout)" and not r["rel"][VER]["latest"], r["out"] + body(r))
    r = deploy(port, "legacy", releases=dep, script={"deployments": [(200, "finished")], "app_tag": "v9.9.9"})
    add("legacy-single-target-unchanged superseded: ⏸ superseded by <tag>, not Latest, exit 0",
        r["rc"] == 0 and first(r) == "⏸ superseded by v9.9.9" and not r["rel"][VER]["latest"], r["out"] + body(r))
    r = deploy(port, "legacy", releases=dep, script={"deployments": [(200, "cancelled-by-user")], "app_tag": "v1.2.4"})
    add("legacy: cancelled because a newer merge took over is superseded, exit 0", r["rc"] == 0 and first(r) == "⏸ superseded by v1.2.4", r["out"] + body(r))
    r = deploy(port, "legacy", script={"deployments": [(200, "finished")]})
    add("legacy: no Release yet: created late, live + Latest", r["rc"] == 0 and r["rel"][VER]["latest"] and first(r).startswith("✅ live"), json.dumps(r["calls"]))
    r = deploy(port, "legacy", releases=dep, script={"deployments": [(200, "finished")], "app_code": 500})
    add("legacy: an unreadable app record after finished still warns and marks live",
        r["rc"] == 0 and "::warning::" in r["out"] and first(r).startswith("✅ live"), r["out"] + body(r))
    r = deploy(port, "legacy", releases=dep, script={"deployments": [(200, "finished")], "app_raw": b"<html>x</html>"})
    add("legacy: a malformed app record is ❔ and exit 1 (stage=version)",
        r["rc"] == 1 and first(r) == "❔ deploy state unknown (malformed app record)" and r["stdout"].rstrip("\n").endswith("stage=version"), r["out"] + body(r))
    r = deploy(port, "legacy", releases=dep, script={"patch_code": 422, "fail_body": b'{"message":"nope"}'})
    add("legacy: a failure before the deploy is queued writes nothing to the Release (the workflow's own step labels it)",
        r["rc"] == 1 and not [c for c in r["calls"] if c[:2] == ["release", "edit"]] and r["stdout"].rstrip("\n").endswith("stage=queued"), r["out"])
    r = deploy(port, "legacy", releases=dep, script={"deploy": {"deployments": [{"message": "queued"}]}})
    add("legacy: no deployment_uuid: exit 1, queued=true recorded, no Release write",
        r["rc"] == 1 and "queued=true" in r["output"] and "deployment_uuid=" not in r["output"]
        and not [c for c in r["calls"] if c[:2] == ["release", "edit"]], r["out"] + r["output"])

    # ---- no body leak, sanitising, cleanup ----
    planted = FX["PLANTED"]
    for mode in ("legacy", "append"):
        for key, kind in (("patch_code", "env"), ("deploy_code", "deploy")):
            for label, raw in (("json", json.dumps({"message": "refused-msg", "data": [{"key": "X", "value": planted}]}).encode()),
                               ("not-json", ("<html>" + planted + "</html>").encode()),
                               ("message-is-object", json.dumps({"message": {"value": planted}}).encode()),
                               ("multi-doc", b'{"message":"a"}{"message":"::add-mask::' + planted.encode() + b'"}')):
                r = deploy(port, mode, releases=dep, script={key: 422, "fail_body": raw})
                blob = r["out"] + r["argv"] + json.dumps(r["calls"]) + json.dumps(r["rel"])
                add("no-body-leak: %s, %s call, %s failure: code printed, no body, no response file left" % (mode, kind, label),
                    r["rc"] == 1 and "422" in r["out"] and planted not in blob and "\n::add-mask::" not in r["out"]
                    and not [f for f in r["left"] if f.endswith(".json")] and (label != "json" or "refused-msg" in r["out"]), r["out"])
    r = deploy(port, "append", releases=pend, script={"deployments": [(200, "in_progress"), (200, "finished")], "app_override": {"status": "running:healthy"}})
    blob = r["out"] + r["argv"] + json.dumps(r["calls"]) + json.dumps(r["rel"])
    add("no-body-leak: a successful run leaks nothing from the Coolify bodies", planted not in blob, "planted value found")
    r = deploy(port, "append", releases=pend, script={"deployments": [(200, "failed")]})
    add("no response file outlives a run (failure path)", not r["left"], str(r["left"]))
    hostile = "v ##[add-mask]tok %0A::warning::x\n::notice::y"
    clean = lambda out: "##[" not in out and "%0A" not in out and "\n::warning::" not in out and "\n::notice::" not in out
    r = deploy(port, "legacy", releases=dep, script={"app_tag": hostile})
    add("safe-log: a hostile image tag is sanitised in the log and the Release", r["rc"] == 0 and clean(r["out"]) and clean(body(r)) and "superseded" in body(r), r["out"] + body(r))
    r = deploy(port, "legacy", releases=dep, script={"deployments": [(200, hostile), (200, "finished")]})
    add("safe-log: a hostile polled status is sanitised", r["rc"] == 0 and clean(r["out"]), r["out"])
    r = deploy(port, "append", releases=pend, script={"deployments": [(200, "finished")], "app_override": {"status": hostile}})
    add("safe-log: a hostile app status is sanitised", r["rc"] == 1 and clean(r["out"]), r["out"])
    r = run(port, ["--uuid", "app1uuid", "--version", VER, "--env", "test", "--repo", "owner/repo"], script_path=DEPLOY, env={"BEARER": ""})
    add("missing Coolify secrets: exit 1 before any call, stage=queued last", r["rc"] == 1 and not r["reqs"] and r["stdout"].rstrip("\n").endswith("stage=queued"), r["out"])
    r = run(port, ["--uuid", "app1uuid", "--version", VER, "--env", "stage", "--repo", "owner/repo"], script_path=DEPLOY)
    add("a bad --env is refused before any call", r["rc"] == 2 and not r["reqs"], r["out"])

    # ---- release.yml: environments are not supported yet ----
    steps = yaml.safe_load(open(WORKFLOW))["jobs"]["release"]["steps"]
    names = [s.get("name", "") for s in steps]
    n = "Refuse environments (not supported by this release workflow yet)"
    found = [s for s in steps if s.get("name") == n]
    add("environments-not-yet: a refusal step exists", len(found) == 1, str(names))
    if found:
        step = found[0]
        add("environments-not-yet: it runs before anything is minted (before the guard, the promote and the tag)",
            names.index(n) < names.index("Skip if this commit is already version-tagged") < names.index("Push git tag")
            and names.index(n) > names.index("Read the build contract"), " | ".join(names))
        add("environments-not-yet: it runs in contract mode", "inputs.contract" in str(step.get("if", "")), str(step.get("if")))
        for label, val, fails in (("a non-empty environments output", '[{"name":"test","app":"abc12345","deploy":"auto"}]', True),
                                  ("an empty output", "", False)):
            tmp = tempfile.mkdtemp()
            try:
                p = os.path.join(tmp, "s.sh")
                open(p, "w").write(step["run"])
                r = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", p], env={"PATH": os.environ["PATH"], "ENVIRONMENTS": val},
                                   capture_output=True, text=True)
            finally:
                shutil.rmtree(tmp)
            add("environments-not-yet: %s %s" % (label, "fails with an ::error::" if fails else "passes"),
                (r.returncode == 1 and "::error::" in r.stdout and "environments" in r.stdout) if fails else r.returncode == 0, r.stdout + r.stderr)
        add("environments-not-yet: the step reads the contract output", "steps.contract.outputs.environments" in str(step.get("env", {})), str(step.get("env")))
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
