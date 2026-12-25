"""2025 fictional shows only. All object storage and reply transports are in memory."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bot import main, production_chat as chat, auto_production as wizard
from checks.test_artist_automation import database_mock, offline
from checks.test_artist_continuation import sources, show, flat
from checks.test_preview_provenance import NAME, PAIR, draft_for, legacy, page_html, verified
from checks.test_artist_pipeline import studio, event_for, seed, part, URL
from services import artist_automation as auto, project_previews as pp, production_service as production


def package_for(settings):
    draft = draft_for(settings)
    draft.flyer_settings[pp.KEY] = pp.snapshot(PAIR, settings)
    return dict(draft=draft, rows=[], images=dict(PAIR), asset_ids={}, failures=[])


def staged(package):
    state = chat._new()
    state.update(current=dict(draft=package['draft'], rows=[]), render_ready=True, images=package['images'])
    return state


def block(source):
    source['html'] = page_html(grant='アー写はイベント告知に使用可能です。上記の許可は撤回されました。')


@pytest.mark.parametrize('route', ['wizard', 'chat'])
@pytest.mark.parametrize('timing', ['stable', 1, 2, 3, 4, 'revision', 'pixels', 'grant', 'failed'])
def test_batch_is_atomic(monkeypatch, verified, route, timing):
    settings, source = verified
    package = package_for(settings)
    state = staged(package)
    session = wizard.Session(stage='preview', package=package)
    uploads = []
    store = {}

    def upload(data, project_id, variant):
        uploads.append(variant)
        store[variant] = data
        if len(uploads) == timing:
            block(source)
        if len(uploads) == 3:
            if timing == 'revision':
                session.revision += 1
                state['revision'] += 1
            if timing == 'pixels':
                package['images']['grid'] = PAIR['tt']
            if timing == 'grant':
                settings[auto.META][NAME]['grant'] = '変更'
            if timing == 'failed':
                return None
        return 'https://cdn.invalid/' + variant

    transport = SimpleNamespace(build_image_message=main.build_image_message,
                                build_preview_png=main.build_preview_png, upload_generated_png=upload,
                                read_generated_png=lambda url, pid, name: store[name])
    monkeypatch.setattr(wizard, '_transport', lambda: transport)
    reply = wizard._status(session) if route == 'wizard' else chat._status(state)
    images = [m for m in reply if m['type'] == 'image']
    if timing == 'stable':
        assert len(images) == 2 and len(set(uploads)) == 4
        first = list(uploads)
        wizard._status(session) if route == 'wizard' else chat._status(state)
        assert not set(first).intersection(uploads[4:])
    else:
        assert reply and not images and 'cdn.invalid' not in str(reply)
        if isinstance(timing, int):
            assert len(uploads) == timing and '利用条件' in str(reply)


@pytest.mark.parametrize('mode', ['saved', 'chat', 'new', 'update'])
def test_withdrawal_just_before_commit_rolls_back(monkeypatch, database_mock, verified, mode):
    from services import line_production_save, production_update
    settings, source = verified
    db = database_mock
    package = package_for(settings)
    draft = package['draft']
    pid = None
    if mode in ('saved', 'update'):
        pid = production.persist_new_project(draft, [])
        draft.id = pid
        rev, _ = pp.delivery_source(pid)

    original = pp.require_current
    transactions = []

    def recheck(payload, context, *, db=None):
        if db is not None:
            transactions.append(True)
            block(source)
        original(payload, context, db=db)
    monkeypatch.setattr(pp, 'require_current', recheck)
    with pytest.raises(pp.SourceChanged):
        if mode == 'saved':
            pp.save(pid, PAIR, expected_source=rev)
        elif mode == 'new':
            production.persist_new_project(draft, [], PAIR)
        elif mode == 'chat':
            line_production_save.persist(draft, [], PAIR, '', 'b' * 32)
        else:
            production_update.persist_update(draft, [], PAIR, rev)
    assert transactions == [True]
    with db.SessionLocal() as session:
        assert session.query(db.TimetableProject).count() == int(pid is not None)
        if pid:
            assert 'project_outputs/' not in session.get(db.TimetableProject, pid).flyer_json


@pytest.mark.parametrize('source', [{}, {'artist_photos': {}}])
def test_empty_legacy_cannot_be_relabelled(database_mock, source):
    import json
    from repositories import project_repo
    row = database_mock.TimetableProject(id=1, flyer_json=json.dumps(legacy()), settings_json=json.dumps(source))
    project_repo.apply_draft(row, draft_for({'artist_photos': {NAME: 'manual.png'}}))
    assert pp.preview_card(row.flyer_json, 1, row.settings_json)['preview_status'] == 'held'
    assert json.loads(row.flyer_json)[pp.KEY]['originals'] == legacy()[pp.KEY]['originals']


def test_pre_byte_check_automatic_snapshot_is_never_reused(verified):
    settings, _ = verified
    stamp = pp.snapshot(PAIR, settings)
    del stamp['provenance']['storage_check']
    stamp.pop('checksum')
    stamp['checksum'] = pp._digest(stamp)
    assert pp.preview_card({pp.KEY: stamp}, 1, settings)['preview_status'] == 'held'
    assert not pp.rendered_matches(PAIR, settings, stamp)


def test_saved_pair_never_sent_after_project_change_or_finalization_failure(monkeypatch, verified):
    from services import generation_service as gen
    settings, _ = verified
    monkeypatch.setattr(gen, 'render_flyer_png_for_project', lambda pid, variant, failures: PAIR[variant])
    version = ['a']
    monkeypatch.setattr(pp, 'delivery_source', lambda _: (version[0], settings))
    monkeypatch.setattr(main, 'upload_generated_png', Mock(return_value='https://cdn.invalid/object'))

    def change(*args, **kwargs):
        version[0] = 'b'
        return True
    for save in [change, Mock(side_effect=pp.OutputStorageError('failed'))]:
        monkeypatch.setattr(pp, 'save', save)
        messages, failures = main.render_flyer_set_for_project(1)
        assert not messages and '配布' in main.build_failure_notice(failures)


@pytest.mark.parametrize('route', ['chat','wizard'])
def test_storage_failure_needs_new_review(monkeypatch, verified, route):
    from services import line_production_save
    package = package_for(verified[0])
    failure = Mock(side_effect=pp.OutputStorageError('画像保管エラー'))
    if route == 'wizard':
        session = wizard.Session(stage='preview', package=package)
        monkeypatch.setattr(production, 'persist_new_project', failure)
        with pytest.raises(pp.OutputStorageError):
            wizard._save(session)
        assert not session.uncertain and session.stage == 'review' and not session.package
    else:
        state = staged(package)
        monkeypatch.setattr(chat, '_checkpoint', Mock())
        monkeypatch.setattr(line_production_save, 'persist', failure)
        with pytest.raises(pp.OutputStorageError):
            chat._save(state, 'owner', None)
        assert not state['uncertain'] and not state['images'] and not chat._images_current(state)


@pytest.mark.parametrize('route', ['wizard', 'chat'])
def test_owner_can_request_only_remaining_once(monkeypatch, sources, route):
    calls, uploads, _ = sources
    result = dict(event=show(40), parts=[], warnings=['元の補足'])
    auto.review(result, '')
    assert len(calls) == 6 and len(auto.remaining_names(result['event'])) == 10
    owner = 'fixture'
    config = SimpleNamespace(owner_user_ids={owner}, channel_secret='dummy', channel_access_token='dummy')
    monkeypatch.setenv('LINE_CONVERSATION_ENABLED', '1')
    transport = Mock()
    monkeypatch.setattr(wizard, '_transport', lambda: transport)
    monkeypatch.setattr(wizard, '_push', Mock())
    monkeypatch.setattr(wizard, '_spawn', lambda work: work())
    monkeypatch.setattr(chat, '_checkpoint', Mock())
    monkeypatch.setattr(chat, '_queue', lambda *_: [])
    if route == 'wizard':
        monkeypatch.setattr(wizard, 'SESSIONS', {owner: wizard.Session(stage='review', result=result)})
        monkeypatch.setattr(wizard, 'SEEN', {})
        handler = wizard.handle
    else:
        monkeypatch.setattr(chat, 'STATES', {owner: dict(chat._new(), result=result)})
        handler = chat.handle
    event = dict(type='message', message=dict(type='text', text='調査続行'))
    for source in [dict(type='group',userId=owner),dict(type='user', userId='other')]:
        assert not handler(dict(event, source=source), config)
    assert len(calls) == 6
    for i in [1,1,2]:
        assert handler(dict(event, source=dict(type='user',userId=owner), webhookEventId=str(i)), config)
    assert len(calls) == 8 and not uploads
    assert set(flat(calls).values()) == {1} and len(flat(calls)) == 40
    assert not auto.remaining_names(result['event'])
    assert result['warnings'][0] == '元の補足' and '調査済み　40組' in result['warnings'][1]


@pytest.mark.parametrize('reason', ['grant', 'storage'])
def test_rebuild_keeps_manual_and_holds_only_problem_photo(studio, reason, monkeypatch):
    import logic_timetable
    monkeypatch.setattr(logic_timetable, 'st', None)  # Bot runtime has no Streamlit toasts.
    from checks.test_artist_pipeline import NAME as artist
    names = seed(studio, 6)
    event = event_for(names)
    draft, rows = production.compile_plan(event, [part(names, 10)])
    draft.settings['artist_photos'] = {'架空手動': 'manual.jpg'}
    auto.research(event, '', draft.settings['artist_photos'])
    auto.attach(event, draft)
    original = deepcopy(draft.settings)
    key = original['artist_photos'][artist]
    data = studio.media[key]
    if reason == 'grant':
        studio.pages[URL] += '<footer>写真の使用は禁止です。</footer>'.encode()
    else:
        studio.media[key] = studio.media['wrong.jpg']
    state = dict(chat._new(), current=dict(draft=draft, rows=rows))
    chat._render(state)
    reviewed = state['current']['draft']
    assert draft.settings == original and reviewed.settings['artist_photos']['架空手動'] == 'manual.jpg'
    assert studio.calls['get:manual.jpg'] > 0 and chat._images_current(state)
    assert artist in str(state['warnings']) and '代替表示' in str(state['warnings'])
    if reason == 'grant':
        assert artist not in reviewed.settings['artist_photos'] and not studio.calls['get:' + key]
    else:
        assert '保管画像' in auto.finish_draft(reviewed)
        assert studio.calls['get:' + key] == 1
        studio.media[key] = data
        chat._render(state)
        assert 'storage_issue' not in state['current']['draft'].settings[auto.META][artist]
    with studio.db.SessionLocal() as db:
        assert not db.query(studio.db.Artist).filter_by(name=artist).count()



def test_incomplete_api_result_can_retry_once(monkeypatch, database_mock):
    from services import artist_web as web
    post = Mock(return_value=Mock(json=lambda: {'status': 'incomplete'}))
    monkeypatch.setenv('OPENAI_API_KEY', 'mock')
    monkeypatch.setattr(web.requests, 'post', post)
    event = show(3)
    auto.research(event, '')
    assert post.call_count == 1 and auto.retryable_names(event) == event['artists']
    auto.continue_research(event)
    assert post.call_count == 1
    auto.continue_research(event, retry_failed=True)
    auto.continue_research(event, retry_failed=True)
    assert post.call_count == 2 and not auto.retryable_names(event)


def test_saved_pair_rejects_changed_row_during_original_upload(monkeypatch, database_mock, verified):
    from models import TimetableRowDraft
    db = database_mock
    draft = draft_for(verified[0])
    pid = production.persist_new_project(draft, [TimetableRowDraft(artist_name=NAME, duration=20)])
    rev, _ = pp.delivery_source(pid)

    def upload(stream, key):
        with db.SessionLocal() as session:
            row = session.query(db.TimetableRow).one()
            row.artist_name = '架空の別組'
            session.commit()
        return key

    monkeypatch.setattr(db, 'upload_image_to_supabase', upload)
    with pytest.raises(pp.SourceChanged):
        pp.save(pid, PAIR, expected_source=rev)
    with db.SessionLocal() as session:
        assert 'project_outputs/' not in session.get(db.TimetableProject, pid).flyer_json


def test_layout_hold_cannot_be_downgraded_to_single_manual_image(monkeypatch):
    from services import generation_service as gen, production_layout
    monkeypatch.setattr(pp, 'delivery_source', lambda _: ('revision', {}))

    def render(pid, variant, failures):
        if variant == 'tt':
            production_layout.require_valid({})
        return PAIR['grid']

    monkeypatch.setattr(gen, 'render_flyer_png_for_project', render)
    upload = Mock()
    monkeypatch.setattr(main, 'upload_generated_png', upload)
    messages, issues = main.render_flyer_set_for_project(1)
    assert not messages and '配置' in main.build_failure_notice(issues)
    upload.assert_not_called()
