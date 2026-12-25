"""Synthetic 2025 press pages. No retrieval, storage or external services."""
import json

import pytest

from services import artist_web as web
from services.artist_evidence import EvidencePage


NAME = '架空ほしの'
ALIAS = 'STAR☆25'
URL = 'https://stage.invalid/press'
PROFILE = 'https://stage.invalid/unit/2025'
PHOTO = 'https://stage.invalid/group.jpg'
IMAGE = f'<img src="/group.jpg" alt="{NAME} 公式アーティスト写真（集合）">'
GRANT = 'アー写はイベント告知に使用可能です。'
CARD = f'<figure>{IMAGE}<figcaption>{GRANT}</figcaption></figure>'


def page(body='', url=URL, name=NAME):
    return EvidencePage(url, f'<title>{name}公式サイト</title><main>{body}</main>')


def group(name=NAME, **attrs):
    data = {'@type': 'MusicGroup', 'name': name, **attrs}
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'


def test_signature_pins_primary_id_and_affiliation_after_json_roundtrip():
    agency = {'memberOf': [{'name': '架空乙'}, {'name': '架空甲'}]}
    first = page(group(**{'@id': '/acts/2025'}, **agency)).identity_signature()
    assert json.loads(json.dumps(first)) == {
        'primary': [NAME], 'ids': ['https://stage.invalid/acts/2025'],
        'affiliations': sorted(['架空乙', '架空甲']),
    }
    assert first != page(group(**{'@id': '/replacement'}, **agency)).identity_signature()
    assert first != page(group(**{'@id': '/acts/2025'}, memberOf='架空丙')).identity_signature()
    assert web.VERSION == 3


@pytest.mark.parametrize('left,right,related', [
    ('', '', False),
    ('<a rel="me" href="/unit/other">別名義</a>', '', False),
    ('<a rel="me" href="/unit/2025">プロフィール</a>', '', True),
    (group(sameAs=PROFILE), '', True),
    (group(sameAs='https://stage.invalid/'), '', False),
    (group(**{'@id': '/id/a'}), group(**{'@id': '/id/a'}), True),
    (group(**{'@id': '/id/a'}, sameAs=PROFILE), group(**{'@id': '/id/b'}), False),
    (group(sameAs=PROFILE, memberOf={'name': '架空甲'}), group(memberOf={'name': '架空乙'}), False),
    (group(sameAs=PROFILE)+'<p>所属事務所：架空甲</p>', '<p>所属事務所：架空乙</p>', False),
    (group(sameAs=PROFILE)+'<dl><dt>所属</dt><dd>架空甲</dd></dl>', '<p>所属先は架空乙です。</p>', False),
    (group(sameAs=PROFILE)+f'<p>{NAME}は女性アイドルグループです。</p>',
     f'<p>{NAME}は男性アイドルグループです。</p>', False),
])
def test_same_host_needs_an_exact_link_without_conflicts(left, right, related):
    a, b = page(left), page(right, PROFILE)
    assert a.related(b) is related
    assert b.related(a) is related


def test_distinct_group_ids_on_one_page_conflict():
    desc = NAME+'は女性アイドルグループです。'
    p = page(group(**{'@id': '#a'})+group(**{'@id': '#b'})+f'<p>{desc}</p>'+CARD)
    assert not p.related(p)
    assert not p.category_context(NAME, desc)
    assert p.image_reason(NAME, PHOTO, GRANT) == web.AMBIGUOUS_HOLD


def test_last_kana_and_explicit_current_alias_survive_normalization():
    p = page(group(alternateName=ALIAS)+CARD)
    assert p.names_for('ＳＴＡＲ☆２５') == {NAME, 'star☆25'}
    assert not p.identifies(NAME[:-1])
    assert not p.image_reason(ALIAS, PHOTO, GRANT)
    possessive = page('<h1>架空月組</h1>', name='架空月組の')
    assert possessive.identifies('架空月組')
    assert not possessive.identifies('架空月組の')


@pytest.mark.parametrize('conflict', [
    '<section><h2>旧名</h2><p>'+ALIAS+'</p></section>',
    '<div>派生ユニット：'+ALIAS+'</div>',
    group(name=ALIAS), group(name='架空月組', alternateName=ALIAS),
])
def test_related_or_nonunique_spelling_is_not_an_alias(conflict):
    p = page(group(alternateName=ALIAS)+conflict)
    assert p.identifies(NAME)
    assert not p.identifies(ALIAS)


@pytest.mark.parametrize('html', [
    '<section><h2>旧体制</h2><h3>写真</h3>'+CARD+'</section>',
    '<section><header><h2>旧体制</h2></header>'+CARD+'</section>',
    '<section><div><h2>旧体制</h2></div>'+CARD+'</section>',
    '<section><h2>架空月組</h2>'+CARD+'</section>',
    '<section><h2>架空月組の宣材写真</h2>'+CARD+'</section>',
    '<section aria-label="旧メンバー">'+CARD+'</section>',
    '<article class="archive">'+CARD+'</article>',
    '<figure>'+IMAGE+'<figcaption>解散済みの旧グループ。'+GRANT+'</figcaption></figure>',
    '<figure>'+IMAGE+'<figcaption>架空月組の宣材写真です。'+GRANT+'</figcaption></figure>',
    '<section><p>旧メンバーで撮影</p>'+CARD+'</section>',
    '<figure>'+IMAGE+'<p>姉妹グループの写真です。</p><p>'+GRANT+'</p></figure>',
])
def test_current_label_cannot_override_the_lineup_context(html):
    assert page(html).image_reason(NAME, PHOTO, GRANT) == web.PHOTO_HOLD


def test_archived_sibling_does_not_disqualify_current_card():
    archived = CARD.replace('group.jpg', 'old.jpg').replace(GRANT, '旧メンバー。利用停止中。')
    p = page('<h2>旧体制</h2>'+archived+'<h2>現体制</h2>'+CARD)
    assert not p.image_reason(NAME, PHOTO, GRANT)


def test_name_and_current_photo_heading_can_be_inherited_by_a_nested_card():
    wrapped = CARD.replace(GRANT, '<div><p>'+GRANT+'</p></div>')
    p = page(f'<h1>{NAME}</h1><section><header><h2>最新の公式アー写</h2></header>{wrapped}</section>')
    assert not p.image_reason(NAME, PHOTO, GRANT)


@pytest.mark.parametrize('source', [
    '<p>架空月組の<strong>'+GRANT+'</strong></p>',
    '<p>架空月組の、'+GRANT+'</p>',
    '<div><img src="/other.jpg" alt="'+NAME+' 宣材写真"><p>'+GRANT+'</p></div>',
    '<div><a href="/other.jpg" title="'+NAME+' アー写">DL</a><p>'+GRANT+'</p></div>',
    '<h2>架空月組</h2><p>'+GRANT+'</p>',
    '<img src="/other.jpg" alt=""><p>'+GRANT+'</p>',
])
def test_quote_alone_cannot_bind_a_different_subject_or_asset(source):
    assert page(IMAGE+source).image_reason(NAME, PHOTO, GRANT) == web.RIGHTS_HOLD


@pytest.mark.parametrize('condition', [
    '必ず事前申請が必要です。', 'トリミングはしないでください。', '撮影者名を必ず明記してください。',
    '現在、写真の利用を停止しています。', 'ご使用の際は弊社までお問い合わせください。',
    '停止中です。', '撮影者の氏名を入れてください。',
    '転載はご遠慮ください。', '加工・編集はお控えください。', '掲載期間は2025年1月までです。',
])
def test_terms_apply_outside_the_card_even_to_a_short_quote(condition):
    p = page(CARD+f'<section><h2>写真利用規約</h2><div>{condition}</div></section>')
    assert p.image_reason(NAME, PHOTO, GRANT) == web.RIGHTS_HOLD


def test_image_specific_title_overrides_grant():
    p = page(CARD.replace('<img ', '<img title="トリミング禁止" '))
    assert p.image_reason(NAME, PHOTO, GRANT) == web.RIGHTS_HOLD


@pytest.mark.parametrize('other', [
    '<div><img src="/another.jpg" alt="架空月組 宣材写真"><p>要申請</p></div>',
    '<section><h2>ロゴの利用規約</h2><p>加工禁止。</p></section>',
    '<figure><img src="/logo.png" alt="ロゴ"><p>利用規約：必ず事前申請が必要です。</p></figure>',
    '<footer><p>チケット購入には事前申請が必要です。</p></footer>',
    '<p>事前申請は不要です。クレジット表記は任意です。</p>',
])
def test_unrelated_or_optional_conditions_preserve_permission(other):
    assert not page(CARD+other).image_reason(NAME, PHOTO, GRANT)


def test_version_is_part_of_the_exact_granted_asset():
    grant = '公演告知にはこちらのアー写をお使いください。'
    p = page(CARD.replace(GRANT, grant).replace('.jpg', '.jpg?v=2'))
    row = dict(name=NAME, permission_quote=grant, photo_url=PHOTO+'?v=2')
    assert web.verified_photo(row, p) == PHOTO+'?v=2'
    for variant in (PHOTO, PHOTO+'?v=3'):
        assert web.verified_photo(dict(row, photo_url=variant), p) is None


@pytest.mark.parametrize('suffix', [
    '?', '?v=', '?v=１', '?v=2&v=3', '?v=2&token=anything', '?v=%32', '?v=2#foo',
    '?v=20250111001', '?redirect=https://other.invalid/', '?v=../photo',
])
def test_unsafe_queries_are_held_even_when_present_in_html(suffix):
    p = page(CARD.replace('.jpg', '.jpg'+suffix))
    row = dict(name=NAME, permission_quote=GRANT, photo_url=PHOTO+suffix)
    assert web.verified_photo(row, p) is None
