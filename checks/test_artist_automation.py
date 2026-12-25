"""Offline fixtures for the LINE intake, safe sourcing, registration and TT crop."""

import io
import json
import socket
import sys
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from PIL import Image

from services import artist_automation as auto
from services import artist_web as web
from services import face_framing as ff

URL = "https://test.invalid/press"
PHOTO = "https://test.invalid/live.jpg"
NAME = "架空テスト♩"
PERMIT = "イベント告知に使用可能です。"
DESC = NAME + "は女性アイドルグループです。"
HTML = f'<title>{NAME}公式サイト</title><p>{DESC}</p><img src="/live.jpg" alt="{NAME} 集合アー写"><p>{PERMIT}</p>'


def hit(**kw):
    result = dict(
        name=NAME,
        ambiguous=False,
        category="girls",
        source=URL,
        category_quote=DESC,
        photo_page=URL,
        photo_url=PHOTO,
        permission_quote=PERMIT,
    )
    result.update(kw)
    return result


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*a, **kw):
        raise AssertionError("network disabled")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setenv("LINE_ARTIST_AUTOMATION", "1")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


@pytest.fixture
def database_mock(monkeypatch):
    import sqlalchemy as sa
    import supabase
    from sqlalchemy.orm import sessionmaker

    monkeypatch.setenv("SUPABASE_DB_URL", "postgresql://localhost/offline")
    monkeypatch.setenv("SUPABASE_URL", "https://example.invalid")
    monkeypatch.setenv("SUPABASE_KEY", "fixture")
    monkeypatch.setattr(supabase, "create_client", Mock())
    monkeypatch.setitem(sys.modules, "streamlit", None)
    import database
    from services import artist_service, intake_creation

    engine = sa.create_engine("sqlite://")
    database.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    for module in (database, artist_service, intake_creation):
        monkeypatch.setattr(module, "SessionLocal", factory)
    monkeypatch.setattr(database, "upload_image_to_supabase", lambda f, path: path)
    yield database
    engine.dispose()


def photo():
    out = io.BytesIO()
    Image.new("RGB", (1200, 600), "white").save(out, "PNG")
    return out.getvalue()


def fake_web(monkeypatch):
    monkeypatch.setattr(web, "discover", lambda names: {NAME: hit()} if NAME in names else {})
    monkeypatch.setattr(web, "fetch", lambda u, image=False: photo() if image else HTML.encode())


@pytest.mark.parametrize(
    "boxes", [[], [[0.1, 0.1, 0.3, 0.2]], [[0, 0, 0.25, 0.2], [0.8, 0.8, 0.9, 1]]]
)
@pytest.mark.parametrize("size", [(800, 900), (2400, 180), (1200, 640)])
def test_no_side_padding(monkeypatch, boxes, size):
    monkeypatch.setattr(ff, "bounds", lambda *_: dict(boxes=boxes))
    out = ff.fit_timetable(Image.new("RGB", size, "white"), "f", (1740, 159))
    assert out.size == (1740, 159)
    assert out.getextrema() == ((255, 255),) * 3


def test_faces_shift_the_crop(monkeypatch):
    monkeypatch.setattr(ff, "bounds", lambda *_: dict(boxes=[[0.35, 0.04, 0.55, 0.08]]))
    im = Image.new("RGB", (500, 1000), "white")
    im.paste("red", (0, 40, 500, 80))
    assert ff.fit_timetable(im, "f", (500, 60)).getpixel((250, 30)) == (255, 0, 0)


@pytest.mark.parametrize(
    "categories,expected",
    [
        (["girls"] * 12, "girls"),
        (["mens"] * 4, "mens"),
        (["girls", "mens"], None),
        (["girls", None], None),
        ([], None),
    ],
)
def test_no_majority_guess(categories, expected):
    assert (
        auto.infer(range(len(categories)), {i: dict(category=v) for i, v in enumerate(categories)})
        == expected
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://test.invalid/x",
        "https://test.invalid:8443",
        "https://host@test.invalid",
        "https://127.0.0.1",
        "https://test.invalid/\nfoo",
    ],
)
def test_invalid_sources(url):
    with pytest.raises(ValueError):
        web._url(url)


def test_dns_rejected_before_connect(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("127.0.0.1", 443))])
    with pytest.raises(ValueError, match="address"):
        web.fetch(URL)


def test_only_consulted_pages_and_unambiguous_names(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "mock")

    def response(rows, urls):
        return dict(
            status="completed",
            output=[
                dict(type="web_search_call", action=dict(sources=[dict(url=u) for u in urls])),
                dict(
                    type="message",
                    content=[dict(type="output_text", text=json.dumps(dict(artists=rows)))],
                ),
            ],
        )

    post = Mock()
    monkeypatch.setattr(web.requests, "post", post)
    for rows, urls in [([hit()], []), ([hit(ambiguous=True)], [URL]), ([hit(), hit()], [URL])]:
        post.return_value.json.return_value = response(rows, urls)
        assert web.discover([NAME]) == {}
    post.return_value.json.return_value = response([hit()], [URL])
    assert web.discover([NAME]) == {NAME: hit()}
    assert json.loads(post.call_args.kwargs["json"]["input"]) == [NAME]


@pytest.mark.parametrize(
    "old,new",
    [
        (PERMIT, ""),
        ("集合アー写", "ロゴ"),
        (NAME, "別グループ"),
        ("live.jpg", "other.jpg"),
        (PERMIT, PERMIT + "要申請"),
    ],
)
def test_unverified_photo_is_held(monkeypatch, old, new):
    monkeypatch.setattr(web, "fetch", lambda u: HTML.replace(old, new).encode())
    assert not web.verified_photo(hit(), web.Page(URL))


def test_project_first_then_insert_and_no_overwrite(monkeypatch, database_mock):
    db = database_mock
    fake_web(monkeypatch)
    from services import intake_creation

    data = dict(event_name="TEST", event_date="2025-01-11", artists=[NAME])
    assert "ガールズ" in auto.research(data, "")
    settings = data.setdefault("_research_settings", {})
    auto.prepare(data, [NAME], settings)
    with db.SessionLocal() as session:
        assert not session.query(db.Artist).count()
    pid = intake_creation.create_project_from_intake(data)
    assert pid
    with db.SessionLocal() as session:
        project = session.get(db.TimetableProject, pid)
        assert json.loads(project.flyer_json)["event_type"] == "girls"
        assert (
            json.loads(project.settings_json)["artist_photos"][NAME]
            == settings["artist_photos"][NAME]
        )
    assert "新規登録" in auto.finish(settings, [NAME])
    assert "既存画像を維持" in auto.finish(settings, [NAME])
    assert auto._cached([NAME])[NAME]["category"] == "girls"
    with db.SessionLocal() as session:
        assert session.query(db.Artist).one().name == NAME


def test_no_registration_if_modified(monkeypatch, database_mock):
    fake_web(monkeypatch)
    event = dict(artists=[NAME])
    auto.research(event, "【イベント種別】メンズ")
    assert event["event_type"] == "mens"
    settings = {}
    auto.prepare(event, [NAME], settings)
    settings["artist_photos"][NAME] = "manual.jpg"
    report=auto.finish(settings, [NAME])
    assert '手動素材　1組' in report and '確認保留　0組' in report
    assert not auto.finish(settings, [])
    with database_mock.SessionLocal() as session:
        assert not session.query(database_mock.Artist).count()


def test_upload_failure_and_existing_photo(monkeypatch, database_mock):
    db = database_mock
    fake_web(monkeypatch)
    event = dict(artists=[NAME])
    auto.research(event, "")
    monkeypatch.setattr(db, "upload_image_to_supabase", lambda *_: None)
    settings = {}
    auto.prepare(event, [NAME], settings)
    assert "保留" in auto.finish(settings, [NAME])
    with db.SessionLocal() as session:
        assert not session.query(db.Artist).count()
        session.add(db.Artist(name=NAME, image_filename="original.png"))
        session.commit()
    assert auto.register(NAME, "wrong.jpg") == "既存画像を維持"
    assert auto.register(NAME + " ", "wrong.jpg") == "表記・登録履歴を確認"
    with db.SessionLocal() as session:
        assert session.query(db.Artist).one().image_filename == "original.png"


def test_preview_and_search_failure(monkeypatch, database_mock):
    from models import ProjectDraft

    monkeypatch.setattr(web, "discover", Mock(side_effect=TimeoutError))
    event = dict(artists=[NAME])
    result = dict(event=event)
    auto.review(result, "")
    assert "保留" in result["warnings"][0]
    draft = ProjectDraft(grid_settings=dict(order=[NAME]))
    auto.attach(event, draft)
    assert "保留" in auto.finish(draft.settings, [NAME])
    with database_mock.SessionLocal() as session:
        assert session.query(database_mock.Artist).count() == 0


def test_owner_flow_only(monkeypatch):
    from bot import main

    config = main.BotConfig("", "", "owner".split(), [])
    spawn = Mock()
    monkeypatch.setattr(main, "_spawn_creation", spawn)
    for source, expect in [("dm:owner", True), ("owner", False), ("dm:other", False)]:
        main._handle_postback(dict(action=main.ACTION_CREATE, draft="a" * 32), "r", source, config)
        assert ("owner" in spawn.call_args.kwargs) == expect


def test_no_evidence_from_unofficial_page(monkeypatch):
    monkeypatch.setattr(web, "fetch", lambda u: HTML.replace("公式", "非公式").encode())
    page = web.Page(URL)
    assert not web.category(hit(), page)
    assert not web.verified_photo(hit(), page)


def test_template_choice_preserves_defaults(monkeypatch):
    from services.production_templates import META

    options = [
        NS(id=1, data_json={META: {"default": True}, "bg_id": 2}),
        NS(id=2, data_json={META: {"default": False}, "bg_id": 3}),
    ]
    monkeypatch.setenv("LINE_MENS_TEMPLATE_ID", "2")
    assert auto.template_for({"event_type": "mens"}, options)["bg_id"] == 3
    assert auto.template_for({}, options)["bg_id"] == 2


def test_automatic_echo_and_result_without_live_calls(monkeypatch, database_mock):
    from bot import auto_production, main
    from services import event_intake, intake_draft_store

    fake_web(monkeypatch)
    cfg = main.BotConfig("test", "mock", frozenset(["owner"]), frozenset())
    parsed = dict(
        ok=True,
        data=dict(
            artists=[NAME],
            event_date="2025-01-11",
            event_name="Demo",
            venue="Test",
            open_time="11:00",
            start_time="11:30",
            tickets=[],
            free_texts=[],
        ),
    )
    monkeypatch.setattr(event_intake, "parse_event_template", lambda _: parsed)
    monkeypatch.setattr(event_intake, "validate_intake", lambda _: (True, []))
    saved = {}

    def keep(data):
        saved.update(json.loads(json.dumps(data)))
        return "d" * 32

    monkeypatch.setattr(intake_draft_store, "save_draft", keep)
    monkeypatch.setattr(intake_draft_store, "load_draft", lambda _: saved)
    monkeypatch.setattr(intake_draft_store, "delete_draft", lambda _: True)
    push = Mock(return_value=True)
    monkeypatch.setattr(auto_production, "_push", push)
    reply = Mock()
    monkeypatch.setattr(main, "reply_messages", reply)
    monkeypatch.setattr(main, "render_draft_set_for_project", lambda pid: ([], []))
    main._parse_intake_and_reply("公演", "r", cfg, owner="owner")
    items = push.call_args.args[1][0]["quickReply"]["items"]
    assert [i["action"]["label"] for i in items] == ["この内容で作成", "やり直し"]
    main._create_and_reply("d" * 32, "r", cfg, owner="owner")
    assert "新規登録" in push.call_args.args[1][-1]["text"]
    assert push.call_count == 2
    reply.assert_not_called()
    with database_mock.SessionLocal() as session:
        assert session.query(database_mock.Artist).count() == 1
        assert session.query(database_mock.TimetableProject).count() == 1


def test_toggle_off_has_no_effect(monkeypatch):
    monkeypatch.delenv("LINE_ARTIST_AUTOMATION", raising=False)
    event = {"artists": [NAME]}
    assert not auto.research(event, "")
    assert event == {"artists": [NAME]}
    assert not auto.finish({}, [])


@pytest.mark.parametrize("fmt", ["JPEG", "WEBP", "PNG"])
def test_real_image_types(fmt):
    stream = io.BytesIO()
    Image.new("RGB", (1200, 640), "white").save(stream, fmt)
    with Image.open(io.BytesIO(web.clean_photo(stream.getvalue()))) as result:
        assert result.format == "JPEG" and result.size == (1200, 640)


def test_duplicate_date_keeps_user_choice(monkeypatch, database_mock):
    from bot import main
    from services import intake_creation
    from services import intake_draft_store as store

    cfg = main.BotConfig("", "", frozenset(["owner"]), frozenset())
    data = {
        "artists": [NAME],
        auto.META: {},
        "event_type": None,
        "_research_settings": {"fake": True},
    }
    monkeypatch.setattr(store, "load_draft", lambda _: data)
    keep = Mock(return_value="b" * 32)
    monkeypatch.setattr(store, "save_draft", keep)
    monkeypatch.setattr(store, "delete_draft", Mock())
    monkeypatch.setattr(intake_creation, "find_projects_by_event_date", lambda _: [dict(id=42)])
    monkeypatch.setattr(main, "reply_messages", Mock())
    prompt = Mock()
    monkeypatch.setattr(main, "build_duplicate_prompt", prompt)
    main._create_and_reply("a" * 32, "r", cfg, event_type="mens", owner="owner")
    assert keep.call_args.args[0]["event_type"] == "mens"
    assert "_research_settings" not in keep.call_args.args[0]
    assert prompt.call_args.args[1] == "b" * 32
    with database_mock.SessionLocal() as session:
        assert session.query(database_mock.TimetableProject).count() == 0


def test_manual_photos_and_private_names(monkeypatch, database_mock):
    discover = Mock(return_value={})
    monkeypatch.setattr(web, "discover", discover)
    event = dict(artists=[NAME, "未発表", "coming soon", "非公開", "調整中", "TBA"])
    auto.research(event, "【イベント種別】メンズ", {NAME: "manual.jpg"})
    discover.assert_not_called()
    assert event["event_type"] == "mens"


def test_multi_part_review_and_save(monkeypatch, database_mock):
    from models import ProjectDraft

    fake_web(monkeypatch)
    event = dict(artists=["先頭"])
    result = dict(
        event=event, parts=[dict(rows=[dict(artist="先頭")]), dict(rows=[dict(artist=NAME)])]
    )
    auto.review(result, "【イベント種別】ガールズ")
    draft = ProjectDraft(
        grid_settings={"order": ["先頭"]},
        settings={
            "event_format": dict(
                enabled=True,
                count=2,
                parts=[
                    dict(rows=[dict(ARTIST="先頭")]),
                    dict(rows=[dict(ARTIST=NAME), dict(ARTIST="秘密", COMINGSOON=True)]),
                    dict(rows=[dict(ARTIST="除外")]),
                ],
            )
        },
    )
    assert auto.draft_names(draft) == ["先頭", NAME]
    auto.attach(event, draft)
    assert event["artists"] == ["先頭"]
    assert NAME in draft.settings["artist_photos"]
    assert NAME + "：新規登録" in auto.finish_draft(draft)


def test_unresolved_choices_and_no_unverified_registration(monkeypatch, database_mock):
    from bot import main

    event = dict(artists=[NAME, "根拠なし"], event_type="girls")
    fake_web(monkeypatch)
    auto.research(event, "")
    msg = main.build_intake_echo_message("demo", "a" * 32, event["event_type"])
    assert [i["action"]["label"] for i in msg["quickReply"]["items"]] == [
        "ガールズで作成",
        "メンズで作成",
        "やり直し",
    ]
    settings = {}
    auto.prepare(event, ["根拠なし"], settings)
    assert "保留" in auto.finish(settings, ["根拠なし"])
    with database_mock.SessionLocal() as session:
        assert session.query(database_mock.Artist).count() == 0


def test_template_options_are_not_a_choice(monkeypatch, database_mock):
    monkeypatch.setattr(web, "discover", lambda _: {})
    event = dict(artists=[NAME])
    auto.research(event, "【イベント種別】ガールズ／メンズ")
    assert event["event_type"] is None


def test_duplicate_catalog_holds_photo(monkeypatch, database_mock):
    db = database_mock
    fake_web(monkeypatch)
    with db.SessionLocal() as session:
        session.add_all([db.Artist(name=NAME), db.Artist(name=NAME)])
        session.commit()
    event = dict(artists=[NAME])
    auto.research(event, "")
    settings = {}
    auto.prepare(event, [NAME], settings)
    assert "重複候補" in auto.finish(settings, [NAME])
    assert not settings["artist_photos"]

@pytest.mark.parametrize('text', ['イベント種別：メンズ','■公演種別:メンズイベント','【イベント種別】メンズ','イベントタイプ:mens'])
def test_explicit_plain_event_fields_take_priority(monkeypatch,database_mock,text):
    fake_web(monkeypatch)
    event=dict(artists=[NAME])
    auto.research(event,text)
    assert event['event_type']=='mens'


def test_template_menu_or_artist_description_is_not_explicit():
    assert auto.explicit_kind('【イベント種別】ガールズ／メンズ') is None
    assert auto.explicit_kind('架空グループはメンズアイドルです') is None


def test_official_katakana_and_unicode_equivalents(monkeypatch):
    monkeypatch.setattr(web,'fetch',lambda _:HTML.replace(NAME+'公式サイト',NAME+'オフィシャルサイト').encode())
    page=web.Page(URL)
    assert web.category(hit(),page)=='girls'
    assert web.compact('ＡＢＣ（仮）')==web.compact('ABC(仮)')


def test_saved_chat_can_retry_enrichment_without_creating_another_project(monkeypatch,database_mock):
    from copy import deepcopy
    from models import ProjectDraft,TimetableRowDraft
    from bot import production_chat as chat
    from services import line_production_save,production_update
    draft=ProjectDraft(title='2025年架空公演',settings={auto.META:{NAME:{'pending':'検証中'}}})
    rows=[TimetableRowDraft(artist_name=NAME)]
    from checks.image_fixture import preview_pair
    state=chat._new();state.update(current=dict(draft=draft,rows=rows),images=preview_pair(),render_ready=True)
    saved=deepcopy(draft);saved.id=77
    persist=Mock(return_value=77)
    monkeypatch.setattr(line_production_save,'persist',persist)
    monkeypatch.setattr(production_update,'load_target',lambda _:dict(draft=deepcopy(saved),rows=rows,revision='saved'))
    monkeypatch.setattr(chat,'_checkpoint',lambda *a:None)
    finish=Mock(side_effect=[RuntimeError('interrupted after save'),'アー写調査結果：保留'])
    monkeypatch.setattr(auto,'finish_draft',finish)
    with pytest.raises(RuntimeError):chat._save(state,'owner',None)
    assert state['project_id']==77 and state['saved']
    token=state['save_token']
    chat._save(state,'owner',None)
    assert finish.call_count==2 and state['save_token']==token
    assert all(c.args[-1]==token for c in persist.call_args_list)
