"""Coalesce work within one step. Never share results across authorization boundaries."""

import io
import logging
import time
from collections import Counter
from concurrent.futures import Future
from functools import wraps
from threading import BoundedSemaphore, Lock

import urllib3

from services import artist_web as web
from services.project_media import automatic_photo_path


LOG = logging.getLogger(__name__)
# Bound decoded images and HTML requests across simultaneous LINE jobs.
_io_slots = BoundedSemaphore(4)
_photo_slots = BoundedSemaphore(2)
_transient = (ConnectionError, TimeoutError, urllib3.exceptions.TimeoutError,
              urllib3.exceptions.ProtocolError)


class Batch:
    def __init__(self):
        self._lock = Lock()
        self._jobs = {}
        self.counts = Counter()

    def _once(self, kind, key, read):
        with self._lock:
            job = self._jobs.get((kind, key))
            leader = job is None
            if leader:
                job = self._jobs[kind, key] = Future()
                self.counts[kind] += 1
            else:
                self.counts['reuse'] += 1
        if not leader:
            return job.result()
        try:
            result = read()
        except BaseException as exc:
            job.set_exception(exc)
            raise
        job.set_result(result)
        return result

    def _get(self, kind, load):
        # Only retry a failed idempotent GET. Never retry a denial, bad
        # response, paid search, upload or entire performer batch.
        with _io_slots:
            try:
                return load()
            except _transient:
                with self._lock:
                    self.counts['retry'] += 1
                    self.counts[kind] += 1
                return load()

    def discover(self, names):
        with self._lock:
            self.counts['search_batches'] += 1
        return web.discover(names)

    def page(self, url):
        try:
            return self._once('page', url, lambda: self._get('page', lambda: web.Page(url)))
        except Exception:
            return None

    def path(self, url, *, stage=False):
        def read():
            with _photo_slots:
                data = self._get('image', lambda: web.fetch(url, image=True))
                raw = web.clean_photo(data)
                path = automatic_photo_path(raw)
                if stage:
                    self._once('upload', path, lambda: self._upload(raw, path))
                return path
        return self._once('image', url, read)

    @staticmethod
    def _upload(raw, path):
        from database import upload_image_to_supabase
        if upload_image_to_supabase(io.BytesIO(raw), path) != path:
            raise ValueError('automatic image upload failed')


def phase(function):
    """Expire in-flight work after each step. Log no URLs, names or keys."""
    @wraps(function)
    def run(*args, **kwargs):
        start = time.monotonic()
        batch = Batch()
        try:
            return function(*args, **kwargs, batch=batch)
        finally:
            if batch.counts:
                LOG.info("artist phase=%s counts=%s elapsed_ms=%d", function.__name__,
                         dict(batch.counts), (time.monotonic() - start) * 1000)
    return run
