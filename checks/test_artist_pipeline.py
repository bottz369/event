"""2025 synthetic shows, isolated SQLite and transport. Keep native renderers and lookups."""
import io
import json
import os
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image, ImageDraw, ImageChops

from checks.test_artist_automation import database_mock, offline, URL, PHOTO, NAME, HTML, hit
from services import artist_automation as auto, artist_web as web
from services.image_quality import validate_output


def marker(color):
    out = io.BytesIO()
    photo = Image.new('RGB', (960, 540), color)
    # White circle and vertical bands make distortion, position and crop visible.
    draw = ImageDraw.Draw(photo)
    draw.ellipse((390, 180, 570, 360), outline='white', width=6)
    for x in (60, 900):
        draw.line((x, 0, x, 540), fill='white', width=3)
    photo.save(out, 'PNG')
    return out.getvalue()


@pytest.fixture
def studio(monkeypatch, database_mock):
    import logic_grid
    from services import generation_service, timetable_service, font_service, face_framing
    db = database_mock
    for mod in (generation_service, timetable_service, font_service):
        monkeypatch.setattr(mod, 'SessionLocal', db.SessionLocal)
    monkeypatch.setattr(db, 'supabase', Mock())
    monkeypatch.setattr(face_framing, 'CACHE', type(face_framing.CACHE)())
    media = {'ok.jpg': marker('#12dc29'), 'wrong.jpg': marker('#fe01fc'),
             'manual.jpg': marker('#104cf1')}
    calls = Counter()
    pages = {URL: HTML.encode(), PHOTO: marker('#02dd53')}

    def upload(buf, path):
        calls['put:' + path] += 1
        media[path] = buf.getvalue()
        return path

    def link(path):
        calls['url:' + path] += 1
        return 'https://store.invalid/' + path

    def get(url, **kwargs):
        path = url.removeprefix('https://store.invalid/')
        calls['get:' + path] += 1
        if path not in media:
            return Mock(status_code=404, content=b'')
        return Mock(status_code=200, content=media[path])

    def fetch(url, image=False):
        calls[url] += 1
        return pages[url]

    monkeypatch.setattr(db, 'upload_image_to_supabase', upload)
    for mod in (db, logic_grid, generation_service):
        monkeypatch.setattr(mod, 'get_image_url', link)
    monkeypatch.setattr(web.requests, 'get', get)
    monkeypatch.setattr(web, 'fetch', fetch)
    monkeypatch.setattr(web, 'discover', lambda names: {NAME: hit()} if NAME in names else {})
    return SimpleNamespace(db=db, gen=generation_service, media=media, calls=calls, pages=pages)


def inspect(blob, label, manual=False):
    assert blob
    validate_output(blob)
    with Image.open(io.BytesIO(blob)) as image:
        assert image.format == "PNG"
        r, g, b = image.convert('RGB').split()
        assert not ImageChops.subtract(ImageChops.darker(r, b), g, offset=-24).getbbox(), label
        good = ImageChops.subtract(g, ImageChops.lighter(r, b), offset=-16).getbbox()
        assert good, label
        if manual:
            assert ImageChops.subtract(b, ImageChops.lighter(r, g), offset=-25).getbbox()
        directory = os.getenv('ARTIST_TEST_OUTPUT_DIR')
        if directory:
            Path(directory).mkdir(exist_ok=True, parents=True)
            (Path(directory) / (label + '.png')).write_bytes(blob)
        return image.size, good


def seed(studio, count):
    db = studio.db
    names = [NAME, '架空星', '架空月', '架空雪', '架空手動', '架空既存', '架空欠落', '架空未登録']
    names += ['検証曲団' + str(n) for n in range(9, count + 1)]
    names = names[:count]
    with db.SessionLocal() as session:
        for n, path, deleted in [('架空星ズ','wrong.jpg',False), ('架空月','wrong.jpg',False),
                                 ('架空月','wrong.jpg',False), ('架空雪','wrong.jpg',True),
                                 ('架空手動','wrong.jpg',False), ('架空欠落','missing.jpg',False)]:
            session.add(db.Artist(name=n, image_filename=path, is_deleted=deleted))
        for n in names[5:6] + names[8:]:
            session.add(db.Artist(name=n, image_filename='ok.jpg'))
        session.commit()
    return names


def event_for(names):
    return dict(event_name='架空検証公演', event_date='2025-01-11', venue='検証広場',
                open_time='08:30', start_time='09:00', artists=names)


@pytest.mark.parametrize('count,columns', [(1,1), (6,1), (12,2), (27,2), (40,2)])
def test_full_size_saved_outputs(studio, count, columns):
    from services import intake_creation
    names = seed(studio, count)
    event = event_for(names)
    photos = {'架空手動':'manual.jpg'} if count > 1 else {}
    auto.research(event, 'イベント種別：ガールズ', photos)
    settings = event['_research_settings'] = dict(artist_photos=photos, tt_columns=columns)
    auto.prepare(event, names, settings)
    pid = intake_creation.create_project_from_intake(event)
    assert pid
    assert '新規登録　1組' in auto.finish(settings, names)
    assert '新規登録　0組' in auto.finish(settings, names)
    path = settings['artist_photos'][NAME]
    with studio.db.SessionLocal() as session:
        assert session.query(studio.db.Artist).filter_by(name=NAME).one().image_filename == path
        assert session.query(studio.db.Artist).filter_by(name='架空手動').one().image_filename == 'wrong.jpg'
    for kind, render in [('grid',studio.gen.render_grid_png_for_project),
                         ('tt',studio.gen.render_timetable_png_for_project)]:
        studio.calls.clear()
        failures = []
        image = render(pid, failures=failures)
        size, box = inspect(image, f'saved-{count:02}-{columns}-{kind}', manual=count > 1)
        assert studio.calls['url:wrong.jpg'] == studio.calls['get:wrong.jpg'] == 0
        assert studio.calls['get:' + path] > 0
        if count >= 12:
            assert studio.calls['get:missing.jpg'] > 0
            assert any(f.get('name') == '架空欠落' for f in failures)
        if kind == 'tt':
            assert size == ((2800 if columns == 1 else 3600), 2400)
            # 1-column shows must use the entire photo width. In the 2-column
            # case good rows are present on both sides of the gutter.
            assert box[0] <= 3 and box[2] >= size[0]-3, (box, size)
        print('NATIVE', count, kind, size, 'green_box', box, 'wrong_get_and_pixels', 0)


def part(names, start):
    def time(i):
        return f'{start+i//3:02}:{(i%3)*20:02}'
    return dict(name=f'架空{start}時の部', open_time=f'{start-1:02}:30', start_time=time(0),
                rows=[dict(artist=n, start=time(i), end=time(i+1)) for i,n in enumerate(names)])


@pytest.mark.parametrize('multi', [False, True])
def test_chat_native_save_reopen_and_revoke(studio, multi):
    from bot import production_chat as chat
    from services import production_service, line_production_save, project_previews
    names = seed(studio, 6)
    parts = [part(names[:3], 10), part(names[3:], 14)] if multi else [part(names, 10)]
    event = event_for(names)
    draft, rows = production_service.compile_plan(event, parts)
    if not multi:
        # Older normal events can have neither an event-format switch nor row counts.
        from models.event_format import KEY
        draft.settings.pop(KEY)
        draft.grid_settings.pop('row_counts_str')
    draft.settings['artist_photos'] = {'架空手動':'manual.jpg'}
    auto.research(event, 'イベント種別：メンズ', draft.settings['artist_photos'])
    auto.attach(event, draft)
    state = chat._new()
    state.update(current=dict(draft=draft, rows=rows, background=None, logo=None))
    chat._render(state)
    assert chat._images_current(state)
    bounds = state['current']['anchors']['bounds']
    assert max(b['bottom'] for k in ('date','venue','time') for b in bounds.get(k, [])) < bounds['main'][0]['top']
    saved = state['current']['draft']
    for kind, blob in state['images'].items():
        inspect(blob, f'chat-{"multi" if multi else "single"}-{kind}', manual=True)
    token = 'a'*32
    pid = line_production_save.persist(saved, rows, state['images'], None, token)
    assert pid == line_production_save.persist(saved, rows, state['images'], None, token)
    assert '新規登録　1組' in auto.finish_draft(saved)
    with studio.db.SessionLocal() as session:
        project = session.query(studio.db.TimetableProject).one()
        flyer, settings = json.loads(project.flyer_json), json.loads(project.settings_json)
    assert flyer['event_type'] == 'mens' and settings['_event_type_source'] == 'explicit'
    assert set(project_previews.downloads(flyer, pid, settings)) == {'grid', 'tt'}
    for kind, render in [('grid', studio.gen.render_grid_png_for_project),
                         ('tt', studio.gen.render_timetable_png_for_project)]:
        blob = render(pid)
        inspect(blob, f'reopened-{"multi" if multi else "single"}-{kind}', manual=True)
    assert studio.calls['get:wrong.jpg'] == studio.calls['url:wrong.jpg'] == 0
    studio.pages[URL] += '<footer>現在、写真の利用を停止しています。</footer>'.encode()
    assert not chat._images_current(state)
    assert not project_previews.downloads(flyer, pid, settings)
    studio.calls.clear()
    validate_output(studio.gen.render_grid_png_for_project(pid))
    assert studio.calls['get:' + settings['artist_photos'][NAME]] == 0
    assert studio.calls['get:manual.jpg'] > 0
    assert studio.calls['url:wrong.jpg'] == 0
