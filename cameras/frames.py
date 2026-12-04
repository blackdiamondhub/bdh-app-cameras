"""Resize and cache historical Protect frames.

Protect ignores ``width`` for historical snapshots and returns the full
sensor frame (~1.6 MB at 2688x1512), so we downscale here and keep the
small JPEGs in a byte-capped in-process LRU.
"""
import io
import logging
import threading
import time
from collections import OrderedDict

logger = logging.getLogger(__name__)

CACHE_BYTES = 12 * 1024 * 1024
TS_STEP = 5  # seconds; scrub positions within this window share a frame
# The scrubber's frame card asks for 320 px while dragging and the full view
# for 1280 px on release; a cold fetch at one fills the cache for the other.
WARM_WIDTHS = (320, 1280)

_cache = OrderedDict()
_size = 0
_lock = threading.Lock()


def round_ts(dt):
    return dt.replace(second=dt.second - dt.second % TS_STEP, microsecond=0)


def get(key):
    with _lock:
        data = _cache.get(key)
        if data is not None:
            _cache.move_to_end(key)
        return data


def put(key, data):
    global _size
    if len(data) > CACHE_BYTES:
        return
    with _lock:
        old = _cache.pop(key, None)
        if old is not None:
            _size -= len(old)
        _cache[key] = data
        _size += len(data)
        while _size > CACHE_BYTES:
            _, evicted = _cache.popitem(last=False)
            _size -= len(evicted)


def clear():
    global _size
    with _lock:
        _cache.clear()
        _size = 0
    live_clear()


def render(camera_id, ts, data, width):
    """Return the full-size frame ``data`` at ``width`` and cache it.

    A warm width also caches the other WARM_WIDTHS from the same decode, so a
    scrub costs one decode per frame, not one per width.
    """
    widths = WARM_WIDTHS if width in WARM_WIDTHS else (width,)
    out = resize_many(data, widths)
    for w, small in out.items():
        if w == width or small is not data:
            put((camera_id, ts, w), small)
    return out[width]


# Live stills are only card posters (shown until the stream's first frame). A
# Protect fetch takes ~0.5-1 s, which left cards black on first paint, so serve
# the last still at once and refresh it in the background. Posters requested
# recently are kept warm so the next page load is instant too.
LIVE_FRESH = 30          # seconds before a cached still is refreshed
LIVE_MAX_AGE = 15 * 60   # older stills are fetched again (day/night may have changed)
LIVE_WARM_FOR = 2 * 3600  # keep refreshing posters requested within this window
LIVE_WARM_EVERY = 60

# Every cache miss goes through one fetch per key (live_fetch), whoever asks:
# the Cameras page, its blur fallback, the pop-up, the warmer (issue #118).
LIVE_FETCHES = 2          # Protect fetches running at once
LIVE_MAX_PENDING = 16     # keys fetching or queued; more are refused at once
LIVE_MAX_WAITERS = 8      # requests waiting on a fetch, across all keys
LIVE_BACKOFF = 10         # seconds a key isn't fetched again after a failure
LIVE_WAIT = 2.0           # longest a request waits for a fetch
LIVE_MAX_BYTES = 8 * 1024 * 1024  # source stills kept, in total
LIVE_MAX_ENTRIES = 64
DERIVED_MAX_ENTRIES = 128
DERIVED_MAX_BYTES = 1024  # a derived poster bigger than this isn't a blur
NEGATIVE_MAX = 256
LIVE_MAX_STILL = 2 * 1024 * 1024  # a bigger still is a failed fetch: not cached, not served
BACKOFF_MAX = 256         # keys remembered as backed off; the oldest go first


class Busy(Exception):
    """A fetch or conversion was refused or took too long; the caller goes without."""


# (camera_id, width) -> [fetched_at (monotonic), data, last_requested (monotonic),
#                        fetched_wall (time.time(), None if unknown)]
_live = {}
# (key, name) -> (source bytes, derived bytes); only valid while the live
# entry still holds that exact source object (see live_derived).
_derived = OrderedDict()
# (key, name) -> the source object that failed to convert (not tried again).
_negative = OrderedDict()
# (key, name) -> Event set when its conversion is published or given up.
_deriving = {}
# key -> Future of its running or queued fetch.
_live_busy = {}
_backoff = OrderedDict()  # key -> monotonic time it may be fetched again (bounded)
_epoch = 0     # bumped by live_clear(): older fetches and conversions are dropped
_waiters = 0
_live_lock = threading.Lock()
_warmer = None
# Counters for the A/B's state checks.
stats = {'fetches': 0, 'fetch_failures': 0, 'refused': 0, 'conversions': 0, 'conversion_failures': 0}


def _fresh(entry, now):
    return entry is not None and now - entry[0] <= LIVE_MAX_AGE


def _prune_backoff(now):
    # Caller holds _live_lock.
    for key in [k for k, t in _backoff.items() if t <= now]:
        del _backoff[key]
    while len(_backoff) > BACKOFF_MAX:
        _backoff.popitem(last=False)


def _back_off(key, now):
    # Caller holds _live_lock.
    _backoff.pop(key, None)
    _backoff[key] = now + LIVE_BACKOFF
    _prune_backoff(now)


# Fetches run on daemon threads (an executor's workers would hold up the
# process's exit behind a hung Protect call), LIVE_FETCHES at a time; the
# rest wait for a slot (at most LIVE_MAX_PENDING keys in all).
_fetch_slots = threading.BoundedSemaphore(LIVE_FETCHES)


def _start_fetch(key, fetch, now):
    """The Future of ``key``'s one fetch, started if need be, or None if refused.

    Caller holds _live_lock.
    """
    running = _live_busy.get(key)
    if running is not None:
        return running
    if _backoff.get(key, 0) > now or len(_live_busy) >= LIVE_MAX_PENDING:
        stats['refused'] += 1
        return None
    from concurrent.futures import Future
    future = Future()
    _live_busy[key] = future
    epoch = _epoch

    def run():
        try:
            with _fetch_slots:
                future.set_result(_refresh(key, fetch, epoch, future))
        except BaseException as err:  # _refresh doesn't raise; belt and braces
            with _live_lock:
                if _live_busy.get(key) is future:
                    del _live_busy[key]
            future.set_exception(err)
    threading.Thread(target=run, daemon=True, name='live-fetch').start()
    return future


def live_fetch(key, fetch, wait=0.0, now=None):
    """The live still for ``key``: cached if fresh, else from its one fetch.

    ``wait`` 0 never blocks: a miss starts (or joins) the fetch in the
    background and returns None. Otherwise waits up to ``wait`` s for it.
    Raises Busy if the fetch is refused (too many pending, backoff after a
    failure, too many waiters) or doesn't finish in time.
    """
    global _waiters
    now = time.monotonic() if now is None else now
    with _live_lock:
        entry = _live.get(key)
        if _fresh(entry, now):
            entry[2] = now
            if now - entry[0] > LIVE_FRESH:
                _refresh_async(key, fetch)
            _ensure_warmer(fetch)
            return entry[1]
        future = _start_fetch(key, fetch, now)
        if future is None:
            raise Busy(key)
        if wait <= 0:
            return None
        if _waiters >= LIVE_MAX_WAITERS:
            stats['refused'] += 1
            raise Busy(key)
        _waiters += 1
    try:
        from concurrent.futures import TimeoutError as FutureTimeout
        try:
            return future.result(timeout=wait)
        except FutureTimeout:
            raise Busy(key) from None
    finally:
        with _live_lock:
            _waiters -= 1


def live_get(key, fetch, now=None):
    """Return a live still for ``key``, waiting up to LIVE_WAIT s on a miss.

    None if the fetch failed or found nothing; raises Busy if it was refused
    or slow.
    """
    return live_fetch(key, fetch, wait=LIVE_WAIT, now=now)


def live_peek(key, now=None):
    """The cached live still for ``key`` (never fetches), or None."""
    meta = live_peek_meta(key, now)
    return meta[0] if meta else None


def live_peek_meta(key, now=None):
    """``(still, fetched_wall)`` cached for ``key`` (never fetches), or None.

    ``fetched_wall`` is the time.time() the still was fetched, None if unknown.
    """
    now = time.monotonic() if now is None else now
    with _live_lock:
        entry = _live.get(key)
        if not _fresh(entry, now):
            return None
        entry[2] = now
        return entry[1], (entry[3] if len(entry) > 3 else None)


def _drop_derived(key):
    # Caller holds _live_lock.
    for store in (_derived, _negative):
        for k in [k for k in store if k[0] == key]:
            del store[k]


def _publish(key, data, now):
    # Caller holds _live_lock.
    old = _live.get(key)
    last = old[2] if old is not None else now
    _live[key] = [now, data, last, time.time()]
    _drop_derived(key)
    _bound_live(keep=key)


def _bound_live(keep=None):
    """Drop the least recently requested stills over the count or byte cap.

    Caller holds _live_lock.
    """
    total = sum(len(e[1]) for e in _live.values())
    while _live and (len(_live) > LIVE_MAX_ENTRIES or total > LIVE_MAX_BYTES):
        victims = [k for k in _live if k != keep] or list(_live)
        key = min(victims, key=lambda k: _live[k][2])
        total -= len(_live.pop(key)[1])
        _drop_derived(key)


def live_derive(key, name, make, wait=0.0, now=None, since=None):
    """``(make(still), status)`` for the cached live still at ``key`` (never fetches).

    status is 'ok' (with the bytes), 'missing' (no fresh still), 'window'
    (the still was fetched before ``since``, a time.time(), or when isn't
    known), 'busy' (no decode slot, another request converting it within
    ``wait`` s, or the still changed while converting) or 'failed'. The
    window check and the bytes come from the same entry, under one lock.
    The result is cached against the exact still it came from, so
    a refreshed, expired, evicted or cleared still never serves an old
    result, and a conversion that finishes after a refresh is neither
    published nor returned. A still that failed to convert isn't tried again. One
    conversion runs per (key, name), and conversions share the history
    decodes' slots (DECODE_SLOTS), so they never add to the peak.
    """
    deadline = time.monotonic() + max(0.0, wait)
    while True:
        now_ = time.monotonic() if now is None else now
        with _live_lock:
            entry = _live.get(key)
            if not _fresh(entry, now_):
                return None, 'missing'
            if since is not None:
                wall = entry[3] if len(entry) > 3 else None
                if wall is None or wall < since:
                    return None, 'window'
            entry[2] = now_
            source = entry[1]
            done = _derived.get((key, name))
            if done is not None and done[0] is source:
                _derived.move_to_end((key, name))
                return done[1], 'ok'
            if _negative.get((key, name)) is source:
                return None, 'failed'
            running = _deriving.get((key, name))
            if running is None:
                mine = _deriving[(key, name)] = threading.Event()
                epoch = _epoch
                break
        left = deadline - time.monotonic()
        if left <= 0 or not running.wait(left):
            return None, 'busy'
    try:
        left = deadline - time.monotonic()
        if not (_decode_slots.acquire(timeout=left) if left > 0 else _decode_slots.acquire(blocking=False)):
            return None, 'busy'
        current = expired = False
        _decode_begin()
        try:
            try:
                out = make(source)
            except Exception as err:
                logger.debug("Could not derive %s for %s: %s", name, key, err)
                out = None
            if out and len(out) > DERIVED_MAX_BYTES:
                logger.debug("Derived %s for %s is %d bytes; not served", name, key, len(out))
                out = None
            # Published (or given up) before the slot opens: whoever comes
            # next finds the result instead of converting again.
            with _live_lock:
                stats['conversions' if out else 'conversion_failures'] += 1
                entry = _live.get(key)
                current = entry is not None and entry[1] is source and epoch == _epoch
                # Still fresh now, not just when the conversion started: a
                # still that expired while Pillow ran is never served as ok
                # (PR #122 review 2, item 2).
                expired = current and not _fresh(entry, time.monotonic() if now is None else now)
                current = current and not expired
                if current and out:
                    _derived[(key, name)] = (source, out)
                    while len(_derived) > DERIVED_MAX_ENTRIES:
                        _derived.popitem(last=False)
                elif current:
                    _negative[(key, name)] = source
                    while len(_negative) > NEGATIVE_MAX:
                        _negative.popitem(last=False)
                if _deriving.get((key, name)) is mine:
                    del _deriving[(key, name)]
        finally:
            _decode_slots.release()
            _decode_end()
        if expired:
            return None, 'missing'
        if not current:
            return None, 'busy'  # the still changed or was dropped meanwhile
        return (out, 'ok') if out else (None, 'failed')
    finally:
        with _live_lock:
            if _deriving.get((key, name)) is mine:
                del _deriving[(key, name)]
        mine.set()

def live_derived(key, name, make, now=None, wait=0.0):
    """``make(still)`` for the cached live still at ``key`` (see live_derive), or None."""
    return live_derive(key, name, make, wait=wait, now=now)[0]


def live_warm(key, fetch, now=None):
    """Fetch the live still for ``key`` in the background, at most once at a time.

    For callers that must not wait (the doorbell pop-up, the Cameras page):
    however many ask while a fetch for ``key`` is running, Protect is asked
    once, and a caller that arrives after one has finished (its cache miss is
    out of date) doesn't start another. Refusals (see live_fetch) are quiet.
    """
    try:
        live_fetch(key, fetch, wait=0, now=now)
    except Busy:
        pass


def live_refresh(key, fetch, wait):
    """Fetch ``key`` now (or join its running fetch), ignoring a backoff.

    For the A/B harness's prime: returns the still or None; raises Busy if
    refused or slower than ``wait`` s.
    """
    from concurrent.futures import TimeoutError as FutureTimeout
    with _live_lock:
        _backoff.pop(key, None)
        future = _start_fetch(key, fetch, time.monotonic())
    if future is None:
        raise Busy(key)
    try:
        return future.result(timeout=wait)
    except FutureTimeout:
        raise Busy(key) from None


def live_clear():
    """Forget every live still and derived poster; fetches and conversions
    already running drop their results instead of refilling the cache."""
    global _epoch
    with _live_lock:
        _epoch += 1
        _live.clear()
        _derived.clear()
        _negative.clear()
        _backoff.clear()


def live_reset_derived():
    """Forget derived posters and failed conversions, keeping the stills."""
    with _live_lock:
        _derived.clear()
        _negative.clear()


def live_state(now=None):
    """A snapshot of the live cache for the A/B's checks (no image data)."""
    now = time.monotonic() if now is None else now
    with _live_lock:
        return {
            'epoch': _epoch,
            'stills': {f"{k[0]}:{k[1]}": {'age': round(now - e[0], 1), 'bytes': len(e[1]),
                                           'derived': sorted(n for (dk, n), v in _derived.items()
                                                             if dk == k and v[0] is e[1])}
                       for k, e in _live.items()},
            'bytes': sum(len(e[1]) for e in _live.values()),
            'derived': len(_derived),
            'negative': len(_negative),
            'in_flight': sorted(f"{k[0]}:{k[1]}" for k in _live_busy),
            'converting': len(_deriving),
            'waiters': _waiters,
            'backoff': sorted(f"{k[0]}:{k[1]}" for k, t in _backoff.items() if t > now),
            'stats': dict(stats),
        }


# Pop-up stand-in (issue #109): a still this small, blurred and stretched to
# full screen shows the scene's colours and shapes but no stale detail.
BLUR_W = 32
BLUR_RADIUS = 1.5
BLUR_MAX_BYTES = 1024 * 1024
BLUR_MAX_SIDE = 8192    # no camera still is bigger
BLUR_MAX_ASPECT = 4     # camera stills are 4:3 to 16:9, portrait or not
BLUR_MAX_PIXELS = 16_000_000  # Protect stills are JPEG and at most 4K-ish


def blurred(data):
    """A heavily blurred, BLUR_W px wide JPEG of the still ``data``.

    Raises on anything that isn't a camera-like JPEG, before decoding it;
    callers treat that as no poster (black). Protect stills are always JPEG,
    whose draft() decode stays small; other formats would decode full size.
    """
    from PIL import Image, ImageFilter

    if not data or len(data) > BLUR_MAX_BYTES:
        raise ValueError("still missing or too big to blur")
    img = Image.open(io.BytesIO(data))  # reads the header only
    if img.format != 'JPEG':
        raise ValueError(f"still is {img.format}, not JPEG")
    w, h = img.size
    if not (0 < w <= BLUR_MAX_SIDE and 0 < h <= BLUR_MAX_SIDE) or \
            w * h > BLUR_MAX_PIXELS or max(w, h) > BLUR_MAX_ASPECT * min(w, h):
        raise ValueError(f"still is not camera shaped ({w}x{h})")
    h = max(1, round(h * BLUR_W / w))
    img.draft('RGB', (BLUR_W * 2, h * 2))  # JPEG: decode at 1/8 scale
    img = img.convert('RGB')
    img = img.resize((BLUR_W, h), Image.BILINEAR, reducing_gap=2.0)
    img = img.filter(ImageFilter.GaussianBlur(BLUR_RADIUS))
    out = io.BytesIO()
    # optimize: Huffman tables fitted to this tiny image keep it well under 1 KB.
    img.save(out, 'JPEG', quality=85, optimize=True)
    return out.getvalue()


def _refresh(key, fetch, epoch=None, future=None):
    """Fetch ``key`` now and publish it; returns the still, or None.

    A result from before a live_clear() (``epoch``) is neither cached nor
    returned, so no waiter serves a still the clear dropped. A failure (or
    a still over LIVE_MAX_STILL) backs the key off for LIVE_BACKOFF s.
    """
    data = None
    try:
        data = fetch(key)
    except Exception as err:
        logger.debug("Live still fetch failed for %s: %s", key, err)
    if data and len(data) > LIVE_MAX_STILL:
        logger.debug("Live still for %s is %d bytes; dropped", key, len(data))
        data = None
    now = time.monotonic()
    with _live_lock:
        stats['fetches'] += 1
        stale = epoch is not None and epoch != _epoch
        if data:
            if not stale:
                _publish(key, data, now)
                _ensure_warmer(fetch)
            _backoff.pop(key, None)
        else:
            stats['fetch_failures'] += 1
            if not stale:
                _back_off(key, now)
        if future is None or _live_busy.get(key) is future:
            _live_busy.pop(key, None)
    return None if stale else (data or None)


def _refresh_async(key, fetch):
    # Caller holds _live_lock.
    return _start_fetch(key, fetch, time.monotonic())


def _ensure_warmer(fetch):
    # Caller holds _live_lock.
    global _warmer
    if _warmer is None or not _warmer.is_alive():
        _warmer = threading.Thread(target=_warm_loop, args=(fetch,), daemon=True, name='poster-warmer')
        _warmer.start()


def _warm_loop(fetch):
    while True:
        time.sleep(LIVE_WARM_EVERY)
        now = time.monotonic()
        with _live_lock:
            _prune_backoff(now)
            for key, entry in list(_live.items()):
                if now - entry[2] > LIVE_WARM_FOR:
                    del _live[key]
                    _drop_derived(key)
                elif now - entry[0] > LIVE_FRESH:
                    _refresh_async(key, fetch)


# Each decode holds a few MB of pixels; a fast scrub fires many requests at
# once, and unbounded decodes pushed the 128 MiB container into the OOM killer.
DECODE_SLOTS = 2
_decode_slots = threading.BoundedSemaphore(DECODE_SLOTS)
_decoding = 0
_decoding_lock = threading.Lock()

# Pillow allocates pixels in big blocks. After the first big free glibc raises
# its mmap threshold, so later blocks come from the heap and stay there,
# fragmented: the app's baseline crept from ~68 to ~106 MiB over a soak, which
# left a scrub's transient decodes no room under the limit. A fixed threshold
# keeps big blocks mmapped (returned on free); a trim after each burst of
# decodes hands back what the heap kept anyway.
M_MMAP_THRESHOLD = -3
MMAP_THRESHOLD = 128 * 1024


def _load_libc():
    try:
        import ctypes

        libc = ctypes.CDLL("libc.so.6")
        libc.mallopt(M_MMAP_THRESHOLD, MMAP_THRESHOLD)
        return libc
    except (OSError, AttributeError):
        return None  # not glibc (tests on Windows/macOS)


_libc = _load_libc()


def _trim():
    if _libc is not None:
        _libc.malloc_trim(0)


def _decode_begin():
    global _decoding
    with _decoding_lock:
        _decoding += 1


def _decode_end():
    # The pixels are freed once a decode returns; trim when the burst ends
    # rather than after every frame of a scrub.
    global _decoding
    with _decoding_lock:
        _decoding -= 1
        idle = _decoding == 0
    if idle:
        _trim()


def resize(data, width):
    """Downscale a JPEG to ``width`` px wide; returns the input if it's already small."""
    return resize_many(data, (width,))[width]


def resize_many(data, widths):
    """Downscale a JPEG to each of ``widths`` from one decode -> {width: bytes}.

    Widths the image is already within map to the input unchanged.
    """
    widths = sorted(set(widths), reverse=True)
    result = {}
    with _decode_slots:
        _decode_begin()
        try:
            _decode_into(data, widths, result)
        except Exception as err:
            logger.warning("Could not resize snapshot; serving original: %s", err)
        finally:
            _decode_end()
    for w in widths:
        result.setdefault(w, data)
    return result


def _decode_into(data, widths, result):
    from PIL import Image

    img = Image.open(io.BytesIO(data))
    smaller = [w for w in widths if img.width > w]
    if smaller:
        first = smaller[0]
        img.draft('RGB', (first, img.height * first // img.width))
        img = img.convert('RGB')
        # Largest first: each thumbnail shrinks ``img`` in place, so the
        # smaller widths are cut from the previous result.
        for w in smaller:
            img.thumbnail((w, img.height * w // img.width), Image.LANCZOS)
            out = io.BytesIO()
            img.save(out, 'JPEG', quality=80, optimize=True)
            result[w] = out.getvalue()
