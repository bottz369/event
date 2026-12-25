"""Owner-DM artist research. Never create artist records until the project is saved."""

import datetime as dt
import hashlib
import io
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed

from services import artist_web as web
from services.production_normalization import key

LOG = logging.getLogger(__name__)
LABEL = {"girls": "ガールズ", "mens": "メンズ"}
META = "artist_research_v1"
BATCH = 5
MAX_SEARCH = 30


def enabled():
    return os.getenv("LINE_ARTIST_AUTOMATION") == "1"


def infer(names, evidence):
    """Every act must agree. No majority vote and no personal gender inference."""
    values = {evidence.get(n, {}).get("category") for n in names}
    return next(iter(values)) if len(values) == 1 and values <= LABEL.keys() else None


def explicit_kind(overview):
    """Read an explicit event field, never an artist's description or a sample menu."""
    import unicodedata
    values=[]
    for line in unicodedata.normalize('NFKC',overview or '').splitlines():
        match=re.fullmatch(r'\s*[■・]?\s*(?:【イベント種別】|イベント種別|公演種別|イベントタイプ)\s*[:：]?\s*(ガールズ|メンズ|girls|mens)(?:イベント)?\s*',line,re.I)
        if match:values.append({'ガールズ':'girls','メンズ':'mens','girls':'girls','mens':'mens'}[match[1].lower()])
    return values[-1] if values else None


def _cached(names):
    # Read only previous verified per-artist quotes. Never count a co-bill as evidence.
    import json

    from database import SessionLocal
    from database import TimetableProject as P

    since = (dt.date.today() - dt.timedelta(days=90)).isoformat()
    result = {}
    with SessionLocal() as db:
        recent = (
            db.query(P.settings_json)
            .filter(P.settings_json.contains(META))
            .order_by(P.id.desc())
            .limit(80)
        )
        for (raw,) in recent:
            records = json.loads(raw).get(META, {})
            for n in names:
                item = records.get(n, {})
                if (
                    item.get("date", "") >= since
                    and item.get("source")
                    and item.get("category") in LABEL
                    and item.get("quote")
                ):
                    result.setdefault(
                        n, {k: item[k] for k in ("category", "date", "source", "quote")}
                    )
    return result


def _check(row, need_photo):
    item = {"date": dt.date.today().isoformat()}
    pages = {}

    def page(url):
        if url not in pages:
            pages[url] = web.Page(url)
        return pages[url]

    if row["source"]:
        try:
            kind = web.category(row, page(row["source"]))
            if kind:
                item.update(category=kind, source=row["source"], quote=row["category_quote"][:300])
        except Exception:
            LOG.warning("artist category unavailable")
    if need_photo and row["photo_page"] and row["photo_url"]:
        try:
            url = web.verified_photo(row, page(row["photo_page"]))
            if url:
                item.update(photo=url, page=row["photo_page"], grant=row["permission_quote"][:300])
        except Exception:
            LOG.warning("artist photo evidence unavailable")
    return item


def _search(batch, missing):
    rows = web.discover(batch)
    return {n: _check(v, n in missing) for n, v in rows.items()}


def research(event, overview, overrides=()):
    """Attach JSON-only provenance to the current draft. No external writes."""
    if not enabled():
        return ""
    names = list(dict.fromkeys(event.get("artists") or []))
    # A blank template listing both options is not a selection.
    explicit = explicit_kind(overview)
    event["event_type"] = explicit
    evidence = {}
    try:
        from services import artist_service

        catalog = artist_service.list_artists(include_deleted=True)
        from collections import Counter

        counts = Counter(key(a.name) for a in catalog)
        known = {key(a.name): a for a in catalog}
        missing = [
            n
            for n in names
            if n not in overrides and (key(n) not in known or not known[key(n)].image_filename)
        ]
        event["_missing"] = missing
        # Distinct spellings sharing a normalized key must not create two entries.
        conflicts = {n for n in names if any(key(x) == key(n) and x != n for x in names)}
        conflicts.update(
            n
            for n in names
            if key(n) in known
            and (counts[key(n)] != 1 or known[key(n)].is_deleted or known[key(n)].name != n)
        )
        event["_held"] = sorted(conflicts)
        missing = [n for n in missing if n not in conflicts]
        try:
            evidence = _cached(names)
        except Exception:
            LOG.warning("artist history unavailable")
        wanted = list(
            dict.fromkeys(missing + [n for n in names if not explicit and n not in evidence])
        )
        wanted = [
            n
            for n in wanted
            if n not in conflicts
            and 0 < len(n) <= 90
            and not re.search(
                r"(?i)https?://|@|[\r\n]|coming\s*soon|未発表|非公開|調整中|シークレット枠|^TBA$", n
            )
        ][:MAX_SEARCH]
        with ThreadPoolExecutor(max_workers=3) as pool:
            tasks = [
                pool.submit(_search, wanted[i : i + BATCH], missing)
                for i in range(0, len(wanted), BATCH)
            ]
            for task in as_completed(tasks):
                try:
                    for name, values in task.result().items():
                        if values.get("category") or name not in evidence:
                            evidence[name] = values
                        else:
                            evidence[name].update({k: v for k, v in values.items() if k != "date"})
                except Exception:
                    LOG.warning("artist search batch unavailable")
    except Exception:
        LOG.warning("artist research unavailable")
        return "出演者の自動調査を保留しました。"
    event[META] = evidence
    kind = explicit or (None if conflicts else infer(names, evidence))
    event["event_type"] = kind
    if not kind:
        return "種別保留（混合または根拠不足）。必要なら【イベント種別】ガールズ／メンズを指定してください。"
    return ("種別指定：" if explicit else "出演者の公式情報から判定：") + LABEL[kind]


def _stage(url):
    from database import upload_image_to_supabase

    raw = web.clean_photo(web.fetch(url, image=True))
    path = "artist_research/" + hashlib.sha256(raw).hexdigest() + ".jpg"
    if upload_image_to_supabase(io.BytesIO(raw), path) != path:
        raise ValueError("upload failed")
    return path


def prepare(event, names, settings):
    """Preview with project-local paths. Do not change the shared artist directory."""
    if not enabled() or META not in event:
        return
    records = {}
    photos = settings.setdefault("artist_photos", {})
    pending = {}
    for name in dict.fromkeys(names):
        row = dict(event[META].get(name, {}))
        if row:
            records[name] = row
        if name in event.get("_held", []) and name not in photos:
            records.setdefault(name, row)["pending"] = "表記・重複候補を確認"
        elif name in event.get("_missing", []) and name not in photos:
            record = records.setdefault(name, row)
            record["pending"] = "公式写真・利用条件未確認"
            if row.get("photo"):
                pending[name] = row["photo"]
    settings[META] = records
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = {pool.submit(_stage, url): n for n, url in pending.items()}
        for job in as_completed(jobs):
            n = jobs[job]
            try:
                path = job.result()
                photos[n] = path
                records[n]["path"] = path
                records[n].pop("pending", None)
            except Exception:
                records[n]["pending"] = "画像取得・検品失敗"


def register(name, path):
    """Recheck after acquiring the transaction lock; never restore or overwrite a photo."""
    from sqlalchemy import text

    from database import Artist, SessionLocal
    from repositories import artist_repo

    with SessionLocal() as db:
        if db.bind.dialect.name == "postgresql":
            db.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:name))"),
                {"name": "line-artist:" + key(name)},
            )
        candidates = [
            a
            for a in artist_repo.list_artists(db, include_deleted=True)
            if key(a.name) == key(name)
        ]
        if candidates:
            if len(candidates) != 1 or candidates[0].name != name or candidates[0].is_deleted:
                return "表記・登録履歴を確認"
            artist = db.query(Artist).filter(Artist.id == candidates[0].id).with_for_update().one()
            if artist.name != name or artist.is_deleted or artist.image_filename:
                return "既存画像を維持"
            artist.image_filename = path
            result = "写真追加"
        else:
            artist_repo.create_artist(db, name, path)
            result = "新規登録"
        db.commit()
        return result


def finish(settings, names):
    """Post-commit only. A failed enrichment must never turn a saved project into a retry."""
    if not enabled():
        return ""
    report = []
    for n in dict.fromkeys(names):
        row = settings.get(META, {}).get(n)
        if not row:
            continue
        path = settings.get("artist_photos", {}).get(n)
        if (
            path
            and path == row.get("path")
            and re.fullmatch(r"artist_research/[0-9a-f]{64}\.jpg", path)
        ):
            try:
                status = register(n, path)
            except Exception:
                status = "保留（登録失敗）"
                LOG.warning("artist registration held")
            report.append(f"{n}：{status}")
        elif row.get("pending") and not path:
            report.append(f"{n}：保留（{row['pending']}）")
    return ("アー写調査結果\n" + "\n".join(report))[:3500] if report else ""


def review(result, overview, overrides=()):
    if enabled() and not result.get("questions") and result.get("event"):
        if result.get("parts"):
            event = result["event"]
            # Include performers present only in the timetable without changing grid order.
            extended = dict(
                event,
                artists=list(
                    dict.fromkeys(
                        event.get("artists", [])
                        + [
                            r["artist"]
                            for p in result["parts"]
                            for r in p["rows"]
                            if r.get("artist")
                        ]
                    )
                ),
            )
            note = research(extended, overview, overrides)
            event.update({k: v for k, v in extended.items() if k != "artists"})
            result.setdefault("warnings", []).append(note)
            return
        note = research(result["event"], overview, overrides)
        result.setdefault("warnings", []).append(note)


def draft_names(draft):
    """Multi-part drafts keep only the first part in grid_settings."""
    from models.event_format import KEY, active_parts

    cfg = draft.settings.get(KEY, {})
    if not cfg.get("enabled"):
        return draft.grid_settings.get("order", [])
    return list(
        dict.fromkeys(
            row["ARTIST"]
            for part in active_parts(cfg)
            for row in part.get("rows", [])
            if row.get("ARTIST") and not row.get("IS_HIDDEN") and not row.get("COMINGSOON")
        )
    )


def finish_draft(draft):
    if not enabled():
        return ""
    return finish(draft.settings, draft_names(draft))


def attach(event, draft):
    if not enabled():
        return
    if event.get("event_type") in LABEL:
        draft.flyer_settings["event_type"] = event["event_type"]
    prepare(event, draft_names(draft), draft.settings)


def template_for(event, templates):
    """Only opt into a category-specific recipe when a template ID is configured."""
    from services.production_templates import META as recipe_key
    from services.production_templates import decode

    kind = event.get("event_type")
    wanted = os.getenv(f"LINE_{kind.upper()}_TEMPLATE_ID") if kind in LABEL and enabled() else None
    fallback = None
    for item in templates:
        try:
            value = decode(item.data_json)
        except ValueError:
            continue
        if wanted and str(item.id) == wanted:
            return value
        if fallback is None and value[recipe_key].get("default"):
            fallback = value
    return fallback
