"""Stress gate for the Cameras app on a hub (issue #118).

Fires the app's real request mix at once (page loads, pop-ups, live stills at
several widths, history stills) from a container beside the app, while a
sampler reads the app's memory.current every <=50 ms. Pass only if:
- every page and pop-up is 200, live stills 200/204/503 and history 200/503
  (some of each 200), never a 500 or a transport error;
- no memory.events max/high/oom/oom_kill and no pids.events max during it;
- one running instance of the app throughout (id + StartedAt);
- the sampled (or kernel) peak is under the fixed 192 MiB ceiling.

    $env:PW = <homehub_sudo>
    python tools/ab118/stress21.py [--mix PAGES,POPUPS_EACH,HISTORY,W1/W2/...]

Runs against Mercer Island (homehub.mi). The camera list is read and pinned
first, then Cameras is restarted through Settings -> Apps, and the burst is
the harness's first traffic to the new process (after an unsigned
/_bdh/health readiness poll). That says nothing about what the app warms on
its own at start-up. The tool must be a
clean commit reachable from origin now, and the installed version must be
that commit's pyproject version, so every result names the code it measured.
Every run, aborted or not, appends one row to stress21.jsonl here (verdict
pass, fail or unclear) and removes its run directory and generator container.

Tests (POSIX shell + paramiko; not run by app CI):
    python -m unittest discover -s tools/ab118
"""
import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import time
import tomllib

import paramiko

HUB = "192.168.1.179"
APP = "bdh-app-cameras"
SITE = "mercer_island"
MEM_LIMIT = 192 * 1024 * 1024
HERE = os.path.dirname(os.path.abspath(__file__))
SRC = HERE
REPO = os.path.dirname(os.path.dirname(HERE))


class Abort(Exception):
    pass


def sudo_line(cmd):
    """The exact command line Hub.sudo runs on the hub (tested at this boundary)."""
    return f"sudo -S -p '' sh -c {json.dumps(cmd)}"


class Hub:
    def __init__(self):
        self.c = paramiko.SSHClient()
        self.c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.c.connect(HUB, username="homehub",
                       key_filename=os.path.expanduser("~/.ssh/id_ed25519"), timeout=15)

    def sudo(self, cmd, stdin="", timeout=90):
        i, o, e = self.c.exec_command(sudo_line(cmd), timeout=timeout)
        i.write(os.environ["PW"] + "\n" + stdin)
        i.flush()
        i.channel.shutdown_write()
        return o.read().decode(), e.read().decode()

    def mkdir(self, path):
        sftp = self.c.open_sftp()
        sftp.mkdir(path, 0o700)
        sftp.close()

    def put_host(self, path, text):
        sftp = self.c.open_sftp()
        with sftp.open(path, "w") as f:
            f.write(text)
        sftp.close()

    def version(self):
        out, _ = self.sudo(f"docker exec {APP} python -c "
                           "\"import importlib.metadata as m; print(m.version('bdh-app-cameras'))\"")
        return out.strip().splitlines()[-1] if out.strip() else ""


def _git(*args, check=True):
    r = subprocess.run(["git", "-C", SRC, *args], capture_output=True, text=True, timeout=60)
    if check and r.returncode != 0:
        raise Abort(f"git {' '.join(args)}: {(r.stdout + r.stderr).strip()[:200]}")
    return r


def tool_commit():
    """The clean commit this tool runs from, reachable from a branch on
    origin as origin is now (ls-remote, not tracking refs that may be stale),
    or Abort: a result from local-only or edited code isn't reproducible."""
    sha = _git("rev-parse", "HEAD").stdout.strip()
    dirty = _git("status", "--porcelain", "--untracked-files=no", "--", ".").stdout.strip()
    if dirty:
        raise Abort(f"tool has uncommitted changes: {dirty[:200]}")
    heads = []
    for line in _git("ls-remote", "--heads", "origin").stdout.splitlines():
        tip, _, ref = line.partition("\t")
        heads.append((tip.strip(), ref.strip()))
    if any(tip == sha for tip, _ in heads):
        return sha
    for tip, ref in heads:
        if _git("cat-file", "-e", tip + "^{commit}", check=False).returncode != 0:
            if _git("fetch", "-q", "--no-tags", "origin", ref, check=False).returncode != 0:
                continue
            tip = _git("rev-parse", "FETCH_HEAD").stdout.strip()
        if _git("merge-base", "--is-ancestor", sha, tip, check=False).returncode == 0:
            return sha
    raise Abort(f"tool commit {sha[:12]} is not reachable from any branch on origin")


def commit_version(sha):
    """The app version in pyproject.toml at the pinned commit (not the
    working tree, which may hold edits)."""
    try:
        return tomllib.loads(_git("show", f"{sha}:pyproject.toml").stdout)["project"]["version"]
    except (tomllib.TOMLDecodeError, KeyError) as err:
        raise Abort(f"no version in pyproject.toml at {sha[:12]}: {err}")


class Run:
    """One run's resources on the hub: a private directory under /tmp and a
    uniquely named generator container, so cleanup removes only its own."""

    def __init__(self, rid=None):
        self.id = rid or time.strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(3)
        assert re.fullmatch(r"[0-9]{14}-[0-9a-f]{6}", self.id), self.id
        self.dir = f"/tmp/ab118-{self.id}"
        self.gen = f"ab118-gen-{self.id}"

    def path(self, name):
        return f"{self.dir}/{name}"

    def cg_cmd(self):
        return f"CG118_SAMPLES={self.dir}/samples sh {self.dir}/cg118.sh snap {APP}"

    def cg_load(self):
        return f"env CG118_SAMPLES={self.dir}/samples sh {self.dir}/cg118.sh load {APP} {CG_ROOT} "

    def owned(self, cmd):
        """Run cmd as a new process group that the run owns: own.sh records
        the group before anything starts, and refuses to start once cleanup
        has begun. Cleanup kills the whole group."""
        return f"setsid -w sh {self.dir}/own.sh {self.dir} {cmd}"

    def gen_cmd(self, mode):
        return f"sh {self.dir}/gen21.sh {APP} {SITE} {self.dir} {self.gen} {mode}"

    def cleanup_script(self):
        """Run with `sh -s` (stdin), so nothing is expanded by the outer
        shell. Stops the run's process groups (launchers, samplers,
        workload), then removes the generator container and checks it is
        gone, then removes the run directory. Prints CLEANUP OK only if
        every check succeeded; otherwise keeps the directory."""
        return CLEANUP_SH.replace("@DIR@", self.dir).replace("@GEN@", self.gen)


# Kernels before 5.19 (homehub.mi runs 5.15) have no memory.peak, so the
# gate samples memory.current: `load` runs the
# stress command while a loop of shell builtins reads memory.current
# every <=50 ms; `snap` prints the counters, the kernel peak when there is
# one, and the sampled maximum of the last load.
CG_SH = r'''#!/bin/sh
# usage: cg118.sh snap <container> [cgroup root]
#        cg118.sh load <container> <cgroup root> <command...>
mode=$1; root=${3:-/sys/fs/cgroup/system.slice}
c=$2
id=$(docker inspect -f '{{.Id}}' "$c") || exit 1
d="$root/docker-$id.scope"
s=${CG118_SAMPLES:-/tmp/cg118.samples}
# One running instance: a restart keeps the id but not StartedAt.
inst() { docker inspect -f '{{.Id}}@{{.State.StartedAt}}@{{.State.Running}}' "$c" 2>/dev/null; }
if [ "$mode" = load ]; then
  shift 3
  rm -f "$s" "$s.stop" "$s.ms" "$s.fail" "$s.inst" "$s.ifail" "$s.ready"
  : > "$s"; : > "$s.fail"; : > "$s.inst"; : > "$s.ifail"
  (
    rd() {
      v=
      if read v < "$d/memory.current" 2>/dev/null; then
        case "$v" in
          ''|*[!0-9]*) echo x >> "$s.fail" ;;
          *) echo "$v" >> "$s"; [ -e "$s.ready" ] || : > "$s.ready" ;;
        esac
      else
        echo x >> "$s.fail"
      fi
    }
    # The sampler's own interval, first read to last, not the wait for the
    # instance monitor after it.
    t0=$(date +%s%N)
    while [ ! -e "$s.stop" ]; do
      rd
      sleep 0.04
    done
    rd
    echo $(( ($(date +%s%N) - t0) / 1000000 )) > "$s.ms"
  ) &
  pid=$!
  (
    ck() {
      v=$(inst)
      case "$v" in ''|*' '*) echo x >> "$s.ifail" ;; *) echo "$v" >> "$s.inst" ;; esac
    }
    while [ ! -e "$s.stop" ]; do
      ck
      sleep 0.25
    done
    ck
  ) &
  ipid=$!
  # The load starts only once memory.current has been read: a sampler that
  # starts late would miss the load's first spike.
  n=0
  while [ ! -e "$s.ready" ] && [ $n -lt "${CG118_READY_WAIT:-500}" ]; do
    n=$((n+1)); sleep 0.02
  done
  if [ ! -e "$s.ready" ]; then
    : > "$s.stop"; wait $pid; wait $ipid; rm -f "$s.stop"
    echo "CG118 SAMPLER NOT READY"
    exit 97
  fi
  "$@"; rc=$?
  : > "$s.stop"; wait $pid; wait $ipid; rm -f "$s.stop"
  exit $rc
fi
[ -r "$d/memory.peak" ] && echo kernel_peak $(cat "$d/memory.peak")
echo current $(cat "$d/memory.current")
if [ -e "$s" ] && [ -s "$s.ms" ] && [ -e "$s.fail" ]; then
  [ -s "$s" ] && echo sampled $(sort -n "$s" | tail -n 1)
  [ -e "$s.ready" ] && echo sampler_ready 1
  echo samples $(wc -l < "$s")
  echo read_failures $(wc -l < "$s.fail")
  echo load_ms $(cat "$s.ms")
fi
if [ -e "$s.inst" ] && [ -e "$s.ifail" ] && [ -s "$s.ms" ]; then
  echo instance_checks $(wc -l < "$s.inst")
  echo instance_failures $(wc -l < "$s.ifail")
  echo instances_seen $(sort -u "$s.inst" | wc -l)
  [ -s "$s.inst" ] && echo during_instance $(sort -u "$s.inst" | head -n 1)
fi
v=$(inst); [ -n "$v" ] && echo instance "$v"
echo limit $(cat "$d/memory.max")
echo container "$id"
cat "$d/memory.events"
# pids.events "max" counts refused forks and thread starts (the app's pid
# limit is 128; 2.8.0b20 hit it under this load).
echo pids_current $(cat "$d/pids.current")
while read k v; do
  if [ "$k" = max ]; then echo pids_events "$v"; fi
done < "$d/pids.events"
'''
CG_ROOT = "/sys/fs/cgroup/system.slice"
SAMPLE_MS = 50


def parse_cgroup(out):
    """Counters from `cg118.sh snap`. `peak` is the highest of the kernel
    peak (when the kernel has one), the sampled maximum and the final read;
    without a readable memory.current the gate is unclear (Abort)."""
    got = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in ("container", "instance", "during_instance"):
            got[parts[0]] = parts[1]
        elif len(parts) == 2 and parts[1].isdigit():
            got[parts[0]] = int(parts[1])
    if "current" not in got or "limit" not in got or not got.get("container") \
            or not got.get("instance") \
            or any(k not in got for k in ("max", "high", "oom", "oom_kill", "pids_events")):
        raise Abort(f"cgroup counters unreadable: {out.strip()[-200:]!r}")
    got["peak"] = max(got.get(k, 0) for k in ("kernel_peak", "sampled", "current"))
    return got


def cgroup(hub, run):
    """The app container's memory counters (see parse_cgroup)."""
    out, _ = hub.sudo(run.cg_cmd())
    return parse_cgroup(out)


def cg_errors(before, after):
    """The cgroup half of the gate: no
    memory.events max/high/oom/oom_kill and no pids.events max during it, one
    running instance throughout, sampled from before the load at <=50 ms with
    no failed read, and the peak under the fixed ceiling."""
    errs = []
    for k in ("max", "high", "oom", "oom_kill"):
        if after.get(k, 0) - before.get(k, 0):
            errs.append(f"memory.events {k} +{after.get(k, 0) - before.get(k, 0)}")
    # Both snapshots must be of the same container: a restart or a
    # replaced container resets every counter.
    if not before.get("container") or before.get("container") != after.get("container"):
        errs.append(f"container changed during the load: {before.get('container')!r} -> "
                    f"{after.get('container')!r}")
    if not all(isinstance(snap.get("pids_events"), int) for snap in (before, after)):
        errs.append("pids.events unreadable")
    elif after["pids_events"] < before["pids_events"]:
        errs.append(f"pids.events went down ({before['pids_events']} -> {after['pids_events']}): "
                    "counter reset or container replaced")
    elif after["pids_events"] > before["pids_events"]:
        errs.append(f"pids.events max +{after['pids_events'] - before['pids_events']} "
                    "(the app was refused threads)")
    errs += instance_errors(before, after)
    # The sampled peak must cover the whole load, from before it began,
    # every <=50 ms with no failed read, kernel peak or not.
    if after.get("sampler_ready") != 1:
        errs.append("memory.current wasn't sampled before the load started")
    n, ms = after.get("samples", 0), after.get("load_ms")
    if not isinstance(ms, int) or ms <= 0:
        errs.append(f"load duration missing or not positive: {ms!r}")
    elif n < 2 or ms / (n - 1) > SAMPLE_MS:
        errs.append(f"memory.current sampling too sparse: {n} samples in {ms} ms")
    if after.get("read_failures", 1):
        errs.append(f"memory.current read failed {after.get('read_failures', '?')} times during the load")
    # The fixed ceiling, not whatever the live cgroup says.
    for snap in (before, after):
        if snap.get("limit") != MEM_LIMIT:
            errs.append(f"cgroup limit {snap.get('limit')} is not the expected {MEM_LIMIT}")
    if after["peak"] >= MEM_LIMIT:
        errs.append(f"peak {after['peak']} >= ceiling {MEM_LIMIT}")
    return errs


# Id@StartedAt@Running, every field present and well formed; a never-started container has the zero StartedAt.
INSTANCE_RE = re.compile(r"([0-9a-f]+)@(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z)@(true|false)")


def instance_errors(before, after):
    """One running instance of the container (id, StartedAt, running) before,
    all through and after the load: a restart
    keeps the container id but resets every counter the gate reads."""
    errs = []
    inst = before.get("instance")
    m = INSTANCE_RE.fullmatch(inst or "")
    if not m or m.group(1) != before.get("container") or m.group(2).startswith("0001-"):
        errs.append(f"container instance unreadable: {inst!r} (container {before.get('container')!r})")
    elif m.group(3) != "true":
        errs.append(f"container not running before the load: {inst!r}")
    if after.get("instance") != inst:
        errs.append(f"container restarted or replaced: {inst!r} -> {after.get('instance')!r}")
    checks, fails, seen = (after.get(k) for k in ("instance_checks", "instance_failures", "instances_seen"))
    if not isinstance(checks, int) or checks < 2 or fails != 0:
        errs.append(f"instance not checked through the load: {checks!r} checks, {fails!r} failed")
    elif seen != 1 or after.get("during_instance") != inst:
        errs.append(f"container restarted during the load: {seen!r} instances seen, "
                    f"{after.get('during_instance')!r}")
    return errs


# In the hub container: Settings -> Apps -> Cameras -> Restart, the supported
# path (the view calls the supervisor, which keeps its own state and backoff).
RESTART_PY = r'''
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse
admin = get_user_model().objects.filter(is_staff=True, is_active=True).order_by("id").first()
c = Client(HTTP_HOST="%s")
c.force_login(admin)
r = c.post(reverse("hub_settings_app_restart", args=["cameras"]))
print("RESTART", r.status_code, [str(m) for m in get_messages(r.wsgi_request)])
''' % HUB


def restart_app(hub):
    """Restart Cameras through the hub Settings view (supervisor); Abort unless it says so."""
    out, err = hub.sudo("docker exec -i -w /app BlackDiamondHub /app/.venv/bin/python manage.py shell",
                        stdin=RESTART_PY, timeout=150)
    line = [l for l in out.splitlines() if l.startswith("RESTART ")]
    if not line or "Restarted." not in line[-1] or " 302 " not in line[-1]:
        raise Abort(f"supervisor restart failed: {(line[-1] if line else (out + err)[-200:])!r}")


# The real request mix of the app since 2.8.0b21 (no live blur, no trial
# endpoints): page loads, pop-ups, live stills at every width and history
# stills, all at once.
STRESS21_PAGES, STRESS21_POPUPS_EACH, STRESS21_HISTORY = 8, 2, 20
STRESS21_WIDTHS = (160, 320, 640, 1280)


MIX_RE = re.compile(r"([1-9][0-9]{0,2}),([1-9][0-9]{0,2}),([1-9][0-9]{0,2}),([1-9][0-9]{1,3}(?:/[1-9][0-9]{1,3})*)")
WIDTH_MIN, WIDTH_MAX = 160, 1920  # cameras/views.py snapshot() clamps w to this
MIX_MAX = {"pages": 64, "popups_each": 8, "history": 128}


def parse_mix(spec):
    """"pages,popups_each,history,w1/w2/..." -> a mix dict, or ValueError.
    Every count is at least 1 (the gate needs some 200 of each kind) and
    capped; widths are distinct and in the snapshot endpoint's 160-1920
    range (it clamps anything else, so the mix wouldn't be what it says)."""
    m = MIX_RE.fullmatch(spec or "")
    if not m:
        raise ValueError(f"--mix must be PAGES,POPUPS_EACH,HISTORY,W1/W2/..., got {spec!r}")
    mix = {"pages": int(m.group(1)), "popups_each": int(m.group(2)), "history": int(m.group(3)),
           "widths": tuple(int(x) for x in m.group(4).split("/"))}
    for k, cap in MIX_MAX.items():
        if mix[k] > cap:
            raise ValueError(f"--mix {k} {mix[k]} > {cap}")
    w = mix["widths"]
    if len(w) > 8 or len(set(w)) != len(w) or not all(WIDTH_MIN <= x <= WIDTH_MAX for x in w):
        raise ValueError(f"--mix widths must be 1-8 distinct values in {WIDTH_MIN}-{WIDTH_MAX}, got {w}")
    return mix


def set_mix(spec):
    """Size a smaller or larger burst (see parse_mix), e.g. to find where the
    app starts refusing threads. The mix is recorded with the result."""
    global STRESS21_PAGES, STRESS21_POPUPS_EACH, STRESS21_HISTORY, STRESS21_WIDTHS
    mix = parse_mix(spec)
    STRESS21_PAGES, STRESS21_POPUPS_EACH, STRESS21_HISTORY = mix["pages"], mix["popups_each"], mix["history"]
    STRESS21_WIDTHS = mix["widths"]


def current_mix():
    return {"pages": STRESS21_PAGES, "popups_each": STRESS21_POPUPS_EACH,
            "history": STRESS21_HISTORY, "widths": list(STRESS21_WIDTHS)}


# Local evidence, one JSON line per run (git-ignored).
STRESS21 = os.path.join(HERE, "stress21.jsonl")
STRESS21_TEMPLATE = r'''
import json, os, re, sys, threading, time, urllib.error, urllib.request
from bdh_sdk import runtime, identity
runtime.setup()
from django.urls import reverse
site, mode = sys.argv[1], sys.argv[2]
port = os.environ.get("BDH_PORT", "8000")
who = {"u": "ab118", "n": "ab118 stress21", "staff": True}

def call(path, body=False):
    h = identity.signed_headers(os.environ["BDH_APP_TOKEN"], "GET", path, identity=who)
    req = urllib.request.Request("http://127.0.0.1:%s%s" % (port, path), headers=h)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read()
            return (r.status, data.decode("utf-8", "replace")) if body else r.status
    except urllib.error.HTTPError as err:
        return (err.code, "") if body else err.code
    except Exception as err:
        got = "error: %s" % str(err)[:80]
        return (got, "") if body else got

page = reverse("cameras") + "?site=" + site
if mode == "discover":  # before the restart: this page load warms the old process only
    status, html = call(page, body=True)
    roster = sorted(set(re.findall(r'class="cam-card[^"]*"[^>]*data-camera-id="([^"]+)"', html)))
    print(json.dumps({"roster": roster, "status": status}))
    sys.exit(0)
with open(sys.argv[3]) as f:
    roster = json.load(f)
# Wait for the restarted app on the unsigned health probe (no app code),
# so the burst is the first work it does.
for _ in range(180):
    try:
        with urllib.request.urlopen("http://127.0.0.1:%s/_bdh/health" % port, timeout=2) as r:
            if r.status == 200:
                break
    except Exception:
        pass
    time.sleep(0.5)
else:
    print(json.dumps({"error": "app not healthy", "roster": roster}))
    sys.exit(0)
now = int(time.time())
jobs = [("page", page) for _ in range(@PAGES@)]
jobs += [("popup", reverse("camera_popup", args=[c])) for c in roster for _ in range(@POPUPS@)]
jobs += [("live", reverse("camera_snapshot", args=[c]) + "?w=%d" % w) for c in roster for w in @WIDTHS@]
jobs += [("history", reverse("camera_snapshot", args=[roster[i % len(roster)]])
                     + "?ts=%d&w=960" % (now - 120 - 7 * i)) for i in range(@HISTORY@)]
gate = threading.Barrier(len(jobs), timeout=30)
out, lock = {}, threading.Lock()

def go(kind, path):
    try:
        gate.wait()
    except threading.BrokenBarrierError:
        with lock:
            out.setdefault(kind, []).append("error: barrier broken")
        return
    got = call(path)
    with lock:
        out.setdefault(kind, []).append(got)

ts = [threading.Thread(target=go, args=j) for j in jobs]
t0 = time.time()
try:
    [t.start() for t in ts]
except RuntimeError as err:  # never leave the started ones waiting forever
    gate.abort()
    out.setdefault("generator", []).append("error: %s" % err)
[t.join() for t in ts if t.ident]
print(json.dumps({"roster": roster, "results": out, "secs": round(time.time() - t0, 1)}))
'''


def stress21_py():
    """The generator script for the current mix (read at call time, so
    --mix applies)."""
    return STRESS21_TEMPLATE.replace("@PAGES@", str(STRESS21_PAGES)) \
        .replace("@POPUPS@", str(STRESS21_POPUPS_EACH)) \
        .replace("@WIDTHS@", repr(STRESS21_WIDTHS)).replace("@HISTORY@", str(STRESS21_HISTORY))


def stress21_ok(before, after, res, pinned):
    """The request half of the gate: the burst used the camera list pinned
    before the restart, exactly the planned jobs ran, every page and pop-up
    200, live stills 200/204/503 and history 200/503 (a full worker pool
    answers 503 at once, by design; some of each must be 200), never a 500
    or an error; then the cgroup gate."""
    errs = []
    roster, results = res.get("roster") or [], res.get("results") or {}
    if res.get("error") or not roster or roster != pinned:
        return [f"burst didn't run on the pinned camera list {pinned!r}: {res!r}"[:300]] \
            + cg_errors(before, after)
    n = len(roster)
    want = {"page": STRESS21_PAGES, "popup": STRESS21_POPUPS_EACH * n,
            "live": len(STRESS21_WIDTHS) * n, "history": STRESS21_HISTORY}
    got = {k: len(results.get(k) or []) for k in set(want) | set(results)}
    if got != want:
        errs.append(f"jobs {got} != {want}")
    for kind, ok, need in (("page", (200,), True), ("popup", (200,), True),
                           ("live", (200, 204, 503), True), ("history", (200, 503), True)):
        rs = results.get(kind) or []
        if need and 200 not in rs:
            errs.append(f"{kind}: no successful request {rs}"[:300])
        bad = [r for r in rs if r not in ok]
        if bad:
            errs.append(f"{kind}: {len(bad)} not in {ok}: {bad[:5]}")
    return errs + cg_errors(before, after)


# The load generator runs in its own container on the app's network
# namespace, never inside the app: its threads would count against the
# app's 128-pid cgroup and starve the app it is measuring (an in-app
# generator once filled pids 128/128 by itself).
# Every command that starts processes on the hub runs through own.sh under
# `setsid -w`, so it and everything it starts (samplers, workload, the
# generator's docker run) share one process group, recorded with the
# leader's start time before any child exists. Recording comes before the
# abort check, and cleanup writes abort before reading the records, so a
# launcher either is recorded in time to be killed or sees abort and starts
# nothing. CG118_HOLD is a test hook that pauses before the record.
OWN_SH = r'''#!/bin/sh
# usage: setsid -w sh own.sh <run dir> <command...>
d="$1"; shift
st() { sed 's/.*) //' "/proc/$1/stat" 2>/dev/null | cut -d' ' -f20; }
pg() { sed 's/.*) //' "/proc/$1/stat" 2>/dev/null | cut -d' ' -f3; }
if [ -n "$CG118_HOLD" ]; then
  : > "$CG118_HOLD.at"
  while [ -e "$CG118_HOLD" ]; do sleep 0.01; done
fi
[ "$(pg $$)" = "$$" ] || { echo "AB118 NOT A GROUP LEADER"; exit 98; }
echo "$$ $(st $$)" >> "$d/groups" 2>/dev/null || { echo "AB118 ABORTED"; exit 98; }
if [ -e "$d/abort" ] || [ ! -d "$d" ]; then echo "AB118 ABORTED"; exit 98; fi
exec "$@"
'''


CLEANUP_SH = r'''
# 1. Mark the run aborted, then stop every process group it owns (killing a
#    group only if its leader is gone or is still the recorded process).
# 2. Then remove the generator container and confirm with docker ps, again
#    and again over a settle window.
# 3. Delete the run directory only if every check passed; otherwise keep it.
d=@DIR@; g=@GEN@; bad=
st() { sed 's/.*) //' "/proc/$1/stat" 2>/dev/null | cut -d' ' -f20; }
live() {
  [ -s "$d/groups" ] || return 0
  while read p t; do
    [ -n "$t" ] || continue
    # a live leader with another start time is a reused pid, not ours
    [ -e "/proc/$p" ] && [ "$(st "$p")" != "$t" ] && continue
    kill -s 0 -- "-$p" 2>/dev/null && printf ' %s' "$p"
  done < "$d/groups"
  return 0
}
if [ -d "$d" ]; then
  : > "$d/abort"; : > "$d/samples.stop"
  n=0
  while a=$(live); [ -n "$a" ]; do
    sig=TERM; [ $n -ge 30 ] && sig=KILL
    [ $n -eq 0 ] || [ $n -eq 30 ] && for p in $a; do kill -s $sig -- "-$p" 2>/dev/null; done
    n=$((n+1))
    if [ $n -ge 50 ]; then bad="$bad pids:$a"; break; fi
    sleep 0.1
  done
fi
# Killing the docker CLI doesn't cancel a create the daemon already took,
# so keep removing and re-checking the fixed name for a settle window
# (AB118_SETTLE tenths of a second); only the last check counts, and one
# that still lists or can't list the container makes the run unclear.
n=0; settle=${AB118_SETTLE:-50}
while :; do
  docker rm -f "$g" >/dev/null 2>&1
  if left=$(docker ps -aq --filter "name=^$g\$"); then ps=ok; else ps=failed; fi
  n=$((n+1)); [ $n -ge "$settle" ] && break
  sleep 0.1
done
if [ "$ps" = failed ]; then bad="$bad docker-ps-failed"; elif [ -n "$left" ]; then bad="$bad container"; fi
if [ -z "$bad" ]; then
  rm -rf "$d"
  [ -e "$d" ] && bad="$bad dir"
fi
if [ -z "$bad" ]; then echo CLEANUP OK; else echo "CLEANUP LEFT$bad (kept $d)"; fi
'''


# Before a run: remove generator containers left by earlier runs (by name
# prefix and by label), so a straggler a cleanup missed can't outlive the
# next run. Prints SWEPT <n> only once a re-check finds none.
SWEEP_SH = r'''
# ab118 sweep
# (no pipe: a failed docker ps must fail the list, not sort's status)
list() {
  a=$(docker ps -aq --filter "name=^ab118-gen-") || return 1
  b=$(docker ps -aq --filter "label=ab118") || return 1
  printf '%s\n%s\n' "$a" "$b" | sort -u | grep . || :
}
ids=$(list) || { echo SWEEP FAILED; exit 1; }
if [ -n "$ids" ]; then docker rm -f $ids >/dev/null 2>&1; fi
again=$(list) || { echo SWEEP FAILED; exit 1; }
[ -z "$again" ] || { echo "SWEEP FAILED left $again"; exit 1; }
echo "SWEPT $(echo $ids | wc -w)"
'''


GEN21_SH = r'''#!/bin/sh
# usage: gen21.sh <app> <site> <run dir> <container name> discover|burst
app="$1"; site="$2"; dir="$3"; name="$4"; mode="$5"
img=$(docker inspect -f '{{.Config.Image}}' "$app") || exit 1
# cleanup has begun: start nothing (the name is fixed per run, so a docker
# run that slips past this is still caught by cleanup's docker ps check)
[ -e "$dir/abort" ] && { echo "AB118 ABORTED"; exit 98; }
env="$dir/gen.env"; : > "$env"; chmod 600 "$env"
docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$app" | grep -E '^BDH_[A-Z_]*=' > "$env"
docker run --rm --name "$name" --label ab118=gen --network "container:$app" --env-file "$env" --tmpfs /tmp --tmpfs /data \
  -v "$dir/stress21.py:/opt/stress21.py:ro" -v "$dir/roster.json:/opt/roster.json:ro" -w /tmp \
  --entrypoint python "$img" /opt/stress21.py "$site" "$mode" /opt/roster.json
rc=$?; rm -f "$env"; exit $rc
'''


def write_row(data, path=None):
    with open(path or STRESS21, "a") as f:
        f.write(json.dumps(data) + "\n")


def _last_json(out, err, what):
    try:
        return json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise Abort(f"{what}: unreadable reply {(out + err)[-300:]!r}")


def stress21():
    """Pin the camera list, restart Cameras through the supervisor, run the
    burst as the harness's first traffic after the restart, and gate it.
    Always writes one evidence row and removes the run's files, processes
    and generator container; a cleanup that can't be confirmed makes the
    result unclear."""
    run = Run()
    data = {"run": run.id, "tool_commit": None, "version": None, "start": "first-after-restart",
            "mix": current_mix(), "verdict": "unclear"}
    hub = None
    try:
        data["tool_commit"] = commit = tool_commit()
        data["version"] = want = commit_version(commit)
        hub = Hub()
        got = hub.version()
        if got != want:
            raise Abort(f"cameras is {got!r} on the hub, not {want} (pyproject at {commit[:12]})")
        out, _ = hub.sudo("sh -s", stdin=SWEEP_SH, timeout=60)
        swept = re.search(r"^SWEPT ([0-9]+)$", out, re.M)
        if not swept:
            raise Abort(f"could not sweep earlier generator containers: {out[-200:]!r}")
        data["swept"] = int(swept.group(1))
        hub.mkdir(run.dir)
        hub.put_host(run.path("cg118.sh"), CG_SH)
        hub.put_host(run.path("gen21.sh"), GEN21_SH)
        hub.put_host(run.path("own.sh"), OWN_SH)
        hub.put_host(run.path("stress21.py"), stress21_py())
        hub.put_host(run.path("roster.json"), "[]")
        found = _last_json(*hub.sudo(run.owned(run.gen_cmd("discover")), timeout=120), "discover")
        roster = found.get("roster") or []
        if found.get("status") != 200 or not roster:
            raise Abort(f"no camera list from the page: {found!r}"[:300])
        data["roster"] = roster
        hub.put_host(run.path("roster.json"), json.dumps(roster))
        restart_app(hub)
        for _ in range(60):
            if hub.version() == want:
                break
            time.sleep(2)
        else:
            raise Abort("cameras did not come back after the restart")
        before = cgroup(hub, run)
        out, err = hub.sudo(run.owned(run.cg_load() + run.gen_cmd("burst")), timeout=240)
        if "CG118 SAMPLER NOT READY" in out:
            raise Abort("memory.current could not be sampled, so the load didn't run")
        res = _last_json(out, err, "burst")
        after = cgroup(hub, run)
        errs = stress21_ok(before, after, res, roster)
        out2, _ = hub.sudo(f"docker inspect -f '{{{{json .Config.Labels}}}}' {APP}")
        try:
            labels = json.loads(out2.strip().splitlines()[-1])
        except (ValueError, IndexError):
            labels = {}
        data.update({"git_sha": labels.get("org.opencontainers.image.revision"),
                     "before": before, "after": after, "headroom": MEM_LIMIT - after["peak"],
                     "results": res.get("results"), "secs": res.get("secs"),
                     "errors": errs, "verdict": "pass" if not errs else "fail"})
    except BaseException as err:
        data.update({"verdict": "unclear", "error": f"{type(err).__name__}: {err}"[:500]})
        raise
    finally:
        if hub is not None:
            try:
                out, _ = hub.sudo("sh -s", stdin=run.cleanup_script())
                lines = out.strip().splitlines()
                data["cleanup"] = "ok" if lines and lines[-1] == "CLEANUP OK" else f"left: {out.strip()[-200:]!r}"
            except Exception as err:
                data["cleanup"] = f"failed: {err}"[:300]
            if data["cleanup"] != "ok":
                data["verdict"] = "unclear"
                data["error"] = (data.get("error") or "cleanup not confirmed: " + data["cleanup"])[:500]
        write_row(data)
        after = data.get("after") or {}
        print("stress21:", data["verdict"], data.get("error") or "", "peak", after.get("peak"),
              "headroom", data.get("headroom"), "samples", after.get("samples"), "in",
              after.get("load_ms"), "ms", "pids_events", (data.get("before") or {}).get("pids_events"),
              "->", after.get("pids_events"), "roster", len(data.get("roster") or []), "secs",
              data.get("secs"), "cleanup", data.get("cleanup"), data.get("errors") or "", flush=True)
    return data


def parse_args(argv):
    ap = argparse.ArgumentParser(prog="stress21.py", allow_abbrev=False,
                                 description="Stress gate for Cameras on homehub.mi (first traffic after a restart).")
    ap.add_argument("--mix", help="PAGES,POPUPS_EACH,HISTORY,W1/W2/... (default 8,2,20,160/320/640/1280)")
    args = ap.parse_args(argv)
    if args.mix is not None:
        try:
            parse_mix(args.mix)
        except ValueError as err:
            ap.error(str(err))
    return args


def main(argv=None):
    """Validate every argument before anything touches the hub."""
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.mix is not None:
        set_mix(args.mix)
    return {"pass": 0, "fail": 1}.get(stress21()["verdict"], 2)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Abort as err:
        print("stress21: unclear:", err, file=sys.stderr)
        sys.exit(2)
