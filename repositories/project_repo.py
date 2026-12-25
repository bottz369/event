"""
TimetableProject の CRUD を担うリポジトリ。

DB スキーマには触らない方針なので、既存の TimetableProject ORM をそのまま使う。
"""
from __future__ import annotations

import datetime
import json
from typing import List, Optional

from sqlalchemy.orm import Session

from database import TimetableProject
from models import (
    FreeTextDraft,
    ProjectDraft,
    ProjectView,
    TicketDraft,
    TimetableRowDraft,
)
from utils.logger import get_logger

logger = get_logger(__name__)


# ---------------------------------------------------------
# JSON ヘルパー
# ---------------------------------------------------------
def _parse_json(raw, default):
    """安全な JSON パース。失敗したら warning を出して default を返す。"""
    if raw is None:
        return default
    if isinstance(raw, (list, dict)):
        return raw
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except Exception as e:
            logger.warning(f"JSON parse failed: {e}", exc_info=True)
            return default
    return default


def _parse_date(v) -> Optional[datetime.date]:
    if v is None or v == "":
        return None
    if isinstance(v, datetime.date) and not isinstance(v, datetime.datetime):
        return v
    if isinstance(v, datetime.datetime):
        return v.date()
    try:
        return datetime.datetime.strptime(str(v), "%Y-%m-%d").date()
    except Exception:
        logger.warning(f"Cannot parse event_date: {v!r}")
        return None


def _format_time_str(t_val, default: str = "10:00") -> str:
    if t_val is None or t_val == "":
        return default
    if isinstance(t_val, str):
        return t_val[:5] if len(t_val) >= 5 else t_val
    if isinstance(t_val, (datetime.time, datetime.datetime)):
        return t_val.strftime("%H:%M")
    return default


# ---------------------------------------------------------
# クエリ系
# ---------------------------------------------------------
def list_projects(db: Session) -> List[TimetableProject]:
    """全プロジェクトを日付降順で返す。"""
    projects = db.query(TimetableProject).all()
    projects.sort(key=lambda x: x.event_date or "0000-00-00", reverse=True)
    return projects


def get_project(db: Session, project_id: int) -> Optional[TimetableProject]:
    """ID 指定で 1 件取得。"""
    if project_id is None:
        return None
    return db.query(TimetableProject).filter(TimetableProject.id == project_id).first()


# ---------------------------------------------------------
# ORM -> View 変換(読み取り専用・生値ミラー)
# ---------------------------------------------------------
def to_flyer_view(proj: TimetableProject) -> ProjectView:
    """
    ORM から ProjectView(読み取り専用・生値ミラー)を生成する。

    JSON カラムは展開せず raw 文字列のまま写す。値の正規化・型変換は
    一切行わない(None もそのまま)。消費側 view の既存挙動を byte 単位で
    保つための素通し変換。
    """
    return ProjectView(
        id=proj.id,
        title=proj.title,
        subtitle=proj.subtitle,
        event_date=proj.event_date,
        venue_name=proj.venue_name,
        venue_url=proj.venue_url,
        open_time=proj.open_time,
        start_time=proj.start_time,
        tickets_json=proj.tickets_json,
        ticket_notes_json=proj.ticket_notes_json,
        free_text_json=proj.free_text_json,
        flyer_json=proj.flyer_json,
        grid_order_json=proj.grid_order_json,
    )


def get_project_view(db: Session, project_id: int) -> Optional[ProjectView]:
    """
    ID 指定で ProjectView(読み取り専用)を返す。未検出なら None。

    ORM を view 層に渡さないための読み窓口。commit はしない(read-only)。
    """
    proj = get_project(db, project_id)
    if proj is None:
        return None
    return to_flyer_view(proj)


# ---------------------------------------------------------
# ORM <-> Draft 変換
# ---------------------------------------------------------
def to_draft(proj: TimetableProject) -> ProjectDraft:
    """
    DB の ORM オブジェクトから ProjectDraft を生成する。
    JSON カラムは展開して dataclass / dict として保持する。
    """
    tickets_raw = _parse_json(proj.tickets_json, [])
    if not isinstance(tickets_raw, list):
        tickets_raw = []

    notes_raw = _parse_json(getattr(proj, "ticket_notes_json", None), [])
    if not isinstance(notes_raw, list):
        notes_raw = []
    # 文字列だけのリストに正規化
    notes_clean: List[str] = []
    for n in notes_raw:
        if n is None:
            continue
        notes_clean.append(str(n))

    free_raw = _parse_json(proj.free_text_json, [])
    if not isinstance(free_raw, list):
        free_raw = []

    settings = _parse_json(proj.settings_json, {})
    if not isinstance(settings, dict):
        settings = {}

    grid_settings = _parse_json(proj.grid_order_json, {})
    # 旧仕様で配列だったケースも吸収
    if isinstance(grid_settings, list):
        grid_settings = {"order": grid_settings}
    elif not isinstance(grid_settings, dict):
        grid_settings = {}

    flyer_settings = _parse_json(proj.flyer_json, {})
    if not isinstance(flyer_settings, dict):
        flyer_settings = {}

    return ProjectDraft(
        id=proj.id,
        title=proj.title or "",
        subtitle=getattr(proj, "subtitle", "") or "",
        event_date=_parse_date(proj.event_date),
        venue_name=proj.venue_name or "",
        venue_url=proj.venue_url or "",
        open_time=_format_time_str(proj.open_time, "10:00"),
        start_time=_format_time_str(proj.start_time, "10:30"),
        goods_start_offset=int(proj.goods_start_offset) if proj.goods_start_offset is not None else 5,
        tickets=[TicketDraft.from_dict(t) for t in tickets_raw],
        ticket_notes=notes_clean,
        free_texts=[FreeTextDraft.from_dict(f) for f in free_raw],
        settings=settings,
        grid_settings=grid_settings,
        flyer_settings=flyer_settings,
    )


def apply_draft(
    proj: TimetableProject,
    draft: ProjectDraft,
    rows: Optional[List[TimetableRowDraft]] = None,
) -> None:
    """
    Draft の内容を ORM オブジェクトに反映する(commit はしない)。
    DB スキーマには手を入れない方針なので、JSON カラムへの書き戻しはここで行う。

    rows が指定された場合は comingsoon の表示フラグを settings_json に保存する。
    data_json の書き出しは行わない。

    flyer_json は既存 JSON と draft.flyer_settings をマージする
    (init_s 由来の動的キーが消失するのを防ぐ)。
    """
    proj.title = draft.title
    if hasattr(proj, "subtitle"):
        proj.subtitle = draft.subtitle
    proj.event_date = draft.event_date.strftime("%Y-%m-%d") if draft.event_date else None
    proj.venue_name = draft.venue_name
    proj.venue_url = draft.venue_url
    proj.open_time = draft.open_time
    proj.start_time = draft.start_time
    proj.goods_start_offset = draft.goods_start_offset

    proj.tickets_json = json.dumps([t.to_dict() for t in draft.tickets], ensure_ascii=False)
    proj.ticket_notes_json = json.dumps(list(draft.ticket_notes), ensure_ascii=False)
    proj.free_text_json = json.dumps([f.to_dict() for f in draft.free_texts], ensure_ascii=False)
    previous_settings = getattr(proj, "settings_json", None)
    saved_settings = dict(draft.settings)
    if rows is not None:
        saved_settings["comingsoon_rows"] = [
            {"index": i, "artist": r.artist_name} for i, r in enumerate(rows)
            if r.is_comingsoon and not r.is_special_row
        ]
    proj.settings_json = json.dumps(saved_settings, ensure_ascii=False)
    proj.grid_order_json = json.dumps(draft.grid_settings, ensure_ascii=False)

    # --- flyer_json: 既存値と draft.flyer_settings をマージ ---
    # 全消し上書きすると init_s 由来の動的キー(flyer_grid_scale_w 等 30+ 個)が
    # 失われるため、既存 JSON を読んでから draft の値で update する。
    existing_flyer: dict = {}
    if proj.flyer_json:
        try:
            parsed = json.loads(proj.flyer_json)
            if isinstance(parsed, dict):
                existing_flyer = parsed
        except json.JSONDecodeError as e:
            logger.warning(
                f"apply_draft: flyer_json parse failed for project {proj.id}, "
                f"treating as empty: {e}"
            )
    merged_flyer = dict(existing_flyer)
    preview = merged_flyer.get('_project_preview')
    if isinstance(preview, dict) and preview.get('version', 1) == 1:
        # An edit can remove automatic photo records. It must not turn the old
        # untracked PNG into a manual one. Retain the actual files and metadata.
        previous = _parse_json(previous_settings, None)
        if not isinstance(previous, dict) or any(
            previous.get(key) != saved_settings.get(key)
            for key in ('artist_photos', 'artist_research_v1')
        ):
            preview['invalidated'] = True
    # Generated files belong to the last successful render, not an editor snapshot.
    # An older open editor must not restore stale download links on an overview save.
    merged_flyer.update({k:v for k,v in (draft.flyer_settings or {}).items()
                         if k != '_project_preview' or proj.id is None})
    proj.flyer_json = json.dumps(merged_flyer, ensure_ascii=False)


# ---------------------------------------------------------
# 書き込み系
# ---------------------------------------------------------
def create_project(
    db: Session,
    title: str,
    event_date: Optional[datetime.date],
    venue_name: str,
    venue_url: str = "",
    open_time: str = "10:00",
    start_time: str = "10:30",
) -> TimetableProject:
    """新規プロジェクト作成。"""
    new_proj = TimetableProject(
        title=title,
        event_date=event_date.strftime("%Y-%m-%d") if event_date else None,
        venue_name=venue_name,
        venue_url=venue_url,
        open_time=open_time,
        start_time=start_time,
    )
    db.add(new_proj)
    db.commit()
    db.refresh(new_proj)
    logger.info(f"Created project id={new_proj.id} title={title!r}")
    return new_proj


def update_project_from_draft(
    db: Session,
    draft: ProjectDraft,
    rows: Optional[List[TimetableRowDraft]] = None,
) -> bool:
    """
    Draft の内容で既存プロジェクトを更新。
    rows が指定された場合は comingsoon の表示フラグも保存する。
    """
    if draft.id is None:
        logger.error("update_project_from_draft: draft.id is None")
        return False
    proj = get_project(db, draft.id)
    if not proj:
        logger.error(f"update_project_from_draft: project not found id={draft.id}")
        return False
    apply_draft(proj, draft, rows=rows)
    db.commit()
    logger.info(f"Updated project id={draft.id}")
    return True


def duplicate_project(db: Session, project_id: int) -> Optional[TimetableProject]:
    """既存プロジェクトを複製。行データの複製は呼び出し側で行うこと。"""
    src = get_project(db, project_id)
    if not src:
        logger.warning(f"duplicate_project: source not found id={project_id}")
        return None

    new_proj = TimetableProject(
        title=f"{src.title} (コピー)",
        subtitle=getattr(src, "subtitle", None),
        event_date=src.event_date,
        venue_name=src.venue_name,
        venue_url=src.venue_url,
        open_time=src.open_time,
        start_time=src.start_time,
        goods_start_offset=src.goods_start_offset,
        grid_order_json=src.grid_order_json,
        tickets_json=src.tickets_json,
        free_text_json=src.free_text_json,
        ticket_notes_json=src.ticket_notes_json,
        flyer_json=src.flyer_json,
        settings_json=src.settings_json,
    )
    db.add(new_proj)
    db.commit()
    db.refresh(new_proj)
    logger.info(f"Duplicated project: src={project_id} -> new={new_proj.id}")
    return new_proj


def delete_project(db: Session, project_id: int) -> bool:
    """プロジェクト削除(cascade で行も消える)。"""
    proj = get_project(db, project_id)
    if not proj:
        return False
    db.delete(proj)
    db.commit()
    logger.info(f"Deleted project id={project_id}")
    return True


# ---------------------------------------------------------
# アーティスト統合(merge)時の grid_order_json 名寄せ
# ---------------------------------------------------------
def _reassign_grid_json(raw, old_name: str, new_name: str):
    """1 プロジェクト分の grid_order_json(生文字列 or None)の order 内の old_name を
    処理し、変更後の JSON 文字列を返す。変更不要なら None を返す(純ロジック・DB 非依存)。

    - order に new_name(winner)が既在 → old_name を削除(重複回避)
    - 不在 → old_name をその位置で new_name に置換(並び順維持)

    形状保持: grid_order_json は dict({"order":[...], 他キー...})形式と旧来の
    裸 list([...])形式の両方がありうる。読み込んだ形状のまま書き戻す
    (dict は order 以外のキーを温存 / 裸 list は裸 list のまま)。
    照合は完全一致(==)。reassign_timetable_rows と同一の意味論(前後空白の正規化はしない)。

    壊れた JSON は json.loads が json.JSONDecodeError を送出する(呼び出し側で握る)。
    """
    if raw is None:
        return None
    if isinstance(raw, str):
        if raw.strip() == "":
            return None
        data = json.loads(raw)  # JSONDecodeError は呼び出し側で握る
    else:
        data = raw

    if isinstance(data, dict):
        order = data.get("order")
        is_bare_list = False
    elif isinstance(data, list):
        order = data
        is_bare_list = True
    else:
        return None

    if not isinstance(order, list) or old_name not in order:
        return None

    if new_name in order:
        new_order = [n for n in order if n != old_name]  # loser を除去して重複回避
    else:
        new_order = [new_name if n == old_name else n for n in order]  # 位置維持で置換

    if new_order == order:
        return None  # 実質変化なし

    if is_bare_list:
        return json.dumps(new_order, ensure_ascii=False)
    data["order"] = new_order  # 他キーは温存
    return json.dumps(data, ensure_ascii=False)


def reassign_grid_orders(db: Session, old_name: str, new_name: str) -> int:
    """アーティスト統合(merge)時に、全プロジェクトの grid_order_json 内 order リストの
    old_name(loser 現名)を new_name(winner 現名)へ名寄せする。変更したプロジェクト数を返す。

    commit はしない(境界は service)。※ このモジュールは apply_draft に次ぐ
    grid_order_json への「2 人目の書き手」。dict 形式の order 以外のキーは温存する。

    null / 空文字 / 壊れた JSON のプロジェクトはスキップして logger.warning(project_id を記録)。
    実際の付け替えロジックは純関数 _reassign_grid_json に委譲(scratch で単体検証可能)。
    """
    changed = 0
    for proj in db.query(TimetableProject).all():
        try:
            updated = _reassign_grid_json(proj.grid_order_json, old_name, new_name)
        except json.JSONDecodeError as e:
            logger.warning(
                f"reassign_grid_orders: skip project_id={proj.id} "
                f"(grid_order_json parse failed: {e})"
            )
            continue
        if updated is None:
            continue
        proj.grid_order_json = updated
        changed += 1
        logger.info(
            f"reassign_grid_orders: project_id={proj.id} {old_name!r} -> {new_name!r}"
        )
    return changed


def stage_new_draft(db: Session, draft: ProjectDraft) -> TimetableProject:
    """Stage a new complete project; caller owns the single transaction."""
    if draft.id is not None:
        raise ValueError("new draft required")
    project = TimetableProject()
    apply_draft(project, draft)
    db.add(project)
    db.flush()
    return project
