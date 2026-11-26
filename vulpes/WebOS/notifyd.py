"""Desktop notification server for Vulpes.

Owns org.freedesktop.Notifications on the session bus that run.sh starts, so
notifications from X11 apps (Firefox mail/web notifications, notify-send,
Thunderbird...) are not lost: each one is pushed to the web UI over
Server-Sent Events, and clicks/dismissals in the UI go back to the app as the
standard ActionInvoked / NotificationClosed signals (so clicking a Firefox
notification switches Firefox to the tab that sent it).
"""
import asyncio
import base64
import io
import json
import os
import time
from typing import Callable, Dict, List, Optional

try:
    from dbus_next import BusType, Variant
    from dbus_next.aio import MessageBus
    from dbus_next.constants import NameFlag, RequestNameReply
    from dbus_next.service import ServiceInterface, method, signal
except ImportError:  # pragma: no cover - reported at startup
    MessageBus = None
    ServiceInterface = object

    def method(*a, **k):
        return lambda f: f
    signal = method

DEFAULT_TIMEOUT_MS = 8000
MAX_ICON_BYTES = 256 * 1024

# NotificationClosed reasons (spec)
EXPIRED, DISMISSED, CLOSED_BY_CALL = 1, 2, 3


def _val(v):
    return v.value if isinstance(v, Variant) else v


def _image_data_to_uri(data) -> Optional[str]:
    """image-data hint (iiibiiay) -> PNG data URI."""
    try:
        from PIL import Image
        width, height, rowstride, has_alpha, bps, channels, pixels = data
        mode = 'RGBA' if has_alpha else 'RGB'
        img = Image.frombuffer(mode, (width, height), bytes(pixels), 'raw', mode, rowstride, 1)
        img.thumbnail((96, 96))
        out = io.BytesIO()
        img.save(out, 'PNG')
        return 'data:image/png;base64,' + base64.b64encode(out.getvalue()).decode()
    except Exception as e:
        print(f"notifyd: bad image-data hint: {e}")
        return None


class Hub:
    """Active notifications + the UI clients listening for them."""

    def __init__(self, icon_lookup: Callable[[str], Optional[str]]):
        self.icon_lookup = icon_lookup
        self.iface: Optional['Notifications'] = None
        self.active: Dict[int, dict] = {}
        self.timers: Dict[int, asyncio.TimerHandle] = {}
        self.clients: List[asyncio.Queue] = []
        self.next_id = 1
        self.available = False

    # ---------------------------------------------------------------- UI side
    def subscribe(self) -> asyncio.Queue:
        q = asyncio.Queue(maxsize=100)
        self.clients.append(q)
        for n in self.active.values():  # a newly opened tab sees what is pending
            q.put_nowait(('notify', n))
        return q

    def unsubscribe(self, q):
        if q in self.clients:
            self.clients.remove(q)

    def _push(self, event: str, payload: dict):
        for q in list(self.clients):
            try:
                q.put_nowait((event, payload))
            except asyncio.QueueFull:
                pass

    def invoke(self, nid: int, key: str) -> bool:
        if nid not in self.active:
            return False
        if self.iface:
            self.iface.ActionInvoked(nid, key)
        self.close(nid, DISMISSED)
        return True

    def close(self, nid: int, reason: int) -> bool:
        if self.active.pop(nid, None) is None:
            return False
        t = self.timers.pop(nid, None)
        if t:
            t.cancel()
        if self.iface:
            self.iface.NotificationClosed(nid, reason)
        self._push('close', {'id': nid})
        return True

    # ------------------------------------------------------------- D-Bus side
    def _icon(self, app_icon: str, hints: dict) -> Optional[str]:
        for key in ('image-data', 'image_data', 'icon_data'):
            if key in hints:
                uri = _image_data_to_uri(_val(hints[key]))
                if uri:
                    return uri
        path = _val(hints.get('image-path')) or _val(hints.get('image_path')) or app_icon
        if not path:
            return None
        if path.startswith('file://'):
            path = path[7:]
        if not os.path.isabs(path):
            path = self.icon_lookup(path)
        try:
            if path and os.path.isfile(path) and os.path.getsize(path) <= MAX_ICON_BYTES:
                ext = os.path.splitext(path)[1].lower()
                mime = {'.svg': 'image/svg+xml', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
                        '.ico': 'image/x-icon', '.xpm': None}.get(ext, 'image/png')
                if mime:
                    with open(path, 'rb') as f:
                        return f'data:{mime};base64,' + base64.b64encode(f.read()).decode()
        except OSError:
            pass
        return None

    def notify(self, app_name, replaces_id, app_icon, summary, body, actions, hints, expire_timeout) -> int:
        nid = replaces_id if replaces_id in self.active else self.next_id
        if nid == self.next_id:
            self.next_id += 1
        urgency = _val(hints.get('urgency', 1))
        pairs = [{'key': actions[i], 'label': actions[i + 1]} for i in range(0, len(actions) - 1, 2)]
        n = {
            'id': nid,
            'app': app_name or '',
            'desktopEntry': _val(hints.get('desktop-entry')) or '',
            'summary': summary or '',
            'body': body or '',
            'icon': self._icon(app_icon, hints),
            'actions': pairs,
            'urgency': urgency,
            'time': time.time(),
        }
        self.active[nid] = n
        old = self.timers.pop(nid, None)
        if old:
            old.cancel()
        # 0 = stays until the user acts; critical urgency never expires
        persistent = expire_timeout == 0 or urgency == 2 or _val(hints.get('resident', False))
        if not persistent:
            ms = expire_timeout if expire_timeout > 0 else DEFAULT_TIMEOUT_MS
            n['expiresIn'] = ms
            self.timers[nid] = asyncio.get_event_loop().call_later(ms / 1000, self.close, nid, EXPIRED)
        self._push('notify', n)
        return nid


class Notifications(ServiceInterface):
    def __init__(self, hub: Hub):
        super().__init__('org.freedesktop.Notifications')
        self.hub = hub

    @method()
    def GetCapabilities(self) -> 'as':
        return ['body', 'actions', 'icon-static', 'persistence']

    @method()
    def Notify(self, app_name: 's', replaces_id: 'u', app_icon: 's', summary: 's', body: 's',
               actions: 'as', hints: 'a{sv}', expire_timeout: 'i') -> 'u':
        return self.hub.notify(app_name, replaces_id, app_icon, summary, body, actions, hints, expire_timeout)

    @method()
    def CloseNotification(self, id: 'u'):
        self.hub.close(id, CLOSED_BY_CALL)

    @method()
    def GetServerInformation(self) -> 'ssss':
        return ['Vulpes', 'FenrirSec', '1.0', '1.2']

    @signal()
    def NotificationClosed(self, id, reason) -> 'uu':
        return [id, reason]

    @signal()
    def ActionInvoked(self, id, action_key) -> 'us':
        return [id, action_key]


async def start(hub: Hub):
    """Connect to the session bus and own the notifications name. Never raises:
    without a bus the UI just never receives notifications."""
    if MessageBus is None:
        print("notifyd: dbus-next not installed, desktop notifications disabled")
        return
    if not os.environ.get('DBUS_SESSION_BUS_ADDRESS'):
        print("notifyd: no session bus (DBUS_SESSION_BUS_ADDRESS), desktop notifications disabled")
        return
    try:
        bus = await MessageBus(bus_type=BusType.SESSION).connect()
        iface = Notifications(hub)
        bus.export('/org/freedesktop/Notifications', iface)
        reply = await bus.request_name('org.freedesktop.Notifications',
                                       NameFlag.REPLACE_EXISTING | NameFlag.DO_NOT_QUEUE)
        if reply not in (RequestNameReply.PRIMARY_OWNER, RequestNameReply.ALREADY_OWNER):
            print(f"notifyd: could not own org.freedesktop.Notifications ({reply})")
            return
        hub.iface = iface
        hub.available = True
        hub.bus = bus
        print("✓ Desktop notifications: forwarding org.freedesktop.Notifications to the web UI")
    except Exception as e:
        print(f"notifyd: session bus unavailable ({e}), desktop notifications disabled")


def sse(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload)}\n\n"
