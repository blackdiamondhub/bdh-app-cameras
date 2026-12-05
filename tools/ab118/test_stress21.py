"""Tests for the stress21 gate. They need a POSIX shell and paramiko:
    python -m unittest discover -s tools/ab118
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import stress21 as s21

GOOD = {"peak": 1, "current": 1, "samples": 100, "read_failures": 0, "load_ms": 4000, "max": 0,
        "high": 0, "oom": 0, "oom_kill": 0, "pids_events": 0, "limit": s21.MEM_LIMIT,
        "container": "abc", "instance": "abc@2026-12-05T02:00:00.123456789Z@true",
        "during_instance": "abc@2026-12-05T02:00:00.123456789Z@true", "instance_checks": 16,
        "instance_failures": 0, "instances_seen": 1, "sampler_ready": 1}
LATER = "abc@2026-12-05T03:00:00.5Z@true"


def without(d, key):
    return {k: v for k, v in d.items() if k != key}


class CgroupRule(unittest.TestCase):
    """The cgroup half of the gate fails closed on every bad or missing counter."""

    def test_good_snapshots_pass(self):
        self.assertEqual(s21.cg_errors(GOOD, dict(GOOD, peak=150 << 20)), [])

    def test_bad_or_incomplete_counters_fail(self):
        b = GOOD
        for after in (dict(b, max=2), dict(b, oom_kill=1), dict(b, peak=s21.MEM_LIMIT),
                      # events fail however low the sampled peak
                      dict(b, high=1, peak=2 << 20), dict(b, oom=1, peak=2 << 20),
                      # sparse or missing sampling is unclear, kernel peak or not
                      dict(b, samples=40, load_ms=4000), dict(b, samples=0, load_ms=0),
                      dict(b, kernel_peak=2 << 20, samples=40, load_ms=4000),
                      dict(b, kernel_peak=2 << 20, samples=0, load_ms=0),
                      dict(b, read_failures=3), without(b, "read_failures"),
                      without(b, "load_ms"), dict(b, load_ms=0), dict(b, load_ms=-5),
                      dict(b, load_ms=None),
                      without(b, "sampler_ready"), dict(b, sampler_ready=0),
                      # the fixed ceiling, whatever the live limit says
                      dict(b, peak=210_000_000, limit=250_000_000),
                      dict(b, peak=2 << 20, limit=250_000_000), dict(b, peak=210_000_000),
                      # refused threads, or unreadable
                      dict(b, pids_events=33), without(b, "pids_events"), dict(b, pids_events=None),
                      # one container, one running instance
                      dict(b, container="other"), without(b, "container"),
                      dict(b, instance=LATER, during_instance=LATER),
                      dict(b, instances_seen=2), dict(b, during_instance=LATER),
                      dict(b, instance_checks=1), dict(b, instance_failures=1),
                      without(b, "instance_checks"), without(b, "instance_failures"),
                      without(b, "during_instance"), without(b, "instance")):
            self.assertTrue(s21.cg_errors(b, after), after)

    def test_counter_resets_and_restarts_are_named(self):
        errs = s21.cg_errors(dict(GOOD, pids_events=7), dict(GOOD, pids_events=0))
        self.assertTrue(any("went down" in e for e in errs), errs)
        errs = s21.cg_errors(GOOD, dict(GOOD, container="abd"))
        self.assertTrue(any("container changed" in e for e in errs), errs)
        errs = s21.cg_errors(GOOD, dict(GOOD, instance=LATER, during_instance=LATER))
        self.assertTrue(any("restarted or replaced" in e for e in errs), errs)
        stopped = dict(GOOD, instance="abc@2026-12-05T02:00:00.123456789Z@false",
                       during_instance="abc@2026-12-05T02:00:00.123456789Z@false")
        self.assertTrue(any("not running" in e for e in s21.cg_errors(stopped, stopped)))

    def test_every_identity_field_must_be_well_formed(self):
        for bad in ("abc@@true", "abc@2026-12-05T02:00:00.123456789Z@", "@2026-12-05T02:00:00.123456789Z@true",
                    "abc@T1@true", "abc@2026-12-05T02:00:00.123456789Z@yes",
                    "abd@2026-12-05T02:00:00.123456789Z@true", "abc@0001-01-01T00:00:00Z@true",
                    "abc@2026-12-05T02:00:00.123456789Z@true@x", "ABC@2026-12-05T02:00:00.123456789Z@true",
                    "abc@2026-12-05 02:00:00Z@true"):
            snap = dict(GOOD, instance=bad, during_instance=bad)
            self.assertTrue(any("unreadable" in e for e in s21.instance_errors(snap, snap)), bad)
            self.assertTrue(s21.cg_errors(snap, snap), bad)
        self.assertEqual(s21.instance_errors(GOOD, GOOD), [])


class RequestRule(unittest.TestCase):
    """The request half: the real mix, every page and pop-up 200, never a 500."""

    def res(self, **over):
        roster = ["c1", "c2", "c3"]
        n, w = len(roster), len(s21.STRESS21_WIDTHS)
        results = {"page": [200] * s21.STRESS21_PAGES, "popup": [200] * (s21.STRESS21_POPUPS_EACH * n),
                   "live": [200] * (w * n - 2) + [204, 503],
                   "history": [200] * (s21.STRESS21_HISTORY - 1) + [503]}
        results.update(over)
        return {"roster": roster, "results": results}

    def test_good_load_passes(self):
        self.assertEqual(s21.stress21_ok(GOOD, dict(GOOD, peak=150 << 20), self.res()), [])

    def test_any_500_or_error_fails(self):
        n = s21.STRESS21_POPUPS_EACH * 3
        w = len(s21.STRESS21_WIDTHS) * 3
        for over in ({"popup": [200] * (n - 1) + [500]}, {"popup": [200] * (n - 1) + [404]},
                     {"page": [200] * (s21.STRESS21_PAGES - 1) + [503]},
                     {"live": [200] * (w - 1) + [500]},
                     {"history": [200] * (s21.STRESS21_HISTORY - 1) + ["error: timed out"]}):
            self.assertTrue(s21.stress21_ok(GOOD, GOOD, self.res(**over)), over)

    def test_missing_jobs_or_roster_fail(self):
        self.assertTrue(s21.stress21_ok(GOOD, GOOD, self.res(page=[200])))
        self.assertTrue(s21.stress21_ok(GOOD, GOOD, {"error": "no roster", "roster": []}))
        w = len(s21.STRESS21_WIDTHS) * 3
        self.assertTrue(s21.stress21_ok(GOOD, GOOD, self.res(live=[503] * w)))  # nothing served

    def test_cgroup_gate_applies(self):
        for after in (dict(GOOD, pids_events=1), dict(GOOD, oom_kill=1), dict(GOOD, peak=s21.MEM_LIMIT),
                      dict(GOOD, sampler_ready=0), dict(GOOD, container="abd"), dict(GOOD, read_failures=1)):
            self.assertTrue(s21.stress21_ok(GOOD, after, self.res()), after)

    def test_load_script_formats_and_follows_the_mix(self):
        code = s21.stress21_py()
        compile(code, "stress21.py", "exec")
        self.assertIn("?w=%d\" % w", code)
        for slot in ("@PAGES@", "@POPUPS@", "@WIDTHS@", "@HISTORY@"):
            self.assertNotIn(slot, code)
        self.assertNotIn("trial", code)
        self.assertNotIn("live=blur", code)
        keep = (s21.STRESS21_PAGES, s21.STRESS21_POPUPS_EACH, s21.STRESS21_HISTORY, s21.STRESS21_WIDTHS)
        self.addCleanup(s21.set_mix, "%d,%d,%d,%s" % (*keep[:3], "/".join(map(str, keep[3]))))
        s21.set_mix("3,1,7,160/640")
        code = s21.stress21_py()
        self.assertIn('("page", page) for _ in range(3)', code)
        self.assertIn("for w in (160, 640)", code)
        self.assertIn("for i in range(7)", code)
        res = {"roster": ["c1"], "results": {"page": [200] * 3, "popup": [200], "live": [200, 200],
                                             "history": [200] * 7}}
        self.assertEqual(s21.stress21_ok(GOOD, GOOD, res), [])

    def test_generator_runs_outside_the_app(self):
        """Its threads must not count against the app's pid cgroup."""
        self.assertIn("--network \"container:$app\"", s21.GEN21_SH)
        self.assertNotIn("docker exec", s21.GEN21_SH)
        self.assertIn("timeout=30", s21.STRESS21_TEMPLATE)
        self.assertIn("gate.abort()", s21.STRESS21_TEMPLATE)
        bad = self.res()
        bad["results"]["generator"] = ["error: can't start new thread"]
        self.assertTrue(s21.stress21_ok(GOOD, GOOD, bad))


@unittest.skipUnless(shutil.which("sh"), "needs a POSIX shell")
class CgroupProbe(unittest.TestCase):
    """The probe through the exact command line Hub.sudo
    runs (sh -c "..."), minus sudo itself, against a fake cgroup tree."""

    def setUp(self):
        d = self.d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "bin"))
        docker = os.path.join(d, "bin", "docker")
        # inspect: the id, or the instance (id@StartedAt@Running) from a file.
        self.inst = os.path.join(d, "instance")
        self.set_instance("abc123@2026-12-05T02:00:00.123456789Z@true")
        # With {d}/hold, an instance check stalls (a slow docker) until the
        # memory sampler has written its interval, or 1 s after the load.
        self.hold = os.path.join(d, "hold")
        open(docker, "w").write(
            '#!/bin/sh\nif [ "$1" = inspect ]; then case "$*" in *StartedAt*) '
            f'if [ -e "{self.hold}" ]; then s=$CG118_SAMPLES; n=0; '
            'while [ ! -e "$s.ms" ] && [ $n -lt 100 ]; do [ -e "$s.stop" ] && n=$((n+1)); sleep 0.01; done; fi; '
            f'cat "{self.inst}" ;; *) echo abc123 ;; esac; else shift; "$@"; fi\n')
        os.chmod(docker, 0o755)
        self.scope = os.path.join(d, "cg", "docker-abc123.scope")
        os.makedirs(self.scope)
        # As on homehub.mi (kernel 5.15): no memory.peak.
        for name, text in (("memory.current", "1000\n"), ("memory.max", "201326592\n"),
                           ("memory.events", "low 0\nhigh 0\nmax 3\noom 0\noom_kill 1\n"),
                           ("pids.current", "41\n"), ("pids.events", "max 33\n")):
            self.write(name, text)
        self.script = os.path.join(d, "cg118.sh")
        open(self.script, "w").write(s21.CG_SH)
        self.env = dict(os.environ, CG118_SAMPLES=os.path.join(d, "samples"),
                        PATH=os.path.join(d, "bin") + os.pathsep + os.environ["PATH"])

    def set_instance(self, text):
        with open(self.inst + ".tmp", "w") as f:
            f.write(text + "\n")
        os.replace(self.inst + ".tmp", self.inst)

    def write(self, name, text):
        with open(os.path.join(self.scope, name), "w") as f:
            f.write(text)

    def sh(self, cmd):
        line = s21.sudo_line(cmd.replace("/tmp/cg118.sh", self.script)
                               .replace(s21.CG_ROOT, os.path.join(self.d, "cg")))
        prefix = "sudo -S -p '' "
        self.assertTrue(line.startswith(prefix))
        return subprocess.run(line[len(prefix):], shell=True, executable=shutil.which("sh"),
                              capture_output=True, text=True, env=self.env).stdout

    def snap(self):
        return s21.parse_cgroup(self.sh(s21.CG_CMD + " " + os.path.join(self.d, "cg")))

    def test_the_probe_reads_counters_through_the_real_command_boundary(self):
        got = self.snap()
        self.assertNotIn("kernel_peak", got)
        self.assertEqual((got["peak"], got["limit"], got["max"], got["oom_kill"]), (1000, 201326592, 3, 1))
        # pids.events "max" isn't mistaken for memory.events "max".
        self.assertEqual((got["pids_events"], got["pids_current"]), (33, 41))
        self.assertEqual(got["container"], "abc123")
        self.assertEqual(got["instance"], "abc123@2026-12-05T02:00:00.123456789Z@true")
        # Nothing in the hub-side command is left for the outer shell to expand.
        self.assertNotIn("$", s21.CG_CMD + s21.CG_LOAD)
        with self.assertRaises(s21.Abort):
            s21.parse_cgroup("peak\nlimit 5\n")

    def test_the_load_samples_a_spike_that_is_gone_by_the_end(self):
        cur = os.path.join(self.scope, "memory.current")
        load = (f"sh -c 'sleep 0.3; echo 150000000 > {cur}; sleep 0.3; "
                f"echo 2000 > {cur}; sleep 0.3; echo LOAD-OUT'")
        out = self.sh(s21.CG_LOAD + load)
        self.assertEqual(out.strip().splitlines()[-1], "LOAD-OUT")
        got = self.snap()
        self.assertEqual(got["current"], 2000)
        self.assertEqual(got["sampled"], 150000000)
        self.assertEqual(got["peak"], 150000000)
        self.assertEqual(got["read_failures"], 0)
        self.assertLessEqual(got["load_ms"] / (got["samples"] - 1), s21.SAMPLE_MS)

    def test_a_kernel_peak_wins_when_it_is_higher(self):
        self.write("memory.peak", "180000000\n")
        self.sh(s21.CG_LOAD + "true")
        got = self.snap()
        self.assertEqual((got["kernel_peak"], got["peak"]), (180000000, 180000000))

    def test_an_unreadable_current_is_unclear(self):
        os.remove(os.path.join(self.scope, "memory.current"))
        with self.assertRaises(s21.Abort):
            self.snap()

    def test_an_intermittent_read_failure_with_a_good_final_read_fails(self):
        cur = os.path.join(self.scope, "memory.current")
        load = f"sh -c 'sleep 0.2; mv {cur} {cur}.x; sleep 0.2; mv {cur}.x {cur}; sleep 0.2'"
        self.sh(s21.CG_LOAD + load)
        got = self.snap()
        self.assertGreater(got["read_failures"], 0)
        self.assertEqual(got["current"], 1000)
        errs = s21.cg_errors(dict(got, max=3), dict(got, max=3, limit=s21.MEM_LIMIT))
        self.assertTrue([e for e in errs if "read failed" in e], errs)

    def test_an_unterminated_value_is_a_failed_read(self):
        """`read` fails on a value with no newline
        even though $v holds digits; that is a failed read, not a sample."""
        self.write("memory.current", "1000")
        self.sh(s21.CG_LOAD + "sleep 0.3")
        self.write("memory.current", "1000\n")
        got = self.snap()
        self.assertNotIn("sampled", got)
        self.assertEqual(got["samples"], 0)
        self.assertGreater(got["read_failures"], 0)
        self.assertTrue(s21.cg_errors(got, got))

    def test_pid_refusals_during_the_load_fail_and_a_missing_file_is_unclear(self):
        before = self.snap()
        self.write("pids.events", "max 40\n")
        after = dict(self.snap(), samples=100, load_ms=4000, read_failures=0)
        errs = s21.cg_errors(before, after)
        self.assertEqual([e for e in errs if "pids" in e], ["pids.events max +7 (the app was refused threads)"])
        os.remove(os.path.join(self.scope, "pids.events"))
        with self.assertRaises(s21.Abort):
            self.snap()

    def test_a_restart_that_keeps_the_id_fails_the_gate(self):
        # A restart keeps the container id; it's caught during the load,
        # before the after snapshot.
        before = self.snap()
        load = (f"sh -c 'sleep 0.6; echo abc123@2026-12-05T02:00:00.123456789Z@false > {self.inst}; sleep 0.6; "
                f"echo abc123@2026-12-05T03:00:00.5Z@true > {self.inst}; sleep 0.6'")
        self.sh(s21.CG_LOAD + load)
        after = self.snap()
        self.assertEqual(after["container"], before["container"])
        self.assertGreaterEqual(after["instances_seen"], 2)
        errs = s21.instance_errors(before, after)
        self.assertTrue(any("restarted or replaced" in e for e in errs), errs)
        self.assertTrue(s21.cg_errors(before, after))
        # ... and one that's back to the same StartedAt by the end (stopped
        # and started in place) is still seen during the load.
        self.set_instance("abc123@2026-12-05T02:00:00.123456789Z@true")
        before = self.snap()
        load = (f"sh -c 'sleep 0.6; echo abc123@2026-12-05T02:00:00.123456789Z@false > {self.inst}; sleep 0.6; "
                f"echo abc123@2026-12-05T02:00:00.123456789Z@true > {self.inst}; sleep 0.6'")
        self.sh(s21.CG_LOAD + load)
        after = self.snap()
        self.assertEqual(after["instance"], before["instance"])
        errs = s21.instance_errors(before, after)
        self.assertTrue(any("during the load" in e for e in errs), errs)
        # An undisturbed load passes this check.
        before = self.snap()
        self.sh(s21.CG_LOAD + "sleep 0.8")
        after = self.snap()
        self.assertEqual(s21.instance_errors(before, after), [])
        self.assertEqual((after["instances_seen"], after["instance_failures"]), (1, 0))
        self.assertGreaterEqual(after["instance_checks"], 2)
        # docker can't say: unclear, not a pass.
        before = self.snap()
        os.remove(self.inst)
        self.sh(s21.CG_LOAD + "sleep 0.6")
        self.set_instance("abc123@2026-12-05T02:00:00.123456789Z@true")
        after = self.snap()
        self.assertTrue(s21.instance_errors(before, after))

    def test_cadence_is_the_samplers_own_interval(self):
        # (slow) docker inspect when the load ends; waiting for it isn't
        # memory sampling, and mustn't count in the sampler's average gap.
        self.snap()
        open(self.hold, "w").close()
        self.addCleanup(lambda: os.path.exists(self.hold) and os.remove(self.hold))
        self.sh(s21.CG_LOAD + "sleep 0.3")
        got = self.snap()
        gap = got["load_ms"] / (got["samples"] - 1)
        self.assertLess(got["load_ms"], 800, got)
        self.assertLessEqual(gap, s21.SAMPLE_MS, got)

    def _slow_sampler_start(self, until):
        """A sampler that starts late: its first `date` (the start of its
        interval, before its first read) stalls until the file ``until``
        exists, or 2 s at most."""
        real = shutil.which("date")
        fake = os.path.join(self.d, "bin", "date")
        s = self.env["CG118_SAMPLES"]
        open(fake, "w").write(
            '#!/bin/sh\n'
            f'if [ ! -e "{s}.dated" ]; then : > "{s}.dated"; n=0; '
            f'while [ ! -e "{until}" ] && [ $n -lt 200 ]; do n=$((n+1)); sleep 0.01; done; fi\n'
            f'exec {real} "$@"\n')
        os.chmod(fake, 0o755)
        self.addCleanup(os.remove, fake)

    def test_the_load_starts_after_the_samplers_first_read(self):
        # load, gone before a late sampler's first read, passed the gate.
        # The spike lasts until it is sampled (or 0.5 s), and the sampler's
        # start waits for the load to finish (or 2 s).
        cur = os.path.join(self.scope, "memory.current")
        s, done = self.env["CG118_SAMPLES"], os.path.join(self.d, "load-done")
        self._slow_sampler_start(done)
        # A script file: Hub.sudo's sh -c "..." would expand $n too early.
        load = os.path.join(self.d, "spike.sh")
        open(load, "w").write(
            f'echo 210000000 > {cur}; n=0\n'
            f'while ! grep -qx 210000000 {s} 2>/dev/null && [ $n -lt 50 ]; do n=$((n+1)); sleep 0.01; done\n'
            f'echo 2000 > {cur}; : > {done}\n')
        before = self.snap()
        self.sh(s21.CG_LOAD + "sh " + load)
        after = self.snap()
        self.assertEqual(after["current"], 2000)
        self.assertEqual(after.get("sampled"), 210000000, "the spike at the start of the load wasn't sampled")
        self.assertEqual(after.get("sampler_ready"), 1)
        errs = s21.cg_errors(dict(before, max=3), dict(after, max=3, limit=s21.MEM_LIMIT))
        self.assertTrue([e for e in errs if "ceiling" in e], errs)

    def test_a_sampler_that_never_reads_runs_no_load(self):
        cur = os.path.join(self.scope, "memory.current")
        ran = os.path.join(self.d, "ran")
        os.rename(cur, cur + ".x")
        self.env["CG118_READY_WAIT"] = "10"
        out = self.sh(s21.CG_LOAD + "touch " + ran)
        os.rename(cur + ".x", cur)
        self.assertIn("CG118 SAMPLER NOT READY", out)
        self.assertFalse(os.path.exists(ran), "the load ran without a memory sample")
        got = self.snap()
        self.assertNotIn("sampler_ready", got)
        self.assertTrue([e for e in s21.cg_errors(got, got) if "before the load" in e])

    def test_missing_event_counters_are_unclear(self):
        base = "current 1\nlimit 201326592\ncontainer abc\ninstance abc@2026-12-05T02:00:00.123456789Z@true\nmax 0\nhigh 0\noom 0\noom_kill 0\npids_events 0\n"
        s21.parse_cgroup(base)
        for k in ("max", "high", "oom", "oom_kill", "pids_events", "container", "instance"):
            with self.assertRaises(s21.Abort, msg=k):
                s21.parse_cgroup("".join(l + "\n" for l in base.splitlines() if l.split()[0] != k))
        self.write("memory.events", "low 0\nmax 0\noom_kill 0\n")
        with self.assertRaises(s21.Abort):
            self.snap()


SNAP = ("current 10\nsampled 12\nsampler_ready 1\nsamples 80\nread_failures 0\nload_ms 3000\n"
        "limit 201326592\ncontainer abc123\ninstance abc123@2026-12-05T02:00:00.123456789Z@true\n"
        "during_instance abc123@2026-12-05T02:00:00.123456789Z@true\ninstance_checks 12\n"
        "instance_failures 0\ninstances_seen 1\nmax 0\nhigh 0\noom 0\noom_kill 0\npids_events 0\n")


class FakeHub:
    def __init__(self, version, restart="RESTART 302 ['Restarted.']\n"):
        self.v, self.restart, self.cmds, self.files = version, restart, [], {}

    def version(self):
        return self.v

    def put_host(self, name, text):
        self.files[name] = text

    def sudo(self, cmd, stdin="", timeout=90):
        self.cmds.append((cmd, stdin))
        if "manage.py shell" in cmd:
            return self.restart, ""
        if cmd == s21.CG_CMD:
            return SNAP, ""
        if cmd.startswith(s21.CG_LOAD):
            res = {"roster": ["c1"], "results": {
                "page": [200] * s21.STRESS21_PAGES, "popup": [200] * s21.STRESS21_POPUPS_EACH,
                "live": [200] * len(s21.STRESS21_WIDTHS), "history": [200] * s21.STRESS21_HISTORY}, "secs": 1}
            return json.dumps(res) + "\n", ""
        return "", ""


class Run(unittest.TestCase):
    """stress21(): pinned to a pushed commit and the checkout's version, the
    restart through Settings -> Apps (the supervisor), one evidence line."""

    def go(self, hub):
        d = tempfile.mkdtemp()
        out = os.path.join(d, "s.jsonl")
        with mock.patch.object(s21, "Hub", lambda: hub), mock.patch.object(s21, "STRESS21", out), \
                mock.patch.object(s21, "tool_commit", lambda: "f" * 40), \
                mock.patch.object(s21, "repo_version", lambda: "9.9.9b1"), \
                mock.patch.object(s21.time, "sleep", lambda s: None), mock.patch("builtins.print"):
            data = s21.stress21()
        return data, out

    def test_a_good_run_restarts_through_settings_and_records_one_line(self):
        hub = FakeHub("9.9.9b1")
        data, out = self.go(hub)
        self.assertEqual(data["verdict"], "pass", data["errors"])
        cmds = [c for c, _ in hub.cmds]
        self.assertFalse([c for c in cmds if "docker restart" in c])
        shell = [i for c, i in hub.cmds if "manage.py shell" in c]
        self.assertEqual(len(shell), 1)
        self.assertIn("hub_settings_app_restart", shell[0])
        self.assertIn('args=["cameras"]', shell[0])
        load = [c for c in cmds if c.startswith(s21.CG_LOAD)][0]
        self.assertTrue(load.endswith(f"{s21.APP} {s21.SITE}"))
        self.assertEqual(hub.files["stress21.py"], s21.stress21_py())
        with open(out) as f:
            rows = [json.loads(l) for l in f]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["tool_commit"], rows[0]["version"]), ("f" * 40, "9.9.9b1"))

    def test_the_wrong_app_version_aborts_before_touching_anything(self):
        hub = FakeHub("2.8.0b20")
        with self.assertRaisesRegex(s21.Abort, "not this checkout"):
            self.go(hub)
        self.assertEqual(hub.cmds, [])

    def test_a_failed_restart_aborts(self):
        for reply in ("RESTART 302 ['Restart failed: boom']\n", "RESTART 403 []\n", "Traceback\n"):
            with self.assertRaises(s21.Abort):
                s21.restart_app(FakeHub("x", restart=reply))

    def test_repo_version_is_pyproject(self):
        import tomllib
        with open(os.path.join(s21.REPO, "pyproject.toml"), "rb") as f:
            self.assertEqual(s21.repo_version(), tomllib.load(f)["project"]["version"])


class ToolCommit(unittest.TestCase):
    """A run is pinned to a clean commit pushed to origin."""

    def git(self, cwd, *args):
        subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True)

    def setUp(self):
        root = tempfile.mkdtemp()
        self.origin, self.work = os.path.join(root, "o.git"), os.path.join(root, "w")
        subprocess.run(["git", "init", "-q", "--bare", self.origin], check=True)
        subprocess.run(["git", "clone", "-q", self.origin, self.work], check=True, capture_output=True)
        for k, v in (("user.email", "t@t"), ("user.name", "t")):
            self.git(self.work, "config", k, v)
        self.src = os.path.join(self.work, "tools", "ab118")
        os.makedirs(self.src)
        open(os.path.join(self.src, "stress21.py"), "w").write("x = 1\n")
        self.git(self.work, "add", "-A")
        self.git(self.work, "commit", "-q", "-m", "h")
        self.git(self.work, "checkout", "-q", "-b", "tool")
        p = mock.patch.object(s21, "SRC", self.src)
        p.start()
        self.addCleanup(p.stop)

    def test_local_only_commit_aborts(self):
        with self.assertRaisesRegex(s21.Abort, "fetch|not pushed"):
            s21.tool_commit()

    def test_pushed_clean_commit_is_pinned_and_edits_abort(self):
        self.git(self.work, "push", "-q", "origin", "tool")
        sha = subprocess.run(["git", "-C", self.work, "rev-parse", "HEAD"],
                             capture_output=True, text=True).stdout.strip()
        self.assertEqual(s21.tool_commit(), sha)
        open(os.path.join(self.src, "stress21.py"), "w").write("x = 2\n")
        with self.assertRaisesRegex(s21.Abort, "uncommitted"):
            s21.tool_commit()
        self.git(self.work, "commit", "-q", "-am", "local edit")
        with self.assertRaisesRegex(s21.Abort, "not pushed"):
            s21.tool_commit()


if __name__ == "__main__":
    unittest.main()
