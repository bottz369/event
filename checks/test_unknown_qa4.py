"""Independent new fixture tests, fictional 2025 shows; no network/storage."""
from unittest.mock import Mock
import pytest

from checks.test_artist_automation import database_mock, offline, photo
from checks.test_artist_evidence import NAME, URL, PHOTO, evidence, page_html, saved_flow
from checks.test_preview_provenance import PAIR, png, verified
from checks.test_delivery_qa3 import call, count, save_to, transport
from services import artist_automation as auto, artist_web as web, project_previews as pp
from services.artist_evidence import EvidencePage

GRANT = 'アー写はイベント告知に使用可能です。'
CARD = f'<figure><img src="{PHOTO}" alt="{NAME} 集合アー写"><p>{GRANT}</p></figure>'
OTHER = '架空燈組'

# Explicit contradictions in separate paragraphs on the same official page.
NEW_DENIALS = (
    ('flier-japanese', '公演のフライヤーやポスターには載せないでください。'),
    ('canceled-ok', '先ほどのOKはなかったことにしてください。'),
    ('agreement-null', 'これまでの取り決めは効力を失いました。'),
    ('prior-understanding', 'この度、先の了解は反故とさせていただきます。'),
    ('old-policy-invalid', '本日の更新により当初の取り決めは有効ではなくなりました。'),
    ('members-only', '今後のお取り扱いは関係者の方のみとさせて頂きます。'),
    ('view-only', '閲覧のみに留めていただきます。'),
    ('editorial-en', 'Press photos: For editorial use only.'),
    ('promotion-en', 'No social media or event promotion use.'),
    ('written-en', 'Photo use requires written permission from our management.'),
    ('credit-en', 'All photos must be credited to QA Fictional Studio.'),
    ('crop-en', 'No cropping, resizing or alteration.'),
    ('license-en', 'The earlier license is no longer in effect.'),
    ('new-policy-en', 'New policy: do not publish the images.'),
    ('expiry-en', 'Licensed until 1 January 2024.'),
    ('redistribute-en', 'All rights reserved. This photograph is not for redistribution.'),
    ('revoked-en', 'Permission for this photograph has been revoked.'),
)
NORMAL = (
    ('unrelated-ticket', '<aside>チケットの販売は終了しました。</aside>'),
    ('separate-logo', '<figure><img src="https://artist.invalid/logo.png" alt="ロゴ"><p>ロゴには別途審査が必要です。</p></figure>'),
    ('another-photo', '<figure><img src="https://artist.invalid/another.jpg" alt="架空月組 アー写"><p>利用には書面が必要です。</p></figure>'),
    ('profile', '<p>架空スターは女性アイドルグループです。</p>'),
    ('no-credit', '<p>クレジット表記は不要です。</p>'),
    ('no-contact', '<p>事前のご連絡は必要ありません。</p>'),
)

def page(extra):
    return f'<title>{NAME}公式サイト</title><main><p>{NAME}は女性アイドルグループです。</p>{CARD}{extra}</main>'

@pytest.mark.parametrize('label,notice', NEW_DENIALS, ids=[x[0] for x in NEW_DENIALS])
def test_new_denial(label, notice):
    parsed = EvidencePage(URL, page(f'<aside><p>{notice}</p></aside>'))
    assert parsed.image_reason(NAME, PHOTO, GRANT), label

@pytest.mark.parametrize('label,extra', NORMAL, ids=[x[0] for x in NORMAL])
def test_new_normal(label, extra):
    parsed=EvidencePage(URL,page(extra))
    assert not parsed.image_reason(NAME,PHOTO,GRANT), label

@pytest.mark.parametrize('label,notice', [NEW_DENIALS[i] for i in (0,1,9,16)], ids=['flier-japanese','canceled-ok','written-en','revoked-en'])
def test_new_denial_no_registration(monkeypatch, database_mock, label, notice):
    source = page(f'<aside><p>{notice}</p></aside>')
    monkeypatch.setattr(web,'discover',lambda names:{NAME:evidence()})
    monkeypatch.setattr(web,'fetch',lambda _url,image=False: photo() if image else source.encode())
    _, settings, report, registered = saved_flow(database_mock,[NAME])
    assert registered == 0 and NAME not in settings['artist_photos'], (label, registered, report)

@pytest.mark.parametrize('phase', ['before','upload1','upload3','after-stage'])
@pytest.mark.parametrize('notice',[NEW_DENIALS[0][1],NEW_DENIALS[16][1]],ids=['flier-japanese','revoked-en'])
def test_new_withdrawal_no_reply(monkeypatch, database_mock, verified, transport, phase, notice):
    from bot.image_delivery import handoff
    settings, source = verified
    def withdraw():
        source['html'] = page_html().replace('</main>', '<aside><p>'+notice+'</p></aside></main>')
    def upload(file, key):
        transport[key] = file.getvalue()
        if phase == 'upload1' and len(transport) == 1 or phase == 'upload3' and len(transport) == 3:
            withdraw()
        return key
    monkeypatch.setattr(database_mock,'upload_image_to_supabase',upload)
    if phase == 'before':
        withdraw()
    staged = call(monkeypatch,'flyer',settings)
    if phase == 'after-stage':
        assert count(staged) == 2
        withdraw()
    reply = handoff(staged)
    assert count(reply) == 0, (phase, len(transport), count(reply))

@pytest.mark.parametrize('issue',['changed','missing','mixed'])
def test_gallery_download_bytes_are_checked(monkeypatch,database_mock,verified,issue):
    settings, source = verified
    objects = {}
    def put(file,key):
        objects[key]=file.getvalue()
        return key
    monkeypatch.setattr(database_mock,'upload_image_to_supabase',put)
    monkeypatch.setattr(database_mock,'get_image_url',lambda key:'https://qa4store.invalid/'+key)
    from services import output_integrity
    def get(url,**kwargs):
        key=url.removeprefix('https://qa4store.invalid/').split('?')[0]
        return Mock(status_code=200 if key in objects else 404,content=objects.get(key,b''))
    monkeypatch.setattr(output_integrity.requests,'get',get)
    payload=pp.prepare_for_settings(PAIR,settings,pp.snapshot(PAIR,settings))
    key=payload['originals']['grid']
    if issue=='changed': objects[key]=png('pink')
    if issue=='missing': del objects[key]
    if issue=='mixed': objects[key]=objects[payload['originals']['tt']]
    card=pp.preview_card({pp.KEY:payload},2025,settings)
    assert not card['downloads'], (issue,list(card['downloads']))
