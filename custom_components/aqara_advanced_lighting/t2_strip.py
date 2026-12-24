"""Aqara T2 strip preview payloads and manufacturer-specific operations."""

from itertools import groupby
from struct import pack
from typing import Any

from homeassistant.exceptions import HomeAssistantError

from .const import T2_STRIP_MAX_SEGMENTS
from .models import DynamicEffect, RGBColor, SegmentColor
from .quirks import AQARA_MANUFACTURER_CODE

EFFECTS = {
    "breathing": 1,
    "twinkle": 2,
    "rainbow_fade": 3,
    "color_fade": 5,
    "wave": 7,
    "running_wave": 8,
    "hard_switch": 9,
    "marquee": 10,
    "marquee_fast": 12,
    "color_wipe": 16,
    "fill": 19,
}


def _uint(n: int) -> bytes:
    """CBOR unsigned integer within the strip's 1..128 range."""
    return bytes([n]) if n < 24 else bytes([24, n])


def _color(rgb: RGBColor) -> bytes:
    def linear(channel: int) -> float:
        if type(channel) is not int or not 0 <= channel <= 255:
            raise ValueError("Invalid RGB channel")
        v = channel / 255
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = map(linear, (rgb.r, rgb.g, rgb.b))
    if not (r or g or b):
        return b""
    x = r * 0.4124564 + g * 0.3575761 + b * 0.1804375
    y = r * 0.2126729 + g * 0.7151522 + b * 0.0721750
    z = r * 0.0193339 + g * 0.1191920 + b * 0.9503041
    return pack(
        ">BBHH",
        4,
        26,
        int(x * 65535 / (x + y + z) + 0.5),
        int(y * 65535 / (x + y + z) + 0.5),
    )


def _frame(scene: bytes) -> bytes:
    if len(scene) > 70:
        raise ValueError("Preview exceeds one Zigbee frame")
    return scene


def effect_scene(effect: DynamicEffect) -> bytes:
    kind = EFFECTS.get(effect.effect.value)
    speed = effect.effect_speed
    if (
        kind is None
        or type(speed) is not int
        or not 1 <= speed <= 100
        or effect.effect_segments
    ):
        raise ValueError("Invalid T2 strip effect or speed")
    colors = [_color(c) for c in effect.effect_colors]
    n = len(colors)
    if not 1 <= n <= 8 or not all(colors):
        raise ValueError("Expected 1-8 non-black colors")
    return _frame(
        bytes([1, 0, 0xA5, 0, 1, 7, kind, 8])
        + _uint(speed)
        + bytes([19, n, 20, 128 + n])
        + b"".join(b"\xa1" + c for c in colors)
    )


def segment_scene(segments: list[SegmentColor], count: int) -> bytes:
    if not 1 <= count <= T2_STRIP_MAX_SEGMENTS:
        raise ValueError("Invalid T2 segment count")
    zones = {}
    for item in segments:
        if type(item.segment) is not int or not 1 <= item.segment <= count:
            raise ValueError("Invalid T2 segment index")
        zones[item.segment] = _color(item.color)
    if len(zones) != count:
        raise ValueError("Specify every installed T2 segment")
    # Group adjacent identical chromaticities in descending physical order.
    runs = []
    for color, group in groupby(zones[i] for i in range(count, 0, -1)):
        runs.append(
            bytes([0xA2 if color else 0xA1]) + color + b"\x09" + _uint(len(list(group)))
        )
    n = len(runs)
    if n >= 24:
        raise ValueError("Too many color runs for one Zigbee frame")
    return _frame(bytes([1, 0, 0xA4, 0, 3, 1, 4, 15, n, 16, 128 + n]) + b"".join(runs))


_PALETTE_ATTRIBUTE = 0x0017
_MAX_PALETTE_BYTES = 256


def _lossless_type(typed: Any) -> bool:
    """Accept binary and integer values, including nested ZCL collections."""
    # Text and floats can lose bytes before zigpy returns the decoded record.
    if typed.type == 0x4C:  # structure of individually typed values
        return all(_lossless_type(item) for item in typed.value)
    if typed.type in (0x48, 0x50, 0x51):  # array, set or bag
        return _lossless_collection(typed.value)
    return _binary_type(typed.type)


def _lossless_collection(collection: Any) -> bool:
    """Zigpy stores one shared element type and unwrapped collection members."""
    if collection.type == 0x4C:
        return all(
            _lossless_type(field)
            for structure in collection.value
            for field in structure
        )
    if collection.type in (0x48, 0x50, 0x51):
        return all(_lossless_collection(item) for item in collection.value)
    return _binary_type(collection.type)


def _binary_type(code: int) -> bool:
    return 0x08 <= code <= 0x0F or 0x18 <= code <= 0x31 or code in (0x41, 0x43)


async def read_palette(cluster: Any) -> dict[str, int | str]:
    """Return the ZCL type and serialized value, including any length prefix."""
    from zigpy.zcl import foundation

    reply = await cluster.read_attributes_raw(
        [_PALETTE_ATTRIBUTE], manufacturer=AQARA_MANUFACTURER_CODE, timeout=3.5, retries=0
    )
    schema = foundation.GENERAL_COMMANDS[foundation.GeneralCommand.Read_Attributes_rsp].schema
    if not isinstance(reply, schema) or len(reply.status_records) != 1:
        raise ValueError("Expected one read attribute record")
    record = reply.status_records[0]
    if (
        not isinstance(record, foundation.ReadAttributeRecord)
        or record.attrid != _PALETTE_ATTRIBUTE
        or record.status != foundation.Status.SUCCESS
        or not isinstance(record.value, foundation.TypeValue)
        or not _lossless_type(record.value)
    ):
        raise ValueError("Invalid palette record")
    encoded = record.value.serialize()
    if not 1 < len(encoded) <= _MAX_PALETTE_BYTES + 1:
        raise ValueError("Invalid palette size")
    decoded, remaining = foundation.TypeValue.deserialize(encoded)
    if remaining or decoded != record.value or decoded.serialize() != encoded:
        raise ValueError("Palette did not round-trip")
    return {"zcl_type": encoded[0], "payload_hex": encoded[1:].hex()}


async def _read(cluster: Any, *attrs: int) -> dict:
    values, failures = await cluster.read_attributes(
        list(attrs), manufacturer=AQARA_MANUFACTURER_CODE, allow_cache=False
    )
    if failures or any(values.get(key) is None for key in attrs):
        raise HomeAssistantError("Missing T2 strip attributes")
    return values


async def preview(cluster: Any, scene: bytes | None) -> None:
    if scene is not None and (await _read(cluster, 0x13))[0x13]:
        await music(cluster, False)
    command, args = (0x0C, ()) if scene is None else (0x0A, (scene,))
    reply = await cluster.command(
        command,
        *args,
        manufacturer=AQARA_MANUFACTURER_CODE,
        expect_reply=True,
        disable_default_response=True,
        timeout=3.5,
        retries=0,
    )
    # zigpy matches the transaction, but returns only the decoded schema.
    # A default response or the other command's success is not confirmation.
    if not isinstance(reply, cluster.client_commands[command + 1].schema):
        raise HomeAssistantError(f"Unexpected T2 strip response to {command:#x}")
    if reply.status != 0:
        raise HomeAssistantError(
            f"T2 strip rejected {command:#x}: status {reply.status}"
        )


async def segment_count(cluster: Any) -> int:
    mask = (await _read(cluster, 0x12))[0x12]
    if (
        not isinstance(mask, bytes)
        or not 1 <= (count := sum(b.bit_count() for b in mask)) <= T2_STRIP_MAX_SEGMENTS
    ):
        raise ValueError("Invalid installed segment mask")
    return count


MUSIC = {
    "t2_default": 1,
    "t2_flash": 2,
    "running": 3,
    "t2_alternating": 4,
    "t2_white_flash": 5,
}


async def music(
    cluster: Any, enabled: bool, effect: str = "running", sensitivity: str = "low"
) -> None:
    if type(enabled) is not bool or (
        enabled and (effect not in MUSIC or sensitivity != "low")
    ):
        raise HomeAssistantError("Unsupported T2 music settings")
    expected = {0x13: enabled}
    if enabled:
        expected[0x15] = MUSIC[effect]
    # Select the effect before enabling the microphone.
    for attr in reversed(expected):
        result = await cluster.write_attributes(
            {attr: expected[attr]}, manufacturer=AQARA_MANUFACTURER_CODE
        )
        if (
            not result
            or not result[0]
            or any(record.status != 0 for record in result[0])
        ):
            raise HomeAssistantError(f"T2 strip rejected attribute {attr:#x}")
    if await _read(cluster, *expected) != expected:
        raise HomeAssistantError("T2 music readback did not match")
