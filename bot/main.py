"""BOTTZ AI — LINE Bot 本体(FastAPI Webhook / §40 B4 アー写更新)。

構成方針:
- モノリス Bot(§40 決定2)。既存 services を直 import して再利用し、新規 DB ロジックは書かない。
  DB/画像に触る処理(get_artists_by_names / update_artist)は関数内で遅延 import する。
  これにより `import bot.main` は SUPABASE_* env 未設定でも失敗しない(import 時に database を
  ロードしない=起動時/リクエスト時に初めて解決する)。
- LINE 連携は公式 SDK ではなく素の HTTP(requests + 標準ライブラリの hmac/hashlib/base64)で実装する。
  §40 で「line-bot-sdk(または生 HTTP)」と明記された選択肢のうち生 HTTP を採る。依存を最小化し、
  署名検証・名前抽出・pending TTL を純関数として import 非依存にユニットテストできるため。

セキュリティ(§40 ガード原則):
- 署名検証必須(X-Line-Signature = channel secret の HMAC-SHA256 → base64)。不一致は 400。
- グループでは起動済み＋自ボット宛メンションが必須。
- 個人トークは OWNER_USER_IDS の本人だけ許可し、メンション不要で同じ処理を使う。

秘密情報はコードに持たない。全て環境変数から遅延読み込みする(bot/.env.example 参照)。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import requests
from fastapi import FastAPI, Request, Response

from bot import api  # read 専用 /api ルーター(§11.7 段階A0)。services は遅延 import のため env 非依存。

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("bottz_bot")

# --- LINE API エンドポイント ---
LINE_REPLY_ENDPOINT = "https://api.line.me/v2/bot/message/reply"
LINE_CONTENT_ENDPOINT = "https://api-data.line.me/v2/bot/message/{message_id}/content"

# アー写更新の pending 有効期間(テキスト受信 → 画像受信の待ち・§40 = 5 分)。
PENDING_TTL_SECONDS = 5 * 60

# 名前抽出で「○○」の右端に来る合図(この手前を名前候補とみなす)。
# B-3.1: 入口の合図。★名前はテキストから読まない(完全ボタン対話)。
# メンション + マーカーだけで、あとはボタンで選ばせる。
#   REPLACE … アー写を差し替えてから 2 枚生成
#   GET     … 写真は変えず 2 枚だけ取得
_REPLACE_MARKERS = ("アー写変更", "アー写差し替え", "アー写差替", "アー写更新",
                    "写真変更", "写真差し替え", "写真差替")
_GET_MARKERS = ("最新", "フライヤー", "再生成")

# B-4: グループ起動の合図
_ACTIVATE_MARKERS = ("起動",)

# 段階C C-1: 記入テンプレを配る合図(§52)
_INTAKE_MARKERS = ("新規作成",)

# ---------------------------------------------------------------------------
# 返信文言(B-4)。★後で文言だけ直したいときのために 1 箇所へ集約する。
# ---------------------------------------------------------------------------
MSG_ALREADY_ACTIVE = "すでに起動しています。メンションを付けてご依頼ください。"
MSG_ACTIVATED = (
    "起動しました。メンションを付けてご依頼ください。"
    "グループラインに参加している【全員】が僕を利用可能です。"
)
MSG_ACTIVATE_DENIED = (
    "BOTTZからの指示で起動します。BOTTZをこのグループラインへ招待してください。"
)
MSG_NOT_ACTIVATED = (
    "このグループはまだ起動していません。"
    "オーナーが「起動」と送ると、参加者全員が使えるようになります。"
)
# --- 段階C C-1: 記入テンプレのやりとり ---
MSG_INTAKE_PARSING = "受け取りました。読み取り中です…(数秒お待ちください)"
MSG_INTAKE_FAILED = "解析に失敗しました。もう一度お試しください。"
MSG_INTAKE_NO_API_KEY = (
    "解析機能が未設定のため読み取れませんでした。管理者にご連絡ください。"
)


def build_intake_missing_message(missing) -> str:
    """必須項目が読み取れなかったときの案内文。"""
    return "%s が読み取れませんでした。記入して再送してください。" % "、".join(missing)


# --- 段階C C-2: たたき台プロジェクトの作成 ---
MSG_DRAFT_EXPIRED = (
    "この内容は期限切れです(24時間)。お手数ですが概要をもう一度送ってください。"
)
MSG_CREATE_FAILED = "プロジェクトの作成に失敗しました。もう一度お試しください。"
MSG_CANCELLED = "取り消しました。内容を直してもう一度送ってください。"
MSG_CREATING = "作成中です。画像ができるまで少しお待ちください。"


def build_duplicate_prompt(found: list, draft_id: str) -> dict:
    """同じ開催日の既存プロジェクトが見つかったときの 3 択(C-2)。"""
    top = found[0]
    items = [
        {"type": "action", "action": {
            "type": "postback", "label": "上書き保存",
            "data": build_postback_data(ACTION_OVERWRITE, pid=top["id"],
                                        draft=draft_id),
            "displayText": "上書き保存"}},
        {"type": "action", "action": {
            "type": "postback", "label": "別で新規作成",
            "data": build_postback_data(ACTION_FORCE_NEW, draft=draft_id),
            "displayText": "別で新規作成"}},
        {"type": "action", "action": {
            "type": "postback", "label": "中止",
            "data": build_postback_data(ACTION_CANCEL, draft=draft_id),
            "displayText": "中止"}},
    ]
    names = "、".join("「%s」" % (f["title"] or "(無題)") for f in found[:3])
    text = (
        "同じ開催日(%s)のイベントが既にあります: %s\n"
        "上書き保存すると、その内容は今回の解釈で置き換わります。"
        % (top.get("event_date") or "?", names)
    )
    return {"type": "text", "text": text, "quickReply": {"items": items}}


def build_created_notice(project_id: int, artists: int, rows: int,
                         overwritten: bool = False) -> str:
    """作成完了の確認文。"""
    head = "既存のイベントを上書きしました。" if overwritten else "たたき台を作成しました。"
    return (
        "%s\n"
        "出演者 %d組 / タイムテーブル %d行\n"
        "アー写が未登録の枠は黒いプレースホルダで表示されます。"
        "アー写を入れるには「アー写変更」とメンションしてください。\n"
        "細かい調整はアプリからも行えます。"
        % (head, artists, rows)
    )


MSG_OWNER_LEFT = (
    "BOTTZがグループラインから退会したので機能を停止します。"
    "再開する場合はBOTTZをこのグループラインへ招待してください。"
)


# ---------------------------------------------------------------------------
# 設定(環境変数からの遅延読み込み。import 時には読まない)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BotConfig:
    channel_secret: str
    channel_access_token: str
    owner_user_ids: frozenset
    allowed_group_ids: frozenset


def _parse_id_set(raw: Optional[str]) -> frozenset:
    """カンマ区切りの ID 文字列を空要素を除いた frozenset にする。"""
    if not raw:
        return frozenset()
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def load_config() -> BotConfig:
    """環境変数から Bot 設定を読む(呼び出しのたびに現在の env を反映)。"""
    return BotConfig(
        channel_secret=os.environ.get("LINE_CHANNEL_SECRET", ""),
        channel_access_token=os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", ""),
        owner_user_ids=_parse_id_set(os.environ.get("OWNER_USER_IDS")),
        allowed_group_ids=_parse_id_set(os.environ.get("ALLOWED_GROUP_IDS")),
    )


# ---------------------------------------------------------------------------
# 純関数: 署名検証 / 名前抽出 / メンション処理(ユニットテスト対象)
# ---------------------------------------------------------------------------
def verify_signature(body: bytes, signature: Optional[str], channel_secret: str) -> bool:
    """X-Line-Signature を channel secret の HMAC-SHA256(base64)と定数時間比較で検証する。"""
    if not channel_secret or not signature:
        return False
    mac = hmac.new(channel_secret.encode("utf-8"), body, hashlib.sha256).digest()
    expected = base64.b64encode(mac).decode("utf-8")
    return hmac.compare_digest(expected, signature)


def is_self_mentioned(mentionees: Optional[List[dict]]) -> bool:
    """メンション先に自ボット(isSelf==true)が含まれるか。"""
    if not mentionees:
        return False
    return any(bool(m.get("isSelf")) for m in mentionees)


def strip_self_mentions(text: str, mentionees: Optional[List[dict]]) -> str:
    """テキストから自ボット宛メンション部(index/length 指定)を除去する。

    LINE の index/length は UTF-16 コードユニット基準だが、ボット表示名は ASCII 想定のため
    コードポイント扱いで十分。後方の span から順に削って index ずれを避ける。
    """
    if not text or not mentionees:
        return text or ""
    spans = [
        (m.get("index"), m.get("length"))
        for m in mentionees
        if m.get("isSelf")
        and isinstance(m.get("index"), int)
        and isinstance(m.get("length"), int)
    ]
    result = text
    for index, length in sorted(spans, key=lambda t: t[0], reverse=True):
        if 0 <= index <= len(result):
            result = result[:index] + result[index + length:]
    return result


# ---------------------------------------------------------------------------
# pending ストア(テキスト → 画像の順待ち・userId 単位・TTL 付き)
# ---------------------------------------------------------------------------
# 画像待ちの用途(§52 C-6b)。同じ「写真を待つ」でもやることが違うので区別する。
PENDING_MODE_REPLACE = "replace"    # 既存アーティストのアー写を差し替える(B4)
PENDING_MODE_REGISTER = "register"  # 未登録の名前を新規登録する(C-6b)
_PENDING_MODES = (PENDING_MODE_REPLACE, PENDING_MODE_REGISTER)


class PendingStore:
    """userId ごとに「画像待ちの (project_id, アーティスト名, mode) + 記録時刻」を TTL 付きで保持する。

    ★B-3.1: payload を名前だけから (pid, artist) に拡張した。
      どのイベント向けの差し替えかはボタンで確定済みなので、画像を受けたら
      そのまま「更新 → その pid の 2 枚生成」まで進める。
    ★C-6b: さらに mode を足した。写真を受け取ったあとに「差し替える」のか
      「新規登録する」のかは、押されたボタンでしか区別できないため。
      既定は replace なので、既存の呼び出し(B4 の差し替え)は挙動不変。
    ★ここに入るのは「画像待ち」だけ。会話の選択状態は postback data に埋める。
    時刻(now)は呼び出し側から注入する(テスト決定性のため)。スレッド安全。
    """

    def __init__(self, ttl_seconds: int = PENDING_TTL_SECONDS):
        self._ttl = ttl_seconds
        self._data: Dict[str, Tuple[Tuple[int, str, str], float]] = {}
        self._lock = threading.Lock()

    def put(self, user_id: str, project_id: int, name: str, now: float,
            mode: str = PENDING_MODE_REPLACE) -> None:
        if mode not in _PENDING_MODES:
            raise ValueError("unknown pending mode: %r" % (mode,))
        with self._lock:
            self._data[user_id] = ((int(project_id), name, mode), now)

    def has_valid(self, user_id: str, now: float) -> bool:
        """Read-only routing check; do not consume an artist replacement photo."""
        with self._lock:
            item = self._data.get(user_id)
            return bool(item and now - item[1] <= self._ttl)

    def pop_valid(self, user_id: str, now: float) -> Optional[Tuple[int, str, str]]:
        """TTL 内の pending があれば (pid, artist, mode) を返して消費する。

        無効/期限切れは None。
        """
        with self._lock:
            item = self._data.get(user_id)
            if item is None:
                return None
            payload, created = item
            del self._data[user_id]
            if now - created > self._ttl:
                return None
            return payload

    def purge_expired(self, now: float) -> None:
        with self._lock:
            expired = [k for k, (_n, c) in self._data.items() if now - c > self._ttl]
            for k in expired:
                del self._data[k]


# プロセス内シングルトン(LINE は「同一 Bot が 1 プロセス常時起動」前提。§40 Railway 常時起動)。
pending_store = PendingStore()


# ---------------------------------------------------------------------------
# LINE I/O(素の HTTP)
# ---------------------------------------------------------------------------
def download_image(message_id: str, access_token: str, timeout: int = 30) -> Tuple[bytes, str]:
    """message content(画像バイト列)を DL し (bytes, content_type) を返す。"""
    url = LINE_CONTENT_ENDPOINT.format(message_id=message_id)
    resp = requests.get(
        url, headers={"Authorization": f"Bearer {access_token}"}, timeout=timeout
    )
    resp.raise_for_status()
    return resp.content, resp.headers.get("Content-Type", "image/jpeg")


def reply_messages(
    reply_token: str, messages: List[dict], access_token: str, timeout: int = 15
) -> None:
    """reply token で messages 配列をそのまま返信する(best-effort・例外を投げない)。

    ★push ではなく reply を使う: push は無料枠が有限、reply は無制限。
      reply token の有効期限は約 1 分なので、重い生成は先に済ませてから呼ぶこと。
    LINE の 1 リクエスト上限は 5 メッセージ。超過分は落として警告する。
    """
    if not reply_token or not messages:
        return
    from bot.image_delivery import handoff
    if len(messages) > 5:
        logger.warning("too many messages (%d); truncating to 5", len(messages))
        messages = messages[:5]
    messages = handoff(messages)
    try:
        resp = requests.post(
            LINE_REPLY_ENDPOINT,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            json={"replyToken": reply_token, "messages": messages},
            timeout=timeout,
        )
        if resp.status_code >= 300:
            logger.warning("reply failed: %s", resp.status_code)
    except Exception as e:  # 通知失敗で Webhook を落とさない
        logger.warning("reply request error: %s", e)


def reply_text(reply_token: str, text: str, access_token: str, timeout: int = 15) -> None:
    """テキスト 1 通の返信(reply_messages の薄いラッパ)。"""
    reply_messages(
        reply_token, [{"type": "text", "text": text}], access_token, timeout=timeout
    )


# ---------------------------------------------------------------------------
# 段階B B-3: イベント選択クイックリプライ / 生成画像の Storage アップロード
# ---------------------------------------------------------------------------
# LINE のクイックリプライ制約(2026 時点):
#   items <= 13 / action.label <= 20 文字 / postback data <= 300 bytes
# ★選択状態はサーバに持たず postback data に埋める(ステートレス)。
#   pending_store は「テキスト → 画像」の順待ち(既存 B4)専用のまま増やさない。
QUICKREPLY_MAX_ITEMS = 13
QUICKREPLY_LABEL_MAX = 20
POSTBACK_DATA_MAX_BYTES = 300

# postback data の書式(B-3.1: 完全ボタン対話の 4 種別)
#   evt|flow=<replace|get>|pid=<int>   … イベント選択
#   more_evt|flow=<replace|get>|page=<n> … イベント次ページ
#   art|pid=<int>|artist=<name>        … アーティスト選択(差し替え対象)
#   more_art|pid=<int>|page=<n>        … アーティスト次ページ
# ★選択状態はすべてここに埋める(サーバ側の会話ステートは増やさない)。
ACTION_EVENT = "evt"
ACTION_MORE_EVENT = "more_evt"
ACTION_ARTIST = "art"
ACTION_MORE_ARTIST = "more_art"
# 段階C C-1.1: 新規作成のイベント種別選択(§53)
ACTION_NEW_PROJECT = "newproj"
# 段階C C-2: たたき台プロジェクトの作成(§52)
ACTION_CREATE = "newproj_create"        # エコーの「この内容で作成」
ACTION_OVERWRITE = "newproj_overwrite"  # 同日の既存を上書き
ACTION_FORCE_NEW = "newproj_forcenew"   # 同日でも別で新規作成
ACTION_CANCEL = "newproj_cancel"        # やり直し / 中止(下書きを消すだけ)
_CREATE_ACTIONS = (ACTION_CREATE, ACTION_OVERWRITE, ACTION_FORCE_NEW, ACTION_CANCEL)
# 段階C C-6b: 未登録アーティストをその場で新規登録する(§52)
ACTION_REGISTER_ARTIST = "reg_art"

FLOW_REPLACE = "replace"  # アー写を差し替えてから 2 枚生成
FLOW_GET = "get"          # 写真は変えず 2 枚だけ取得
_FLOWS = (FLOW_REPLACE, FLOW_GET)


def _truncate_label(text: str, limit: int = QUICKREPLY_LABEL_MAX) -> str:
    """LINE の label 上限に丸める(超過は末尾を … にする)。"""
    s = (text or "").strip() or "(無題)"
    if len(s) <= limit:
        return s
    return s[: limit - 1] + "…"


def _truncate_utf8(text: str, budget: int) -> str:
    """UTF-8 で budget bytes 以内に収める(マルチバイトの途中で切らない)。"""
    if budget <= 0:
        return ""
    out = []
    used = 0
    for ch in text or "":
        b = len(ch.encode("utf-8"))
        if used + b > budget:
            break
        out.append(ch)
        used += b
    return "".join(out)


def build_postback_data(action: str, **fields) -> str:
    """postback data を組む。300 bytes を超えないよう最後のフィールドだけ丸める。

    例: build_postback_data("art", pid=39, artist="手羽先センセーション")
        -> "art|pid=39|artist=手羽先センセーション"
    丸め対象は可変長になりうる末尾フィールド(artist)のみ。pid / page / flow は短い。
    """
    parts = [action]
    tail_key = None
    tail_val = None
    for k, v in fields.items():
        if k == "artist":
            tail_key, tail_val = k, str(v or "")
            continue
        parts.append("%s=%s" % (k, v))
    head = "|".join(parts)
    if tail_key is None:
        return head
    head = head + "|" + tail_key + "="
    budget = POSTBACK_DATA_MAX_BYTES - len(head.encode("utf-8"))
    return head + _truncate_utf8(tail_val, budget)


def parse_postback_data(data: str) -> Optional[dict]:
    """postback data を {"action":..., ...} に戻す。不正なら None。

    pid / page は int 化する(数値でなければ不正扱い)。未知の action も None。
    """
    if not data:
        return None
    parts = data.split("|")
    action = parts[0]
    if action not in (ACTION_EVENT, ACTION_MORE_EVENT, ACTION_ARTIST,
                      ACTION_MORE_ARTIST, ACTION_NEW_PROJECT,
                      ACTION_REGISTER_ARTIST) + _CREATE_ACTIONS:
        return None
    out = {"action": action}
    for p in parts[1:]:
        if "=" not in p:
            continue
        k, v = p.split("=", 1)
        if k in ("pid", "page"):
            try:
                out[k] = int(v)
            except ValueError:
                return None
        else:
            out[k] = v

    # 種別ごとの必須フィールド検査
    if action == ACTION_EVENT:
        if "pid" not in out or out.get("flow") not in _FLOWS:
            return None
    elif action == ACTION_MORE_EVENT:
        if "page" not in out or out.get("flow") not in _FLOWS:
            return None
    elif action == ACTION_ARTIST:
        if "pid" not in out or not out.get("artist"):
            return None
    elif action == ACTION_MORE_ARTIST:
        if "pid" not in out or "page" not in out:
            return None
    elif action == ACTION_NEW_PROJECT:
        # type は services 側の EVENT_TYPES に限る。未知の値は不正扱いにする
        # (テンプレを引けないボタンを通さない)。
        if out.get("type") not in _event_type_values():
            return None
    elif action == ACTION_REGISTER_ARTIST:
        # pid と name は必須。name は grid の表記そのままでなければ意味が無い
        # (アプリ層は完全一致・§54)ので、丸めも正規化もしない。
        if "pid" not in out or not out.get("name"):
            return None
    elif action in _CREATE_ACTIONS:
        # 下書き id は必須。type が付く場合は既知の種別だけ通す。
        if not out.get("draft"):
            return None
        if "type" in out and out["type"] not in _event_type_values():
            return None
        if action == ACTION_OVERWRITE and "pid" not in out:
            return None
    return out


def _event_label(e) -> Tuple[str, str]:
    """(丸めたラベル, 丸めていない表示テキスト)を返す。"""
    date_part = e.event_date.strftime("%m/%d") if getattr(e, "event_date", None) else "日付未定"
    full = "%s %s" % (date_part, e.title)
    return (_truncate_label(full), full)


def build_event_quickreply(
    events: List[object], flow: str, page: int = 0, has_more: bool = False
) -> dict:
    """イベント選択のクイックリプライを組む(B-3.1)。

    flow="replace" … 差し替えたいイベントを選ぶ
    flow="get"     … フライヤーを出したいイベントを選ぶ
    has_more のとき末尾に【さらに前のイベントを表示】を足す。
    items は 12 件 + ページングボタン 1 = 13(LINE の上限)に収める。
    """
    items = []
    for e in events[:QUICKREPLY_MAX_ITEMS - (1 if has_more else 0)]:
        label, full = _event_label(e)
        items.append({
            "type": "action",
            "action": {
                "type": "postback",
                "label": label,
                "data": build_postback_data(ACTION_EVENT, flow=flow, pid=e.project_id),
                "displayText": full,
            },
        })
    if has_more:
        items.append({
            "type": "action",
            "action": {
                "type": "postback",
                "label": "さらに前のイベントを表示",
                "data": build_postback_data(ACTION_MORE_EVENT, flow=flow, page=int(page) + 1),
                "displayText": "さらに前のイベントを表示",
            },
        })

    prompt = (
        "どのイベントのアー写を差し替えますか?"
        if flow == FLOW_REPLACE
        else "どのイベントのフライヤーを出しますか?"
    )
    return {"type": "text", "text": prompt, "quickReply": {"items": items}}


def build_artist_quickreply(
    project_id: int, artists: List[str], page: int = 0, has_more: bool = False
) -> dict:
    """アーティスト選択のクイックリプライを組む(B-3.1)。

    has_more のとき末尾に【さらに表示】を足す(29 組など 13 を超えるイベント用)。
    """
    items = []
    for name in artists[:QUICKREPLY_MAX_ITEMS - (1 if has_more else 0)]:
        items.append({
            "type": "action",
            "action": {
                "type": "postback",
                "label": _truncate_label(name),
                "data": build_postback_data(ACTION_ARTIST, pid=project_id, artist=name),
                "displayText": name,
            },
        })
    if has_more:
        items.append({
            "type": "action",
            "action": {
                "type": "postback",
                "label": "さらに表示",
                "data": build_postback_data(
                    ACTION_MORE_ARTIST, pid=project_id, page=int(page) + 1
                ),
                "displayText": "さらに表示",
            },
        })
    return {
        "type": "text",
        "text": "どのアーティストのアー写を差し替えますか?",
        "quickReply": {"items": items},
    }


def upload_generated_png(png: bytes, project_id: int, variant: str, now: Optional[float] = None) -> Optional[str]:
    """生成 PNG を Storage に上げ、公開 URL を返す。失敗は None。

    配布セットは variant に生成IDを含め、検証したURLをそのまま返す。
    単体の旧呼び出しには従来どおり ?t=<epoch> を付ける。
    DB には何も書かない(Storage のみ)。
    """
    from database import get_image_url, upload_image_to_supabase  # 遅延 import(env 非依存維持)

    filename = "generated/%d/flyer_%s.png" % (int(project_id), variant)
    try:
        from services.image_quality import validate_output
        validate_output(png)
        saved = upload_image_to_supabase(_NamedBytesIO(png, "flyer_%s.png" % variant), filename)
        if saved != filename:
            logger.warning("generated image upload failed: %s", filename)
            return None
        url = get_image_url(saved)
        if not url:
            logger.warning("generated image url not available: %s", filename)
            return None
    except Exception as e:
        logger.warning("generated image validation/upload failed: %s", type(e).__name__)
        return None
    import re
    if re.search(r'_[0-9a-f]{32}$', variant):
        return url
    stamp = int(now if now is not None else time.time())
    sep = "&" if "?" in url else "?"
    return "%s%st=%d" % (url, sep, stamp)


def read_generated_png(url, project_id, variant):
    from services.output_integrity import read_back
    return read_back(f"generated/{int(project_id)}/flyer_{variant}.png", url)


def build_preview_png(png: bytes, max_edge: int = 240) -> bytes:
    """LINE の previewImageUrl 用に長辺 max_edge へ縮小した PNG を返す。

    preview は 1MB 目安の制約があるため、フルサイズ(数 MB)をそのまま使わない。
    縮小に失敗したら元の bytes をそのまま返す(送信を止めない)。
    """
    try:
        from PIL import Image  # 遅延 import(env 非依存維持)

        im = Image.open(io.BytesIO(png))
        im.thumbnail((max_edge, max_edge), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue()
    except Exception as e:
        logger.warning("preview downscale failed: %s: %s", type(e).__name__, e)
        return png


def build_image_message(original_url: str, preview_url: str) -> dict:
    """LINE の image message(URL は HTTPS 必須)。"""
    return {
        "type": "image",
        "originalContentUrl": original_url,
        "previewImageUrl": preview_url or original_url,
    }


# ---------------------------------------------------------------------------
# 段階B B-3: フライヤーセット(2 枚)の生成 → Storage → image message
# ---------------------------------------------------------------------------
FLYER_VARIANTS = ("grid", "tt")
_VARIANT_LABEL = {"grid": "アー写グリッド版", "tt": "タイムテーブル版"}


def _render_project_images(project_id, *, draft, retry_version=None):
    """Finish rendering both variants before exposing any URL, then verify as a batch."""
    import sys
    from bot import image_delivery
    from services import generation_service as gen, project_previews as pp

    failures = []
    originals = {}
    try:
        version, settings = pp.delivery_source(project_id)
        signature = pp.source_signature(settings)
    except Exception:
        logger.warning('Cannot read render source for project %s', project_id)
        return [], [dict(kind='project_output', reason='source_changed')]

    from services.production_layout import LayoutError
    from services.project_media import render_context
    try:
        # One pair uses one set of photo choices and storage holds. Each
        # publication check below obtains fresh evidence outside this scope.
        grid_only = settings.get('production_timetable_pending') is True or getattr(settings, 'grid_only', False)
        required = ('grid',) if grid_only else (DRAFT_VARIANTS if draft else FLYER_VARIANTS)
        with render_context(settings) as approved:
            visible = settings
            omitted = []
            if retry_version is not None:
                # Only a fresh render with fewer automatic photos may replace
                # a blocked result. Never retry a stale edit or a failed upload.
                omitted = [n for n, path in signature['photos'].items()
                           if path.startswith('artist_research/') and n not in approved]
                if version != retry_version or not omitted:
                    return [], [dict(kind='project_output', reason='source_changed')]
                visible = dict(settings, artist_photos=approved)
            elif signature['photos'] != approved:
                return [], [dict(kind='project_output', reason='source_changed', retry_version=version)]
            for variant in required:
                try:
                    if draft:
                        render = (gen.render_grid_png_for_project if variant == 'grid'
                                  else gen.render_timetable_png_for_project)
                        png = render(project_id, failures=failures)
                    else:
                        png = gen.render_flyer_png_for_project(project_id, variant=variant, failures=failures)
                    if png:
                        originals[variant] = png
                except LayoutError:
                    raise
                except Exception as exc:
                    logger.warning('Render failed for %s (%s): %s', project_id, variant, type(exc).__name__)
    except LayoutError:
        failures.append(dict(kind='project_output', reason='layout'))
        return [], failures
    except Exception:
        failures.append(dict(kind='project_output', reason='source_changed'))
        return [], failures
    if set(originals) != set(required):
        failures.append(dict(kind='project_output', reason='incomplete'))
        return [], failures

    shown = pp.source_signature(visible)
    protected = bool(shown['evidence'])

    def unchanged():
        latest, context = pp.delivery_source(project_id)
        return latest == version and pp.source_signature(context) == signature

    def current():
        return pp.sources_current(visible, shown)

    def save(images):
        published = pp.save(project_id, images, settings=settings, expected_source=version, staged=True)
        if not published:
            raise pp.OutputStorageError('画像を保存できませんでした。')
        return published

    prefix = 'draft_' if draft else ''
    names = {k: (prefix+k, prefix+k+'_preview') for k in originals}
    try:
        messages = image_delivery.stage(
            sys.modules[__name__], originals, project_id, names, current,
            automatic=protected, local=unchanged, version=version, settings=visible,
            finalize=save if not draft and not omitted and len(originals) == 2 else None)
        if omitted:
            failures.insert(0, dict(kind='project_output', reason='substitute', artists=omitted))
        return messages, failures
    except (pp.SourceChanged, image_delivery.DeliveryHeld) as exc:
        reason = 'upload_failed' if str(exc) == image_delivery.UPLOAD else 'source_changed'
    except Exception as exc:
        logger.warning('Publication stopped for %s: %s', project_id, type(exc).__name__)
        reason = 'save_failed'
    issue = dict(kind='project_output', reason=reason)
    if protected and reason == 'source_changed' and retry_version is None:
        issue['retry_version'] = version
    failures.append(issue)
    return [], failures


def _deliverable_set(project_id, *, draft):
    """Never return the first blocked pair. Try once with only valid material."""
    render = render_draft_set_for_project if draft else render_flyer_set_for_project
    messages, failures = render(project_id)
    if not messages:
        for failure in failures:
            if failure.get('reason') == 'source_changed' and failure.get('retry_version'):
                return _render_project_images(project_id, draft=draft, retry_version=failure['retry_version'])
    return messages, failures


def render_flyer_set_for_project(project_id: int) -> Tuple[List[dict], List[dict]]:
    return _render_project_images(project_id, draft=False)


DRAFT_VARIANTS = ("tt", "grid")
_DRAFT_VARIANT_LABEL = {"tt": "タイムテーブル", "grid": "アー写グリッド"}


def render_draft_set_for_project(project_id: int) -> Tuple[List[dict], List[dict]]:
    return _render_project_images(project_id, draft=True)


# #4 案2: アー写グリッドに未登録の名前があったときの案内。
# 「取得に失敗した(= 反映待ちかもしれない)」とは原因も対処も違うので、
# 同じ括弧にまとめず別の段落として出す。
UNREGISTERED_ARTIST_KIND = "artist_not_registered"


QUICKREPLY_LABEL_SUFFIX = " を登録"


def build_register_quickreply_items(failures: List[dict],
                                    project_id: Optional[int]) -> List[dict]:
    """未登録アーティストごとに「◯◯ を登録」ボタンを組む(C-6b)。

    ★data の name は grid の表記そのまま(完全一致・§54)。build_postback_data は
      末尾フィールドを丸めるが、丸め対象は "artist" だけなので name は切られない。
      それでも 300 bytes を超えるとボタン自体が無効になるため、超える名前は
      ボタンを出さない(通知テキストは出るので、そちらから手動で辿れる)。
    LINE の quick reply は 13 件までなので、多いときは先頭 12 件に絞る。
    """
    if project_id is None:
        return []
    names = []
    for f in failures or []:
        if f.get("kind") != UNREGISTERED_ARTIST_KIND:
            continue
        name = f.get("name")
        if name and name not in names:
            names.append(name)
    if not names:
        return []

    items = []
    for name in names[:QUICKREPLY_MAX_ITEMS - 1]:
        data = build_postback_data(ACTION_REGISTER_ARTIST, pid=project_id, name=name)
        if len(data.encode("utf-8")) > POSTBACK_DATA_MAX_BYTES:
            # 名前が長すぎてボタンにできない。黙って壊れたボタンを出すより出さない。
            logger.warning("register button skipped (postback too long): name=%r", name)
            continue
        items.append({
            "type": "action",
            "action": {
                "type": "postback",
                "label": _truncate_label(name + QUICKREPLY_LABEL_SUFFIX),
                "data": data,
                "displayText": name + QUICKREPLY_LABEL_SUFFIX,
            },
        })
    return items


def build_failure_message(failures: List[dict],
                          project_id: Optional[int] = None) -> Optional[dict]:
    """素材の警告文に、未登録アーティストの登録ボタンを添えたメッセージを組む。

    警告が無ければ None。project_id が無い / 名前が長すぎる場合はボタン無しの
    ただのテキストになる(文面だけでも次にやることは分かる)。
    """
    notice = build_failure_notice(failures)
    if not notice:
        return None
    message = {"type": "text", "text": notice}
    items = build_register_quickreply_items(failures, project_id)
    if items:
        message["quickReply"] = {"items": items}
    return message


def build_failure_notice(failures: List[dict]) -> Optional[str]:
    """素材取得に失敗した一覧を人間向けの 1 通にまとめる。無ければ None。

    §5 の構造化エントリ {"kind","name","url","reason"} を前提にする。
    2 枚は送ったうえで添える警告なので、断定せず「反映待ちの可能性」に留める。

    #4: kind="artist_not_registered"(アー写グリッドの名前が artists に無い)は
    取得失敗ではないので別の段落にする。グリッド上は黒いプレースホルダで
    見えている状態なので、やることは「新規登録」だと伝える。
    """
    if not failures:
        return None
    photos, others, unregistered, mismatch = [], [], [], []
    for f in failures:
        kind = f.get("kind")
        if kind == "artist_photo":
            name = f.get("name")
            if name and f.get('reason') == 'storage_hash_mismatch':
                if name not in mismatch:
                    mismatch.append(name)
            elif name and name not in photos:
                photos.append(name)
        elif kind == "flyer_bg":
            others.append("背景画像")
        elif kind == "flyer_logo":
            others.append("ロゴ画像")
        elif kind == UNREGISTERED_ARTIST_KIND:
            name = f.get("name")
            if name and name not in unregistered:
                unregistered.append(name)

    blocks = []
    for failure in failures:
        if failure.get('kind') == 'project_output':
            from bot import image_delivery
            blocks.append({
                'source_changed': image_delivery.RECHECK,
                'substitute': ('アー写の最新の利用条件・取得状況を確認できず、次の出演者だけを代替表示にして作り直しました。'
                               + ' / '.join(failure.get('artists', [])) + '。保存済みの公演は変更していません。'),
                'upload_failed': image_delivery.UPLOAD,
                'incomplete': '画像が揃わなかったため、配布を中止しました。',
                'layout': '文字の重なりや配置を確認できなかったため、配布を中止しました。',
            }.get(failure.get('reason'), '画像を保存できなかったため、配布を中止しました。'))
            break

    if mismatch:
        blocks.append('保存済みのアー写と取得内容が一致しないため代替表示にしました。再取得してください。\n'
                      + ' / '.join(mismatch))
    parts = []
    if photos:
        parts.append("アー写: " + " / ".join(photos))
    for o in dict.fromkeys(others):
        parts.append(o)
    if parts:
        blocks.append(
            "※ 一部の素材を取得できませんでした(" + " , ".join(parts) + ")。\n"
            "アップロード直後で反映待ちの可能性があります。少し待ってからもう一度お試しください。"
        )

    if unregistered:
        blocks.append(
            "※ " + " / ".join(unregistered) + " はアー写未登録です"
            "(グリッドでは黒い枠で表示されています)。\n"
            "下のボタンから登録できます。"
        )

    if not blocks:
        return None
    return "\n\n".join(blocks)


# ---------------------------------------------------------------------------
# アー写更新(既存 service へ委譲。DB/画像 import はここで遅延)
# ---------------------------------------------------------------------------
def _ext_from_content_type(content_type: str) -> str:
    ct = (content_type or "").lower()
    if "png" in ct:
        return ".png"
    if "webp" in ct:
        return ".webp"
    return ".jpg"


class _NamedBytesIO(io.BytesIO):
    """artist_service._upload_image が参照する `.name`(拡張子判定用)を持つ BytesIO。

    素の io.BytesIO は属性代入不可なため薄い subclass を用意する。upload_image_to_supabase は
    `.getvalue()` を使うので BytesIO 互換で足りる。
    """

    def __init__(self, data: bytes, name: str):
        super().__init__(data)
        self.name = name


def update_artist_photo(name: str, image_bytes: bytes, content_type: str) -> Tuple[bool, str]:
    """名前でアーティストを特定し画像のみ差し替える。既存 service に委譲。

    戻り値: (成功か, 返信メッセージ)。
    """
    from services import artist_service  # 遅延 import(bot.main を env 非依存に保つ)

    artists = artist_service.get_artists_by_names([name])
    matched = artists[0] if artists else None
    if matched is None:
        return (False, f"「{name}」が見つかりません")

    ext = _ext_from_content_type(content_type)
    file_obj = _NamedBytesIO(image_bytes, f"line_upload{ext}")
    # name は既存名をそのまま渡す(画像のみ差し替え。§40)。
    updated = artist_service.update_artist(matched.id, name=matched.name, image_file=file_obj)
    if updated is None:
        return (False, f"「{matched.name}」の更新に失敗しました")
    return (True, f"{matched.name} のアー写を更新しました")


# ---------------------------------------------------------------------------
# Webhook 処理
# ---------------------------------------------------------------------------
def _source_group_id(source: dict) -> Optional[str]:
    if source.get("type") != "group":
        return None
    return source.get("groupId")


def _passes_group_guard(group_id: Optional[str], config: BotConfig) -> bool:
    """グループ発かどうかだけを見る。DM / ルームは従来どおり不可。

    ★B-4: 静的許可リスト(ALLOWED_GROUP_IDS)によるゲートは撤去した。
      どのグループが使えるかは activation_service(オーナーが「起動」と送ったか)が決める。
      env ALLOWED_GROUP_IDS は互換のため BotConfig に残すが、もう判定には使わない。
    """
    return group_id is not None


_USAGE_TEXT = (
    "使い方(名前の入力は不要です):\n"
    "・新しいイベントを作る → 「新規作成」とメンションしてください\n"
    "・アー写を差し替える → 「アー写変更」とメンションしてください\n"
    "・最新のフライヤーだけ欲しい → 「フライヤー」とメンションしてください\n"
    "・オーナーの個人トークでは「AIおまかせ制作」「プロジェクト更新」「画像からフライヤー」も使えます\n"
    "そのあとはボタンで選べます。"
)


def _handle_member_left(event: dict, group_id: Optional[str], reply_token: str,
                        config: BotConfig) -> None:
    """オーナーが退会したら、そのグループを無効化して停止を通知する(B-4)。

    オーナー以外の退会は何もしない。既に無効なグループでも何もしない
    (無効化済みに対して停止文言を出すとノイズになる)。
    ★オーナーが再参加しても自動では再有効化しない。再開はオーナーの「起動」で行う。
    """
    members = ((event.get("left") or {}).get("members")) or []
    left_ids = {m.get("userId") for m in members if isinstance(m, dict)}
    if not (left_ids & set(config.owner_user_ids)):
        return  # 退会したのはオーナーではない
    if not _is_group_active(group_id):
        return  # もともと無効
    _deactivate_group(group_id)
    logger.info("group deactivated by owner leave: %s", group_id)
    reply_text(reply_token, MSG_OWNER_LEFT, config.channel_access_token)


def _is_group_active(group_id: Optional[str]) -> bool:
    """グループが起動済みか(activation_service への薄いラッパ)。

    遅延 import で bot.main を env 非依存に保つ。Storage 障害でも webhook を落とさない。
    """
    if not group_id:
        return False
    try:
        from services import activation_service

        return activation_service.is_group_active(group_id)
    except Exception as e:
        logger.error("activation lookup failed: %s", e, exc_info=True)
        return False  # 判定不能なら「無効」に倒す(勝手に使えてしまうより安全)


def _activate_group(group_id: str, user_id: Optional[str]) -> None:
    try:
        from services import activation_service

        activation_service.activate_group(group_id, user_id)
    except Exception as e:
        logger.error("activate failed: %s", e, exc_info=True)


def _deactivate_group(group_id: str) -> None:
    try:
        from services import activation_service

        activation_service.deactivate_group(group_id)
    except Exception as e:
        logger.error("deactivate failed: %s", e, exc_info=True)


def _is_owner(user_id: Optional[str], config: BotConfig) -> bool:
    """送信者がオーナー(OWNER_USER_IDS に含まれる)か。"""
    return bool(user_id) and user_id in config.owner_user_ids


def _is_activation_request(text: str) -> bool:
    """メンション除去後テキストが「起動」の合図を含むか。"""
    if not text:
        return False
    s = text.replace("　", " ")
    return any(m in s for m in _ACTIVATE_MARKERS)


def _event_type_values() -> tuple:
    """services 側が認める種別の値。services が読めない環境でも落とさない。"""
    try:
        from services import event_intake

        return tuple(event_intake.EVENT_TYPES)
    except Exception as e:
        logger.error("event type lookup failed: %s", e, exc_info=True)
        return ()


MSG_ASK_EVENT_TYPE = "イベントの種類はどちらですか?"

_EVENT_TYPE_BUTTONS = (
    ("girls", "ガールズイベント"),
    ("mens", "メンズイベント"),
)


def build_event_type_quickreply() -> dict:
    """新規作成の入口で出すイベント種別のクイックリプライ(C-1.1)。

    ボタンの文言は「ガールズイベント」等だが、これは記入テンプレの見出しを
    含まないので、埋めテンプレ判定(looks_like_filled_template)には掛からない。
    """
    items = [{
        "type": "action",
        "action": {
            "type": "postback",
            "label": label,
            "data": build_postback_data(ACTION_NEW_PROJECT, type=value),
            "displayText": label,
        },
    } for value, label in _EVENT_TYPE_BUTTONS]
    return {"type": "text", "text": MSG_ASK_EVENT_TYPE,
            "quickReply": {"items": items}}


def _reply_event_type_choices(reply_token: str, config: BotConfig) -> None:
    reply_messages(reply_token, [build_event_type_quickreply()],
                   config.channel_access_token)


def _is_intake_request(text: str) -> bool:
    """メンション除去後テキストが「新規作成」の合図を含むか(C-1)。"""
    if not text:
        return False
    s = text.replace("　", " ")
    return any(m in s for m in _INTAKE_MARKERS)


def _looks_like_filled_intake(text: str) -> bool:
    """埋めて返ってきた記入テンプレか(ステートレス判定・C-1)。

    pending を持たないので本文のセクション見出しだけで判定する。判定ロジックは
    services 側(3層規律)。services が読めない環境でも webhook は落とさない。
    """
    try:
        from services import event_intake

        return event_intake.looks_like_filled_template(text)
    except Exception as e:
        logger.error("intake shape check failed: %s", e, exc_info=True)
        return False


def _reply_intake_template(event_type: str, reply_token: str,
                           config: BotConfig) -> None:
    """選ばれた種別の記入テンプレを返信する(C-1.1 (A))。

    テンプレ先頭には【イベント種別】行が入っており、ユーザーが埋めて返信した
    本文にもそれが残るので、pending を持たずに種別を復元できる。
    """
    try:
        from services import event_intake

        template = event_intake.get_intake_template(event_type)
    except Exception as e:
        logger.error("intake template unavailable: %s", e, exc_info=True)
        reply_text(reply_token, MSG_INTAKE_FAILED, config.channel_access_token)
        return
    if not template:
        logger.error("no intake template for event_type=%r", event_type)
        reply_text(reply_token, MSG_INTAKE_FAILED, config.channel_access_token)
        return
    reply_text(reply_token, template, config.channel_access_token)


def _parse_intake_and_reply(text: str, reply_token: str, config: BotConfig, owner=None) -> None:
    """記入テンプレを解析してエコー確認を返す。★別スレッドから呼ばれる想定。

    LLM 呼び出しは数秒かかるので callback を待たせない(reply token は約 1 分有効)。
    例外は握って必ず何かを返す(無反応が一番困るため)。
    ★C-1 は DB に一切書き込まない。作成は C-2。
    """
    try:
        from services import event_intake

        parsed = event_intake.parse_event_template(text)
        if not parsed.get("ok"):
            reason = parsed.get("reason")
            if reason == event_intake.REASON_NO_API_KEY:
                reply_text(reply_token, MSG_INTAKE_NO_API_KEY, config.channel_access_token)
            else:
                logger.warning("intake parse failed: reason=%s", reason)
                reply_text(reply_token, MSG_INTAKE_FAILED, config.channel_access_token)
            return

        ok, missing = event_intake.validate_intake(parsed)
        if not ok:
            reply_text(
                reply_token,
                build_intake_missing_message(missing),
                config.channel_access_token,
            )
            return

        # C-2: 解析結果を Storage に取り置き、postback には id だけを載せる
        # (postback data は 300 bytes しか無く、解析結果は載らない)。
        from services import intake_draft_store

        data = parsed.get("data") or {}
        from services import artist_automation as auto
        note = ""
        if owner and _is_owner(owner, config) and auto.enabled():
            note = auto.research(data, text)
        draft_id = intake_draft_store.save_draft(data)
        echo = event_intake.format_intake_echo(parsed)
        if note:
            echo += "\n" + note + "\n作成ボタンで新規登録に進みます。確認済みの宣材は保存後に登録します。"
            if auto.remaining_names(data) or auto.retryable_names(data):
                echo += "\n追加調査は作成後に「案件 #番号」で開き、調査コマンドを送ってください。"
        if not draft_id:
            # 取り置きに失敗したらボタンを出さない(押しても作れないボタンを出さない)
            logger.error("intake draft could not be saved; replying echo only")
            reply_text(reply_token, echo, config.channel_access_token)
            return

        msgs = [build_intake_echo_message(echo, draft_id, data.get("event_type"))]
        if note:
            from bot.auto_production import _push
            if _push(owner, msgs, config):
                return
            logger.warning("intake review push failed; trying reply")
        reply_messages(reply_token, msgs, config.channel_access_token)
    except Exception as e:
        logger.error("intake parse crashed: %s", e, exc_info=True)
        try:
            reply_text(reply_token, MSG_INTAKE_FAILED, config.channel_access_token)
        except Exception:
            logger.error("intake failure reply also failed", exc_info=True)


def build_intake_echo_message(echo: str, draft_id: str, event_type=None) -> dict:
    """エコー本文に作成ボタンを付けたメッセージを組む(C-2)。

    種別が分かっていれば [この内容で作成][やり直し]。
    分からなければ種別を確定しながら作れるよう
    [ガールズで作成][メンズで作成][やり直し] にする(§52 の安全弁)。
    """
    known = event_type in _event_type_values()
    items = []
    if known:
        items.append({"type": "action", "action": {
            "type": "postback", "label": "この内容で作成",
            "data": build_postback_data(ACTION_CREATE, draft=draft_id),
            "displayText": "この内容で作成"}})
    else:
        for value, label in _EVENT_TYPE_BUTTONS:
            items.append({"type": "action", "action": {
                "type": "postback", "label": "%sで作成" % label.replace("イベント", ""),
                "data": build_postback_data(ACTION_CREATE, type=value, draft=draft_id),
                "displayText": "%sで作成" % label.replace("イベント", "")}})
    items.append({"type": "action", "action": {
        "type": "postback", "label": "やり直し",
        "data": build_postback_data(ACTION_CANCEL, draft=draft_id),
        "displayText": "やり直し"}})
    return {"type": "text", "text": echo, "quickReply": {"items": items}}


def _create_and_reply(draft_id: str, reply_token: str, config: BotConfig,
                      event_type=None, overwrite_project_id=None,
                      skip_duplicate_check: bool = False, owner=None) -> None:
    """下書きからプロジェクトを作り、たたき台 2 枚を返す。★別スレッドから呼ばれる想定。

    作成 + 画像生成で数十秒かかりうるので callback を待たせない。
    例外は握って必ず何かを返す(無反応が一番困るため)。
    """
    try:
        from services import intake_creation, intake_draft_store

        data = intake_draft_store.load_draft(draft_id)
        if not data:
            reply_text(reply_token, MSG_DRAFT_EXPIRED, config.channel_access_token)
            return

        from services import artist_automation as auto
        data.pop("_research_settings", None)
        automatic = (owner and _is_owner(owner, config) and auto.enabled()
                     and overwrite_project_id is None and auto.META in data)
        # The duplicate prompt only carries a draft id. Persist the decision
        # itself, including its origin, even if the inferred value was identical.
        selected = event_type in auto.LABEL
        if selected:
            data.update(event_type=event_type, _event_type_source="explicit")

        # 日付重複: まだ聞いていなければ先に 3 択を出す(この時点では作らない)
        if overwrite_project_id is None and not skip_duplicate_check:
            found = intake_creation.find_projects_by_event_date(data.get("event_date"))
            if found:
                # Keep a manual category choice across the duplicate-date prompt.
                if selected:
                    revised = intake_draft_store.save_draft(data)
                    if not revised:
                        reply_text(reply_token, MSG_CREATE_FAILED, config.channel_access_token)
                        return
                    intake_draft_store.delete_draft(draft_id)
                    draft_id = revised
                reply_messages(reply_token,
                               [build_duplicate_prompt(found, draft_id)],
                               config.channel_access_token)
                return

        if automatic:
            auto.prepare(data, data["artists"], data.setdefault("_research_settings", {}))
        pid = intake_creation.create_project_from_intake(
            data, event_type=event_type, overwrite_project_id=overwrite_project_id)
        if pid is None:
            reply_text(reply_token, MSG_CREATE_FAILED, config.channel_access_token)
            return

        # 作成できたので下書きは役目を終える(失敗しても TTL で消える)
        intake_draft_store.delete_draft(draft_id)

        report = auto.finish(data["_research_settings"], data["artists"]) if automatic else ""
        messages, failures = _deliverable_set(pid, draft=True)
        notice = build_created_notice(
            pid,
            artists=len(data.get("artists") or []),
            rows=len(intake_creation.build_rows_from_intake(data)),
            overwritten=overwrite_project_id is not None,
        )
        if automatic:
            from bot.auto_production import _push
            notice = f"案件 #{pid} を作成しました（出演者 {len(data['artists'])}組）。"
            if report:
                notice += "\n" + report
            if failures:
                notice += "\n" + (build_failure_notice(failures) or "画像の一部を確認してください。")[:650]
            if not _push(owner, messages + [dict(type="text",text=notice)], config):
                logger.warning("intake result push failed: pid=%s", pid)
                try:
                    reply_text(reply_token, notice, config.channel_access_token)
                except Exception:
                    logger.warning("intake saved but delivery unavailable: pid=%s", pid)
            return
        messages = messages + [{"type": "text", "text": notice}]
        # 未登録アーティストにはその場で登録できるボタンを付ける(C-6b)
        warn = build_failure_message(failures, pid)
        if warn:
            messages.append(warn)
        reply_messages(reply_token, messages, config.channel_access_token)
    except Exception as e:
        logger.error("intake creation crashed: draft=%s: %s", draft_id, e, exc_info=True)
        try:
            reply_text(reply_token, MSG_CREATE_FAILED, config.channel_access_token)
        except Exception:
            logger.error("creation failure reply also failed", exc_info=True)


def _spawn_creation(draft_id: str, reply_token: str, config: BotConfig,
                    **kwargs) -> threading.Thread:
    """作成を daemon thread に逃がして即座に戻る(callback は 200 をすぐ返す)。"""
    t = threading.Thread(
        target=_create_and_reply,
        args=(draft_id, reply_token, config),
        kwargs=kwargs,
        daemon=True,
        name="intake-create",
    )
    t.start()
    return t


def _cancel_draft(draft_id: str, reply_token: str, config: BotConfig) -> None:
    """やり直し / 中止。★消すのは Storage の下書きだけで DB には触らない。"""
    try:
        from services import intake_draft_store

        intake_draft_store.delete_draft(draft_id)
    except Exception as e:
        logger.error("draft cancel failed: %s", e, exc_info=True)
    reply_text(reply_token, MSG_CANCELLED, config.channel_access_token)


def _spawn_intake_parse(text: str, reply_token: str,
                        config: BotConfig, owner=None) -> threading.Thread:
    """テンプレ解析を daemon thread に逃がして即座に戻る(callback は 200 をすぐ返す)。"""
    t = threading.Thread(
        target=_parse_intake_and_reply,
        args=(text, reply_token, config),
        kwargs={"owner":owner} if owner else {},
        daemon=True,
        name="intake-parse",
    )
    t.start()
    return t


def _detect_flow(text: str) -> Optional[str]:
    """メンション除去後テキストから flow を判定する。合図が無ければ None。

    ★B-3.1: アーティスト名はここでは読まない(完全ボタン対話)。
      差し替え(REPLACE)を先に判定する。「アー写更新」は差し替え側の合図。
    """
    if not text:
        return None
    s = text.replace("　", " ")
    if any(m in s for m in _REPLACE_MARKERS):
        return FLOW_REPLACE
    if any(m in s for m in _GET_MARKERS):
        return FLOW_GET
    return None


def _reply_event_page(reply_token: str, flow: str, page: int, config: BotConfig) -> None:
    """イベント選択ボタンの page ページ目を返す。0 件ならその旨。"""
    from services import event_service  # 遅延 import(bot.main を env 非依存に保つ)

    try:
        events, has_more = event_service.list_recent_events(page=page)
    except Exception as e:
        logger.error("event listing failed: %s", e, exc_info=True)
        events, has_more = [], False

    if not events:
        reply_text(reply_token, "対象のイベントが見つかりませんでした。",
                   config.channel_access_token)
        return
    reply_messages(
        reply_token,
        [build_event_quickreply(events, flow, page=page, has_more=has_more)],
        config.channel_access_token,
    )


def _reply_artist_page(reply_token: str, project_id: int, page: int,
                       config: BotConfig) -> None:
    """アーティスト選択ボタンの page ページ目を返す。0 件ならその旨。"""
    from services import event_service  # 遅延 import

    try:
        artists, has_more = event_service.list_event_artists(project_id, page=page)
    except Exception as e:
        logger.error("artist listing failed: pid=%s: %s", project_id, e, exc_info=True)
        artists, has_more = [], False

    if not artists:
        reply_text(reply_token, "このイベントには出演アーティストが登録されていません。",
                   config.channel_access_token)
        return
    reply_messages(
        reply_token,
        [build_artist_quickreply(project_id, artists, page=page, has_more=has_more)],
        config.channel_access_token,
    )


def _handle_postback(parsed: dict, reply_token: str, user_id: Optional[str],
                     config: BotConfig) -> None:
    """postback の 4 種別を捌く(B-3.1)。"""
    action = parsed.get("action")

    if action == ACTION_EVENT:
        if parsed.get("flow") == FLOW_GET:
            # 写真は変えず 2 枚だけ生成 → 別スレッド(callback は 200 を即返す)
            _spawn_regeneration(parsed["pid"], reply_token, config)
        else:
            _reply_artist_page(reply_token, parsed["pid"], page=0, config=config)
        return

    if action == ACTION_NEW_PROJECT:
        _reply_intake_template(parsed["type"], reply_token, config)
        return

    # --- C-2: たたき台の作成系(いずれも重いので背景スレッドへ) ---
    if action == ACTION_CANCEL:
        _cancel_draft(parsed["draft"], reply_token, config)
        return
    dm = user_id[3:] if user_id and user_id.startswith("dm:") else None
    extra = {"owner": dm} if dm and _is_owner(dm, config) and os.getenv("LINE_ARTIST_AUTOMATION") == "1" else {}
    if action == ACTION_CREATE:
        _spawn_creation(parsed["draft"], reply_token, config,
                        event_type=parsed.get("type"), **extra)
        return
    if action == ACTION_OVERWRITE:
        _spawn_creation(parsed["draft"], reply_token, config,
                        overwrite_project_id=parsed["pid"])
        return
    if action == ACTION_FORCE_NEW:
        _spawn_creation(parsed["draft"], reply_token, config,
                        skip_duplicate_check=True, **extra)
        return

    if action == ACTION_MORE_EVENT:
        _reply_event_page(reply_token, parsed["flow"], page=parsed["page"], config=config)
        return

    if action == ACTION_MORE_ARTIST:
        _reply_artist_page(reply_token, parsed["pid"], page=parsed["page"], config=config)
        return

    if action == ACTION_REGISTER_ARTIST:
        if not user_id:
            return  # pending は userId 単位。取れないなら写真待ちに入れない
        name = parsed["name"]
        pending_store.put(user_id, parsed["pid"], name, time.time(),
                          mode=PENDING_MODE_REGISTER)
        reply_text(
            reply_token,
            "「%s」のアー写を送ってください(5分以内)。" % name,
            config.channel_access_token,
        )
        return

    if action == ACTION_ARTIST:
        if not user_id:
            return  # pending は userId 単位。取れないなら写真待ちに入れない
        artist = parsed["artist"]
        pending_store.put(user_id, parsed["pid"], artist, time.time(),
                          mode=PENDING_MODE_REPLACE)
        reply_text(
            reply_token,
            "「%s」の新しい画像を送ってください(5分以内)。" % artist,
            config.channel_access_token,
        )
        return


def _update_photo_and_reply(project_id: int, artist: str, message_id: str,
                            reply_token: str, config: BotConfig) -> None:
    """画像 DL → アー写更新 → 2 枚生成 を 1 回の reply にまとめて返す。

    ★別スレッドから呼ばれる想定。DB 書き込みは既存 B4 の update_artist_photo だけ。
    例外は握って必ず何かを返す(無反応が一番困るため)。
    """
    try:
        image_bytes, content_type = download_image(message_id, config.channel_access_token)
    except Exception as e:
        logger.warning("image download failed: %s", e)
        reply_text(reply_token, "画像の取得に失敗しました。", config.channel_access_token)
        return

    try:
        ok, reply = update_artist_photo(artist, image_bytes, content_type)
    except Exception as e:
        logger.error("update_artist_photo failed: %s", e, exc_info=True)
        ok, reply = False, "「%s」の更新に失敗しました" % artist

    if not ok:
        reply_text(reply_token, reply, config.channel_access_token)
        return

    # 更新できたら、そのまま選択済みイベントの 2 枚を作って同じ reply にまとめる。
    try:
        images, failures = _deliverable_set(project_id, draft=False)
    except Exception as e:
        logger.error("regenerate after update failed: pid=%s: %s", project_id, e, exc_info=True)
        images, failures = [], []

    messages: List[dict] = [{"type": "text", "text": reply}]
    if images:
        messages.extend(images)
        notice = build_failure_notice(failures)
        if notice:
            messages.append({"type": "text", "text": notice})
    else:
        messages.append({
            "type": "text",
            "text": build_failure_notice(failures) or "画像の再生成に失敗しました(アー写の更新は完了しています)。",
        })
    reply_messages(reply_token, messages, config.channel_access_token)


def register_artist_with_photo(name: str, image_bytes: bytes,
                               content_type: str) -> Tuple[bool, str]:
    """名前と画像で新規アーティストを作る。既存 service に委譲(C-6b)。

    ★DB 書き込みはこの create_artist だけ。名前は grid の表記そのまま渡す
      (アプリ層は完全一致・§54。正規化すると grid と結びつかなくなる)。
    戻り値: (成功か, 返信メッセージ)。
    """
    from services import artist_service  # 遅延 import(bot.main を env 非依存に保つ)

    ext = _ext_from_content_type(content_type)
    file_obj = _NamedBytesIO(image_bytes, f"line_upload{ext}")
    view, status = artist_service.create_artist(name, image_file=file_obj)

    if view is None or status == "error":
        return (False, f"「{name}」の登録に失敗しました")
    if status == "exists":
        # 既に生存中のレコードがある = 名前は登録済み。画像は差し替えられていない。
        return (False,
                f"「{name}」は既に登録済みです。"
                "アー写を変えるなら「アー写変更」とメンションしてください。")
    label = "登録しました" if status == "created" else "登録しました(復元)"
    return (True, f"{view.name} を{label}")


def _register_artist_and_reply(project_id: int, artist: str, message_id: str,
                               reply_token: str, config: BotConfig) -> None:
    """画像 DL → 新規登録 → 元プロジェクトのたたき台を作り直して返す(C-6b)。

    ★別スレッドから呼ばれる想定。DB 書き込みは create_artist だけ。
    例外は握って必ず何かを返す(無反応が一番困るため)。
    """
    try:
        image_bytes, content_type = download_image(message_id, config.channel_access_token)
    except Exception as e:
        logger.warning("image download failed: %s", e)
        reply_text(reply_token, "画像の取得に失敗しました。", config.channel_access_token)
        return

    try:
        ok, reply = register_artist_with_photo(artist, image_bytes, content_type)
    except Exception as e:
        logger.error("register_artist failed: name=%r: %s", artist, e, exc_info=True)
        ok, reply = False, "「%s」の登録に失敗しました" % artist

    if not ok:
        reply_text(reply_token, reply, config.channel_access_token)
        return

    # 登録できたら、そのイベントのたたき台を作り直す(黒枠が実写真に変わる)。
    try:
        images, failures = _deliverable_set(project_id, draft=True)
    except Exception as e:
        logger.error("regenerate after register failed: pid=%s: %s",
                     project_id, e, exc_info=True)
        images, failures = [], []

    messages: List[dict] = [{"type": "text", "text": reply}]
    if images:
        messages.extend(images)
        # まだ未登録が残っていれば、その分のボタンを続けて出す
        warn = build_failure_message(failures, project_id)
        if warn:
            messages.append(warn)
    else:
        messages.append({
            "type": "text",
            "text": build_failure_notice(failures) or "画像の再生成に失敗しました(アー写の登録は完了しています)。",
        })
    reply_messages(reply_token, messages, config.channel_access_token)


def _spawn_artist_registration(project_id: int, artist: str, message_id: str,
                               reply_token: str, config: BotConfig) -> threading.Thread:
    """新規登録 + 再生成を daemon thread に逃がして即座に戻る。"""
    t = threading.Thread(
        target=_register_artist_and_reply,
        args=(project_id, artist, message_id, reply_token, config),
        daemon=True,
        name="artist-register-%s" % project_id,
    )
    t.start()
    return t


def _spawn_photo_update(project_id: int, artist: str, message_id: str,
                        reply_token: str, config: BotConfig) -> threading.Thread:
    """写真更新 + 再生成を daemon thread に逃がして即座に戻る。"""
    t = threading.Thread(
        target=_update_photo_and_reply,
        args=(project_id, artist, message_id, reply_token, config),
        daemon=True,
        name="photo-update-%s" % project_id,
    )
    t.start()
    return t


def _regenerate_and_reply(project_id: int, reply_token: str,
                          config: BotConfig) -> None:
    """フライヤー 2 枚を生成して reply する。★別スレッドから呼ばれる想定。

    生成は数十秒かかりうるので callback を待たせない。reply token は約 1 分有効なので
    その範囲で返す。例外は握って必ず何かを返す(無反応が一番困るため)。
    """
    try:
        messages, failures = _deliverable_set(project_id, draft=False)
    except Exception as e:
        logger.error("regenerate failed: pid=%s: %s", project_id, e, exc_info=True)
        reply_text(reply_token, "画像の生成に失敗しました。", config.channel_access_token)
        return

    if not messages:
        reply_text(
            reply_token,
            build_failure_notice(failures) or "このイベントの画像を生成できませんでした(出演者やタイムテーブルの設定をご確認ください)。",
            config.channel_access_token,
        )
        return

    notice = build_failure_notice(failures)
    if notice:
        messages = messages + [{"type": "text", "text": notice}]
    reply_messages(reply_token, messages, config.channel_access_token)


def _spawn_regeneration(project_id: int, reply_token: str,
                        config: BotConfig) -> threading.Thread:
    """再生成を daemon thread に逃がして即座に戻る(callback は 200 をすぐ返す)。"""
    t = threading.Thread(
        target=_regenerate_and_reply,
        args=(project_id, reply_token, config),
        daemon=True,
        name="flyer-regen-%s" % project_id,
    )
    t.start()
    return t


def handle_event(event: dict, config: BotConfig) -> None:
    """1 イベントを処理する。ガード非通過は静かに無視(reply しない)。"""
    event_type = event.get("type")
    if event_type not in ("message", "postback", "memberLeft", "leave", "join"):
        return
    source = event.get("source") or {}
    message = event.get("message") or {}
    reply_token = event.get("replyToken", "")

    group_id = _source_group_id(source)
    user_id = source.get("userId")

    # Private test conversations are owner-only. All ordinary group guards remain.
    direct = source.get("type") == "user" and _is_owner(user_id, config)
    if direct:
        if event_type not in ("message", "postback"):
            return
    elif not _passes_group_guard(group_id, config):
        return
    # Keep private image-wait state separate from the owner's group requests.
    pending_user = "dm:" + user_id if direct else user_id

    if direct:
        from bot import production_chat
        if production_chat.handle(event, config):
            pending_store.pop_valid(pending_user, time.time())
            return

    # Existing-project edits use exactly the ordinary owner/group authorization.
    if event_type in ("message", "postback") and (direct or _is_group_active(group_id)):
        from bot import comingsoon
        if event_type == "postback":
            if comingsoon.handle(event, config):
                return
        elif message.get("type") == "text":
            mentions = ((message.get("mention") or {}).get("mentionees")) or []
            if direct or is_self_mentioned(mentions):
                if comingsoon.handle(event, config, strip_self_mentions(message.get("text", ""), mentions)):
                    return

    if direct:
        from bot import free_flyer
        if free_flyer.handle(event, config):
            pending_store.pop_valid(pending_user, time.time())
            return
        from bot import artist_crop
        if artist_crop.handle(event, config):
            return
        from bot import auto_production
        if auto_production.handle(event, config):
            # Do not carry an older photo-replacement request across AI production.
            pending_store.pop_valid(pending_user, time.time())
            return

    # --- B-4: メンバー/ボット自身の出入り ---
    if event_type == "memberLeft":
        _handle_member_left(event, group_id, reply_token, config)
        return
    if event_type == "leave":
        # Bot 自身が退出 / kick された。もう発言できないので静かに掃除するだけ。
        logger.info("bot left group: %s", group_id)
        _deactivate_group(group_id)
        return
    if event_type == "join":
        # Bot が追加された。★デフォルト無効なので何もしない(オーナーの「起動」待ち)。
        logger.info("bot joined group: %s (inactive until owner activates)", group_id)
        return

    # --- postback(ボタン)---
    # ボタンはメンション起動フローの続きなので、ここではメンションを要求しない
    # (グループ許可リストのガードは上で通過済み)。
    if event_type == "postback":
        # B-4: ボタンは有効グループにしか出さないが、念のため再チェックする
        # (古いボタンを無効化後に押された場合など)。
        if not direct and not _is_group_active(group_id):
            reply_text(reply_token, MSG_NOT_ACTIVATED, config.channel_access_token)
            return
        parsed = parse_postback_data(((event.get("postback") or {}).get("data")) or "")
        if not parsed:
            return  # 不正 data は静かに無視
        _handle_postback(parsed, reply_token, pending_user, config)
        return

    msg_type = message.get("type")
    now = time.time()
    pending_store.purge_expired(now)

    if msg_type == "text":
        mentionees = ((message.get("mention") or {}).get("mentionees")) or []
        if not direct and not is_self_mentioned(mentionees):
            return  # 自ボット宛でないテキストは無視
        cleaned = strip_self_mentions(message.get("text", ""), mentionees)

        # --- B-4: 起動制御を最上流で捌く ---
        active = direct or _is_group_active(group_id)
        if _is_activation_request(cleaned):
            if active:
                reply_text(reply_token, MSG_ALREADY_ACTIVE, config.channel_access_token)
            elif _is_owner(user_id, config):
                _activate_group(group_id, user_id)
                reply_text(reply_token, MSG_ACTIVATED, config.channel_access_token)
            else:
                reply_text(reply_token, MSG_ACTIVATE_DENIED, config.channel_access_token)
            return

        # 通常の依頼は有効グループのときだけ処理する
        if not active:
            reply_text(reply_token, MSG_NOT_ACTIVATED, config.channel_access_token)
            return

        # --- 段階C C-1 / C-1.1 / C-1.2: 記入テンプレのやりとり ---
        #
        # ★判定順は「概要が入っているか」が先。これは C-1.2 で正式化した
        #   【ワンショット投入】の仕様:
        #     - メンション + 概要(■見出し等が 2 つ以上)  → 種別ボタンを出さず直接解析
        #     - 「新規作成」と概要が同じメッセージにある    → 概要があるので直接解析
        #     - 「新規作成」だけ(概要なし)              → 種別ボタンを出す
        #   テンプレを配らずに手元の告知文をそのまま投げられるようにするため。
        #   素の「新規作成」は見出しを含まないので、この分岐には掛からない。
        #   種別は本文の【イベント種別】行から取り、無ければ LLM 推定に委ねる
        #   (判定できなければエコーにその旨が出る。対話での確認は C-2)。
        if _looks_like_filled_intake(cleaned):
            if direct and os.getenv("LINE_ARTIST_AUTOMATION") == "1":
                _spawn_intake_parse(cleaned, reply_token, config, owner=user_id)
            else:
                _spawn_intake_parse(cleaned, reply_token, config)
            return
        if _is_intake_request(cleaned):
            # C-1.1: いきなりテンプレを出さず、まず種別を選ばせる
            # (種別で自由記述と料金の既定値が違うため)
            _reply_event_type_choices(reply_token, config)
            return

        # ★B-3.1: 名前はテキストから読まない。マーカーで flow を決めてボタンに渡す。
        flow = _detect_flow(cleaned)
        if flow is None:
            reply_text(reply_token, _USAGE_TEXT, config.channel_access_token)
            return
        _reply_event_page(reply_token, flow, page=0, config=config)
        return

    if msg_type == "image":
        if not direct and not _is_group_active(group_id):
            return  # 無効グループの画像は静かに無視(pending も持たないはず)
        pending = pending_store.pop_valid(pending_user, now)
        if not pending:
            return  # 直近の pending が無い画像は無視
        project_id, artist, mode = pending
        # ★download → 更新/登録 → 画像生成 まで数十秒かかるのでバックグラウンドへ。
        #   callback は 200 を即返す(reply token は約 1 分有効)。
        if mode == PENDING_MODE_REGISTER:
            _spawn_artist_registration(
                project_id, artist, message.get("id"), reply_token, config
            )
        else:
            _spawn_photo_update(
                project_id, artist, message.get("id"), reply_token, config
            )
        return

    # その他のメッセージ種別は無視


# ---------------------------------------------------------------------------
# FastAPI アプリ
# ---------------------------------------------------------------------------
app = FastAPI(title="BOTTZ AI LINE Bot")
from bot.private_delivery_api import router as delivery_router
app.include_router(delivery_router)
app.include_router(api.router)  # /api/* read エンドポイント(API キー認証・§11.7 段階A0)


@app.get("/")
def health() -> dict:
    return {"status": "ok", "service": "bottz-ai-line-bot"}


@app.get('/production-health')
def production_health() -> dict:
    from bot.production_chat import enabled
    return dict(enabled=enabled(), ai_configured=bool(os.environ.get('OPENAI_API_KEY')),
        storage_configured=bool(os.environ.get('SUPABASE_URL') and os.environ.get('SUPABASE_KEY')),
        database_configured=bool(os.environ.get('SUPABASE_DB_URL') or os.environ.get('DB_URL')),
        owners_configured=bool(load_config().owner_user_ids))


@app.post("/callback")
async def callback(request: Request) -> Response:
    config = load_config()
    body = await request.body()
    signature = request.headers.get("X-Line-Signature")

    if not verify_signature(body, signature, config.channel_secret):
        return Response(status_code=400, content="invalid signature")

    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return Response(status_code=400, content="invalid body")

    for event in payload.get("events", []):
        try:
            from starlette.concurrency import run_in_threadpool
            await run_in_threadpool(handle_event, event, config)
        except Exception as e:  # 1 イベントの失敗で 200 を返せなくしない
            logger.error("handle_event error: %s", e, exc_info=True)

    return Response(status_code=200, content="OK")
