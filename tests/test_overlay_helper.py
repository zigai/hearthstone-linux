from __future__ import annotations

import pytest
from jeepney import DBusAddress, HeaderFields, Message, MessageType, new_method_call, new_signal
from Xlib import X

from hearthstone import overlay_helper


class RecordingOverlays:
    def __init__(self, *, updated: int = 1) -> None:
        self.calls: list[tuple[bool, int | None]] = []
        self._updated = updated

    def set_input_enabled(self, *, enabled: bool, pid: int | None) -> int:
        self.calls.append((enabled, pid))
        return self._updated

    def has_overlay_windows(self) -> bool:
        return False


def build_service(overlays: RecordingOverlays) -> overlay_helper.OverlayInputService:
    return overlay_helper.OverlayInputService(
        connection=None,  # type: ignore[arg-type]
        overlays=overlays,
        idle_timeout_s=30.0,
    )


def call(interface: str, member: str, signature: str | None = None, body: tuple = ()) -> Message:
    address = DBusAddress(
        overlay_helper.OVERLAY_DBUS_PATH,
        bus_name=overlay_helper.OVERLAY_DBUS_SERVICE,
        interface=interface,
    )
    return new_method_call(address, member, signature, body)


def test_set_input_enabled_forwards_state_and_pid() -> None:
    overlays = RecordingOverlays(updated=2)
    reply = build_service(overlays).handle_method_call(
        call(overlay_helper.OVERLAY_DBUS_INTERFACE, "SetInputEnabled", "bs", (False, "4242"))
    )
    assert overlays.calls == [(False, 4242)]
    assert reply is not None
    assert reply.header.message_type == MessageType.method_return
    assert reply.body == (2,)


@pytest.mark.parametrize(
    ("signature", "body"),
    [
        pytest.param("s", ("true",), id="string instead of boolean"),
        pytest.param("bd", (True, 1e400), id="double pid"),
    ],
)
def test_set_input_enabled_rejects_wrong_arguments(signature: str, body: tuple) -> None:
    overlays = RecordingOverlays()
    reply = build_service(overlays).handle_method_call(
        call(overlay_helper.OVERLAY_DBUS_INTERFACE, "SetInputEnabled", signature, body)
    )
    assert overlays.calls == []
    assert reply is not None
    assert reply.header.fields[HeaderFields.error_name] == "org.freedesktop.DBus.Error.InvalidArgs"


def test_unknown_method_gets_error_reply() -> None:
    reply = build_service(RecordingOverlays()).handle_method_call(
        call(overlay_helper.OVERLAY_DBUS_INTERFACE, "Explode")
    )
    assert reply is not None
    assert reply.header.fields[HeaderFields.error_name] == (
        "org.freedesktop.DBus.Error.UnknownMethod"
    )


def test_ping_and_introspect_are_answered() -> None:
    service = build_service(RecordingOverlays())
    ping = service.handle_method_call(call("org.freedesktop.DBus.Peer", "Ping"))
    introspect = service.handle_method_call(
        call("org.freedesktop.DBus.Introspectable", "Introspect")
    )
    assert ping is not None
    assert ping.header.message_type == MessageType.method_return
    assert introspect is not None
    assert "SetInputEnabled" in introspect.body[0]


def test_pid_argument_parsing() -> None:
    assert overlay_helper.parse_pid_argument("2590322") == 2590322
    assert overlay_helper.parse_pid_argument(" 42 ") == 42
    assert overlay_helper.parse_pid_argument("") is None
    assert overlay_helper.parse_pid_argument("0") is None
    assert overlay_helper.parse_pid_argument("-5") is None
    assert overlay_helper.parse_pid_argument("inf") is None
    assert overlay_helper.parse_pid_argument("not-a-pid") is None
    assert overlay_helper.parse_pid_argument("²") is None
    assert overlay_helper.parse_pid_argument("٣") is None


def test_overlay_window_matching() -> None:
    base = {
        "override_redirect": True,
        "map_state": X.IsViewable,
        "width": 3838,
        "height": 2042,
        "wm_class": "steam_app_default steam_app_default",
        "window_pid": 2590322,
        "target_pid": 2590322,
    }
    assert overlay_helper.is_matching_overlay(**base) is True
    assert overlay_helper.is_matching_overlay(**{**base, "target_pid": None}) is True
    assert overlay_helper.is_matching_overlay(**{**base, "override_redirect": False}) is False
    assert overlay_helper.is_matching_overlay(**{**base, "map_state": X.IsUnmapped}) is False
    assert overlay_helper.is_matching_overlay(**{**base, "width": 200}) is False
    assert overlay_helper.is_matching_overlay(**{**base, "height": 100}) is False
    assert overlay_helper.is_matching_overlay(**{**base, "wm_class": "xembedsniproxy"}) is False
    assert overlay_helper.is_matching_overlay(**{**base, "wm_class": ""}) is False
    assert overlay_helper.is_matching_overlay(**{**base, "target_pid": 9999}) is False


def test_unrelated_dbus_signals_do_not_starve_idle_timeout() -> None:
    now = 0.0
    unrelated = new_signal(
        DBusAddress("/org/freedesktop/DBus", interface="org.freedesktop.DBus"),
        "NameOwnerChanged",
        "sss",
        ("other.service", "", ":1.99"),
    )
    events: list[Message | Exception] = [
        unrelated,
        unrelated,
        unrelated,
        unrelated,
        ConnectionResetError(),
    ]
    consumed = 0

    class FakeConnection:
        def receive(self, timeout: float | None = None) -> Message:
            nonlocal now, consumed
            del timeout
            item = events[consumed]
            consumed += 1
            now += 10.0
            if isinstance(item, Exception):
                raise item

            return item

        def send(self, message: Message) -> None:
            del message

    service = overlay_helper.OverlayInputService(
        connection=FakeConnection(),  # type: ignore[arg-type]
        overlays=RecordingOverlays(),
        idle_timeout_s=30.0,
        clock=lambda: now,
    )
    service.run()
    assert consumed == 3
