"""PTZ presets from Protect: their names, the home match and their saved pictures.

Protect's integration API (the API key) can move a camera to a preset but can't
list them. The list, the home position and each preset's picture come from the
private API, which needs the NVR's local account. That's the session the
events worker (events.py) already holds, so nothing here logs in.

Each preset carries ``snapshot: "/cameras/<id>/ptz/snapshot/<slot>?hash=<md5>"``.
The picture is taken when the preset is saved. A re-save normally changes the
hash, but the picture is also revalidated with its ETag every refresh (at most
every REVALIDATE_S), so a new picture shows up within one refresh either way.

Pictures are kept under ``<data>/ptz/<camera>_<slot>_<hash>.jpg`` with a
``.json`` beside it (Protect's ETag, when it was last checked). The browser only
ever sees the app's own ``ptz/thumb/`` endpoint.
"""
import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path

from . import events

logger = logging.getLogger(__name__)

DEFAULT_COUNT = 4          # presets offered when the list can't be read (no local account)
LIST_TIMEOUT = 8           # seconds for the preset list + home position
PICTURE_TIMEOUT = 10       # seconds per picture
REVALIDATE_S = 240         # recheck a stored picture's ETag at most this often (refreshes are 300 s)
HOME_TOLERANCE = 20        # pan/tilt/zoom steps within which a preset counts as the home position
LAST_KNOWN_TTL = 24 * 3600

_SAFE = re.compile(r'^[A-Za-z0-9]{1,64}$')
_HASH = re.compile(r'[?&]hash=([0-9A-Fa-f]{1,64})')
_DEFAULT_NAME = re.compile(r'^\s*preset(\s+\d+)?\s*$', re.IGNORECASE)


def label(name, slot):
    """What the button says: Protect's name as-is; its default "Preset" becomes "Preset N"."""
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


# --- picture store ---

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


def _read_meta(camera_id, slot, hash_):
    try:
        return json.loads(_meta_path(camera_id, slot, hash_).read_text())
    except (OSError, ValueError, AttributeError):
        return {}


def _write(camera_id, slot, hash_, data, etag):
    """Store a picture for this hash and drop the slot's pictures for other hashes."""
    d = _dir()
    d.mkdir(parents=True, exist_ok=True)
    path = picture_path(camera_id, slot, hash_)
    tmp = path.with_suffix('.tmp')
    tmp.write_bytes(data)
    os.replace(tmp, path)
    _touch(camera_id, slot, hash_, etag)
    keep = _stem(camera_id, slot, hash_)
    for old in d.glob(f'{camera_id}_{slot}_*'):
        if old.stem != keep:
            try:
                old.unlink()
            except OSError:
                pass


def _touch(camera_id, slot, hash_, etag):
    meta = {'etag': etag or '', 'checked': time.time()}
    _meta_path(camera_id, slot, hash_).write_text(json.dumps(meta))


def picture(camera_id, slot, hash_):
    """``(bytes, etag)`` of the stored picture, or ``(None, '')``. The etag is the app's own."""
    path = picture_path(camera_id, slot, hash_)
    try:
        data = path.read_bytes() if path else None
    except OSError:
        data = None
    if not data:
        return None, ''
    return data, '"' + hashlib.sha1(data).hexdigest()[:20] + '"'


# --- Protect calls (run on the events worker's loop) ---

async def _fetch_list(client, camera_id):
    raw = await client.api_request(f'cameras/{camera_id}/ptz/preset')
    try:
        home = await client.api_request(f'cameras/{camera_id}/ptz/home')
    except Exception as err:  # the list is still useful without a home match
        logger.info("PTZ home of %s unreadable: %s", camera_id, err)
        home = None
    return raw, home


async def _fetch_picture(client, host, camera_id, slot, etag):
    """``(status, etag, bytes)``: 200 with a new picture, 304 unchanged, else (status, None, None).

    uiprotect's request() can't take extra headers, so this uses its session directly.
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


def _worker(host):
    worker = events.worker_for_host(host)
    return worker if worker is not None and worker.ready else None


def sync_picture(worker, host, camera_id, slot, hash_, force=False):
    """Make sure the picture for ``hash_`` is stored and fresh. True if one is stored.

    Fetches it when missing; otherwise revalidates with If-None-Match when the
    last check is older than REVALIDATE_S (or ``force``), replacing it on 200.
    """
    path = picture_path(camera_id, slot, hash_)
    if path is None:
        return False
    have = path.exists()
    meta = _read_meta(camera_id, slot, hash_) if have else {}
    if have and not force and time.time() - float(meta.get('checked') or 0) < REVALIDATE_S:
        return True
    etag = meta.get('etag') if have else ''
    try:
        status, new_etag, data = worker.submit(
            lambda client: _fetch_picture(client, host, camera_id, slot, etag)).result(PICTURE_TIMEOUT)
    except Exception as err:
        logger.warning("PTZ picture %s/%s unavailable: %s", camera_id, slot, err)
        return have
    try:
        if status == 200 and data:
            _write(camera_id, slot, hash_, data, new_etag)
            if have:
                logger.info("PTZ picture %s/%s changed (same hash, new ETag)", camera_id, slot)
            return True
        if status == 304 and have:
            _touch(camera_id, slot, hash_, etag)
            return True
    except OSError as err:
        logger.warning("PTZ picture %s/%s not stored: %s", camera_id, slot, err)
        return have
    if status == 404 and have:
        try:
            path.unlink()
        except OSError:
            pass
        return False
    return have


def camera_presets(host, camera_id, cache=None):
    """The camera's presets for the page: ``(presets, home_slot, complete)``.

    ``presets`` is ``[{slot, label, hash}]``. Without a local account for the
    site (no events worker) it's ``fallback()``. If the worker isn't connected
    yet or the read fails, the last list read (``cache``, a Django cache) is
    used, else ``fallback()``, and ``complete`` is False so the camera list is
    refreshed again soon.
    """
    if events.worker_for_host(host) is None:
        return fallback(), None, True
    key = f'protect_ptz_presets_{camera_id}'
    worker = _worker(host)
    try:
        if worker is None:
            raise events.WorkerUnavailable(host)
        raw, home = worker.submit(lambda client: _fetch_list(client, camera_id)).result(LIST_TIMEOUT)
    except Exception as err:
        logger.warning("PTZ presets of %s unreadable: %s", camera_id, err)
        last = cache.get(key) if cache is not None else None
        if last:
            return last['presets'], last['home'], False
        return fallback(), None, False
    presets = parse(raw)
    home = home_slot(presets, home)
    for p in presets:
        p['picture'] = sync_picture(worker, host, camera_id, p['slot'], p['hash'])
        p.pop('pos', None)
    if cache is not None:
        cache.set(key, {'presets': presets, 'home': home}, LAST_KNOWN_TTL)
    return presets, home, True


def find(cameras_by_site, camera_id, slot):
    """``(host, preset)`` for a camera's preset in get_protect_cameras() output, or (None, None)."""
    for site in cameras_by_site or []:
        for cam in site.get('cameras', []):
            if cam.get('camera_id') != camera_id:
                continue
            for p in cam.get('presets') or []:
                if p.get('slot') == slot:
                    return site.get('host'), p
            return site.get('host'), None
    return None, None
