"""Offline 2025 fictional shows. Private SQLite only, in-process ASGI GET, no sends."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from urllib.parse import urlsplit
import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from bot import main, private_delivery_api as api
from checks.test_artist_automation import database_mock, offline
from checks.test_preview_provenance import PAIR, page_html, verified
from services import private_delivery as store, project_previews as pp


@pytest.fixture
def private(tmp_path, monkeypatch):
    now = [1736553600]  # 2025-01-11 UTC
    monkeypatch.setattr(store, 'time', lambda: now[0])
    monkeypatch.setenv('EVENT_DELIVERY_DIR', str(tmp_path))
    monkeypatch.setenv('EVENT_DELIVERY_ORIGIN', 'https://images.invalid/')
    return now


@pytest.fixture
def images():
    return {role: data for name, original in PAIR.items()
            for role, data in ((name, original), (name + '_preview', main.build_preview_png(original)))}


def stage(images, scope='draft:2025', pid=0, version='1', settings=None):
    ticket = store.begin(pid, version, images, scope, settings=settings)
    return ticket, {role: ticket.put(role, data) for role, data in images.items()}


def token(url):
    return url.rsplit('/', 1)[1].removesuffix('.png')


def states():
    with store._db() as db:
        return dict(db.execute('SELECT generation,state FROM batches'))


def app():
    instance = FastAPI()
    instance.include_router(api.router)
    return instance


def test_off_unless_explicit_and_complete(monkeypatch, tmp_path, images):
    for name in ('EVENT_DELIVERY_DIR', 'EVENT_DELIVERY_ORIGIN'):
        monkeypatch.delenv(name, raising=False)
    assert not store.configured() and store.collect() == 0
    store.validate_pair(images)
    with TestClient(app()) as client:
        assert client.get('/delivery/' + 'a' * 64 + '.png').status_code == 404
    with pytest.raises(store.DeliveryError):
        stage(images)
    monkeypatch.setenv('EVENT_DELIVERY_DIR', str(tmp_path))
    with pytest.raises(store.DeliveryError):
        store.configured()
    monkeypatch.delenv('EVENT_DELIVERY_DIR')
    monkeypatch.setenv('EVENT_DELIVERY_ORIGIN', 'https://images.invalid')
    with pytest.raises(store.DeliveryError):
        store.configured()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('origin', ['', 'http://images.invalid', 'https://images.invalid/?token=x',
                                    'https://user@images.invalid', 'https://images.invalid#bad',
                                    'https://images.invalid:0', 'https://images.invalid:65536'])
def test_malformed_origin_fails_closed(private, monkeypatch, origin):
    monkeypatch.setenv('EVENT_DELIVERY_ORIGIN', origin)
    with pytest.raises(store.DeliveryError):
        store.configured()


def test_private_area_does_not_follow_foreign_files(private, images, tmp_path):
    images_dir = tmp_path / 'manual'
    images_dir.mkdir()
    photo = images_dir / 'artist.png'
    photo.write_bytes(PAIR['grid'])
    (tmp_path / 'event-delivery-v1').symlink_to(images_dir, target_is_directory=True)
    with pytest.raises(store.DeliveryError):
        stage(images)
    assert list(images_dir.iterdir()) == [photo] and photo.read_bytes() == PAIR['grid']


@pytest.mark.parametrize('single', [False, True])
def test_inaccessible_until_all_committed_and_no_client_cache(private, images, single):
    if single:
        images = {k: v for k, v in images.items() if k.startswith('grid')}
    ticket, urls = stage(images)
    assert not ticket.current() and len(set(urls.values())) == len(images)
    assert all(url.startswith('https://images.invalid/delivery/') for url in urls.values())
    assert all(token(url) not in repr(ticket) for url in urls.values())
    with TestClient(app()) as client:
        for role, url in urls.items():
            assert ticket.read(role) == images[role]
            assert client.get(urlsplit(url).path).status_code == 404
        ticket.commit()
        assert ticket.current()
        for role, url in urls.items():
            result = client.get(urlsplit(url).path)
            assert result.status_code == 200 and result.content == images[role]
            assert result.headers['content-type'] == 'image/png'
            assert 'no-store' in result.headers['cache-control']
            assert 'etag' not in result.headers
        assert client.get('/delivery/' + '0' * 64 + '.png').status_code == 404
        ticket.abort()
        for url in urls.values():
            result = client.get(urlsplit(url).path)
            assert result.status_code == 404 and not result.content
            assert 'no-store' in result.headers['cache-control']
    assert not states()


@pytest.mark.parametrize('bad', ['missing', 'swapped', 'invalid', 'wrong-size', 'partial'])
def test_validator_and_begin_refuse_incomplete_or_wrong_pair(private, images, bad):
    if bad == 'missing':
        del images['tt_preview']
    elif bad == 'swapped':
        images['tt_preview'] = images['grid_preview']
    elif bad == 'invalid':
        images['tt'] = b'not a PNG'
    elif bad == 'wrong-size':
        images['tt_preview'] = images['tt']
    else:
        images['grid'] = images['grid'][:60]
    with pytest.raises((ValueError, OSError, SyntaxError)):
        store.validate_pair(images)
    with pytest.raises((ValueError, OSError, SyntaxError)):
        stage(images)
    assert not states()


@pytest.mark.parametrize('fault', ['short-crc', 'wrong-crc', 'trailing', 'second-png'])
def test_bad_end_chunk_rejected_even_if_pixels_still_decode(images, fault):
    blob = images['grid']
    images['grid'] = {'short-crc': blob[:-1], 'wrong-crc': blob[:-1] + b'0',
                      'trailing': blob + b'junk', 'second-png': blob + images['tt']}[fault]
    with pytest.raises(store.DeliveryError):
        store.validate_pair(images)


def test_bad_upload_or_missing_final_part_cleans_stage(private, images):
    bad = store.begin(0, 0, images, 'draft:a')
    bad.put('grid', images['grid'])
    with pytest.raises(store.DeliveryError):
        bad.put('grid_preview', images['tt_preview'])
    assert not states()
    short = store.begin(0, 1, images, 'draft:a')
    for key in ('grid', 'grid_preview', 'tt'):
        short.put(key, images[key])
    with pytest.raises(store.DeliveryError):
        short.commit()
    assert not states()


def test_private_saved_preview_has_no_public_originals(private, database_mock, monkeypatch):
    def forbid_upload(*args, **kwargs):
        pytest.fail('Private original was copied to public storage')

    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', forbid_upload)
    preview = pp.prepare(PAIR)
    assert set(preview['images']) == set(PAIR)
    assert 'originals' not in preview and not pp.downloads({pp.KEY: preview}, 2025)


@pytest.mark.parametrize('after_commit', [False, True])
@pytest.mark.parametrize('fault', ['original', 'thumbnail', 'missing', 'broken', 'wrong-token'])
def test_corrupt_sibling_stops_every_role(private, images, fault, after_commit):
    ticket, urls = stage(images)
    if after_commit:
        ticket.commit()
    with store._db(write=True) as db:
        if fault == 'missing':
            db.execute("DELETE FROM parts WHERE role='tt_preview'")
        elif fault == 'wrong-token':
            db.execute("UPDATE parts SET token_hash='bad' WHERE role='tt_preview'")
        else:
            role = 'tt_preview' if fault == 'thumbnail' else 'tt'
            other = images[role.replace('tt', 'grid')] if fault != 'broken' else b'broken'
            db.execute('UPDATE parts SET png=? WHERE role=?', (other, role))
    if not after_commit:
        with pytest.raises(store.DeliveryError):
            ticket.commit()
    for url in urls.values():
        assert store.fetch(token(url)) is None
    assert not ticket.current() and not states()


def test_latest_success_wins_no_cross_session_clobber(private, images):
    first, links = stage(images)
    first.commit()
    independent, _ = stage(images, 'draft:other')
    independent.commit()
    abandoned, _ = stage(images)
    abandoned.abort()
    assert first.current()
    slow, _ = stage(images)
    winner, _ = stage(images)
    winner.commit()
    with pytest.raises(store.DeliveryError):
        slow.commit()
    assert not first.current() and store.fetch(token(links['grid'])) is None
    first.abort()
    assert winner.current() and independent.current()
    pending, _ = stage(images)
    assert store.revoke_scope('draft:2025') == 2
    assert not winner.current() and independent.current()
    with pytest.raises(store.DeliveryError):
        pending.commit()
    with pytest.raises(store.DeliveryError):
        store.revoke_project(0)
    assert independent.current()


def test_concurrent_commits_preserve_newer_generation(private, images):
    slow, _ = stage(images)
    newer, _ = stage(images)
    with ThreadPoolExecutor(2) as workers:
        before = workers.submit(slow.commit)
        after = workers.submit(newer.commit)
        after.result(timeout=5)
        assert before.exception(timeout=5) is None or isinstance(before.exception(), store.DeliveryError)
    assert not slow.current() and newer.current()
    assert states() == {newer.generation: 'live'}


def test_scope_revoked_during_get_cannot_revoke_replacement(private, images, monkeypatch):
    old, urls = stage(images)
    old.commit()
    entered, release = Event(), Event()

    def slow_check(settings, signature):
        entered.set()
        assert release.wait(5)
        return True

    monkeypatch.setattr(pp, 'sources_current', slow_check)
    with ThreadPoolExecutor(1) as worker:
        result = worker.submit(store.fetch, token(urls['grid']))
        try:
            assert entered.wait(5)
            fresh, _ = stage(images)
            fresh.commit()
        finally:
            release.set()
        assert result.result(timeout=5) is None
    assert fresh.current()


def test_real_saved_project_rows_and_project_revocation(private, database_mock, images):
    db = database_mock
    with db.SessionLocal() as session:
        for pid in (1, 2):
            session.add(db.TimetableProject(id=pid, title='架空公演', event_date='2025-01-11',
                                            settings_json='{}', flyer_json='{}'))
        session.add(db.TimetableRow(project_id=1, sort_order=1, artist_name='架空組', duration=10))
        session.commit()
    v1, _ = pp.delivery_source(1)
    v2, _ = pp.delivery_source(2)
    a, urls = stage(images, 'project:1', 1, v1)
    a.commit()
    other, _ = stage(images, 'project:2', 2, v2)
    other.commit()
    assert store.fetch(token(urls['grid'])) == images['grid']
    with db.SessionLocal() as session:
        session.query(db.TimetableRow).one().duration = 12
        session.commit()
    assert store.fetch(token(urls['tt'])) is None and not a.current()
    with pytest.raises(store.DeliveryError):
        stage(images, 'project:1', 1, v1)
    edited, _ = pp.delivery_source(1)
    for scope in ('project:1', 'draft:edit'):
        live, _ = stage(images, scope, 1, edited)
        live.commit()
    assert store.revoke_project(1) == 2
    assert states() == {other.generation: 'live'}


def test_edit_while_access_gate_runs_is_rechecked(private, images, monkeypatch):
    version = ['initial']
    monkeypatch.setattr(pp, 'delivery_source', lambda _: (version[0], {}))
    ticket, urls = stage(images, 'project:42', 42, version[0])
    ticket.commit()

    def edit(*args):
        version[0] = 'edited'
        return True

    monkeypatch.setattr(pp, 'sources_current', edit)
    assert store.fetch(token(urls['grid'])) is None
    assert not ticket.current()


def test_missing_project_stays_revoked_if_identifier_is_reused(private, images, monkeypatch):
    def missing(pid):
        raise pp.SourceChanged('Missing fictional project')

    monkeypatch.setattr(pp, 'delivery_source', lambda _: ('initial', {}))
    ticket, urls = stage(images, 'project:42', 42, 'initial')
    ticket.commit()
    with monkeypatch.context() as patch:
        patch.setattr(pp, 'delivery_source', missing)
        assert store.fetch(token(urls['grid'])) is None
    assert not ticket.current() and store.fetch(token(urls['tt_preview'])) is None


def test_validator_upgrade_rejects_old_automatic_grant(private, images, verified, monkeypatch):
    from services import artist_web

    ticket, urls = stage(images, settings=verified[0])
    ticket.commit()
    monkeypatch.setattr(artist_web, 'VERSION', 'changed-after-generation')
    assert store.fetch(token(urls['grid'])) is None and not ticket.current()


def test_expired_during_authorization_is_not_served(private, images, monkeypatch):
    ticket, urls = stage(images)
    ticket.commit()

    def took_too_long(*args):
        private[0] += store.URL_TTL
        return True

    monkeypatch.setattr(pp, 'sources_current', took_too_long)
    assert store.fetch(token(urls['grid'])) is None
    assert not ticket.current()


@pytest.mark.parametrize('pid', [0, 42])
def test_real_evidence_gate_is_fresh_and_permanent_on_withdrawal(
        private, images, verified, monkeypatch, pid):
    settings, source = verified
    monkeypatch.setattr(pp, 'delivery_source', lambda _: ('1', settings))
    live, urls = stage(images, pid=pid, settings=None if pid else settings)
    live.commit()
    assert store.fetch(token(urls['tt_preview'])) == images['tt_preview']
    original = source['html']
    source['html'] = page_html(grant='アー写はイベント告知に使用可能です。写真の使用は禁止です。')
    assert store.fetch(token(urls['grid'])) is None
    source['html'] = original
    assert not live.current() and all(store.fetch(token(u)) is None for u in urls.values())


def test_gate_error_withholds_bytes_without_logging_capability(private, images, monkeypatch, caplog):
    ticket, urls = stage(images)
    ticket.commit()
    key = token(urls['tt'])

    def unavailable(*args):
        raise RuntimeError(key)

    monkeypatch.setattr(pp, 'sources_current', unavailable)
    response = api.delivery_image(key)
    assert response.status_code == 503 and not response.body
    assert key not in caplog.text and 'no-store' in response.headers['cache-control']


def test_expiry_enforced_before_cleanup_and_crash_recovery(private, images):
    failed = store.begin(0, '0', images, 'draft:crash')
    failed.put('grid', images['grid'])
    ticket, urls = stage(images)
    ticket.commit()
    private[0] += store.STAGING_TTL
    with TestClient(app()):
        assert states() == {ticket.generation: 'live'}
        private[0] += store.URL_TTL - store.STAGING_TTL
        assert store.fetch(token(urls['tt'])) is None and not ticket.current()
    assert store.collect() == 1 and store.collect() == 0


def test_failed_delete_stays_revoked_then_periodic_retry_succeeds(
        private, images, monkeypatch, tmp_path):
    manual = tmp_path / 'artist-manual.png'
    manual.write_bytes(images['grid'])
    live, urls = stage(images)
    live.commit()
    other, _ = stage(images, 'draft:other')
    other.commit()
    first_failure, retry_allowed, retried = Event(), Event(), Event()
    purge = store._purge

    def intermittent(db):
        if not retry_allowed.is_set() and db.execute(
                "SELECT 1 FROM batches WHERE state='revoked'").fetchone():
            first_failure.set()
            raise sqlite3.OperationalError('simulated cleanup error')
        count = purge(db)
        if count:
            retried.set()
        return count

    monkeypatch.setattr(api, 'SWEEP_SECONDS', .03)
    with TestClient(app()):
        monkeypatch.setattr(store, '_purge', intermittent)
        live.abort()
        assert first_failure.is_set() and store.fetch(token(urls['grid'])) is None
        assert states()[live.generation] == 'revoked'
        retry_allowed.set()
        assert retried.wait(5)
    assert states() == {other.generation: 'live'}
    assert manual.read_bytes() == images['grid'] and other.current()


@pytest.mark.parametrize('route', ['wizard', 'chat', 'saved', 'draft'])
def test_bot_paths_use_only_private_transport_and_refuse_revoked_handoff(
        private, images, monkeypatch, route):
    from bot import auto_production as wizard, image_delivery, production_chat as chat
    from checks.test_delivery_guards import package_for, staged
    from services import generation_service as gen

    def no_public_upload(*args, **kwargs):
        pytest.fail('Public delivery transport used while private delivery enabled')

    monkeypatch.setattr(main, 'upload_generated_png', no_public_upload)
    monkeypatch.setattr(main, 'read_generated_png', no_public_upload)
    monkeypatch.setattr(pp, 'delivery_source', lambda _: ('version', {}))
    monkeypatch.setattr(pp, 'save', lambda *args, **kw: True)
    monkeypatch.setattr(gen, 'render_flyer_png_for_project', lambda pid, variant, failures: PAIR[variant])
    monkeypatch.setattr(gen, 'render_timetable_png_for_project', lambda pid, failures: PAIR['tt'])
    monkeypatch.setattr(gen, 'render_grid_png_for_project', lambda pid, failures: PAIR['grid'])
    if route == 'wizard':
        session = wizard.Session(stage='preview', package=package_for({}))
        messages = wizard._status(session)
        scope = 'wizard:' + session.token
    elif route == 'chat':
        state = staged(package_for({}))
        messages = chat._status(state)
        scope = 'chat:' + state['token']
    else:
        messages, failures = main._render_project_images(42, draft=route == 'draft')
        assert not failures
        scope = 'project:42'
    candidates = [m for m in image_delivery.handoff(messages) if m['type'] == 'image']
    assert len(candidates) == 2
    with TestClient(main.app) as client:
        received = set()
        for item in candidates:
            for field in ('originalContentUrl', 'previewImageUrl'):
                url = urlsplit(item[field])
                assert url.netloc == 'images.invalid'
                response = client.get(url.path)
                assert response.status_code == 200
                received.add(response.content)
        assert received == set(images.values())
    assert store.revoke_scope(scope) == 1
    stopped = image_delivery.handoff(messages)
    assert stopped and not any(m['type'] == 'image' for m in stopped)
    assert 'images.invalid' not in str(stopped)
