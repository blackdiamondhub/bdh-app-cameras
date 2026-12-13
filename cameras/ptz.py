"""PTZ presets from Protect: their names, the home match and their saved pictures.

Protect's integration API (the API key) can move a camera to a preset but can't
list them. The list, the home position and each preset's picture come from the
private API, which needs the NVR's local account. That's the session the
events worker (events.py) already holds, so nothing here logs in.

Each preset carries ``snapshot: "/cameras/<id>/ptz/snapshot/<slot>?hash=<md5>"``.
The picture is taken when the preset is saved. A re-save normally changes the
hash, but the picture is also revalidated with its ETag every refresh (at most
every REVALIDATE_S), so a new picture shows up within one refresh either way.

The list is read off the request path: each camera-list refresh calls
``schedule()``, which reads it in the background (one read per camera at a time,
bounded, cancelled when it overruns), and the page and endpoints only ever read
what was stored (``current()``). A slow or failing private API never holds up
the camera list, its detections or its cache time.

Pictures are kept under ``<data>/ptz/<camera>_<slot>_<hash>.jpg`` with a
``.json`` beside it (Protect's ETag, when it was last checked), and the list as
``<camera>.list.json``. The browser only ever sees the app's own endpoints; a
picture's URL carries its version, so a changed picture gets a new URL.
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path

from . import events

logger = logging.getLogger(__name__)

DEFAULT_COUNT = 4          # presets offered when the list can't be read (no local account)
LIST_TIMEOUT = 8           # seconds for the preset list, and for the home position
PICTURE_TIMEOUT = 10       # seconds per picture (fetched together, not one after another)
REFRESH_TIMEOUT = 30       # a whole background read; it's cancelled after this
MIN_INTERVAL_S = 20        # at most one background read per camera this often
REVALIDATE_S = 240         # recheck a stored picture's ETag at most this often (refreshes are 300 s)
HOME_TOLERANCE = 20        # pan/tilt/zoom steps within which a preset counts as the home position

_SAFE = re.compile(r'^[A-Za-z0-9]{1,64}$')
_HASH = re.compile(r'[?&]hash=([0-9A-Fa-f]{1,64})')
_DEFAULT_NAME = re.compile(r'^\s*preset\s*$', re.IGNORECASE)


def label(name, slot):
    """What the button says: Protect's name as-is; its exact default "Preset" becomes "Preset N"."""
    name = (name or '').strip()
    if not name or _DEFAULT_NAME.match(name):
        return f'Preset {slot + 1}'
    return name


def fallback(count=DEFAULT_COUNT):
    """Presets when the list can't be read: "Preset 1..N", no pictures."""
    return [{'slot': i, 'label': f'Preset {i + 1}', 'hash': ''} for i in range(count)]


def _hash(snapshot):
    m = _HASH.search(snapshot or '')
    return m.group(1).lower() if m else ''


def _pos(ptz):
    if not isinstance(ptz, dict):
        return None
    try:
        return tuple(int(ptz.get(k) or 0) for k in ('pan', 'tilt', 'zoom'))
    except (TypeError, ValueError):
        return None


def parse(raw):
    """Protect's preset list -> ``[{slot, label, hash, pos}]`` sorted by slot.

    Entries without a usable slot are dropped; a repeated slot keeps the first.
    """
    out, seen = [], set()
    for p in raw if isinstance(raw, list) else []:
        if not isinstance(p, dict):
            continue
        slot = p.get('slot')
        if isinstance(slot, bool) or not isinstance(slot, int) or slot < 0 or slot in seen:
            continue
        seen.add(slot)
        out.append({
            'slot': slot,
            'label': label(p.get('name'), slot),
            'hash': _hash(p.get('snapshot')),
            'pos': _pos(p.get('ptz')),
        })
    out.sort(key=lambda p: p['slot'])
    return out


def home_slot(presets, home):
    """The slot of the preset at the camera's home position, or None."""
    home_pos = _pos((home or {}).get('ptz') if isinstance(home, dict) else None)
    if home_pos is None:
        return None
    for p in presets:
        pos = p.get('pos')
        if pos and all(abs(a - b) <= HOME_TOLERANCE for a, b in zip(pos, home_pos)):
            return p['slot']
    return None


# --- store: pictures, their versions and the last list read ---

def _dir():
    return Path(os.environ.get('BDH_DATA_DIR', '/data')) / 'ptz'


def _stem(camera_id, slot, hash_):
    if not _SAFE.match(camera_id or '') or not isinstance(slot, int) or slot < 0:
        return None
    if hash_ and not _SAFE.match(hash_):
        return None
    return f'{camera_id}_{slot}_{hash_ or "nohash"}'


def picture_path(camera_id, slot, hash_):
    stem = _stem(camera_id, slot, hash_)
    return _dir() / f'{stem}.jpg' if stem else None


def _meta_path(camera_id, slot, hash_):
    stem = _stem(camera_id, slot, hash_)
    return _dir() / f'{stem}.json' if stem else None


def _list_path(camera_id):
    return _dir() / f'{camera_id}.list.json'


def _version(data):
    return hashlib.sha1(data).hexdigest()[:12]


def _write_json(path, value):
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(value))
    os.replace(tmp, path)


def _write(camera_id, slot, hash_, data, etag):
    """Store a picture for this hash and drop the slot's pictures for other hashes. Returns its version."""
    d = _dir()
    d.mkdir(parents=True, exist_ok=True)
    path = picture_path(camera_id, slot, hash_)
    tmp = path.with_suffix('.tmp')
    tmp.write_bytes(data)
    os.replace(tmp, path)
    version = _version(data)
    _write_json(_meta_path(camera_id, slot, hash_), {'etag': etag or '', 'checked': time.time(), 'version': version})
    keep = _stem(camera_id, slot, hash_)
    for old in d.glob(f'{camera_id}_{slot}_*'):
        if old.stem != keep:
            _unlink(old)
    return version


def _unlink(path):
    try:
        path.unlink()
    except OSError:
        pass


def _stored(camera_id):
    """``{(slot, hash): meta}`` for the camera's stored pictures (``hash`` '' for none)."""
    out = {}
    if not _SAFE.match(camera_id or ''):
        return out
    for meta_path in _dir().glob(f'{camera_id}_*_*.json'):
        _, slot, hash_ = meta_path.stem.split('_', 2)
        jpg = meta_path.with_suffix('.jpg')
        if not slot.isdigit() or not jpg.exists():
            continue
        try:
            meta = json.loads(meta_path.read_text())
        except (OSError, ValueError):
            meta = {}
        if not meta.get('version'):
            try:
                meta['version'] = _version(jpg.read_bytes())
            except OSError:
                continue
        out[(int(slot), '' if hash_ == 'nohash' else hash_)] = meta
    return out


def picture(camera_id, slot, hash_):
    """``(bytes, etag)`` of the stored picture, or ``(None, '')``. The etag is the app's own."""
    path = picture_path(camera_id, slot, hash_)
    try:
        data = path.read_bytes() if path else None
    except OSError:
        data = None
    if not data:
        return None, ''
    return data, '"' + _version(data) + '"'


_lists = {}   # camera_id -> (path, mtime_ns, value): the list file, read once per change


def _load_list(camera_id):
    if not _SAFE.match(camera_id or ''):
        return None
    path = _list_path(camera_id)
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        _lists.pop(camera_id, None)
        return None
    hit = _lists.get(camera_id)
    if hit and hit[0] == str(path) and hit[1] == mtime:
        return hit[2]
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    _lists[camera_id] = (str(path), mtime, value)
    return value


def last_read(host, camera_id):
    """``(presets, home_slot)`` as last read from Protect for this site, or None.

    ``presets`` is ``[{slot, label, hash, picture, version}]``. None without a
    local account for the site (no events worker) or before the first read.
    """
    if events.worker_for_host(host) is None:
        return None
    stored = _load_list(camera_id)
    if not stored or stored.get('host') != host:
        return None
    return stored.get('presets') or [], stored.get('home')


def current(host, camera_id):
    """``last_read()``, or ``fallback()`` and no home."""
    return last_read(host, camera_id) or (fallback(), None)


def prune(host, camera_ids):
    """Forget the lists and pictures of this site's cameras that aren't in ``camera_ids`` any more."""
    keep = set(camera_ids)
    for path in _dir().glob('*.list.json'):
        camera_id = path.name[:-len('.list.json')]
        if camera_id in keep:
            continue
        stored = _load_list(camera_id)
        if not stored or stored.get('host') != host:
            continue
        logger.info("PTZ presets of %s dropped: camera gone", camera_id)
        for f in _dir().glob(f'{camera_id}_*'):
            _unlink(f)
        _unlink(path)
        _lists.pop(camera_id, None)


# --- Protect calls (run on the events worker's loop) ---

async def _fetch_list(client, camera_id):
    raw = await asyncio.wait_for(client.api_request(f'cameras/{camera_id}/ptz/preset'), LIST_TIMEOUT)
    try:
        home = await asyncio.wait_for(client.api_request(f'cameras/{camera_id}/ptz/home'), LIST_TIMEOUT)
    except Exception as err:  # the list is still useful without a home match
        logger.info("PTZ home of %s unreadable: %r", camera_id, err)
        home = None
    return raw, home


async def _fetch_picture(client, host, camera_id, slot, etag):
    """``(status, etag, bytes)``: 200 with a new picture, 304 unchanged, else (status, None, None).

    Uses the client's own session (its login, no new one). Not ``client.request()``:
    in uiprotect 25.0.2 up to 25.8.1 passing ``headers=`` to it raises
    "TypeError: _paced_request() got multiple values for argument 'headers'",
    and the conditional GET needs If-None-Match.
    """
    await client.ensure_authenticated()
    session = await client.get_session()
    headers = dict(getattr(client, 'headers', None) or {})
    if etag:
        headers['If-None-Match'] = etag
    url = f'https://{host}/proxy/protect/api/cameras/{camera_id}/ptz/snapshot/{slot}'
    async with session.get(url, headers=headers, ssl=False) as resp:
        if resp.status == 304:
            return 304, etag, None
        if resp.status == 200:
            return 200, resp.headers.get('ETag', ''), await resp.read()
        return resp.status, None, None


def _due(meta, now):
    """Whether a stored picture (``meta``, None when there is none) needs asking Protect about."""
    return meta is None or now - float(meta.get('checked') or 0) >= REVALIDATE_S


async def _read(client, host, camera_id, stored, now):
    """List + home, then every picture that's missing or due, all at once, each bounded."""
    raw, home = await _fetch_list(client, camera_id)
    presets = parse(raw)

    async def one(p):
        meta = stored.get((p['slot'], p['hash']))
        if not _due(meta, now):
            return None
        try:
            return await asyncio.wait_for(
                _fetch_picture(client, host, camera_id, p['slot'], (meta or {}).get('etag', '')),
                PICTURE_TIMEOUT)
        except Exception as err:  # one picture never costs the list
            return err

    results = await asyncio.gather(*(one(p) for p in presets))
    return presets, home, {p['slot']: r for p, r in zip(presets, results)}


def _apply(camera_id, p, meta, result):
    """Store what Protect said about one picture. Returns its version, '' when there's none."""
    slot, hash_ = p['slot'], p['hash']
    have = meta.get('version', '') if meta else ''
    if result is None:
        return have
    if isinstance(result, BaseException):
        logger.warning("PTZ picture %s/%s unavailable: %r", camera_id, slot, result)
        return have
    status, etag, data = result
    try:
        if status == 200 and data:
            version = _write(camera_id, slot, hash_, data, etag)
            if have and version != have:
                logger.info("PTZ picture %s/%s changed", camera_id, slot)
            return version
        if status == 304 and have:
            _write_json(_meta_path(camera_id, slot, hash_), {**meta, 'checked': time.time()})
            return have
    except OSError as err:
        logger.warning("PTZ picture %s/%s not stored: %s", camera_id, slot, err)
        return have
    if status == 404:
        return ''
    return have


def refresh(host, camera_id, worker=None):
    """Read the camera's presets and pictures from Protect and store them. True when read.

    Runs off the request path (``schedule()``). Bounded by REFRESH_TIMEOUT and
    cancelled when it overruns. Pictures of slots no longer in a list that was
    read are deleted.
    """
    if not _SAFE.match(camera_id or ''):
        return False
    worker = worker or events.worker_for_host(host)
    if worker is None or not worker.ready:
        return False
    stored = _stored(camera_id)
    now = time.time()
    try:
        fut = worker.submit(lambda client: _read(client, host, camera_id, stored, now))
    except Exception as err:
        logger.warning("PTZ presets of %s unreadable: %r", camera_id, err)
        return False
    try:
        presets, home_raw, results = fut.result(REFRESH_TIMEOUT)
    except FutureTimeout:
        fut.cancel()
        logger.warning("PTZ presets of %s: no answer in %ss, cancelled", camera_id, REFRESH_TIMEOUT)
        return False
    except Exception as err:
        logger.warning("PTZ presets of %s unreadable: %r", camera_id, err)
        return False
    home = home_slot(presets, home_raw)
    keep = set()
    for p in presets:
        version = _apply(camera_id, p, stored.get((p['slot'], p['hash'])), results.get(p['slot']))
        p['picture'], p['version'] = bool(version), version
        p.pop('pos', None)
        if version:
            keep.add(_stem(camera_id, p['slot'], p['hash']))
    try:
        _dir().mkdir(parents=True, exist_ok=True)
        for f in _dir().glob(f'{camera_id}_*'):
            if f.suffix in ('.jpg', '.json') and f.stem not in keep:
                _unlink(f)
        _write_json(_list_path(camera_id), {'host': host, 'presets': presets, 'home': home})
        _lists.pop(camera_id, None)
    except OSError as err:
        logger.warning("PTZ presets of %s not stored: %s", camera_id, err)
        return False
    return True


_POOL = ThreadPoolExecutor(2, thread_name_prefix='ptz-refresh')
_lock = threading.Lock()
_running = set()
_last = {}


def schedule(host, camera_id, min_interval=MIN_INTERVAL_S):
    """Start a background ``refresh()`` unless one is running or ran in the last ``min_interval``.

    Never waits. Returns True when one was started.
    """
    if not _SAFE.match(camera_id or '') or events.worker_for_host(host) is None:
        return False
    now = time.monotonic()
    with _lock:
        if camera_id in _running or now - _last.get(camera_id, -min_interval - 1) < min_interval:
            return False
        _running.add(camera_id)
        _last[camera_id] = now

    def run():
        try:
            refresh(host, camera_id)
        except Exception:
            logger.exception("PTZ refresh of %s failed", camera_id)
        finally:
            with _lock:
                _running.discard(camera_id)
    _POOL.submit(run)
    return True


def running(camera_id):
    """Whether a background read of the camera is under way."""
    with _lock:
        return camera_id in _running


def find(host, camera_id, slot):
    """The last-read preset in ``slot`` of a camera, or None."""
    for p in (last_read(host, camera_id) or ([], None))[0]:
        if p.get('slot') == slot:
            return p
    return None
