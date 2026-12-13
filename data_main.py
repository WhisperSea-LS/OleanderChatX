"""OleanderChatX WebSocket transport and client-side identity/session state."""
import asyncio
import json
import secrets
import sys

import flet as ft
if sys.platform != "emscripten":
    import websockets
import e2ee

_WS_CLOSED = object()


class _BrowserWebSocket:
    """Pyodide/Emscripten 浏览器原生 WebSocket 适配器（绕过不支持 TLS 的 create_connection）。"""
    def __init__(self, js_ws, queue, proxies):
        self._ws = js_ws
        self._queue = queue
        self._proxies = proxies
        self._closed = False

    @classmethod
    async def connect(cls, url: str, open_timeout: float = 10.0):
        import js
        from pyodide.ffi import create_proxy

        loop = asyncio.get_running_loop()
        opened = loop.create_future()
        queue: asyncio.Queue = asyncio.Queue()
        js_ws = js.WebSocket.new(url)

        def on_open(_evt):
            if not opened.done():
                opened.set_result(None)

        def on_message(evt):
            data = evt.data
            if isinstance(data, str):
                queue.put_nowait(data)

        def on_error(_evt):
            if not opened.done():
                opened.set_exception(ConnectionError("WebSocket 连接失败"))
            queue.put_nowait(_WS_CLOSED)

        def on_close(evt):
            if not opened.done():
                code = getattr(evt, "code", "")
                opened.set_exception(ConnectionError(f"WebSocket 连接已关闭 ({code})"))
            queue.put_nowait(_WS_CLOSED)

        p_open = create_proxy(on_open)
        p_msg = create_proxy(on_message)
        p_err = create_proxy(on_error)
        p_close = create_proxy(on_close)
        js_ws.onopen = p_open
        js_ws.onmessage = p_msg
        js_ws.onerror = p_err
        js_ws.onclose = p_close
        adapter = cls(js_ws, queue, [p_open, p_msg, p_err, p_close])
        try:
            await asyncio.wait_for(opened, timeout=open_timeout)
        except Exception:
            await adapter.close()
            raise
        return adapter

    async def send(self, data: str):
        if self._closed or self._ws.readyState != 1:
            raise ConnectionError("WebSocket 未连接")
        self._ws.send(data)

    async def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._ws.onopen = None
            self._ws.onmessage = None
            self._ws.onerror = None
            self._ws.onclose = None
            if self._ws.readyState in (0, 1):
                self._ws.close()
        except Exception:
            pass
        self._queue.put_nowait(_WS_CLOSED)
        for p in self._proxies:
            try:
                p.destroy()
            except Exception:
                pass
        self._proxies.clear()

    async def __aiter__(self):
        while True:
            item = await self._queue.get()
            if item is _WS_CLOSED:
                break
            yield item

DEFAULT_SERVER = "wss://oleander-chat-x.lsocean.us.ci"
FILE_CHUNK = 11000
FILE_WINDOW = 8
FILE_ACK_TIMEOUT = 3.0
FILE_MAX_RETRY = 4


class oleander_settings:
    def __init__(self, dark=False, notify=True, server=DEFAULT_SERVER, account="", lang="zh-CN"):
        self.dark, self.notify, self.server, self.account = dark, notify, server, account
        self.lang = lang


class ChatError(Exception):
    def __init__(self, msg="", code=None, extra=None):
        super().__init__(msg)
        self.code, self.extra = code, extra or {}   # 服务器给的机器可读错误码，例如 register_disabled


class oleander_chat_data:
    def __init__(self, prefs: ft.SharedPreferences, PREFIX: str):
        self.prefs, self.PREFIX = prefs, PREFIX
        self._replies, self.inbox = asyncio.Queue(), asyncio.Queue()
        self.file_acks = {}
        self.conn_epoch = 0
        self._task = None
        self.ws = None
        self.id = self.acc = ""
        self.friend = []
        self.contacts_revision = 0          # optimistic concurrency for encrypted contact sync
        self.profile = {}
        self._peer_cards = {}
        self.identity = None             # private keys exist only in process memory
        self._uid_to_acc, self._acc_to_uid = {}, {}
        self.created = False
        self._pin = ""
        self.session_token = ""
        self.settings = oleander_settings()

    async def load(self):
        async def get(k, default):
            v = await self.prefs.get(self.PREFIX + k)
            return default if v is None else v
        self.settings = oleander_settings(bool(await get("dark", False)), bool(await get("notify", True)),
                                          str(await get("server", DEFAULT_SERVER)), str(await get("account", "")),
                                          str(await get("lang", "zh-CN")))
        # Purge legacy saved password immediately; the PIN must never be persisted.
        try: await self.prefs.remove(self.PREFIX + "password")
        except Exception: pass

    async def set_settings(self, settings):
        self.settings = settings
        for k in ("dark", "notify", "server", "account", "lang"):
            await self.prefs.set(self.PREFIX + k, getattr(settings, k))
        try: await self.prefs.remove(self.PREFIX + "password")
        except Exception: pass

    @property
    def get_settings(self):
        return {"dark": self.settings.dark, "notify": self.settings.notify,
                "server": self.settings.server, "account": self.settings.account,
                "lang": self.settings.lang}

    def _apply_map(self, m):
        for uid, acc in m.items():
            self._uid_to_acc[str(uid)] = str(acc)
            self._acc_to_uid[str(acc)] = str(uid)

    def uid2acc(self, uid): return self._uid_to_acc.get(str(uid), str(uid))
    def acc2uid(self, acc): return self._acc_to_uid.get(str(acc), str(acc))

    def add_contact(self, card):
        acc, uid = str(card["account"]).lower(), str(card["uid"])
        old = self.peer_cards.get(acc)
        if old and str(old.get("uid")) != uid:
            self._uid_to_acc.pop(str(old.get("uid")), None)  # 换了 UID：旧 UID 不再代表这位好友
        self._apply_map({uid: acc})
        self.peer_cards[acc] = card
        if acc not in self.friend: self.friend.append(acc)

    @property
    def peer_cards(self): return self._peer_cards

    def get_contact(self, acc): return self.peer_cards.get(str(acc).lower())

    async def connect(self):
        self._replies, self.inbox, self.file_acks = asyncio.Queue(), asyncio.Queue(), {}
        self.conn_epoch += 1
        if sys.platform == "emscripten":
            self.ws = await _BrowserWebSocket.connect(self.settings.server, open_timeout=10)
        else:
            self.ws = await websockets.connect(self.settings.server, open_timeout=10, max_size=2**20)
        self._task = asyncio.create_task(self._recv_loop(self.ws, self._replies, self.inbox, self.file_acks))

    async def close(self):
        if self._task:
            self._task.cancel(); self._task = None
        if self.ws:
            try: await self.ws.close()
            except Exception: pass
            self.ws = None

    async def _recv_loop(self, ws, replies, inbox, acks):
        try:
            async for raw in ws:
                try: m = json.loads(raw)
                except ValueError: continue
                if m.get("t") == "file" and m.get("k") in ("ack", "nack"):
                    # 只有自己正在发送的 fid 才有队列（发送方在 send_file 里建立）；
                    # 其余 ack/nack 一律丢弃，避免被对端或服务器灌出无限多队列
                    q = acks.get(str(m.get("id") or ""))
                    if q is not None: await q.put(m)
                elif m.get("t") in ("msg", "file", "friend_request", "friend_reply"): await inbox.put(m)
                else: await replies.put(m)
        except Exception: pass
        finally:
            inbox.put_nowait({"t": "closed"}); replies.put_nowait({"t": "err", "msg": "连接已断开"})
            for q in acks.values(): q.put_nowait({"t": "closed"})

    async def _wait(self, types, timeout=10, rid=None):
        async def loop():
            parked=[]
            try:
                while True:
                    m=await self._replies.get()
                    if m.get("t")=="err": raise ChatError(m.get("msg", "服务器错误"), m.get("code"), {"web": m.get("web")})
                    if rid is not None and m.get("rid") != rid: parked.append(m); continue
                    if m.get("t")=="ferr": raise ChatError(m.get("msg") or "文件传输失败")
                    if m.get("t") in types: return m
                    parked.append(m)
            finally:
                for x in parked: self._replies.put_nowait(x)
        return await asyncio.wait_for(loop(), timeout)

    async def _send(self, payload):
        if self.ws is None: raise ChatError("未连接服务器")
        await self.ws.send(json.dumps(payload, ensure_ascii=False))

    @staticmethod
    def web_url(server, path="/register"):
        """由 WebSocket 地址推出同一服务器的网页地址：wss://host/x → https://host/register。"""
        s = str(server or "").strip()
        if s.startswith("wss://"): s = "https://" + s[6:]
        elif s.startswith("ws://"): s = "http://" + s[5:]
        elif not s.startswith(("https://", "http://")): s = "https://" + s
        scheme, _, rest = s.partition("://")
        return f"{scheme}://{rest.split('/', 1)[0]}{path}"

    async def server_config(self):
        """问服务器现在允许怎样注册。用一条临时连接，不登录。拿不到（旧服务器）时返回 None。"""
        try:
            await self.close()
            await self.connect()
            await self._send({"t": "config"})
            r = await self._wait(("config",), 8)
            return {"allow_client_register": bool(r.get("allow_client_register", True)),
                    "allow_web_register": bool(r.get("allow_web_register", False))}
        except Exception:
            return None
        finally:
            await self.close()

    async def _authenticate(self, acc):
        """优先恢复安全存储的短期 session，过期时回退到挑战响应。"""
        ok = None
        if self.session_token:
            try:
                await self._send({"t": "session_resume", "session": self.session_token, "caps": ["ack"]})
                ok = await self._wait(("ok",), 8)
            except ChatError:
                # 兼容旧 Worker 或已撤销的会话：安全回退到密钥挑战登录。
                self.session_token = ""
        if ok is None:
            await self._send({"t":"auth_start", "acc":acc})
            r = await self._wait(("challenge",), 8)
            if self.identity is None:
                self.identity = await asyncio.to_thread(e2ee.unlock_identity, self._pin, r["vault"], r["edpk"])
            sig = e2ee.sign_challenge(self.identity["ed_sk"], r["nonce"], acc)
            await self._send({"t":"auth_finish", "signature":sig, "caps":["ack"]})
            ok = await self._wait(("ok",), 8)
        self.session_token = ok.get("session", self.session_token)
        if self.identity is None and ok.get("vault") and ok.get("edpk"):
            self.identity = await asyncio.to_thread(e2ee.unlock_identity, self._pin, ok["vault"], ok["edpk"])
        self.id = ok["id"]
        self.profile = {"nickname":ok.get("nick") or acc, "uid":self.id, "acc":acc, "bio":ok.get("bio", "")}
        self._apply_map({self.id:acc})

    async def login(self, acc, pin):
        """只登录已有账号。账号不存在就报错，绝不自动注册——注册是单独的操作。"""
        acc = str(acc).strip().lower()
        if not acc: raise ChatError("账号不能为空")
        if not isinstance(pin, str) or not pin:
            raise ChatError("口令不能为空")
        self.acc, self.created, self._pin = acc, False, pin
        try: await self._authenticate(acc)
        finally: self._pin = ""

    async def register(self, acc, pin):
        """注册新账号并登录。密钥在本机生成，PIN 加密私钥后才把密文保险库发给服务器。"""
        acc = str(acc).strip().lower()
        if not acc: raise ChatError("账号不能为空")
        if not isinstance(pin, str) or not pin: raise ChatError("口令不能为空")
        self.acc, self.identity = acc, None
        ident = await asyncio.to_thread(e2ee.create_identity, pin)
        vault = {k: ident[k] for k in ("version", "salt", "nonce", "ciphertext", "kdf")}
        await self._send({"t":"register", "acc":acc, "edpk":ident["_keys"]["ed_pk"], "vault":vault})
        await self._wait(("registered",), 10)
        self.identity = dict(ident["_keys"])
        self.created, self._pin = True, ""
        await self._authenticate(acc)

    async def set_profile(self, nick=None, bio=None):
        p={"t":"prof"}
        if nick is not None:p["nick"]=nick
        if bio is not None:p["bio"]=bio
        await self._send(p); r=await self._wait(("prof",),10)
        self.profile.update({"nickname":r.get("nick") or self.acc,"bio":r.get("bio","")})

    async def sync_contacts(self, encrypted_data=None):
        if encrypted_data is None:
            await self._send({"t": "contacts_get"})
            r = await self._wait(("contacts",), 10)
            self.contacts_revision = int(r.get("revision", 0))
            return r.get("data", "")
        await self._send({"t": "contacts_put", "data": encrypted_data, "revision": self.contacts_revision})
        r = await self._wait(("contacts",), 10)
        self.contacts_revision = int(r.get("revision", self.contacts_revision + 1))
        if r.get("data") != encrypted_data:
            raise ChatError("好友列表在另一台设备上更新了，请重新登录以合并最新数据")
        return r.get("data", encrypted_data)

    async def friend_request(self, to_uid, card, data):
        await self._send({"t": "friend_request", "to": str(to_uid), "card": card, "data": data})
        return await self._wait(("friend_requested",), 10)

    async def friend_reply(self, request_id, accept, card=None, data=None):
        await self._send({"t": "friend_reply", "request_id": str(request_id), "accept": bool(accept),
                          "card": card, "data": data})
        return await self._wait(("friend_replied",), 10)

    async def friend_ack(self, request_id):
        await self._send({"t": "friend_ack", "request_id": str(request_id)})

    async def update_vault(self, vault, signature):
        await self._send({"t": "vault_update", "vault": vault, "signature": signature})
        return await self._wait(("vault_updated",), 10)

    async def delete_account(self):
        await self._send({"t": "account_delete"})
        return await self._wait(("deleted",), 10)

    async def revoke_session(self):
        if not self.session_token or self.ws is None:
            return
        try:
            await self._send({"t": "session_revoke"})
            await self._wait(("session_revoked",), 3)
        finally:
            self.session_token = ""

    async def send_ack(self, ids):
        """告诉服务器这些消息已经处理（存进本地库），可以从离线队列删除。失败只是下次重连会重发，不影响本次。"""
        ids = [str(i) for i in ids if i]
        if ids:
            try: await self._send({"t":"ack","ids":ids[:200]})
            except Exception: pass

    async def send_msg(self, to_id, data):
        await self._send({"t":"msg","to":str(to_id),"data":data})
        try:return (await self._wait(("delivered","queued"),5))["t"]
        except asyncio.TimeoutError:return "delivered"

    async def file_hello(self,to_id,file_id,name,size,n,digest,kind="file"):
        rid=secrets.token_hex(8); await self._send({"t":"file","to":str(to_id),"id":file_id,"k":"hello","name":name,"size":int(size),"n":int(n),"digest":digest,"kind":kind,"rid":rid}); await self._wait(("fok",),10,rid)
    async def send_file_chunk(self,to_id,file_id,seq,data,block_sum):
        await self._send({"t":"file","to":str(to_id),"id":file_id,"k":"chunk","seq":int(seq),"data":data,"sum":block_sum})
    async def send_file_end(self,to_id,file_id,n):
        rid=secrets.token_hex(8); await self._send({"t":"file","to":str(to_id),"id":file_id,"k":"end","seq":int(n),"rid":rid}); await self._wait(("fok",),10,rid)
    async def send_file_cancel(self,to_id,file_id): await self._send({"t":"file","to":str(to_id),"id":file_id,"k":"cancel","seq":-1})
    async def send_file_ack(self,to_id,file_id,seq,ok,why=""):
        await self._send({"t":"file","to":str(to_id),"id":file_id,"k":"ack" if ok else "nack","seq":int(seq),"why":why})
    async def recv_file_ack(self,file_id,timeout):
        q=self.file_acks.get(file_id)
        if q is None:return None
        try:return await asyncio.wait_for(q.get(),timeout)
        except asyncio.TimeoutError:return None
    def drop_file_acks(self,file_id):self.file_acks.pop(file_id,None)
    async def recv(self,timeout=5):
        try:return await asyncio.wait_for(self.inbox.get(),timeout)
        except asyncio.TimeoutError:return None
