import asyncio
import io
import json
import math
import os
import platform
import re
import time
import types
from contextlib import contextmanager
from datetime import datetime, time as dtime
from html import escape

import pytz
from telegram import (
    BotCommand,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    Update,
)
from telegram.error import (
    BadRequest,
    ChatMigrated,
    Conflict,
    EndPointNotFound,
    Forbidden,
    InvalidToken,
    NetworkError,
    RetryAfter,
    TimedOut,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    PicklePersistence,
    filters,
)
from telegram.helpers import mention_html

from db.database import SessionMaker, engine, ensure_indexes, ensure_schema
from db.model import Base, FormnStatus, MediaGroupMesssage, MessageMap, User, UserPref

from . import (
    ASSETS_DIR,
    BASE_DIR,
    admin_group_id,
    admin_user_ids,
    app_name,
    block_foreign_name,
    bot_token,
    disable_captcha,
    is_delete_topic_as_ban_forever,
    is_delete_user_messages,
    logger,
    message_interval,
    welcome_message,
)
from .captcha_engine import (
    CaptchaConfig,
    CaptchaEngine,
    ChallengeStore,
    QuotaGuard,
    Verdict,
)
from .spam_filter import (
    MsgInfo,
    SpamFilter,
    SpamStore,
    build_daily_report,
    name_verdict,
    normalize,
    preview_line,
    strip_links,
)
from .utils import delete_message_later


def _prepare_db() -> None:
    """建表：create_all 只补缺失的表，加列与索引单独处理。"""
    Base.metadata.create_all(bind=engine)
    ensure_schema()
    ensure_indexes()


TZ = pytz.timezone(os.getenv("BOT_TIMEZONE", "Asia/Shanghai"))

# 管理员判定统一走这里：先 int 化，避免字符串 ID 静默判不中
_ADMIN_IDS = frozenset(int(x) for x in admin_user_ids)


def _is_admin(uid) -> bool:
    try:
        return int(uid) in _ADMIN_IDS
    except (TypeError, ValueError):
        return False


# 字体跟代码走，不放 assets/（部署时 assets 常被挂成持久卷）
_FONT_DIR = os.path.join(os.path.dirname(__file__), "..", "fonts")

# 内置字体（SIL OFL 1.1），四种字形风格刻意拉开
_BUNDLED_FONTS = (
    "Inter-Bold.otf",
    "JetBrainsMono-Bold.ttf",
    "ComicNeue-Bold.ttf",
    "ZillaSlab-Bold.ttf",
)

# 系统兜底只认自由字体，微软字体有版权问题
_SYSTEM_FONT_DIRS = (
    "/usr/share/fonts/truetype/dejavu",
    "/usr/share/fonts/truetype/liberation",
    "/usr/share/fonts/opentype/noto",
    "/usr/share/fonts",
)
_SYSTEM_FONT_NAMES = (
    "DejaVuSans-Bold.ttf",
    "LiberationSans-Bold.ttf",
    "NotoSans-Bold.ttf",
)


def _collect_fonts() -> list[str]:
    """字体池：项目自带的优先，系统自由字体兜底。"""
    bundled = [
        os.path.join(_FONT_DIR, fn)
        for fn in _BUNDLED_FONTS
        if os.path.exists(os.path.join(_FONT_DIR, fn))
    ]
    if bundled:
        return bundled

    # 字体目录被清空时别直接崩
    fallback: list[str] = []
    for d in _SYSTEM_FONT_DIRS:
        for fn in _SYSTEM_FONT_NAMES:
            path = os.path.join(d, fn)
            if os.path.exists(path):
                fallback.append(path)
        if len(fallback) >= 2:
            break
    return fallback


_captcha_fonts = _collect_fonts()
if _captcha_fonts:
    logger.info(
        "验证码字体 %d 个：%s",
        len(_captcha_fonts),
        "、".join(os.path.basename(f) for f in _captcha_fonts),
    )
else:
    # 字体缺失只告警不退出
    logger.error("fonts/ 目录下没有可用字体，验证码将退化为默认字体，请检查部署包")

captcha_engine = CaptchaEngine(
    CaptchaConfig(
        font_paths=_captcha_fonts,
        charset="23456789ACDEFHJKMNPQRUVWXY",
        length=6,
        cooldown_ladder=(0.0, 30.0, 120.0, 600.0, 3600.0, 86400.0),
        max_fails=6,
    ),
    ChallengeStore(os.path.join(ASSETS_DIR, "captcha.db")),
)

spam_store = SpamStore(os.path.join(ASSETS_DIR, "spam.db"))
spam_filter = SpamFilter(store=spam_store)
# 配额：10 分钟 30 条；新号首小时 10 条
quota = QuotaGuard(window=600, max_messages=30, new_user_window=3600, new_user_max=10)

REVIEW_TOPIC_NAME = "⚠️ 待审核"


# 每个操作一个 Session：共用会在 await 点串数据，一次异常后还会整体卡死
@contextmanager
def db_session():
    s = SessionMaker()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


# 同一用户串行，不同用户并行
_user_locks: dict[int, asyncio.Lock] = {}
_locks_guard = asyncio.Lock()


async def user_lock(uid: int) -> asyncio.Lock:
    async with _locks_guard:
        lock = _user_locks.get(uid)
        if lock is None:
            lock = _user_locks[uid] = asyncio.Lock()
        return lock


def safe_topic_name(tg_user) -> str:
    """话题标题只能用「清洗过的昵称 + id」。"""
    name = strip_links(tg_user.full_name or "")
    name = re.sub(r"[^\w\u4e00-\u9fff ]+", " ", name)
    name = re.sub(r"\s+", " ", name).strip()
    if not name or any(k in name.lower() for k in spam_filter.cfg.strong_keywords):
        # 昵称本身就是广告的，直接不给展示位
        name = "用户"
    return f"{name[:16]} | {tg_user.id}"


def user_exists(uid: int) -> bool:
    with db_session() as s:
        return s.query(User).filter(User.user_id == uid).first() is not None


# 网络抖动重试：只重试可恢复的错误

_RETRYABLE = (TimedOut, NetworkError)
# BadRequest 是 NetworkError 的子类，不能按类型一概重试
_PERMANENT = (
    BadRequest,
    Forbidden,
    Conflict,
    ChatMigrated,
    InvalidToken,
    EndPointNotFound,
)


def _is_retryable(err: BaseException) -> bool:
    if isinstance(err, _PERMANENT):
        return False
    if isinstance(err, _RETRYABLE):
        return True
    return _looks_like_network(err)


async def _retry(factory, attempts: int = 3, base_delay: float = 0.8):
    """执行 factory()，遇到可恢复的网络错误退避重试。"""
    last: Exception | None = None
    for i in range(attempts):
        try:
            return await factory()
        except RetryAfter as e:
            last = e
            delay = min(e.retry_after + 0.5, 30.0)
            logger.info("被 Telegram 限速，等待 %.1fs 后重试", delay)
        except Exception as e:
            if not _is_retryable(e):
                raise
            last = e
            delay = base_delay * (2**i)
            logger.info(
                "网络错误 %s，%.1fs 后重试（%d/%d）",
                type(e).__name__,
                delay,
                i + 1,
                attempts,
            )
        if i + 1 < attempts:
            await asyncio.sleep(delay)
    raise last  # type: ignore[misc]


def _looks_like_network(err: BaseException) -> bool:
    """没被 PTB 包住的底层网络异常（httpx.ReadError 这类）。"""
    mod = type(err).__module__ or ""
    return mod.startswith("httpx") or mod.startswith("httpcore")


def _is_thread_gone(err: BaseException) -> bool:
    """话题被删掉之后 Telegram 的报错。"""
    if not isinstance(err, BadRequest):
        return False
    text = str(err).lower()
    return (
        "thread not found" in text
        or "topic_id_invalid" in text
        or "topic deleted" in text
    )


async def _copy_into_topic(
    context: ContextTypes.DEFAULT_TYPE,
    uid,
    tg_user,
    thread_id,
    from_chat_id,
    message_id,
    recreate: bool = True,
    **params,
):
    """把消息复制进后台话题，话题没了就自动重建。"""

    async def call(tid):
        return await context.bot.copy_message(
            chat_id=admin_group_id,
            from_chat_id=from_chat_id,
            message_id=message_id,
            message_thread_id=tid,
            **params,
        )

    try:
        return await _retry(lambda: call(thread_id)), thread_id
    except BadRequest as e:
        if not _is_thread_gone(e) or not recreate:
            raise
        logger.info("话题已不存在，自动重建 uid=%s old_thread=%s", uid, thread_id)

    new_thread = await _reopen_thread(context, uid, thread_id, tg_user)
    return await _retry(lambda: call(new_thread)), new_thread


async def safe_reply(update: Update, text: str, **kwargs):
    """回消息失败不能连带把 handler 打挂。"""
    try:
        await _retry(lambda: update.effective_chat.send_message(text, **kwargs))
    except Exception as e:
        logger.warning(f"safe_reply failed: {e}")


# 验证前先扣住消息，通过后补发；只放内存
_PENDING_TTL = 15 * 60          # 超过这个时间的旧消息不再补发
_PENDING_MAX = 5                # 每个用户最多扣几条
_PENDING_USERS = 2000           # 全局最多跟踪多少个未验证用户
_pending: dict[int, list[tuple[float, object]]] = {}

# 冷却期内还在提交答案这么多条，基本不可能是人：脚本不读"请等待 N 秒"的提示。
# 留到 4 是给"手滑连着重输三次"的人留余量，6 秒一条的脚本照样撞上
_AUTO_BLOCK_LIMIT = 4

GATE_PASS = "pass"              # 已通过验证，本条正常转发
GATE_STOP = "stop"              # 本条已被消费（发图 / 提示 / 冷却）
GATE_VERIFIED = "verified"      # 刚通过验证，本条是答案，缓存的消息交给调用方补发


def _buffer_message(uid: int, msg) -> None:
    now = time.time()
    items = [it for it in _pending.get(uid, []) if now - it[0] < _PENDING_TTL]
    items.append((now, msg))
    _pending[uid] = items[-_PENDING_MAX:]

    if len(_pending) > _PENDING_USERS:
        # 未验证用户可能很多，超量就按最后活跃时间淘汰最旧的一批
        stale = sorted(_pending, key=lambda k: _pending[k][-1][0])
        for k in stale[: len(_pending) - _PENDING_USERS]:
            _pending.pop(k, None)


def _take_buffered(uid: int) -> list:
    now = time.time()
    return [m for ts, m in _pending.pop(uid, []) if now - ts < _PENDING_TTL]


# 跨消息窗口：只收带文字的消息（text 或 caption），合并识别拆开发送的广告
_TEXT_WINDOW_TTL = 180.0
_TEXT_WINDOW_MAX = 10
_TEXT_WINDOW_USERS = 5000
_text_windows: dict[int, list[dict]] = {}


def _text_window_add(uid: int, msg, text: str, links: tuple[str, ...]) -> list[dict]:
    now = time.time()
    items = [
        it
        for it in _text_windows.get(uid, [])
        if now - it["ts"] <= _TEXT_WINDOW_TTL
    ]
    items.append({"ts": now, "message_id": msg.id, "text": text, "links": links})
    _text_windows[uid] = items[-_TEXT_WINDOW_MAX:]
    if len(_text_windows) > _TEXT_WINDOW_USERS:
        stale = sorted(_text_windows, key=lambda k: _text_windows[k][-1]["ts"])
        for k in stale[: len(_text_windows) - _TEXT_WINDOW_USERS]:
            _text_windows.pop(k, None)
    return _text_windows[uid]


async def _retract_window(
    context: ContextTypes.DEFAULT_TYPE, uid: int, entries: list[dict]
) -> int:
    """删掉窗口里已转发到后台群的消息，避免拆开发的前几条留在后台。"""
    mids = [int(e["message_id"]) for e in entries if e.get("message_id")]
    if not mids:
        return 0
    with db_session() as s:
        rows = (
            s.query(MessageMap)
            .filter(MessageMap.user_id == uid, MessageMap.user_chat_message_id.in_(mids))
            .all()
        )
        gids = [int(r.group_chat_message_id) for r in rows]
        if rows:
            s.query(MessageMap).filter(
                MessageMap.id.in_([r.id for r in rows])
            ).delete(synchronize_session=False)
    removed = 0
    for i in range(0, len(gids), 100):
        chunk = gids[i : i + 100]
        try:
            await context.bot.delete_messages(admin_group_id, chunk)
            removed += len(chunk)
        except Exception as e:
            logger.warning(f"retract window failed uid={uid}: {e}")
    return removed


async def _drop_conversation(context: ContextTypes.DEFAULT_TYPE, uid: int) -> None:
    """删掉这个用户的话题和后台记录。"""
    _text_windows.pop(uid, None)
    with db_session() as s:
        u = s.query(User).filter(User.user_id == uid).first()
        thread_id = (u.message_thread_id or 0) if u else 0

    if thread_id:
        try:
            await _retry(lambda: context.bot.delete_forum_topic(admin_group_id, thread_id))
        except Exception as e:
            logger.warning(f"删除话题失败 uid={uid} thread={thread_id}: {e}")

    with db_session() as s:
        s.query(MessageMap).filter(MessageMap.user_id == uid).delete()
        s.query(MediaGroupMesssage).filter(MediaGroupMesssage.chat_id == uid).delete()
        if thread_id:
            s.query(FormnStatus).filter(FormnStatus.message_thread_id == thread_id).delete()
        s.query(User).filter(User.user_id == uid).update({"message_thread_id": 0})

    for k in [k for k in _sent_groups if k.startswith(f"{uid}:")]:
        _sent_groups.pop(k, None)


async def _drop_automated(context: ContextTypes.DEFAULT_TYPE, uid: int, reason: str) -> None:
    """判定为自动化：扣住的消息不补发、后台话题删掉、账号拉黑。"""
    _pending.pop(uid, None)
    captcha_engine.store.mark_banned(uid)
    logger.info(f"判定为自动化 uid={uid}（{reason}），不补发，清空后台话题")
    await _drop_conversation(context, uid)


async def _block_foreign_name(context: ContextTypes.DEFAULT_TYPE, user, msg, label: str) -> None:
    """名字只由西里尔/阿拉伯字母构成：静默拉黑，首条消息留档，放行时补发。"""
    uid = user.id
    text = (msg.text or msg.caption or "") if msg is not None else ""
    spam_store.log_block(
        uid,
        user.full_name or "",
        user.username or "",
        text,
        normalize(text),
        100,
        [label],
        time.time(),
        True,
        True,
        message_id=(msg.message_id if msg is not None else 0),
        chat_id=(msg.chat.id if msg is not None else 0),
    )
    captcha_engine.store.mark_banned(uid)
    logger.info(f"外文名拦截 uid={uid} name={user.full_name!r}（{label}）")
    await _drop_conversation(context, uid)


async def _name_gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """外文名或已拉黑的未验证账号静默忽略并返回 True；其余返回 False。"""
    if not block_foreign_name:
        return False
    chat = update.effective_chat
    if chat is not None and getattr(chat, "type", "private") != "private":
        return False
    user = update.effective_user
    uid = user.id
    if _is_admin(uid) or captcha_engine.is_human(uid):
        return False
    if captcha_engine.cooldown_left(uid) < 0:
        return True
    label = name_verdict(user.first_name, user.last_name)
    if not label:
        return False
    await _block_foreign_name(context, user, update.message, label)
    return True


def _looks_like_answer(text: str) -> bool:
    """这句话像不像验证码答案。"""
    raw = "".join((text or "").split())
    if len(raw) != captcha_engine.cfg.length:
        return False
    return all(c in captcha_engine.cfg.charset for c in raw.upper())


async def _nag(
    update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, gap: float = 10.0
) -> None:
    """提醒类回复做节流。一个相册能连来 5 条消息，逐条回就成了刷屏。"""
    now = time.time()
    if now - context.user_data.get("_nag_at", 0) < gap:
        return
    context.user_data["_nag_at"] = now
    await safe_reply(update, text)


class _Replay:
    """把一条缓存消息包成 Update 的样子，好复用完整的转发流程。"""

    __slots__ = (
        "message",
        "effective_user",
        "effective_chat",
        "edited_message",
        "callback_query",
    )

    def __init__(self, message, user):
        self.message = message
        self.effective_user = user
        self.effective_chat = message.chat
        self.edited_message = None
        self.callback_query = None


async def send_challenge(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    ch = captcha_engine.issue(user.id)

    # 每次重试都要新建 InputFile：buffer 只能读一次
    async def _send():
        return await context.bot.send_photo(
            update.effective_chat.id,
            photo=InputFile(io.BytesIO(ch.image), filename="captcha.png"),
            caption=(
                f"{mention_html(user.id, user.first_name)}\n\n"
                f"请直接发送图片里的 {len(ch.answer)} 个字符。\n"
                "你之前发的消息，验证通过后会自动转发，不用重发。"
            ),
            parse_mode="HTML",
        )

    sent = await _retry(_send)
    await delete_message_later(captcha_engine.cfg.ttl, sent.chat.id, sent.message_id, context)


async def check_human(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str:
    """验证门禁，返回 GATE_* 三种结果之一。"""
    # 外文名账号拦在出验证码之前；已验证的老用户在上面就放行了，改名不影响
    if await _name_gate(update, context):
        return GATE_STOP

    user = update.effective_user
    uid = user.id

    if captcha_engine.is_human(uid):
        return GATE_PASS

    # 冷却 / 拉黑检查必须在生成图片之前，否则高频消息会不停刷图
    left = captcha_engine.cooldown_left(uid)
    if left < 0:
        # 已拉黑。回话等于告诉对方"bot 在线且在响应"，只会招来更多刷屏
        return GATE_STOP

    if disable_captcha:
        return GATE_PASS

    msg = update.message

    if left > 0:
        # 冷却期内完全静默：答错那一次已经说了要等多久，之后每条都回一句
        # 就成了给自动化脚本的存活反馈。但"还在提交答案"要记下来 ——
        # 人会等，脚本不会；求助类消息（"图看不清"）不算，否则正常人也中招
        if msg is not None and _looks_like_answer(msg.text or msg.caption or ""):
            n = captcha_engine.store.bump_blocked(uid)
            if n >= _AUTO_BLOCK_LIMIT:
                await _drop_automated(context, uid, f"冷却期内仍在提交答案 {n} 次")
        return GATE_STOP

    ch = captcha_engine.store.peek_challenge(uid)
    if ch is None or time.time() - ch.issued_at > captcha_engine.cfg.ttl:
        if msg is not None:
            _buffer_message(uid, msg)
        await send_challenge(update, context)
        return GATE_STOP

    text = msg.text if msg else ""
    if not _looks_like_answer(text):
        # 不是答案就是随口另一句，扣住别算答错
        if msg is not None:
            _buffer_message(uid, msg)
        await _nag(update, context, "请先完成验证：直接发送图片里的字符。")
        return GATE_STOP

    result = captcha_engine.verify_text(uid, text)

    if result.verdict is Verdict.OK:
        # 这条是答案，消费掉；清令牌桶，否则紧接着的第一句会被压
        _buckets.pop(uid, None)
        return GATE_VERIFIED

    if result.verdict is Verdict.HONEYPOT:
        # 同一答案发给多个号 = 批量破解，影子封禁
        context.user_data["shadow_banned"] = True
        _buckets.pop(uid, None)
        return GATE_VERIFIED

    if result.verdict is Verdict.BANNED:
        await safe_reply(update, "验证失败次数过多，账号已被限制。")
        return GATE_STOP

    if result.verdict is Verdict.EXPIRED:
        if msg is not None:
            _buffer_message(uid, msg)
        await send_challenge(update, context)
        return GATE_STOP

    # WRONG：挑战已消费，下一条消息会拿到新图
    await safe_reply(
        update,
        f"答案不正确，{int(result.cooldown_left)} 秒后再试"
        "（这段时间发的消息不会处理）。",
    )
    return GATE_STOP


# 相册是 N 条共用 media_group_id 的更新，攒齐一次发出，静默窗口 3 秒；
# 服务端原子创建，同组 message_id 必连续，断号说明还没到齐。
_MEDIA_GROUP_DELAY = 3.0
_MEDIA_GROUP_GAP_RETRY = 2.0
_MEDIA_GROUP_MAX_WAIT = 15.0

# 刚发过的组记 120 秒，迟到的尾巴不算新相册
_sent_groups: dict[str, float] = {}
_LATE_ALBUM_GRACE = 120.0

# 只在一条都没发出去时重试整组
_MEDIA_GROUP_RETRY_DELAY = 30.0
_MEDIA_GROUP_MAX_RETRY = 2

# sendMediaGroup 只支持这四种，其余整组退回逐条复制
_ALBUM_KINDS = ("photo", "video", "document", "audio")


def _group_key(chat_id, media_group_id) -> str:
    return f"{chat_id}:{media_group_id}"


def _album_item(msg) -> tuple[str, str]:
    """取出这一条相册元素的 (类型, file_id)。"""
    if msg.photo:
        return "photo", msg.photo[-1].file_id
    if msg.video:
        return "video", msg.video.file_id
    if msg.document:
        return "document", msg.document.file_id
    if msg.audio:
        return "audio", msg.audio.file_id
    return "", ""


def _album_media(items):
    kinds = {
        "photo": InputMediaPhoto,
        "video": InputMediaVideo,
        "document": InputMediaDocument,
        "audio": InputMediaAudio,
    }
    media = []
    for it in items:
        kwargs = {"media": it["file_id"]}
        if it["caption"]:
            kwargs["caption"] = it["caption"]
            # parse_mode 要写在每个 InputMedia 上，组级参数管不到元素 caption
            kwargs["parse_mode"] = "HTML"
        media.append(kinds[it["media_type"]](**kwargs))
    return media


async def _send_media_group_later(context: ContextTypes.DEFAULT_TYPE):
    job = context.job
    data = job.data if isinstance(job.data, dict) else {}
    media_group_id = data.get("media_group_id")
    from_chat_id = data.get("from_chat_id")
    target_id = data.get("target_id")
    direction = data.get("direction")
    if media_group_id is None or from_chat_id is None or target_id is None:
        return

    with db_session() as s:
        rows = (
            s.query(MediaGroupMesssage)
            .filter(
                MediaGroupMesssage.media_group_id == media_group_id,
                MediaGroupMesssage.chat_id == from_chat_id,
            )
            .order_by(MediaGroupMesssage.message_id)
            .all()
        )
        items = [
            {
                "message_id": m.message_id,
                "file_id": m.file_id or "",
                "media_type": m.media_type or "",
                "caption": m.caption_html or "",
            }
            for m in rows
        ]
    if not items:
        return

    # 断号 = 中间那张还在路上，稍等；有总时长上限，防更新真丢
    ids = [i["message_id"] for i in items]
    holed = any(b - a > 1 for a, b in zip(ids, ids[1:]))
    if holed:
        now = time.time()
        first_seen = float(data.get("first_seen") or now)
        if now - first_seen < _MEDIA_GROUP_MAX_WAIT:
            logger.info(
                "相册缺号，暂缓发送 group=%s ids=%s 已等 %.0fs",
                media_group_id,
                ids,
                now - first_seen,
            )
            context.job_queue.run_once(
                _send_media_group_later,
                _MEDIA_GROUP_GAP_RETRY,
                name=job.name,
                data={**data, "first_seen": first_seen},
            )
            return
        logger.warning(
            "相册缺号等满 %.0fs 仍未补齐，按现有 %d 条发送 group=%s ids=%s",
            _MEDIA_GROUP_MAX_WAIT,
            len(ids),
            media_group_id,
            ids,
        )

    thread_id = None
    if direction == "u2a":
        with db_session() as s:
            u = s.query(User).filter(User.user_id == from_chat_id).first()
            thread_id = u.message_thread_id if u else None

    async def deliver(tid):
        """整组发一次，失败就退回逐条复制。返回 (结果列表, 最后一个异常)。"""
        err = None
        # 用 sendMediaGroup 重建相册；copyMessages 会散成 N 条
        if len(items) >= 2 and all(
            i["media_type"] in _ALBUM_KINDS and i["file_id"] for i in items
        ):
            try:
                out = await _retry(
                    lambda: context.bot.send_media_group(
                        chat_id=target_id,
                        media=_album_media(items),
                        message_thread_id=tid,
                    ),
                    attempts=3,
                )
                return list(out), None
            except Exception as e:
                err = e
                logger.warning(
                    "相册整组发送失败，退回逐条复制 group=%s dir=%s: %s",
                    media_group_id,
                    direction,
                    e,
                )

        # 兜底逐条复制，宁散不丢
        out = []
        for it in items:
            try:
                out.append(
                    await _retry(
                        lambda mid=it["message_id"]: context.bot.copy_message(
                            chat_id=target_id,
                            from_chat_id=from_chat_id,
                            message_id=mid,
                            message_thread_id=tid,
                        )
                    )
                )
            except Exception as e:
                logger.warning(
                    "相册逐条补发失败 group=%s msg=%s: %s",
                    media_group_id,
                    it["message_id"],
                    e,
                )
                out.append(None)
                err = err or e
        return out, err

    sent, err = await deliver(thread_id)

    # 定时任务不经过 _copy_into_topic，话题没了要自己重建
    if (
        direction == "u2a"
        and not is_delete_topic_as_ban_forever
        and err is not None
        and _is_thread_gone(err)
        and not any(x is not None for x in sent)
    ):
        logger.info(
            "话题已不存在，重建后重发相册 uid=%s old_thread=%s", from_chat_id, thread_id
        )
        tg_user = _user_stub(from_chat_id, _load_user(from_chat_id))
        thread_id = await _reopen_thread(context, from_chat_id, thread_id or 0, tg_user)
        sent, err = await deliver(thread_id)

    owner = from_chat_id if direction == "u2a" else target_id
    pairs = []
    for it, out in zip(items, sent):
        if out is None:
            continue
        if direction == "u2a":
            pairs.append((it["message_id"], out.message_id))
        else:
            pairs.append((out.message_id, it["message_id"]))

    if not pairs:
        attempt = int(data.get("attempt", 0))
        if attempt < _MEDIA_GROUP_MAX_RETRY:
            logger.warning(
                "相册整组未发出，%d 秒后重试（%d/%d）group=%s",
                int(_MEDIA_GROUP_RETRY_DELAY),
                attempt + 1,
                _MEDIA_GROUP_MAX_RETRY,
                media_group_id,
            )
            context.job_queue.run_once(
                _send_media_group_later,
                _MEDIA_GROUP_RETRY_DELAY,
                name=f"{job.name}_r{attempt + 1}",
                data={**data, "attempt": attempt + 1},
            )
            return
        logger.error(
            "相册重试 %d 次仍失败，放弃 group=%s dir=%s",
            _MEDIA_GROUP_MAX_RETRY,
            media_group_id,
            direction,
        )

    with db_session() as s:
        for user_msg, group_msg in pairs:
            s.add(
                MessageMap(
                    user_chat_message_id=user_msg,
                    group_chat_message_id=group_msg,
                    user_id=owner,
                )
            )
        # 发完即删，避免重复转发和无限增长
        s.query(MediaGroupMesssage).filter(
            MediaGroupMesssage.media_group_id == media_group_id,
            MediaGroupMesssage.chat_id == from_chat_id,
        ).delete()

    # 记下刚发过的组，供迟到元素识别
    if pairs:
        now = time.time()
        _sent_groups[_group_key(from_chat_id, media_group_id)] = now
        if len(_sent_groups) > 500:
            for k in [
                k for k, ts in _sent_groups.items() if now - ts > _LATE_ALBUM_GRACE
            ]:
                _sent_groups.pop(k, None)


async def send_media_group_later(
    delay: float, chat_id, target_id, media_group_id, direction, context
):
    # 每来一张就重排，发送时刻 = 最后一张 + delay
    name = f"mg_{chat_id}_{target_id}_{direction}_{media_group_id}"
    # first_seen 要跨重排传递，否则缺号能无限等
    first_seen = 0.0
    for old in context.job_queue.get_jobs_by_name(name):
        if isinstance(old.data, dict):
            first_seen = first_seen or float(old.data.get("first_seen") or 0.0)
        old.schedule_removal()
    context.job_queue.run_once(
        _send_media_group_later,
        delay,
        name=name,
        data={
            "media_group_id": media_group_id,
            "from_chat_id": chat_id,
            "target_id": target_id,
            "direction": direction,
            "first_seen": first_seen or time.time(),
        },
    )
    return name


async def send_contact_card(chat_id, message_thread_id, tg_user, context: ContextTypes):
    buttons = []
    if tg_user.username:
        buttons.append(
            [InlineKeyboardButton("👤 直接联络", url=f"https://t.me/{tg_user.username}")]
        )
    markup = InlineKeyboardMarkup(buttons) if buttons else None
    caption = (
        f"👤 {mention_html(tg_user.id, tg_user.full_name)}\n\n"
        f"📱 <code>{tg_user.id}</code>\n\n"
        f"🔗 @{tg_user.username if tg_user.username else '无'}"
    )

    try:
        photos = await context.bot.get_user_profile_photos(tg_user.id)
        if photos.total_count:
            await context.bot.send_photo(
                chat_id,
                photo=photos.photos[0][-1].file_id,
                caption=caption,
                message_thread_id=message_thread_id,
                reply_markup=markup,
                parse_mode="HTML",
            )
            return
    except Exception as e:
        # 没头像、被拉黑都会走这里，不能让它把 handler 带崩
        logger.warning(f"profile photo failed for {tg_user.id}: {e}")

    try:
        await context.bot.send_message(
            chat_id,
            caption,
            message_thread_id=message_thread_id,
            reply_markup=markup,
            parse_mode="HTML",
        )
    except Exception as e:
        logger.warning(f"contact card failed for {tg_user.id}: {e}")


async def ensure_thread(context: ContextTypes.DEFAULT_TYPE, tg_user) -> int:
    """拿到用户的话题 id，没有就建一个。调用方必须已持有该用户的锁。"""
    uid = tg_user.id
    with db_session() as s:
        u = s.query(User).filter(User.user_id == uid).first()
        if u and u.message_thread_id:
            return u.message_thread_id

    formn = await _retry(
        lambda: context.bot.create_forum_topic(admin_group_id, name=safe_topic_name(tg_user)),
        attempts=2,
    )
    thread_id = formn.message_thread_id

    with db_session() as s:
        u = s.query(User).filter(User.user_id == uid).first()
        if u is None:
            u = User(user_id=uid, message_thread_id=thread_id)
            s.add(u)
        else:
            u.message_thread_id = thread_id
        u.first_name = tg_user.first_name
        u.last_name = tg_user.last_name
        u.username = tg_user.username

    # 话题已建好，提示发不出去不能反过来算失败
    try:
        await _retry(
            lambda: context.bot.send_message(
                admin_group_id,
                f"新的会话 {mention_html(uid, tg_user.full_name)}",
                message_thread_id=thread_id,
                parse_mode="HTML",
            ),
            attempts=2,
        )
    except Exception as e:
        logger.warning(f"new conversation notice failed uid={uid}: {e}")
    await send_contact_card(admin_group_id, thread_id, tg_user, context)
    return thread_id


def _load_user(uid: int):
    """取一条 User 行。expire_on_commit=False，出块之后仍可读字段。"""
    with db_session() as s:
        return s.query(User).filter(User.user_id == uid).first()


def _user_stub(uid: int, row=None):
    """从库里的 User 行拼一个只带昵称字段的替身。"""
    first = (getattr(row, "first_name", "") or "") if row else ""
    last = (getattr(row, "last_name", "") or "") if row else ""
    return types.SimpleNamespace(
        id=uid,
        first_name=first,
        last_name=last,
        username=getattr(row, "username", None) if row else None,
        full_name=(f"{first} {last}").strip() or str(uid),
    )


async def _reopen_thread(context: ContextTypes.DEFAULT_TYPE, uid, old_thread, tg_user) -> int:
    """话题被后台删掉之后重建。"""
    with db_session() as s:
        u = s.query(User).filter(User.user_id == uid).first()
        if u:
            u.message_thread_id = 0
        s.query(FormnStatus).filter(FormnStatus.message_thread_id == old_thread).delete()

    return await ensure_thread(context, tg_user)


def _is_stopped(uid: int) -> bool:
    with db_session() as s:
        p = s.query(UserPref).filter(UserPref.user_id == uid).first()
        return bool(p and p.stopped)


def _set_stopped(uid: int, value: bool) -> bool:
    """写入停止状态，返回是否真的发生了变化。"""
    with db_session() as s:
        p = s.query(UserPref).filter(UserPref.user_id == uid).first()
        if p is None:
            if not value:
                return False
            s.add(UserPref(user_id=uid, stopped=True))
            return True
        if bool(p.stopped) == value:
            return False
        p.stopped = value
        return True


def _is_admin_replied(uid: int) -> bool:
    with db_session() as s:
        p = s.query(UserPref).filter(UserPref.user_id == uid).first()
        return bool(p and p.admin_replied)


def _mark_admin_replied(uid: int) -> bool:
    """管理员在话题里回复过这个用户：清掉窗口并永久关闭跨消息检测。"""
    _text_windows.pop(uid, None)
    with db_session() as s:
        p = s.query(UserPref).filter(UserPref.user_id == uid).first()
        if p is None:
            s.add(UserPref(user_id=uid, stopped=False, admin_replied=True))
            return True
        if p.admin_replied:
            return False
        p.admin_replied = True
        return True


_STARTED_AT = time.time()


def _fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{d} 天 {h} 小时"
    if h:
        return f"{h} 小时 {m} 分"
    if m:
        return f"{m} 分 {s} 秒"
    return f"{s} 秒"


def _short_dur(seconds: float) -> str:
    seconds = int(seconds)
    for unit, label in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= unit and seconds % unit == 0:
            return f"{seconds // unit}{label}"
    return f"{seconds}s"


def _basic_status_line(seconds: float, for_admin: bool = False) -> str:
    if for_admin:
        return f"🟢 服务正常 · 已运行 {_fmt_duration(seconds)}"
    # 普通用户只给天数，向上取整且至少 1 天，不暴露精确启动时间
    days = max(1, math.ceil(max(0.0, seconds) / 86400))
    return f"🟢 服务正常 · 已运行 {days} 天"


def _path_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _sqlite_size(path: str) -> int:
    # SQLite 开了 WAL 时真实占用在 -wal/-shm 里，只算主文件会少算
    return sum(_path_size(path + suffix) for suffix in ("", "-wal", "-shm"))


def _fmt_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    value = float(n)
    for unit in ("KB", "MB", "GB"):
        value /= 1024.0
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}"
    return f"{value:.1f} GB"


def _storage_summary() -> tuple[str, str]:
    log_paths = [os.path.join(BASE_DIR, f"log.txt{s}") for s in ("", ".1", ".2", ".3")]
    log_files = [p for p in log_paths if os.path.exists(p)]
    log_total = sum(_path_size(p) for p in log_files)

    main_db = _sqlite_size(os.path.join(ASSETS_DIR, "db.sqlite3"))
    spam_db = _sqlite_size(spam_store.path)
    captcha_db = _sqlite_size(os.path.join(ASSETS_DIR, "captcha.db"))
    db_total = main_db + spam_db + captcha_db
    log_text = f"{_fmt_bytes(log_total)}（{len(log_files)} 个文件）"
    db_text = (
        f"{_fmt_bytes(db_total)}（主库 {_fmt_bytes(main_db)} · "
        f"spam {_fmt_bytes(spam_db)} · captcha {_fmt_bytes(captcha_db)}）"
    )
    return log_text, db_text


def _build_status_html(group_title: str = "", group_id: int | None = None) -> str:
    """管理员 /status 的完整状态面板。"""
    now = time.time()
    today = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    day_start = today.timestamp()
    month_start = today.replace(day=1).timestamp()

    with db_session() as s:
        users = s.query(User).count()
        with_topic = s.query(User).filter(User.message_thread_id > 0).count()
        stopped = s.query(UserPref).filter(UserPref.stopped == True).count()  # noqa: E712

    cap = captcha_engine.store.stats(month_start)
    sp = spam_store.stats(day_start, month_start, now)
    raw_total = spam_store.raw_count()
    cfg = spam_filter.cfg
    c_cfg = captcha_engine.cfg
    kw_n = len(spam_filter.keywords.words())
    silenced = sum(1 for until in _silenced.values() if until >= now)
    pending = sum(len(v) for v in _pending.values())

    def _rate(passed: int, failed: int) -> str:
        total = passed + failed
        return f"{round(passed * 100 / total)}%（{passed}/{total}）" if total else "—"

    rate_line = (
        f"验证通过率：累计 {_rate(cap['passed_total'], cap['failed_total'])} · "
        f"本月 {_rate(cap['passed_month'], cap['failed_month'])}"
    )
    log_text, db_text = _storage_summary()

    if disable_captcha:
        cap_line = "关闭（不建议）"
    else:
        ladder = "→".join(_short_dur(x) for x in c_cfg.cooldown_ladder[1:])
        cap_line = f"开启（{c_cfg.length} 位 · 错 {c_cfg.max_fails} 次拉黑 · 冷却 {ladder}）"
    if message_interval > 0:
        limit_line = f"间隔 {message_interval}s · 突发 {_BUCKET_SIZE} 条 · 并发上限 {_BURST_MAX}"
    else:
        limit_line = f"间隔不限制 · 突发 {_BUCKET_SIZE} 条 · 并发上限 {_BURST_MAX}"

    started = datetime.fromtimestamp(_STARTED_AT, TZ).strftime("%m-%d %H:%M")
    group_line = (
        f"{escape(group_title)}（{group_id}）" if group_title else "未获取"
    )
    lines = [
        "<b>📊 运行状态</b>",
        f"运行时长：{_fmt_duration(now - _STARTED_AT)}（{started} 启动）",
        f"进程：pid {os.getpid()} · Python {platform.python_version()}",
        f"存储：日志 {log_text} · 数据库 {db_text}",
        "",
        "<b>👥 用户</b>",
        f"用户总数：{users} · 已建会话：{with_topic} · 停止接收：{stopped}",
        f"原始消息：{raw_total} 条（保留 30 天）",
        f"验证码触发：累计 {cap['issued_total']} 人 · 本月 {cap['issued_month']} 人",
        f"验证未通过：累计 {cap['failed_total']} 人 · 本月 {cap['failed_month']} 人",
        f"已验证通过：累计 {cap['passed_total']} 人 · 本月 {cap['passed_month']} 人 · 当前拉黑 {cap['banned_total']} 人",
        rate_line,
        "",
        "<b>🚫 垃圾拦截</b>",
        f"今日：{sp['today_rows']} 条 / {sp['today_users']} 人 · 本月：{sp['month_rows']} 条 / {sp['month_users']} 人 · 累计：{sp['total_rows']} 条",
        f"词表：内置强词 {len(cfg.strong_keywords)} + 弱词 {len(cfg.weak_keywords)} · 自定义 {kw_n} 个",
        f"黑名单：域名 {sp['blacklist_domains']} · 指纹 {sp['blacklist_fps']} · 当前静默 {silenced} 人 · 待补发 {pending} 条",
        "",
        "<b>⚙️ 生效配置</b>",
        f"人机验证：{cap_line}",
        f"外文名拦截：{'开启（仅西里尔 / 阿拉伯字母）' if block_foreign_name else '关闭'}",
        f"限流：{limit_line}",
        f"配额：{int(quota.window / 60)} 分钟 {quota.max_messages} 条；新号 {int(quota.new_user_window / 60)} 分钟 {quota.new_user_max} 条",
        f"过滤：关键词 · 跨账号同文 · 域名聚合 · 短串重复 · 链接形态（前 {cfg.early_window} 条）",
        f"时区：{TZ.zone} · 后台群：{group_line} · 管理员 {len(admin_user_ids)} 人",
        "",
        "数据为查询时的实时快照 · 看词表：<code>/blocklist</code> · 管理命令：<code>/help</code>",
    ]
    return "\n".join(lines)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _name_gate(update, context):
        return
    user = update.effective_user

    # 从 /stop 恢复
    resumed = _set_stopped(user.id, False)

    if _is_admin(user.id):
        try:
            bg = await context.bot.get_chat(admin_group_id)
            if bg.type in ("supergroup", "group"):
                await update.message.reply_html(
                    f"你好管理员 {user.first_name}({user.id})\n\n"
                    f"{_basic_status_line(time.time() - _STARTED_AT, for_admin=True)}\n"
                    f"后台群：{escape(getattr(bg, 'title', '') or '')}（连接正常）\n"
                    f"完整状态面板：<code>/status</code>"
                )
                return
        except Exception as e:
            logger.error(f"admin group error {e}")
            await update.message.reply_html(
                f"⚠️ 后台管理群组设置错误，请检查配置。\n"
                f"需要确保已将 @{context.bot.username} 邀请入群并授予管理员权限。"
            )
            return
        await update.message.reply_html(f"你好管理员 {user.first_name}({user.id})。")
        return

    await update.message.reply_html(
        f"{'已恢复接收 ✅\n\n' if resumed else ''}"
        f"{mention_html(user.id, user.full_name)} 你好：\n\n{welcome_message}\n\n"
        f"{_basic_status_line(time.time() - _STARTED_AT)}"
    )


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """管理员专用完整状态面板；普通用户和其它群聊静默忽略。"""
    user = update.effective_user
    chat = update.effective_chat
    if not _is_admin(user.id):
        return
    if chat is not None and chat.type != "private" and chat.id != admin_group_id:
        return

    title = ""
    if chat is not None and chat.id == admin_group_id:
        title = getattr(chat, "title", "") or ""
    if not title:
        try:
            bg = await context.bot.get_chat(admin_group_id)
            title = getattr(bg, "title", "") or ""
        except Exception as e:
            logger.info(f"status group title failed: {e}")
    try:
        panel = _build_status_html(title, admin_group_id)
    except Exception as e:
        logger.exception(f"status panel failed: {e}")
        await update.message.reply_html("⚠️ 状态读取失败，请查看日志。")
        return
    await update.message.reply_html(panel)


# 文案分两份：管理命令只出现在 _HELP_ADMIN

_HELP_USER = """<b>怎么用</b>

{captcha}之后直接发消息就行 —— 文字、图片、文件、语音、相册都会被原样转发，
对方的回复会由 bot 发给你，正常聊天即可。

PS：Bot 有反刷屏和反 SPAM 机制，正常聊天应该不会触发，如果有误触请及时反馈。

<b>命令</b>
<code>/help</code> — 帮助文档
<code>/privacy</code> — 隐私协议
<code>/stop</code> — 停止对话（重新 <code>/start</code> 前都无法对话）
<code>/start</code> — 开始对话"""

# 验证码关掉的时候（DISABLE_CAPTCHA=TRUE）这句不能出现，否则是说谎
_CAPTCHA_LINE = "第一次联系的时候，需要先通过人机验证：正确回复图片里的验证码字符。\n\n"

_HELP_ADMIN = """<b>管理员命令</b>

<code>/help</code> — 帮助文档
<code>/status</code> — 查看完整运行状态（运行时长、验证与拦截统计、存储大小、生效配置）
<code>/clear</code> — 在对应的话题里发送：关闭该会话并删除话题
<code>/broadcast</code> — 回复一条消息再发送：把它广播给全部用户（除非你有广播需求，否则慎用）
<code>/release_user 用户ID</code> — 解封用户（误判 SPAM、外文名、验证码错误次数太多），并把被拦消息补发过来
<code>/ban 用户ID</code> — 删掉该用户的话题和后台消息并封禁，用来清理已经混进来的广告号
<code>/block 关键词</code> — 加一条过滤词，命中即拦。一段时间内广告话术很固定，遇到就加
<code>/unblock 关键词</code> — 删掉加错的词
<code>/raw</code> — 回复后台里某条转发消息后发送，或 <code>/raw 用户ID [消息ID]</code>：导出 Bot 收到的原始消息 JSON
<code>/blocklist</code> — 查看当前全部过滤词

<b>日常操作</b>

• 在话题里回复某条消息 = 回复对应用户
• 直接删话题 = 关闭与对应用户的会话。若开启 <code>DELETE_TOPIC_AS_FOREVER_BAN=TRUE</code>
  则会永久封禁对应用户，禁止他经 bot 和你聊天
• 每天 09:00 会发一条前一天的拦截情况汇总；每天 04:00 清理过期数据"""

_PRIVACY = """<b>我们目前收集并处理以下信息：</b>

• <b>您的公开 Telegram 信息</b> — Telegram 用户 ID、名字、姓氏、用户名。
  （注意：这是您在 Telegram 自行设置并公开的信息，我们不知道您的“真实”信息。）
• <b>您发送的原始消息</b> — 通过人机验证后，您发给 Bot 的消息字段（正文、链接、实体、按钮、引用关系等）
  会以 JSON 形式保存 30 天，用于识别新的 SPAM 手法和排查漏拦；图片、视频、文件本体不会下载，
  只保存 Bot 收到的消息字段与 Telegram 的 file_id。
• <b>您消息的指纹</b> — 用来识别和标记 SPAM 广告消息。正常消息的指纹保留 30 天，
  被判为广告的保留 180 天。
• <b>被判定为广告的消息原文</b> — 保留 180 天，用于复核和误封申诉；判定有误的话，管理员放行时会把它们补发过去。
• <b>人机验证状态</b> — 这个不存就每次都需要做人机验证了。

<b>停止对话与删除信息</b>

• <code>/stop</code> 之后 Bot 不再转发您的消息，也不会主动给您发消息（重新发 <code>/start</code> 前都无法对话）。
• 想删掉已保存的信息（对照表、指纹、拦截记录、原始消息），直接对我说一声，管理员会清理。"""


def _help_user_text() -> str:
    captcha = "" if disable_captcha else _CAPTCHA_LINE
    return _HELP_USER.replace("{captcha}", captcha)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """同一个 /help，按身份给两份不同的文案。"""
    if await _name_gate(update, context):
        return
    user = update.effective_user
    admin = _is_admin(user.id)
    # 打一行日志，方便排查身份判定
    logger.info(f"help uid={user.id} admin={admin}")
    text = _HELP_ADMIN if admin else _help_user_text()
    kwargs = {"parse_mode": "HTML"}
    # 在话题里问的就在话题里答，别飘到主群
    thread_id = getattr(update.message, "message_thread_id", None)
    if thread_id:
        kwargs["message_thread_id"] = thread_id
    await safe_reply(update, text, **kwargs)


async def privacy_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _name_gate(update, context):
        return
    await safe_reply(update, _PRIVACY, parse_mode="HTML")


async def stop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await _name_gate(update, context):
        return
    uid = update.effective_user.id
    _take_buffered(uid)
    _text_windows.pop(uid, None)
    _set_stopped(uid, True)
    logger.info(f"user stopped uid={uid}")
    await safe_reply(
        update,
        "已停止 ✅\n\n"
        "之后你发的消息我不会再转发，也不会主动给你发消息。\n"
        "想恢复随时发 /start。",
    )


async def clear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not _is_admin(user.id):
        return
    thread_id = update.message.message_thread_id
    if not thread_id:
        await safe_reply(update, "请在具体的话题里使用 /clear。")
        return

    target_user_id = None
    with db_session() as s:
        if u := s.query(User).filter(User.message_thread_id == thread_id).first():
            target_user_id = u.user_id
            u.message_thread_id = 0
        s.query(FormnStatus).filter(FormnStatus.message_thread_id == thread_id).delete()

    try:
        await context.bot.delete_forum_topic(update.effective_chat.id, thread_id)
    except Exception as e:
        logger.warning(f"delete topic failed: {e}")

    if target_user_id:
        _text_windows.pop(target_user_id, None)
    if not is_delete_user_messages or not target_user_id:
        return

    with db_session() as s:
        msg_ids = [
            m.user_chat_message_id
            for m in s.query(MessageMap).filter(MessageMap.user_id == target_user_id).all()
        ]
        # 映射表一起删，否则只增不减
        s.query(MessageMap).filter(MessageMap.user_id == target_user_id).delete()

    for i in range(0, len(msg_ids), 100):
        try:
            await context.bot.delete_messages(target_user_id, msg_ids[i : i + 100])
        except Exception as e:
            logger.warning(f"delete user messages failed: {e}")


async def broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not _is_admin(user.id):
        return
    if not update.message.reply_to_message:
        await safe_reply(update, "这条指令需要回复一条消息，被回复的消息将被广播。")
        return
    context.job_queue.run_once(
        _broadcast,
        0,
        data=f"{update.message.reply_to_message.id}_{update.effective_chat.id}",
    )


async def _broadcast(context: ContextTypes.DEFAULT_TYPE):
    msg_id, chat_id = context.job.data.split("_")
    with db_session() as s:
        users = [u.user_id for u in s.query(User).all()]

    done = failed = 0
    for uid in users:
        if _is_admin(uid):
            continue
        for _ in range(3):
            try:
                await context.bot.copy_message(uid, chat_id, int(msg_id))
                done += 1
                break
            except RetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except Forbidden:
                failed += 1
                break
            except Exception as e:
                logger.debug(f"broadcast to {uid} failed: {e}")
                failed += 1
                break
        # 主动节流，约 20 条/秒
        await asyncio.sleep(0.05)

    logger.info(f"broadcast done: {done} ok, {failed} failed")


async def _redeliver_blocked(context: ContextTypes.DEFAULT_TYPE, uid: int) -> int:
    """把被拦下的消息补发进后台话题，返回成功条数。

    按 message_id 原样 copy，媒体和排版都不变；消息已被用户撤回时退回发原文。
    """
    rows = spam_store.held_messages(uid)
    if not rows:
        return 0

    tg_user = _user_stub(uid, _load_user(uid))
    thread_id = await ensure_thread(context, tg_user)
    done = 0
    for r in rows:
        sent = None
        try:
            sent, thread_id = await _copy_into_topic(
                context, uid, tg_user, thread_id, r["chat_id"], r["message_id"]
            )
        except Exception as e:
            logger.warning(f"redeliver failed uid={uid} msg={r['message_id']}: {e}")

        if sent is None:
            text = (r["text"] or "").strip()
            if not text:
                continue
            try:
                sent = await _retry(
                    lambda t=text: context.bot.send_message(
                        admin_group_id, t, message_thread_id=thread_id
                    )
                )
            except Exception as e:
                logger.warning(f"redeliver text failed uid={uid}: {e}")
                continue

        with db_session() as s:
            s.add(
                MessageMap(
                    user_chat_message_id=r["message_id"],
                    group_chat_message_id=sent.message_id,
                    user_id=uid,
                )
            )
        done += 1
    return done


async def release_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not _is_admin(user.id):
        return
    if not context.args:
        await safe_reply(update, "用法：/release_user <user_id>")
        return
    try:
        uid = int(context.args[0])
    except ValueError:
        await safe_reply(update, "user_id 必须是数字")
        return

    captcha_engine.store.reset(uid)
    # 冷却期计数和静默标记都在内存里，不一起清掉的话放行等于没放
    captcha_engine.store.clear_blocked(uid)
    _silenced.pop(uid, None)
    _text_windows.pop(uid, None)
    # _pending 故意保留：验证前被扣住的那几条还在，他重新过验证时会被补发
    with db_session() as s:
        if u := s.query(User).filter(User.user_id == uid).first():
            u.message_thread_id = 0

    was_name_block = spam_store.is_foreign_name_blocked(uid)
    sent = await _redeliver_blocked(context, uid)
    spam_store.release_user(uid)
    if was_name_block:
        # 名字不会因为放行而变，不标成已通过的话下一条消息会再被拦一次
        captcha_engine.store.mark_passed(uid, time.time())
    await safe_reply(
        update,
        f"已放行 {uid}：验证状态与冷却已清除，静默已解除。\n"
        + (f"补发了 {sent} 条被拦下的消息。" if sent else "没有需要补发的消息。")
        + (
            "\n该账号是外文名误判，已直接标记为已验证，无需再过验证码。"
            if was_name_block
            else "\n验证前被扣住的那几条，他重新过验证后会自动补发；已随话题删掉的消息找不回来。"
        ),
    )


async def ban_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/ban <user_id>：删话题、清记录、拉黑，一次性清掉已经进来的广告号。"""
    if not _is_admin(update.effective_user.id):
        return
    if not context.args:
        await safe_reply(update, "用法：/ban <user_id>")
        return
    try:
        uid = int(context.args[0])
    except ValueError:
        await safe_reply(update, "user_id 必须是数字")
        return

    _pending.pop(uid, None)
    captcha_engine.store.mark_banned(uid)
    captcha_engine.store.clear_blocked(uid)
    await _drop_conversation(context, uid)
    await safe_reply(update, f"已封禁 {uid}，话题与后台消息已清空。")


def _keyword_arg(context: ContextTypes.DEFAULT_TYPE) -> str:
    # 词里可能有空格（"earn daily"），args 是按空格切的，拼回去
    return " ".join(context.args or []).strip()


async def block_word(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/block <词>：按当前广告类型临时加词，立即生效。"""
    if not _is_admin(update.effective_user.id):
        return
    word = _keyword_arg(context)
    if not word:
        await safe_reply(update, "用法：/block <词>，例如 /block 佩佩娃")
        return
    err = spam_filter.keywords.add(word, spam_filter.cfg.user_keyword_min_len)
    if err:
        await safe_reply(update, f"没加进去：{err}")
        return
    n = len(spam_filter.keywords.words())
    await safe_reply(update, f"已加入「{word}」，命中即拦。当前共 {n} 个词。")


async def unblock_word(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/unblock <词>：撤销误加的词。"""
    if not _is_admin(update.effective_user.id):
        return
    word = _keyword_arg(context)
    if not word:
        await safe_reply(update, "用法：/unblock <词>")
        return
    if not spam_filter.keywords.remove(word):
        await safe_reply(update, f"列表里没有「{word}」。")
        return
    await safe_reply(update, f"已移除「{word}」。")


async def blocklist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/blocklist：看当前自定义词。"""
    if not _is_admin(update.effective_user.id):
        return
    words = spam_filter.keywords.words()
    if not words:
        await safe_reply(
            update,
            "还没有自定义词。用 /block <词> 添加，也可以直接编辑\n"
            f"{spam_filter.keywords.path}（一行一个，# 开头是注释）。",
        )
        return
    shown = "、".join(words[:100])
    more = f"\n…另有 {len(words) - 100} 个" if len(words) > 100 else ""
    await safe_reply(update, f"自定义词 {len(words)} 个：\n{shown}{more}")


async def raw_message_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/raw：回复后台里转发的消息导出原始 JSON；或 /raw <用户ID> [消息ID]。"""
    if not _is_admin(update.effective_user.id):
        return
    msg = update.message
    uid = umid = 0
    if msg.reply_to_message is not None:
        with db_session() as s:
            m = (
                s.query(MessageMap)
                .filter(MessageMap.group_chat_message_id == msg.reply_to_message.message_id)
                .first()
            )
            if m:
                uid = m.user_id
                umid = m.user_chat_message_id or 0
    if not uid and context.args:
        try:
            uid = int(context.args[0])
            if len(context.args) > 1:
                umid = int(context.args[1])
        except ValueError:
            await safe_reply(
                update, "用法：回复一条转发消息后发 /raw，或 /raw <用户ID> [消息ID]"
            )
            return
    if not uid:
        await safe_reply(
            update, "请回复一条已转发的用户消息再发 /raw，或 /raw <用户ID> [消息ID]。"
        )
        return
    row = spam_store.get_raw(uid, umid or None)
    if row is None:
        await safe_reply(
            update,
            f"没找到 uid={uid}{f' message_id={umid}' if umid else ''} 的原始消息："
            "可能没通过验证、是相册分条没建映射，或已超过 30 天保留期。",
        )
        return
    payload = row["payload"] or ""
    filename = f"raw_{row['user_id']}_{row['message_id']}.json"
    when = datetime.fromtimestamp(row["ts"], TZ).strftime("%Y-%m-%d %H:%M:%S")
    try:
        await msg.reply_document(
            InputFile(io.BytesIO(payload.encode("utf-8")), filename=filename),
            caption=f"uid={row['user_id']} · message_id={row['message_id']} · {when}",
        )
    except Exception as e:
        logger.warning(f"raw document failed: {e}")
        await safe_reply(update, f"发送原始消息文件失败：{e}")


async def daily_spam_report(context: ContextTypes.DEFAULT_TYPE):
    text = build_daily_report(spam_store)
    for chunk in _split_message(text, 3800):
        try:
            await context.bot.send_message(admin_group_id, chunk)
        except Exception as e:
            logger.warning(f"daily report failed: {e}")


async def daily_prune(context: ContextTypes.DEFAULT_TYPE):
    n = spam_store.prune()
    captcha_engine.store.prune()
    # 令牌桶按 uid 存，不清理会跟着用户数一直涨
    cutoff = time.time() - 86400
    for k in [k for k, (_, ts) in _buckets.items() if ts < cutoff]:
        _buckets.pop(k, None)
    # 重复检测的每用户缓冲同样按 uid 存
    spam_filter.prune_memory()
    logger.info(f"pruned {n} spam rows")


def _split_message(text: str, limit: int) -> list[str]:
    out, buf = [], ""
    for line in text.split("\n"):
        if len(buf) + len(line) + 1 > limit:
            if buf:
                out.append(buf)
            buf = line
        else:
            buf = f"{buf}\n{line}" if buf else line
    if buf:
        out.append(buf)
    return out


async def _ensure_review_topic(context: ContextTypes.DEFAULT_TYPE):
    cached = context.bot_data.get("review_thread_id")
    if cached:
        return cached
    try:
        topic = await context.bot.create_forum_topic(admin_group_id, REVIEW_TOPIC_NAME)
        context.bot_data["review_thread_id"] = topic.message_thread_id
        return topic.message_thread_id
    except Exception as e:
        logger.warning(f"create review topic failed: {e}")
        return None


async def _maybe_escalate(uid: int, tg_user, context: ContextTypes.DEFAULT_TYPE):
    """同一用户当天被静默拦满 N 条，推一次到待审核话题。"""
    day_start = datetime.now(TZ).replace(
        hour=0, minute=0, second=0, microsecond=0
    ).timestamp()
    if spam_store.count_today_blocks(uid, day_start) != spam_filter.cfg.review_after_blocks:
        return

    rows = [r for r in spam_store.blocks_since(day_start) if r["user_id"] == uid]
    if not rows:
        return

    thread_id = await _ensure_review_topic(context)
    lines = [
        "⚠️ 疑似误封，请确认",
        f"{mention_html(uid, tg_user.full_name)}  ({uid})",
        f"今日已被静默拦截 {len(rows)} 条，最近几条：",
    ]
    for r in rows[-3:]:
        lines.append(f"「{preview_line(r['text'])}」")
    lines.append("")
    lines.append(f"放行：/release_user {uid}")
    try:
        await context.bot.send_message(
            admin_group_id,
            "\n".join(lines),
            message_thread_id=thread_id,
            parse_mode="HTML",
        )
    except Exception as e:
        logger.warning(f"escalate failed: {e}")


# 判为自动化的用户：整条链路静默一段时间，连验证码都不发
_SILENCE_TTL = 1800.0
_silenced: dict[int, float] = {}   # uid -> 解除时间


def _is_silenced(uid: int) -> bool:
    until = _silenced.get(uid)
    if until is None:
        return False
    if until < time.time():
        _silenced.pop(uid, None)
        return False
    return True


# 同时处理的更新上限，超出说明是脚本在灌
_BURST_MAX = 30
_inflight: dict[int, int] = {}


# 令牌桶：桶里 8 个，前 8 条直接放行，之后每 MESSAGE_INTERVAL 秒补 1 个；
# 固定间隔会把「连发 5 张图」拖成 20 秒。
_BUCKET_SIZE = 8
_BUCKET_USERS = 5000
_buckets: dict[int, tuple[float, float]] = {}  # uid -> (剩余令牌, 上次更新时间)


def _prune_buckets(now: float) -> None:
    if len(_buckets) <= _BUCKET_USERS:
        return
    cutoff = now - 3600
    for k in [k for k, (_, ts) in _buckets.items() if ts < cutoff]:
        _buckets.pop(k, None)


async def _rate_limit(uid: int) -> None:
    if not message_interval:
        return
    now = time.time()
    _prune_buckets(now)

    tokens, ts = _buckets.get(uid, (float(_BUCKET_SIZE), now))
    tokens = min(float(_BUCKET_SIZE), tokens + (now - ts) / message_interval)
    if tokens >= 1:
        _buckets[uid] = (tokens - 1, now)
        return

    wait = (1 - tokens) * message_interval
    _buckets[uid] = (0.0, now + wait)
    await asyncio.sleep(wait)


# 硬拒绝，但提示 5 分钟一次就够
_QUOTA_NOTICE_GAP = 300.0
_quota_notice: dict[int, float] = {}


async def _quota_reply(update: Update, uid: int, reason: str) -> None:
    now = time.time()
    last = _quota_notice.get(uid, 0.0)
    if now - last < _QUOTA_NOTICE_GAP:
        logger.info(f"quota-drop uid={uid}（已在 {int(now - last)} 秒前提示过）")
        return
    _quota_notice[uid] = now
    if len(_quota_notice) > 5000:
        cutoff = now - _QUOTA_NOTICE_GAP
        for k in [k for k, ts in _quota_notice.items() if ts < cutoff]:
            _quota_notice.pop(k, None)
    await safe_reply(update, reason)


def _album_started(msg) -> bool:
    """这一条是不是某个相册的后续元素（同组已经有落库记录）。"""
    if not msg.media_group_id:
        return False

    # 这一组刚发过 → 迟到的尾巴，不再算新相册
    key = _group_key(msg.chat.id, msg.media_group_id)
    sent_at = _sent_groups.get(key)
    if sent_at is not None:
        if time.time() - sent_at < _LATE_ALBUM_GRACE:
            logger.info(
                "相册迟到元素 group=%s msg=%s（该组已在 %.0f 秒前发出）",
                msg.media_group_id,
                msg.message_id,
                time.time() - sent_at,
            )
            return True
        _sent_groups.pop(key, None)

    with db_session() as s:
        return (
            s.query(MediaGroupMesssage.id)
            .filter(
                MediaGroupMesssage.media_group_id == msg.media_group_id,
                MediaGroupMesssage.chat_id == msg.chat.id,
            )
            .first()
            is not None
        )


async def forwarding_message_u2a(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    uid = user.id

    n = _inflight.get(uid, 0)
    if n >= _BURST_MAX:
        logger.info(f"burst-drop uid={uid} inflight={n}")
        return
    _inflight[uid] = n + 1
    try:
        lock = await user_lock(uid)
        async with lock:
            await _handle_u2a(update, context, user)
    finally:
        left = _inflight.get(uid, 1) - 1
        if left > 0:
            _inflight[uid] = left
        else:
            _inflight.pop(uid, None)


_RAW_PAYLOAD_LIMIT = 128 * 1024


def _raw_payload(msg) -> str:
    """把 Bot 实际收到的消息字段序列化成 JSON，用于复盘漏拦；不下载媒体文件。"""
    try:
        data = msg.to_dict()
    except Exception:
        data = {"_fallback": True}
        for k in (
            "message_id", "date", "text", "caption", "media_group_id",
            "contact", "external_reply", "reply_to_story", "reply_to_message",
            "reply_markup", "entities", "caption_entities",
        ):
            v = getattr(msg, k, None)
            if v is not None:
                data[k] = v if isinstance(v, (str, int, float, bool)) else repr(v)
    try:
        s = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)
    except Exception as e:
        s = json.dumps(
            {"error": f"serialize failed: {e}", "text": getattr(msg, "text", None)},
            ensure_ascii=False,
        )
    if len(s) > _RAW_PAYLOAD_LIMIT:
        s = s[:_RAW_PAYLOAD_LIMIT] + "…(truncated)"
    return s


def _text_links(msg) -> tuple[str, ...]:
    """text_link 的目标 URL 不在 text 里，不取出来等于看不见这个链接。"""
    out: list[str] = []
    ents = (
        *tuple(getattr(msg, "entities", None) or ()),
        *tuple(getattr(msg, "caption_entities", None) or ()),
    )
    for ent in ents:
        if getattr(ent, "type", "") == "text_link":
            url = getattr(ent, "url", None)
            if url:
                out.append(url)
    return tuple(dict.fromkeys(out))


def _is_external_reply(msg) -> bool:
    """回复了当前私聊之外的会话/故事：正常用户做不到，只能是构造消息夹带外部广告。"""
    if getattr(msg, "external_reply", None) is not None:
        return True
    if getattr(msg, "reply_to_story", None) is not None:
        return True
    rep = getattr(msg, "reply_to_message", None)
    if rep is not None:
        rc = getattr(getattr(rep, "chat", None), "id", None)
        mc = getattr(getattr(msg, "chat", None), "id", None)
        if rc is not None and mc is not None and rc != mc:
            return True
    return False


# 正常用户不会发的消息类型：字段 -> 拦截理由，要加类型往这里补一行
_RISKY_MSG_FIELDS = (
    ("contact", "联系人消息"),
    ("story", "故事/动态"),
    ("giveaway", "抽奖消息"),
    ("giveaway_winners", "抽奖消息"),
    ("giveaway_completed", "抽奖消息"),
    ("invoice", "账单消息"),
    ("paid_media", "付费媒体"),
    ("game", "游戏消息"),
    ("checklist", "清单消息"),
)


def _msg_field(msg, name):
    """PTB 未建模的新字段（如 checklist）只出现在 api_kwargs 里。"""
    val = getattr(msg, name, None)
    if val is not None:
        return val
    kw = getattr(msg, "api_kwargs", None)
    # api_kwargs 在 PTB 里是 mappingproxy，不能用 isinstance(dict) 判断
    return kw.get(name) if hasattr(kw, "get") else None


def _risky_types(msg) -> tuple[str, ...]:
    out: list[str] = []
    for attr, label in _RISKY_MSG_FIELDS:
        if _msg_field(msg, attr) is not None and label not in out:
            out.append(label)
    return tuple(out)


def _custom_emoji_count(msg) -> int:
    """会员专属自定义 Emoji 数量；checklist 的标题和任务实体不在 Message.entities 里。"""

    def etype(ent) -> str:
        t = ent.get("type", "") if isinstance(ent, dict) else getattr(ent, "type", "")
        return getattr(t, "value", t) or ""

    def count(ents) -> int:
        return sum(1 for e in (ents or ()) if etype(e) == "custom_emoji")

    n = count(getattr(msg, "entities", None)) + count(
        getattr(msg, "caption_entities", None)
    )
    ck = _msg_field(msg, "checklist")
    if ck:
        if isinstance(ck, dict):
            n += count(ck.get("title_entities"))
            for task in ck.get("tasks") or ():
                if isinstance(task, dict):
                    n += count(task.get("text_entities"))
        else:
            n += count(getattr(ck, "title_entities", None))
            for task in getattr(ck, "tasks", None) or ():
                n += count(getattr(task, "text_entities", None))
    return n


def _mention_count(msg) -> int:
    ents = (
        *tuple(getattr(msg, "entities", None) or ()),
        *tuple(getattr(msg, "caption_entities", None) or ()),
    )
    return sum(
        1
        for e in ents
        if getattr(e, "type", "") in ("mention", "text_mention")
    )


def _button_count(msg) -> int:
    rm = getattr(msg, "reply_markup", None)
    rows = getattr(rm, "inline_keyboard", None) or getattr(rm, "keyboard", None)
    if not rows:
        return 0
    try:
        return sum(len(row) for row in rows)
    except TypeError:
        return 0


async def _handle_u2a(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user,
    replayed: bool = False,
):
    uid = user.id
    msg = update.message

    # 用户已 /stop，静默丢弃；命令本身由独立 handler 处理
    if _is_stopped(uid):
        logger.info(f"stopped uid={uid} dropped msg={msg.message_id}")
        return

    if _is_silenced(uid):
        logger.info(f"silenced uid={uid} dropped msg={msg.message_id}")
        return

    if context.user_data.get("shadow_banned"):
        logger.info(f"shadow-banned {uid} dropped")
        return

    # 通过验证的用户：保存 Bot 实际收到的原始消息，留着复盘漏拦（30 天自动清理）
    if disable_captcha or captcha_engine.is_human(uid):
        try:
            spam_store.log_raw(uid, msg.id, time.time(), _raw_payload(msg))
        except Exception as e:
            logger.warning(f"raw log failed uid={uid}: {e}")

    # 引用会话外消息 / 正常人不会发的消息类型直接拦，放在验证码之前：不用给反馈
    external = _is_external_reply(msg)
    risky = _risky_types(msg)
    if external or risky:
        verdict = spam_filter.check(
            MsgInfo(
                user_id=uid,
                text=msg.text or msg.caption or "",
                name=user.full_name,
                username=user.username or "",
                is_new_user=not user_exists(uid),
                message_id=msg.id,
                chat_id=update.effective_chat.id,
                links=_text_links(msg),
                external_reply=external,
                risky_types=risky,
                mentions=_mention_count(msg),
                buttons=_button_count(msg),
                custom_emojis=_custom_emoji_count(msg),
            )
        )
        logger.info(
            f"blocked uid={uid} score={verdict.score} {verdict.reasons}"
        )
        return

    # 只对已验证用户整形；相册整组跳过，靠定时任务合并
    if not replayed and not msg.media_group_id and captcha_engine.is_human(uid):
        await _rate_limit(uid)

    gate = await check_human(update, context)

    if gate == GATE_STOP:
        return

    if gate == GATE_VERIFIED:
        # 在冷却期里刷过消息的号，即使最后答对了也不补发：
        # 验证前扣下的那几条正是广告，补发等于把广告亲手送进后台
        if captcha_engine.looks_automated(uid, limit=_AUTO_BLOCK_LIMIT):
            await _drop_automated(context, uid, "通关前在冷却期刷消息")
            return
        pending = _take_buffered(uid)
        if not pending:
            await safe_reply(update, "验证通过，请发送你的消息。")
            return
        await safe_reply(
            update,
            f"验证通过 ✅ 你刚才发的 {len(pending)} 条消息已经一并转发了，不用重发。",
        )
        for old in pending:
            try:
                await _handle_u2a(_Replay(old, user), context, user, replayed=True)
            except Exception as e:
                logger.exception(f"replay failed uid={uid}: {e}")
        return

    is_new = not user_exists(uid)
    text = msg.text or msg.caption or ""
    links = _text_links(msg)
    info = MsgInfo(
        user_id=uid,
        text=text,
        name=user.full_name,
        username=user.username or "",
        is_new_user=is_new,
        has_media=msg.effective_attachment is not None,
        message_id=msg.id,
        chat_id=update.effective_chat.id,
        links=links,
        mentions=_mention_count(msg),
        buttons=_button_count(msg),
        custom_emojis=_custom_emoji_count(msg),
    )

    # 近 3 分钟带文字的消息合并判：同账号 @+t.me 配对、合并关键词
    if text.strip() and not _is_admin_replied(uid):
        entries = _text_window_add(uid, msg, text, links)
        merged = "\n".join(e["text"] for e in entries)
        wd = spam_filter.check_window(
            info, merged, tuple(l for e in entries for l in e["links"])
        )
        if wd.block:
            logger.info(f"blocked window uid={uid} score={wd.score} {wd.reasons}")
            spam_store.log_block(
                uid,
                user.full_name,
                user.username or "",
                merged,
                normalize(merged),
                wd.score,
                wd.reasons,
                time.time(),
                True,
                is_new,
                message_id=msg.id,
                chat_id=update.effective_chat.id,
            )
            _text_windows.pop(uid, None)
            removed = await _retract_window(context, uid, entries)
            logger.info(f"window block uid={uid} 已撤回 {removed} 条已转发消息")
            return

    verdict = spam_filter.check(info)

    if verdict.block:
        # 静默失败：不回复、不转发、不建话题
        logger.info(f"blocked uid={uid} score={verdict.score} {verdict.reasons}")
        if verdict.silent:
            # 判为脚本：整条链路停 30 分钟，并把已经进了后台的话题一起删掉。
            # 不拉黑 —— 万一有人真的把同一句话说了三遍，30 分钟后还能回来
            _silenced[uid] = time.time() + _SILENCE_TTL
            logger.info(f"automation uid={uid} 静默 {int(_SILENCE_TTL / 60)} 分钟，清空后台话题")
            await _drop_conversation(context, uid)
        await _maybe_escalate(uid, user, context)
        return

    # 补发的不计配额；相册整组算一条（同组已落库则直接放行）
    if not replayed and not _album_started(msg):
        ok, reason = quota.allow(uid, captcha_engine.store.get_state(uid)[3])
        if not ok:
            await _quota_reply(update, uid, reason)
            return

    thread_id = await ensure_thread(context, user)

    with db_session() as s:
        f = (
            s.query(FormnStatus)
            .filter(FormnStatus.message_thread_id == thread_id)
            .first()
        )
        if f and f.status == "closed":
            await safe_reply(update, "对话已关闭，消息暂时无法送达。")
            return

    params = {}
    if msg.reply_to_message:
        with db_session() as s:
            m = (
                s.query(MessageMap)
                .filter(MessageMap.user_chat_message_id == msg.reply_to_message.message_id)
                .first()
            )
            if m:
                params["reply_to_message_id"] = m.group_chat_message_id
        # 被引用的消息可能已删，允许没有回复目标也照发
        params["allow_sending_without_reply"] = True

    if msg.media_group_id:
        media_type, file_id = _album_item(msg)
        with db_session() as s:
            s.add(
                MediaGroupMesssage(
                    chat_id=msg.chat.id,
                    message_id=msg.message_id,
                    media_group_id=msg.media_group_id,
                    is_header=False,
                    caption_html=msg.caption_html,
                    media_type=media_type,
                    file_id=file_id,
                )
            )
        await send_media_group_later(
            _MEDIA_GROUP_DELAY, uid, admin_group_id, msg.media_group_id, "u2a", context
        )
        return

    try:
        sent, thread_id = await _copy_into_topic(
            context,
            uid,
            user,
            thread_id,
            update.effective_chat.id,
            msg.id,
            recreate=not is_delete_topic_as_ban_forever,
            **params,
        )
    except BadRequest as e:
        # 不是话题丢失（那种已重建），多半是类型不支持或权限不足
        logger.warning(f"u2a send failed uid={uid}: {e}")
        if _is_thread_gone(e):
            # 封禁模式，或重建话题本身也失败了
            if is_delete_topic_as_ban_forever:
                await safe_reply(update, "对话已被关闭。")
            else:
                await safe_reply(update, "会话重置失败，请稍后再发一次。")
        else:
            await safe_reply(update, "这条消息没能转过去，换个格式再发一次试试。")
        return
    except Forbidden:
        # bot 被踢出群 / 被降权
        logger.error("u2a forbidden: bot 在后台群没有发言权限 uid=%s", uid)
        await safe_reply(update, "消息暂时无法送达，请联系管理员检查后台配置。")
        return
    except Exception as e:
        # 内部异常不回给用户，里面有 SQL 和文件路径
        logger.exception(f"u2a fatal uid={uid}: {e}")
        await safe_reply(update, "发送失败，请稍后重试。")
        return

    with db_session() as s:
        s.add(
            MessageMap(
                user_chat_message_id=msg.id,
                group_chat_message_id=sent.message_id,
                user_id=uid,
            )
        )


async def forwarding_message_a2u(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    thread_id = msg.message_thread_id
    if not thread_id:
        return

    user_id = 0
    with db_session() as s:
        u = s.query(User).filter(User.message_thread_id == thread_id).first()
        if u:
            user_id = u.user_id
    if not user_id:
        return

    if msg.forum_topic_created:
        with db_session() as s:
            s.add(FormnStatus(message_thread_id=thread_id, status="opened"))
        return

    if msg.forum_topic_closed:
        try:
            await context.bot.send_message(user_id, "对话已关闭，消息暂时无法送达。")
        except Exception as e:
            logger.debug(f"notify closed failed: {e}")
        with db_session() as s:
            f = s.query(FormnStatus).filter(FormnStatus.message_thread_id == thread_id).first()
            if f:
                f.status = "closed"
            else:
                s.add(FormnStatus(message_thread_id=thread_id, status="closed"))
        return

    if msg.forum_topic_reopened:
        try:
            await context.bot.send_message(user_id, "对话已重新打开，可以继续发送消息了。")
        except Exception as e:
            logger.debug(f"notify reopened failed: {e}")
        with db_session() as s:
            f = s.query(FormnStatus).filter(FormnStatus.message_thread_id == thread_id).first()
            if f:
                f.status = "opened"
            else:
                s.add(FormnStatus(message_thread_id=thread_id, status="opened"))
        return

    with db_session() as s:
        f = s.query(FormnStatus).filter(FormnStatus.message_thread_id == thread_id).first()
        if f and f.status == "closed":
            await safe_reply(update, "对话已关闭，请先打开话题。")
            return

    # 用户已 /stop：不推送，但要回执，否则管理员以为发出去了
    if _is_stopped(user_id):
        await safe_reply(
            update,
            f"该用户已发送 /stop 停止接收（{user_id}），这条没有送达。",
            message_thread_id=thread_id,
        )
        return

    # 管理员主动回复过 = 人工确认没问题，之后不再做跨消息窗口检测
    if _mark_admin_replied(user_id):
        logger.info(f"admin replied uid={user_id}：关闭跨消息检测")

    params = {}
    if msg.reply_to_message:
        with db_session() as s:
            m = (
                s.query(MessageMap)
                .filter(MessageMap.group_chat_message_id == msg.reply_to_message.message_id)
                .first()
            )
            if m:
                params["reply_to_message_id"] = m.user_chat_message_id
        params["allow_sending_without_reply"] = True

    if msg.media_group_id:
        media_type, file_id = _album_item(msg)
        with db_session() as s:
            s.add(
                MediaGroupMesssage(
                    chat_id=msg.chat.id,
                    message_id=msg.message_id,
                    media_group_id=msg.media_group_id,
                    is_header=False,
                    caption_html=msg.caption_html,
                    media_type=media_type,
                    file_id=file_id,
                )
            )
        await send_media_group_later(
            _MEDIA_GROUP_DELAY, msg.chat.id, user_id, msg.media_group_id, "a2u", context
        )
        return

    try:
        sent = await _retry(
            lambda: context.bot.copy_message(
                chat_id=user_id,
                from_chat_id=update.effective_chat.id,
                message_id=msg.id,
                **params,
            )
        )
    except Forbidden:
        # 100% 确定：用户把 bot 拉黑了 / 注销了账号。重试没有意义。
        logger.info(f"a2u forbidden: user {user_id} blocked the bot")
        await safe_reply(update, "对方已经拉黑了机器人，这条消息未送达。")
        return
    except BadRequest as e:
        logger.warning(f"a2u send failed to {user_id}: {e}")
        await safe_reply(update, "这条消息发不出去，可能是原消息已被删除。")
        return
    except Exception as e:
        logger.warning(f"a2u send failed to {user_id}: {e}")
        await safe_reply(update, "发送超时，对方可能没收到，建议重发一次。")
        return

    with db_session() as s:
        s.add(
            MessageMap(
                group_chat_message_id=msg.id,
                user_chat_message_id=sent.message_id,
                user_id=user_id,
            )
        )


async def on_edited_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """用户改了消息之后，后台看到的还是旧内容。"""
    msg = update.edited_message
    if not msg:
        return
    user = update.effective_user
    if _is_stopped(user.id):
        return

    with db_session() as s:
        u = s.query(User).filter(User.user_id == user.id).first()
        thread_id = u.message_thread_id if u else 0
    if not thread_id:
        return

    text = msg.text or msg.caption or ""
    if not text:
        return

    verdict = spam_filter.check(
        MsgInfo(
            user_id=user.id,
            text=text,
            name=user.full_name,
            username=user.username or "",
            is_new_user=False,
            links=_text_links(msg),
            external_reply=_is_external_reply(msg),
            risky_types=_risky_types(msg),
            mentions=_mention_count(msg),
            buttons=_button_count(msg),
            custom_emojis=_custom_emoji_count(msg),
        )
    )
    if verdict.block:
        logger.info(f"edited message blocked uid={user.id} {verdict.reasons}")
        return

    try:
        await context.bot.send_message(
            admin_group_id,
            f"✏️ 对方修改了消息：\n「{preview_line(text, 200)}」",
            message_thread_id=thread_id,
        )
    except Exception as e:
        logger.debug(f"edited notify failed: {e}")


async def _handle_conflict(context: ContextTypes.DEFAULT_TYPE, err: Conflict) -> None:
    """getUpdates 撞车。

    网络抖动后旧的长轮询在 Telegram 侧还挂着，重连时会撞一次，PTB 自己会重试；
    只有短时间内反复撞，才说明确实有第二个进程在用同一个 token。
    """
    now = time.time()
    first = context.bot_data.get("conflict_first", now)
    if now - first > 600:
        context.bot_data["conflict_first"] = first = now
        context.bot_data["conflict_count"] = 0
    n = context.bot_data.get("conflict_count", 0) + 1
    context.bot_data["conflict_count"] = n

    if n < 3:
        logger.warning(f"轮询撞车（多半是网络抖动，会自动重连）：{err}")
        return

    logger.error(f"10 分钟内第 {n} 次轮询撞车，同一个 token 很可能有第二个轮询源")
    if n > 3:
        return

    try:
        await context.bot.send_message(
            admin_group_id,
            "⚠️ 10 分钟内撞车 3 次，同一个 bot token 可能有两个轮询源。\n"
            "确认没有第二台机器、第二个进程或另一份部署在跑：\n"
            "<code>ps -ef | grep -i interactive-bot</code>\n"
            "若确实是单实例，这类冲突会自行恢复，可忽略。",
            parse_mode="HTML",
        )
    except Exception:
        pass


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """更新处理链的最外层兜底。"""
    err = context.error

    # 不能 isinstance(err, NetworkError)：BadRequest 也是子类
    if _is_retryable(err):
        logger.warning(f"网络异常（可自愈）：{type(err).__name__}: {err}")
        return

    # 轮询撞车不是代码错误，逐次打 traceback 只会把真问题淹掉
    if isinstance(err, Conflict):
        await _handle_conflict(context, err)
        return

    if isinstance(err, RetryAfter):
        logger.warning(f"被 Telegram 限速：{err.retry_after} 秒")
        return

    logger.error(
        f"Exception while handling an update: {type(err).__name__}: {err}",
        exc_info=err,
    )

    # 限频通知管理员
    now = time.time()
    last = context.bot_data.get("last_error_alert", 0)
    if now - last < 300:
        return
    context.bot_data["last_error_alert"] = now

    try:
        await context.bot.send_message(
            admin_group_id,
            f"⚠️ 机器人出现异常\n<code>{type(err).__name__}: "
            f"{str(err)[:300]}</code>",
            parse_mode="HTML",
        )
    except Exception:
        pass


# 命令菜单：管理员那份只挂后台群
_USER_COMMANDS = [
    BotCommand("start", "开始 / 恢复接收"),
    BotCommand("help", "使用说明"),
    BotCommand("privacy", "我保存了你哪些信息"),
    BotCommand("stop", "停止接收消息"),
]

_ADMIN_GROUP_COMMANDS = _USER_COMMANDS + [
    BotCommand("status", "查看完整运行状态"),
    BotCommand("clear", "在话题里发送：关闭会话并删除话题"),
    BotCommand("broadcast", "回复一条消息发送：广播给全部用户"),
    BotCommand("release_user", "放行用户：/release_user 用户ID"),
    BotCommand("ban", "删话题并封禁：/ban 用户ID"),
    BotCommand("block", "加过滤词：/block 关键词"),
    BotCommand("unblock", "删过滤词：/unblock 关键词"),
    BotCommand("blocklist", "查看当前过滤词"),
    BotCommand("raw", "导出原始消息：回复消息或 /raw 用户ID"),
]

# 管理员私聊时输入框里也多一个 /status，普通用户看不到
_ADMIN_PRIVATE_COMMANDS = _USER_COMMANDS + [
    BotCommand("status", "查看完整运行状态"),
]


async def post_init(application):
    try:
        await application.bot.set_my_commands(_USER_COMMANDS)
    except Exception as e:
        logger.warning(f"设置用户命令菜单失败: {e}")

    try:
        await application.bot.set_my_commands(
            _ADMIN_GROUP_COMMANDS, scope=BotCommandScopeChat(chat_id=admin_group_id)
        )
    except Exception as e:
        logger.info(f"后台群命令菜单未生效: {e}")

    for aid in admin_user_ids:
        try:
            await application.bot.set_my_commands(
                _ADMIN_PRIVATE_COMMANDS, scope=BotCommandScopeChat(chat_id=aid)
            )
        except Exception as e:
            logger.info(f"管理员 {aid} 私聊命令菜单未生效: {e}")


_LOCK_FH = None


def _single_instance_lock():
    """同目录只允许一个进程轮询，抢不到锁直接退出。

    两个进程用同一个 token 轮询时，Telegram 会不停返回 Conflict，
    双方都收不到消息。与其让它跑起来再报错，不如启动时就挡住。
    """
    global _LOCK_FH

    lock_path = os.path.join(ASSETS_DIR, f"{app_name}.lock")
    pid_path = os.path.join(ASSETS_DIR, f"{app_name}.pid")
    # 锁和数据分开：Windows 的区段锁连读取都会拒绝，pid 写在锁文件里就读不出来
    fh = os.fdopen(os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644), "r+")
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        holder = ""
        try:
            with open(pid_path, encoding="utf-8") as f:
                holder = f.read(32).strip()
        except OSError:
            pass
        fh.close()
        logger.error(
            f"已有实例在运行{f'（pid={holder}）' if holder else ''}，本次启动终止：{lock_path}"
        )
        raise SystemExit(1)

    with open(pid_path, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))
    # 挂在模块级，避免调用方丢掉返回值后句柄被回收、锁提前释放
    _LOCK_FH = fh
    return fh


if __name__ == "__main__":
    os.makedirs(ASSETS_DIR, exist_ok=True)
    # 先抢锁再碰数据库：两个进程同时建表会撞 SQLite 写锁
    _lock = _single_instance_lock()  # 必须活到进程结束，否则锁会被回收
    _prepare_db()

    pickle_persistence = PicklePersistence(
        filepath=os.path.join(ASSETS_DIR, f"{app_name}.pickle")
    )
    application = (
        ApplicationBuilder()
        .token(bot_token)
        .persistence(persistence=pickle_persistence)
        # 并发前提：per-operation Session + 每用户锁
        .concurrent_updates(True)
        # 放宽超时：跨境线路按默认 5 秒太紧
        .connect_timeout(15.0)
        .read_timeout(15.0)
        .write_timeout(30.0)
        .media_write_timeout(60.0)
        .pool_timeout(5.0)
        .post_init(post_init)
        .build()
    )

    application.add_handler(CommandHandler("start", start, filters.ChatType.PRIVATE))
    # /status 不挂位置过滤器：普通用户私聊与其他群在函数内部静默忽略
    application.add_handler(CommandHandler("status", status_cmd))
    # /help 不限私聊：管理员在话题里也能随手查，回复会跟到同一个话题
    application.add_handler(CommandHandler("help", help_cmd))
    application.add_handler(CommandHandler("privacy", privacy_cmd, filters.ChatType.PRIVATE))
    application.add_handler(CommandHandler("stop", stop_cmd, filters.ChatType.PRIVATE))
    application.add_handler(
        MessageHandler(~filters.COMMAND & filters.ChatType.PRIVATE, forwarding_message_u2a)
    )
    application.add_handler(
        MessageHandler(
            filters.UpdateType.EDITED_MESSAGE & filters.ChatType.PRIVATE,
            on_edited_message,
        )
    )
    application.add_handler(
        MessageHandler(
            ~filters.COMMAND & filters.Chat([admin_group_id]), forwarding_message_a2u
        )
    )
    for cmd, fn in (
        ("clear", clear),
        ("broadcast", broadcast),
        ("release_user", release_user),
        ("ban", ban_user),
        ("block", block_word),
        ("unblock", unblock_word),
        ("blocklist", blocklist),
        ("raw", raw_message_cmd),
    ):
        application.add_handler(CommandHandler(cmd, fn, filters.Chat([admin_group_id])))

    application.add_error_handler(error_handler)

    application.job_queue.run_daily(
        daily_spam_report, time=dtime(9, 0, tzinfo=TZ), name="daily_spam_report"
    )
    application.job_queue.run_daily(daily_prune, time=dtime(4, 0, tzinfo=TZ), name="daily_prune")

    application.run_polling()
