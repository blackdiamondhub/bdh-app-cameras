"""Credentials and reports for the #118 poster A/B (b20 only; b21 removes this).

The harness mints credentials with ``manage.py cameras_trial`` (docker exec on
the hub host) and drives the page from outside. The app never holds a hub
secret. Two kinds of credential, stored only as SHA-256 hashes with expiry:

* a **control token** (reusable within its TTL) for the harness's cache
  operations: state, reset, prime, clear. Accepted only in the
  ``X-Cameras-Trial-Control`` header, never in a URL;
* a **load id** per measured load, bound to its arm when minted. The page URL
  carries ``?trial=<id>``; it may load the page once and send one report
  within REPORT_WINDOW seconds of that load. It can't do anything else.
"""

import hashlib
import hmac
import json
import math
import os
import secrets
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # not on Windows; the app only runs on Linux
    fcntl = None

ARMS = ('sharp', 'blur', 'none')
REPORT_WINDOW = 60
MAX_TTL = 6 * 3600
CONTROL_HEADER = 'HTTP_X_CAMERAS_TRIAL_CONTROL'

# Threads in this process take _lock; processes (a second worker, or
# ``manage.py cameras_trial`` minting next to the app) take an flock on a
# lock file next to the store. Every read-modify-write holds both.
_lock = threading.Lock()


def _dir():
    return Path(os.environ.get("BDH_DATA_DIR", "/data"))


def _path():
    return _dir() / "cameras-trial.json"


def reports_path():
    return _dir() / "cameras-trial-reports.jsonl"


def _lock_path():
    return _dir() / "cameras-trial.lock"


@contextmanager
def _locked():
    with _lock:
        path = _lock_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'a') as f:
            if fcntl is not None:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _hash(token):
    return hashlib.sha256(token.encode('utf-8', 'replace')).hexdigest()


def tag(token):
    """The first 8 characters of the id's hash: what logs and reports keep."""
    return _hash(token)[:8]


def _load():
    try:
        data = json.loads(_path().read_text())
        if isinstance(data, dict):
            data.setdefault('control', {})
            data.setdefault('loads', {})
            return data
    except (OSError, ValueError):
        pass
    return {'control': {}, 'loads': {}}


def _save(data):
    """Write the store atomically: a private temp file, fsynced, renamed over it.

    Caller holds _locked(). A crash leaves the old store, never half a new one.
    """
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.cameras-trial.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as f:
            f.write(json.dumps(data))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _prune(data, now):
    for kind in ('control', 'loads'):
        for h in [h for h, rec in data[kind].items() if rec.get('exp', 0) < now]:
            del data[kind][h]


def _find(store, token):
    """The record whose hash matches ``token``, compared in constant time."""
    if not token or not isinstance(token, str) or len(token) > 128:
        return None, None
    want = _hash(token)
    found = None
    for h in store:
        if hmac.compare_digest(h, want):
            found = h
    return (found, store[found]) if found else (None, None)


def mint_control(ttl):
    token = secrets.token_hex(16)
    now = time.time()
    with _locked():
        data = _load()
        _prune(data, now)
        data['control'][_hash(token)] = {'exp': now + min(max(ttl, 60), MAX_TTL)}
        _save(data)
    return token


def mint_load(arm, ttl):
    if arm not in ARMS:
        raise ValueError(f"arm must be one of {ARMS}")
    token = secrets.token_hex(16)
    now = time.time()
    with _locked():
        data = _load()
        _prune(data, now)
        data['loads'][_hash(token)] = {'arm': arm, 'exp': now + min(max(ttl, 60), MAX_TTL),
                                       'loaded': None, 'reported': False}
        _save(data)
    return token


def check_control(request):
    """True if the request carries a live control token in its header."""
    token = request.META.get(CONTROL_HEADER)
    now = time.time()
    # Requests never create the store, and an unusable data dir fails closed
    # (no credential), never a 500.
    if not token or not _path().exists():
        return False
    try:
        with _locked():
            _h, rec = _find(_load()['control'], token)
    except OSError:
        return False
    return rec is not None and rec['exp'] >= now


def consume_load(token, info=None):
    """The arm of an unused, live load id, marking it used; else None. Atomic."""
    now = time.time()
    if not token or not _path().exists():
        return None
    try:
        with _locked():
            data = _load()
            h, rec = _find(data['loads'], token)
            if rec is None or rec['exp'] < now or rec.get('loaded') is not None:
                return None
            rec['loaded'] = now
            rec['info'] = info or {}
            _save(data)
    except OSError:
        return None
    return rec['arm']


def consume_report(token):
    """``(arm, info)`` for a loaded id's one report within REPORT_WINDOW s; else None. Atomic."""
    now = time.time()
    if not token or not _path().exists():
        return None
    try:
        with _locked():
            data = _load()
            h, rec = _find(data['loads'], token)
            if rec is None or rec.get('loaded') is None or rec.get('reported') \
                    or now - rec['loaded'] > REPORT_WINDOW:
                return None
            rec['reported'] = True
            _save(data)
    except OSError:
        return None
    return rec['arm'], rec.get('info', {})


def append_report(record):
    with _locked():
        path = reports_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'a') as f:
            f.write(json.dumps(record, separators=(',', ':')) + '\n')


# Report schema: everything else is dropped, numbers are clamped.
MAX_REPORT_BYTES = 8 * 1024
MAX_TILES = 32
MS_MAX = 60_000
FRAMES_MAX = 10_000
_TILE_MS = ('first_ms', 'window_ms', 'poster_ms', 'gap_ms')
_TILE_FRAMES = ('dropped', 'total', 'poster_w')
_TILE_ENUM = {'transport': ('webrtc', 'mse', 'hls', 'mjpeg', ''),
              'poster': ('inline', 'fallback', 'none', 'busy', 'failed', ''),
              # Why a tile's window couldn't be fully observed (item 1 of the
              # PR #122 review): it is then incomplete, whatever its counts.
              'unobserved': ('', 'hidden', 'no_counters', 'no_frame', 'short', 'replaced')}
_TOP_MS = ('ttfb_ms', 'all_live_ms', 'sent_ms', 'raf_frames', 'raf_long', 'raf_max_ms')


def _num(value, top):
    """value clamped to 0..top, or None. Integers are clamped as integers:
    a huge JSON integer would overflow float() (PR #122 review 2, item 6)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return max(0, min(top, value))
    if not isinstance(value, float) or not math.isfinite(value):
        return None
    return max(0, min(top, round(value)))


def _no_constant(name):
    raise ValueError(f"{name} is not a number")


def parse_report(body):
    """The JSON body, refusing NaN and Infinity (json.loads takes them by default)."""
    return json.loads(body, parse_constant=_no_constant)


def clean_report(raw):
    """The report in its fixed schema, or None if it isn't one."""
    if not isinstance(raw, dict) or not isinstance(raw.get('tiles'), list):
        return None
    out = {k: _num(raw.get(k), MS_MAX) for k in _TOP_MS}
    out['html_bytes'] = _num(raw.get('html_bytes'), 10_000_000)
    out['framed'] = raw.get('framed') is True
    # Whether stored test filters (?streams= / ?only=) hid tiles; None if not said.
    out['filtered'] = raw.get('filtered') if isinstance(raw.get('filtered'), bool) else None
    out['reason'] = raw.get('reason') if raw.get('reason') in ('complete', 'deadline', 'pagehide') else ''
    tiles = []
    for t in raw['tiles'][:MAX_TILES]:
        if not isinstance(t, dict):
            continue
        tile = {'cam': str(t.get('cam', ''))[:64]}
        tile.update({k: _num(t.get(k), MS_MAX) for k in _TILE_MS})
        tile.update({k: _num(t.get(k), FRAMES_MAX) for k in _TILE_FRAMES})
        for k, allowed in _TILE_ENUM.items():
            tile[k] = t.get(k) if t.get(k) in allowed else ''
        # gap_ms is the report time when the tile never showed anything.
        tile['gap_censored'] = t.get('gap_censored') is True
        tile['complete'] = t.get('complete') is True and (tile['window_ms'] or 0) >= 10_000 \
            and tile['unobserved'] == '' and tile['first_ms'] is not None \
            and tile['dropped'] is not None and tile['total'] is not None
        tiles.append(tile)
    out['tiles'] = tiles
    return out
