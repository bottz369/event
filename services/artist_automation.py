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
MAX_PAGES = 20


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
            try: records = json.loads(raw).get(META,{})
            except (TypeError,ValueError,AttributeError): continue
            if not isinstance(records,dict): continue
            for n in names:
                item = records.get(n, {})
                if not isinstance(item,dict): continue
                if (
                    item.get("validator") == web.VERSION
                    and key(item.get('input_name')) == key(n)
                    and isinstance(item.get('date'),str) and item['date'] >= since
                    and item.get("source")
                    and item.get("category") in LABEL
                    and item.get("quote")
                ):
                    result.setdefault(n, dict(item))
    # A stored version/boolean is not proof. Apply the current primary-source
    # validator again; legacy records cannot silently retain a category or photo.
    checked = {}
    for n, item in result.items():
        try: value = recheck(n,item,need_photo=bool(item.get('path')))
        except Exception:
            LOG.warning('cached artist evidence held')
            continue
        if value.get('category'):
            if item.get('path') and value.get('photo') == item.get('photo'):
                value['path'] = item['path']
            checked[n] = value
    return checked


def _check(row, need_photo, pages=None):
    name = row['name']
    item = {'date': dt.date.today().isoformat(), 'validator': web.VERSION,
            'input_name': name, 'pending': web.IDENTITY_HOLD}
    pages = {} if pages is None else pages
    if any(not isinstance(row.get(k,''),str) for k in
           ('source','photo_page','photo_url','permission_quote','category_quote','category')):
        return item

    def page(url):
        if url not in pages:
            try: pages[url] = web.Page(url)
            except Exception: pages[url] = None
        return pages[url]

    identity_pages = []
    for url in dict.fromkeys([row.get('source',''),row.get('photo_page','')]):
        if not url: continue
        current = page(url)
        if current is not None:
            if not current.identifies(name): return item
            identity_pages.append(current)
    if not identity_pages: return item
    primary = identity_pages[0]
    for current in pages.values():
        if current is not None and current.identifies(name) and not primary.related(current):
            item['pending'] = web.AMBIGUOUS_HOLD
            return item
    item.update(identity_name=sorted(primary.primary)[0],
        identity_sources=[p.url for p in pages.values() if p is not None and p.identifies(name)])
    item['pending'] = web.RIGHTS_HOLD
    if row.get('source') and page(row['source']) is not None:
        kind = web.category(row, page(row['source']))
        if kind:
            item.update(category=kind,source=row['source'],quote=row['category_quote'][:300])
    if need_photo and row.get('photo_page') and row.get('photo_url'):
        current = page(row['photo_page'])
        if current is not None:
            reason = current.image_reason(name,row['photo_url'],row.get('permission_quote',''))
            item['pending'] = reason or web.RIGHTS_HOLD
            try: url = web.verified_photo(row,current)
            except (ValueError,TypeError): url = None
            if url:
                item.update(photo=url,page=row['photo_page'],grant=row['permission_quote'][:300])
                item.pop('pending',None)
    return item


def _search(batch, missing):
    rows = web.discover(batch)
    urls = list(dict.fromkeys(u for r in rows.values() if isinstance(r,dict)
        for u in (r.get('source'),r.get('photo_page')) if isinstance(u,str) and u))
    # Include consulted official candidates, so two unrelated same-name official
    # sites cannot be resolved merely by ambiguous=false from the model.
    from urllib.parse import urlsplit
    hosts = {urlsplit(u).hostname for u in urls}
    for url in getattr(rows,'sources',()):
        try: parsed = web._url(url)
        except (ValueError,TypeError): continue
        profile = re.search(r'/(?:artists?|groups?|profiles?)/',parsed.path)
        if parsed.hostname not in hosts or profile:
            if not re.search(r'\.(?:pdf|jpg|jpeg|png|webp|gif)$',parsed.path,re.I):
                urls.append(url); hosts.add(parsed.hostname)
    urls = list(dict.fromkeys(urls))
    if len(urls)>MAX_PAGES:
        return {n:dict(input_name=n,validator=web.VERSION,pending=web.AMBIGUOUS_HOLD) for n in batch}
    def load(url):
        try: return url, web.Page(url)
        except Exception: return url, None
    with ThreadPoolExecutor(max_workers=3) as pool:
        pages = dict(pool.map(load,urls))
    result = {}
    for n in batch:
        try:
            if n in rows and key(rows[n].get('name'))==key(n):
                result[n] = _check(rows[n],n in missing,pages)
        except Exception:
            result[n] = dict(pending=web.IDENTITY_HOLD)
            LOG.warning('artist evidence held')
    return result


def recheck(name, record, need_photo=True):
    """Re-evaluate persisted evidence; never trust old approval flags or paths."""
    if not isinstance(record,dict) or record.get('validator')!=web.VERSION or key(record.get('input_name'))!=key(name):
        return dict(pending='保存済み調査結果の再確認が必要です（旧判定は利用しません）')
    if not record.get('source') and not record.get('page'):
        return dict(validator=web.VERSION,input_name=name,pending=record.get('pending',web.IDENTITY_HOLD))
    sources = record.get('identity_sources',[])
    if not isinstance(sources,list) or len(sources)>MAX_PAGES or any(not isinstance(u,str) for u in sources):
        return dict(pending=web.AMBIGUOUS_HOLD)
    pages = {}
    for url in sources:
        try: pages[url] = web.Page(url)
        except Exception: pages[url] = None
    row = dict(name=name,source=record.get('source',''),category=record.get('category','unknown'),
        category_quote=record.get('quote',''),photo_page=record.get('page',''),
        photo_url=record.get('photo',''),permission_quote=record.get('grant',''))
    checked=_check(row,need_photo,pages)
    if not record.get('photo') and record.get('pending') and checked.get('pending')==web.RIGHTS_HOLD:
        checked['pending']=record['pending']
    return checked


def approved_path(name, path, record):
    if not isinstance(path,str) or not re.fullmatch(r'artist_research/[0-9a-f]{64}\.jpg',path) or not isinstance(record,dict) or record.get('path')!=path:
        return False, '保存済み写真と調査結果の対応を確認できません'
    checked = recheck(name,record)
    if not checked.get('photo'):
        return False, checked.get('pending',web.RIGHTS_HOLD)
    try:
        raw = web.clean_photo(web.fetch(checked['photo'],image=True))
        if path != 'artist_research/'+hashlib.sha256(raw).hexdigest()+'.jpg':
            return False, '公式配布写真が更新されているため、保存済み写真の再確認が必要です'
    except Exception:
        return False, '公式写真の取得・検品を再確認できません'
    return True, ''


def research(event, overview, overrides=()):
    """Attach JSON-only provenance to the current draft. No external writes."""
    if not enabled():
        return ""
    names = list(dict.fromkeys(event.get("artists") or []))
    # A blank template listing both options is not a selection.
    explicit = explicit_kind(overview)
    event["event_type"] = explicit
    event['_event_type_source'] = 'explicit' if explicit else None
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
        saved_auto = {n: known[key(n)].image_filename for n in names if n not in overrides and key(n) in known
            and str(known[key(n)].image_filename or '').startswith('artist_research/')}
        event['_saved_auto'] = saved_auto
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
            dict.fromkeys(missing + [n for n in saved_auto if not evidence.get(n,{}).get('photo')]
                          + [n for n in names if not explicit and n not in evidence])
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
                pool.submit(_search, wanted[i : i + BATCH], set(missing)|set(saved_auto))
                for i in range(0, len(wanted), BATCH)
            ]
            for task in as_completed(tasks):
                try:
                    for name, values in task.result().items():
                        # Current contradictions must replace, never merge with, an
                        # older positive category/photo from the same act.
                        evidence[name] = values
                except Exception:
                    LOG.warning("artist search batch unavailable")
    except Exception:
        LOG.warning("artist research unavailable")
        return "出演者の自動調査を保留しました。"
    event[META] = evidence
    kind = explicit or (None if conflicts else infer(names, evidence))
    event["event_type"] = kind
    event['_event_type_source'] = 'explicit' if explicit else 'official' if kind else None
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
    # A restored draft can contain an event_type inferred by the old validator.
    # Only an explicit user field survives without fresh per-artist evidence.
    explicit = event.get('event_type') if event.get('_event_type_source')=='explicit' else None
    source_records=event.get(META) or {}
    if not isinstance(source_records,dict): source_records={}
    event_names=list(dict.fromkeys(list(event.get('artists') or [])+list(names)))
    def refresh(name):
        original=source_records.get(name,{})
        if not isinstance(original,dict): original={}
        try: checked=recheck(name,original,need_photo=bool(original.get('photo')))
        except Exception: checked=dict(pending=web.IDENTITY_HOLD)
        if checked.get('photo') and checked.get('photo')==original.get('photo') and original.get('path'):
            checked['path']=original['path']
        return name,checked
    with ThreadPoolExecutor(max_workers=3) as pool:
        current=dict(pool.map(refresh,[n for n in event_names if n in source_records]))
    event[META]=current
    event['event_type']=explicit or (None if event.get('_held') else infer(event_names,current))
    records = {}
    photos = settings.setdefault("artist_photos", {})
    pending = {}
    for name in dict.fromkeys(names):
        row = dict(event[META].get(name, {}))
        if row:
            records[name] = row
        if name in event.get("_held", []) and name not in photos:
            records.setdefault(name, row)["pending"] = "表記・重複候補を確認"
        elif (name in event.get("_missing", []) or name in event.get('_saved_auto',{})) and (name not in photos or str(photos[name]).startswith('artist_research/')):
            record = records.setdefault(name, row)
            record['pending'] = row.get('pending',web.RIGHTS_HOLD)
            if row.get("photo"):
                pending[name] = row
            if str(photos.get(name,'')).startswith('artist_research/'):
                photos.pop(name,None)
    settings[META] = records
    def stage(name, row):
        checked = recheck(name,row)
        if not checked.get('photo'):
            return None,checked
        path = _stage(checked['photo'])
        saved = event.get('_saved_auto',{}).get(name)
        if saved and saved!=path:
            return None,dict(checked,pending='保存済み自動写真との一致を再確認できません（既存画像は維持）')
        return path,checked
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = {pool.submit(stage,n,row): n for n,row in pending.items()}
        for job in as_completed(jobs):
            n = jobs[job]
            try:
                path,checked = job.result()
                records[n] = checked
                if path is None: continue
                photos[n] = path
                records[n]['path'] = path
                records[n].pop("pending", None)
            except Exception:
                records[n]["pending"] = "画像取得・検品失敗"


def register(name, path, evidence=None):
    """Recheck after acquiring the transaction lock; never restore or overwrite a photo."""
    from sqlalchemy import text

    from database import Artist, SessionLocal
    from repositories import artist_repo

    if evidence is not None:
        valid,reason = approved_path(name,path,evidence)
        if not valid: return '保留（'+reason+'）'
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
            if evidence is None: return '保留（現行判定で確認した写真の根拠が必要です）'
            artist.image_filename = path
            result = "写真追加"
        else:
            if evidence is None: return '保留（現行判定で確認した写真の根拠が必要です）'
            artist_repo.create_artist(db, name, path)
            result = "新規登録"
        db.commit()
        return result


def finish(settings, names):
    """Post-commit only. A failed enrichment must never turn a saved project into a retry."""
    if not enabled() or META not in settings:
        return ""
    names = list(dict.fromkeys(names))
    if not names: return ''
    from services import artist_service
    try:
        catalog = artist_service.list_artists(include_deleted=True)
        available = True
    except Exception:
        catalog,available = [],False
        LOG.warning('artist catalogue unavailable after project save')
    counts = dict(registered=0,new=0,added=0,held=0,manual=0)
    held,done = [],[]
    for n in names:
        row = settings.get(META, {}).get(n)
        path = settings.get("artist_photos", {}).get(n)
        candidates = [a for a in catalog if key(a.name)==key(n)]
        conflict = candidates and (len(candidates)!=1 or candidates[0].is_deleted or candidates[0].name!=n)
        existing = candidates[0] if len(candidates)==1 and not candidates[0].is_deleted else None
        reason = ''
        if not available:
            reason = '登録状況を再確認できないため保留しました。案件は保存済みです'
        elif conflict:
            reason = '表記・重複候補・削除済み登録を確認してください'
        elif path and not str(path).startswith('artist_research/'):
            counts['registered' if existing and existing.image_filename else 'manual'] += 1
            continue
        elif path:
            try: status = register(n,path,row or {})
            except Exception:
                status = '保留（登録失敗）'
                LOG.warning('artist registration held')
            category = {'新規登録':'new','写真追加':'added','既存画像を維持':'registered'}.get(status)
            if category:
                counts[category] += 1
                done.append(f'{n}：{status}')
                continue
            reason = status
        elif existing and existing.image_filename and not str(existing.image_filename).startswith('artist_research/'):
            counts['registered'] += 1
            continue
        if not reason:
            reason = (row or {}).get('pending',web.RIGHTS_HOLD)
        counts['held'] += 1
        held.append((n,reason))
    report = ['【アーティスト調査結果】',f'出演者数　{len(names)}組',f'登録済み　{counts["registered"]}組',
        f'新規登録　{counts["new"]}組',f'写真追加　{counts["added"]}組',f'確認保留　{counts["held"]}組']
    if counts['manual']: report.append(f'手動素材　{counts["manual"]}組（共通一覧には未登録）')
    if held:
        report += ['','【確認が必要なアーティスト】']
        for i,(name,reason) in enumerate(held,1):
            report += [f'{i}. {name}',reason]
        report += ['','上記以外の処理は完了しています。']
    if done: report += ['','【登録・維持した素材】']+done
    return '\n'.join(report)[:3500]


def checked_photos(photos, records, trusted=()):
    """Ignore unverified persisted automatic photos without changing saved data."""
    result = {}
    for name,path in (photos or {}).items():
        if not str(path).startswith('artist_research/') or (name,path) in trusted:
            result[name] = path
            continue
        try:
            valid,_ = approved_path(name,path,(records or {}).get(name))
            if valid: result[name] = path
        except Exception:
            LOG.warning('saved automatic photo held')
    return result


def render_evidence_current(settings):
    photos=(settings or {}).get('artist_photos') or {}
    return checked_photos(photos,(settings or {}).get(META))==photos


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


def attach(event, draft, overview=None):
    if not enabled():
        return
    if overview is not None:
        explicit=explicit_kind(overview)
        if explicit:
            event.update(event_type=explicit,_event_type_source='explicit')
    prepare(event, draft_names(draft), draft.settings)
    if event.get("event_type") in LABEL:
        draft.flyer_settings["event_type"] = event["event_type"]
    else:
        draft.flyer_settings.pop('event_type',None)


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
