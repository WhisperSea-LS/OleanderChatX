import json
import os
import sqlite3
import time
import asyncio
from dataclasses import dataclass
import data_main as dm
import e2ee
import flet as ft
from notify_ext import Notifier

PREFIX = "oleander.chatx."
# 好友申请等控制消息：走普通消息通道，data 以此前缀开头，不会存进聊天记录
CTRL = "\x01ocx:"
MAX_MSG_BYTES = 5000  # 加密+base64 后需 < 服务器 8000 字符上限
DATA_DIR = os.getenv("FLET_APP_STORAGE_DATA", ".")
db = sqlite3.connect(os.path.join(DATA_DIR, "chat.db"), check_same_thread=False)
db.execute(
    """CREATE TABLE IF NOT EXISTS messages(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        friend TEXT, is_me INTEGER, text TEXT, ts REAL)"""
)
db.execute("CREATE INDEX IF NOT EXISTS idx_friend ON messages(friend, ts)")
db.execute(
    "CREATE TABLE IF NOT EXISTS identity(me TEXT PRIMARY KEY, sk TEXT, pk TEXT)"
)
db.execute(
    "CREATE TABLE IF NOT EXISTS peer_key(me TEXT, acc TEXT, pk TEXT, PRIMARY KEY(me, acc))"
)
db.execute(
    """CREATE TABLE IF NOT EXISTS friend_req(
        me TEXT, acc TEXT, direction TEXT, nick TEXT, ts REAL,
        PRIMARY KEY(me, acc, direction))"""
)
db.commit()


def save_message(friend: str, text: str, is_me: bool, ts: float | None = None):
    db.execute(
        "INSERT INTO messages(friend, is_me, text, ts) VALUES(?,?,?,?)",
        (friend, int(is_me), text, ts or time.time()),
    )
    db.commit()


def load_history(friend: str, limit: int = 200) -> list[tuple[bool, str]]:
    rows = db.execute(
        "SELECT is_me, text FROM messages WHERE friend=? ORDER BY ts DESC, id DESC LIMIT ?",
        (friend, limit),
    ).fetchall()
    return [(bool(m), t) for m, t in reversed(rows)]


def last_of(friend: str) -> tuple[str, float]:
    row = db.execute(
        "SELECT text, ts FROM messages WHERE friend=? ORDER BY ts DESC, id DESC LIMIT 1",
        (friend,),
    ).fetchone()
    return (row[0], row[1] or 0) if row else ("", 0)


def search_messages(q: str, limit: int = 50) -> list[tuple[str, str, float]]:
    # 用 instr 而不是 LIKE，避免用户输入 % 或 _ 被当成通配符
    return db.execute(
        "SELECT friend, text, ts FROM messages "
        "WHERE instr(lower(text), lower(?)) > 0 ORDER BY ts DESC, id DESC LIMIT ?",
        (q, limit),
    ).fetchall()


def ident_get(me: str) -> tuple[str, str] | None:
    row = db.execute("SELECT sk, pk FROM identity WHERE me=?", (me,)).fetchone()
    return (row[0], row[1]) if row else None


def ident_set(me: str, sk: str, pk: str):
    db.execute("INSERT OR REPLACE INTO identity(me, sk, pk) VALUES(?,?,?)", (me, sk, pk))
    db.commit()


def peer_get(me: str, acc: str) -> str | None:
    row = db.execute("SELECT pk FROM peer_key WHERE me=? AND acc=?", (me, acc)).fetchone()
    return row[0] if row else None


def peer_set(me: str, acc: str, pk: str):
    db.execute("INSERT OR REPLACE INTO peer_key(me, acc, pk) VALUES(?,?,?)", (me, acc, pk))
    db.commit()


def delete_history(friend: str):
    db.execute("DELETE FROM messages WHERE friend=?", (friend,))
    db.commit()


def req_add(me: str, acc: str, direction: str, nick: str = ""):
    db.execute(
        "INSERT OR REPLACE INTO friend_req(me, acc, direction, nick, ts) VALUES(?,?,?,?,?)",
        (me, acc, direction, nick or acc, time.time()),
    )
    db.commit()


def req_del(me: str, acc: str, direction: str):
    db.execute(
        "DELETE FROM friend_req WHERE me=? AND acc=? AND direction=?", (me, acc, direction)
    )
    db.commit()


def req_has(me: str, acc: str, direction: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM friend_req WHERE me=? AND acc=? AND direction=?",
            (me, acc, direction),
        ).fetchone()
        is not None
    )


def req_list(me: str, direction: str) -> list[tuple[str, str]]:
    return db.execute(
        "SELECT acc, nick FROM friend_req WHERE me=? AND direction=? ORDER BY ts DESC",
        (me, direction),
    ).fetchall()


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
    oleander_data = dm.oleander_chat_data(prefs, PREFIX)
    await oleander_data.load()
    page.theme_mode = (
        ft.ThemeMode.DARK if oleander_data.settings.dark else ft.ThemeMode.LIGHT
    )

    state = State()
    ui = {"msg_list": None, "left": None, "items": None, "wide": True, "q": ""}
    connected = False  # 网络是否连通（断线时为 False，会自动重连）
    layout_wide: bool | None = None
    _recv_task: asyncio.Task | None = None
    _dialog = {"d": None}

    # ---------------- 后台运行 / 通知 / 托盘 ----------------
    def open_chat_from_notification(acc: str):
        state.tab, state.show_settings = 0, False
        state.friend = acc if acc in oleander_data.friend else None
        refresh()

    notifier = Notifier(
        page, asyncio.get_running_loop(), on_open_chat=open_chat_from_notification
    )

    # ---------------- E2EE 状态 ----------------
    keys: dict = {"sk": None, "pk": None}  # 当前账号的身份密钥（私钥只在本机）
    key_checked: set[str] = set()  # 本次登录已和云端核对过公钥的好友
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

    # ---------------- 连接 / 登录 / 收消息 ----------------
    async def do_login(silent: bool = False) -> bool:
        nonlocal connected
        s = oleander_data.get_settings
        if not (s["server"] and s["account"] and s["password"]):
            if not silent:
                toast("请填写服务器、账号和密码")
            return False
        try:
            await oleander_data.close()
            await oleander_data.connect()
            await oleander_data.login(s["account"], s["password"])
            await setup_identity()
        except Exception as e:
            await oleander_data.close()
            if not silent:
                toast(f"登录失败：{err_text(e)}")
            return False
        connected = True
        if oleander_data.created and not silent:
            toast("该账号不存在，已为你自动注册")
        return True

    def start_recv():
        nonlocal _recv_task
        if (
            _recv_task is not None
            and not _recv_task.done()
            and _recv_task is not asyncio.current_task()
        ):
            _recv_task.cancel()
        _recv_task = asyncio.create_task(recv_loop())

    async def enter_app():
        state.logged_in = True
        await notifier.start(oleander_data.settings.notify)
        refresh()
        await finish_login()

    async def recv_loop():
        nonlocal connected
        while True:
            msg = await oleander_data.recv(timeout=30)
            if msg is None:
                continue
            if msg.get("t") == "closed":
                break
            friend_uid = msg.get("from", "")
            data = msg.get("data", "")
            if not (friend_uid and data):
                continue
            friend_acc = oleander_data.uid2acc(friend_uid)
            if friend_acc == friend_uid:  # 还不认识这个 uid，向服务器查账号名
                try:
                    await oleander_data.who(ids=[friend_uid])
                    friend_acc = oleander_data.uid2acc(friend_uid)
                except Exception:
                    pass
            if str(data).startswith(CTRL):
                try:
                    await handle_ctrl(friend_acc, str(data)[len(CTRL):])
                except Exception as ex:
                    print("OLEANDER: handle_ctrl failed", repr(ex), flush=True)
                continue
            if friend_acc not in oleander_data.friend:
                continue  # 好友需双方确认；非好友发来的聊天消息一律丢弃
            ts = msg.get("ts")  # 服务器时间戳（毫秒），离线消息也能显示真实发送时间
            text = await open_envelope(friend_acc, str(data))
            add_message(friend_acc, text, False, ts / 1000 if ts else None)
            if notifier.should_notify(
                oleander_data.settings.notify, state.friend, friend_acc
            ):
                await notifier.notify_message(friend_acc, text)

        # ---- 走到这里说明掉线了：自动重连（指数退避，最长 30 秒一次）----
        if not state.logged_in:
            return
        connected = False
        toast("连接已断开，正在重连…")
        delay = 2
        while state.logged_in:
            await asyncio.sleep(delay)
            if await do_login(silent=True):
                toast("已重新连接")
                await finish_login()
                return
            delay = min(delay * 2, 30)

    async def on_send(friend: str, text: str):
        if not connected:
            toast("未连接服务器，消息未送达")
            return
        if not keys["sk"]:
            toast("加密密钥未就绪，消息未发送")
            return
        try:
            their = await ensure_peer_key(friend)
            data = e2ee.encrypt(keys["sk"], keys["pk"], their, text)
            r = await oleander_data.send_msg(oleander_data.acc2uid(friend), data)
            if r == "queued":
                toast("对方当前不在线，消息已排队")
        except Exception as e:
            toast(f"发送失败：{err_text(e)}")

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
        keys["sk"] = keys["pk"] = None
        key_checked.clear()
        key_warned.clear()
        await oleander_data.close()
        st = oleander_data.settings
        st.account = ""
        st.password = ""
        await oleander_data.set_settings(st)
        oleander_data.friend = []
        oleander_data.profile = {}
        state.tab, state.friend, state.show_settings = 0, None, False
        ui["q"] = ""
        refresh()

    def on_clear_cache():
        db.execute("DELETE FROM messages")
        db.commit()
        toast("缓存已清除")
        refresh()

    def add_message(friend: str, text: str, is_me: bool, ts: float | None = None):
        save_message(friend, text, is_me, ts)
        if ui["msg_list"] is not None and state.friend == friend:
            ui["msg_list"].controls.append(bubble(text, is_me, is_wide()))
            page.update()
        refresh_friend_list()

    def refresh_friend_list():
        """有新消息/好友变化时刷新好友列表项（保留搜索框内容和焦点）。"""
        if state.logged_in and ui["items"] is not None:
            ui["items"].controls = build_items(ui["wide"])
            ui["items"].update()

    # ---------------- 双向好友：申请 / 通过 / 拒绝 / 撤回 / 删除 ----------------
    async def send_ctrl(acc: str, payload: dict):
        if not connected:
            raise dm.ChatError("未连接服务器")
        if oleander_data.acc2uid(acc) == acc:  # 还不知道对方 uid
            await oleander_data.who(accs=[acc])
        uid = oleander_data.acc2uid(acc)
        await oleander_data.send_msg(uid, CTRL + json.dumps(payload, ensure_ascii=False))

    async def send_ctrl_quiet(acc: str, payload: dict):
        try:
            await send_ctrl(acc, payload)
        except Exception as ex:
            print("OLEANDER: ctrl send failed", repr(ex), flush=True)

    async def alert(acc: str, text: str):
        """前台用提示条，后台用系统通知。"""
        if notifier.app_active:
            toast(f"{acc} {text}")
        elif oleander_data.settings.notify:
            await notifier.notify_message(acc, text)

    async def accept_request(acc: str):
        me = oleander_data.acc
        await oleander_data.update_friend(add=[acc])
        req_del(me, acc, "in")
        req_del(me, acc, "out")
        refresh_friend_list()
        await send_ctrl_quiet(acc, {"k": "acc"})

    async def on_accept(acc: str):
        try:
            await accept_request(acc)
            toast("已添加好友")
            open_chat(acc)
        except Exception as ex:
            toast(f"操作失败：{err_text(ex)}")

    async def on_reject(acc: str):
        req_del(oleander_data.acc, acc, "in")
        refresh_friend_list()
        await send_ctrl_quiet(acc, {"k": "rej"})

    async def on_cancel(acc: str):
        req_del(oleander_data.acc, acc, "out")
        refresh_friend_list()
        await send_ctrl_quiet(acc, {"k": "cancel"})

    async def handle_ctrl(acc: str, body: str):
        me = oleander_data.acc
        try:
            c = json.loads(body)
        except ValueError:
            return
        k = c.get("k")
        if k == "req":
            if acc in oleander_data.friend:  # 对方可能没同步到，补发一次确认
                await send_ctrl_quiet(acc, {"k": "acc"})
                return
            if req_has(me, acc, "out"):  # 双方同时申请 -> 直接成为好友
                await accept_request(acc)
                await alert(acc, "已成为你的好友")
                return
            req_add(me, acc, "in", str(c.get("nick") or acc))
            refresh_friend_list()
            await alert(acc, "请求加你为好友")
        elif k == "acc":
            if req_has(me, acc, "out"):  # 只认自己发出过申请的人，防伪造
                await oleander_data.update_friend(add=[acc])
                req_del(me, acc, "out")
                refresh_friend_list()
                await alert(acc, "已通过你的好友申请")
        elif k == "rej":
            if req_has(me, acc, "out"):
                req_del(me, acc, "out")
                refresh_friend_list()
                await alert(acc, "拒绝了你的好友申请")
        elif k == "cancel":
            req_del(me, acc, "in")
            refresh_friend_list()
        elif k == "del":
            if acc in oleander_data.friend:
                await oleander_data.update_friend(remove=[acc])
                req_del(me, acc, "in")
                req_del(me, acc, "out")
                if state.friend == acc:
                    state.friend = None
                    refresh()
                else:
                    refresh_friend_list()
                await alert(acc, "已将你从好友中移除")

    # ---------------- 端到端加密 ----------------
    async def setup_identity():
        """登录后对齐本机密钥和云端公钥。云端已有别的公钥时 keys 保持为空，由 show_key_dialog 处理。"""
        me = oleander_data.acc
        spk = oleander_data.server_pk
        row = ident_get(me)
        keys["sk"] = keys["pk"] = None
        key_checked.clear()
        if row and row[1] == spk:
            keys["sk"], keys["pk"] = row
        elif row and not spk:
            await oleander_data.set_key(row[1])
            keys["sk"], keys["pk"] = row
        elif not row and not spk:
            sk, pk = e2ee.gen_keypair()
            await oleander_data.set_key(pk)  # 先传云端，成功了再落本地
            ident_set(me, sk, pk)
            keys["sk"], keys["pk"] = sk, pk

    async def finish_login():
        if keys["sk"]:
            start_recv()
        else:
            show_key_dialog()  # 选定后由对话框里调用 start_recv()

    def show_key_dialog():
        me = oleander_data.acc
        row = ident_get(me)
        field = ft.TextField(label="粘贴密钥", password=True, can_reveal_password=True)
        err = ft.Text("", color=ft.Colors.ERROR, visible=False)

        def fail(msg: str):
            err.value, err.visible = msg, True
            page.update()

        def ready(sk: str, pk: str):
            ident_set(me, sk, pk)
            keys["sk"], keys["pk"] = sk, pk
            oleander_data.server_pk = pk
            key_checked.clear()
            close_dialog()
            start_recv()

        async def do_import(e):
            sk = (field.value or "").strip()
            try:
                pk = e2ee.pk_from_sk(sk)
            except Exception:
                return fail("密钥格式不对")
            if pk != oleander_data.server_pk:
                return fail("这个密钥和云端的公钥不匹配")
            ready(sk, pk)
            toast("密钥已导入")

        async def do_reset(e):
            try:
                sk, pk = e2ee.gen_keypair()
                await oleander_data.set_key(pk, replace=True)
            except Exception as ex:
                return fail(f"重置失败：{err_text(ex)}")
            ready(sk, pk)
            toast("已重置密钥，旧消息将无法解密，好友会收到密钥变更提醒")

        async def do_use_local(e):
            try:
                await oleander_data.set_key(row[1], replace=True)
            except Exception as ex:
                return fail(f"操作失败：{err_text(ex)}")
            ready(row[0], row[1])
            toast("已用本机密钥覆盖云端")

        actions = [
            ft.TextButton("导入密钥", on_click=do_import),
            ft.TextButton("重置密钥", on_click=do_reset),
        ]
        if row:
            actions.insert(1, ft.TextButton("用本机密钥", on_click=do_use_local))
        open_dialog(
            ft.AlertDialog(
                modal=True,
                title=ft.Text("需要加密密钥"),
                content=ft.Column(
                    width=320,
                    tight=True,
                    spacing=8,
                    controls=[
                        ft.Text(
                            "这个账号的加密密钥不在本机。请在原来的设备上「设置 → 导出密钥」，"
                            "把密钥粘贴到这里；或重置密钥（旧消息将无法解密）。"
                        ),
                        field,
                        err,
                    ],
                ),
                actions=actions,
            )
        )

    async def get_peer_key(acc: str) -> str:
        """首次见到对方公钥时钉住它(TOFU)，之后一律用钉住的那把。"""
        me = oleander_data.acc
        pinned = peer_get(me, acc)
        if pinned:
            return pinned
        p = await oleander_data.get_profile(acc)
        if not p.get("pk"):
            raise dm.ChatError("对方还没有启用加密")
        peer_set(me, acc, p["pk"])
        return p["pk"]

    def sn(pk: str) -> str:
        return e2ee.safety_number(keys["pk"], pk) if keys["pk"] else e2ee.fingerprint(pk)

    def confirm_key_change(acc: str, new_pk: str):
        def ok(e):
            peer_set(oleander_data.acc, acc, new_pk)
            key_checked.add(acc)
            key_warned.discard(acc)
            close_dialog()
            toast("已信任新密钥")

        open_dialog(
            ft.AlertDialog(
                title=ft.Text(f"{acc} 的安全密钥变了"),
                content=ft.Column(
                    width=320,
                    tight=True,
                    spacing=8,
                    controls=[
                        ft.Text(
                            "可能是对方重装了应用或重置了密钥，也可能有人在冒充。"
                            "请通过电话或当面核对下面的新安全码，一致再信任。"
                        ),
                        ft.Text(sn(new_pk), selectable=True, weight=ft.FontWeight.W_600),
                    ],
                ),
                actions=[
                    ft.TextButton("先不信任", on_click=close_dialog),
                    ft.TextButton("信任新密钥", on_click=ok),
                ],
            )
        )

    async def ensure_peer_key(acc: str) -> str:
        """发消息前：确认对方公钥没变（每次登录核对一次）。"""
        me = oleander_data.acc
        pinned = peer_get(me, acc)
        if pinned and acc in key_checked:
            return pinned
        p = await oleander_data.get_profile(acc)
        pk = p.get("pk") or ""
        if not pk:
            raise dm.ChatError("对方还没有启用加密，请让对方更新应用并登录一次")
        if pinned and pinned != pk:
            confirm_key_change(acc, pk)
            raise dm.ChatError("对方的安全密钥已变更，确认后请重新发送")
        if not pinned:
            peer_set(me, acc, pk)
        key_checked.add(acc)
        return pk

    async def check_key_change(acc: str):
        """解密失败时：看看是不是对方换了密钥。"""
        if acc in key_warned:
            return
        try:
            p = await oleander_data.get_profile(acc)
        except Exception:
            return
        pinned = peer_get(oleander_data.acc, acc)
        if pinned and p.get("pk") and p["pk"] != pinned:
            key_warned.add(acc)
            confirm_key_change(acc, p["pk"])

    async def open_envelope(acc: str, data: str) -> str:
        if not data.startswith(e2ee.PREFIX):
            return "⚠️ [未加密] " + data  # 正常客户端不会发明文，出现说明对方版本过旧或有人注入
        try:
            if not keys["sk"]:
                raise ValueError("no key")
            their = await get_peer_key(acc)
            return e2ee.decrypt(keys["sk"], keys["pk"], their, data)
        except Exception as ex:
            print("OLEANDER: decrypt failed", repr(ex), flush=True)
            page.run_task(check_key_change, acc)
            return "🔒 无法解密这条消息"

    def safety_rows(acc: str, server_pk: str) -> list[ft.Control]:
        pinned = peer_get(oleander_data.acc, acc)
        pk = pinned or server_pk
        if not pk:
            return [ft.Text("对方还没有启用加密", color=ft.Colors.ON_SURFACE_VARIANT)]
        rows: list[ft.Control] = [
            ft.Text(
                "安全码（和对方核对一致，说明没有被中间人替换）",
                size=12,
                color=ft.Colors.ON_SURFACE_VARIANT,
            ),
            ft.Text(sn(pk), selectable=True, size=13),
        ]
        if pinned and server_pk and pinned != server_pk:
            rows.append(ft.Text("⚠️ 对方的密钥已变更，下次发消息时需要你确认", color=ft.Colors.ERROR))
        return rows

    def export_key_dialog(e=None):
        if not keys["sk"]:
            toast("密钥还没就绪")
            return
        open_dialog(
            ft.AlertDialog(
                title=ft.Text("导出加密密钥"),
                content=ft.Column(
                    width=320,
                    tight=True,
                    spacing=8,
                    controls=[
                        ft.Text(
                            "这串字符就是你的私钥：拿到它的人能读你所有消息。"
                            "只用来在你自己的另一台设备上登录，不要发给任何人。",
                            color=ft.Colors.ERROR,
                        ),
                        ft.Text(keys["sk"], selectable=True, size=13),
                    ],
                ),
                actions=[ft.TextButton("关闭", on_click=close_dialog)],
            )
        )

    def confirm_reset_key(e=None):
        async def ok(e):
            close_dialog()
            try:
                sk, pk = e2ee.gen_keypair()
                await oleander_data.set_key(pk, replace=True)
                ident_set(oleander_data.acc, sk, pk)
                keys["sk"], keys["pk"] = sk, pk
                key_checked.clear()
                toast("密钥已重置")
                refresh()
            except Exception as ex:
                toast(f"重置失败：{err_text(ex)}")

        open_dialog(
            ft.AlertDialog(
                title=ft.Text("重置加密密钥"),
                content=ft.Text(
                    "重置后，之前收到但还没读的加密消息和你其他设备上的旧密钥都会失效，"
                    "好友会看到「安全密钥已变更」的提醒。确定吗？"
                ),
                actions=[
                    ft.TextButton("取消", on_click=close_dialog),
                    ft.TextButton("重置", on_click=ok),
                ],
            )
        )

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
    def add_friend_dialog(e=None, prefill: str = ""):
        field = ft.TextField(label="好友账号", value=prefill, autofocus=True)
        result = ft.Text("", visible=False)
        found = {"acc": None}
        add_btn = ft.TextButton("发送申请", visible=False)

        def reset(e=None):
            found["acc"] = None
            result.visible = False
            add_btn.visible = False
            field.error_text = None
            page.update()

        async def find(e=None):
            acc = (field.value or "").strip().lower()
            found["acc"], result.visible, add_btn.visible = None, False, False
            field.error_text = None
            if not acc:
                field.error_text = "请输入账号"
            elif acc == oleander_data.acc:
                field.error_text = "不能添加自己"
            elif acc in oleander_data.friend:
                field.error_text = "已经是好友了"
            elif req_has(oleander_data.acc, acc, "out"):
                field.error_text = "已发送申请，等待对方通过"
            else:
                try:
                    p = await oleander_data.get_profile(acc)
                    result.value = f"{p['nick']}（{p['acc']}）\n{p['bio'] or '这个人很懒，什么都没写'}"
                    result.visible = True
                    add_btn.visible = True
                    found["acc"] = p["acc"]
                except Exception as ex:
                    field.error_text = err_text(ex)
            page.update()

        async def add(e):
            acc = found["acc"]
            if not acc:
                return
            close_dialog()
            try:
                me = oleander_data.acc
                if req_has(me, acc, "in"):  # 对方已申请过我，直接通过
                    await accept_request(acc)
                    toast("已添加好友")
                    open_chat(acc)
                    return
                nick = oleander_data.profile.get("nickname") or me
                await send_ctrl(acc, {"k": "req", "nick": nick})
                req_add(me, acc, "out", acc)
                refresh_friend_list()
                toast("申请已发送，等待对方通过")
            except Exception as ex:
                toast(f"发送失败：{err_text(ex)}")

        field.on_change = reset
        field.on_submit = find
        add_btn.on_click = add
        open_dialog(
            ft.AlertDialog(
                title=ft.Text("添加好友"),
                content=ft.Column(width=300, tight=True, controls=[field, result]),
                actions=[
                    ft.TextButton("取消", on_click=close_dialog),
                    ft.TextButton("查找", on_click=find),
                    add_btn,
                ],
            )
        )

    async def show_friend_profile(acc: str):
        try:
            p = await oleander_data.get_profile(acc)
        except Exception as ex:
            toast(f"获取资料失败：{err_text(ex)}")
            return

        def remove(e):
            close_dialog()
            confirm_remove(acc)

        open_dialog(
            ft.AlertDialog(
                title=ft.Text(p["nick"]),
                content=ft.Column(
                    width=300,
                    tight=True,
                    spacing=8,
                    controls=[
                        ft.Text(f"账号：{p['acc']}", color=ft.Colors.ON_SURFACE_VARIANT),
                        ft.Text(f"ID：{p['id']}", color=ft.Colors.ON_SURFACE_VARIANT),
                        ft.Divider(height=8),
                        *safety_rows(acc, p.get("pk", "")),
                        ft.Divider(height=8),
                        ft.Text(p["bio"] or "这个人很懒，什么都没写"),
                    ],
                ),
                actions=[
                    ft.TextButton("删除好友", on_click=remove),
                    ft.TextButton("关闭", on_click=close_dialog),
                ],
            )
        )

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
                await send_ctrl_quiet(name, {"k": "del"})  # 对方的好友列表里也移除你
                await oleander_data.update_friend(remove=[name])
                if state.friend == name:
                    state.friend = None
                refresh()
            except Exception as ex:
                toast(f"删除失败：{err_text(ex)}")

        open_dialog(
            ft.AlertDialog(
                title=ft.Text("删除好友"),
                content=ft.Text(f"确定删除好友 {name} 吗？对方的好友列表里也会移除你。本地聊天记录会保留，可在聊天页单独清空。"),
                actions=[
                    ft.TextButton("取消", on_click=close_dialog),
                    ft.TextButton("删除", on_click=ok),
                ],
            )
        )

    def change_password_dialog(e=None):
        field = ft.TextField(
            label="新密码", password=True, can_reveal_password=True, autofocus=True
        )

        async def ok(e):
            new = field.value or ""
            if not new:
                return
            close_dialog()
            try:
                await oleander_data.change_password(new)
                st = oleander_data.settings
                st.password = new
                await oleander_data.set_settings(st)
                toast("密码已修改")
            except Exception as ex:
                toast(f"修改失败：{err_text(ex)}")

        open_dialog(
            ft.AlertDialog(
                title=ft.Text("修改密码"),
                content=field,
                actions=[
                    ft.TextButton("取消", on_click=close_dialog),
                    ft.TextButton("确定", on_click=ok),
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
            me = oleander_data.acc
            top: list[ft.Control] = []
            ins, outs = req_list(me, "in"), req_list(me, "out")
            if ins:
                top.append(section("好友申请"))
                for a, nick in ins:
                    label = f"{nick}（{a}）" if nick and nick != a else a
                    top.append(
                        ft.ListTile(
                            title=ft.Text(label, weight=ft.FontWeight.W_500),
                            subtitle=ft.Text("请求加你为好友"),
                            trailing=ft.Row(
                                tight=True,
                                spacing=0,
                                controls=[
                                    ft.IconButton(
                                        icon=ft.Icons.CHECK,
                                        tooltip="接受",
                                        on_click=lambda e, a=a: page.run_task(on_accept, a),
                                    ),
                                    ft.IconButton(
                                        icon=ft.Icons.CLOSE,
                                        tooltip="拒绝",
                                        on_click=lambda e, a=a: page.run_task(on_reject, a),
                                    ),
                                ],
                            ),
                        )
                    )
            if outs:
                top.append(section("等待对方通过"))
                for a, _n in outs:
                    top.append(
                        ft.ListTile(
                            title=ft.Text(a),
                            subtitle=ft.Text("申请已发送"),
                            trailing=ft.IconButton(
                                icon=ft.Icons.CLOSE,
                                tooltip="撤回申请",
                                on_click=lambda e, a=a: page.run_task(on_cancel, a),
                            ),
                        )
                    )
            if rows:
                if top:
                    top.append(section("好友"))
                return top + [tile(*r) for r in rows]
            return top or [hint_box("还没有好友，点右上角的加号添加")]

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
        # 搜不到的人，可以直接去服务器查账号并添加
        out.append(
            ft.ListTile(
                leading=ft.Icon(ft.Icons.PERSON_SEARCH),
                title=ft.Text(f"查找账号“{q}”"),
                subtitle=ft.Text("搜索并添加为好友"),
                on_click=lambda e, a=q: add_friend_dialog(prefill=a),
            )
        )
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
        controls.append(items)
        return ft.Column(expand=True, spacing=0, controls=controls)

    def chat_view(wide: bool) -> ft.Control:
        friend = state.friend
        assert friend is not None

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
            hint_text="输入消息…",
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
            if len(text.encode("utf-8")) > MAX_MSG_BYTES:
                toast(f"消息太长了（上限约 {MAX_MSG_BYTES} 字节，中文约 {MAX_MSG_BYTES // 3} 字）")
                return
            field.value = ""
            drafts[friend] = ""
            add_message(friend, text, True)
            page.update()
            await field.focus()
            await on_send(friend, text)

        field.on_submit = send

        input_bar = ft.Container(
            padding=pad(12, 8),
            content=ft.Row(
                vertical_alignment=ft.CrossAxisAlignment.END,
                controls=[
                    field,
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
                            ft.Text(friend, size=18, weight=ft.FontWeight.W_600),
                            ft.Row(
                                tight=True,
                                spacing=0,
                                controls=[
                                    ft.IconButton(
                                        icon=ft.Icons.DELETE_OUTLINE,
                                        tooltip="清空聊天记录",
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
        controls += [msg_list, input_bar]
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
                                "设置", icon=ft.Icons.SETTINGS, on_click=open_settings
                            ),
                        ],
                    ),
                ],
            ),
        )

    def login_view() -> ft.Control:
        gs = oleander_data.get_settings
        w = min(360, (page.width or 400) - 48)
        server = ft.TextField(label="服务器地址", value=gs["server"])
        acc = ft.TextField(label="账号", value=gs["account"])
        pw = ft.TextField(
            label="密码", password=True, can_reveal_password=True, value=gs["password"]
        )
        ring = ft.ProgressRing(visible=False, width=20, height=20, stroke_width=2)
        btn = ft.FilledButton("登录")

        async def go(e):
            st = oleander_data.settings
            st.server = (server.value or "").strip()
            st.account = (acc.value or "").strip()
            st.password = pw.value or ""
            await oleander_data.set_settings(st)
            btn.disabled = True
            ring.visible = True
            page.update()
            ok = await do_login()
            btn.disabled = False
            ring.visible = False
            if ok:
                await enter_app()
            else:
                page.update()

        btn.on_click = go
        pw.on_submit = go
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
                    server,
                    acc,
                    pw,
                    ft.Row(controls=[btn, ring], spacing=12),
                ],
            ),
        )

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
                    content=ft.Text("设置", size=18, weight=ft.FontWeight.W_600),
                ),
                ft.Divider(height=1),
            ]

        gs = oleander_data.get_settings
        controls += [
            section("外观"),
            switch_tile("深色模式", "dark"),
            section("通知"),
            switch_tile("消息通知", "notify", "收到新消息时提醒"),
            section("连接"),
            ft.Container(
                padding=pad(16, 4),
                content=ft.TextField(
                    label="服务器地址",
                    value=gs["server"],
                    on_change=lambda e: apply("server", e.control.value),
                ),
            ),
            ft.Container(
                padding=pad(16, 4),
                content=ft.TextField(
                    label="账号",
                    value=gs["account"],
                    on_change=lambda e: apply("account", e.control.value),
                ),
            ),
            ft.Container(
                padding=pad(16, 4),
                content=ft.TextField(
                    label="密码",
                    password=True,
                    value=gs["password"],
                    on_change=lambda e: apply("password", e.control.value),
                ),
            ),
            ft.ListTile(
                title=ft.Text("修改密码"),
                trailing=ft.Icon(ft.Icons.CHEVRON_RIGHT),
                on_click=change_password_dialog,
            ),
            section("安全"),
            ft.ListTile(
                title=ft.Text("我的安全码"),
                subtitle=ft.Text(
                    e2ee.fingerprint(keys["pk"]) if keys["pk"] else "未就绪", selectable=True
                ),
            ),
            ft.ListTile(
                title=ft.Text("导出密钥"),
                subtitle=ft.Text("在另一台设备登录同一账号时需要"),
                trailing=ft.Icon(ft.Icons.CHEVRON_RIGHT),
                on_click=export_key_dialog,
            ),
            ft.ListTile(
                title=ft.Text("重置加密密钥"),
                trailing=ft.Icon(ft.Icons.CHEVRON_RIGHT),
                on_click=confirm_reset_key,
            ),
            section("存储"),
            ft.ListTile(
                title=ft.Text("清除缓存"),
                trailing=ft.Icon(ft.Icons.CHEVRON_RIGHT),
                on_click=clear_cache,
            ),
            section("关于"),
            ft.ListTile(title=ft.Text("版本"), trailing=ft.Text("0.1.0")),
            ft.Container(
                padding=pad(16, 16),
                content=ft.OutlinedButton(
                    "退出登录", icon=ft.Icons.LOGOUT, on_click=logout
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
                    label="聊天",
                ),
                ft.NavigationRailDestination(
                    icon=ft.Icons.PERSON_OUTLINE,
                    selected_icon=ft.Icons.PERSON,
                    label="我的",
                ),
            ],
            on_change=lambda e: set_tab(int(e.control.selected_index)),
        )

        if state.tab == 0:
            left = friend_list(True)
            right = chat_view(True) if state.friend else placeholder("选择一个好友开始聊天")
        else:
            left = profile_view(True)
            right = settings_view(True) if state.show_settings else placeholder("设置")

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
                        label="聊天",
                    ),
                    ft.NavigationBarDestination(
                        icon=ft.Icons.PERSON_OUTLINE,
                        selected_icon=ft.Icons.PERSON,
                        label="我的",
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
                        tooltip="清空聊天记录",
                        on_click=lambda e, a=state.friend: confirm_clear_chat(a),
                    ),
                    ft.IconButton(
                        icon=ft.Icons.INFO_OUTLINE,
                        on_click=lambda e, a=state.friend: page.run_task(show_friend_profile, a),
                    )
                ]
                return chat_view(False)
            page.appbar = bar("聊天")
            page.appbar.actions = [
                ft.IconButton(icon=ft.Icons.PERSON_ADD, on_click=add_friend_dialog)
            ]
            page.navigation_bar = nav()
            return friend_list(False)

        if state.show_settings:
            page.appbar = bar("设置", close_settings)
            return settings_view(False)
        page.appbar = bar("我的")
        page.navigation_bar = nav()
        return profile_view(False)

    root = ft.Container(expand=True)

    def refresh(e=None):
        nonlocal layout_wide
        ui["msg_list"] = None
        ui["left"] = None
        ui["items"] = None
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

    page.add(ft.SafeArea(expand=True, content=root))
    refresh()  # 一打开先显示登录页，登录成功后才会进入主界面

    # 有保存的账号密码就在登录页上自动登录（想每次手动登录，删掉下面三行即可）
    gs = oleander_data.get_settings
    if gs["account"] and gs["password"]:
        await ui["login_go"](None)


ft.run(main)