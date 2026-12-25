"""
ワークスペース画面(統合編集画面)。

リファクタ後の方針:
- プロジェクトのロード/セーブは services.project_service が一手に担う。
- このファイルは「プロジェクト選択 UI」と「タブのルーティング」だけを行う。
- 旧 load_project_to_session() と prepare_active_project_fonts(), ensure_generated_contents() の
  巨大ブロックは削除した。フォント準備と画像自動生成はフェーズ2以降で
  font_service / image_service へ移管予定。

このファイルから直接 DB を叩くことは原則しない(プロジェクト一覧の取得のみ例外)。
"""
from __future__ import annotations

from datetime import date

import streamlit as st

from services import session_manager, project_service
from models.flyer_keys import FLYER_KEY_REGISTRY

from views.overview import (
    collect_overview_widget_values,
    mark_overview_saved,
    render_overview_page,
)
from views.timetable import (
    fold_grid_order_from_rows,
    regenerate_tt_preview,
    render_timetable_page,
)
from views.grid import regenerate_grid_preview, render_grid_page
from views.flyer import regenerate_flyer_preview, render_flyer_editor


# =========================================================
# タブ定義
# =========================================================
# 遅延描画のため「いま選択されているタブ」を session_state で持つ。
# 保存ハンドラはこの値を見て、再生成するプレビューの範囲を決める。
TAB_OVERVIEW = "📝 イベント概要"
TAB_TT = "⏱️ タイムテーブル"
TAB_GRID = "🖼️ アー写グリッド"
TAB_FLYER = "📑 フライヤーセット"
TAB_LABELS = [TAB_OVERVIEW, TAB_TT, TAB_GRID, TAB_FLYER]

ACTIVE_TAB_KEY = "ws_active_tab"


def current_tab() -> str:
    """現在選択されているタブのラベル。未設定なら先頭タブ。"""
    tab = st.session_state.get(ACTIVE_TAB_KEY)
    return tab if tab in TAB_LABELS else TAB_LABELS[0]


# =========================================================
# タブ遅延描画のための session_state ピン留め
# =========================================================
# Streamlit は「そのラン中に描画されなかったウィジェット」の session_state を
# ランの終わりに破棄する。タブを遅延描画(選択中のタブだけ render)に変えると、
# 非表示タブのウィジェット値がタブ切替のたびに消えてしまう。
#
#   実測: A タブで入力 → B タブへ切替 → A へ戻す と入力値が '' に戻る。
#
# 明示保存型(DB に入るのは保存ボタンだけ)なので、未保存の編集が黙って
# 消えるのは許容できない。そこでランの先頭で保持対象キーを自分自身に
# 再代入して「生きている」状態を維持する(ウィジェット実体化より前に行うので
# 通常の「既定値をあらかじめ session_state に置く」パターンと同じ扱いになる)。
#
# 対象は SESSION_PROJECT_KEYS + flyer レジストリ + プロジェクトデータ系の
# 動的キー(チケット / フリーテキスト行など)。ボタン・ダウンロード・
# file_uploader のキーは session_state 経由で値を設定できず例外になるため
# 明示的に除外する。
_PIN_ALLOW_PREFIXES = (
    "tt_", "grid_", "flyer_", "proj_", "overview_", "txt_overview_",
    "t_name_", "t_price_", "t_note_", "t_common_note_",
    "f_title_", "f_content_",
)
# ボタン / download_button / file_uploader のキー(値の設定が禁止されている)
_PIN_DENY_PREFIXES = (
    "btn_", "del_", "dl_", "rename_btn_", "rst_", "up_", "upd_",
    "tt_pending_rm_",
    # st.data_editor のウィジェット state。延命すると編集差分(edited_rows)の
    # 状態機械が壊れる(罠33 の回帰テストが RED になることを実測)。
    # TT の SSOT は draft_rows(素のキーなので破棄対象外)で、data_editor は
    # セル編集ごとに rerun して「先取り確定」ブロックが draft_rows へ反映する
    # ため、延命しなくても確定済みの編集は失われない。
    "tt_editor_",
)
_PIN_DENY_EXACT = frozenset({"csv_upload_key", "save_font_conf", "save_pos"})


def _pinned_keys(existing_keys) -> set:
    """このランで再代入して延命するキー集合を返す(純関数・テスト可能)。"""
    keys = set(session_manager.SESSION_PROJECT_KEYS)
    keys |= {f"flyer_{e.short_key}" for e in FLYER_KEY_REGISTRY}
    for k in existing_keys:
        if isinstance(k, str) and k.startswith(_PIN_ALLOW_PREFIXES):
            keys.add(k)
    return {
        k
        for k in keys
        if k not in _PIN_DENY_EXACT and not k.startswith(_PIN_DENY_PREFIXES)
    }


def _pin_session_keys() -> None:
    """非表示タブのウィジェット値が破棄されないよう自身に再代入する。"""
    for k in _pinned_keys(list(st.session_state.keys())):
        if k in st.session_state:
            try:
                st.session_state[k] = st.session_state[k]
            except Exception:
                # 設定不可なウィジェット種別(想定外の追加)は延命対象から外す。
                # 落とすほどではないので握って続行する。
                pass


# =========================================================
# 画像自動生成は明示トリガー方式に変更
# =========================================================
# 旧コードではワークスペースを開くたびに TT/グリッド/フライヤーの 3 つを
# 自動生成していたため「遅い」原因になっていた。
# フェーズ3で削除予定。当面は何もしないスタブを置き、各タブ側で
# 「プレビュー生成」ボタンを使ってもらう運用にする。
def _autogenerate_previews_if_needed() -> None:
    """旧 ensure_generated_contents の置き換え。当面は何もしない。"""
    pass


# =========================================================
# メイン描画
# =========================================================
def render_workspace_page():
    st.title("🚀 プロジェクト・ワークスペース")

    from views import auto_production
    auto_production.render()

    from views import project_browser
    project_browser.render()
    # Searchable quick switch remains available alongside the visual list.
    with st.expander('名前からすばやく切り替える・新規作成'):
        _render_project_selector()

    # 未選択時は何もしない
    active_id = session_manager.get_active_project_id()
    if active_id is None:
        return

    # アクティブプロジェクトがセッションにロードされていることを保証
    if not session_manager.ensure_project_loaded(active_id):
        st.error("プロジェクトの読み込みに失敗しました。再度選択してください。")
        session_manager.clear_project_session()
        session_manager.set_active_project_id(None)
        return

    draft = session_manager.get_draft_project()
    if draft is None:
        st.error("プロジェクトデータの取得に失敗しました。")
        return

    from services.free_flyer import KEY as FREE_KEY
    if FREE_KEY in draft.flyer_settings:
        from views.free_flyer import render as render_free_flyer
        render_free_flyer(active_id)
        return

    # タブ遅延描画で非表示タブの未保存編集が消えないよう延命する
    # (ウィジェット実体化より前に行う必要があるためタブ描画の手前で呼ぶ)
    _pin_session_keys()

    # 未保存警告
    if session_manager.has_unsaved_changes():
        st.warning("⚠️ このプロジェクトには未保存の変更があります。上の「💾 プロジェクトを保存する」で保存してください。")

    # ヘッダー(タイトル / 日付 / 会場 + 複製ボタン)
    _render_project_header(draft)
    project_browser.render_exports(active_id)

    # 旧 ensure_generated_contents の置き換え(現状は no-op)
    _autogenerate_previews_if_needed()

    # 各タブ(遅延描画: 選択中のタブだけ render する)
    #
    # st.tabs は全タブを常に実行するため「いま見ているタブ」を知る API が無い。
    # 保存ハンドラが「現在のタブのプレビューだけ再生成」するにはタブの識別が
    # 必要なので、選択ウィジェット + 分岐描画に置き換えている。
    # 非表示タブのウィジェット値は _pin_session_keys() が延命している。
    if st.session_state.get(ACTIVE_TAB_KEY) not in TAB_LABELS:
        st.session_state[ACTIVE_TAB_KEY] = TAB_LABELS[0]
    # st.radio(horizontal) を使う。st.segmented_control / st.pills は見た目は
    # タブに近いが AppTest が未対応(罠34 と同種)で回帰テストを書けないため。
    st.radio(
        "タブ",
        TAB_LABELS,
        key=ACTIVE_TAB_KEY,
        horizontal=True,
        label_visibility="collapsed",
    )
    active_tab = current_tab()

    from views import event_format
    if active_tab == TAB_TT:
        from views import pdf_import, excel_import
        excel_import.render()
        pdf_import.render()
    event_format.render_options()
    if event_format.config().get("enabled") and active_tab != TAB_OVERVIEW:
        if active_tab == TAB_TT:
            event_format.render_editor()
        elif active_tab == TAB_GRID:
            event_format.render_grid_editor()
        elif active_tab == TAB_FLYER:
            render_flyer_editor(active_id)
            return
        event_format.render_preview(active_tab)
        return

    if active_tab == TAB_OVERVIEW:
        render_overview_page()
    elif active_tab == TAB_TT:
        render_timetable_page()
    elif active_tab == TAB_GRID:
        # 旧コードで grid 側がこのキーを参照しているため一応セット(後で消す)
        st.session_state.current_grid_proj_id = active_id
        render_grid_page()
    elif active_tab == TAB_FLYER:
        render_flyer_editor(active_id)


# =========================================================
# UI 部品
# =========================================================
def _render_project_selector() -> None:
    """
    プロジェクト選択ボックスを描画。
    選択が変わったら session_manager 経由でロードし直す。
    """
    project_list = project_service.list_projects_for_selector()
    label_to_id = {label: pid for pid, label in project_list}

    options = ["(選択してください)", "➕ 新規プロジェクト作成"] + list(label_to_id.keys())

    # 現在の active から初期インデックスを決める
    current_idx = 0
    active_id = session_manager.get_active_project_id()
    if active_id is not None:
        for i, label in enumerate(options):
            if label_to_id.get(label) == active_id:
                current_idx = i
                break

    selected_label = st.selectbox(
        "作業するプロジェクトを選択",
        options,
        index=current_idx,
        key="ws_project_selector_label",
    )

    if selected_label == "➕ 新規プロジェクト作成":
        _render_new_project_form()
        return

    if selected_label == "(選択してください)":
        # 何も選択していない状態
        return

    new_id = label_to_id.get(selected_label)
    if new_id is None:
        return

    # 選択が変わったら強制再ロード
    if new_id != session_manager.get_active_project_id():
        if session_manager.reload_project(new_id):
            st.rerun()
        else:
            st.error("プロジェクトの読み込みに失敗しました。")


def _render_new_project_form() -> None:
    st.divider()
    st.subheader("✨ 新しいプロジェクトを作成")
    with st.form("ws_new_project_form"):
        c1, c2 = st.columns(2)
        with c1:
            p_date = st.date_input("開催日", value=date.today())
            p_title = st.text_input("イベント名")
        with c2:
            p_venue = st.text_input("会場名")
            p_url = st.text_input("会場URL")

        submitted = st.form_submit_button("作成して開始", type="primary")
        if submitted:
            if not (p_title and p_venue):
                st.error("イベント名と会場名は必須です")
                return

            new_id = project_service.create_new_project(
                title=p_title,
                event_date=p_date,
                venue_name=p_venue,
                venue_url=p_url,
            )
            if new_id:
                st.success("プロジェクトを作成しました！")
                st.rerun()
            else:
                st.error("作成に失敗しました")


def _render_project_header(draft) -> None:
    """プロジェクト名と、その直下の操作ボタン列を描画する。

    保存ボタンはアプリ全体でここ 1 つだけ(各タブの保存/生成ボタンは廃止)。
    「複製して編集」は右上からこの保存ボタンの右隣へ移動した。
    """
    st.markdown("---")

    title = draft.title or "(無題)"
    date_str = str(draft.event_date) if draft.event_date else "----"
    venue = draft.venue_name or ""
    st.markdown(
        f"### 📂 {title} <small>({date_str} @ {venue})</small>",
        unsafe_allow_html=True,
    )

    col_save, col_dup, _col_rest = st.columns([1, 1, 3])
    with col_save:
        if st.button(
            "💾 プロジェクトを保存する",
            type="primary",
            width='stretch',
            key="btn_project_save",
        ):
            _handle_project_save()
    with col_dup:
        if st.button("📄 複製して編集", width='stretch', key="btn_proj_duplicate"):
            new_id = project_service.duplicate_active_project()
            if new_id:
                st.toast("プロジェクトを複製しました！", icon="✨")
                st.rerun()
            else:
                st.error("複製に失敗しました")


def _handle_project_save() -> None:
    """アプリで唯一の保存ハンドラ。

    手順:
      1. TT の GRID_NO を session の grid_order / grid_hidden へ畳む(保存前)
      2. save_active_project() でプロジェクト全体(settings / grid / flyer)を保存
      3. ★保存後の状態から、いま見ているタブのプレビューを作り直す

    3 が肝心で、「生成した画像」と「保存された設定」が食い違う経路を塞ぐ。
    以前は各タブが個別に生成→保存していたため、TT を 2 列で生成したあと
    別タブから保存すると DB には別の列数が入り、それでも 2 列の画像が
    ダウンロードできてしまった(症状1)。保存後に作り直すので
    web のプレビュー = DB = LINE/API の出力が常に一致する。

    生成はこのハンドラの中だけで走る。レンダー毎の自動生成は禁止
    (罠16 / Phase 3 stop-autogen。プロジェクトを開くだけで 20 秒級の
    画像生成が走る問題の再発防止)。
    """
    active_id = session_manager.get_active_project_id()

    from views import event_format
    from models.event_format import validate
    format_errors = validate(event_format.config())
    if format_errors:
        for error in format_errors:
            st.error(error)
        return

    # 保存前の回収: ウィジェットからリスト本体へ戻す必要がある値を先に取り込む
    collect_overview_widget_values(active_id)
    fold_grid_order_from_rows()

    if not project_service.save_active_project():
        st.error("保存に失敗しました")
        return

    tab = current_tab()
    with st.spinner("保存しました。プレビューを作成中..."):
        if event_format.config().get("enabled"):
            try:
                event_format.regenerate()
            except Exception as exc:
                st.error(f"保存は完了しましたが、複数部の画像生成に失敗しました: {exc}")
                return
        elif tab == TAB_TT:
            regenerate_tt_preview()
        elif tab == TAB_GRID:
            regenerate_grid_preview()
        elif tab == TAB_FLYER:
            # フライヤーは grid 画像と TT 画像を素材にするので依存から順に作る
            from services.project_media import render_context
            from views.flyer import _clear_flyer_results
            draft = session_manager.get_draft_project()
            _clear_flyer_results()
            with render_context(draft.settings if draft else None):
                grid_ok = regenerate_grid_preview()
                tt_ok = regenerate_tt_preview()
            if not grid_ok or not tt_ok:
                st.error("保存は完了しましたが、素材画像の生成に失敗したため合成を中止しました。")
                return
            if active_id is not None and not regenerate_flyer_preview(active_id):
                return
        else:
            mark_overview_saved()

    st.toast("プロジェクトを保存しました", icon="✅")
