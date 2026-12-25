"""Owner-DM conversation lifecycle, retries, queued instructions and restart recovery."""
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bot import main, production_chat as chat
from services import production_edits, production_update, line_production_save
from test_production_chat import sample, op

USER='Uowner'
CONFIG=main.BotConfig('server-secret','access-token',frozenset([USER]),frozenset())


def event(text=None, kind='text', user=USER, data='', **extra):
    event.n += 1
    value=dict(type='postback' if data else 'message', webhookEventId=str(event.n), replyToken='r'+str(event.n),
        source=dict(type='user',userId=user),message=dict(type=kind,id=str(event.n),**extra))
    if text is not None:value['message']['text']=text
    if data:value['postback']=dict(data=data)
    return value
event.n=0


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setenv('LINE_CONVERSATION_ENABLED','1')
    chat.STATES.clear();chat.ACTIVE.clear();chat.QUEUES.clear()
    memory={};tasks=[]
    monkeypatch.setattr(chat.store,'save',lambda owner,secret,state,slot='draft':memory.update({owner+':'+slot:deepcopy(state)}))
    monkeypatch.setattr(chat.store,'load',lambda owner,secret,slot='draft':deepcopy(memory.get(owner+':'+slot)))
    transport=SimpleNamespace(reply_messages=Mock(),upload_generated_png=Mock(return_value='https://example.com/image.png'),
        build_image_message=main.build_image_message,build_preview_png=main.build_preview_png)
    from checks.image_fixture import memory_delivery
    memory_delivery(transport)
    monkeypatch.setattr(chat.transport,'_transport',lambda:transport)
    push=Mock(return_value=True);monkeypatch.setattr(chat.transport,'_push',push)
    monkeypatch.setattr(chat.transport,'_credentials',lambda:('key','owner','owner'))
    monkeypatch.setattr(chat.transport,'_spawn',lambda work:tasks.append(work))
    from checks.image_fixture import preview_pair
    monkeypatch.setattr(chat,'_render',lambda s:s.update(images=preview_pair(),render_ready=True))
    draft,rows=sample()
    monkeypatch.setattr(production_update,'load_target',lambda pid:dict(draft=deepcopy(draft),rows=deepcopy(rows),revision='rev'))
    yield SimpleNamespace(memory=memory,tasks=tasks,reply=transport.reply_messages,push=push,transport=transport)
    chat.STATES.clear();chat.ACTIVE.clear();chat.QUEUES.clear()


def finish(fixture):
    while fixture.tasks:fixture.tasks.pop(0)()


def select(fixture):
    assert chat.handle(event('案件 #54'),CONFIG)
    finish(fixture)
    return chat.STATES[USER]


def test_owner_authorization_and_other_bot_workflows_remain_available(isolated,monkeypatch):
    assert not chat.handle(event('フライヤー作成',user='Uother'),CONFIG)
    group=event('フライヤー作成');group['source']['type']='group'
    assert not chat.handle(group,CONFIG)
    assert not chat.handle(event('普通の依頼'),CONFIG)
    assert not chat.handle(event(data='aip|unrelated'),CONFIG)
    monkeypatch.setenv('LINE_CONVERSATION_ENABLED','0')
    assert not chat.handle(event('フライヤー作成'),CONFIG)


def test_edit_preview_undo_and_redo_preserve_native_state(isolated,monkeypatch):
    s=select(isolated)
    interpret=Mock(return_value=dict(summary='会場名を変更',questions=[],operations=[op('field',key='venue_name',value='新会場')]))
    monkeypatch.setattr(production_edits,'interpret',interpret)
    message=event('日付の下の会場名だけ新会場に変更して')
    assert chat.handle(message,CONFIG)
    assert chat.handle(message,CONFIG)
    finish(isolated)
    assert interpret.call_count==1 and s['current']['draft'].venue_name=='新会場'
    assert s['current']['draft'].subtitle=='グッバイ☆クリスマス'
    assert len(s['history'])==1 and not s['saved']
    assert len(isolated.push.call_args.args[1])==4
    chat.handle(event('前の版に戻す'),CONFIG);finish(isolated)
    assert s['current']['draft'].venue_name=='代々木公園 野外ステージ'
    chat.handle(event('やり直す'),CONFIG);finish(isolated)
    assert s['current']['draft'].venue_name=='新会場'


def test_restart_loads_preview_history_and_deduplicates_redelivery(isolated,monkeypatch):
    s=select(isolated)
    monkeypatch.setattr(production_edits,'interpret',lambda *a:dict(summary='サブタイトル変更',questions=[],operations=[op('field',key='subtitle',value='祭り')]))
    message=event('サブタイトルを祭りにして')
    chat.handle(message,CONFIG);finish(isolated)
    chat.STATES.clear()
    chat.handle(event('確認'),CONFIG);finish(isolated)
    restored=chat.STATES[USER]
    assert restored['current']['draft'].subtitle=='祭り' and restored['history']
    chat.handle(message,CONFIG);assert not isolated.tasks
    chat.handle(event('前の版に戻す'),CONFIG);finish(isolated)
    assert restored['current']['draft'].subtitle=='グッバイ☆クリスマス'


def test_interrupted_work_never_repeats_paid_requests_automatically(isolated,monkeypatch):
    s=select(isolated)
    chat.handle(event('背景を生成して'),CONFIG)
    assert s['busy'] and isolated.tasks
    isolated.tasks.clear();chat.STATES.clear();chat.ACTIVE.clear()
    interpret=Mock();monkeypatch.setattr(production_edits,'interpret',interpret)
    chat.handle(event('確認'),CONFIG)
    assert chat.STATES[USER]['interrupted'] and not isolated.tasks
    chat.handle(event('再開'),CONFIG);finish(isolated)
    assert not chat.STATES[USER]['busy']
    interpret.assert_not_called()


def test_received_followup_during_processing_is_durably_queued_in_order(isolated,monkeypatch):
    s=select(isolated)
    monkeypatch.setattr(production_edits,'interpret',lambda text,*a:dict(summary=text,questions=[],operations=[op('field',key='venue_name',value=text)]))
    first=event('会場A');second=event('会場B')
    chat.handle(first,CONFIG);chat.handle(second,CONFIG);chat.handle(second,CONFIG)
    assert len(chat.QUEUES[USER])==1
    owner=chat.store.owner_key(USER,CONFIG.channel_secret)
    assert isolated.memory[owner+':queue'][0]['message']['text']=='会場B'
    assert 'queue' not in isolated.memory[owner+':draft']
    finish(isolated)
    assert s['current']['draft'].venue_name=='会場B' and len(s['history'])==2


def test_stale_or_stolen_buttons_cannot_save(isolated,monkeypatch):
    s=select(isolated)
    save=Mock();monkeypatch.setattr(line_production_save,'persist',save)
    assert chat.handle(event(data=f"pc|{s['token']}|0|save"),CONFIG)
    save.assert_not_called()
    config=main.BotConfig('s','t',frozenset([USER,'Uowner2']),frozenset())
    assert chat.handle(event(user='Uowner2',data=f"pc|{s['token']}|{s['revision']}|save"),config)
    save.assert_not_called()


def test_uncertain_save_keeps_same_idempotency_token_and_blocks_edits(isolated,monkeypatch):
    s=select(isolated)
    s['current']['draft'].flyer_settings.update(bg_id=1,logo_id=2)
    save=Mock(side_effect=[RuntimeError('unknown DB response'),54]);monkeypatch.setattr(line_production_save,'persist',save)
    chat.handle(event('保存'),CONFIG);finish(isolated)
    assert s['uncertain']
    token=s['save_token']
    chat.handle(event('会場を別名にして'),CONFIG);assert not isolated.tasks
    chat.STATES.clear();chat.handle(event('保存'),CONFIG);finish(isolated)
    restored=chat.STATES[USER]
    assert save.call_count==2 and restored['saved'] and not restored['uncertain']
    assert save.call_args.args[-1]==token


def test_storage_failure_stops_work_before_paid_api(isolated,monkeypatch):
    select(isolated)
    monkeypatch.setattr(chat.store,'save',Mock(side_effect=chat.store.StoreUnavailable('クラウド保存失敗')))
    interpret=Mock();monkeypatch.setattr(production_edits,'interpret',interpret)
    chat.handle(event('背景を生成して'),CONFIG)
    assert not isolated.tasks and not chat.STATES[USER]['busy']
    interpret.assert_not_called()


def test_photo_is_project_local_and_waits_for_explicit_target(isolated,monkeypatch):
    import database
    from services import production_materials
    s=select(isolated)
    monkeypatch.setattr(chat.transport,'_download',lambda *a:b'original')
    monkeypatch.setattr(production_materials,'image_bytes',lambda raw:raw)
    upload=Mock(return_value='stored');monkeypatch.setattr(database,'upload_image_to_supabase',upload)
    chat.handle(event(kind='image'),CONFIG);finish(isolated)
    upload.assert_not_called()
    monkeypatch.setattr(production_edits,'interpret',lambda *a:dict(summary='Aのアー写を差し替え',questions=[],operations=[op('photo','A')]))
    chat.handle(event('Aのアー写を差し替えて'),CONFIG);finish(isolated)
    assert s['pending']==[dict(kind='photo',artist='A')]
    chat.handle(event(kind='image'),CONFIG);finish(isolated)
    assert upload.call_count==1 and not s['pending']
    assert s['current']['draft'].settings['artist_photos']['A'].startswith('line_media/')


def test_grid_only_overview_does_not_invent_performance_times(isolated,monkeypatch):
    from test_auto_production import event as overview
    project,rows=chat._grid_only(overview())
    assert project.settings['production_timetable_pending'] and all(r.duration==0 for r in rows)
    assert project.grid_settings['order']==overview()['artists']


def test_main_routes_conversation_before_generic_image_flow(isolated,monkeypatch):
    from bot import free_flyer
    generic=Mock();monkeypatch.setattr(free_flyer,'handle',generic)
    main.handle_event(event('フライヤー作成'),CONFIG)
    generic.assert_not_called()


def test_committed_save_is_not_rolled_back_in_memory_when_final_checkpoint_fails(isolated,monkeypatch):
    s=select(isolated)
    s['current']['draft'].flyer_settings.update(bg_id=1,logo_id=2)
    persist=Mock(return_value=54);monkeypatch.setattr(line_production_save,'persist',persist)
    save=chat.store.save
    def flaky(owner,secret,state,slot='draft'):
        if slot=='draft' and state.get('saved') and not state['busy']:
            raise chat.store.StoreUnavailable('一時的なStorage障害')
        save(owner,secret,state,slot=slot)
    monkeypatch.setattr(chat.store,'save',flaky)
    chat.handle(event('保存'),CONFIG);finish(isolated)
    assert s['saved'] and s['project_id']==54 and s['save_token']
    token=s['save_token']
    monkeypatch.setattr(chat.store,'save',save)
    chat.handle(event('保存'),CONFIG);finish(isolated)
    assert persist.call_args.args[-1]==token


def test_preview_delivery_failure_keeps_successful_edit(isolated,monkeypatch):
    s=select(isolated)
    monkeypatch.setattr(production_edits,'interpret',lambda *a:dict(summary='会場変更',questions=[],operations=[op('field',key='venue_name',value='新しい会場')]))
    isolated.transport.upload_generated_png.return_value=None
    chat.handle(event('会場名を変えて'),CONFIG);finish(isolated)
    assert s['current']['draft'].venue_name=='新しい会場' and s['render_ready']
    isolated.transport.upload_generated_png.return_value='https://example.com/restored.png'
    chat.handle(event('確認'),CONFIG);finish(isolated)
    assert sum(m['type']=='image' for m in isolated.push.call_args.args[1])==2
    assert s['current']['draft'].venue_name=='新しい会場'


def test_health_reports_only_configuration_booleans(monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY','private-key')
    value=main.production_health()
    assert value['enabled'] and value['ai_configured']
    assert 'private-key' not in str(value) and all(isinstance(v,bool) for v in value.values())


def test_failed_queue_checkpoint_does_not_run_an_unaccepted_instruction(isolated,monkeypatch):
    s=select(isolated)
    interpret=Mock(return_value=dict(summary='変更',questions=[],operations=[]))
    monkeypatch.setattr(production_edits,'interpret',interpret)
    chat.handle(event('一つ目の修正'),CONFIG)
    save=chat.store.save
    monkeypatch.setattr(chat.store,'save',Mock(side_effect=chat.store.StoreUnavailable('保存失敗')))
    chat.handle(event('二つ目の修正'),CONFIG)
    assert not chat.QUEUES[USER]
    monkeypatch.setattr(chat.store,'save',save)
    finish(isolated)
    assert interpret.call_count==1


def test_active_conversation_masks_the_current_project_before_legacy_picker(isolated,monkeypatch):
    from bot import comingsoon
    s=select(isolated)
    legacy=Mock(return_value=True);monkeypatch.setattr(comingsoon,'handle',legacy)
    monkeypatch.setattr(production_edits,'interpret',lambda *a:dict(summary='非公開表示へ変更',questions=[],operations=[op('comingsoon','A',value=True)]))
    main.handle_event(event('Aをcoming soonにして'),CONFIG);finish(isolated)
    assert s['current']['rows'][0].is_comingsoon
    legacy.assert_not_called()


def test_expired_button_does_not_start_a_conversation_that_captures_other_commands(isolated):
    chat.handle(event(data='pc|'+'a'*16+'|0|save'),CONFIG)
    assert USER not in chat.STATES
    assert not chat.handle(event('アー写変更'),CONFIG)


def test_queued_instruction_reloads_after_restart_without_overwriting_paid_work_cache(isolated,monkeypatch):
    s=select(isolated)
    monkeypatch.setattr(production_edits,'interpret',lambda *a:dict(summary='続きの修正',questions=[],operations=[op('field',key='venue_name',value='後の指示')]))
    chat.handle(event('背景生成の途中'),CONFIG)
    s['bg_cache']={'hash':'completed-background','data':b'paid-background'}
    chat._checkpoint(USER,CONFIG,s)
    chat.handle(event('後の修正'),CONFIG)
    owner=chat.store.owner_key(USER,CONFIG.channel_secret)
    assert isolated.memory[owner+':draft']['bg_cache']['data']==b'paid-background'
    isolated.tasks.clear();chat.STATES.clear();chat.ACTIVE.clear();chat.QUEUES.clear()
    chat.handle(event('再開'),CONFIG);finish(isolated)
    restored=chat.STATES[USER]
    assert restored['bg_cache']['data']==b'paid-background'
    assert restored['current']['draft'].venue_name=='後の指示'
    assert not chat.QUEUES[USER]
