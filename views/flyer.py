import streamlit as st
import io
import json
import zipfile
import os
import logging

# ★画像座標取得用コンポーネント
try:
    from streamlit_image_coordinates import streamlit_image_coordinates
    HAS_CLICK_COORD = True
except ImportError:
    HAS_CLICK_COORD = False

from database import get_image_url
from utils.text_generator import build_event_summary_text
from utils.flyer_helpers import format_event_date, format_time_str
from utils.flyer_generator import create_flyer_image_shadow
from models.flyer_keys import FLYER_KEY_REGISTRY
from services import project_previews, project_service, session_manager, timetable_service, font_service, asset_service, template_service
from services.image_quality import validate_output

# ==========================================
# 設定データの収集関数
# ==========================================
def gather_flyer_settings_from_session():
    """現在のセッションステートから保存すべき設定データを辞書で返す。

    Phase 2B-1c-①: None 値は save_data に含めない(null 焼き付き防止)。
    Phase 2B-1c-②b-1: キー列を FLYER_KEY_REGISTRY 駆動に統一(P5 解消)。
    レジストリで persist=True のエントリのみを順に拾うため、出力 JSON の
    キー順は旧 base_keys 列 + target_keys × style_params の二重ループ順と
    完全に一致する(scratch/repro_flyer.py で挙動不変を assert 済み)。
    """
    save_data = {}
    for entry in FLYER_KEY_REGISTRY:
        if not entry.persist:
            continue
        v = st.session_state.get(f"flyer_{entry.short_key}")
        if v is not None:
            save_data[entry.short_key] = v
    return save_data

def _sync_linked_scale_h(prefix: str):
    """🔗 リンク ON のとき 横幅 → 高さ を1回だけ追随させる on_change コールバック。

    症状2(a) の修正。以前はレンダー本体で無条件に
    `st.session_state.flyer_<prefix>_scale_h = new_w` を実行していたため、
    link が persist=False・既定 True であることと相まって
    「プロジェクトを開いて何か保存するだけで scale_h が scale_w に潰れる」
    進行性のデータ破壊が起きていた(健全な scale_h≠scale_w も巻き込む)。

    on_change はユーザーがウィジェットを操作したときだけ発火するので、
    レンダー起因の上書きが原理的に発生しない。横幅スライダーと 🔗 チェック
    ボックスの両方に付け、後者は「ON にした瞬間の1回だけ追随」を担う。

    罠18: widget key への代入はコールバック内でのみ行う(コールバックは
    スクリプト再実行の前に走るため、ウィジェットは新しい値を読み直す)。
    """
    if st.session_state.get(f"flyer_{prefix}_link"):
        st.session_state[f"flyer_{prefix}_scale_h"] = st.session_state[
            f"flyer_{prefix}_scale_w"
        ]


def _select_asset(key_name, asset_id):
    st.session_state[key_name] = asset_id


def _upload_asset(asset_type, key_name, upload_key, name_key, revision_key):
    upload = st.session_state.get(upload_key)
    if upload is None:
        st.error("アップロードする画像を選択してください。")
        return
    try:
        asset = asset_service.upload_image_asset(upload.getvalue(), upload.name, asset_type,
                                                 st.session_state.get(name_key, ""))
    except ValueError as exc:
        st.error(str(exc))
        return
    st.session_state[key_name] = asset.id
    # Rotate uploader/form keys only after success; reruns never upload automatically.
    st.session_state[revision_key] = st.session_state.get(revision_key, 0) + 1
    st.toast(f"「{asset.name}」をアセットに保存して選択しました。", icon="✅")


def render_asset_upload(label, asset_type, key_name):
    pid = session_manager.get_active_project_id()
    revision_key = f"asset_upload_revision_{pid}_{asset_type}"
    revision = st.session_state.get(revision_key, 0)
    prefix = f"asset_upload_{pid}_{asset_type}_{revision}"
    with st.expander(f"➕ {label}をアップロード"):
        st.caption("PNG・JPEG・WebP／20MB以下。保存するとアセット管理にも追加され、別のイベントでも使えます。ロゴは透過PNGも使えます。")
        with st.form(prefix + "_form"):
            st.file_uploader(label, type=["png", "jpg", "jpeg", "webp"], key=prefix + "_file")
            st.text_input("素材名（空欄ならファイル名）", key=prefix + "_name")
            st.form_submit_button(f"{label}をアセットに保存して選択", on_click=_upload_asset,
                args=(asset_type, key_name, prefix + "_file", prefix + "_name", revision_key))
        st.caption("アセットはこのボタンで保存します。イベントへの選択と画像更新は、上の「プロジェクトを保存する」で確定します。")


def render_visual_selector(label, options, key_name, current_value, allow_none=False):
    st.markdown(f"**{label}**")
    selected = next((opt for opt in options if opt.id == current_value), None)
    st.caption(f"選択中：{selected.name if selected else 'なし'}　｜　横にスクロールして選択")
    strip_key = f"asset_strip_{key_name}"
    # Scope styles to this native Streamlit strip; all selection buttons stay keyboard accessible.
    st.html(f"""<style>
    .st-key-{strip_key} {{ flex-wrap: nowrap !important; overflow-x: auto; padding: 4px 0 12px; gap: 12px; }}
    .st-key-{strip_key} > div {{ flex: 0 0 168px !important; min-width: 168px; max-width: 168px; }}
    .st-key-{strip_key} img {{ height: 116px; width: 100%; object-fit: contain; }}
    .st-key-{strip_key} [data-testid="stImage"] {{ min-height: 116px; }}
    .st-key-{strip_key} {{ scrollbar-width: thin; }}
    </style>""")
    if not options and not allow_none:
        st.info("選択肢がありません。下のアップロードから追加できます。")
        return
    with st.container(horizontal=True, key=strip_key):
        if allow_none:
            with st.container(width=168, border=True):
                st.markdown("🚫 ロゴなし")
                st.button(f"{label}なし", key=f"btn_none_{key_name}",
                          type="primary" if not current_value else "secondary",
                          on_click=_select_asset, args=(key_name, 0), width="stretch")
        for opt in options:
            with st.container(width=168, border=True):
                image_url = get_image_url(opt.image_filename) if opt.image_filename else None
                if image_url:
                    st.image(image_url, width="stretch")
                else:
                    st.caption("画像なし")
                st.caption(opt.name)
                is_selected = opt.id == current_value
                st.button("✅ 選択中" if is_selected else "選択", key=f"btn_{key_name}_{opt.id}",
                          disabled=is_selected, type="primary" if is_selected else "secondary",
                          on_click=_select_asset, args=(key_name, opt.id), width="stretch")

# =========================================================
# 保存ハンドラから呼ばれる公開関数(統合保存ボタン用)
# =========================================================
def _flyer_preview_signature():
    """フライヤープレビューの一致判定に使う署名。

    フライヤーは自分の設定に加えて grid 画像 / TT 画像を素材にするため、
    それぞれの生成パラメータも署名に含める。どれかが変われば
    「変更を保存するとプレビューが更新されます」を出し、DL も止める。
    """
    from models.event_format import options as event_options
    draft = session_manager.get_draft_project()
    return {
        "media": project_previews.source_signature(draft.settings) if draft else None,
        "event_format": event_options(draft.settings) if draft else {},
        "flyer": gather_flyer_settings_from_session(),
        "bg": st.session_state.get("flyer_bg_id"),
        "logo": st.session_state.get("flyer_logo_id"),
        "grid": st.session_state.get("grid_last_generated_params"),
        "tt": st.session_state.get("tt_last_generated_params"),
    }


def flyer_preview_is_stale():
    """いま表示しているフライヤーが現在の設定とズレているか。"""
    last = st.session_state.get("flyer_last_generated_params")
    if not last:
        return True
    return last != _flyer_preview_signature()


def _inputs_match(media):
    # Imported production packages can have finished images only. Any source
    # actually available for recomposition or the ZIP must match this render.
    return all(st.session_state.get(f'{k}_preview_sources') == media
               for k in ('grid', 'tt') if st.session_state.get(f'last_generated_{k}_image') is not None)


def _flyer_sources_current():
    draft = session_manager.get_draft_project()
    last = st.session_state.get("flyer_last_generated_params") or {}
    return bool(draft and isinstance(last, dict) and _inputs_match(last.get("media"))
                and project_previews.sources_current(draft.settings, last.get("media")))


def _clear_flyer_results():
    for key in ("flyer_last_generated_params", "flyer_result_grid", "flyer_result_tt"):
        st.session_state.pop(key, None)


def regenerate_flyer_preview(project_id):
    """保存後の状態からフライヤーセット 2 枚を作り直す。成功で True。

    フライヤーは grid 画像と TT 画像を素材にするため、呼び出し側
    (workspace の保存ハンドラ)が先に両者を再生成しておくこと。
    素材が古いまま合成すると「DL した画像と DB の設定が食い違う」
    という症状1 の再発になる。
    """
    _clear_flyer_results()
    proj = project_service.get_project_flyer_view(project_id)
    draft = session_manager.get_draft_project()
    if proj is None or draft is None or draft.id != project_id:
        st.error("プロジェクトの取得に失敗しました")
        return False
    try:
        if not _inputs_match(project_previews.source_signature(draft.settings)):
            raise ValueError('アー写が変更されています。グリッドとタイムテーブルを再生成してください。')
        for variant in ('grid', 'tt'):
            source = st.session_state.get(f'last_generated_{variant}_image')
            stamp = st.session_state.get(f'{variant}_preview_sources')
            if source is None or stamp != project_previews.source_signature(draft.settings):
                raise ValueError('グリッドとタイムテーブルを再生成してください。')
            validate_output(source)
        source_before, _ = project_previews.delivery_source(project_id)
        _generate_preview(proj)
        images = {k: st.session_state.get(f'flyer_result_{k}') for k in ('grid', 'tt')}
        preview = project_previews.save(project_id, images, settings=draft.settings, expected_source=source_before)
        if not preview:
            raise ValueError('保存先のプロジェクトが見つかりません。')
    except Exception as e:
        logging.getLogger(__name__).exception('Flyer publication failed for project %s', project_id)
        _clear_flyer_results()
        st.error(str(e) if isinstance(e, ValueError) else "フライヤーの生成・保存に失敗しました。再度保存してください。")
        return False
    # 素材(grid / TT)の生成パラメータも含めた署名を残す。以後これと
    # 現在の設定を比べて「保存済みの画像かどうか」を判定する。
    st.session_state.flyer_last_generated_params = _flyer_preview_signature()
    draft.flyer_settings[project_previews.KEY] = preview
    session_manager.mark_saved()
    project_service.list_project_cards.clear()
    return True


# ==========================================
# メイン画面描画
# ==========================================
def render_flyer_editor(project_id):
    proj = project_service.get_project_flyer_view(project_id)
    
    logos = asset_service.list_assets_by_type("logo")
    bgs = asset_service.list_assets_by_type("background")
    
    font_list_data = font_service.list_sorted_fonts()
    font_options = [f["filename"] for f in font_list_data]
    font_map = {f["filename"]: f["name"] for f in font_list_data}
    if not font_options: font_options = ["keifont.ttf"]

    if not proj:
        st.error("プロジェクトエラー: 指定されたプロジェクトが見つかりません。")
        return

    # データ読み込み
    tickets = []
    if getattr(proj, "tickets_json", None):
        try: tickets = json.loads(proj.tickets_json)
        except Exception: pass
    
    notes = []
    if getattr(proj, "ticket_notes_json", None):
        try: notes = json.loads(proj.ticket_notes_json)
        except Exception: pass
    
    free_texts = []
    if getattr(proj, "free_text_json", None):
        try: free_texts = json.loads(proj.free_text_json)
        except Exception: pass

    st.subheader("📑 フライヤー生成 (Custom V6 - Click & Move)")

    # 設定読み込み
    saved_config = {}
    if getattr(proj, "flyer_json", None):
        try: saved_config = json.loads(proj.flyer_json)
        except Exception: pass

    # Session State 初期化
    # Phase 2B-1c-②a (P1): None も「未初期化」として扱う。
    # 過去に flyer_json に焼き付いた null が saved_config 経由で
    # session_state に None として刺さると、widget が min_value に正規化して
    # 書き戻し、次の保存で min が DB に焼き付く退化ループの起点になっていた。
    # dict.get(k, default) は value=None でも default を返さないため、
    # cfg_val が None のときは明示的に val(ハードコード default)へフォールバックする。
    def init_s(key, val):
        if key not in st.session_state or st.session_state[key] is None:
            short_key = key.replace("flyer_", "")
            cfg_val = saved_config.get(short_key)
            st.session_state[key] = val if cfg_val is None else cfg_val

    # Phase 2B-1c-②b-1: init_s 列を FLYER_KEY_REGISTRY 駆動に統一(P5)。
    # fallback_font だけは SystemFontConfig 由来の動的 default を持つため、
    # レジストリ駆動ループより先に明示的に init_s する(順序保護)。
    # レジストリ側エントリの default は静的 "keifont.ttf" だが、ここで先に
    # 動的値で初期化済みなのでループの init_s は no-op となり挙動不変。
    def_sys = font_service.get_default_font_name()
    init_s("flyer_fallback_font", def_sys)

    for entry in FLYER_KEY_REGISTRY:
        init_s(f"flyer_{entry.short_key}", entry.default)

    from views import production_templates
    production_templates.render()

    from views.event_format import config as event_config
    multipart = bool(event_config().get("enabled"))
    free_viewing = bool(event_config().get("free_viewing"))

    # 移動対象の定義
    move_targets = {
        "subtitle": "サブタイトル",
        "date": "日付",
        "venue": "会場",
        "time": "時間 (OPEN/START)",
        "ticket_name": "チケット情報",
        "ticket_note": "備考"
    }

    if multipart:
        move_targets.pop("time", None)
    if free_viewing:
        move_targets.update(free_viewing="観覧無料", free_note="観覧無料の補足", free_notice="注意書き")
    if st.session_state.get("flyer_click_target") not in move_targets:
        st.session_state["flyer_click_target"] = "subtitle"

    has_images = any(st.session_state.get(f"flyer_result_{k}") is not None for k in ("grid", "tt"))
    # One fresh check covers this rerun's previews, individual downloads and ZIP.
    display_images = has_images and _flyer_sources_current()

    # ==========================================
    # クリック判定ロジック
    # ==========================================
    def process_click_if_exists(coord_key):
        coords = st.session_state.get(coord_key)
        last_click_key = f"last_{coord_key}"
        
        if coords and coords != st.session_state.get(last_click_key):
            st.session_state[last_click_key] = coords 
            
            target = st.session_state.get("flyer_click_target")
            meta = st.session_state.get("flyer_layout_meta_tt" if coord_key == "coord_tt" else "flyer_layout_meta", {})
            
            if not target or not meta: return

            display_width = st.session_state.flyer_preview_width
            original_width = 1080
            scale_ratio = original_width / display_width
            
            click_x = coords['x'] * scale_ratio
            click_y = coords['y'] * scale_ratio
            
            lookup_key = target

            base_info = meta.get(lookup_key)
            if base_info:
                base_x = base_info.get("base_x", 540)
                base_y = base_info.get("base_y", 675)
                
                new_pos_x = int(click_x - base_x)
                new_pos_y = int(base_y - click_y)
                
                st.session_state[f"flyer_{target}_pos_x"] = new_pos_x
                st.session_state[f"flyer_{target}_pos_y"] = new_pos_y
                
                st.toast(f"{move_targets.get(target, target)} を移動しました (X={new_pos_x}, Y={new_pos_y})")

                # Phase 2B-1c-①: 座標クリックによる即時 DB commit を廃止。
                # 編集は session_state に留め、DB 反映は保存ボタン押下時のみ。
                if display_images:
                    _generate_preview(proj)

    if HAS_CLICK_COORD:
        process_click_if_exists("coord_grid")
        process_click_if_exists("coord_tt")

    # A click can replace the session images without saving them.
    if display_images:
        try:
            for variant in ('grid', 'tt'):
                validate_output(st.session_state.get(f'flyer_result_{variant}'))
        except (ValueError, OSError, TypeError):
            display_images = False

    # ==========================================
    # スタイル編集用UI関数
    # ==========================================
    def render_style_editor(label, prefix):
        # Phase 2B-1c-②b-1: 各 style キーの init_s は render_flyer_editor 冒頭の
        # FLYER_KEY_REGISTRY 駆動ループで全プレフィックス分まとめて済んでいる。
        # ここでは widget 描画のみ行う(挙動不変)。
        with st.expander(f"📝 {label} スタイル", expanded=False):
            c1, c2 = st.columns([2, 1])
            with c1:
                st.selectbox("フォント", font_options, key=f"flyer_{prefix}_font", format_func=lambda x: font_map.get(x, x))
            with c2:
                st.color_picker("文字色", key=f"flyer_{prefix}_color")
            
            st.slider("ベースサイズ", 10, 200, step=5, key=f"flyer_{prefix}_size")
            
            cp1, cp2 = st.columns(2)
            with cp1: st.number_input("X (右+ / 左-)", step=5, key=f"flyer_{prefix}_pos_x")
            with cp2: st.number_input("Y (上+ / 下-)", step=5, key=f"flyer_{prefix}_pos_y")

            st.markdown("---")
            sc1, sc2 = st.columns([1, 2])
            with sc1:
                st.checkbox("影をつける", key=f"flyer_{prefix}_shadow_on")
                if st.session_state[f"flyer_{prefix}_shadow_on"]:
                    st.color_picker("影の色", key=f"flyer_{prefix}_shadow_color")
            with sc2:
                if st.session_state[f"flyer_{prefix}_shadow_on"]:
                    st.slider("不透明度 (濃さ)", 0, 255, step=5, key=f"flyer_{prefix}_shadow_opacity")
                    st.slider("太さ (拡張)", 0, 10, step=1, key=f"flyer_{prefix}_shadow_spread")
                    st.slider("ぼかし", 0, 20, step=1, key=f"flyer_{prefix}_shadow_blur")
                    
                    c1, c2 = st.columns(2)
                    with c1: st.number_input("影X", step=1, key=f"flyer_{prefix}_shadow_off_x")
                    with c2: st.number_input("影Y", step=1, key=f"flyer_{prefix}_shadow_off_y")
            
            if prefix == "time":
                st.markdown("---")
                align_map = {"right":"右揃え", "center":"中央揃え", "left":"左揃え", "triangle":"▶揃え"}
                c_al1, c_al2 = st.columns(2)
                with c_al1:
                    # Phase 3 fix-time-alignment (案A): widget key を真の SSOT "flyer_time_alignment"
                    # に一本化。旧コードは key="flyer_time_alignment_sel" + index= + 外部書き込みの
                    # 3 重設定で、罠10 (widget 所有 key への外部書き込み競合) の警告を出していた。
                    # 加えて sync_session_to_draft が flyer_* を総ざらいする関係で、
                    # "time_alignment_sel" が DB の flyer_json にゴミとして焼き付いていた (罠15)。
                    # 案A 適用後は session_state.flyer_time_alignment_sel が二度と作られない。
                    # 既存 DB ゴミ 4 件は widget が読まないため無害のまま放置 (除去 UPDATE しない)。
                    _opts = list(align_map.keys())
                    # 選択肢外の値 (旧汚染データ等) が draft に入っていた場合の堅牢化フォールバック。
                    # registry default は "center" (models/flyer_keys.py:88)。
                    if st.session_state.get("flyer_time_alignment") not in _opts:
                        st.session_state["flyer_time_alignment"] = "center" if "center" in _opts else _opts[0]
                    st.selectbox("配置モード", _opts,
                                 format_func=lambda x: align_map[x],
                                 key="flyer_time_alignment")
                with c_al2:
                    st.checkbox("三角形(▶)を表示", key="flyer_time_tri_visible")
                
                if st.session_state.flyer_time_tri_visible:
                    st.slider("三角形サイズ", 0.1, 2.0, step=0.1, key="flyer_time_tri_scale")
                st.slider("OPEN/STARTの行間", -100, 100, step=1, key="flyer_time_line_gap")

    # --- レイアウト構築 ---
    c_conf, c_prev = st.columns([1, 1.2])

    with c_conf:
        # テンプレート管理
        with st.expander("📂 テンプレート管理 (読込/保存)", expanded=False):
            templates = template_service.list_templates()  # created_at 降順(repo が ORDER BY DESC)
            t_options = ["(選択してください)"] + [t.name for t in templates]
            
            sel_template = st.selectbox("保存済みテンプレート", t_options)
            
            if sel_template != "(選択してください)":
                c_t1, c_t2 = st.columns(2)
                with c_t1:
                    if st.button("読込", width='stretch'):
                        target_t = next((t for t in templates if t.name == sel_template), None)
                        if target_t and target_t.data_json:
                            try:
                                # Phase 2B-3 (案Q): テンプレ「読込」を明示保存型に統一。
                                # 旧: loaded_data を session_state に展開し、同時に proj.flyer_json
                                # も直接書き込んで db.commit していた。DB 反映は保存ボタン押下時
                                # のみ、という設計原則 (2B-2a で保存ボタンを統一済み) に外れていた。
                                # 新: session_state への展開のみ行う。draft.flyer_settings にも
                                # 同期して has_unsaved_changes() を発火させる。DB 反映はユーザが
                                # フライヤー保存ボタン等を押した瞬間 (save_active_project 経由)。
                                loaded_data = json.loads(target_t.data_json)
                                if '_production' in loaded_data:
                                    from views.production_templates import _apply_data
                                    _apply_data(loaded_data)
                                allowed={e.short_key for e in FLYER_KEY_REGISTRY if e.persist}
                                for k, v in loaded_data.items():
                                    if k not in allowed:continue
                                    # 汚染テンプレ防御 (②a P2 と同じ): null は session_state に
                                    # 入れない。後段 init_s の P1 フォールバックに任せる。
                                    if v is None:
                                        continue
                                    st.session_state[f"flyer_{k}"] = v
                                # draft にも反映して「未保存変更」警告を発火させる
                                session_manager.sync_session_to_draft()
                                st.toast(f"テンプレート「{sel_template}」を適用しました！", icon="✨")
                                st.rerun()
                            except Exception as e: st.error(f"読込エラー: {e}")
                with c_t2:
                    if st.button("変更を保存 (上書き)", width='stretch'):
                        save_data = gather_flyer_settings_from_session()
                        previous=json.loads(next(t.data_json for t in templates if t.name==sel_template))
                        if '_production' in previous:
                            from views.production_templates import _capture
                            save_data=_capture()
                            save_data['_production']['default']=previous['_production'].get('default',False)
                        if template_service.update_template_data(sel_template, json.dumps(save_data)):
                            st.toast(f"テンプレート「{sel_template}」を更新しました！", icon="💾")
                        else:
                            st.error("テンプレートの更新に失敗しました")

            st.divider()
            c_save1, c_save2 = st.columns([3, 1])
            with c_save1: new_t_name = st.text_input("新規テンプレート名", placeholder="例: 赤系ロック風")
            with c_save2:
                if st.button("新規保存", width='stretch'):
                    if not new_t_name: st.error("名前を入力してください")
                    else:
                        save_data = gather_flyer_settings_from_session()
                        if template_service.create_template(new_t_name, json.dumps(save_data)):
                            st.toast(f"テンプレート「{new_t_name}」を保存しました！", icon="💾")
                            st.rerun()
                        else:
                            st.error("同名のテンプレートが存在します")

        from views import image_studio
        image_studio.render()

        with st.expander("🖼️ 基本設定", expanded=True):
            render_visual_selector("背景画像", bgs, "flyer_bg_id", st.session_state.flyer_bg_id)
            render_asset_upload("背景画像", "background", "flyer_bg_id")
            st.divider()
            
            # ★追加: BUZZチケロゴ表示チェックボックス
            st.checkbox("🎫 「BUZZチケ」のロゴを表示する", key="flyer_show_buzz_logo")
            st.checkbox("BUZZチケを右上に横長で表示する", key="flyer_buzz_logo_top_right",
                        disabled=not st.session_state.flyer_show_buzz_logo,
                        help="OFFの場合は従来の右下・正方形の表示です。")
            st.markdown("---")
            
            render_visual_selector("ロゴ画像", logos, "flyer_logo_id", st.session_state.flyer_logo_id, allow_none=True)
            render_asset_upload("ロゴ画像", "logo", "flyer_logo_id")
            from views import logo_palette
            logo_palette.render()
            if st.session_state.flyer_logo_id:
                with st.expander("ロゴのサイズ・位置・影を調整"):
                    c_l1, c_l2, c_l3 = st.columns(3)
                    with c_l1: st.slider("サイズ", 0.1, 2.0, step=0.1, key="flyer_logo_scale")
                    with c_l2: st.number_input("X (右+/左-)", step=1.0, key="flyer_logo_pos_x")
                    with c_l3: st.number_input("Y (上+/下-)", step=1.0, key="flyer_logo_pos_y")
                
                    st.checkbox("ロゴに影をつける", key="flyer_logo_shadow_on")
                    if st.session_state.get("flyer_logo_shadow_on"):
                        lc1, lc2 = st.columns(2)
                        with lc1: st.color_picker("影色", key="flyer_logo_shadow_color")
                        with lc2: st.slider("濃さ", 0, 255, step=5, key="flyer_logo_shadow_opacity")
                        lc3, lc4 = st.columns(2)
                        with lc3: st.slider("太さ", 0, 20, step=1, key="flyer_logo_shadow_spread")
                        with lc4: st.slider("ぼかし", 0, 20, step=1, key="flyer_logo_shadow_blur")
                        lc5, lc6 = st.columns(2)
                        with lc5: st.number_input("影X", step=1, key="flyer_logo_shadow_off_x")
                        with lc6: st.number_input("影Y", step=1, key="flyer_logo_shadow_off_y")
            
            st.markdown("---")
            st.markdown(f"**サブタイトル**: {proj.subtitle if proj.subtitle else '(未設定)'}")
            st.markdown("---")
            date_opts = ["EN (例: 2025.2.15.SUN)", "JP (例: 2025年2月15日 (日))"]
            curr_fmt = st.session_state.flyer_date_format
            idx = 0 if curr_fmt == "EN" else 1
            sel_fmt = st.radio("📅 日付表示形式", date_opts, index=idx)
            st.session_state.flyer_date_format = "EN" if sel_fmt.startswith("EN") else "JP"
            st.markdown("---")
            st.selectbox("🇯🇵 日本語用フォント (補助)", font_options, key="flyer_fallback_font", format_func=lambda x: font_map.get(x, x))

        with st.expander("🔤 フォント一覧見本を表示"):
            with st.container(height=300):
                specimen_img = font_service.build_specimen(font_list_data)
                if specimen_img: st.image(specimen_img, width='stretch')
                else: st.info("フォントが見つかりません")

        with st.expander("📐 コンテンツ・余白調整", expanded=False):
            # Keep fitted fractional scales when reopening a saved production.
            for prefix in ("grid", "tt"):
                for axis in ("w", "h"):
                    key = f"flyer_{prefix}_scale_{axis}"
                    st.session_state[key] = float(st.session_state[key])
            st.markdown("**メイン画像サイズ・位置**")
            t_sz1, t_sz2 = st.tabs(["グリッド画像", "TT画像"])
            with t_sz1:
                c_link1, c_link2 = st.columns([0.15, 0.85])
                with c_link1: st.checkbox("🔗", key="flyer_grid_link", help="縦横比を固定", on_change=_sync_linked_scale_h, args=("grid",))
                c1, c2 = st.columns(2)
                with c1: st.slider("横幅 (%)", 10.0, 150.0, step=0.1, key="flyer_grid_scale_w", on_change=_sync_linked_scale_h, args=("grid",))
                with c2: st.slider("高さ (%)", 10.0, 150.0, step=0.1, key="flyer_grid_scale_h", disabled=st.session_state.flyer_grid_link)
                st.number_input("Y位置 (上+/下-)", step=10, key="flyer_grid_pos_y")
            with t_sz2:
                c_link1, c_link2 = st.columns([0.15, 0.85])
                with c_link1: st.checkbox("🔗", key="flyer_tt_link", help="縦横比を固定", on_change=_sync_linked_scale_h, args=("tt",))
                c1, c2 = st.columns(2)
                with c1: st.slider("横幅 (%)", 10.0, 150.0, step=0.1, key="flyer_tt_scale_w", on_change=_sync_linked_scale_h, args=("tt",))
                with c2: st.slider("高さ (%)", 10.0, 150.0, step=0.1, key="flyer_tt_scale_h", disabled=st.session_state.flyer_tt_link)
                st.number_input("Y位置 (上+/下-)", step=10, key="flyer_tt_pos_y")
            
            st.markdown("---")
            st.markdown("**間隔設定**")
            st.number_input("チケット行間", step=1, key="flyer_ticket_gap", help="マイナス値で間隔を詰められます")
            st.number_input("チケットエリアと備考エリアの行間", step=5, key="flyer_area_gap")
            st.number_input("備考行間", step=1, key="flyer_note_gap")

        st.markdown("#### 🎨 各要素のスタイル")
        render_style_editor("サブタイトル (Subtitle)", "subtitle")
        render_style_editor("日付 (DATE)", "date")
        render_style_editor("会場名 (VENUE)", "venue")
        if not multipart:
            render_style_editor("時間 (OPEN/START)", "time")
        else:
            st.caption("OPEN / START は各部の見出しに表示します。時間はタイムテーブルで編集できます。")
        if free_viewing:
            render_style_editor("観覧無料", "free_viewing")
            render_style_editor("観覧無料の補足", "free_note")
            render_style_editor("注意書き（観覧無料の下）", "free_notice")
            st.caption("注意書きは上の「公演形式・観覧無料の設定」で入力します。下端に収まるよう観覧無料の文字類を自動縮小します。")
        render_style_editor("チケット情報 (List)", "ticket_name")
        render_style_editor("チケット共通備考 (Notes)", "ticket_note")

    with c_prev:
        st.markdown("### 🚀 生成プレビュー")
        
        st.caption("画面が狭い場合はこの値を小さくして調整してください")
        st.slider("プレビュー表示幅 (px)", 300, 1000, key="flyer_preview_width")

        if has_images and not display_images:
            st.warning("画像またはアー写の利用条件を確認できません。素材を確認してフライヤーを再生成してください。")
        if HAS_CLICK_COORD and display_images and st.session_state.get("flyer_result_grid"):
            st.info("👇 画像をクリックして位置調整できます")
            target_key = st.radio("移動させる要素を選択:", list(move_targets.keys()), 
                                  format_func=lambda x: move_targets[x], horizontal=True, key="flyer_click_target")

        # 保存/生成ボタンはここには無い。保存はワークスペース唯一の
        # 「💾 プロジェクトを保存する」に集約され、フライヤーはその保存ハンドラが
        # grid 画像 → TT 画像 → フライヤー合成の順に作り直す。
        stale = display_images and flyer_preview_is_stale()
        if stale:
            st.warning("変更を保存するとプレビューが更新されます。")


        t1, t2, t3, t4 = st.tabs(["アー写グリッド版", "タイムテーブル版", "イベント概要テキスト", "一括ダウンロード"])
        
        # Click coordinates are consumed once, before position widgets are created.
        with t1:
            if display_images and st.session_state.get("flyer_result_grid"):
                if HAS_CLICK_COORD:
                    coords = streamlit_image_coordinates(
                        st.session_state.flyer_result_grid, 
                        key="coord_grid",
                        width=st.session_state.flyer_preview_width
                    )

                else:
                    st.image(st.session_state.flyer_result_grid, width=st.session_state.flyer_preview_width)
                
                if stale:
                    # 保存値と食い違う画像は配らない(症状1 の再発防止)
                    st.info("変更を保存するとダウンロードできます。")
                else:
                    buf = io.BytesIO()
                    st.session_state.flyer_result_grid.save(buf, format="PNG")
                    st.download_button("DL (Grid)", buf.getvalue(), "flyer_grid.png", "image/png", key="dl_grid_single")
            else: st.info("プロジェクトを保存するとプレビューが表示されます。")
            
        with t2:
            if display_images and st.session_state.get("flyer_result_tt"):
                if HAS_CLICK_COORD:
                    coords = streamlit_image_coordinates(
                        st.session_state.flyer_result_tt, 
                        key="coord_tt",
                        width=st.session_state.flyer_preview_width
                    )

                else:
                    st.image(st.session_state.flyer_result_tt, width=st.session_state.flyer_preview_width)

                if stale:
                    st.info("変更を保存するとダウンロードできます。")
                else:
                    buf = io.BytesIO()
                    st.session_state.flyer_result_tt.save(buf, format="PNG")
                    st.download_button("DL (TT)", buf.getvalue(), "flyer_tt.png", "image/png", key="dl_tt_single")
            else: st.info("プロジェクトを保存するとプレビューが表示されます。")
            
        filtered_artists = []
        try:
            rows = timetable_service.get_rows_for_project(project_id)
            hidden_map = {r.artist_name: r.is_hidden for r in rows if r.artist_name}
            raw_order = []
            if st.session_state.get("grid_order"): raw_order = st.session_state.grid_order
            elif proj.grid_order_json:
                try: raw_order = json.loads(proj.grid_order_json).get("order", [])
                except Exception: pass
            if not raw_order and rows: raw_order = [r.artist_name for r in rows]
            
            for name in raw_order:
                if name in ["開演前物販", "終演後物販"]: continue
                if hidden_map.get(name, False): continue
                filtered_artists.append(name)
        except Exception: filtered_artists = st.session_state.get("grid_order", [])

        from models.event_format import summary_inputs
        summary = summary_inputs(event_config(), filtered_artists, notes, free_texts,
                                 format_time_str(proj.open_time), format_time_str(proj.start_time))
        summary_text = build_event_summary_text(
            title=proj.title, subtitle=proj.subtitle, date_val=proj.event_date,
            venue=proj.venue_name, url=proj.venue_url, tickets=tickets, **summary,
            # #3c: 保持していれば概要に書かれた予定組数を使う(無ければ実組数)
            planned_artist_count=st.session_state.get("flyer_planned_artist_count"),
        )

        with t3:
            st.text_area("内容", value=summary_text, height=300, disabled=True)
            st.download_button("📄 テキストをダウンロード", summary_text, f"event_outline_{proj.id}.txt")

        with t4:
            st.markdown("### ファイル一括ダウンロード")
            include_assets = st.checkbox("素材データを含める")
            if st.button("📦 ZIPファイルを生成", type="primary"):
                if not display_images or not st.session_state.get("flyer_result_grid"):
                    st.error("先にプロジェクトを保存してください。")
                elif stale:
                    st.error("未保存の変更があります。保存してからZIPを作成してください。")
                else:
                    try:
                        zip_buffer = io.BytesIO()
                        with zipfile.ZipFile(zip_buffer, 'w') as zip_file:
                            buf = io.BytesIO()
                            st.session_state.flyer_result_grid.save(buf, format="PNG")
                            zip_file.writestr("Flyer_Grid.png", buf.getvalue())
                            if st.session_state.get("flyer_result_tt"):
                                buf = io.BytesIO()
                                st.session_state.flyer_result_tt.save(buf, format="PNG")
                                zip_file.writestr("Flyer_Timetable.png", buf.getvalue())
                            zip_file.writestr("Event_Outline.txt", summary_text)
                            if include_assets:
                                if st.session_state.get("last_generated_grid_image"):
                                    validate_output(st.session_state.last_generated_grid_image)
                                    buf = io.BytesIO()
                                    st.session_state.last_generated_grid_image.save(buf, format="PNG")
                                    zip_file.writestr("Source_Grid_Transparent.png", buf.getvalue())
                                if st.session_state.get("last_generated_tt_image"):
                                    validate_output(st.session_state.last_generated_tt_image)
                                    buf = io.BytesIO()
                                    st.session_state.last_generated_tt_image.save(buf, format="PNG")
                                    zip_file.writestr("Source_Timetable_Transparent.png", buf.getvalue())
                        st.download_button("⬇️ ZIPをダウンロード", zip_buffer.getvalue(), f"flyer_assets_{proj.id}.zip", "application/zip")
                    except Exception as e: st.error(f"ZIP生成エラー: {e}")

# プレビュー生成ロジック
def _generate_preview(proj):
    from views.event_format import config as current_format
    if current_format().get("enabled"):
        from services.event_format_service import compose_flyer
        draft = session_manager.get_draft_project()
        from copy import deepcopy
        draft = deepcopy(draft)
        draft.flyer_settings = gather_flyer_settings_from_session()
        for variant in ("grid", "tt"):
            source = st.session_state.get(f"last_generated_{variant}_image")
            if source is not None:
                image, meta = compose_flyer(draft, source, variant)
                st.session_state[f"flyer_result_{variant}"] = image
                st.session_state["flyer_layout_meta_tt" if variant == "tt" else "flyer_layout_meta"] = meta
        return
    bg_url = None
    if st.session_state.flyer_bg_id:
        asset = asset_service.get_asset_view(st.session_state.flyer_bg_id)
        if asset: bg_url = get_image_url(asset.image_filename)

    logo_url = None
    if st.session_state.flyer_logo_id:
        asset = asset_service.get_asset_view(st.session_state.flyer_logo_id)
        if asset: logo_url = get_image_url(asset.image_filename)

    styles = {k.replace("flyer_",""): v for k, v in st.session_state.items() if k.startswith("flyer_")}
    from views.event_format import config as event_format_config
    styles["event_free_viewing"] = event_format_config().get("free_viewing", False)
    styles["event_free_text"] = event_format_config().get("free_text", "")
    styles["event_free_notices"] = event_format_config().get("free_notices", "")
    styles["event_multipart"] = event_format_config().get("enabled", False)
    draft = session_manager.get_draft_project()
    styles['partner_logos'] = draft.settings.get('partner_logos',[]) if draft else []
    
    # フォント読み込み (絶対パス化 & ダウンロード)
    targets = ["subtitle", "date", "venue", "time", "ticket_name", "ticket_note", "free_viewing", "free_note", "free_notice"]
    for t in targets:
        f_key = f"{t}_font"
        f_name = styles.get(f_key)
        if f_name:
            valid_path = font_service.ensure_font_path(f_name)
            if valid_path: styles[f_key] = valid_path 
            
    v_text = getattr(proj, "venue_name", "") or getattr(proj, "venue", "") or ""
    d_text = format_event_date(proj.event_date, st.session_state.flyer_date_format)
    fallback_filename = st.session_state.get("flyer_fallback_font")
    if fallback_filename:
        valid_fb = font_service.ensure_font_path(fallback_filename)
        if valid_fb: fallback_filename = valid_fb

    subtitle_text = proj.subtitle or ""
    
    tickets = []; notes = []
    try: tickets = json.loads(proj.tickets_json)
    except Exception: pass
    try: notes = json.loads(proj.ticket_notes_json)
    except Exception: pass

    with st.spinner("生成中..."):
        grid_src = st.session_state.get("last_generated_grid_image")
        if grid_src:
            s_grid = styles.copy()
            s_grid["content_scale_w"] = st.session_state.flyer_grid_scale_w
            s_grid["content_scale_h"] = st.session_state.flyer_grid_scale_h
            s_grid["content_pos_y"] = st.session_state.flyer_grid_pos_y 
            
            img, meta = create_flyer_image_shadow(
                bg_source=bg_url, logo_source=logo_url, main_source=grid_src,
                styles=s_grid, date_text=d_text, venue_text=v_text, subtitle_text=subtitle_text,
                open_time=format_time_str(proj.open_time), start_time=format_time_str(proj.start_time),
                ticket_info_list=tickets, common_notes_list=notes, system_fallback_filename=fallback_filename 
            )
            st.session_state.flyer_result_grid = img
            st.session_state.flyer_layout_meta = meta

        tt_src = st.session_state.get("last_generated_tt_image")
        if tt_src:
            s_tt = styles.copy()
            s_tt["content_scale_w"] = st.session_state.flyer_tt_scale_w
            s_tt["content_scale_h"] = st.session_state.flyer_tt_scale_h
            s_tt["content_pos_y"] = st.session_state.flyer_tt_pos_y 
            
            img_tt, meta_tt = create_flyer_image_shadow(
                bg_source=bg_url, logo_source=logo_url, main_source=tt_src,
                styles=s_tt, date_text=d_text, venue_text=v_text, subtitle_text=subtitle_text,
                open_time=format_time_str(proj.open_time), start_time=format_time_str(proj.start_time),
                ticket_info_list=tickets, common_notes_list=notes, system_fallback_filename=fallback_filename 
            )
            st.session_state.flyer_result_tt = img_tt
            st.session_state.flyer_layout_meta_tt = meta_tt
