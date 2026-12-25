"""Offline regressions for observed scope transitions and editing a fictional 2025 event."""
from copy import deepcopy
from datetime import date
from types import SimpleNamespace

import pytest

from bot import production_chat as chat
from checks.test_artist_automation import database_mock, offline, photo
from checks.test_artist_evidence import NAME, evidence, saved_flow
from checks.test_final_layout import draft, local_font, local_sources
from checks.test_integrity_qa8 import guest
from checks.test_integrity_qa9 import reason
from checks.test_preview_provenance import png, storage, verified
from checks.test_private_qa3 import images, private, stage, store, token
from checks.test_publication_qa4 import gallery
from checks.test_unknown_qa4 import GRANT, page
from services import artist_web, asset_service, production_edits, production_layout
from services import production_service as production, production_update as update, project_previews as pp


@pytest.mark.parametrize('boundary', ['／', '：', '—', '（', ' ', '<br>', '、', '・'])
@pytest.mark.parametrize('subject', ['残余の出演者', '記載のない組'])
def test_secondary_subject(boundary, subject):
    assert reason(guest(f'架空月組の写真は掲載可{boundary}{subject}は使用禁止です。'))


@pytest.mark.parametrize('rule', [
    '使用禁止、転載も禁止です', '利用可、ただし加工は禁止です',
    '加工禁止、撮影者名の明記が必要です', '使用可、要クレジットです',
])
def test_local_rules_only_until_subject_changes(rule):
    for label in ('ロゴ', '架空月組の写真'):
        def notice(s):
            if label == 'ロゴ':
                return page(f'<section><h3>ロゴ</h3><p>{s}</p></section>')
            return guest(s)
        prefix = label + 'は' + rule
        assert not reason(notice(prefix))
        assert reason(notice(prefix + '／未記載の素材は使用不可。'))


@pytest.mark.parametrize('channel', ['地方紙', '運営スタッフ', '告知用チラシ', '主催者公式サイト', '公演前日'])
def test_local_exception_has_a_bound_subject(channel):
    text = 'の写真は' + channel + '以外では使用禁止です。'
    assert not reason(guest('架空月組' + text))
    assert reason(guest(NAME + text))


@pytest.mark.parametrize('message', [
    'All usage rights for our portraits are void.',
    'Please pull our portraits from circulation.',
    'We no longer authorize use of our group photos.',
    'Cease printing these band portraits.',
    'The logo is available, but portraits are off limits.',
])
@pytest.mark.parametrize('notice', ['<p>{}</p>', '<img alt="{}" src="/news">', '<i title="{}">情報</i>'])
def test_withdrawal_overrides_previous_permission(notice, message):
    def wrap(text):
        return page('<section><h2>お知らせ</h2>' + notice.format(text) + '</section>')
    assert reason(wrap(message))
    assert not reason(wrap('Band portraits for the tour.'))


@pytest.mark.parametrize('predicate', [
    'はイベント告知にお使いいただけます。', 'の公演告知への掲載を許可します。',
    'を公演の告知に利用していただいて構いません。',
])
def test_exact_permission(predicate):
    for obj in ('アー写', 'ロゴ', '別組のアー写', 'アー写の背景のみ', 'アー写以外'):
        grant = obj + predicate
        assert bool(reason(page('').replace(GRANT, grant), grant)) == (obj != 'アー写')


@pytest.mark.parametrize('text,ok', [
    ('架空月組の写真は掲載可／残余の出演者は掲載禁止です。', False),
    ('架空月組の写真は使用禁止、転載も禁止です。', True),
])
class TestBoundaries:
    def test_register(self, database_mock, monkeypatch, text, ok):
        monkeypatch.setattr(artist_web, 'discover', lambda _: {NAME: evidence()})
        monkeypatch.setattr(artist_web, 'fetch', lambda _, image=False: photo() if image else guest(text).encode())
        _, settings, _, actual = saved_flow(database_mock, [NAME])
        assert actual == int(ok)
        assert (NAME in settings['artist_photos']) is ok

    def test_gallery(self, gallery, text, ok):
        pid, settings, source, _, saved = gallery
        source['html'] = guest(text)
        card = pp.preview_card(saved, pid, settings)
        assert len(card['images']) == len(card['downloads']) == (2 if ok else 0)

    def test_private_pair(self, private, images, verified, text, ok):
        settings, source = verified
        batch, urls = stage(images, settings=settings)
        batch.commit()
        source['html'] = guest(text)
        assert len(urls) == 4
        for key, url in urls.items():
            assert store.fetch(token(url)) == (images[key] if ok else None)


@pytest.mark.parametrize('dy', [4, -500])
def test_saved_manual_offset_and_text_flow(storage, local_sources, dy):
    first = production.render_package(*draft(3))
    pid = production.persist_new_project(first['draft'], first['rows'], first['images'])
    loaded = update.load_target(pid)
    d, rows = loaded['draft'], loaded['rows']
    d.subtitle, d.event_date = '特別公演', date(2025, 1, 25)
    d.flyer_settings['venue_pos_x'] += 6
    d.flyer_settings['venue_pos_y'] += dy
    before = deepcopy(d.flyer_settings)
    with pytest.raises((ValueError, pp.OutputStorageError)):
        update.persist_update(d, rows, first['images'], loaded['revision'])
    if dy == -500:
        with pytest.raises(production_layout.LayoutError):
            production.render_package(d, rows, logo=first['logo'], preserve_layout=True)
        assert update.load_target(pid)['revision'] == loaded['revision']
        return
    fresh = production.render_package(d, rows, logo=first['logo'], preserve_layout=True)
    anchored = production.render_package(d, rows, logo=first['logo'], preserve_layout=True,
                                         anchors=first['metadata']['grid'])
    assert d.flyer_settings == before
    assert fresh['images'] == anchored['images']
    assert fresh['images'] != first['images']


@pytest.mark.parametrize('role', ['logo', 'background'])
@pytest.mark.parametrize('missing', [False, True])
def test_reselect_same_object(monkeypatch, storage, local_sources, role, missing):
    first = production.render_package(*draft(3), background=png('blue'), logo=png('white', (360, 100)))
    ids = {'background': 21, 'logo': 31}
    for kind, asset_id in ids.items():
        pp.assign_uploaded_artwork(first, kind, asset_id)
    pid = production.persist_new_project(first['draft'], first['rows'], first['images'])
    loaded = update.load_target(pid)
    state = chat._new()
    state.update(current=dict(draft=loaded['draft'], rows=loaded['rows'], background=first['background'],
                              logo=first['logo'], anchors=first['metadata']['grid']),
                 project_id=pid, baseline=loaded['revision'], render_ready=True, saved=True, images=first['images'])
    reads = []
    changed = png('yellow', (360, 100))

    def read(asset_id):
        reads.append(asset_id)
        if missing:
            raise ValueError('missing')
        return changed

    ops = [dict(op='asset', key=role, target='', value=str(ids[role]))]
    monkeypatch.setattr(asset_service, 'read_image_asset', read)
    monkeypatch.setattr(asset_service, 'list_assets_by_type', lambda k: [SimpleNamespace(id=ids[k])])
    monkeypatch.setattr(chat.transport, '_credentials', lambda: ('offline',))
    monkeypatch.setattr(production_edits, 'interpret', lambda *a: dict(operations=ops, questions=[], summary='再指定'))
    if missing:
        with pytest.raises(ValueError, match='missing'):
            chat._edit(state, '再指定', 'fixture', None)
        assert not state['render_ready'] and not chat._images_current(state)
    else:
        chat._edit(state, '再指定', 'fixture', None)
        assert state['current'][role] == changed and chat._images_current(state)
        assert first['images'] != state['images']
    assert reads == [ids[role]]
    assert update.load_target(pid)['revision'] == loaded['revision']
