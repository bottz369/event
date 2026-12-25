"""Fictional 2025 events, mock storage, no transport. Exercise real saved generations."""
import json
from unittest.mock import Mock

import pytest

from bot.image_delivery import handoff
from checks.test_artist_automation import database_mock, offline
from checks.test_artist_evidence import NAME, URL, PHOTO, page_html, evidence, mock_sources, saved_flow
from checks.test_delivery_qa3 import call, count, transport
from checks.test_preview_provenance import PAIR, png, draft_for, verified
from checks.test_unknown_qa4 import GRANT, page
from services import project_previews as pp, artist_web as web, production_service
from services.artist_evidence import EvidencePage


@pytest.mark.parametrize('extra, allowed', [
    ('トリミングも自由です。', True),
    ('トリミングも自由です。事前申請は不要です。', True),
    ('トリミングも自由です。ただし校正刷をご提出ください。', False),
    ('トリミングも自由です。印刷は不可です。', False),
    ('トリミングも自由ですか？', False),
    ('トリミングも自由です。原寸のまま配信してください。', False),
    ('トリミングも自由ですが書面による合意が必要です。', False),
    ('トリミングも自由です。先ほどのOKはなかったことにしてください。', False),
    ('トリミングも自由です。No alteration.', False),
])
def test_grant_and_condition(monkeypatch, database_mock, extra, allowed):
    mock_sources(monkeypatch, evidence(), page_html(grant=GRANT + extra))
    _, settings, report, registered = saved_flow(database_mock, [NAME])
    assert (NAME in settings['artist_photos']) is allowed
    assert registered == int(allowed)
    assert ('新規登録　1組' if allowed else '確認保留　1組') in report


@pytest.mark.parametrize('notice', [
    '<aside>別紙にある新しい取り扱いをご覧願います。</aside>',
    '<p>その件はいったん見送ることにしました。</p>',
    '<footer><img src="/logo.png" alt="ロゴ"><p>Earlier consent is void.</p></footer>',
    '<footer><h3>ロゴ</h3><p>Permission for this photograph has been revoked.</p></footer>',
    '<aside><p>チケットの販売は終了しました。</p><p>Flyers need approval.</p></aside>',
    '<section><h2>掲載条件</h2><div>別紙参照</div></section>',
    '<p>使用の際は</p><p>関係各社のご判断に委ねます。</p>',
    '<p>当面の配信面は未定です。</p>',
    '<figure><img src="/guest.png" alt="架空月組"><p>All photos require a licence.</p></figure>',
])
def test_unresolved_notice(notice):
    assert EvidencePage(URL, page(notice)).image_reason(NAME, PHOTO, GRANT)


def test_waiver_alone_is_not_a_grant():
    text = 'トリミングも自由です。'
    assert EvidencePage(URL, page('').replace(GRANT, text)).image_reason(NAME, PHOTO, text)


@pytest.mark.parametrize('route', ['chat', 'wizard', 'flyer', 'draft'])
@pytest.mark.parametrize('phase', ['before', 'first', 'third', 'handoff'])
def test_failed_generation_stays_retired(monkeypatch, database_mock, verified, transport, route, phase):
    settings, source = verified

    def stop():
        source['html'] = page('<aside>先ほどのOKはなかったことにしてください。</aside>')

    def upload(file, key):
        transport[key] = file.getvalue()
        if (phase, len(transport)) in (('first', 1), ('third', 3)):
            stop()
        return key

    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', upload)
    if phase == 'before':
        stop()
    outgoing = call(monkeypatch, route, settings)
    if phase == 'handoff':
        assert count(outgoing) == 2
        stop()
    reply = handoff(outgoing)
    assert not count(reply) and 'store.invalid' not in str(reply)
    source['html'] = page_html()
    assert not count(handoff(outgoing))


@pytest.fixture
def gallery(monkeypatch, database_mock, verified):
    settings, source = verified
    objects = {}

    def put(file, path):
        objects[path] = file.getvalue()
        return path

    def get(url, **kw):
        assert kw['allow_redirects'] is False
        path = url.removeprefix('https://store.invalid/')
        return Mock(status_code=200 if path in objects else 404, content=objects.get(path, b''))

    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', put)
    monkeypatch.setattr(database_mock, 'get_image_url', lambda path: 'https://store.invalid/' + path)
    monkeypatch.setattr(web.requests, 'get', get)
    pid = production_service.persist_new_project(draft_for(settings), [])
    payload = pp.save(pid, PAIR, settings=settings)
    saved = {pp.KEY: payload}
    card = pp.preview_card(saved, pid, settings)
    assert set(card['downloads']) == set(card['images']) == {'grid', 'tt'}
    assert all(payload['png_sha256'][kind] in link for kind, link in card['downloads'].items())
    return pid, settings, source, objects, saved


@pytest.mark.parametrize('fault', [
    'missing', 'wrong', 'swap', 'tiny', 'thumbnail', 'old', 'project', 'read-error',
    'not-saved', 'generation', 'late-revocation', 'late-replacement', 'corrupt-jpeg', 'no-generation',
])
def test_whole_gallery_held(gallery, monkeypatch, database_mock, fault):
    pid, settings, source, objects, saved = gallery
    payload = saved[pp.KEY]
    path = payload['originals']['tt']

    def replace_saved(value):
        with database_mock.SessionLocal.begin() as db:
            db.get(database_mock.TimetableProject, pid).flyer_json = json.dumps(value)

    if fault == 'missing':
        del objects[path]
    elif fault == 'wrong':
        objects[path] = png('pink')
    elif fault == 'swap':
        objects[path] = PAIR['grid']
    elif fault == 'tiny':
        objects[path] = png('teal', (20, 25))
    elif fault == 'project':
        pid = production_service.persist_new_project(draft_for(settings), [])
        replace_saved(saved)
    elif fault == 'read-error':
        monkeypatch.setattr(web.requests, 'get', Mock(side_effect=TimeoutError()))
    elif fault == 'old':
        current = pp.save(pid, PAIR, settings=settings)
        assert current['generation'] != payload['generation']
        assert set(pp.downloads({pp.KEY: current}, pid, settings)) == set(PAIR)
    elif fault == 'not-saved':
        saved = {pp.KEY: pp.prepare(PAIR, settings)}
    elif fault.startswith('late-'):
        original_get = web.requests.get

        def get(url, **kw):
            response = original_get(url, **kw)
            if url.endswith('/tt.png'):
                if fault == 'late-revocation':
                    source['html'] = page('<aside>Permission has been revoked.</aside>')
                else:
                    replace_saved({})
            return response

        monkeypatch.setattr(web.requests, 'get', get)
    else:
        if fault == 'thumbnail':
            payload['images']['tt'] = payload['images']['grid']
        elif fault == 'corrupt-jpeg':
            payload['images']['grid'] = 'not a jpeg'
        elif fault == 'no-generation':
            del payload['generation']
        else:
            payload['generation'] = 'a' * 32
        payload.pop('checksum')
        payload['checksum'] = pp._digest(payload)
        if fault != 'generation':
            replace_saved(saved)
    assert pp.preview_card(saved, pid, settings) == dict(images={}, downloads={}, preview_status='held')
    assert not pp.downloads(saved, pid, settings)


def test_authorized_links_never_enter_gallery_cache(gallery, monkeypatch):
    pid, settings, _, _, saved = gallery
    get = Mock(side_effect=AssertionError)
    monkeypatch.setattr(web.requests, 'get', get)
    assert pp.preview_card(saved, pid, settings, defer=True) == dict(images={}, downloads={}, preview_status='check')
    get.assert_not_called()
