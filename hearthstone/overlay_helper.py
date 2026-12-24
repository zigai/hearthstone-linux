from __future__ import annotations

import contextlib
import os
import re
import time
from collections.abc import Callable
from types import TracebackType
from typing import Protocol, Self

from jeepney import HeaderFields, Message, MessageType
from jeepney.bus_messages import DBusNameFlags, message_bus
from jeepney.io.blocking import DBusConnection, open_dbus_connection
from jeepney.wrappers import new_error, new_method_return
from Xlib import X, Xatom
from Xlib.display import Display
from Xlib.error import DisplayError, XError
from Xlib.ext import shape
from Xlib.xobject.drawable import Window

from hearthstone.errors import HearthstoneError
from hearthstone.wine import systemd_display_environment

OVERLAY_DBUS_SERVICE = "io.github.hearthstone_linux.Overlay"
OVERLAY_DBUS_PATH = "/Overlay"
OVERLAY_DBUS_INTERFACE = "io.github.hearthstone_linux.Overlay"

OVERLAY_CLASS_PATTERN = re.compile(r"steam_app|hearthstone|battle\.net|hdt|wine", re.IGNORECASE)
MIN_OVERLAY_WIDTH = 300
MIN_OVERLAY_HEIGHT = 200

REQUEST_NAME_PRIMARY_OWNER = 1
REQUEST_NAME_ALREADY_OWNER = 4

INTROSPECTION_XML = f"""<!DOCTYPE node PUBLIC "-//freedesktop//DTD D-BUS Object Introspection 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/introspect.dtd">
<node name="{OVERLAY_DBUS_PATH}">
  <interface name="{OVERLAY_DBUS_INTERFACE}">
    <method name="SetInputEnabled">
      <arg name="enabled" type="b" direction="in"/>
      <arg name="pid" type="s" direction="in"/>
      <arg name="updated" type="i" direction="out"/>
    </method>
  </interface>
  <interface name="org.freedesktop.DBus.Peer">
    <method name="Ping"/>
  </interface>
  <interface name="org.freedesktop.DBus.Introspectable">
    <method name="Introspect">
      <arg name="xml" type="s" direction="out"/>
    </method>
  </interface>
</node>
"""


class OverlayInput(Protocol):
    def set_input_enabled(self, *, enabled: bool, pid: int | None) -> int: ...

    def has_overlay_windows(self) -> bool: ...


def parse_pid_argument(value: str) -> int | None:
    text = value.strip()
    if not (text.isascii() and text.isdigit()):
        return None

    pid = int(text)
    return pid if pid > 0 else None


def is_matching_overlay(
    *,
    override_redirect: bool,
    map_state: int,
    width: int,
    height: int,
    wm_class: str,
    window_pid: int | None,
    target_pid: int | None,
) -> bool:
    if not override_redirect or map_state != X.IsViewable:
        return False

    if width < MIN_OVERLAY_WIDTH or height < MIN_OVERLAY_HEIGHT:
        return False

    if not OVERLAY_CLASS_PATTERN.search(wm_class):
        return False

    return target_pid is None or window_pid is None or window_pid == target_pid


def _ignore_async_x_error(*_args: object) -> None:
    """Drop errors for shape requests on overlay windows that closed after they were listed."""


class X11OverlayWindows:
    """Owns an X11 connection and toggles the input shape of unmanaged Wine overlay windows."""

    def __init__(self, display: Display) -> None:
        self._display = display
        self._net_wm_pid = display.intern_atom("_NET_WM_PID")

    @classmethod
    def open(cls) -> X11OverlayWindows:
        if not os.environ.get("DISPLAY"):
            for key, value in systemd_display_environment().items():
                os.environ.setdefault(key, value)

        try:
            display = Display()
        except DisplayError as e:
            raise HearthstoneError(f"cannot connect to the X11 display: {e}") from e

        with contextlib.ExitStack() as stack:
            stack.callback(display.close)
            if not display.has_extension("SHAPE"):
                raise HearthstoneError("the X11 display does not support the SHAPE extension")

            display.set_error_handler(_ignore_async_x_error)
            overlays = cls(display)
            stack.pop_all()
            return overlays

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def find_overlay_windows(self, *, pid: int | None = None) -> list[Window]:
        root = self._display.screen().root
        matches: list[Window] = []
        for window in root.query_tree().children:
            try:
                attributes = window.get_attributes()
                geometry = window.get_geometry()
                wm_class = window.get_wm_class() or ()
                pid_property = window.get_full_property(self._net_wm_pid, Xatom.CARDINAL)
            except XError:
                continue

            window_pid = int(pid_property.value[0]) if pid_property and pid_property.value else None
            if is_matching_overlay(
                override_redirect=bool(attributes.override_redirect),
                map_state=attributes.map_state,
                width=geometry.width,
                height=geometry.height,
                wm_class=" ".join(wm_class),
                window_pid=window_pid,
                target_pid=pid,
            ):
                matches.append(window)

        return matches

    def has_overlay_windows(self) -> bool:
        return bool(self.find_overlay_windows())

    def set_input_enabled(self, *, enabled: bool, pid: int | None) -> int:
        windows = self.find_overlay_windows(pid=pid)
        for window in windows:
            if enabled:
                shape.mask(window, shape.SO.Set, shape.SK.Input, 0, 0, X.NONE)
            else:
                shape.rectangles(window, shape.SO.Set, shape.SK.Input, X.Unsorted, 0, 0, [])

        if windows:
            self._display.sync()

        return len(windows)

    def close(self) -> None:
        self._display.close()


class OverlayInputService:
    """Serves the overlay D-Bus interface until it goes idle or loses its bus name."""

    def __init__(
        self,
        connection: DBusConnection,
        overlays: OverlayInput,
        *,
        idle_timeout_s: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._connection = connection
        self._overlays = overlays
        self._idle_timeout_s = idle_timeout_s
        self._clock = clock

    def run(self) -> None:
        poll_s = min(max(self._idle_timeout_s, 0.25), 5.0) if self._idle_timeout_s > 0 else None
        last_activity = self._clock()
        while True:
            try:
                message = self._connection.receive(timeout=poll_s)
            except TimeoutError:
                if self._is_idle(last_activity):
                    return

                continue
            except ConnectionResetError:
                return

            if self._is_name_lost(message):
                return

            reply = self.handle_method_call(message)
            if reply is not None:
                last_activity = self._clock()
                self._connection.send(reply)
            elif self._is_idle(last_activity):
                return

    def handle_method_call(self, message: Message) -> Message | None:
        """Build the reply for a method call; other message types get none."""
        if message.header.message_type != MessageType.method_call:
            return None

        fields = message.header.fields
        interface = fields.get(HeaderFields.interface)
        member = fields.get(HeaderFields.member)
        handlers: dict[tuple[object, object], Callable[[Message], Message]] = {
            (OVERLAY_DBUS_INTERFACE, "SetInputEnabled"): self._set_input_enabled,
            ("org.freedesktop.DBus.Peer", "Ping"): new_method_return,
            ("org.freedesktop.DBus.Introspectable", "Introspect"): lambda call: new_method_return(
                call, "s", (INTROSPECTION_XML,)
            ),
        }
        handler = handlers.get((interface, member))
        if handler is None:
            return new_error(
                message,
                "org.freedesktop.DBus.Error.UnknownMethod",
                "s",
                (f"unknown method {interface}.{member}",),
            )

        return handler(message)

    def _set_input_enabled(self, message: Message) -> Message:
        signature = message.header.fields.get(HeaderFields.signature)
        if signature not in {"b", "bs"}:
            return new_error(
                message,
                "org.freedesktop.DBus.Error.InvalidArgs",
                "s",
                ("SetInputEnabled expects (boolean enabled, optional string pid)",),
            )

        enabled = bool(message.body[0])
        pid = parse_pid_argument(message.body[1]) if signature == "bs" else None
        updated = self._overlays.set_input_enabled(enabled=enabled, pid=pid)
        return new_method_return(message, "i", (updated,))

    def _is_idle(self, last_activity: float) -> bool:
        if self._idle_timeout_s <= 0:
            return False

        if self._clock() - last_activity < self._idle_timeout_s:
            return False

        return not self._overlays.has_overlay_windows()

    def _is_name_lost(self, message: Message) -> bool:
        fields = message.header.fields
        return (
            message.header.message_type == MessageType.signal
            and fields.get(HeaderFields.interface) == "org.freedesktop.DBus"
            and fields.get(HeaderFields.member) == "NameLost"
            and tuple(message.body[:1]) == (OVERLAY_DBUS_SERVICE,)
        )


def _request_bus_name(connection: DBusConnection) -> bool:
    flags = DBusNameFlags.replace_existing | DBusNameFlags.allow_replacement
    reply = connection.send_and_get_reply(
        message_bus.RequestName(OVERLAY_DBUS_SERVICE, flags), timeout=5.0
    )
    if reply.header.message_type == MessageType.error:
        raise HearthstoneError(f"cannot acquire D-Bus name {OVERLAY_DBUS_SERVICE}: {reply.body}")

    return reply.body[0] in {REQUEST_NAME_PRIMARY_OWNER, REQUEST_NAME_ALREADY_OWNER}


def serve_overlay_helper(*, idle_timeout_s: float = 30.0) -> None:
    """Own the overlay D-Bus name and serve SetInputEnabled; idle_timeout_s <= 0 never exits."""
    try:
        connection = open_dbus_connection(bus="SESSION")
    except (OSError, KeyError) as e:
        raise HearthstoneError(f"cannot connect to the session D-Bus: {e}") from e

    with connection:
        if not _request_bus_name(connection):
            return

        with X11OverlayWindows.open() as overlays:
            OverlayInputService(connection, overlays, idle_timeout_s=idle_timeout_s).run()
