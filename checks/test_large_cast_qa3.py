"""Fictional 2025 rosters, isolated SQLite and native Pillow rendering."""
from datetime import date
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from checks.test_artist_automation import database_mock, offline
from constants import FONT_DIR
from models import ProjectDraft, TicketDraft, TimetableRowDraft
from models.artist import ArtistView
from models.timetable_style import normalize_style
from services import production_layout as layout


@pytest.fixture
def font():
    path = Path(FONT_DIR) / 'keifont.ttf'
    assert path.is_file(), 'The offline Japanese font fixture is required'
    return str(path)


@pytest.mark.parametrize('n', [1, 6, 12, 27, 30, 31, 40, 41, 61])
def test_automatic_capacity_matches_final_height(n):
    counts = layout.automatic_grid_counts(n)
    assert sum(counts) == n
    assert counts == sorted(counts, reverse=True)
    assert max(counts) - min(counts) <= 1
    assert min(counts) >= (2 if n > 1 else 1)
    assert layout.grid_height(n, None) == layout.grid_height(n, counts) == 65 * len(counts)
    if n == 41:
        assert counts == [7, 7, 7, 7, 7, 6]


def artists(n):
    return [ArtistView(i, f'架空星組{i:02}', f'card-{i}.png', False, 1., 0, 0)
            for i in range(1, n + 1)]


@pytest.fixture
def grid_renderer(database_mock, monkeypatch):
    import logic_grid as grid
    from services import face_framing

    def cards(roster, failures):
        return {a.id: Image.new('RGB', (320, 180), (a.id, 96, 192)) for a in roster}

    monkeypatch.setattr(grid, '_fetch_grid_images_parallel', cards)
    monkeypatch.setattr(face_framing, 'bounds', lambda *_: None)
    return grid


@pytest.mark.parametrize('n', [6, 12, 27, 31, 41, 61])
def test_actual_cards_keep_order_size_and_center(grid_renderer, font, n):
    g = grid_renderer
    image = g.generate_grid_image(artists(n), '', font_path=font, is_brick_mode=False)
    counts = layout.automatic_grid_counts(n)
    assert image.size == (825 * max(counts) + 25, 635 * len(counts) + 25)
    assert image.info['min_label_size'] * 555 / image.height >= 12
    slot = 0
    for row, capacity in enumerate(counts):
        left = (image.width - (825 * capacity - 25)) // 2
        y = 25 + 635 * row
        for col in range(capacity):
            slot += 1
            x = left + 825 * col
            assert image.getpixel((x, y)) == (slot, 96, 192, 255)
            assert image.getpixel((x + 799, y + 449)) == (slot, 96, 192, 255)
            assert image.getpixel((x + 800, y))[3] == 0
            assert image.getpixel((x, y + 450)) == (255, 255, 255, 255)
    assert slot == n


def test_explicit_solo_is_preserved_but_unspecified_overflow_is_one_tile(grid_renderer, font):
    options = dict(font_path=font, is_brick_mode=False)
    manual = [5] * 8 + [1]
    featured = grid_renderer.generate_grid_image(artists(41), '', row_counts=manual, **options)
    assert featured.size == (4150, 8256)
    assert featured.getpixel((25, 5105)) == (41, 96, 192, 255)
    assert manual == [5] * 8 + [1]
    assert 'min_label_size' not in featured.info
    featured.close()
    # The editor reserves five-wide rows after the last configured row.
    extra = grid_renderer.generate_grid_image(artists(41), '', row_counts=[5] * 5, **options)
    assert extra.size == (4150, 5740)
    assert extra.getpixel((25, 5105))[3] == 0
    assert extra.getpixel((1675, 5105)) == (41, 96, 192, 255)
    assert layout.grid_height(41, [5] * 5) == 9 * 65


def test_unfittable_automatic_label_cannot_run_across_adjacent_cards(grid_renderer, font):
    from dataclasses import replace
    roster = artists(27)
    roster[0] = replace(roster[0], name='架空星組' * 20)
    with pytest.raises(layout.LayoutError, match='出演者名'):
        grid_renderer.generate_grid_image(roster, '', font_path=font)


def timetable(n):
    return [[f'{10+i//6:02}:{10*(i%6):02} - {10+(i+1)//6:02}:{10*((i+1)%6):02}',
             f'架空星組{i+1:02}', '20:30 - 21:00', 'A'] for i in range(n)]


@pytest.mark.parametrize('n', [27, 40, 41, 61])
def test_dense_timetable_ink_stays_in_order_with_real_type(database_mock, monkeypatch, font, n):
    import logic_timetable as tt
    observed = []
    original = ImageDraw.ImageDraw.multiline_text

    def paint(draw, pos, text, **kw):
        if kw['fill'] == tt.COLOR_TEXT:
            box = draw.multiline_textbbox(pos, text, font=kw['font'], spacing=4, align=kw['align'])
            observed.append((text, box))
        return original(draw, pos, text, **kw)

    monkeypatch.setattr(ImageDraw.ImageDraw, 'multiline_text', paint)
    data = timetable(n)
    image = tt.generate_timetable_image(data, font_path=font)
    rows = (n + 1) // 2
    assert image.width == 3600
    if n <= 41:
        assert image.size == (3600, 2400)
    assert image.height * 1015 / image.width >= layout.timetable_height(n, 2)
    assert image.info['min_label_size'] * 972 / image.width >= 12
    assert [t for t, _ in observed[1::3]] == [r[1] for r in data]
    assert [t for t, _ in observed[::3]] == [r[0] for r in data]
    assert [t for t, _ in observed[2::3]] == ['20:30 - 21:00 (A)'] * n
    for i in range(n):
        col, row = divmod(i, rows)
        prev = col * 1860
        for _, (left, top, right, bottom) in observed[3*i:3*i+3]:
            assert prev <= left < right <= col * 1860 + 1740
            assert row * image.height / rows + 6 <= top < bottom
            assert bottom + 2 <= (row + 1) * image.height / rows - 6
            prev = right + 2


@pytest.mark.parametrize('style,height,size', [
    (normalize_style(), None, (3600, 2400)),
    (dict(column_width=80, column_gap=60, artist_font=140), None, (2844, 2400)),
    (None, 2200, (3600, 2200)),
])
def test_template_and_explicit_timetable_geometry_keep_legacy_pixels(database_mock, font, style, height, size):
    import logic_timetable as tt
    data = timetable(41)
    actual = tt.generate_timetable_image(data, font_path=font, style=style, canvas_height=height)
    assert actual.size == size
    assert 'min_label_size' not in actual.info
    expected = tt.generate_timetable_image(data, font_path=font, style=normalize_style(style),
                                           canvas_height=size[1])
    assert actual.tobytes() == expected.tobytes()


def test_small_individual_label_recommends_a_split_without_changing_manual_frame(database_mock, font):
    import logic_timetable as tt
    from checks.test_final_layout import flyer
    from utils.flyer_generator import create_flyer_image_shadow

    data = timetable(41)
    data[12][1] = '架空星組と長い名前の出演者スペシャルステージ'
    source = tt.generate_timetable_image(data, font_path=font)
    args = flyer(font, content_scale_w=90, content_scale_h=90, content_pos_y=220)
    args['main_source'] = source
    _, meta = create_flyer_image_shadow(**args)
    main = meta['bounds']['main'][0]
    assert main['right'] - main['left'] == 972
    assert meta['main']['min_label_px'] < 12
    assert meta['main']['split_recommended']


@pytest.mark.parametrize('n', [27, 41, 61])
def test_saved_flyers_keep_both_variants_and_held_slots(database_mock, monkeypatch, font, n):
    import logic_grid
    from services import face_framing, font_service, generation_service as gen
    from services import production_service, timetable_service
    from unittest.mock import Mock

    for module in (gen, timetable_service, font_service):
        monkeypatch.setattr(module, 'SessionLocal', database_mock.SessionLocal)
    monkeypatch.setattr(font_service, 'ensure_font_path', lambda _: font)
    monkeypatch.setattr(font_service, 'ensure_font_available', lambda _: 'cached')
    monkeypatch.setattr(face_framing, 'bounds', lambda *_: None)
    buf = BytesIO()
    Image.new('RGB', (320, 180), '#249076').save(buf, format='PNG')
    read = Mock(return_value=Mock(status_code=200, content=buf.getvalue()))
    monkeypatch.setattr(logic_grid.requests, 'get', read)
    for module in (database_mock, logic_grid):
        monkeypatch.setattr(module, 'get_image_url', lambda key: 'https://mock.invalid/' + key)
    roster = artists(n)
    held = {roster[5].name, roster[-1].name} if n == 27 else set()
    photos = {a.name: a.image_filename for a in roster if a.name not in held}
    draft = ProjectDraft(title='架空星祭', event_date=date(2025, 1, 11), venue_name='架空会場',
                         open_time='09:30', start_time='10:00', tickets=[TicketDraft('一般', '2000')],
                         grid_settings={'order': [a.name for a in roster]},
                         settings={'artist_photos': photos, 'tt_columns': 2,
                                   'artist_research_v1': {name: {'pending': '要確認'} for name in held}})
    rows = [TimetableRowDraft(artist_name=a.name, duration=10, grid_no=a.id) for a in roster]
    pid = production_service.persist_new_project(draft, rows)
    compose = gen.create_flyer_image_shadow

    def capture(**kw):
        image, meta = compose(**kw)
        assert not layout.issues(meta)
        assert meta['main']['min_label_px'] >= 12
        assert not meta['main']['split_recommended']
        return image, meta

    monkeypatch.setattr(gen, 'create_flyer_image_shadow', capture)
    for kind in ('grid', 'tt'):
        read.reset_mock()
        raw = gen.render_flyer_png_for_project(pid, kind)
        image = Image.open(BytesIO(raw))
        assert image.format == 'PNG' and image.size == (1080, 1350)
        image.load()
        assert sorted(c.args[0] for c in read.call_args_list) == sorted(
            'https://mock.invalid/' + filename for filename in photos.values())


@pytest.mark.parametrize('count', [31, 41, 61])
def test_new_large_single_part_uses_balanced_rows(count):
    from checks.test_artist_pipeline import event_for, part
    from services.production_service import compile_plan
    names = [f'架空組{i:02d}' for i in range(count)]
    schedule = part(names, 10)
    for i, slot in enumerate(schedule['rows']):
        slot.update(start=f'{10 + i//6:02d}:{i%6*10:02d}',
                    end=f'{10 + (i+1)//6:02d}:{(i+1)%6*10:02d}')
    draft, _ = compile_plan(event_for(names), [schedule])
    assert draft.grid_settings['order'] == names
    assert draft.grid_settings['row_counts_str'] == ','.join(map(str, layout.automatic_grid_counts(count)))
