"""Encrypted owner-bound LINE drafts in existing Storage; no local disk or schema.

The image bucket is public. Only authenticated Fernet ciphertext is uploaded here.
Keys are derived with HKDF from the server's channel secret, never from a LINE ID.
"""
import base64
from dataclasses import asdict, is_dataclass
import datetime as dt
import hashlib
import hmac
import json
import time
import zlib

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

def _bucket():
    from services.intake_draft_store import _bucket as configured_bucket
    return configured_bucket()

TTL = 30 * 24 * 3600
MAX_BYTES = 32 * 1024 * 1024


class StoreUnavailable(ValueError):
    pass


def owner_key(user, secret):
    return hmac.new(secret.encode(), b'line-production-owner-v1:' + user.encode(), hashlib.sha256).hexdigest()


def _cipher(owner, secret, slot='draft'):
    if slot not in ('draft','queue'):raise ValueError('下書きの保存先が不正です。')
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=bytes.fromhex(owner),
               info=('line-production-state-v1:'+slot).encode()).derive(secret.encode())
    return Fernet(base64.urlsafe_b64encode(key))


def _encode(value):
    if isinstance(value, bytes):
        return {'@bytes': base64.b64encode(value).decode()}
    if isinstance(value, dt.date):
        return {'@date': value.isoformat()}
    if is_dataclass(value):
        return {'@type': type(value).__name__, 'value': _encode(asdict(value))}
    if isinstance(value, dict):
        return {k: _encode(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_encode(v) for v in value]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise ValueError('下書きに保存できない形式が含まれています。')


def _decode(value):
    if isinstance(value, list):
        return [_decode(v) for v in value]
    if not isinstance(value, dict):
        return value
    if set(value) == {'@bytes'}:
        return base64.b64decode(value['@bytes'], validate=True)
    if set(value) == {'@date'}:
        return dt.date.fromisoformat(value['@date'])
    if set(value) == {'@type', 'value'}:
        from models import ProjectDraft, TimetableRowDraft, TicketDraft, FreeTextDraft
        allowed = {c.__name__: c for c in (ProjectDraft, TimetableRowDraft, TicketDraft, FreeTextDraft)}
        kind = value['@type']
        if kind not in allowed:
            raise ValueError('下書きの種類が不正です。')
        data = _decode(value['value'])
        if kind == 'ProjectDraft':
            data['tickets'] = [TicketDraft.from_dict(t) for t in data.get('tickets', [])]
            data['free_texts'] = [FreeTextDraft.from_dict(t) for t in data.get('free_texts', [])]
        return allowed[kind](**data)
    return {k: _decode(v) for k, v in value.items()}


def save(owner, secret, state, slot='draft'):
    data = json.dumps({'version': 1, 'at': time.time(), 'owner': owner, 'state': _encode(state)},
                      ensure_ascii=False, allow_nan=False).encode()
    if len(data) > MAX_BYTES:
        raise StoreUnavailable('下書きの容量上限です。画像を縮小するか、別の案件として開始してください。')
    encrypted = _cipher(owner, secret, slot).encrypt(zlib.compress(data))
    suffix='' if slot=='draft' else '.queue'
    try:
        _bucket().upload(path=f'bot/production_v1/{owner}{suffix}.bin', file=encrypted,
                         file_options={'content-type': 'application/octet-stream', 'upsert': 'true'})
    except Exception as exc:
        raise StoreUnavailable('クラウドに下書きを保存できないため処理を止めました。少し待って再送してください。') from exc


def load(owner, secret, slot='draft'):
    cipher=_cipher(owner,secret,slot)
    suffix='' if slot=='draft' else '.queue'
    try:
        raw = _bucket().download(f'bot/production_v1/{owner}{suffix}.bin')
    except Exception as exc:
        # An outage must never masquerade as an empty draft and overwrite history.
        code = str(getattr(exc, 'status', '') or getattr(exc, 'status_code', ''))
        if code == '404' or 'not_found' in str(getattr(exc, 'code', '')).lower():
            return None
        raise StoreUnavailable('クラウドの下書きを確認できません。少し待って再送してください。') from exc
    try:
        if len(raw) > MAX_BYTES * 2:
            raise ValueError()
        packed = cipher.decrypt(bytes(raw))
        inflater = zlib.decompressobj()
        plain = inflater.decompress(packed, MAX_BYTES + 1)
        if len(plain) > MAX_BYTES or not inflater.eof:
            raise ValueError()
        doc = json.loads(plain)
        if doc['owner'] != owner or doc['version'] != 1:
            raise ValueError()
        if time.time() - float(doc['at']) > TTL:
            return None
        return _decode(doc['state'])
    except Exception as exc:
        raise StoreUnavailable('保存した下書きを開けません。管理者にご連絡ください。') from exc
