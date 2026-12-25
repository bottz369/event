"""
TimetableRow の CRUD を担うリポジトリ。

このアプリの SSOT (Single Source of Truth) は
timetable_rows テーブル + ProjectDraft (DB 由来) と定める。
旧 projects_v4.data_json は移行期間中の読み込み専用フォールバックとしてのみ扱う。
"""
from __future__ import annotations

import json
from typing import List

from sqlalchemy.orm import Session

from database import TimetableRow, TimetableProject
from models import TimetableRowDraft
from utils.logger import get_logger

logger = get_logger(__name__)


def load_rows(db: Session, project_id: int, *, strict: bool = False) -> List[TimetableRowDraft]:
    """
    指定プロジェクトの行データをドラフトのリストとして返す。

    優先順位:
      1. timetable_rows テーブル(正)
      2. projects_v4.data_json (旧データのフォールバック・読み込みのみ)

    どちらも無ければ空リスト。strict=True の場合、取得障害を空の公演と区別する。
    """
    if project_id is None:
        return []

    try:
        rows = (
            db.query(TimetableRow)
            .filter(TimetableRow.project_id == project_id, TimetableRow.sort_order >= 0)
            .order_by(TimetableRow.sort_order)
            .all()
        )
    except Exception as e:
        if strict:
            raise
        logger.error(f"load_rows: timetable_rows query failed: {e}", exc_info=True)
        rows = []

    if rows:
        drafts = [_row_to_draft(r) for r in rows]
        proj = db.query(TimetableProject).filter(TimetableProject.id == project_id).first()
        try:
            settings = json.loads(proj.settings_json or "{}") if proj else {}
            flags = settings.get("comingsoon_rows", [])
            for entry in flags:
                index = entry.get("index")
                if isinstance(index, int) and 0 <= index < len(drafts):
                    row = drafts[index]
                    row.is_comingsoon = entry.get("artist") == row.artist_name and not row.is_special_row
        except (ValueError, TypeError, AttributeError):
            logger.warning("Invalid comingsoon metadata for project %s", project_id)
        return drafts

    # フォールバック: 旧 data_json から読み込む(読み込みのみ・保存しない)
    proj = db.query(TimetableProject).filter(TimetableProject.id == project_id).first()
    if proj and proj.data_json:
        try:
            data = json.loads(proj.data_json)
            if isinstance(data, list):
                logger.info(
                    f"load_rows: timetable_rows empty for project {project_id}, "
                    f"falling back to legacy data_json ({len(data)} items)"
                )
                return [TimetableRowDraft.from_dict(d) for d in data if isinstance(d, dict)]
        except Exception as e:
            if strict:
                raise
            logger.warning(f"load_rows: legacy data_json parse failed: {e}", exc_info=True)

    return []


def save_rows(db: Session, project_id: int, drafts: List[TimetableRowDraft], *, commit: bool = True) -> bool:
    """
    指定プロジェクトの行データを置き換える(全削除→挿入)。
    commit=False は呼び出し側が所有するトランザクションに追加する。
    """
    if project_id is None:
        logger.error("save_rows: project_id is None")
        return False


    try:
        db.query(TimetableRow).filter(TimetableRow.project_id == project_id).delete()
        new_rows = [_draft_to_row(project_id, idx, d) for idx, d in enumerate(drafts)]
        db.add_all(new_rows)
        if commit:
            db.commit()
        else:
            db.flush()
        logger.info(f"save_rows: project={project_id}, count={len(new_rows)}")
        return True
    except Exception as e:
        logger.error(f"save_rows failed: {e}", exc_info=True)
        if not commit:
            raise
        db.rollback()
        return False


def reconcile_rows(db, project_id, drafts):
    """Transactional bot edits without DELETE; negative positions retain retired rows."""
    existing = db.query(TimetableRow).filter(TimetableRow.project_id == project_id).order_by(TimetableRow.sort_order).all()
    pool = [r for r in existing if r.sort_order >= 0] + [r for r in existing if r.sort_order < 0]
    fields = ('artist_name','duration','is_post_goods','adjustment','goods_start_time','goods_duration',
              'place','add_goods_start_time','add_goods_duration','add_goods_place','is_hidden')
    for index, draft in enumerate(drafts):
        incoming = _draft_to_row(project_id, index, draft)
        if index >= len(pool):
            db.add(incoming)
        else:
            row = pool[index]
            row.sort_order = index
            for key in fields:setattr(row, key, getattr(incoming, key))
    for row in pool[len(drafts):]:
        row.sort_order = -row.id
    db.flush()


def copy_rows(db: Session, src_project_id: int, dest_project_id: int) -> bool:
    """src の行データを dest にコピーする(複製機能で使う)。"""
    drafts = load_rows(db, src_project_id)
    return save_rows(db, dest_project_id, drafts)


# ---------------------------------------------------------
# 変換
# ---------------------------------------------------------
def _row_to_draft(r: TimetableRow) -> TimetableRowDraft:
    return TimetableRowDraft(
        artist_name=r.artist_name or "",
        duration=int(r.duration or 0),
        adjustment=int(r.adjustment or 0),
        is_post_goods=bool(r.is_post_goods),
        is_hidden=bool(getattr(r, "is_hidden", False)),
        goods_start_time=r.goods_start_time or "",
        goods_duration=int(r.goods_duration if r.goods_duration is not None else 60),
        place=r.place or "",
        add_goods_start_time=r.add_goods_start_time or "",
        add_goods_duration=(int(r.add_goods_duration) if r.add_goods_duration is not None else None),
        add_goods_place=r.add_goods_place or "",
    )


def _draft_to_row(project_id: int, sort_order: int, d: TimetableRowDraft) -> TimetableRow:
    return TimetableRow(
        project_id=project_id,
        sort_order=sort_order,
        artist_name=d.artist_name,
        duration=int(d.duration or 0),
        is_post_goods=bool(d.is_post_goods),
        adjustment=int(d.adjustment or 0),
        goods_start_time=d.goods_start_time,
        goods_duration=int(d.goods_duration if d.goods_duration is not None else 60),
        place=d.place,
        add_goods_start_time=d.add_goods_start_time,
        add_goods_duration=d.add_goods_duration,
        add_goods_place=d.add_goods_place,
        is_hidden=bool(d.is_hidden),
    )


# ---------------------------------------------------------
# 段階B B-3: アーティスト出演プロジェクトの read 窓口
# ---------------------------------------------------------
def find_projects_by_artist_name(db: Session, name: str) -> List[tuple]:
    """artist_name にその名前の行を持つプロジェクトを (id, title, event_date) で返す。

    名前解決は既存(artist 検索)と同型:
      1. 完全一致
      2. 0 件なら空白を除いた文字列で ilike 部分一致にフォールバック

    ★1 クエリ(JOIN + DISTINCT)で返す。プロジェクトごとに rows を引く N+1 は作らない。
    read only(commit しない)。ORM は返さず素の tuple を返し、DTO 化は service で行う。
    """
    if not name:
        return []

    def _query(condition):
        return (
            db.query(
                TimetableProject.id,
                TimetableProject.title,
                TimetableProject.event_date,
            )
            .join(TimetableRow, TimetableRow.project_id == TimetableProject.id)
            .filter(condition)
            .distinct()
            .all()
        )

    rows = _query(TimetableRow.artist_name == name)
    if rows:
        return list(rows)

    clean = name.replace(" ", "").replace("\u3000", "")
    if not clean:
        return []
    return list(_query(TimetableRow.artist_name.ilike("%%%s%%" % clean)))


def add_new_project_rows(db: Session, project_id: int, drafts: List[TimetableRowDraft]) -> None:
    """Insert-only path for a newly staged project; never replace existing rows."""
    if db.query(TimetableRow).filter(TimetableRow.project_id == project_id).first() is not None:
        raise ValueError("rows already exist")
    db.add_all([_draft_to_row(project_id, index, row) for index, row in enumerate(drafts)])
    db.flush()
