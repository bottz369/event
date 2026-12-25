"""Real multi-backend PostgreSQL only. Opt in with setup_offline_postgres.py."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
import sys
import time
from unittest.mock import Mock
from uuid import uuid4

from PIL import Image
import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from checks.setup_offline_postgres import writer_engine
from checks.test_artist_automation import offline
from checks.test_artist_evidence import evidence, page_html
from services import artist_automation as auto, artist_web as web
from services.production_normalization import key


@pytest.fixture
def pg(monkeypatch, offline):
    directory = os.getenv("EVENT_APP_TEST_PG")
    if not directory:
        pytest.skip("Run checks/setup_offline_postgres.py and export EVENT_APP_TEST_PG")
    engine = writer_engine(directory)
    try:
        import supabase
        monkeypatch.setitem(sys.modules, "streamlit", None)
        monkeypatch.setenv("SUPABASE_DB_URL", "postgresql://127.0.0.1:1/unused")
        monkeypatch.setenv("SUPABASE_URL", "http://127.0.0.1:1")
        monkeypatch.setenv("SUPABASE_KEY", "offline")
        monkeypatch.setattr(supabase, "create_client", Mock())
        import database

        monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
        monkeypatch.setattr(database, "upload_image_to_supabase", lambda file, path: path)
        yield database, engine
    finally:
        engine.dispose()


def _projects(monkeypatch, db, names):
    """Save two 2025 shows with independently validated, different photos."""
    assets = {}
    monkeypatch.setattr(web, "fetch", lambda url, image=False: assets[url])
    ids = []
    with db.SessionLocal() as session:
        for i, name in enumerate(names):
            host = f"https://fixture{i}.invalid"
            source, photo = host + "/press", host + "/group.jpg"
            assets[source] = page_html(name).encode()
            buf = io.BytesIO()
            Image.new("RGB", (900, 500), ("green", "blue")[i]).save(buf, "PNG")
            assets[photo] = buf.getvalue()
            row = dict(evidence(name), source=source, photo_page=source, photo_url=photo)
            event = dict(artists=[name], _missing=[name])
            event[auto.META] = {name: auto._check(row, need_photo=True)}
            settings = {}
            auto.prepare(event, [name], settings)
            project = db.TimetableProject(
                title="架空並行登録公演", event_date=f"2025-01-{11+i}",
                grid_order_json=json.dumps({"order": [name]}),
                settings_json=json.dumps(settings),
            )
            session.add(project)
            session.flush()
            ids.append(project.id)
        session.commit()
    with db.SessionLocal() as session:
        args = []
        for pid, name in zip(ids, names):
            settings = json.loads(session.get(db.TimetableProject, pid).settings_json)
            path = settings["artist_photos"][name]
            args.append((name, path, settings[auto.META][name]))
        assert args[0][1] != args[1][1]
        return args


def _race(engine, args):
    # Queue both registrations on the actual name lock. A start barrier alone
    # could pass even if one worker committed before the other opened a session.
    waiting = text("""
        SELECT count(DISTINCT w.pid)
        FROM pg_locks held JOIN pg_locks w USING (locktype, database, classid, objid, objsubid)
        WHERE held.pid = pg_backend_pid() AND held.locktype = 'advisory'
          AND held.granted AND NOT w.granted
    """)
    with ThreadPoolExecutor(max_workers=2) as pool:
        with engine.begin() as blocker:
            blocker.execute(text("SELECT pg_advisory_xact_lock(hashtext(:name))"),
                            {"name": "line-artist:" + key(args[0][0])})
            jobs = [pool.submit(auto.register, *a) for a in args]
            deadline = time.monotonic() + 10
            while blocker.scalar(waiting) != 2:
                for job in jobs:
                    if job.done():
                        pytest.fail(f"registration bypassed the shared lock: {job.result()}")
                if time.monotonic() >= deadline:
                    pytest.fail("two distinct PostgreSQL backends never waited on the name lock")
                time.sleep(0.02)
        return [job.result(timeout=10) for job in jobs]


@pytest.mark.parametrize("case", ["new", "empty-photo", "normalized-name"])
def test_concurrent_artist_registration(pg, monkeypatch, case):
    db, engine = pg
    name = "架空組" + uuid4().hex[:12] + "A"
    names = [name, name[:-1] + "Ａ" if case == "normalized-name" else name]
    assert key(names[0]) == key(names[1])
    if case == "empty-photo":
        with db.SessionLocal() as session:
            session.add(db.Artist(name=name))
            session.commit()
    args = _projects(monkeypatch, db, names)
    results = _race(engine, args)
    won = "写真追加" if case == "empty-photo" else "新規登録"
    lost = "表記・登録履歴を確認" if case == "normalized-name" else "既存画像を維持"
    assert sorted(results) == sorted([won, lost])
    winner = results.index(won)
    assert auto.register(*args[1 - winner]) == lost
    with db.SessionLocal() as session:
        matches = [a for a in session.query(db.Artist) if key(a.name) == key(name)]
        assert [(a.name, a.image_filename, a.is_deleted) for a in matches] == [
            (names[winner], args[winner][1], False)
        ]
