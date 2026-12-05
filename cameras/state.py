"""The app's state, with reads cached for a few seconds when they go to the hub.

In a container every ``app_state`` read is a round trip to the hub broker
(about 80 ms), and a pop-up page alone used to make three (issue #98). The app
runs in one process and saves its own state here, so a short cache stays in
step with its own writes; a change made from elsewhere shows up within
``TTL`` seconds. In-process (tests, no broker) reads are not cached.

Pop-ups are far apart, so their reads would always miss; a push calls
:func:`prefetch` so the page, about half a second later, finds them cached.
Old flat settings (``app_setting``) read through :func:`setting` are cached
the same way, under ``("setting", name)``.
"""
import copy
import logging
import os
import threading
import time

from bdh_sdk.settings import app_setting
from bdh_sdk.storage import app_state

logger = logging.getLogger(__name__)

APP_ID = "cameras"
TTL = 5.0
_MISSING = object()
_lock = threading.Lock()
_cache = {}  # key -> (monotonic expiry, value or _MISSING)
_writes = 0  # bumped by every save, so a read that overlapped one isn't cached


def _cached():
    return bool(os.environ.get("BDH_BROKER_URL"))


def get(key, default=None):
    if not _cached():
        return app_state(APP_ID).get(key, default)
    return _get(key, default)


def setting(name, default=None, read=None):
    """``app_setting`` for this app, cached like :func:`get`. ``read`` replaces ``app_setting``."""
    read = read or app_setting
    if not _cached():
        return read(APP_ID, name, default)
    return _get(("setting", name), default, read)


def _get(key, default, read=None):
    with _lock:
        hit = _cache.get(key)
    if hit and hit[0] > time.monotonic():
        value = hit[1]
    else:
        value = _load(key, read)
    return default if value is _MISSING else copy.deepcopy(value)


def _load(key, read=None):
    now = time.monotonic()
    with _lock:
        writes = _writes
    if isinstance(key, tuple):
        value = (read or app_setting)(APP_ID, key[1], _MISSING)
    else:
        value = app_state(APP_ID).get(key, _MISSING)
    with _lock:
        if writes == _writes:
            _cache[key] = (now + TTL, value)
    return value


def _load_all(keys):
    for key in keys:
        try:
            _load(key)
        except Exception:
            logger.warning("Couldn't prefetch app state %r", key, exc_info=True)


def prefetch(*keys):
    """Refresh ``keys`` into the cache in the background, for a read that's coming."""
    if not _cached():
        return None
    thread = threading.Thread(target=_load_all, args=(keys,), name="state-prefetch", daemon=True)
    try:
        thread.start()
    except RuntimeError as err:  # out of threads (#118): the read itself loads it
        logger.warning("Couldn't prefetch app state: %s", err)
        return None
    return thread


def set(key, value):
    global _writes
    with _lock:
        _writes += 1
        _cache.pop(key, None)
    app_state(APP_ID).set(key, value)
    with _lock:
        _writes += 1
        _cache.pop(key, None)


def forget():
    with _lock:
        _cache.clear()
