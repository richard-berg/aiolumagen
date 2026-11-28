"""Flow-control and line-rate plumbing in :mod:`aiolumagen.transport`.

Two features exist only for the firmware flasher: the flush barrier and the
in-place baud change. Both are also the only code in the library that reaches
into ``serialx`` internals, and until now they had been exercised *solely* by
hardware runs — which left every one of their failure paths untested:

* ``SerialProxyStatus`` normalisation, where a value the code failed to
  recognise would read as a hard error and silently disable the barrier for
  the rest of a transfer.
* A ``TIMEOUT`` from the proxy, which is the one status worth having and the
  one serialx's public ``flush()`` discards.
* The self-deadlock guard on ``_call_on_loop``, which decides between the
  async configure path and a threaded setter.

No sockets and no serialx here. The transport is handed duck-typed stand-ins
for the two things the implementation looks for — ``transport.serial`` (the
ESPHome serial object) and ``transport.flush`` — which keeps these tests
deterministic and independent of which extras happen to be installed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from aiolumagen import transport as transport_module
from aiolumagen.exceptions import LumagenConnectionError
from aiolumagen.transport import (
    FLUSH_MODE_BLIND,
    FLUSH_MODE_NONE,
    FLUSH_MODE_STATUS,
    LumagenTransport,
    normalize_flush_status,
)

ESPHOME_URL = "esphome://lumagen-bridge:6053/?port_name=Lumagen"


class _Status:
    """Duck-typed ``SerialProxyStatus``: the implementation only reads ``.name``."""

    def __init__(self, name: str) -> None:
        self.name = name


class _FlushResponse:
    def __init__(self, status: object) -> None:
        self.status = status


class _FakeApi:
    """The ``APIClient`` surface ``flush`` calls directly."""

    def __init__(self, status: object = 0) -> None:
        self.status = status
        self.calls: list[dict[str, object]] = []

    def serial_proxy_flush(self, *, instance: int, timeout: float) -> Awaitable[_FlushResponse]:
        self.calls.append({"instance": instance, "timeout": timeout})
        return self._reply()

    async def _reply(self) -> _FlushResponse:
        await asyncio.sleep(0)
        return _FlushResponse(self.status)


class _FakeSerial:
    """The ESPHome serial object: exactly the private attributes inspected."""

    def __init__(
        self,
        api: object | None = None,
        *,
        instance_id: int = 7,
        configure: Callable[[], Awaitable[None]] | None = None,
        hop: Callable[[Awaitable[Any]], Awaitable[Any]] | None = None,
    ) -> None:
        if api is not None:
            self._api = api
            self._instance_id = instance_id
        if configure is not None:
            self._baudrate = 9600
            self._async_configure_port = configure
        if hop is not None:
            self._call_on_client_loop = hop


class _PlainSerial:
    """A serial object with only the public ``baudrate`` setter (e.g. socket://)."""

    baudrate = 9600


class _FakeConnection:
    """Duck-typed asyncio transport as serialx builds one, with no flush of its own."""

    def __init__(self, serial: object | None = None) -> None:
        if serial is not None:
            self.serial = serial


class _FlushableConnection(_FakeConnection):
    """Adds serialx's public ``flush``, i.e. the "blind" barrier."""

    def __init__(self, serial: object | None = None) -> None:
        super().__init__(serial)
        self.flush_calls = 0

    async def flush(self) -> None:
        self.flush_calls += 1


def _connected(inner: object, *, url: str = ESPHOME_URL) -> LumagenTransport:
    """Attach a stand-in connection the way ``connect()`` would after serialx opens."""
    transport = LumagenTransport(url)
    transport._transport = inner
    transport._connected = True
    return transport


# ---------------------------------------------------------------------------
# Status normalisation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        # An absent field means the flush request itself completed.
        (None, "OK"),
        # The enum, the protobuf spelling, and a plain string all name the same thing.
        (_Status("OK"), "OK"),
        (_Status("SERIAL_PROXY_STATUS_TIMEOUT"), "TIMEOUT"),
        ("  timeout ", "TIMEOUT"),
        ("SERIAL_PROXY_STATUS_NOT_SUPPORTED", "NOT_SUPPORTED"),
        # Raw values, for a caller holding the numeric field rather than the enum.
        (0, "OK"),
        (1, "ASSUMED_SUCCESS"),
        (2, "ERROR"),
        (3, "TIMEOUT"),
        (4, "NOT_SUPPORTED"),
        # An unknown code stays diagnosable instead of becoming a false "error".
        (9, "status 9"),
    ],
)
def test_flush_status_is_normalised_totally(status: object, expected: str) -> None:
    """Every input maps to a name, because a missed one disables the barrier."""
    assert normalize_flush_status(status) == expected


def test_an_unrecognisable_flush_status_becomes_its_repr() -> None:
    sentinel = object()
    assert normalize_flush_status(sentinel) == repr(sentinel)


# ---------------------------------------------------------------------------
# Which barrier is available
# ---------------------------------------------------------------------------


def test_no_barrier_is_reported_without_a_connection() -> None:
    assert LumagenTransport(ESPHOME_URL).resolve_flush_mode() == FLUSH_MODE_NONE


def test_the_esphome_status_api_is_preferred_when_present() -> None:
    """This is the mode that reports TIMEOUT, so it must win over a public flush."""
    connection = _FlushableConnection(_FakeSerial(_FakeApi()))
    assert _connected(connection).resolve_flush_mode() == FLUSH_MODE_STATUS


@pytest.mark.parametrize(
    "serial",
    [
        pytest.param(_FakeSerial(), id="no-api"),
        # An api without serial_proxy_flush is a different aioesphomeapi build.
        pytest.param(_FakeSerial(SimpleNamespace()), id="api-without-flush"),
    ],
)
def test_a_public_flush_is_blind_when_the_status_api_is_unusable(serial: object) -> None:
    connection = _FlushableConnection(serial)
    assert _connected(connection).resolve_flush_mode() == FLUSH_MODE_BLIND


def test_a_connection_with_neither_barrier_falls_back_to_pacing() -> None:
    assert _connected(_FakeConnection()).resolve_flush_mode() == FLUSH_MODE_NONE


# ---------------------------------------------------------------------------
# Flushing
# ---------------------------------------------------------------------------


async def test_flush_returns_the_status_the_public_wrapper_discards() -> None:
    api = _FakeApi(status=_Status("SERIAL_PROXY_STATUS_TIMEOUT"))
    transport = _connected(_FakeConnection(_FakeSerial(api, instance_id=42)))

    assert await transport.flush(timeout=0.5) == "TIMEOUT"
    assert api.calls == [{"instance": 42, "timeout": 0.5}]


async def test_flush_crosses_the_client_loop_when_the_serial_exposes_one() -> None:
    """ESPHomeSerial may own a different loop; awaiting its coroutine directly would fail."""
    hopped: list[object] = []

    async def hop(coro: Awaitable[Any]) -> Any:
        hopped.append(coro)
        return await coro

    api = _FakeApi(status=1)
    transport = _connected(_FakeConnection(_FakeSerial(api, hop=hop)))

    assert await transport.flush(timeout=1.0) == "ASSUMED_SUCCESS"
    assert len(hopped) == 1
    assert api.calls == [{"instance": 7, "timeout": 1.0}]


async def test_a_blind_flush_that_completes_reports_ok() -> None:
    connection = _FlushableConnection()
    transport = _connected(connection)

    assert await transport.flush(timeout=1.0, mode=FLUSH_MODE_BLIND) == "OK"
    assert connection.flush_calls == 1


async def test_a_blind_flush_that_hangs_times_out() -> None:
    class _HangingConnection(_FlushableConnection):
        async def flush(self) -> None:
            self.flush_calls += 1
            await asyncio.sleep(30)

    transport = _connected(_HangingConnection())

    with pytest.raises(TimeoutError):
        await transport.flush(timeout=0.01, mode=FLUSH_MODE_BLIND)


async def test_no_barrier_reports_not_supported_rather_than_raising() -> None:
    """The caller treats "no flush available" as just another status."""
    transport = _connected(_FakeConnection())
    assert await transport.flush(timeout=1.0, mode=FLUSH_MODE_NONE) == "NOT_SUPPORTED"


async def test_flush_without_a_connection_is_a_connection_error() -> None:
    with pytest.raises(LumagenConnectionError, match="not connected"):
        await LumagenTransport(ESPHOME_URL).flush(timeout=1.0)


# ---------------------------------------------------------------------------
# Line rate
# ---------------------------------------------------------------------------


async def test_baudrate_change_prefers_the_async_configure_path() -> None:
    """The sync setter self-deadlocks on the loop's own thread, so async comes first."""
    configured: list[None] = []

    async def configure() -> None:
        configured.append(None)

    serial = _FakeSerial(configure=configure)
    transport = _connected(_FakeConnection(serial))

    assert await transport.set_baudrate(230400) == "async"
    assert configured == [None]
    assert serial._baudrate == 230400
    assert transport.baudrate == 230400


async def test_baudrate_change_falls_back_to_the_sync_setter_off_loop() -> None:
    serial = _PlainSerial()
    transport = _connected(_FakeConnection(serial), url="socket://127.0.0.1:7000")

    assert await transport.set_baudrate(115200) == "threaded sync"
    assert serial.baudrate == 115200
    assert transport.baudrate == 115200


async def test_baudrate_change_needs_a_serial_object_to_reconfigure() -> None:
    transport = _connected(_FakeConnection())
    with pytest.raises(LumagenConnectionError, match="no underlying serial object"):
        await transport.set_baudrate(230400)


async def test_baudrate_change_without_a_connection_is_a_connection_error() -> None:
    with pytest.raises(LumagenConnectionError, match="not connected"):
        await LumagenTransport(ESPHOME_URL).set_baudrate(230400)


async def test_a_failed_baudrate_change_is_reported_and_leaves_the_rate_unchanged() -> None:
    """A half-applied change would send the next command at the wrong rate."""

    async def configure() -> None:
        raise OSError("port vanished")

    serial = _FakeSerial(configure=configure)
    transport = _connected(_FakeConnection(serial))

    with pytest.raises(LumagenConnectionError, match="230400"):
        await transport.set_baudrate(230400)
    assert transport.baudrate == 9600
    assert serial._baudrate == 9600


# ---------------------------------------------------------------------------
# Connect-failure explanation
# ---------------------------------------------------------------------------


def _without_aioesphomeapi(monkeypatch: pytest.MonkeyPatch, *, installed: bool) -> None:
    found = object() if installed else None
    monkeypatch.setattr(
        transport_module,
        "importlib",
        SimpleNamespace(util=SimpleNamespace(find_spec=lambda _name: found)),
    )


def test_a_missing_esphome_extra_is_named_in_the_connect_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """serialx's own "No handler registered for URI scheme" hints at nothing."""
    _without_aioesphomeapi(monkeypatch, installed=False)
    message = LumagenTransport(ESPHOME_URL)._connect_error_message(
        RuntimeError("No handler registered for URI scheme")
    )
    assert "aiolumagen[esphome]" in message
    assert "No handler registered" in message


def test_the_esphome_hint_is_skipped_when_aioesphomeapi_is_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _without_aioesphomeapi(monkeypatch, installed=True)
    message = LumagenTransport(ESPHOME_URL)._connect_error_message(RuntimeError("refused"))
    assert "aiolumagen[esphome]" not in message
    assert "refused" in message


@pytest.mark.parametrize("url", ["socket://127.0.0.1:7000", "/dev/ttyUSB0"])
def test_other_schemes_get_the_plain_connect_error(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    _without_aioesphomeapi(monkeypatch, installed=False)
    message = LumagenTransport(url)._connect_error_message(RuntimeError("refused"))
    assert "refused" in message
    assert "aiolumagen[esphome]" not in message


# ---------------------------------------------------------------------------
# Inbound plumbing
# ---------------------------------------------------------------------------


def test_an_empty_read_is_not_forwarded_to_the_parser() -> None:
    transport = LumagenTransport(ESPHOME_URL)
    received: list[bytes] = []
    transport.set_data_callback(received.append)

    transport._emit(b"")
    transport._emit(b"!S00\r\n")

    assert received == [b"!S00\r\n"]
