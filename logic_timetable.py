from PIL import Image, ImageDraw, ImageFont, ImageOps
from models.timetable_style import normalize_style
from services import project_media
import logging
import math
import os
import requests
from io import BytesIO
from concurrent.futures import ThreadPoolExecutor

# streamlit は Streamlit アプリ / ローカル venv にのみ存在する。Bot 実環境(Railway・
# fastapi のみ / starlette 版数衝突=罠39)では import 不能なため任意化する
# (database.py / services/project_service.py と同一方針)。
# ★streamlit がある環境では st は本物のモジュールになり、トースト/エラー表示は従来と
#   完全に同一。st=None 分岐は streamlit 非存在時(= Bot / API 経路)のみ通る。
#   段階B B-1: TT 画像を API から生成するために追加(描画ロジックは無変更・画像 parity 維持)。
try:
    import streamlit as st
except Exception:
    st = None

logger = logging.getLogger(__name__)

# =========================================================
# §5: 素材(アー写 / 背景 / ロゴ)取得失敗の可観測化
# =========================================================
# 従来は取得失敗を静かに None にして「素材なし」で描画継続していたため、
# どの素材が落ちたか誰にも分からなかった(Bot 経由だと追跡不能)。
#   - ログ: failures 引数の有無に関わらず【常に】WARNING を出す(純粋な可観測性)
#   - failures: 任意 out-param。list を渡したときだけ構造化エントリを append する。
#     None(= 既存 views 経路)のときは今日と完全に同一挙動(parity)。
# エントリ形式:
#   {"kind": "artist_photo"|"flyer_bg"|"flyer_logo",
#    "name": <str|None>, "url": <str|None>, "reason": <str>}
# ★スレッド安全: worker 内では logging のみ(logging はスレッド安全)。
#   構造化エントリの収集はメインスレッドで project_media.photo_result が行う。
# ★空 URL / 空パス由来の None は失敗ではない(ログも failure も出さない)。
# =========================================================

# ================= 設定エリア =================
# 1mm = 10px の高解像度で設定し、印刷時(300dpi等)に綺麗に出るようにします
CANVAS_HEIGHT = 2400       # 全体の高さ (240mm) 固定
COL1_CANVAS_WIDTH = 2800   # 1列モードの幅 (280mm)
COL2_CANVAS_WIDTH = 3600   # 2列モードの幅 (360mm)
COLUMN_GAP = 120           # 2列モード時の列と列の隙間

COLOR_BG_ALL = (0, 0, 0, 0)        # 背景透過
OVERLAY_OPACITY = 170              # 写真上の黒フィルターの濃さ
COLOR_TEXT = (255, 255, 255, 255)  # 文字色

# ================= ヘルパー関数 =================

def get_font(path, size):
    candidates = [
        path,
        os.path.join("assets", "fonts", "keifont.ttf"),
        "fonts/keifont.ttf",
        "keifont.ttf"
    ]
    for c in candidates:
        if c and os.path.exists(c):
            try: return ImageFont.truetype(c, size)
            except Exception: continue
    return ImageFont.load_default()

def load_image(path_or_url, filename=None):
    """パス/URL から画像を読む。失敗は None(挙動不変)だが §5 で WARNING を出す。"""
    if not path_or_url: return None  # 空は失敗ではない(ログも出さない)
    try:
        if path_or_url.startswith("http://") or path_or_url.startswith("https://"):
            response = requests.get(path_or_url, timeout=10)
            if response.status_code != 200:
                logger.warning(
                    "image fetch failed: url=%r reason=http_%s",
                    path_or_url, response.status_code,
                )
                return None
            data = project_media.checked_photo_bytes(response.content, filename, url=path_or_url)
            return Image.open(BytesIO(data)).convert("RGBA")
        if os.path.exists(path_or_url):
            if filename and not filename.startswith('artist_research/'):
                return Image.open(path_or_url).convert("RGBA")
            with open(path_or_url, 'rb') as file:
                data = project_media.checked_photo_bytes(file.read(), filename, url=path_or_url)
            return Image.open(BytesIO(data)).convert("RGBA")
        logger.warning("image load failed: path=%r reason=not_found", path_or_url)
        return None
    except project_media.StorageHashMismatch:
        if filename is not None:
            raise
        logger.warning("Automatic artist photo held: storage_hash_mismatch")
        return None
    except Exception as e:
        logger.warning(
            "image load failed: src=%r reason=%s: %s",
            path_or_url, type(e).__name__, e,
        )
        return None


# =========================================================
# 段階B B-1.5: OOM 対策(JPEG draft + 取得直後の fit)。
#
# ★座標補正が不要な理由: TT のアー写描画は draw_one_row の
#   ImageOps.fit(img, (row_width, row_height), centering=(0.5, 0.5)) だけで、
#   手動クロップ座標 (crop_scale / crop_x / crop_y) は使わず、画像ごとの顔位置キャッシュ
#   で横長枠の見切れを防止する。
#   fit は完全に「描画先サイズ基準」なので、元画像側を縮めても構図・位置は動かない。
#
# ★なぜ「最長辺 N px への一様縮小」(grid 方式)ではないか:
#   TT の描画先は 1740x159(2列)〜2800x?(1列)と非常に横長で、元アー写は
#   1000〜2000px 程度。一様縮小では幅の制約に阻まれてほとんど縮まらない
#   (実測: 34MB → 30MB)。実際に使われるのは中央の細い帯だけなので、
#   取得直後に描画先サイズへ fit してしまうのが正解(実測: 34MB → 5.5MB)。
#   → キャッシュ保持量が元画像サイズに依存せず 1 枚あたり一定になる。
#
# ★parity: ImageOps.fit は冪等(fit(fit(x)) == fit(x) を実データで完全一致確認済み)。
#   よって draw_one_row 側は無変更のままで出力が変わらない。差分は draft の
#   DCT スケール由来のみ(scratch/parity_tt_downscale.py で知覚不能レベルを数値化)。
# =========================================================
def _load_and_fit_tt(url, target_w, target_h, filename=None, photo_cover=False):
    """URL 取得 → JPEG draft デコード → 描画先サイズへ fit(worker スレッド内)。

    Image.draft は load() より前に呼ぶ必要がある。draft は要求サイズを下回らない
    DCT スケールを選ぶので、巨大 JPEG のフル復号を避けつつ画質は保たれる。
    JPEG 以外では no-op(例外時も従来どおり続行)。
    失敗時 None は従来の load_image と同じ(呼び出し側でアー写なし描画になる)。
    """
    try:
        response = requests.get(url, timeout=10)
        if response.status_code != 200:
            logger.warning(
                "artist photo fetch failed: url=%r reason=http_%s",
                url, response.status_code,
            )
            return None
        data = project_media.checked_photo_bytes(response.content, filename, url=url)
        im = Image.open(BytesIO(data))
        try:
            im.draft("RGB", (target_w, target_h))
        except Exception:
            pass  # draft 非対応(PNG 等)/失敗時はフル復号にフォールバック
        im = im.convert("RGBA")
        if filename and not photo_cover:
            from services.face_framing import fit_timetable
            return fit_timetable(im, filename, (int(target_w), int(target_h)))
        # draw_one_row と完全に同じ引数で fit する(ここで縮めても結果は変わらない)。
        return ImageOps.fit(
            im, (int(target_w), int(target_h)),
            method=Image.Resampling.LANCZOS, centering=(0.5, 0.5),
        )
    except project_media.StorageHashMismatch:
        raise
    except Exception as e:
        logger.warning(
            "artist photo load failed: url=%r reason=%s: %s", url, type(e).__name__, e
        )
        return None


# =========================================================
# Phase 3 P2: アー写画像並列取得ヘルパー (TT 用、Grid 側と同型)
# =========================================================
_NO_PHOTO = {"", "OPEN / START", "開演前物販", "終演後物販", "comingsoon"}


def _prefetch_tt_images(timetable_data, db, target_size=None, failures=None, photo_cover=False):
    """Resolve once on the caller thread, then fetch each visible name once."""
    from database import get_image_url
    from services.artist_service import resolve_artists_in_order

    names = dict.fromkeys(str(row[1]) for row in timetable_data if row and len(row) >= 2 and row[1])
    visible = [name for name in names if name.strip() not in _NO_PHOTO]
    name_to_url = {}
    name_to_filename = {}
    for artist in resolve_artists_in_order(visible, db=db):
        url = project_media.photo_url(artist, get_image_url, failures)
        if url:
            name_to_url[artist.name] = url
            name_to_filename[artist.name] = artist.image_filename

    # 2. ThreadPoolExecutor で並列 HTTP 取得
    image_cache = {}
    if name_to_url:
        with ThreadPoolExecutor(max_workers=8) as executor:
            # 段階B B-1.5: 描画先サイズが分かっていれば取得直後に fit まで済ませる(OOM 対策)。
            # target_size=None のときは従来どおりフル解像度で取得する(呼び出し側互換)。
            if target_size is not None:
                _tw, _th = target_size
                future_to_name = {
                    executor.submit(_load_and_fit_tt, url, _tw, _th, name_to_filename.get(name),
                                    **({'photo_cover': True} if photo_cover else {})): name
                    for (name, url) in name_to_url.items()
                }
            else:
                future_to_name = {executor.submit(load_image, url, name_to_filename[name]): name
                                  for name, url in name_to_url.items()}
            for future, name in future_to_name.items():
                image_cache[name] = project_media.photo_result(
                    future, name, name_to_filename[name], name_to_url[name], failures)

    return image_cache


def draw_centered_text(draw, text, box_x, box_y, box_w, box_h, font_path, max_font_size, align="center", *, dense=False):
    text = str(text).strip()
    if not text: return
    current_font_size = max_font_size
    font = get_font(font_path, current_font_size)
    min_font_size = 15
    while current_font_size > min_font_size:
        bbox = draw.multiline_textbbox((0, 0), text, font=font, spacing=4)
        if (bbox[2]-bbox[0]) <= (box_w - 10) and (bbox[3]-bbox[1]) <= (box_h - 4): break
        current_font_size -= 2
        font = get_font(font_path, current_font_size)

    bbox = draw.multiline_textbbox((0, 0), text, font=font, spacing=4)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]
    final_y = box_y + (box_h - text_h) / 2
    if align == "center": final_x = box_x + (box_w - text_w) / 2
    elif align == "right": final_x = box_x + box_w - text_w
    else: final_x = box_x
    if dense:
        # Pillow's anchor includes the font's ascender. Center the actual ink
        # so that taller glyphs and their shadow cannot spill into the next row.
        if text_w > box_w - 10 or text_h > box_h - 4:
            from services.production_layout import LayoutError
            raise LayoutError('時間割の文字が枠に収まりません。制作対象の分割が必要です。')
        final_x -= bbox[0]
        final_y -= bbox[1]
    
    # 視認性を高めるためのテキストの影（ドロップシャドウ）
    draw.multiline_text((final_x+2, final_y+2), text, fill=(0,0,0,200), font=font, spacing=4, align=align)
    draw.multiline_text((final_x, final_y), text, fill=COLOR_TEXT, font=font, spacing=4, align=align)
    return getattr(font, 'size', None) if dense else None

def draw_one_row(draw, canvas, base_x, base_y, row_data, font_path, db, row_width, row_height, columns, image_cache=None, failures=None, style=None, *, dense=False):
    time_str, name_str = row_data[0], str(row_data[1]).strip()
    goods_time, goods_place = row_data[2], row_data[3]

    # 行の高さに合わせてフォントサイズを動的に計算 (上限・下限を設定)
    font_size_artist = min(80, max(20, int(row_height * 0.45)))
    font_size_time = min(70, max(18, int(row_height * 0.40)))
    font_size_goods = min(50, max(15, int(row_height * 0.35)))
    if dense:
        font_size_artist = min(80, int(row_height * .72))
        font_size_time = min(64, int(row_height * .66))
        font_size_goods = min(60, int(row_height * .64))

    style = normalize_style(style)
    font_size_artist = max(1, round(font_size_artist * style['artist_font'] / 100))
    font_size_time = max(1, round(font_size_time * style['time_font'] / 100))
    font_size_goods = max(1, round(font_size_goods * style['goods_font'] / 100))

    # 列数に応じたエリア幅と座標の計算
    if columns == 1:
        time_w = int(row_width * 0.15)
        goods_w = int(row_width * 0.25)
        artist_w = row_width - time_w - goods_w - 80 
        
        time_x = 40
        artist_x = time_x + time_w
        goods_x = row_width - goods_w - 40
    else:
        time_w = int(row_width * (.24 if dense else .20))
        goods_w = int(row_width * (.34 if dense else .30))
        artist_w = row_width - time_w - goods_w - 40
        
        time_x = 20
        artist_x = time_x + time_w
        goods_x = row_width - goods_w - 20

    if style['custom_widths']:
        padding = 40 if columns == 1 else 20
        available = row_width - padding * 2
        time_w = int(available * style['time_width'] / 100)
        goods_w = int(available * style['goods_width'] / 100)
        artist_w = available - time_w - goods_w
        time_x = padding
        artist_x = time_x + time_w
        goods_x = artist_x + artist_w

    # ---------------------------------------------------------
    # 1. 画像処理 & 透過黒フィルター合成
    # ---------------------------------------------------------
    row_img = Image.new('RGBA', (int(row_width), int(row_height)), (0, 0, 0, 0))
    has_image = False

    if name_str not in _NO_PHOTO:
        # Even an empty cache is authoritative. Never query again after a hold
        # or failed fetch. Standalone rows use the same lookup as a full table.
        if image_cache is None:
            image_cache = _prefetch_tt_images(
                [row_data], db, target_size=row_img.size, failures=failures,
                photo_cover=style['photo_cover'],
            )
        img = image_cache.get(str(row_data[1]))
        if img is not None:
            try:
                img_fitted = ImageOps.fit(img, row_img.size, method=Image.Resampling.LANCZOS,
                                          centering=(0.5, 0.5))
                row_img.paste(img_fitted, (0, 0))
                has_image = True
            except Exception:
                logger.warning("Artist photo render failed for %r", name_str, exc_info=True)
                if failures is not None:
                    failures.append(dict(kind="artist_photo", name=name_str,
                                         url=None, reason="render_failed"))

    if style.get('photo_overlay_color'):
        from PIL import ImageColor
        if not has_image:
            row_img=Image.new('RGBA',(int(row_width),int(row_height)),(0,0,0,255))
        overlay_color=(*ImageColor.getrgb(style['photo_overlay_color']),style['photo_overlay_opacity'])
    elif has_image:
        overlay_color = (0, 0, 0, OVERLAY_OPACITY)
        if style.get('photo_tint'):
            from PIL import ImageColor
            overlay_color = (*ImageColor.getrgb(style['photo_tint']), OVERLAY_OPACITY)
    else:
        overlay_color = (0, 0, 0, 255) if name_str == "comingsoon" else (40, 40, 40, 230)

    overlay = Image.new('RGBA', (int(row_width), int(row_height)), overlay_color)
    
    # 画像とフィルターを合成してキャンバスに貼り付け
    row_composite = Image.alpha_composite(row_img, overlay)
    canvas.paste(row_composite, (int(base_x), int(base_y)), row_composite)

    # ---------------------------------------------------------
    # 2. テキスト描画
    # ---------------------------------------------------------
    goods_info = "" if style['blank_goods'] else "-"
    if goods_time:
        if " / " in goods_time:
            g_times = goods_time.split(" / ")
            g_places = goods_place.split(" / ") if goods_place else []
            fmt = []
            for idx, t in enumerate(g_times):
                p = g_places[idx] if idx < len(g_places) else (g_places[-1] if g_places else "")
                fmt.append(f"{t} ({p})" if p else t)
            goods_info = "\n".join(fmt)
        else:
            goods_info = f"{goods_time} ({goods_place})" if goods_place else goods_time
        if style['goods_prefix']:
            goods_info = '\n'.join(style['goods_prefix'] + line for line in goods_info.splitlines())
    for text, x, width, size, align in (
        (time_str, time_x, time_w, font_size_time, "left"),
        (name_str, artist_x, artist_w, font_size_artist, "center"),
        (goods_info, goods_x, goods_w, font_size_goods, "left"),
    ):
        actual = draw_centered_text(draw, text, base_x + x, base_y, width, row_height,
                                    font_path, size, align=align, dense=dense)
        if dense and actual:
            canvas.info['min_label_size'] = min(actual, canvas.info.get('min_label_size', actual))

def generate_timetable_image(timetable_data, font_path=None, columns=2, failures=None, canvas_height=None, style=None):
    if not timetable_data:
        raise ValueError("タイムテーブルのデータがありません。")
    # Templates supply a style, even when all its sliders are at defaults.
    dense = 25 < len(timetable_data) <= 100 and style is None and canvas_height is None
    style = normalize_style(style)
    render_height = canvas_height if canvas_height is not None else CANVAS_HEIGHT
    if style['venue_sections']:
        from services.timetable_venues import render
        return render(timetable_data, font_path, columns, failures, render_height, style)
    
    from database import SessionLocal
    db = SessionLocal()

    try:
        total_artists = len(timetable_data)
        
        # 安全策: ロジック側でも24組以上は強制2列にする
        if total_artists >= 24:
            columns = 2

        if columns == 1:
            left_data = timetable_data
            right_data = []
            canvas_width = COL1_CANVAS_WIDTH
            rows_in_column = total_artists
        else:
            half_idx = math.ceil(total_artists / 2)
            left_data = timetable_data[:half_idx]
            right_data = timetable_data[half_idx:]
            canvas_width = COL2_CANVAS_WIDTH
            rows_in_column = max(len(left_data), len(right_data))

        if dense:
            # Preserve the standard 3600 × 2400 sheet while it can fit all
            # rows. A 90 px pitch still clears the 24 px/row final check
            # at 90% flyer width for exceptionally long schedules.
            render_height = max(CANVAS_HEIGHT, rows_in_column * 90)
        
        # ---------------------------------------------------------
        # ★ 高さの自動調整ロジック
        # ---------------------------------------------------------
        margin_between_rows = 12  # 行と行の間の隙間(px)
        
        # キャンバス全体(2400px)を均等に割る
        slot_height = render_height / rows_in_column
        # 実際に描画する高さは、割り当てられた高さからマージンを引いたもの
        row_height = max(10, int(slot_height - margin_between_rows))

        base_column_width = canvas_width if columns == 1 else int((canvas_width - COLUMN_GAP) / 2)
        single_col_width = round(base_column_width * style['column_width'] / 100)
        gap = style['column_gap'] if columns == 2 else 0
        canvas_width = single_col_width if columns == 1 else single_col_width * 2 + gap

        # キャンバス生成
        canvas = Image.new('RGBA', (canvas_width, render_height), COLOR_BG_ALL)
        draw = ImageDraw.Draw(canvas)

        # 1列あたりの幅を計算

        # Phase 3 P2: アー写画像を並列取得 (取得フェーズと加工フェーズの分離)。
        # 段階B B-1.5: 描画先サイズ (single_col_width x row_height) が確定してから
        # 呼ぶように移動し、取得直後にそのサイズへ fit する(OOM 対策)。
        # 全行が同じ row_width / row_height で描かれるので、行ごとに目標が変わることはない。
        image_cache = _prefetch_tt_images(
            timetable_data, db, target_size=(int(single_col_width), int(row_height)),
            failures=failures, photo_cover=style['photo_cover'],
        )

        # --- 左列の描画 ---
        y = margin_between_rows / 2
        for row in left_data:
            draw_one_row(draw, canvas, 0, y, row, font_path, db, single_col_width, row_height,
                         columns, image_cache=image_cache, failures=failures, style=style, dense=dense)
            y += slot_height

        # --- 右列の描画 ---
        if columns == 2:
            right_col_start_x = single_col_width + gap
            y = margin_between_rows / 2 
            for row in right_data:
                draw_one_row(draw, canvas, right_col_start_x, y, row, font_path, db, single_col_width,
                             row_height, columns, image_cache=image_cache, failures=failures, style=style, dense=dense)
                y += slot_height
            
        if st is not None:
            st.toast("画像生成完了！", icon="✅")
        return canvas
    except Exception:
        logger.exception("generate_timetable_image failed")
        raise
    finally:
        db.close()
