"""Offline artist resolution through SQLite, native rendering and final PNG bytes."""
from collections import Counter, OrderedDict
from copy import deepcopy
import io
from pathlib import Path
from unittest.mock import Mock

from PIL import Image, ImageDraw
import pytest

from checks.test_artist_automation import database_mock, offline
from checks.test_artist_evidence import NAME, PHOTO, URL, evidence, page_html
from models.artist import ArtistView
from models.event_format import KEY, new_part
from models.timetable import TimetableRowDraft
from services import artist_automation as auto, artist_web, project_media


def _png(color):
    out = io.BytesIO()
    Image.new("RGB", (960, 540), color).save(out, "PNG")
    return out.getvalue()


GREEN = _png((4, 244, 4))
BLUE = _png((4, 4, 244))
WRONG = _png((244, 4, 4))


@pytest.fixture
def render_env(database_mock, monkeypatch):
    import logic_grid
    import logic_timetable
    from constants import FONT_DIR
    from services import face_framing, font_service, generation_service, timetable_service

    db = database_mock
    for module in (generation_service, timetable_service, font_service):
        monkeypatch.setattr(module, "SessionLocal", db.SessionLocal)
    monkeypatch.setattr(logic_timetable, "st", None)
    assert (Path(FONT_DIR) / "keifont.ttf").is_file()
    monkeypatch.setattr(face_framing, "CACHE", OrderedDict())
    monkeypatch.setattr(face_framing, "_read", lambda _: None)
    monkeypatch.setattr(face_framing, "_write", lambda *_: None)

    paths = []
    stored = {}
    def upload(file, path):
        stored[path] = file.getvalue()
        return path

    def url(path):
        paths.append(path)
        if path == "bad-url.jpg":
            raise ValueError("unavailable")
        return "https://storage.invalid/" + path

    def download(url, **kwargs):
        path = url.removeprefix("https://storage.invalid/")
        data = {"good.jpg": BLUE, "override.jpg": GREEN, "broken.jpg": b"bad"}.get(path, WRONG)
        if path.startswith("artist_research/"):
            data = stored[path]
        return Mock(status_code=200, content=data)

    monkeypatch.setattr(db, "upload_image_to_supabase", upload)
    monkeypatch.setattr(db, "get_image_url", url)
    monkeypatch.setattr(logic_grid, "get_image_url", url)
    monkeypatch.setattr(logic_grid.requests, "get", download)
    return db, paths


def _save(names, settings):
    from services.intake_creation import create_project_from_intake
    pid = create_project_from_intake(dict(
        event_name="架空公演", event_date="2025-01-11", artists=names,
        open_time="10:00", start_time="10:30", _research_settings=settings,
    ))
    assert pid
    return pid


def _render(pid, variant, failures=None):
    from services import generation_service as gen
    render = gen.render_grid_png_for_project if variant == "grid" else gen.render_timetable_png_for_project
    with Image.open(io.BytesIO(render(pid, failures=failures))) as image:
        assert image.format == "PNG"
        return image.convert("RGB")


def _dominance(image, band):
    # A photo remains detectable under the timetable's black overlay.
    from PIL import ImageChops
    channels = list(image.split())
    primary = channels.pop(band)
    excess = ImageChops.subtract(primary, ImageChops.lighter(*channels))
    return sum(excess.histogram()[36:])


def _approved(monkeypatch):
    page = {URL: page_html().encode(), PHOTO: GREEN}
    fetch = Mock(side_effect=lambda url, image=False: page[url])
    monkeypatch.setattr(artist_web, "discover", lambda _: {NAME: evidence()})
    monkeypatch.setattr(artist_web, "fetch", fetch)
    event = dict(artists=[NAME], event_date="2025-01-11")
    auto.research(event, "")
    settings = {}
    auto.prepare(event, [NAME], settings)
    assert settings["artist_photos"][NAME].startswith("artist_research/")
    fetch.reset_mock()
    return settings, page, fetch


@pytest.mark.parametrize("variant", ["grid", "tt"])
def test_mixed_roster_exact_only_and_one_bad_photo_does_not_abort(render_env, variant):
    db, paths = render_env
    names = [NAME, "同名", "削除", "保留", "手動", "不正", "取得失敗", "破損", "正常"]
    with db.SessionLocal() as session:
        for name in [NAME + "ズ", "同名", "同名", "削除", "保留", "手動", "手動", "不正"]:
            session.add(db.Artist(name=name, image_filename="wrong.jpg", is_deleted=name == "削除"))
        for name, path in [("正常", "good.jpg"), ("取得失敗", "bad-url.jpg"), ("破損", "broken.jpg")]:
            session.add(db.Artist(name=name, image_filename=path))
        session.commit()
    settings = {"artist_photos": {"手動": "override.jpg", "不正": "../wrong.jpg"},
                auto.META: {"保留": {"pending": "要確認"}, "手動": {"pending": "同名"}}}
    failures = []
    image = _render(_save(names, settings), variant, failures)
    assert sorted(paths) == ["bad-url.jpg", "broken.jpg", "good.jpg", "override.jpg"]
    assert _dominance(image, 0) == 0
    assert _dominance(image, 1) > 1000 and _dominance(image, 2) > 1000
    assert {(f["name"], f["reason"]) for f in failures if f["kind"] == "artist_photo"} == {
        ("取得失敗", "url_failed"), ("破損", "fetch_failed")}


@pytest.mark.parametrize("variant", ["grid", "tt"])
def test_saved_automatic_rechecked_per_render_and_revoked_in_place(render_env, monkeypatch, variant):
    db, paths = render_env
    settings, page, fetch = _approved(monkeypatch)
    path = settings["artist_photos"][NAME]
    with db.SessionLocal() as session:
        session.add(db.Artist(name="正常", image_filename="good.jpg"))
        session.commit()
    pid = _save([NAME, "正常"], settings)
    assert "新規登録" in auto.finish(settings, [NAME])
    with db.SessionLocal() as session:
        before = session.get(db.TimetableProject, pid).settings_json
    for revoked in (False, False, True):
        if revoked:
            page[URL] = page_html(grant="要申請。").encode()
        paths.clear()
        fetch.reset_mock()
        image = _render(pid, variant)
        if variant == "tt":
            assert image.size == (3600, 2400)
        assert _dominance(image, 2) > 1000
        assert (_dominance(image, 1) > 1000) is not revoked
        assert Counter(paths) == Counter(["good.jpg"] if revoked else ["good.jpg", path])
        assert sum(call.args[0] == URL for call in fetch.call_args_list) == 1
    with db.SessionLocal() as session:
        assert session.get(db.TimetableProject, pid).settings_json == before
        assert session.query(db.Artist).filter_by(name=NAME).one().image_filename == path


@pytest.mark.parametrize("variant", ["grid", "tt"])
def test_multipart_mask_and_nested_context_only_check_once(render_env, monkeypatch, variant):
    db, paths = render_env
    settings, _, fetch = _approved(monkeypatch)
    path = settings["artist_photos"][NAME]
    with db.SessionLocal() as session:
        session.add(db.Artist(name="類似ズ", image_filename="wrong.jpg"))
        session.commit()
    parts = []
    for i in range(2):
        rows = [TimetableRowDraft(artist_name=NAME, is_comingsoon=i == 0),
                TimetableRowDraft(artist_name="類似")]
        parts.append(new_part(i, rows=[row.to_legacy_dict() for row in rows]))
    settings[KEY] = dict(enabled=True, count=2, parts=parts)
    pid = _save([NAME], settings)
    original = deepcopy(settings)
    with project_media.render_context(settings):
        image = _render(pid, variant)
        assert paths == [path]
        assert Counter(call.args[0] for call in fetch.call_args_list) == {URL: 1, PHOTO: 1}
        stale = deepcopy(settings)
        stale[auto.META][NAME]["validator"] = 1
        with project_media.render_context(stale):
            assert project_media.resolve(NAME) is None
        assert project_media.resolve(NAME).image_filename == path
    assert project_media.resolve(NAME) is None and settings == original
    assert image.width == 2400
    upper = image.crop((0, 0, image.width, image.height // 2))
    lower = image.crop((0, image.height // 2, image.width, image.height))
    assert _dominance(upper, 1) == 0 and _dominance(lower, 1) > 1000


def test_registration_conflict_after_staging_blocks_automatic_fetch(render_env, monkeypatch):
    db, paths = render_env
    settings, _, fetch = _approved(monkeypatch)
    with db.SessionLocal() as session:
        session.add_all([db.Artist(name=NAME, image_filename="wrong.jpg"),
                         db.Artist(name=NAME, image_filename="deleted.jpg", is_deleted=True)])
        session.commit()
    image = _render(_save([NAME], settings), "tt")
    fetch.assert_not_called()
    assert paths == [] and _dominance(image, 1) == _dominance(image, 0) == 0


def test_orm_and_view_fallback_do_not_mutate_or_expose_legacy_photo(database_mock):
    db = database_mock
    path = "artist_research/" + "0" * 64 + ".jpg"
    with db.SessionLocal() as session:
        artist = db.Artist(name=NAME, image_filename=path, crop_scale=1.2, crop_x=3, crop_y=4)
        session.add(artist)
        session.flush()
        for source in [artist, ArtistView(artist.id, NAME, path, False, 1.2, 3, 4)]:
            view = project_media.resolve(NAME, source)
            assert isinstance(view, ArtistView) and view.image_filename is None
            assert (view.crop_scale, view.crop_x, view.crop_y) == (1.2, 3, 4)
            with project_media.context({NAME: "override.jpg"}):
                assert project_media.resolve(NAME, source).image_filename == "override.jpg"
            assert source.image_filename == path
        assert not session.dirty


def test_direct_row_and_repeated_prefetch_never_retry_an_unsafe_match(render_env):
    import logic_timetable as tt
    db, paths = render_env
    with db.SessionLocal() as session:
        session.add_all([db.Artist(name=NAME + "ズ", image_filename="wrong.jpg"),
                         db.Artist(name="正常", image_filename="good.jpg")])
        session.commit()
        canvas = Image.new("RGBA", (1740, 150))
        row = ["10:30", NAME, "", ""]
        tt.draw_one_row(ImageDraw.Draw(canvas), canvas, 0, 0, row, None, session, 1740, 150, 2)
        visible = ["10:50", "正常", "", ""]
        cache = tt._prefetch_tt_images(
            [row, visible, visible, ["11:10", " 正常", "", ""]], session, target_size=canvas.size)
        assert set(cache) == {"正常"} and paths == ["good.jpg"]
        assert _dominance(canvas.convert("RGB"), 0) == 0


def test_fatal_timetable_exception_propagates_with_traceback(render_env, caplog):
    import logic_timetable as tt
    with pytest.raises(IndexError):
        tt.generate_timetable_image([["10:30", NAME]], canvas_height=150)
    assert any(r.exc_info and "generate_timetable_image failed" in r.message for r in caplog.records)
    with pytest.raises(ValueError):
        tt.generate_timetable_image([])


def test_publication_check_ignores_outer_approval_and_fails_closed(render_env, monkeypatch):
    from services import artist_service

    db, _ = render_env
    settings, page, fetch = _approved(monkeypatch)
    photos, records = settings["artist_photos"], settings[auto.META]
    with project_media.render_context(settings):
        assert project_media.photos_current(photos, records)
        assert Counter(call.args[0] for call in fetch.call_args_list) == {URL: 2, PHOTO: 2}
        page[URL] = page_html(grant="要申請。").encode()
        assert not project_media.photos_current(photos, records)
        page[URL] = page_html().encode()
        with db.SessionLocal() as session:
            session.add_all([db.Artist(name=NAME), db.Artist(name=NAME)])
            session.commit()
        fetch.reset_mock()
        assert not project_media.photos_current(photos, records)
        fetch.assert_not_called()
        assert project_media.photos_current({NAME: "override.jpg"}, records)
        monkeypatch.setattr(artist_service, "list_artists", Mock(side_effect=RuntimeError("offline")))
        assert not project_media.photos_current(photos, records)


def test_direct_grid_rejects_distinct_ids_but_keeps_repeat_slots(render_env):
    import logic_grid

    _, paths = render_env
    one = ArtistView(1, NAME, "wrong.jpg", False, 1., 0, 0)
    other = ArtistView(2, NAME, "wrong.jpg", False, 1., 0, 0)
    hidden = ArtistView(3, "非公開", "wrong.jpg", False, 1., 0, 0, True)
    visible = ArtistView(4, "正常", "good.jpg", False, 1., 0, 0)
    with project_media.context({"非公開": "wrong.jpg", "comingsoon": "wrong.jpg"}):
        image = logic_grid.generate_grid_image(
            [one, other, hidden, visible, visible], "", row_counts=[5]).convert("RGB")
    assert paths == ["good.jpg"] and _dominance(image, 0) == 0
    assert image.getpixel((40, 40)) == (0, 0, 0)
    for column in (3, 4):
        assert image.getpixel((40 + 825 * column, 40)) == (4, 4, 244)


def test_verified_alias_uses_only_the_checked_photo_until_another_id_exists(render_env, monkeypatch):
    db, paths = render_env
    alias = "KAKU☆STAR"
    page = (page_html() + f"<p>{NAME}の英語表記：{alias}</p>").encode()
    monkeypatch.setattr(artist_web, "discover", lambda _: {alias: evidence(alias, NAME)})
    monkeypatch.setattr(artist_web, "fetch", lambda url, image=False: GREEN if image else page)
    event = dict(artists=[alias], event_date="2025-01-12")
    auto.research(event, "")
    settings = {}
    auto.prepare(event, [alias], settings)
    path = settings["artist_photos"][alias]
    pid = _save([alias], settings)
    with db.SessionLocal() as session:
        session.add(db.Artist(name=NAME, image_filename="wrong.jpg"))
        session.commit()
    assert _dominance(_render(pid, "tt"), 1) > 1000 and paths == [path]
    with db.SessionLocal() as session:
        session.add(db.Artist(name=alias, image_filename=path))
        session.commit()
    paths.clear()
    assert not project_media.photos_current(settings["artist_photos"], settings[auto.META])
    assert _dominance(_render(pid, "tt"), 1) == 0 and paths == []
