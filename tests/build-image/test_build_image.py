#!/usr/bin/env python3
"""Tests for scripts/build-image (the local podman build). Fake podman, npm, make and curl on PATH log their
argv; nothing is built. contract/read.sh runs for real (cached yq, as in tests/contract).
Run: python3 tests/build-image/test_build_image.py
"""
import base64
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
SCRIPT = os.path.join(ROOT, "scripts", "build-image")
CASES = os.path.join(ROOT, "tests", "contract", "cases")
REAL_CURL = shutil.which("curl")

FAKE = """#!/usr/bin/env bash
# fake {name}: log argv (and cwd), behave like the happy path
{log}{body}
"""
BODIES = {
    "podman": """case "$1" in
  run) echo fakecontainerid123 ;;
  logs) echo "container log line" ;;
esac
[ -n "${FAKE_PODMAN_BUILD_FAIL:-}" ] && [ "$1" = build ] && exit 1
exit 0""",
    "npm": "exit ${FAKE_NPM_EXIT:-0}",
    "make": "exit 0",
    # read.sh downloads yq with curl when the cache is cold: pass anything that is not the smoke probe through.
    "curl": """case "$*" in *127.0.0.1*) printf 'curl cwd=%s |%s\\n' "$PWD" "$*" >> "$FAKE_LOG"; [ -n "${FAKE_CURL_FAIL:-}" ] && exit 22; printf '%s' "${FAKE_CURL_BODY-ok}"; exit 0 ;; esac
exec @REAL_CURL@ "$@\"""".replace("@REAL_CURL@", REAL_CURL),
}


class BuildImage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # One cold yq cache for the class: read.sh downloads yq itself (through the real curl), as on a fresh runner.
        cls.cache = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.cache, True)

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = os.path.join(self.tmp, "bin")
        os.mkdir(self.bin)
        self.log = os.path.join(self.tmp, "log")
        open(self.log, "w").close()
        for name, body in BODIES.items():
            p = os.path.join(self.bin, name)
            with open(p, "w") as f:
                log = "" if name == "curl" else (
                    'printf \'%s cwd=%s |%s\\n\' "' + name + '" "$PWD" "$*" >> "$FAKE_LOG"\n')
                f.write(FAKE.format(name=name, body=body, log=log))
            os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR)

    def repo(self, case, name="demo-App"):
        d = os.path.join(self.tmp, name)
        os.makedirs(os.path.join(d, ".github"), exist_ok=True)
        shutil.copy(os.path.join(CASES, case + ".yml"), os.path.join(d, ".github", "build.yml"))
        return d

    def run_bi(self, *args, env=None, cwd=None, script=SCRIPT):
        e = dict(os.environ)
        e.pop("NPM_TOKEN", None)
        # Never inherit a CI shell: read.sh writes to GITHUB_OUTPUT when set, and the yq cache is per test.
        for k in ("GITHUB_OUTPUT", "GITHUB_REPOSITORY", "RUNNER_TOOL_CACHE"):
            e.pop(k, None)
        e["XDG_CACHE_HOME"] = self.cache
        e["PATH"] = self.bin + os.pathsep + e["PATH"]
        e["FAKE_LOG"] = self.log
        e["BUILD_IMAGE_SMOKE_TIMEOUT"] = "2"
        e.update(env or {})
        return subprocess.run([script, *args], env=e, cwd=cwd, capture_output=True, text=True)

    def lines(self):
        with open(self.log) as f:
            return f.read().splitlines()

    def calls(self, tool, sub=None):
        out = [l for l in self.lines() if l.startswith(tool + " ")]
        if sub:
            out = [l for l in out if l.split("|", 1)[1].split(" ")[0] == sub]
        return out

    def argv(self, line):
        return line.split("|", 1)[1]

    def test_verify_runs_before_build(self):
        d = self.repo("ok-spa-min")
        r = self.run_bi(d)
        self.assertEqual(r.returncode, 0, r.stderr)
        tools = [l.split(" ")[0] + ":" + l.split("|", 1)[1].split(" ")[0] for l in self.lines()]
        self.assertLess(tools.index("npm:run"), tools.index("podman:build"))
        self.assertIn("cwd=" + os.path.realpath(d), self.calls("npm")[0])
        self.assertEqual(self.argv(self.calls("npm")[0]), "run verify")

    def test_no_verify_skips_it(self):
        r = self.run_bi("--no-verify", self.repo("ok-spa-min"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls("npm"), [])
        self.assertEqual(self.calls("make"), [])
        self.assertEqual(len(self.calls("podman", "build")), 1)

    def test_go_verifies_with_make(self):
        r = self.run_bi(self.repo("ok-go-subdir"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.argv(self.calls("make")[0]), "verify")
        self.assertEqual(self.calls("npm"), [])

    def test_verify_failure_stops_before_build(self):
        r = self.run_bi(self.repo("ok-spa-min"), env={"FAKE_NPM_EXIT": "1"})
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.calls("podman"), [])

    def test_bad_contract_exits_1_before_podman(self):
        r = self.run_bi(self.repo("bad-unknown-key"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("build.yml", r.stderr)
        self.assertEqual(self.calls("podman"), [])
        self.assertEqual(self.calls("npm"), [])

    def test_ci_shell_env_does_not_swallow_outputs(self):
        out = os.path.join(self.tmp, "gh_output")
        r = self.run_bi("--no-verify", "--no-smoke", self.repo("ok-spa-min"),
                        env={"GITHUB_OUTPUT": out, "GITHUB_REPOSITORY": "o/other"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls("podman", "build")), 1)
        self.assertFalse(os.path.exists(out))

    def test_missing_contract_exits_1(self):
        d = os.path.join(self.tmp, "empty")
        os.mkdir(d)
        r = self.run_bi(d)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.calls("podman"), [])

    def test_secret_only_with_private_registry(self):
        r = self.run_bi("--no-verify", self.repo("ok-spa-min"))
        self.assertNotIn("--secret", self.argv(self.calls("podman", "build")[0]))
        shutil.rmtree(os.path.join(self.tmp, "demo-App"))
        open(self.log, "w").close()
        r = self.run_bi("--no-verify", self.repo("ok-next-full"), env={"NPM_TOKEN": "x"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--secret id=npm_token,env=NPM_TOKEN", self.argv(self.calls("podman", "build")[0]))

    def test_private_registry_without_token_exits_1_quietly(self):
        r = self.run_bi("--no-verify", self.repo("ok-next-full"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("NPM_TOKEN", r.stderr)
        self.assertEqual(self.calls("podman"), [])

    def test_token_value_never_printed(self):
        r = self.run_bi("--no-verify", self.repo("ok-next-full"), env={"NPM_TOKEN": "s3cr3tvalue"})
        self.assertNotIn("s3cr3tvalue", r.stdout + r.stderr + "\n".join(self.lines()))

    def test_next_dotenvx_target_args_and_context(self):
        r = self.run_bi("--no-verify", self.repo("ok-next-full"), env={"NPM_TOKEN": "x"})
        b = self.argv(self.calls("podman", "build")[0])
        self.assertIn("-f " + os.path.join(ROOT, "dockerfiles", "next.Dockerfile"), b)
        self.assertIn("--target runtime-dotenvx", b)
        self.assertIn("--build-context ws=" + os.path.join(ROOT, "dockerfiles"), b)
        self.assertIn("--build-arg NODE=24", b)
        self.assertIn("--build-arg PRISMA=true", b)
        self.assertIn("--build-arg MIGRATE=true", b)
        self.assertNotIn("GO=", b)
        self.assertTrue(b.rstrip().endswith(" " + os.path.realpath(os.path.join(self.tmp, "demo-App"))))
        want = base64.b64encode(
            b"NEXT_PUBLIC_SITE_URL=https://example.test\nNEXT_PUBLIC_FLAG=1").decode()
        self.assertIn("--build-arg PUBLIC_BUILD_ENV_B64=" + want, b)
        self.assertEqual(
            base64.b64decode(want).decode(),
            "NEXT_PUBLIC_SITE_URL=https://example.test\nNEXT_PUBLIC_FLAG=1")

    def test_spa_args_have_no_target_and_empty_b64(self):
        self.run_bi("--no-verify", self.repo("ok-spa-min"))
        b = self.argv(self.calls("podman", "build")[0])
        self.assertNotIn("--target", b)
        self.assertIn("--build-arg NODE=24", b)
        self.assertIn("--build-arg PUBLIC_BUILD_ENV_B64= ", b + " ")
        self.assertNotIn("PRISMA", b)
        self.assertNotIn("MIGRATE", b)
        self.assertIn("spa.Dockerfile", b)

    def test_build_disables_selinux_labels_for_the_bind_mount(self):
        # The podman machine VM enforces SELinux, which denies the migrate stage's RUN bind mount of prisma/.
        d = self.repo("ok-next-full", name="label-migrate")
        self.run_bi("--no-verify", d, env={"NPM_TOKEN": "x"})
        self.assertIn("--security-opt label=disable", self.argv(self.calls("podman", "build")[0]))
        for run in self.calls("podman", "run"):
            self.assertNotIn("label=disable", self.argv(run), "only the build needs it")

    def test_builds_without_the_bind_mount_keep_selinux_labels(self):
        for case in ("ok-spa-min", "ok-go-subdir", "ok-custom", "ok-multiline"):
            with self.subTest(case=case):
                open(self.log, "w").close()
                d = self.repo(case, name="nolabel-" + case)
                self.run_bi("--no-verify", d, env={"NPM_TOKEN": "x"})
                self.assertNotIn("label=disable", self.argv(self.calls("podman", "build")[0]))

    def test_the_shared_dockerfile_keeps_the_bind_mount(self):
        # The fix is local only: CI's image layers for every migrate app must not change.
        with open(os.path.join(ROOT, "dockerfiles", "next.Dockerfile")) as f:
            text = f.read()
        self.assertIn("RUN --mount=type=bind,source=prisma,target=/src/prisma", text)
        self.assertNotIn("label=disable", text)

    def test_next_without_dotenvx_is_runtime_plain(self):
        d = self.repo("ok-spa-min")
        with open(os.path.join(d, ".github", "build.yml"), "w") as f:
            f.write("family: next\nnode: '24'\n")
        self.run_bi("--no-verify", d)
        self.assertIn("--target runtime-plain", self.argv(self.calls("podman", "build")[0]))

    def test_go_args(self):
        self.run_bi("--no-verify", self.repo("ok-go-subdir"))
        b = self.argv(self.calls("podman", "build")[0])
        for a in ("GO=1.27", "GO_MAIN=./cmd/usage-server", "GO_DIR=server"):
            self.assertIn("--build-arg " + a, b)
        self.assertNotIn("NODE=", b)
        self.assertNotIn("PUBLIC_BUILD_ENV_B64", b)
        self.assertNotIn("--target", b)

    def test_custom_uses_repo_dockerfile_and_only_the_public_build_env(self):
        d = self.repo("ok-custom")
        with open(os.path.join(d, ".github", "build.yml"), "a") as f:
            f.write("build-args:\n  VITE_A: '1'\n")
        r = self.run_bi("--no-verify", d)
        b = self.argv(self.calls("podman", "build")[0])
        self.assertIn("-f " + os.path.realpath(d) + "/deploy/Dockerfile", b)
        self.assertEqual(b.count("--build-arg"), 1)
        self.assertIn("--build-arg PUBLIC_BUILD_ENV_B64=" + base64.b64encode(b"VITE_A=1").decode(), b)
        self.assertNotIn("NODE=", b)
        self.assertNotIn("--target", b)
        self.assertIn("--build-context ws=", b)

    def test_tag_is_lowercased_repo_basename(self):
        self.run_bi("--no-verify", self.repo("ok-spa-min", name="Demo-APP"))
        self.assertIn("-t localhost/demo-app:dev", self.argv(self.calls("podman", "build")[0]))

    def test_tag_sanitizes_odd_dir_names(self):
        self.run_bi("--no-verify", "--no-smoke", self.repo("ok-spa-min", name="My App+v2"))
        b = self.argv(self.calls("podman", "build")[0])
        self.assertIn("-t localhost/my-app-v2:dev ", b)

    def test_unusable_dir_name_dies(self):
        r = self.run_bi("--no-verify", "--no-smoke", self.repo("ok-spa-min", name="+++"))
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.calls("podman"), [])

    def test_smoke_run_flags(self):
        r = self.run_bi("--no-verify", self.repo("ok-next-full"), env={"NPM_TOKEN": "x"})
        self.assertEqual(r.returncode, 0, r.stderr)
        run = self.argv(self.calls("podman", "run")[0])
        self.assertIn("--sysctl net.ipv4.ip_unprivileged_port_start=0", run)
        self.assertIn("-p 127.0.0.1:8080:80", run)
        self.assertIn("--path /health --port 3000", run)
        self.assertIn("-e SKIP_MIGRATIONS=1", run)  # migrate: true, and the smoke has no database
        # dotenvx: the ENTRYPOINT wrapper needs the private key, so the smoke bypasses it (as app.yml does)
        self.assertTrue(run.rstrip().endswith("--entrypoint /bin/sh localhost/demo-app:dev /app/start.sh"), run)
        self.assertIn("http://127.0.0.1:8080/healthz", self.argv(self.calls("curl")[0]))
        rm = self.calls("podman", "rm")
        self.assertEqual(len(rm), 1)
        self.assertIn("fakecontainerid123", rm[0])

    def test_smoke_keys_match_app_yml(self):
        # smoke-env, smoke-random and smoke-postgres apply locally as in app.yml: one env file, a throwaway Postgres
        # on a private network, the app container on that network; everything removed afterwards.
        envcopy = os.path.join(self.tmp, "envcopy")
        body = BODIES["podman"].replace(
            'case "$1" in',
            'case "$1" in\n  run) for a in "$@"; do case "$prev" in --env-file) cp "$a" "' + envcopy + '" ;; esac; prev="$a"; done; echo fakecontainerid123 ;;', 1)
        p = os.path.join(self.bin, "podman")
        with open(p, "w") as f:
            f.write(FAKE.format(name="podman", body=body,
                                log='printf \'%s cwd=%s |%s\\n\' "podman" "$PWD" "$*" >> "$FAKE_LOG"\n'))
        r = self.run_bi("--no-verify", self.repo("ok-smoke-keys"))
        self.assertEqual(r.returncode, 0, r.stderr)
        runs = [self.argv(c) for c in self.calls("podman", "run")]
        pg = [x for x in runs if "docker.io/library/postgres:16.15-alpine" in x]
        app = [x for x in runs if "localhost/demo-app:dev" in x]
        self.assertEqual(len(pg), 1, runs)
        self.assertIn("--name smoke-pg-", pg[0])
        self.assertIn("-e POSTGRES_USER=smoke -e POSTGRES_PASSWORD=smoke", pg[0])
        self.assertEqual(len(app), 1, runs)
        self.assertIn("--env-file", app[0])
        self.assertIn("--network smoke-net-", app[0])
        execs = " ".join(self.argv(c) for c in self.calls("podman", "exec"))
        self.assertIn("createdb -U smoke one", execs)
        self.assertIn("createdb -U smoke two_2", execs)
        with open(envcopy) as f:
            lines = f.read().splitlines()
        self.assertIn("GREETING=hello world", lines)
        self.assertIn("TRUSTED=a=b c=d $HOME \"q\" 'r' #not-a-comment", lines)
        self.assertIn("EMPTY=", lines)
        keys = {l.split("=", 1)[0]: l.split("=", 1)[1] for l in lines}
        self.assertEqual(len(base64.b64decode(keys["FIXTURE_KEY"])), 32)
        self.assertEqual(len(base64.b64decode(keys["OTHER_KEY"])), 64)
        rm = " ".join(self.argv(c) for c in self.calls("podman", "rm"))
        self.assertIn("smoke-pg-", rm)
        nets = [self.argv(c) for c in self.calls("podman", "network")]
        self.assertTrue(any(n.startswith("network create smoke-net-") for n in nets), nets)
        self.assertTrue(any(n.startswith("network rm smoke-net-") for n in nets), nets)

    def test_migrate_runs_against_the_smoke_database(self):
        # With smoke-postgres the container migrates against it (no SKIP_MIGRATIONS); without, it still skips.
        r = self.run_bi("--no-verify", self.repo("ok-next-migrate-pg"))
        self.assertEqual(r.returncode, 0, r.stderr)
        app = [self.argv(c) for c in self.calls("podman", "run") if "localhost/demo-app:dev" in self.argv(c)]
        self.assertEqual(len(app), 1)
        self.assertNotIn("SKIP_MIGRATIONS", app[0])
        self.assertIn("--network smoke-net-", app[0])

    def test_smoke_without_dotenvx_keeps_the_image_entrypoint(self):
        self.run_bi("--no-verify", self.repo("ok-spa-min"))
        run = self.argv(self.calls("podman", "run")[0])
        self.assertNotIn("--entrypoint", run)
        self.assertTrue(run.rstrip().endswith("localhost/demo-app:dev"), run)
        self.assertNotIn("SKIP_MIGRATIONS", run)
        d = self.repo("ok-spa-min", name="plain-next")
        with open(os.path.join(d, ".github", "build.yml"), "w") as f:
            f.write("family: next\nnode: '24'\n")
        self.run_bi("--no-verify", d)
        self.assertNotIn("--entrypoint", self.argv(self.calls("podman", "run")[-1]))

    def test_port_override(self):
        self.run_bi("--no-verify", self.repo("ok-spa-min"), env={"BUILD_IMAGE_PORT": "9091"})
        self.assertIn("-p 127.0.0.1:9091:80", self.argv(self.calls("podman", "run")[0]))
        self.assertIn("127.0.0.1:9091/healthz", self.argv(self.calls("curl")[0]))

    def test_skip_image_checks_builds_but_does_not_boot(self):
        r = self.run_bi("--no-verify", self.repo("ok-skip-image-checks"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls("podman", "build")), 1)
        self.assertEqual(self.calls("podman", "run"), [])
        self.assertEqual(self.calls("curl"), [])

    def test_no_smoke(self):
        r = self.run_bi("--no-verify", "--no-smoke", self.repo("ok-spa-min"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls("podman", "run"), [])
        self.assertEqual(self.calls("curl"), [])

    def test_teardown_and_logs_on_smoke_failure(self):
        r = self.run_bi("--no-verify", self.repo("ok-spa-min"), env={"FAKE_CURL_FAIL": "1"})
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(len(self.calls("podman", "logs")), 1)
        self.assertIn("container log line", r.stdout + r.stderr)
        self.assertEqual(len(self.calls("podman", "rm")), 1)

    def test_spa_and_next_need_an_ok_body(self):
        for case in ("ok-spa-min", "ok-next-full"):
            for body in ("ok", "ok\n", "okay"):
                r = self.run_bi("--no-verify", self.repo(case), env={"NPM_TOKEN": "x", "FAKE_CURL_BODY": body})
                self.assertEqual(r.returncode, 0, case + " " + repr(body) + r.stderr)
            for body, shown in (("", "First bytes: \n"), ("<!doctype html><title>x</title>", "First bytes: <!doctype html><title>x</title>"),
                                ('{"status":"ok"}', "First bytes: ?"), ("Ok", "First bytes: Ok")):
                r = self.run_bi("--no-verify", self.repo(case), env={"NPM_TOKEN": "x", "FAKE_CURL_BODY": body})
                self.assertEqual(r.returncode, 1, case + " " + repr(body))
                self.assertIn("does not start with ok", r.stderr)
                self.assertIn(shown.split("\n")[0], r.stderr)
                self.assertIn("container log line", r.stderr)

    def test_other_families_are_checked_on_status_alone(self):
        for case in ("ok-custom", "ok-go-subdir"):
            r = self.run_bi("--no-verify", self.repo(case), env={"FAKE_CURL_BODY": '{"status":"ok"}'})
            self.assertEqual(r.returncode, 0, case + r.stderr)

    def test_a_hostile_body_is_printed_inert(self):
        r = self.run_bi("--no-verify", self.repo("ok-spa-min"), env={"FAKE_CURL_BODY": "a\n::error::b\x1b[31m"})
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr.count("\n::"), 0)
        self.assertNotIn("\x1b", r.stderr)

    def test_build_failure_exits_nonzero_without_smoke(self):
        r = self.run_bi("--no-verify", self.repo("ok-spa-min"), env={"FAKE_PODMAN_BUILD_FAIL": "1"})
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.calls("podman", "run"), [])

    def test_never_localhost_never_docker(self):
        self.run_bi(self.repo("ok-next-full"), env={"NPM_TOKEN": "x"})
        for l in self.lines():
            self.assertNotIn("localhost:", l.replace("localhost/", ""))
            self.assertNotIn("http://localhost", l)
        with open(SCRIPT) as f:
            src = f.read()
        # docker.io is the registry host of the fully qualified Postgres image, not the Docker tool.
        self.assertIn("docker.io/library/postgres:16.15-alpine", src)
        self.assertNotIn("docker", src.replace("docker.io/library/", "").replace("dockerfile", "").replace("Dockerfile", "").replace("DOCKERFILE", "").lower())
        self.assertNotIn("http://localhost", src)

    def test_default_dir_is_cwd_and_symlink_works(self):
        d = self.repo("ok-spa-min")
        link = os.path.join(self.tmp, "link-bi")
        os.symlink(SCRIPT, link)
        r = self.run_bi("--no-verify", "--no-smoke", script=link, cwd=d)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("-f " + os.path.join(ROOT, "dockerfiles", "spa.Dockerfile"), self.argv(self.calls("podman", "build")[0]))

    def test_help_and_unknown_flag(self):
        r = self.run_bi("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("Usage", r.stdout)
        r = self.run_bi("--bogus")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.calls("podman"), [])


if __name__ == "__main__":
    unittest.main()
