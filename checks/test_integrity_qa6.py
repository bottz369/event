"""QA6. Fictional 2025 shows with in-memory transport and a disposable database."""
from datetime import date

import pytest

from bot.image_delivery import handoff
from checks.test_artist_automation import database_mock, offline
from checks.test_artist_evidence import NAME, URL, PHOTO
from checks.test_delivery_guards import package_for, staged, chat, wizard
from checks.test_delivery_qa3 import transport, count
from checks.test_final_layout import draft, local_font, local_sources
from checks.test_preview_provenance import PAIR, verified, storage
from checks.test_publication_qa4 import gallery
from checks.test_unknown_qa4 import page, GRANT
from models import TimetableRowDraft
from services import artist_web as web, project_previews as pp, production_service as production
from services import line_production_save, production_update, image_quality
from services.artist_evidence import EvidencePage

BAN = '本ページ掲載の集合アー写の使用を禁止します。'


@pytest.mark.parametrize('label', ['更新情報 宣材写真', '掲載 集合アー写', 'News press photo', '架空月組 写真'])
@pytest.mark.parametrize('tag', ['section', 'figure', 'div'])
def test_notice_scope(label, tag):
    html = page(f'<{tag}><img src="/icon.png" alt="{label}"><p>{BAN}</p></{tag}>')
    assert EvidencePage(URL, html).image_reason(NAME, PHOTO, GRANT)


@pytest.mark.parametrize('attr', ['alt', 'title', 'aria-label'])
@pytest.mark.parametrize('item', ['img src="/news.png"', 'div'])
def test_attribute_veto(attr, item):
    html = page(f'<section><{item} {attr}="{NAME}の写真は使用禁止です。"></section>')
    assert EvidencePage(URL, html).image_reason(NAME, PHOTO, GRANT)


@pytest.mark.parametrize('text,hold', [
    ('ロゴだけは申請が必要です。', False),
    ('ロゴのみは事前申請が必要です。', False),
    ('ロゴのみ利用可能です。', True),
    ('ロゴだけは申請が必要です。写真は使用禁止です。', True),
])
def test_logo_scope(text, hold):
    html = page(f'<section><h2>ロゴ</h2><p>{text}</p></section>')
    assert bool(EvidencePage(URL, html).image_reason(NAME, PHOTO, GRANT)) == hold


@pytest.mark.parametrize('route', ['new', 'line', 'update'])
@pytest.mark.parametrize('edit', ['day', 'duration', 'order', 'ticket', 'layout'])
def test_save_rejects_stale_inputs_before_upload(monkeypatch, database_mock, route, edit):
    d, rows = draft(3)
    if route == 'update':
        d.id = 1
    d.flyer_settings[pp.KEY] = pp.snapshot(PAIR, d.settings, draft=d, rows=rows)
    if edit == 'day':
        d.event_date = date(2025, 1, 12)
    elif edit == 'duration':
        rows[0].duration += 15
    elif edit == 'order':
        rows.reverse()
    elif edit == 'ticket':
        d.ticket_notes.append('架空の追記')
    else:
        d.grid_settings['columns'] = 4
    monkeypatch.setattr(pp, 'prepare_for_settings', lambda *args: pytest.fail('storage reached'))
    with pytest.raises(pp.OutputStorageError, match='公演内容'):
        if route == 'new':
            production.persist_new_project(d, rows, images=PAIR)
        elif route == 'line':
            line_production_save.persist(d, rows, PAIR, None, 'a'*32)
        else:
            production_update.persist_update(d, rows, PAIR, 'reviewed')


def test_render_stamps_source_and_artwork(local_sources):
    d, rows = draft(6)
    pkg = production.render_package(d, rows)
    rows.reverse()
    assert image_quality.current_pair(pkg['draft'], pkg['images'], pkg)
    pkg['logo'] = PAIR['tt']
    assert not image_quality.current_pair(pkg['draft'], pkg['images'], pkg)
    pkg['rows'].reverse()
    with pytest.raises(pp.OutputStorageError):
        pp.require_render_source(pkg['draft'], pkg['rows'])


def test_change_during_upload(monkeypatch):
    d, rows = draft(2)
    d.flyer_settings[pp.KEY] = pp.snapshot(PAIR, d.settings, draft=d, rows=rows)

    def upload(*args):
        rows[0].duration += 1

    monkeypatch.setattr(pp, 'prepare_for_settings', upload)
    with pytest.raises(pp.OutputStorageError, match='保存中'):
        pp.prepare_reviewed(d, rows, PAIR)


@pytest.mark.parametrize('route', ['wizard', 'chat'])
@pytest.mark.parametrize('edit', ['stable', 'day', 'append', 'logo'])
def test_same_revision(transport, monkeypatch, database_mock, route, edit):
    def put(file, path):
        transport[path] = file.getvalue()
        return path
    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', put)
    pkg = package_for({})
    if route == 'wizard':
        messages = wizard._status(wizard.Session(stage='preview', package=pkg))
    else:
        state = staged(pkg)
        messages = chat._status(state)
        pkg = state['current']
    assert count(messages) == 2
    if edit == 'day':
        pkg['draft'].event_date = date(2025, 1, 12)
    elif edit == 'append':
        pkg['rows'].append(TimetableRowDraft(artist_name='架空組'))
    elif edit == 'logo':
        pkg['logo'] = PAIR['grid']
    assert count(handoff(messages)) == (2 if edit == 'stable' else 0)


@pytest.mark.parametrize('fault', ['withdraw', 'swap'])
def test_gallery_revalidation(gallery, monkeypatch, fault):
    pid, settings, source, objects, saved = gallery
    paths = saved[pp.KEY]['originals']
    get = web.requests.get
    hits = []

    def read(url, **kwargs):
        reply = get(url, **kwargs)
        hits.append(url)
        if len(hits) == 4:
            if fault == 'withdraw':
                source['html'] = page(f'<div title="{BAN}">お知らせ</div>')
            else:
                objects[paths['tt']] = PAIR['grid']
        return reply

    monkeypatch.setattr(web.requests, 'get', read)
    card = pp.preview_card(saved, pid, settings)
    assert len(hits) >= 4
    assert not card['downloads'] and not card['images']
