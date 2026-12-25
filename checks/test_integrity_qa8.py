"""Cross-material rights and saved layouts. Only offline 2025 fixtures."""
from copy import deepcopy

import pytest

from bot.image_delivery import handoff
from checks.test_artist_automation import database_mock, offline, photo
from checks.test_artist_evidence import NAME, PHOTO, URL, evidence, saved_flow
from checks.test_delivery_qa3 import call, count, transport
from checks.test_final_layout import draft, local_font, local_sources
from checks.test_integrity_qa7 import saved_pair
from checks.test_preview_provenance import storage, verified
from checks.test_private_qa3 import images, private, stage, store, token
from checks.test_publication_qa4 import gallery
from checks.test_unknown_qa4 import GRANT, page
from services import artist_web as web, production_layout as layout, production_update
from services import production_service as production, project_previews as pp
from services.artist_evidence import EvidencePage


def guest(text):
    return page('<figure><img src="/guest.jpg" alt="架空月組 宣材写真">'
                f'<figcaption>{text}</figcaption></figure>')


REST = '架空月組の写真は使えますが、残りの写真は使用禁止です。'
LOCAL = '架空月組の写真は会員以外使用禁止です。'


@pytest.mark.parametrize('notice', [
    REST, '架空月組の写真は使えますが、ほかは利用禁止です。',
    '架空月組の写真も他グループの写真も掲載禁止です。',
    '架空月組の写真をのぞき、全部使用禁止です。',
    '架空月組の写真は会員以外使用禁止、残りの写真も掲載禁止です。',
    '架空月組の写真は公式サイト以外では禁止、他の写真も使用禁止です。',
    '架空月組の写真いがいは使用禁止です。',
])
@pytest.mark.parametrize('mark', ['{}', '<span title="{}">注意</span>'])
def test_second_subject_overrides_caption(notice, mark):
    assert EvidencePage(URL, guest(mark.format(notice))).image_reason(NAME, PHOTO, GRANT)


@pytest.mark.parametrize('notice', [
    LOCAL, '架空月組の写真は日曜日以外掲載禁止です。',
    '架空月組の写真は公式サイト以外での使用を禁止します。',
    '架空月組の写真は本人を除き使用禁止です。',
    '架空月組のすべての写真は利用禁止です。',
    '架空月組の写真は報道以外の用途では使用禁止です。',
])
def test_local_restriction_does_not_block_another_artist(notice):
    assert not EvidencePage(URL, guest(notice)).image_reason(NAME, PHOTO, GRANT)


@pytest.mark.parametrize('text, blocked', [
    ('ロゴは使用可能です。残りは使用禁止です。', True),
    ('ロゴをのぞき、全部使用禁止です。', True),
    ('ロゴだけは使用禁止です。', False),
    ('ロゴのみ、事前に申請してください。', False),
    ('ロゴに限り、クレジット表記が必要です。', False),
    ('当日券は完売しました。', False),
    ('アー写の使用に事前の申請は不要です。', False),
    ('当日券は完売しました。アー写は使用禁止です。', True),
    ('Please stop the use of our group photos.', True),
    ('Please take down all promotional photographs.', True),
])
def test_cross_asset_terms(text, blocked):
    header = 'ロゴ' if 'ロゴ' in text else 'お知らせ'
    html = page(f'<section><h3>{header}</h3><p>{text}</p></section>')
    assert bool(EvidencePage(URL, html).image_reason(NAME, PHOTO, GRANT)) is blocked


@pytest.mark.parametrize('notice, allowed', [(REST, False), (LOCAL, True)])
class TestPhotoUse:
    def test_registration(self, monkeypatch, database_mock, notice, allowed):
        monkeypatch.setattr(web, 'discover', lambda _: {NAME: evidence()})
        monkeypatch.setattr(web, 'fetch', lambda _, image=False: photo() if image else guest(notice).encode())
        _, settings, _, registered = saved_flow(database_mock, [NAME])
        assert registered == int(allowed)
        assert (NAME in settings['artist_photos']) is allowed

    def test_gallery(self, gallery, notice, allowed):
        pid, settings, source, _, saved = gallery
        source['html'] = guest(notice)
        card = pp.preview_card(saved, pid, settings)
        assert len(card['downloads']) == len(card['images']) == (2 if allowed else 0)

    def test_handoff(self, verified, monkeypatch, transport, database_mock, notice, allowed):
        settings, source = verified

        def upload(blob, path):
            transport[path] = blob.getvalue()
            return path

        monkeypatch.setattr(database_mock, 'upload_image_to_supabase', upload)
        messages = call(monkeypatch, 'chat', settings)
        assert count(messages) == 2
        source['html'] = guest(notice)
        assert count(handoff(messages)) == (2 if allowed else 0)

    def test_private_reads(self, private, images, verified, notice, allowed):
        settings, source = verified
        batch, urls = stage(images, settings=settings)
        batch.commit()
        assert store.fetch(token(urls['grid'])) == images['grid']
        source['html'] = guest(notice)
        for key, url in urls.items():
            assert store.fetch(token(url)) == (images[key] if allowed else None)


@pytest.mark.parametrize('size', [3, 6, 12])
def test_add_subtitle_on_reopen(storage, local_sources, size):
    first = production.render_package(*draft(size))
    pid = production.persist_new_project(first['draft'], first['rows'], first['images'])
    state = production_update.load_target(pid)
    d, rows = state['draft'], state['rows']
    d.subtitle = '第二部'
    before = deepcopy(d.flyer_settings)
    assert pp.added_subtitle(d, rows)
    fresh = production.render_package(d, rows, logo=first['logo'], preserve_layout=True)
    assert d.flyer_settings == before
    for key in ('grid', 'tt'):
        assert not layout.issues(fresh['metadata'][key])
        assert first['images'][key] != fresh['images'][key]
    production_update.persist_update(fresh['draft'], fresh['rows'], fresh['images'], state['revision'])
    saved = production_update.load_target(pid)['draft']
    assert saved.subtitle == '第二部'
    assert pp.rendered_matches(fresh['images'], saved.settings, saved.flyer_settings[pp.KEY])


def test_manual_position_not_reset(storage, local_sources):
    first = production.render_package(*draft(3))
    d, rows = first['draft'], first['rows']
    d.subtitle = '第二部'
    d.flyer_settings['venue_pos_y'] = -400
    assert not pp.added_subtitle(d, rows)
    with pytest.raises(layout.LayoutError):
        production.render_package(d, rows, logo=first['logo'], preserve_layout=True)


def test_initialize_frames_keeps_asset_ids(storage, local_sources):
    state = saved_pair()
    d = state['draft']
    d.flyer_settings.update(bg_id=2025, logo_id=11)
    fresh = production.render_package(d, state['rows'], preserve_layout=True)
    styles = fresh['draft'].flyer_settings
    assert (styles['bg_id'], styles['logo_id']) == (2025, 11)
    assert all(not layout.issues(meta) for meta in fresh['metadata'].values())
