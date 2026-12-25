"""Fictional 2025 press pages and isolated registration. No network or storage."""
import json
from unittest.mock import MagicMock, Mock

import pytest

from checks.test_artist_automation import database_mock, offline, photo
from checks.test_artist_evidence import NAME, URL, PHOTO, evidence, page_html, saved_flow
from services import artist_automation as auto
from services import artist_web as web
from services.artist_evidence import EvidencePage


GRANT = 'アー写はイベント告知に使用可能です。'
IMAGE = f'<img src="{PHOTO}" alt="{NAME} 集合アー写">'
CARD = f'<figure>{IMAGE}<p>{GRANT}</p></figure>'
DENIALS = (
    '本日をもって先の許諾を破棄します。',
    '現在この画像は使用できなくなりました。',
    'この素材の利用は許されません。',
    '本画像の使用は一切おやめください。',
    'ご利用には弊社の書面による同意が必要です。',
    '掲載する場合は必ず弊社の審査を受けてください。',
    '加工は厳禁です。',
    '写真の有効期日は2024年12月31日です。',
    '掲載前に所定の手続きを済ませてください。',
    'この写真の被写体は架空月組です。',
    '上記は架空月組の写真についてのご案内です。',
    '本日付で本画像の掲載受付を締め切りました。',
)
UNCONDITIONAL = (
    (GRANT, '事前の申請は一切必要ありません。'),
    ('イベント告知に本アーティスト写真をお使いください。', ''),
    ('本アー写はイベント告知への使用OKです。', ''),
    (GRANT, '告知解禁日や掲載期限はありません。'),
)
CONDITIONAL = (
    '申請が不要ではありません。',
    '掲載期限はありませんが事前承諾が必要です。',
    '使用可能ですが加工は禁止です。',
    '使用OKですがクレジット表記が必要です。',
)


def decision(body, grant=GRANT):
    page = EvidencePage(URL, f'<title>{NAME}公式サイト</title><main>{body}</main>')
    reason = page.image_reason(NAME, PHOTO, grant)
    assert web.verified_photo(evidence(grant=grant), page) == (None if reason else PHOTO)
    return reason


@pytest.mark.parametrize('grant,extra,accept', [
    *((GRANT, line, False) for line in DENIALS + CONDITIONAL),
    *((grant, line, True) for grant, line in UNCONDITIONAL),
])
def test_scoped_registration(monkeypatch, database_mock, grant, extra, accept):
    """Only the permission is quoted. A hold cannot spill over to another act."""
    other = '架空燈組'
    other_url = URL + '/other'
    sources = {
        NAME: evidence(grant=grant),
        other: dict(evidence(other), source=other_url, photo_page=other_url,
                    photo_url=PHOTO.replace('group', 'other')),
    }
    pages = {
        URL: page_html(grant=grant + extra),
        other_url: page_html(other).replace('group.jpg', 'other.jpg'),
    }
    monkeypatch.setattr(web, 'discover', lambda names: {n: dict(sources[n]) for n in names})
    monkeypatch.setattr(web, 'fetch', lambda url, image=False: photo() if image else pages[url].encode())
    _, settings, report, count = saved_flow(database_mock, [NAME, other])
    expected = {other, NAME} if accept else {other}
    assert set(settings['artist_photos']) == expected
    assert count == len(expected)
    with database_mock.SessionLocal() as db:
        assert {row.name for row in db.query(database_mock.Artist)} == expected
    if not accept:
        reason = settings[auto.META][NAME]['pending']
        assert reason in (web.PHOTO_HOLD, web.RIGHTS_HOLD)
        assert reason in report and NAME in report and '確認保留　1組' in report


@pytest.mark.parametrize('notice', DENIALS + CONDITIONAL + (
    '従来の承諾は白紙に戻します。', '配布は当面見合わせることになりました。',
    '発行元と書面を取り交わした方に限りご提供いたします。',
    '色調補正や左右反転などの編集は別途協議となります。',
    '弊社広報室の審査を経た後にお使いください。',
    '主催者には掲載前に校正刷りをご提出いただきます。',
    '許可の範囲は紙媒体に留まります。', '利用可能なのは電子チラシ以外です。',
    '画像の解禁は2025年12月1日正午を予定しています。',
    '上記の許可は架空月組の宣材写真を対象としています。',
    '本画像に写っているのは架空月組です。', '掲載画像は写真Ｂのものです。',
    '事前の申請は一切必要ありませんが、校正の手続きは別です。',
    '告知解禁日や掲載期限はありませんが掲載前に提出願います。',
    '許諾はありません。', '本画像の利用はＯＫとは言えません。',
    '要連絡', '要相談', '許可の対象はロゴです。', 'ロゴ以外の加工は禁止です。',
    'この写真に写っているのは架空月組のメンバーです。', 'こちらは架空月組を撮影したものです。',
    'この画像を使うことは出来ません。', 'チケットなどへの印刷は厳禁です。',
    'チケットやチラシへの複製は認めません。', '写真を使う場合は弊社へ見本をお送り願います。',
    'この一枚には別の契約が適用されます。', '今後は一律お受けしておりません。',
    '本素材を使えるのは会員に限られます。', '各社の法務担当の確認を経ること。',
    '前記のとおりではなく別の写真の説明です。',
))
@pytest.mark.parametrize('before', [True, False])
def test_separate_paragraph_cannot_be_omitted_from_the_review(notice, before):
    separate = f'<aside><p>{notice}</p></aside>'
    assert decision(separate + CARD if before else CARD + separate)


@pytest.mark.parametrize('body', [
    CARD.replace(GRANT, GRANT + '原寸のままお使い願います。'),
    CARD.replace(GRANT, '原寸のままお使い願います。' + GRANT),
    CARD.replace('</figure>', '<p>原寸のままお使い願います。</p></figure>'),
    CARD.replace('</figure>', '<p>左右反転は別途協議といたします。</p></figure>'),
    CARD + '<section><h2>写真利用規約</h2><p>原寸のままお使い願います。</p></section>',
    CARD + '<section><h2>告知解禁日</h2><p>2025年12月31日</p></section>',
    CARD + '<footer><img src="logo.png" alt="ロゴ"><p>先の<strong>許諾</strong>は白紙とします。</p></footer>',
    CARD + '<aside><h2>お知らせ</h2><p>この写真の被写体は架空月組です。</p></aside>',
    CARD + '<aside><h2>お知らせ</h2><p>上記は架空月組の写真についてのご案内です。</p></aside>',
    CARD + '<aside><p>上記はロゴについての案内です。</p></aside>',
    CARD + '<p>架空月組のアー写はイベント告知に使用可能です。</p>',
    CARD.replace(IMAGE, '<p>写真A</p>' + IMAGE) + '<h2>写真Bの利用条件</h2>',
    CARD + '<p><a href="/terms.pdf">写真利用規約</a></p>',
    CARD + '<h2><a href="/terms">アー写使用条件</a></h2>',
    CARD + '<div><img src="logo.png" alt="ロゴ"><h2>画像の掲載条件</h2><p>使用は一切おやめください。</p></div>',
    CARD + '<p>許可されているのはロゴです。</p>',
    CARD + '<figure><img src="logo.png" alt="ロゴ"><p>上記の使用許諾は撤回します。</p></figure>',
    CARD.replace('<img ', '<img aria-label="架空月組の写真" '),
    CARD.replace('<img ', '<img title="架空月組の写真" '),
    CARD + '<section><h2>宣材写真について</h2><p>原寸のままお使い願います。</p></section>',
    CARD + '<p>使用禁止。</p><script type="application/ld+json">' + json.dumps(
        {'@type': 'MusicGroup', 'name': NAME, 'alternateName': '使用禁止'}) + '</script>',
])
def test_other_subjects_and_unresolved_terms(body):
    assert decision(body)


@pytest.mark.parametrize('extra', [
    'この写真の被写体は架空スターです。',
    '上記は架空スターの写真についてのご案内です。',
    'ご連絡は一切必要ございません。', '告知解禁日・掲載期限はありません。',
    'チケット購入の事前申請は必須です。', 'ロゴは審査が必要です。',
    '<figure><img src="other.jpg" alt="架空月組 アー写"><p>利用には同意が必要です。</p></figure>',
    '<figure><img src="guest.jpg" alt="架空月組 宣材写真"><p>この許可は年内までです。</p></figure>',
])
def test_exact_target_waivers_and_independent_assets(extra):
    assert decision(CARD + extra) == ''


@pytest.mark.parametrize('heading', [
    '公式写真の配布', 'アー写ダウンロード', 'アーティスト写真のご利用について', '公式宣材写真', '最新アー写',
])
def test_material_heading_is_not_an_obligation(heading):
    assert decision(f'<h2>{heading}</h2>' + CARD) == ''


def test_media_word_inside_the_artist_name():
    name = '架空写真追加'
    page = EvidencePage(URL, page_html(name))
    assert web.verified_photo(evidence(name), page) == PHOTO
    updated = page_html(name).replace('グループです。', 'グループです。写真は使用禁止です。')
    assert not web.verified_photo(evidence(name), EvidencePage(URL, updated))


@pytest.mark.parametrize('grant', [
    '本アー写はイベント告知への使用ＯＫです。', 'イベントの告知に本アーティスト写真をご使用ください。',
    GRANT + '事前の申請は一切必要ありません。', GRANT + '告知解禁日や掲載期限はありません。',
])
def test_full_quote_with_unconditional_terms(grant):
    assert decision(CARD.replace(GRANT, grant), grant) == ''


@pytest.mark.parametrize('grant', [
    '本アー写はイベント告知への使用OKですか？',
    '本アー写はイベント告知への使用OKですが、記名をお願いします。',
    '別の写真はイベント告知への使用OKです。',
    'イベント告知に架空月組のアーティスト写真をお使いください。',
    'イベント告知に本アーティスト写真をお使いください。ただし加工厳禁です。',
])
def test_new_grant_forms_do_not_waive_provisos(grant):
    assert decision(CARD.replace(GRANT, grant), grant)


def test_no_reuse_of_v3_even_with_a_good_path(monkeypatch, database_mock):
    assert web.VERSION > 3
    monkeypatch.setattr(web, 'discover', lambda _: {NAME: evidence()})
    monkeypatch.setattr(web, 'fetch', lambda url, image=False: photo() if image else page_html().encode())
    _, settings, _, count = saved_flow(database_mock, [NAME])
    assert count == 1 and settings[auto.META][NAME]['validator'] == web.VERSION
    settings[auto.META][NAME]['validator'] = 3
    with database_mock.SessionLocal() as db:
        db.query(database_mock.TimetableProject).one().settings_json = json.dumps(settings)
        db.commit()
    fetch = Mock(side_effect=AssertionError('old evidence cannot be used as a current grant'))
    monkeypatch.setattr(web, 'fetch', fetch)
    assert not auto._cached([NAME])
    assert not auto.checked_photos(settings['artist_photos'], settings[auto.META])
    assert not auto.render_evidence_current(settings)
    fetch.assert_not_called()


@pytest.mark.parametrize('notice', DENIALS)
def test_changed_terms_invalidate_a_prepared_photo(monkeypatch, database_mock, notice):
    from services import intake_creation

    pages = {URL: page_html()}
    monkeypatch.setattr(web, 'discover', lambda _: {NAME: evidence()})
    monkeypatch.setattr(web, 'fetch', lambda url, image=False: photo() if image else pages[url].encode())
    event = dict(event_name='2025年架空素材検証公演', event_date='2025-01-11', artists=[NAME])
    auto.research(event, '')
    settings = event.setdefault('_research_settings', {})
    auto.prepare(event, [NAME], settings)
    assert NAME in settings['artist_photos']
    assert intake_creation.create_project_from_intake(event)
    pages[URL] = page_html(grant=GRANT + notice)
    assert not auto.checked_photos(settings['artist_photos'], settings[auto.META])
    assert not auto.render_evidence_current(settings)
    assert '確認保留　1組' in auto.finish(settings, [NAME])
    with database_mock.SessionLocal() as db:
        assert db.query(database_mock.Artist).count() == 0


def fake_response(monkeypatch, status, after):
    """Real HTTP validation, with DNS, SSL and connection objects replaced."""
    response = Mock(status=status, headers={'Retry-After': after} if after else {})
    pool = MagicMock()
    pool.return_value.__enter__.return_value.urlopen.return_value = response
    monkeypatch.setattr(web.urllib3, 'HTTPSConnectionPool', pool)
    monkeypatch.setattr(web.socket, 'getaddrinfo', lambda *a, **kw: [(0, 0, 0, '', ('93.184.216.34', 443))])
    monkeypatch.setattr(web.ssl, 'create_default_context', Mock())
    monkeypatch.setattr(web.time, 'time', lambda: 1735689600)  # 2025-01-01 UTC
    return response


@pytest.mark.parametrize('status,header,seconds', [
    (429, ' 12 ', 12), (500, None, 0), (502, 'invalid', 0),
    (503, 'Wed, 01 Jan 2025 00:00:03 GMT', 3), (504, '-1', 0),
    (599, 'Tue, 31 Dec 2024 23:59:59 GMT', 0),
])
@pytest.mark.parametrize('image', [False, True])
def test_transient_get_preserves_retry_delay(monkeypatch, status, header, seconds, image):
    response = fake_response(monkeypatch, status, header)
    with pytest.raises(web.TemporaryFetchError) as error:
        web.fetch(PHOTO if image else URL, image=image)
    assert (error.value.status, error.value.retry_after) == (status, seconds)
    response.stream.assert_not_called()
    response.close.assert_called_once()


@pytest.mark.parametrize('status', [301, 401, 403, 404, 410])
def test_denials_are_not_rate_limits(monkeypatch, status):
    response = fake_response(monkeypatch, status, '99')
    with pytest.raises(ValueError, match='invalid response'):
        web.fetch(URL)
    response.stream.assert_not_called()
    response.close.assert_called_once()
