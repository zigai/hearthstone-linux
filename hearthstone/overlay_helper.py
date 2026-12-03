from __future__ import annotations

import ctypes
import os
import re
import signal
import time
from collections.abc import Callable
from types import FrameType
from typing import Any

from hearthstone.errors import SetupError
from hearthstone.wine import desktop_environment

OVERLAY_DBUS_SERVICE = "io.github.hearthstone_linux.Overlay"
OVERLAY_DBUS_PATH = "/Overlay"
OVERLAY_DBUS_INTERFACE = "io.github.hearthstone_linux.Overlay"

RELEVANT_CLASS_RE = re.compile(r"steam_app|hearthstone|battle\.net|hdt|wine", re.IGNORECASE)
MIN_OVERLAY_WIDTH = 300
MIN_OVERLAY_HEIGHT = 200

IS_VIEWABLE = 2
SHAPE_INPUT = 2
SHAPE_SET = 0
UNSORTED = 0
XA_CARDINAL = 6
XA_STRING = 31

DBUS_BUS_SESSION = 0
DBUS_NAME_FLAG_ALLOW_REPLACEMENT = 0x1
DBUS_NAME_FLAG_REPLACE_EXISTING = 0x2
DBUS_REQUEST_NAME_REPLY_PRIMARY_OWNER = 1
DBUS_REQUEST_NAME_REPLY_ALREADY_OWNER = 4
DBUS_TYPE_INVALID = 0
DBUS_TYPE_BOOLEAN = ord("b")
DBUS_TYPE_INT32 = ord("i")
DBUS_TYPE_UINT32 = ord("u")
DBUS_TYPE_DOUBLE = ord("d")
DBUS_TYPE_STRING = ord("s")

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


class XWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("border_width", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("visual", ctypes.c_void_p),
        ("root", ctypes.c_ulong),
        ("c_class", ctypes.c_int),
        ("bit_gravity", ctypes.c_int),
        ("win_gravity", ctypes.c_int),
        ("backing_store", ctypes.c_int),
        ("backing_planes", ctypes.c_ulong),
        ("backing_pixel", ctypes.c_ulong),
        ("save_under", ctypes.c_int),
        ("colormap", ctypes.c_ulong),
        ("map_installed", ctypes.c_int),
        ("map_state", ctypes.c_int),
        ("all_event_masks", ctypes.c_long),
        ("your_event_mask", ctypes.c_long),
        ("do_not_propagate_mask", ctypes.c_long),
        ("override_redirect", ctypes.c_int),
        ("screen", ctypes.c_void_p),
    ]


class XRectangle(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_short),
        ("y", ctypes.c_short),
        ("width", ctypes.c_ushort),
        ("height", ctypes.c_ushort),
    ]


class DBusError(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_char_p),
        ("message", ctypes.c_char_p),
        ("flags", ctypes.c_uint32),
        ("padding1", ctypes.c_void_p),
    ]


XErrorHandler = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)


def parse_pid_argument(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None

    if isinstance(value, (int, float)):
        parsed = int(value)
        return parsed if parsed > 0 else None

    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None

        try:
            parsed = int(text)
        except ValueError:
            return None

        return parsed if parsed > 0 else None

    return None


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
    if not override_redirect or map_state != IS_VIEWABLE:
        return False

    if width < MIN_OVERLAY_WIDTH or height < MIN_OVERLAY_HEIGHT:
        return False

    if not RELEVANT_CLASS_RE.search(wm_class):
        return False

    if target_pid is not None and window_pid is not None and window_pid != target_pid:
        return False

    return True


def _ignore_x_error(_display: Any, _event: Any) -> int:
    return 0


class X11OverlayController:
    def __init__(self) -> None:
        try:
            self._x11 = ctypes.CDLL("libX11.so.6")
            self._xext = ctypes.CDLL("libXext.so.6")
        except OSError as e:
            raise SetupError(f"failed to load X11 libraries: {e}") from e

        self._configure_ctypes()
        # Keep the CFUNCTYPE callback alive for the lifetime of the controller.
        self._error_handler = XErrorHandler(_ignore_x_error)
        self._x11.XSetErrorHandler(self._error_handler)
        self._display: int | None = None
        self._atom_wm_class = 0
        self._atom_net_wm_pid = 0

    def _configure_ctypes(self) -> None:
        self._x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self._x11.XOpenDisplay.restype = ctypes.c_void_p
        self._x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        self._x11.XCloseDisplay.restype = ctypes.c_int
        self._x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        self._x11.XDefaultRootWindow.restype = ctypes.c_ulong
        self._x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        self._x11.XInternAtom.restype = ctypes.c_ulong
        self._x11.XQueryTree.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
            ctypes.POINTER(ctypes.c_uint),
        ]
        self._x11.XQueryTree.restype = ctypes.c_int
        self._x11.XGetWindowAttributes.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(XWindowAttributes),
        ]
        self._x11.XGetWindowAttributes.restype = ctypes.c_int
        self._x11.XGetWindowProperty.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_long,
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        self._x11.XGetWindowProperty.restype = ctypes.c_int
        self._x11.XFree.argtypes = [ctypes.c_void_p]
        self._x11.XFree.restype = ctypes.c_int
        self._x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self._x11.XSync.restype = ctypes.c_int
        self._x11.XSetErrorHandler.argtypes = [XErrorHandler]
        self._x11.XSetErrorHandler.restype = ctypes.c_void_p

        self._xext.XShapeCombineRectangles.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(XRectangle),
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
        ]
        self._xext.XShapeCombineMask.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.c_int,
        ]

    def _ensure_display(self) -> int | None:
        if self._display:
            return self._display

        if not os.environ.get("DISPLAY"):
            for key, value in desktop_environment().items():
                if not os.environ.get(key):
                    os.environ[key] = value

        display = self._x11.XOpenDisplay(None)
        if not display:
            return None

        self._display = int(display)
        self._atom_wm_class = int(self._x11.XInternAtom(self._display, b"WM_CLASS", 0))
        self._atom_net_wm_pid = int(self._x11.XInternAtom(self._display, b"_NET_WM_PID", 0))
        return self._display

    def _read_wm_class(self, display: int, window_id: int) -> str:
        actual_type = ctypes.c_ulong()
        actual_format = ctypes.c_int()
        nitems = ctypes.c_ulong()
        bytes_after = ctypes.c_ulong()
        prop = ctypes.c_void_p()
        status = self._x11.XGetWindowProperty(
            display,
            window_id,
            self._atom_wm_class,
            0,
            256,
            0,
            XA_STRING,
            ctypes.byref(actual_type),
            ctypes.byref(actual_format),
            ctypes.byref(nitems),
            ctypes.byref(bytes_after),
            ctypes.byref(prop),
        )
        if status != 0 or not prop.value:
            return ""

        try:
            if actual_format.value != 8 or nitems.value == 0:
                return ""

            raw = ctypes.string_at(prop.value, nitems.value)
            return raw.replace(b"\0", b" ").decode("utf-8", errors="ignore").strip()
        finally:
            self._x11.XFree(prop)

    def _read_wm_pid(self, display: int, window_id: int) -> int | None:
        actual_type = ctypes.c_ulong()
        actual_format = ctypes.c_int()
        nitems = ctypes.c_ulong()
        bytes_after = ctypes.c_ulong()
        prop = ctypes.c_void_p()
        status = self._x11.XGetWindowProperty(
            display,
            window_id,
            self._atom_net_wm_pid,
            0,
            1,
            0,
            XA_CARDINAL,
            ctypes.byref(actual_type),
            ctypes.byref(actual_format),
            ctypes.byref(nitems),
            ctypes.byref(bytes_after),
            ctypes.byref(prop),
        )
        if status != 0 or not prop.value:
            return None

        try:
            if actual_format.value != 32 or nitems.value == 0:
                return None

            return int(ctypes.c_ulong.from_address(prop.value).value)
        finally:
            self._x11.XFree(prop)

    def find_overlay_windows(self, *, pid: int | None = None) -> list[int]:
        display = self._ensure_display()
        if not display:
            return []

        root = int(self._x11.XDefaultRootWindow(display))
        ret_root = ctypes.c_ulong()
        ret_parent = ctypes.c_ulong()
        children = ctypes.POINTER(ctypes.c_ulong)()
        count = ctypes.c_uint()
        ok = self._x11.XQueryTree(
            display,
            root,
            ctypes.byref(ret_root),
            ctypes.byref(ret_parent),
            ctypes.byref(children),
            ctypes.byref(count),
        )
        if not ok or not children:
            return []

        matches: list[int] = []
        try:
            for index in range(count.value):
                window_id = int(children[index])
                attrs = XWindowAttributes()
                if not self._x11.XGetWindowAttributes(display, window_id, ctypes.byref(attrs)):
                    continue

                if (
                    not attrs.override_redirect
                    or attrs.map_state != IS_VIEWABLE
                    or attrs.width < MIN_OVERLAY_WIDTH
                    or attrs.height < MIN_OVERLAY_HEIGHT
                ):
                    continue

                wm_class = self._read_wm_class(display, window_id)
                window_pid = self._read_wm_pid(display, window_id)
                if is_matching_overlay(
                    override_redirect=bool(attrs.override_redirect),
                    map_state=attrs.map_state,
                    width=attrs.width,
                    height=attrs.height,
                    wm_class=wm_class,
                    window_pid=window_pid,
                    target_pid=pid,
                ):
                    matches.append(window_id)
        finally:
            self._x11.XFree(children)

        return matches

    def has_overlay_windows(self) -> bool:
        return bool(self.find_overlay_windows())

    def set_input_enabled(self, enabled: bool, *, pid: int | None = None) -> int:
        display = self._ensure_display()
        if not display:
            return 0

        windows = self.find_overlay_windows(pid=pid)
        for window_id in windows:
            if enabled:
                self._xext.XShapeCombineMask(display, window_id, SHAPE_INPUT, 0, 0, 0, SHAPE_SET)
            else:
                self._xext.XShapeCombineRectangles(
                    display, window_id, SHAPE_INPUT, 0, 0, None, 0, SHAPE_SET, UNSORTED
                )

        if windows:
            self._x11.XSync(display, 0)

        return len(windows)

    def close(self) -> None:
        if self._display:
            self._x11.XCloseDisplay(self._display)
            self._display = None


def _load_dbus_library() -> ctypes.CDLL:
    try:
        lib = ctypes.CDLL("libdbus-1.so.3")
    except OSError as e:
        raise SetupError(f"failed to load libdbus-1.so.3: {e}") from e

    lib.dbus_error_init.argtypes = [ctypes.POINTER(DBusError)]
    lib.dbus_error_free.argtypes = [ctypes.POINTER(DBusError)]
    lib.dbus_error_is_set.argtypes = [ctypes.POINTER(DBusError)]
    lib.dbus_error_is_set.restype = ctypes.c_uint32
    lib.dbus_bus_get.argtypes = [ctypes.c_int, ctypes.POINTER(DBusError)]
    lib.dbus_bus_get.restype = ctypes.c_void_p
    lib.dbus_bus_request_name.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_uint32,
        ctypes.POINTER(DBusError),
    ]
    lib.dbus_bus_request_name.restype = ctypes.c_int
    lib.dbus_connection_read_write.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.dbus_connection_read_write.restype = ctypes.c_uint32
    lib.dbus_connection_pop_message.argtypes = [ctypes.c_void_p]
    lib.dbus_connection_pop_message.restype = ctypes.c_void_p
    lib.dbus_connection_send.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    lib.dbus_connection_send.restype = ctypes.c_uint32
    lib.dbus_connection_flush.argtypes = [ctypes.c_void_p]
    lib.dbus_message_is_method_call.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
    lib.dbus_message_is_method_call.restype = ctypes.c_uint32
    lib.dbus_message_is_signal.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
    lib.dbus_message_is_signal.restype = ctypes.c_uint32
    lib.dbus_message_get_path.argtypes = [ctypes.c_void_p]
    lib.dbus_message_get_path.restype = ctypes.c_char_p
    lib.dbus_message_new_method_return.argtypes = [ctypes.c_void_p]
    lib.dbus_message_new_method_return.restype = ctypes.c_void_p
    lib.dbus_message_new_error.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
    lib.dbus_message_new_error.restype = ctypes.c_void_p
    lib.dbus_message_iter_init.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    lib.dbus_message_iter_init.restype = ctypes.c_uint32
    lib.dbus_message_iter_get_arg_type.argtypes = [ctypes.c_void_p]
    lib.dbus_message_iter_get_arg_type.restype = ctypes.c_int
    lib.dbus_message_iter_get_basic.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    lib.dbus_message_iter_next.argtypes = [ctypes.c_void_p]
    lib.dbus_message_iter_next.restype = ctypes.c_uint32
    lib.dbus_message_iter_init_append.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    lib.dbus_message_iter_append_basic.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
    ]
    lib.dbus_message_iter_append_basic.restype = ctypes.c_uint32
    lib.dbus_message_unref.argtypes = [ctypes.c_void_p]
    return lib


def _read_dbus_args(lib: ctypes.CDLL, message: int) -> list[object]:
    iterator = ctypes.create_string_buffer(128)
    if not lib.dbus_message_iter_init(message, iterator):
        return []

    values: list[object] = []
    while True:
        arg_type = int(lib.dbus_message_iter_get_arg_type(iterator))
        if arg_type == DBUS_TYPE_INVALID:
            break

        if arg_type == DBUS_TYPE_BOOLEAN:
            raw_bool = ctypes.c_uint32()
            lib.dbus_message_iter_get_basic(iterator, ctypes.byref(raw_bool))
            values.append(bool(raw_bool.value))
        elif arg_type == DBUS_TYPE_INT32:
            raw_int = ctypes.c_int32()
            lib.dbus_message_iter_get_basic(iterator, ctypes.byref(raw_int))
            values.append(int(raw_int.value))
        elif arg_type == DBUS_TYPE_UINT32:
            raw_uint = ctypes.c_uint32()
            lib.dbus_message_iter_get_basic(iterator, ctypes.byref(raw_uint))
            values.append(int(raw_uint.value))
        elif arg_type == DBUS_TYPE_DOUBLE:
            raw_double = ctypes.c_double()
            lib.dbus_message_iter_get_basic(iterator, ctypes.byref(raw_double))
            values.append(float(raw_double.value))
        elif arg_type == DBUS_TYPE_STRING:
            raw_str = ctypes.c_char_p()
            lib.dbus_message_iter_get_basic(iterator, ctypes.byref(raw_str))
            values.append((raw_str.value or b"").decode("utf-8", errors="replace"))
        else:
            values.append(None)

        if not lib.dbus_message_iter_next(iterator):
            break

    return values


def _send_reply(
    lib: ctypes.CDLL,
    conn: int,
    message: int,
    *,
    append: Callable[[ctypes.Array[ctypes.c_char]], None] | None = None,
) -> None:
    reply = lib.dbus_message_new_method_return(message)
    if not reply:
        return

    try:
        if append is not None:
            iterator = ctypes.create_string_buffer(128)
            lib.dbus_message_iter_init_append(reply, iterator)
            append(iterator)

        lib.dbus_connection_send(conn, reply, None)
        lib.dbus_connection_flush(conn)
    finally:
        lib.dbus_message_unref(reply)


def _send_error(lib: ctypes.CDLL, conn: int, message: int, name: bytes, text: bytes) -> None:
    reply = lib.dbus_message_new_error(message, name, text)
    if not reply:
        return

    try:
        lib.dbus_connection_send(conn, reply, None)
        lib.dbus_connection_flush(conn)
    finally:
        lib.dbus_message_unref(reply)


def serve_overlay_helper(*, idle_timeout: float = 30.0) -> int:
    lib = _load_dbus_library()
    err = DBusError()
    lib.dbus_error_init(ctypes.byref(err))
    conn = lib.dbus_bus_get(DBUS_BUS_SESSION, ctypes.byref(err))
    if not conn or lib.dbus_error_is_set(ctypes.byref(err)):
        detail = (err.message or b"unknown D-Bus error").decode("utf-8", errors="replace")
        lib.dbus_error_free(ctypes.byref(err))
        raise SetupError(f"cannot connect to session D-Bus: {detail}")

    service_bytes = OVERLAY_DBUS_SERVICE.encode("utf-8")
    iface_bytes = OVERLAY_DBUS_INTERFACE.encode("utf-8")
    result = int(
        lib.dbus_bus_request_name(
            conn,
            service_bytes,
            DBUS_NAME_FLAG_REPLACE_EXISTING | DBUS_NAME_FLAG_ALLOW_REPLACEMENT,
            ctypes.byref(err),
        )
    )
    if lib.dbus_error_is_set(ctypes.byref(err)):
        detail = (err.message or b"unknown D-Bus error").decode("utf-8", errors="replace")
        lib.dbus_error_free(ctypes.byref(err))
        raise SetupError(f"cannot acquire D-Bus name {OVERLAY_DBUS_SERVICE}: {detail}")

    if result not in {
        DBUS_REQUEST_NAME_REPLY_PRIMARY_OWNER,
        DBUS_REQUEST_NAME_REPLY_ALREADY_OWNER,
    }:
        return 0

    running = True

    def _stop(_signum: int, _frame: FrameType | None) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    controller = X11OverlayController()
    last_activity = time.monotonic()
    poll_ms = max(250, min(5000, int(idle_timeout * 1000))) if idle_timeout > 0 else 5000

    try:
        while running:
            if not lib.dbus_connection_read_write(conn, poll_ms):
                break

            handled_any = False
            while True:
                msg = lib.dbus_connection_pop_message(conn)
                if not msg:
                    break

                handled_any = True
                last_activity = time.monotonic()
                try:
                    if lib.dbus_message_is_signal(msg, b"org.freedesktop.DBus", b"NameLost"):
                        args = _read_dbus_args(lib, msg)
                        if args and args[0] == OVERLAY_DBUS_SERVICE:
                            running = False
                            break

                    elif lib.dbus_message_is_method_call(
                        msg, iface_bytes, b"SetInputEnabled"
                    ):
                        args = _read_dbus_args(lib, msg)
                        if not args or not isinstance(args[0], bool):
                            _send_error(
                                lib,
                                conn,
                                msg,
                                b"org.freedesktop.DBus.Error.InvalidArgs",
                                b"SetInputEnabled expects (boolean enabled, optional string pid)",
                            )
                            continue

                        enabled = args[0]
                        pid = parse_pid_argument(args[1]) if len(args) > 1 else None
                        updated = controller.set_input_enabled(enabled, pid=pid)
                        _send_reply(
                            lib,
                            conn,
                            msg,
                            append=lambda it, count=updated: lib.dbus_message_iter_append_basic(
                                it, DBUS_TYPE_INT32, ctypes.byref(ctypes.c_int32(count))
                            ),
                        )

                    elif lib.dbus_message_is_method_call(
                        msg, b"org.freedesktop.DBus.Peer", b"Ping"
                    ):
                        _send_reply(lib, conn, msg)

                    elif lib.dbus_message_is_method_call(
                        msg, b"org.freedesktop.DBus.Introspectable", b"Introspect"
                    ):
                        xml_bytes = INTROSPECTION_XML.encode("utf-8")
                        _send_reply(
                            lib,
                            conn,
                            msg,
                            append=lambda it, payload=xml_bytes: lib.dbus_message_iter_append_basic(
                                it, DBUS_TYPE_STRING, ctypes.byref(ctypes.c_char_p(payload))
                            ),
                        )
                finally:
                    lib.dbus_message_unref(msg)

            if (
                not handled_any
                and idle_timeout > 0
                and (time.monotonic() - last_activity) >= idle_timeout
                and not controller.has_overlay_windows()
            ):
                break
    finally:
        controller.close()

    return 0
