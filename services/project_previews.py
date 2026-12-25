"""Small watermarked snapshots in existing project JSON; no rendering on browse."""
import base64
import hashlib
import io
import json
import logging
import re
import uuid
from datetime import datetime, timezone
from urllib.parse import urlencode

from PIL import Image, ImageDraw, ImageFont

from services import artist_automation, artist_web as web

KEY = '_project_preview'
_VERSION = 2
_REGENERATE = 'アー写の根拠または画像が変わりました。素材を確認してフライヤーを再生成してください。'
_LOG = logging.getLogger(__name__)


class OutputStorageError(ValueError):
    """Publication stopped before writing the project. Safe to retry."""


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _object(raw):
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, dict):
        raise ValueError('保存データを確認できません。')
    return raw


def source_signature(settings):
    """Bind the render to its photo overrides and the exact corresponding research rows."""
    settings = _object(settings)
    photos = settings.get('artist_photos', {})
    if not isinstance(photos, dict):
        raise ValueError(_REGENERATE)
    evidence = {}
    for name, path in photos.items():
        if not isinstance(name, str) or not isinstance(path, str):
            raise ValueError(_REGENERATE)
        if path.startswith('artist_research/'):
            record = _object(settings.get(artist_automation.META, {})).get(name)
            evidence[name] = _digest(record)
    signature = dict(photos=dict(photos), evidence=evidence, validator=web.VERSION if evidence else None)
    if evidence:
        # An old grant says nothing about which bytes the storage host sent.
        # Re-render automatic previews created before the byte-verification gate.
        signature['storage_check'] = 'sha256-v1'
    return signature


def sources_current(settings, signature, *, db=None):
    """Recheck automatic inputs at each publication boundary, never cache a grant."""
    try:
        settings = _object(settings)
        if signature != source_signature(settings):
            return False
        if not signature['evidence']:
            return True
        if db is not None:
            from services.project_media import photos_current
            return photos_current(signature['photos'], settings.get(artist_automation.META), db=db)
        return artist_automation.render_evidence_current(settings)
    except Exception:
        _LOG.warning('Could not revalidate preview sources')
        return False


def thumbnail(source):
    if isinstance(source, bytes):
        source = Image.open(io.BytesIO(source))
    image = source.convert('RGB')
    image.thumbnail((240, 300), Image.Resampling.LANCZOS)
    overlay = Image.new('RGBA', image.size)
    draw = ImageDraw.Draw(overlay)
    font = ImageFont.load_default(size=max(18, image.width // 8))
    text = 'preview'
    box = draw.textbbox((0, 0), text, font=font)
    x = (image.width - (box[2] - box[0])) // 2
    y = image.height // 2
    draw.rectangle((0, y - 5, image.width, y + box[3] + 5), fill=(0, 0, 0, 110))
    draw.text((x, y), text, font=font, fill=(255, 255, 255, 210))
    image = Image.alpha_composite(image.convert('RGBA'), overlay).convert('RGB')
    out = io.BytesIO()
    image.save(out, 'JPEG', quality=65, optimize=True)
    return base64.b64encode(out.getvalue()).decode('ascii')


def _png(source):
    if isinstance(source, bytes):
        with Image.open(io.BytesIO(source)) as image:
            if image.format != 'PNG':
                raise ValueError('原寸画像はPNGで保存してください。')
            image.verify()
        return source
    out = io.BytesIO()
    source.save(out, 'PNG')
    return out.getvalue()


def render_source(draft, rows):
    """Bind all editor inputs, including the selected background and logo IDs."""
    from dataclasses import asdict, is_dataclass
    data = asdict(draft) if is_dataclass(draft) else dict(vars(draft))
    data['flyer_settings'] = {k: v for k, v in data.get('flyer_settings', {}).items() if k != KEY}
    ordered = [asdict(r) if is_dataclass(r) else r for r in rows]
    raw = json.dumps([data, ordered], ensure_ascii=False, sort_keys=True, default=str, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _vertical_offsets(draft):
    return _digest({k: v for k, v in draft.flyer_settings.items() if k.endswith('_pos_y')})


def _stamp_layout(payload, draft):
    # Layout hints can only be used for a fresh draw. The complete source
    # fingerprint remains mandatory for saving or distributing existing bytes.
    payload['empty_subtitle_offsets'] = None if draft.subtitle else _vertical_offsets(draft)


def added_subtitle(draft, rows):
    """Recover the empty subtitle flow without discarding explicit offsets."""
    from copy import copy
    stamp = draft.flyer_settings.get(KEY)
    if not (draft.subtitle and isinstance(stamp, dict) and stamp.get('render_source')
            and _intact(stamp)):
        return False
    if 'empty_subtitle_offsets' in stamp:
        offsets = stamp['empty_subtitle_offsets']
        # A saved empty-subtitle layout can be remeasured using the edited
        # positions. The renderer only compensates for text flow and checks
        # collisions afterward. Keep unsaved/manual placements conservative.
        if not offsets:
            return False
        return (offsets == _vertical_offsets(draft)
                or bool(draft.id and stamp.get('project_id') == draft.id))
    # Previous previews did not record the separate placement hint.
    previous = copy(draft)
    previous.subtitle = ''
    if stamp['render_source'] == render_source(previous, rows):
        return True
    # Pre-existing saved projects have only a whole-draft fingerprint. A
    # matching saved generation can supply the original positions, never
    # permission to distribute the previous images with the edited text.
    if not draft.id or stamp.get('project_id') != draft.id:
        return False
    from services.production_update import load_target
    saved = load_target(draft.id)
    original = saved['draft']
    return (not original.subtitle and original.flyer_settings.get(KEY) == stamp
            and render_source(original, saved['rows']) == stamp['render_source'])


def removed_subtitle(draft):
    """Recover only the previous text for remeasurement of a saved layout."""
    stamp = draft.flyer_settings.get(KEY)
    if (draft.subtitle or not draft.id or not isinstance(stamp, dict)
            or stamp.get('project_id') != draft.id or not _intact(stamp)
            or stamp.get('empty_subtitle_offsets') is not None):
        return None
    from services.production_update import load_target
    saved = load_target(draft.id)
    original = saved['draft']
    if (original.subtitle and original.flyer_settings.get(KEY) == stamp
            and render_source(original, saved['rows']) == stamp.get('render_source')):
        return original.subtitle
    return None


def artwork_source(background, logo):
    return [hashlib.sha256(blob).hexdigest() if blob else None for blob in (background, logo)]


def package_source(package):
    """Freeze the live draft even for a legacy preview with no render stamp."""
    draft = package['draft']
    return (render_source(draft, package.get('rows', [])),
            *artwork_source(package.get('background'), package.get('logo')))


def require_render_source(draft, rows):
    stamp = draft.flyer_settings.get(KEY)
    if not isinstance(stamp, dict):
        return
    if 'render_source' in stamp:
        if _intact(stamp) and stamp['render_source'] == render_source(draft, rows):
            return
    elif 'project_id' in stamp:
        # A pre-upgrade saved preview can still be proved against its DB
        # generation. Never infer a render hash from the caller's edited draft.
        from services.production_update import load_target
        if _intact(stamp) and stamp['project_id'] == draft.id and draft.id:
            saved = load_target(draft.id)
            if (saved['revision'] == stamp.get('project_source')
                    and saved['draft'].flyer_settings.get(KEY) == stamp
                    and render_source(saved['draft'], saved['rows']) == render_source(draft, rows)):
                return
    else:
        return  # Unbound local previews still require PNG and photo verification.
    raise OutputStorageError('描画後に公演内容が変わりました。画像を再生成してください。')


def require_saved_generation(project, draft):
    """An old saved stamp cannot supersede a newer pair for the same revision."""
    previous = _object(project.flyer_json or '{}').get(KEY)
    incoming = draft.flyer_settings.get(KEY)
    if isinstance(incoming, dict) and 'project_id' in incoming:
        if incoming != previous or incoming['project_id'] != project.id:
            raise SourceChanged(_REGENERATE)
    elif previous is not None and incoming is None:
        raise SourceChanged(_REGENERATE)


def assign_uploaded_artwork(package, kind, asset_id):
    """Record the ID returned for the exact bytes just uploaded, never a replacement."""
    draft = package['draft']
    styles = draft.flyer_settings
    field = {'logo': 'logo_id', 'background': 'bg_id'}[kind]
    stamp = styles.get(KEY)
    if isinstance(stamp, dict) and 'project_id' in stamp:
        raise OutputStorageError('保存済みの素材が変わりました。画像を再生成してください。')
    if isinstance(stamp, dict) and 'render_source' in stamp:
        rows = package['rows']
        require_render_source(draft, rows)
        if (not package.get(kind) or type(asset_id) is not int or asset_id < 1
                or stamp.get('artwork') != artwork_source(package.get('background'), package.get('logo'))):
            raise OutputStorageError('背景またはロゴが変わりました。画像を再生成してください。')
        styles[field] = asset_id
        updated = {k: v for k, v in stamp.items() if k != 'checksum'}
        updated['render_source'] = render_source(draft, rows)
        updated['checksum'] = _digest(updated)
        styles[KEY] = updated
    else:
        styles[field] = asset_id


def require_assigned_artwork(package, kind, asset_id):
    """An existing/retry ID must be the one already associated with this render."""
    styles = package['draft'].flyer_settings
    field = {'logo': 'logo_id', 'background': 'bg_id'}[kind]
    if styles.get(field) == asset_id:
        return
    if KEY in styles:
        raise OutputStorageError('背景またはロゴの登録先が変わりました。再生成してください。')
    styles[field] = asset_id


def prepare_reviewed(draft, rows, images):
    """Publish a frozen copy only if the review still holds across storage I/O."""
    from copy import deepcopy
    frozen, ordered = deepcopy((draft, rows))
    require_render_source(frozen, ordered)
    payload = prepare_for_settings(images, frozen.settings, frozen.flyer_settings.get(KEY))
    if (render_source(draft, rows) != render_source(frozen, ordered)
            or draft.flyer_settings != frozen.flyer_settings):
        raise OutputStorageError('保存中に公演内容が変わりました。画像を再生成してください。')
    stamp = frozen.flyer_settings.get(KEY)
    if isinstance(stamp, dict) and 'artwork' in stamp:
        payload.pop('checksum')
        payload['artwork'] = stamp['artwork']
        payload['checksum'] = _digest(payload)
    return frozen, ordered, payload


def snapshot(images, settings=None, *, draft=None, rows=None, artwork=None):
    result = {}
    hashes = {}
    for kind in ('grid', 'tt'):
        if images.get(kind) is not None:
            try:
                blob = _png(images[kind])
                result[kind] = thumbnail(blob)
                hashes[kind] = hashlib.sha256(blob).hexdigest()
            except (OSError, ValueError, Image.DecompressionBombError):
                continue
    if not result:
        return None
    payload = dict(version=_VERSION, generated_at=datetime.now(timezone.utc).isoformat(),
                   images=result, png_sha256=hashes,
                   provenance=source_signature({} if settings is None else settings))
    if draft is not None:
        payload['render_source'] = render_source(draft, rows)
        _stamp_layout(payload, draft)
        if artwork is not None:
            payload['artwork'] = artwork
    payload['checksum'] = _digest(payload)
    return payload


def _intact(payload):
    return (payload.get('version') == _VERSION
            and payload.get('checksum') == _digest({k: v for k, v in payload.items() if k != 'checksum'}))


def _legacy(payload):
    return (payload.get('version', 1) == 1 and not payload.get('invalidated')
            and not {'provenance', 'checksum', 'png_sha256'}.intersection(payload))


def _manual_history(settings):
    """An empty record says nothing about how a v1 image was obtained."""
    from services.project_media import _valid_path
    photos = settings.get('artist_photos')
    return (artist_automation.META not in settings and isinstance(photos, dict)
            and bool(photos) and all(
                isinstance(name, str) and name.strip() and _valid_path(path)
                and not path.lower().startswith('artist_research/')
                for name, path in photos.items()))


def _authorized(value, settings, *, defer=False):
    """Return (payload, status) without modifying legacy files or their saved JSON."""
    try:
        data = _object(value or {})
        if KEY not in data:
            return {}, 'missing'
        payload = _object(data[KEY])
        if _legacy(payload):
            # A legacy filename alone says nothing about the photos it contains.
            # Only the gallery with an explicit, unambiguous manual record can use it.
            context = _object(settings)
            if not _manual_history(context):
                return {}, 'held'
            return payload, 'manual'
        if not _intact(payload):
            return {}, 'held'
        signature = payload['provenance']
        if settings is None and not signature['evidence']:
            settings = {'artist_photos': signature['photos']}
        context = _object(settings)
        if signature['evidence'] and defer:
            return {}, 'check' if signature == source_signature(context) else 'held'
        if sources_current(context, signature):
            return payload, 'current'
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    return {}, 'held'


def _decode(data):
    try:
        images = data.get('images', {})
        result = {}
        for kind in ('grid', 'tt'):
            raw = images.get(kind)
            if isinstance(raw, str) and len(raw) <= 120000:
                blob = base64.b64decode(raw, validate=True)
                with Image.open(io.BytesIO(blob)) as image:
                    if image.format == 'JPEG' and image.width <= 240 and image.height <= 300:
                        image.verify()
                        result[kind] = blob
        return result
    except (ValueError, TypeError, AttributeError, OSError, Image.DecompressionBombError):
        return {}


def decode(value, settings=None):
    return _decode(_authorized(value, settings)[0])


class SourceChanged(OutputStorageError):
    """Abandon the publication, including any URLs staged so far."""


def require_current(payload, settings, *, db=None):
    """Check again across I/O boundaries. A previously valid grant can expire."""
    if not _intact(payload) or not sources_current(settings, payload.get('provenance'), db=db):
        raise SourceChanged('アー写の利用条件または生成時の素材を確認できません。再生成してください。')


def prepare(images, settings=None):
    """Upload immutable original PNGs only on explicit generation/save, never browse."""
    return _prepare_originals(images, settings, staged=False)


def _prepare_originals(images, settings, *, staged):
    from database import upload_image_to_supabase
    from services import private_delivery
    from services.image_quality import validate_output
    if set(images) != {'grid', 'tt'} or any(images[k] is None for k in ('grid', 'tt')):
        raise ValueError('フライヤーセット2種が揃っていません。')
    # Check the entire pair before uploading even the first file.
    try:
        blobs = {kind: _png(images[kind]) for kind in ('grid', 'tt')}
        for blob in blobs.values():
            validate_output(blob)
    except (OSError, ValueError, TypeError, AttributeError, Image.DecompressionBombError) as exc:
        raise OutputStorageError('完成画像の検品に失敗しました。再生成してください。') from exc
    payload = snapshot(blobs, settings)
    if not payload or set(payload['images']) != set(blobs):
        raise OutputStorageError('プレビューを作成できません。再生成してください。')
    context = {} if settings is None else settings
    if not staged:
        require_current(payload, context)
    if private_delivery.configured():
        # A private deployment must never duplicate the bytes in the public
        # download bucket. Keep the watermarked DB preview for the editor.
        return payload
    originals = {}
    for kind in ('grid', 'tt'):
        filename = f"project_outputs/{payload['png_sha256'][kind]}/{kind}.png"
        stored = upload_image_to_supabase(io.BytesIO(blobs[kind]), filename)
        if not stored:
            raise OutputStorageError('ダウンロード用画像の保管に失敗しました。再度保存してください。')
        originals[kind] = stored
    for kind, path in originals.items():
        if path != f"project_outputs/{payload['png_sha256'][kind]}/{kind}.png":
            raise OutputStorageError('完成画像の保管先を確認できません。')
    if staged:
        from services.output_integrity import read_back
        for kind, path in originals.items():
            if read_back(path) != blobs[kind]:
                raise OutputStorageError('完成画像の保管内容が一致しません。')
    else:
        require_current(payload, context)
    payload['originals'] = originals
    payload['generation'] = uuid.uuid4().hex
    payload['png_bytes'] = {kind: len(blob) for kind, blob in blobs.items()}
    payload.pop('checksum')
    payload['checksum'] = _digest(payload)
    return payload


def rendered_matches(images, settings, rendered):
    """Check a cached render locally. Live source verification is a separate step."""
    try:
        signature = source_signature(settings)
        if rendered is None:
            return not signature['evidence']
        if not isinstance(rendered, dict):
            return False
        if _legacy(rendered):
            # A v1 thumbnail cannot authenticate full-size bytes supplied later.
            return False
        return (_intact(rendered) and rendered.get('provenance') == signature
                and rendered.get('png_sha256') == {
                    k: hashlib.sha256(v if isinstance(v, bytes) else _png(v)).hexdigest()
                    for k, v in images.items()})
    except (ValueError, TypeError, AttributeError, OSError):
        return False


def prepare_for_settings(images, settings, rendered=None):
    """Do not relabel a reviewed render with later settings or replacement PNGs."""
    if not rendered_matches(images, settings, rendered):
        raise OutputStorageError(_REGENERATE)
    settings = _object(settings)
    if not settings.get('artist_photos'):
        return prepare(images)
    return prepare(images, settings)


def _saved_source(db, project):
    """Use the same full source as private delivery. Never hash a failed read as zero rows."""
    from repositories import timetable_repo
    from services.production_update import fingerprint
    rows = timetable_repo.load_rows(db, project.id, strict=True)
    return fingerprint(project, rows)


def bind_project(payload, db, project):
    """Stamp the actual project and rows in the transaction publishing this pair."""
    project_id = project.id
    if (not _intact(payload) or 'project_id' in payload
            or ('originals' in payload and not payload.get('generation'))
            or type(project_id) is not int or project_id < 1):
        raise OutputStorageError('完成画像と公演を対応付けられません。')
    from repositories import timetable_repo
    from services.production_update import fingerprint, restore_draft
    db.flush()
    rows = timetable_repo.load_rows(db, project_id, strict=True)
    payload['project_id'] = project_id
    # Hash persisted rows before restoring transient grid numbers. The
    # editor stamp must reflect DB normalization, assigned IDs and tokens.
    payload['project_source'] = fingerprint(project, rows)
    restored = restore_draft(project, rows)
    payload['render_source'] = render_source(restored, rows)
    _stamp_layout(payload, restored)
    payload.pop('checksum')
    payload['checksum'] = _digest(payload)
    return payload


def _still_saved(payload, project_id, settings):
    """Read a new snapshot after all network work, including live rights verification."""
    from database import SessionLocal, TimetableProject
    with SessionLocal() as db:
        row = db.get(TimetableProject, project_id)
        if row is None or _object(row.flyer_json).get(KEY) != payload:
            return False
        saved = _object(row.settings_json or '{}')
        if _legacy(payload):
            return _manual_history(saved) and saved == _object(settings)
        return (payload.get('project_id') == project_id
                and payload.get('project_source') == _saved_source(db, row)
                and payload['provenance'] == source_signature(saved))


def _checked_links(payload, project_id, settings, images):
    """Read both originals, verify role, digest and derived JPEG, then publish together.

    Content-addressed public storage prevents application overwrites, not revocation
    of a URL already distributed. Never cache links or issue them for private media.
    """
    from database import get_image_url
    from services.output_integrity import read_back
    files = payload['originals']
    legacy = _legacy(payload)
    roles = set(files)
    if (type(project_id) is not int or project_id < 1 or not isinstance(files, dict)
            or roles != set(images) or roles != set(payload['images'])
            or roles != {'grid', 'tt'} and not (legacy and roles == {'grid'})):
        return {}
    if not legacy and (set(payload['png_sha256']) != roles or set(payload['png_bytes']) != roles
                       or not re.fullmatch('[a-f0-9]{32}', payload['generation'])
                       or payload.get('project_id') != project_id):
        return {}
    links = {}
    verified = []
    for kind, path in files.items():
        match = re.fullmatch(r'project_outputs/([a-f0-9]{64})/' + kind + r'\.png', path)
        if not match or not legacy and match[1] != payload['png_sha256'][kind]:
            return {}
        url = get_image_url(path)
        blob = read_back(path, url)
        if (not legacy and len(blob) != payload['png_bytes'][kind]
                or hashlib.sha256(blob).hexdigest() != match[1]
                or thumbnail(_png(blob)) != payload['images'][kind]):
            return {}
        verified.append((path, url, match[1]))
        links[kind] = url + '?' + urlencode({'download': f'flyer_{project_id}_{kind}.png'})
    # Validate both roles around the DB generation check. Public objects
    # cannot be locked, so bracket that check with independent full reads.
    def matches(items):
        return all(hashlib.sha256(read_back(path, url)).hexdigest() == expected
                   for path, url, expected in items)

    if not matches(reversed(verified)) or not _still_saved(payload, project_id, settings):
        return {}
    if not matches(verified):
        return {}
    if not legacy and payload['provenance']['evidence']:
        from services.project_media import photos_current
        if not photos_current(payload['provenance']['photos'], _object(settings).get(artist_automation.META)):
            return {}
    return links if _still_saved(payload, project_id, settings) else {}


def downloads(value, project_id, settings=None):
    """Use the gallery gate also for callers requesting only the URLs."""
    return preview_card(value, project_id, settings)['downloads']


def preview_card(value, project_id, settings, *, defer=False):
    from services import private_delivery
    payload, status = _authorized(value, settings, defer=defer)
    images = _decode(payload)
    links = {}
    if 'originals' not in payload and 'project_id' in payload:
        try:
            if type(project_id) is not int or not _still_saved(payload, project_id, settings):
                return dict(images={}, downloads={}, preview_status='held')
        except Exception:
            _LOG.warning('Preview source verification failed')
            return dict(images={}, downloads={}, preview_status='held')
    if 'originals' in payload:
        if defer:
            return dict(images={}, downloads={}, preview_status='check')
        try:
            if not private_delivery.configured():
                links = _checked_links(payload, project_id, settings, images)
        except Exception:
            _LOG.warning('Gallery pair verification failed')
        if not links:
            return dict(images={}, downloads={}, preview_status='held')
    return dict(images=images, downloads=links, preview_status=status)


def revision(project):
    """Fingerprint saved settings without generated metadata for safe one-time backfill."""
    data = {c.name: getattr(project, c.name) for c in project.__table__.columns}
    flyer = json.loads(data.get('flyer_json') or '{}')
    flyer.pop(KEY, None)
    data['flyer_json'] = flyer
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str, ensure_ascii=False).encode()).hexdigest()


class _DeliverySettings(dict):
    """Output intent resolved from the same transaction, never persisted."""
    grid_only = False


def delivery_source(project_id):
    """Read project and rows together. Release the connection before HTTP."""
    from database import SessionLocal
    from repositories import project_repo, timetable_repo
    from services.production_update import fingerprint
    with SessionLocal() as db:
        project = project_repo.get_project(db, project_id)
        if project is None:
            raise SourceChanged('対象の公演を確認できません。')
        rows = timetable_repo.load_rows(db, project_id, strict=True)
        settings = _DeliverySettings(_object(project.settings_json or '{}'))
        from services.free_flyer import KEY as free_key
        from models.event_format import options
        flyer = _object(project.flyer_json or '{}')
        # The editor revision intentionally excludes generated fields. Bind
        # private output separately, from this very same read of the project.
        settings.publication = _digest(flyer.get(KEY))
        settings.grid_only = (free_key in flyer
                              or not rows and not options(settings).get('enabled'))
        return fingerprint(project, rows), settings


def save(project_id, images, expected_revision=None, *, settings=None, expected_source=None, staged=False):
    """Atomically publish thumbnails + both stored originals after saved-project rendering."""
    from database import SessionLocal
    from repositories import project_repo
    db = SessionLocal()
    try:
        project = project_repo.get_project(db, project_id)
        changed = '生成後にプロジェクトが変更されたため保存を止めました。'
        if expected_revision is not None and (project is None or revision(project) != expected_revision):
            raise ValueError(changed)
        if project is None:
            return False
        raw = getattr(project, 'settings_json', None)
        try:
            saved = _object(raw if raw is not None else {})
        except ValueError as exc:
            raise OutputStorageError('保存済みの素材情報を確認できないため、画像を保管できません。') from exc
        if settings is not None and source_signature(settings) != source_signature(saved):
            raise ValueError(changed)
        before = _saved_source(db, project)
        if expected_source and before != expected_source:
            raise SourceChanged(changed)
        # Release the read transaction during verification and immutable uploads.
        db.rollback()
        # This path publishes a fresh DB render, not a cached production package.
        if staged and expected_source:
            # Called within a live-checked delivery. Both storage writes are
            # provisional until require_current below, inside the same transaction.
            payload = _prepare_originals(images, saved, staged=True)
        else:
            payload = prepare(images, saved) if saved.get('artist_photos') else prepare(images)
        db.refresh(project, with_for_update=True)
        if (getattr(project, 'settings_json', None) != raw
                or expected_revision is not None and revision(project) != expected_revision):
            raise ValueError(changed)
        data = json.loads(project.flyer_json or '{}')
        data[KEY] = bind_project(payload, db, project)
        if payload['project_source'] != before:
            raise SourceChanged(changed)
        project.flyer_json = json.dumps(data, ensure_ascii=False)
        require_current(payload, saved, db=db)
        db.commit()
        return payload
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
