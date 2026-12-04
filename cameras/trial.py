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
import os
import secrets
import threading
import time
from pathlib import Path

ARMS = ('sharp', 'blur', 'none')
REPORT_WINDOW = 60
MAX_TTL = 6 * 3600
CONTROL_HEADER = 'HTTP_X_CAMERAS_TRIAL_CONTROL'

_lock = threading.Lock()


def _dir():
    return Path(os.environ.get("BDH_DATA_DIR", "/data"))


def _path():
    return _dir() / "cameras-trial.json"


def reports_path():
    return _dir() / "cameras-trial-reports.jsonl"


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
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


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
    with _lock:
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
    with _lock:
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
    with _lock:
        _h, rec = _find(_load()['control'], token)
    return rec is not None and rec['exp'] >= now


def consume_load(token, info=None):
    """The arm of an unused, live load id, marking it used; else None. Atomic."""
    now = time.time()
    with _lock:
        data = _load()
        h, rec = _find(data['loads'], token)
        if rec is None or rec['exp'] < now or rec.get('loaded') is not None:
            return None
        rec['loaded'] = now
        rec['info'] = info or {}
        _save(data)
    return rec['arm']


def consume_report(token):
    """``(arm, info)`` for a loaded id's one report within REPORT_WINDOW s; else None. Atomic."""
    now = time.time()
    with _lock:
        data = _load()
        h, rec = _find(data['loads'], token)
        if rec is None or rec.get('loaded') is None or rec.get('reported') \
                or now - rec['loaded'] > REPORT_WINDOW:
            return None
        rec['reported'] = True
        _save(data)
    return rec['arm'], rec.get('info', {})


def append_report(record):
    with _lock:
        path = reports_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'a') as f:
            f.write(json.dumps(record, separators=(',', ':')) + '\n')


# Report schema: everything else is dropped, numbers are clamped.
MAX_REPORT_BYTES = 8 * 1024
MAX_TILES = 32
MS_MAX = 60_000
FRAMES_MAX = 10_000
_TILE_MS = ('first_ms', 'window_ms', 'poster_ms')
_TILE_FRAMES = ('dropped', 'total', 'poster_w')
_TILE_ENUM = {'transport': ('webrtc', 'mse', 'hls', 'mjpeg', ''),
              'poster': ('inline', 'fallback', 'none', 'busy', 'failed', '')}
_TOP_MS = ('ttfb_ms', 'all_live_ms', 'sent_ms')


def _num(value, top):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return None
    return max(0, min(top, round(value)))


def clean_report(raw):
    """The report in its fixed schema, or None if it isn't one."""
    if not isinstance(raw, dict) or not isinstance(raw.get('tiles'), list):
        return None
    out = {k: _num(raw.get(k), MS_MAX) for k in _TOP_MS}
    out['html_bytes'] = _num(raw.get('html_bytes'), 10_000_000)
    out['framed'] = raw.get('framed') is True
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
        tile['complete'] = t.get('complete') is True and (tile['window_ms'] or 0) >= 10_000
        tiles.append(tile)
    out['tiles'] = tiles
    return out
