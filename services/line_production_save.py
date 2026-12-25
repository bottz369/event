"""Idempotent native production commits; INSERT/UPDATE only, no schema changes."""
from copy import deepcopy
import hashlib
import json


def begin_write(db, model):
    """Start a fresh writer session before the first catalogue or token lookup."""
    dialect = db.get_bind().dialect.name
    if dialect == 'sqlite':
        # FOR UPDATE has no effect on SQLite. Reserve the file writer before
        # reading, including when the driver has already opened a deferred txn.
        connection = db.connection()
        if connection.connection.driver_connection.in_transaction:
            from sqlalchemy import false, update
            connection.execute(update(model).where(false()).values(id=model.id))
        else:
            connection.exec_driver_sql('BEGIN IMMEDIATE')
    elif dialect == 'postgresql':
        # The SELECT after an advisory-lock wait must see the winner's commit.
        # A repeatable-read snapshot taken by the lock SELECT would be stale.
        db.connection(execution_options={'isolation_level': 'READ COMMITTED'})
    return dialect


def persist(draft, rows, images, expected_revision, token):
    from database import SessionLocal, TimetableProject
    from repositories import project_repo, timetable_repo
    from services.production_update import fingerprint, ProjectChanged
    from services.project_previews import bind_project, prepare_reviewed, KEY, require_current
    from sqlalchemy import text
    if not token or len(token) != 32:
        raise ValueError('保存要求の識別子が不正です。')
    draft, rows, payload = prepare_reviewed(draft, rows, images)
    db = SessionLocal()
    try:
        # Serializes a repeated save after a network timeout/redeployment, across processes.
        if begin_write(db, TimetableProject) == 'postgresql':
            lock_id = int.from_bytes(hashlib.sha256(token.encode()).digest()[:8], 'big', signed=True)
            db.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': lock_id})
        candidates = db.query(TimetableProject).filter(TimetableProject.settings_json.contains(token)).all()
        for candidate in candidates:
            settings=json.loads(candidate.settings_json or '{}')
            if token in (settings.get('line_save_token'),settings.get('line_creation_token')):
                return candidate.id
        copy = deepcopy(draft)
        copy.settings['line_save_token'] = token
        copy.flyer_settings[KEY] = payload
        if copy.id is None:
            copy.settings['line_creation_token']=token
            project = project_repo.stage_new_draft(db, copy)
            timetable_repo.add_new_project_rows(db, project.id, rows)
        else:
            # The token search may have populated the identity map before a
            # concurrent editor committed. Compare the locked version.
            project = (
                db.query(TimetableProject)
                .filter(TimetableProject.id == copy.id)
                .populate_existing()
                .with_for_update()
                .first()
            )
            if project is None or fingerprint(project, timetable_repo.load_rows(db, copy.id)) != expected_revision:
                raise ProjectChanged('別の場所でこの案件が変更されています。保存せず停止しました。「案件 #番号」で読み直してください。')
            from services.project_previews import require_saved_generation
            require_saved_generation(project, draft)
            creation_token=json.loads(project.settings_json or '{}').get('line_creation_token')
            if creation_token:copy.settings['line_creation_token']=creation_token
            project_repo.apply_draft(project, copy, rows=rows)
            timetable_repo.reconcile_rows(db, copy.id, rows)
        # Only the reviewed pair for this ID may replace the last preview.
        flyer = json.loads(project.flyer_json)
        flyer[KEY] = bind_project(payload, db, project)
        project.flyer_json = json.dumps(flyer, ensure_ascii=False)
        require_current(payload, draft.settings, db=db)
        project_id = project.id
        db.commit()
        return project_id
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
