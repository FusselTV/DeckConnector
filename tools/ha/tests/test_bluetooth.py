import asyncio
import base64
import json

from aioesphomeapi.core import (
    APIConnectionError,
    BluetoothConnectionDroppedError,
    BluetoothGATTAPIError,
    TimeoutAPIError,
)
import pytest

from custom_components.deckconnector.bluetooth import BluetoothProxy

PEER = 0xDC1ED59639C6


class Board:
    """The board's side of the socket: what the proxy sent, and answers fed back."""

    def __init__(self, hass, entry):
        self.sent: list[dict] = []
        self.new = asyncio.Event()
        self.proxy = BluetoothProxy(hass, entry, "14:c1:9f:02:11:5e", self.receive)

    def receive(self, text: str) -> None:
        self.sent.append(json.loads(text))
        self.new.set()

    async def asked(self, m: str, **fields) -> dict:
        """The last message sent, once it is `m` with these fields."""
        async with asyncio.timeout(2):
            while not (self.sent and self.sent[-1]["m"] == m and fields.items() <= self.sent[-1].items()):
                self.new.clear()
                await self.new.wait()
        return self.sent[-1]

    def answer(self, m: str, **fields):
        self.proxy.handle({"t": "ble", "m": m, **fields})


@pytest.fixture
def board(hass, entry):
    return Board(hass, entry)


async def connected(board, cache=False):
    states = []
    task = asyncio.create_task(
        board.proxy.bluetooth_device_connect(PEER, lambda *s: states.append(s), has_cache=cache, address_type=0)
    )
    ask = await board.asked("BluetoothDeviceRequest")
    assert ask["request_type"] == (4 if cache else 5) and ask["address_type"] == 0
    board.answer("BluetoothDeviceConnectionResponse", address=PEER, connected=True, mtu=247, error=0)
    await task
    return states


async def test_connect_reports_the_state_and_a_drop(board):
    states = await connected(board)
    assert states == [(True, 247, 0)]
    board.answer("BluetoothDeviceConnectionResponse", address=PEER, connected=False, mtu=0, error=0x13)
    assert states[-1] == (False, 0, 0x13)


async def test_a_connect_that_times_out_disconnects(board):
    connect = board.proxy.bluetooth_device_connect(PEER, lambda *s: None, timeout=0.05, address_type=0)
    task = asyncio.create_task(connect)
    await board.asked("BluetoothDeviceRequest", request_type=5)
    await board.asked("BluetoothDeviceRequest", request_type=1)  # once the connect timed out
    board.answer("BluetoothDeviceConnectionResponse", address=PEER, connected=False, mtu=0, error=0)
    with pytest.raises(TimeoutAPIError):
        await task


async def test_services_come_in_parts(board):
    await connected(board)
    task = asyncio.create_task(board.proxy.bluetooth_gatt_get_services(PEER))
    await board.asked("BluetoothGATTGetServicesRequest")
    gap = {"short_uuid": 0x1800, "handle": 1, "characteristics": []}
    custom = {
        "uuid": [11579880552922959201, 11015677541996188595],
        "handle": 20,
        "characteristics": [
            {"uuid": [1, 2], "handle": 22, "properties": 0x1E, "descriptors": [{"short_uuid": 0x2902, "handle": 23}]}
        ],
    }
    board.answer("BluetoothGATTGetServicesResponse", address=PEER, services=[gap])
    board.answer("BluetoothGATTGetServicesResponse", address=PEER, services=[custom])
    board.answer("BluetoothGATTGetServicesDoneResponse", address=PEER)
    services = (await task).services
    assert [s.uuid for s in services] == [
        "00001800-0000-1000-8000-00805f9b34fb",
        "a0b40002-926d-4d61-98df-8c5c62ee53b3",
    ]
    chr = services[1].characteristics[0]
    assert (chr.handle, chr.properties, chr.descriptors[0].uuid) == (22, 0x1E, "00002902-0000-1000-8000-00805f9b34fb")


async def test_read_write_and_their_errors(board):
    await connected(board)
    read = asyncio.create_task(board.proxy.bluetooth_gatt_read(PEER, 22))
    await board.asked("BluetoothGATTReadRequest")
    board.answer("BluetoothGATTReadResponse", address=PEER, handle=21, data=base64.b64encode(b"other").decode())
    board.answer("BluetoothGATTReadResponse", address=PEER, handle=22, data=base64.b64encode(b"\x01\x02").decode())
    assert await read == bytearray(b"\x01\x02")

    write = asyncio.create_task(board.proxy.bluetooth_gatt_write(PEER, 22, b"hi", True))
    ask = await board.asked("BluetoothGATTWriteRequest")
    assert base64.b64decode(ask["data"]) == b"hi" and ask["response"] is True
    board.answer("BluetoothGATTErrorResponse", address=PEER, handle=22, error=3)
    with pytest.raises(BluetoothGATTAPIError, match="3"):
        await write

    sent = len(board.sent)
    await board.proxy.bluetooth_gatt_write(PEER, 22, b"x", False)  # no answer to wait for
    assert len(board.sent) == sent + 1

    read = asyncio.create_task(board.proxy.bluetooth_gatt_read(PEER, 22))
    await board.asked("BluetoothGATTReadRequest")
    board.answer("BluetoothDeviceConnectionResponse", address=PEER, connected=False, mtu=0, error=0x08)
    with pytest.raises(BluetoothConnectionDroppedError):
        await read


async def test_notifications_until_stopped_or_dropped(board):
    await connected(board)
    got = []
    task = asyncio.create_task(board.proxy.bluetooth_gatt_start_notify(PEER, 22, lambda h, d: got.append((h, d))))
    ask = await board.asked("BluetoothGATTNotifyRequest")
    assert ask["enable"] is True
    board.answer("BluetoothGATTNotifyResponse", address=PEER, handle=22)
    stop, _ = await task
    board.answer("BluetoothGATTNotifyDataResponse", address=PEER, handle=22, data=base64.b64encode(b"\x07").decode())
    board.answer("BluetoothGATTNotifyDataResponse", address=PEER, handle=30, data=base64.b64encode(b"\x08").decode())
    assert got == [(22, bytearray(b"\x07"))]
    await stop()
    assert (await board.asked("BluetoothGATTNotifyRequest"))["enable"] is False
    board.answer("BluetoothGATTNotifyDataResponse", address=PEER, handle=22, data=base64.b64encode(b"\x09").decode())
    assert len(got) == 1


async def test_adverts_and_slots_reach_their_subscribers(board):
    adverts, slots = [], []
    board.proxy.subscribe_bluetooth_le_raw_advertisements(adverts.append)
    board.proxy.subscribe_bluetooth_connections_free(lambda *s: slots.append(s))
    assert [m["m"] for m in board.sent] == [
        "SubscribeBluetoothLEAdvertisementsRequest",
        "SubscribeBluetoothConnectionsFreeRequest",
    ]
    board.answer("adv", a=[[PEER, 0, -60, base64.b64encode(b"\x02\x01\x06").decode()]])
    board.answer("BluetoothConnectionsFreeResponse", free=2, limit=3, allocated=[PEER])
    adv = adverts[0].advertisements[0]
    assert (adv.address, adv.address_type, adv.rssi, adv.data) == (PEER, 0, -60, b"\x02\x01\x06")
    assert type(adv.data) is bytes  # habluetooth's compiled parser takes bytes only
    assert slots == [(2, 3, [PEER])]


async def test_a_lost_socket_fails_what_waits(board):
    await connected(board)
    read = asyncio.create_task(board.proxy.bluetooth_gatt_read(PEER, 22))
    await board.asked("BluetoothGATTReadRequest")
    board.proxy.stop(remove=False)
    with pytest.raises(APIConnectionError):
        await read
