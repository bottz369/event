"""Offline 2025 casts. Count actual discovery batches separately from rights rechecks."""
from collections import Counter
import io
import json
from threading import Barrier, Lock
from unittest.mock import Mock

import pytest
from PIL import Image

from checks.test_artist_automation import database_mock, offline
from services import artist_automation as auto, artist_web as web


def show(count):
    return dict(event_name="架空テスト公演", event_date="2025-01-11", venue="架空ホール",
                open_time="10:00", start_time="10:30",
                artists=[f"架空組{i:02}" for i in range(1, count + 1)])


def flat(calls):
    return Counter(n for group in calls for n in group)


@pytest.fixture
def sources(monkeypatch, database_mock):
    """Use real web discovery parsing, evidence validation and image staging."""
    calls, uploads, withdrawn = [], [], set()
    grant = "アー写はイベント告知に使用可能です。"
    lock = Lock()

    def post(*args, **kwargs):
        group = json.loads(kwargs["json"]["input"])
        with lock:
            calls.append(group)
        rows = []
        for n in group:
            url = f"https://unit{int(n[-2:])}.invalid/press"
            rows.append(dict(name=n, ambiguous=False, source=url, category="girls",
                             category_quote=n + "は女性アイドルグループです。",
                             photo_page=url, photo_url=url.replace("/press", "/photo.jpg"),
                             permission_quote=grant))
        return Mock(json=lambda: dict(status="completed", output=[
            dict(type="web_search_call", action=dict(sources=[dict(url=r["source"]) for r in rows])),
            dict(type="message", content=[dict(type="output_text", text=json.dumps(dict(artists=rows)))])
        ]))

    def fetch(url, image=False):
        i = int(url.split("unit")[1].split(".")[0])
        n = f"架空組{i:02}"
        if image:
            output = io.BytesIO()
            Image.new("RGB", (800, 450), (i * 5, 50, 125)).save(output, "PNG")
            return output.getvalue()
        extra = "写真は要申請。" if n in withdrawn else ""
        return (f'<title>{n}公式サイト</title><p>{n}は女性アイドルグループです。</p>'
                f'<img src="/photo.jpg" alt="{n} 集合アー写"><p>{grant}{extra}</p>').encode()

    def upload(file, path):
        with lock:
            uploads.append(path)
        return path

    monkeypatch.setenv("OPENAI_API_KEY", "mock")
    monkeypatch.setattr(web.requests, "post", post)
    monkeypatch.setattr(web, "fetch", fetch)
    monkeypatch.setattr(database_mock, "upload_image_to_supabase", upload)
    return calls, uploads, withdrawn


def test_40_saved_then_explicitly_continued_30_plus_10(database_mock, sources):
    from repositories import project_repo
    from services import intake_creation

    db = database_mock
    calls, uploads, _ = sources
    event = show(40)
    names = event["artists"]
    note = auto.research(event, "")
    assert auto.MAX_SEARCH == 30 and auto.BATCH == 5
    assert "調査済み　30組" in note and "未調査　10組" in note and "調査上限30組" in note
    assert "確認保留　0組" in note and "調査続行" in note
    assert auto.remaining_names(event) == names[30:]
    assert not event["event_type"]
    event = json.loads(json.dumps(event))
    auto.research(event, "")  # replay of the review is not another command
    settings = event.setdefault("_research_settings", {})
    auto.prepare(event, names, settings)
    assert auto.remaining_names(settings) == names[30:]
    assert all("unsearched" in settings[auto.META][n] and "pending" not in settings[auto.META][n]
               for n in names[30:])
    pid = intake_creation.create_project_from_intake(event)
    assert pid
    report = auto.finish(settings, names)
    assert "新規登録　30組" in report and "確認保留　0組" in report and "未調査　10組" in report
    assert "調査上限30組" in report and web.RIGHTS_HOLD not in report
    with db.SessionLocal() as session:
        draft = project_repo.to_draft(session.get(db.TimetableProject, pid))
        assert session.query(db.Artist).count() == 30
    assert len(calls) == 6 and flat(calls) == Counter(names[:30])
    assert len(set(uploads)) == len(uploads) == 30
    assert auto.remaining_names(draft.settings) == names[30:]

    note = auto.continue_draft(draft)
    assert "調査済み　40組" in note and "未調査　0組" in note and "確認保留　0組" in note
    assert "調査続行" not in note and draft.flyer_settings["event_type"] == "girls"
    assert set(draft.settings["artist_photos"]) == set(names)
    assert len(uploads) == len(set(uploads)) == 40
    with db.SessionLocal() as session:
        assert session.query(db.Artist).count() == 30  # discovery and staging cannot register
        project_repo.apply_draft(session.get(db.TimetableProject, pid), draft)
        session.commit()
    with db.SessionLocal() as session:
        restored = project_repo.to_draft(session.get(db.TimetableProject, pid))
    assert auto.remaining_names(restored.settings) == []
    report = auto.finish_draft(restored)
    assert "登録済み　30組" in report and "新規登録　10組" in report and "未調査　0組" in report
    assert "確認保留　0組" in report and "調査済み　40組" in report
    assert "いません" in auto.continue_draft(restored)
    assert len(calls) == 8 and flat(calls[6:]) == Counter(names[30:])
    assert all(len(group) == 5 for group in calls) and flat(calls) == Counter(names)
    with db.SessionLocal() as session:
        assert Counter(a.name for a in session.query(db.Artist)) == Counter(names)
        assert session.query(db.TimetableProject).count() == 1


def test_multipart_review_keeps_holds_separate_and_rechecks_changed_rights(sources):
    calls, _, withdrawn = sources
    event = show(40)
    names = event["artists"]
    event["artists"] = names[:30]
    result = dict(event=event, parts=[dict(rows=[dict(artist=n) for n in names[29:]])])
    withdrawn.add(names[0])
    auto.review(result, "イベント種別：メンズ")
    assert event["artists"] == names[:30] and auto.remaining_names(event) == names[30:]
    settings = {}
    auto.prepare(event, names, settings)
    from services import intake_creation
    assert intake_creation.create_project_from_intake(dict(event, artists=names, _research_settings=settings))
    report = auto.finish(settings, names)
    assert "確認保留　1組" in report and "未調査　10組" in report
    assert names[0] in report and "利用条件" in report and names[-1] not in report
    assert "上記以外の処理は完了" not in report
    withdrawn.add(names[1])
    event = json.loads(json.dumps(event))
    note = auto.continue_research(event)
    assert event["event_type"] == "mens" and "確認保留　2組" in note
    assert auto.retryable_names(event) == [] and not auto.remaining_names(event)
    auto.prepare(event, names, settings)
    assert set(settings["artist_photos"]) == set(names[2:])
    assert all(settings[auto.META][n]["pending"] for n in names[:2])
    auto.continue_research(event)
    auto.continue_research(event, retry_failed=True)
    assert flat(calls) == Counter(names)


def test_large_cast_is_bounded_per_command_even_with_no_matches(monkeypatch, database_mock):
    calls, active, peak = [], 0, 0
    lock = Lock()
    barrier = Barrier(3, timeout=3)

    def discover(group):
        nonlocal active, peak
        with lock:
            calls.append(group)
            active += 1
            peak = max(peak, active)
        barrier.wait()
        with lock:
            active -= 1
        return {}

    monkeypatch.setattr(web, "discover", discover)
    event = show(73)
    names = event["artists"]
    auto.research(event, "")
    for size, batches in [(30, 6), (60, 12), (73, 15)]:
        if size > 30:
            auto.continue_research(event)
        assert auto.remaining_names(event) == names[size:]
        assert len(calls) == batches and flat(calls) == Counter(names[:size])
        assert not auto.retryable_names(event)
        auto.research(event, "")
        assert len(calls) == batches
    assert peak == 3 and max(map(len, calls)) == 5
    assert not auto.remaining_names(event)
    assert "いません" in auto.continue_research(event)
    assert flat(calls) == Counter(names)


@pytest.mark.parametrize("repeat_failure", [True, False])
def test_failed_batch_can_only_be_retried_once_by_separate_request(monkeypatch, database_mock, repeat_failure):
    calls = []
    event = show(40)
    names = event["artists"]

    def discover(group):
        calls.append(group)
        if names[5] in group and (repeat_failure or calls.count(group) == 1):
            raise TimeoutError()
        return {}

    monkeypatch.setattr(web, "discover", discover)
    note = auto.research(event, "")
    assert "通信・処理エラー　5組" in note and "未調査　10組" in note
    assert auto.retryable_names(event) == names[5:10]
    settings = {}
    auto.prepare(event, names, settings)
    assert auto.retryable_names(settings) == names[5:10]
    event = json.loads(json.dumps(event))
    auto.continue_research(event)
    assert flat(calls) == Counter(names) and auto.retryable_names(event) == names[5:10]
    auto.continue_research(event, retry_failed=True)
    assert not auto.retryable_names(event)
    assert all(("通信・処理エラー" in event[auto.META][n]["pending"]) == repeat_failure
               for n in names[5:10])
    auto.continue_research(event, retry_failed=True)
    auto.continue_research(event)
    assert flat(calls) == Counter(names + names[5:10]) and len(calls) == 9


def test_elapsed_time_does_not_consume_unstarted_groups(monkeypatch, database_mock):
    now = [0]
    calls = []

    def discover(group):
        calls.append(group)
        now[0] += auto.SEARCH_START_SECONDS + 1
        return {}

    monkeypatch.setattr(auto, "monotonic", lambda: now[0])
    monkeypatch.setattr(auto, "SEARCH_WORKERS", 1)
    monkeypatch.setattr(web, "discover", discover)
    event = show(10)
    names = event["artists"]
    note = auto.research(event, "")
    assert "時間上限" in note and "未調査　5組" in note and "確認保留　5組" in note
    assert calls == [names[:5]] and auto.remaining_names(event) == names[5:]
    assert not auto.retryable_names(event)
    auto.continue_research(event)
    assert not auto.remaining_names(event) and calls == [names[:5], names[5:]]


def test_only_current_eligible_names_can_continue(monkeypatch, database_mock):
    calls = []
    monkeypatch.setattr(web, "discover", lambda group: calls.append(group) or {})
    event = show(35)
    names = event["artists"]
    assert "いません" in auto.continue_research(event) and calls == []
    auto.research(event, "イベント種別：メンズ")
    event["artists"] = names[:-1] + ["未発表", "TBA", names[31] + " "]
    event[auto.PROGRESS]["remaining"].extend(["未発表", "TBA", names[0], names[30]])
    manual = {names[32]: "manual.jpg"}
    monkeypatch.delenv("LINE_ARTIST_AUTOMATION")
    assert not auto.continue_research(event, overrides=manual)
    assert flat(calls) == Counter(names[:30])
    monkeypatch.setenv("LINE_ARTIST_AUTOMATION", "1")
    auto.continue_research(event, overrides=manual)
    assert flat(calls) == Counter(names[:31] + [names[33]])
    assert not auto.remaining_names(event)
    assert event["event_type"] == "mens" and names[31] in event["_held"]


def test_review_continues_in_place_and_replaces_only_its_own_note(monkeypatch, database_mock):
    event = show(40)
    names = event["artists"]
    event["artists"] = names[:30]
    before = "種別保留（資料の確認事項）"
    after = "調査済みの会場の確認も必要です"
    result = dict(event=event, warnings=[before], questions=[],
                  parts=[dict(rows=[dict(artist=n) for n in names[30:]])])
    attempts = []

    def search(group):
        attempts.append(group)
        if names[0] in group:
            raise TimeoutError()
        return {}

    monkeypatch.setattr(web, "discover", search)
    auto.review(result, "イベント種別：メンズ")
    first = result["warnings"][-1]
    assert "「調査続行」" in first and "「調査再試行」" in first
    result["warnings"].append(after)
    result = json.loads(json.dumps(result))
    event = result["event"]
    continuation = Mock(wraps=auto.continue_research)
    monkeypatch.setattr(auto, "continue_research", continuation)

    result["questions"] = ["出演順を確認"]
    assert not auto.continue_review(result, "")
    result["questions"] = []
    monkeypatch.delenv("LINE_ARTIST_AUTOMATION")
    assert not auto.continue_review(result, "")
    monkeypatch.setenv("LINE_ARTIST_AUTOMATION", "1")
    assert result["warnings"] == [before, first, after]
    assert not auto.continue_review(None, "")
    assert not auto.continue_review({"event": names}, "")
    continuation.assert_not_called()
    overrides = {names[-1]: "manual.jpg"}
    second = auto.continue_review(result, "", overrides)
    continuation.assert_called_once_with(event, "", overrides, retry_failed=False)
    assert event is result["event"] and event["artists"] == names[:30]
    assert result["warnings"] == [before, second, after]
    assert "「調査続行」" not in second and "「調査再試行」" in second
    assert not auto.continue_review(result, "")
    assert result["warnings"] == [before, second, after]
    third = auto.continue_review(result, "", overrides, retry_failed=True)
    assert "「調査再試行」" not in third and "「調査続行」" not in third
    assert result["warnings"] == [before, third, after]
    assert not auto.continue_review(result, "", retry_failed=True)
    assert continuation.call_count == 2 and flat(attempts) == Counter(names[:-1] + names[:5])


def test_partial_retry_after_reload_preserves_manual_and_revalidates_old_photos(monkeypatch, sources):
    from models import ProjectDraft

    calls, uploads, withdrawn = sources
    event = show(10)
    names = event["artists"]
    original = web.discover
    attempts = []

    def partial(group):
        attempts.append(group)
        if names[0] in group:
            raise TimeoutError()
        return original(group)

    monkeypatch.setattr(web, "discover", partial)
    auto.research(event, "イベント種別：メンズ")
    settings = {}
    auto.prepare(event, names, settings)
    assert len(uploads) == 5 and auto.retryable_names(settings) == names[:5]
    from services import intake_creation
    assert intake_creation.create_project_from_intake(dict(event, _research_settings=settings))
    report = auto.finish(settings, names)
    assert "「調査再試行」" in report and "「調査続行」" not in report
    assert "確認保留　5組" in report and "未調査　0組" in report
    draft = ProjectDraft(settings=json.loads(json.dumps(settings)),
                         grid_settings=dict(order=names), flyer_settings=dict(event_type="mens"))
    draft.settings["artist_photos"][names[0]] = "manual.jpg"
    withdrawn.add(names[-1])
    monkeypatch.setattr(web, "discover", original)
    note = auto.continue_draft(draft, retry_failed=True)
    assert "確認保留　1組" in note and "「調査再試行」" not in note
    assert draft.flyer_settings["event_type"] == "mens"
    assert not auto.retryable_names(draft.settings)
    assert draft.settings["artist_photos"][names[0]] == "manual.jpg"
    assert names[-1] not in draft.settings["artist_photos"]
    assert set(draft.settings["artist_photos"]) == set(names[:-1])
    assert flat(attempts) == Counter(names) and calls[-1] == names[1:5]
    assert len(uploads) == len(set(uploads)) == 9
    auto.continue_draft(draft, retry_failed=True)
    assert len(calls) == 2


def test_retries_also_require_a_new_command_every_30_names(monkeypatch, database_mock):
    event = show(65)
    names = event["artists"]
    discover = Mock(side_effect=TimeoutError())
    monkeypatch.setattr(web, "discover", discover)
    auto.research(event, "")
    auto.continue_research(event)
    auto.continue_research(event)
    assert auto.retryable_names(event) == names and discover.call_count == 13
    for size, calls in [(30, 19), (60, 25), (65, 26)]:
        auto.continue_research(event, retry_failed=True)
        assert auto.retryable_names(event) == names[size:] and discover.call_count == calls
        auto.continue_research(event)
        assert discover.call_count == calls
    auto.continue_research(event, retry_failed=True)
    assert flat([call.args[0] for call in discover.call_args_list]) == Counter(names * 2)


def test_category_only_queue_keeps_manual_counts_and_drops_removed_names(monkeypatch, database_mock):
    from models import ProjectDraft
    from services import intake_creation

    db = database_mock
    event = show(32)
    names = event["artists"]
    with db.SessionLocal() as session:
        session.add(db.Artist(name=names[-1], image_filename="existing.jpg"))
        session.commit()
    manual = {names[-2]: "manual.jpg"}
    discover = Mock(return_value={})
    monkeypatch.setattr(web, "discover", discover)
    auto.research(event, "", manual)
    settings = event["_research_settings"] = dict(artist_photos=manual.copy())
    auto.prepare(event, names, settings)
    assert intake_creation.create_project_from_intake(event)
    assert auto.remaining_names(settings) == names[-2:]
    report = auto.finish(settings, names)
    assert "手動素材　1組" in report and "登録済み　1組" in report
    assert "未調査　2組" in report and "未調査のうち2組は種別のみ" in report
    assert "確認保留　30組" in report
    draft = ProjectDraft(settings=settings, grid_settings=dict(order=names[:-2]))
    assert "いません" in auto.continue_draft(draft)
    assert not auto.remaining_names(draft.settings)
    assert discover.call_count == 6 and settings["artist_photos"] == manual
    with db.SessionLocal() as session:
        assert session.query(db.Artist).one().image_filename == "existing.jpg"


def test_continuation_cannot_clear_a_known_storage_mismatch(sources, database_mock):
    from models import ProjectDraft
    from services import intake_creation, project_media

    calls, _, _ = sources
    event = show(31)
    names = event["artists"]
    auto.research(event, "")
    settings = event["_research_settings"] = {}
    auto.prepare(event, names, settings)
    project_media.record_storage_issues(settings, [dict(name=names[0], reason="storage_hash_mismatch")])
    draft = ProjectDraft(settings=settings, grid_settings=dict(order=names))
    note = auto.continue_draft(draft)
    assert "確認保留　1組" in note and flat(calls) == Counter(names)
    assert settings[auto.META][names[0]]["storage_issue"] == "storage_hash_mismatch"
    assert intake_creation.create_project_from_intake(event)
    report = auto.finish_draft(draft)
    assert "新規登録　30組" in report and "確認保留　1組" in report and "再取得" in report
    with database_mock.SessionLocal() as session:
        assert Counter(a.name for a in session.query(database_mock.Artist)) == Counter(names[1:])
