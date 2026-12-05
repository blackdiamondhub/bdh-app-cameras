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

Runs against Mercer Island (homehub.mi). It restarts Cameras through Settings
-> Apps first, so the peak covers only this load. The app version installed
must equal pyproject's, and the tool must be a clean, pushed commit, so every
result names the code it measured. Results append to stress21.jsonl here.

Tests (POSIX shell + paramiko; not run by app CI):
    python -m unittest discover -s tools/ab118
"""
import json
import os
import re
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

    def put_host(self, name, text):
        sftp = self.c.open_sftp()
        with sftp.open(f"/tmp/{name}", "w") as f:
            f.write(text)
        sftp.close()

    def version(self):
        out, _ = self.sudo(f"docker exec {APP} python -c "
                           "\"import importlib.metadata as m; print(m.version('bdh-app-cameras'))\"")
        return out.strip().splitlines()[-1] if out.strip() else ""


def repo_version():
    with open(os.path.join(REPO, "pyproject.toml"), "rb") as f:
        return tomllib.load(f)["project"]["version"]


def tool_commit():
    """The pushed, clean commit this tool runs from, or Abort: a result from
    local-only or edited code isn't reproducible."""
    def git(*args):
        r = subprocess.run(["git", "-C", SRC, *args], capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise Abort(f"git {' '.join(args)}: {(r.stdout + r.stderr).strip()[:200]}")
        return r.stdout.strip()
    sha = git("rev-parse", "HEAD")
    dirty = git("status", "--porcelain", "--untracked-files=no", "--", ".")
    if dirty:
        raise Abort(f"tool has uncommitted changes: {dirty[:200]}")
    git("fetch", "-q", "origin")
    if not [b for b in git("branch", "-r", "--contains", sha).split() if b.startswith("origin/")]:
        raise Abort(f"tool commit {sha[:12]} is not pushed to origin")
    return sha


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
CG_CMD = f"sh /tmp/cg118.sh snap {APP}"
CG_LOAD = f"sh /tmp/cg118.sh load {APP} {CG_ROOT} "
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


def cgroup(hub):
    """The app container's memory counters (see parse_cgroup)."""
    hub.put_host("cg118.sh", CG_SH)
    out, _ = hub.sudo(CG_CMD)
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


def set_mix(spec):
    """--mix "pages,popups_each,history,w1/w2/..." sizes a smaller or larger
    burst, e.g. to find where the app starts refusing threads. The mix is
    recorded with the result."""
    global STRESS21_PAGES, STRESS21_POPUPS_EACH, STRESS21_HISTORY, STRESS21_WIDTHS
    p, u, h, w = spec.split(",")
    STRESS21_PAGES, STRESS21_POPUPS_EACH, STRESS21_HISTORY = int(p), int(u), int(h)
    STRESS21_WIDTHS = tuple(int(x) for x in w.split("/"))


# Local evidence, one JSON line per run (git-ignored).
STRESS21 = os.path.join(HERE, "stress21.jsonl")
STRESS21_TEMPLATE = r'''
import json, os, re, sys, threading, time, urllib.error, urllib.request
from bdh_sdk import runtime, identity
runtime.setup()
from django.urls import reverse
site = sys.argv[1]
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
status, html = call(page, body=True)
roster = sorted(set(re.findall(r'class="cam-card[^"]*"[^>]*data-camera-id="([^"]+)"', html)))
if status != 200 or not roster:
    print(json.dumps({"error": "no roster", "status": status, "roster": roster}))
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


def stress21_ok(before, after, res):
    """The request half of the gate: the roster came from the page, exactly the planned jobs
    ran, every page and pop-up 200, live stills 200/204/503 and history
    200/503 (a full worker pool answers 503 at once, by design; some of each
    must be 200), never a 500 or an error; then the cgroup gate."""
    errs = []
    roster, results = res.get("roster") or [], res.get("results") or {}
    if res.get("error") or not roster:
        return [f"no roster from the page: {res!r}"[:300]] + cg_errors(before, after)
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
GEN21_SH = r'''#!/bin/sh
app="$1"; site="$2"
img=$(docker inspect -f '{{.Config.Image}}' "$app")
env=$(mktemp); chmod 600 "$env"
docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$app" | grep -E '^BDH_[A-Z_]*=' > "$env"
docker run --rm --name ab118-gen21 --network "container:$app" --env-file "$env" --tmpfs /tmp --tmpfs /data \
  -v /tmp/stress21.py:/opt/stress21.py:ro -w /tmp --entrypoint python "$img" /opt/stress21.py "$site"
rc=$?; rm -f "$env"; exit $rc
'''


def stress21():
    """Restart Cameras through the supervisor, run the stress load, gate it."""
    commit = tool_commit()
    want = repo_version()
    hub = Hub()
    if hub.version() != want:
        raise Abort(f"cameras is {hub.version()!r} on the hub, not this checkout's {want}")
    restart_app(hub)
    for _ in range(60):
        if hub.version() == want:
            break
        time.sleep(2)
    else:
        raise Abort("cameras did not come back after the stress restart")
    time.sleep(5)
    hub.put_host("stress21.py", stress21_py())
    hub.put_host("gen21.sh", GEN21_SH)
    before = cgroup(hub)
    out, err = hub.sudo(CG_LOAD + f"sh /tmp/gen21.sh {APP} {SITE}", timeout=180)
    if "CG118 SAMPLER NOT READY" in out:
        raise Abort("stress21: memory.current could not be sampled, so the load didn't run (unclear)")
    try:
        res = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise Abort(f"stress21: unreadable reply {(out + err)[-300:]!r}")
    after = cgroup(hub)
    errs = stress21_ok(before, after, res)
    out2, _ = hub.sudo(f"docker inspect -f '{{{{json .Config.Labels}}}}' {APP}")
    try:
        labels = json.loads(out2.strip().splitlines()[-1])
    except (ValueError, IndexError):
        labels = {}
    data = {"tool_commit": commit, "version": want,
            "mix": {"pages": STRESS21_PAGES, "popups_each": STRESS21_POPUPS_EACH,
                    "widths": STRESS21_WIDTHS, "history": STRESS21_HISTORY},
            "git_sha": labels.get("org.opencontainers.image.revision"),
            "before": before, "after": after, "headroom": MEM_LIMIT - after["peak"],
            "roster": res.get("roster"), "results": res.get("results"), "secs": res.get("secs"),
            "errors": errs, "verdict": "pass" if not errs else "fail"}
    with open(STRESS21, "a") as f:
        f.write(json.dumps(data) + "\n")
    hub.sudo(f"rm -f /tmp/cg118.sh /tmp/cg118.samples /tmp/cg118.samples.ms /tmp/cg118.samples.stop "
             f"/tmp/cg118.samples.fail /tmp/cg118.samples.ready /tmp/cg118.samples.inst "
             f"/tmp/cg118.samples.ifail /tmp/stress21.py /tmp/gen21.sh; docker rm -f ab118-gen21 2>/dev/null || true")
    print("stress21:", data["verdict"], "peak", after["peak"], "headroom", data["headroom"],
          "samples", after.get("samples"), "in", after.get("load_ms"), "ms",
          "pids_events", before.get("pids_events"), "->", after.get("pids_events"),
          "roster", len(res.get("roster") or []), "secs", res.get("secs"), errs or "ok", flush=True)
    return data


if __name__ == "__main__":
    args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
    if "--mix" in args:
        set_mix(args["--mix"])
    sys.exit(0 if stress21()["verdict"] == "pass" else 1)
