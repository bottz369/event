"""Final raster checks using fictional 2025 inputs and local or mocked assets."""
from copy import deepcopy
from datetime import date
from io import BytesIO
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from constants import FONT_DIR
from models import ProjectDraft, TicketDraft, TimetableRowDraft
from models.event_format import KEY, new_part
from models.flyer_keys import FLYER_KEY_REGISTRY
from services import event_format_service, font_service, generation_service as generation
from services import production_layout as layout, production_service as production
from utils import flyer_generator as renderer


@pytest.fixture
def local_font(monkeypatch):
    font = Path(FONT_DIR) / 'keifont.ttf'
    if not font.is_file():
        pytest.skip('Local Japanese font unavailable')
    monkeypatch.setattr(font_service, 'ensure_font_path', lambda _: str(font))
    monkeypatch.setattr(font_service, 'ensure_font_available', lambda _: 'cached')
    return str(font)


def flyer(font, **styles):
    defaults = {entry.short_key: font if entry.short_key.endswith('_font') else entry.default
                for entry in FLYER_KEY_REGISTRY if entry.persist}
    return dict(bg_source=None, logo_source=None, main_source=Image.new('RGBA', (900, 1040), '#0786ab'),
                styles={**defaults, 'content_scale_w': 95, 'content_scale_h': 95, **styles},
                date_text='2025.1.11.SAT', venue_text='架空ホール', subtitle_text='',
                open_time='10:00', start_time='10:30', ticket_info_list=[], common_notes_list=[],
                system_fallback_filename=font)


def save_proof(name, raw):
    if os.environ.get('AUDIT_PNG_DIR'):
        (Path(os.environ['AUDIT_PNG_DIR']) / (name + '.png')).write_bytes(raw)


def test_default_moves_artwork_only_and_keeps_every_pixel_in_its_band(local_font, monkeypatch):
    args = flyer(local_font, venue_pos_x=70)
    before = deepcopy(args['styles'])
    load = renderer.load_image
    reads = []
    def fetch(source):
        if source == 'local-background':
            reads.append(source)
            return Image.new('RGBA', (108, 135), '#282828')
        return load(source)
    monkeypatch.setattr(renderer, 'load_image', fetch)
    args.update(bg_source='local-background')
    image, meta = renderer.create_flyer_image_shadow(**args)
    bounds = meta['bounds']
    assert reads == ['local-background']
    assert args['styles'] == before
    assert not layout.issues(meta)
    main = bounds['main'][0]
    assert main['bottom'] < bounds['date'][0]['top']
    assert bounds['time'][0]['bottom'] <= bounds['time'][1]['top']
    assert image.crop((main['left'], main['top'], main['right'], main['bottom'])).getcolors() == [
        ((main['right'] - main['left']) * (main['bottom'] - main['top']), (7, 134, 171, 255))]
    assert abs((bounds['venue'][0]['left'] + bounds['venue'][0]['right']) / 2 - 610) < 5


@pytest.mark.parametrize('kind', ['grid', 'tt'])
def test_saved_independent_height_and_position_survive_reopening(monkeypatch, local_font, kind):
    saved = {kind + '_scale_w': 70, kind + '_scale_h': 42, kind + '_pos_y': 230, 'venue_pos_x': 38}
    project = SimpleNamespace(flyer_json=json.dumps(saved), subtitle='', venue_name='架空ホール',
                              event_date=date(2025, 1, 11), open_time='10:00', start_time='10:30',
                              tickets_json='[]', ticket_notes_json='[]')
    monkeypatch.setattr(generation, 'SessionLocal', Mock())
    monkeypatch.setattr(generation.project_repo, 'get_project', lambda *a: project)
    monkeypatch.setattr(event_format_service, 'project_from_db', lambda _: None)
    source = Image.new('RGBA', (900, 900), '#0786ab')
    monkeypatch.setattr(generation, '_render_' + kind + '_image_for_project', lambda *a, **kw: source)
    kwargs = generation.build_flyer_kwargs_for_project(1, kind)
    assert kwargs['styles']['content_scale_h'] == 42
    expected, meta = renderer.create_flyer_image_shadow(main_source=source, check_layout=False, **kwargs)
    assert not layout.issues(meta)
    raw = generation.render_flyer_png_for_project(1, kind)
    assert Image.open(BytesIO(raw)).tobytes() == expected.tobytes()
    saved[kind + '_pos_y'] = -270
    project.flyer_json = json.dumps(saved)
    with pytest.raises(ValueError, match='重なり'):
        generation.render_flyer_png_for_project(1, kind)


@pytest.mark.parametrize('change', [
    dict(content_scale_w=72, content_scale_h=72, content_pos_y=-300),
    dict(venue_pos_x=900), dict(time_line_gap=-12), dict(time_size=10),
])
def test_invalid_manual_geometry_is_never_exported(local_font, change):
    args = flyer(local_font, **change)
    before = deepcopy(args['styles'])
    with pytest.raises(ValueError, match='配置'):
        renderer.create_flyer_image_shadow(**args)
    assert args['styles'] == before


def test_large_saved_free_notices_account_for_real_ink_and_shadow(local_font):
    args = flyer(local_font, event_free_viewing=True, free_viewing_size=65, free_note_size=30,
                 free_notice_size=20, event_free_text='架空ホール前', free_notice_shadow_on=True,
                 event_free_notices='開演時間は変更する場合があります\n場所取りは禁止です')
    args['ticket_info_list'] = [dict(name='架空席', price='5000'), dict(name='一般席', price='2000')]
    image, meta = renderer.create_flyer_image_shadow(**args)
    assert image.size == (1080, 1350)
    assert not layout.issues(meta)
    first, second = meta['bounds']['free_notice']
    assert 0 < first['top'] < first['bottom'] < second['top'] < second['bottom'] < 1350
    assert min(first['font_size'], second['font_size']) >= 12


@pytest.fixture
def local_sources(local_font, monkeypatch):
    import logic_grid
    import logic_timetable
    from services import artist_service
    monkeypatch.setattr(artist_service, 'resolve_artists_in_order', lambda names, **kw: names)
    monkeypatch.setattr(logic_grid, 'generate_grid_image', lambda *a, **kw:
                        Image.new('RGBA', (1200, 190 * len(kw['row_counts'])), '#0786ab'))
    monkeypatch.setattr(logic_timetable, 'generate_timetable_image', lambda *a, **kw:
                        Image.new('RGBA', (1800, 1200), '#7943ab'))


def draft(count):
    rows = [TimetableRowDraft(artist_name=f'架空組{i+1:02}', duration=10, grid_no=i+1)
            for i in range(count)]
    return ProjectDraft(title='架空テスト公演', venue_name='架空ホール', event_date=date(2025, 1, 11),
                        open_time='10:00', start_time='10:30', settings={'tt_columns': 2},
                        tickets=[TicketDraft('一般席', '2000', '')]), rows


@pytest.mark.parametrize('count', [1, 6, 12, 27, 40, 41])
def test_chat_default_and_reopened_pair_are_identical(local_sources, count):
    project, rows = draft(count)
    package = production.render_package(project, rows)
    for kind, meta in package['metadata'].items():
        assert not layout.issues(meta)
        assert Image.open(BytesIO(package['images'][kind])).size == (1080, 1350)
    repeat = production.render_package(package['draft'], rows, logo=package['logo'], preserve_layout=True)
    assert repeat['images'] == package['images']
    assert not project.flyer_settings


def test_unsafe_chat_edit_and_excessive_rows_stop_completion(local_sources):
    project, rows = draft(12)
    package = production.render_package(project, rows)
    package['draft'].flyer_settings['venue_pos_y'] = -400
    with pytest.raises(ValueError, match='配置'):
        production.render_package(package['draft'], rows, logo=package['logo'], preserve_layout=True,
                                  anchors=package['metadata']['grid'])
    with pytest.raises(ValueError, match='小さ|文字|読'):
        production.render_package(*draft(100))


@pytest.mark.parametrize('kind', ['grid', 'tt'])
def test_multipart_saved_and_chat_paths_check_actual_bounds(local_sources, monkeypatch, kind):
    project, rows = draft(12)
    project.settings[KEY] = dict(enabled=True, count=2, parts=[
        new_part(0, rows=[r.to_legacy_dict() for r in rows[:6]]),
        new_part(1, '15:00', '15:30', [r.to_legacy_dict() for r in rows[6:]])])
    monkeypatch.setattr(event_format_service, 'project_from_db', lambda _: project)
    observed = []
    compose = renderer.create_flyer_image_shadow
    def record(*args, **kw):
        result = compose(*args, **kw)
        observed.append(result[1])
        return result
    monkeypatch.setattr(renderer, 'create_flyer_image_shadow', record)
    raw = generation.render_flyer_png_for_project(1, kind)
    assert not layout.issues(observed[-1])
    assert 'time' not in observed[-1]['bounds']
    save_proof('multipart-' + kind, raw)
    package = production.render_package(project, rows)
    assert not layout.issues(package['metadata'][kind])
    save_proof('multipart-chat-' + kind, package['images'][kind])
    project.flyer_settings[kind + '_pos_y'] = -660
    with pytest.raises(ValueError, match='配置'):
        generation.render_flyer_png_for_project(1, kind)


def test_check_just_before_commit_aborts_without_uncertain_save_message(monkeypatch):
    import database
    from repositories import project_repo, timetable_repo
    from services import project_previews as previews
    project, rows = draft(1)
    db = Mock()
    monkeypatch.setattr(database, 'SessionLocal', lambda: db)
    row = database.TimetableProject(id=1, flyer_json='{}', event_date='2025-01-11')
    monkeypatch.setattr(project_repo, 'stage_new_draft', lambda *args: row)
    monkeypatch.setattr(timetable_repo, 'load_rows', Mock(return_value=rows))
    staged = Mock()
    monkeypatch.setattr(timetable_repo, 'add_new_project_rows', staged)
    from checks.image_fixture import sample_png
    stamp = previews.snapshot({'grid': sample_png(), 'tt': sample_png()}, project.settings)
    monkeypatch.setattr(previews, 'prepare_for_settings', lambda *args: stamp)
    reject = Mock(side_effect=previews.OutputStorageError('再生成してください'))
    monkeypatch.setattr(previews, 'require_current', reject)
    with pytest.raises(previews.OutputStorageError, match='再生成'):
        production.persist_new_project(project, rows, {'grid': b'g', 'tt': b't'})
    staged.assert_called_once()
    reject.assert_called_once_with(stamp, {**project.settings, 'comingsoon_rows': []}, db=db)
    db.rollback.assert_called_once()
    db.commit.assert_not_called()
    db.close.assert_called_once()
    assert not project.flyer_settings
