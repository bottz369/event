"""QA7 regressions, limited to fictional 2025 drafts and mock images."""
from copy import deepcopy
from datetime import date
import json
from types import SimpleNamespace

import pytest

from bot import production_chat as chat
from checks.test_artist_automation import database_mock, offline
from checks.test_artist_evidence import NAME, PHOTO, URL
from checks.test_final_layout import draft, local_font, local_sources
from checks.test_preview_provenance import PAIR, storage, png
from checks.test_unknown_qa4 import page, CARD, GRANT
from services import image_quality, line_production_save, production_service, production_update
from services import project_previews as pp
from services.artist_evidence import EvidencePage


def blocked(extra):
    return bool(EvidencePage(URL, page(extra)).image_reason(NAME, PHOTO, GRANT))


@pytest.mark.parametrize('term', [
    '以外は使用禁止です。', 'を除き、掲載を禁止します。', '以外は許可が必要です。',
    'を含め、どの写真も使用禁止です。', 'を含む全素材は配布禁止です。',
    'を除いた写真は使用禁止です。', 'をはじめ、いずれの写真も使用禁止です。',
])
@pytest.mark.parametrize('attr', [False, True])
def test_guest_scope(term, attr):
    text = '架空月組の写真' + term
    body = f'<span title="{text}">条件</span>' if attr else text
    assert blocked(f'<figure><img alt="架空月組 宣材写真" src="/guest.jpg">{body}</figure>')


@pytest.mark.parametrize('body', [
    '<p aria-hidden="true">架空スターの集合写真は使用禁止です。</p>',
    '<div aria-hidden="true"><p>全ての写真は使用禁止です。</p></div>',
    '<p>アー写の掲載は<span aria-hidden="true">禁止</span>です。</p>',
    '<img aria-hidden="true" alt="写真の使用は禁止です。" src="/mark.png">',
    '<img alt="Please stop using our group portraits." src="/note.png">',
    '<div title="Discontinue using these photographs.">Notice</div>',
    '<p>整理券の配布は終了しました。アー写も使用禁止です。</p>',
    '<p>ロゴのみ、事前申請が必要です。写真は使用禁止です。</p>',
    '<p>ロゴ以外は使用禁止です。</p>',
])
def test_revocation(body):
    assert blocked(f'<section><h2>お知らせ</h2>{body}</section>')


@pytest.mark.parametrize('body', [
    '<div style="display:none" aria-hidden="true">写真は使用禁止です。</div>',
    '<template><p aria-hidden="true">写真は使用禁止です。</p></template>',
    '<figure><img alt="架空月組 宣材写真" src="/guest.jpg">架空月組の写真は使用禁止です。</figure>',
    '<section><h2>ロゴ</h2>ロゴのみ、事前申請が必要です。</section>',
    '<section><h2>ロゴ</h2>ロゴに限り、申請が必要です。</section>',
    '<section><h2>ロゴ</h2>ロゴだけは事前の申請が必要です。</section>',
    '<p>整理券の配布は終了しました。</p>',
])
def test_unaffected(body):
    assert not blocked(body)


def test_aria_hidden_cannot_create_a_license():
    html = page('').replace(CARD, CARD.replace('<p>', '<p aria-hidden="true">'))
    assert EvidencePage(URL, html).image_reason(NAME, PHOTO, GRANT)


def saved_pair():
    d, rows = draft(3)
    d.flyer_settings[pp.KEY] = pp.snapshot(PAIR, d.settings, draft=d, rows=rows)
    pid = production_service.persist_new_project(d, rows, images=PAIR)
    return production_update.load_target(pid)


@pytest.mark.parametrize('route', ['update', 'line'])
@pytest.mark.parametrize('change', ['day', 'duration', 'order', 'hide', 'ticket', 'venue', 'layout', 'logo_id', 'bg_id'])
def test_reopened_source_is_immutable(storage, change, route):
    state = saved_pair()
    d, rows = state['draft'], state['rows']
    assert d.flyer_settings[pp.KEY]['render_source'] == pp.render_source(d, rows)
    if change == 'day':
        d.event_date = date(2025, 1, 12)
    elif change == 'duration':
        rows[0].duration += 15
    elif change == 'order':
        rows.reverse()
    elif change == 'hide':
        rows[-1].is_hidden = True
    elif change == 'ticket':
        d.tickets[0].price = '3900'
    elif change == 'venue':
        d.venue_name = '架空会場別館'
    elif change == 'layout':
        d.grid_settings['columns'] = 7
    else:
        d.flyer_settings[change] = 2025
    with pytest.raises(pp.OutputStorageError):
        if route == 'line':
            line_production_save.persist(d, rows, PAIR, state['revision'], 'b'*32)
        else:
            production_update.persist_update(d, rows, PAIR, state['revision'])
    assert production_update.load_target(d.id)['revision'] == state['revision']


def test_fresh_render_and_repeat_save(storage, local_sources):
    first = production_service.render_package(*draft(3))
    pid = production_service.persist_new_project(first['draft'], first['rows'], first['images'])
    state = production_update.load_target(pid)
    d, rows = state['draft'], state['rows']
    d.event_date = date(2025, 1, 12)
    fresh = production_service.render_package(d, rows, logo=first['logo'], preserve_layout=True)
    production_update.persist_update(fresh['draft'], fresh['rows'], fresh['images'], state['revision'])
    next_state = production_update.load_target(d.id)
    restored = next_state['draft']
    assert restored.event_date == d.event_date
    pp.require_render_source(restored, next_state['rows'])
    assert not pp.rendered_matches(first['images'], restored.settings, restored.flyer_settings[pp.KEY])
    assert production_update.persist_update(restored, next_state['rows'], fresh['images'],
                                            next_state['revision']) == d.id


def test_legacy_uses_saved_evidence(storage, database_mock):
    state = saved_pair()
    pid = state['draft'].id
    with database_mock.SessionLocal.begin() as db:
        project = db.get(database_mock.TimetableProject, pid)
        data = json.loads(project.flyer_json)
        stamp = data[pp.KEY]
        stamp.pop('render_source')
        stamp.pop('checksum')
        stamp['checksum'] = pp._digest(stamp)
        project.flyer_json = json.dumps(data)
    old = production_update.load_target(pid)
    pp.require_render_source(old['draft'], old['rows'])
    old['rows'].reverse()
    with pytest.raises(pp.OutputStorageError):
        pp.require_render_source(old['draft'], old['rows'])


def test_replaced_generation_cannot_be_restored(storage):
    old = saved_pair()
    d = old['draft']
    next_d = deepcopy(d)
    next_pair = dict(grid=png('blue'), tt=png('purple'))
    next_d.flyer_settings[pp.KEY] = pp.snapshot(next_pair, d.settings, draft=next_d, rows=old['rows'])
    production_update.persist_update(next_d, old['rows'], next_pair, old['revision'])
    with pytest.raises(ValueError):
        production_update.persist_update(d, old['rows'], PAIR, old['revision'])
    latest = production_update.load_target(d.id)['draft']
    assert pp.rendered_matches(next_pair, latest.settings, latest.flyer_settings[pp.KEY])


def test_actual_chat_save_binds_allocated_ids(monkeypatch, storage, local_sources):
    from services import asset_service
    state = chat._new()
    pkg = production_service.render_package(*draft(3), background=png('navy'))
    state.update(current=pkg, images=pkg['images'], render_ready=True)
    monkeypatch.setattr(chat, '_checkpoint', lambda *args: None)
    ids = {'background': 81, 'logo': 82}
    monkeypatch.setattr(asset_service, 'upload_image_asset', lambda data, fn, role, title:
                        SimpleNamespace(id=ids[role]))
    chat._save(state, 'test', None)
    saved = state['current']
    assert chat._images_current(state)
    assert saved['draft'].flyer_settings['bg_id'] == 81
    assert saved['draft'].flyer_settings['logo_id'] == 82
    saved['draft'].flyer_settings['bg_id'] += 1
    assert not image_quality.current_pair(saved['draft'], state['images'], saved)


@pytest.mark.parametrize('kind', ['background', 'logo'])
def test_changed_artwork_cannot_be_relabelled(kind):
    d, rows = draft(3)
    package = dict(draft=d, rows=rows, background=PAIR['grid'], logo=PAIR['tt'])
    d.flyer_settings[pp.KEY] = pp.snapshot(PAIR, d.settings, draft=d, rows=rows,
                                           artwork=pp.artwork_source(package['background'], package['logo']))
    package[kind] = png('gold')
    with pytest.raises(pp.OutputStorageError):
        pp.assign_uploaded_artwork(package, kind, 81)
