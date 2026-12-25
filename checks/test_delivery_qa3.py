"""2025 offline delivery. Fail closed on stored bytes, independently of returned keys."""
from unittest.mock import Mock
import pytest

from bot import main, production_chat as chat, auto_production as wizard
from checks.test_artist_automation import database_mock, offline
from checks.test_preview_provenance import PAIR, png, verified, NAME, page_html
from checks.test_delivery_guards import package_for, staged
from services import generation_service as gen, project_previews as pp


@pytest.fixture
def transport(monkeypatch, database_mock):
    db = database_mock
    prefix = 'https://store.invalid/'
    slots = {}
    def get(url, **kwargs):
        path = url.removeprefix(prefix).split('?')[0]
        return Mock(status_code=200 if path in slots else 404, content=slots.get(path, b''))
    monkeypatch.setattr(db, 'get_image_url', lambda k: prefix + k)
    monkeypatch.setattr(main.requests, 'get', get)
    monkeypatch.setattr(pp, 'save', lambda *args, **kw: True)
    monkeypatch.setattr(gen, 'render_flyer_png_for_project', lambda pid, variant, failures: PAIR[variant])
    monkeypatch.setattr(gen, 'render_timetable_png_for_project', lambda pid, failures: PAIR['tt'])
    monkeypatch.setattr(gen, 'render_grid_png_for_project', lambda pid, failures: PAIR['grid'])
    return slots


def call(monkeypatch, route, settings):
    monkeypatch.setattr(pp, 'delivery_source', lambda pid: ('reviewed', settings))
    if route in ('chat', 'wizard'):
        package = package_for(settings)
        if route == 'chat':
            return chat._status(staged(package))
        return wizard._status(wizard.Session(stage='preview', package=package))
    msgs, issues = main._render_project_images(42, draft=route == 'draft')
    return msgs + [{'type':'text', 'text':main.build_failure_notice(issues)}]


def count(msgs):
    return sum(m['type']=='image' for m in msgs)


@pytest.mark.parametrize('route', ['flyer', 'draft', 'chat', 'wizard'])
@pytest.mark.parametrize('issue', ['ok', 'swap', 'thumbnail', 'missing', 'other-project',
                                   'previous', 'short', 'failed', 'wrong-key', 'after-first'])
def test_stored_pair(monkeypatch, database_mock, transport, route, issue):
    paths = []
    def upload(file, key):
        paths.append(key)
        transport[key] = file.getvalue()
        if len(paths) == 3:
            if issue == 'swap':
                transport[key] = transport[paths[0]]
            if issue == 'other-project':
                transport[key] = png('brown')
            if issue == 'failed':
                return None
            if issue == 'short':
                transport[key] = transport[key][:42]
            if issue == 'wrong-key':
                return 'generated/99/flyer_grid.png'
        if len(paths) == 4:
            if issue == 'after-first':
                transport[paths[0]] = png('pink')
            if issue == 'previous':
                transport[key] = png('orange')
            if issue == 'missing':
                del transport[key]
            if issue == 'thumbnail':
                transport[key] = transport[paths[1]]
        return key
    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', upload)
    msgs = call(monkeypatch, route, {})
    print('STORED', route, issue, len(paths), count(msgs))
    if issue == 'ok':
        assert count(msgs) == 2 and len(set(paths)) == 4
    else:
        assert not count(msgs) and 'store.invalid' not in str(msgs)
        assert any(m.get('text') for m in msgs)


@pytest.mark.parametrize('route', ['flyer', 'draft'])
def test_manual_exception_stops_pair(monkeypatch, database_mock, transport, route):
    upload = Mock(side_effect=lambda f, k: k)
    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', upload)
    def render(pid, variant='tt', failures=None):
        if variant == 'tt':
            raise RuntimeError('failed')
        return PAIR['grid']
    monkeypatch.setattr(gen, 'render_flyer_png_for_project', render)
    monkeypatch.setattr(gen, 'render_timetable_png_for_project', render)
    msgs = call(monkeypatch, route, {'artist_photos':{NAME:'manual.png'}})
    print('MANUAL', route, count(msgs))
    assert not count(msgs) and '配布' in str(msgs)
    upload.assert_not_called()


@pytest.mark.parametrize('route', ['flyer','chat','wizard'])
@pytest.mark.parametrize('timing,extra', [(0,'本画像の使用は一切おやめください。'),
                                          (2,'本日をもって先の許諾を破棄します。'),
                                          (4,'ご利用には弊社の書面による同意が必要です。')])
def test_changed_permission(monkeypatch, database_mock, verified, transport, route, timing, extra):
    settings, source = verified
    def revoke():
        source['html'] = page_html(grant='アー写はイベント告知に使用可能です。' + extra)
    def upload(file, key):
        transport[key] = file.getvalue()
        if len(transport) == timing:
            revoke()
        return key
    if not timing:
        revoke()
    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', upload)
    msgs = call(monkeypatch, route, settings)
    print('WITHDRAW', route, timing, len(transport), count(msgs))
    assert not count(msgs) and 'store.invalid' not in str(msgs)



def save_to(monkeypatch, db, slots):
    def upload(file, key):
        slots[key] = file.getvalue()
        return key
    monkeypatch.setattr(db, 'upload_image_to_supabase', upload)


@pytest.mark.parametrize('case', ['stable', 'revoke', 'truncate', 'replace', 'late-delete',
                                   'edit', 'new-generation', 'bad-link'])
def test_last_handoff(monkeypatch, database_mock, transport, verified, case):
    from bot.image_delivery import handoff
    settings, source = verified
    save_to(monkeypatch, database_mock, transport)
    outgoing = call(monkeypatch, 'flyer', settings)
    assert count(outgoing) == 2
    if case == 'revoke':
        source['html'] = page_html(grant='アー写はイベント告知に使用可能です。加工は厳禁です。')
    if case == 'truncate':
        outgoing = outgoing[:1]
    if case == 'replace':
        transport[next(iter(transport))] = png('blue')
    if case == 'late-delete':
        transport.popitem()
    if case == 'edit':
        monkeypatch.setattr(pp, 'delivery_source', lambda pid: ('new', settings))
    if case == 'new-generation':
        assert count(call(monkeypatch, 'flyer', settings)) == 2
        assert len(transport) == 8
    if case == 'bad-link':
        outgoing[0]['previewImageUrl'] = 'https://store.invalid/previous'
    result = handoff(outgoing)
    if case == 'stable':
        assert count(result) == 2 and all(type(m) is dict for m in result)
    else:
        assert count(result) == 0 and 'store.invalid' not in str(result)


@pytest.mark.parametrize('draft', [False, True])
@pytest.mark.parametrize('pending', [False, True])
def test_manual_no_timetable(monkeypatch, database_mock, transport, draft, pending):
    save_to(monkeypatch, database_mock, transport)
    settings = {'production_timetable_pending': pending, 'artist_photos': {NAME:'manual.png'}}
    monkeypatch.setattr(gen, 'render_flyer_png_for_project', lambda pid, variant, failures:
                        PAIR[variant] if variant == 'grid' else None)
    monkeypatch.setattr(gen, 'render_timetable_png_for_project', lambda pid, failures: None)
    msgs = call(monkeypatch, 'draft' if draft else 'flyer', settings)
    assert count(msgs) == int(pending)
    assert len(transport) == 2 * int(pending)
    if not pending:
        assert '配布' in str(msgs)


@pytest.mark.parametrize('route', ['flyer','draft','chat','wizard'])
def test_no_public_write_in_private_mode(monkeypatch, database_mock, transport, tmp_path, route):
    from bot.image_delivery import handoff
    from services import private_delivery
    monkeypatch.setenv('EVENT_DELIVERY_DIR', str(tmp_path))
    monkeypatch.setenv('EVENT_DELIVERY_ORIGIN', 'https://guard.invalid')
    save_to(monkeypatch, database_mock, transport)
    messages = handoff(call(monkeypatch, route, {}))
    assert count(messages) == 2 and not transport
    for m in messages:
        if m['type'] == 'image':
            for field in ('previewImageUrl','originalContentUrl'):
                assert m[field].startswith('https://guard.invalid/delivery/')
                assert private_delivery.fetch(m[field].split('/')[-1][:-4])


@pytest.mark.parametrize('resource', ['page', 'image'])
def test_separate_temporary_issue(monkeypatch, verified, resource):
    from services import artist_web as web, artist_automation as auto
    settings, _ = verified
    fetch = web.fetch
    def outage(url, *args, **kwargs):
        if kwargs.get('image', False) == (resource == 'image'):
            raise TimeoutError()
        return fetch(url, *args, **kwargs)
    monkeypatch.setattr(web, 'fetch', outage)
    success, reason = auto.approved_path(NAME, settings['artist_photos'][NAME], settings[auto.META][NAME])
    assert not success and '一時障害' in reason


@pytest.mark.parametrize('condition', ['ok', 'wrong-hash', 'swap', 'missing', 'duplicate', 'conflict'])
def test_originals_are_immutable_and_read_back(database_mock, condition):
    from hashlib import sha256
    import io
    img = PAIR['grid']
    key = 'project_outputs/' + sha256(img).hexdigest() + '/grid.png'
    bucket = Mock()
    bucket.download.return_value = PAIR['tt'] if condition in ('swap', 'conflict') else img
    if condition == 'wrong-hash':
        key = 'project_outputs/' + '0' * 64 + '/grid.png'
    if condition == 'missing':
        bucket.download.side_effect = FileNotFoundError()
    if condition in ('duplicate','conflict'):
        bucket.upload.side_effect = FileExistsError()
    result = database_mock._store_image(io.BytesIO(img), key, bucket)
    assert result == (key if condition in ('ok','duplicate') else None)
    if condition == 'wrong-hash':
        bucket.upload.assert_not_called()
    else:
        assert bucket.upload.call_args.kwargs['file_options']['upsert'] == 'false'
        bucket.download.assert_called_with(key)


def test_serialized_candidates_cannot_bypass_gate(monkeypatch, database_mock, transport):
    from bot.image_delivery import handoff
    save_to(monkeypatch, database_mock, transport)
    outgoing = call(monkeypatch, 'flyer', {})
    assert count(outgoing) == 2
    assert not count(handoff([dict(m) for m in outgoing]))


def test_older_concurrent_job_cannot_displace_newer_pair(monkeypatch, database_mock, transport):
    from bot.image_delivery import handoff
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock
    started, finish = Event(), Event()
    lock = Lock()
    def upload(file,key):
        with lock:
            first = not transport
            transport[key] = file.getvalue()
        if first:
            started.set()
            assert finish.wait(10)
        return key
    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', upload)
    monkeypatch.setattr(pp, 'delivery_source', lambda pid: ('reviewed', {}))
    with ThreadPoolExecutor(2) as pool:
        pending = pool.submit(main.render_flyer_set_for_project, 42)
        try:
            assert started.wait(10)
            newest, _ = main.render_flyer_set_for_project(42)
        finally:
            finish.set()
        old, issues = pending.result(timeout=10)
    assert count(handoff(newest)) == 2
    assert not old and issues and 'store.invalid' not in str(issues)
