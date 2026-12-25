"""Project-local artist photos, scoped to one render (including nested renderers)."""
from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import wraps
import hashlib
import logging
import re

from models.artist import ArtistView

logger = logging.getLogger(__name__)
_AUTO = 'artist_research/'
_PATH = re.compile(r'[\w./ -]{1,500}\.(?:png|jpg|jpeg|webp)', re.I)


@dataclass(frozen=True)
class _Render:
    requested: dict
    records: dict
    photos: dict
    held: frozenset
    catalogue: dict | None


_CURRENT = ContextVar('project_media', default=None)


def _valid_path(path):
    return (isinstance(path, str) and _PATH.fullmatch(path)
            and '..' not in path and not {'', '.'}.intersection(path.split('/')))


def unique_artists(artists):
    """Index only exact, live singletons. Deleted names count as conflicts."""
    counts = Counter(a.name for a in artists)
    return {a.name: a for a in artists if counts[a.name] == 1 and not a.is_deleted}


def _automatic_catalogue(automatic, records, held):
    """Check for catalogue conflicts *before* fetching automatic material.

    A new act may have no registration yet. A previous registration may have
    changed or gained a namesake since staging. Normalization only vetoes a
    match, it never selects a different catalogue spelling.
    """
    from services import artist_service
    from services.production_normalization import key

    catalogue = artist_service.list_artists(include_deleted=True)
    groups = defaultdict(list)
    for artist in catalogue:
        groups[key(artist.name)].append(artist)
    for name in automatic:
        aliases = records[name].get('identity_aliases') or []
        if not isinstance(aliases, list) or any(not isinstance(n, str) for n in aliases):
            held.add(name)
            continue
        spellings = {key(name), key(records[name].get('identity_name') or name), *aliases}
        candidates = [a for spelling in spellings for a in groups[spelling]]
        if (len(candidates) > 1 or any(a.is_deleted for a in candidates)
                or any(a.name != name for a in groups[key(name)])):
            held.add(name)
    return unique_artists(catalogue)


def _prepare(photos, records):
    from services import artist_automation, artist_web

    held = set()
    for name, record in records.items():
        if not isinstance(record, dict) or not record.get('pending'):
            continue
        # Research of an already registered manual photo only asks for a
        # category. Its default rights message is not a hold on that photo.
        if (record['pending'] == artist_web.RIGHTS_HOLD and record.get('identity_name')
                and not record.get('photo') and not record.get('path') and name not in photos):
            continue
        held.add(name)

    manual, automatic = {}, {}
    for name, path in photos.items():
        if not _valid_path(path):
            logger.warning("Invalid project photo held for %r", name)
            held.add(name)
        elif not path.startswith(_AUTO):
            manual[name] = path
            held.discard(name)
        elif name in held or not isinstance(records.get(name), dict):
            held.add(name)
        else:
            automatic[name] = path

    catalogue = None
    if automatic:
        catalogue = _automatic_catalogue(automatic, records, held)
        automatic = {n: p for n, p in automatic.items() if n not in held}
    checked = artist_automation.checked_photos(automatic, records) if automatic else {}
    held.update(automatic.keys() - checked.keys())
    return _Render(photos, records, {**manual, **checked}, frozenset(held), catalogue)


def photos_current(photos, records):
    """Check publication against fresh evidence and catalogue state, even mid-render."""
    try:
        return _prepare(photos, records or {}).photos == photos
    except Exception:
        logger.warning("Could not revalidate artist photos for publication")
        return False


def catalogue_for_render():
    current = _CURRENT.get()
    return current.catalogue if current else None


def resolve(name, fallback=None, *, ambiguous=False):
    """Return an immutable display value. Never modify an ORM or a saved crop."""
    if fallback is not None and not isinstance(fallback, ArtistView):
        from repositories.artist_repo import _to_view
        fallback = _to_view(fallback)
    if fallback is not None and fallback.is_comingsoon:
        return replace(fallback, name='comingsoon', image_filename=None)

    current = _CURRENT.get()
    path = current.photos.get(name) if current else None
    if fallback is not None and (ambiguous or fallback.name != name or fallback.is_deleted):
        if not path or path.startswith(_AUTO):
            return replace(fallback, name=name, image_filename=None)
        fallback = None
    if path:
        aid = fallback.id if fallback is not None and fallback.id is not None else -int(
            hashlib.sha256((name + path).encode()).hexdigest()[:12], 16)
        return ArtistView(aid, name, path, False, 1.0, 0, 0)
    if fallback is not None and ((current and name in current.held)
                                 or str(fallback.image_filename or '').startswith(_AUTO)):
        return replace(fallback, image_filename=None)
    return fallback


def resolve_grid(artists):
    """Direct grid callers can supply raw catalogue rows as well as resolved slots."""
    artists = list(artists)
    candidates = defaultdict(set)
    for artist in artists:
        candidates[artist.name].add(artist.id)
    return [resolve(a.name, a, ambiguous=len(candidates[a.name]) > 1) for a in artists]


def photo_url(artist, get_url, failures=None):
    """A bad storage key affects this artist only, before the worker pool."""
    if not artist.image_filename or getattr(artist, 'is_comingsoon', False):
        return None
    try:
        return get_url(artist.image_filename)
    except Exception:
        logger.warning("Photo URL unavailable for %r", artist.name, exc_info=True)
        if failures is not None:
            failures.append(dict(kind='artist_photo', name=artist.name,
                                 url=None, reason='url_failed'))
        return None


@contextmanager
def context(photos, research=None):
    """Share decisions only within the same render and identical evidence."""
    photos = photos if isinstance(photos, dict) else {}
    records = research if isinstance(research, dict) else {}
    current = _CURRENT.get()
    if current and records == current.records and photos in (current.requested, current.photos):
        yield dict(current.photos)
        return
    state = _prepare(deepcopy(photos), deepcopy(records))
    token = _CURRENT.set(state)
    try:
        yield dict(state.photos)
    finally:
        _CURRENT.reset(token)


def render_context(settings):
    settings = settings or {}
    return context(settings.get('artist_photos'), settings.get('artist_research_v1'))


def draft_render(function):
    @wraps(function)
    def render(draft, *args, **kwargs):
        with render_context(draft.settings) as photos:
            safe = deepcopy(draft)
            if 'artist_photos' in safe.settings:
                safe.settings['artist_photos'] = photos
            return function(safe, *args, **kwargs)
    return render


def render_with(settings, function, *args, **kwargs):
    with render_context(settings):
        return function(*args, **kwargs)


def pending_timetable(font_path):
    from PIL import Image, ImageDraw, ImageFont
    image=Image.new('RGBA',(2400,1200),'#071b15')
    ImageDraw.Draw(image).text((1200,600),'TIMETABLE COMING SOON',font=ImageFont.truetype(font_path,110),fill='white',anchor='mm')
    return image
