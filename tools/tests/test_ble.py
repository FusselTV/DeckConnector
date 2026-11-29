"""The Bluetooth proxy against the peer board (tools/ble-peer): adverts, GATT, slots per listener, cleanup, load.

Needs ble_peer in the bench file and a C6 firmware with Bluetooth. Run with -m ble.
"""

import asyncio
import base64
import contextlib
import json
import threading
import time

import pytest
import serial
from conftest import HOST, PASSWORD, put_config, status, wait_for_bridge
from websockets.asyncio.client import connect

from dbtools.site import BLE_PEER

pytestmark = pytest.mark.ble

PEER = 0xDC1ED59639C6  # the peer's C6
NOWHERE = 0xC0FFEE000001  # random static addresses nobody answers to
SB_TX = [0xCBA20002224D11E6, 0x9FB80002A5D5C51B]
SB_RX = [0xCBA20003224D11E6, 0x9FB80002A5D5C51B]
ECHO = [0xA0B40002926D4D61, 0x98DF8C5C62EE53B3]
BIG = [0xA0B40003926D4D61, 0x98DF8C5C62EE53B3]
FLOOD = [0xA0B40004926D4D61, 0x98DF8C5C62EE53B3]
CCCD = 0x2902


class Peer:
    """The peer's console: its PEER lines, and commands. It starts afresh, without links from before."""

    def __init__(self, url: str):
        self.port = serial.serial_for_url(url, 115200, timeout=0.2)
        self.lines: list[str] = []
        self.running = True
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.port.dtr = False
        self.port.rts = True  # EN low through the board's auto-reset circuit
        time.sleep(0.2)
        self.port.rts = False
        self.wait("ready", 20)

    def _read(self) -> None:
        buf = b""
        while self.running:
            buf += self.port.read(4096)
            *lines, buf = buf.split(b"\n")
            for line in lines:
                text = line.decode(errors="replace")
                if "PEER " in text:
                    self.lines.append(text[text.index("PEER ") + 5 :].strip())

    def send(self, command: str) -> None:
        self.port.write(command.encode() + b"\n")

    def wait(self, prefix: str, secs: float = 10) -> str:
        end = time.time() + secs
        while time.time() < end:
            for i, line in enumerate(self.lines):
                if line.startswith(prefix):
                    del self.lines[: i + 1]
                    return line
            time.sleep(0.05)
        raise TimeoutError(f"the peer did not say {prefix!r}: {self.lines[-5:]}")

    def close(self) -> None:
        self.running = False
        self.reader.join()
        self.port.close()


class Listener:
    """One /api/ws listener speaking the proxy's messages."""

    def __init__(self, ws):
        self.ws = ws
        self.kept: list[dict] = []
        self.adverts: list[list] = []

    async def send(self, m: str, **fields) -> None:
        await self.ws.send(json.dumps({"t": "ble", "m": m, **fields}))

    async def until(self, m: str | tuple[str, ...], secs: float = 15, **fields) -> dict:
        names = (m,) if isinstance(m, str) else m

        def fits(msg: dict) -> bool:
            return msg["m"] in names and all(msg.get(k) == v for k, v in fields.items())

        for msg in self.kept:
            if fits(msg):
                self.kept.remove(msg)
                return msg
        async with asyncio.timeout(secs):
            while True:
                msg = json.loads(await self.ws.recv())
                if msg.get("t") != "ble":
                    continue
                if msg["m"] == "adv":
                    self.adverts.extend(msg["a"])
                if fits(msg):
                    return msg
                if msg["m"] != "adv":
                    self.kept.append(msg)

    async def listen(self, secs: float) -> None:
        """Reads for `secs`, keeping what comes."""
        with contextlib.suppress(TimeoutError):
            await self.until((), secs)

    async def connect(self, address: int = PEER, cache: bool = False, tries: int = 3) -> dict:
        """As Home Assistant does, a connect that failed to be established (0x3e) is tried again."""
        for _ in range(tries):
            await self.send(
                "BluetoothDeviceRequest",
                address=address,
                request_type=4 if cache else 5,
                address_type=0,
                has_address_type=True,
            )
            answer = await self.until("BluetoothDeviceConnectionResponse", 20, address=address)
            if answer["connected"] or answer["error"] != 0x3E:
                break
        return answer

    async def services(self) -> dict:
        await self.send("BluetoothGATTGetServicesRequest", address=PEER)
        chars = {}
        while (m := await self.until(("BluetoothGATTGetServicesResponse", "BluetoothGATTGetServicesDoneResponse")))[
            "m"
        ] != "BluetoothGATTGetServicesDoneResponse":
            for svc in m["services"]:
                for ch in svc["characteristics"]:
                    chars[tuple(ch["uuid"]) if "uuid" in ch else ch["short_uuid"]] = ch
        return chars

    async def gatt(self, m: str, handle: int, answer: str, **fields) -> dict:
        await self.send(m, address=PEER, handle=handle, **fields)
        return await self.until((answer, "BluetoothGATTErrorResponse"), address=PEER, handle=handle)

    async def disconnect(self, address: int = PEER) -> dict:
        await self.send("BluetoothDeviceRequest", address=address, request_type=1)
        return await self.until("BluetoothDeviceConnectionResponse", address=address, connected=False)


@contextlib.asynccontextmanager
async def listener():
    auth = "Basic " + base64.b64encode(f"admin:{PASSWORD}".encode()).decode()
    async with connect(f"ws://{HOST}/api/ws", additional_headers={"Authorization": auth}, max_size=None) as ws:
        yield Listener(ws)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def cccd(ch: dict) -> int:
    return next(d["handle"] for d in ch["descriptors"] if d.get("short_uuid") == CCCD)


def proxy() -> dict:
    return status()["bluetooth_proxy"]


@pytest.fixture(scope="module", autouse=True)
def proxy_on():
    if not BLE_PEER:
        pytest.skip("no ble_peer in the bench file")
    if proxy()["state"] == "off":
        put_config({"bluetooth_proxy": True})  # restarts; the session's restore_config turns it off again
        time.sleep(3)
        wait_for_bridge(90)
    end = time.time() + 60
    while proxy()["state"] != "on" and time.time() < end:
        time.sleep(1)
    assert proxy()["state"] == "on", proxy()


@pytest.fixture(autouse=True)
def peer():
    """Every test holds the console: once its session ends, the serial bridge may leave the board in reset."""
    p = Peer(BLE_PEER)
    yield p
    p.close()


async def test_adverts_go_only_to_a_subscriber_and_carry_the_scan_response(peer):
    def kinds(a: Listener) -> set[bytes]:
        """The first bytes of the peer's reports: its advert starts with flags, its scan response with SwitchBot's
        service data."""
        return {base64.b64decode(x[3])[:2] for x in a.adverts if x[0] == PEER}

    async with listener() as a:
        await a.send("SubscribeBluetoothLEAdvertisementsRequest", flags=1)
        end = time.time() + 15
        while time.time() < end and kinds(a) < {b"\x02\x01", b"\x06\x16"}:
            await a.listen(0.5)
        assert kinds(a) >= {b"\x02\x01", b"\x06\x16"}, (len(a.adverts), len(a.kept), peer.lines)
        assert all(x[1] == 0 and -100 < x[2] < 0 for x in a.adverts if x[0] == PEER), "public address, an RSSI"
        assert proxy()["adverts"] > 0
        await a.send("UnsubscribeBluetoothLEAdvertisementsRequest")
        await a.listen(0.5)
        a.adverts.clear()
        await a.listen(2)
        assert not a.adverts, "nothing after the unsubscribe"


async def test_gatt_round_trip(peer):
    async with listener() as a:
        await a.send("SubscribeBluetoothConnectionsFreeRequest")
        assert await a.until("BluetoothConnectionsFreeResponse") == {
            "t": "ble",
            "m": "BluetoothConnectionsFreeResponse",
            "free": 3,
            "limit": 3,
            "allocated": [],
        }
        c = await a.connect()
        assert c["connected"] and c["mtu"] == 247 and c["error"] == 0, c
        peer.wait("connect")
        chars = await a.services()
        assert {tuple(SB_TX), tuple(SB_RX), tuple(ECHO), tuple(BIG), tuple(FLOOD)} <= set(chars)
        assert 0x2A00 in chars, "the GAP service's device name"
        echo = chars[tuple(ECHO)]

        big = await a.gatt("BluetoothGATTReadRequest", chars[tuple(BIG)]["handle"], "BluetoothGATTReadResponse")
        assert base64.b64decode(big["data"]) == bytes(i & 0xFF for i in range(500)), "a long read"

        payload = bytes(range(200))
        assert (await a.gatt("BluetoothGATTNotifyRequest", echo["handle"], "BluetoothGATTNotifyResponse", enable=True))[
            "m"
        ] == "BluetoothGATTNotifyResponse"
        ok = await a.gatt(
            "BluetoothGATTWriteDescriptorRequest", cccd(echo), "BluetoothGATTWriteResponse", data=b64(b"\x01\x00")
        )
        assert ok["m"] == "BluetoothGATTWriteResponse"
        peer.wait("subscribe")
        ok = await a.gatt(
            "BluetoothGATTWriteRequest", echo["handle"], "BluetoothGATTWriteResponse", response=True, data=b64(payload)
        )
        assert ok["m"] == "BluetoothGATTWriteResponse"
        note = await a.until("BluetoothGATTNotifyDataResponse", handle=echo["handle"])
        assert base64.b64decode(note["data"]) == payload

        await a.send("BluetoothGATTWriteRequest", address=PEER, handle=echo["handle"], response=False, data=b64(b"z"))
        peer.wait("echo 1")
        read = await a.gatt("BluetoothGATTReadRequest", echo["handle"], "BluetoothGATTReadResponse")
        assert base64.b64decode(read["data"]) == b"z"
        assert not [m for m in a.kept if m["m"] == "BluetoothGATTWriteResponse"], "no answer to a write without one"

        flood = chars[tuple(FLOOD)]
        peer.send("rogue")  # a notification on a handle nobody turned on is not passed on
        peer.wait("rogue")
        await a.listen(1)
        assert all(m.get("handle") == echo["handle"] for m in a.kept if m["m"] == "BluetoothGATTNotifyDataResponse")
        bad = await a.gatt(
            "BluetoothGATTWriteRequest", flood["handle"] + 100, "BluetoothGATTWriteResponse", response=True
        )
        assert bad["m"] == "BluetoothGATTErrorResponse" and bad["error"] == 0x01, "the ATT error: invalid handle"

        gone = await a.disconnect()
        assert gone["error"] == 0x16, "terminated by the proxy"
        peer.wait("disconnect")


async def test_each_listener_sees_its_own_connections_and_a_closed_one_lets_go(peer):
    async with listener() as a, listener() as b:
        for x in (a, b):
            await x.send("SubscribeBluetoothConnectionsFreeRequest")
            await x.until("BluetoothConnectionsFreeResponse")
        assert (await a.connect())["connected"]
        peer.wait("connect")
        assert (await a.until("BluetoothConnectionsFreeResponse", free=2))["allocated"] == [PEER]
        other = await b.until("BluetoothConnectionsFreeResponse", free=2)
        assert (other["limit"], other["allocated"]) == (2, []), "b sees the slot taken, not by whom"
        refused = await b.gatt("BluetoothGATTReadRequest", 1, "BluetoothGATTReadResponse")
        assert refused["m"] == "BluetoothGATTErrorResponse" and refused["error"] == -1, "not b's connection"
        taken = await b.connect()
        assert not taken["connected"], "a's peer stays a's"
    peer.wait("disconnect", 30)  # the board drops a's connection once a's socket is gone
    async with listener() as c:
        await c.send("SubscribeBluetoothConnectionsFreeRequest")
        assert (await c.until("BluetoothConnectionsFreeResponse"))["free"] == 3


async def test_the_fourth_connection_is_refused_and_a_queued_one_can_be_withdrawn(peer):
    async with listener() as a:
        await a.send("SubscribeBluetoothConnectionsFreeRequest")
        await a.until("BluetoothConnectionsFreeResponse")
        for n in range(3):
            await a.send(
                "BluetoothDeviceRequest", address=NOWHERE + n, request_type=5, address_type=1, has_address_type=True
            )
        await a.until("BluetoothConnectionsFreeResponse", free=0)
        refused = await a.connect(PEER)
        assert not refused["connected"] and refused["error"] == 0x09, "connection limit exceeded"
        withdrawn = await a.disconnect(NOWHERE + 2)  # still queued behind the first
        assert withdrawn["error"] == 0
        for n in range(2):
            answer = await a.until("BluetoothDeviceConnectionResponse", 30, address=NOWHERE + n)
            assert not answer["connected"], "nobody answers there: the connect times out"
        assert (await a.until("BluetoothConnectionsFreeResponse", free=3))["allocated"] == []


async def test_a_peer_that_drops_the_link_is_reported(peer):
    async with listener() as a:
        assert (await a.connect())["connected"]
        peer.wait("connect")
        peer.send("drop")
        gone = await a.until("BluetoothDeviceConnectionResponse", connected=False)
        assert gone["error"] == 0x13, "remote user terminated"


def test_connect_cycles_leave_the_heap_as_it_was(peer):
    """100 connections with discovery, a write with response and a notification each."""

    async def cycles() -> None:
        async with listener() as a:
            for i in range(100):
                c = await a.connect(cache=i > 0)
                assert c["connected"], (i, c["error"])
                if i == 0:  # after that from the cache, as Home Assistant does
                    echo = (await a.services())[tuple(ECHO)]
                await a.gatt("BluetoothGATTNotifyRequest", echo["handle"], "BluetoothGATTNotifyResponse", enable=True)
                await a.gatt(
                    "BluetoothGATTWriteDescriptorRequest", cccd(echo), "BluetoothGATTWriteResponse", data=b64(b"\1\0")
                )
                data = i.to_bytes(4, "little")
                await a.gatt(
                    "BluetoothGATTWriteRequest",
                    echo["handle"],
                    "BluetoothGATTWriteResponse",
                    response=True,
                    data=b64(data),
                )
                assert base64.b64decode((await a.until("BluetoothGATTNotifyDataResponse"))["data"]) == data
                await a.disconnect()

    before = status()["memory"]
    asyncio.run(cycles())
    time.sleep(3)
    after = status()["memory"]
    assert after["heap_free"] > before["heap_free"] - 2048, (before, after)
    assert after["heap_min_free"] > 20000, after


def test_a_notification_flood_while_scanning(peer):
    """200 notifications/s for 60 s on top of the adverts: what the proxy cannot pass on it counts as dropped, the
    socket stays, and the heap holds."""

    async def flood() -> tuple[int, int]:
        async with listener() as a:
            await a.send("SubscribeBluetoothLEAdvertisementsRequest", flags=1)
            assert (await a.connect())["connected"]
            ch = (await a.services())[tuple(FLOOD)]
            await a.gatt("BluetoothGATTNotifyRequest", ch["handle"], "BluetoothGATTNotifyResponse", enable=True)
            await a.gatt(
                "BluetoothGATTWriteDescriptorRequest", cccd(ch), "BluetoothGATTWriteResponse", data=b64(b"\1\0")
            )
            peer.send("flood 200")
            got, first, last = 0, None, None
            end = time.time() + 60
            while time.time() < end:
                m = await a.until("BluetoothGATTNotifyDataResponse", 5)
                n = int.from_bytes(base64.b64decode(m["data"])[:4], "little")
                first = n if first is None else first
                last = n
                got += 1
            peer.send("flood 0")
            peer.send("stat")
            print(peer.wait("stat"))
            await a.disconnect()
            return got, last - first + 1

    before = status()
    got, sent = asyncio.run(flood())
    time.sleep(3)
    after = status()
    dropped = after["bluetooth_proxy"]["dropped"] - before["bluetooth_proxy"]["dropped"]
    assert got + dropped >= sent and got >= sent * 0.8, f"{got} of {sent} notifications, {dropped} dropped"
    assert after["memory"]["heap_free"] > before["memory"]["heap_free"] - 2048, (before["memory"], after["memory"])
    assert after["memory"]["heap_min_free"] > 20000, after["memory"]
