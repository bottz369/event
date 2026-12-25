"""Fictional 2025 press pages. Exercise the published page, not just the supplied quote."""
import json

import pytest

from checks.test_artist_automation import database_mock, offline, photo
from services import artist_automation as automation
from services import artist_web as web
from services.artist_evidence import EvidencePage


NAME = '架空夜空'
PAGE = 'https://stage.invalid/2025/press'
PHOTO = 'https://stage.invalid/2025/group.jpg'
GRANT = 'アー写はイベント告知に使用可能です。'
IMAGE = f'<img src="group.jpg" alt="{NAME} 集合アー写">'
CARD = f'<figure>{IMAGE}<p>{GRANT}</p></figure>'


def source(body, name=NAME):
    return (f'<title>{name}公式サイト</title><main><p>{name}は女性アイドルグループです。</p>'
            f'{body}</main>')


def row(name=NAME, grant=GRANT):
    return dict(name=name, source=PAGE, category='girls', category_quote=name+'は女性アイドルグループです。',
                photo_page=PAGE, photo_url=PHOTO, permission_quote=grant)


def check(body, expected, name=NAME, grant=GRANT):
    page = EvidencePage(PAGE, source(body, name))
    assert page.image_reason(name, PHOTO, grant) == expected
    assert web.verified_photo(row(name, grant), page) == (None if expected else PHOTO)


@pytest.mark.parametrize('note', [
    '上記の許可を<strong>撤回</strong>いたします。', '先の利用許諾を取り消しました。',
    '2024年12月31日をもって掲載許諾は失効しました。', '許可は既に無効です。',
    '有効期間が満了しました。', 'ただし現在は掲載をお断りしております。',
    'Photo by 架空カメラ を必ず添えてください。', '撮影者の氏名を添えてください。',
    '掲載前に弊社へご一報ください。', '使用前に申請フォームを送信してください。',
    'トリミングは認めておりません。', '加工は一切できないものとします。',
    'SNSへの転載はお断りします。', '紙媒体での利用は認めません。',
    'ただし写真は除きます。', '許可の対象はロゴだけです。', 'ロゴだけ許可します。',
    '上記許可は撤回し、ロゴの利用は認めます。', 'ただし画像は対象に含まれません。',
    'ただし別途条件があります。', '但し印刷物は別扱いです。', '事前申請の必要はありませんが、撮影者の表記は必須です。',
    'ご連絡は不要です。掲載前に担当者の承認を得てください。',
    '事前申請は不要ではありません。', '写真は会員限定です。',
    '上記の掲載許可を取り下げました。', 'ただし、ロゴに限ります。', '掲載には別紙の規約が適用されます。',
    'ご利用の際には別紙をご確認ください。', 'SNSでの転載は許可していません。',
    'ご使用の場合は撮影者の氏名を入れること。', '掲載前に必ず担当者へお知らせください。',
])
def test_restrictions_override_a_short_quote(note):
    check(CARD.replace(GRANT, GRANT+note), web.RIGHTS_HOLD)


@pytest.mark.parametrize('notice', [
    '<aside>上記の許諾は撤回されました。</aside>',
    '<section><h2>加工について</h2><p>一切認めていません。</p></section>',
    '<footer><img src="logo.png" alt="ロゴ"><p>上記の許可は撤回されました。</p></footer>',
    '<footer><img src="logo.png" alt="ロゴ"><h2>当サイトの写真について</h2><p>利用は許可しません。</p></footer>',
    '<footer><img src="logo.png" alt="ロゴ"><p>当サイトの写真の使用は禁止です。</p></footer>',
    '<footer><img src="logo.png" alt="ロゴ"><h2>写真利用規約</h2>掲載は認めません。</footer>',
    '<section><img src="logo.png" alt="ロゴ"><p>本サイト内の画像の転載を禁じます。</p></section>',
    '<section><h2>ファンクラブ</h2><p>掲載画像は会員限定です。</p></section>',
    '<section><h2>ファンクラブ</h2><p>上記の許可は失効しました。</p></section>',
])
def test_page_terms_do_not_depend_on_the_nearest_asset(notice):
    check(CARD+notice, web.RIGHTS_HOLD)


@pytest.mark.parametrize('description', [
    '<figcaption>写真は架空月組です。</figcaption>',
    '<figcaption>写真：架空月組</figcaption>',
    '<p>この画像は架空月組のものです。</p>',
    '<p>写真Bの利用条件</p><p>この画像は写真Aです。</p>',
    '<p>写真Ｂの利用条件</p>',
])
def test_conflicting_or_unbound_material(description):
    check(CARD.replace(IMAGE, IMAGE+description), web.PHOTO_HOLD)


def test_description_after_a_single_figure():
    check(CARD+'<p>掲載写真は架空月組です。</p>', web.PHOTO_HOLD)


def test_archived_photo_heading_does_not_claim_the_current_image():
    archive = CARD.replace('group.jpg', 'archive.jpg').replace(GRANT, '許可を撤回しました。')
    check('<h2>旧体制の写真</h2>'+archive+'<h2>現体制</h2>'+CARD, '')


def test_lineup_notice_outside_the_photo_heading():
    check('<h2>宣材写真</h2>'+CARD+'<h2>お知らせ</h2>掲載写真は旧体制です。', web.PHOTO_HOLD)


@pytest.mark.parametrize('notice', [
    '<h2>お知らせ</h2><p>架空夜空は2024年に解散しました。</p>',
    '<section><h2>架空夜空の活動終了のお知らせ</h2></section>',
    '<section><h2>ご報告</h2><p>2024年12月31日をもって架空夜空は活動を終了しました。</p></section>',
    '<script type="application/ld+json">'+json.dumps(
        {'@type': 'MusicGroup', 'name': NAME, 'dissolutionDate': '2024-12-31'})+'</script>',
])
def test_inactive_act_cannot_supply_current_category_or_photo(notice):
    page = EvidencePage(PAGE, source('<h2>公式写真</h2>'+CARD+notice))
    assert web.category(row(), page) is None
    assert page.image_reason(NAME, PHOTO, GRANT) == web.PHOTO_HOLD


@pytest.mark.parametrize('other', [
    '<section><h2>ファンクラブ</h2><p>会員限定イベント開催。</p></section>',
    '<p>ファンクラブ会員限定ライブのお知らせ。</p>',
    '<p>事前申請の必要はありません。</p>', '<p>事前のご連絡は必要ございません。</p>',
    '<p>撮影者名の表記は任意です。</p>',
    '<p>ただし、事前申請は不要です。</p>', '<p>ファンクラブ会員証の有効期限は2025年1月までです。</p>',
    '<p>チケットは開演後に失効します。</p>',
    '<section><h2>お知らせ</h2><p>架空月組は2024年に解散しました。</p></section>',
    '<figure><img src="guest.jpg" alt="架空月組 アー写"><p>この写真の許可は撤回しました。</p></figure>',
    '<footer><img src="logo.png" alt="ロゴ"><p>ロゴは利用禁止です。</p></footer>',
])
def test_unrelated_or_optional_statements_preserve_a_grant(other):
    check('<h2>ニュース</h2>'+CARD+other, '')


@pytest.mark.parametrize('caption', ['写真は架空夜空です。', 'この画像は架空夜空のアー写です。', '写真：架空夜空'])
def test_matching_caption(caption):
    check(CARD.replace(IMAGE, IMAGE+f'<figcaption>{caption}</figcaption>'), '')


def test_restriction_also_overrides_subsequent_grant():
    check('<section><h2>写真利用規約</h2>掲載許諾が失効しました。</section>'+CARD, web.RIGHTS_HOLD)


@pytest.mark.parametrize('letter,expected', [('A', ''), ('B', web.PHOTO_HOLD)])
def test_lettered_grant_needs_the_independent_image_caption(letter, expected):
    grant = '写真'+letter+'はイベント告知に使用可能です。'
    card = CARD.replace(IMAGE, IMAGE+'<figcaption>この画像は写真Ａです。</figcaption>')
    check(card.replace(GRANT, grant), expected, grant=grant)


def test_matching_material_ids_stay_inside_their_own_cards():
    first = CARD.replace(IMAGE, IMAGE+'<p>この画像は写真Ａです。</p><p>写真Aの利用条件</p>')
    second = '<figure><img src="second.jpg" alt="架空夜空 アー写"><p>写真Bは禁止です。</p></figure>'
    check(first+second, '')


@pytest.mark.parametrize('printed,expected', [('架空夜空！', ''), ('架空夜空', web.RIGHTS_HOLD),
                                             ('架空昼空！', web.RIGHTS_HOLD)])
def test_punctuation_belongs_to_the_exact_name(printed, expected):
    grant = printed+'の'+GRANT
    card = CARD.replace(NAME, NAME+'！').replace(GRANT, grant)
    check(card, expected, NAME+'!', grant)


def test_a_published_question_cannot_be_used_as_an_affirmative():
    question = GRANT[:-1]+'？'
    check(CARD.replace(GRANT, question), web.RIGHTS_HOLD, grant=question)


def test_wrong_provenance_is_not_a_grant():
    page = EvidencePage(PAGE, source(CARD))
    assert web.verified_photo(dict(row(), photo_page=PAGE+'/other'), page) is None


@pytest.mark.parametrize('change', ['上記の許可は撤回されました。', '2024年12月31日をもって掲載許諾は失効しました。'])
def test_recheck_before_registration_and_reuse(monkeypatch, database_mock, change):
    from services import intake_creation

    pages = {PAGE: source(CARD).encode()}
    monkeypatch.setattr(web, 'discover', lambda _: {NAME: row()})
    monkeypatch.setattr(web, 'fetch', lambda url, image=False: photo() if image else pages[url])
    event = dict(event_name='架空夜空公演', event_date='2025-01-11', artists=[NAME])
    automation.research(event, '')
    settings = event.setdefault('_research_settings', {})
    automation.prepare(event, [NAME], settings)
    assert NAME in settings['artist_photos']
    assert intake_creation.create_project_from_intake(event)
    pages[PAGE] = source(CARD+f'<aside>{change}</aside>').encode()
    assert not automation.checked_photos(settings['artist_photos'], settings[automation.META])
    assert not automation.render_evidence_current(settings)
    report = automation.finish(settings, [NAME])
    assert '確認保留　1組' in report and '利用条件' in report
    with database_mock.SessionLocal() as db:
        assert db.query(database_mock.Artist).count() == 0
