#!/usr/bin/env python3
"""Offline rows for .github/workflows/promote.yml, scripts/in-window.sh, scripts/sync-coolify.sh and scripts/read-app-tag.sh.

Same harness as test_release.py: each step's own `run:` block is read from the YAML and run under `bash -eo pipefail`
against a fake `gh` (fake_gh.py) and a stub on 127.0.0.1 that plays the Coolify API (reached through COOLIFY_API). A
scenario keeps one repo, one fake Release store and one stub across the steps of a run, so plan -> deploy -> left can
be followed the way the runner would. Nothing leaves the machine.

Run: python3 tests/release/test_promote.py     (needs python3 with PyYAML, bash, curl, jq, git, tzdata)
"""
import datetime
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from zoneinfo import ZoneInfo

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_deploy_env as td  # noqa: E402
import test_release as tr  # noqa: E402

ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
PROMOTE = os.path.join(ROOT, ".github", "workflows", "promote.yml")
RELEASE = os.path.join(ROOT, ".github", "workflows", "release.yml")
WINDOW = os.path.join(ROOT, "scripts", "in-window.sh")
FX = tr.FX
VER = "v1.2.3"
OLD = "v1.2.2"
TEST_UUID, PROD_UUID = "envtest0uuid0aaaa", "envprod0uuid0bbbb"
WIN = {"days": "mon-fri", "from": "08:00", "to": "16:30", "tz": "Europe/Oslo"}


def envs(test="auto", prod="manual", window=None, only=None):
    out = []
    if only != "prod":
        out.append({"name": "test", "coolify-app": TEST_UUID, "deploy": test})
    if only != "test":
        out.append({"name": "prod", "coolify-app": PROD_UUID, "deploy": prod, **({"window": window} if window else {})})
    return json.dumps(out, separators=(",", ":"))


def ep(y, mo, d, h, mi, tz="Europe/Oslo"):
    return int(datetime.datetime(y, mo, d, h, mi, tzinfo=ZoneInfo(tz)).timestamp())


assert datetime.date(2026, 12, 21).weekday() == 0   # Monday
MON, SAT = (2026, 12, 21), (2026, 12, 19)


def job_steps(job):
    return yaml.safe_load(open(PROMOTE))["jobs"][job]["steps"]


def step_run(job, name):
    found = [s for s in job_steps(job) if s.get("name") == name]
    assert len(found) == 1, "step %r not found exactly once in %s" % (name, job)
    return found[0]["run"]


def parse_out(text):
    return dict(l.split("=", 1) for l in text.splitlines() if "=" in l)


class Scenario:
    """One repo (with `tags`), one fake Release store, one Coolify stub; steps run in order inside it."""

    def __init__(self, port, *, tags=(VER,), releases=None, script=None, extra_state=None):
        tr.Stub.script, tr.Stub.polls, tr.Stub.app, tr.Stub.patches = dict(script or {}), 0, {}, []
        td.Rec.reqs = []
        self.port = port
        self.base = tempfile.mkdtemp()
        b = self.base
        self.state = os.path.join(b, "gh-state.json")
        json.dump({"releases": releases or {}, "fail": [], "fail_once": [], "calls": [], **(extra_state or {})}, open(self.state, "w"))
        bindir = os.path.join(b, "bin")
        os.makedirs(bindir)
        shutil.copy(tr.FAKE_GH, os.path.join(bindir, "gh"))
        os.chmod(os.path.join(bindir, "gh"), 0o755)
        self.argv_log = os.path.join(b, "argv.log")
        open(self.argv_log, "w").close()
        for n, real in tr.REAL.items():
            with open(os.path.join(bindir, n), "w") as f:
                f.write(tr.SHIM % real)
            os.chmod(os.path.join(bindir, n), 0o755)
        self.repo = os.path.join(b, "repo")
        os.makedirs(self.repo)
        g = lambda *a: subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True, text=True)
        g("init", "-q")
        g("commit", "-q", "--allow-empty", "-m", "feat: a change")
        for t in tags:
            g("tag", "-a", t, "-m", t)
        self.rt = os.path.join(b, "rt")
        os.makedirs(self.rt)
        os.symlink(ROOT, os.path.join(self.rt, "ws-ci"))   # what "Move workspace-ci out of the workspace" leaves
        self.env = {"PATH": bindir + os.pathsep + os.environ["PATH"], "HOME": b, "ARGV_LOG": self.argv_log, "FAKE_GH_STATE": self.state,
                    "RUNNER_TEMP": self.rt, "GITHUB_WORKSPACE": self.repo, "GITHUB_REPOSITORY": "owner/repo", "GH_REPO": "owner/repo",
                    "GH_TOKEN": FX["GH_TOKEN"], "BEARER": FX["BEARER"], "CFID": FX["CFID"], "CFSEC": FX["CFSEC"],
                    "COOLIFY_API": "http://127.0.0.1:%d/api/v1" % port, "POLL_INTERVAL": "0", "POLL_TIMEOUT": "5", "RECORD_RETRY_SLEEP": "0",
                    # short re-reads: the default (90 s) would sit out every unhealthy row
                    "HEALTH_INTERVAL": "0.2", "HEALTH_TIMEOUT": "2"}

    def close(self):
        shutil.rmtree(self.base)

    def run(self, job, name, env=None):
        out_file = os.path.join(self.base, "gh-output")
        open(out_file, "w").close()
        e = dict(self.env, GITHUB_OUTPUT=out_file)
        e.update(env or {})
        e = {k: v for k, v in e.items() if v is not None}
        path = os.path.join(self.base, "step.sh")
        open(path, "w").write(step_run(job, name))
        n_req = len(td.Rec.reqs)
        before = json.load(open(self.state))
        r = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", path], env=e, capture_output=True, text=True, cwd=self.repo, timeout=60)
        st = json.load(open(self.state))
        # calls, Deployments calls and Coolify requests are those of this step only
        return {"rc": r.returncode, "stdout": r.stdout, "out": r.stdout + r.stderr, "calls": st["calls"][len(before["calls"]):], "rel": st["releases"],
                "dep": st.get("dep_calls", [])[len(before.get("dep_calls", [])):], "reqs": list(td.Rec.reqs)[n_req:], "outputs": parse_out(open(out_file).read()),
                "argv": open(self.argv_log).read(), "left": sorted(os.listdir(self.rt))}


PLAN = "Check the request and plan the deploy"


def plan_env(**kw):
    e = {"VERSION": VER, "ENVIRONMENT": "prod", "FORCE": "false", "REQUEST_ID": "", "ENVIRONMENTS": envs(), "FAMILY": "spa", "NODE": "24", "GO": ""}
    e.update(kw)
    return e


def plan(port, *, tags=(VER,), releases="default", script=None, **kw):
    rel = {VER: {"body": "notes\n", "latest": False}} if releases == "default" else releases
    s = Scenario(port, tags=tags, releases=rel, script=script)
    try:
        return s.run("plan", PLAN, plan_env(**kw))
    finally:
        s.close()


def lines(r, tag=VER):
    return [l for l in r["rel"][tag]["body"].split("\n") if l]


def rows(port):
    checks = []

    def add(name, ok, detail=""):
        checks.append((name, bool(ok), detail))

    ts = r"20\d\d-\d\d-\d\dT\d\d:\d\dZ"

    # ---- scripts/in-window.sh ----
    def inw(window, now=None, **kw):
        argv = ["bash", WINDOW, json.dumps(window)] + ([str(now)] if now is not None else [])
        return subprocess.run(argv, capture_output=True, text=True, timeout=30, **kw)

    cases = [
        ("Monday 10:00 is inside mon-fri 08:00-16:30", WIN, ep(*MON, 10, 0), 0),
        ("the from boundary is inclusive (08:00)", WIN, ep(*MON, 8, 0), 0),
        ("one minute before from is outside", WIN, ep(*MON, 7, 59), 1),
        ("the last minute (16:29) is inside", WIN, ep(*MON, 16, 29), 0),
        ("the to boundary is exclusive (16:30)", WIN, ep(*MON, 16, 30), 1),
        ("Saturday is outside mon-fri", WIN, ep(*SAT, 10, 0), 1),
        ("a single day: sat inside on Saturday", dict(WIN, days="sat"), ep(*SAT, 10, 0), 0),
        ("a single day: sat outside on Monday", dict(WIN, days="sat"), ep(*MON, 10, 0), 1),
        ("a wrapping range fri-mon covers Saturday", dict(WIN, days="fri-mon"), ep(*SAT, 10, 0), 0),
        ("a wrapping range fri-mon covers Sunday", dict(WIN, days="fri-mon"), ep(2026, 12, 20, 10, 0), 0),
        ("a wrapping range fri-mon covers Monday", dict(WIN, days="fri-mon"), ep(*MON, 10, 0), 0),
        ("a wrapping range fri-mon covers Friday", dict(WIN, days="fri-mon"), ep(2026, 12, 25, 10, 0), 0),
        ("a wrapping range fri-mon does not cover Tuesday", dict(WIN, days="fri-mon"), ep(2026, 12, 22, 10, 0), 1),
        ("a wrapping range fri-mon does not cover Thursday", dict(WIN, days="fri-mon"), ep(2026, 12, 24, 10, 0), 1),
        ("the zone decides: 08:30 in Oslo is 07:30 UTC, outside an 08:00-16:30 UTC window", dict(WIN, tz="UTC"), ep(*MON, 8, 30), 1),
        ("the zone decides: the same instant is inside the Oslo window", WIN, ep(*MON, 8, 30), 0),
        ("the day is the zone's day: Sunday 23:30 UTC is Monday 00:30 in Oslo", dict(WIN, days="mon", **{"from": "00:00", "to": "23:59"}), ep(2026, 12, 20, 23, 30, "UTC"), 0),
        ("the day is the zone's day: the same instant is Sunday in UTC", dict(WIN, days="mon", tz="UTC", **{"from": "00:00", "to": "23:59"}), ep(2026, 12, 20, 23, 30, "UTC"), 1),
        ("to 24:00 is the end of the day: 23:59 is inside", dict(WIN, **{"to": "24:00"}), ep(*MON, 23, 59), 0),
        ("to 24:00: the from boundary still applies (07:59 is outside)", dict(WIN, **{"to": "24:00"}), ep(*MON, 7, 59), 1),
        ("to 24:00: midday is inside", dict(WIN, **{"to": "24:00"}), ep(*MON, 12, 0), 0),
    ]
    for label, w, now, want in cases:
        r = inw(w, now)
        add("in-window: %s (exit %d)" % (label, want), r.returncode == want, "rc=%d %s" % (r.returncode, r.stderr))
    r = inw(dict(WIN, days="mon-sun", **{"from": "00:00", "to": "23:59"}))
    add("in-window: without a time argument it reads the clock and answers 0 or 1", r.returncode in (0, 1), r.stderr)
    for bad in ("Mars/Base", "../etc/passwd", "/etc/passwd", "Europe", "UTC/../UTC", "Europe/Oslo/..", "", "Europe/Oslo;id", "-1"):
        r = inw(dict(WIN, tz=bad), ep(*SAT, 10, 0))
        add("in-window: unusable tz %r fails closed (inside, exit 0) with an error" % bad,
            r.returncode == 0 and "::error::" in r.stdout + r.stderr and "time zone" in r.stdout + r.stderr, "rc=%d %s %s" % (r.returncode, r.stdout, r.stderr))
    r = subprocess.run(["bash", WINDOW, "not json", "1"], capture_output=True, text=True)
    add("in-window: a window that cannot be read fails closed", r.returncode == 0 and "::error::" in r.stdout + r.stderr, "rc=%d %s" % (r.returncode, r.stderr))
    # a list of ranges: inside when ANY range matches; fails closed when any range cannot be evaluated
    SATW = {"days": "sat", "from": "10:00", "to": "18:00", "tz": "Europe/Oslo"}
    lcases = [
        ("a list: inside the first range", [WIN, SATW], ep(*MON, 10, 0), 0),
        ("a list: inside the second range", [WIN, SATW], ep(*SAT, 11, 0), 0),
        ("a list: outside both ranges (Saturday 19:00)", [WIN, SATW], ep(*SAT, 19, 0), 1),
        ("a list: outside both ranges (Monday 07:00)", [WIN, SATW], ep(*MON, 7, 0), 1),
        ("a list of one behaves like the map", [WIN], ep(*MON, 16, 30), 1),
        ("a list: each range keeps its own zone", [dict(WIN, tz="UTC"), dict(SATW, tz="Europe/Oslo")], ep(*SAT, 17, 59), 0),
        ("a list: ranges with different zones, outside both", [dict(WIN, tz="UTC"), dict(SATW, tz="Europe/Oslo")], ep(*SAT, 18, 0), 1),
    ]
    for label, w, now, want in lcases:
        r = inw(w, now)
        add("in-window: %s (exit %d)" % (label, want), r.returncode == want, "rc=%d %s" % (r.returncode, r.stderr))
    bad_lists = [
        ("an empty list", [], ep(*MON, 10, 0)),
        ("an entry that is not a map", [WIN, "sat"], ep(*MON, 10, 0)),
        ("an unknown zone in the second range, even when the first is outside", [WIN, dict(SATW, tz="Mars/Base")], ep(*SAT, 19, 0)),
        ("a missing field in the second range, even when the first is outside", [WIN, {"days": "sat", "from": "10:00", "tz": "UTC"}], ep(*SAT, 19, 0)),
        ("a bad time in the first range, even when the second is outside", [dict(WIN, **{"from": "25:00"}), SATW], ep(*SAT, 19, 0)),
        ("a bare string", "mon-fri", ep(*MON, 10, 0)),
        ("a number", 7, ep(*MON, 10, 0)),
    ]
    for label, w, now in bad_lists:
        r = inw(w, now)
        add("in-window: %s fails closed (inside, exit 0) with an error" % label,
            r.returncode == 0 and "::error::" in r.stdout + r.stderr, "rc=%d %s %s" % (r.returncode, r.stdout, r.stderr))
    r = inw({k: v for k, v in WIN.items() if k != "to"}, ep(*MON, 10, 0))
    add("in-window: a window with a missing field fails closed", r.returncode == 0 and "::error::" in r.stdout + r.stderr, "rc=%d %s" % (r.returncode, r.stderr))

    # ---- plan: the guards, before any Coolify call ----
    def guard(label, want_msg, **kw):
        r = plan(port, **kw)
        add("plan guard: %s -> fails, no Coolify call" % label,
            r["rc"] == 1 and want_msg in r["out"] and r["reqs"] == [] and "matrix" not in r["outputs"], r["out"])
        return r

    guard("unknown tag", "no such version", VERSION="v9.9.9")
    guard("tag without a Release", "version has no Release", releases={})
    guard("a repository without environments", "this repository has no environments in .github/build.yml; a merge deploys it", ENVIRONMENTS="")
    guard("environment not in the contract", "is not in .github/build.yml", ENVIRONMENT="test", ENVIRONMENTS=envs(only="prod"))
    guard("an environment name that is neither test, prod nor auto", "environment must be", ENVIRONMENT="staging")
    for bad in ("1.2.3", "v1.2", "v1.2.3-rc1", "v1.2.3 ", "latest", "v1.2.3\nv1.2.4", ""):
        guard("version shape %r" % bad, "version", VERSION=bad)
    guard("a request-id that is not id-shaped", "request-id", REQUEST_ID="a b;c")
    guard("a request-id over 64 characters", "request-id", REQUEST_ID="a" * 65)
    s = Scenario(port, releases={VER: {"body": "n\n", "latest": False}})
    try:
        for k in ("BEARER", "CFID", "CFSEC"):
            r = s.run("plan", PLAN, plan_env(**{k: ""}))
            add("plan guard: missing Coolify secret (%s) -> fails with a clear error, no Coolify call" % k,
                r["rc"] == 1 and "COOLIFY_TOKEN" in r["out"] and r["reqs"] == [] and FX[k] not in r["out"], r["out"])
        r = s.run("plan", PLAN, plan_env(REQUEST_ID="run_42-A"))
        add("plan: a good request-id is accepted and ignored", r["rc"] == 0 and "run_42-A" not in json.dumps(r["outputs"]), r["out"])
    finally:
        s.close()

    # ---- plan: the deploy window ----
    inside, outside = ep(*MON, 10, 0), ep(*SAT, 10, 0)
    wenvs = envs(window=WIN)
    r = plan(port, ENVIRONMENTS=wenvs, DEPLOY_WINDOW_NOW=str(inside))
    add("window: inside, no force -> fails with 'inside deploy window', no Coolify call, no matrix",
        r["rc"] == 1 and "inside deploy window" in r["out"] and r["reqs"] == [] and "matrix" not in r["outputs"], r["out"])
    r = plan(port, ENVIRONMENTS=wenvs, DEPLOY_WINDOW_NOW=str(inside), FORCE="true")
    add("window: inside with force=true -> a notice, and the plan goes on",
        r["rc"] == 0 and "::notice::" in r["out"] and "inside deploy window" in r["out"] and '"name":"prod"' in r["outputs"]["matrix"], r["out"])
    r = plan(port, ENVIRONMENTS=wenvs, DEPLOY_WINDOW_NOW=str(outside))
    add("window: outside -> proceeds, no notice", r["rc"] == 0 and "inside deploy window" not in r["out"] and '"name":"prod"' in r["outputs"]["matrix"], r["out"])
    r = plan(port, ENVIRONMENTS=envs(prod="auto", window=WIN), ENVIRONMENT="auto", DEPLOY_WINDOW_NOW=str(inside))
    add("window: auto ignores the window (prod is auto and the clock is inside)",
        r["rc"] == 0 and [e["name"] for e in json.loads(r["outputs"]["matrix"])["include"]] == ["test", "prod"], r["out"])
    r = plan(port, ENVIRONMENTS=envs(), ENVIRONMENT="prod", DEPLOY_WINDOW_NOW=str(inside))
    add("window: an environment without a window is never refused", r["rc"] == 0, r["out"])
    r = plan(port, ENVIRONMENTS=wenvs, ENVIRONMENT="test", DEPLOY_WINDOW_NOW=str(inside))
    add("window: test has no window, so the prod window does not apply to it", r["rc"] == 0, r["out"])
    r = plan(port, ENVIRONMENTS=envs(window=dict(WIN, tz="Mars/Base")), DEPLOY_WINDOW_NOW=str(outside))
    add("window: an unknown tz fails closed (treated as inside) with an error about the zone",
        r["rc"] == 1 and "time zone" in r["out"] and "inside deploy window" in r["out"] and r["reqs"] == [], r["out"])
    r = plan(port, ENVIRONMENTS=envs(window=dict(WIN, tz="Mars/Base")), DEPLOY_WINDOW_NOW=str(outside), FORCE="true")
    add("window: an unknown tz can still be forced", r["rc"] == 0, r["out"])
    lwin = [WIN, {"days": "sat", "from": "10:00", "to": "18:00", "tz": "Europe/Oslo"}]
    lenvs = envs(window=lwin)
    r = plan(port, ENVIRONMENTS=lenvs, DEPLOY_WINDOW_NOW=str(ep(*SAT, 11, 0)))
    add("window list: inside the second range -> fails with 'inside deploy window' naming every range",
        r["rc"] == 1 and "inside deploy window (mon-fri 08:00-16:30, sat 10:00-18:00)" in r["out"] and r["reqs"] == [], r["out"])
    r = plan(port, ENVIRONMENTS=lenvs, DEPLOY_WINDOW_NOW=str(ep(*SAT, 11, 0)), FORCE="true")
    add("window list: inside with force=true -> a notice with the same phrase, and the plan goes on",
        r["rc"] == 0 and "::notice::inside deploy window (mon-fri 08:00-16:30, sat 10:00-18:00)" in r["out"] and '"name":"prod"' in r["outputs"]["matrix"], r["out"])
    r = plan(port, ENVIRONMENTS=lenvs, DEPLOY_WINDOW_NOW=str(ep(*SAT, 19, 0)))
    add("window list: outside every range -> proceeds, no notice", r["rc"] == 0 and "inside deploy window" not in r["out"], r["out"])
    r = plan(port, ENVIRONMENTS=envs(window=[WIN, dict(lwin[1], tz="UTC")]), DEPLOY_WINDOW_NOW=str(ep(*MON, 10, 0)))
    add("window list: ranges in different zones each name their zone",
        r["rc"] == 1 and "inside deploy window (mon-fri 08:00-16:30 Europe/Oslo, sat 10:00-18:00 UTC)" in r["out"], r["out"])
    r = plan(port, ENVIRONMENTS=envs(window=[WIN, dict(lwin[1], tz="Mars/Base\n::warning::injected")]), DEPLOY_WINDOW_NOW=str(ep(*SAT, 19, 0)))
    add("window list: a line break in a zone never reaches the log as a workflow command",
        r["rc"] == 1 and "inside deploy window" in r["out"]
        and not any(l.startswith("::warning::injected") for l in r["out"].splitlines()), r["out"])
    r = plan(port, ENVIRONMENTS=envs(window=[WIN, dict(lwin[1], tz="Mars/Base")]), DEPLOY_WINDOW_NOW=str(ep(*SAT, 19, 0)))
    add("window list: one range that cannot be evaluated fails closed even when the other is outside",
        r["rc"] == 1 and "time zone" in r["out"] and "inside deploy window" in r["out"], r["out"])
    r = plan(port, ENVIRONMENTS=wenvs, DEPLOY_WINDOW_NOW=str(ep(*MON, 16, 30)))
    add("window: the to boundary through the plan is exclusive", r["rc"] == 0, r["out"])
    r = plan(port, ENVIRONMENTS=wenvs, DEPLOY_WINDOW_NOW=str(ep(*MON, 8, 0)))
    add("window: the from boundary through the plan is inclusive", r["rc"] == 1 and "inside deploy window" in r["out"], r["out"])

    # ---- plan: the matrix ----
    def names(r):
        return [(e["name"], e["uuid"]) for e in json.loads(r["outputs"]["matrix"])["include"]]

    r = plan(port, ENVIRONMENT="auto", ENVIRONMENTS=envs(test="auto", prod="manual"))
    add("auto with test auto and prod manual: the matrix holds test only", r["rc"] == 0 and names(r) == [("test", TEST_UUID)]
        and r["outputs"]["has-targets"] == "true", r["out"] + json.dumps(r["outputs"]))
    r = plan(port, ENVIRONMENT="auto", ENVIRONMENTS=envs(test="auto", prod="auto"))
    add("auto with both auto: test, then prod", r["rc"] == 0 and names(r) == [("test", TEST_UUID), ("prod", PROD_UUID)], r["out"])
    r = plan(port, ENVIRONMENT="auto", ENVIRONMENTS=envs(test="manual", prod="manual"))
    add("auto with nothing auto: no targets, a notice, not a failure",
        r["rc"] == 0 and r["outputs"]["has-targets"] == "false" and json.loads(r["outputs"]["matrix"]) == {"include": []}, r["out"] + json.dumps(r["outputs"]))
    r = plan(port, ENVIRONMENT="auto", ENVIRONMENTS=envs(test="manual", prod="auto"))
    add("auto with only prod auto: prod only", r["rc"] == 0 and names(r) == [("prod", PROD_UUID)], r["out"])
    r = plan(port, ENVIRONMENT="prod", ENVIRONMENTS=envs(test="auto", prod="auto"))
    add("a named environment deploys that one only, whatever its deploy mode", r["rc"] == 0 and names(r) == [("prod", PROD_UUID)], r["out"])
    r = plan(port, ENVIRONMENT="test", ENVIRONMENTS=envs(test="manual", prod="auto"))
    add("a named manual environment deploys on demand", r["rc"] == 0 and names(r) == [("test", TEST_UUID)], r["out"])
    r = plan(port, ENVIRONMENTS=envs().replace(PROD_UUID, "../../x"))
    add("plan: a uuid that is not uuid-shaped is refused before any output", r["rc"] == 1 and "uuid" in r["out"] and "matrix" not in r["outputs"], r["out"])
    for fam, node, go, want_fam, want_tool in (("spa", "24", "", "spa", "node"), ("next", "24", "", "next", "node"), ("go", "", "1.27", "go", "go"),
                                                ("custom", "24", "", "custom", "node"), ("custom", "", "1.27", "custom", "go")):
        r = plan(port, FAMILY=fam, NODE=node, GO=go)
        add("plan: family %s (node=%r go=%r) -> toolchain %s, as release.yml derives it" % (fam, node, go, want_tool),
            r["rc"] == 0 and r["outputs"]["family"] == want_fam and r["outputs"]["toolchain"] == want_tool, r["out"] + json.dumps(r["outputs"]))
    r = plan(port, FAMILY="custom", NODE="", GO="")
    add("plan: a custom family with neither node nor go is refused", r["rc"] == 1 and "toolchain" in r["out"], r["out"])
    r = plan(port, FAMILY="")
    add("plan: an unknown family is refused", r["rc"] == 1 and "::error::" in r["out"], r["out"])

    # the real reader's output feeds the plan step (fixtures/environments)
    s = Scenario(port, releases={VER: {"body": "n\n", "latest": False}})
    try:
        rd = subprocess.run(["bash", os.path.join(ROOT, "contract", "read.sh"), os.path.join(ROOT, "fixtures", "environments", ".github", "build.yml")],
                            capture_output=True, text=True, timeout=120,
                            # read.sh writes to $GITHUB_OUTPUT when set (always, on a runner) and to stdout otherwise
                            env={k: v for k, v in os.environ.items() if k not in ("GITHUB_OUTPUT", "GITHUB_REPOSITORY")})
        o = parse_out(rd.stdout)
        r = s.run("plan", PLAN, plan_env(ENVIRONMENT="auto", ENVIRONMENTS=o.get("environments", ""), FAMILY=o.get("family", ""), NODE=o.get("node", ""), GO=o.get("go", "")))
        add("plan: the contract reader's own output for fixtures/environments plans the auto environments",
            rd.returncode == 0 and r["rc"] == 0 and json.loads(r["outputs"]["matrix"])["include"], rd.stderr + r["out"])
    finally:
        s.close()

    # ---- deploy: the whole run, step by step ----
    PREV, DEP, LEFT = "Read the version now deployed", "Deploy", "Record the version that was left"
    STOP = "Stop when superseded"
    ok_script = {"deployments": [(200, "in_progress"), (200, "finished")], "app_override": {"status": "running:healthy"}}

    def deploy_run(env_name="prod", target=VER, previous=OLD, releases=None, script=None, fam="spa", tool="node"):
        # the version that was running carries the line a successful deploy of it wrote
        rel = releases if releases is not None else {
            t: {"body": ("✅ %s 2026-12-18T10:00Z\nnotes\n" % env_name) if t == previous else "notes\n", "latest": t == previous}
            for t in (target, previous) if t}
        sc = dict(ok_script, app_tag_initial=previous or "v0.0.1")
        sc.update(script or {})
        s = Scenario(port, releases=rel, script=sc)
        try:
            e = {"UUID": PROD_UUID if env_name == "prod" else TEST_UUID, "ENV_NAME": env_name, "VERSION": target, "FAMILY": fam, "TOOLCHAIN": tool}
            res = {"check": s.run("deploy", "Check the target", e)}
            res["prev"] = s.run("deploy", PREV, e)
            pv = res["prev"]["outputs"].get("previous", "")
            res["sync"] = s.run("deploy", "Sync Coolify from build.yml", e)
            res["deploy"] = s.run("deploy", DEP, dict(e, PREVIOUS=pv))
            res["stop"] = s.run("deploy", STOP, dict(e, OUTCOME=res["deploy"]["outputs"].get("outcome", "")))
            res["left"] = s.run("deploy", LEFT, dict(e, PREVIOUS=pv, OUTCOME=res["deploy"]["outputs"].get("outcome", "")))
            res["final"] = res["left"]
            return res
        finally:
            s.close()

    res = deploy_run()
    f = res["left"]
    add("deploy prod: every step passes", all(x["rc"] == 0 for x in res.values()), json.dumps({k: v["out"][-300:] for k, v in res.items() if v["rc"]}))
    add("deploy prod: the version now deployed is read BEFORE the deploy (and nothing else was called to read it)",
        res["prev"]["outputs"].get("previous") == OLD and [m for m, _ in res["prev"]["reqs"]] == ["GET"], json.dumps(res["prev"]["outputs"]) + str(res["prev"]["reqs"]))
    add("deploy prod: ✅ prod <ts> on the target Release, which is Latest",
        any(re.fullmatch("✅ prod " + ts, l) for l in lines(f)) and f["rel"][VER]["latest"] and not f["rel"][OLD]["latest"], json.dumps(f["rel"]))
    add("deploy prod: ↩ left prod <ts> (now <target>) on the Release of the version that was running",
        any(re.fullmatch("↩ left prod " + ts + r" \(now " + VER + r"\)", l) for l in lines(f, OLD)) and not any("↩" in l for l in lines(f)), json.dumps(f["rel"]))
    add("deploy prod: the old Release is no longer Latest and keeps its notes", not f["rel"][OLD]["latest"] and "notes" in f["rel"][OLD]["body"], json.dumps(f["rel"]))
    dp = [d for d in res["deploy"]["dep"]]
    add("deploy prod: a GitHub Deployment named production, in_progress then success",
        dp and dp[0][1]["environment"] == "production" and dp[0][1]["production_environment"] is True
        and [d[1]["state"] for d in dp if d[0].endswith("/statuses")] == ["in_progress", "success"], json.dumps(dp))
    add("deploy prod: Coolify order is APP_VERSION, tag, deploy, poll, app; settings are synced before that",
        [m for m, _ in res["sync"]["reqs"]] == ["PATCH", "GET"] and [m for m, _ in res["deploy"]["reqs"]][:3] == ["PATCH", "PATCH", "POST"]
        and res["sync"]["reqs"][0][1].endswith("/applications/%s" % PROD_UUID), json.dumps(res["sync"]["reqs"]) + json.dumps(res["deploy"]["reqs"]))
    res = deploy_run(env_name="test")
    f = res["left"]
    add("deploy test: a Deployment named test, not production, and the test line, never Latest",
        res["deploy"]["dep"][0][1]["environment"] == "test" and res["deploy"]["dep"][0][1]["production_environment"] is False
        and any(re.fullmatch("✅ test " + ts, l) for l in lines(f)) and not f["rel"][VER]["latest"]
        and any(re.fullmatch("↩ left test " + ts + r" \(now " + VER + r"\)", l) for l in lines(f, OLD)), json.dumps(f["rel"]) + json.dumps(res["deploy"]["dep"]))

    res = deploy_run(target=OLD, previous=VER)
    f = res["left"]
    add("rollback (target older than the running version): the same two lines, and the older Release becomes Latest",
        res["deploy"]["rc"] == 0 and any(re.fullmatch("✅ prod " + ts, l) for l in lines(f, OLD)) and f["rel"][OLD]["latest"] and not f["rel"][VER]["latest"]
        and any(re.fullmatch("↩ left prod " + ts + r" \(now " + OLD + r"\)", l) for l in lines(f, VER)), json.dumps(f["rel"]) + f["out"])

    res = deploy_run(target=VER, previous=VER, releases={VER: {"body": "notes\n", "latest": True}})
    f = res["left"]
    add("the same version again: deployed, ✅ written, and no 'left' line anywhere",
        res["deploy"]["rc"] == 0 and any(l.startswith("✅ prod ") for l in lines(f)) and not any("↩" in x["body"] for x in f["rel"].values()), json.dumps(f["rel"]))

    res = deploy_run(script={"app_override": {"status": "running:healthy"}, "app_tag_initial": "latest"})
    add("a running tag that is not a version (latest) is not recorded as previous; the left line still goes on the Release that is live",
        res["prev"]["outputs"].get("previous", "") == "" and "↩ left prod" in res["left"]["rel"][OLD]["body"] and not any("↩" in x["body"] for x in [res["left"]["rel"][VER]]), json.dumps(res["prev"]["outputs"]))
    res = deploy_run(releases={VER: {"body": "notes\n", "latest": False}})
    add("the previous version has no Release: no left line, no new Release made for it, the deploy stands",
        res["left"]["rc"] == 0 and OLD not in res["left"]["rel"] and any(l.startswith("✅ prod ") for l in lines(res["left"])), json.dumps(res["left"]["rel"]) + res["left"]["out"])
    res = deploy_run(script={"app_code": 500})
    add("an unreadable app record before the deploy: a warning, no previous, the deploy goes on",
        res["prev"]["rc"] == 0 and "::warning::" in res["prev"]["out"] and res["prev"]["outputs"].get("previous", "") == "", res["prev"]["out"])

    for st, stage in (("failed", "deploying"), ("error", "deploying")):
        res = deploy_run(script={"deployments": [(200, "in_progress"), (200, st)]})
        f = res["left"]
        add("deploy failure (%s): the deploy step exits non-zero, its last line is stage=%s, ❌ on the Release, no left line, not Latest" % (st, stage),
            res["deploy"]["rc"] == 1 and res["deploy"]["stdout"].rstrip("\n").split("\n")[-1] == "stage=" + stage
            and any(re.fullmatch("❌ prod deploy failed " + ts + r" \(" + stage + r"\)", l) for l in lines(f))
            and not any("↩" in x["body"] for x in f["rel"].values()) and not f["rel"][VER]["latest"] and f["rel"][OLD]["latest"], json.dumps(f["rel"]) + res["deploy"]["out"])
        add("deploy failure (%s): the Deployment ends failure" % st, [d[1]["state"] for d in res["deploy"]["dep"] if d[0].endswith("/statuses")] == ["in_progress", "failure"], json.dumps(res["deploy"]["dep"]))
    res = deploy_run(script={"app_override": {"status": "exited"}})
    add("deploy that finishes unhealthy: stage=health last, ❌ (health), no left line",
        res["deploy"]["rc"] == 1 and res["deploy"]["stdout"].rstrip("\n").endswith("stage=health")
        and any("deploy failed" in l and "(health)" in l for l in lines(res["left"])) and not any("↩" in x["body"] for x in res["left"]["rel"].values()), res["deploy"]["out"])
    res = deploy_run(script={"deployments": [(200, "finished")], "app_override": {"status": "running:healthy"}, "app_tag": "v9.9.9"})
    add("a deploy that a newer merge superseded writes no left line",
        res["deploy"]["rc"] == 0 and res["deploy"]["outputs"].get("outcome") == "superseded" and not any("↩" in x["body"] for x in res["left"]["rel"].values()), res["deploy"]["out"])
    add("a superseded deploy stops the run: the stop step prints the error and exits 1, so fail-fast skips the next environment",
        res["stop"]["rc"] == 1 and "::error::prod was superseded by a newer deploy; stopping before the next environment" in res["stop"]["out"], res["stop"]["out"])
    res = deploy_run(env_name="test")
    add("a deploy that ended ok passes the stop step silently", res["stop"]["rc"] == 0 and "::error::" not in res["stop"]["out"], res["stop"]["out"])
    res = deploy_run(script={"deployments": [(200, "in_progress"), (200, "failed")]})
    add("a failed deploy: the Deploy step restores the app's tag to the version it replaced, with no further deploy call",
        res["deploy"]["rc"] == 1 and res["deploy"]["stdout"].rstrip("\n").split("\n")[-1] == "stage=deploying"
        and "restored the app's tag to " + OLD in res["deploy"]["out"] and len([m for m, _ in res["deploy"]["reqs"] if m == "POST"]) == 1, res["deploy"]["out"])
    s2 = Scenario(port, releases={VER: {"body": "notes\n", "latest": False}, OLD: {"body": "notes\n", "latest": True}},
                  script=dict(ok_script, app_tag_initial=OLD), extra_state={"fail_deployments": True})
    try:
        e = {"UUID": PROD_UUID, "ENV_NAME": "prod", "VERSION": VER}
        d = s2.run("deploy", DEP, e)
        add("a failing Deployments API only warns: the deploy and its Release line stand",
            d["rc"] == 0 and "::warning::" in d["out"] and any(l.startswith("✅ prod ") for l in lines(d)), d["out"] + json.dumps(d["rel"]))
    finally:
        s2.close()
    s3 = Scenario(port, releases={VER: {"body": "notes\n", "latest": False}, OLD: {"body": "✅ prod 2026-12-18T10:00Z\nnotes\n", "latest": True}}, extra_state={"fail": ["edit"]})
    try:
        e = {"UUID": PROD_UUID, "ENV_NAME": "prod", "VERSION": VER, "PREVIOUS": OLD, "OUTCOME": "ok"}
        lf = s3.run("deploy", LEFT, e)
        add("left step: when the Release cannot be edited it warns and the step still succeeds",
            lf["rc"] == 0 and "::warning::" in lf["out"], lf["out"])
    finally:
        s3.close()
    s4 = Scenario(port, releases={VER: {"body": "notes\n", "latest": False}, OLD: {"body": "✅ prod 2026-12-18T10:00Z\nnotes\n", "latest": True}})
    try:
        e = {"UUID": PROD_UUID, "ENV_NAME": "prod", "VERSION": VER, "PREVIOUS": OLD}
        for oc in ("", "superseded"):
            lf = s4.run("deploy", LEFT, dict(e, OUTCOME=oc))
            add("left step: outcome %r writes nothing" % oc, lf["rc"] == 0 and not [c for c in lf["calls"] if c[:2] == ["release", "edit"]], lf["out"])
    finally:
        s4.close()

    # ---- which Release gets the 'left' line: read off the Releases, not off the app's configured tag ----
    V1, V2, V3 = "v1.0.0", "v1.1.0", "v1.2.0"
    LIVE = lambda env_name, extra="": "✅ %s 2026-12-1%sT10:00Z\n" % (env_name, extra or "0")

    def left_run(releases, new, previous="", env_name="prod", outcome="ok", extra_state=None):
        sc = Scenario(port, releases=releases, extra_state=extra_state)
        try:
            return sc.run("deploy", LEFT, {"UUID": PROD_UUID, "ENV_NAME": env_name, "VERSION": new, "PREVIOUS": previous, "OUTCOME": outcome})
        finally:
            sc.close()

    def left_on(r):
        return sorted(t for t, v in r["rel"].items() if "↩ left" in v["body"])

    rels = {V1: {"body": LIVE("prod") + "notes\n", "latest": False},
            V2: {"body": "❌ prod deploy failed 2026-12-11T10:00Z (deploying)\nnotes\n", "latest": False},
            V3: {"body": "notes\n", "latest": True}}
    r = left_run(rels, V3, previous=V2)
    add("a failed v2 then v3: the configured tag is v2, but the left line goes on v1, the version that was live",
        r["rc"] == 0 and left_on(r) == [V1] and re.search("↩ left prod " + ts + r" \(now " + V3 + r"\)", r["rel"][V1]["body"]), json.dumps(r["rel"]) + r["out"])
    r = left_run(rels, V3, previous="")
    add("no previous known (unreadable app record): the Releases are scanned, v1 still gets the line", left_on(r) == [V1], json.dumps(r["rel"]) + r["out"])
    r = left_run(dict(rels, **{V3: {"body": "notes\n", "latest": False}}), V1, previous=V2)
    add("redeploying v1 after a failed v2: nothing is marked (v1 is the new version, v2 never ran), a notice, exit 0",
        r["rc"] == 0 and left_on(r) == [] and "::notice::" in r["out"] and not [c for c in r["calls"] if c[:2] == ["release", "edit"]], json.dumps(r["rel"]) + r["out"])
    r = left_run({V1: {"body": LIVE("prod") + "notes\n", "latest": False}, V2: {"body": "notes\n", "latest": True}}, V2, previous=V1)
    add("the previous tag is live: it is marked, and only it", left_on(r) == [V1], json.dumps(r["rel"]))
    done = LIVE("prod") + "↩ left prod 2026-12-12T10:00Z (now v1.1.0)\nnotes\n"
    r = left_run({V1: {"body": done, "latest": False}, V2: {"body": LIVE("prod", "2") + "notes\n", "latest": False}, V3: {"body": "notes\n", "latest": True}}, V3, previous=V1)
    add("a Release already marked left is not marked again (v1 is skipped, the scan finds v2)",
        left_on(r) == [V1, V2] and r["rel"][V1]["body"] == done and "↩ left" in r["rel"][V2]["body"], json.dumps(r["rel"]) + r["out"])
    legacy = "✅ live in production 2026-12-02T17:03:15Z\nnotes\n"
    r = left_run({V1: {"body": legacy, "latest": False}, V2: {"body": "notes\n", "latest": True}}, V2, previous=V1)
    add("the legacy '✅ live in production' line counts for prod", left_on(r) == [V1], json.dumps(r["rel"]) + r["out"])
    r = left_run({V1: {"body": legacy, "latest": False}, V2: {"body": "notes\n", "latest": True}}, V2, previous=V1, env_name="test")
    add("the legacy '✅ live in production' line does not count for test", left_on(r) == [] and "::notice::" in r["out"], json.dumps(r["rel"]) + r["out"])
    r = left_run({V1: {"body": LIVE("test") + "notes\n", "latest": False}, V2: {"body": "notes\n", "latest": True}}, V2, previous=V1)
    add("a ✅ test line does not make a Release live in prod", left_on(r) == [], json.dumps(r["rel"]) + r["out"])
    r = left_run({V1: {"body": "✅ prod 2026-12-10T10:00Z\r\nnotes\r\n", "latest": False}, V2: {"body": "notes\n", "latest": True}}, V2, previous=V1)
    add("a CRLF body is read: v1 is live", left_on(r) == [V1], json.dumps(r["rel"]) + r["out"])
    r = left_run({V1: {"body": LIVE("prod", "0") + "↩ left prod 2026-12-11T10:00Z (now v9.9.9)\n" + LIVE("prod", "5") + "notes\n", "latest": False},
                  V2: {"body": "notes\n", "latest": True}}, V2, previous=V1)
    add("a ✅ after an earlier ↩ makes the Release live again", left_on(r) == [V1] and r["rel"][V1]["body"].count("↩ left") == 2, json.dumps(r["rel"]))
    r = left_run({V1: {"body": LIVE("prod") + "notes\n", "latest": False}, V2: {"body": LIVE("prod", "2") + "notes\n", "latest": False},
                  V3: {"body": "notes\n", "latest": True}}, V3, previous="v1.9.9")
    add("two Releases live (earlier lines were lost): both are marked", left_on(r) == [V1, V2], json.dumps(r["rel"]) + r["out"])
    r = left_run({V1: {"body": LIVE("prod") + "notes\n", "latest": False}, V2: {"body": LIVE("prod", "2") + "notes\n", "latest": True}}, V2, previous=V1)
    add("the new version itself is never marked", "↩" not in r["rel"][V2]["body"], json.dumps(r["rel"]))
    r = left_run({V1: {"body": LIVE("prod") + "notes\n", "latest": False}, V2: {"body": "notes\n", "latest": True}}, V2, previous=V1, extra_state={"fail": ["list"]}, outcome="ok")
    add("the previous tag is live, so the Release list is never needed", left_on(r) == [V1], r["out"])
    r = left_run({V1: {"body": LIVE("prod") + "notes\n", "latest": False}, V2: {"body": "notes\n", "latest": True}}, V2, previous="", extra_state={"fail": ["list"]})
    add("an unlistable Release list is a warning, exit 0, nothing written", r["rc"] == 0 and "::warning::" in r["out"] and left_on(r) == [], r["out"])

    # ---- the target check, the secrets and the no-leak property ----
    s5 = Scenario(port)
    try:
        for label, ev in (("a uuid that is path-shaped", {"UUID": "../x", "ENV_NAME": "prod", "VERSION": VER}),
                          ("an uppercase uuid", {"UUID": "ABCDEFGH12", "ENV_NAME": "prod", "VERSION": VER}),
                          ("a short uuid", {"UUID": "abc", "ENV_NAME": "prod", "VERSION": VER}),
                          ("an environment that is neither test nor prod", {"UUID": PROD_UUID, "ENV_NAME": "dev", "VERSION": VER}),
                          ("a version that is not a version", {"UUID": PROD_UUID, "ENV_NAME": "prod", "VERSION": "v1.2.3;x"})):
            r = s5.run("deploy", "Check the target", ev)
            add("deploy target check refuses %s before any Coolify call" % label, r["rc"] == 1 and "::error::" in r["out"] and r["reqs"] == [], r["out"])
        r = s5.run("deploy", "Check the target", {"UUID": PROD_UUID, "ENV_NAME": "prod", "VERSION": VER})
        add("deploy target check accepts a good target", r["rc"] == 0, r["out"])
    finally:
        s5.close()
    planted = FX["PLANTED"]
    res = deploy_run(script={"fail_patch_at": 0, "fail_body": ("<html>" + planted + "</html>").encode()})
    blob = "".join(x["out"] + x["argv"] for x in res.values()) + json.dumps(res["left"]["rel"])
    add("no body leak: a refused sync PATCH prints the code only", res["sync"]["rc"] == 1 and "422" in res["sync"]["out"] and planted not in blob, res["sync"]["out"])
    res = deploy_run()
    blob = "".join(x["out"] + x["argv"] for x in res.values()) + json.dumps(res["left"]["rel"])
    add("no body leak: a whole good run leaks nothing from the Coolify bodies, and no secret reaches a log",
        planted not in blob and not any(FX[k] in x["out"] for x in res.values() for k in ("BEARER", "CFID", "CFSEC", "GH_TOKEN")), "")

    # ---- sync-coolify.sh and read-app-tag.sh ----
    def sync(fam, tool, script=None, uuid=PROD_UUID, env=None):
        s = Scenario(port, script=script)
        try:
            r = s.run("deploy", "Sync Coolify from build.yml", {"UUID": uuid, "FAMILY": fam, "TOOLCHAIN": tool, "ENV_NAME": "prod", "VERSION": VER, **(env or {})})
            return dict(r, patches=list(tr.Stub.patches))   # r["left"]: RUNNER_TEMP after the step (ws-ci was there before)
        finally:
            s.close()

    r = sync("spa", "node")
    want_node = {"ports_exposes": "80", "health_check_enabled": True, "health_check_type": "http", "health_check_scheme": "http",
                 "health_check_method": "GET", "health_check_host": "127.0.0.1", "health_check_port": "80",
                 "health_check_path": "/healthz", "health_check_return_code": 200, "health_check_interval": 5,
                 "health_check_timeout": 5, "health_check_retries": 10, "health_check_start_period": 5}
    add("sync: next/spa/custom-node write the http check on 127.0.0.1:80/healthz", r["rc"] == 0 and r["patches"] == [want_node], r["out"] + json.dumps(r["patches"]))
    sent = r["argv"].split("\0")
    add("sync: the bearer and the Access pair go on the PATCH and the read-back",
        r["reqs"] and all(sent.count(h) == len(r["reqs"]) == 2 for h in (
            "Authorization: Bearer " + FX["BEARER"], "CF-Access-Client-Id: " + FX["CFID"], "CF-Access-Client-Secret: " + FX["CFSEC"]))
        and not any(FX[k] in r["out"] for k in ("BEARER", "CFID", "CFSEC")), r["out"])
    add("sync: no response file is left after a good sync", r["rc"] == 0 and r["left"] == ["ws-ci"], str(r["left"]))
    r = sync("go", "go")
    add("sync: go writes port 80 and the Coolify check off", r["rc"] == 0 and r["patches"] == [{"ports_exposes": "80", "health_check_enabled": False}], r["out"] + json.dumps(r["patches"]))
    r = sync("custom", "go")
    add("sync: custom takes its toolchain's settings", r["rc"] == 0 and r["patches"] == [{"ports_exposes": "80", "health_check_enabled": False}], r["out"])
    r = sync("custom", "")
    add("sync: custom without a toolchain is refused before any call", r["rc"] == 1 and r["reqs"] == [], r["out"])
    r = sync("spa", "node", script={"drop": ["health_check_path"]})
    add("sync: a field Coolify did not store fails the step", r["rc"] == 1 and "health_check_path" in r["out"] and "did not store" in r["out"], r["out"])
    add("sync: no response file is left after a failed read-back", r["left"] == ["ws-ci"], str(r["left"]))
    r = sync("spa", "node", script={"patch_code": 403, "fail_body": b'{"message":"nope"}'})
    add("sync: a refused PATCH fails with the code, and nothing more is called", r["rc"] == 1 and "403" in r["out"] and [m for m, _ in r["reqs"]] == ["PATCH"], r["out"])
    r = sync("spa", "node", uuid="../x")
    add("sync: a uuid that is not uuid-shaped is refused before any call", r["rc"] != 0 and r["reqs"] == [], r["out"])
    r = sync("spa", "node", script={"app_code": 500})
    add("sync: an unreadable app after the PATCH fails", r["rc"] == 1 and "read the app back" in r["out"], r["out"])
    r = sync("spa", "node", script={"as_numbers": True, "app_override": {"ports_exposes": 80}})
    add("sync: Coolify storing booleans as 1/0 and ports as numbers still matches", r["rc"] == 0 and "matches build.yml" in r["out"], r["out"])
    for secret in ("BEARER", "CFID", "CFSEC"):
        r = sync("spa", "node", env={secret: ""})
        add("sync: a missing %s fails before any call" % secret, r["rc"] == 1 and "::error::" in r["out"] and r["reqs"] == [], r["out"])
    hostile = "v ##[add-mask]tok %0A::warning::x\n::notice::y"
    r = sync("go", "go", script={"app_override": {"ports_exposes": hostile}})
    add("sync: a hostile read-back value is sanitised in the log",
        r["rc"] == 1 and "ports_exposes" in r["out"] and "##[" not in r["out"] and "%0A" not in r["out"]
        and "\n::warning::" not in r["out"] and "\n::notice::" not in r["out"], r["out"])
    r = sync("go", "go", script={"app_raw": b'{"ports_exposes":"80","health_check_enabled":false}{"ports_exposes":"::warning::x"}'})
    add("sync: a multi-document read-back is refused",
        r["rc"] == 1 and "read-back is not JSON" in r["out"] and "\n::warning::" not in r["out"], r["out"])
    for label, fam, tool in (("an unknown family", "nope", "node"), ("an unknown toolchain", "custom", "ruby")):
        r = sync(fam, tool)
        add("sync: %s is refused before any call" % label, r["rc"] == 1 and "::error::" in r["out"] and r["reqs"] == [], r["out"])

    for tagval, want in (("v3.4.5", "v3.4.5"), ("latest", ""), ("v1.2", ""), ("v1.2.3\n::warning::x", ""), ("##[add-mask]x", "")):
        s = Scenario(port, script={"app_tag": tagval})
        try:
            r = s.run("deploy", PREV, {"UUID": PROD_UUID, "ENV_NAME": "prod", "VERSION": VER})
        finally:
            s.close()
        add("read-app-tag: %r -> previous=%r" % (tagval, want), r["rc"] == 0 and r["outputs"].get("previous") == want and "\n::warning::x" not in r["out"], r["out"] + json.dumps(r["outputs"]))
    s = Scenario(port, script={"app_raw": b"<html>x</html>"})
    try:
        r = s.run("deploy", PREV, {"UUID": PROD_UUID, "ENV_NAME": "prod", "VERSION": VER})
    finally:
        s.close()
    add("read-app-tag: a body that is not JSON gives no previous and a warning", r["rc"] == 0 and r["outputs"].get("previous") == "" and "::warning::" in r["out"], r["out"])

    # ---- workflow shape ----
    wf = yaml.safe_load(open(PROMOTE))
    text = open(PROMOTE).read()
    on = wf.get("on") or wf.get(True)
    inp = on["workflow_call"]["inputs"]
    add("promote.yml: workflow_call inputs are version (required), environment (prod), force (false), request-id (''), runner",
        set(inp) == {"version", "environment", "force", "request-id", "runner"} and inp["version"].get("required") is True
        and inp["version"]["type"] == "string" and inp["environment"] == {"type": "string", "default": "prod"}
        and inp["force"] == {"type": "boolean", "default": False} and inp["request-id"] == {"type": "string", "default": ""}
        and inp["runner"]["type"] == "string", str(inp))
    rel_wf = yaml.safe_load(open(RELEASE))
    rel_on = rel_wf.get("on") or rel_wf.get(True)
    add("promote.yml: the runner input has the same default as release.yml, and the same warning comment",
        inp["runner"]["default"] == rel_on["workflow_call"]["inputs"]["runner"]["default"] and "NEVER set it from a public repo" in text, "")
    add("promote.yml: the same three optional Coolify secrets as release.yml",
        set(on["workflow_call"]["secrets"]) == set(rel_on["workflow_call"]["secrets"]) == {"COOLIFY_TOKEN", "CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET"}, str(on["workflow_call"]["secrets"]))
    add("promote.yml: two jobs, plan then deploy", list(wf["jobs"]) == ["plan", "deploy"] and wf["jobs"]["deploy"]["needs"] == "plan", str(list(wf["jobs"])))
    add("promote.yml: top level permissions are contents read", wf["permissions"] == {"contents": "read"}, str(wf.get("permissions")))
    add("promote.yml: plan has contents read only", wf["jobs"]["plan"]["permissions"] == {"contents": "read"}, str(wf["jobs"]["plan"].get("permissions")))
    add("promote.yml: deploy has exactly contents write and deployments write",
        wf["jobs"]["deploy"]["permissions"] == {"contents": "write", "deployments": "write"}, str(wf["jobs"]["deploy"].get("permissions")))
    add("promote.yml: `deployments` is declared only on the deploy job", len(re.findall(r"^\s*deployments\s*:\s*write", text, re.M)) == 1, "")
    d = wf["jobs"]["deploy"]
    add("promote.yml: deploy is a matrix over the plan, one at a time, stopping at the first failure",
        d["strategy"]["max-parallel"] == 1 and d["strategy"]["fail-fast"] is True and d["strategy"]["matrix"] == "${{ fromJSON(needs.plan.outputs.matrix) }}", str(d.get("strategy")))
    add("promote.yml: deploy runs only when the plan has targets", "needs.plan.outputs.has-targets == 'true'" in str(d.get("if")), str(d.get("if")))
    add("promote.yml: per-repository, per-environment concurrency that never cancels a running deploy",
        d["concurrency"] == {"group": "promote-${{ github.repository }}-${{ matrix.name }}", "cancel-in-progress": False}, str(d.get("concurrency")))
    add("promote.yml: no workflow-level or job-level `environment:` key (no protection-rule semantics)",
        "environment" not in wf and all("environment" not in j for j in wf["jobs"].values()), "")
    uses = re.findall(r"uses:\s*(\S+)", text)
    allowed = {"actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"}
    add("promote.yml: every action is pinned by full SHA, and is one the repo already uses",
        uses and all(u in allowed for u in uses) and all(re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", u) for u in uses), str(uses))
    for job in ("plan", "deploy"):
        n = [s.get("name", "") for s in job_steps(job)]
        trio = ["Require the workflow's own ref", "Check out workspace-ci at its own ref", "Move workspace-ci out of the workspace"]
        add("promote.yml: %s has the workspace-ci checkout trio, same mechanism as release.yml, no fallback to main" % job,
            all(t in n for t in trio) and "job.workflow_sha" in text and "never falling back to main" in text, str(n))
    rel_steps = {s.get("name"): s for s in rel_wf["jobs"]["release"]["steps"]}
    for job in ("plan", "deploy"):
        ps = {s.get("name"): s for s in job_steps(job)}
        for t in ("Require the workflow's own ref", "Check out workspace-ci at its own ref", "Move workspace-ci out of the workspace"):
            a, b = dict(ps[t]), dict(rel_steps[t])
            a.pop("if", None); b.pop("if", None)
            add("promote.yml %s: step %r is release.yml's step (apart from its `if`)" % (job, t), a == b, str(a) + str(b))
    add("promote.yml: no caller-controlled input is interpolated into a run: block",
        not any("${{ inputs." in s.get("run", "") or "${{ matrix." in s.get("run", "") for j in wf["jobs"].values() for s in j["steps"]), "")
    add("promote.yml: the Deploy step runs deploy-env.sh with --deployments and nothing is piped after it (its last line is the stage)",
        re.search(r'deploy-env\.sh"? --uuid "\$UUID" --version "\$VERSION" --env "\$ENV_NAME" --repo "\$GITHUB_REPOSITORY" --previous "\$PREVIOUS" --deployments\s*$', step_run("deploy", DEP).strip()) is not None, step_run("deploy", DEP))
    dstep = [x for x in job_steps("deploy") if x.get("name") == "Deploy"][0]
    add("promote.yml: the Deploy step passes the version read before the deploy as PREVIOUS",
        dstep["env"].get("PREVIOUS") == "${{ steps.previous.outputs.previous }}", str(dstep.get("env")))
    names = [x.get("name") for x in job_steps("deploy")]
    add("promote.yml: 'Stop when superseded' sits after Deploy and before the left step",
        "Stop when superseded" in names and names.index("Deploy") < names.index("Stop when superseded") < names.index("Record the version that was left"), str(names))
    stop = [x for x in job_steps("deploy") if x.get("name") == "Stop when superseded"][0]
    add("promote.yml: the stop step reads the Deploy step's outcome and the environment through env, with no always()/failure()",
        stop["env"].get("OUTCOME") == "${{ steps.deploy.outputs.outcome }}" and stop["env"].get("ENV_NAME") == "${{ matrix.name }}"
        and "if" not in stop, str(stop))
    add("promote.yml: the left step still skips unless the outcome is ok",
        'OUTCOME: ${{ steps.deploy.outputs.outcome }}' in text and '[ "${OUTCOME:-}" = ok ]' in step_run("deploy", "Record the version that was left"), "")
    add("promote.yml: the left step has no always()/failure() condition (it runs only after a successful deploy)",
        not any("always()" in str(s.get("if", "")) or "failure()" in str(s.get("if", "")) for s in job_steps("deploy")), "")
    return checks


def main():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), td.Rec)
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
