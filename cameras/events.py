"""UniFi Protect event worker: keeps the last 24 hours of detections.

One daemon thread per Protect site that has a local (view-only) account.
Each thread runs its own asyncio loop with a uiprotect ``ProtectApiClient``:
it backfills 24 hours of events, then follows the private websocket. Database
work runs on a separate single-thread executor so the ORM never runs inside
the event loop. Views borrow a site's client with :func:`run`.
"""
import asyncio
import logging
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from bdh_sdk import events as bus
from django.db import close_old_connections

from . import config, popups

logger = logging.getLogger(__name__)

HISTORY = timedelta(hours=24)
# A detection older than this when it arrives doesn't pop up (e.g. after a reconnect).
POPUP_FRESH = timedelta(seconds=30)
POPPED_MAX = 200
PRUNE_EVERY = 3600
THUMB_SIZE = 360
TIMEOUT = 30
TABLE_WAIT = 60

_SMART_TYPES = {"smartDetectZone", "smartDetectLine", "smartAudioDetect"}

# Pushed to open camera pages so the events rail refetches; bursts are coalesced.
CHANGED_TOPIC = "cameras/events/changed"
CHANGED_DELAY = 0.25

_changed_timer = None
_changed_lock = threading.Lock()

_workers = {}
_started = False
_start_lock = threading.Lock()


class WorkerUnavailable(Exception):
    """No running worker (no Protect account configured, or not connected yet)."""


def kinds_for(event_type, smart_types):
    """Map a Protect event type and smart-detect types to our kinds."""
    if event_type == "ring":
        return ["doorbell"]
    if event_type in _SMART_TYPES:
        return config.protect_kinds(smart_types)
    if event_type == "motion" and not smart_types:
        # Motion events with smart types duplicate their smartDetect event.
        return ["motion"]
    return []


def _from_ms(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc) if ms else None


def _enum_value(v):
    return getattr(v, "value", v)


def normalize_raw(raw):
    """Event fields from a ``get_events_raw`` dict, or None if not wanted."""
    kinds = kinds_for(raw.get("type"), raw.get("smartDetectTypes"))
    if not kinds or not raw.get("camera") or not raw.get("start"):
        return None
    return {
        "event_id": raw["id"],
        "camera_id": raw["camera"],
        "kinds": kinds,
        "start": _from_ms(raw["start"]),
        "end": _from_ms(raw.get("end")),
        "score": raw.get("score") or 0,
    }


def normalize_obj(event):
    """Event fields from a uiprotect ``Event`` model, or None if not wanted."""
    smart = [_enum_value(t) for t in (event.smart_detect_types or ())]
    kinds = kinds_for(_enum_value(event.type), smart)
    if not kinds or not event.camera_id or not event.start:
        return None
    return {
        "event_id": event.id,
        "camera_id": event.camera_id,
        "kinds": kinds,
        "start": event.start,
        "end": event.end,
        "score": event.score or 0,
    }


def _announce():
    global _changed_timer
    with _changed_lock:
        _changed_timer = None
    bus.publish(CHANGED_TOPIC)


def _changed():
    """Tell open pages the events changed, at most once per CHANGED_DELAY."""
    global _changed_timer
    with _changed_lock:
        if _changed_timer is not None:
            return
        _changed_timer = threading.Timer(CHANGED_DELAY, _announce)
        _changed_timer.daemon = True
        _changed_timer.start()


def _db(fn):
    def wrapped(*args, **kwargs):
        close_old_connections()
        try:
            return fn(*args, **kwargs)
        finally:
            close_old_connections()
    return wrapped


@_db
def _save(site, host, names, rows):
    """Upsert events; returns ids that still need a thumbnail."""
    from .models import ProtectEvent

    missing = []
    for row in rows:
        obj, _ = ProtectEvent.objects.update_or_create(
            event_id=row["event_id"],
            defaults={
                "site": site,
                "host": host,
                "camera_id": row["camera_id"],
                "camera_name": names.get(row["camera_id"], ""),
                "kinds": row["kinds"],
                "start": row["start"],
                "end": row["end"],
                "score": row["score"],
            },
        )
        if row["end"] is not None and obj.thumbnail is None:
            missing.append((row["event_id"], row["kinds"]))
    if rows:
        _changed()
    return missing


@_db
def _save_thumb(event_id, data):
    from .models import ProtectEvent

    if ProtectEvent.objects.filter(event_id=event_id).update(thumbnail=data):
        _changed()


@_db
def tables_ready():
    from django.db import connection

    from .models import ProtectEvent

    try:
        return ProtectEvent._meta.db_table in connection.introspection.table_names()
    except Exception:
        return False


@_db
def prune():
    from django.utils import timezone as djtz

    from .models import ProtectEvent

    return ProtectEvent.objects.filter(start__lt=djtz.now() - HISTORY).delete()[0]


_KIND_LABEL = {
    "person": "Person", "vehicle": "Vehicle", "package": "Package", "animal": "Animal",
    "smoke": "Smoke alarm", "co": "CO alarm", "baby": "Baby crying", "speaking": "Speaking",
}


def popup_title(kind, camera_name):
    if kind == "doorbell":
        return f"Someone's at the door ({camera_name})" if camera_name else "Someone's at the door"
    label = _KIND_LABEL.get(kind, kind.capitalize())
    return f"{label} at {camera_name}" if camera_name else f"{label} detected"


def _popup_settings(camera_id, kinds):
    """``(kind, ttl, sound, admins_only)`` for the first of ``kinds`` the camera pops up for, else None.

    One trip to the database thread, so a ring doesn't queue four.
    """
    wanted = set(popups.camera_kinds(camera_id))
    fire = [k for k in kinds if k in wanted]
    if not fire:
        return None
    return (fire[0], config.popup_seconds(), popups.camera_sound(camera_id, fire[0]),
            popups.camera_admins_only(camera_id))


async def _push_popup(camera_id, camera_name, ttl, kind="doorbell", sound=None, admins_only=False,
                      started=None):
    try:
        from bdh_sdk import alerts
    except ImportError:
        logger.info("%s on %s; bdh_sdk.alerts not available, no pop-up", kind, camera_name)
        return
    alert = alerts.Alert(
        app="cameras",
        key=f"doorbell:{camera_id}",
        title=popup_title(kind, camera_name),
        embed_url=f"/cameras/popup/{camera_id}/",
        ttl=ttl,
        sound=sound,
        admins_only=admins_only,
    )
    popups.prefetch_page()
    try:
        if hasattr(alerts, "apush"):
            await alerts.apush(alert)
        else:
            await asyncio.get_running_loop().run_in_executor(None, alerts.push, alert)
    except Exception:
        logger.exception("Camera pop-up failed")
        return
    popups.note_push(camera_id, kind, started.timestamp() if started else None)


def _without_av():
    """Let uiprotect import without PyAV (~130 MB on disk, ~16 MB RSS).

    uiprotect imports ``av`` at module level for talkback/streaming, which
    this app never uses, so its image leaves PyAV out (``[tool.bdh]
    pip_exclude`` in pyproject.toml).
    """
    try:
        import av  # noqa: F401
    except ImportError:
        import sys
        import types
        sys.modules.setdefault("av", types.ModuleType("av"))


class SiteWorker:
    def __init__(self, site):
        self.site = site["name"]
        self.host = site["host"]
        self._username = site["username"]
        self._password = site["password"]
        self.client = None
        self.camera_ids = set()
        self.names = {}
        # event_id -> kinds already popped up, so updates to an event don't pop up again.
        self._popped = {}
        self.loop = None
        self._db_pool = ThreadPoolExecutor(1, thread_name_prefix=f"cameras-db-{self.host}")
        self._thread = threading.Thread(
            target=self._run_thread, name=f"cameras-events-{self.host}", daemon=True,
        )

    @property
    def ready(self):
        return self.client is not None and self.loop is not None

    def start(self):
        self._thread.start()

    def _run_thread(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._task = loop.create_task(self._main())
        self.loop = loop
        try:
            loop.run_until_complete(self._task)
        except asyncio.CancelledError:
            pass
        finally:
            self.loop = None
            loop.close()
            self._db_pool.shutdown(wait=False)

    def stop(self):
        """Disconnect and end the worker's thread (returns without waiting)."""
        loop, task = self.loop, getattr(self, "_task", None)
        self.client = None
        if loop is not None and task is not None:
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass  # the loop already closed

    async def _in_db(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self._db_pool, fn, *args)

    async def _main(self):
        # The container starts workers before it migrates; wait for our table.
        for _ in range(TABLE_WAIT):
            if await self._in_db(tables_ready):
                break
            await asyncio.sleep(1)
        backoff = 10
        while True:
            client = None
            try:
                client = await self._connect()
                backoff = 10
                while True:
                    await asyncio.sleep(PRUNE_EVERY)
                    removed = await self._in_db(prune)
                    if removed:
                        logger.debug("Pruned %d old Protect events", removed)
                    await self._refresh_names(client)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Protect events worker for %s failed; retrying in %ss", self.host, backoff)
            finally:
                self.client = None
                if client is not None:
                    try:
                        await client.async_disconnect_ws()
                        await client.close_session()
                    except Exception:
                        pass
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 600)

    async def _connect(self):
        _without_av()
        from uiprotect import ProtectApiClient
        from uiprotect.data import ModelType

        client = ProtectApiClient(
            self.host, 443, self._username, self._password,
            verify_ssl=False, store_sessions=False,
            subscribed_models={ModelType.EVENT}, ignore_stats=True,
        )
        await client.update()
        await self._refresh_names(client)
        await self._backfill(client)
        client.subscribe_websocket(self._on_message)
        self.client = client
        logger.info("Protect events worker connected to %s (%d cameras)", self.host, len(self.names))
        return client

    async def _refresh_names(self, client):
        cams = client.bootstrap.cameras
        self.names = {cid: cam.name for cid, cam in cams.items()}
        self.camera_ids = set(self.names)

    async def _backfill(self, client):
        from uiprotect.data import EventType

        end = datetime.now(timezone.utc)
        raw = await client.get_events_raw(
            start=end - HISTORY, end=end,
            types=[EventType.RING, EventType.MOTION, EventType.SMART_DETECT, EventType.SMART_DETECT_LINE,
                   EventType.SMART_AUDIO_DETECT],
        )
        rows = [r for r in (normalize_raw(e) for e in raw) if r]
        missing = await self._in_db(_save, self.site, self.host, self.names, rows)
        await self._in_db(prune)
        await self._fetch_thumbs(client, missing)
        logger.info("Backfilled %d Protect events from %s", len(rows), self.host)

    async def _fetch_thumbs(self, client, missing):
        # Settings may hit the DB, so read them off the event loop.
        enabled = set(await self._in_db(config.enabled_event_kinds))
        for event_id, kinds in missing:
            if enabled.intersection(kinds):
                await self._fetch_thumb(client, event_id)

    async def _fetch_thumb(self, client, event_id):
        try:
            data = await client.get_event_thumbnail(event_id, width=THUMB_SIZE, retry_timeout=10)
        except Exception as err:
            logger.debug("Thumbnail %s failed: %s", event_id, err)
            return None
        if data:
            await self._in_db(_save_thumb, event_id, data)
        return data

    def _on_message(self, msg):
        event = msg.new_obj
        if event is None or _enum_value(getattr(event, "model", None)) != "event":
            return
        row = normalize_obj(event)
        if row is None:
            return
        asyncio.get_running_loop().create_task(self._handle(row))

    async def _handle(self, row):
        # The pop-up goes out first and its push runs alongside the save, so
        # a ring isn't held up by the event's database write.
        push = None
        try:
            push = await self._popup(row)
        except Exception:
            logger.exception("Camera pop-up for event %s failed", row["event_id"])
        try:
            missing = await self._in_db(_save, self.site, self.host, self.names, [row])
            if missing and self.client is not None:
                await self._fetch_thumbs(self.client, missing)
        except Exception:
            logger.exception("Failed to store Protect event %s", row["event_id"])
        finally:
            if push is not None:
                await push

    async def _popup(self, row):
        """Start popping up the camera for a fresh detection of a kind it is set to pop up for.

        Returns the push's task, or None. Smart detections often arrive as
        updates to an event that started as plain motion, so each kind pops up
        at most once per event; the kinds are claimed before any await so two
        quick updates to one event can't both pop up.
        """
        lag = (datetime.now(timezone.utc) - row["start"]).total_seconds()
        if lag >= POPUP_FRESH.total_seconds():
            return None
        popped = self._popped.get(row["event_id"], set())
        new = [k for k in popups.POPUP_KINDS if k in row["kinds"] and k not in popped]
        if not new:
            return None
        self._popped[row["event_id"]] = popped | set(new)
        while len(self._popped) > POPPED_MAX:
            del self._popped[next(iter(self._popped))]
        settings = await self._in_db(_popup_settings, row["camera_id"], new)
        if settings is None:
            return None
        kind, ttl, sound, admins_only = settings
        name = self.names.get(row["camera_id"], "")

        async def push():
            await _push_popup(row["camera_id"], name, ttl, kind, sound, admins_only, started=row["start"])
            total = (datetime.now(timezone.utc) - row["start"]).total_seconds()
            logger.info("%s pop-up for %s pushed %.1fs after the event started (Protect told us after %.1fs)",
                        kind, name or row["camera_id"], total, lag)
        return asyncio.get_running_loop().create_task(push())

    def submit(self, coro_fn):
        """Run ``coro_fn(client)`` on this worker's loop; returns a concurrent Future."""
        if not self.ready:
            raise WorkerUnavailable(self.host)
        client = self.client
        return asyncio.run_coroutine_threadsafe(coro_fn(client), self.loop)


def worker_for_camera(camera_id):
    for worker in _workers.values():
        if camera_id in worker.camera_ids:
            return worker
    return None


def worker_for_host(host):
    return _workers.get(host)


def available():
    """True when at least one site has a connected worker."""
    return any(w.ready for w in _workers.values())


def run(camera_id, coro_fn, timeout=TIMEOUT):
    """Run ``coro_fn(client)`` on the worker owning ``camera_id`` and wait (sync callers)."""
    worker = worker_for_camera(camera_id)
    if worker is None:
        raise WorkerUnavailable(camera_id)
    return worker.submit(coro_fn).result(timeout)


def thumbnail(event_id, host, camera_id, timeout=TIMEOUT):
    """Fetch (and store) a missing thumbnail through the owning worker."""
    worker = worker_for_host(host) or worker_for_camera(camera_id)
    if worker is None:
        raise WorkerUnavailable(host)
    return worker.submit(lambda client: worker._fetch_thumb(client, event_id)).result(timeout)


_SKIP_COMMANDS = {
    "test", "migrate", "makemigrations", "collectstatic", "shell", "check",
    "hub_smoke", "showmigrations", "createsuperuser", "dbshell", "sqlmigrate",
}


def _is_runtime(path):
    """``python -m bdh_sdk.runtime`` (the app's container) runs ``bdh_sdk/runtime/__main__.py``."""
    parts = path.replace("\\", "/").split("/")
    return parts[-3:] == ["bdh_sdk", "runtime", "__main__.py"]


def should_start(argv=None):
    """Start only in the server process (the app container, Daphne, or runserver's child)."""
    if os.environ.get("BDH_CAMERAS_EVENTS", "").lower() in ("0", "false", "off", "no"):
        return False
    return is_server(argv)


def is_server(argv=None):
    """True in the server process, whether or not the events workers are on."""
    argv = sys.argv if argv is None else argv
    if argv and _is_runtime(argv[0]):
        return True
    prog = os.path.basename(argv[0]) if argv else ""
    if "daphne" in prog:
        return True
    if len(argv) > 1 and prog in ("manage.py", "django-admin", "__main__.py"):
        if argv[1] == "runserver":
            return os.environ.get("RUN_MAIN") == "true" or "--noreload" in argv
        return False
    return False


def start():
    """Start one worker per Protect site with a local account (idempotent)."""
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
        try:
            sites = config.protect_sites()
        except Exception:
            logger.exception("Could not read Protect sites; events worker not started")
            return
        for site in sites:
            if not (site.get("username") and site.get("password")):
                continue
            worker = SiteWorker(site)
            _workers[site["host"]] = worker
            worker.start()
        if not _workers:
            logger.info("No Protect accounts configured; camera events are off")


def restart():
    """Stop the workers and start them again from the current NVR list.

    Only when they were started (so not in tests or management commands).
    """
    global _started
    with _start_lock:
        if not _started:
            return
        old = list(_workers.values())
        _workers.clear()
        _started = False
    for worker in old:
        worker.stop()
    start()
