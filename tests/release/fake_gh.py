#!/usr/bin/env python3
"""A stand-in for the `gh release` calls release.yml makes. State lives in the JSON file $FAKE_GH_STATE:
{"releases": {tag: {"body": str, "latest": bool}}, "fail": [subcommand...], "calls": [[argv...]]}
`create` with --generate-notes appends a generated block after the --notes-file text, the way gh
documents it ("Additional release notes can be prepended").
"""
import json
import os
import sys

GENERATED = "## What's Changed\n* feat: a change by @someone in #7\n"
path = os.environ["FAKE_GH_STATE"]
with open(path) as f:
    state = json.load(f)
argv = sys.argv[1:]
state["calls"].append(argv)
rel = state.setdefault("releases", {})


def save():
    with open(path, "w") as f:
        json.dump(state, f)


def notes():
    if "--notes-file" in argv:
        with open(argv[argv.index("--notes-file") + 1]) as f:
            return f.read()
    return ""


if argv[:1] == ["api"] and any("/deployments" in a for a in argv):
    # The GitHub Deployments API (scripts/record.sh --deployments). Bodies arrive on stdin (--input -) and are
    # kept in state["dep_calls"] as [path, body]; creating answers {"id": 4242}. "fail_deployments" makes it fail.
    path_arg = [a for a in argv if a.startswith("repos/")][0]
    body = json.loads(sys.stdin.read() or "{}") if "--input" in argv else {}
    state.setdefault("dep_calls", []).append([path_arg, body])
    if state.get("hang_dep_status_once") and path_arg.endswith("/statuses"):
        state["hang_dep_status_once"] = False   # recorded, then never answered in time
        save()
        if state.get("hang_marker"):
            open(state["hang_marker"], "w").close()
        os.execvp("sleep", ["sleep", "30"])
    save()
    if state.get("fail_deployments"):
        sys.stderr.write("HTTP 403: fake failure\n")
        sys.exit(1)
    print(json.dumps({"id": 4242} if path_arg.endswith("/deployments") else {}))
    sys.exit(0)
if argv[:1] == ["api"]:
    # The commit->PR lookup. "pulls": [answer, ...] served in order, the last repeats; "" is an empty
    # association, "ERR" is a failed call, anything else is the PR head sha the --jq would print.
    seq = state.get("pulls", [""])
    n = state.get("pulls_served", 0)
    state["pulls_served"] = n + 1
    save()
    ans = seq[min(n, len(seq) - 1)]
    if ans == "HANG":
        # What `timeout 60` leaves behind when the call hangs: exit 124, nothing printed.
        sys.exit(124)
    if ans == "ERR":
        sys.stderr.write("HTTP 502: fake transient failure\n")
        sys.exit(1)
    if ans:
        print(ans)
    sys.exit(0)
if argv[:2] == ["release", "list"]:
    # `gh release list --json tagName --limit N -q .[].tagName`: the newest first, which here is the reverse of the
    # store's insertion order. "fail": ["list"] fails it.
    save()
    if "list" in state.get("fail", []):
        sys.stderr.write("HTTP 500: fake failure\n")
        sys.exit(1)
    for t in list(rel)[::-1][: int(argv[argv.index("--limit") + 1]) if "--limit" in argv else None]:
        print(t)
    sys.exit(0)
if argv[:1] == ["release"] and len(argv) >= 3:
    sub, tag = argv[1], argv[2]
    if sub in state.get("fail_once", []):
        state["fail_once"].remove(sub)
        save()
        sys.stderr.write("HTTP 502: fake transient failure\n")
        sys.exit(1)
    if sub in state.get("hang_once", []) and state.get("hang_skip", 0) > 0:
        state["hang_skip"] -= 1   # "hang_skip": N. The first N such calls answer as usual.
    elif sub in state.get("hang_once", []):
        # The call never returns in time; the caller's `timeout` ends it. exec: the signal must reach the sleeper,
        # not leave a child holding the caller's output pipe open. "hang_marker": a file that says it has started.
        state["hang_once"].remove(sub)
        if state.get("hang_marker"):
            open(state["hang_marker"], "w").close()
        save()
        os.execvp("sleep", ["sleep", "30"])
    if sub in state.get("fail", []):
        save()
        sys.stderr.write("HTTP 500: fake failure\n")
        sys.exit(1)
    if sub == "view":
        save()
        if tag not in rel:
            sys.stderr.write("release not found\n")
            sys.exit(1)
        if "--json" in argv:
            print(rel[tag]["body"])
        sys.exit(0)
    if sub == "create":
        text = notes()
        if "--generate-notes" in argv:
            text = (text + "\n" if text else "") + GENERATED
        if "--latest" in argv:
            for v in rel.values():
                v["latest"] = False   # GitHub keeps one Latest Release
        rel[tag] = {"body": text, "latest": "--latest" in argv}
        save()
        sys.exit(0)
    if sub == "edit":
        if tag not in rel:
            save()
            sys.exit(1)
        if state.get("lose_edit", 0) > 0:
            # "lose_edit": N. The first N edits succeed and change nothing: another job's write replaced them.
            state["lose_edit"] -= 1
            save()
            sys.exit(0)
        if "--notes-file" in argv:
            rel[tag]["body"] = notes()
        if "--latest" in argv:
            for v in rel.values():
                v["latest"] = False   # GitHub keeps one Latest Release
            rel[tag]["latest"] = True
        state["edits"] = state.get("edits", 0) + 1
        save()
        slow = state.get("slow_edit")
        if slow and state["edits"] > slow.get("after", 0):
            # "slow_edit": {"after": N, "secs": S, "marker": path}. Edits after the N-th land, then take S seconds to
            # return: a test signals the script in that window (the marker file says it has started).
            open(slow["marker"], "w").close()
            import time
            time.sleep(slow["secs"])
        sys.exit(0)
save()
sys.stderr.write("fake gh: unhandled %r\n" % argv)
sys.exit(2)
