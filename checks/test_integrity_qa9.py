"""Regression tests using isolated SQLite, mock delivery and fictional 2025 events."""
import json
from copy import deepcopy
from datetime import date
from types import SimpleNamespace

import pytest

from bot import production_chat as chat
from bot.image_delivery import handoff
from checks.test_artist_automation import database_mock, offline, photo
from checks.test_artist_evidence import NAME, URL, PHOTO, evidence, saved_flow
from checks.test_delivery_qa3 import call, transport, count
from checks.test_final_layout import draft, local_font, local_sources
from checks.test_integrity_qa8 import guest
from checks.test_preview_provenance import png, storage, verified
from checks.test_private_qa3 import private, stage, images, store, token
from checks.test_publication_qa4 import gallery
from checks.test_unknown_qa4 import page, GRANT
from services import asset_service, artist_web as web, production_edits, production_layout
from services import production_service as production, production_update as update, project_previews as pp
from services.artist_evidence import EvidencePage


DENIAL = '架空月組の写真は利用可、別グループ分は使用禁止です。'
LIMIT = '架空月組の写真は新聞以外では使用禁止です。'


def reason(html, quote=GRANT):
    return EvidencePage(URL, html).image_reason(NAME, PHOTO, quote)


@pytest.mark.parametrize('text', [
    DENIAL, '架空月組の写真は会員以外禁止、他出演者分は会員でも使用禁止です。',
    '架空月組の写真は報道目的以外禁止、他団体分は要申請です。',
    '架空月組の写真は利用可、ほかについては一切掲載禁止です。',
    '架空月組の写真も別の出演者分も利用禁止です。',
    '架空月組の写真は使用可、他アーティスト分は事前承諾が必要です。',
    '架空月組の写真は掲載できます、未記載分については事前相談が必要です。',
])
@pytest.mark.parametrize('element', ['{}', '<span title="{}">お知らせ</span>'])
def test_other_subject(text, element):
    assert reason(guest(element.format(text)))


@pytest.mark.parametrize('where', [
    '新聞', 'テレビ', 'フライヤー', '公演当日', '水曜日', '土日祝日', '午前中',
    'スタッフ', '所属事務所', 'イベント告知', '報道関係者', '印刷物',
])
def test_guest_only(where):
    assert not reason(guest(f'架空月組の写真は{where}以外では使用禁止です。'))


@pytest.mark.parametrize('text', [
    'We withdraw our approval for use of the group pictures.',
    'Please take all these group photos down immediately.',
    'All previous approvals for the photographs are now void.',
    'Please put the use of these photos on hold.',
    'We retract our consent to use these pictures.',
    'Please halt all use of artist photographs.',
])
def test_withdrawal_in_notice(text):
    assert reason(page(f'<section><h3>お知らせ</h3><img src="/icon" alt="{text}"></section>'))


@pytest.mark.parametrize('suffix', [
    'はイベントの告知に使えます。', 'はイベント告知用に自由にお使いください。',
    'のイベント告知への使用を許可します。', 'を公演告知に使用して構いません。',
])
def test_explicit_grant_needs_its_object_and_no_conflicting_term(suffix):
    quote = 'アー写' + suffix
    assert not reason(page('').replace(GRANT, quote), quote)
    wrong = 'ロゴ' + suffix
    assert reason(page('').replace(GRANT, wrong), wrong)
    assert reason(guest(DENIAL).replace(GRANT, quote), quote)


@pytest.mark.parametrize('notice, denied', [
    ('ロゴは加工禁止、クレジット必須です。', False),
    ('ロゴのみ申請書の提出が必要です。', False),
    ('ロゴに限っては事前申請が必要です。', False),
    ('ロゴは申請不要、別素材には申請が必要です。', True),
    ('ロゴは使用可能、他素材は掲載禁止です。', True),
    ('アー写掲載時にクレジットを記載する必要はありません。', False),
    ('アー写掲載時にクレジットを記載する必要があります。', True),
    ('本日分の整理券配布は終了しました。', False),
    ('本日分の整理券配布は終了しました。写真も使用禁止です。', True),
])
def test_independent_notices(notice, denied):
    heading = 'ロゴ' if notice.startswith('ロゴ') else 'お知らせ'
    assert bool(reason(page(f'<section><h2>{heading}</h2><p>{notice}</p></section>'))) is denied


@pytest.mark.parametrize('notice, ok', [(DENIAL, False), (LIMIT, True)])
class TestAfterRightsChange:
    def test_registration(self, database_mock, monkeypatch, notice, ok):
        monkeypatch.setattr(web, 'discover', lambda _: {NAME: evidence()})
        monkeypatch.setattr(web, 'fetch', lambda _, image=False: photo() if image else guest(notice).encode())
        _, settings, _, actual = saved_flow(database_mock, [NAME])
        assert actual == int(ok)
        assert (NAME in settings['artist_photos']) is ok

    def test_saved_card(self, gallery, notice, ok):
        pid, settings, source, _, saved = gallery
        source['html'] = guest(notice)
        card = pp.preview_card(saved, pid, settings)
        assert len(card['images']) == len(card['downloads']) == (2 if ok else 0)

    def test_candidates(self, verified, transport, monkeypatch, database_mock, notice, ok):
        settings, source = verified

        def put(data, path):
            transport[path] = data.getvalue()
            return path

        monkeypatch.setattr(database_mock, 'upload_image_to_supabase', put)
        candidates = call(monkeypatch, 'chat', settings)
        assert count(candidates) == 2
        source['html'] = guest(notice)
        assert count(handoff(candidates)) == (2 if ok else 0)

    def test_each_read(self, private, images, verified, notice, ok):
        settings, source = verified
        batch, urls = stage(images, settings=settings)
        batch.commit()
        source['html'] = guest(notice)
        for key, url in urls.items():
            assert store.fetch(token(url)) == (images[key] if ok else None)


@pytest.mark.parametrize('old_format', [False, True])
@pytest.mark.parametrize('change', ['date', 'move', 'unsafe'])
def test_compound_edit(storage, local_sources, monkeypatch, change, old_format):
    with monkeypatch.context() as patch:
        if old_format:
            patch.setattr(pp, '_stamp_layout', lambda *a: None)
        first = production.render_package(*draft(3))
        pid = production.persist_new_project(first['draft'], first['rows'], first['images'])
    state = update.load_target(pid)
    d, rows = state['draft'], state['rows']
    d.subtitle = '夜公演'
    if change == 'date':
        d.event_date = date(2025, 1, 25)
    elif change == 'move':
        d.flyer_settings['venue_pos_x'] += 9
    else:
        d.flyer_settings['venue_pos_y'] = -400
    before = deepcopy(d.flyer_settings)
    with pytest.raises(pp.OutputStorageError):
        update.persist_update(d, rows, first['images'], state['revision'])
    if change == 'unsafe':
        with pytest.raises(production_layout.LayoutError):
            production.render_package(d, rows, logo=first['logo'], preserve_layout=True)
        assert update.load_target(pid)['revision'] == state['revision']
        return
    result = production.render_package(d, rows, logo=first['logo'], preserve_layout=True)
    assert d.flyer_settings == before
    assert result['draft'].flyer_settings['venue_pos_x'] == before['venue_pos_x']
    for key in ('grid', 'tt'):
        assert not production_layout.issues(result['metadata'][key])
        assert result['images'][key] != first['images'][key]
    update.persist_update(result['draft'], rows, result['images'], state['revision'])
    saved = update.load_target(pid)['draft']
    assert (saved.event_date, saved.subtitle) == (d.event_date, d.subtitle)
    assert pp.rendered_matches(result['images'], saved.settings, saved.flyer_settings[pp.KEY])


@pytest.mark.parametrize('kind', ['logo', 'background'])
@pytest.mark.parametrize('split', [None, '3'])
def test_reopened_chat_keeps_grid(monkeypatch, storage, local_sources, kind, split):
    d, rows = draft(3)
    if split:
        d.grid_settings.update(rows=1, row_counts_str=split)
    first = production.render_package(d, rows)
    pid = production.persist_new_project(first['draft'], rows, first['images'])
    saved = update.load_target(pid)
    state = chat._new()
    state.update(current=dict(draft=saved['draft'], rows=saved['rows'], logo=first['logo']),
                 saved=True, project_id=pid, baseline=saved['revision'], render_ready=True, images=first['images'])
    ops = [dict(op='asset', key=kind, target='', value='6'),
           dict(op='field', key='subtitle', target='', value=json.dumps('追加公演'))]
    monkeypatch.setattr(asset_service, 'list_assets_by_type', lambda _: [SimpleNamespace(id=6)])
    monkeypatch.setattr(asset_service, 'read_image_asset', lambda _: png('teal', (360, 100)))
    monkeypatch.setattr(chat.transport, '_credentials', lambda: ('offline',))
    monkeypatch.setattr(production_edits, 'interpret', lambda *a: dict(operations=ops, questions=[], summary='編集'))
    chat._edit(state, '架空素材を指定', 'fixture', None)
    result = state['current']['draft']
    assert state['render_ready'] and result.subtitle == '追加公演'
    assert result.grid_settings.get('row_counts_str') == split
    assert result.flyer_settings['bg_id' if kind == 'background' else 'logo_id'] == 6
    assert pp.rendered_matches(state['images'], result.settings, result.flyer_settings[pp.KEY])
