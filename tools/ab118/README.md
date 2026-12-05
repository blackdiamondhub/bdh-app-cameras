# Cameras stress gate (`stress21.py`)

A developer tool, not part of the app: it isn't packaged, linted or run by
app CI, and changing it doesn't release anything.

It fires the app's real request mix at once (page loads, pop-ups, live stills
at several widths, history stills) at Cameras on the Mercer Island hub. It
reads and pins the camera list from the page first, restarts Cameras through
Settings -> Apps (the supervisor), waits on the unsigned `/_bdh/health`
probe, and then the burst is the harness's first traffic to the new process
(rows say `"start": "first-after-restart"`). That doesn't mean nothing is
warm: the app may register streams or fetch stills on its own at start-up.
It passes only if:

- every page and pop-up is 200, live stills 200/204/503 and history stills
  200/503 (some of each 200), with no 500 or transport error;
- `memory.events` (max, high, oom, oom_kill) and `pids.events` max don't
  increase during the load;
- the app is one running instance throughout (container id + `StartedAt`);
- the burst ran on the pinned camera list;
- the memory peak is under the fixed 192 MiB ceiling. Kernel 5.15 has no
  `memory.peak`, so a sampler reads `memory.current` every 40 ms from before
  the load starts; any failed read, sparse sampling or missing counter makes
  the result fail ("unclear"), never pass.

The load runs from a sibling container on the app's network namespace, so
its threads don't count against the app's 128-pid limit.

## Run

From a clean checkout of a commit reachable from a branch on origin (checked
with `git ls-remote`, not tracking refs). The installed app version must be
the `pyproject.toml` version at that commit:

```powershell
$env:PW = & $HOME\.copilot\skills\secrets\sec.ps1 get homehub_sudo
python tools/ab118/stress21.py                      # default mix: 8 pages, 2 pop-ups per camera, 4 widths, 20 history
python tools/ab118/stress21.py --mix 4,1,10,320/640 # pages,popups_each,history,widths
```

`--mix` is checked before anything touches the hub: pages 1-64, pop-ups per
camera 1-8, history 1-128, and 1-8 distinct widths in 160-1920 (the snapshot
endpoint clamps anything else). Unknown flags are an error.

It needs `paramiko` and ssh key access to `homehub.mi`. Each run stages its
files in its own `/tmp/ab118-<run id>/` on the hub and names its generator
container `ab118-gen-<run id>` (label `ab118`). Before it starts, it removes any
generator containers left by earlier runs. When the run ends, however it ends, it:

1. marks the run aborted, then kills each process group the run owns. Every
   hub command that starts processes runs under `setsid -w` through `own.sh`,
   which records its group (leader pid plus start time) before anything starts
   and starts nothing once the run is marked aborted, so a launcher cleanup
   races either gets killed or never starts;
2. then removes the generator container and keeps removing and re-checking
   it with `docker ps` for a 5 s settle window, since killing the docker CLI
   doesn't cancel a create the daemon already accepted;
3. deletes the run directory only if every check passed.

If any check fails, the directory is kept for inspection and the verdict is
`unclear`. Every run
appends one JSON line (run id, commit, version, mix, camera list, counters,
results, verdict `pass`/`fail`/`unclear`, error, cleanup) to
`tools/ab118/stress21.jsonl`, which is git-ignored. Exit code 0 is pass, 1
fail, 2 unclear or a bad argument.

## Tests

POSIX shell, Python 3.11+ and paramiko (on builder.mi):

```sh
docker run --rm -v "$PWD":/w -w /w/tools/ab118 python:3.12 \
  sh -c "pip -q install paramiko && git config --global user.email t@t && python -m unittest -v"
```
