"""Stage image messages locally. No message escapes a failed publication."""
from collections import OrderedDict
from hashlib import sha256
import re
from threading import Lock
from uuid import uuid4

# A delayed job must not overtake a newer generation, even if the project
# revision has not changed. Private delivery also enforces this on disk.
_active = OrderedDict()
_lock = Lock()


def invalidate(scope):
    from services import private_delivery
    with _lock:
        _active.pop(scope, None)
    if private_delivery.configured():
        private_delivery.revoke_scope(scope)


def _claim(scope, generation):
    with _lock:
        _active[scope] = generation
        _active.move_to_end(scope)
        if len(_active) > 512:
            _active.popitem(last=False)


def _latest(scope, generation):
    with _lock:
        return _active.get(scope) == generation


class DeliveryHeld(ValueError):
    """No partial pair or previously staged URL may be returned."""


RECHECK = 'アー写の利用条件または公演の変更を検出しました。画像の配布を保留しました。再生成してください。'
UPLOAD = '画像の送信準備に失敗しました。画像は配布していません。'


def photo_warnings(requested, package):
    """Describe placeholders on a fresh render, without exposing storage URLs."""
    notes = []
    actual = package['draft'].settings.get('artist_photos', {})
    held = [name for name, path in requested.settings.get('artist_photos', {}).items()
            if str(path).startswith('artist_research/') and name not in actual]
    if held:
        notes.append('利用条件・登録情報を再確認できず代替表示にしました。' + ' / '.join(held))
    mismatches = dict.fromkeys(f['name'] for f in package.get('failures', [])
                               if f.get('reason') == 'storage_hash_mismatch' and f.get('name'))
    if mismatches:
        notes.append('保管内容が一致しないため代替表示にしました。再取得してください。' + ' / '.join(mismatches))
    return notes


class _Candidate(dict):
    """A LINE dictionary plus a non-serializable, process-local publication guard."""

    def __init__(self, message, batch):
        super().__init__(message)
        self.batch = batch


def handoff(messages):
    """Last check before the transport. Never send a sliced or modified batch."""
    checked = list(messages)
    groups = {}
    detached = False
    for i, message in enumerate(checked):
        if isinstance(message, _Candidate):
            groups.setdefault(message.batch, []).append(i)
        elif isinstance(message, dict) and message.get('type') == 'image':
            # Serialized/cached copies no longer have a live authorization
            # closure. Never let such a copy bypass the last check.
            if any(re.search(r'/(?:delivery/|generated/\d+/flyer_(?!artist_crop_))',
                             str(message.get(key, '')))
                   for key in ('originalContentUrl', 'previewImageUrl')):
                detached = True
    try:
        if detached:
            raise DeliveryHeld(RECHECK)
        for batch, indexes in groups.items():
            if indexes[0] // 5 != indexes[-1] // 5 or not batch([checked[i] for i in indexes]):
                raise DeliveryHeld(RECHECK)
    except Exception:
        # Retire every candidate in this outgoing response. A later change
        # back to permissive terms must not resurrect a rejected generation.
        for batch in groups:
            batch.cancel()
        return [{'type': 'text', 'text': RECHECK}]
    return [dict(m) if isinstance(m, _Candidate) else m for m in checked]


def _cancel(ticket):
    if ticket:
        try:
            ticket.abort()
        except Exception:
            # A staged ticket cannot be read and has an independent expiry.
            import logging
            logging.getLogger(__name__).warning('Delivery cleanup pending')


def stage(transport, images, project_id, variants, current, *, automatic=False, finalize=None,
          local=None, version=None, settings=None, scope=None):
    """Keep all URLs local until every derivative, byte and source is checked."""
    from services import private_delivery
    from services.output_integrity import Png

    originals = dict(images)
    if set(variants) not in ({'grid'}, {'grid', 'tt'}) or not set(variants) <= originals.keys():
        raise DeliveryHeld(UPLOAD)
    scope = scope or f'project:{project_id}'
    marks = {k: sha256(v).digest() for k, v in originals.items()}
    suffix = '_' + uuid4().hex
    _claim(scope, suffix)
    data, names, urls = {}, {}, {}
    ticket = None

    def check_local():
        try:
            if (_latest(scope, suffix) and images.keys() == marks.keys()
                    and all(sha256(images[k]).digest() == mark for k, mark in marks.items())
                    and (local is None or local())):
                return
        except Exception as exc:
            raise DeliveryHeld(RECHECK) from exc
        raise DeliveryHeld(RECHECK)

    def check_live():
        check_local()
        try:
            valid = current()
        except Exception as exc:
            raise DeliveryHeld(RECHECK) from exc
        if not valid:
            raise DeliveryHeld(RECHECK)
        check_local()

    def readback(*, reverse=False):
        items = expected.items()
        for role, proof in (reversed(items) if reverse else items):
            raw = (ticket.read(role) if ticket else
                   transport.read_generated_png(urls[role], project_id, names[role]))
            if not proof.matches(raw):
                raise DeliveryHeld(UPLOAD)

    try:
        for kind, (original, thumb) in variants.items():
            data[kind] = originals[kind]
            data[kind + '_preview'] = transport.build_preview_png(originals[kind])
            names[kind] = original + suffix
            names[kind + '_preview'] = thumb + suffix
        # Independent decode and preview correspondence before the first write.
        private_delivery.validate_pair(data)
        expected = {role: Png.capture(blob) for role, blob in data.items()}
        check_live()
        if private_delivery.configured():
            ticket = private_delivery.begin(project_id, version, data, scope, settings=settings)
        for role, blob in data.items():
            url = (ticket.put(role, blob) if ticket else
                   transport.upload_generated_png(blob, project_id, names[role]))
            if not url or url in urls.values():
                raise DeliveryHeld(UPLOAD)
            urls[role] = url
            check_local()
            # Unsaved, public conversations have no DB commit check. Stop their
            # public writes immediately when the authorization changes.
            if automatic and not ticket and local is None:
                check_live()
        readback()
        check_local()
        published = None
        if finalize is not None:
            # Project save rechecks the entire source inside its transaction.
            published = finalize(originals)
            check_local()
            if not ticket:
                readback()
        messages = [transport.build_image_message(urls[k], urls[k + '_preview']) for k in variants]
        if any(m.get('type') != 'image' or m.get('originalContentUrl') != urls[k]
               or m.get('previewImageUrl') != urls[k + '_preview'] for k, m in zip(variants, messages)):
            raise DeliveryHeld(UPLOAD)
        check_live()
        if ticket:
            if isinstance(published, dict):
                ticket.commit(publication=published)
            else:
                ticket.commit()
            if not ticket.current():
                raise DeliveryHeld(RECHECK)
        check_local()

        def confirm(outgoing):
            if outgoing != messages:
                return False
            check_local()
            if ticket:
                if not ticket.current():
                    return False
            else:
                readback()
                # A later read can invalidate an earlier original or thumbnail.
                # Verify the whole outgoing generation again before release.
                readback(reverse=True)
                check_local()
                # Confirm the exact outgoing original/thumbnail generation
                # after the cross-check, then revalidate rights and revision.
                readback()
            check_live()
            return ticket is None or ticket.current()

        def retire():
            with _lock:
                if _active.get(scope) == suffix:
                    del _active[scope]
            _cancel(ticket)

        confirm.cancel = retire
        return [_Candidate(m, confirm) for m in messages]
    except DeliveryHeld:
        _cancel(ticket)
        raise
    except Exception as exc:
        from services import project_previews
        _cancel(ticket)
        if isinstance(exc, project_previews.SourceChanged):
            raise DeliveryHeld(RECHECK) from exc
        raise DeliveryHeld(UPLOAD) from exc
