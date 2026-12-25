"""Opt-in monitored image URLs. No static media mount or public storage redirects.

The token is a bearer capability. Before any exposure, disable request-path
logging for this route at the server, reverse proxy, ingress and APM layers.
These can independently capture the URL even if the handler logs no paths.
"""
import asyncio
from contextlib import asynccontextmanager
import logging

from fastapi import APIRouter, Response

from services import private_delivery


_LOG = logging.getLogger(__name__)
SWEEP_SECONDS = 60
_HEADERS = {
    'Cache-Control': 'private, no-store, max-age=0',
    'Referrer-Policy': 'no-referrer',
    'X-Content-Type-Options': 'nosniff',
    'X-Robots-Tag': 'noindex, noarchive',
}


@asynccontextmanager
async def _lifespan(app):
    if not private_delivery.configured():
        yield
        return

    async def sweep():
        while True:
            await asyncio.sleep(SWEEP_SECONDS)
            await asyncio.to_thread(private_delivery.collect)

    await asyncio.to_thread(private_delivery.collect)
    task = asyncio.create_task(sweep())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


router = APIRouter(lifespan=_lifespan)


@router.get('/delivery/{token}.png', include_in_schema=False)
def delivery_image(token: str):
    try:
        png = private_delivery.fetch(token)
    except Exception as exc:
        _LOG.warning('Private image unavailable (%s)', type(exc).__name__)
        return Response(status_code=503, headers=_HEADERS)
    if png is None:
        return Response(status_code=404, headers=_HEADERS)
    return Response(png, media_type='image/png', headers=_HEADERS)
