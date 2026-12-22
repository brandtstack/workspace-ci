#!/usr/bin/env python3
"""Offline rows for the GitHub Release steps of .github/workflows/release.yml.

Runs each step's own `run:` block, read from the YAML, under `bash -eo pipefail` like the runner,
against a fake `gh` (tests/release/fake_gh.py), with the repo's scripts/ at $RUNNER_TEMP/ws-ci. Nothing
leaves the machine. The Deploy and Sync steps only call scripts: test_deploy_env.py and test_promote.py
run those, against the Coolify stub defined here.

Run: python3 tests/release/test_release.py     (needs python3 with PyYAML, bash, curl, jq, git)
"""
import http.server
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
WORKFLOW = os.path.join(HERE, "..", "..", ".github", "workflows", "release.yml")
FAKE_GH = os.path.join(HERE, "fake_gh.py")
REAL = {n: shutil.which(n) for n in ("curl", "jq")}
# Generated at runtime so no credential-shaped literal sits in this public repo.
FX = {k: secrets.token_hex(8) for k in ("GH_TOKEN", "BEARER", "CFID", "CFSEC", "PLANTED")}
VER = "v1.2.3"
SHIM = """#!/usr/bin/env bash
printf '%%s\\0' "$@" >> "$ARGV_LOG"; printf '\\n' >> "$ARGV_LOG"
exec %s "$@"
"""


class Stub(http.server.BaseHTTPRequestHandler):
    """script: {"deployments": [(code, status), ...] served in order (last one repeats),
                "app_tag": str, "deploy": dict,
                "app_statuses": [str, ...] the app's status per application read (last one repeats),
                "app_codes": [int, ...] the HTTP code per application read (last repeats; 200 when absent)}"""
    script = {}
    polls = 0
    app_gets = 0    # application reads so far
    app = {}        # what the stub "stores" from settings PATCHes, served back on GET
    patches = []    # every PATCH body received, decoded

    def log_message(self, *a):
        pass

    def reply(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def raw(self, code, data):
        self.send_response(code)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        s = Stub.script
        if self.path.startswith("/api/v1/deployments/"):
            seq = s.get("deployments", [(200, "finished")])
            code, status = seq[min(Stub.polls, len(seq) - 1)]
            Stub.polls += 1
            if isinstance(status, bytes):
                return self.raw(code, status)
            if status == "<raw>":
                data = b"<html>not json</html>"
                self.send_response(code); self.send_header("content-length", str(len(data))); self.end_headers()
                return self.wfile.write(data)
            return self.reply(code, {"status": status, "deployment_uuid": "dep-1",
                                     "application": {"envs": [{"key": "X", "value": FX["PLANTED"]}]}})
        if self.path.startswith("/api/v1/applications/"):
            n = Stub.app_gets
            Stub.app_gets += 1
            override = dict(s.get("app_override", {}))
            if "app_statuses" in s:
                override["status"] = s["app_statuses"][min(n, len(s["app_statuses"]) - 1)]
            code = s["app_codes"][min(n, len(s["app_codes"]) - 1)] if "app_codes" in s else s.get("app_code", 200)
            if "app_raw" in s:
                return self.raw(200, s["app_raw"])
            # "app_tag" pins the tag; otherwise it is the one a PATCH stored, else "app_tag_initial", else VER
            tag = s["app_tag"] if "app_tag" in s else Stub.app.get("docker_registry_image_tag", s.get("app_tag_initial", VER))
            if "app_tag_seq" in s:
                # served in order, the last one repeats (a second reader sees what a third party changed meanwhile)
                tag = s["app_tag_seq"].pop(0) if len(s["app_tag_seq"]) > 1 else s["app_tag_seq"][0]
            return self.reply(code, dict(Stub.app, docker_registry_image_tag=tag,
                                         planted=FX["PLANTED"], **override))
        if self.path.startswith("/api/v1/deploy"):
            if "deploy_code" in s:
                return self.raw(s["deploy_code"], s["fail_body"])
            return self.reply(200, s.get("deploy", {"deployments": [{"message": "queued", "deployment_uuid": "dep-1"}]}))
        self.reply(404, {})

    do_POST = do_GET

    def do_PATCH(self):
        s = Stub.script
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        Stub.patches.append(body)
        code = s.get("patch_code", 200)
        if "fail_patch_at" in s and len(Stub.patches) - 1 == s["fail_patch_at"]:
            code = s.get("fail_patch_code", 422)   # only the N-th PATCH (0-based) is refused
        if code != 200 and "fail_body" in s:
            return self.raw(code, s["fail_body"])
        if code == 200:
            for k, v in body.items():
                if k in s.get("drop", ()):
                    continue
                if s.get("as_numbers") and isinstance(v, bool):
                    v = int(v)
                elif s.get("as_numbers") and k.endswith("port") and isinstance(v, str):
                    v = int(v)
                Stub.app[k] = v
        return self.reply(code, {"message": "nope"} if code != 200 else {"uuid": "app-1", "planted": FX["PLANTED"]})


def step(name):
    steps = yaml.safe_load(open(WORKFLOW))["jobs"]["release"]["steps"]
    found = [s for s in steps if s.get("name") == name]
    assert len(found) == 1, "step %r not found exactly once in release.yml" % name
    return found[0]["run"]


def git_repo(base, tag=None, newer=None, body=None):
    repo = os.path.join(base, "repo")
    os.makedirs(repo)
    g = lambda *a: subprocess.run(["git", "-C", repo, *a], check=True, capture_output=True, text=True).stdout.strip()
    g("init", "-q")
    g("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "feat: a change",
      *(["-m", body] if body else []))
    if tag:
        g("-c", "user.name=t", "-c", "user.email=t@t", "tag", "-a", tag, "-m", tag)
    sha = g("rev-parse", "HEAD")
    if newer:
        g("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "fix: later")
        g("-c", "user.name=t", "-c", "user.email=t@t", "tag", "-a", newer, "-m", newer)
    return repo, sha


def run(name, *, env=None, pulls=None, releases=None, fail=None, fail_once=None, tag=None, newer=None, body=None):
    base = tempfile.mkdtemp()
    try:
        state = os.path.join(base, "gh-state.json")
        json.dump({"releases": releases or {}, "fail": fail or [], "fail_once": fail_once or [], "calls": [],
                   **({"pulls": pulls} if pulls is not None else {})}, open(state, "w"))
        bindir = os.path.join(base, "bin")
        os.makedirs(bindir)
        shutil.copy(FAKE_GH, os.path.join(bindir, "gh"))
        os.chmod(os.path.join(bindir, "gh"), 0o755)
        argv_log = os.path.join(base, "argv.log")
        open(argv_log, "w").close()
        for n, real in REAL.items():
            with open(os.path.join(bindir, n), "w") as f:
                f.write(SHIM % real)
            os.chmod(os.path.join(bindir, n), 0o755)
        repo, sha = git_repo(base, tag, newer, body)
        rt = os.path.join(base, "rt")
        os.makedirs(rt)
        os.symlink(os.path.abspath(os.path.join(HERE, "..", "..")), os.path.join(rt, "ws-ci"))   # what "Move workspace-ci out of the workspace" leaves
        out_file = os.path.join(base, "gh-output")
        open(out_file, "w").close()
        e = {"PATH": bindir + os.pathsep + os.environ["PATH"], "HOME": base, "ARGV_LOG": argv_log,
             "FAKE_GH_STATE": state, "RUNNER_TEMP": rt, "GITHUB_OUTPUT": out_file, "GITHUB_SHA": sha, "GITHUB_REPOSITORY": "owner/repo",
             "GH_TOKEN": FX["GH_TOKEN"], "VER": VER, "WAIT": "true", "RETRY_SLEEP": "0", "RECORD_RETRY_SLEEP": "0"}
        e.update(env or {})
        e = {k: v for k, v in e.items() if v is not None}
        path = os.path.join(base, "step.sh")
        open(path, "w").write(step(name))
        r = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", path],
                           env=e, capture_output=True, text=True, cwd=repo, timeout=60)
        st = json.load(open(state))
        return {"rc": r.returncode, "out": r.stdout + r.stderr, "calls": st["calls"], "rel": st["releases"],
                "argv": open(argv_log).read(), "output": open(out_file).read(),
                "left": sorted(os.listdir(rt))}
    finally:
        shutil.rmtree(base)


def creates(r):
    return [c for c in r["calls"] if c[:2] == ["release", "create"]]


def edits(r):
    return [c for c in r["calls"] if c[:2] == ["release", "edit"]]


def rows():
    checks = []

    def add(name, ok, detail=""):
        checks.append((name, bool(ok), detail))

    # ---- order and gating, read from the YAML ----
    wf = yaml.safe_load(open(WORKFLOW))["jobs"]["release"]["steps"]
    names = [x.get("name", "") for x in wf]
    steps = {x.get("name", ""): x for x in wf}
    ix = lambda prefix: next(i for i, n in enumerate(names) if n.startswith(prefix))
    add("order: tag -> Deploy -> Create or confirm", ix("Push git tag") < ix("Deploy") < ix("Create or confirm"), " | ".join(names))
    dp = steps["Deploy"]
    add("re-runs never deploy: Deploy is gated on guard skip == 'false', publish-image and a target",
        dp.get("if") == "steps.guard.outputs.skip == 'false' && inputs.publish-image && steps.target.outputs.uuid != ''", str(dp.get("if")))
    add("Deploy runs deploy-env.sh as prod, exec'ed, without --deployments and without --previous",
        dp["run"] == 'exec bash "$RUNNER_TEMP/ws-ci/scripts/deploy-env.sh" --uuid "$UUID" --version "$VER" --env prod --repo "$GITHUB_REPOSITORY"',
        dp["run"])
    add("Deploy's env is exactly the uuid, the version and the four credentials",
        dp.get("env") == {"UUID": "${{ steps.target.outputs.uuid }}", "VER": "${{ steps.v.outputs.version }}",
                          "GH_TOKEN": "${{ github.token }}", "BEARER": "${{ secrets.COOLIFY_TOKEN }}",
                          "CFID": "${{ secrets.CF_ACCESS_CLIENT_ID }}", "CFSEC": "${{ secrets.CF_ACCESS_CLIENT_SECRET }}"},
        str(dp.get("env")))
    cr = steps["Create or confirm the GitHub Release"]["if"]
    add("Create runs whenever the tag exists, even after a Coolify failure",
        "!cancelled()" in cr and "steps.tag.outcome == 'success'" in cr and "steps.guard.outputs.skip == 'true'" in cr, cr)
    # ---- Resolve the version to release ----
    V = "Resolve the version to release"
    r = run(V, env={"SKIP": "false", "NEW": "v1.3.0"}, tag="v1.2.3")
    add("resolve: first run releases the derived version", "version=v1.3.0" in r["output"], r["output"])
    r = run(V, env={"SKIP": "true", "NEW": ""}, tag=VER, newer="v1.2.4")
    add("resolve: a re-run releases the commit's own tag", "version=%s" % VER in r["output"], r["output"])

    # ---- Create the GitHub Release ----
    C = "Create or confirm the GitHub Release"
    first_run = {"SKIP": "false"}
    r = run(C, env=dict(first_run, WAIT="false"))
    c = creates(r)
    add("no-coolify-latest: create marks --latest, no state line",
        r["rc"] == 0 and len(c) == 1 and "--latest" in c[0] and "--latest=false" not in c[0]
        and r["rel"][VER]["latest"] and not r["rel"][VER]["body"].startswith(("⏳", "❔")),
        json.dumps(r["calls"]) + r["out"])
    tag_only = dict(first_run, WAIT="false")
    r = run(C, env=tag_only, fail=["create"])
    add("gh-fails: a failed create fails the step", r["rc"] != 0, r["out"])
    r = run(C, env=tag_only, fail_once=["create"])
    add("create retries a transient failure", r["rc"] == 0 and len(creates(r)) == 2 and VER in r["rel"], r["out"])
    r = run(C, env={"SKIP": "true"})
    add("rerun-missing-release: created as ❔, not Latest",
        r["rc"] == 0 and r["rel"][VER]["body"].startswith("❔ created on re-run; deploy state not checked")
        and not r["rel"][VER]["latest"], json.dumps(r["rel"]) + r["out"])
    r = run(C, env={"SKIP": "true"}, releases={VER: {"body": "✅ live\n", "latest": True}})
    add("rerun-existing-release: left alone", r["rc"] == 0 and not creates(r) and not edits(r), json.dumps(r["calls"]))

    # ---- Create or confirm, with a Coolify target on a first run: confirm what the deploy script wrote ----
    notes = "## What's Changed\n* feat: a change\n"
    ts = "20[0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]Z"
    done = "✅ prod 2026-12-22T10:00Z\n" + notes
    pending = "⏳ prod deploying\n" + notes

    def confirm(outcome, body=None, **kw):
        rel = {} if body is None else {VER: {"body": body, "latest": False}}
        return run(C, env=dict(first_run, OUTCOME=outcome), releases=rel, **kw)

    def after(r):   # the body without the trailing newline `gh … -q .body` adds
        return r["rel"].get(VER, {}).get("body", "").rstrip("\n") + "\n"

    def latest(r):
        return r["rel"].get(VER, {}).get("latest")

    def writes(r):
        return creates(r) + edits(r)

    r = confirm("ok", done)
    add("confirm ok, line there but not Latest: marked Latest, body unchanged",
        r["rc"] == 0 and latest(r) and r["rel"][VER]["body"] == done and writes(r) == [["release", "edit", VER, "--latest"]],
        json.dumps(r["calls"]) + r["out"])
    r = confirm("ok", pending)
    add("confirm ok, still ⏳: the ✅ prod line replaces it, Latest, notes kept",
        r["rc"] == 0 and latest(r) and re.fullmatch("✅ prod " + ts + "\n" + re.escape(notes), after(r))
        and len(edits(r)) == 1 and "--latest" in edits(r)[0] and not creates(r), json.dumps(r["calls"]) + after(r) + r["out"])
    r = confirm("ok")
    add("confirm ok, no Release: created with the ✅ prod line, then Latest",
        r["rc"] == 0 and latest(r) and re.match("✅ prod " + ts + "\n", after(r)) and len(creates(r)) == 1
        and "--verify-tag" in creates(r)[0], json.dumps(r["calls"]) + after(r) + r["out"])
    r = confirm("ok", done, fail=["edit"])
    add("confirm ok, line there, Latest cannot be set: the job fails with an error",
        r["rc"] != 0 and "::error::%s is live, but its Release could not be marked Latest." % VER in r["out"] and not latest(r), r["out"])
    r = confirm("ok", pending, fail=["edit"])
    add("confirm ok, line missing and the write fails: the job fails with an error",
        r["rc"] != 0 and "::error::%s is live, but its Release could not be updated." % VER in r["out"]
        and r["rel"][VER]["body"] == pending and not latest(r), r["out"])
    r = confirm("superseded", "⏸ prod superseded by v9.9.9\n" + notes)
    add("confirm superseded: no gh write at all", r["rc"] == 0 and not writes(r) and not latest(r), json.dumps(r["calls"]) + r["out"])
    r = confirm("superseded", pending)
    add("confirm superseded, still ⏳: the ⏸ line replaces it, not Latest, notes kept",
        r["rc"] == 0 and after(r) == "⏸ prod superseded by a newer version\n" + notes and not latest(r)
        and not [c for c in r["calls"] if "--latest" in c], json.dumps(r["calls"]) + after(r) + r["out"])
    r = confirm("superseded")
    add("confirm superseded, no Release: created with the ⏸ line, not Latest",
        r["rc"] == 0 and after(r).startswith("⏸ prod superseded by a newer version\n") and len(creates(r)) == 1
        and "--latest=false" in creates(r)[0] and not latest(r) and not edits(r), json.dumps(r["calls"]) + after(r) + r["out"])
    r = confirm("superseded", pending, fail=["edit"])
    add("confirm superseded and the write fails: the job fails with an error",
        r["rc"] != 0 and "::error::%s was superseded, but its Release could not be updated." % VER in r["out"]
        and r["rel"][VER]["body"] == pending and not latest(r), r["out"])
    r = confirm("ok", done, fail_once=["view"])
    add("confirm ok, the first read fails once: read again, no second ✅ line, Latest",
        r["rc"] == 0 and latest(r) and r["rel"][VER]["body"] == done and writes(r) == [["release", "edit", VER, "--latest"]],
        json.dumps(r["calls"]) + r["out"])
    for line in ("❌ prod deploy failed 2026-12-22T10:00Z (deploying)", "⏸ prod superseded by v9.9.9",
                 "❔ prod deploy outcome not recorded 2026-12-22T10:00Z"):
        r = confirm("", line + "\n" + notes)
        add("confirm after a failed Deploy: a recorded %r is left alone" % line[:14],
            r["rc"] == 0 and not writes(r) and not latest(r), json.dumps(r["calls"]) + r["out"])
    r = confirm("", pending)
    add("confirm after a failed Deploy: a ⏳ left behind becomes ❔ outcome not recorded, not Latest",
        r["rc"] == 0 and re.fullmatch("❔ prod deploy outcome not recorded " + ts + "\n" + re.escape(notes), after(r))
        and not latest(r) and not [c for c in r["calls"] if "--latest" in c], json.dumps(r["calls"]) + after(r) + r["out"])
    r = confirm("")
    add("confirm after a failed Deploy: no Release is created with the ❔ line, not Latest",
        r["rc"] == 0 and re.match("❔ prod deploy outcome not recorded " + ts + "\n", after(r)) and len(creates(r)) == 1
        and "--latest=false" in creates(r)[0] and not latest(r) and not edits(r), json.dumps(r["calls"]) + after(r) + r["out"])
    r = confirm("", pending, fail=["edit"])
    add("confirm after a failed Deploy: the ❔ write failing only warns, exit 0",
        r["rc"] == 0 and "::warning::could not write the 'outcome not recorded' line on Release %s" % VER in r["out"]
        and r["rel"][VER]["body"] == pending and not latest(r), r["out"])
    r = confirm("", notes)
    add("confirm after a failed Deploy: a Release with only generated notes gets the ❔ line above them",
        r["rc"] == 0 and re.fullmatch("❔ prod deploy outcome not recorded " + ts + "\n" + re.escape(notes), after(r))
        and not latest(r), json.dumps(r["calls"]) + after(r) + r["out"])

    # ---- contract mode: target and Coolify sync (spec D6) ----
    add("order: contract read -> target -> guard; head -> Sync -> promote -> tag -> Deploy (sync failure leaves nothing minted)",
        ix("Read the build contract") < ix("Resolve the Coolify target") < ix("Skip if this commit")
        and ix("Resolve the PR head SHA") < ix("Sync Coolify from build.yml") < ix("Promote the tested image") < ix("Push git tag")
        < ix("Deploy"),
        " | ".join(names))
    sy = steps["Sync Coolify from build.yml"]["if"]
    add("Sync is gated on contract mode, guard skip == 'false', publish-image and a target",
        all(x in sy for x in ("inputs.contract", "steps.guard.outputs.skip == 'false'", "inputs.publish-image",
                              "steps.target.outputs.uuid != ''")), sy)
    S = steps["Sync Coolify from build.yml"]
    add("Sync runs sync-coolify.sh, with the same condition and env as before",
        S["run"] == 'bash "$RUNNER_TEMP/ws-ci/scripts/sync-coolify.sh"'
        and S["if"] == "steps.guard.outputs.skip == 'false' && inputs.publish-image && inputs.contract && steps.target.outputs.uuid != ''"
        and S["env"] == {"UUID": "${{ steps.target.outputs.uuid }}", "FAMILY": "${{ steps.target.outputs.family }}",
                         "TOOLCHAIN": "${{ steps.target.outputs.toolchain }}", "BEARER": "${{ secrets.COOLIFY_TOKEN }}",
                         "CFID": "${{ secrets.CF_ACCESS_CLIENT_ID }}", "CFSEC": "${{ secrets.CF_ACCESS_CLIENT_SECRET }}"},
        str(S))
    for n in ("Require the workflow's own ref", "Check out workspace-ci at its own ref", "Move workspace-ci out of the workspace", "Read the build contract"):
        add("contract-only step: %s" % n, steps[n].get("if") == "inputs.contract", str(steps[n].get("if")))
    add("target step always runs (tag-only callers read it too)", "if" not in steps["Resolve the Coolify target"], "")
    raw = open(WORKFLOW).read()
    add("the coolify-app-uuid input is gone from release.yml", "coolify-app-uuid" not in raw and "inputs.coolify" not in raw, "")
    add("the release job has no env: of its own", "env" not in yaml.safe_load(raw)["jobs"]["release"], "")

    # One list for every caller: tag-only, contract and environments.
    # (the two "" are the checkout and login-action steps, which have `uses` and no name)
    add("step list", names == [
        "", "Require the workflow's own ref",
        "Check out workspace-ci at its own ref", "Move workspace-ci out of the workspace", "Read the build contract",
        "Resolve the Coolify target", "Skip if this commit is already version-tagged", "Derive version from the squash commit title",
        "Resolve the version to release", "Resolve the PR head SHA this merge came from", "",
        "Refuse to deploy an image whose checks were skipped", "Sync Coolify from build.yml", "Promote the tested image to ${{ steps.ver.outputs.version }}", "Push git tag", "Deploy",
        "Create or confirm the GitHub Release"],
        " | ".join(names))
    add("target step reads the contract's node and go; sync reads the target's toolchain",
        steps["Resolve the Coolify target"]["env"].get("NODE") == "${{ steps.contract.outputs.node }}"
        and steps["Resolve the Coolify target"]["env"].get("GO") == "${{ steps.contract.outputs.go }}"
        and steps["Sync Coolify from build.yml"]["env"].get("TOOLCHAIN") == "${{ steps.target.outputs.toolchain }}", "")

    T = "Resolve the Coolify target"
    r = run(T, env={"CONTRACT": "false", "APPS": "", "FAMILY": ""})
    add("target without a contract: empty uuid (tag-only caller), no family or toolchain",
        r["rc"] == 0 and "uuid=\n" in r["output"] and "family" not in r["output"] and "toolchain" not in r["output"], r["out"] + r["output"])
    r = run(T, env={"CONTRACT": "true", "APPS": "testappuuid0000000000001", "FAMILY": "spa", "NODE": "24", "GO": ""})
    add("target contract: build.yml's app and family", r["rc"] == 0 and "uuid=testappuuid0000000000001" in r["output"] and "family=spa" in r["output"], r["out"] + r["output"])
    G = "Refuse to deploy an image whose checks were skipped"
    add("skipped-checks guard: only with a Coolify target, before the sync, the promote and the tag",
        steps[G]["if"] == "steps.guard.outputs.skip == 'false' && inputs.publish-image && steps.target.outputs.uuid != ''"
        and ix(G) < ix("Sync Coolify from build.yml") < ix("Promote the tested image") < ix("Push git tag"), str(steps[G].get("if")))
    # family table: (family, contract node, contract go) -> toolchain. next/spa carry node, go carries go,
    # custom takes whichever of the two the contract names (validate.jq allows exactly one).
    for fam, node, go, want in (("next", "24", "", "node"), ("spa", "24", "", "node"), ("go", "", "1.27", "go"),
                                ("custom", "24", "", "node"), ("custom", "", "1.27", "go")):
        r = run(T, env={"CONTRACT": "true", "APPS": "testappuuid0000000000001", "FAMILY": fam, "NODE": node, "GO": go})
        add("target contract: %s with node=%r go=%r -> toolchain=%s" % (fam, node, go, want),
            r["rc"] == 0 and ("toolchain=%s\n" % want) in r["output"] and ("family=%s\n" % fam) in r["output"], r["out"] + r["output"])
    for label, env in (("two apps", {"APPS": "a\nb", "FAMILY": "next"}),
                       ("no app", {"APPS": "", "FAMILY": "go"}),
                       ("custom with neither node nor go", {"APPS": "testappuuid0000000000001", "FAMILY": "custom", "NODE": "", "GO": ""}),
                       ("unknown family", {"APPS": "testappuuid0000000000001", "FAMILY": "nope", "NODE": "24"}),
                       ("path-shaped app", {"APPS": "../servers/abcdefgh", "FAMILY": "spa"}),
                       ("query-shaped app", {"APPS": "abcdefgh1234&force=true", "FAMILY": "spa"})):
        r = run(T, env=dict(env, CONTRACT="true"))
        add("target contract refuses: %s" % label, r["rc"] != 0 and "uuid=" not in r["output"], r["out"] + r["output"])

    # A body this long overflows the pipe, so a piped grep -q that exits at its first match kills the writer
    # and pipefail reads the match as a miss: a breaking change would ship as a minor bump.
    D, filler = "Derive version from the squash commit title", "\n".join(["x" * 60] * 1600)
    r = run(D, body="BREAKING CHANGE: the first line\n" + filler)
    add("version: BREAKING CHANGE at the top of a ~100 KB commit body is a major bump",
        r["rc"] == 0 and "version=v1.0.0" in r["output"], r["out"][-300:] + r["output"])
    r = run(D, body=filler)
    add("version: the same long body without BREAKING CHANGE stays a minor bump",
        r["rc"] == 0 and "version=v0.1.0" in r["output"], r["out"][-300:] + r["output"])

    # ---- Resolve the PR head SHA this merge came from ----
    P = "Resolve the PR head SHA this merge came from"
    apis = lambda r: [c for c in r["calls"] if c[:1] == ["api"]]
    fast = {"PR_LOOKUP_SLEEP": "0"}
    r = run(P, env=fast, pulls=["abc123"])
    add("pr-head: a lookup that answers at once is not retried",
        r["rc"] == 0 and "head=abc123" in r["output"] and len(apis(r)) == 1, r["out"] + r["output"])
    r = run(P, env=fast, pulls=["", "", "", "abc123"])
    add("pr-head: a late commit->PR link is found by a later try, each empty try logged",
        r["rc"] == 0 and "head=abc123" in r["output"] and len(apis(r)) == 4
        and r["out"].count("no PR is linked") == 3, r["out"] + r["output"])
    r = run(P, env=fast, pulls=["ERR", "abc123"])
    add("pr-head: a failed call is retried too", r["rc"] == 0 and "head=abc123" in r["output"] and len(apis(r)) == 2, r["out"])
    r = run(P, env=fast, pulls=[""])
    add("pr-head: never linked fails after the bound with the original error, and writes no output",
        r["rc"] == 1 and len(apis(r)) == 10 and "A direct push to main has no tested image to promote." in r["out"]
        and "head=" not in r["output"], r["out"] + r["output"])
    r = run(P, env=fast, pulls=["HANG", "abc123"])
    add("pr-head: a timed-out call (exit 124) counts as a failed try and is retried",
        r["rc"] == 0 and "head=abc123" in r["output"] and "lookup failed" in r["out"], r["out"])
    script0 = [x for x in yaml.safe_load(open(WORKFLOW))["jobs"]["release"]["steps"] if x.get("name") == P][0]["run"]
    add("pr-head: every lookup call is wrapped in timeout 60", "timeout 60 gh api" in script0, "")
    r = run(P, env=dict(fast, PR_LOOKUP_TRIES="3"), pulls=["ERR"])
    add("pr-head: a lookup that only ever errors still fails closed",
        r["rc"] == 1 and len(apis(r)) == 3 and "A direct push to main" in r["out"], r["out"])
    script = [x for x in yaml.safe_load(open(WORKFLOW))["jobs"]["release"]["steps"] if x.get("name") == P][0]["run"]
    add("pr-head: default bound is 10 tries 30 s apart",
        "PR_LOOKUP_TRIES:-10" in script and "PR_LOOKUP_SLEEP:-30" in script, "")

    # ---- a contract with `environments`: release.yml mints, promotes the image, tags, creates the Release; it deploys nothing ----
    ENVS = '[{"name":"test","coolify-app":"envtest0uuid0aaaa","deploy":"auto"},{"name":"prod","coolify-app":"envprod0uuid0bbbb","deploy":"manual"}]'
    T = "Resolve the Coolify target"
    tenv = {"CONTRACT": "true", "APPS": "", "FAMILY": "spa", "NODE": "24", "GO": "", "ENVIRONMENTS": ENVS}
    r = run(T, env=tenv)
    add("environments: the Coolify target is empty (no family or toolchain output either)",
        r["rc"] == 0 and "uuid=" in r["output"].splitlines() and "family=" not in r["output"] and "toolchain=" not in r["output"],
        r["out"] + r["output"])
    r = run(T, env=dict(tenv, APPS="envtest0uuid0aaaa"))
    add("environments: together with a coolify-app the target step fails", r["rc"] == 1 and "::error::" in r["out"], r["out"])
    r = run(T, env=dict(tenv, ENVIRONMENTS="", APPS="app0example0test"))
    add("no environments: the single contract target is resolved exactly as before",
        r["rc"] == 0 and "uuid=app0example0test" in r["output"] and "family=spa" in r["output"], r["out"] + r["output"])
    r = run(T, env=dict(tenv, ENVIRONMENTS="", APPS=""))
    add("no environments and no coolify-app: still refused", r["rc"] == 1 and "exactly one app" in r["out"], r["out"])
    coolify_steps = ["Refuse to deploy an image whose checks were skipped", "Sync Coolify from build.yml", "Deploy"]
    seen = {n for n, x in steps.items() if any(k in json.dumps(x) for k in ("COOLIFY_TOKEN", "coolify.brandtstack.com"))}
    add("environments: every Coolify-touching step (the skipped-checks refusal, sync, deploy) is skipped when the target is empty",
        seen <= set(coolify_steps) and all("steps.target.outputs.uuid != ''" in str(steps[n].get("if", "")) for n in coolify_steps),
        str([(n, steps[n].get("if")) for n in coolify_steps]) + str(seen))
    add("the refusal step for environments is gone", "Refuse environments (not supported by this release workflow yet)" not in names, " | ".join(names))
    for skip in ("false", "true"):
        r = run(C, env={"SKIP": skip, "WAIT": "false", "ENVIRONMENTS": ENVS})
        c = creates(r)
        bd = r["rel"].get(VER, {}).get("body", "")
        add("environments (skip=%s): Release created with no state line, not Latest, only the generated notes" % skip,
            r["rc"] == 0 and len(c) == 1 and "--latest=false" in c[0] and not r["rel"][VER]["latest"]
            and not any(m in bd for m in "⏳✅❌❔⏸↩") and "What's Changed" in bd and not edits(r),
            json.dumps(r["calls"]) + bd)
    r = run(C, env={"SKIP": "false", "WAIT": "false", "ENVIRONMENTS": ""})
    add("no environments, tag-only: still Latest at once", r["rc"] == 0 and r["rel"][VER]["latest"], json.dumps(r["calls"]))
    add("Create reads the environments output", steps[C]["env"].get("ENVIRONMENTS") == "${{ steps.contract.outputs.environments }}", str(steps[C]["env"]))
    job = yaml.safe_load(open(WORKFLOW))["jobs"]["release"]
    top = yaml.safe_load(open(WORKFLOW))
    # (PyYAML reads the bare key `on` as True)
    wc = (top.get("on") or top.get(True))["workflow_call"]
    add("workflow_call output version is the release job's version output",
        wc["outputs"]["version"]["value"] == "${{ jobs.release.outputs.version }}", str(wc.get("outputs")))
    add("the version output is the minted tag, empty unless this run pushed the tag",
        job["outputs"]["version"] == "${{ steps.tag.outcome == 'success' && steps.ver.outputs.version || '' }}"
        and steps["Push git tag"]["if"] == "steps.guard.outputs.skip == 'false'" and steps["Push git tag"].get("id") == "tag", str(job.get("outputs")))
    perms = [top.get("permissions", {}), job["permissions"]]
    add("release.yml asks for no deployments scope, anywhere",
        all("deployments" not in x for x in perms) and not re.search(r"^\s*deployments\s*:", open(WORKFLOW).read(), re.M), str(perms))
    add("release.yml's job permissions are exactly contents write, packages write, pull-requests read",
        job["permissions"] == {"contents": "write", "packages": "write", "pull-requests": "read"}, str(job["permissions"]))

    return checks


def main():
    checks = rows()
    failed = 0
    for name, ok, detail in checks:
        print("%s  %s%s" % ("ok  " if ok else "FAIL", name, "" if ok or not detail else " -- " + detail[:400]))
        failed += not ok
    print("%d rows, %d failed" % (len(checks), failed))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
