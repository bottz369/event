"""Offline 2025 productions. Use real evidence checks, PNGs and SQLite persistence."""
from copy import deepcopy
from datetime import date
import hashlib
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from checks.test_artist_automation import database_mock, offline
from checks.test_artist_evidence import NAME, evidence, page_html
from models import ProjectDraft, TimetableRowDraft
from services import artist_automation as auto, artist_web as web, project_previews as pp


def png(color, size=(200, 250)):
    data = io.BytesIO()
    Image.new('RGBA', size, color).save(data, 'PNG')
    return data.getvalue()


PAIR = {'grid': png('navy'), 'tt': png('teal')}
PHOTO = png((6, 244, 6), (900, 500))


def draft_for(settings):
    return ProjectDraft(title='架空公演', event_date=date(2025, 1, 11), venue_name='架空会場',
                        settings=settings, grid_settings=dict(order=[NAME], row_counts_str='1'))


@pytest.fixture
def storage(monkeypatch, database_mock):
    url = Mock(side_effect=lambda path: 'https://storage.invalid/' + path)
    monkeypatch.setattr(database_mock, 'get_image_url', url)
    objects = {legacy()[pp.KEY]['originals']['grid']: PAIR['grid']}

    def put(file, path):
        objects[path] = file.getvalue()
        return path

    def get(location, **kwargs):
        path = location.removeprefix('https://storage.invalid/')
        return Mock(status_code=200 if path in objects else 404, content=objects.get(path, b''))

    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', put)
    monkeypatch.setattr(web.requests, 'get', get)
    return url


def save_fixture(db_module, flyer, settings):
    with db_module.SessionLocal() as db:
        row = db_module.TimetableProject(id=1, title='架空公演', event_date=date(2025, 1, 11),
                                         flyer_json=json.dumps(flyer), settings_json=json.dumps(settings))
        db.add(row)
        if not pp._legacy(flyer[pp.KEY]):
            pp.bind_project(flyer[pp.KEY], db, row)
            row.flyer_json = json.dumps(flyer)
        db.commit()


@pytest.fixture
def verified(monkeypatch, database_mock):
    source = dict(html=page_html(), photo=PHOTO)
    monkeypatch.setattr(web, 'discover', lambda _: {NAME: evidence()})
    monkeypatch.setattr(web, 'fetch', lambda _, image=False: source['photo'] if image else source['html'].encode())
    event = dict(event_date='2025-01-11', event_name='架空公演', artists=[NAME])
    auto.research(event, '')
    settings = {}
    auto.prepare(event, [NAME], settings)
    assert settings['artist_photos'][NAME].startswith('artist_research/')
    return settings, source


def legacy():
    return {pp.KEY: dict(version=1, images={'grid': pp.thumbnail(PAIR['grid'])},
                         originals={'grid': 'project_outputs/' + hashlib.sha256(PAIR['grid']).hexdigest() + '/grid.png'})}


@pytest.mark.parametrize('context', [None, 'broken', 'null', {}, {'artist_photos': {}},
                                     {'artist_photos': []}, {auto.META: {}},
                                     {'artist_photos': {NAME: 'artist_research/old.jpg'}},
                                     {auto.META: {NAME: {'validator': 1}}}])
def test_unconfirmed_legacy_has_no_thumbnail_or_link(storage, context):
    old = legacy()
    assert pp.downloads(old, 1, context) == pp.decode(old, context) == {}
    storage.assert_not_called()
    assert old == legacy()


@pytest.mark.parametrize('context', [{'artist_photos': {NAME: 'manual.jpg'}},
                                     {'artist_photos': {NAME: 'line_media/manual.png'}}])
def test_legacy_manual_history_is_visible_with_saved_context(storage, context, database_mock):
    save_fixture(database_mock, legacy(), context)
    original = json.dumps(legacy())
    card = pp.preview_card(original, 1, json.dumps(context))
    assert set(card['images']) == set(card['downloads']) == {'grid'}
    assert card['downloads']['grid'].endswith('?download=flyer_1_grid.png')
    assert pp.downloads(original, 1) == {}


def test_legacy_edit_cannot_turn_unknown_automatic_png_into_manual_history(database_mock, storage):
    from repositories import project_repo
    old = legacy()
    row = database_mock.TimetableProject(id=1, flyer_json=json.dumps(old),
        settings_json=json.dumps({'artist_photos': {NAME: 'artist_research/old.jpg'}}))
    draft = draft_for({'artist_photos': {NAME: 'manual.png'}})
    project_repo.apply_draft(row, draft)
    assert not pp.downloads(row.flyer_json, 1, row.settings_json)
    assert json.loads(row.flyer_json)[pp.KEY]['originals'] == old[pp.KEY]['originals']
    storage.assert_not_called()


def test_stamped_manual_photo_ignores_unrelated_research_and_upgrades(monkeypatch, storage, database_mock):
    settings = {'artist_photos': {NAME: 'manual.png'}, auto.META: {NAME: {'validator': 1}}}
    check = Mock(side_effect=AssertionError('manual photos have no automatic source to recheck'))
    monkeypatch.setattr(auto, 'render_evidence_current', check)
    assert pp.rendered_matches(PAIR, settings, None)
    saved = {pp.KEY: pp.prepare_for_settings(PAIR, settings)}
    save_fixture(database_mock, saved, settings)
    monkeypatch.setattr(web, 'VERSION', web.VERSION + 1)
    assert set(pp.downloads(saved, 1, settings)) == set(PAIR)
    check.assert_not_called()


@pytest.mark.parametrize('change', ['no_stamp', 'legacy', 'removed', 'manual', 'record', 'version', 'swapped'])
def test_cached_pair_cannot_be_relabelled(monkeypatch, database_mock, verified, change):
    settings, _ = verified
    images = dict(PAIR)
    rendered = pp.snapshot(images, settings)
    assert pp.rendered_matches(images, settings, rendered)
    if change == 'no_stamp':
        rendered = None
    elif change == 'legacy':
        rendered = legacy()[pp.KEY]
    elif change == 'removed':
        settings.clear()
    elif change == 'manual':
        settings['artist_photos'][NAME] = 'manual.png'
    elif change == 'record':
        settings[auto.META][NAME]['grant'] = '変更後'
    elif change == 'version':
        monkeypatch.setattr(web, 'VERSION', web.VERSION + 1)
    else:
        images['grid'], images['tt'] = images['tt'], images['grid']
    upload = Mock()
    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', upload)
    assert not pp.rendered_matches(images, settings, rendered)
    with pytest.raises(pp.OutputStorageError):
        pp.prepare_for_settings(images, settings, rendered)
    upload.assert_not_called()


@pytest.mark.parametrize('change', ['revoked', 'replaced', 'validator', 'manual', 'thumbnail', 'original'])
def test_saved_artifact_is_bound_to_current_sources_and_exact_files(monkeypatch, storage, verified, change, database_mock):
    settings, source = verified
    payload = pp.prepare_for_settings(PAIR, settings, pp.snapshot(PAIR, settings))
    saved = {pp.KEY: payload}
    save_fixture(database_mock, saved, settings)
    assert payload['provenance']['validator'] == web.VERSION
    assert NAME in payload['provenance']['evidence']
    assert set(pp.downloads(saved, 1, settings)) == set(pp.decode(saved, settings)) == set(PAIR)
    storage.reset_mock()
    assert pp.downloads(saved, 1) == {}
    if change == 'revoked':
        source['html'] = page_html(grant=evidence()['permission_quote'] + '写真は事前連絡が必要です。')
    elif change == 'replaced':
        source['photo'] = png('blue', (900, 500))
    elif change == 'validator':
        monkeypatch.setattr(web, 'VERSION', web.VERSION + 1)
    elif change == 'manual':
        settings['artist_photos'][NAME] = 'manual.png'
    elif change == 'thumbnail':
        payload['images']['tt'] = payload['images']['grid']
    else:
        payload['originals']['grid'] = 'project_outputs/' + 'c' * 64 + '/grid.png'
    assert not pp.downloads(saved, 1, settings)
    assert not pp.decode(saved, settings)
    storage.assert_not_called()


@pytest.mark.parametrize('color', ['red', 'white', 'black', (0, 100, 100, 0)])
def test_no_upload_even_of_good_first_variant_if_other_is_abnormal(monkeypatch, database_mock, color):
    upload = Mock()
    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', upload)
    with pytest.raises(ValueError):
        pp.prepare(dict(PAIR, tt=png(color)))
    upload.assert_not_called()


def test_saved_project_rechecks_before_upload_and_never_caches_links(monkeypatch, database_mock, verified, storage):
    from services import project_service, production_service
    if project_service.st is not None:
        # A Streamlit suite collected alongside these bot fixtures may have
        # already decorated list_project_cards before database_mock disabled it.
        monkeypatch.setitem(sys.modules, 'streamlit', project_service.st)
    settings, source = verified
    pid = production_service.persist_new_project(draft_for(settings), [])
    saved = pp.save(pid, PAIR, settings=settings)
    monkeypatch.setattr(project_service, 'SessionLocal', database_mock.SessionLocal)
    check = Mock(wraps=auto.render_evidence_current)
    monkeypatch.setattr(auto, 'render_evidence_current', check)
    project_service.list_project_cards.clear()
    try:
        card, = project_service.list_project_cards()
        assert card['preview_status'] == 'check' and not card['images'] and not card['downloads']
        check.assert_not_called()
        assert set(project_service.get_project_preview(pid)['downloads']) == set(PAIR)
        check.assert_called_once()
        storage.reset_mock()
        source['html'] = page_html(grant='この写真は利用できません。')
        held = project_service.get_project_preview(pid)
        assert held['preview_status'] == 'held' and not held['images'] and not held['downloads']
        storage.assert_not_called()
        upload = Mock()
        monkeypatch.setattr(database_mock, 'upload_image_to_supabase', upload)
        with pytest.raises(pp.OutputStorageError):
            pp.save(pid, PAIR)
        upload.assert_not_called()
        with database_mock.SessionLocal() as db:
            row = db.get(database_mock.TimetableProject, pid)
            assert json.loads(row.flyer_json)[pp.KEY] == saved
    finally:
        project_service.list_project_cards.clear()


def test_second_upload_failure_does_not_replace_saved_pair(monkeypatch, database_mock):
    from services import production_service
    pid = production_service.persist_new_project(draft_for({}), [])
    saved = pp.save(pid, PAIR)
    upload = Mock(side_effect=['stored', None])
    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', upload)
    with pytest.raises(pp.OutputStorageError):
        pp.save(pid, dict(PAIR, grid=png('purple')))
    assert upload.call_count == 2
    with database_mock.SessionLocal() as db:
        assert json.loads(db.get(database_mock.TimetableProject, pid).flyer_json)[pp.KEY] == saved


def test_source_edit_during_upload_cannot_publish_under_different_settings(monkeypatch, database_mock, verified):
    from services import production_service
    settings, _ = verified
    pid = production_service.persist_new_project(draft_for(settings), [])
    saved = pp.save(pid, PAIR, settings=settings)

    def replace_photo(_, path):
        if path.endswith('/grid.png'):
            with database_mock.SessionLocal() as db:
                row = db.get(database_mock.TimetableProject, pid)
                row.settings_json = json.dumps({'artist_photos': {NAME: 'manual.png'}})
                db.commit()
        return path

    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', replace_photo)
    with pytest.raises(ValueError, match='変更'):
        pp.save(pid, dict(PAIR, grid=png('purple')), settings=settings)
    with database_mock.SessionLocal() as db:
        row = db.get(database_mock.TimetableProject, pid)
        assert json.loads(row.flyer_json)[pp.KEY] == saved
        assert not pp.downloads(row.flyer_json, pid, row.settings_json)


def test_production_update_checks_rights_again_before_starting_transaction(monkeypatch, database_mock, verified):
    from services import production_update
    settings, source = verified
    draft = draft_for(settings)
    draft.id = 1
    draft.flyer_settings[pp.KEY] = pp.snapshot(PAIR, settings)
    source['html'] = page_html(grant='利用許可を取り消しました。')
    upload = Mock()
    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', upload)
    with pytest.raises(pp.OutputStorageError):
        production_update.persist_update(draft, [], PAIR, 'baseline')
    upload.assert_not_called()


def test_native_update_replaces_both_originals_and_retry_keeps_latest(database_mock, verified, storage):
    from services import line_production_save, production_update
    settings, _ = verified
    draft = draft_for(settings)
    draft.flyer_settings[pp.KEY] = pp.snapshot(PAIR, draft.settings)
    pid = line_production_save.persist(draft, [], PAIR, '', 'a' * 32)
    target = production_update.load_target(pid)
    changed = target['draft']
    changed.settings['artist_photos'][NAME] = 'manual.png'
    next_pair = dict(grid=png('gold'), tt=png('purple'))
    changed.flyer_settings[pp.KEY] = pp.snapshot(next_pair, changed.settings)
    assert line_production_save.persist(changed, [], next_pair, target['revision'], 'b' * 32) == pid
    assert line_production_save.persist(draft, [], PAIR, '', 'a' * 32) == pid
    with database_mock.SessionLocal() as db:
        row = db.query(database_mock.TimetableProject).one()
        preview = json.loads(row.flyer_json)[pp.KEY]
        assert pp.rendered_matches(next_pair, changed.settings, preview)
        links = pp.downloads(row.flyer_json, pid, row.settings_json)
        for kind, blob in next_pair.items():
            assert hashlib.sha256(blob).hexdigest() in links[kind]


def test_native_size_render_to_saved_pair(monkeypatch, database_mock, verified, storage):
    import logic_grid
    import numpy as np
    from constants import FONT_DIR
    from services import font_service, production_service, production_update
    font = Path(FONT_DIR) / 'keifont.ttf'
    if not font.is_file():
        pytest.skip('native keifont.ttf unavailable')
    monkeypatch.setattr(font_service, 'SessionLocal', database_mock.SessionLocal)
    monkeypatch.setattr(logic_grid, 'get_image_url', storage)
    monkeypatch.setattr(database_mock, 'supabase', Mock())
    settings, _ = verified
    expected = 'https://storage.invalid/' + settings['artist_photos'][NAME]
    get_stored = web.requests.get
    def get(url, **kwargs):
        if url == expected:
            return Mock(status_code=200, content=web.clean_photo(PHOTO))
        return get_stored(url, **kwargs)
    monkeypatch.setattr(web.requests, 'get', get)
    draft = draft_for(deepcopy(settings))
    draft.settings['event_format'] = {'enabled': False}
    rows = [TimetableRowDraft(artist_name=NAME, duration=15, grid_no=1)]
    package = production_service.render_package(draft, rows, png('navy', (1080, 1350)))
    images = package['images']
    for blob in images.values():
        image = Image.open(io.BytesIO(blob))
        assert image.size == (1080, 1350)
        r, g, b = np.asarray(image.convert('RGB'), dtype='int16').transpose(2, 0, 1)
        assert ((g - r > 35) & (g - b > 35)).sum() > 1000
    pid = production_service.persist_new_project(package['draft'], package['rows'], images)
    saved = production_update.load_target(pid)['draft']
    assert pp.rendered_matches(images, saved.settings, saved.flyer_settings[pp.KEY])
    assert set(pp.downloads(saved.flyer_settings, pid, saved.settings)) == set(PAIR)


@pytest.fixture(scope='module')
def streamlit_runtime():
    return pytest.importorskip('streamlit')


@pytest.fixture
def ui(streamlit_runtime, monkeypatch, database_mock):
    monkeypatch.setitem(sys.modules, 'streamlit', streamlit_runtime)
    return pytest.importorskip('streamlit.testing.v1')


def _browser_app():
    from views import project_browser
    project_browser.render()


def test_gallery_only_exposes_checked_links_on_requested_rerun(monkeypatch, ui):
    from services import project_service
    card = dict(id=12, event_date='2025-01-11', title='架空公演', venue='架空会場', subtitle='',
                images={}, downloads={}, preview_status='check')
    current = dict(images=PAIR, downloads={k: f'https://storage.invalid/{k}' for k in PAIR},
                   preview_status='current')
    check = Mock(side_effect=[current, dict(images={}, downloads={}, preview_status='held')])
    monkeypatch.setattr(project_service, 'list_project_cards', lambda: [card])
    monkeypatch.setattr(project_service, 'get_project_preview', check)
    at = ui.AppTest.from_function(_browser_app).run()
    def images():
        return at.get('imgs') or at.get('image')
    assert not at.exception and not at.get('link_button')
    check.assert_not_called()
    at.button(key='btn_browser_check_12').click().run()
    assert not at.exception and len(at.get('link_button')) == len(images()) == 2
    at.run()
    assert not at.get('link_button') and not images()
    at.button(key='btn_browser_check_12').click().run()
    assert not at.exception and not at.get('link_button') and not images()
    assert any('再生成' in warning.value for warning in at.warning)


def test_flyer_session_rechecks_sources_for_single_and_zip_exports(monkeypatch, ui, verified):
    from views import flyer
    settings, source = verified
    draft = draft_for(settings)
    monkeypatch.setattr(flyer.session_manager, 'get_draft_project', lambda: draft)
    session = {}
    monkeypatch.setattr(flyer, 'st', SimpleNamespace(session_state=session))
    session['flyer_last_generated_params'] = flyer._flyer_preview_signature()
    assert flyer._flyer_sources_current()
    session['last_generated_grid_image'] = PAIR['grid']
    session['grid_preview_sources'] = pp.source_signature({})
    assert not flyer._flyer_sources_current()
    session['grid_preview_sources'] = pp.source_signature(draft.settings)
    assert flyer._flyer_sources_current()
    source['html'] = page_html(grant='写真は事前連絡が必要です。')
    assert not flyer._flyer_sources_current()
    settings.clear()
    assert not flyer._flyer_sources_current()
