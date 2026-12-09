from copy import deepcopy
from PIL import Image

from models.timetable_style import normalize_style
from services.timetable_venues import group_rows, render


SECTIONS = [
    dict(from_time='00:00', label='16:00まで｜代々木公園イベント広場', color='#46CBEA'),
    dict(from_time='16:00', label='16:00から｜代々木公園特設ステージ', color='#FFBC55'),
]


def test_venue_cutoff_uses_performance_start_not_merchandise_time():
    rows = [['15:20 - 15:45', 'A', '15:55 - 17:25', 'B'],
            ['16:00 - 16:20', 'B', '16:30 - 17:30', 'C'],
            ['16:20 - 16:40', 'C', '16:50 - 17:50', 'D']]
    original = deepcopy(rows)
    groups = group_rows(rows, SECTIONS)
    assert [r[1] for r in groups[0][1]] == ['A']
    assert [r[1] for r in groups[1][1]] == ['B', 'C']
    assert [r for _, group in groups for r in group] == original
    assert rows == original


def test_venue_configuration_roundtrip_and_invalid_entries():
    style = normalize_style({'photo_cover': True, 'goods_prefix': '特典会：',
                             'venue_sections': list(reversed(SECTIONS)) + [
                                 dict(from_time='25:00', label='bad', color='#46CBEA'),
                                 dict(from_time='16:00', label='duplicate', color='#FFBC55')]})
    assert style['venue_sections'] == SECTIONS
    assert normalize_style(style) == style
    assert style['photo_cover'] and style['goods_prefix'] == '特典会：'


def test_single_page_has_two_labeled_bands_and_retains_every_row(monkeypatch):
    import logic_timetable as logic
    captured = []
    def body(rows, **kwargs):
        captured.append((deepcopy(rows), kwargs))
        return Image.new('RGBA', (3600, kwargs['canvas_height']), '#151515')
    monkeypatch.setattr(logic, 'generate_timetable_image', body)
    rows = [[f'{h:02d}:00 - {h:02d}:20', str(h), f'{h:02d}:30 - {h+1:02d}:30', 'A']
            for h in [9, 10, 16, 17]]
    out = render(rows, None, 2, [], 2400, normalize_style({'venue_sections': SECTIONS}))
    assert out.size == (3600, 2400)
    assert [row for group, _ in captured for row in group] == rows
    assert all(not args['style']['venue_sections'] for _, args in captured)
    assert out.getpixel((0, 0))[:3] == (70, 203, 234)
    assert out.getpixel((0, 1216))[:3] == (255, 188, 85)
