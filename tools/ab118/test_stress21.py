"""Tests for the stress21 gate. They need a POSIX shell and paramiko:
    python -m unittest discover -s tools/ab118
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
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


PINNED = ["c1", "c2", "c3"]


class RequestRule(unittest.TestCase):
    """The request half: the real mix, every page and pop-up 200, never a 500."""

    def res(self, **over):
        roster = list(PINNED)
        n, w = len(roster), len(s21.STRESS21_WIDTHS)
        results = {"page": [200] * s21.STRESS21_PAGES, "popup": [200] * (s21.STRESS21_POPUPS_EACH * n),
                   "live": [200] * (w * n - 2) + [204, 503],
                   "history": [200] * (s21.STRESS21_HISTORY - 1) + [503]}
        results.update(over)
        return {"roster": roster, "results": results}

    def test_good_load_passes(self):
        self.assertEqual(s21.stress21_ok(GOOD, dict(GOOD, peak=150 << 20), self.res(), PINNED), [])

    def test_any_500_or_error_fails(self):
        n = s21.STRESS21_POPUPS_EACH * 3
        w = len(s21.STRESS21_WIDTHS) * 3
        for over in ({"popup": [200] * (n - 1) + [500]}, {"popup": [200] * (n - 1) + [404]},
                     {"page": [200] * (s21.STRESS21_PAGES - 1) + [503]},
                     {"live": [200] * (w - 1) + [500]},
                     {"history": [200] * (s21.STRESS21_HISTORY - 1) + ["error: timed out"]}):
            self.assertTrue(s21.stress21_ok(GOOD, GOOD, self.res(**over), PINNED), over)

    def test_missing_jobs_or_roster_fail(self):
        self.assertTrue(s21.stress21_ok(GOOD, GOOD, self.res(page=[200]), PINNED))
        self.assertTrue(s21.stress21_ok(GOOD, GOOD, {"error": "no roster", "roster": []}, PINNED))
        w = len(s21.STRESS21_WIDTHS) * 3
        self.assertTrue(s21.stress21_ok(GOOD, GOOD, self.res(live=[503] * w), PINNED))  # nothing served

    def test_a_burst_on_another_camera_list_fails(self):
        """The burst must use the list pinned before the restart."""
        self.assertTrue(s21.stress21_ok(GOOD, GOOD, self.res(), ["c1", "c2", "c4"]))

    def test_cgroup_gate_applies(self):
        for after in (dict(GOOD, pids_events=1), dict(GOOD, oom_kill=1), dict(GOOD, peak=s21.MEM_LIMIT),
                      dict(GOOD, sampler_ready=0), dict(GOOD, container="abd"), dict(GOOD, read_failures=1)):
            self.assertTrue(s21.stress21_ok(GOOD, after, self.res(), PINNED), after)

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
        self.assertEqual(s21.stress21_ok(GOOD, GOOD, res, ["c1"]), [])

    def test_generator_runs_outside_the_app(self):
        """Its threads must not count against the app's pid cgroup."""
        self.assertIn("--network \"container:$app\"", s21.GEN21_SH)
        self.assertNotIn("docker exec", s21.GEN21_SH)
        self.assertIn("timeout=30", s21.STRESS21_TEMPLATE)
        self.assertIn('--name "$name"', s21.GEN21_SH)
        self.assertIn("gate.abort()", s21.STRESS21_TEMPLATE)
        bad = self.res()
        bad["results"]["generator"] = ["error: can't start new thread"]
        self.assertTrue(s21.stress21_ok(GOOD, GOOD, bad, PINNED))


def start_time(pid):
    with open(f"/proc/{pid}/stat") as f:
        return f.read().rsplit(")", 1)[1].split()[19]


@unittest.skipUnless(shutil.which("sh"), "needs a POSIX shell")
class CgroupProbe(unittest.TestCase):
    """The probe through the exact command line Hub.sudo
    runs (sh -c "..."), minus sudo itself, against a fake cgroup tree."""

    def setUp(self):
        self.top = tempfile.mkdtemp()  # holds the fake docker's state; self.d is the run dir
        d = self.d = os.path.join(self.top, "run")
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
            f'cat "{self.inst}" ;; *) echo abc123 ;; esac; '
            # "created": a container the (fake) daemon made, which rm removes;
            # "psout": one rm can't remove
            f'elif [ "$1" = ps ]; then [ -e "{self.top}/psfail" ] && exit 1; '
            f'cat "{self.top}/psout" "{self.top}/created" 2>/dev/null; '
            # a launcher still running can still create the container
            f'[ -s "{self.top}/launcher" ] && kill -s 0 -- -$(cat "{self.top}/launcher") 2>/dev/null && echo 0123abcd; exit 0; '
            f'elif [ "$1" = rm ]; then : > "{self.top}/rm_called"; rm -f "{self.top}/created"; exit 0; '
            # run: the daemon accepts the create and finishes it 0.5 s later on
            # its own, whatever happens to the CLI, which waits for the container
            f'elif [ "$1" = run ]; then : > "{self.top}/run_called"; '
            f'[ -e "{self.top}/latecreate" ] && setsid -f sh -c \'sleep 0.5; echo cafe > "{self.top}/created"\'; '
            'exec sleep 30; '
            'else shift; "$@"; fi\n')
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
        open(os.path.join(d, "own.sh"), "w").write(s21.OWN_SH)
        open(os.path.join(d, "gen21.sh"), "w").write(s21.GEN21_SH)
        self.run = s21.Run()
        self.run.dir = d
        self.env = dict(os.environ, CG118_SAMPLES=os.path.join(d, "samples"), AB118_SETTLE="3",
                        PATH=os.path.join(d, "bin") + os.pathsep + os.environ["PATH"])

    def set_instance(self, text):
        with open(self.inst + ".tmp", "w") as f:
            f.write(text + "\n")
        os.replace(self.inst + ".tmp", self.inst)

    def write(self, name, text):
        with open(os.path.join(self.scope, name), "w") as f:
            f.write(text)

    def sh(self, cmd):
        line = s21.sudo_line(cmd.replace(s21.CG_ROOT, os.path.join(self.d, "cg")))
        prefix = "sudo -S -p '' "
        self.assertTrue(line.startswith(prefix))
        return subprocess.run(line[len(prefix):], shell=True, executable=shutil.which("sh"),
                              capture_output=True, text=True, env=self.env).stdout

    def snap(self):
        return s21.parse_cgroup(self.sh(self.run.cg_cmd() + " " + os.path.join(self.d, "cg")))

    def test_the_probe_reads_counters_through_the_real_command_boundary(self):
        got = self.snap()
        self.assertNotIn("kernel_peak", got)
        self.assertEqual((got["peak"], got["limit"], got["max"], got["oom_kill"]), (1000, 201326592, 3, 1))
        # pids.events "max" isn't mistaken for memory.events "max".
        self.assertEqual((got["pids_events"], got["pids_current"]), (33, 41))
        self.assertEqual(got["container"], "abc123")
        self.assertEqual(got["instance"], "abc123@2026-12-05T02:00:00.123456789Z@true")
        # Nothing in the hub-side command is left for the outer shell to expand.
        run = s21.Run()
        self.assertNotIn("$", run.cg_cmd() + run.owned(run.cg_load() + run.gen_cmd("burst"))
                         + run.owned(run.gen_cmd("discover")))
        with self.assertRaises(s21.Abort):
            s21.parse_cgroup("peak\nlimit 5\n")

    def test_the_load_samples_a_spike_that_is_gone_by_the_end(self):
        cur = os.path.join(self.scope, "memory.current")
        load = (f"sh -c 'sleep 0.3; echo 150000000 > {cur}; sleep 0.3; "
                f"echo 2000 > {cur}; sleep 0.3; echo LOAD-OUT'")
        out = self.sh(self.run.cg_load() + load)
        self.assertEqual(out.strip().splitlines()[-1], "LOAD-OUT")
        got = self.snap()
        self.assertEqual(got["current"], 2000)
        self.assertEqual(got["sampled"], 150000000)
        self.assertEqual(got["peak"], 150000000)
        self.assertEqual(got["read_failures"], 0)
        self.assertLessEqual(got["load_ms"] / (got["samples"] - 1), s21.SAMPLE_MS)

    def test_a_kernel_peak_wins_when_it_is_higher(self):
        self.write("memory.peak", "180000000\n")
        self.sh(self.run.cg_load() + "true")
        got = self.snap()
        self.assertEqual((got["kernel_peak"], got["peak"]), (180000000, 180000000))

    def test_an_unreadable_current_is_unclear(self):
        os.remove(os.path.join(self.scope, "memory.current"))
        with self.assertRaises(s21.Abort):
            self.snap()

    def test_an_intermittent_read_failure_with_a_good_final_read_fails(self):
        cur = os.path.join(self.scope, "memory.current")
        load = f"sh -c 'sleep 0.2; mv {cur} {cur}.x; sleep 0.2; mv {cur}.x {cur}; sleep 0.2'"
        self.sh(self.run.cg_load() + load)
        got = self.snap()
        self.assertGreater(got["read_failures"], 0)
        self.assertEqual(got["current"], 1000)
        errs = s21.cg_errors(dict(got, max=3), dict(got, max=3, limit=s21.MEM_LIMIT))
        self.assertTrue([e for e in errs if "read failed" in e], errs)

    def test_an_unterminated_value_is_a_failed_read(self):
        """`read` fails on a value with no newline
        even though $v holds digits; that is a failed read, not a sample."""
        self.write("memory.current", "1000")
        self.sh(self.run.cg_load() + "sleep 0.3")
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
        self.sh(self.run.cg_load() + load)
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
        self.sh(self.run.cg_load() + load)
        after = self.snap()
        self.assertEqual(after["instance"], before["instance"])
        errs = s21.instance_errors(before, after)
        self.assertTrue(any("during the load" in e for e in errs), errs)
        # An undisturbed load passes this check.
        before = self.snap()
        self.sh(self.run.cg_load() + "sleep 0.8")
        after = self.snap()
        self.assertEqual(s21.instance_errors(before, after), [])
        self.assertEqual((after["instances_seen"], after["instance_failures"]), (1, 0))
        self.assertGreaterEqual(after["instance_checks"], 2)
        # docker can't say: unclear, not a pass.
        before = self.snap()
        os.remove(self.inst)
        self.sh(self.run.cg_load() + "sleep 0.6")
        self.set_instance("abc123@2026-12-05T02:00:00.123456789Z@true")
        after = self.snap()
        self.assertTrue(s21.instance_errors(before, after))

    def test_cadence_is_the_samplers_own_interval(self):
        # (slow) docker inspect when the load ends; waiting for it isn't
        # memory sampling, and mustn't count in the sampler's average gap.
        self.snap()
        open(self.hold, "w").close()
        self.addCleanup(lambda: os.path.exists(self.hold) and os.remove(self.hold))
        self.sh(self.run.cg_load() + "sleep 0.3")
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
        self.sh(self.run.cg_load() + "sh " + load)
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
        out = self.sh(self.run.cg_load() + "touch " + ran)
        os.rename(cur + ".x", cur)
        self.assertIn("CG118 SAMPLER NOT READY", out)
        self.assertFalse(os.path.exists(ran), "the load ran without a memory sample")
        got = self.snap()
        self.assertNotIn("sampler_ready", got)
        self.assertTrue([e for e in s21.cg_errors(got, got) if "before the load" in e])

    def cleanup(self):
        r = subprocess.run([shutil.which("sh"), "-s"], input=self.run.cleanup_script(), capture_output=True,
                           text=True, env=self.env, timeout=30)
        return r.stdout.strip().splitlines()[-1]

    def start(self, cmd, **env):
        """Start cmd as the hub would: owned by the run, through sh -c."""
        line = s21.sudo_line(self.run.owned(cmd).replace(s21.CG_ROOT, os.path.join(self.d, "cg")))
        proc = subprocess.Popen(line[len("sudo -S -p '' "):], shell=True, executable=shutil.which("sh"),
                                env=dict(self.env, **env), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True)
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.communicate()))
        return proc

    def groups(self):
        path = os.path.join(self.d, "groups")
        return [line.split() for line in open(path).read().splitlines()] if os.path.exists(path) else []

    def wait_for(self, check, what):
        for _ in range(500):
            if check():
                return
            time.sleep(0.01)
        self.fail(what)

    def members(self, pgid):
        out = []
        for e in os.listdir("/proc"):
            try:
                with open(f"/proc/{e}/stat") as f:
                    rest = f.read().rsplit(")", 1)[1].split()
            except (OSError, IndexError):
                continue
            if e.isdigit() and int(rest[2]) == pgid and rest[0] != "Z":
                out.append(int(e))
        return out

    def test_cleanup_stops_the_whole_load_before_removing_the_run(self):
        load = self.start(self.run.cg_load() + "sh -c 'sleep 30 & sleep 30 & wait'")
        self.wait_for(lambda: self.groups() and len(self.members(int(self.groups()[0][0]))) >= 6,
                      "the load never started")
        (leader, start), = self.groups()
        self.assertEqual(start, start_time(int(leader)))
        procs = self.members(int(leader))
        self.assertEqual(self.cleanup(), "CLEANUP OK")
        load.wait(timeout=10)
        self.assertEqual(self.members(int(leader)), [])
        for p in procs:
            with self.assertRaises(ProcessLookupError, msg=p):
                os.kill(p, 0)
        self.assertFalse(os.path.exists(self.d))
        self.assertTrue(os.path.exists(os.path.join(self.top, "rm_called")))

    def held(self):
        """A launcher paused after it started but before it recorded itself."""
        hold = os.path.join(self.top, "hold")
        open(hold, "w").close()
        ran = os.path.join(self.top, "ran")
        proc = self.start(f"touch {ran}", CG118_HOLD=hold)
        self.wait_for(lambda: os.path.exists(hold + ".at"), "the launcher never started")
        return proc, hold, ran

    def test_a_launcher_cleanup_raced_starts_nothing(self):
        proc, hold, ran = self.held()
        self.assertEqual(self.cleanup(), "CLEANUP OK")
        os.remove(hold)
        out, _ = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 98)
        self.assertIn("AB118 ABORTED", out)
        self.assertFalse(os.path.exists(ran))

    def test_a_launcher_cleanup_raced_starts_nothing_when_the_run_is_kept(self):
        open(os.path.join(self.top, "psfail"), "w").close()
        proc, hold, ran = self.held()
        self.assertEqual(self.cleanup(), f"CLEANUP LEFT docker-ps-failed (kept {self.d})")
        os.remove(hold)
        out, _ = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 98)
        self.assertIn("AB118 ABORTED", out)
        self.assertFalse(os.path.exists(ran))

    def test_the_generator_starts_no_container_once_cleanup_began(self):
        open(os.path.join(self.d, "abort"), "w").close()
        r = subprocess.run([shutil.which("sh"), os.path.join(self.d, "gen21.sh"), s21.APP, s21.SITE, self.d,
                            self.run.gen, "burst"], capture_output=True, text=True, env=self.env)
        self.assertEqual(r.returncode, 98)
        self.assertFalse(os.path.exists(os.path.join(self.top, "run_called")))

    def test_only_a_group_leader_may_launch(self):
        ran = os.path.join(self.top, "ran")
        r = subprocess.run([shutil.which("sh"), os.path.join(self.d, "own.sh"), self.d, "touch", ran],
                           capture_output=True, text=True, env=self.env)
        self.assertEqual(r.returncode, 98)
        self.assertFalse(os.path.exists(ran))

    def test_a_create_the_daemon_finishes_after_the_kill_is_removed(self):
        open(os.path.join(self.top, "latecreate"), "w").close()
        self.start(self.run.gen_cmd("burst"))
        self.wait_for(lambda: os.path.exists(os.path.join(self.top, "run_called")), "docker run never started")
        out = subprocess.run([shutil.which("sh"), "-s"], input=self.run.cleanup_script(), capture_output=True,
                             text=True, env=dict(self.env, AB118_SETTLE="20"), timeout=30).stdout
        time.sleep(0.7)  # past the daemon's create
        created = os.path.exists(os.path.join(self.top, "created"))
        # never OK with a container left
        self.assertFalse(created and "CLEANUP OK" in out, out)
        self.assertIn("CLEANUP OK", out)
        self.assertFalse(created)

    def sweep(self):
        return subprocess.run([shutil.which("sh"), "-s"], input=s21.SWEEP_SH, capture_output=True, text=True,
                              env=self.env, timeout=30).stdout.strip()

    def test_a_run_first_sweeps_earlier_generators(self):
        with open(os.path.join(self.top, "created"), "w") as f:
            f.write("old1\n")
        self.assertEqual(self.sweep(), "SWEPT 1")
        self.assertFalse(os.path.exists(os.path.join(self.top, "created")))
        self.assertEqual(self.sweep(), "SWEPT 0")
        self.assertIn("--label ab118=gen", s21.GEN21_SH)

    def test_a_sweep_that_cant_confirm_fails(self):
        with open(os.path.join(self.top, "psout"), "w") as f:
            f.write("stuck\n")
        self.assertTrue(self.sweep().startswith("SWEEP FAILED"))
        os.remove(os.path.join(self.top, "psout"))
        open(os.path.join(self.top, "psfail"), "w").close()
        self.assertEqual(self.sweep(), "SWEEP FAILED")

    def test_cleanup_is_not_ok_when_docker_cant_confirm_and_keeps_the_run(self):
        open(os.path.join(self.top, "psfail"), "w").close()
        self.assertEqual(self.cleanup(), f"CLEANUP LEFT docker-ps-failed (kept {self.d})")
        self.assertTrue(os.path.isdir(self.d))

    def test_cleanup_is_not_ok_while_the_generator_is_listed_and_keeps_the_run(self):
        with open(os.path.join(self.top, "psout"), "w") as f:
            f.write("0123abcd\n")
        self.assertEqual(self.cleanup(), f"CLEANUP LEFT container (kept {self.d})")
        self.assertTrue(os.path.isdir(self.d))

    def record(self, pid, start):
        with open(os.path.join(self.d, "groups"), "a") as f:
            f.write(f"{pid} {start}\n")

    def spawn(self, *argv):
        """A group leader reaped as soon as it dies, as the hub's shell reaps
        its jobs (an unreaped zombie still counts as alive)."""
        proc = subprocess.Popen(list(argv), start_new_session=True)
        reaper = threading.Thread(target=proc.wait, daemon=True)
        reaper.start()
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), reaper.join(5)))
        return proc

    def test_cleanup_stops_the_launcher_before_checking_docker(self):
        launcher = self.start("sleep 30")
        self.wait_for(self.groups, "the launcher never recorded itself")
        with open(os.path.join(self.top, "launcher"), "w") as f:
            f.write(self.groups()[0][0])
        self.assertEqual(self.cleanup(), "CLEANUP OK")
        self.assertIsNotNone(launcher.wait(timeout=5))
        self.assertFalse(os.path.exists(self.d))

    def test_cleanup_never_kills_a_reused_pid(self):
        other = self.spawn("sleep", "30")
        self.record(other.pid, int(start_time(other.pid)) + 1)  # same pid, another process
        self.assertEqual(self.cleanup(), "CLEANUP OK")
        self.assertIsNone(other.poll())

    def test_a_process_that_wont_go_keeps_the_run(self):
        """A zombie can't be killed: it stays, so the directory stays."""
        stuck = subprocess.Popen(["true"], start_new_session=True)
        self.addCleanup(stuck.wait)
        for _ in range(200):
            with open(f"/proc/{stuck.pid}/stat") as f:
                if f.read().rsplit(")", 1)[1].split()[0] == "Z":
                    break
            time.sleep(0.01)
        self.record(stuck.pid, start_time(stuck.pid))
        out = self.cleanup()
        self.assertTrue(out.startswith(f"CLEANUP LEFT pids: {stuck.pid}"), out)
        self.assertTrue(out.endswith(f"(kept {self.d})"), out)
        self.assertTrue(os.path.isdir(self.d))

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
    """Records every command and file in order. `fail` names a step whose
    reply is garbage, to abort the run there."""

    def __init__(self, version, restart="RESTART 302 ['Restarted.']\n", fail=None, roster=("c1", "c2")):
        self.v, self.restart, self.fail, self.roster = version, restart, fail, list(roster)
        self.log, self.files, self.dirs = [], {}, []
        self.cleanup_reply = "CLEANUP OK\n"

    def version(self):
        return self.v

    def mkdir(self, path):
        self.dirs.append(path)
        self.log.append(("mkdir", path))

    def put_host(self, path, text):
        self.files[path] = text
        self.log.append(("put", path))

    def step(self, cmd, stdin=""):
        if "manage.py shell" in cmd:
            return "restart"
        if cmd == "sh -s" and "CLEANUP OK" in stdin:
            return "cleanup"
        if cmd == "sh -s" and "# ab118 sweep" in stdin:
            return "sweep"
        if "cg118.sh load" in cmd:
            return "burst"
        if "cg118.sh snap" in cmd:
            return "snap"
        if "gen21.sh" in cmd and cmd.endswith(" discover"):
            return "discover"
        return "other"

    def sudo(self, cmd, stdin="", timeout=90):
        step = self.step(cmd, stdin)
        self.log.append((step, cmd, stdin))
        if step == self.fail:
            return "garbage\n", "boom"
        if step == "restart":
            return self.restart, ""
        if step == "snap":
            return SNAP, ""
        if step == "sweep":
            return "SWEPT 2\n", ""
        if step == "cleanup":
            if isinstance(self.cleanup_reply, Exception):
                raise self.cleanup_reply
            return self.cleanup_reply, ""
        if step == "discover":
            return json.dumps({"roster": self.roster, "status": 200}) + "\n", ""
        if step == "burst":
            pinned = json.loads([v for k, v in self.files.items() if k.endswith("/roster.json")][-1])
            n = len(pinned)
            res = {"roster": pinned, "results": {
                "page": [200] * s21.STRESS21_PAGES, "popup": [200] * s21.STRESS21_POPUPS_EACH * n,
                "live": [200] * len(s21.STRESS21_WIDTHS) * n, "history": [200] * s21.STRESS21_HISTORY}, "secs": 1}
            return json.dumps(res) + "\n", ""
        return "", ""

    def steps(self):
        return [e[0] for e in self.log]


class RunFlow(unittest.TestCase):
    """stress21(): pinned to a commit and its version, the camera list pinned
    before a restart through Settings -> Apps, run-scoped files, always one
    evidence row and a cleanup."""

    def go(self, hub, commit=lambda: "f" * 40, version=lambda sha: "9.9.9b1"):
        d = tempfile.mkdtemp()
        self.out = os.path.join(d, "s.jsonl")
        with mock.patch.object(s21, "Hub", lambda: hub), mock.patch.object(s21, "STRESS21", self.out), \
                mock.patch.object(s21, "tool_commit", commit), \
                mock.patch.object(s21, "commit_version", version), \
                mock.patch.object(s21.time, "sleep", lambda s: None), mock.patch("builtins.print"):
            return s21.stress21()

    def rows(self):
        with open(self.out) as f:
            return [json.loads(l) for l in f]

    def test_a_good_run_pins_the_cameras_before_the_restart(self):
        hub = FakeHub("9.9.9b1")
        data = self.go(hub)
        self.assertEqual(data["verdict"], "pass", data.get("errors"))
        steps = hub.steps()
        # discover, then restart, then the burst; nothing between the
        # restart and the burst touches the app's code.
        self.assertEqual(steps[0], "sweep")  # before anything of this run exists
        self.assertEqual(data["swept"], 2)
        self.assertLess(steps.index("discover"), steps.index("restart"))
        self.assertLess(steps.index("restart"), steps.index("burst"))
        between = steps[steps.index("restart") + 1:steps.index("burst")]
        self.assertEqual(set(between), {"snap"}, between)
        self.assertEqual(steps[-1], "cleanup")
        restart = [e for e in hub.log if e[0] == "restart"]
        self.assertEqual(len(restart), 1)
        self.assertIn("hub_settings_app_restart", restart[0][2])
        self.assertIn('args=["cameras"]', restart[0][2])
        self.assertFalse([e for e in hub.log if len(e) > 2 and "docker restart" in e[1]])
        burst = [e[1] for e in hub.log if e[0] == "burst"][0]
        self.assertTrue(burst.endswith(" burst"))
        self.assertIn(f" {s21.APP} {s21.SITE} ", burst)
        # every file lives in the run's own directory
        (d,) = hub.dirs
        self.assertRegex(d, r"^/tmp/ab118-[0-9]{14}-[0-9a-f]{6}$")
        self.assertTrue(all(f.startswith(d + "/") for f in hub.files))
        self.assertEqual(json.loads(hub.files[d + "/roster.json"]), ["c1", "c2"])
        self.assertEqual(hub.files[d + "/stress21.py"], s21.stress21_py())
        self.assertIn(d, [e for e in hub.log if e[0] == "cleanup"][0][2])
        (row,) = self.rows()
        self.assertEqual((row["tool_commit"], row["version"], row["start"], row["verdict"], row["cleanup"]),
                         ("f" * 40, "9.9.9b1", "first-after-restart", "pass", "ok"))
        self.assertEqual(row["roster"], ["c1", "c2"])

    def test_each_run_gets_its_own_directory_and_generator(self):
        a, b = s21.Run(), s21.Run()
        self.assertNotEqual(a.dir, b.dir)
        self.assertNotEqual(a.gen, b.gen)
        self.assertIn(f"d={a.dir}; g={a.gen};", a.cleanup_script())
        self.assertNotIn("@", a.cleanup_script())
        self.assertIn(a.gen, a.gen_cmd("burst"))

    def test_every_abort_writes_an_unclear_row_and_cleans_up(self):
        for fail in ("sweep", "discover", "restart", "snap", "burst"):
            hub = FakeHub("9.9.9b1", fail=fail)
            with self.assertRaises(s21.Abort, msg=fail):
                self.go(hub)
            self.assertEqual(hub.steps()[-1], "cleanup", fail)
            (row,) = self.rows()
            self.assertEqual(row["verdict"], "unclear", fail)
            self.assertTrue(row["error"], fail)
            self.assertEqual(row["cleanup"], "ok", fail)
            if fail != "burst":
                self.assertNotIn("burst", hub.steps(), fail)

    def test_an_unconfirmed_cleanup_makes_the_result_unclear(self):
        for reply in ("CLEANUP LEFT container\n", "CLEANUP LEFT docker-ps-failed\n", "", "garbage\n",
                      "CLEANUP OK\nCLEANUP LEFT dir\n", OSError("ssh dropped")):
            hub = FakeHub("9.9.9b1")
            hub.cleanup_reply = reply
            data = self.go(hub)
            self.assertEqual(data["verdict"], "unclear", reply)
            self.assertIn("cleanup", data["error"])
            (row,) = self.rows()
            self.assertEqual(row["verdict"], "unclear", reply)
            self.assertNotEqual(row["cleanup"], "ok", reply)
        with mock.patch.object(s21, "stress21", return_value={"verdict": "unclear"}):
            self.assertEqual(s21.main([]), 2)

    def test_rows_and_readme_dont_claim_a_cold_app(self):
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "README.md")) as f:
            self.assertNotIn("cold", f.read().lower())
        self.assertNotIn('"cold"', open(s21.__file__).read())

    def test_a_wrong_version_aborts_before_any_app_work(self):
        hub = FakeHub("2.8.0b20")
        with self.assertRaisesRegex(s21.Abort, "not 9.9.9b1"):
            self.go(hub)
        self.assertEqual(hub.steps(), ["cleanup"])
        self.assertEqual(self.rows()[0]["verdict"], "unclear")

    def test_an_abort_before_the_hub_still_writes_a_row(self):
        def bad():
            raise s21.Abort("not pushed")
        hub = FakeHub("9.9.9b1")
        with self.assertRaises(s21.Abort):
            self.go(hub, commit=bad)
        self.assertEqual(hub.log, [])
        (row,) = self.rows()
        self.assertEqual((row["verdict"], row["tool_commit"]), ("unclear", None))
        self.assertIn("not pushed", row["error"])

    def test_a_failed_restart_aborts(self):
        for reply in ("RESTART 302 ['Restart failed: boom']\n", "RESTART 403 []\n", "Traceback\n"):
            with self.assertRaises(s21.Abort):
                s21.restart_app(FakeHub("x", restart=reply))


class GeneratorScript(unittest.TestCase):
    """The script itself, run against a stub app: discover reads the page
    once; burst reads the pinned list, waits on /_bdh/health and sends only
    the planned requests, so its first app request is part of the burst."""

    def setUp(self):
        import http.server
        import threading
        self.d = tempfile.mkdtemp()
        stub = os.path.join(self.d, "stub")
        os.makedirs(os.path.join(stub, "bdh_sdk"))
        os.makedirs(os.path.join(stub, "django"))
        for path, text in (
                ("bdh_sdk/__init__.py", ""),
                ("bdh_sdk/runtime.py", "def setup():\n    pass\n"),
                ("bdh_sdk/identity.py", "def signed_headers(*a, **k):\n    return {}\n"),
                ("django/__init__.py", ""),
                ("django/urls.py",
                 "def reverse(name, args=()):\n"
                 "    return {'cameras': '/cameras/', 'camera_popup': '/cameras/popup/%s/',\n"
                 "            'camera_snapshot': '/cameras/snapshot/%s/'}[name] % tuple(args)\n")):
            with open(os.path.join(stub, path), "w") as f:
                f.write(text)
        self.stub = stub
        self.hits, lock = [], threading.Lock()
        hits = self.hits
        html = ('<div class="cam-card" data-camera-id="c2"></div>'
                '<div class="cam-card live" data-camera-id="c1"></div>').encode()

        class App(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_GET(self):
                with lock:
                    hits.append(self.path)
                body = html if self.path.startswith("/cameras/?") else b"ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        class Srv(http.server.ThreadingHTTPServer):
            request_queue_size = 256
        self.srv = Srv(("127.0.0.1", 0), App)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.shutdown)
        self.script = os.path.join(self.d, "stress21.py")
        with open(self.script, "w") as f:
            f.write(s21.stress21_py())

    def run_script(self, mode, roster=None):
        rpath = os.path.join(self.d, "roster.json")
        with open(rpath, "w") as f:
            json.dump(roster or [], f)
        env = dict(os.environ, PYTHONPATH=self.stub, BDH_PORT=str(self.srv.server_port), BDH_APP_TOKEN="t")
        r = subprocess.run([sys.executable, self.script, "mercer_island", mode, rpath],
                           capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_discover_reads_the_page_once(self):
        got = self.run_script("discover")
        self.assertEqual(got, {"roster": ["c1", "c2"], "status": 200})
        self.assertEqual(self.hits, ["/cameras/?site=mercer_island"])

    def test_burst_sends_only_the_planned_requests(self):
        got = self.run_script("burst", ["c1", "c2"])
        self.assertEqual(got["roster"], ["c1", "c2"])
        self.assertEqual(self.hits[0], "/_bdh/health")
        app = [h for h in self.hits if h != "/_bdh/health"]
        pages = [h for h in app if h.startswith("/cameras/?")]
        self.assertEqual(len(pages), s21.STRESS21_PAGES)
        want = s21.STRESS21_PAGES + 2 * s21.STRESS21_POPUPS_EACH + 2 * len(s21.STRESS21_WIDTHS) \
            + s21.STRESS21_HISTORY
        self.assertEqual(len(app), want)
        self.assertEqual(s21.stress21_ok(GOOD, GOOD, got, ["c1", "c2"]), [])


class Cli(unittest.TestCase):
    """Arguments are checked strictly before anything touches the hub."""

    def call(self, argv):
        keep = s21.current_mix()
        self.addCleanup(s21.set_mix, "%d,%d,%d,%s" % (keep["pages"], keep["popups_each"], keep["history"],
                                                      "/".join(map(str, keep["widths"]))))
        with mock.patch.object(s21, "Hub", side_effect=AssertionError("hub touched")), \
                mock.patch.object(s21, "stress21", return_value={"verdict": "pass"}) as run, \
                mock.patch("sys.stderr"):
            rc = s21.main(argv)
        return rc, run

    def test_bad_arguments_exit_before_the_hub(self):
        for argv in (["--bogus"], ["--mix"], ["extra"], ["--mi", "1,1,1,640"],
                     ["--mix", "1,2"], ["--mix", "0,1,1,640"], ["--mix", "1,1,1,"], ["--mix", "1,1,1,abc"],
                     ["--mix", "1,1,1,640/640"], ["--mix", "1,1,1,8"], ["--mix", "1,1,1,9000"],
                     ["--mix", "65,1,1,640"], ["--mix", "1,9,1,640"], ["--mix", "1,1,129,640"],
                     ["--mix", " 1,1,1,640"], ["--mix", "1,1,1,640/"], ["--mix", "1,-1,1,640"],
                     ["--mix", "1,1,1,159"], ["--mix", "1,1,1,1921"], ["--mix", "1,1,1,100/640"],
                     ["--mix", "1,1,1,640/4096"]):
            with self.assertRaises(SystemExit, msg=argv) as cm:
                self.call(argv)
            self.assertEqual(cm.exception.code, 2, argv)

    def test_a_good_mix_is_applied_then_the_run_starts(self):
        rc, run = self.call(["--mix", "3,1,7,160/640"])
        self.assertEqual(rc, 0)
        run.assert_called_once_with()
        self.assertEqual(s21.current_mix(), {"pages": 3, "popups_each": 1, "history": 7, "widths": [160, 640]})
        rc, run = self.call([])
        self.assertEqual(rc, 0)
        rc, run = self.call(["--mix", "1,1,1,160/1920"])
        self.assertEqual(s21.current_mix()["widths"], [160, 1920])


class ToolCommit(unittest.TestCase):
    """A run is pinned to a clean commit reachable from origin as it is now,
    and to the version in that commit's pyproject.toml."""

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
        self.write("tools/ab118/stress21.py", "x = 1\n")
        self.write("pyproject.toml", '[project]\nname = "x"\nversion = "1.0.0b1"\n')
        self.git(self.work, "add", "-A")
        self.git(self.work, "commit", "-q", "-m", "h")
        self.git(self.work, "checkout", "-q", "-b", "tool")
        p = mock.patch.object(s21, "SRC", self.src)
        p.start()
        self.addCleanup(p.stop)

    def write(self, rel, text):
        with open(os.path.join(self.work, rel), "w") as f:
            f.write(text)

    def head(self):
        return subprocess.run(["git", "-C", self.work, "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()

    def test_local_only_commit_aborts(self):
        with self.assertRaisesRegex(s21.Abort, "not reachable"):
            s21.tool_commit()

    def test_pushed_clean_commit_is_pinned_and_edits_abort(self):
        self.git(self.work, "push", "-q", "origin", "tool")
        sha = self.head()
        self.assertEqual(s21.tool_commit(), sha)
        self.write("tools/ab118/stress21.py", "x = 2\n")
        with self.assertRaisesRegex(s21.Abort, "uncommitted"):
            s21.tool_commit()
        self.git(self.work, "commit", "-q", "-am", "local edit")
        with self.assertRaisesRegex(s21.Abort, "not reachable"):
            s21.tool_commit()

    def test_a_branch_deleted_on_origin_no_longer_counts(self):
        """The local origin/tool tracking ref is stale once the branch is gone."""
        self.git(self.work, "push", "-q", "origin", "tool")
        sha = self.head()
        self.git(self.work, "push", "-q", "origin", "--delete", "tool")
        self.git(self.work, "update-ref", "refs/remotes/origin/tool", sha)  # stale tracking ref
        with self.assertRaisesRegex(s21.Abort, "not reachable"):
            s21.tool_commit()

    def test_an_ancestor_of_a_current_branch_counts(self):
        self.git(self.work, "push", "-q", "origin", "tool")
        sha = self.head()
        self.write("tools/ab118/other.txt", "y\n")
        self.git(self.work, "add", "-A")
        self.git(self.work, "commit", "-q", "-m", "later")
        self.git(self.work, "push", "-q", "origin", "tool")
        self.git(self.work, "checkout", "-q", sha)
        self.git(self.work, "update-ref", "-d", "refs/remotes/origin/tool")
        self.assertEqual(s21.tool_commit(), sha)

    def test_the_version_comes_from_the_commit_not_the_working_tree(self):
        sha = self.head()
        self.write("pyproject.toml", '[project]\nname = "x"\nversion = "9.9.9"\n')
        self.assertEqual(s21.commit_version(sha), "1.0.0b1")
        with self.assertRaises(s21.Abort):
            s21.commit_version("0" * 40)


if __name__ == "__main__":
    unittest.main()
