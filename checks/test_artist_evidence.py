"""Primary-source identity and material-specific permission regressions; offline only."""
import json
from unittest.mock import Mock

import pytest

from checks.test_artist_automation import database_mock, offline, photo
from services import artist_automation as auto
from services import artist_web as web

NAME = '架空スター'
URL = 'https://artist.invalid/press'
PHOTO = 'https://artist.invalid/group.jpg'


def evidence(name=NAME, actual=None, grant='アー写はイベント告知に使用可能です。'):
    return dict(name=name, ambiguous=False, category='girls', source=URL,
        category_quote=(actual or name)+'は女性アイドルグループです。',
        photo_page=URL, photo_url=PHOTO, permission_quote=grant)


def page_html(actual=NAME, grant='アー写はイベント告知に使用可能です。'):
    return (f'<title>{actual}公式サイト</title><main><p>{actual}は女性アイドルグループです。</p>'
        f'<img src="/group.jpg" alt="{actual} 集合アー写"><p>{grant}</p></main>')


def mock_sources(monkeypatch, row, html):
    monkeypatch.setattr(web, 'discover', lambda names: {row['name']: dict(row)} if row['name'] in names else {})
    monkeypatch.setattr(web, 'fetch', lambda url, image=False: photo() if image else html.encode())


def saved_flow(database_mock, names):
    from services import intake_creation
    event=dict(event_name='2025年架空検証公演',event_date='2025-01-11',artists=names)
    auto.research(event, '')
    settings=event.setdefault('_research_settings', {})
    auto.prepare(event, names, settings)
    assert intake_creation.create_project_from_intake(event)
    report=auto.finish(settings, names)
    with database_mock.SessionLocal() as db:
        count=db.query(database_mock.Artist).count()
    return event, settings, report, count


def test_reported_similar_name_is_not_registered(monkeypatch, database_mock):
    row=evidence(actual=NAME+'ズ',grant='イベント告知に使用可能です。')
    mock_sources(monkeypatch,row,page_html(NAME+'ズ',row['permission_quote']))
    event,settings,report,count=saved_flow(database_mock,[NAME])
    assert (event['event_type'],bool(settings['artist_photos']),count)==(None,False,0)
    assert '保留' in report and NAME in report


def test_reported_logo_permission_cannot_register_photo(monkeypatch, database_mock):
    row=evidence(grant='ロゴはイベント告知に使用可能です。')
    mock_sources(monkeypatch,row,page_html(grant=row['permission_quote']+'写真の使用には事前のご相談が必要です。'))
    event,settings,report,count=saved_flow(database_mock,[NAME])
    assert (bool(settings['artist_photos']),count)==(False,0)
    assert '保留' in report and '利用条件' in report


@pytest.mark.parametrize('target,actual,accepted', [
    (NAME,NAME,True), (NAME,NAME+'ズ',False), (NAME,'新'+NAME,False),
    (NAME,'超'+NAME+'ズ',False), ('スター',NAME,False),
    (NAME,NAME+'2',False), ('STAR1','STAR2',False), ('STAR☆','STAR★',False),
    ('STAR!','STAR',False), (NAME,NAME+'ブルー',False),
    ('Girls☆12','Ｇｉｒｌｓ☆１２',True), ('A B C','ＡＢＣ',True),
    ('AbC(仮)','ＡｂＣ（仮）',True), ('E\u0301TOILE','ÉTOILE',True),
])
def test_complete_names_not_substrings(monkeypatch,target,actual,accepted):
    row=evidence(target,actual)
    monkeypatch.setattr(web,'fetch',lambda _:page_html(actual).encode())
    page=web.Page(URL)
    assert bool(page.identifies(target)) is accepted
    assert (web.category(row,page)=='girls') is accepted
    assert bool(web.verified_photo(row,page)) is accepted


@pytest.mark.parametrize('alias_method', ['jsonld','published_text'])
def test_published_current_alias_is_allowed_without_renaming(monkeypatch,database_mock,alias_method):
    alias='KAKU☆STAR'
    if alias_method=='jsonld':
        declaration='<script type="application/ld+json">'+json.dumps({'@type':'MusicGroup','name':NAME,'alternateName':alias})+'</script>'
    else: declaration=f'<p>{NAME}の英語表記：{alias}</p>'
    row=evidence(alias,NAME)
    mock_sources(monkeypatch,row,page_html()+declaration)
    event,settings,report,count=saved_flow(database_mock,[alias])
    assert event['artists']==[alias] and event['event_type']=='girls'
    assert count==1 and alias in settings['artist_photos']
    with database_mock.SessionLocal() as db: assert db.query(database_mock.Artist).one().name==alias


@pytest.mark.parametrize('decoration', ['旧体制','旧グループ','アーカイブ','非公式'])
def test_historical_or_unofficial_page_is_held(monkeypatch,decoration):
    html=page_html().replace(NAME+'公式サイト',NAME+decoration+'公式サイト')
    monkeypatch.setattr(web,'fetch',lambda _:html.encode())
    page=web.Page(URL)
    assert not web.category(evidence(),page) and not web.verified_photo(evidence(),page)


def test_old_name_is_not_accepted_as_current_alias(monkeypatch):
    old='旧スター'
    declaration='<script type="application/ld+json">'+json.dumps({'@type':'MusicGroup','name':NAME,'alternateName':old})+'</script>'
    monkeypatch.setattr(web,'fetch',lambda _:(page_html()+declaration+f'<p>旧グループ名：{old}</p>').encode())
    assert not web.Page(URL).identifies(old)


@pytest.mark.parametrize('relationship',['派生ユニット','姉妹グループ'])
def test_relationship_text_overrides_an_overbroad_alias_metadata(monkeypatch,relationship):
    alias='STAR-BLUE'
    declaration='<script type="application/ld+json">'+json.dumps({'@type':'MusicGroup','name':NAME,'alternateName':alias})+'</script>'
    html=page_html()+declaration+f'<p>{NAME}の{relationship}：{alias}</p>'
    monkeypatch.setattr(web,'fetch',lambda _:html.encode())
    assert not web.Page(URL).identifies(alias)


def test_a_valid_alias_is_not_the_sister_unit_named_later_in_the_sentence(monkeypatch):
    alias='KAKU☆STAR'
    declaration='<script type="application/ld+json">'+json.dumps({'@type':'MusicGroup','name':NAME,'alternateName':alias})+'</script>'
    html=page_html()+declaration+f'<p>{alias}の姉妹グループ：STAR-BLUE</p>'
    monkeypatch.setattr(web,'fetch',lambda _:html.encode())
    assert web.Page(URL).identifies(alias)


def test_multi_group_agency_title_cannot_supply_another_group_subject(monkeypatch):
    html=page_html().replace('<title>'+NAME+'公式サイト</title>',f'<title>{NAME}公式サイト | 別スター公式サイト</title>')
    monkeypatch.setattr(web,'fetch',lambda _:html.encode())
    assert not web.Page(URL).identifies(NAME)


@pytest.mark.parametrize('svg_first',[False,True])
def test_document_title_is_separate_from_svg_logo_titles(monkeypatch,svg_first):
    svg='<svg><title>サイトロゴ</title></svg>'
    head=f'<head><title>{NAME}公式サイト</title></head>'
    html=(svg+head if svg_first else head+svg)+page_html().split('</title>',1)[1]
    monkeypatch.setattr(web,'fetch',lambda _:html.encode())
    page=web.Page(URL)
    assert page.title==NAME+'公式サイト' and page.identifies(NAME)
    assert web.verified_photo(evidence(),page)==PHOTO


@pytest.mark.parametrize('related', [False,True])
def test_same_name_on_unrelated_official_sites_does_not_trust_ai(monkeypatch,database_mock,related):
    other='https://another.invalid/press'
    pages={URL:page_html()+(f'<a href="{other}" rel="me">公式サイト</a>' if related else ''),other:page_html()}
    rows=web.SearchResults({NAME:evidence()});rows.sources=(URL,other)
    monkeypatch.setattr(web,'discover',lambda _:rows)
    monkeypatch.setattr(web,'fetch',lambda u,image=False:photo() if image else pages[u].encode())
    event,settings,report,count=saved_flow(database_mock,[NAME])
    assert (count==1) is related
    assert (event['event_type']=='girls') is related
    if not related: assert '同名' in report


def test_same_name_profiles_on_one_agency_are_distinct(monkeypatch,database_mock):
    one='https://artist.invalid/artists/tokyo';two='https://artist.invalid/artists/osaka'
    row=dict(evidence(),source=one,photo_page=one)
    rows=web.SearchResults({NAME:row});rows.sources=(one,two)
    monkeypatch.setattr(web,'discover',lambda _:rows)
    monkeypatch.setattr(web,'fetch',lambda u,image=False:photo() if image else page_html().encode())
    event,settings,report,count=saved_flow(database_mock,[NAME])
    assert count==0 and event['event_type'] is None and '同名' in report


@pytest.mark.parametrize('suffix', ['旧体制','メンバー個人写真','ソロ写真','ライブ写真','ジャケット写真','派生ユニット集合アー写'])
def test_other_lineups_units_and_individual_images_are_not_group_photos(monkeypatch,suffix):
    html=page_html().replace(NAME+' 集合アー写',NAME+suffix)
    monkeypatch.setattr(web,'fetch',lambda _:html.encode())
    assert not web.verified_photo(evidence(),web.Page(URL))


@pytest.mark.parametrize('grant', [
    'アー写はイベント告知に使用可能です。',
    '宣材写真は公演告知にご自由にお使いください。',
    '集合写真はイベント告知に利用できます。',
    'アーティスト写真はイベント告知に使用可能です。クレジット表記は不要です。',
    'アー写はイベント告知に使用可能です。事前許可は不要です。',
    'イベント告知に使用可能です。',
])
def test_unconditional_official_promo_photo_is_accepted(monkeypatch,grant):
    monkeypatch.setattr(web,'fetch',lambda _:page_html(grant=grant).encode())
    assert web.verified_photo(evidence(grant=grant),web.Page(URL))==PHOTO


@pytest.mark.parametrize('condition', [
    '写真の使用には事前のご相談が必要です。',
    '写真の使用には事前承諾が必要です。',
    '写真の使用には事前連絡が必要です。',
    '写真の使用には申請が必要です。',
    '写真は許可を得た場合のみ使用可能です。',
    '写真は用途限定です。', '写真は掲載媒体限定です。', '写真は非営利限定です。',
    '写真はクレジット表記必須です。', '写真にはクレジット表記をお願いします。',
    '写真は加工禁止です。', '写真はトリミング禁止です。', '写真はトリミングNGです。',
    '写真は転載禁止です。', '写真は無断使用禁止です。', '写真には使用期限があります。',
    '写真の使用期間は2025年のみです。', '写真は2025年12月31日まで。',
    '写真は特定の主催者のみ使用可能です。', '写真は対象外です。',
    '写真の加工はご遠慮ください。',
])
def test_photo_conditions_cannot_be_ignored_by_short_permission_quote(monkeypatch,condition):
    grant='アー写はイベント告知に使用可能です。'
    monkeypatch.setattr(web,'fetch',lambda _:page_html(grant=grant+condition).encode())
    assert not web.verified_photo(evidence(grant=grant),web.Page(URL))


@pytest.mark.parametrize('grant', ['', 'ロゴはイベント告知に使用可能です。','ジャケット写真はイベント告知に使用可能です。',
    'ライブ写真はイベント告知に使用可能です。','メンバー個人写真はイベント告知に使用可能です。',
    'アー写のイベント告知への使用は禁止です。'])
def test_material_type_and_absent_or_negative_permission(monkeypatch,grant):
    monkeypatch.setattr(web,'fetch',lambda _:page_html(grant=grant).encode())
    assert not web.verified_photo(evidence(grant=grant),web.Page(URL))


def test_permission_fragment_does_not_remove_its_logo_subject(monkeypatch):
    monkeypatch.setattr(web,'fetch',lambda _:page_html(grant='ロゴはイベント告知に使用可能です。').encode())
    assert not web.verified_photo(evidence(grant='イベント告知に使用可能です。'),web.Page(URL))


def test_photo_permission_is_local_and_unrelated_logo_restriction_does_not_block_it(monkeypatch):
    grant='アー写はイベント告知に使用可能です。'
    html=f'<title>{NAME}公式サイト</title><section><img src="/group.jpg" alt="{NAME} 集合アー写"><p>{grant}</p></section>'
    html+='<section><img src="/logo.png" alt="ロゴ"><p>ロゴは加工禁止、クレジット必須です。</p></section>'
    monkeypatch.setattr(web,'fetch',lambda _:html.encode())
    assert web.verified_photo(evidence(grant=grant),web.Page(URL))==PHOTO


def test_permission_in_another_material_card_cannot_authorize_photo(monkeypatch):
    grant='イベント告知に使用可能です。'
    html=f'<title>{NAME}公式サイト</title><section><img src="/group.jpg" alt="{NAME} 集合アー写"></section>'
    html+=f'<section><h2>ロゴ</h2><img src="/logo.png" alt="ロゴ"><p>{grant}</p></section>'
    monkeypatch.setattr(web,'fetch',lambda _:html.encode())
    assert not web.verified_photo(evidence(grant=grant),web.Page(URL))


def test_generic_photo_permission_for_another_group_is_held(monkeypatch):
    grant='別スターのアー写はイベント告知に使用可能です。'
    html=page_html(grant=grant).replace('</main>','<img src="/other.jpg" alt="別スター 集合アー写"></main>')
    monkeypatch.setattr(web,'fetch',lambda _:html.encode())
    assert not web.verified_photo(evidence(grant=grant),web.Page(URL))


def test_another_group_permission_is_held_even_without_that_groups_image(monkeypatch):
    grant='別スターのアー写はイベント告知に使用可能です。'
    monkeypatch.setattr(web,'fetch',lambda _:page_html(grant=grant).encode())
    assert not web.verified_photo(evidence(grant=grant),web.Page(URL))


def test_plain_text_photo_condition_outside_paragraph_is_not_lost(monkeypatch):
    html=page_html().replace('</main>','写真は事前のご相談が必要です。</main>')
    monkeypatch.setattr(web,'fetch',lambda _:html.encode())
    assert not web.verified_photo(evidence(),web.Page(URL))


def test_official_distribution_link_targets_the_same_photo(monkeypatch):
    html=page_html().replace(f'<img src="/group.jpg" alt="{NAME} 集合アー写">',
        f'<a href="/group.jpg" title="{NAME} 宣材写真">ダウンロード</a>')
    monkeypatch.setattr(web,'fetch',lambda _:html.encode())
    assert web.verified_photo(evidence(),web.Page(URL))==PHOTO


def test_explicit_page_wide_photo_grant_can_cover_a_separate_photo_figure(monkeypatch):
    grant='本ページのアーティスト写真はイベント告知に使用可能です。'
    html=f'<title>{NAME}公式サイト</title><main><figure><img src="/group.jpg" alt="{NAME} 集合アー写"></figure><p>{grant}</p></main>'
    monkeypatch.setattr(web,'fetch',lambda _:html.encode())
    assert web.verified_photo(evidence(grant=grant),web.Page(URL))==PHOTO


@pytest.mark.parametrize('before', [True,False])
def test_below_photo_reference_respects_document_order(monkeypatch,before):
    grant='下記の宣材写真はイベント告知に使用可能です。'
    image=f'<img src="/group.jpg" alt="{NAME} 集合アー写">';paragraph=f'<p>{grant}</p>'
    html=f'<title>{NAME}公式サイト</title><main>'+((paragraph+image) if before else (image+paragraph))+'</main>'
    monkeypatch.setattr(web,'fetch',lambda _:html.encode())
    assert bool(web.verified_photo(evidence(grant=grant),web.Page(URL))) is before


def test_other_material_restriction_in_same_paragraph_does_not_cover_photo(monkeypatch):
    grant='アー写はイベント告知に使用可能です。'
    html=page_html(grant='ロゴは加工禁止、'+grant)
    monkeypatch.setattr(web,'fetch',lambda _:html.encode())
    assert web.verified_photo(evidence(grant=grant),web.Page(URL))==PHOTO


@pytest.mark.parametrize('grant', ['アー写はイベント告知に使用可能です。','イベント告知に使用可能です。'])
def test_site_header_logo_does_not_make_a_clear_photo_grant_ambiguous(monkeypatch,grant):
    html=page_html(grant=grant).replace('<main>','<header><img src="/logo.jpg" alt="サイトロゴ"></header><main>')
    monkeypatch.setattr(web,'fetch',lambda _:html.encode())
    assert web.verified_photo(evidence(grant=grant),web.Page(URL))==PHOTO


@pytest.mark.parametrize('description', [NAME+'は女性アイドルグループではありません。',
    NAME+'は女性アイドルグループでした。現在は男女混合グループです。',
    NAME+'は女性アイドルグループでした。'])
def test_short_quote_cannot_hide_a_contradictory_category_description(monkeypatch,description):
    html=page_html().replace(NAME+'は女性アイドルグループです。',description)
    monkeypatch.setattr(web,'fetch',lambda _:html.encode())
    row=dict(evidence(),category_quote=NAME+'は女性アイドルグループ')
    assert web.category(row,web.Page(URL)) is None


def test_registration_outage_does_not_turn_saved_project_into_a_failed_creation(monkeypatch,database_mock):
    from services import artist_service
    monkeypatch.setattr(artist_service,'list_artists',Mock(side_effect=RuntimeError('test outage')))
    report=auto.finish({auto.META:{NAME:{'pending':'調査中'}}},[NAME])
    assert '確認保留　1組' in report and '案件は保存済み' in report


def test_legacy_chat_png_is_not_republished(monkeypatch,database_mock):
    from bot import production_chat as chat,auto_production as transport
    from models import ProjectDraft
    state=chat._new();state.update(current=dict(draft=ProjectDraft(title='2025年架空公演'),rows=[]),images={'grid':b'old-png'},render_ready=True)
    state.pop('image_validator',None)
    upload=Mock(return_value='https://fixture.invalid/old.png')
    monkeypatch.setattr(transport._transport(),'upload_generated_png',upload)
    monkeypatch.setattr(transport._transport(),'build_preview_png',lambda _:b'preview')
    monkeypatch.setattr(transport._transport(),'build_image_message',lambda *a:{'type':'image'})
    messages=chat._status(state)
    assert not any(m['type']=='image' for m in messages)
    upload.assert_not_called()


def test_legacy_chat_png_cannot_be_saved_before_revalidation(monkeypatch,database_mock):
    from bot import production_chat as chat
    from services import line_production_save,production_update
    from models import ProjectDraft
    draft=ProjectDraft(title='2025年架空公演')
    state=chat._new();state.update(current=dict(draft=draft,rows=[]),images={'grid':b'old-png'},render_ready=True)
    state.pop('image_validator',None)
    persist=Mock(return_value=77)
    monkeypatch.setattr(line_production_save,'persist',persist)
    monkeypatch.setattr(production_update,'load_target',lambda _:dict(draft=draft,rows=[],revision='saved'))
    monkeypatch.setattr(chat,'_checkpoint',lambda *a:None)
    with pytest.raises(ValueError): chat._save(state,'owner',None)
    persist.assert_not_called()


@pytest.mark.parametrize('explicit',[False,True])
def test_saved_inferred_category_cannot_bypass_revalidation(monkeypatch,database_mock,explicit):
    from models import ProjectDraft
    event=dict(artists=[NAME],event_type='girls',_missing=[NAME],**{auto.META:{NAME:dict(category='girls',source=URL,quote=NAME+'ズは女性アイドルグループです。')}})
    monkeypatch.setattr(web,'fetch',lambda _:page_html(NAME+'ズ').encode())
    draft=ProjectDraft(grid_settings={'order':[NAME]},flyer_settings={'event_type':'girls'})
    auto.attach(event,draft,'【イベント種別】メンズ' if explicit else '')
    assert event['event_type']==('mens' if explicit else None)
    assert draft.flyer_settings.get('event_type')==('mens' if explicit else None)
    assert not draft.settings['artist_photos']


@pytest.mark.parametrize('surface',['chat_status','chat_save','wizard_preview','wizard_save'])
def test_cached_images_are_not_published_or_saved_after_permission_changes(monkeypatch,database_mock,surface):
    from bot import production_chat as chat,auto_production as wizard
    from services import line_production_save,production_service
    from models import ProjectDraft
    mock_sources(monkeypatch,evidence(),page_html())
    event=dict(artists=[NAME]);auto.research(event,'')
    settings={};auto.prepare(event,[NAME],settings)
    draft=ProjectDraft(title='2025年架空公演',settings=settings)
    monkeypatch.setattr(web,'fetch',lambda u,image=False:photo() if image else page_html(grant='アー写はイベント告知に使用可能です。写真は事前相談が必要です。').encode())
    upload=Mock();monkeypatch.setattr(wizard._transport(),'upload_generated_png',upload)
    persist=Mock();monkeypatch.setattr(line_production_save,'persist',persist)
    monkeypatch.setattr(production_service,'persist_new_project',persist)
    if surface.startswith('chat'):
        state=chat._new();state.update(current=dict(draft=draft,rows=[]),images={'grid':b'old-png'},render_ready=True)
        if surface=='chat_status': assert all(m['type']=='text' for m in chat._status(state))
        else:
            with pytest.raises(ValueError):chat._save(state,'owner',None)
    else:
        session=wizard.Session(stage='preview',package=dict(draft=draft,images={'grid':b'old-png'}))
        if surface=='wizard_preview': assert all(m['type']=='text' for m in wizard._preview_messages(session))
        else:
            with pytest.raises(ValueError):wizard._save(session)
        assert session.stage=='review'
    upload.assert_not_called();persist.assert_not_called()


def test_render_package_retains_only_adopted_photos_and_leaves_input_unchanged(database_mock):
    from models import ProjectDraft
    from services import project_media
    path='artist_research/'+'a'*64+'.jpg'
    draft=ProjectDraft(settings={'artist_photos':{NAME:path},auto.META:{NAME:{'validator':1,'path':path}}})
    @project_media.draft_render
    def render(current): return {'draft':current,'seen':project_media.resolve(NAME)}
    package=render(draft)
    assert package['seen'] is None and package['draft'].settings['artist_photos']=={}
    assert draft.settings['artist_photos']=={NAME:path}


@pytest.mark.parametrize('hidden', ['<script>{}</script>','<template>{}</template>',
    '<p hidden>{}</p>','<p style="display:none">{}</p>'])
def test_hidden_permission_is_not_published_permission(monkeypatch,hidden):
    grant='アー写はイベント告知に使用可能です。'
    html=page_html(grant='')+hidden.format(grant)
    monkeypatch.setattr(web,'fetch',lambda _:html.encode())
    assert not web.verified_photo(evidence(grant=grant),web.Page(URL))


@pytest.mark.parametrize('version', [None,1,2])
def test_cached_wrong_identity_cannot_determine_category(monkeypatch,database_mock,version):
    import datetime
    record=dict(category='girls',source=URL,quote=NAME+'ズは女性アイドルグループです。',
        date=datetime.date.today().isoformat(),input_name=NAME,validator=version)
    with database_mock.SessionLocal() as db:
        db.add(database_mock.TimetableProject(title='2025年架空公演',event_date='2025-01-11',settings_json=json.dumps({auto.META:{NAME:record}})))
        db.commit()
    monkeypatch.setattr(web,'fetch',lambda _:page_html(NAME+'ズ').encode())
    assert auto._cached([NAME])=={}
    monkeypatch.setattr(web,'discover',lambda _: {})
    event=dict(artists=[NAME]);auto.research(event,'')
    assert event['event_type'] is None


@pytest.mark.parametrize('version,wrong', [(None,'identity'),(1,'permission'),(2,'identity'),(2,'permission')])
def test_saved_paths_cannot_bypass_current_checks(monkeypatch,database_mock,version,wrong):
    import hashlib
    path='artist_research/'+hashlib.sha256(web.clean_photo(photo())).hexdigest()+'.jpg'
    record=dict(validator=version,input_name=NAME,path=path,category='girls',source=URL,
        quote=NAME+'は女性アイドルグループです。',photo=PHOTO,page=URL,
        grant='ロゴはイベント告知に使用可能です。' if wrong=='permission' else 'アー写はイベント告知に使用可能です。')
    html=page_html(NAME+'ズ') if wrong=='identity' else page_html(grant=record['grant'])
    monkeypatch.setattr(web,'fetch',lambda u,image=False:photo() if image else html.encode())
    settings={auto.META:{NAME:record},'artist_photos':{NAME:path}}
    report=auto.finish(settings,[NAME])
    assert '確認保留　1組' in report
    with database_mock.SessionLocal() as db: assert db.query(database_mock.Artist).count()==0
    from services import project_media
    original=json.loads(json.dumps(settings))
    with project_media.context(settings['artist_photos'],settings[auto.META]):
        assert project_media.resolve(NAME) is None
    assert settings==original


@pytest.mark.parametrize('change', ['identity','rights','bytes'])
def test_source_change_between_preview_and_save_is_held(monkeypatch,database_mock,change):
    row=evidence();mock_sources(monkeypatch,row,page_html())
    event=dict(artists=[NAME]);auto.research(event,'')
    settings={};auto.prepare(event,[NAME],settings)
    assert NAME in settings['artist_photos']
    changed=page_html(NAME+'ズ') if change=='identity' else page_html(grant='アー写はイベント告知に使用可能です。写真は事前連絡が必要です。') if change=='rights' else page_html()
    data=photo()
    if change=='bytes':
        import io
        from PIL import Image
        stream=io.BytesIO();Image.new('RGB',(1200,600),'red').save(stream,'PNG');data=stream.getvalue()
    monkeypatch.setattr(web,'fetch',lambda u,image=False:data if image else changed.encode())
    assert '確認保留　1組' in auto.finish(settings,[NAME])
    assert not auto.checked_photos(settings['artist_photos'],settings[auto.META])
    with database_mock.SessionLocal() as db: assert db.query(database_mock.Artist).count()==0


def test_valid_cached_evidence_rechecks_without_paid_search_or_duplicate(monkeypatch,database_mock):
    mock_sources(monkeypatch,evidence(),page_html())
    event,settings,report,count=saved_flow(database_mock,[NAME])
    assert count==1 and '新規登録　1組' in report
    search=Mock(side_effect=AssertionError('should reuse verified current evidence'))
    monkeypatch.setattr(web,'discover',search)
    next_event=dict(artists=[NAME]);auto.research(next_event,'')
    next_settings={};auto.prepare(next_event,[NAME],next_settings)
    assert '登録済み　1組' in auto.finish(next_settings,[NAME])
    assert next_settings['artist_photos']==settings['artist_photos']
    assert next_event['event_type']=='girls'
    search.assert_not_called()
    with database_mock.SessionLocal() as db: assert db.query(database_mock.Artist).count()==1


def test_direct_registration_without_evidence_is_not_a_bypass(database_mock):
    assert '保留' in auto.register(NAME,'artist_research/'+'a'*64+'.jpg')
    with database_mock.SessionLocal() as db: assert db.query(database_mock.Artist).count()==0


def test_auto_catalog_photo_without_current_project_proof_is_placeholder(database_mock):
    from models.artist import ArtistView
    from services import project_media
    artist=ArtistView(10,NAME,'artist_research/'+'a'*64+'.jpg',False,1.,0,0)
    resolved=project_media.resolve(NAME,artist)
    assert resolved.image_filename is None and artist.image_filename is not None


def test_27_artist_save_and_summary_continues_after_two_holds(monkeypatch,database_mock):
    from bot import auto_production, main
    from services import event_intake,intake_draft_store
    from PIL import Image
    import io
    existing=[f'登録済{i}' for i in range(20)];new=[f'新規{i}' for i in range(4)];empty='写真追加';bad=[NAME,'権利確認']
    names=existing+new+[empty]+bad
    with database_mock.SessionLocal() as db:
        db.add_all([database_mock.Artist(name=n,image_filename='existing.jpg') for n in existing])
        db.add(database_mock.Artist(name=empty))
        db.commit()
    rows={};pages={}
    for i,n in enumerate(names):
        url=f'https://artist.invalid/act{i}';pic=f'https://artist.invalid/photo{i}.jpg'
        actual=n+'ズ' if n==NAME else n
        grant='ロゴはイベント告知に使用可能です。写真は事前のご相談が必要です。' if n=='権利確認' else 'アー写はイベント告知に使用可能です。'
        rows[n]=dict(evidence(n,actual,grant),source=url,photo_page=url,photo_url=pic)
        pages[url]=page_html(actual,grant).replace('/group.jpg',f'/photo{i}.jpg')
    monkeypatch.setattr(web,'discover',lambda ns:{n:dict(rows[n]) for n in ns})
    monkeypatch.setattr(web,'fetch',lambda u,image=False:photo() if image else pages[u].encode())
    parsed=dict(ok=True,data=dict(event_name='2025年架空公演',event_date='2025-01-11',artists=names,
        venue='検証会場',open_time='10:00',start_time='10:30',tickets=[],free_texts=[]))
    monkeypatch.setattr(event_intake,'parse_event_template',lambda _:parsed)
    monkeypatch.setattr(event_intake,'validate_intake',lambda _: (True,[]))
    saved={}
    monkeypatch.setattr(intake_draft_store,'save_draft',lambda data:(saved.update(json.loads(json.dumps(data))) or 'd'*32))
    monkeypatch.setattr(intake_draft_store,'load_draft',lambda _:saved)
    monkeypatch.setattr(intake_draft_store,'delete_draft',lambda _:True)
    push=Mock(return_value=True);monkeypatch.setattr(auto_production,'_push',push)
    monkeypatch.setattr(main,'reply_messages',Mock(side_effect=AssertionError('no live replies')))
    def render(pid):
        import logic_timetable as tt
        from constants import FONT_DIR
        from pathlib import Path
        from services import face_framing,project_media
        with database_mock.SessionLocal() as db:
            project=db.get(database_mock.TimetableProject,pid)
            settings=json.loads(project.settings_json)
            assert set(new+[empty]) <= settings['artist_photos'].keys()
            assert not set(bad)&settings['artist_photos'].keys()
        monkeypatch.setattr(tt,'st',None)
        monkeypatch.setattr(tt,'_prefetch_tt_images',lambda rs,db,target_size,**kw:{n:face_framing.fit_timetable(Image.new('RGB',(1200,600),'white'),'',target_size) for _,n,*_ in rs if n not in bad})
        monkeypatch.setattr(face_framing,'bounds',lambda *a:None)
        font=str(Path(FONT_DIR)/'keifont.ttf');assert Path(font).is_file()
        data=[[f'{10+i//3:02d}:{i%3*20:02d}',n,'',''] for i,n in enumerate(names)]
        with project_media.context(settings['artist_photos'],settings[auto.META]):
            im=tt.generate_timetable_image(data,font_path=font,columns=2)
        assert im.size==(3600,2400)
        stream=io.BytesIO();im.save(stream,'PNG');assert len(stream.getvalue())>10000
        return [],[]
    monkeypatch.setattr(main,'render_draft_set_for_project',render)
    cfg=main.BotConfig('mock','mock',frozenset(['owner']),frozenset())
    main._parse_intake_and_reply('2025年架空公演\n【イベント種別】ガールズ','r',cfg,owner='owner')
    main._create_and_reply('d'*32,'r',cfg,owner='owner')
    text=push.call_args.args[1][-1]['text']
    for expected in ['出演者数　27組','登録済み　20組','新規登録　4組','写真追加　1組','確認保留　2組',NAME,'権利確認','名称の一致','利用条件']:
        assert expected in text
    assert push.call_count==2 and len(text)<5000
    with database_mock.SessionLocal() as db:
        assert db.query(database_mock.Artist).count()==25
        assert db.query(database_mock.TimetableProject).count()==1
        assert db.query(database_mock.Artist).filter(database_mock.Artist.name==existing[0]).one().image_filename=='existing.jpg'
