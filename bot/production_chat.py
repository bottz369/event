"""Cloud-native owner DM production conversation. No browser or Mac dependency.

One Railway process/replica is required. Every accepted event is checkpointed
before work; incomplete paid requests require an explicit retry after restart.
"""
from copy import deepcopy
import hashlib
import io
import os
import re
import threading
import uuid

from bot import auto_production as transport
from services import line_production_store as store
from services.artist_evidence import VERSION as EVIDENCE_VERSION

# Earlier local drafts have no authenticated input stamp. Require a fresh
# render once without invalidating the artist records in saved projects.
IMAGE_VALIDATOR = f'{EVIDENCE_VERSION}:render-v2'

LOCK = threading.RLock()
WORK = threading.Lock()
STATES = {}
ACTIVE = set()
QUEUES = {}
STARTS = ('フライヤー作成', 'フライヤー制作', '告知画像作成', '会話でフライヤー', 'フライヤー修正')


def enabled():
    return os.environ.get('LINE_CONVERSATION_ENABLED', '0').lower() in ('1', 'true')


def _checkpoint(user, config, state):
    with LOCK:
        store.save(store.owner_key(user, config.channel_secret), config.channel_secret, state)


def _queue(user,config):
    if user not in QUEUES:
        value=store.load(store.owner_key(user,config.channel_secret),config.channel_secret,slot='queue')
        if value is not None and (not isinstance(value,list) or len(value)>40):
            raise store.StoreUnavailable('処理待ちの指示を開けません。管理者にご連絡ください。')
        QUEUES[user]=value or []
    return QUEUES[user]


def _save_queue(user,config):
    store.save(store.owner_key(user,config.channel_secret),config.channel_secret,_queue(user,config),slot='queue')


def _clear_queue(user,config):
    previous=QUEUES.get(user)
    QUEUES[user]=[]
    try:_save_queue(user,config)
    except store.StoreUnavailable:
        if previous is None:QUEUES.pop(user,None)
        else:QUEUES[user]=previous
        raise


def _text(value):
    return dict(type='text', text=value[:4900])


def _controls(state, text):
    buttons = [('確認', 'status'), ('保存', 'save'), ('前の版に戻す', 'undo'), ('やり直す', 'redo'), ('終了', 'end')]
    return {**_text(text), 'quickReply': {'items': [dict(type='action', action=dict(type='postback',
        label=label, data=f"pc|{state['token']}|{state['revision']}|{action}")) for label, action in buttons]}}


def _new():
    return dict(token=uuid.uuid4().hex[:16], revision=0, busy=False, interrupted=False, uncertain=False,
                seen=[], overview='', document='', result=None, current=None, baseline='', project_id=None,
                images={}, history=[], redo=[], recent=[], pending=[], bg_cache={}, save_token='', questions=[],render_ready=False,
                inbox=[],incoming_photos={},image_validator=IMAGE_VALIDATOR)


def _images_current(state):
    from services.image_quality import current_pair
    return (state.get('render_ready') and state.get('image_validator')==IMAGE_VALIDATOR and state.get('current')
            and current_pair(state['current']['draft'], state.get('images'), state['current']))


def _status(state):
    if state.get('uncertain'):
        return [_text('保存結果の確認待ちです。「保存」で同じ保存要求を確認してください。')]
    if state.get('inbox'):
        from database import get_image_url
        first=state['inbox'][0]
        url=get_image_url(first['path'])
        messages=[_text('グループ名を確認したい写真があります。\n'+'\n'.join(f"写真{p['id']}：{p['filename']}" for p in state['inbox'][:30])+
                      f"\n次の画像は写真{first['id']}です。「写真{first['id']}は花と風」のように送信してください。\n使わない場合は「未割当写真を使わず進める」と送信できます。")]
        if url:messages.append(transport._transport().build_image_message(url,url))
        return messages
    if state.get('interrupted'):
        return [_text('Botの再起動前の処理が中断されています。下書きは残っています。\n「再開」で続きを確認できます。保存中だった場合は「保存」で同じ保存要求を確認します。AI処理は自動再実行していません。')]
    if state['questions']:
        return [_text('確認させてください。\n' + '\n'.join(state['questions']))]
    if state['pending']:
        item = state['pending'][0]
        label = item.get('artist') or {'logo': 'メインロゴ', 'background': '背景', 'partner_logo': '追加ロゴ'}.get(item['kind'], '画像')
        return [_controls(state, f'「{label}」の画像を次に送ってください。透過PNGは「ファイル」で送信できます。\n画像待ちを取り消す場合は「画像待ちを解除」と送信してください。')]
    if state.get('held_assets'):
        roles = '・'.join('背景' if k == 'background' else 'ロゴ' for k in state['held_assets'])
        return [_controls(state, f'「{roles}」を取得できなかったため画像を保留しています。素材を再指定してください。')]
    if state.get('result'):
        # The existing review formatter may change; facts remain available independently.
        event = state['result']['event']
        text = f"{event['event_date']} {event['event_name']} {event.get('subtitle','')}\n会場：{event['venue']}\nOPEN {event['open_time']} / START {event['start_time']}\n出演：" + ' / '.join(event['artists'])
        parts = state['result'].get('parts', [])
        text += '\n' + ('\n'.join(f"{p['name']}：{len(p['rows'])}出演枠" for p in parts) if parts else 'タイムテーブルは未提供です。アー写グリッドから作成します。')
        text += '\n' + '\n'.join(state['result'].get('warnings', [])) + '\n内容を確認し「この内容で作成」と送信してください。'
        return [_text(text)]
    current = state.get('current')
    if not current:
        return [_text('フライヤーの会話制作を開始しました。\n公演概要を送ってください。タイムテーブルはPDF・Excel(.xlsx)・CSV・テキストで後から追加できます。\n「背景はクリスマスで生成して」「案件 #54」のように依頼できます。写真はグループ名を添えて送ってください。\nAI解析・背景生成にはAPI料金が発生します。下書きはクラウドで30日間保持します。')]
    draft = current['draft']
    if state.get('images') and not _images_current(state):
        state['render_ready'] = False
        return [_controls(state,'保存済みプレビューのアー写の利用条件・生成時の素材を確認できません。「再開」で画像を作り直してください。既存案件は変更していません。')]
    label = f"案件 #{state['project_id']}" if state['project_id'] else '新規案件（未保存）'
    text = f"{label}：{draft.title} {draft.subtitle}\n会場：{draft.venue_name}\n" + ('変更を保存しました。続けて修正を依頼できます。' if state.get('saved') else '下書きです。画像を確認して「保存」すると反映します。')
    if draft.settings.get('production_timetable_pending'):
        text += '\nタイムテーブルは未提供です。出演時刻は作成していません。'
    if state.get('warnings'):
        text += '\n' + '\n'.join(state['warnings'][:5])
    from bot import image_delivery
    from services import project_previews, production_update
    if not state.get('images'):
        return [_controls(state, text + '\n画像の確認が必要です。「再開」で作り直してください。')]
    revision = (state['token'], state['revision'], state['project_id'], state.get('baseline'))
    signature = project_previews.source_signature(draft.settings)
    names = {}
    for variant in state['images']:
        if variant == 'tt' and draft.settings.get('production_timetable_pending'):
            continue
        suffix = variant + '_' + state['token'] + '_' + str(state['revision'])
        names[variant] = ('chat_' + suffix, 'chat_preview_' + suffix)

    reviewed = project_previews.package_source(current)

    def current_version():
        if (state.get('current') is not current or not state.get('render_ready')
                or revision != (state['token'], state['revision'], state['project_id'], state.get('baseline'))
                or state.get('image_validator') != IMAGE_VALIDATOR
                or current['draft'] is not draft or project_previews.package_source(current) != reviewed
                or not project_previews.rendered_matches(state['images'], draft.settings,
                                                         draft.flyer_settings.get(project_previews.KEY))
                or not project_previews.sources_current(draft.settings, signature)):
            return False
        if state['project_id'] and state.get('baseline'):
            stamp = draft.flyer_settings.get(project_previews.KEY)
            if state.get('saved') and isinstance(stamp, dict) and stamp.get('project_id'):
                production_update.ensure_current(state['project_id'], state['baseline'], saved_preview=stamp)
            else:
                production_update.ensure_current(state['project_id'], state['baseline'])
        return project_previews.package_source(current) == reviewed

    try:
        images = image_delivery.stage(transport._transport(), state['images'], state['project_id'] or 0,
                                      names, current_version, automatic=bool(signature['evidence']),
                                      scope='chat:' + state['token'], settings=draft.settings,
                                      version=state.get('baseline') or str(state['revision']))
    except image_delivery.DeliveryHeld as exc:
        if str(exc) == image_delivery.UPLOAD:
            return [_controls(state, '画像を送信準備できませんでした。「確認」で再試行してください。')]
        state['render_ready'] = False
        return [_controls(state, f'{exc}「再開」で画像を作り直せます。')]
    return [_controls(state, text), *images]


def _expire_delivery(state):
    from bot.image_delivery import invalidate
    invalidate('chat:' + state['token'])


def _checked_status(state):
    """A blocked publication can be replaced once, never by relabelling old PNGs."""
    ready = state.get('render_ready')
    messages = _status(state)
    if not ready or state.get('render_ready') or not state.get('current'):
        return messages
    draft = state['current']['draft']
    from services import project_previews as pp
    from services.project_media import render_context
    signature = pp.source_signature(draft.settings)
    if not signature['evidence'] or not pp.rendered_matches(
            state.get('images'), draft.settings, draft.flyer_settings.get(pp.KEY)):
        return messages
    _expire_delivery(state)
    # Prove a photo was actually held. A revision conflict, corrupted stamp or
    # upload failure must not turn into an automatic edit or new paid search.
    with render_context(draft.settings) as approved:
        if not signature['evidence'].keys() - approved.keys():
            return messages
        fresh = deepcopy(state)
        fresh.update(saved=False, save_token='')
        _render(fresh)
    state.update(fresh)
    return _status(state)


def _remember(state):
    _expire_delivery(state)
    if state['current']:
        state['history'] = (state['history'] + [deepcopy(state['current'])])[-8:]
    state['redo'] = []
    state['saved'] = False
    state['save_token'] = ''
    state['render_ready'] = False


def _render(state):
    from services import production_service, asset_service
    current = state['current']
    state['render_ready'] = False
    if state.get('held_assets'):
        state['images'] = {}
        return
    draft = current['draft']
    for kind, key in (('background', 'bg_id'), ('logo', 'logo_id')):
        if current.get(kind) is None and draft.flyer_settings.get(key):
            current[kind] = asset_service.read_image_asset(draft.flyer_settings[key])
    with WORK:
        template=draft.settings.pop('_line_template',None)
        has_layout = bool(draft.flyer_settings.keys() - {'event_type', 'planned_artist_count'})
        package = production_service.render_package(
            draft, current['rows'], current.get('background'), current.get('logo'),
            template=template, preserve_layout=has_layout and template is None,
            anchors=current.get('anchors'), subtitle_added=current.get('subtitle_added', False),
            removed_subtitle=current.get('removed_subtitle'))
    state['current'] = {k: package[k] for k in ('draft', 'rows', 'background', 'logo')}
    state['current']['anchors']=package['metadata'].get('grid')
    state['images'] = package['images']
    state['render_ready'] = True
    state['image_validator'] = IMAGE_VALIDATOR
    state['warnings'] = _material_warnings(draft, package)


def _material_warnings(draft, package):
    from bot.image_delivery import photo_warnings
    return photo_warnings(draft, package) + [
        f"素材を確認してください：{f.get('name') or f.get('kind')}"
        for f in package.get('failures', []) if f.get('reason') != 'storage_hash_mismatch']


def _continue_research(state, retry):
    from services import artist_automation as auto
    if not auto.enabled() or state['pending'] or state['questions'] or state.get('inbox'):
        raise ValueError('調査を続けられません。現在の設定・確認事項をご確認ください。')
    if state.get('result'):
        note = auto.continue_review(state['result'], state.get('overview', ''), state.get('incoming_photos', {}),
                                    retry_failed=retry)
        if not note:
            raise ValueError('対象の出演者はいません。追加の検索は行っていません。')
        return
    current = state.get('current')
    if not current:
        raise ValueError('公演概要を読み取るか、保存済みの案件を選んでください。')
    draft = current['draft']
    pending = auto.retryable_names if retry else auto.remaining_names
    if not pending(draft.settings):
        raise ValueError('対象の出演者はいません。追加の検索は行っていません。')
    _remember(state)
    state['notice'] = auto.continue_draft(draft, retry_failed=retry)
    # Preserve consumed search budget even if the next composition fails.
    state.update(images={}, render_ready=False)


def _grid_only(event):
    import datetime as dt
    import math
    from models import ProjectDraft, TimetableRowDraft, TicketDraft, FreeTextDraft
    from models.event_format import KEY, new_part
    names = event['artists']
    if not names or len(names) > 100:
        raise ValueError('出演者を1〜100組で確認してください。')
    rows = [TimetableRowDraft(artist_name=name, duration=0, goods_duration=0, grid_no=i+1) for i, name in enumerate(names)]
    count = math.ceil(len(names)/4)
    counts = [len(names)//count + (1 if i >= count-len(names)%count else 0) for i in range(count)]
    project = ProjectDraft(title=event['event_name'], subtitle=event['subtitle'], event_date=dt.date.fromisoformat(event['event_date']),
        venue_name=event['venue'], venue_url=event['venue_url'], open_time=event['open_time'], start_time=event['start_time'],
        tickets=[TicketDraft.from_dict(t) for t in event['tickets']], ticket_notes=event['ticket_common_note'].splitlines(),
        free_texts=[FreeTextDraft(title=f['title'], content=f['body']) for f in event['free_texts']],
        settings={'production_timetable_pending': True, 'tt_font': 'keifont.ttf', 'grid_font': 'keifont.ttf', 'tt_columns': 2,
            KEY: dict(enabled=False, parts=[new_part(0), new_part(1)], free_viewing=event['free_viewing'], free_text=event['free_text'], free_notices=event['free_notices'])},
        grid_settings=dict(order=names, rows=count, row_counts_str=','.join(map(str, counts)), layout_mode='拡大縮小', alignment='中央揃え'))
    return project, rows


def _overview(state):
    if state['overview']:
        return state['overview']
    from dataclasses import asdict
    import json
    return json.dumps(asdict(state['current']['draft']), ensure_ascii=False, default=str)


def _analyze(state):
    from services.production_intake import analyze
    if not _overview(state):
        raise ValueError('先に公演概要を送ってください。')
    state['result'] = analyze(_overview(state), state['document'] or 'タイムテーブル未提供',
                               *transport._credentials(), overview_only=not bool(state['document']))
    state['questions'] = state['result'].get('questions', [])
    if not state.get('current'):
        from services import artist_automation
        artist_automation.review(state['result'], _overview(state), state.get('incoming_photos', {}))


def _build(state):
    from services import production_service, production_update, artist_service, template_service
    result = state['result']
    if not result or state['questions']:
        raise ValueError('読み取り結果と確認事項を先に確認してください。')
    from services import artist_automation
    # Keep the spelling on which identity, holds and photo evidence were based.
    aliases = {} if artist_automation.META in result['event'] else production_service.match_names(
        result['event']['artists'], [a.name for a in artist_service.list_artists()])
    if result['parts']:
        draft, rows = production_service.compile_plan(result['event'], result['parts'], aliases)
    else:
        draft, rows = _grid_only(result['event'])
    if state['current']:
        _remember(state)
        draft, rows = production_update.merge_plan(state['current']['draft'], state['current']['rows'], draft, rows)
        if result['parts']:draft.settings.pop('production_timetable_pending', None)
        else:draft.settings['production_timetable_pending']=True
        from services.production_edits import apply
        draft,rows,_=apply(draft,rows,[])
        old = state['current']
        draft.settings.setdefault('artist_photos',{}).update(state.get('incoming_photos',{}))
        state['current'] = dict(draft=draft, rows=rows, background=old.get('background'), logo=old.get('logo'),anchors=old.get('anchors'))
        _render(state)
    else:
        draft.settings.setdefault('artist_photos',{}).update(state.get('incoming_photos',{}))
        artist_automation.attach(result['event'], draft, _overview(state))
        template = artist_automation.template_for(result['event'], template_service.list_templates())
        from services import asset_service
        bg = asset_service.read_image_asset(template['bg_id']) if template and template.get('bg_id') else None
        logo = asset_service.read_image_asset(template['logo_id']) if template and template.get('logo_id') else production_service.read_default_logo()
        if bg is None:
            raise ValueError('標準背景がありません。背景入りの制作テンプレートをアプリで設定してください。')
        with WORK:
            package = production_service.render_package(draft, rows, bg, logo, template=template)
        if template:
            package['draft'].flyer_settings.update({k:template[k] for k in ('bg_id','logo_id') if k in template})
        state['current'] = {k: package[k] for k in ('draft','rows','background','logo')}
        state['current']['anchors']=package['metadata'].get('grid')
        state['images'] = package['images']
        state['render_ready'] = True
        state['image_validator'] = IMAGE_VALIDATOR
        state['warnings'] = _material_warnings(draft, package)
    state['result'] = None
    state['saved'] = False


def _attach(state, message, config, supplied=None):
    from services.production_materials import image_bytes
    if not state['pending']:
        raise ValueError('先に「○○のアー写を差し替え」「追加ロゴを送る」のように対象を指定してください。')
    pending = state['pending'][0]
    raw = supplied if supplied is not None else transport._download(message, config, 20*1024*1024)
    data = image_bytes(raw)
    _remember(state)
    current = state['current']
    if pending['kind'] in ('photo', 'partner_logo'):
        from database import upload_image_to_supabase
        filename = 'line_media/' + hashlib.sha256(data).hexdigest() + '.png'
        if not upload_image_to_supabase(io.BytesIO(data), filename):
            raise ValueError('画像をクラウドへ保管できません。再送してください。')
        if pending['kind'] == 'photo':
            current['draft'].settings.setdefault('artist_photos', {})[pending['artist']] = filename
        else:
            partners = current['draft'].settings.setdefault('partner_logos', [])
            if len(partners) >= 6:
                raise ValueError('追加ロゴは6点以内でお願いします。')
            partners.append(dict(name=pending.get('artist',''), filename=filename))
            current['draft'].flyer_settings.update(show_buzz_logo=True, buzz_logo_top_right=True)
    else:
        kind = pending['kind']
        current[kind] = data
        state['held_assets'] = [k for k in state.get('held_assets', []) if k != kind]
        current['draft'].flyer_settings['bg_id' if kind == 'background' else 'logo_id'] = 0
    state['pending'].pop(0)
    _render(state)


def _import_materials(state, files):
    from services import production_materials
    from database import upload_image_to_supabase
    from models.timetable import build_grid_order_from_rows
    current=state.get('current')
    names=build_grid_order_from_rows(current['rows']) if current else (state.get('result') or {}).get('event',{}).get('artists',[])
    _remember(state)
    for name,raw in files:
        if name.lower().endswith(('.pdf','.xlsx','.csv')):
            from services.production_intake import extract_document
            state['document']=extract_document(raw,name)
            continue
        data=production_materials.image_bytes(raw)
        filename='line_media/'+hashlib.sha256(data).hexdigest()+'.png'
        if not upload_image_to_supabase(io.BytesIO(data),filename):
            raise ValueError('素材画像の保管に失敗しました。再送してください。')
        artist=production_materials.artist_for_filename(name,names)
        if artist:
            target=current['draft'].settings.setdefault('artist_photos',{}) if current else state['incoming_photos']
            target[artist]=filename
        else:
            state['inbox'].append(dict(id=max([p['id'] for p in state['inbox']],default=0)+1,filename=name[:120],path=filename))
    if state['document']:
        _analyze(state)
    elif current:
        _render(state)


def _assign_photo(state, text):
    from models.timetable import build_grid_order_from_rows
    match=re.fullmatch(r'写真\s*(\d+)\s*(?:は|[：:])\s*(.+?)(?:です)?[。！!]?$',text)
    if not match:return False
    item=next((p for p in state.get('inbox',[]) if p['id']==int(match[1])),None)
    names=build_grid_order_from_rows(state['current']['rows']) if state.get('current') else (state.get('result') or {}).get('event',{}).get('artists',[])
    name=match[2].strip()
    if not item or name not in names:
        raise ValueError('写真番号と出演者一覧の正式名を確認してください。')
    _remember(state)
    target=state['current']['draft'].settings.setdefault('artist_photos',{}) if state.get('current') else state['incoming_photos']
    target[name]=item['path'];state['inbox'].remove(item)
    if state.get('current'):_render(state)
    return True


def _edit(state, text, user, config):
    from services import production_edits
    current = state['current']
    if _assign_photo(state,text):return
    if not current:
        state['overview'] = (state['overview'] + '\n' + text).strip()
        if re.search(r'\d{1,2}:\d{2}\s*[-〜～－]\s*\d{1,2}:\d{2}',text):
            state['document']=text
        if len(state['overview']) > 16000:
            raise ValueError('公演概要は16000文字以内で送ってください。')
        _analyze(state)
        return
    plan = production_edits.interpret(text, current['draft'], current['rows'], state['recent'], transport._credentials()[0],state.get('inbox',[]))
    if plan['questions']:
        state['questions'] = plan['questions']; state['clarify'] = text
        return
    if not plan['operations']:
        state['notice'] = plan['summary']
        return
    selected = {op.get('key') for op in plan['operations'] if isinstance(op, dict)
                and op.get('op') == 'asset' and op.get('key') in ('background', 'logo')}
    try:
        _apply_plan(state, current, text, user, config, plan, selected)
    except Exception:
        if selected:
            _hold_selection(state, selected)
        raise


def _hold_selection(state, selected):
    state.update(images={}, render_ready=False,
                 held_assets=sorted(set(state.get('held_assets', [])) | selected))


def _apply_plan(state, current, text, user, config, plan, selected):
    from services import production_edits, image_studio
    draft, rows, pending = production_edits.apply(current['draft'], current['rows'], plan['operations'])
    state['held_assets'] = [k for k in state.get('held_assets', []) if k not in selected]
    _remember(state)
    # apply() discards the stale preview. Retain only the fact needed to
    # measure the previous text flow when no live layout anchors survived.
    state['current'] = dict(draft=draft, rows=rows, background=current.get('background'),
                            logo=current.get('logo'), anchors=current.get('anchors'),
                            removed_subtitle=None if draft.subtitle else (
                                current['draft'].subtitle or current.get('removed_subtitle')),
                            subtitle_added=bool(draft.subtitle and
                                                (not current['draft'].subtitle or current.get('subtitle_added'))))
    state['pending'] = [p for p in pending if p['kind'] != 'generate_background' and 'attachment' not in p]
    for item in pending:
        if 'attachment' in item:
            attachment=next((p for p in state.get('inbox',[]) if p['id']==item['attachment']),None)
            if not attachment:raise ValueError('その写真番号は見つかりません。')
            draft.settings.setdefault('artist_photos',{})[item['artist']]=attachment['path']
            state['inbox'].remove(attachment)
    for item in pending:
        if item['kind'] == 'generate_background':
            if re.search(r'https://',text) and not re.search(r'生成|描いて',text):
                raise ValueError('背景画像のリンクとして受け取りました。「背景画像を使う」と対象を指定してください。背景生成は実行していません。')
            digest = hashlib.sha256(item['prompt'].encode()).hexdigest()
            if state['bg_cache'].get('hash') != digest:
                data = image_studio.generate_background(item['prompt'], '指示に合わせる', *transport._credentials())
                state['bg_cache'] = dict(hash=digest, data=data)
            state['current']['background'] = state['bg_cache']['data']
            state['held_assets'] = [k for k in state.get('held_assets', []) if k != 'background']
            draft.flyer_settings['bg_id'] = 0
            _checkpoint(user, config, state)
    # An explicit selection requests the current object, even if its ID
    # did not change. _render reloads it before enabling save or handoff.
    for kind, key in (('background','bg_id'), ('logo','logo_id')):
        asset_id = draft.flyer_settings.get(key)
        if asset_id and (kind in selected or asset_id != current['draft'].flyer_settings.get(key)):
            state['current'][kind] = None
    state['recent'] = (state['recent'] + [dict(request=text, summary=plan['summary'],
        before={k:getattr(current['draft'],k) for k in ('subtitle','venue_name','open_time','start_time')})])[-8:]
    state['notice'] = plan['summary']
    if not state['pending']:
        _render(state)


def _save(state, user, config):
    from services import project_previews
    from services import asset_service, line_production_save, production_update
    if not state['current'] or not state['images'] or not state.get('render_ready') or state['pending'] or state['questions'] or state.get('inbox'):
        raise ValueError('修正・画像の確認を終えてから保存してください。')
    if not _images_current(state):
        state['render_ready'] = False
        raise ValueError('アー写の利用条件・生成時の素材を確認できません。「再開」で画像を作り直してから保存してください。')
    current = state['current']
    for kind, key in (('background','bg_id'), ('logo','logo_id')):
        if current.get(kind) and not current['draft'].flyer_settings.get(key):
            asset = asset_service.upload_image_asset(current[kind], kind+'.png', kind, current['draft'].title+' '+kind)
            project_previews.assign_uploaded_artwork(current, kind, asset.id)
            _checkpoint(user, config, state)
    if not state['save_token']:
        state['save_token'] = uuid.uuid4().hex
    was_uncertain=state['uncertain']
    state['uncertain'] = True
    _checkpoint(user, config, state)
    current['draft'].id = state['project_id']
    try:
        pid = line_production_save.persist(current['draft'], current['rows'], state['images'], state['baseline'], state['save_token'])
    except (production_update.ProjectChanged, project_previews.OutputStorageError):
        state.update(uncertain=was_uncertain, render_ready=False, images={})
        raise
    latest = production_update.load_target(pid)
    state.update(project_id=pid, baseline=latest['revision'], uncertain=False, saved=True)
    state['current']['draft'] = latest['draft']
    state['current']['rows'] = latest['rows']
    if latest['draft'].settings.get('artist_research_v1'):
        from services import artist_automation
        saved = latest['draft']
        report = artist_automation.finish_draft(saved)
        if report:
            state['notice'] = report


def _run(user, config, state, action, payload):
    before = deepcopy(state)
    completed=False
    try:
        if action == 'select':
            from services.production_update import load_target
            baseline = load_target(int(payload))
            state.update(project_id=int(payload), baseline=baseline['revision'], current=dict(draft=baseline['draft'], rows=baseline['rows']),
                         images={}, history=[], redo=[], saved=True, held_assets=[], pending=[], result=None, questions=[], overview='', document='', save_token='', uncertain=False)
            _render(state)
        elif action == 'list':
            from services.event_service import list_recent_events
            targets,_ = list_recent_events(limit=10,page=0)
            state['notice'] = '編集する案件を「案件 #番号」で選んでください。\n'+'\n'.join(
                f'#{t.project_id} {t.event_date} {t.title}' for t in targets)
        elif action == 'resume' and state['current'] and (not state.get('render_ready') or not _images_current(state)) and not state['pending']:
            _render(state)
        elif action == 'edit':
            _edit(state, payload, user, config)
        elif action == 'file' and str(payload.get('fileName','')).lower().endswith('.zip'):
            from services.production_materials import files
            _import_materials(state,files(transport._download(payload,config,64*1024*1024),payload['fileName']))
        elif action == 'file':
            from services.production_intake import extract_document
            state['document'] = extract_document(transport._download(payload, config, 10*1024*1024), payload['fileName'])
            _analyze(state)
        elif action == 'text_table':
            state['document']=payload
            _analyze(state)
        elif action == 'image':
            _attach(state, payload, config)
        elif action == 'research':
            _continue_research(state, payload)
            if not state.get('result'):
                _checkpoint(user, config, state)
                before = deepcopy(state)
                _render(state)
        elif action == 'build':
            _build(state)
            if not state['project_id'] and re.search(r'背景|クリスマス|グリッド|並び|下から|ロゴ', state['overview']):
                _edit(state, '公演情報は読込済みです。次の依頼のうち背景・配置の希望だけ反映してください。\n'+state['overview'], user, config)
        elif action in ('undo', 'redo'):
            source, destination = ('history','redo') if action == 'undo' else ('redo','history')
            if not state[source]:
                raise ValueError('戻せる版がありません。')
            state[destination] = (state[destination] + [deepcopy(state['current'])])[-8:]
            state['current'] = state[source].pop()
            state.update(saved=False, save_token='', pending=[], result=None, questions=[])
            _render(state)
        elif action == 'save':
            _save(state, user, config)
        if action=='edit':
            urls=re.findall(r'https://[^\s<>]+',payload)
            for url in urls[:3]:
                from services.production_materials import download, _allowed
                url=url.rstrip(')）]。、')
                if _allowed(url):
                    materials=download(url)
                    if len(materials)==1 and state['pending']:
                        _attach(state,{},config,supplied=materials[0][1])
                    else:
                        _import_materials(state,materials)
        state.update(busy=False, interrupted=False)
        _checkpoint(user, config, state)
        completed=True
        first = state.get('current')
        messages = _checked_status(state)
        if state.get('current') is not first or (state.get('images') and not state.get('render_ready')):
            _checkpoint(user, config, state)
        notice = state.pop('notice', '')
        if notice:
            messages.insert(0, _text(notice))
        transport._push(user, messages, config)
    except Exception as exc:
        held = state.get('held_assets') if action == 'edit' and not completed else None
        if completed or state.get('uncertain') or (action=='save' and state.get('saved')):
            state.update(busy=False, interrupted=False)
        else:
            cache = state.get('bg_cache', {})
            state.clear(); state.update(before); state.update(busy=False, interrupted=False, bg_cache=cache)
        if held:
            # The rollback restores editable data, never availability of an
            # asset whose selection failed. Persist the hold across resume.
            _hold_selection(state, set(held))
        if action == 'save' and not state.get('uncertain') and not completed:
            state.update(images={}, render_ready=False)
        try:
            _checkpoint(user, config, state)
        except store.StoreUnavailable:
            pass
        error = str(exc) if isinstance(exc, ValueError) else '処理を完了できませんでした。「確認」で状態を確認してください。'
        if held:
            error = '選択した素材で画像を作成できませんでした。背景・ロゴを確認し、もう一度指定してください。'
        transport._push(user, [_text(error)], config)
    finally:
        with LOCK:
            ACTIVE.discard(user)
            try:
                queue=_queue(user,config)
                while queue and user not in ACTIVE:
                    event=queue[0]
                    # Admission checkpoints the event ID before removing it from
                    # the independent queue. A crash cannot silently lose a job.
                    handle(event,config,queued=True)
                    if not queue or queue[0] is not event:break
                    queue.pop(0)
                    try:_save_queue(user,config)
                    except store.StoreUnavailable:
                        queue.insert(0,event)
                        break
            except store.StoreUnavailable:
                pass  # Queue remains durable and is revisited on the next request.


def handle(event, config, queued=False):
    source = event.get('source') or {}
    user = source.get('userId')
    if not enabled() or source.get('type') != 'user' or user not in config.owner_user_ids:
        return False
    message = event.get('message') or {}
    text = str(message.get('text', '')).strip()
    data = str((event.get('postback') or {}).get('data', ''))
    if event.get('type') == 'postback' and not data.startswith('pc|'):
        return False
    selected = re.fullmatch(r'(?:案件|プロジェクト)\s*[#＃]?\s*(\d{1,9})', text)
    trigger = text in STARTS or text in ('案件一覧','プロジェクト一覧') or bool(selected) or bool(re.search(r'(?:新規|新たに).*フライヤー|(?:フライヤー|告知画像)(?:を)?(?:作成|制作|修正)|フライヤー.*新規作成', text))
    with LOCK:
        reply = lambda messages: (transport._push(user, messages, config) if queued else transport._transport().reply_messages(event.get('replyToken',''), messages, config.channel_access_token))
        try:
            state = STATES.get(user)
            if state is None:
                state = store.load(store.owner_key(user, config.channel_secret), config.channel_secret)
                if state and state.get('busy'):
                    state.update(interrupted=True)
            if not state and not trigger and not data.startswith('pc|'):
                return False
            if not state and data.startswith('pc|'):
                reply([_text('下書きの期限が切れています。「案件 #番号」で保存済み案件を選ぶか、「フライヤー作成」で始めてください。')])
                return True
            if not state:
                _clear_queue(user,config)
                state = _new()
            if state.get('closed') and not trigger:
                return False
            if trigger and state.get('closed'):
                _clear_queue(user,config)
                state = _new()
            STATES[user] = state
            event_id = event.get('webhookEventId') or message.get('id') or event.get('replyToken')
            if event_id and event_id in state['seen']:
                return True
            if user in ACTIVE:
                if text in ('確認', 'プレビュー') or data:
                    reply([_text('処理中です。完了後にこのトークへ画像を送ります。')]); return True
                queue=_queue(user,config)
                if any((e.get('webhookEventId') or e.get('message',{}).get('id') or e.get('replyToken'))==event_id for e in queue):
                    return True
                if len(queue) >= 40:
                    reply([_text('40件を処理待ちです。このメッセージは未受付です。完了後に再送してください。')]); return True
                queue.append(deepcopy(event))
                try:
                    _save_queue(user,config)
                except store.StoreUnavailable:
                    queue.pop()
                    raise
                reply([_text('受け付けました。現在の処理に続けて順番に反映します。')]); return True
            previous = deepcopy(state)
            if event_id:
                state['seen'] = (state['seen'] + [event_id])[-128:]
            action = None; payload = None
            if data:
                match = re.fullmatch(r'pc\|([a-f0-9]{16})\|(\d+)\|(status|save|undo|redo|end)', data)
                if not match or match[1] != state['token'] or int(match[2]) != state['revision']:
                    reply([_text('古い確認ボタンです。「確認」で現在の内容を表示してください。')]); return True
                text = dict(status='確認', save='保存', undo='前の版に戻す', redo='やり直す', end='終了')[match[3]]
            if text == '再開':
                state.update(busy=False, interrupted=False)
                action = 'resume'
            elif state.get('interrupted'):
                reply(_status(state)); return True
            elif state.get('uncertain') and text != '保存':
                reply([_text('保存結果の確認待ちです。「保存」で同じ保存要求を確認してください。重複して新規作成しません。')]); return True
            elif text in ('終了', '中止'):
                _clear_queue(user,config)
                _expire_delivery(state)
                state = _new(); state['closed'] = True; STATES[user] = state
                _checkpoint(user, config, state)
                reply([_text('会話制作を終了しました。保存済みの案件は残っています。再開は「案件 #番号」、新規は「フライヤー作成」と送信してください。')]); return True
            elif selected:
                if state.get('current') and not state.get('saved'):
                    reply([_text('未保存の修正があります。「保存」または「終了」の後に案件を切り替えてください。')]); return True
                action, payload = 'select', selected[1]
            elif text in ('案件一覧','プロジェクト一覧','フライヤー修正'):
                action = 'list'
            elif trigger:
                if state.get('current'):
                    reply([_text('現在の案件を編集中です。新規は「終了」の後に「フライヤー作成」と送信してください。')]); return True
                if '■' in text or len(text)>150:
                    action,payload='edit',text
                else:
                    _checkpoint(user, config, state); reply(_status(state)); return True
            elif text in ('確認', 'プレビュー'):
                action = 'status'
            elif text in ('前の版に戻す', '元に戻す', 'ひとつ戻す'):
                action = 'undo'
            elif text == 'やり直す':
                action = 'redo'
            elif text in ('保存', 'これでOK', 'これで大丈夫です'):
                action = 'save'
            elif text in ('調査続行', '調査再試行'):
                action, payload = 'research', text == '調査再試行'
            elif text in ('この内容で作成', 'この内容で更新'):
                action = 'build'
            elif text == '画像待ちを解除':
                state['pending'] = []; action = 'status'
            elif text == '未割当写真を使わず進める':
                state['inbox'] = []; action = 'status'
            elif re.match(r'^(タイムテーブル|タイテ)[：:]',text):
                action,payload='text_table',re.split(r'[：:]',text,maxsplit=1)[1].strip()
            elif message.get('type') == 'image' or (message.get('type') == 'file' and str(message.get('fileName','')).lower().endswith(('.png','.jpg','.jpeg','.webp'))):
                action, payload = 'image', message
            elif message.get('type') == 'file':
                action, payload = 'file', message
            elif text:
                if len(text) > 16000:
                    reply([_text('一度の指示は16000文字以内でお願いします。')]); return True
                if state['questions']:
                    state['questions'] = []
                    if state.get('clarify'):
                        text = state.pop('clarify') + '\n確認への回答：' + text
                    else:
                        state['overview'] += '\n補足：' + text
                        text = ''
                action, payload = 'edit', text
            else:
                reply([_text('テキスト・画像・PDF・Excel(.xlsx)・CSVを送信してください。')]); return True
            if action not in ('status', 'save'):
                _expire_delivery(state)
            state['revision'] += 1; state['busy'] = True
            try:
                _checkpoint(user, config, state)
            except Exception:
                STATES[user] = previous
                raise
            ACTIVE.add(user)
            reply([_text('受け付けました。完了後にこのトークへ送ります。')])
            transport._spawn(lambda: _run(user, config, state, action, payload))
            return True
        except store.StoreUnavailable as exc:
            reply([_text(str(exc))]); return True
