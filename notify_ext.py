"""
notify_ext.py —— 后台运行 + 系统通知

Android : 前台服务(常驻通知，保活进程) + 本地通知      依赖 flet-android-notifications
Windows : pystray 托盘 + 关闭窗口隐藏到托盘 + 托盘气泡通知   依赖 pystray、pillow
Linux   : 直接用 D-Bus 实现 StatusNotifierItem 托盘(KDE/Plasma 左键、右键都正常)
          + org.freedesktop.Notifications 通知(点击通知可打开对应聊天)   依赖 dbus-fast
          (不用 pystray：它的 appindicator 后端没实现 Activate，左键无效；xorg 后端在 Plasma 上闪烁)

安全兜底：托盘没能成功创建时，不拦截关闭窗口(点 X 就是退出)，避免窗口藏起来后找不回。
"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
import zlib
from typing import Annotated

import flet as ft

try:  # 只有 Android 构建才需要
    from flet_android_notifications import FletAndroidNotifications
except Exception:  # pragma: no cover
    FletAndroidNotifications = None

try:  # 只有 Linux 桌面需要；dbus-fast >= 4.0.0（有 dbus_fast.annotations）
    from dbus_fast import BusType, Variant
    from dbus_fast.aio import MessageBus
    from dbus_fast.annotations import DBusSignature
    from dbus_fast.service import PropertyAccess, ServiceInterface, dbus_method, dbus_property

    HAS_DBUS = True
    _DBUS_ERR = ""
except Exception as _e:  # pragma: no cover
    HAS_DBUS = False
    _DBUS_ERR = repr(_e)

APP_NAME = "OleanderChatX"


def log(*a):
    print("OLEANDER:", *a, flush=True)  # adb logcat | grep OLEANDER
FG_ID = 1  # Android 前台服务通知 id（不能为 0）


# ====================================================================== Linux: StatusNotifierItem
def _icon_pixmap(size: int = 48) -> list:
    """纯 Python 画一个青色圆形图标，返回 SNI 的 IconPixmap(ARGB32, 网络字节序)。"""
    c = (size - 1) / 2
    r_out, r_in = size / 2 - 1, size / 6
    buf = bytearray()
    for y in range(size):
        for x in range(size):
            d2 = (x - c) ** 2 + (y - c) ** 2
            if d2 <= r_in**2:
                buf += bytes((255, 255, 255, 255))
            elif d2 <= r_out**2:
                buf += bytes((255, 0, 150, 136))
            else:
                buf += bytes((0, 0, 0, 0))
    return [[size, size, bytes(buf)]]


if HAS_DBUS:
    # dbus-fast 的装饰器没有 signature= 参数，D-Bus 签名只能通过参数/返回值的类型注解给出。
    # 这里不用裸字符串注解（如 -> "s"），而是用 Annotated[..., DBusSignature("...")] 显式写出签名。
    T_STR = Annotated[str, DBusSignature("s")]
    T_U32 = Annotated[int, DBusSignature("u")]
    T_I32 = Annotated[int, DBusSignature("i")]
    T_BOOL = Annotated[bool, DBusSignature("b")]
    T_PATH = Annotated[str, DBusSignature("o")]
    T_VARIANT = Annotated[Variant, DBusSignature("v")]
    T_STR_LIST = Annotated[list, DBusSignature("as")]
    T_I32_LIST = Annotated[list, DBusSignature("ai")]
    T_PIXMAP = Annotated[list, DBusSignature("a(iiay)")]
    T_TOOLTIP = Annotated[list, DBusSignature("(sa(iiay)ss)")]
    T_LAYOUT = Annotated[list, DBusSignature("u(ia{sv}av)")]  # 两个返回值：revision + layout
    T_GROUP_PROPS = Annotated[list, DBusSignature("a(ia{sv})")]
    T_EVENTS = Annotated[list, DBusSignature("a(isvu)")]

    class _SNI(ServiceInterface):
        def __init__(self, on_activate):
            super().__init__("org.kde.StatusNotifierItem")
            self._on_activate = on_activate
            self._pixmap = _icon_pixmap()

        @dbus_property(access=PropertyAccess.READ)
        def Category(self) -> T_STR:
            return "ApplicationStatus"

        @dbus_property(access=PropertyAccess.READ)
        def Id(self) -> T_STR:
            return APP_NAME

        @dbus_property(access=PropertyAccess.READ)
        def Title(self) -> T_STR:
            return APP_NAME

        @dbus_property(access=PropertyAccess.READ)
        def Status(self) -> T_STR:
            return "Active"

        @dbus_property(access=PropertyAccess.READ)
        def WindowId(self) -> T_U32:
            return 0

        @dbus_property(access=PropertyAccess.READ)
        def IconName(self) -> T_STR:
            return ""

        @dbus_property(access=PropertyAccess.READ)
        def IconPixmap(self) -> T_PIXMAP:
            return self._pixmap

        @dbus_property(access=PropertyAccess.READ)
        def OverlayIconName(self) -> T_STR:
            return ""

        @dbus_property(access=PropertyAccess.READ)
        def AttentionIconName(self) -> T_STR:
            return ""

        @dbus_property(access=PropertyAccess.READ)
        def ToolTip(self) -> T_TOOLTIP:
            return ["", [], APP_NAME, ""]

        @dbus_property(access=PropertyAccess.READ)
        def ItemIsMenu(self) -> T_BOOL:
            return False  # False => 左键触发 Activate，右键弹菜单

        @dbus_property(access=PropertyAccess.READ)
        def Menu(self) -> T_PATH:
            return "/MenuBar"

        @dbus_method()
        def Activate(self, x: T_I32, y: T_I32):
            self._on_activate()

        @dbus_method()
        def SecondaryActivate(self, x: T_I32, y: T_I32):
            self._on_activate()

        @dbus_method()
        def ContextMenu(self, x: T_I32, y: T_I32):
            pass  # 菜单由 dbusmenu 提供

        @dbus_method()
        def Scroll(self, delta: T_I32, orientation: T_STR):
            pass

    class _Menu(ServiceInterface):
        """com.canonical.dbusmenu：只有两项「打开」「退出」。"""

        def __init__(self, items: dict):
            super().__init__("com.canonical.dbusmenu")
            self._items = items  # {id: (label, callback)}

        def _props(self, i: int) -> dict:
            return {
                "label": Variant("s", self._items[i][0]),
                "enabled": Variant("b", True),
                "visible": Variant("b", True),
            }

        @dbus_property(access=PropertyAccess.READ)
        def Version(self) -> T_U32:
            return 3

        @dbus_property(access=PropertyAccess.READ)
        def TextDirection(self) -> T_STR:
            return "ltr"

        @dbus_property(access=PropertyAccess.READ)
        def Status(self) -> T_STR:
            return "normal"

        @dbus_property(access=PropertyAccess.READ)
        def IconThemePath(self) -> T_STR_LIST:
            return []

        @dbus_method()
        def GetLayout(self, parent_id: T_I32, depth: T_I32, names: T_STR_LIST) -> T_LAYOUT:
            children = [Variant("(ia{sv}av)", [i, self._props(i), []]) for i in self._items]
            root = [0, {"children-display": Variant("s", "submenu")}, children]
            return [1, root]

        @dbus_method()
        def GetGroupProperties(self, ids: T_I32_LIST, names: T_STR_LIST) -> T_GROUP_PROPS:
            return [[i, self._props(i)] for i in (ids or list(self._items)) if i in self._items]

        @dbus_method()
        def GetProperty(self, id: T_I32, name: T_STR) -> T_VARIANT:
            return self._props(id).get(name, Variant("s", ""))

        @dbus_method()
        def Event(self, id: T_I32, event_id: T_STR, data: T_VARIANT, timestamp: T_U32):
            if event_id == "clicked" and id in self._items:
                self._items[id][1]()

        @dbus_method()
        def EventGroup(self, events: T_EVENTS) -> T_I32_LIST:
            for i, ev, _d, _t in events:
                if ev == "clicked" and i in self._items:
                    self._items[i][1]()
            return []

        @dbus_method()
        def AboutToShow(self, id: T_I32) -> T_BOOL:
            return False


class _LinuxTray:
    def __init__(self, on_show, on_quit):
        self._on_show = on_show  # 普通回调（在事件循环线程里被调用）
        self._on_quit = on_quit
        self._bus = None
        self._notif = None
        self._nid: dict[str, int] = {}  # acc -> 通知 id（新消息替换旧通知）
        self._nid_acc: dict[int, str] = {}
        self.on_notification_click = None  # (acc) -> None

    async def start(self) -> bool:
        if not HAS_DBUS:
            print("[tray] dbus-fast 不可用（需要 >=4.0.0，pip install -U dbus-fast）：", _DBUS_ERR)
            return False
        try:
            bus = await MessageBus(bus_type=BusType.SESSION).connect()
            name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
            bus.export("/StatusNotifierItem", _SNI(self._on_show))
            bus.export("/MenuBar", _Menu({1: ("打开", self._on_show), 2: ("退出", self._on_quit)}))
            await bus.request_name(name)

            intro = await bus.introspect("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher")
            watcher = bus.get_proxy_object(
                "org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher", intro
            ).get_interface("org.kde.StatusNotifierWatcher")
            await watcher.call_register_status_notifier_item(name)
            self._bus = bus
        except Exception as e:
            print("[tray] 创建托盘失败（桌面环境可能没有 StatusNotifier 支持）：", repr(e))
            return False

        await self._init_notifications()
        return True

    async def _init_notifications(self):
        try:
            path = "/org/freedesktop/Notifications"
            intro = await self._bus.introspect("org.freedesktop.Notifications", path)
            self._notif = self._bus.get_proxy_object(
                "org.freedesktop.Notifications", path, intro
            ).get_interface("org.freedesktop.Notifications")
            self._notif.on_action_invoked(self._action_invoked)
        except Exception as e:
            print("[tray] 通知服务不可用：", repr(e))
            self._notif = None

    def _action_invoked(self, nid, action_key):
        acc = self._nid_acc.get(nid)
        if acc and self.on_notification_click:
            self.on_notification_click(acc)

    async def notify(self, acc: str, text: str) -> bool:
        if self._notif is None:
            return False
        try:
            nid = await self._notif.call_notify(
                APP_NAME,
                self._nid.get(acc, 0),  # replaces_id
                "",  # 图标
                acc,
                text,
                ["default", "打开"],  # 'default' = 点击通知本体
                {},
                8000,
            )
            self._nid[acc] = nid
            self._nid_acc[nid] = acc
            return True
        except Exception as e:
            print("[tray] 发通知失败：", repr(e))
            return False

    def stop(self):
        if self._bus:
            try:
                self._bus.disconnect()
            except Exception:
                pass
            self._bus = None


# ====================================================================== 图标 (Windows / pystray)
def _make_icon_image():
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4, 4, 60, 60), fill=(0, 150, 136, 255))
    d.ellipse((22, 22, 42, 42), fill=(255, 255, 255, 255))
    return img


class Notifier:
    def __init__(self, page: ft.Page, loop: asyncio.AbstractEventLoop, on_open_chat=None):
        """
        on_open_chat(acc: str): 点击通知时调用，用来打开对应聊天
        """
        self.page = page
        self.loop = loop
        self.on_open_chat = on_open_chat
        self.app_active = True  # 窗口/应用是否在前台

        plat = page.platform
        self.is_android = plat == ft.PagePlatform.ANDROID
        self.is_windows = plat == ft.PagePlatform.WINDOWS
        self.is_linux = plat == ft.PagePlatform.LINUX
        self.is_desktop = self.is_windows or self.is_linux

        self._android = None
        self._tray = None  # pystray.Icon (Windows)
        self._linux: _LinuxTray | None = None
        self._fg_running = False
        self._hb_task = None
        self.tray_ok = False

        if self.is_android and FletAndroidNotifications is not None:
            # 必须只实例化一次，且不要 add 到 page 里
            self._android = FletAndroidNotifications(on_notification_tap=self._on_tap)
            page.on_app_lifecycle_state_change = self._on_lifecycle

        if self.is_desktop:
            page.window.on_event = self._on_window_event
            if self.is_windows:
                self._setup_windows_tray()
            else:
                loop.create_task(self._setup_linux_tray())

    # ------------------------------------------------------------------ 通用
    async def start(self, notify_enabled: bool):
        """登录成功后调用。"""
        log("start() android=%s notify=%s" % (bool(self._android), notify_enabled))
        if self._android and notify_enabled:
            await self._start_android()
            if self._hb_task is None:
                self._hb_task = self.loop.create_task(self._heartbeat())

    async def _heartbeat(self):
        """诊断用：每 15 秒打一行日志。切到后台后这行还在不在，就能判断 Python 有没有被冻结。"""
        n = 0
        while True:
            await asyncio.sleep(15)
            n += 1
            log("heartbeat #%d active=%s fg=%s" % (n, self.app_active, self._fg_running))

    async def stop(self):
        """退出登录时调用。"""
        if self._android and self._fg_running:
            try:
                await self._android.stop_foreground_service()
            except Exception:
                pass
            self._fg_running = False

    async def on_notify_toggle(self, enabled: bool):
        """设置里「消息通知」开关变化。"""
        if self._android:
            if enabled:
                await self._start_android()
            else:
                await self.stop()

    def should_notify(self, notify_enabled: bool, current_chat: str | None, from_acc: str) -> bool:
        """前台且正在看这个人的聊天时不打扰。"""
        if not notify_enabled:
            return False
        return (not self.app_active) or current_chat != from_acc

    async def notify_message(self, from_acc: str, text: str):
        if self._android:
            await self._notify_android(from_acc, text)
        elif self.is_linux:
            if self._linux and await self._linux.notify(from_acc, text):
                return
            self._notify_send(from_acc, text)
        elif self.is_windows:
            self._notify_windows(from_acc, text)

    # ------------------------------------------------------------------ Android
    async def _start_android(self):
        n = self._android
        try:
            ok = await n.request_permissions()  # Android 13+ 的 POST_NOTIFICATIONS
            log("request_permissions ->", ok)
            if not ok:
                return
            if self._fg_running:
                return
            log("starting foreground service ...")
            await n.start_foreground_service(
                notification_id=FG_ID,
                title=APP_NAME,
                body="正在保持连接，以便接收新消息",
                foreground_service_types=["special_use"],
                ongoing=True,
            )
            self._fg_running = True
            log("foreground service started")
        except Exception as e:  # 不要因为通知失败拖垮聊天
            log("start foreground service FAILED:", repr(e))

    async def _notify_android(self, acc: str, text: str):
        n = self._android
        nid = 2 + zlib.crc32(acc.encode()) % 1_000_000  # 每个好友一个固定 id，新消息覆盖旧的
        kwargs = dict(notification_id=nid, title=acc, body=text)
        try:
            await n.show_notification(payload=acc, **kwargs)  # payload 用于点击后打开聊天
        except TypeError:
            try:
                await n.show_notification(**kwargs)
            except Exception as e:
                print("notify failed:", e)
        except Exception as e:
            print("notify failed:", e)

    def _on_tap(self, e):
        try:
            acc = json.loads(e.data).get("payload") or ""
        except Exception:
            acc = ""
        if acc and self.on_open_chat:
            self.on_open_chat(acc)

    def _on_lifecycle(self, e):
        s = str(getattr(e, "state", None) or getattr(e, "data", "")).lower()
        self.app_active = "resume" in s
        log("lifecycle ->", s)

    # ------------------------------------------------------------------ 桌面通用：窗口
    def _enable_tray_mode(self):
        self.tray_ok = True
        self.page.window.prevent_close = True  # 点 X 不退出，改为隐藏
        self.page.update()

    def _on_window_event(self, e):
        t = e.type
        if t == ft.WindowEventType.CLOSE:
            # 托盘不可用时 prevent_close 为 False，不会收到这个事件；保险起见再判断一次
            if self.tray_ok:
                self.page.run_task(self._hide)
            else:
                self.page.run_task(self._quit)
        elif t == ft.WindowEventType.FOCUS:
            self.app_active = True
        elif t in (ft.WindowEventType.BLUR, ft.WindowEventType.HIDE):
            self.app_active = False

    async def _hide(self):
        self.page.window.visible = False
        self.app_active = False
        self.page.update()

    async def _show(self):
        w = self.page.window
        w.visible = True
        w.minimized = False
        self.page.update()
        try:
            await w.to_front()  # Wayland 下可能不允许抢焦点，窗口仍会显示
        except Exception:
            pass
        self.app_active = True

    async def _quit(self):
        if self._tray:
            self._tray.stop()
        if self._linux:
            self._linux.stop()
        self.page.window.prevent_close = False
        self.page.update()
        await self.page.window.destroy()

    # ------------------------------------------------------------------ Linux 托盘
    async def _setup_linux_tray(self):
        tray = _LinuxTray(
            on_show=lambda: self.loop.create_task(self._show()),
            on_quit=lambda: self.loop.create_task(self._quit()),
        )

        def clicked(acc: str):
            self.loop.create_task(self._show())
            if self.on_open_chat:
                self.on_open_chat(acc)

        tray.on_notification_click = clicked
        if await tray.start():
            self._linux = tray
            self._enable_tray_mode()
        else:
            print("[tray] 未启用托盘：关闭窗口将直接退出应用")

    def _notify_send(self, acc: str, text: str):
        if shutil.which("notify-send"):
            subprocess.Popen(["notify-send", "-a", APP_NAME, acc, text])

    # ------------------------------------------------------------------ Windows 托盘
    def _setup_windows_tray(self):
        try:
            import pystray
        except Exception as e:
            print("pystray 不可用，托盘已禁用：", e)
            return

        def call(coro_fn):  # 托盘回调在别的线程里，转回 Flet 的事件循环
            asyncio.run_coroutine_threadsafe(coro_fn(), self.loop)

        menu = pystray.Menu(
            pystray.MenuItem("打开", lambda *_: call(self._show), default=True),  # 左键单击托盘
            pystray.MenuItem("退出", lambda *_: call(self._quit)),
        )
        self._tray = pystray.Icon(APP_NAME, _make_icon_image(), APP_NAME, menu)
        threading.Thread(target=self._tray.run, daemon=True).start()
        self._enable_tray_mode()

    def _notify_windows(self, acc: str, text: str):
        try:
            if self._tray is not None and getattr(self._tray, "HAS_NOTIFICATION", False):
                self._tray.notify(text, acc)
        except Exception as e:
            print("tray notify failed:", e)