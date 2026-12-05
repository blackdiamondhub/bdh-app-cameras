# Cameras stress gate (`stress21.py`)

A developer tool, not part of the app: it isn't packaged, linted or run by
app CI, and changing it doesn't release anything.

It fires the app's real request mix at once (page loads, pop-ups, live stills
at several widths, history stills) at Cameras on the Mercer Island hub, and
passes only if:

- every page and pop-up is 200, live stills 200/204/503 and history stills
  200/503 (some of each 200), with no 500 or transport error;
- `memory.events` (max, high, oom, oom_kill) and `pids.events` max don't
  increase during the load;
- the app is one running instance throughout (container id + `StartedAt`);
- the memory peak is under the fixed 192 MiB ceiling. Kernel 5.15 has no
  `memory.peak`, so a sampler reads `memory.current` every 40 ms from before
  the load starts; any failed read, sparse sampling or missing counter makes
  the result fail ("unclear"), never pass.

The load runs from a sibling container on the app's network namespace, so
its threads don't count against the app's 128-pid limit.

## Run

From a clean checkout of a pushed commit whose `pyproject.toml` version is
the one installed on the hub:

```powershell
$env:PW = & $HOME\.copilot\skills\secrets\sec.ps1 get homehub_sudo
python tools/ab118/stress21.py                      # default mix: 8 pages, 2 pop-ups per camera, 4 widths, 20 history
python tools/ab118/stress21.py --mix 4,1,10,320/640 # pages,popups_each,history,widths
```

It needs `paramiko` and ssh key access to `homehub.mi`. It restarts Cameras
through Settings -> Apps first (the supervisor), so the peak covers only this
load. Each run appends one JSON line (commit, version, mix, counters, results,
verdict) to `tools/ab118/stress21.jsonl`, which is git-ignored. Exit code 0
means pass.

## Tests

POSIX shell, Python 3.11+ and paramiko (on builder.mi):

```sh
docker run --rm -v "$PWD":/w -w /w/tools/ab118 python:3.12 \
  sh -c "pip -q install paramiko && git config --global user.email t@t && python -m unittest -v"
```
