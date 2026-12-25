"""Opt-in local delivery for one host, shared by its bot workers.

URLs are random bearer capabilities. Never serve the directory as static
content or log request paths. Only generated PNGs live in this store. Revoking
a batch commits independently of erasing it. Neither operation can reclaim
bytes already sent, copied or cached by a client, or old public storage URLs.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
from time import time

from PIL import Image

from services.image_quality import validate_output


STAGING_TTL = 15 * 60
URL_TTL = 60 * 60
_LOG = logging.getLogger(__name__)
_GRID = {'grid', 'grid_preview'}
_PAIR = _GRID | {'tt', 'tt_preview'}
_IEND = bytes.fromhex('00000000 49454e44 ae426082')  # empty closing chunk with its CRC


class DeliveryError(ValueError):
    """The images must not be handed off."""


def _config():
    directory = os.getenv('EVENT_DELIVERY_DIR')
    origin = os.getenv('EVENT_DELIVERY_ORIGIN')
    if directory is None and origin is None:
        return None
    matched = re.fullmatch(r'https://[a-zA-Z0-9][a-zA-Z0-9.-]*(?::([0-9]{1,5}))?/?', origin or '')
    if (not directory or not Path(directory).is_absolute() or not matched
            or not 1 <= int(matched.group(1) or 443) <= 65535):
        raise DeliveryError('Set both a private absolute EVENT_DELIVERY_DIR and HTTPS EVENT_DELIVERY_ORIGIN')
    return Path(directory) / 'event-delivery-v1', origin.rstrip('/')


def configured():
    """Only complete absence is OFF. Never silently fall back on a partial setup."""
    return _config() is not None


@contextmanager
def _db(*, write=False):
    config = _config()
    if not config:
        raise DeliveryError('Private image delivery disabled')
    directory, _ = config
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise DeliveryError('Unsafe delivery directory')
    path = directory / 'images.sqlite3'
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise DeliveryError('Unsafe delivery store')
    finally:
        os.close(fd)
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            PRAGMA foreign_keys=ON;
            PRAGMA secure_delete=ON;
            CREATE TABLE IF NOT EXISTS batches(
                serial INTEGER PRIMARY KEY AUTOINCREMENT, generation TEXT UNIQUE NOT NULL,
                project_id INTEGER NOT NULL, scope TEXT NOT NULL, version TEXT NOT NULL,
                gate TEXT NOT NULL, manifest TEXT NOT NULL,
                state TEXT NOT NULL, expires REAL NOT NULL);
            CREATE UNIQUE INDEX IF NOT EXISTS current_batch ON batches(scope) WHERE state='live';
            CREATE TABLE IF NOT EXISTS parts(
                generation TEXT REFERENCES batches(generation) ON DELETE CASCADE,
                role TEXT NOT NULL, token_hash TEXT UNIQUE NOT NULL, png BLOB NOT NULL,
                PRIMARY KEY(generation, role));
        """)
        with db:
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield db


def _hash(value):
    return sha256(value.encode()).hexdigest()


def _complete_png(blob):
    # Pillow verifies through the start of IEND. Check its length, CRC and
    # exact position too, including when another PNG was appended.
    offset = 8
    while offset + 12 <= len(blob):
        if blob[offset+4:offset+8] == b'IEND':
            return offset + 12 == len(blob) and blob.endswith(_IEND)
        offset += 12 + int.from_bytes(blob[offset:offset+4], 'big')
    return False


def validate_pair(data):
    """Validate every PNG and compare preview pixels to the actual LINE downscale."""
    expected = dict(data)
    if set(expected) not in (_GRID, _PAIR):
        raise DeliveryError('Incomplete delivery')
    for blob in expected.values():
        if not isinstance(blob, bytes) or not _complete_png(blob):
            raise DeliveryError('Expected complete PNG bytes')
        with Image.open(BytesIO(blob), formats=('PNG',)) as image:
            if image.is_animated:
                raise DeliveryError('Animated delivery image')
            image.verify()
    for role in ('grid', 'tt'):
        if role not in expected:
            continue
        with Image.open(BytesIO(expected[role])) as image, \
                Image.open(BytesIO(expected[role + '_preview'])) as preview:
            # Decode pixels once, before downscaling, including compressed data.
            validate_output(image)
            validate_output(preview)
            image.thumbnail((240, 240), Image.Resampling.LANCZOS)
            if image.size != preview.size or image.convert('RGBA') != preview.convert('RGBA'):
                raise DeliveryError('Mismatched preview')


def _gate(settings):
    from services import artist_automation, project_previews

    signature = project_previews.source_signature(settings)
    # Keep the minimal inputs needed for a fresh access decision on a draft.
    context = {'artist_photos': signature['photos']}
    if signature['evidence']:
        context[artist_automation.META] = {
            name: settings[artist_automation.META][name] for name in signature['evidence']}
    return json.dumps([context, signature])


def _bound_version(version, publication):
    # Old project tickets without a binding cannot prove their generation.
    return _hash(json.dumps([str(version), publication]))


def _current_project(batch):
    from services import project_previews as pp
    if not batch['project_id']:
        return True
    try:
        version, saved = pp.delivery_source(batch['project_id'])
        return _bound_version(version, getattr(saved, 'publication', None)) == batch['version']
    except pp.SourceChanged:
        return False


def begin(project_id, version, expected, scope, *, settings=None):
    """Use a stable project/session scope, independent of revision.

    Saved projects use delivery_source's fingerprint. Unsaved drafts pass
    project_id=0 and a revision. Pass the rendered settings for drafts with
    photo evidence, including pending edits based on an existing project.
    """
    from services import project_previews

    config = _config()
    if (not config or type(project_id) is not int or project_id < 0
            or not isinstance(scope, str) or not scope.strip()
            or not isinstance(version, (str, int)) or not str(version).strip()):
        raise DeliveryError('Missing delivery context')
    version = str(version)
    if project_id:
        latest, saved = project_previews.delivery_source(project_id)
        if latest != version:
            raise DeliveryError('Stale project')
        version = _bound_version(version, getattr(saved, 'publication', None))
        if settings is None:
            settings = saved
    gate = _gate({} if settings is None else settings)
    expected = dict(expected)
    validate_pair(expected)
    generation = secrets.token_hex(16)
    tokens = {role: secrets.token_hex(32) for role in expected}
    manifest = {role: [len(data), sha256(data).hexdigest(), _hash(tokens[role])]
                for role, data in expected.items()}
    with _db(write=True) as db:
        db.execute("""INSERT INTO batches(generation,project_id,scope,version,gate,manifest,state,expires)
                      VALUES(?,?,?,?,?,?,'staging',?)""",
                   (generation, project_id, _hash(scope), version, gate, json.dumps(manifest),
                    time() + STAGING_TTL))
    return Ticket(generation, config[1], tokens)


def _batch(db, generation, state):
    row = db.execute('SELECT * FROM batches WHERE generation=? AND state=? AND expires>?',
                     (generation, state, time())).fetchone()
    if row is None:
        raise DeliveryError('Unavailable delivery')
    return row


def _check(mark, data, token_hash):
    if not isinstance(data, bytes) or [len(data), sha256(data).hexdigest(), token_hash] != mark:
        raise DeliveryError('Unverified delivery content')


def _contents(db, batch, wanted=None):
    """Read back the entire set. Never serve one survivor of a damaged batch."""
    manifest = json.loads(batch['manifest'])
    if set(manifest) not in (_GRID, _PAIR):
        raise DeliveryError('Incomplete manifest')
    found = None
    for row in db.execute('SELECT * FROM parts WHERE generation=?', (batch['generation'],)):
        _check(manifest.pop(row['role'], None), row['png'], row['token_hash'])
        if row['token_hash'] == wanted:
            found = row['png']
    if manifest or (wanted and found is None):
        raise DeliveryError('Incomplete delivery')
    return found


def _purge(db):
    return db.execute("DELETE FROM batches WHERE state='revoked' OR expires<=?", (time(),)).rowcount


def collect():
    """Reclaim expired stages, expired links and durable retries, never external assets."""
    if not configured():
        return 0
    try:
        with _db(write=True) as db:
            return _purge(db)
    except (OSError, sqlite3.Error):
        _LOG.warning('Private delivery cleanup deferred until next sweep')
        return 0


def _revoke(column, value):
    if not configured():
        return 0
    with _db(write=True) as db:
        count = db.execute(f"UPDATE batches SET state='revoked' WHERE {column}=? AND state!='revoked'",
                           (value,)).rowcount
    collect()
    return count


def revoke_project(project_id):
    """Stop every current and in-progress generation for one saved project."""
    if type(project_id) is not int or project_id <= 0:
        raise DeliveryError('Use a session scope for unsaved drafts')
    return _revoke('project_id', project_id)


def revoke_scope(scope):
    return _revoke('scope', _hash(scope))


@dataclass(frozen=True)
class Ticket:
    generation: str
    _origin: str
    _tokens: dict = field(repr=False)

    @contextmanager
    def _staging(self, *, write=False):
        batch = None
        try:
            with _db(write=write) as db:
                batch = _batch(db, self.generation, 'staging')
                yield db, batch
        except Exception:
            if batch is not None:
                self.abort()
            raise

    def put(self, role, png):
        with self._staging(write=True) as (db, batch):
            token = self._tokens.get(role)
            if not token:
                raise DeliveryError('Unknown delivery role')
            key = _hash(token)
            _check(json.loads(batch['manifest']).get(role), png, key)
            db.execute('INSERT INTO parts VALUES(?,?,?,?)', (self.generation, role, key, png))
        return f'{self._origin}/delivery/{token}.png'

    def read(self, role):
        with self._staging() as (db, batch):
            row = db.execute('SELECT * FROM parts WHERE generation=? AND role=?',
                             (self.generation, role)).fetchone()
            if not row:
                raise DeliveryError('Missing delivery image')
            _check(json.loads(batch['manifest']).get(role), row['png'], row['token_hash'])
            return row['png']

    def commit(self, *, publication=None):
        with self._staging(write=True) as (db, batch):
            _contents(db, batch)
            version = batch['version']
            if publication is not None:
                # The project route stages before saving. Adopt only its own
                # committed image pair, never an arbitrary intervening save.
                from services import project_previews as pp
                manifest = json.loads(batch['manifest'])
                if (not isinstance(publication, dict) or not pp._intact(publication)
                        or publication.get('project_id') != batch['project_id']
                        or set(manifest) != _PAIR
                        or publication.get('png_sha256') != {k: manifest[k][1] for k in ('grid', 'tt')}):
                    raise DeliveryError('Saved output did not match the staged image pair')
                version = _bound_version(publication['project_source'], pp._digest(publication))
            # Only a successful newer commit supersedes older generations.
            # Include older stages so they can never win by finishing late.
            replaced = db.execute("""UPDATE batches SET state='revoked'
                                    WHERE scope=? AND serial<? AND state!='revoked'""",
                                  (batch['scope'], batch['serial'])).rowcount
            now = time()
            if batch['expires'] <= now:
                raise DeliveryError('Stage expired')
            db.execute("UPDATE batches SET state='live', expires=?, version=? WHERE generation=?",
                       (now + URL_TTL, version, self.generation))
        if replaced:
            collect()

    def abort(self):
        _revoke('generation', self.generation)

    def current(self):
        """Local publication check. The caller also checks its current source and revision."""
        if not configured():
            return False
        try:
            with _db() as db:
                batch = _batch(db, self.generation, 'live')
                _contents(db, batch)
            # Do not hold the delivery SQLite lock while reading the project.
            return _current_project(batch) and batch['expires'] > time()
        except (OSError, sqlite3.Error, ValueError):
            return False


def _allowed(batch):
    from services import project_previews as pp

    settings, signature = json.loads(batch['gate'])
    try:
        if not _current_project(batch):
            return False
        if not pp.sources_current(settings, signature):
            return False
        # No DB or delivery lock is held during potentially slow evidence checks.
        return _current_project(batch)
    except pp.SourceChanged:
        return False


def fetch(token):
    """Authorize a capability afresh at GET time, then check for racing revocations."""
    if not configured() or not re.fullmatch('[0-9a-f]{64}', token):
        return None
    key = _hash(token)
    with _db() as db:
        batch = db.execute("""SELECT batches.* FROM batches JOIN parts USING(generation)
                              WHERE token_hash=? AND state='live' AND expires>?""",
                           (key, time())).fetchone()
    if not batch:
        return None
    generation = batch['generation']
    try:
        if not _allowed(batch):
            raise DeliveryError('Delivery access withdrawn')
        with _db() as db:
            current = _batch(db, generation, 'live')
            if current != batch:
                raise DeliveryError('Delivery changed')
            png = _contents(db, current, key)
            if current['expires'] <= time():
                return None
            return png
    except DeliveryError:
        _revoke('generation', generation)
        return None
