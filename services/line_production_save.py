"""Idempotent native production commits; INSERT/UPDATE only, no schema changes."""
from copy import deepcopy
import hashlib
import json


def persist(draft, rows, images, expected_revision, token):
    from database import SessionLocal, TimetableProject
    from repositories import project_repo, timetable_repo
    from services.production_update import fingerprint, ProjectChanged
    from services.project_previews import prepare_for_settings, KEY, require_current
    from sqlalchemy import text
    if not token or len(token) != 32:
        raise ValueError('保存要求の識別子が不正です。')
    payload = prepare_for_settings(images, draft.settings, draft.flyer_settings.get(KEY))
    db = SessionLocal()
    try:
        # Serializes a repeated save after a network timeout/redeployment, across processes.
        if db.bind.dialect.name == 'postgresql':
            lock_id = int.from_bytes(hashlib.sha256(token.encode()).digest()[:8], 'big', signed=True)
            db.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': lock_id})
        candidates = db.query(TimetableProject).filter(TimetableProject.settings_json.contains(token)).all()
        for candidate in candidates:
            settings=json.loads(candidate.settings_json or '{}')
            if token in (settings.get('line_save_token'),settings.get('line_creation_token')):
                db.rollback()
                return candidate.id
        copy = deepcopy(draft)
        copy.settings['line_save_token'] = token
        copy.flyer_settings[KEY] = payload
        if copy.id is None:
            copy.settings['line_creation_token']=token
            project = project_repo.stage_new_draft(db, copy)
            timetable_repo.add_new_project_rows(db, project.id, rows)
        else:
            project = db.query(TimetableProject).filter(TimetableProject.id == copy.id).with_for_update().first()
            if project is None or fingerprint(project, timetable_repo.load_rows(db, copy.id)) != expected_revision:
                raise ProjectChanged('別の場所でこの案件が変更されています。保存せず停止しました。「案件 #番号」で読み直してください。')
            creation_token=json.loads(project.settings_json or '{}').get('line_creation_token')
            if creation_token:copy.settings['line_creation_token']=creation_token
            project_repo.apply_draft(project, copy, rows=rows)
            timetable_repo.reconcile_rows(db, copy.id, rows)
            # apply_draft preserves the last preview on editor saves. Only this
            # reviewed, freshly uploaded pair may replace it in this transaction.
            flyer = json.loads(project.flyer_json)
            flyer[KEY] = payload
            project.flyer_json = json.dumps(flyer, ensure_ascii=False)
        require_current(payload, draft.settings, db=db)
        db.commit()
        return project.id
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
