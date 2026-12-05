import logging
import os
from pathlib import Path

from django.apps import AppConfig

logger = logging.getLogger(__name__)

# Left in the data dir by 2.8.0b20's blur trial (#118), which b21 removed.
TRIAL_FILES = ("cameras-trial.json", "cameras-trial-reports.jsonl", "cameras-trial.lock")
TRIAL_TEMP_GLOB = ".cameras-trial.*.tmp"


def remove_trial_files():
    """Delete the b20 trial's store, reports, lock and temp files, if any."""
    data = Path(os.environ.get("BDH_DATA_DIR", "/data"))
    paths = [data / name for name in TRIAL_FILES]
    try:
        paths += list(data.glob(TRIAL_TEMP_GLOB))
    except OSError:
        pass
    for path in paths:
        try:
            path.unlink()
            logger.info("Removed %s (the #118 trial is over)", path)
        except FileNotFoundError:
            pass
        except OSError as err:
            logger.warning("Couldn't remove %s: %s", path, err)


class BdlCamerasConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'cameras'

    def ready(self):
        from . import events, popups, views

        if events.is_server():
            # Also with BDH_CAMERAS_EVENTS off (review of c50d394, item 4).
            remove_trial_files()
        if events.should_start():
            events.start()
            popups.start()
            views.start_stream_keeper()
