"""Small valid native preview fixtures shared by transport tests."""
from io import BytesIO

from PIL import Image


def sample_png(color='navy'):
    buf = BytesIO()
    Image.new('RGB', (40, 50), color).save(buf, 'PNG')
    return buf.getvalue()


def preview_pair():
    return {'grid': sample_png(), 'tt': sample_png('teal')}


def memory_delivery(transport):
    """Model upload/read-back separately while keeping the Mock's failure control."""
    store = {}
    send = transport.upload_generated_png

    def put(data, pid, variant):
        if not send.return_value:
            return None
        target = send.return_value + '/' + variant
        store[target, pid, variant] = data
        return target
    send.side_effect = put
    transport.read_generated_png = lambda url, pid, name: store[url, pid, name]
    return transport
