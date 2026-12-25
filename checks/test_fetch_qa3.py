"""Offline 2025 fictional press sites. Exercise Batch and real page parsing."""
import logging
import socket
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from unittest.mock import Mock

import pytest
import urllib3

from services import artist_fetch as fetch, artist_web as web
from services.artist_fetch import Batch, phase
from services.project_media import automatic_photo_path


SITE = 'https://press2025.invalid'
PAGE = SITE + '/news'
PHOTO = SITE + '/group.jpg'
HTML = '<title>架空星組公式</title><p>2025年の架空公演</p>'.encode()


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail('only mocked traffic is allowed')

    monkeypatch.setattr(socket, 'getaddrinfo', blocked)
    monkeypatch.setattr(socket.socket, 'connect', blocked)
    monkeypatch.setattr(web, 'fetch', blocked)
    monkeypatch.setattr(web, 'discover', blocked)
    monkeypatch.setattr(Batch, '_upload', staticmethod(blocked))
    # Keep a simulated server's Retry-After scoped to its own test.
    monkeypatch.setattr(fetch, '_traffic', fetch._Traffic())


@pytest.mark.parametrize('error', [
    TimeoutError(), ConnectionResetError(), socket.gaierror(socket.EAI_AGAIN, 'temporary'),
    urllib3.exceptions.ProtocolError('interrupted'),
    web.TemporaryFetchError(500), web.TemporaryFetchError(502),
    web.TemporaryFetchError(503), web.TemporaryFetchError(504),
])
def test_only_failed_get_retries_and_all_waiters_share_recovery(monkeypatch, error):
    get = Mock(side_effect=[error, HTML])
    monkeypatch.setattr(web, 'fetch', get)
    batch = Batch()
    with ThreadPoolExecutor(max_workers=8) as pool:
        pages = list(pool.map(batch.page, [PAGE] * 16))
    assert pages[0] is not None and all(p is pages[0] for p in pages)
    assert not batch.temporary(PAGE)
    assert batch.counts['page'] == get.call_count == 2
    assert batch.counts['retry'] == 1 and batch.counts['reuse'] == 15


@pytest.mark.parametrize('error', [
    ValueError('bad response'), socket.gaierror(socket.EAI_NONAME, 'no such host'),
    urllib3.exceptions.SSLError('certificate'), b'\xff',
])
def test_invalid_evidence_is_not_a_transient_failure(monkeypatch, error):
    get = Mock(side_effect=[error, HTML])
    monkeypatch.setattr(web, 'fetch', get)
    batch = Batch()
    assert batch.page(PAGE) is None and batch.page(PAGE) is None
    assert not batch.temporary(PAGE)
    assert get.call_count == 1 and not batch.counts['retry']
    assert Batch().page(PAGE) is not None and get.call_count == 2


@pytest.mark.parametrize('status', [429, 503])
def test_server_backoff_before_retry(monkeypatch, status):
    attempts = []

    def get(url):
        attempts.append(time.monotonic())
        if len(attempts) == 1:
            raise web.TemporaryFetchError(status, retry_after=0.16)
        return HTML

    monkeypatch.setattr(web, 'fetch', get)
    batch = Batch()
    assert batch.page(PAGE) is not None and not batch.temporary(PAGE)
    assert len(attempts) == 2 and attempts[1] - attempts[0] >= 0.16
    assert batch.counts['429' if status == 429 else '5xx'] == 1


def test_long_retry_after_defers_site_across_phases_and_media(monkeypatch):
    get = Mock(side_effect=[web.TemporaryFetchError(429, retry_after=3600), HTML])
    monkeypatch.setattr(web, 'fetch', get)
    first = Batch()
    assert first.page(PAGE) is None and first.temporary(PAGE)
    assert not first.counts['retry']
    second = Batch()
    alias = 'https://PRESS2025.invalid:443/photo.jpg'
    with pytest.raises(TimeoutError):
        second.path(alias, stage=True)
    assert second.temporary(alias, image=True) and not second.temporary(alias)
    assert not second.counts['image'] and get.call_count == 1
    assert second.page('https://independent.invalid/news') is not None
    assert get.call_count == 2


def test_retry_must_fit_remaining_budget(monkeypatch):
    get = Mock(side_effect=[web.TemporaryFetchError(503, retry_after=0.8), HTML])
    monkeypatch.setattr(web, 'fetch', get)
    batch = Batch(budget_seconds=0.25)
    assert batch.page(PAGE) is None and batch.temporary(PAGE)
    assert get.call_count == 1 and not batch.counts['retry']


def test_deadline_blocks_start_and_old_success(monkeypatch):
    get = Mock(return_value=HTML)
    monkeypatch.setattr(web, 'fetch', get)
    batch = Batch()
    assert batch.page(PAGE) is not None
    batch.deadline = time.monotonic() - 1
    assert batch.page(PAGE) is None and batch.temporary(PAGE)
    with pytest.raises(TimeoutError):
        batch.path(PHOTO, stage=True)
    assert batch.temporary(PHOTO, image=True) and get.call_count == 1
    expired = Batch(deadline=batch.deadline)
    assert expired.page(PAGE) is None and not expired.counts['page']


def test_timed_out_gets_still_occupy_host_slots_and_cannot_stage(monkeypatch):
    entered = [Event(), Event()]
    release = Event()
    calls = []
    lock = Lock()
    clean = Mock(return_value=b'2025')
    upload = Mock()

    def slow(url, image=False):
        with lock:
            calls.append(url)
        if url in (PAGE, PHOTO):
            entered[int(image)].set()
            assert release.wait(5)
        return HTML

    monkeypatch.setattr(web, 'fetch', slow)
    monkeypatch.setattr(web, 'clean_photo', clean)
    monkeypatch.setattr(Batch, '_upload', staticmethod(upload))
    with ThreadPoolExecutor(max_workers=3) as pool:
        batch = Batch(budget_seconds=0.3)
        page = pool.submit(batch.page, PAGE)
        photo = pool.submit(batch.path, PHOTO, stage=True)
        follower = pool.submit(batch.path, PHOTO, stage=True)
        try:
            assert all(signal.wait(2) for signal in entered)
            assert page.result(timeout=2) is None
            for job in (photo, follower):
                with pytest.raises(TimeoutError):
                    job.result(timeout=2)
                assert job.done()
            assert batch.temporary(PAGE) and batch.temporary(PHOTO, image=True)
            assert not batch.counts['retry']
            waiting = Batch(budget_seconds=0.05)
            other = 'https://PRESS2025.invalid:443/other'
            assert waiting.page(other) is None and waiting.temporary(other)
            assert not waiting.counts['page'] and sorted(calls) == sorted([PAGE, PHOTO])
            assert Batch().page('https://other.invalid/press') is not None
        finally:
            release.set()
    assert Batch().page(PAGE + '/fresh') is not None
    clean.assert_not_called()
    upload.assert_not_called()


def test_global_and_per_site_cap_across_batches(monkeypatch):
    lock = Lock()
    active = Counter()
    peak = Counter()

    def get(url):
        site = url.split('/')[2]
        with lock:
            active[site] += 1
            peak[site] = max(peak[site], active[site])
            peak['all'] = max(peak['all'], sum(active.values()))
        time.sleep(0.02)
        with lock:
            active[site] -= 1
        return HTML

    monkeypatch.setattr(web, 'fetch', get)
    urls = [f'https://site{i % 3}.invalid/2025/{i}' for i in range(30)]
    with ThreadPoolExecutor(max_workers=12) as pool:
        assert all(pool.map(lambda url: Batch().page(url), urls))
    assert 2 <= peak['all'] <= 4
    assert all(peak[f'site{i}.invalid'] <= 2 for i in range(3))


def test_27_performers_separate_outage_from_invalid_evidence(monkeypatch):
    urls = [f'{SITE}/2025/{i}' for i in range(27)]

    def get(url):
        if url == urls[0]:
            raise TimeoutError()
        if url == urls[1]:
            raise ValueError('unacceptable response')
        return HTML

    monkeypatch.setattr(web, 'fetch', get)
    batch = Batch()
    with ThreadPoolExecutor(max_workers=8) as pool:
        pages = list(pool.map(batch.page, urls))
    assert pages[:2] == [None, None] and all(pages[2:])
    assert [url for url in urls if batch.temporary(url)] == urls[:1]
    assert batch.counts['temporary'] == batch.counts['retry'] == 1
    assert batch.counts['page'] == 28 and not batch.counts['search_batches']


def test_exhausted_photo_retry_does_not_taint_page_or_later_phase(monkeypatch):
    get = Mock(side_effect=[ConnectionError(), TimeoutError(), HTML, b'new 2025 photo'])
    monkeypatch.setattr(web, 'fetch', get)
    monkeypatch.setattr(web, 'clean_photo', lambda raw: raw)
    batch = Batch()
    for _ in range(2):
        with pytest.raises(TimeoutError):
            batch.path(PHOTO)
    assert get.call_count == 2 and batch.temporary(PHOTO, image=True)
    assert batch.page(PHOTO) is not None and not batch.temporary(PHOTO)
    later = Batch()
    assert later.path(PHOTO) == automatic_photo_path(b'new 2025 photo')
    assert not later.temporary(PHOTO, image=True) and get.call_count == 4


def test_check_then_stage_and_changed_phase(monkeypatch, caplog):
    raw = b'fictional 2025 photo'
    get = Mock(side_effect=[HTML, raw, HTML + b'<p>withdrawn</p>', b'changed'])
    put = Mock()
    monkeypatch.setattr(web, 'fetch', get)
    monkeypatch.setattr(web, 'clean_photo', lambda data: data)
    monkeypatch.setattr(Batch, '_upload', staticmethod(put))

    @phase
    def check(stage, *, batch):
        page = batch.page(PAGE)
        path = batch.path(PHOTO)
        with ThreadPoolExecutor(max_workers=6) as pool:
            assert list(pool.map(lambda _: batch.path(PHOTO, stage=stage), range(12))) == [path] * 12
        return page, path, batch.counts

    with caplog.at_level(logging.INFO, logger=fetch.__name__):
        first, original, counts = check(True)
        later, changed, _ = check(False)
    assert get.call_count == 4 and first is not later and 'withdrawn' in later.text
    assert original == automatic_photo_path(raw) and original != changed
    assert counts['image_bytes'] == len(raw)
    assert counts['image'] == counts['upload'] == 1
    put.assert_called_once_with(raw, original)
    assert 'artist phase=check' in caplog.text
    assert 'press2025' not in caplog.text and original not in caplog.text


def test_evicted_image_must_match_approved_hash(monkeypatch):
    monkeypatch.setattr(fetch, '_CACHE_BYTES', 4)
    get = Mock(side_effect=[b'old1', b'old2', b'new1'])
    monkeypatch.setattr(web, 'fetch', get)
    monkeypatch.setattr(web, 'clean_photo', lambda raw: raw)
    batch = Batch()
    assert batch.path(PHOTO) == automatic_photo_path(b'old1')
    batch.path(PHOTO + '?v=2')
    with pytest.raises(ValueError, match='changed'):
        batch.path(PHOTO, stage=True)
    assert get.call_count == 3 and not batch.temporary(PHOTO, image=True)


def test_no_auto_retry_of_search_decode_or_upload(monkeypatch):
    paid = Mock(side_effect=TimeoutError())
    get = Mock(return_value=b'photo')
    clean = Mock(side_effect=[ValueError('bad data'), b'clean'])
    put = Mock(side_effect=ConnectionError())
    monkeypatch.setattr(web, 'discover', paid)
    monkeypatch.setattr(web, 'fetch', get)
    monkeypatch.setattr(web, 'clean_photo', clean)
    monkeypatch.setattr(Batch, '_upload', staticmethod(put))
    batch = Batch()
    with pytest.raises(TimeoutError):
        batch.discover(['架空星組'])
    with pytest.raises(ValueError):
        batch.path(PHOTO, stage=True)
    assert not batch.temporary(PHOTO, image=True)
    for _ in range(2):
        with pytest.raises(ConnectionError):
            batch.path(PHOTO + '?v=2', stage=True)
    assert not batch.temporary(PHOTO + '?v=2', image=True)
    assert paid.call_count == put.call_count == 1
    assert get.call_count == clean.call_count == 2 and not batch.counts['retry']


@pytest.mark.parametrize('status', [501, 505])
def test_unsupported_server_response_does_not_get_automatic_retry(monkeypatch, status):
    get = Mock(side_effect=[web.TemporaryFetchError(status), HTML])
    monkeypatch.setattr(web, 'fetch', get)
    batch = Batch()
    assert batch.page(PAGE) is None and batch.temporary(PAGE)
    assert not batch.counts['retry'] and get.call_count == 1


def test_rate_limited_photo_retries_only_the_download(monkeypatch):
    get = Mock(side_effect=[HTML, web.TemporaryFetchError(429), b'photo'])
    clean = Mock(return_value=b'normalized 2025 photo')
    put = Mock()
    monkeypatch.setattr(web, 'fetch', get)
    monkeypatch.setattr(web, 'clean_photo', clean)
    monkeypatch.setattr(Batch, '_upload', staticmethod(put))
    batch = Batch()
    page = batch.page(PAGE)
    for _ in range(2):
        assert batch.path(PHOTO, stage=True) == automatic_photo_path(clean.return_value)
    assert page is not None and batch.page(PAGE) is page
    assert not batch.temporary(PHOTO, image=True)
    assert get.call_count == 3 and batch.counts['image'] == 2
    assert batch.counts['retry'] == batch.counts['429'] == 1
    clean.assert_called_once_with(b'photo')
    put.assert_called_once_with(clean.return_value, automatic_photo_path(clean.return_value))


def test_simultaneous_decodes_are_bounded_without_blocking_pages(monkeypatch):
    entered = [Event(), Event()]
    release = Event()

    def decode(raw):
        entered[int(raw)].set()
        assert release.wait(5)
        return raw

    def get(url, image=False):
        return url[-1:].encode() if image else HTML

    monkeypatch.setattr(web, 'fetch', get)
    monkeypatch.setattr(web, 'clean_photo', decode)
    with ThreadPoolExecutor(max_workers=2) as pool:
        images = [pool.submit(Batch().path, f'https://site{i}.invalid/2025/{i}') for i in range(2)]
        try:
            assert all(signal.wait(2) for signal in entered)
            third = Batch(budget_seconds=0.05)
            with pytest.raises(TimeoutError):
                third.path(PHOTO)
            assert third.temporary(PHOTO, image=True) and not third.counts['image']
            assert Batch().page(PAGE) is not None
        finally:
            release.set()
        assert [job.result() for job in images] == [automatic_photo_path(raw) for raw in (b'0', b'1')]


def test_transient_looking_decode_failure_is_not_retried(monkeypatch):
    get = Mock(return_value=b'2025 photo')
    clean = Mock(side_effect=TimeoutError())
    monkeypatch.setattr(web, 'fetch', get)
    monkeypatch.setattr(web, 'clean_photo', clean)
    batch = Batch()
    with pytest.raises(ValueError, match='processing'):
        batch.path(PHOTO, stage=True)
    assert not batch.temporary(PHOTO, image=True)
    assert get.call_count == clean.call_count == 1 and not batch.counts['retry']


def test_immediate_stage_needs_no_second_get_when_cache_is_full(monkeypatch):
    monkeypatch.setattr(fetch, '_CACHE_BYTES', 4)
    get = Mock(return_value=b'fictional 2025 photo')
    put = Mock()
    monkeypatch.setattr(web, 'fetch', get)
    monkeypatch.setattr(web, 'clean_photo', lambda raw: raw)
    monkeypatch.setattr(Batch, '_upload', staticmethod(put))
    batch = Batch()
    path = batch.path(PHOTO, stage=True)
    assert batch.path(PHOTO, stage=True) == path == automatic_photo_path(get.return_value)
    get.assert_called_once_with(PHOTO, image=True)
    put.assert_called_once_with(get.return_value, path)


@pytest.mark.parametrize('image_outage', [False, True])
def test_approval_distinguishes_outage_recovery_and_revocation(monkeypatch, image_outage):
    from checks.test_artist_automation import photo
    from checks.test_artist_evidence import NAME, URL, PHOTO as GROUP, evidence, page_html
    from services import artist_automation as auto

    body = page_html().encode()
    original = photo()
    changed = page_html(grant=evidence()['permission_quote'] + '本画像の使用は一切おやめください。')
    responses = [body, original]
    if image_outage:
        responses.append(body)
    responses.extend([TimeoutError(), TimeoutError(), body, original, changed.encode()])
    get = Mock(side_effect=responses)
    monkeypatch.setattr(web, 'fetch', get)
    initial = Batch()
    record = auto._check(evidence(), True, batch=initial)
    path = record['path'] = initial.path(record['photo'])

    outage = Batch()
    assert auto.approved_path(NAME, path, record, batch=outage) == (False, auto._TEMPORARY)
    assert outage.temporary(URL) is not image_outage
    assert outage.temporary(GROUP, image=True) is image_outage
    assert auto.approved_path(NAME, path, record, batch=Batch()) == (True, '')
    withdrawn = Batch()
    assert auto.approved_path(NAME, path, record, batch=withdrawn) == (False, web.RIGHTS_HOLD)
    assert not withdrawn.temporary(URL) and not withdrawn.counts['image']
    assert get.call_count == len(responses)
