"""Coalesce work within one step. Never share results across authorization boundaries."""

import io
import logging
import socket
import time
from collections import Counter, OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial, wraps
from threading import Condition, Lock
from urllib.parse import urlsplit

import urllib3

from services import artist_web as web
from services.project_media import automatic_photo_path


LOG = logging.getLogger(__name__)
_MAX_GETS = 4
_PER_HOST = 2
_MAX_PHOTOS = 2
_RETRY_DELAY = 0.1
_MAX_WAIT = 1.0
# Keep only a bounded amount of normalized JPEG data for check-then-stage.
_CACHE_BYTES = 16 * 1024 * 1024
_workers = ThreadPoolExecutor(max_workers=_MAX_GETS, thread_name_prefix='artist-get')
_transient = (web.TemporaryFetchError, ConnectionError, TimeoutError,
              urllib3.exceptions.TimeoutError, urllib3.exceptions.ProtocolError)


class _Unavailable(TimeoutError):
    """No GET can be admitted within this phase's budget."""


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise _Unavailable('artist fetch budget exhausted')
    return seconds


class _Traffic:
    """Process-wide limits shared by pages, images and parallel projects.

    Only scheduling state crosses phase boundaries. Reserve before submitting
    so a slow site cannot fill the pool's queue or occupy workers while idle.
    """
    def __init__(self):
        self.changed = Condition()
        self.active = Counter()
        self.images = 0
        self.cooldown = {}

    def submit(self, host, deadline, load, *, image):
        with self.changed:
            while True:
                remaining = _remaining(deadline)
                wait = self.cooldown.get(host, 0) - time.monotonic()
                if wait >= remaining or wait > _MAX_WAIT:
                    # Never shorten Retry-After to fit a caller's budget.
                    raise _Unavailable('site temporarily unavailable')
                if wait > 0:
                    self.changed.wait(wait)
                elif (self.active[host] >= _PER_HOST or sum(self.active.values()) >= _MAX_GETS
                      or (image and self.images >= _MAX_PHOTOS)):
                    self.changed.wait(remaining)
                else:
                    self.active[host] += 1
                    self.images += image
                    break
        try:
            return _workers.submit(self._run, host, load, image)
        except BaseException:
            self._release(host, image, 0)
            raise

    def _run(self, host, load, image):
        delay = 0
        try:
            return load()
        except web.TemporaryFetchError as exc:
            delay = max(exc.retry_after or 0, _RETRY_DELAY if exc.status == 429 else 0)
            raise
        finally:
            # A timed-out caller cannot free a slot while DNS/HTTP is still running.
            self._release(host, image, delay)

    def _release(self, host, image, delay):
        with self.changed:
            if delay:
                now = time.monotonic()
                self.cooldown = {h: t for h, t in self.cooldown.items() if t > now}
                self.cooldown[host] = max(self.cooldown.get(host, 0), now + delay)
            self.images -= image
            self.active[host] -= 1
            if not self.active[host]:
                del self.active[host]
            self.changed.notify_all()


_traffic = _Traffic()


class Batch:
    """One authorization phase. The absolute monotonic deadline covers all official GETs."""

    def __init__(self, *, budget_seconds=60, deadline=None):
        self.deadline = time.monotonic() + budget_seconds if deadline is None else deadline
        self._lock = Lock()
        self._jobs = {}
        self._temporary = set()
        self._photos = OrderedDict()
        self._bytes = 0
        self.counts = Counter()

    def temporary(self, url, *, image=False):
        """Did this phase fail to obtain this exact resource due to an outage?"""
        with self._lock:
            return ('image' if image else 'page', url) in self._temporary

    def _once(self, kind, key, read):
        with self._lock:
            job = self._jobs.get((kind, key))
            leader = job is None
            if leader:
                job = self._jobs[kind, key] = Future()
            else:
                self.counts['reuse'] += 1
        if not leader:
            return job.result(timeout=_remaining(self.deadline))
        try:
            result = read()
        except BaseException as exc:
            job.set_exception(exc)
            raise
        job.set_result(result)
        return result

    def _attempt(self, kind, url, retry):
        _remaining(self.deadline)
        with self._lock:
            self.counts[kind] += 1
            if retry:
                self.counts['retry'] += 1
        start = time.monotonic()
        try:
            if kind == 'page':
                return web.Page(url)
            data = web.fetch(url, image=True)
            with self._lock:
                self.counts['image_bytes'] += len(data)
            _remaining(self.deadline)
            try:
                return web.clean_photo(data)
            except _transient as exc:
                # Local decode errors must never trigger another download.
                raise ValueError('photo processing failed') from exc
        except socket.gaierror as exc:
            if exc.errno == socket.EAI_AGAIN:
                raise ConnectionError('temporary DNS failure') from exc
            raise
        except web.TemporaryFetchError as exc:
            with self._lock:
                self.counts['429' if exc.status == 429 else '5xx'] += 1
            raise
        finally:
            with self._lock:
                self.counts[kind + '_ms'] += round((time.monotonic() - start) * 1000)

    def _get(self, kind, url):
        host = urlsplit(url).hostname
        for retry in (False, True):
            try:
                attempt = partial(self._attempt, kind, url, retry)
                request = _traffic.submit(host, self.deadline, attempt, image=kind == 'image')
                result = request.result(timeout=_remaining(self.deadline))
                _remaining(self.deadline)
                return result
            except _transient as exc:
                # Retry only a failed GET. The host gate also enforces any
                # longer server delay, without reserving a worker during it.
                if retry or isinstance(exc, _Unavailable):
                    raise
                delay = _RETRY_DELAY
                if isinstance(exc, web.TemporaryFetchError):
                    if exc.status not in (429, 500, 502, 503, 504):
                        raise
                    delay = max(delay, exc.retry_after or 0)
                if delay > _MAX_WAIT or time.monotonic() + delay >= self.deadline:
                    raise
                time.sleep(delay)

    @contextmanager
    def _resource(self, kind, url):
        # Only official resources can trigger a site-outage notice. Storage
        # and paid searches have separate failure handling and never retry here.
        try:
            _remaining(self.deadline)
            yield
            _remaining(self.deadline)
        except _transient:
            with self._lock:
                if (kind, url) not in self._temporary:
                    self._temporary.add((kind, url))
                    self.counts['temporary'] += 1
            raise

    def discover(self, names):
        with self._lock:
            self.counts['search_batches'] += 1
        return web.discover(names)

    def page(self, url):
        try:
            with self._resource('page', url):
                return self._once('page', url, lambda: self._get('page', url))
        except Exception:
            return None

    def path(self, url, *, stage=False):
        # The producer can stage directly even when this JPEG exceeds the
        # cache budget or another concurrent photo evicts it before upload.
        raw = None

        def read():
            nonlocal raw
            raw = self._get('image', url)
            path = automatic_photo_path(raw)
            with self._lock:
                if path not in self._photos and len(raw) <= _CACHE_BYTES:
                    while self._bytes + len(raw) > _CACHE_BYTES:
                        _, oldest = self._photos.popitem(last=False)
                        self._bytes -= len(oldest)
                    self._photos[path] = raw
                    self._bytes += len(raw)
            return path

        with self._resource('image', url):
            path = self._once('image', url, read)
        if stage:
            self._once('upload', path, lambda: self._stage(url, path, raw))
        return path

    def _stage(self, url, path, raw):
        with self._lock:
            cached = self._photos.pop(path, None)
            if cached is not None:
                self._bytes -= len(cached)
                raw = cached
        if raw is None:
            # An evicted JPEG must still match the approved content hash.
            with self._resource('image', url):
                raw = self._get('image', url)
            if automatic_photo_path(raw) != path:
                raise ValueError('automatic image changed before upload')
        _remaining(self.deadline)
        with self._lock:
            self.counts['upload'] += 1
        self._upload(raw, path)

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
