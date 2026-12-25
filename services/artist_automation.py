"""Owner-DM artist research. Never create artist records until the project is saved."""

import datetime as dt
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import BoundedSemaphore
from time import monotonic

from services import artist_web as web
from services.artist_fetch import Batch, phase
from services.production_normalization import key

LOG = logging.getLogger(__name__)
LABEL = {"girls": "ガールズ", "mens": "メンズ"}
META = "artist_research_v1"
BATCH = 5
MAX_SEARCH = 30
MAX_PAGES = 20
PROGRESS = "artist_search_progress_v1"
SEARCH_WORKERS = 3
SEARCH_START_SECONDS = 45
_search_slots = BoundedSemaphore(SEARCH_WORKERS)
_LIMIT = f"1回の調査上限{MAX_SEARCH}組に到達"
_TIMEOUT = "調査の開始時間上限に到達"
_FAILED = "調査時に通信・処理エラーが発生しました"
_TEMPORARY = "公式サイトの通信制限または一時障害のため、時間をおいて再確認してください"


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


def _carry_path(checked, original):
    if checked.get("photo") and checked["photo"] == original.get("photo") and original.get("path"):
        checked["path"] = original["path"]
        # Rechecking an official page cannot clear a mismatch at the storage key.
        # Only a render that verifies the stored bytes can lift this hold.
        if original.get("storage_issue"):
            checked["storage_issue"] = original["storage_issue"]


def _cached(names, batch=None):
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
    batch = batch or Batch()
    def refresh(entry):
        n, item = entry
        try: value = recheck(n,item,need_photo=bool(item.get('path')), batch=batch)
        except Exception:
            LOG.warning('cached artist evidence held')
            return None
        if value.get('category'):
            _carry_path(value, item)
            return n, value
    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(entry for entry in pool.map(refresh, result.items()) if entry)


def _check(row, need_photo, pages=None, batch=None):
    name = row['name']
    item = {'date': dt.date.today().isoformat(), 'validator': web.VERSION,
            'input_name': name, 'pending': web.IDENTITY_HOLD}
    pages = {} if pages is None else pages
    if any(not isinstance(row.get(k,''),str) for k in
           ('source','photo_page','photo_url','permission_quote','category_quote','category')):
        return item

    def page(url):
        if url not in pages:
            pages[url] = (batch or Batch()).page(url)
        return pages[url]

    identity_pages = []
    for url in dict.fromkeys([row.get('source',''),row.get('photo_page','')]):
        if not url: continue
        current = page(url)
        if current is None and batch and batch.temporary(url):
            return dict(item, pending=_TEMPORARY)
        if current is None or not current.identifies(name): return item
        identity_pages.append(current)
    if not identity_pages: return item
    primary = identity_pages[0]
    for current in pages.values():
        if current is not None and current.identifies(name) and not primary.related(current):
            item['pending'] = web.AMBIGUOUS_HOLD
            return item
    item.update(identity_name=sorted(primary.primary)[0], identity_signature=primary.identity_signature(),
        identity_aliases=sorted(primary.names_for(name)),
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


def _search(names, missing, batch=None):
    batch = batch or Batch()
    rows = batch.discover(names)
    urls = list(dict.fromkeys(u for r in rows.values() if isinstance(r,dict)
        for u in (r.get('source'),r.get('photo_page')) if isinstance(u,str) and u))
    # Include consulted official candidates, so two unrelated same-name official
    # sites cannot be resolved merely by ambiguous=false from the model.
    for url in getattr(rows,'sources',()):
        try: parsed = web._url(url)
        except (ValueError,TypeError): continue
        if not re.search(r'\.(?:pdf|jpg|jpeg|png|webp|gif)$',parsed.path,re.I):
            urls.append(url)
    urls = list(dict.fromkeys(urls))
    if len(urls)>MAX_PAGES:
        return {n:dict(input_name=n,validator=web.VERSION,pending=web.AMBIGUOUS_HOLD) for n in names}
    with ThreadPoolExecutor(max_workers=3) as pool:
        pages = dict(zip(urls, pool.map(batch.page, urls)))
    result = {}
    for n in names:
        try:
            if n in rows and key(rows[n].get('name'))==key(n):
                result[n] = _check(dict(rows[n], name=n), n in missing, pages, batch)
        except Exception:
            result[n] = dict(pending=web.IDENTITY_HOLD)
            LOG.warning('artist evidence held')
    return result


def recheck(name, record, need_photo=True, *, batch=None):
    """Re-evaluate persisted evidence; never trust old approval flags or paths."""
    if not isinstance(record,dict) or record.get('validator')!=web.VERSION or key(record.get('input_name'))!=key(name):
        return dict(pending='保存済み調査結果の再確認が必要です（旧判定は利用しません）')
    if not record.get('source') and not record.get('page'):
        return dict(validator=web.VERSION,input_name=name,pending=record.get('pending',web.IDENTITY_HOLD))
    sources = record.get('identity_sources',[])
    if not isinstance(sources,list) or len(sources)>MAX_PAGES or any(not isinstance(u,str) for u in sources):
        return dict(pending=web.AMBIGUOUS_HOLD)
    batch = batch or Batch()
    pages = {}
    for url in sources:
        pages[url] = batch.page(url)
        if pages[url] is None and batch.temporary(url):
            return dict(pending=_TEMPORARY)
        if pages[url] is None or not pages[url].identifies(name):
            return dict(pending=web.IDENTITY_HOLD)
    row = dict(name=name,source=record.get('source',''),category=record.get('category','unknown'),
        category_quote=record.get('quote',''),photo_page=record.get('page',''),
        photo_url=record.get('photo',''),permission_quote=record.get('grant',''))
    checked=_check(row,need_photo,pages,batch)
    if checked.get('pending') == _TEMPORARY:
        return checked
    if any(record.get(field) and record[field] != checked.get(field)
           for field in ('identity_signature', 'identity_name', 'identity_aliases')):
        return dict(pending=web.AMBIGUOUS_HOLD)
    if not record.get('photo') and record.get('pending') and checked.get('pending')==web.RIGHTS_HOLD:
        checked['pending']=record['pending']
    return checked


def approved_path(name, path, record, *, batch=None):
    if not isinstance(path,str) or not re.fullmatch(r'artist_research/[0-9a-f]{64}\.jpg',path) or not isinstance(record,dict) or record.get('path')!=path:
        return False, '保存済み写真と調査結果の対応を確認できません'
    batch = batch or Batch()
    checked = recheck(name,record,batch=batch)
    if not checked.get('photo'):
        return False, checked.get('pending',web.RIGHTS_HOLD)
    if record.get('pending') or not record.get('identity_signature') or not record.get('identity_aliases'):
        return False, web.IDENTITY_HOLD
    try:
        if path != batch.path(checked['photo']):
            return False, '公式配布写真が更新されているため、保存済み写真の再確認が必要です'
    except Exception:
        if batch.temporary(checked['photo'], image=True):
            return False, _TEMPORARY
        return False, '公式写真の取得・検品を再確認できません'
    return True, ''


def _event_names(event):
    return list(dict.fromkeys([*(event.get("artists") or []), *(event.get("_timetable_artists") or [])]))


def _progress(data, names=None):
    """Copy JSON progress. A name can never be both searched and awaiting discovery."""
    if not isinstance(data, dict):
        data = {}
    if names is None and "artists" in data:
        names = _event_names(data)
    raw = data.get(PROGRESS)
    if not isinstance(raw, dict):
        raw = {}
    allowed = set(names) if names is not None else None

    def entries(field):
        values = raw.get(field)
        if not isinstance(values, list):
            return []
        return list(dict.fromkeys(n for n in values if isinstance(n, str)
                                  and (allowed is None or n in allowed)))

    searched = entries("searched")
    done = set(searched)
    records = data.get(META)
    if not isinstance(records, dict):
        records = {}
    return dict(searched=searched, remaining=[n for n in entries("remaining") if n not in done],
                retryable=[n for n in entries("retryable") if n in done
                           and isinstance(records.get(n), dict) and records[n].get("pending") == _FAILED],
                reason=_TIMEOUT if raw.get("reason") == _TIMEOUT else _LIMIT)


def remaining_names(event_or_settings):
    """Unsearched names only. Never include a failed search or a rights hold."""
    return _progress(event_or_settings)["remaining"]


def retryable_names(event_or_settings):
    """Failed discovery batches with one owner-requested retry left."""
    return _progress(event_or_settings)["retryable"]


def _progress_lines(progress):
    remaining = progress["remaining"]
    lines = [f'調査済み　{len(progress["searched"])}組（確認保留を含む）', f'未調査　{len(remaining)}組']
    if remaining:
        lines.append(f'{progress["reason"]}。「調査続行」で未調査分のみ最大{min(MAX_SEARCH, len(remaining))}組を追加調査します。')
    if progress["retryable"]:
        count = len(progress["retryable"])
        lines.append(f'通信・処理エラー　{count}組。「調査再試行」で失敗分のみ最大{min(count, MAX_SEARCH)}組を各1回再試行できます。')
    return lines


def _discover_groups(queue, missing, batch):
    """Count every attempted group, even on failure. Never auto-retry a paid call."""
    deadline = monotonic() + SEARCH_START_SECONDS

    def run(group):
        # In-flight calls keep their own HTTP timeouts. Do not start another
        # paid request after the scheduling budget, including time in the queue.
        if not _search_slots.acquire(timeout=max(0, deadline - monotonic())):
            return None
        try:
            if monotonic() >= deadline:
                return None
            return _search(group, missing, batch)
        finally:
            _search_slots.release()

    updates, failed = {}, set()
    with ThreadPoolExecutor(max_workers=SEARCH_WORKERS) as pool:
        selected = queue[:MAX_SEARCH]
        groups = [selected[i:i + BATCH] for i in range(0, len(selected), BATCH)]
        jobs = {pool.submit(run, group): group for group in groups}
        for job in as_completed(jobs):
            group = jobs[job]
            try:
                rows = job.result()
                if rows is None:
                    continue
            except Exception:
                LOG.warning("artist search batch unavailable")
                failed.update(group)
                rows = {}
            for name in group:
                # Replace stale evidence even if discovery returned no candidate.
                updates[name] = rows.get(name) or dict(input_name=name, validator=web.VERSION,
                    pending=_FAILED if name in failed else web.IDENTITY_HOLD)
    return updates, failed


def _searchable(name):
    return 0 < len(name) <= 90 and not re.search(
        r"(?i)https?://|@|[\r\n]|coming\s*soon|未発表|非公開|調整中|シークレット枠|^TBA$", name
    )


def _advance(progress, names, evidence, wanted, needs_photo, batch, *, initial, queue):
    # Intersect saved queues with the current cast, catalogue, overrides and
    # privacy filter. A replay can use newly cached results but never spend.
    eligible = set(wanted)
    searched = set(progress["searched"]) | (evidence.keys() - eligible)
    remaining = [n for n in (wanted if initial else progress["remaining"])
                 if n in eligible and n not in searched]
    retryable = [n for n in progress["retryable"] if n in eligible]
    if initial or queue:
        selected = retryable if queue == "retryable" else remaining
        updates, failed = _discover_groups(selected, needs_photo, batch)
        evidence.update(updates)
        searched.update(updates)
        if queue == "retryable":
            # Even an unsuccessful paid retry exhausts that name's allowance.
            retryable = [n for n in retryable if n not in updates]
        else:
            progress["reason"] = _TIMEOUT if len(updates) < min(len(selected), MAX_SEARCH) else _LIMIT
            remaining = [n for n in remaining if n not in updates]
            retryable.extend(n for n in selected if n in failed)
    progress.update(searched=[n for n in names if n in searched],
                    remaining=remaining, retryable=retryable)


def _refresh(names, records, batch):
    """Revalidate previous decisions without repeating paid discovery."""
    def refresh(name):
        original = records[name]
        if not isinstance(original, dict):
            original = {}
        try:
            checked = recheck(name, original, need_photo=bool(original.get('photo')), batch=batch)
        except Exception:
            checked = dict(pending=web.IDENTITY_HOLD)
        _carry_path(checked, original)
        return name, checked

    with ThreadPoolExecutor(max_workers=3) as pool:
        return dict(pool.map(refresh, [n for n in names if n in records]))


@phase
def research(event, overview, overrides=(), *, batch):
    """Start discovery once. Replaying a review cannot spend another allowance."""
    return _research(event, overview, overrides, batch)


@phase
def continue_research(event, overview="", overrides=(), *, retry_failed=False, batch):
    """Only call for an explicit owner command. Persist the mutated event before reuse."""
    queue = "retryable" if retry_failed else "remaining"
    return _research(event, overview, overrides, batch, queue=queue)


def _research(event, overview, overrides, batch, *, queue=None, draft=None):
    if not enabled():
        return ""
    names = _event_names(event)
    progress = _progress(event, names)
    if queue and not progress[queue]:
        if draft is not None and _progress(draft.settings)[queue]:
            # A roster edit can remove every remaining name before a command.
            draft.settings[PROGRESS] = progress
        return "再試行できる調査はありません。" if queue == "retryable" else "未調査の出演者はいません。"
    # A blank template listing both options is not a selection.
    explicit = explicit_kind(overview)
    if not explicit and event.get('_event_type_source') == 'explicit' and event.get('event_type') in LABEL:
        explicit = event['event_type']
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
        spellings = Counter(key(n) for n in names)
        conflicts = {n for n in names if spellings[key(n)] > 1}
        conflicts.update(
            n
            for n in names
            if key(n) in known
            and (counts[key(n)] != 1 or known[key(n)].is_deleted or known[key(n)].name != n)
        )
        event["_held"] = sorted(conflicts)
        missing = [n for n in missing if n not in conflicts]
        searched = set(progress["searched"])
        prior = event.get(META)
        if not isinstance(prior, dict):
            prior = {}
        # A draft is rechecked by attach() below. A standalone event must
        # refresh now, before its category may be used for a template.
        if searched and draft is None:
            evidence = _refresh(progress["searched"], prior, batch)
        try:
            fresh = [n for n in names if n not in searched and n not in conflicts]
            if fresh:
                evidence.update(_cached(fresh, batch))
        except Exception:
            LOG.warning("artist history unavailable")
        needs_photo = set(missing) | set(saved_auto)
        candidates = [n for n in [*missing, *saved_auto] if not evidence.get(n, {}).get("photo")]
        if not explicit:
            candidates.extend(n for n in names if not evidence.get(n, {}).get("category"))
        wanted = [n for n in dict.fromkeys(candidates) if n not in conflicts and _searchable(n)]
        _advance(progress, names, evidence, wanted, needs_photo, batch,
                 initial=PROGRESS not in event, queue=queue)
    except Exception:
        LOG.warning("artist research unavailable")
        return "出演者の自動調査を保留しました。"
    event[META] = evidence
    event[PROGRESS] = progress
    if draft is None:
        kind = explicit or (None if conflicts else infer(names, evidence))
        event["event_type"] = kind
        event['_event_type_source'] = 'explicit' if explicit else 'official' if kind else None
    else:
        # Carry prior rows only into attach's fresh validation. Never replace
        # the result of a retry or infer a category from unvalidated history.
        photos = draft.settings.get("artist_photos", {})
        for n in searched:
            if n in evidence or not isinstance(prior.get(n), dict):
                continue
            evidence[n] = prior[n]
            path = photos.get(n)
            if str(path).startswith("artist_research/") and prior[n].get("path") == path:
                saved_auto.setdefault(n, path)
        attach(event, draft)
        kind = event.get("event_type")
        evidence = draft.settings[META]
    if kind:
        note = ("種別指定：" if explicit else "出演者の公式情報から判定：") + LABEL[kind]
    else:
        note = "種別保留（混合または根拠不足）。必要なら【イベント種別】ガールズ／メンズを指定してください。"
    proof = "path" if draft is not None else "photo"
    held = conflicts | {n for n in needs_photo.difference(progress["remaining"])
                        if not evidence.get(n, {}).get(proof) or evidence[n].get("storage_issue")}
    return "\n".join([note, *_progress_lines(progress), f"確認保留　{len(held)}組"])


@phase
def continue_draft(draft, *, retry_failed=False, batch):
    """Continue a restored project on owner request. Caller re-renders and saves."""
    settings = draft.settings
    event = dict(artists=draft_names(draft), event_type=draft.flyer_settings.get("event_type"),
                 _event_type_source=settings.get("_event_type_source"))
    event[META] = settings.get(META, {})
    event[PROGRESS] = settings.get(PROGRESS)
    overrides = [n for n, path in settings.get("artist_photos", {}).items()
                 if path and not str(path).startswith("artist_research/")]
    queue = "retryable" if retry_failed else "remaining"
    return _research(event, "", overrides, batch, queue=queue, draft=draft)


@phase
def prepare(event, names, settings, *, batch):
    """Preview with project-local paths. Do not change the shared artist directory."""
    if not enabled() or META not in event:
        return
    # A restored draft can contain an event_type inferred by the old validator.
    # Only an explicit user field survives without fresh per-artist evidence.
    explicit = (event.get('event_type') if event.get('_event_type_source')=='explicit'
                and event.get('event_type') in LABEL else None)
    source_records=event.get(META) or {}
    if not isinstance(source_records,dict): source_records={}
    names = list(dict.fromkeys(names))
    event_names = list(dict.fromkeys(list(event.get("artists") or []) + names))
    current = _refresh(event_names, source_records, batch)
    if PROGRESS in event:
        settings[PROGRESS] = _progress(event, names)
    else:
        settings.pop(PROGRESS, None)
    remaining = set(remaining_names(settings))
    event[META]=current
    event['event_type']=explicit or (None if event.get('_held') else infer(event_names,current))
    event['_event_type_source'] = 'explicit' if explicit else 'official' if event['event_type'] else None
    if event['_event_type_source']:
        settings['_event_type_source'] = event['_event_type_source']
    else:
        settings.pop('_event_type_source', None)
    records = {}
    photos = settings.setdefault("artist_photos", {})
    pending = {}
    for name in names:
        row = dict(event[META].get(name, {}))
        if row:
            records[name] = row
        automatic = str(photos.get(name, '')).startswith('artist_research/')
        if name in remaining and (automatic or name not in photos):
            photos.pop(name, None)
            records[name] = dict(unsearched=settings[PROGRESS]["reason"])
        elif name in event.get("_held", []) and (automatic or name not in photos):
            photos.pop(name, None)
            row.pop('path', None)
            records.setdefault(name, row)["pending"] = "表記・重複候補を確認"
        elif (name in event.get("_missing", []) or name in event.get('_saved_auto',{})) and (name not in photos or automatic):
            record = records.setdefault(name, row)
            record['pending'] = row.get('pending',web.RIGHTS_HOLD)
            if row.get("photo"):
                pending[name] = row
            if automatic:
                photos.pop(name,None)
    previous = settings.get(META)
    settings[META] = records
    # Only the fresh, page-validated rows above may reach staging. Decide once
    # per URL even when one performer already has a file and another is new.
    saved_paths = event.get('_saved_auto') or {}
    new_urls = {row['photo'] for n, row in pending.items() if not saved_paths.get(n)}
    def stage(name, row):
        checked = dict(row)
        saved = saved_paths.get(name)
        path = batch.path(checked['photo'], stage=checked['photo'] in new_urls)
        if saved and saved!=path:
            checked.pop('path', None)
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
                old = previous.get(n) if isinstance(previous, dict) else None
                if isinstance(old, dict) and old.get("path") == path and old.get("storage_issue"):
                    records[n]["storage_issue"] = old["storage_issue"]
                records[n]['path'] = path
                records[n].pop("pending", None)
            except Exception:
                records[n].pop('path', None)
                temporary = batch.temporary(pending[n]['photo'], image=True)
                records[n]["pending"] = _TEMPORARY if temporary else "画像取得・検品失敗"


def register(name, path, evidence=None):
    """Validate the current source before entering the database transaction."""
    if evidence is not None:
        valid, reason = approved_path(name, path, evidence)
        if not valid:
            return '保留（'+reason+'）'
    return _record(name, path, evidence)


def _registration_keys(name, evidence):
    """An official spelling can veto a duplicate, never select a different row."""
    if evidence is not None and not isinstance(evidence, dict):
        return set()
    aliases = (evidence or {}).get("identity_aliases", [])
    primary = (evidence or {}).get("identity_name") or name
    if not isinstance(aliases, (list, tuple)):
        return set()
    spellings = [name, primary, *aliases]
    if any(not isinstance(value, str) for value in spellings):
        return set()
    keys = {key(value) for value in spellings}
    return keys if "" not in keys else set()


def _saved_alias_conflict(db, catalogue, name, evidence):
    """A prior winner may have registered an alias absent from today's page.

    Saved project evidence is a veto only. Bind it to the actual catalogue
    name and automatic photo, never to a co-billed act or a reused URL.
    """
    import json

    from sqlalchemy import or_

    from database import TimetableProject as Project

    primary = evidence.get("identity_name")
    if not primary:
        return False
    registered = {
        (artist.name, artist.image_filename)
        for artist in catalogue
        if artist.name != name and (artist.image_filename or "").startswith("artist_research/")
    }
    if not registered:
        return False
    # Both project serializers persist normalized identity keys. Filter in SQL
    # before decoding, accounting for literal Unicode and JSON escapes.
    primary = key(primary)
    tokens = {json.dumps(primary, ensure_ascii=escape) for escape in (True, False)}
    projects = db.query(Project.settings_json).filter(
        or_(*(Project.settings_json.contains(token, autoescape=True) for token in tokens))
    )
    for (raw,) in projects.yield_per(32):
        try:
            settings = json.loads(raw)
            records = settings.get(META)
            photos = settings.get("artist_photos")
        except (AttributeError, TypeError, ValueError):
            continue
        if not isinstance(records, dict) or not isinstance(photos, dict):
            continue
        for other, record in records.items():
            path = photos.get(other)
            if (isinstance(path, str) and (other, path) in registered
                    and isinstance(record, dict) and record.get("path") == path
                    and record.get("input_name") == other
                    and primary in _registration_keys(other, record)):
                return True
    return False


def _record(name, path, evidence):
    """Recheck the catalogue under lock. Never restore or overwrite a photo."""
    from sqlalchemy import or_, text, update

    from database import Artist, SessionLocal
    from repositories import artist_repo
    from services.line_production_save import begin_write

    conflict = "表記・登録履歴を確認"
    keys = _registration_keys(name, evidence)
    if not keys:
        return conflict
    with SessionLocal() as db:
        if begin_write(db, Artist) == "postgresql":
            # Overlapping official names must all be acquired in the same order.
            for spelling in sorted(keys):
                db.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:name))"),
                    {"name": "line-artist:" + spelling},
                )
        catalogue = artist_repo.list_artists(db, include_deleted=True)
        candidates = [a for a in catalogue if key(a.name) in keys]
        if candidates:
            if len(candidates) != 1 or candidates[0].name != name or candidates[0].is_deleted:
                return conflict
            if candidates[0].image_filename:
                return "既存画像を維持"
        if not evidence:
            return "保留（現行判定で確認した写真の根拠が必要です）"
        if _saved_alias_conflict(db, catalogue, name, evidence):
            return conflict
        if candidates:
            # An editor need not take the advisory lock. Only count an addition
            # if this statement actually claimed the still-empty, live row.
            claimed = db.execute(
                update(Artist)
                .where(
                    Artist.id == candidates[0].id,
                    Artist.name == name,
                    Artist.is_deleted.is_(False),
                    or_(Artist.image_filename.is_(None), Artist.image_filename == ""),
                )
                .values(image_filename=path)
                .execution_options(synchronize_session=False)
            )
            if claimed.rowcount != 1:
                current = artist_repo.get_artist(db, candidates[0].id)
                if current and current.name == name and not current.is_deleted and current.image_filename:
                    return "既存画像を維持"
                return conflict
            result = "写真追加"
        else:
            artist_repo.create_artist(db, name, path)
            result = "新規登録"
        db.commit()
        return result


@phase
def finish(settings, names, *, batch):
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
    progress = _progress(settings, names)
    remaining = set(progress["remaining"])
    counts = dict(registered=0,new=0,added=0,held=0,manual=0)
    held,done = [],[]
    category_only = 0
    by_name = {}
    for artist in catalog:
        by_name.setdefault(key(artist.name), []).append(artist)

    def candidate(n):
        items = by_name.get(key(n), [])
        conflict = bool(items) and (len(items)!=1 or items[0].is_deleted or items[0].name!=n)
        return (items[0] if items and not conflict else None), conflict

    # Network work only in workers. ORM sessions and writes stay on the caller.
    def validate(n):
        try:
            if settings[META].get(n, {}).get('storage_issue'):
                return n, (False, '保管画像が一致しないため再取得が必要です')
            return n, approved_path(n, settings['artist_photos'][n],
                                    settings[META].get(n), batch=batch)
        except Exception:
            return n, (False, web.RIGHTS_HOLD)

    pending = [n for n in names if available and n not in remaining and not candidate(n)[1]
               and str(settings.get("artist_photos", {}).get(n)).startswith("artist_research/")]
    with ThreadPoolExecutor(max_workers=4) as pool:
        approvals = dict(pool.map(validate, pending))
    for n in names:
        row = settings.get(META, {}).get(n)
        path = settings.get("artist_photos", {}).get(n)
        existing, conflict = candidate(n)
        if n in remaining:
            # A manual photo may already be usable while the event category
            # still needs discovery. Keep that status visible without writing.
            preserved = path or (existing.image_filename if existing else None)
            if available and not conflict and preserved and not str(preserved).startswith("artist_research/"):
                counts['registered' if existing and existing.image_filename else 'manual'] += 1
                category_only += 1
            continue
        reason = ''
        if not available:
            reason = '登録状況を再確認できないため保留しました。案件は保存済みです'
        elif conflict:
            reason = '表記・重複候補・削除済み登録を確認してください'
        elif path and not str(path).startswith('artist_research/'):
            counts['registered' if existing and existing.image_filename else 'manual'] += 1
            continue
        elif path:
            valid, reason = approvals[n]
            try: status = _record(n,path,row) if valid else '保留（'+reason+'）'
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
    if PROGRESS in settings:
        report.extend(_progress_lines(progress))
    if category_only:
        report.append(f'未調査のうち{category_only}組は種別のみ（登録済み・手動素材を維持）')
    if counts['manual']: report.append(f'手動素材　{counts["manual"]}組（共通一覧には未登録）')
    if held:
        report += ['','【確認が必要なアーティスト】']
        for i,(name,reason) in enumerate(held,1):
            report += [f'{i}. {name}',reason]
        if not remaining:
            report += ['','上記以外の処理は完了しています。']
    if done: report += ['','【登録・維持した素材】']+done
    return '\n'.join(report)[:3500]


@phase
def checked_photos(photos, records, *, batch):
    """Ignore unverified persisted automatic photos without changing saved data."""
    def check(entry):
        name, path = entry
        if not str(path).startswith('artist_research/'):
            return entry
        try:
            valid,_ = approved_path(name,path,(records or {}).get(name),batch=batch)
            if valid: return entry
        except Exception:
            LOG.warning('saved automatic photo held')
    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(entry for entry in pool.map(check, (photos or {}).items()) if entry)


def render_evidence_current(settings):
    from services.project_media import photos_current
    photos=(settings or {}).get('artist_photos') or {}
    return photos_current(photos, (settings or {}).get(META))


def review(result, overview, overrides=()):
    _review(result, overview, overrides)


def continue_review(result, overview, overrides=(), *, retry_failed=False):
    """Update the editable event and only our own warning after an owner command."""
    return _review(result, overview, overrides, continuing=True, retry_failed=retry_failed)


def _review(result, overview, overrides, *, continuing=False, retry_failed=False):
    if not enabled() or not isinstance(result, dict) or result.get("questions"):
        return ""
    event = result.get("event")
    if not isinstance(event, dict) or not event:
        return ""
    if continuing:
        outstanding = retryable_names if retry_failed else remaining_names
        if not outstanding(event):
            return ""

    # Retain timetable-only names for continuation without changing grid order.
    if result.get("parts"):
        grid = set(event.get("artists") or [])
        event["_timetable_artists"] = list(dict.fromkeys(
            r["artist"] for p in result["parts"] for r in p["rows"]
            if r.get("artist") and r["artist"] not in grid
        ))
    else:
        event.pop("_timetable_artists", None)

    if continuing:
        note = continue_research(event, overview, overrides, retry_failed=retry_failed)
    else:
        note = research(event, overview, overrides)
    if note:
        warnings = result.setdefault("warnings", [])
        previous = result.get("_artist_research_note")
        # Preserve unrelated warnings, including similar wording and later edits.
        if previous and previous in warnings:
            index = len(warnings) - 1 - warnings[::-1].index(previous)
            warnings[index] = note
        else:
            warnings.append(note)
        result["_artist_research_note"] = note
    return note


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
    explicit = explicit_kind(overview)
    if (not explicit and event.get('_event_type_source') != 'explicit'
            and draft.settings.get('_event_type_source') == 'explicit'):
        explicit = draft.flyer_settings.get('event_type')
    if explicit in LABEL:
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
