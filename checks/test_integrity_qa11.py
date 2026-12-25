"""QA11: offline publication, evidence and chat tests with fictional 2025 shows."""
from datetime import date
from types import SimpleNamespace

import pytest

from bot import production_chat as chat
from checks.test_artist_automation import database_mock, offline
from checks.test_final_layout import draft, local_font, local_sources
from checks.test_integrity_qa8 import guest
from checks.test_integrity_qa9 import reason
from checks.test_preview_provenance import PAIR, png, storage
from checks.test_private_qa3 import images, private, stage, store, token
from checks.test_unknown_qa4 import GRANT, page
from services import asset_service, production_edits
from services import production_service as production, production_update as update, project_previews as pp


@pytest.mark.parametrize('row', [
    '<table><tr><th>{}</th><td>{}</td></tr></table>',
    '<table><tr><td>{}</td><td><b title="{}">注記</b></td></tr></table>',
    '<dl><dt>{}</dt><dd>{}</dd></dl>',
])
@pytest.mark.parametrize('rule', ['掲載禁止', '事前申請が必要です。'])
def test_heading_does_not_override_photo(row, rule):
    def notice(name):
        return page('<section><h3>ロゴ</h3>' + row.format(name, rule) + '</section>')
    assert reason(notice('架空スターの集合写真'))
    assert not reason(notice('ロゴ'))


@pytest.mark.parametrize('separator', ['、', '※', '<br>', '｜', '：'])
def test_change_of_subject(separator):
    prefix = '架空月組の写真は掲載可' + separator
    assert reason(guest(prefix + '架空スターは掲載禁止です。'))
    assert not reason(guest('架空月組の写真は自社サイト以外では使用禁止です。'))


@pytest.mark.parametrize('message', [
    'All portrait usage rights have ended.',
    'We have revoked the grant for our portraits.',
    'Please freeze display of our group photos.',
    'The distribution of our photos must stop.',
    'Stop circulating all the band portraits.',
])
@pytest.mark.parametrize('element', ['<p>{}</p>', '<span title="{}">変更</span>', '<img alt="{}" src="/notice">'])
def test_rights_change_vs_caption(element, message):
    def notice(text):
        return page('<section><h3>お知らせ</h3>' + element.format(text) + '</section>')
    assert reason(notice(message))
    assert not reason(notice('Nonstop Tour 2025 group portraits'))


@pytest.mark.parametrize('predicate', [
    'の告知フライヤーへの掲載を許可します。', 'はイベント告知のためにお使いいただけます。',
])
def test_scope_of_explicit_grant(predicate):
    for name in ['アー写', 'ロゴ', 'アー写以外', '別グループのアー写', 'アー写（紙媒体のみ）']:
        grant = name + predicate
        assert bool(reason(page('').replace(GRANT, grant), grant)) == (name != 'アー写')


@pytest.mark.parametrize('role', ['tt_preview', 'grid', 'tt', 'grid_preview'])
@pytest.mark.parametrize('change', ['event_date', 'new_pair'])
def test_change_during_private_fetch(private, storage, database_mock, images, monkeypatch, role, change):
    pid = production.persist_new_project(*draft(3))
    before = pp.delivery_source(pid)[0]
    ticket, urls = stage(images, 'qa11:2025', pid, before)
    ticket.commit()
    target = token(urls[role])
    assert store.fetch(target) == images[role]
    check = pp.sources_current
    touched = []

    def during(*args, **kwargs):
        if not touched:
            touched.append(change)
            if change == 'event_date':
                with database_mock.SessionLocal.begin() as db:
                    db.get(database_mock.TimetableProject, pid).event_date = '2025-02-14'
            else:
                pp.save(pid, {'grid': png('orange'), 'tt': png('purple')})
                assert pp.delivery_source(pid)[0] == before
        return check(*args, **kwargs)

    monkeypatch.setattr(pp, 'sources_current', during)
    assert store.fetch(target) is None
    assert touched == [change] and not ticket.current()
    assert all(store.fetch(token(u)) is None for u in urls.values())


@pytest.mark.parametrize('mismatch', ['pair', 'project', 'checksum', None])
def test_bind_only_own_saved_pair(mismatch, database_mock, storage, private, images):
    pid = production.persist_new_project(*draft(3))
    ticket, urls = stage(images, 'qa11:save', pid, pp.delivery_source(pid)[0])
    other = production.persist_new_project(*draft(3)) if mismatch == 'project' else pid
    saved = pp.save(other, dict(PAIR, tt=png('purple')) if mismatch == 'pair' else PAIR)
    if mismatch:
        if mismatch == 'checksum':
            saved['checksum'] = 'invalid'
        with pytest.raises(store.DeliveryError):
            ticket.commit(publication=saved)
        assert not ticket.current()
        assert all(store.fetch(token(u)) is None for u in urls.values())
    else:
        ticket.commit(publication=saved)
        assert ticket.current()
        for role, url in urls.items():
            assert store.fetch(token(url)) == images[role]


@pytest.mark.parametrize('role', ['background', 'logo'])
def test_hold_recovers_only_on_successful_retry(role, monkeypatch, storage, local_sources):
    first = production.render_package(*draft(3), background=png('navy'), logo=png('white', (380, 95)))
    pid = production.persist_new_project(first['draft'], first['rows'], first['images'])
    loaded = update.load_target(pid)
    state = chat._new()
    state.update(current=dict(draft=loaded['draft'], rows=loaded['rows'], background=first['background'],
                              logo=first['logo'], anchors=first['metadata']['grid']),
                 project_id=pid, baseline=loaded['revision'], render_ready=True, saved=True, images=first['images'])
    ops = [dict(op='asset', key=role, target='', value='81')]
    monkeypatch.setattr(asset_service, 'read_image_asset', lambda _: b'bad PNG')
    monkeypatch.setattr(asset_service, 'list_assets_by_type', lambda _: [SimpleNamespace(id=81)])
    monkeypatch.setattr(production_edits, 'interpret', lambda *a: dict(operations=ops, questions=[], summary='更新'))
    monkeypatch.setattr(chat.transport, '_credentials', lambda: ('offline',))
    monkeypatch.setattr(chat, '_checkpoint', lambda *a: None)
    monkeypatch.setattr(chat, '_queue', lambda *a: [])
    messages = []
    monkeypatch.setattr(chat.transport, '_push', lambda u, m, c: messages.extend(m))
    for action in ('edit', 'resume', 'status'):
        chat._run('offline', None, state, action, '素材を指定' if action == 'edit' else '')
        assert not state['images'] and not chat._images_current(state)
        assert state['held_assets'] == [role]
    assert not any(m.get('type') == 'image' for m in messages)
    monkeypatch.setattr(asset_service, 'read_image_asset', lambda _: png('olive', (380, 95)))
    chat._edit(state, '素材を再指定', 'offline', None)
    assert not state['held_assets'] and chat._images_current(state)
    assert state['images'] != first['images']


@pytest.mark.parametrize('n', [3, 6, 12])
def test_removing_subtitle_after_reload(storage, local_sources, n):
    d, rows = draft(n)
    d.subtitle = '架空昼公演'
    first = production.render_package(d, rows)
    pid = production.persist_new_project(first['draft'], rows, first['images'])
    s = update.load_target(pid)
    d = s['draft']
    d.subtitle = ''
    d.event_date = date(2025, 2, 8)
    d.flyer_settings['venue_pos_x'] -= 8
    d.flyer_settings['venue_pos_y'] -= 3
    saved = production.render_package(d, s['rows'], logo=first['logo'], preserve_layout=True)
    live = production.render_package(d, s['rows'], logo=first['logo'], preserve_layout=True,
                                     anchors=first['metadata']['grid'])
    assert saved['images'] == live['images'] != first['images']
    assert update.persist_update(saved['draft'], s['rows'], saved['images'], s['revision']) == pid
