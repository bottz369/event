"""Only the guarded 2025 writer database. See checks/setup_offline_postgres.py.

For the project cases the disposable writer also needs SELECT, INSERT, UPDATE
on timetable_rows and UPDATE on projects_v4 in its isolated database.
"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from sqlalchemy.orm import sessionmaker

from checks.test_artist_automation import offline
from checks.test_artist_pg_concurrency import _projects, _race, pg
from checks.test_concurrent_qa3 import ConcurrentCases, _matches, _new_name
from services import artist_automation as auto


class TestPostgreSQL(ConcurrentCases):
    @pytest.fixture
    def store(self, pg):
        return pg

    def test_after_lock_wait_reads_winner_even_with_repeatable_read_default(self, pg, monkeypatch):
        db, engine = pg
        name = _new_name()
        args = _projects(monkeypatch, db, [name, name])
        stricter = engine.execution_options(isolation_level='REPEATABLE READ')
        monkeypatch.setattr(db, 'SessionLocal', sessionmaker(bind=stricter))
        results = _race(engine, args)  # both distinct backends observed waiting in pg_locks
        assert sorted(results) == sorted(['新規登録', '既存画像を維持'])
        assert _matches(db, [name]) == [(name, args[results.index('新規登録')][1], False)]

    def test_noncooperating_editor_wins_after_catalogue_read(self, pg, monkeypatch):
        from repositories import artist_repo
        db, _ = pg
        name = _new_name()
        job, _ = _projects(monkeypatch, db, [name, name])
        with db.SessionLocal.begin() as session:
            session.add(db.Artist(name=name))
        read, resume = Event(), Event()
        original = artist_repo.list_artists

        def pause(*args, **kwargs):
            rows = original(*args, **kwargs)
            read.set()
            assert resume.wait(10)
            return rows

        monkeypatch.setattr(artist_repo, 'list_artists', pause)
        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(auto.register, *job)
            try:
                assert read.wait(10)
                with db.SessionLocal.begin() as editor:
                    artist = editor.query(db.Artist).filter_by(name=name).one()
                    artist.image_filename = 'manual.jpg'
            finally:
                resume.set()
            assert worker.result(timeout=10) == '既存画像を維持'
        assert _matches(db, [name]) == [(name, 'manual.jpg', False)]
