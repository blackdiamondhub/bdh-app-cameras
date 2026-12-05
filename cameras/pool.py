"""A small thread pool that degrades instead of failing when no thread can start.

The app container has a pid limit (128). A burst of page loads used to have
every request start its own pools, so the container ran out of threads and
requests failed with "can't start new thread" (#118 stress run). This pool:

- never runs more than ``max_workers`` threads, however many callers share it;
- runs the work in the caller's thread when it can't start its first thread,
  so a full container gets slower rather than returning errors.

Work is queued only once a thread exists to run it, so nothing runs twice.
"""
import logging
import queue
import threading
from concurrent.futures import Future

logger = logging.getLogger(__name__)


def _run(future, fn, args, kwargs):
    if not future.set_running_or_notify_cancel():
        return
    try:
        future.set_result(fn(*args, **kwargs))
    except BaseException as err:  # handed to whoever waits on the future
        future.set_exception(err)


class Pool:
    def __init__(self, max_workers, thread_name_prefix="pool"):
        self.max_workers = max(1, int(max_workers))
        self._name = thread_name_prefix
        self._queue = queue.SimpleQueue()
        self._threads = []
        self._lock = threading.Lock()
        self.inline = 0  # calls run in the caller because no thread could start

    def submit(self, fn, /, *args, **kwargs):
        """Queue ``fn``; with no thread at all, run it in the caller."""
        future = self.try_submit(fn, *args, **kwargs)
        if future is None:
            self.inline += 1
            future = Future()
            _run(future, fn, args, kwargs)
        return future

    def try_submit(self, fn, /, *args, **kwargs):
        """Queue ``fn`` and return its Future, or None (nothing queued) when
        the pool has no thread and can't start one. The caller decides what
        to do then, e.g. run it inline within its own deadline."""
        with self._lock:
            self._threads = [t for t in self._threads if t.is_alive()]
            if len(self._threads) < self.max_workers:
                thread = threading.Thread(target=self._work, daemon=True,
                                          name=f"{self._name}-{len(self._threads)}")
                try:
                    thread.start()
                    self._threads.append(thread)
                except RuntimeError as err:  # out of threads
                    if not self._threads:
                        logger.warning("%s: no thread available (%s)", self._name, err)
                        return None
            future = Future()
            self._queue.put((future, fn, args, kwargs))
            return future

    def map(self, fn, *iterables):
        futures = [self.submit(fn, *args) for args in zip(*iterables)]
        return [f.result() for f in futures]

    def _work(self):
        while True:
            item = self._queue.get()
            if item is None:
                return
            _run(*item)

    def shutdown(self, wait=True):
        with self._lock:
            threads, self._threads = self._threads, []
        for _ in threads:
            self._queue.put(None)
        if wait:
            for thread in threads:
                thread.join()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.shutdown(wait=True)
        return False

    def thread_count(self):
        with self._lock:
            return sum(t.is_alive() for t in self._threads)
