"""Ping1D wire protocol helpers (packing + stream decoding).

Thin layer over brping's PingMessage / PingParser so the acquisition service
can run a single reader thread over a raw serial port: it never blocks
waiting for a specific reply, it decodes every message that arrives and
dispatches it by id. The same code path is used with the byte-level
simulator (backend/sonar_sim.py).
"""
import struct

from brping import definitions as D
from brping import pingmessage as PM

# Message ids used by this application
ACK = D.COMMON_ACK
NACK = D.COMMON_NACK
PROTOCOL_VERSION = D.COMMON_PROTOCOL_VERSION
GENERAL_REQUEST = D.COMMON_GENERAL_REQUEST

SET_RANGE = D.PING1D_SET_RANGE
SET_SPEED_OF_SOUND = D.PING1D_SET_SPEED_OF_SOUND
SET_MODE_AUTO = D.PING1D_SET_MODE_AUTO
SET_PING_INTERVAL = D.PING1D_SET_PING_INTERVAL
SET_GAIN_SETTING = D.PING1D_SET_GAIN_SETTING
SET_PING_ENABLE = D.PING1D_SET_PING_ENABLE

FIRMWARE_VERSION = D.PING1D_FIRMWARE_VERSION
DEVICE_ID = D.PING1D_DEVICE_ID
VOLTAGE_5 = D.PING1D_VOLTAGE_5
SPEED_OF_SOUND = D.PING1D_SPEED_OF_SOUND
RANGE = D.PING1D_RANGE
MODE_AUTO = D.PING1D_MODE_AUTO
PING_INTERVAL = D.PING1D_PING_INTERVAL
GAIN_SETTING = D.PING1D_GAIN_SETTING
TRANSMIT_DURATION = D.PING1D_TRANSMIT_DURATION
GENERAL_INFO = D.PING1D_GENERAL_INFO
PROCESSOR_TEMPERATURE = D.PING1D_PROCESSOR_TEMPERATURE
PCB_TEMPERATURE = D.PING1D_PCB_TEMPERATURE
PING_ENABLE = D.PING1D_PING_ENABLE
PROFILE = D.PING1D_PROFILE
CONTINUOUS_START = D.PING1D_CONTINUOUS_START
CONTINUOUS_STOP = D.PING1D_CONTINUOUS_STOP

# setting key -> (set message id, set field name, getter id, getter field)
SETTINGS = {
    "speed_of_sound": (SET_SPEED_OF_SOUND, "speed_of_sound", SPEED_OF_SOUND, "speed_of_sound"),
    "mode_auto": (SET_MODE_AUTO, "mode_auto", MODE_AUTO, "mode_auto"),
    "ping_interval": (SET_PING_INTERVAL, "ping_interval", PING_INTERVAL, "ping_interval"),
    "gain_setting": (SET_GAIN_SETTING, "gain_setting", GAIN_SETTING, "gain_setting"),
    "ping_enable": (SET_PING_ENABLE, "ping_enabled", PING_ENABLE, "ping_enabled"),
}

# Bytes on the wire for one message: header (8) + payload + checksum (2)
OVERHEAD_BYTES = 10


def patch_brping_ping1d_defs():
    """Work around a brping library bug where message definitions from other
    device families (S500, etc.) overwrite Ping1D definitions that share the
    same numeric message id.

    brping builds a single ``payload_dict_all`` by merging every device family
    in sequence; families loaded after Ping1D clobber IDs 1200, 1203, 1204,
    1206, 1207, 1211 and 1213 with different field names/formats. That makes the
    parser decode Ping1D replies into the wrong attributes (or the wrong byte
    count). Re-applying the Ping1D table over ``payload_dict_all`` restores the
    correct definitions. The dict is shared by reference with ``pingmessage``,
    so an in-place update fixes every parser. Idempotent.
    """
    all_defs = getattr(D, "payload_dict_all", None)
    ping1d_defs = getattr(D, "payload_dict_ping1d", None)
    if isinstance(all_defs, dict) and isinstance(ping1d_defs, dict):
        all_defs.update(ping1d_defs)


patch_brping_ping1d_defs()


# ── packing ────────────────────────────────────────────────────────────
def pack(msg_id: int, **fields) -> bytes:
    """Pack a message with the given payload fields."""
    m = PM.PingMessage(msg_id)
    for k, v in fields.items():
        setattr(m, k, v)
    return bytes(m.pack_msg_data())


def pack_raw(msg_id: int, payload: bytes = b"") -> bytes:
    """Pack header + payload + checksum by hand (brping's PingMessage cannot
    build ascii messages such as NACK)."""
    body = struct.pack("<BBHHBB", ord("B"), ord("R"), len(payload), msg_id, 0, 0) + payload
    return body + struct.pack("<H", sum(body) & 0xFFFF)


def pack_nack(nacked_id: int, text: str) -> bytes:
    return pack_raw(NACK, struct.pack("<H", nacked_id) + text.encode() + b"\x00")


def pack_request(msg_id: int) -> bytes:
    """Legacy Ping1D request (header carrying the requested id, empty
    payload): the form brping's Ping1D uses and the stock firmware answers."""
    m = PM.PingMessage()
    m.request_id = msg_id
    return bytes(m.pack_msg_data())


def pack_set(key: str, value) -> bytes:
    if key == "range":
        return pack(SET_RANGE, scan_start=int(value["scan_start"]),
                    scan_length=int(value["scan_length"]))
    set_id, field, _, _ = SETTINGS[key]
    return pack(set_id, **{field: int(value)})


def getter_for(key: str) -> int:
    if key == "range":
        return RANGE
    return SETTINGS[key][2]


def pack_continuous_start(msg_id: int = PROFILE) -> bytes:
    return pack(CONTINUOUS_START, id=msg_id)


def pack_continuous_stop(msg_id: int = PROFILE) -> bytes:
    return pack(CONTINUOUS_STOP, id=msg_id)


def message_fields(msg) -> dict:
    """Payload fields of a decoded message as a plain dict."""
    out = {}
    for name in getattr(msg, "payload_field_names", ()) or ():
        out[name] = getattr(msg, name, None)
    return out


# ── decoding ───────────────────────────────────────────────────────────
class StreamDecoder:
    """Feed raw bytes, get back every complete, checksum-valid message."""

    def __init__(self):
        self._parser = PM.PingParser()

    def feed(self, data: bytes) -> list:
        out = []
        p = self._parser
        new = PM.PingParser.NEW_MESSAGE
        for b in data:
            if p.parse_byte(b) == new:
                out.append(p.rx_msg)
        return out

    def feed_timed(self, data: bytes) -> list:
        """Like feed(), but returns (message, end_offset) pairs, end_offset
        being the index in `data` just after the message's last byte."""
        out = []
        p = self._parser
        new = PM.PingParser.NEW_MESSAGE
        for i, b in enumerate(data):
            if p.parse_byte(b) == new:
                out.append((p.rx_msg, i + 1))
        return out

    @property
    def checksum_errors(self) -> int:
        return self._parser.errors

    @property
    def parsed(self) -> int:
        return self._parser.parsed
