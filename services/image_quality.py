"""Reject known failure canvases at composition, storage and delivery boundaries."""

from io import BytesIO

from PIL import Image


def validate_output(image):
    """Validate a rendered image, never a background, logo or an artist asset."""
    if not isinstance(image, Image.Image):
        with Image.open(BytesIO(image), formats=("PNG",)) as decoded:
            if getattr(decoded, 'is_animated', False):
                raise ValueError("完成画像は静止画PNGにしてください。")
            validate_output(decoded)
        return
    if image.mode not in ("RGB", "RGBA"):
        image = image.convert("RGBA")
    bounds = image.getextrema()
    transparent = len(bounds) == 4 and bounds[3][1] == 0
    if transparent or any(
        all(pair == (value, value) for pair, value in zip(bounds, color))
        for color in ((255, 0, 0), (0, 0, 0), (255, 255, 255))
    ):
        raise ValueError("生成画像が単色または透明です。再生成してください。")


def current_pair(draft, images, package=None):
    """Check the entire reviewed pair before uploading either original or thumbnail."""
    from services import artist_automation, project_previews

    if not isinstance(images, dict) or set(images) != {'grid', 'tt'}:
        return False
    try:
        for blob in images.values():
            validate_output(blob)
        stamp = draft.flyer_settings.get(project_previews.KEY)
        if package is not None:
            project_previews.require_render_source(draft, package.get('rows', []))
            if isinstance(stamp, dict) and 'artwork' in stamp:
                if stamp['artwork'] != project_previews.artwork_source(package.get('background'), package.get('logo')):
                    return False
        return (project_previews.rendered_matches(images, draft.settings, stamp)
                and artist_automation.render_evidence_current(draft.settings))
    except (ValueError, OSError, AttributeError, TypeError, Image.DecompressionBombError):
        return False
