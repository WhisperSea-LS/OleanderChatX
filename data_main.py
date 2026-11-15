import asyncio
import json

import flet as ft
import websockets

DEFAULT_SERVER = "wss://oleander-chat-x.lsocean.us.ci"


class oleander_settings:
    def __init__(self, dark: bool, notify: bool, server: str, account: str, password: str):
        self.dark = dark
        self.notify = notify
        self.server = server
        self.account = account
        self.password = password


class ChatError(Exception):
    """服务器返回 {"t":"err"} 或连接断开时抛出"""


class oleander_chat_data:
    # __init__ 不能是 async（Python 不允许），所以拆成：同步 __init__ + 异步 load()
    def __init__(self, prefs: ft.SharedPreferences, PREFIX: str):
        self.prefs = prefs
        self.PREFIX = PREFIX
        self._replies: asyncio.Queue = asyncio.Queue()
        self.inbox: asyncio.Queue = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self.ws = None
        self.id: str = ""
        self.acc: str = ""
        self.friend: list[str] = []
        self.profile: dict = {}
        self.server_pk: str = ""  # 云端保存的我的 E2EE 公钥
        self._uid_to_acc: dict[str, str] = {}
        self._acc_to_uid: dict[str, str] = {}
        self.created = False
        self.settings = oleander_settings(False, True, DEFAULT_SERVER, "", "")

    async def load(self):
        """从 SharedPreferences 读取设置。用 `is None` 判断，避免 `False or True` 的坑。"""

        async def get(key: str, default):
            v = await self.prefs.get(self.PREFIX + key)
            return default if v is None else v

        await self.set_settings(
            oleander_settings(
                bool(await get("dark", False)),
                bool(await get("notify", True)),
                str(await get("server", DEFAULT_SERVER)),
                str(await get("account", "")),
                str(await get("password", "")),
            )
        )

    async def set_settings(self, settings: oleander_settings):
        self.settings = settings
        await self.prefs.set(self.PREFIX + "dark", settings.dark)
        await self.prefs.set(self.PREFIX + "notify", settings.notify)
        await self.prefs.set(self.PREFIX + "server", settings.server)
        await self.prefs.set(self.PREFIX + "account", settings.account)
        await self.prefs.set(self.PREFIX + "password", settings.password)

    @property
    def get_settings(self) -> dict:
        return {
            "dark": self.settings.dark,
            "notify": self.settings.notify,
            "server": self.settings.server,
            "account": self.settings.account,
            "password": self.settings.password,
        }

    def _apply_map(self, m: dict):
        for k, v in m.items():
            self._uid_to_acc[k] = v
            self._acc_to_uid[v] = k

    def uid2acc(self, uid: str) -> str:
        return self._uid_to_acc.get(uid, uid)

    def acc2uid(self, acc: str) -> str:
        return self._acc_to_uid.get(acc, acc)

    # ---------------- 连接 ----------------
    async def connect(self):
        # 每次连接都换新队列，避免上一次连接残留的消息/断线标记
        self._replies = asyncio.Queue()
        self.inbox = asyncio.Queue()
        self.ws = await websockets.connect(self.settings.server, open_timeout=10)
        self._task = asyncio.create_task(
            self._recv_loop(self.ws, self._replies, self.inbox)
        )

    async def close(self):
        if self._task:
            self._task.cancel()
            self._task = None
        if self.ws:
            try:
                await self.ws.close()
            except Exception:
                pass
            self.ws = None

    async def _recv_loop(self, ws, replies: asyncio.Queue, inbox: asyncio.Queue):
        try:
            async for raw in ws:
                try:
                    m = json.loads(raw)
                except ValueError:
                    continue
                if m.get("t") == "msg":
                    await inbox.put(m)
                else:
                    await replies.put(m)
        except Exception:
            pass
        finally:
            # 连接结束（断线/被关闭）：通知上层，并让正在等回复的请求立刻失败
            inbox.put_nowait({"t": "closed"})
            replies.put_nowait({"t": "err", "msg": "连接已断开"})

    async def _wait(self, types, timeout):
        async def loop():
            while True:
                m = await self._replies.get()
                if m["t"] == "err":
                    raise ChatError(m.get("msg"))
                if m["t"] in types:
                    return m

        return await asyncio.wait_for(loop(), timeout)

    async def _send(self, payload):
        if self.ws is None:
            raise ChatError("未连接服务器")
        await self.ws.send(json.dumps(payload))

    # ---------------- 业务接口 ----------------
    async def login(self, acc, pw):
        acc = str(acc).strip().lower()
        await self._send({"t": "login", "acc": acc, "pw": pw})
        r = await self._wait(("ok",), 10)
        self.created = bool(r.get("created"))  # 账号不存在时服务器会自动注册
        self.server_pk = r.get("pk") or ""
        self.id = r["id"]
        self.acc = acc
        self.friend = r.get("list", [])
        self.profile = {
            "nickname": r.get("nick") or acc,
            "uid": self.id,
            "acc": acc,
            "bio": r.get("bio", ""),
        }
        self._uid_to_acc[self.id] = acc
        self._acc_to_uid[acc] = self.id
        if self.friend:
            await self.who(accs=self.friend)

    async def who(self, ids=(), accs=()) -> dict:
        ids = [str(i) for i in ids]
        accs = [str(a).strip().lower() for a in accs]
        payload = {"t": "who"}
        if ids:
            payload["ids"] = list(ids)
        if accs:
            payload["accs"] = list(accs)
        await self._send(payload)
        r = await self._wait(("who",), 10)
        m = r.get("map", {})
        for k, v in m.items():
            if k in ids:  # 按 id 查：{uid: acc}
                self._apply_map({k: v})
            else:  # 按账号查：{acc: uid}
                self._apply_map({v: k})
        return m

    async def get_profile(self, acc) -> dict:
        """查任意账号的资料；账号不存在会抛 ChatError"""
        await self._send({"t": "prof", "acc": str(acc).strip().lower()})
        r = await self._wait(("prof",), 10)
        return {
            "acc": r["acc"],
            "id": r["id"],
            "nick": r.get("nick") or r["acc"],
            "bio": r.get("bio", ""),
            "pk": r.get("pk") or "",
        }

    async def set_profile(self, nick=None, bio=None):
        payload = {"t": "prof"}
        if nick is not None:
            payload["nick"] = nick
        if bio is not None:
            payload["bio"] = bio
        await self._send(payload)
        r = await self._wait(("prof",), 10)
        self.profile["nickname"] = r.get("nick") or self.acc
        self.profile["bio"] = r.get("bio", "")

    async def set_key(self, pk: str, replace: bool = False):
        """把我的 E2EE 公钥存到云端；云端已有不同公钥时必须 replace=True。"""
        payload = {"t": "key", "pk": pk}
        if replace:
            payload["replace"] = True
        await self._send(payload)
        await self._wait(("key",), 10)
        self.server_pk = pk

    async def change_password(self, new_pw):
        await self._send({"t": "pw", "pw": new_pw})
        await self._wait(("pw",), 10)

    async def update_friend(self, add=(), remove=()):
        add = [str(a).strip().lower() for a in add]
        remove = [str(a).strip().lower() for a in remove]
        await self._send({"t": "list", "add": add, "del": remove})
        r = await self._wait(("list",), 10)
        self.friend = r["list"]
        if add:
            await self.who(accs=add)

    async def send_msg(self, to_id, data):
        """返回 "delivered" 或 "queued"（服务器暂存）"""
        await self._send({"t": "msg", "to": to_id, "data": data})
        try:
            r = await self._wait(("delivered", "queued"), 5)
            return r["t"]
        except asyncio.TimeoutError:  # 兼容没有回执的旧服务器
            return "delivered"

    async def recv(self, timeout=5):
        try:
            return await asyncio.wait_for(self.inbox.get(), timeout)
        except asyncio.TimeoutError:
            return None