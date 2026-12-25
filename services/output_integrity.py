"""Proof of bytes read back from an exact generated object, never a user URL."""
from dataclasses import dataclass
from hashlib import sha256
from urllib.parse import urlsplit

import requests

from services.image_quality import validate_output


@dataclass(frozen=True)
class Png:
    size: int
    digest: bytes

    @classmethod
    def capture(cls, data):
        if not isinstance(data, bytes) or not data:
            raise ValueError('PNGデータがありません。')
        validate_output(data)  # PIL decodes the PNG, including the pixel data.
        return cls(len(data), sha256(data).digest())

    def matches(self, data):
        # Equal to the previously decoded PNG, so no second decompression.
        return isinstance(data, bytes) and len(data) == self.size and sha256(data).digest() == self.digest


def read_back(key, visible_url=None):
    from database import get_image_url

    url = get_image_url(key)
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.fragment or parsed.username:
        raise ValueError('保管先を確認できません。')
    if visible_url is not None and visible_url != url:
        raise ValueError('保存先が異なります。')
    response = requests.get(url, timeout=(3, 8), allow_redirects=False,
                            headers={'Cache-Control': 'no-cache, no-store'})
    if response.status_code != 200:
        raise ValueError('保管済み画像を取得できません。')
    return response.content
