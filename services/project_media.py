"""Project-local artist photos, scoped to one render (including nested renderers)."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import re

PHOTOS = ContextVar('project_artist_photos', default={})


def resolve(name, fallback=None):
    from models.artist import ArtistView
    path = PHOTOS.get().get(name)
    if not path:
        return fallback
    if not isinstance(path, str) or not re.fullmatch(r'[\w./ -]{1,500}\.(?:png|jpg|jpeg|webp)', path, re.I) or '..' in path or path.startswith('/'):
        raise ValueError('アー写の保管場所が不正です。')
    if fallback is not None:
        return ArtistView(fallback.id, name, path, False, 1.0, 0, 0,
                          is_comingsoon=bool(getattr(fallback,'is_comingsoon',False)))
    import hashlib
    return ArtistView(-int(hashlib.sha256((name+path).encode()).hexdigest()[:12], 16), name, path, False, 1.0, 0, 0)


@contextmanager
def context(photos):
    token = PHOTOS.set(photos or {})
    try:
        yield
    finally:
        PHOTOS.reset(token)


def draft_render(function):
    @wraps(function)
    def render(draft, *args, **kwargs):
        with context(draft.settings.get('artist_photos')):
            return function(draft, *args, **kwargs)
    return render


def render_with(photos, function, *args, **kwargs):
    with context(photos):
        return function(*args, **kwargs)


def pending_timetable(font_path):
    from PIL import Image, ImageDraw, ImageFont
    image=Image.new('RGBA',(2400,1200),'#071b15')
    ImageDraw.Draw(image).text((1200,600),'TIMETABLE COMING SOON',font=ImageFont.truetype(font_path,110),fill='white',anchor='mm')
    return image
