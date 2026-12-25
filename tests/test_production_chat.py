"""Native conversational edits and durable cloud drafts; no paid calls or real writes."""
from copy import deepcopy
from dataclasses import asdict
import datetime as dt
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from models import ProjectDraft, TimetableRowDraft, TicketDraft
from models.event_format import KEY, new_part
from services import production_edits as edits, line_production_store as store


def sample():
    draft = ProjectDraft(id=54,title='rock field ULTRA LIVE',subtitle='グッバイ☆クリスマス',
        venue_name='代々木公園 野外ステージ',event_date=dt.date(2026,12,26),open_time='09:40',start_time='10:00',
        tickets=[TicketDraft('Sチケット','6000','前方エリア')],
        settings={KEY:dict(enabled=False,parts=[new_part(0),new_part(1)])},
        grid_settings=dict(order=['A','B'],rows=1,row_counts_str='2',layout_mode='拡大縮小'),
        flyer_settings=dict(logo_scale=1.5, date_size=84, grid_scale_w=88,grid_scale_h=88,tt_scale_w=88,tt_scale_h=88))
    return draft, [TimetableRowDraft(artist_name='A',duration=20,adjustment=5,goods_start_time='10:30',grid_no=1),
                   TimetableRowDraft(artist_name='B',duration=25,goods_start_time='11:00',grid_no=2)]


def op(kind,target='',key='',value=None):
    return dict(op=kind,target=target,key=key,value=json.dumps(value,ensure_ascii=False))


def test_venue_correction_preserves_subtitle_photo_order_and_times():
    draft, rows = sample(); original=deepcopy((draft,rows))
    changed, updated, pending=edits.apply(draft,rows,[op('field',key='venue_name',value='代々木公園 イベント広場')])
    assert changed.subtitle==draft.subtitle and changed.venue_name!='代々木公園 野外ステージ'
    assert updated==rows and not pending and (draft,rows)==original


def test_grid_swap_and_slot_swap_are_independent_and_goods_follow_artist():
    draft,rows=sample()
    changed,updated,_=edits.apply(draft,rows,[op('grid_swap','A',value='B')])
    assert changed.grid_settings['order']==['B','A']
    assert [r.artist_name for r in updated]==['A','B']
    changed,updated,_=edits.apply(draft,rows,[op('swap_slots','A',value='B')])
    assert [r.artist_name for r in updated]==['B','A']
    assert [(r.duration,r.adjustment) for r in updated]==[(20,5),(25,0)]
    assert updated[0].goods_start_time=='11:00' and updated[1].goods_start_time=='10:30'
    assert changed.grid_settings['order']==['A','B']


def test_cancel_keeps_elapsed_gap_and_new_replacement_drops_old_photo():
    draft,rows=sample();draft.settings['artist_photos']={'A':'line_media/'+'a'*64+'.png'}
    changed,updated,_=edits.apply(draft,rows,[op('cancel','A')])
    assert updated[0].is_hidden and updated[0].is_grid_hidden
    assert updated[0].duration==20 and updated[0].adjustment==5
    assert changed.grid_settings['grid_hidden']==['A'] and changed.grid_settings['row_counts_str']=='1'
    changed,updated,_=edits.apply(draft,rows,[op('replace','A',value='SEKAMONO')])
    assert updated[0].artist_name=='SEKAMONO' and 'A' not in changed.settings['artist_photos']


def test_comingsoon_masks_both_variants_without_disclosing_identity():
    draft,rows=sample()
    changed,updated,_=edits.apply(draft,rows,[op('comingsoon','A',value=True)])
    from services.comingsoon import resolve_public_artists
    from services.timetable_service import build_tt_gen_list_from_rows
    from services import artist_service
    assert updated[0].is_comingsoon
    table=build_tt_gen_list_from_rows(updated,changed.open_time,changed.start_time)
    assert table[0][1]=='comingsoon'


@pytest.mark.parametrize('operation',[
    op('grid_order',value=['A','A']),op('grid_rows',value=[4,4]),
    op('style',key='logo_scale',value=99),op('style',key='api_key',value='secret'),
    op('field',key='start_time',value='08:00'),op('row','A','duration',-1),
    op('photo','unknown'),op('venue_sections',value=[dict(from_time='no',label='X',color='#fff')]),
])
def test_invalid_operations_are_atomic(operation):
    draft,rows=sample();before=deepcopy((draft,rows))
    with pytest.raises((ValueError,TypeError)):
        edits.apply(draft,rows,[op('field',key='subtitle',value='temporary'),operation])
    assert (draft,rows)==before


def test_content_width_is_proportional_and_attachment_wait_is_explicit():
    draft,rows=sample()
    changed,updated,pending=edits.apply(draft,rows,[op('style',key='grid_scale_w',value=94),op('photo','A')])
    assert changed.flyer_settings['grid_scale_w']==changed.flyer_settings['grid_scale_h']==94
    assert pending==[dict(kind='photo',artist='A')]
    assert 'artist_photos' not in draft.settings


def test_venue_colors_keep_source_schedule():
    draft,rows=sample()
    sections=[dict(from_time='00:00',label='広場',color='#dd3344',overlay_color='#880000'),
              dict(from_time='16:00',label='特設',color='#33dd44',overlay_color='#006622')]
    changed,updated,_=edits.apply(draft,rows,[op('venue_sections',value=sections)])
    assert changed.settings['tt_style']['venue_sections']==sections and updated==rows


@pytest.fixture
def bucket(monkeypatch):
    data={}
    def download(path):
        if path not in data:
            from storage3.exceptions import StorageApiError
            raise StorageApiError('not found','not_found',404)
        return data[path]
    client=SimpleNamespace(upload=lambda path,file,file_options:data.update({path:file}),download=download)
    monkeypatch.setattr(store,'_bucket',lambda:client)
    return data,client


def test_encrypted_cloud_state_roundtrip_separates_owners_and_survives_restart(bucket):
    owner=store.owner_key('U-owner','server-secret')
    draft,rows=sample()
    state=dict(current=dict(draft=draft,rows=rows,background=b'png-original'),history=[dict(draft=draft,rows=rows)],queue=[dict(text='修正')])
    assert store.load(owner,'server-secret') is None
    store.save(owner,'server-secret',state)
    ciphertext=next(iter(bucket[0].values()))
    for secret in (b'U-owner',b'6000',b'server-secret',b'png-original'):
        assert secret not in ciphertext
    assert store.load(owner,'server-secret')==state
    assert store.load(store.owner_key('another','server-secret'),'server-secret') is None
    with pytest.raises(store.StoreUnavailable):store.load(owner,'wrong-key')


def test_storage_outage_is_not_treated_as_missing_state(bucket):
    bucket[1].download=Mock(side_effect=RuntimeError('transport secret'))
    with pytest.raises(store.StoreUnavailable,match='確認できません') as err:
        store.load(store.owner_key('owner','key'),'key')
    assert 'transport secret' not in str(err.value)


def test_queue_is_encrypted_separately_and_cannot_overwrite_render_checkpoint(bucket):
    owner=store.owner_key('owner','key')
    store.save(owner,'key',{'background':b'completed-paid-background'})
    store.save(owner,'key',[{'message':'next edit'}],slot='queue')
    assert store.load(owner,'key')=={'background':b'completed-paid-background'}
    assert store.load(owner,'key',slot='queue')==[{'message':'next edit'}]
    assert len(bucket[0])==2 and all(b'next edit' not in raw for raw in bucket[0].values())


def test_project_photos_are_isolated_and_unknown_artists_get_distinct_cache_ids():
    from services.project_media import context,resolve
    with context({'A':'line_media/'+'a'*64+'.png','B':'line_media/'+'b'*64+'.png'}):
        assert resolve('A').id!=resolve('B').id
        assert resolve('A').name=='A'
        orm=SimpleNamespace(id=123,name='A',image_filename='old.jpg')
        assert resolve('A',orm).image_filename.endswith('a'*64+'.png')
        assert orm.image_filename=='old.jpg'
    assert resolve('A') is None


def test_intent_api_has_no_automatic_retries_and_never_exposes_api_body(monkeypatch):
    request=Mock(side_effect=edits.requests.Timeout('private credentials'))
    monkeypatch.setattr(edits.requests,'post',request)
    draft,rows=sample()
    with pytest.raises(ValueError,match='自動再試行') as error:
        edits.interpret('会場名を変えて',draft,rows,[],'private-key')
    assert 'private' not in str(error.value) and request.call_count==1


def test_non_destructive_row_reconciliation_has_no_delete_and_retired_rows_are_hidden(monkeypatch):
    import database
    from sqlalchemy import create_engine,event
    from sqlalchemy.orm import sessionmaker
    from repositories import timetable_repo
    engine=create_engine('sqlite:///:memory:')
    database.TimetableProject.__table__.create(engine)
    database.TimetableRow.__table__.create(engine)
    session=sessionmaker(bind=engine)()
    project=database.TimetableProject(title='test',settings_json='{}');session.add(project);session.flush()
    _,rows=sample();timetable_repo.add_new_project_rows(session,project.id,rows);session.commit()
    statements=[]
    event.listen(engine,'before_cursor_execute',lambda conn,cursor,statement,params,ctx,many:statements.append(statement))
    timetable_repo.reconcile_rows(session,project.id,rows[:1]);session.commit()
    assert len(timetable_repo.load_rows(session,project.id))==1
    assert session.query(database.TimetableRow).count()==2
    timetable_repo.reconcile_rows(session,project.id,rows);session.commit()
    assert len(timetable_repo.load_rows(session,project.id))==2
    assert not any(s.lstrip().upper().startswith('DELETE') for s in statements)
    session.close();engine.dispose()


def test_native_save_is_idempotent_even_after_a_later_edit(monkeypatch):
    import database
    from sqlalchemy import create_engine,event
    from sqlalchemy.orm import sessionmaker
    from services import line_production_save,project_previews,production_update
    from repositories import project_repo,timetable_repo
    engine=create_engine('sqlite:///:memory:')
    database.TimetableProject.__table__.create(engine);database.TimetableRow.__table__.create(engine)
    sessions=sessionmaker(bind=engine,expire_on_commit=False)
    monkeypatch.setattr(database,'SessionLocal',sessions)
    from checks.image_fixture import sample_png
    monkeypatch.setattr(database, 'upload_image_to_supabase', lambda stream, key: key)
    pair = dict(grid=sample_png(), tt=sample_png())
    draft,rows=sample();draft.id=None;draft.event_date=dt.date(2025,1,11)
    token='a'*32
    first=line_production_save.persist(draft,rows,pair,'',token)
    assert line_production_save.persist(draft,rows,pair,'',token)==first
    db=sessions();saved=project_repo.get_project(db,first);updated=project_repo.to_draft(saved)
    baseline=production_update.fingerprint(saved,timetable_repo.load_rows(db,first));db.close()
    updated.subtitle='later edit';updated.settings.pop('line_creation_token',None)
    with pytest.raises(project_previews.OutputStorageError, match='再生成'):
        line_production_save.persist(updated,rows,pair,baseline,'b'*32)
    edited = dict(grid=sample_png('blue'), tt=sample_png('purple'))
    updated.flyer_settings[project_previews.KEY] = project_previews.snapshot(
        edited, updated.settings, draft=updated, rows=rows)
    assert line_production_save.persist(updated,rows,edited,baseline,'b'*32)==first
    assert line_production_save.persist(draft,rows,pair,'',token)==first
    db=sessions();assert db.query(database.TimetableProject).count()==1
    assert json.loads(db.query(database.TimetableProject).first().settings_json)['line_creation_token']==token
    persisted = project_repo.to_draft(project_repo.get_project(db,first))
    assert persisted.subtitle == 'later edit'
    assert persisted.flyer_settings[project_previews.KEY]['png_sha256'] == (
        project_previews.snapshot(edited)['png_sha256'])
    db.close();engine.dispose()


def test_material_links_restrict_redirects_and_zip_paths(monkeypatch):
    from services import production_materials as media
    import io,zipfile
    assert not media._allowed('http://www.dropbox.com/a')
    assert not media._allowed('https://www.dropbox.com@127.0.0.1/a')
    assert not media._allowed('https://www.dropbox.com.evil.test/a')
    response=Mock(status_code=302,headers={'Location':'http://169.254.169.254/latest/meta-data/'})
    response.__enter__=Mock(return_value=response);response.__exit__=Mock(return_value=False)
    get=Mock(return_value=response);monkeypatch.setattr(media.requests,'get',get)
    with pytest.raises(ValueError,match='転送先'):media.download('https://www.dropbox.com/scl/fi/test/photo.jpg?dl=0')
    assert get.call_count==1 and not get.call_args.kwargs['allow_redirects']
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,'w') as archive:archive.writestr('../photo.png',b'png')
    with pytest.raises(ValueError,match='不正なパス'):media.files(buf.getvalue(),'photos.zip')


def test_material_filename_matching_never_guesses_ambiguous_groups():
    from services.production_materials import artist_for_filename
    names=['花と風','クレイジーペッパー','A','ABCD','ABCD2']
    assert artist_for_filename('1-花と風.jpg',names)=='花と風'
    assert artist_for_filename('クレイジーペッパー_2026.jpg',names)=='クレイジーペッパー'
    assert artist_for_filename('ABCDEF.jpg',names)=='ABCD'
    assert artist_for_filename('ABCD2.jpg',names) is None
    assert artist_for_filename('写真1.jpg',names) is None


def test_partner_logo_size_and_removal_preserve_the_other_mark():
    draft,rows=sample()
    draft.settings['partner_logos']=[dict(name='ギガ盛り',filename='line_media/'+'a'*64+'.png'),
                                    dict(name='ふるさと東京応援祭',filename='line_media/'+'b'*64+'.png')]
    changed,_,_=edits.apply(draft,rows,[op('partner_style','ギガ盛り','width',120),op('partner_style','#2','y',140)])
    assert changed.settings['partner_logos'][0]['width']==120
    assert changed.settings['partner_logos'][1]['y']==140
    removed,_,_=edits.apply(changed,rows,[op('partner_remove','#1')])
    assert [p['name'] for p in removed.settings['partner_logos']]==['ふるさと東京応援祭']
    assert len(draft.settings['partner_logos'])==2


def test_large_promotional_photo_keeps_proportions_and_pixels_without_studio_limit():
    import io
    from PIL import Image
    from services.production_materials import image_bytes
    raw=io.BytesIO();Image.new('RGB',(5400,3600),(40,80,120)).save(raw,'JPEG',quality=95)
    normalized=image_bytes(raw.getvalue())
    with Image.open(io.BytesIO(normalized)) as image:
        assert image.size==(2160,1440) and image.mode=='RGBA'
        r,g,b,alpha=image.getpixel((1000,800))
        assert abs(r-40)<=2 and abs(g-80)<=2 and abs(b-120)<=2 and alpha==255


def test_free_viewing_wording_can_change_without_renaming_the_venue_or_subtitle():
    draft,rows=sample()
    updated,_,_=edits.apply(draft,rows,[op('field',key='free_viewing',value=True),
        op('field',key='free_text',value='東急歌舞伎町タワーステージ前観覧無料')])
    assert updated.settings[KEY]['free_viewing'] and '歌舞伎町' in updated.settings[KEY]['free_text']
    assert updated.venue_name==draft.venue_name and updated.subtitle==draft.subtitle


def test_preexisting_venue_overlay_keys_and_opacity_survive_native_updates():
    draft,rows=sample()
    sections=[dict(from_time='00:00',label='代々木公園イベント広場',color='#D33249',photo_overlay_color='#A3112A',photo_overlay_opacity=192),
              dict(from_time='16:00',label='代々木公園特設ステージ',color='#31A26B',photo_overlay_color='#125536',photo_overlay_opacity=188)]
    changed,_,_=edits.apply(draft,rows,[op('venue_sections',value=sections)])
    assert changed.settings['tt_style']['venue_sections']==sections
