"""Stage image messages locally. No message escapes a failed publication."""
from hashlib import sha256
from uuid import uuid4

from services.image_quality import validate_output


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


def stage(transport, images, project_id, variants, current, *, automatic=False, finalize=None):
    """Bind originals to their checks and recheck after each external operation.

    variants maps a visible variant to its original/thumbnail storage names.
    A complete reviewed pair may have just one visible variant (no timetable).
    """
    originals = dict(images)
    marks = {k: sha256(v).digest() for k, v in originals.items()}
    for blob in originals.values():
        validate_output(blob)
    previews = {k: transport.build_preview_png(originals[k]) for k in variants}

    def check():
        if (images.keys() != marks.keys()
                or any(sha256(images[k]).digest() != mark for k, mark in marks.items())
                or not current()):
            raise DeliveryHeld(RECHECK)

    # Older, already shared LINE URLs must not resolve to an unconfirmed
    # automatic replacement on a later run. No URL is returned until check().
    suffix = '_' + uuid4().hex if automatic else ''
    staged = []
    check()
    for k, (name, preview) in variants.items():
        url = transport.upload_generated_png(originals[k], project_id, name + suffix)
        if not url:
            raise DeliveryHeld(UPLOAD)
        check()
        thumbnail = transport.upload_generated_png(previews[k], project_id, preview + suffix)
        if not thumbnail:
            raise DeliveryHeld(UPLOAD)
        staged.append(transport.build_image_message(url, thumbnail))
        check()
    if finalize is not None:
        finalize(originals)
        check()
    return staged
