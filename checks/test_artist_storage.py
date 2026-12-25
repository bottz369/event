"""2025 synthetic production, in-memory SQLite, mock official site and byte-exact storage."""
from collections import Counter, OrderedDict
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image, ImageChops
import pytest

from checks.test_artist_automation import database_mock, offline
from checks.test_artist_evidence import NAME, PHOTO, URL, evidence, page_html
from services import artist_automation as auto, artist_web as web
from services import face_framing as faces, project_media as media


MANUAL = '架空手動'
OTHER = '架空ブルー'
MANUAL_PATH = 'line_media/' + 'a' * 64 + '.png'
ISSUE = dict(kind='artist_photo', name=NAME, reason='storage_hash_mismatch', url=None)


def png(color):
    out = BytesIO()
    Image.new('RGB', (960, 540), color).save(out, 'PNG')
    return out.getvalue()


@pytest.fixture
def show(monkeypatch, database_mock):
    import logic_grid as grid
    import logic_timetable as tt

    source = png('lime')
    photos, calls = {MANUAL_PATH: png('cyan')}, []
    pages = {URL: page_html().encode(), PHOTO: source}
    rows = {NAME: evidence()}
    other = evidence(OTHER)
    for field in ('source', 'photo_page', 'photo_url'):
        other[field] = other[field].replace('artist.invalid', 'other.invalid')
    pages[other['source']] = page_html(OTHER).encode()
    pages[other['photo_url']] = png('blue')
    rows[OTHER] = other

    def upload(file, key):
        photos[key] = file.getvalue()
        return key

    def url(key):
        # The approved key must come from the resolved artist, even when a
        # CDN or redirect hides the filename in the actual fetch URL.
        return 'https://storage.invalid/' + sha256(key.encode()).hexdigest()

    def get(link, **kwargs):
        key = next(k for k in photos if url(k) == link)
        calls.append(key)
        return Mock(status_code=200, content=photos[key])

    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', upload)
    for module in (database_mock, grid):
        monkeypatch.setattr(module, 'get_image_url', url)
    monkeypatch.setattr(web.requests, 'get', get)
    monkeypatch.setattr(web, 'fetch', lambda address, image=False: pages[address])
    monkeypatch.setattr(web, 'discover', lambda names: {n: rows[n] for n in names if n in rows})
    monkeypatch.setattr(tt, 'st', None)
    monkeypatch.setattr(faces, 'CACHE', OrderedDict())
    monkeypatch.setattr(faces, '_read', Mock(return_value=None))
    monkeypatch.setattr(faces, '_write', Mock())
    monkeypatch.setattr(faces, 'detect', Mock(return_value=dict(
        version=faces.VERSION, status='no_faces', width=960, height=540, boxes=[])))

    names = [NAME, OTHER, MANUAL]
    event = dict(event_name='架空公演', event_date='2025-01-11', artists=names)
    settings = {'artist_photos': {MANUAL: MANUAL_PATH}}
    auto.research(event, '', settings['artist_photos'])
    auto.prepare(event, names, settings)
    paths = settings['artist_photos']
    assert set(paths) == set(names)
    key = paths[NAME]
    assert key == 'artist_research/' + sha256(photos[key]).hexdigest() + '.jpg'
    assert photos[key] != source
    return SimpleNamespace(settings=settings, names=names, paths=paths, key=key, source=source,
                           photos=photos, jpeg=photos[key], calls=calls)


def prefetch(show, mode, failures):
    import logic_grid as grid
    import logic_timetable as tt
    from services import artist_service

    if mode == 'grid':
        artist, = artist_service.resolve_artists_in_order([NAME])
        cache = grid._fetch_grid_images_parallel([artist, artist], failures=failures)
        return cache.get(artist.id)
    row = ['10:30', NAME, '', '']
    cache = tt._prefetch_tt_images([row, row], None, failures=failures,
        target_size=None if mode == 'full' else (600, 110), photo_cover=mode == 'cover')
    return cache.get(NAME)


@pytest.mark.parametrize('mode', ['grid', 'tt', 'cover', 'full'])
@pytest.mark.parametrize('replacement', ['original_png', 'changed_jpeg', 'trailing_byte'])
def test_reject_exact_byte_mismatch_before_decode_or_face_cache(show, monkeypatch, mode, replacement):
    show.photos[show.key] = {
        'original_png': show.source,
        'changed_jpeg': web.clean_photo(png('red')),
        'trailing_byte': show.jpeg + b'!',
    }[replacement]
    failures = []
    with media.render_context(show.settings):
        with monkeypatch.context() as patch:
            opened = Mock(wraps=Image.open)
            patch.setattr(Image, 'open', opened)
            assert prefetch(show, mode, failures) is None
            opened.assert_not_called()
        assert not auto.render_evidence_current(show.settings)
        # Reuse neither a fallback photo nor a corrected response mid-render.
        show.photos[show.key] = show.jpeg
        with media.render_context(show.settings):
            assert prefetch(show, 'tt' if mode == 'grid' else 'grid', failures) is None
        assert failures == [ISSUE]
        assert show.calls == [show.key]
        assert not faces.CACHE
        faces._read.assert_not_called()
        faces.detect.assert_not_called()
        faces._write.assert_not_called()
    with media.render_context(show.settings):
        retry = []
        assert prefetch(show, mode, retry) is not None
        assert retry == [] and show.calls == [show.key, show.key]


def excess(image, band):
    channels = list(image.convert('RGB').split())
    primary = channels.pop(band)
    return sum(ImageChops.subtract(primary, ImageChops.lighter(*channels)).histogram()[36:])


@pytest.mark.parametrize('mode', ['grid', 'tt'])
def test_mixed_roster_only_bad_slot_held_even_with_warm_cache(show, mode):
    import logic_grid as grid
    import logic_timetable as tt
    from constants import FONT_DIR
    from services import artist_service

    font = str(Path(FONT_DIR) / 'keifont.ttf')
    original = deepcopy(show.settings)
    for content in (show.jpeg, png('red'), show.jpeg):
        show.calls.clear()
        failures = []
        show.photos[show.key] = content
        with media.render_context(show.settings):
            if mode == 'grid':
                artists = artist_service.resolve_artists_in_order(show.names)
                image = grid.generate_grid_image(artists, '', font_path=font, row_counts=[3],
                                                 failures=failures)
            else:
                rows = [['10:30', name, '', ''] for name in show.names]
                image = tt.generate_timetable_image(rows, font_path=font, columns=1,
                                                    canvas_height=480, failures=failures)
        good = content == show.jpeg
        assert failures == ([] if good else [ISSUE])
        assert Counter(show.calls) == Counter(show.paths.values())
        assert excess(image, 0) == 0
        assert (excess(image, 1) > 1000) == good
        assert excess(image, 2) > 1000
        r, g, b = image.convert('RGB').split()
        assert sum(ImageChops.subtract(ImageChops.darker(g, b), r).histogram()[36:]) > 1000
        assert faces.detect.call_count == faces._write.call_count == 3
        assert show.settings == original


def test_url_only_preview_and_registration_keep_unverified_bytes_out_of_bounds(show, monkeypatch):
    import logic_grid as grid
    import logic_timetable as tt

    url = 'https://storage.invalid/public/' + show.key + '?download=1'
    get = Mock(return_value=Mock(status_code=200, content=show.source))
    monkeypatch.setattr(web.requests, 'get', get)
    assert grid.load_image_from_url(url) is None
    assert tt.load_image(url) is None
    assert faces.registration(BytesIO(show.source), show.key) is None
    faces.detect.assert_not_called()
    assert not faces.CACHE
    get.return_value.content = show.jpeg
    assert grid.load_image_from_url(url) is not None
    assert tt.load_image(url) is not None
    assert faces.registration(BytesIO(show.jpeg), show.key)
    assert faces._path(show.key).startswith('face_checks/v2/')
    assert faces._path(MANUAL_PATH).startswith('face_checks/v1/')


@pytest.mark.parametrize('variant', ['grid', 'tt'])
@pytest.mark.parametrize('outer_context', [False, True], ids=['accepted', 'explicit-context'])
def test_saved_render_uses_exact_uploaded_jpeg(monkeypatch, database_mock, variant, outer_context):
    """Exercise both saved-render paths against the bytes the uploader actually received."""
    import logic_timetable
    monkeypatch.setattr(logic_timetable, 'st', None)  # Match Bot runtime if a UI test was imported first.
    from contextlib import nullcontext
    import logic_grid
    from services import font_service, generation_service as gen, intake_creation, timetable_service

    for module in (gen, timetable_service, font_service):
        monkeypatch.setattr(module, 'SessionLocal', database_mock.SessionLocal)
    monkeypatch.setattr(faces, 'bounds', lambda *args, **kwargs: None)
    original = png((6, 244, 6))
    monkeypatch.setattr(web, 'discover', lambda _: {NAME: evidence()})
    monkeypatch.setattr(web, 'fetch', lambda _, image=False: original if image else page_html().encode())
    stored = {}

    def upload(file, key):
        stored[key] = file.getvalue()
        return key

    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', upload)
    prefix = 'https://storage.invalid/'
    for module in (database_mock, logic_grid):
        monkeypatch.setattr(module, 'get_image_url', lambda key: prefix + key)
    get = Mock(side_effect=lambda link, **kw: Mock(status_code=200, content=stored[link.removeprefix(prefix)]))
    monkeypatch.setattr(web.requests, 'get', get)
    event = dict(event_name='架空公演', event_date='2025-01-11', artists=[NAME],
                 open_time='10:00', start_time='10:30')
    auto.research(event, '')
    settings = event.setdefault('_research_settings', {})
    auto.prepare(event, [NAME], settings)
    pid = intake_creation.create_project_from_intake(event)
    assert pid and '新規登録' in auto.finish(settings, [NAME])
    assert auto.render_evidence_current(settings)
    path = settings['artist_photos'][NAME]
    assert stored[path] == web.clean_photo(original) != original
    failures = []
    render = gen.render_grid_png_for_project if variant == 'grid' else gen.render_timetable_png_for_project
    with media.render_context(settings) if outer_context else nullcontext():
        data = render(pid, failures=failures)
    assert failures == []
    get.assert_called_once_with(prefix + path, timeout=10)
    with Image.open(BytesIO(data)) as image:
        assert image.format == 'PNG'
        assert excess(image, 1) > 1000
        assert excess(image, 0) == 0


def test_reused_temporary_id_cannot_substitute_manual_bytes_for_an_automatic_key(show):
    from dataclasses import replace
    from constants import FONT_DIR
    import logic_grid as grid
    from services import artist_service

    font = str(Path(FONT_DIR) / 'keifont.ttf')
    show.photos[show.key] = png('red')
    with media.render_context(show.settings):
        manual, automatic = artist_service.resolve_artists_in_order([MANUAL, NAME])
        automatic = replace(automatic, id=manual.id)
        # No failures parameter, as in the editor. The two identical automatic
        # slots must still share one rejected download and show a hold.
        canvas = grid.generate_grid_image([manual, automatic, automatic], '',
                                          font_path=font, row_counts=[3])
    assert Counter(show.calls) == Counter([MANUAL_PATH, show.key])
    assert canvas.getpixel((40, 40))[:3] == (0, 255, 255)
    held = grid.create_unregistered_photo_placeholder(800, 450, font, automatic_hold=True)
    unregistered = grid.create_unregistered_photo_placeholder(800, 450, font)
    assert held.tobytes() != unregistered.tobytes()
    for left in (850, 1675):
        assert canvas.crop((left, 25, left + 800, 475)).tobytes() == held.tobytes()


def test_local_full_size_tt_verifies_before_decode(show, monkeypatch, database_mock, tmp_path):
    local = tmp_path / 'fixture.jpg'
    local.write_bytes(show.source)
    monkeypatch.setattr(database_mock, 'get_image_url', lambda _: str(local))
    failures = []
    with media.render_context(show.settings):
        assert prefetch(show, 'full', failures) is None
    assert failures == [ISSUE]
    local.write_bytes(show.jpeg)
    with media.render_context(show.settings):
        assert prefetch(show, 'full', []).size == (960, 540)
    assert not show.calls
