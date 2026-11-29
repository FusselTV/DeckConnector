"""The board's Bluetooth proxy, driven by bleak_esphome as an ESPHome proxy would be.

The board speaks ESPHome's Bluetooth proxy messages as JSON over /api/ws. `BluetoothProxy` offers bleak_esphome the
APIClient calls it makes, so its scanner and client do the work: slots, connections, the GATT cache, notifications.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable, Coroutine
import contextlib
from dataclasses import dataclass
import json
import logging
from typing import TYPE_CHECKING, Any, cast

from aioesphomeapi.api_pb2 import BluetoothGATTGetServicesResponse  # type: ignore[attr-defined]
from aioesphomeapi.client import APIClient
from aioesphomeapi.core import (
    APIConnectionError,
    BluetoothConnectionDroppedError,
    BluetoothGATTAPIError,
    TimeoutAPIError,
)
from aioesphomeapi.model import (
    APIVersion,
    BluetoothGATTError,
    BluetoothGATTServices,
    BluetoothProxyFeature,
    DeviceInfo,
    ESPHomeBluetoothGATTServices,
)
from bleak_esphome import connect_scanner
from google.protobuf.json_format import ParseDict  # type: ignore[import-untyped]
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback

if TYPE_CHECKING:
    from bleak_esphome.backend.client import ESPHomeClientData

    from .coordinator import DeckConnectorConfigEntry

_LOGGER = logging.getLogger(__name__)

FEATURES = (
    BluetoothProxyFeature.PASSIVE_SCAN
    | BluetoothProxyFeature.ACTIVE_CONNECTIONS
    | BluetoothProxyFeature.REMOTE_CACHING
    | BluetoothProxyFeature.RAW_ADVERTISEMENTS
)
TIMEOUT = 30.0  # aioesphomeapi's DEFAULT_BLE_TIMEOUT
DISCONNECT_TIMEOUT = 20.0
DEVICE = "BluetoothDeviceRequest"
CONNECTION = "BluetoothDeviceConnectionResponse"
ERROR = "BluetoothGATTErrorResponse"
CONNECT_WITH_CACHE, CONNECT_WITHOUT_CACHE, DISCONNECT = 4, 5, 1


@dataclass(slots=True)
class Advertisement:
    address: int
    address_type: int
    rssi: int
    data: bytes


@dataclass(slots=True)
class Advertisements:
    """What bleak_esphome reads of a BluetoothLERawAdvertisementsResponse."""

    advertisements: list[Advertisement]


type Match = Callable[[dict[str, Any]], bool]


def gatt_error(address: int, handle: int, answer: dict[str, Any]) -> BluetoothGATTAPIError:
    error = BluetoothGATTError(address=address, handle=handle, error=answer.get("error", 0))  # type: ignore[call-arg]
    return BluetoothGATTAPIError(error)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


class BluetoothProxy:
    """The subset of aioesphomeapi.APIClient that bleak_esphome calls, over the board's web socket."""

    api_version = APIVersion(1, 12)

    def __init__(self, hass: HomeAssistant, entry: DeckConnectorConfigEntry, address: str, send: Callable[[str], None]):
        self.hass = hass
        self.entry = entry
        self.address = address.upper()
        self.log_name = f"{entry.title} [{self.address}]"
        self._send = send
        self._waiters: list[tuple[Match, asyncio.Future[dict[str, Any]]]] = []
        self._states: dict[int, Callable[[bool, int, int], None]] = {}
        self._notify: dict[tuple[int, int], Callable[[int, bytearray], None]] = {}
        self._adverts: Callable[[Advertisements], None] | None = None
        self._slots: Callable[[int, int, list[int]], None] | None = None
        self._data: ESPHomeClientData | None = None
        self._unload: list[CALLBACK_TYPE] = []

    @callback
    def start(self, device_id: str | None) -> None:
        from homeassistant.components.bluetooth import async_register_scanner  # only with the proxy on

        info = DeviceInfo(  # type: ignore[call-arg]
            name=self.entry.title,
            mac_address=self.address,
            bluetooth_mac_address=self.address,
            model="Deck Connector",
            bluetooth_proxy_feature_flags=FEATURES,
        )
        self._data = connect_scanner(cast(APIClient, self), info, True)
        scanner = self._data.scanner
        assert scanner is not None
        self._unload = [
            async_register_scanner(
                self.hass,
                scanner,
                source_domain="deckconnector",
                source_model="Deck Connector",
                source_config_entry_id=self.entry.entry_id,
                source_device_id=device_id,
            ),
            scanner.async_setup(),
        ]

    @callback
    def stop(self, remove: bool) -> None:
        """The socket is gone, or with `remove` the proxy was turned off."""
        if self._data:
            self._data.bluetooth_device.async_set_unavailable()
            for cb in list(self._data.disconnect_callbacks):
                cb()
        for unload in self._unload:
            unload()
        for _, fut in self._waiters:
            if not fut.done():
                fut.set_exception(APIConnectionError(f"{self.log_name}: the connection to the board ended"))
        self._unload, self._data = [], None
        if remove:
            from homeassistant.components.bluetooth import async_remove_scanner

            async_remove_scanner(self.hass, self.address)

    @callback
    def handle(self, msg: dict[str, Any]) -> None:
        m = msg.get("m")
        if m == "adv":
            if self._adverts:
                self._adverts(
                    Advertisements([Advertisement(a[0], a[1], a[2], base64.b64decode(a[3])) for a in msg["a"]])
                )
            return
        if m == "BluetoothConnectionsFreeResponse":
            if self._slots:
                self._slots(msg.get("free", 0), msg.get("limit", 0), msg.get("allocated", []))
            return
        address = msg.get("address", 0)
        if m == CONNECTION and (state := self._states.get(address)):
            if not msg.get("connected"):
                self.bluetooth_gatt_stop_notify_for_address(address)
            state(bool(msg.get("connected")), msg.get("mtu", 0), msg.get("error", 0))
        elif m == "BluetoothGATTNotifyDataResponse" and (on := self._notify.get((address, msg.get("handle", 0)))):
            on(msg["handle"], bytearray(base64.b64decode(msg.get("data", ""))))
        for match, fut in self._waiters:
            if not fut.done() and match(msg):
                fut.set_result(msg)

    def _post(self, m: str, **fields: Any) -> None:
        self._send(json.dumps({"t": "ble", "m": m, **fields}))

    async def _ask(self, match: Match, timeout: float, m: str, **fields: Any) -> dict[str, Any]:
        waiter = (match, asyncio.get_running_loop().create_future())
        self._waiters.append(waiter)
        try:
            self._post(m, **fields)
            async with asyncio.timeout(timeout):
                answer: dict[str, Any] = await waiter[1]
                return answer
        except TimeoutError as err:
            raise TimeoutAPIError(f"{self.log_name}: no answer to {m} in {timeout} s") from err
        finally:
            self._waiters.remove(waiter)

    async def _gatt(
        self, m: str, address: int, handle: int, answer: str, timeout: float, **fields: Any
    ) -> dict[str, Any]:
        def match(r: dict[str, Any]) -> bool:
            if r.get("address") != address:
                return False
            if r["m"] == CONNECTION:
                return not r.get("connected")
            return r["m"] in (answer, ERROR) and r.get("handle", 0) == handle

        r = await self._ask(match, timeout, m, address=address, handle=handle, **fields)
        if r["m"] == ERROR:
            raise gatt_error(address, handle, r)
        if r["m"] == CONNECTION:
            raise BluetoothConnectionDroppedError(f"{self.log_name}: {address:012X} disconnected while waiting")
        return r

    def subscribe_bluetooth_le_raw_advertisements(self, on: Callable[[Advertisements], None]) -> Callable[[], None]:
        self._adverts = on
        self._post("SubscribeBluetoothLEAdvertisementsRequest", flags=1)

        def unsub() -> None:
            self._adverts = None
            self._post("UnsubscribeBluetoothLEAdvertisementsRequest")

        return unsub

    def subscribe_bluetooth_connections_free(self, on: Callable[[int, int, list[int]], None]) -> Callable[[], None]:
        self._slots = on
        self._post("SubscribeBluetoothConnectionsFreeRequest")

        def unsub() -> None:
            self._slots = None

        return unsub

    async def bluetooth_device_connect(
        self,
        address: int,
        on_bluetooth_connection_state: Callable[[bool, int, int], None],
        timeout: float = TIMEOUT,
        disconnect_timeout: float = DISCONNECT_TIMEOUT,
        feature_flags: int = 0,
        has_cache: bool = False,
        address_type: int | None = None,
    ) -> Callable[[], None]:
        if address_type is None:
            raise ValueError(f"{self.log_name}: address_type is required")
        self._states[address] = on_bluetooth_connection_state

        def unsub() -> None:
            if self._states.get(address) is on_bluetooth_connection_state:
                del self._states[address]

        try:
            await self._ask(
                lambda r: r["m"] == CONNECTION and r.get("address") == address,
                timeout,
                DEVICE,
                address=address,
                request_type=CONNECT_WITH_CACHE if has_cache else CONNECT_WITHOUT_CACHE,
                has_address_type=True,
                address_type=address_type,
            )
        except TimeoutAPIError:
            unsub()
            with contextlib.suppress(TimeoutAPIError):
                await self.bluetooth_device_disconnect(address, disconnect_timeout)
            raise
        except BaseException:
            unsub()
            self.bluetooth_device_disconnect_no_wait(address)
            raise
        return unsub

    async def bluetooth_device_disconnect(self, address: int, timeout: float = DISCONNECT_TIMEOUT) -> None:
        await self._ask(
            lambda r: r["m"] == CONNECTION and r.get("address") == address and not r.get("connected"),
            timeout,
            DEVICE,
            address=address,
            request_type=DISCONNECT,
        )

    def bluetooth_device_disconnect_no_wait(self, address: int) -> None:
        self._post(DEVICE, address=address, request_type=DISCONNECT)

    async def bluetooth_gatt_get_services(self, address: int) -> ESPHomeBluetoothGATTServices:
        parts: list[dict[str, Any]] = []

        def match(r: dict[str, Any]) -> bool:
            if r.get("address") != address:
                return False
            if r["m"] == "BluetoothGATTGetServicesResponse":
                parts.append(r)
                return False
            return r["m"] in ("BluetoothGATTGetServicesDoneResponse", ERROR) or (
                r["m"] == CONNECTION and not r.get("connected")
            )

        r = await self._ask(match, TIMEOUT, "BluetoothGATTGetServicesRequest", address=address)
        if r["m"] == ERROR:
            raise gatt_error(address, 0, r)
        if r["m"] == CONNECTION:
            raise BluetoothConnectionDroppedError(f"{self.log_name}: {address:012X} disconnected during discovery")
        services = []
        for part in parts:
            pb = ParseDict({"address": address, "services": part["services"]}, BluetoothGATTGetServicesResponse())
            services.extend(BluetoothGATTServices.from_pb(pb).services)
        return ESPHomeBluetoothGATTServices(address=address, services=services)  # type: ignore[call-arg]

    async def bluetooth_gatt_read(self, address: int, handle: int, timeout: float = TIMEOUT) -> bytearray:
        r = await self._gatt("BluetoothGATTReadRequest", address, handle, "BluetoothGATTReadResponse", timeout)
        return bytearray(base64.b64decode(r.get("data", "")))

    async def bluetooth_gatt_read_descriptor(self, address: int, handle: int, timeout: float = TIMEOUT) -> bytearray:
        r = await self._gatt(
            "BluetoothGATTReadDescriptorRequest", address, handle, "BluetoothGATTReadResponse", timeout
        )
        return bytearray(base64.b64decode(r.get("data", "")))

    async def bluetooth_gatt_write(
        self, address: int, handle: int, data: bytes, response: bool, timeout: float = TIMEOUT
    ) -> None:
        if not response:  # the board answers only a write with response
            self._post("BluetoothGATTWriteRequest", address=address, handle=handle, response=False, data=b64(data))
            return
        await self._gatt(
            "BluetoothGATTWriteRequest",
            address,
            handle,
            "BluetoothGATTWriteResponse",
            timeout,
            response=True,
            data=b64(data),
        )

    async def bluetooth_gatt_write_descriptor(
        self, address: int, handle: int, data: bytes, timeout: float = TIMEOUT, wait_for_response: bool = True
    ) -> None:
        if not wait_for_response:
            self._post("BluetoothGATTWriteDescriptorRequest", address=address, handle=handle, data=b64(data))
            return
        await self._gatt(
            "BluetoothGATTWriteDescriptorRequest",
            address,
            handle,
            "BluetoothGATTWriteResponse",
            timeout,
            data=b64(data),
        )

    async def bluetooth_gatt_start_notify(
        self,
        address: int,
        handle: int,
        on_bluetooth_gatt_notify: Callable[[int, bytearray], None],
        timeout: float = 10.0,
    ) -> tuple[Callable[[], Coroutine[Any, Any, None]], Callable[[], None]]:
        key = (address, handle)
        self._notify[key] = on_bluetooth_gatt_notify
        try:
            await self._gatt(
                "BluetoothGATTNotifyRequest", address, handle, "BluetoothGATTNotifyResponse", timeout, enable=True
            )
        except BaseException:
            self._notify.pop(key, None)
            raise

        async def stop_notify() -> None:
            self.bluetooth_gatt_stop_notify(address, handle)

        def remove_callback() -> None:
            self._notify.pop(key, None)

        return stop_notify, remove_callback

    def bluetooth_gatt_stop_notify(self, address: int, handle: int) -> None:
        self._notify.pop((address, handle), None)
        self._post("BluetoothGATTNotifyRequest", address=address, handle=handle, enable=False)

    def bluetooth_gatt_stop_notify_for_address(self, address: int) -> None:
        for key in [k for k in self._notify if k[0] == address]:
            del self._notify[key]
