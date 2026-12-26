import json
import os
import re
import base64
import hashlib
import inspect
import hmac
import struct
import shutil
import secrets
import sqlite3
import time
import asyncio
import io
import qrcode
try:
    import flet_video as ftv
except Exception:
    ftv = None
try:
    import flet_audio as fta
except Exception:
    fta = None
try:
    import flet_audio_recorder as far
except Exception:
    far = None
try:
    import flet_secure_storage as fss
except Exception:
    fss = None
from dataclasses import dataclass
from pathlib import Path
import data_main as dm
import i18n
import e2ee
import qrscan
import flet as ft
from notify_ext import Notifier

PREFIX = "oleander.chatx."
# 好友申请等控制消息：走普通消息通道，data 以此前缀开头，不会存进聊天记录
CTRL = "\x01ocx:"
MAX_MSG_BYTES = 5000  # 加密+base64 后需 < 服务器 8000 字符上限
# 文件直传：只在双方在线时实时转发，服务端不落盘、不排队。文件不走离线消息通道。
FILEMSG = "\x02ocxf:"                       # 聊天记录里文件消息的标记（后面跟元数据 json）
FILE_CHUNK = dm.FILE_CHUNK                 # 每段原始字节
MAX_FILE_BYTES = 100 * 1024 * 1024         # 分段重传后可放宽到 100MB；断线仍不跨连接续传
FILE_WINDOW = dm.FILE_WINDOW
FILE_ACK_TIMEOUT = dm.FILE_ACK_TIMEOUT
FILE_MAX_RETRY = dm.FILE_MAX_RETRY
DATA_DIR = os.getenv("FLET_APP_STORAGE_DATA", ".")
DOWNLOAD_DIR = os.path.join(DATA_DIR, "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# 把「文件」拆成四类：图片 / 视频 / 文档 / 其他。分类只按扩展名，不读文件内容，
# 因此加密传输、分段校验、重传协议完全不用改；只是入口、落盘目录和气泡渲染分开。
IMAGE_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".avif",
    ".heic", ".heif", ".tif", ".tiff", ".ico",
}
VIDEO_EXTS = {
    ".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".3gp",
    ".flv", ".wmv", ".mpeg", ".mpg",  # 不含 .ts：它更常见的是 TypeScript 源码
}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wma"}
def contain_fit() -> dict:
    """图片 fit 枚举在不同 Flet 版本里叫 ImageFit 或 BoxFit：拿不到就不传，用默认值。"""
    for enum_name in ("ImageFit", "BoxFit"):
        v = getattr(getattr(ft, enum_name, None), "CONTAIN", None)
        if v is not None:
            return {"fit": v}
    return {}


FID_RE = re.compile(r"[0-9a-f]{16}")  # secrets.token_hex(8)
# 这些类型「打开」等于直接执行或在浏览器里运行，必须先二次确认
RISKY_EXTS = {
    ".exe", ".msi", ".bat", ".cmd", ".com", ".scr", ".ps1", ".vbs", ".js", ".jse", ".wsf",
    ".jar", ".sh", ".bash", ".desktop", ".appimage", ".apk", ".app", ".command", ".lnk",
    ".py", ".pl", ".rb", ".reg", ".dll", ".so", ".html", ".htm", ".svg", ".xml",
}
DOC_EXTS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".txt", ".md", ".markdown", ".csv", ".rtf", ".odt", ".ods", ".odp",
    ".epub", ".mobi", ".tex", ".html", ".htm", ".xml", ".json", ".log",
}
KINDS = ("image", "video", "audio", "doc", "file")
KIND_DIR = {"image": "images", "video": "videos", "audio": "audio", "doc": "docs", "file": "others"}
KIND_LABEL = {"image": "图片", "video": "视频", "audio": "音频", "doc": "文档", "file": "文件"}
KIND_EMOJI = {"image": "🖼️", "video": "🎬", "audio": "🎵", "doc": "📄", "file": "📎"}
# 选择文件时的扩展名白名单（Flet 的 allowed_extensions 不带点）；None = 不限制
PICK_EXTS = {
    "image": sorted(e[1:] for e in IMAGE_EXTS),
    "video": sorted(e[1:] for e in VIDEO_EXTS),
    "audio": sorted(e[1:] for e in AUDIO_EXTS),
    "doc": sorted(e[1:] for e in DOC_EXTS),
    "file": None,
}
PREVIEW_MAX_BYTES = 6 * 1024 * 1024  # 超过就只显示卡片，不把大图 base64 塞进控件树
for _d in set(KIND_DIR.values()):
    os.makedirs(os.path.join(DOWNLOAD_DIR, _d), exist_ok=True)
db = sqlite3.connect(os.path.join(DATA_DIR, "chat.db"), check_same_thread=False)
db.execute(
    """CREATE TABLE IF NOT EXISTS messages(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        friend TEXT, is_me INTEGER, text TEXT, ts REAL)"""
)
db.commit()
# 迁移：旧表没有 me 列，聊天记录不分账号。加列后旧记录 me=''，
# 首次登录时由 claim_legacy_messages 认领（仅当库里还没有任何账号的记录）。
if "me" not in [r[1] for r in db.execute("PRAGMA table_info(messages)").fetchall()]:
    db.execute("ALTER TABLE messages ADD COLUMN me TEXT NOT NULL DEFAULT ''")
db.execute("DROP INDEX IF EXISTS idx_friend")
db.execute("CREATE INDEX IF NOT EXISTS idx_me_friend ON messages(me, friend, ts)")
# Remove the legacy plaintext identity table entirely; private keys are memory-only.
db.execute("DROP TABLE IF EXISTS identity")
db.execute(
    "CREATE TABLE IF NOT EXISTS peer_key(me TEXT, acc TEXT, pk TEXT, PRIMARY KEY(me, acc))"
)
db.execute("CREATE TABLE IF NOT EXISTS contact_card(me TEXT, acc TEXT, uid TEXT, card TEXT, PRIMARY KEY(me, acc))")
db.execute("CREATE TABLE IF NOT EXISTS pending_friend(me TEXT, request_id TEXT, card TEXT, PRIMARY KEY(me, request_id))")
if "edpk" not in [r[1] for r in db.execute("PRAGMA table_info(peer_key)").fetchall()]:
    db.execute("ALTER TABLE peer_key ADD COLUMN edpk TEXT")
# v3 文本信封：设备 ID、发送计数器、已收到的计数器、已处理的服务器消息 ID
db.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
db.execute("CREATE TABLE IF NOT EXISTS send_ctr(me TEXT, acc TEXT, ctr INTEGER, PRIMARY KEY(me, acc))")
db.execute("CREATE TABLE IF NOT EXISTS seen_ctr(me TEXT, acc TEXT, dev TEXT, ctr INTEGER, PRIMARY KEY(me, acc, dev, ctr))")
db.execute("CREATE TABLE IF NOT EXISTS seen_mid(me TEXT, mid TEXT, PRIMARY KEY(me, mid))")
# 本地聊天记录使用登录 PIN 派生的独立密钥加密；频道是唯一例外。
db.execute("CREATE TABLE IF NOT EXISTS chat_crypto(me TEXT PRIMARY KEY, salt BLOB NOT NULL)")
db.execute("CREATE TABLE IF NOT EXISTS local_spaces(me TEXT PRIMARY KEY, payload TEXT NOT NULL)")
db.commit()


_me = {"acc": ""}  # 当前登录账号；所有聊天记录读写都按它过滤


def set_current_account(acc: str):
    _me["acc"] = str(acc or "").lower()


def claim_legacy_messages(acc: str):
    """升级前的旧记录没有归属：只有库里还没有任何账号的记录时，才归给当前登录账号。"""
    acc = str(acc or "").lower()
    if not acc:
        return
    owned = db.execute("SELECT 1 FROM messages WHERE me!='' LIMIT 1").fetchone()
    if owned is None:
        db.execute("UPDATE messages SET me=? WHERE me=''", (acc,))
        db.commit()


_history_pin = {"value": ""}
_HISTORY_PREFIX = "H1:"


def _history_key(me: str) -> bytes:
    pin = _history_pin["value"]
    if not pin:
        raise ValueError("本地聊天记录需要重新输入登录 PIN 才能解锁")
    row = db.execute("SELECT salt FROM chat_crypto WHERE me=?", (me,)).fetchone()
    if row:
        salt = bytes(row[0])
    else:
        salt = secrets.token_bytes(16)
        db.execute("INSERT OR IGNORE INTO chat_crypto(me, salt) VALUES(?,?)", (me, salt))
        db.commit()
        salt = bytes(db.execute("SELECT salt FROM chat_crypto WHERE me=?", (me,)).fetchone()[0])
    from argon2.low_level import Type, hash_secret_raw
    return hash_secret_raw(pin.encode("utf-8"), salt, time_cost=2, memory_cost=32768,
                           parallelism=1, hash_len=32, type=Type.ID)


def _history_encrypt(me: str, text: str) -> str:
    key = _history_key(me)
    nonce = secrets.token_bytes(12)
    aad = ("ocx-history-v1|" + me).encode()
    return _HISTORY_PREFIX + base64.b64encode(nonce + e2ee.ChaCha20Poly1305(key).encrypt(nonce, text.encode("utf-8"), aad)).decode("ascii")


def _history_decrypt(me: str, value: str) -> str:
    if not value.startswith(_HISTORY_PREFIX):
        # One-time migration of legacy plaintext rows after PIN unlock.
        return value
    raw = base64.b64decode(value[len(_HISTORY_PREFIX):], validate=True)
    nonce, ciphertext = raw[:12], raw[12:]
    return e2ee.ChaCha20Poly1305(_history_key(me)).decrypt(nonce, ciphertext, ("ocx-history-v1|" + me).encode()).decode("utf-8")


def save_message(friend: str, text: str, is_me: bool, ts: float | None = None, *, plaintext: bool = False):
    me = _me["acc"]
    stored = text if plaintext else _history_encrypt(me, text)
    db.execute("INSERT INTO messages(me, friend, is_me, text, ts) VALUES(?,?,?,?,?)",
               (me, friend, int(is_me), stored, ts or time.time()))
    db.commit()


def load_history(friend: str, limit: int = 200) -> list[tuple[bool, str]]:
    rows = db.execute("SELECT id, is_me, text FROM messages WHERE me=? AND friend=? ORDER BY ts DESC, id DESC LIMIT ?",
                      (_me["acc"], friend, limit)).fetchall()
    result = []
    for row_id, is_me, value in reversed(rows):
        plain = _history_decrypt(_me["acc"], value)
        if not value.startswith(_HISTORY_PREFIX) and not friend.startswith("channel:"):
            db.execute("UPDATE messages SET text=? WHERE id=?", (_history_encrypt(_me["acc"], plain), row_id))
        result.append((bool(is_me), plain))
    db.commit()
    return result


def last_of(friend: str) -> tuple[str, float]:
    row = db.execute("SELECT text, ts FROM messages WHERE me=? AND friend=? ORDER BY ts DESC, id DESC LIMIT 1",
                     (_me["acc"], friend)).fetchone()
    if not row:
        return "", 0
    try:
        text = row[0] if friend.startswith("channel:") else _history_decrypt(_me["acc"], row[0])
    except Exception:
        text = "🔒 已加密的本地记录"
    return display_text(text), row[1] or 0


def search_messages(q: str, limit: int = 50) -> list[tuple[str, str, float]]:
    # 用 instr 而不是 LIKE，避免用户输入 % 或 _ 被当成通配符；只搜当前账号的记录
    rows = db.execute(
        "SELECT friend, text, ts FROM messages "
        "WHERE me=? AND instr(lower(text), lower(?)) > 0 ORDER BY ts DESC, id DESC LIMIT ?",
        (_me["acc"], q, limit),
    ).fetchall()
    return [(f, display_text(t), ts) for f, t, ts in rows]


def peer_get(me: str, acc: str) -> str | None:
    row = db.execute("SELECT pk FROM peer_key WHERE me=? AND acc=?", (me, acc)).fetchone()
    return row[0] if row else None


def peer_set(me: str, acc: str, pk: str, edpk: str | None = None):
    db.execute("INSERT OR REPLACE INTO peer_key(me, acc, pk, edpk) VALUES(?,?,?,?)", (me, acc, pk, edpk))
    db.commit()


# ---- v3 信封的本地状态 ----
REPLAY_WINDOW = 1000  # 每个 (好友, 设备) 记住最近这么多个计数器；更旧的一律当作重放丢弃


def device_id() -> str:
    """这个安装的随机设备 ID。同一账号可以在多台设备登录，每台设备各有一条计数器序列，互不冲突。"""
    row = db.execute("SELECT v FROM meta WHERE k='dev'").fetchone()
    if row:
        return row[0]
    dev = secrets.token_hex(8)
    db.execute("INSERT OR IGNORE INTO meta(k, v) VALUES('dev', ?)", (dev,))
    db.commit()
    return db.execute("SELECT v FROM meta WHERE k='dev'").fetchone()[0]


def next_send_ctr(me: str, acc: str) -> int:
    row = db.execute("SELECT ctr FROM send_ctr WHERE me=? AND acc=?", (me, acc)).fetchone()
    ctr = (row[0] if row else 0) + 1
    db.execute("INSERT OR REPLACE INTO send_ctr(me, acc, ctr) VALUES(?,?,?)", (me, acc, ctr))
    db.commit()
    return ctr


def accept_ctr(me: str, acc: str, dev: str, ctr: int) -> bool:
    """收到 v3 消息后调用：计数器第一次出现返回 True 并记录；重复（重放）或太旧返回 False。"""
    mx = db.execute("SELECT MAX(ctr) FROM seen_ctr WHERE me=? AND acc=? AND dev=?", (me, acc, dev)).fetchone()[0]
    mx = -1 if mx is None else mx
    if ctr <= mx - REPLAY_WINDOW:
        return False
    try:
        db.execute("INSERT INTO seen_ctr(me, acc, dev, ctr) VALUES(?,?,?,?)", (me, acc, dev, ctr))
    except sqlite3.IntegrityError:
        return False
    if ctr > mx:
        db.execute("DELETE FROM seen_ctr WHERE me=? AND acc=? AND dev=? AND ctr<=?", (me, acc, dev, ctr - REPLAY_WINDOW))
    db.commit()
    return True


def mid_seen(me: str, mid: str) -> bool:
    return db.execute("SELECT 1 FROM seen_mid WHERE me=? AND mid=?", (me, mid)).fetchone() is not None


def mid_add(me: str, mid: str):
    """记下已处理的服务器消息 ID：服务器会在没收到回执时重发，靠它去重（旧格式 E2 消息也适用）。"""
    db.execute("INSERT OR IGNORE INTO seen_mid(me, mid) VALUES(?,?)", (me, mid))
    if db.execute("SELECT COUNT(*) FROM seen_mid WHERE me=?", (me,)).fetchone()[0] > 5000:
        db.execute("DELETE FROM seen_mid WHERE rowid IN (SELECT rowid FROM seen_mid WHERE me=? ORDER BY rowid LIMIT 500)", (me,))
    db.commit()



def contact_cards(me: str) -> list[str]:
    return [r[0] for r in db.execute("SELECT card FROM contact_card WHERE me=? ORDER BY acc", (me,)).fetchall()]


def save_contact_card(me: str, card: dict):
    db.execute("INSERT OR REPLACE INTO contact_card(me, acc, uid, card) VALUES(?,?,?,?)",
               (me, card["account"].lower(), card["uid"], json.dumps(card, ensure_ascii=False)))
    db.commit()


def delete_contact_card(me: str, acc: str):
    db.execute("DELETE FROM contact_card WHERE me=? AND acc=?", (me, acc.lower()))
    db.execute("DELETE FROM peer_key WHERE me=? AND acc=?", (me, acc.lower()))
    db.commit()


def save_pending_friend(me: str, request_id: str, card: dict):
    db.execute("INSERT OR REPLACE INTO pending_friend(me, request_id, card) VALUES(?,?,?)",
               (me, request_id, json.dumps(card, ensure_ascii=False)))
    db.commit()


def load_pending_friends(me: str) -> dict[str, dict]:
    return {request_id: json.loads(card) for request_id, card in
            db.execute("SELECT request_id, card FROM pending_friend WHERE me=?", (me,)).fetchall()}


def delete_pending_friend(me: str, request_id: str):
    db.execute("DELETE FROM pending_friend WHERE me=? AND request_id=?", (me, request_id))
    db.commit()


def delete_history(friend: str):
    db.execute("DELETE FROM messages WHERE me=? AND friend=?", (_me["acc"], friend))
    db.commit()


def display_text(t: str) -> str:
    """好友列表 / 搜索结果只显示可读部分，隐藏文件元数据。"""
    return t.split(FILEMSG, 1)[0] if FILEMSG in t else t


def fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(65536), b""):
            h.update(b)
    return h.hexdigest()


def block_sum(raw: bytes) -> str:
    """每段的短摘要：AEAD tag 之外再做一次显式分段校验，方便定位坏块。"""
    return hashlib.sha256(raw).hexdigest()[:16]


def file_kind(name_or_path: str) -> str:
    """按扩展名分类；未知扩展名一律归「其他文件」。"""
    ext = os.path.splitext(str(name_or_path or ""))[1].lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in AUDIO_EXTS:
        return "audio"
    if ext in DOC_EXTS:
        return "doc"
    return "file"


def kind_dir(kind: str) -> str:
    d = os.path.join(DOWNLOAD_DIR, KIND_DIR.get(kind, "others"))
    os.makedirs(d, exist_ok=True)
    return d


def safe_filename(name: str) -> str:
    """只取文件名部分，挡住 ../ 之类的路径穿越。"""
    name = os.path.basename(str(name or "file").replace("\\", "/"))
    name = re.sub(r"[^\w.\- ]", "_", name).strip()
    return name[:120] or "file"


def unique_path(name: str, kind: str = "file") -> str:
    """按类别落到 downloads/images|videos|docs|others，同名自动加序号。"""
    base = safe_filename(name)
    root = kind_dir(kind)
    p = os.path.join(root, base)
    if not os.path.exists(p):
        return p
    stem, ext = os.path.splitext(base)
    for i in range(1, 1000):
        p = os.path.join(root, f"{stem}-{i}{ext}")
        if not os.path.exists(p):
            return p
    return os.path.join(root, f"{stem}-{secrets.token_hex(4)}{ext}")


def make_file_text(name: str, size: int, path: str, kind: str | None = None) -> str:
    k = kind if kind in KINDS else file_kind(name or path)
    meta = json.dumps(
        {"name": name, "size": int(size), "path": path, "kind": k},
        ensure_ascii=False,
    )
    label = KIND_LABEL[k]
    return f"{KIND_EMOJI[k]} [{label}] {name}（{fmt_size(size)}）" + FILEMSG + meta


def parse_file_text(t: str) -> dict | None:
    """旧记录没有 kind 字段，按文件名推断，保证历史聊天记录照样能渲染。"""
    if FILEMSG not in t:
        return None
    try:
        m = json.loads(t.split(FILEMSG, 1)[1])
    except (ValueError, IndexError):
        return None
    m["kind"] = m.get("kind") if m.get("kind") in KINDS else file_kind(
        m.get("name") or m.get("path") or ""
    )
    return m


_preview_cache: dict[str, str] = {}


def image_b64(path: str) -> str | None:
    """小图转 base64 内嵌预览（跨桌面/Web 都能显示）；过大或读失败返回 None。"""
    if not path or not os.path.isfile(path):
        return None
    try:
        st = os.stat(path)
        if st.st_size > PREVIEW_MAX_BYTES or st.st_size == 0:
            return None
        key = f"{path}:{int(st.st_mtime)}:{st.st_size}"
        hit = _preview_cache.get(key)
        if hit is not None:
            return hit
        with open(path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        if len(_preview_cache) > 32:
            _preview_cache.clear()
        _preview_cache[key] = b64
        return b64
    except Exception:
        return None


def fmt_ago(t: float) -> str:
    dt = time.time() - t
    if dt < 86400:
        h, m = int(dt // 3600), int((dt % 3600) // 60)
        return f"{h}h前" if h > 0 else (f"{m}m前" if m > 0 else "刚刚")
    return time.strftime("%m-%d", time.localtime(t))


drafts: dict[str, str] = {}


@dataclass
class State:
    tab: int = 0
    friend: str | None = None
    show_settings: bool = False
    logged_in: bool = False


def pad(h: float = 0, v: float = 0) -> ft.Padding:
    return ft.Padding(left=h, top=v, right=h, bottom=v)


def err_text(e: Exception) -> str:
    if isinstance(e, asyncio.TimeoutError):
        return "服务器无响应"
    return str(e) or type(e).__name__


async def main(page: ft.Page):
    page.title = "OleanderChatX"
    page.theme = ft.Theme(color_scheme_seed=ft.Colors.TEAL, use_material3=True)
    page.theme_mode = ft.ThemeMode.LIGHT
    page.padding = 0

    prefs = ft.SharedPreferences()
    secure_storage = None  # Service 延后到首帧渲染后注册
    recorder = None
    oleander_data = dm.oleander_chat_data(prefs, PREFIX)
    await oleander_data.load()
    oleander_data.settings.lang = i18n.normalize_language(oleander_data.settings.lang)
    tr = lambda key: i18n.translate(key, oleander_data.settings.lang)
    page.theme_mode = (
        ft.ThemeMode.DARK if oleander_data.settings.dark else ft.ThemeMode.LIGHT
    )

    state = State()
    ui = {
        "msg_list": None, "left": None, "items": None,
        "wide": True, "q": "", "file_status": None,
        "fp": None,  # FilePicker 延迟到首帧渲染后再创建（见 ensure_file_picker）
    }
    connected = False  # 网络是否连通（断线时为 False，会自动重连）
    incoming_files: dict[str, dict] = {}   # 正在接收：file_id -> 元信息 + 乱序缓冲
    pick_target: dict = {"friend": None, "kind": "file"}  # 选文件时锁定的会话与类别
    pending_save: dict = {"src": None}     # 「另存为」待复制的源文件
    layout_wide: bool | None = None
    _recv_task: asyncio.Task | None = None
    _dialog = {"d": None}
    pending_friend_requests: dict[str, dict] = {}
    groups: dict[str, list[str]] = {}
    channels: dict[str, list[str]] = {}

    def save_spaces():
        raw = json.dumps({"groups": groups, "channels": channels}, ensure_ascii=False, separators=(",", ":"))
        encrypted = _history_encrypt(oleander_data.acc, raw)
        db.execute("INSERT OR REPLACE INTO local_spaces(me, payload) VALUES(?,?)", (oleander_data.acc, encrypted))
        db.commit()

    def load_spaces():
        row = db.execute("SELECT payload FROM local_spaces WHERE me=?", (oleander_data.acc,)).fetchone()
        if not row:
            return
        try:
            payload = json.loads(_history_decrypt(oleander_data.acc, row[0]))
            groups.clear(); groups.update({str(k): list(v) for k, v in payload.get("groups", {}).items()})
            channels.clear(); channels.update({str(k): list(v) for k, v in payload.get("channels", {}).items()})
        except Exception as ex:
            print("OLEANDER: local spaces unavailable", repr(ex), flush=True)

    # ---------------- 后台运行 / 通知 / 托盘 ----------------
    def open_chat_from_notification(acc: str):
        state.tab, state.show_settings = 0, False
        state.friend = acc if acc in oleander_data.friend else None
        refresh()

    notifier = Notifier(
        page, asyncio.get_running_loop(), on_open_chat=open_chat_from_notification
    )

    # ---------------- E2EE 状态 ----------------
    keys: dict = {"sk": None, "pk": None, "ed_sk": None, "ed_pk": None}  # 当前账号的身份密钥（私钥只在本机）
    key_warned: set[str] = set()  # 已弹过「密钥变更」提醒的好友

    # ---------------- 提示条 / 对话框（兼容新旧 Flet） ----------------
    def toast(msg: str):
        sb = ft.SnackBar(content=ft.Text(msg))
        if hasattr(page, "show_dialog"):
            page.show_dialog(sb)
        else:
            page.snack_bar = sb
            sb.open = True
            page.update()

    def open_dialog(d: ft.AlertDialog):
        _dialog["d"] = d
        if hasattr(page, "show_dialog"):
            page.show_dialog(d)
        else:
            page.open(d)

    def close_dialog(e=None):
        if hasattr(page, "pop_dialog"):
            page.pop_dialog()
        elif _dialog["d"] is not None:
            page.close(_dialog["d"])

    # PIN/口令只在登录表单与进程内短暂存在，绝不写入 SharedPreferences。
    login_pin = {"value": ""}

    # ---------------- 连接 / 登录 / 收消息 ----------------
    async def do_login(silent: bool = False, register: bool = False) -> bool:
        """register=False：登录已有账号（账号不存在就报错）；register=True：注册新账号并登录。"""
        nonlocal connected
        s = oleander_data.get_settings
        what = "注册" if register else "登录"
        if not (s["server"] and s["account"] and (login_pin.get("value") or oleander_data.identity)):
            if not silent:
                toast(tr("login_fields_required"))
            return False
        try:
            if login_pin.get("value"):
                _history_pin["value"] = login_pin["value"]
            elif getattr(oleander_data, "_pin", ""):
                _history_pin["value"] = oleander_data._pin
            if not _history_pin["value"] and not silent:
                toast("请输入 PIN 才能解锁本地加密聊天记录")
                return False
            await oleander_data.close()
            await oleander_data.connect()
            if register:
                await oleander_data.register(s["account"], login_pin["value"])
            else:
                await oleander_data.login(s["account"], login_pin["value"])
            set_current_account(oleander_data.acc)
            claim_legacy_messages(oleander_data.acc)
            load_spaces()
            await setup_identity()
            login_pin["value"] = ""
            for raw_card in contact_cards(oleander_data.acc):
                try:
                    card = e2ee.parse_card(raw_card)
                    oleander_data.add_contact(card)
                    if not peer_get(oleander_data.acc, card["account"]):
                        peer_set(oleander_data.acc, card["account"], card["x25519"], card["ed25519"])
                except Exception as card_error:
                    print("OLEANDER: ignored invalid local contact", repr(card_error), flush=True)
            pending_friend_requests.clear()
            pending_friend_requests.update(load_pending_friends(oleander_data.acc))
            await sync_contact_store()
        except Exception as e:
            await oleander_data.close()
            if not silent:
                # 服务器中途关闭了客户端注册：和点「注册」时一样，改走网页注册
                if register and getattr(e, "code", None) == "register_disabled":
                    await open_web_register(bool(getattr(e, "extra", {}).get("web")))
                else:
                    toast(f"{what}失败：{err_text(e)}")
            return False
        connected = True
        if oleander_data.created and not silent:
            toast("注册成功，已登录")
        return True

    async def open_web_register(web_allowed: bool):
        """服务器不允许在客户端注册：打开同一服务器的网页注册页（此时还没填账号和口令）。"""
        if not web_allowed:
            toast("本服务器已关闭注册，请联系管理员")
            return
        url = oleander_data.web_url(oleander_data.settings.server)
        try:
            r = page.launch_url(url)
            if inspect.isawaitable(r):
                await r
            toast("本服务器不允许在客户端注册，已在浏览器打开网页注册页。注册完成后回到这里登录。")
        except Exception as ex:
            toast(f"请在浏览器打开 {url} 注册（无法自动打开：{err_text(ex)}）")

    def start_recv():
        nonlocal _recv_task
        if (
            _recv_task is not None
            and not _recv_task.done()
            and _recv_task is not asyncio.current_task()
        ):
            _recv_task.cancel()
        _recv_task = asyncio.create_task(recv_loop())

    async def accept_friend_request(msg: dict, accept: bool):
        sender = e2ee.parse_card(json.dumps(msg.get("card") or {}, ensure_ascii=False))
        if sender["uid"] != str(msg.get("from")):
            raise ValueError("好友申请身份不匹配")
        own = own_contact_card()
        data = None
        if accept:
            raw = e2ee.decrypt_bytes(keys["sk"], keys["pk"], sender["x25519"], msg["data"],
                                    aad_extra="friend-request-v1")
            embedded = e2ee.parse_card(raw.decode("utf-8"))
            if (embedded["uid"], embedded["account"], embedded["ed25519"], embedded["x25519"]) != (
                    sender["uid"], sender["account"], sender["ed25519"], sender["x25519"]):
                raise ValueError("申请名片与加密内容不一致")
            data = e2ee.encrypt_bytes(keys["sk"], keys["pk"], sender["x25519"],
                json.dumps(own, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                aad_extra="friend-reply-v1")
        await oleander_data.friend_reply(msg["request_id"], accept, own, data)
        if accept:
            oleander_data.add_contact(sender)
            save_contact_card(oleander_data.acc, sender)
            peer_set(oleander_data.acc, sender["account"], sender["x25519"], sender["ed25519"])
            await sync_contact_store()
            refresh_friend_list()
            toast(f"已添加好友 {sender['account']}")
        else:
            toast("已拒绝好友申请")

    async def handle_friend_event(msg: dict):
        if msg.get("t") == "friend_reply":
            request_id = str(msg.get("request_id"))
            target = pending_friend_requests.pop(request_id, None)
            if not msg.get("accept"):
                delete_pending_friend(oleander_data.acc, request_id)
                await oleander_data.friend_ack(request_id)
                toast("对方拒绝了好友申请")
                return
            if target is None:
                await oleander_data.friend_ack(request_id)
                return
            card = e2ee.parse_card(json.dumps(msg.get("card") or {}, ensure_ascii=False))
            if (card["uid"], card["account"], card["ed25519"], card["x25519"]) != (
                    target["uid"], target["account"], target["ed25519"], target["x25519"]):
                raise ValueError("对方回复的名片与申请时不一致，已拒绝自动添加")
            raw = e2ee.decrypt_bytes(keys["sk"], keys["pk"], target["x25519"], msg["data"],
                                    aad_extra="friend-reply-v1")
            embedded = e2ee.parse_card(raw.decode("utf-8"))
            if (embedded["uid"], embedded["account"], embedded["ed25519"], embedded["x25519"]) != (
                    card["uid"], card["account"], card["ed25519"], card["x25519"]):
                raise ValueError("回复名片与加密内容不一致")
            oleander_data.add_contact(card)
            save_contact_card(oleander_data.acc, card)
            peer_set(oleander_data.acc, card["account"], card["x25519"], card["ed25519"])
            await sync_contact_store()
            delete_pending_friend(oleander_data.acc, request_id)
            await oleander_data.friend_ack(request_id)
            refresh_friend_list()
            toast(f"{card['account']} 已同意好友申请")
            return
        sender = e2ee.parse_card(json.dumps(msg.get("card") or {}, ensure_ascii=False))
        if sender["uid"] != str(msg.get("from")):
            raise ValueError("好友申请身份不匹配")
        raw = e2ee.decrypt_bytes(keys["sk"], keys["pk"], sender["x25519"], msg["data"],
                                aad_extra="friend-request-v1")
        embedded = e2ee.parse_card(raw.decode("utf-8"))
        if (embedded["uid"], embedded["account"], embedded["ed25519"], embedded["x25519"]) != (
                sender["uid"], sender["account"], sender["ed25519"], sender["x25519"]):
            raise ValueError("申请名片与加密内容不一致")
        def reply(accept: bool):
            close_dialog()
            page.run_task(accept_friend_request, msg, accept)
        open_dialog(ft.AlertDialog(title=ft.Text("好友申请"),
            content=ft.Column(width=320, tight=True, spacing=8, controls=[
                ft.Text(f"{sender.get('nickname') or sender['account']} 想添加你为好友"),
                ft.Text(f"账号：{sender['account']} · UID：{sender['uid']}"),
                ft.Text("安全码：" + e2ee.safety_number(keys["pk"], sender["x25519"]), selectable=True),
                ft.Text(sender.get("bio") or "没有填写简介")]),
            actions=[ft.TextButton("拒绝", on_click=lambda e: reply(False)),
                     ft.TextButton("同意并添加名片", on_click=lambda e: reply(True))]))

    async def enter_app():

        state.logged_in = True
        await notifier.start(oleander_data.settings.notify)
        refresh()
        await finish_login()

    async def handle_chat_msg(msg: dict):
        friend_uid = msg.get("from", "")
        data = msg.get("data", "")
        if not (friend_uid and data):
            return
        mid = str(msg.get("mid") or "")
        if mid and mid_seen(oleander_data.acc, mid):
            return  # 服务器因没收到回执而重发的，已经处理过
        friend_acc = await resolve_acc(friend_uid)
        if str(data).startswith(e2ee.PREFIX3):
            try:
                opened = await open_envelope(friend_acc, str(data), msg.get("ts"))
                if not opened:
                    return
                plain = opened[0]
                if plain.startswith(CTRL):
                    payload = json.loads(plain[len(CTRL):])
                    if payload.get("kind") == "group":
                        card = e2ee.parse_card(json.dumps(payload.get("card") or {}, ensure_ascii=False))
                        members = sorted(set(str(x) for x in payload.get("members", [])))
                        if card["account"] != friend_acc or friend_acc not in oleander_data.friend or any(
                                member != oleander_data.acc and member not in oleander_data.friend for member in members):
                            return
                        group_id = "group:" + str(payload.get("id", ""))
                        if oleander_data.acc not in members or not payload.get("id"):
                            return
                        groups[group_id] = members
                        save_spaces()
                        add_message(group_id, f"{friend_acc}: {payload.get('text', '')}", False, msg.get("ts", 0) / 1000)
                    if mid:
                        mid_add(oleander_data.acc, mid)
                    return
                if friend_acc not in oleander_data.friend:
                    return
                add_message(friend_acc, plain, False, opened[1] or (msg.get("ts", 0) / 1000))
                if mid:
                    mid_add(oleander_data.acc, mid)
                return
            except Exception as ex:
                print("OLEANDER: invalid encrypted message", repr(ex), flush=True)
                return
        if str(data).startswith("OCX-CHANNEL:"):
            if friend_acc not in oleander_data.friend:
                return
            try:
                channel_msg = json.loads(str(data)[len("OCX-CHANNEL:"):])
                name = str(channel_msg.get("channel", ""))
                channels.setdefault(name, sorted({oleander_data.acc, friend_acc}))
                save_spaces()
                if friend_acc in channels[name]:
                    add_message("channel:" + name, f"{friend_acc}: {channel_msg.get('text', '')}", False, msg.get("ts", 0) / 1000)
            except Exception:
                pass
            return
        if friend_acc not in oleander_data.friend:
            return  # 好友需双方确认；非好友发来的聊天消息一律丢弃
        if str(data).startswith("OCX-CARD:"):
            try:
                card = e2ee.parse_card(str(data)[len("OCX-CARD:"):])
                text = "OCX-CARD:" + json.dumps(card, ensure_ascii=False, separators=(",", ":"))
                add_message(friend_acc, text, False, msg.get("ts", 0) / 1000)
            except Exception:
                pass
            if mid:
                mid_add(oleander_data.acc, mid)
            return
        server_ts = msg.get("ts")  # 服务器时间戳（毫秒）
        got = await open_envelope(friend_acc, str(data), server_ts)
        if got is not None:  # None = 重放，静默丢弃
            text, shown_ts = got
            add_message(friend_acc, text, False, shown_ts or (server_ts / 1000 if server_ts else None))
            if notifier.should_notify(oleander_data.settings.notify, state.friend, friend_acc):
                await notifier.notify_message(friend_acc, display_text(text))
        if mid:
            mid_add(oleander_data.acc, mid)

    async def recv_loop():
        nonlocal connected
        while True:
            msg = await oleander_data.recv(timeout=30)
            if msg is None:
                continue
            if msg.get("t") == "closed":
                break
            if msg.get("t") in ("friend_request", "friend_reply"):
                try:
                    await handle_friend_event(msg)
                except Exception as ex:
                    toast(f"好友申请处理失败：{err_text(ex)}")
                continue
            friend_uid = msg.get("from", "")
            if msg.get("t") == "file":
                if not friend_uid:
                    continue
                file_acc = await resolve_acc(friend_uid)
                if file_acc not in oleander_data.friend:
                    continue  # 非好友发来的文件帧一律丢弃
                try:
                    await handle_file_frame(file_acc, msg)
                except Exception as ex:
                    print("OLEANDER: handle_file_frame failed", repr(ex), flush=True)
                continue
            mid = str(msg.get("mid") or "")
            try:
                await handle_chat_msg(msg)
            except Exception as ex:
                print("OLEANDER: handle_chat_msg failed", repr(ex), flush=True)
                continue  # 不回执：服务器下次登录会重发
            if mid:
                await oleander_data.send_ack([mid])  # 已处理（存入本地库或有意丢弃）：服务器可以删掉了

        # ---- 走到这里说明掉线了：自动重连（指数退避，最长 30 秒一次）----
        if not state.logged_in:
            return
        connected = False
        cleanup_incoming(all_files=True)
        toast("连接已断开，正在重连…")
        delay = 2
        while state.logged_in:
            await asyncio.sleep(delay)
            if await do_login(silent=True):
                toast("已重新连接")
                await finish_login()
                return
            delay = min(delay * 2, 30)

    # ---------------- 文件直传（分段传 / 分段校验 / 分段重传） ----------------
    async def resolve_acc(uid: str) -> str:
        acc = oleander_data.uid2acc(uid)
        # UID/account mapping only comes from a contact card shared directly by the peer.
        return acc

    def set_file_status(text: str):
        c = ui.get("file_status")
        if c is not None:
            c.value = text
            c.visible = bool(text)
            try:
                c.update()
            except Exception:
                pass

    def drop_incoming(fid: str) -> dict | None:
        meta = incoming_files.pop(fid, None)
        if meta:
            try:
                meta["fh"].close()
                if os.path.isfile(meta["tmp"]):
                    os.remove(meta["tmp"])
            except Exception:
                pass
        return meta

    def cleanup_incoming(all_files: bool = False):
        now = time.time()
        for fid, meta in list(incoming_files.items()):
            if all_files or now - meta["ts"] > 300:  # 5 分钟没动静视为废弃传输
                drop_incoming(fid)

    async def send_file(friend: str, path: str, name: str):
        """窗口滑动发送：每批最多 FILE_WINDOW 段，逐段收 ACK/NACK，
        超时或 NACK 只重发没被确认的那几段；整份收齐还要等接收端的最终 ACK。"""
        if not connected or not keys["sk"]:
            toast("未连接或加密密钥未就绪，文件未发送")
            return
        if not os.path.isfile(path):
            toast("找不到要发送的文件")
            return
        size = os.path.getsize(path)
        if size > MAX_FILE_BYTES:
            toast(f"文件超过上限（{fmt_size(MAX_FILE_BYTES)}），请压缩后再发")
            return
        uid = oleander_data.acc2uid(friend)
        n = max(1, (size + FILE_CHUNK - 1) // FILE_CHUNK)
        digest = await asyncio.to_thread(sha256_file, path)  # 最大 100MB，别在事件循环里算
        kind = file_kind(name)          # 以真实文件名为准，不信任选择器里选的类别
        fid = secrets.token_hex(8)
        epoch0 = oleander_data.conn_epoch  # 重连后传输立刻作废

        try:
            their = await ensure_peer_key(friend)
            await oleander_data.file_hello(uid, fid, name, size, n, digest, kind)
        except Exception as e:
            toast(f"无法发送：{err_text(e)}")
            return

        # 每个文件独占一条确认队列：多个文件并发发送也不会互相吞掉 ACK/NACK
        q0 = oleander_data.file_acks[fid] = asyncio.Queue()
        acked = [False] * n
        attempts = [0] * n
        inflight: set[int] = set()
        sent_at: dict[int, float] = {}

        def alive() -> bool:
            return (
                connected
                and oleander_data.file_acks.get(fid) is q0
                and oleander_data.conn_epoch == epoch0
            )

        async def drain_acks(timeout: float) -> list[dict]:
            """等第一个确认，再把本文件队列里这一批剩下的全取出来（减少空等）。"""
            first = await oleander_data.recv_file_ack(fid, timeout)
            if first is None:
                return []
            out = [first]
            while True:
                try:
                    out.append(q0.get_nowait())
                except asyncio.QueueEmpty:
                    break
            if any(m.get("t") == "closed" for m in out):
                raise dm.ChatError("连接已断开，文件传输作废")
            return [m for m in out if m.get("k") in ("ack", "nack")]

        async def wait_final(timeout: float) -> dict | None:
            """等接收端对整份文件的最终确认（seq == n）。"""
            deadline = time.monotonic() + timeout
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                m = await oleander_data.recv_file_ack(fid, left)
                if m is None:
                    return None
                if m.get("t") == "closed":
                    return None  # 断线哨兵：不等满超时，直接交给 alive() 判定
                s = int(m["seq"]) if m.get("seq") is not None else -1
                if s == n and m.get("k") in ("ack", "nack"):
                    return m

        set_file_status(f"正在直传 {name} … 0/{n} 段")
        try:
            with open(path, "rb") as fh:
                while not all(acked):
                    if not alive():
                        raise dm.ChatError("连接已切换，本次传输作废")
                    # 滑动窗口：在途段永远不超过 FILE_WINDOW。
                    # 在途超时未确认的段先移出 inflight，下面会按序号从小到大优先重发。
                    now = time.monotonic()
                    for s in [s for s in inflight if now - sent_at.get(s, 0) > FILE_ACK_TIMEOUT]:
                        inflight.discard(s)
                    batch = [
                        s for s in range(n)
                        if not acked[s] and s not in inflight
                    ][:max(0, FILE_WINDOW - len(inflight))]
                    if not batch and not inflight:
                        raise dm.ChatError("传输停滞，没有可发送的段")
                    for s in batch:
                        attempts[s] += 1
                        if attempts[s] > FILE_MAX_RETRY:
                            raise dm.ChatError(
                                f"第 {s + 1}/{n} 段重传 {FILE_MAX_RETRY} 次仍未通过"
                            )
                        fh.seek(s * FILE_CHUNK)
                        raw = fh.read(FILE_CHUNK)
                        data = e2ee.encrypt_bytes(
                            keys["sk"], keys["pk"], their, raw,
                            aad_extra=f"{fid}:{s}",
                        )
                        await oleander_data.send_file_chunk(
                            uid, fid, s, data, block_sum(raw)
                        )
                        inflight.add(s)
                        sent_at[s] = time.monotonic()
                        if s % FILE_WINDOW == 0:
                            await asyncio.sleep(0)  # 让出事件循环，进度才能刷新
                    # 只有窗口已满，或没有新段可发时才阻塞等 ACK；否则立即继续填满窗口。
                    # 对端不回 ACK 时最多空等一个超时，随后重发最老的在途段，而不是继续灌 socket。
                    window_full = len(inflight) >= FILE_WINDOW
                    nothing_new = not any(
                        not acked[s] and s not in inflight for s in range(n)
                    )
                    wait = FILE_ACK_TIMEOUT if (window_full or nothing_new) else 0.02
                    for a in await drain_acks(wait):
                        s = int(a["seq"]) if a.get("seq") is not None else -1
                        if s < 0 or s >= n:
                            continue
                        inflight.discard(s)
                        if a.get("k") == "ack":
                            acked[s] = True   # NACK 不标记，下轮自动重发
                    done = sum(acked)
                    set_file_status(
                        f"正在直传 {name} … {done}/{n} 段"
                        + (f"（重传 {sum(attempts) - n} 次）" if sum(attempts) > n else "")
                    )
            await oleander_data.send_file_end(uid, fid, n)
            final = await wait_final(FILE_ACK_TIMEOUT * 2)
            if not alive():
                raise dm.ChatError("连接已断开，文件传输作废")
            if final is None or final.get("k") != "ack":
                why = (final or {}).get("why") or "对方未能完整接收"
                raise dm.ChatError(why)
            add_message(friend, make_file_text(name, size, path, kind), True)
            toast(
                f"{KIND_LABEL[kind]}已直传：{name}"
                f"（{fmt_size(size)}，{n} 段全部校验通过）"
            )
        except Exception as e:
            try:
                await oleander_data.send_file_cancel(uid, fid)
            except Exception:
                pass
            toast(f"发送中断：{err_text(e)}")
        finally:
            oleander_data.drop_file_acks(fid)
            set_file_status("")

    async def handle_file_frame(acc: str, m: dict):
        fid = str(m.get("id") or "")
        k = m.get("k")
        if not FID_RE.fullmatch(fid):
            return  # fid 来自对端，会拼进临时文件名：只接受 16 位小写 hex
        cleanup_incoming()
        existing = incoming_files.get(fid)
        if existing is not None and existing.get("acc") != acc:
            return  # 传输绑定发送者：别的好友不能凭 fid 取消、注入或覆盖
        if k == "cancel":
            if drop_incoming(fid):
                toast(f"{acc} 取消了文件发送")
            return
        if k == "hello":
            name = safe_filename(str(m.get("name") or "file"))
            size = max(0, int(m.get("size") or 0))
            n = max(0, int(m.get("n") or 0))
            kind = str(m.get("kind") or "")
            if kind not in KINDS:
                kind = file_kind(name)  # 兼容不带 kind 的旧发送端
            if size > MAX_FILE_BYTES or n > MAX_FILE_BYTES // FILE_CHUNK + 2:
                toast(f"{acc} 发来的文件超过本机上限，已忽略")
                return
            drop_incoming(fid)
            tmp = os.path.join(DOWNLOAD_DIR, ".part-" + fid)
            try:
                fh = open(tmp, "wb")
            except Exception as e:
                toast(f"无法保存文件：{err_text(e)}")
                return
            incoming_files[fid] = {
                "acc": acc,
                "name": name, "size": size, "n": n, "kind": kind,
                "digest": str(m.get("digest") or ""),
                "from_uid": str(m.get("from") or ""),
                "tmp": tmp, "fh": fh,
                "written_seq": 0, "written": 0, "buf": {}, "ts": time.time(),
            }
            await alert(
                acc,
                f"正在发送{KIND_LABEL[kind]} {name}（{fmt_size(size)}，共 {n} 段）",
            )
            return
        meta = incoming_files.get(fid)
        if not meta:
            return
        to_uid = meta["from_uid"] or oleander_data.acc2uid(acc)

        if k == "chunk":
            seq = int(m["seq"]) if m.get("seq") is not None else -1
            if seq < 0 or seq >= meta["n"]:
                await oleander_data.send_file_ack(to_uid, fid, seq, False, "seq out of range")
                return
            if seq < meta["written_seq"] or seq in meta["buf"]:
                # 重传造成的重复帧：幂等，直接再回一次 ACK，不重复写盘
                await oleander_data.send_file_ack(to_uid, fid, seq, True)
                return
            data = str(m.get("data") or "")
            try:
                their = await get_peer_key(acc)
                raw = e2ee.decrypt_bytes(
                    keys["sk"], keys["pk"], their, data,
                    aad_extra=f"{fid}:{seq}",
                )  # AEAD tag 本身就是第一道分段校验
            except Exception as ex:
                print("OLEANDER: file chunk decrypt failed", repr(ex), flush=True)
                page.run_task(check_key_change, acc)
                await oleander_data.send_file_ack(to_uid, fid, seq, False, "decrypt failed")
                return
            if block_sum(raw) != str(m.get("sum") or ""):
                await oleander_data.send_file_ack(to_uid, fid, seq, False, "checksum mismatch")
                return
            accepted = meta["written"] + sum(len(v) for v in meta["buf"].values())
            if accepted + len(raw) > meta["size"]:
                await oleander_data.send_file_ack(to_uid, fid, seq, False, "size overflow")
                return
            meta["buf"][seq] = raw
            # 只把连续前缀刷进文件，乱序到达的段先留在内存里等补齐
            while meta["written_seq"] in meta["buf"]:
                r = meta["buf"].pop(meta["written_seq"])
                meta["fh"].write(r)
                meta["written"] += len(r)
                meta["written_seq"] += 1
            meta["ts"] = time.time()
            await oleander_data.send_file_ack(to_uid, fid, seq, True)
            return
        if k == "end":
            seq = int(m["seq"]) if m.get("seq") is not None else -1
            bad = (
                seq != meta["n"]
                or meta["written_seq"] != meta["n"]
                or meta["written"] != meta["size"]
                or bool(meta["buf"])
            )
            if bad:
                drop_incoming(fid)
                await oleander_data.send_file_ack(to_uid, fid, seq, False, "incomplete")
                toast(f"{acc} 的文件传输不完整，已放弃接收")
                return
            try:
                meta["fh"].close()
                if meta["digest"] and await asyncio.to_thread(sha256_file, meta["tmp"]) != meta["digest"]:
                    raise ValueError("整文件摘要不一致")
                path = unique_path(meta["name"], meta["kind"])  # 分类子目录
                os.replace(meta["tmp"], path)
            except Exception as e:
                drop_incoming(fid)
                await oleander_data.send_file_ack(to_uid, fid, seq, False, "verify failed")
                toast(f"文件校验失败：{err_text(e)}")
                return
            incoming_files.pop(fid, None)
            text = make_file_text(
                meta["name"], meta["size"], path, meta["kind"]
            )
            add_message(acc, text, False)
            await oleander_data.send_file_ack(to_uid, fid, seq, True)  # 最终确认
            toast(f"已收到 {acc} 的{KIND_LABEL[meta['kind']]}：{path}")
            if notifier.should_notify(
                oleander_data.settings.notify, state.friend, acc
            ):
                # 只发可读部分：原文里带 FILEMSG + 含本地路径的 JSON，不能进系统通知
                await notifier.notify_message(acc, display_text(text))

    async def on_send(friend: str, text: str) -> bool:
        """成功交给服务器（已投递或已排队）返回 True；频道不加密，其余会话端到端加密。"""
        if not connected:
            toast("未连接服务器，消息未送达")
            return False
        if not keys["sk"]:
            toast("加密密钥未就绪，消息未发送")
            return False
        try:
            if friend.startswith("channel:"):
                channel_name = friend.split(":", 1)[1]
                recipients = channels.get(channel_name, [oleander_data.acc])
                if not recipients:
                    toast("频道没有订阅者")
                    return False
                if any(recipient != oleander_data.acc and recipient not in oleander_data.friend for recipient in recipients):
                    toast("频道订阅者列表已失效，仅允许好友接收")
                    return False
                data = "OCX-CHANNEL:" + json.dumps({"channel": channel_name, "from": oleander_data.acc, "text": text}, ensure_ascii=False)
                for recipient in recipients:
                    if recipient != oleander_data.acc:
                        await oleander_data.send_msg(oleander_data.acc2uid(recipient), data)
                return True
            if friend.startswith("group:"):
                members = groups.get(friend, [])
                if not members:
                    toast("群成员信息不存在，请重新创建群聊")
                    return False
                for recipient in members:
                    if recipient == oleander_data.acc:
                        continue
                    their = await ensure_peer_key(recipient)
                    card = oleander_data.get_contact(recipient) or {}
                    payload = {"kind": "group", "id": friend[6:], "sender": oleander_data.acc,
                               "members": members, "card": own_contact_card(), "text": text}
                    secure = e2ee.encrypt_v3(keys["sk"], keys["pk"], their,
                        CTRL + json.dumps(payload, ensure_ascii=False, separators=(",", ":")), device_id(),
                        next_send_ctr(oleander_data.acc, recipient), int(time.time() * 1000))
                    await oleander_data.send_msg(oleander_data.acc2uid(recipient), secure)
                return True
            their = await ensure_peer_key(friend)
            card = oleander_data.get_contact(friend) or {}
            if int(card.get("version", 2)) >= 3:
                data = e2ee.encrypt_v3(keys["sk"], keys["pk"], their, text, device_id(),
                                       next_send_ctr(oleander_data.acc, friend), int(time.time() * 1000))
            else:
                data = e2ee.encrypt(keys["sk"], keys["pk"], their, text)
            r = await oleander_data.send_msg(oleander_data.acc2uid(friend), data)
            if r == "queued":
                toast("对方当前不在线，消息已排队")
            return True
        except Exception as e:
            toast(f"发送失败：{err_text(e)}")
            return False

    def on_setting_change(key: str, value):
        if key == "notify":
            page.run_task(notifier.on_notify_toggle, bool(value))

    async def on_logout():
        nonlocal connected, _recv_task
        connected = False
        state.logged_in = False
        if _recv_task:
            _recv_task.cancel()
            _recv_task = None
        await notifier.stop()
        try:
            await oleander_data.revoke_session()
        except Exception as ex:
            print("OLEANDER: server session revocation failed", repr(ex), flush=True)
        keys["sk"] = keys["pk"] = keys["ed_sk"] = keys["ed_pk"] = None
        key_warned.clear()
        cleanup_incoming(all_files=True)
        await oleander_data.close()
        try:
            await secure_storage.remove("saved_login")
        except Exception as ex:
            print("OLEANDER: saved login removal failed", repr(ex), flush=True)
        oleander_data.session_token = ""
        st = oleander_data.settings
        st.account = ""
        await oleander_data.set_settings(st)
        oleander_data.identity = None
        login_pin["value"] = ""
        _history_pin["value"] = ""
        groups.clear()
        channels.clear()
        oleander_data.friend = []
        oleander_data.peer_cards.clear()
        oleander_data._uid_to_acc.clear()
        oleander_data._acc_to_uid.clear()
        oleander_data.profile = {}
        state.tab, state.friend, state.show_settings = 0, None, False
        ui["q"] = ""
        ui["auth_mode"] = "login"
        refresh()

    def on_clear_cache():
        db.execute("DELETE FROM messages WHERE me=?", (_me["acc"],))
        db.commit()
        toast("缓存已清除")
        refresh()

    async def change_password(new_password: str):
        vault = await asyncio.to_thread(e2ee.rekey_identity, new_password, oleander_data.identity)
        await oleander_data.update_vault(vault, "")
        toast("口令已修改，身份密钥和好友关系保持不变")

    def change_password_dialog(e=None):
        p1 = ft.TextField(label="新口令", password=True, can_reveal_password=True)
        p2 = ft.TextField(label="再次输入新口令", password=True, can_reveal_password=True)
        async def save(e):
            password = p1.value or ""
            if not password:
                toast("口令不能为空")
                return
            if password != (p2.value or ""):
                toast(tr("passphrase_mismatch"))
                return
            close_dialog()
            try:
                await change_password(password)
            except Exception as ex:
                toast(f"修改口令失败：{err_text(ex)}")
        open_dialog(ft.AlertDialog(title=ft.Text("修改加密口令"),
            content=ft.Column(width=320, tight=True, controls=[p1, p2]),
            actions=[ft.TextButton("取消", on_click=close_dialog), ft.TextButton("保存", on_click=save)]))

    async def delete_account_confirm():
        try:
            account = oleander_data.acc
            await oleander_data.delete_account()
            for table in ("messages", "contact_card", "peer_key", "pending_friend", "send_ctr", "seen_ctr", "seen_mid"):
                db.execute(f"DELETE FROM {table} WHERE me=?", (account,))
            db.commit()
            toast("账号及服务器上的好友关系已注销")
            await on_logout()
        except Exception as ex:
            toast(f"注销失败：{err_text(ex)}")

    def confirm_delete_account(e=None):
        open_dialog(ft.AlertDialog(title=ft.Text("注销账号"),
            content=ft.Text("此操作会永久删除账号、好友关系和服务器上的离线消息，无法撤销。"),
            actions=[ft.TextButton("取消", on_click=close_dialog),
                     ft.TextButton("永久注销", on_click=lambda e: (close_dialog(), page.run_task(delete_account_confirm)))]))

    async def open_web_account(e=None):
        url = oleander_data.web_url(oleander_data.settings.server, "/account")
        try:
            result = page.launch_url(url)
            if inspect.isawaitable(result):
                await result
        except Exception as ex:
            toast(f"请在浏览器打开 {url}：{err_text(ex)}")

    def add_message(friend: str, text: str, is_me: bool, ts: float | None = None):
        save_message(friend, text, is_me, ts, plaintext=friend.startswith("channel:"))
        if ui["msg_list"] is not None and state.friend == friend:
            ui["msg_list"].controls.append(bubble(text, is_me, is_wide()))
            page.update()
        refresh_friend_list()

    def refresh_friend_list():
        """有新消息/好友变化时刷新好友列表项（保留搜索框内容和焦点）。"""
        if state.logged_in and ui["items"] is not None:
            ui["items"].controls = build_items(ui["wide"])
            ui["items"].update()

    async def alert(acc: str, text: str):
        if notifier.app_active:
            toast(f"{acc} {text}")
        elif oleander_data.settings.notify:
            await notifier.notify_message(acc, text)

    # ---------------- 端到端加密 ----------------
    async def setup_identity():
        """Use the PIN-unlocked identity returned by the challenge-response login."""
        ident = oleander_data.identity or {}
        keys["sk"] = ident.get("x_sk")
        keys["pk"] = ident.get("x_pk")
        keys["ed_sk"] = ident.get("ed_sk")
        keys["ed_pk"] = ident.get("ed_pk")

    async def sync_contact_store():
        remote = await oleander_data.sync_contacts()
        key_conflict = False
        if remote:
            raw = e2ee.decrypt_bytes(keys["sk"], keys["pk"], keys["pk"], remote,
                                     aad_extra="contacts-v1|" + oleander_data.acc)
            cards = json.loads(raw)
            if not isinstance(cards, list) or len(cards) > 200:
                raise ValueError("服务器好友数据格式无效")
            for item in cards:
                card = e2ee.parse_card(json.dumps(item, ensure_ascii=False))
                old = oleander_data.get_contact(card["account"])
                if old and (old.get("uid"), old.get("x25519"), old.get("ed25519")) != (
                        card.get("uid"), card.get("x25519"), card.get("ed25519")):
                    key_conflict = True
                    confirm_key_change(card["account"], card)
                    continue
                oleander_data.add_contact(card)
                save_contact_card(oleander_data.acc, card)
                if not peer_get(oleander_data.acc, card["account"]):
                    peer_set(oleander_data.acc, card["account"], card["x25519"], card["ed25519"])
        if key_conflict:
            return
        cards = [oleander_data.get_contact(a) for a in oleander_data.friend]
        plain = json.dumps(cards, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        encrypted = e2ee.encrypt_bytes(keys["sk"], keys["pk"], keys["pk"], plain,
                                       aad_extra="contacts-v1|" + oleander_data.acc)
        await oleander_data.sync_contacts(encrypted)

    async def finish_login():
        if keys["sk"]:
            start_recv()

    async def get_peer_key(acc: str) -> str:
        card = oleander_data.get_contact(acc)
        if not card:
            raise dm.ChatError("缺少好友名片。请让对方分享包含 UID 和公钥的名片")
        pinned = peer_get(oleander_data.acc, acc)
        if pinned and pinned != card["x25519"]:
            raise dm.ChatError("好友公钥与本地已保存的公钥不一致，请核对安全码")
        if not pinned:
            peer_set(oleander_data.acc, acc, card["x25519"], card["ed25519"])
        return card["x25519"]

    def pair_safety(acc: str, card: dict | None = None) -> str:
        """我和这位好友共用的安全码：双方各自算出来应该完全一致，当面或电话里念一遍核对。"""
        card = card or oleander_data.get_contact(acc)
        if not card or not keys["pk"]:
            return "未就绪"
        return e2ee.safety_number(keys["pk"], card["x25519"])

    def confirm_key_change(acc: str, new_card: dict):
        """导入的名片和本地保存的不一样：不能悄悄替换，必须让用户对比新旧安全码后明确确认。"""
        old = oleander_data.get_contact(acc) or {}

        def ok(e):
            oleander_data.add_contact(new_card)
            save_contact_card(oleander_data.acc, new_card)
            peer_set(oleander_data.acc, acc, new_card["x25519"], new_card["ed25519"])
            key_warned.discard(acc)
            close_dialog()
            page.run_task(sync_contact_store)
            refresh_friend_list()
            toast(f"已信任 {acc} 的新密钥")

        extra = []
        if old.get("uid") and old.get("uid") != new_card.get("uid"):
            extra.append(ft.Text("注意：UID 也变了，这更可能是换了一个账号实体，请格外小心。",
                                 color=ft.Colors.ERROR, size=13))
        if new_card.get("_unsigned"):
            extra.append(ft.Text("这是旧版未签名名片，无法确认内容没被改过。", color=ft.Colors.ERROR, size=13))
        open_dialog(ft.AlertDialog(
            modal=True, title=ft.Text(f"{acc} 的安全密钥变了"),
            content=ft.Column(width=330, tight=True, spacing=8, scroll=ft.ScrollMode.AUTO, controls=[
                ft.Text("可能是对方重装了应用、换了密钥，也可能有人在冒充。请通过电话或当面，"
                        "和对方核对「新安全码」，完全一致再信任。"),
                ft.Text("原来的安全码", size=12, color=ft.Colors.ON_SURFACE_VARIANT),
                ft.Text(pair_safety(acc, old) if old else "（无）", selectable=True),
                ft.Text("新的安全码", size=12, color=ft.Colors.ON_SURFACE_VARIANT),
                ft.Text(pair_safety(acc, new_card), selectable=True, weight=ft.FontWeight.W_600),
                *extra]),
            actions=[ft.TextButton("先不信任", on_click=close_dialog), ft.TextButton("信任新密钥", on_click=ok)]))

    async def ensure_peer_key(acc: str) -> str:
        return await get_peer_key(acc)

    async def check_key_change(acc: str):
        """解密失败时调用。密钥只能通过重新导入名片来更换，所以这里不猜测，只提醒一次并告诉用户怎么办。"""
        if acc in key_warned:
            return
        key_warned.add(acc)
        toast(f"无法解密 {acc} 的消息：对方可能更换了密钥或设备。"
              "请让对方重新分享名片，在「添加好友」里重新导入并核对安全码。")

    async def open_envelope(acc: str, data: str, server_ts=None):
        """返回 (文本, 发送时间秒或 None)；返回 None 表示这是重放的 v3 消息，应丢弃。"""
        if data.startswith(e2ee.PREFIX3):
            try:
                if not keys["sk"]:
                    raise ValueError("no key")
                their = await get_peer_key(acc)
                text, dev, ctr, ts = e2ee.decrypt_v3(keys["sk"], keys["pk"], their, data)
            except Exception as ex:
                print("OLEANDER: decrypt failed", repr(ex), flush=True)
                page.run_task(check_key_change, acc)
                return "🔒 无法解密这条消息", None
            if not accept_ctr(oleander_data.acc, acc, dev, ctr):
                return None  # 重放或过旧
            if server_ts and abs(ts - server_ts) > 600_000:
                text = "⚠️ [发送时间与服务器时间相差过大] " + text
            return text, ts / 1000
        if not data.startswith(e2ee.PREFIX):
            return "⚠️ [未加密] " + data, None  # 正常客户端不会发明文，出现说明对方版本过旧或有人注入
        try:
            if not keys["sk"]:
                raise ValueError("no key")
            their = await get_peer_key(acc)
            text = e2ee.decrypt(keys["sk"], keys["pk"], their, data)
        except Exception as ex:
            print("OLEANDER: decrypt failed", repr(ex), flush=True)
            page.run_task(check_key_change, acc)
            return "🔒 无法解密这条消息", None
        card = oleander_data.get_contact(acc) or {}
        if int(card.get("version", 2)) >= 3:
            text = "⚠️ [旧格式加密，无防重放保护] " + text  # 对方明明支持 v3：可能是被降级或重放
        return text, None

    def export_key_dialog(e=None):
        if not keys.get("sk"):
            toast("身份密钥尚未解锁")
            return
        nick = (oleander_data.profile.get("nickname") or oleander_data.acc)[:32]
        card = e2ee.make_card(oleander_data.id, oleander_data.acc, nick,
            (oleander_data.profile.get("bio") or "")[:200], keys["pk"], keys["ed_pk"], keys["ed_sk"])
        # 二维码里不放简介：数据越少码越稀疏，摄像头越容易扫出来。简介随复制的名片 JSON 一起给
        qr_card = e2ee.make_card(oleander_data.id, oleander_data.acc, nick, "", keys["pk"], keys["ed_pk"], keys["ed_sk"])
        field = ft.TextField(value=card, multiline=True, min_lines=4, max_lines=7, read_only=True)
        qr_buffer = io.BytesIO()
        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=6, border=3)
        qr.add_data(qr_card)
        qr.make(fit=True)
        qr.make_image(fill_color="black", back_color="white").save(qr_buffer, format="PNG")
        qr_b64 = base64.b64encode(qr_buffer.getvalue()).decode("ascii")
        async def copy_card(e):
            # Flet 0.82+ 的剪贴板是异步 Service；更老版本是 page.set_clipboard
            try:
                clip_cls = getattr(ft, "Clipboard", None)
                if clip_cls is not None:
                    r = clip_cls().set(card)
                else:
                    r = page.set_clipboard(card)
                if inspect.isawaitable(r):
                    await r
                toast("名片已复制，可通过聊天或其他可信渠道分享")
            except Exception as ex:
                toast(f"复制失败，请手动选中文本复制：{err_text(ex)}")
        open_dialog(ft.AlertDialog(title=ft.Text("我的好友名片"),
            content=ft.Column(width=340, tight=True, horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[ft.Text("名片包含 UID 和公开密钥，不包含私钥或 PIN。好友可以在「添加好友」里扫描二维码，也可以复制 JSON 发给对方。"),
                    ft.Image(src=qr_b64, width=260, height=260), field]),
            actions=[ft.TextButton("复制名片", on_click=copy_card), ft.TextButton("关闭", on_click=close_dialog)]))

    # ---------------- 清空聊天记录 ----------------
    def confirm_clear_chat(friend: str):
        def ok(e):
            close_dialog()
            delete_history(friend)
            if ui["msg_list"] is not None and state.friend == friend:
                ui["msg_list"].controls.clear()
                page.update()
            refresh_friend_list()
            toast("聊天记录已清空")

        open_dialog(
            ft.AlertDialog(
                title=ft.Text("清空聊天记录"),
                content=ft.Text(f"确定清空与 {friend} 的全部聊天记录吗？只影响本机，无法恢复。"),
                actions=[
                    ft.TextButton("取消", on_click=close_dialog),
                    ft.TextButton("清空", on_click=ok),
                ],
            )
        )

    # ---------------- 好友 / 密码对话框 ----------------
    def own_contact_card() -> dict:
        nick = (oleander_data.profile.get("nickname") or oleander_data.acc)[:32]
        raw = e2ee.make_card(oleander_data.id, oleander_data.acc, nick,
            (oleander_data.profile.get("bio") or "")[:200], keys["pk"], keys["ed_pk"], keys["ed_sk"])
        return e2ee.parse_card(raw)

    async def send_friend_request(card: dict):
        own = own_contact_card()
        data = e2ee.encrypt_bytes(keys["sk"], keys["pk"], card["x25519"],
            json.dumps(own, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            aad_extra="friend-request-v1")
        ack = await oleander_data.friend_request(card["uid"], own, data)
        request_id = str(ack["request_id"])
        pending_friend_requests[request_id] = card
        save_pending_friend(oleander_data.acc, request_id, card)

    async def import_contact(raw: str) -> str:
        """导入名片并发送加密好友申请；只有双方确认后才保存为好友。"""
        card = e2ee.parse_card(raw)
        acc = card["account"]
        if acc == oleander_data.acc:
            raise ValueError("不能添加自己")
        old = oleander_data.get_contact(acc)
        nick = card.get("nickname") or acc
        if old is None:
            if card.get("_unsigned"):
                raise ValueError("好友申请仅支持 v3 签名名片，请让对方更新客户端后重新分享")
            await send_friend_request(card)
            return f"已向 {nick} 发送加密好友申请，等待对方确认"
        same_keys = (card["x25519"], card["ed25519"], card["uid"]) == (old["x25519"], old["ed25519"], old["uid"])
        if not same_keys:
            confirm_key_change(acc, card)
            return ""
        if card.get("_unsigned"):
            if int(old.get("version", 2)) >= 3:
                raise ValueError("这位好友已经是签名名片，拒绝用旧版未签名名片覆盖")
            return "已经是好友"
        # 同一把密钥、签名有效：更新昵称 / 简介，或把旧名片升级成签名名片
        oleander_data.add_contact(card)
        save_contact_card(oleander_data.acc, card)
        await sync_contact_store()
        refresh_friend_list()
        return "已是好友，名片资料已更新"

    async def read_picked_bytes(f) -> bytes | None:
        blob = getattr(f, "bytes", None)
        if blob:
            return bytes(blob)
        path = getattr(f, "path", None)
        if path and os.path.isfile(path):
            return await asyncio.to_thread(Path(path).read_bytes)
        return None

    def add_friend_dialog(e=None, prefill: str = ""):
        field = ft.TextField(label="粘贴好友名片 JSON", value=prefill, multiline=True,
                             min_lines=4, max_lines=8, autofocus=True)
        err = ft.Text("可以扫描好友的名片二维码、从图片导入，或粘贴名片 JSON。服务器不提供好友公钥查询。",
                      size=12, color=ft.Colors.ON_SURFACE_VARIANT)

        def show_err(text: str, bad: bool = True):
            err.value = text
            err.color = ft.Colors.ERROR if bad else ft.Colors.ON_SURFACE_VARIANT
            page.update()

        async def do_import(raw: str):
            try:
                msg = await import_contact(raw)
            except Exception as ex:
                show_err(err_text(ex))
                return
            if msg:  # 空串说明弹出了「密钥变化」确认框，由它接管对话框
                close_dialog()
                toast(msg)

        async def add(e):
            await do_import(field.value or "")

        async def from_image(e):
            if not qrscan.available():
                show_err("这个版本没有二维码解码组件，请粘贴名片 JSON")
                return
            picker = ensure_file_picker()
            if picker is None or not NEW_FILEPICKER:
                show_err("文件选择器不可用，请粘贴名片 JSON")
                return
            try:
                kw = {"allow_multiple": False, "with_data": True, "file_type": ft.FilePickerFileType.IMAGE}
                try:
                    files = await picker.pick_files(**kw)
                except TypeError:
                    files = await picker.pick_files(allow_multiple=False)
                if not files:
                    return
                blob = await read_picked_bytes(files[0])
                text = await asyncio.to_thread(qrscan.decode_qr, blob) if blob else None
            except Exception as ex:
                show_err(f"读取图片失败：{err_text(ex)}")
                return
            if not text:
                show_err("没有在这张图片里找到二维码。请换一张更清晰、二维码占满画面的图")
                return
            field.value = text
            await do_import(text)

        async def scan(e):
            await open_scanner(do_import)

        open_dialog(ft.AlertDialog(title=ft.Text("添加好友"),
            content=ft.Column(width=340, tight=True, controls=[
                ft.Row(controls=[ft.FilledTonalButton("扫描二维码", icon=ft.Icons.QR_CODE_SCANNER, on_click=scan),
                                 ft.OutlinedButton("从图片导入", icon=ft.Icons.IMAGE, on_click=from_image)], wrap=True),
                field, err]),
            actions=[ft.TextButton("取消", on_click=close_dialog), ft.TextButton("导入名片", on_click=add)]))

    async def open_scanner(on_text):
        """摄像头扫码：每隔一会儿拍一张，交给 OpenCV 找二维码。扫到一张有效名片就先关掉扫描框，再调用 on_text(名片文本)。"""
        if not qrscan.available():
            toast("这个版本没有二维码解码组件，请改用「从图片导入」或粘贴名片")
            return
        try:
            import flet_camera as fc
        except Exception:
            toast("没有安装 flet-camera，无法使用摄像头。请改用「从图片导入」或粘贴名片")
            return
        status = ft.Text("把好友的名片二维码放进画面中央", size=13)
        running = {"on": True}
        try:
            cam = fc.Camera(expand=True)
        except Exception as ex:
            toast(f"无法创建摄像头控件：{err_text(ex)}")
            return

        def stop(e=None):
            running["on"] = False
            close_dialog()

        open_dialog(ft.AlertDialog(
            modal=True, title=ft.Text("扫描名片二维码"),
            content=ft.Column(width=320, tight=True, spacing=10, controls=[
                ft.Container(content=cam, width=300, height=300, bgcolor=ft.Colors.BLACK, border_radius=12), status]),
            actions=[ft.TextButton("取消", on_click=stop)]))

        async def loop():
            await asyncio.sleep(0.5)  # 等控件挂到页面上，摄像头相关调用才有效
            try:
                cams = await cam.get_available_cameras()
                if not cams:
                    status.value = "没有找到摄像头。请改用「从图片导入」或粘贴名片"
                    page.update()
                    return
                back = getattr(getattr(fc, "CameraLensDirection", None), "BACK", None)
                chosen = next((c for c in cams if back is not None and getattr(c, "lens_direction", None) == back), cams[0])
                await cam.initialize(description=chosen, resolution_preset=fc.ResolutionPreset.HIGH, enable_audio=False)
            except Exception as ex:
                status.value = f"无法打开摄像头：{err_text(ex)}。请确认已允许相机权限，或改用「从图片导入」"
                page.update()
                return
            while running["on"]:
                try:
                    shot = await cam.take_picture()
                except Exception as ex:
                    status.value = f"拍照失败：{err_text(ex)}"
                    page.update()
                    await asyncio.sleep(1.5)
                    continue
                text = await asyncio.to_thread(qrscan.decode_qr, shot) if shot else None
                if text:
                    try:
                        e2ee.parse_card(text)
                    except Exception as ex:
                        status.value = f"扫到了二维码，但不是有效名片：{err_text(ex)}"
                        page.update()
                        await asyncio.sleep(1.5)
                        continue
                    stop()  # 先关扫描框，再导入：导入可能再弹「密钥变化」确认框，不能被这里误关
                    await on_text(text)
                    return
                await asyncio.sleep(0.4)

        page.run_task(loop)

    async def show_friend_profile(acc: str):
        card = oleander_data.get_contact(acc)
        if not card:
            toast("本地没有这位好友的名片")
            return
        def remove(e):
            close_dialog()
            confirm_remove(acc)
        open_dialog(ft.AlertDialog(title=ft.Text(card.get("nickname") or acc),
            content=ft.Column(width=300, tight=True, spacing=8, controls=[
                ft.Text(f"账号：{acc}"), ft.Text(f"UID：{card['uid']}", selectable=True),
                ft.Text(f"你和 {acc} 共用的安全码（双方看到的应完全一致，请当面或电话核对）", size=12,
                        color=ft.Colors.ON_SURFACE_VARIANT),
                ft.Text(pair_safety(acc, card), selectable=True, weight=ft.FontWeight.W_600),
                ft.Text("名片已签名" if int(card.get("version", 2)) >= 3 else "旧版名片：没有签名，消息也没有防重放保护",
                        size=12, color=ft.Colors.ON_SURFACE_VARIANT),
                ft.Divider(), ft.Text(card.get("bio") or "这个人很懒，什么都没写")]),
            actions=[ft.TextButton("删除好友", on_click=remove), ft.TextButton("关闭", on_click=close_dialog)]))

    def edit_profile_dialog(e=None):
        p = oleander_data.profile
        nick = ft.TextField(label="昵称", value=p.get("nickname", ""), max_length=32)
        bio = ft.TextField(
            label="简介",
            value=p.get("bio", ""),
            multiline=True,
            min_lines=2,
            max_lines=5,
            max_length=200,
        )

        async def ok(e):
            close_dialog()
            try:
                await oleander_data.set_profile(
                    nick=(nick.value or "").strip(), bio=(bio.value or "").strip()
                )
                toast("资料已更新")
                refresh()
            except Exception as ex:
                toast(f"保存失败：{err_text(ex)}")

        open_dialog(
            ft.AlertDialog(
                title=ft.Text("编辑资料"),
                content=ft.Column(width=320, tight=True, controls=[nick, bio]),
                actions=[
                    ft.TextButton("取消", on_click=close_dialog),
                    ft.TextButton("保存", on_click=ok),
                ],
            )
        )

    def confirm_remove(name: str):
        async def ok(e):
            close_dialog()
            try:
                if name in oleander_data.friend:
                    oleander_data.friend.remove(name)
                delete_contact_card(oleander_data.acc, name)
                oleander_data.peer_cards.pop(name, None)
                await sync_contact_store()
                if state.friend == name:
                    state.friend = None
                refresh()
            except Exception as ex:
                toast(f"删除失败：{err_text(ex)}")

        open_dialog(
            ft.AlertDialog(
                title=ft.Text("删除好友"),
                content=ft.Text(f"确定从本机删除好友 {name} 吗？对方不会收到通知，本地聊天记录会保留。"),
                actions=[
                    ft.TextButton("取消", on_click=close_dialog),
                    ft.TextButton("删除", on_click=ok),
                ],
            )
        )

    def is_wide() -> bool:
        w, h = page.width or 0, page.height or 0
        return w > h if (w and h) else True

    def placeholder(text: str) -> ft.Control:
        return ft.Container(
            expand=True,
            alignment=ft.Alignment(0, 0),
            content=ft.Text(text, color=ft.Colors.ON_SURFACE_VARIANT),
        )

    def section(label: str) -> ft.Control:
        return ft.Container(
            padding=pad(16, 12),
            content=ft.Text(
                label, size=12, weight=ft.FontWeight.W_600, color=ft.Colors.PRIMARY
            ),
        )

    def bubble(text: str, is_me: bool, wide: bool) -> ft.Control:
        pane_w = (page.width or 800) - (400 if wide else 0)
        if text.startswith("OCX-CARD:"):
            try:
                card = e2ee.parse_card(text[len("OCX-CARD:"):])
                return ft.Row(controls=[ft.Card(content=ft.Container(padding=12, content=ft.Column(tight=True, controls=[
                    ft.Text("好友名片", weight=ft.FontWeight.W_600),
                    ft.Text(card.get("nickname") or card["account"]),
                    ft.Text(card["account"], size=12),
                    ft.TextButton("导入名片", on_click=lambda e, raw=text[len("OCX-CARD:"):]: add_friend_dialog(prefill=raw)),
                ])))], alignment=ft.MainAxisAlignment.END if is_me else ft.MainAxisAlignment.START)
            except Exception:
                text = "⚠️ 无效好友名片"
        meta = parse_file_text(text)
        if meta is not None:
            path = str(meta.get("path") or "")
            name = str(meta.get("name") or "文件")
            size = int(meta.get("size") or 0)
            kind = str(meta.get("kind") or "file")
            if kind not in KINDS:
                kind = "file"
            fg = ft.Colors.ON_PRIMARY if is_me else ft.Colors.ON_SURFACE
            bg = ft.Colors.PRIMARY if is_me else ft.Colors.SURFACE_CONTAINER_HIGHEST
            label = KIND_LABEL[kind]
            ext = os.path.splitext(name)[1].lstrip(".").upper() or label

            async def on_open(e, p=path, media_kind=kind, media_name=name):
                if not p or not os.path.exists(p):
                    toast("文件已不在原位置")
                    return
                try:
                    if media_kind == "image":
                        open_dialog(ft.AlertDialog(
                            modal=True, title=ft.Text(media_name),
                            content=ft.Container(width=min((page.width or 900) - 48, 900),
                                height=min((page.height or 700) - 160, 680),
                                content=ft.Image(src=p, expand=True, **contain_fit())),
                            actions=[ft.TextButton("关闭", on_click=close_dialog)]))
                        return
                    if media_kind == "audio" and fta is not None:
                        player = fta.Audio(src=str(Path(p).resolve()), autoplay=False)
                        # Audio 是 Flet Service；构造时会自动注册，不应放进 overlay 控件树。
                        await player.play()
                        async def stop_audio(_=None):
                            try: await player.release()
                            finally:
                                close_dialog(_)
                        open_dialog(ft.AlertDialog(modal=True, title=ft.Text(media_name),
                            content=ft.Row([ft.Icon(ft.Icons.AUDIO_FILE), ft.Text(media_name, expand=True),
                                            ft.IconButton(ft.Icons.STOP, on_click=stop_audio)]),
                            actions=[ft.TextButton("关闭", on_click=stop_audio)]))
                        return
                    if media_kind == "video" and ftv is not None:
                        player = ftv.Video(expand=True, autoplay=True,
                            playlist=[ftv.VideoMedia(str(Path(p).resolve()))])
                        open_dialog(ft.AlertDialog(modal=True, title=ft.Text(media_name),
                            content=ft.Container(width=min((page.width or 900) - 48, 900),
                                height=min((page.height or 700) - 160, 560), content=player),
                            actions=[ft.TextButton("关闭", on_click=close_dialog)]))
                        return
                    async def do_launch(_=None):
                        try:
                            launcher = getattr(page, "launch_url", None)
                            if launcher is None:
                                raise RuntimeError("no launch_url")
                            r = launcher(Path(p).resolve().as_uri())
                            if inspect.isawaitable(r):
                                await r
                        except Exception as ex2:
                            toast(f"无法在应用内打开：{err_text(ex2)}")

                    ext_l = os.path.splitext(p)[1].lower()
                    if ext_l in RISKY_EXTS or not ext_l:
                        async def confirm_launch(e2):
                            close_dialog(e2)
                            await do_launch()
                        open_dialog(ft.AlertDialog(
                            modal=True, title=ft.Text("打开这个文件？"),
                            content=ft.Text(
                                f"{media_name}\n\n这类文件打开后可能直接运行程序或脚本，"
                                "只应打开你信任的人发来、并且你在等的文件。"),
                            actions=[ft.TextButton("取消", on_click=close_dialog),
                                     ft.TextButton("仍然打开", on_click=confirm_launch)]))
                        return
                    await do_launch()
                except Exception as ex:
                    toast(f"无法在应用内打开：{err_text(ex)}")

            async def on_save_as(e, p=path, n=name):
                if not p or not os.path.isfile(p):
                    toast("文件已不在原位置")
                    return
                picker = ensure_file_picker()
                if picker is None:
                    toast("文件选择器尚未就绪，请稍后再试")
                    return
                if NEW_FILEPICKER:
                    # 0.82+：save_file 是 async 且直接返回目标路径；
                    # Web/iOS/Android 必须传 src_bytes，否则抛 ValueError
                    try:
                        with open(p, "rb") as fh:
                            data = fh.read()
                        dest = await picker.save_file(file_name=n, src_bytes=data)
                    except TypeError:  # 签名更老/更新
                        try:
                            dest = await picker.save_file(file_name=n)
                        except Exception as ex:
                            toast(f"无法另存：{err_text(ex)}")
                            return
                    except Exception as ex:
                        toast(f"无法另存：{err_text(ex)}")
                        return
                    if dest:
                        toast(f"已另存为：{dest}")
                else:
                    pending_save["src"] = p
                    try:
                        r = picker.save_file(file_name=n)
                        if inspect.isawaitable(r):
                            asyncio.ensure_future(r)
                    except Exception as ex:
                        toast(f"无法另存：{err_text(ex)}")

            icons = {
                "image": getattr(ft.Icons, "IMAGE", ft.Icons.ATTACH_FILE),
                "video": getattr(ft.Icons, "VIDEO_FILE", ft.Icons.ATTACH_FILE),
                "doc": getattr(ft.Icons, "DESCRIPTION", ft.Icons.ATTACH_FILE),
                "file": ft.Icons.ATTACH_FILE,
            }
            controls: list[ft.Control] = []
            clip = getattr(ft, "ClipBehavior", None)
            clip_val = getattr(clip, "HARD_EDGE", None) if clip is not None else None
            clip_kw = {"clip_behavior": clip_val} if clip_val is not None else {}
            align_val = getattr(getattr(ft, "Alignment", None), "CENTER", None)
            badge_bg = (
                getattr(ft.Colors, "PRIMARY_CONTAINER", bg) if is_me
                else getattr(ft.Colors, "SURFACE_CONTAINER", bg)
            )

            # ① 图片：小图内嵌缩略图（base64，跨桌面/Web）；大图降级成卡片
            if kind == "image":
                b64 = image_b64(path)
                preview = None
                if b64:
                    img_kw = dict(width=min(pane_w * 0.7, 300), height=190)
                    fit_enum = getattr(ft, "ImageFit", None)
                    fit_val = getattr(fit_enum, "COVER", None) if fit_enum else None
                    if fit_val is not None:
                        img_kw["fit"] = fit_val
                    try:
                        preview = ft.Image(src_base64=b64, **img_kw)  # Flet < 0.82
                    except TypeError:
                        # Flet >= 0.82 移除了 src_base64，src 直接接受 base64 字符串
                        try:
                            preview = ft.Image(src=b64, **img_kw)
                        except Exception:
                            try:
                                preview = ft.Image(src=path, **img_kw)
                            except Exception:
                                preview = None
                    except Exception:
                        preview = None
                if preview is not None:
                    controls.append(
                        ft.Container(
                            content=preview, border_radius=12,
                            on_click=on_open, **clip_kw,
                        )
                    )
                else:
                    controls.append(
                        ft.Container(
                            width=min(pane_w * 0.7, 300), height=72,
                            border_radius=12, bgcolor=bg,
                            alignment=align_val,
                            content=ft.Icon(icons["image"], size=32, color=fg),
                            on_click=on_open,
                        )
                    )

            # ② 视频：不内嵌播放器，给一个明显的播放入口，点开交给系统播放器
            if kind == "video":
                play_icon = getattr(
                    ft.Icons, "PLAY_CIRCLE_FILLED",
                    getattr(ft.Icons, "PLAY_ARROW", icons["video"]),
                )
                controls.append(
                    ft.Container(
                        width=min(pane_w * 0.7, 300), height=110,
                        padding=pad(10, 8), border_radius=12,
                        bgcolor=ft.Colors.SURFACE_CONTAINER_HIGHEST,
                        on_click=on_open, **clip_kw,
                        content=ft.Column(
                            tight=True, spacing=4,
                            alignment=ft.MainAxisAlignment.CENTER,
                            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                            controls=[
                                ft.Icon(play_icon, size=40, color=fg),
                                ft.Text("视频 · 点这里用系统播放器打开", size=11, color=fg),
                            ],
                        ),
                    )
                )

            # ③ 文档：扩展名徽标 + 类别标签；④ 其他：通用回形针
            controls.append(
                ft.Row(
                    spacing=8,
                    controls=[
                        ft.Icon(icons[kind], size=20, color=fg),
                        ft.Container(
                            padding=pad(6, 2),
                            border_radius=6,
                            bgcolor=badge_bg,
                            content=ft.Text(ext, size=10, weight=ft.FontWeight.W_700, color=fg),
                        ) if kind == "doc" else ft.Text(f"[{label}]", size=11, color=fg),
                        ft.Text(name, selectable=True, size=14, color=fg, expand=True),
                    ],
                )
            )
            controls.append(
                ft.Text(
                    f"{fmt_size(size)} · {path}",
                    size=11, selectable=True, max_lines=2,
                    overflow=ft.TextOverflow.ELLIPSIS, color=fg,
                )
            )
            controls.append(
                ft.Row(
                    spacing=4,
                    controls=[
                        ft.TextButton("打开", on_click=on_open,
                                      style=ft.ButtonStyle(color=fg)),
                        ft.TextButton("另存为", on_click=on_save_as,
                                      style=ft.ButtonStyle(color=fg)),
                    ],
                )
            )
            card = ft.Container(
                width=min(pane_w * 0.7, 300 if kind in ("image", "video") else 340),
                padding=pad(10, 8),
                border_radius=18,
                bgcolor=bg,
                content=ft.Column(tight=True, spacing=6, controls=controls),
            )
            return ft.Row(
                controls=[card],
                alignment=ft.MainAxisAlignment.END if is_me else ft.MainAxisAlignment.START,
            )
        width = pane_w * 0.7 if len(text) > 18 else None
        box = ft.Container(
            width=width,
            padding=pad(14, 10),
            border_radius=18,
            bgcolor=ft.Colors.PRIMARY if is_me else ft.Colors.SURFACE_CONTAINER_HIGHEST,
            content=ft.Text(
                text,
                selectable=True,
                size=15,
                color=ft.Colors.ON_PRIMARY if is_me else ft.Colors.ON_SURFACE,
            ),
        )
        return ft.Row(
            controls=[box],
            alignment=ft.MainAxisAlignment.END if is_me else ft.MainAxisAlignment.START,
        )

    def set_tab(i: int):
        state.tab = i
        refresh()

    def open_chat(name: str):
        state.friend = name
        refresh()

    def create_group_dialog(e=None):
        field = ft.TextField(label="群名称")
        members = ft.TextField(label="成员账号（逗号分隔；必须已互为好友）")
        def create(_):
            name = (field.value or "群聊").strip()[:40]
            selected = sorted(set([oleander_data.acc] + [x.strip().lower() for x in (members.value or "").split(",") if x.strip()]))
            missing = [x for x in selected if x != oleander_data.acc and x not in oleander_data.friend]
            if missing:
                toast("群成员必须互为好友：" + ", ".join(missing))
                return
            group_id = "group:" + secrets.token_hex(8)
            groups[group_id] = selected
            save_spaces()
            close_dialog()
            state.friend = group_id
            page.run_task(announce_group, group_id, name, selected)
            refresh()
        async def announce_group(group_id, name, selected):
            for acc in selected:
                if acc == oleander_data.acc:
                    continue
                try:
                    their = await ensure_peer_key(acc)
                    payload = {"kind":"group", "id":group_id[6:], "sender":oleander_data.acc,
                               "members":selected, "card":own_contact_card(), "data":envelope}
                    secure = e2ee.encrypt_v3(keys["sk"], keys["pk"], their,
                        CTRL + json.dumps(payload, ensure_ascii=False, separators=(",", ":")), device_id(),
                        next_send_ctr(oleander_data.acc, acc), int(time.time() * 1000))
                    await oleander_data.send_msg(oleander_data.acc2uid(acc), secure)
                except Exception as ex:
                    toast(f"通知 {acc} 失败：{err_text(ex)}")
        open_dialog(ft.AlertDialog(title=ft.Text("创建群聊"), content=ft.Column(width=320,tight=True,controls=[field,members]),
                                   actions=[ft.TextButton("取消",on_click=close_dialog),ft.TextButton("创建",on_click=create)]))

    def create_channel_dialog(e=None):
        name = ft.TextField(label="频道名称")
        subs = ft.TextField(label="订阅好友账号（逗号分隔）")
        def create(_):
            channel = (name.value or "").strip()[:40]
            selected = sorted(set([oleander_data.acc] + [x.strip().lower() for x in (subs.value or "").split(",") if x.strip()]))
            if not channel:
                toast("请填写频道名称")
                return
            if any(x != oleander_data.acc and x not in oleander_data.friend for x in selected):
                toast("频道订阅者必须是好友")
                return
            key = "channel:" + channel
            channels[channel] = selected
            save_spaces()
            close_dialog()
            state.friend = key
            refresh()
            toast("频道消息不加密，服务器和中转好友都可读取")
        open_dialog(ft.AlertDialog(title=ft.Text("创建频道（不加密）"),content=ft.Column(width=320,tight=True,controls=[name,subs]),
                                   actions=[ft.TextButton("取消",on_click=close_dialog),ft.TextButton("创建",on_click=create)]))

    def close_chat(e=None):
        state.friend = None
        refresh()

    def open_settings(e=None):
        state.show_settings = True
        refresh()

    def close_settings(e=None):
        state.show_settings = False
        refresh()

    def hint_box(text: str) -> ft.Control:
        return ft.Container(
            padding=24, content=ft.Text(text, color=ft.Colors.ON_SURFACE_VARIANT)
        )

    def build_items(wide: bool) -> list[ft.Control]:
        q = (ui["q"] or "").strip()
        rows = []
        for f in oleander_data.friend:
            last, ts = last_of(str(f))
            rows.append((str(f), last, ts))
        for f in list(groups) + ["channel:" + n for n in channels]:
            last, ts = last_of(f)
            rows.append((f, last or ("频道 · 不加密" if f.startswith("channel:") else "群聊 · 好友成员"), ts))
        rows.sort(key=lambda r: (-r[2], r[0]))  # 最近聊过的排前面

        def tile(f: str, last: str, ts: float) -> ft.Control:
            return ft.ListTile(
                title=ft.Text(f, weight=ft.FontWeight.W_500),
                subtitle=ft.Text(last, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                trailing=ft.Text(
                    fmt_ago(ts) if ts else "", size=12, color=ft.Colors.ON_SURFACE_VARIANT
                ),
                selected=(wide and state.friend == f),
                on_click=lambda e, n=f: open_chat(n),
                on_long_press=lambda e, n=f: confirm_remove(n),
            )

        if not q:
            return [tile(*r) for r in rows] if rows else [hint_box("还没有好友，点右上角的加号导入好友名片")]

        ql = q.lower()
        out: list[ft.Control] = []
        hit = [r for r in rows if ql in r[0].lower()]
        if hit:
            out.append(section("好友"))
            out += [tile(*r) for r in hit]
        msgs = search_messages(q)
        if msgs:
            out.append(section("聊天记录"))
            for f, text, ts in msgs:
                out.append(
                    ft.ListTile(
                        title=ft.Text(f, weight=ft.FontWeight.W_500),
                        subtitle=ft.Text(text, max_lines=2, overflow=ft.TextOverflow.ELLIPSIS),
                        trailing=ft.Text(
                            fmt_ago(ts), size=12, color=ft.Colors.ON_SURFACE_VARIANT
                        ),
                        on_click=lambda e, n=f: open_chat(n),
                    )
                )
        if not hit and not msgs:
            out.append(hint_box("没有找到相关好友或聊天记录"))
        return out

    def friend_list(wide: bool) -> ft.Control:
        ui["wide"] = wide
        items = ft.ListView(expand=True, controls=build_items(wide))
        ui["items"] = items

        def on_search(e):
            ui["q"] = e.control.value or ""
            items.controls = build_items(wide)
            items.update()

        controls: list[ft.Control] = []
        if wide:
            controls.append(
                ft.Container(
                    padding=ft.Padding(left=16, top=16, right=16, bottom=0),
                    content=ft.Row(
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        controls=[
                            ft.Text("聊天", size=22, weight=ft.FontWeight.W_600),
                            ft.IconButton(
                                icon=ft.Icons.PERSON_ADD, on_click=add_friend_dialog
                            ),
                        ],
                    ),
                )
            )
        controls.append(
            ft.Container(
                padding=pad(16, 10),
                content=ft.TextField(
                    hint_text="搜索好友或聊天记录",
                    prefix_icon=ft.Icons.SEARCH,
                    value=ui["q"],
                    dense=True,
                    filled=True,
                    border_radius=20,
                    border_width=0,
                    on_change=on_search,
                ),
            )
        )
        controls.append(ft.Row(wrap=True, controls=[
            ft.TextButton("建群", icon=ft.Icons.GROUP_ADD, on_click=create_group_dialog),
            ft.TextButton("建频道（不加密）", icon=ft.Icons.CAMPAIGN, on_click=create_channel_dialog),
        ]))
        controls.append(items)
        return ft.Column(expand=True, spacing=0, controls=controls)

    def chat_view(wide: bool) -> ft.Control:
        friend = state.friend
        assert friend is not None
        is_channel = friend.startswith("channel:")
        is_group = friend.startswith("group:")
        title = ("📢 " + friend[8:] + " · 明文频道") if is_channel else (("👥 " + friend[6:14] + " · 群聊") if is_group else friend)

        msg_list = ft.ListView(
            expand=True,
            spacing=8,
            auto_scroll=True,
            padding=16,
            controls=[bubble(t, me, wide) for me, t in load_history(friend)],
        )
        ui["msg_list"] = msg_list

        field = ft.TextField(
            value=drafts.get(friend, ""),
            hint_text="频道消息不加密" if is_channel else ("群成员均为好友" if is_group else "输入消息…"),
            expand=True,
            filled=True,
            border_radius=24,
            border_width=0,
            content_padding=pad(18, 12),
            shift_enter=True,
            min_lines=1,
            max_lines=4,
            on_change=lambda e: drafts.__setitem__(friend, e.control.value or ""),
        )

        async def send(e):
            text = (field.value or "").strip()
            if not text:
                return
            if text.startswith("/card "):
                target = text[6:].strip().lower()
                cards = [e2ee.parse_card(raw) for raw in contact_cards(oleander_data.acc)]
                card = next((item for item in cards if item.get("account") == target), None)
                if not card:
                    toast("找不到这位好友的本地名片")
                    return
                text = "OCX-CARD:" + json.dumps(card, ensure_ascii=False, separators=(",", ":"))
            if len(text.encode("utf-8")) > MAX_MSG_BYTES:
                toast(f"消息太长了（上限约 {MAX_MSG_BYTES} 字节，中文约 {MAX_MSG_BYTES // 3} 字）")
                return
            field.value = ""
            drafts[friend] = ""
            page.update()
            # 先发送，成功才进聊天记录；失败把原文放回输入框，不留下"已发送"的假记录
            if await on_send(friend, text):
                local_text = text
                if text.startswith("OCX-CARD:"):
                    try:
                        card_obj = e2ee.parse_card(text[len("OCX-CARD:"):])
                        local_text = f"👤 好友名片：{card_obj.get('nickname') or card_obj['account']} · {card_obj['account']}"
                    except Exception:
                        local_text = "⚠️ 无效好友名片"
                add_message(friend, local_text, True)
            else:
                field.value = text
                drafts[friend] = text
                page.update()
            await field.focus()

        field.on_submit = send

        async def start_pick(kind: str):
            """按类别调起文件选择器；voice 则进入录音流程。"""
            if kind == "voice":
                await record_voice(state.friend)
                return
            picker = ensure_file_picker()  # 首帧后才注册 Service，避开 Unknown control
            if picker is None:
                toast("文件选择器尚未就绪，请稍后再试")
                return
            pick_target["friend"] = state.friend
            pick_target["kind"] = kind
            close_dialog()
            exts = PICK_EXTS[kind]
            try:
                if NEW_FILEPICKER:
                    kw = {"allow_multiple": False}
                    # Web / iOS / Android 拿不到本地路径，必须把内容读进 bytes
                    platform = getattr(page, "platform", None)
                    pname = str(getattr(platform, "value", platform) or "").lower()
                    if getattr(page, "web", False) or pname in ("web", "ios", "android"):
                        kw["with_data"] = True
                    if kind == "image":
                        kw["file_type"] = ft.FilePickerFileType.IMAGE
                    elif kind == "video":
                        kw["file_type"] = ft.FilePickerFileType.VIDEO
                    elif exts:
                        kw["file_type"] = ft.FilePickerFileType.CUSTOM
                        kw["allowed_extensions"] = exts
                    try:
                        files = await picker.pick_files(**kw)
                    except TypeError:  # 参数不被支持：退化为不限类型
                        kw.pop("file_type", None)
                        kw.pop("allowed_extensions", None)
                        files = await picker.pick_files(**kw)
                    finish_picked(files or [], kind)
                else:
                    r = picker.pick_files(allow_multiple=False)
                    if inspect.isawaitable(r):
                        await r
                    # 旧版结果由 on_file_result 回调送达
            except Exception as ex:
                toast(f"无法选择文件：{err_text(ex)}")

        async def record_voice(friend: str):
            if not connected or not keys["sk"]:
                toast("未连接或加密密钥未就绪，暂时不能发语音")
                return
            path = os.path.join(kind_dir("audio"), "voice-" + secrets.token_hex(6) + ".wav")
            status = ft.Text("点击开始录音")
            async def start_record(e):
                try:
                    if await recorder.start_recording(output_path=path):
                        status.value = "正在录音…完成后点击发送"
                        dialog.actions = [ft.TextButton("停止并发送", on_click=stop_record)]
                        page.update()
                except Exception as ex:
                    toast(f"无法开始录音：{err_text(ex)}")
            async def stop_record(e):
                try:
                    saved = await recorder.stop_recording()
                    close_dialog(e)
                    await send_file(friend, saved or path, os.path.basename(saved or path))
                except Exception as ex:
                    toast(f"录音发送失败：{err_text(ex)}")
            dialog = ft.AlertDialog(modal=True, title=ft.Text("发送语音"), content=status,
                actions=[ft.TextButton("开始录音", on_click=start_record), ft.TextButton("取消", on_click=close_dialog)])
            open_dialog(dialog)

        def on_pick(e):
            if not state.friend:
                return
            if not connected or not keys["sk"]:
                toast("未连接或加密密钥未就绪，暂时不能发文件")
                return
            opts = [
                ("image", getattr(ft.Icons, "IMAGE", ft.Icons.ATTACH_FILE),
                 "图片", "照片 / 截图，聊天里直接显示缩略图"),
                ("video", getattr(ft.Icons, "VIDEO_FILE", ft.Icons.ATTACH_FILE),
                 "视频", "用系统播放器打开"),
                ("audio", getattr(ft.Icons, "AUDIO_FILE", ft.Icons.ATTACH_FILE),
                 "音频", "选择音频文件发送"),
                ("voice", getattr(ft.Icons, "MIC", ft.Icons.ATTACH_FILE),
                 "语音", "现场录音后发送"),
                ("doc", getattr(ft.Icons, "DESCRIPTION", ft.Icons.ATTACH_FILE),
                 "文档", "PDF / Office / 文本等"),
                ("file", ft.Icons.ATTACH_FILE,
                 "其他文件", "任意格式，按通用附件显示"),
            ]

            def tile(kind, ico, title, sub):
                return ft.ListTile(
                    leading=ft.Icon(ico),
                    title=ft.Text(title),
                    subtitle=ft.Text(sub, size=12),
                    on_click=lambda e, k=kind: page.run_task(start_pick, k),
                )

            open_dialog(
                ft.AlertDialog(
                    title=ft.Text("发送"),
                    content=ft.Column(
                        width=300, tight=True, spacing=0,
                        controls=[tile(*o) for o in opts],
                    ),
                    actions=[ft.TextButton("取消", on_click=close_dialog)],
                )
            )

        status = ft.Text(
            "", size=12, visible=False, color=ft.Colors.ON_SURFACE_VARIANT
        )
        ui["file_status"] = status

        input_bar = ft.Container(
            padding=pad(12, 8),
            content=ft.Row(
                vertical_alignment=ft.CrossAxisAlignment.END,
                controls=[
                    field,
                    ft.IconButton(
                        icon=ft.Icons.ATTACH_FILE,
                        tooltip="发送图片 / 视频 / 文档 / 文件（需双方在线，支持分段重传）",
                        on_click=on_pick,
                    ),
                    ft.IconButton(
                        icon=ft.Icons.SEND_ROUNDED,
                        icon_color=ft.Colors.ON_PRIMARY,
                        bgcolor=ft.Colors.PRIMARY,
                        on_click=send,
                    ),
                ],
            ),
        )

        controls: list[ft.Control] = []
        if wide:
            controls += [
                ft.Container(
                    padding=pad(16, 12),
                    content=ft.Row(
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        controls=[
                            ft.Text(title, size=18, weight=ft.FontWeight.W_600),
                            ft.Row(
                                tight=True,
                                spacing=0,
                                controls=[
                                    ft.IconButton(
                                        icon=ft.Icons.DELETE_OUTLINE,
                                        tooltip=tr("clear_chat"),
                                        on_click=lambda e, a=friend: confirm_clear_chat(a),
                                    ),
                                    ft.IconButton(
                                        icon=ft.Icons.INFO_OUTLINE,
                                        on_click=lambda e, a=friend: page.run_task(
                                            show_friend_profile, a
                                        ),
                                    ),
                                ],
                            ),
                        ],
                    ),
                ),
                ft.Divider(height=1),
            ]
        controls += [
            msg_list,
            ft.Container(padding=pad(16, 0), content=status),
            input_bar,
        ]
        return ft.Column(expand=True, spacing=0, controls=controls)

    def profile_view(wide: bool) -> ft.Control:
        p = oleander_data.profile
        return ft.Container(
            padding=24,
            content=ft.Column(
                spacing=8,
                controls=[
                    ft.Text(p.get("nickname", ""), size=26, weight=ft.FontWeight.W_700),
                    ft.Text(f"账号：{p.get('acc', '')}", color=ft.Colors.ON_SURFACE_VARIANT),
                    ft.Text(f"ID：{p.get('uid', '')}", color=ft.Colors.ON_SURFACE_VARIANT),
                    ft.Text(p.get("bio") or "这个人很懒，什么都没写"),
                    ft.Divider(height=24),
                    ft.Row(
                        wrap=True,
                        spacing=8,
                        controls=[
                            ft.FilledTonalButton(
                                "编辑资料", icon=ft.Icons.EDIT, on_click=edit_profile_dialog
                            ),
                            ft.FilledTonalButton(
                                tr("settings"), icon=ft.Icons.SETTINGS, on_click=open_settings
                            ),
                        ],
                    ),
                ],
            ),
        )

    def login_view() -> ft.Control:
        gs = oleander_data.get_settings
        w = min(360, (page.width or 400) - 48)
        reg_mode = ui.get("auth_mode") == "register"
        server = ft.TextField(label=tr("server_address"), value=gs["server"])
        acc = ft.TextField(label=tr("account"), value=gs["account"])
        pw = ft.TextField(
            label=tr("passphrase"), password=True, can_reveal_password=True
        )
        remember_pin = ft.Checkbox(label=tr("remember_login"), value=False, visible=not reg_mode)
        pw2 = ft.TextField(
            label=tr("repeat_passphrase"), password=True, can_reveal_password=True, visible=reg_mode
        )
        warn = ft.Text(
            tr("passphrase_help"),
            size=12, visible=reg_mode, color=ft.Colors.ON_SURFACE_VARIANT,
        )
        ring = ft.ProgressRing(visible=False, width=20, height=20, stroke_width=2)
        btn = ft.FilledButton(tr("register") if reg_mode else tr("login"))
        switch = ft.TextButton(tr("have_account_login") if reg_mode else tr("no_account_register"))

        async def save_fields():
            st = oleander_data.settings
            st.server = (server.value or "").strip()
            st.account = (acc.value or "").strip()
            await oleander_data.set_settings(st)

        def busy(on: bool):
            btn.disabled = switch.disabled = on
            ring.visible = on
            page.update()

        async def go(e):
            if reg_mode and (pw.value or "") != (pw2.value or ""):
                toast(tr("passphrase_mismatch"))
                return
            await save_fields()
            login_pin["value"] = pw.value or ""
            if not reg_mode:
                if remember_pin.value:
                    await secure_storage.set("saved_login", json.dumps({"server": server.value, "account": acc.value, "pin": pw.value}))
                else:
                    await secure_storage.remove("saved_login")
            busy(True)
            ok = await do_login(register=reg_mode)
            if ok and remember_pin.value and not reg_mode:
                await secure_storage.set("saved_login", json.dumps({"server": server.value, "account": acc.value, "pin": pw.value, "session": oleander_data.session_token}))
            busy(False)
            if ok:
                pw.value = pw2.value = ""
                ui["auth_mode"] = "login"
                ui["login_go"] = None
                await enter_app()

        async def switch_mode(e):
            if reg_mode:
                ui["auth_mode"] = "login"
                refresh()
                return
            # 点「注册」：先问服务器能不能在客户端注册，再决定显示表单还是打开网页
            if not (server.value or "").strip():
                toast("请先填写服务器地址")
                return
            await save_fields()
            busy(True)
            cfg = await oleander_data.server_config()
            busy(False)
            if cfg is not None and not cfg["allow_client_register"]:
                await open_web_register(cfg["allow_web_register"])
                return
            if cfg is None:
                toast("无法读取服务器的注册设置，仍可尝试在此注册")
            ui["auth_mode"] = "register"
            refresh()

        btn.on_click = go
        pw.on_submit = go if not reg_mode else None
        pw2.on_submit = go
        switch.on_click = switch_mode
        ui["login_go"] = go

        return ft.Container(
            expand=True,
            alignment=ft.Alignment(0, 0),
            content=ft.Column(
                width=w,
                tight=True,
                spacing=14,
                scroll=ft.ScrollMode.AUTO,
                controls=[
                    ft.Text("OleanderChatX", size=28, weight=ft.FontWeight.W_700),
                    ft.Dropdown(
                        value=i18n.normalize_language(gs.get("lang")),
                        options=[ft.dropdown.Option(code, tr(label)) for code, label in (
                            ("zh-CN", "language_zh_cn"), ("zh-TW", "language_zh_tw"), ("en", "language_en")
                        )],
                        on_select=lambda e: page.run_task(change_language, e.control.value),
                    ),
                    ft.Text(tr("register") if reg_mode else tr("login"), size=16, weight=ft.FontWeight.W_600),
                    server,
                    acc,
                    pw,
                    remember_pin,
                    pw2,
                    warn,
                    ft.Row(controls=[btn, ring, switch], spacing=12),
                ],
            ),
        )

    async def change_language(language: str):
        st = oleander_data.settings
        st.lang = i18n.normalize_language(language)
        await oleander_data.set_settings(st)
        refresh()

    def settings_view(wide: bool) -> ft.Control:
        def apply(key: str, value):
            oleander_data.settings.__setattr__(key, value)
            page.run_task(oleander_data.prefs.set, PREFIX + key, value)
            if key == "dark":
                page.theme_mode = ft.ThemeMode.DARK if value else ft.ThemeMode.LIGHT
                page.update()
            on_setting_change(key, value)

        def switch_tile(title: str, key: str, subtitle: str | None = None):
            return ft.ListTile(
                title=ft.Text(title),
                subtitle=ft.Text(subtitle) if subtitle else None,
                trailing=ft.Switch(
                    value=bool(oleander_data.get_settings[key]),
                    on_change=lambda e: apply(key, e.control.value),
                ),
            )

        def logout(e):
            page.run_task(on_logout)

        def clear_cache(e):
            on_clear_cache()

        controls: list[ft.Control] = []
        if wide:
            controls += [
                ft.Container(
                    padding=pad(16, 12),
                    content=ft.Text(tr("settings"), size=18, weight=ft.FontWeight.W_600),
                ),
                ft.Divider(height=1),
            ]

        gs = oleander_data.get_settings
        controls += [
            section(tr("language")),
            ft.Container(
                padding=pad(16, 4),
                content=ft.Dropdown(
                    value=i18n.normalize_language(gs.get("lang")),
                    options=[
                        ft.dropdown.Option("zh-CN", tr("language_zh_cn")),
                        ft.dropdown.Option("zh-TW", tr("language_zh_tw")),
                        ft.dropdown.Option("en", tr("language_en")),
                    ],
                    on_select=lambda e: page.run_task(change_language, e.control.value),
                ),
            ),
            section(tr("appearance")),
            switch_tile(tr("dark_mode"), "dark"),
            section(tr("notifications")),
            switch_tile(tr("message_notifications"), "notify", tr("notify_subtitle")),
            section(tr("connection")),
            ft.Container(
                padding=pad(16, 4),
                content=ft.TextField(
                    label=tr("server_address"),
                    value=gs["server"],
                    on_change=lambda e: apply("server", e.control.value),
                ),
            ),
            ft.ListTile(title=ft.Text(tr("authentication")), subtitle=ft.Text(tr("authentication_subtitle"))),
            ft.ListTile(title=ft.Text(tr("change_password")),  trailing=ft.Icon(ft.Icons.CHEVRON_RIGHT), on_click=change_password_dialog),
            ft.ListTile(title=ft.Text(tr("web_account")), subtitle=ft.Text(tr("web_account_subtitle")), trailing=ft.Icon(ft.Icons.OPEN_IN_BROWSER), on_click=open_web_account),
            section(tr("security")),
            ft.ListTile(title=ft.Text(tr("delete_account")), subtitle=ft.Text(tr("delete_account_subtitle")), trailing=ft.Icon(ft.Icons.DELETE_OUTLINE), on_click=confirm_delete_account),
            ft.ListTile(
                title=ft.Text(tr("fingerprint")),
                subtitle=ft.Text(
                    e2ee.fingerprint(keys["pk"]) if keys["pk"] else tr("not_ready"), selectable=True
                ),
            ),
            ft.ListTile(
                title=ft.Text(tr("export_key")),
                subtitle=ft.Text(tr("export_key_subtitle")),
                trailing=ft.Icon(ft.Icons.CHEVRON_RIGHT),
                on_click=export_key_dialog,
            ),
            section(tr("storage")),
            ft.ListTile(
                title=ft.Text(tr("clear_cache")),
                trailing=ft.Icon(ft.Icons.CHEVRON_RIGHT),
                on_click=clear_cache,
            ),
            section(tr("about")),
            ft.ListTile(title=ft.Text(tr("version")), trailing=ft.Text("0.1.0")),
            ft.Container(
                padding=pad(16, 16),
                content=ft.OutlinedButton(
                    tr("logout"), icon=ft.Icons.LOGOUT, on_click=logout
                ),
            ),
        ]
        return ft.ListView(expand=True, controls=controls)

    def build_wide() -> ft.Control:
        rail = ft.NavigationRail(
            selected_index=state.tab,
            label_type=ft.NavigationRailLabelType.ALL,
            min_width=80,
            destinations=[
                ft.NavigationRailDestination(
                    icon=ft.Icons.CHAT_BUBBLE_OUTLINE,
                    selected_icon=ft.Icons.CHAT_BUBBLE,
                    label=tr("chat"),
                ),
                ft.NavigationRailDestination(
                    icon=ft.Icons.PERSON_OUTLINE,
                    selected_icon=ft.Icons.PERSON,
                    label=tr("me"),
                ),
            ],
            on_change=lambda e: set_tab(int(e.control.selected_index)),
        )

        if state.tab == 0:
            left = friend_list(True)
            right = chat_view(True) if state.friend else placeholder(tr("choose_friend"))
        else:
            left = profile_view(True)
            right = settings_view(True) if state.show_settings else placeholder(tr("settings"))

        ui["left"] = ft.Container(width=320, content=left)
        return ft.Row(
            expand=True,
            spacing=0,
            controls=[
                rail,
                ft.VerticalDivider(width=1),
                ui["left"],
                ft.VerticalDivider(width=1),
                ft.Container(expand=True, content=right),
            ],
        )

    def build_narrow() -> ft.Control:
        def bar(title: str, back=None) -> ft.AppBar:
            return ft.AppBar(
                title=ft.Text(title),
                center_title=False,
                leading=ft.IconButton(icon=ft.Icons.ARROW_BACK, on_click=back)
                if back
                else None,
            )

        def nav() -> ft.NavigationBar:
            return ft.NavigationBar(
                selected_index=state.tab,
                destinations=[
                    ft.NavigationBarDestination(
                        icon=ft.Icons.CHAT_BUBBLE_OUTLINE,
                        selected_icon=ft.Icons.CHAT_BUBBLE,
                        label=tr("chat"),
                    ),
                    ft.NavigationBarDestination(
                        icon=ft.Icons.PERSON_OUTLINE,
                        selected_icon=ft.Icons.PERSON,
                        label=tr("me"),
                    ),
                ],
                on_change=lambda e: set_tab(int(e.control.selected_index)),
            )

        if state.tab == 0:
            if state.friend:
                page.appbar = bar(state.friend, close_chat)
                page.appbar.actions = [
                    ft.IconButton(
                        icon=ft.Icons.DELETE_OUTLINE,
                        tooltip=tr("clear_chat"),
                        on_click=lambda e, a=state.friend: confirm_clear_chat(a),
                    ),
                    ft.IconButton(
                        icon=ft.Icons.INFO_OUTLINE,
                        on_click=lambda e, a=state.friend: page.run_task(show_friend_profile, a),
                    )
                ]
                return chat_view(False)
            page.appbar = bar(tr("chat"))
            page.appbar.actions = [
                ft.IconButton(icon=ft.Icons.PERSON_ADD, on_click=add_friend_dialog)
            ]
            page.navigation_bar = nav()
            return friend_list(False)

        if state.show_settings:
            page.appbar = bar(tr("settings"), close_settings)
            return settings_view(False)
        page.appbar = bar(tr("me"))
        page.navigation_bar = nav()
        return profile_view(False)

    root = ft.Container(expand=True)

    def refresh(e=None):
        nonlocal layout_wide
        ui["msg_list"] = None
        ui["left"] = None
        ui["items"] = None
        ui["file_status"] = None
        # 注意：ui["fp"] 不清空，FilePicker 是长生命周期 Service，不能反复重建
        page.appbar = None
        page.navigation_bar = None
        layout_wide = is_wide()
        if not state.logged_in:
            root.content = login_view()
        else:
            root.content = build_wide() if layout_wide else build_narrow()
        page.update()

    def on_resize(e=None):
        # 手机弹出键盘也会触发 resize；只有横/竖屏真的变了才重建界面，避免输入框丢焦点
        if is_wide() != layout_wide:
            refresh()

    page.on_resize = on_resize
    page.on_resized = on_resize

    def finish_saved(dest: str | None, src: str | None = None):
        """另存完成：0.82+ 已由 src_bytes 写好，旧版需要我们自己复制。"""
        if not dest:
            return
        if src and os.path.isfile(src):
            try:
                shutil.copyfile(src, dest)
            except Exception as ex:
                toast(f"另存失败：{err_text(ex)}")
                return
        toast(f"已另存为：{dest}")

    def finish_picked(files, wanted_kind: str = "file"):
        """0.82+ 的 await 返回值 / 旧版的 on_result 回调，都汇到这里。"""
        if not files:
            return
        f = files[0]
        friend = pick_target.get("friend") or state.friend
        if not friend:
            return
        name = str(getattr(f, "name", None) or "文件")
        real_kind = file_kind(name)
        wanted = str(wanted_kind or "file")
        if wanted != "file" and real_kind != wanted:
            # 某些平台会忽略 allowed_extensions：以真实文件为准重新归类
            toast(f"实际是{KIND_LABEL[real_kind]}，已按{KIND_LABEL[real_kind]}归类")
        path = getattr(f, "path", None)
        blob = getattr(f, "bytes", None)
        if not path or not os.path.isfile(path):
            if blob is not None:  # Web/iOS/Android：with_data=True 带回的内容
                path = os.path.join(
                    DOWNLOAD_DIR, "send-" + secrets.token_hex(6) + "-" + safe_filename(name)
                )
                try:
                    with open(path, "wb") as fh:
                        fh.write(blob)
                except Exception as ex:
                    toast(f"读取文件失败：{err_text(ex)}")
                    return
            else:
                toast("当前环境读不到该文件，请用桌面端发送")
                return
        page.run_task(send_file, friend, path, name)

    def on_file_result(e):
        """仅旧版 Flet（<0.82）使用；0.82+ 的 FilePicker 已没有 on_result。"""
        p = getattr(e, "path", None)
        if p:
            finish_saved(p, pending_save.pop("src", None))
            return
        finish_picked(getattr(e, "files", None) or [], pick_target.get("kind"))

    # Flet 0.82 起 FilePicker 改为 Service：构造不再接受 on_result，
    # pick_files()/save_file() 是 async 且直接返回结果，FilePickerResultEvent 被移除。
    # 代际判定用「是不是 Service 子类」比「有没有 FilePickerResultEvent」更本质。
    NEW_FILEPICKER = hasattr(ft, "Service") and issubclass(ft.FilePicker, ft.Service)

    def ensure_file_picker():
        """延迟创建 / 注册 FilePicker。

        0.82+ 的 FilePicker 是 Service：构造瞬间 Service.init() 会调用
        page._services.register_service(self)，后者立刻 update() 把控件推给前端。
        若在首帧 page.update() 之前构造，前端还没建好 service 监听，就会报
        "Unknown control: FilePicker"（Flet 0.80+ 已知时序问题，见 issue #6251）。
        因此这里只在首次渲染完成后、或用户第一次真正点选文件时才创建。
        """
        p = ui.get("fp")
        if p is not None:
            return p
        try:
            if NEW_FILEPICKER:
                # 构造时若有 page context，Service.init() 会自动注册，不要再手动 append
                try:
                    auto_registered = ft.context.page is page
                except RuntimeError:
                    auto_registered = False
                p = ft.FilePicker()
                if not auto_registered:
                    # 事件任务里丢了 context：显式挂到 ServiceRegistry（不是渲染树）
                    reg = getattr(page, "_services", None)
                    if reg is not None and hasattr(reg, "register_service"):
                        reg.register_service(p)
                # 注意：绝不 page.services.append(p) / page.overlay.append(p)
                # ——前者是 skip 字段不会同步，后者会把 Service 当普通控件渲染。
            else:
                p = ft.FilePicker(on_result=on_file_result)
                # 旧版走 overlay，同样必须等首帧之后
                page.overlay.append(p)
                page.update()
            ui["fp"] = p
            return p
        except Exception as ex:
            print("OLEANDER: FilePicker init failed", repr(ex), flush=True)
            return None

    page.add(ft.SafeArea(expand=True, content=root))
    refresh()  # 一打开先显示登录页，登录成功后才会进入主界面
    # Services must be registered only after the first page frame exists.
    secure_storage = fss.SecureStorage() if fss is not None else None
    recorder = far.AudioRecorder() if far is not None else None
    try:
        saved = json.loads(await secure_storage.get("saved_login") or "null")
        if saved and saved.get("account") and saved.get("pin"):
            oleander_data.settings.server = saved.get("server") or oleander_data.settings.server
            oleander_data.settings.account = saved["account"]
            login_pin["value"] = saved["pin"]
            oleander_data.session_token = str(saved.get("session") or "")
            if await do_login(silent=True):
                await enter_app()
    except Exception as ex:
        print("OLEANDER: saved login unavailable", repr(ex), flush=True)
    # 首帧 page.update() 完成后才构造 FilePicker Service。
    # 过早构造会在前端尚未注册 service 监听时推送 "FilePicker" 控件，
    # 触发 "Unknown control: FilePicker"（Flet 0.80+ 已知时序 bug）。
    ensure_file_picker()



if __name__ == "__main__":
    ft.run(main)