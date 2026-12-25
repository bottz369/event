"""Offline 2025 writer races. The same cases run against the opt-in PG fixture."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date
from functools import partial
import json
from threading import Barrier, local
from unittest.mock import Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from checks.image_fixture import preview_pair, sample_png
from checks.test_artist_automation import database_mock, offline, photo
from checks.test_artist_evidence import evidence, page_html
from checks.test_artist_pg_concurrency import _projects
from models.project import ProjectDraft
from models.timetable import TimetableRowDraft
from services import artist_automation as auto, artist_web as web, line_production_save as save
from services import production_update
from services.production_normalization import key


def _race(engine, *actions):
    """Rendezvous on distinct DB connections at their first serialization statement."""
    gate = Barrier(2, timeout=10)
    seen = local()
    entrants = []

    def before(conn, cursor, sql, params, context, many):
        if getattr(seen, 'ready', False):
            return
        seen.ready = True
        entrants.append((id(cursor.connection), sql))
        gate.wait()

    sa.event.listen(engine, 'before_cursor_execute', before)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(action) for action in actions]
            results = [job.result(timeout=20) for job in jobs]
    finally:
        sa.event.remove(engine, 'before_cursor_execute', before)
    assert len({connection for connection, _ in entrants}) == 2
    for _, statement in entrants:
        if engine.dialect.name == 'sqlite':
            assert statement.upper() == 'BEGIN IMMEDIATE' or (
                statement.startswith('UPDATE ') and 'WHERE 0 = 1' in statement)
        else:
            assert 'pg_advisory_xact_lock' in statement
    return results


def _new_name():
    return '架空検証組' + uuid4().hex[:12] + 'A'


def _matches(db, names):
    keys = {key(name) for name in names}
    with db.SessionLocal() as session:
        return [(row.name, row.image_filename, row.is_deleted)
                for row in session.query(db.Artist) if key(row.name) in keys]


def _official_alias(monkeypatch, db, primary, alias, *, ascii_json=False):
    declaration = json.dumps(dict(name=primary, alternateName=alias, **{'@type': 'MusicGroup'}))
    html = page_html(primary) + f'<script type="application/ld+json">{declaration}</script>'
    raw = photo()
    monkeypatch.setattr(web, 'fetch', lambda url, image=False: raw if image else html.encode())
    args = []
    with db.SessionLocal.begin() as session:
        for name in (primary, alias):
            record = auto._check(evidence(name, primary), need_photo=True)
            assert set(record['identity_aliases']) == {key(primary), key(alias)}
            event = {'artists': [name], '_missing': [name], auto.META: {name: record}}
            settings = {}
            auto.prepare(event, [name], settings)
            session.add(db.TimetableProject(title='架空別表記公演', event_date='2025-01-11',
                                            settings_json=json.dumps(settings, ensure_ascii=ascii_json)))
            args.append((name, settings['artist_photos'][name], settings[auto.META][name]))
    return args


def _show(monkeypatch, db):
    objects = {}
    prefix = 'https://storage.invalid/'

    def upload(stream, path):
        objects[path] = stream.getvalue()
        return path

    def fetch(url, **kwargs):
        return Mock(status_code=200, content=objects[url.removeprefix(prefix)])

    monkeypatch.setattr(db, 'upload_image_to_supabase', upload)
    monkeypatch.setattr(db, 'get_image_url', lambda path: prefix + path)
    monkeypatch.setattr('requests.get', fetch)
    draft = ProjectDraft(title='架空同時保存' + uuid4().hex, event_date=date(2025, 1, 11))
    return draft, [TimetableRowDraft(artist_name=_new_name())], preview_pair(), None, uuid4().hex


class ConcurrentCases:
    @pytest.mark.parametrize('case', [
        'exact', 'normalized', 'alias', 'empty-same', 'empty-different', 'empty-string',
        'deleted', 'manual', 'ambiguous-history',
    ])
    def test_registration(self, store, monkeypatch, case):
        db, engine = store
        name = _new_name()
        names = [name, name]
        if case == 'normalized':
            names[1] = name[:-1] + '　ａ'
            assert key(name) == key(names[1]) and name != names[1]
        if case == 'alias':
            names[1] = 'ＫＡＫＵ☆' + uuid4().hex[:8]
            args = _official_alias(monkeypatch, db, *names)
        else:
            args = _projects(monkeypatch, db, names)
        if case == 'empty-same':
            args[1] = args[0]
        if case.startswith('empty-') or case in ('deleted', 'manual', 'ambiguous-history'):
            with db.SessionLocal.begin() as session:
                image = {'manual': 'manual.jpg', 'empty-string': ''}.get(case)
                session.add(db.Artist(name=name, is_deleted=case == 'deleted', image_filename=image))
                if case == 'ambiguous-history':
                    session.add(db.Artist(name=name[:-1] + 'Ａ', is_deleted=True))
        before = _matches(db, names)
        results = _race(engine, *(partial(auto.register, *job) for job in args))
        conflict = '表記・登録履歴を確認'
        keep = '既存画像を維持'
        if case in ('deleted', 'manual', 'ambiguous-history'):
            assert results == [keep if case == 'manual' else conflict] * 2
            assert sorted(_matches(db, names)) == sorted(before)
            return
        success = '写真追加' if case.startswith('empty-') else '新規登録'
        other = conflict if case in ('alias', 'normalized') else keep
        assert sorted(results) == sorted([success, other])
        winner = results.index(success)
        assert auto.register(*args[1 - winner]) == other
        assert _matches(db, names) == [(names[winner], args[winner][1], False)]

    @pytest.mark.parametrize("ascii_json", [False, True])
    def test_alias_winner_vetoes_a_later_primary_only_profile(self, store, monkeypatch, ascii_json):
        db, _ = store
        primary = _new_name()
        alias = 'KAKU☆' + uuid4().hex[:8]
        _, alias_job = _official_alias(monkeypatch, db, primary, alias, ascii_json=ascii_json)
        assert auto.register(*alias_job) == '新規登録'
        # Model the observable order after a lock wait. The second official
        # page identifies the same primary, without repeating the alias.
        narrower, _ = _projects(monkeypatch, db, [primary, primary])
        assert narrower[2]['identity_aliases'] == [key(primary)]
        assert auto.register(*narrower) == '表記・登録履歴を確認'
        assert _matches(db, [primary, alias]) == [(alias, alias_job[1], False)]

    def test_same_date_distinct_requests_are_not_merged(self, store, monkeypatch):
        db, engine = store
        first = _show(monkeypatch, db)
        second = deepcopy(first[0])
        second.title += '別公演'
        args = (second, *first[1:4], uuid4().hex)
        ids = _race(engine, partial(save.persist, *first), partial(save.persist, *args))
        assert ids[0] != ids[1]
        with db.SessionLocal() as session:
            projects = [session.get(db.TimetableProject, pid) for pid in ids]
            assert [p.title for p in projects] == [first[0].title, second.title]
            assert [p.event_date for p in projects] == ['2025-01-11'] * 2

    def test_photo_update_interrupted_before_commit(self, store, monkeypatch):
        db, engine = store
        name = _new_name()
        first, second = _projects(monkeypatch, db, [name, name])
        with db.SessionLocal.begin() as session:
            session.add(db.Artist(name=name))

        def interrupt(conn, cursor, sql, params, context, many):
            if sql.startswith('UPDATE artists SET image_filename'):
                raise RuntimeError('interrupted after photo update')

        sa.event.listen(engine, 'after_cursor_execute', interrupt)
        try:
            with pytest.raises(RuntimeError, match='interrupted after photo update'):
                auto.register(*first)
        finally:
            sa.event.remove(engine, 'after_cursor_execute', interrupt)
        assert _matches(db, [name]) == [(name, None, False)]
        assert auto.register(*second) == '写真追加'
        assert auto.register(*first) == '既存画像を維持'
        assert _matches(db, [name]) == [(name, second[1], False)]

    def test_raw_spellings_and_primary_are_normalized_before_lookup(self, store):
        db, _ = store
        name = _new_name()
        alias = '架空別名' + uuid4().hex[:12] + 'B'
        with db.SessionLocal.begin() as session:
            session.add(db.Artist(name=alias))
        for field in ('identity_name', 'identity_aliases'):
            variant = alias[:-1] + ' ｂ'
            record = {field: [variant] if field.endswith('aliases') else variant}
            assert auto._record(name, 'unused.jpg', record) == '表記・登録履歴を確認'
        assert _matches(db, (name, alias)) == [(alias, None, False)]

    def test_rolled_back_insert_can_retry_once(self, store, monkeypatch):
        db, _ = store
        from repositories import artist_repo
        name = _new_name()
        job, other = _projects(monkeypatch, db, [name, name])
        create = artist_repo.create_artist

        def fail_after_flush(*args, **kwargs):
            create(*args, **kwargs)
            raise RuntimeError('interrupted after insert')

        with monkeypatch.context() as patch:
            patch.setattr(artist_repo, 'create_artist', fail_after_flush)
            with pytest.raises(RuntimeError, match='interrupted after insert'):
                auto.register(*job)
        assert _matches(db, [name]) == []
        assert auto.register(*job) == '新規登録'
        assert auto.register(*other) == '既存画像を維持'
        assert _matches(db, [name]) == [(name, job[1], False)]

    def test_same_show_save_and_retry(self, store, monkeypatch):
        db, engine = store
        args = _show(monkeypatch, db)
        persist = partial(save.persist, *args)
        first, second = _race(engine, persist, persist)
        assert first == second == persist()
        with db.SessionLocal() as session:
            project = session.query(db.TimetableProject).filter_by(title=args[0].title).one()
            assert project.id == first
            assert json.loads(project.settings_json)['line_creation_token'] == args[-1]
            assert [row.artist_name for row in project.rows] == [args[1][0].artist_name]

    def test_concurrent_edits_require_current_revision(self, store, monkeypatch):
        db, engine = store
        args = _show(monkeypatch, db)
        pid = save.persist(*args)
        target = production_update.load_target(pid)

        from services import project_previews as previews
        images = [dict(grid=sample_png(c), tt=sample_png(t))
                  for c, t in [('orange', 'green'), ('pink', 'purple')]]

        def edit(index):
            draft = deepcopy(target['draft'])
            draft.subtitle = f'架空変更{index}'
            rows = deepcopy(target['rows'])
            rows[0].duration = 30 + index
            # Neither editor can re-publish the previous generation. Race the
            # two fresh, distinct mock renders against the same DB revision.
            with pytest.raises(previews.OutputStorageError, match='再生成'):
                save.persist(draft, rows, args[2], target['revision'], uuid4().hex)
            draft.flyer_settings[previews.KEY] = previews.snapshot(
                images[index], draft.settings, draft=draft, rows=rows)
            try:
                assert save.persist(draft, rows, images[index], target['revision'], uuid4().hex) == pid
                return index
            except production_update.ProjectChanged:
                return None

        results = _race(engine, partial(edit, 0), partial(edit, 1))
        assert results.count(None) == 1
        winner = next(index for index in results if index is not None)
        current = production_update.load_target(pid)
        assert current['draft'].subtitle == f'架空変更{winner}'
        assert current['rows'][0].duration == 30 + winner
        assert current['draft'].flyer_settings[previews.KEY]['png_sha256'] == (
            previews.snapshot(images[winner])['png_sha256'])
        assert save.persist(*args) == pid
        assert production_update.load_target(pid)['revision'] == current['revision']

    def test_rolled_back_show_reuses_token(self, store, monkeypatch):
        db, _ = store
        from repositories import timetable_repo
        args = _show(monkeypatch, db)
        stage = timetable_repo.add_new_project_rows

        def interrupt(*params):
            stage(*params)
            raise RuntimeError('interrupted after timetable')

        with monkeypatch.context() as patch:
            patch.setattr(timetable_repo, 'add_new_project_rows', interrupt)
            with pytest.raises(RuntimeError, match='interrupted after timetable'):
                save.persist(*args)
        with db.SessionLocal() as session:
            assert session.query(db.TimetableProject).filter_by(title=args[0].title).count() == 0
            assert session.query(db.TimetableRow).filter_by(artist_name=args[1][0].artist_name).count() == 0
        pid = save.persist(*args)
        assert save.persist(*args) == pid
        with db.SessionLocal() as session:
            assert session.query(db.TimetableRow).filter_by(artist_name=args[1][0].artist_name).one().project_id == pid


class TestSQLite(ConcurrentCases):
    @pytest.fixture
    def store(self, database_mock, monkeypatch, tmp_path):
        db = database_mock
        engine = sa.create_engine('sqlite:///' + str(tmp_path / 'artists.db'))
        try:
            db.Base.metadata.create_all(engine)
            monkeypatch.setattr(db, 'SessionLocal', sessionmaker(bind=engine))
            yield db, engine
        finally:
            engine.dispose()

    def test_wal_with_driver_transaction(self, store, monkeypatch):
        db, engine = store
        with engine.connect() as conn:
            assert conn.exec_driver_sql('PRAGMA journal_mode=WAL').scalar() == 'wal'

        @sa.event.listens_for(engine, 'begin')
        def deferred(conn):
            driver = conn.connection.driver_connection
            driver.execute('BEGIN')
            assert driver.in_transaction

        name = _new_name()
        args = _projects(monkeypatch, db, [name, name])
        # Listen after the explicit BEGIN hook. Both deferred transactions need
        # a writer reservation before they look for a matching name.
        results = _race(engine, *(partial(auto.register, *job) for job in args))
        assert sorted(results) == sorted(['新規登録', '既存画像を維持'])
        assert len(_matches(db, [name])) == 1

    def test_ignored_update_never_claims_success(self, store, monkeypatch):
        db, engine = store
        name = _new_name()
        job, _ = _projects(monkeypatch, db, [name, name])
        with db.SessionLocal.begin() as session:
            session.add(db.Artist(name=name))
        with engine.begin() as conn:
            conn.exec_driver_sql('''CREATE TRIGGER veto_photo BEFORE UPDATE OF image_filename ON artists
                                     BEGIN SELECT RAISE(IGNORE); END''')
        assert auto.register(*job) == '表記・登録履歴を確認'
        assert _matches(db, [name]) == [(name, None, False)]
