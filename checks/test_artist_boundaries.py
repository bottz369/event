"""Authorization, repetitions, and actual decision persistence without network access."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import io
import json
from unittest.mock import Mock

import pytest

from checks.test_artist_pipeline import studio
from checks.image_fixture import preview_pair, sample_png
from checks.test_artist_automation import (
    database_mock, offline, hit, photo, NAME, URL, PHOTO, HTML,
)
from services import artist_automation as auto, artist_web as web
from services.artist_fetch import Batch


@pytest.mark.parametrize('kind', ['girls', 'mens'])
@pytest.mark.parametrize('same_inference', [False, True])
def test_explicit_duplicate_reload_retry(monkeypatch, studio, kind, same_inference):
    from bot import main, auto_production
    from services import intake_creation as intake, intake_draft_store as store
    db = studio.db
    day = '2025-01-11'
    old = intake.create_project_from_intake(dict(event_name='架空別件', event_date=day, artists=['架空組']))
    bucket = db.supabase.storage.from_.return_value
    drafts = {}
    bucket.upload.side_effect = lambda path, file, **kw: drafts.update({path:file})
    bucket.download.side_effect = drafts.get
    prompt = Mock()
    monkeypatch.setattr(main, 'reply_messages', prompt)
    monkeypatch.setattr(main, 'reply_text', Mock())
    push = Mock(return_value=True)
    monkeypatch.setattr(auto_production, '_push', push)
    config = main.BotConfig('offline', 'offline', frozenset(['owner']), frozenset())
    event = dict(event_name='架空再開', event_date=day, artists=[NAME],
                 event_type=kind if same_inference else None, _event_type_source='official',
                 **{auto.META:{}})
    first = store.save_draft(event)
    main._create_and_reply(first, 'offline', config, event_type=kind, owner='owner')
    choices = prompt.call_args.args[1][0]['quickReply']['items']
    data = next(c['action']['data'] for c in choices if c['action']['label'] == '別で新規作成')
    revised = data.split('draft=')[-1]
    assert first != revised
    for _ in range(2):
        stored = store.load_draft(revised)
        assert stored['event_type'] == kind and stored['_event_type_source'] == 'explicit'
        auto.research(stored, '')
        assert stored['event_type'] == kind
    main._create_and_reply(revised, 'offline', config, skip_duplicate_check=True, owner='owner')
    assert push.called
    with db.SessionLocal() as session:
        projects = session.query(db.TimetableProject).order_by(db.TimetableProject.id).all()
        assert len(projects) == 2 and projects[0].id == old
        assert json.loads(projects[1].flyer_json)['event_type'] == kind
        assert json.loads(projects[1].settings_json)['_event_type_source'] == 'explicit'
    assert any(k.startswith('put:generated/') for k in studio.calls)



@pytest.mark.parametrize('color', ['red', 'white', 'black', 'corrupt'])
def test_bad_pair_never_staged_or_delivered(monkeypatch, database_mock, color):
    from bot import main, production_chat, auto_production
    from models import ProjectDraft
    from services import project_previews
    put = Mock()
    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', put)
    pair = preview_pair()
    pair['tt'] = sample_png(color) if color != 'corrupt' else b'incomplete'
    draft = ProjectDraft(title='2025年架空公演')
    assert main.upload_generated_png(pair['tt'], 1, 'tt') is None
    state = production_chat._new()
    state.update(current=dict(draft=draft, rows=[]), images=pair, render_ready=True)
    assert not production_chat._images_current(state)
    with pytest.raises(ValueError):
        production_chat._save(state, 'owner', None)
    package = dict(draft=draft, images=pair)
    session = auto_production.Session(stage='preview', package=package)
    assert all(m['type'] != 'image' for m in auto_production._preview_messages(session))
    with pytest.raises(ValueError):
        auto_production._save(session)
    with pytest.raises((ValueError, OSError)):
        project_previews.prepare(pair)
    put.assert_not_called()


def test_retry_is_local_to_transient_get_and_phase(monkeypatch):
    fetch = Mock(side_effect=[TimeoutError(), HTML.encode(), ValueError(), HTML.encode()])
    monkeypatch.setattr(web, 'fetch', fetch)
    batch = Batch()
    with ThreadPoolExecutor(max_workers=8) as pool:
        pages = list(pool.map(batch.page, [URL]*12))
    assert pages[0].identifies(NAME) and all(p is pages[0] for p in pages)
    assert batch.counts['page'] == 2 and batch.counts['retry'] == 1
    assert Batch().page(URL) is None
    assert fetch.call_count == 3
    assert Batch().page(URL) is not None and fetch.call_count == 4


def test_content_addressed_upload_is_idempotent(monkeypatch, database_mock):
    data = photo()
    fetch = Mock(return_value=data)
    put = Mock(side_effect=lambda f,path:path)
    monkeypatch.setattr(web, 'fetch', fetch)
    monkeypatch.setattr(database_mock, 'upload_image_to_supabase', put)
    phase = Batch()
    with ThreadPoolExecutor(max_workers=4) as pool:
        paths = list(pool.map(lambda u: phase.path(u, stage=True),
                              [PHOTO, PHOTO, PHOTO+'?v=2', PHOTO]))
    assert len(set(paths)) == 1 and fetch.call_count == 2 and put.call_count == 1
    assert Batch().path(PHOTO) == paths[0]
    assert fetch.call_count == 3 and put.call_count == 1


def test_changed_identifier_on_same_url_cannot_reuse_current_evidence(monkeypatch, database_mock):
    def page(uid):
        profile = json.dumps({'@type':'MusicGroup', 'name':NAME, '@id':uid})
        return (HTML + f'<script type="application/ld+json">{profile}</script>').encode()
    monkeypatch.setattr(web, 'fetch', lambda u,image=False: photo() if image else page('#id1'))
    record = auto._check(hit(), True)
    assert record.get('photo')
    monkeypatch.setattr(web, 'fetch', lambda u,image=False: photo() if image else page('#id2'))
    checked = auto.recheck(NAME, record)
    assert not checked.get('photo') and not checked.get('category')


def test_immutable_store_never_upserts(monkeypatch, offline):
    import database
    store = Mock()
    monkeypatch.setattr(database, 'supabase', store)
    bucket = store.storage.from_.return_value
    raw = b'2025 synthetic'
    path = 'artist_research/' + sha256(raw).hexdigest() + '.jpg'
    bucket.upload.side_effect = RuntimeError('object exists')
    bucket.download.return_value = raw
    assert database.upload_image_to_supabase(io.BytesIO(raw), path) == path
    assert bucket.upload.call_args.kwargs['file_options']['upsert'] == 'false'
    bucket.download.return_value = b'not the reviewed file'
    assert database.upload_image_to_supabase(io.BytesIO(raw), path) is None
    assert database.upload_image_to_supabase(io.BytesIO(b'other'), path) is None
    assert bucket.upload.call_count == 2


def test_alias_does_not_create_a_second_catalogue_entry(monkeypatch, database_mock):
    from checks.test_artist_evidence import NAME as primary, evidence, page_html, mock_sources
    alias = 'KAKU☆STAR'
    mock_sources(monkeypatch, evidence(alias, primary), page_html()+f'<p>{primary}の英語表記：{alias}</p>')
    with database_mock.SessionLocal() as session:
        session.add(database_mock.Artist(name=primary, image_filename='original.jpg'))
        session.commit()
    event = dict(artists=[alias], event_name='2025年架空公演', event_date='2025-01-11')
    auto.research(event, '')
    settings = event['_research_settings'] = {}
    auto.prepare(event, [alias], settings)
    assert alias in settings['artist_photos']
    from services import intake_creation
    assert intake_creation.create_project_from_intake(event)
    assert '確認保留　1組' in auto.finish(settings, [alias])
    with database_mock.SessionLocal() as session:
        assert session.query(database_mock.Artist).one().image_filename == 'original.jpg'


def test_hold_drops_previous_automatic_only(studio):
    event = dict(artists=[NAME], event_name='2025年架空公演', event_date='2025-01-11')
    auto.research(event, '')
    settings = {}
    auto.prepare(event, [NAME], settings)
    assert NAME in settings['artist_photos']
    event['_held'] = [NAME]
    auto.prepare(event, [NAME], settings)
    assert not settings['artist_photos'] and settings[auto.META][NAME]['pending']
    settings['artist_photos'][NAME] = 'manual.jpg'
    auto.prepare(event, [NAME], settings)
    assert settings['artist_photos'][NAME] == 'manual.jpg'


def test_time_normalization_never_renames_artists():
    from services.production_service import match_names
    assert not match_names(['架空1:23'], ['架空01:23'])


def test_replayed_chat_cannot_swap_one_original(studio):
    from models import ProjectDraft
    from services import project_previews
    from services.image_quality import current_pair
    pair = preview_pair()
    draft = ProjectDraft(title='2025年架空公演')
    draft.flyer_settings[project_previews.KEY] = project_previews.snapshot(pair, draft.settings)
    assert current_pair(draft, pair)
    assert not current_pair(draft, dict(pair, tt=sample_png('orange')))
