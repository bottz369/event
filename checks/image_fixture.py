"""Small valid native preview fixtures shared by transport tests."""
from io import BytesIO

from PIL import Image


def sample_png(color='navy'):
    buf = BytesIO()
    Image.new('RGB', (40, 50), color).save(buf, 'PNG')
    return buf.getvalue()


def preview_pair():
    return {'grid': sample_png(), 'tt': sample_png('teal')}
