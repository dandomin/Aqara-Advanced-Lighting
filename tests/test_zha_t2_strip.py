"""Local protocol tests. No radio or running gateway required."""

import asyncio
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import zha.quirks
import zigpy.device
from homeassistant.exceptions import HomeAssistantError
from zigpy import types

from custom_components.aqara_advanced_lighting.const import DOMAIN, MODEL_T2_STRIP
from custom_components.aqara_advanced_lighting.light_capabilities import (
    get_device_capabilities,
)
from custom_components.aqara_advanced_lighting.models import (
    DynamicEffect,
    EffectType,
    RGBColor,
    SegmentColor,
    SegmentSequence,
    SegmentSequenceStep,
)
from custom_components.aqara_advanced_lighting.quirks import register_quirks
from custom_components.aqara_advanced_lighting.segment_sequence_manager import (
    SegmentSequenceManager,
)
from custom_components.aqara_advanced_lighting.services import _helpers
from custom_components.aqara_advanced_lighting.zha_backend import (
    ZHABackend,
    _resolve_zha_model,
    find_devices_without_aqara_quirk,
)


@pytest.fixture
def cluster():
    register_quirks()
    device = zigpy.device.Device(MagicMock(), types.EUI64([0] * 8), 1)
    device.node_desc = MagicMock()
    ep = device.add_endpoint(1)
    ep.profile_id, ep.device_type, ep.status = 0x104, 0x102, 1
    for cid in (0, 6, 8, 0x300, 0xFC0F):
        ep.add_input_cluster(cid)
    device.manufacturer, device.model = "Aqara", MODEL_T2_STRIP
    return zha.quirks.DEVICE_REGISTRY.resolve(device).endpoints[1].in_clusters[0xFC0F]


async def test_wire(cluster):
    assert cluster.ep_attribute == "aqara_strip_t2"
    mask = cluster.attributes[0x12]
    assert mask.type(b"abc").serialize() == b"\x03abc"
    assert mask.manufacturer_code == 0x115F and mask.zcl_type == 0x41
    with patch.object(cluster.endpoint, "request", new_callable=AsyncMock) as tx:
        await cluster.command(10, b"abc", tsn=7, disable_default_response=True)
        assert tx.call_args.kwargs["data"] == bytes.fromhex("155f11070a0300616263")


RED = RGBColor(255, 0, 0)
BLUE = RGBColor(0, 10, 251)
BLACK = RGBColor(0, 0, 0)


def test_converter():
    from custom_components.aqara_advanced_lighting.t2_strip import (
        effect_scene,
        segment_scene,
    )

    effects = [
        DynamicEffect(kind, speed, [RED, BLUE] * 4)
        for kind in get_device_capabilities(MODEL_T2_STRIP).supported_effects
        for speed in (1, 23, 24, 100)
    ]
    frames = [
        [SegmentColor(i + 1, color) for i, color in enumerate(colors)]
        for colors in (
            [RED] * 128,
            [BLACK] * 24 + [BLUE] * 8,
            [RED, BLUE] * 3 + [BLACK] * 2,
            [RED, BLUE] * 4,
            [RED, BLUE] * 12,
        )
    ]
    requests = [
        {
            "operation": "effect",
            "effect": e.effect.value,
            "speed": e.effect_speed,
            "colors": [v.to_dict() for v in e.effect_colors],
        }
        for e in effects
    ]
    requests += [
        {
            "operation": "segments",
            "count": len(frame),
            "segments": [v.to_dict() for v in frame],
        }
        for frame in frames
    ]
    oracle = json.loads(
        subprocess.check_output(
            ["node", "tests/t2_oracle.mjs"], input=json.dumps(requests), text=True
        )
    )
    assert len(effects) == 44
    assert [effect_scene(e).hex() for e in effects] == oracle[: len(effects)]
    assert [segment_scene(f, len(f)).hex() for f in frames[:-2]] == oracle[
        len(effects) : -2
    ]
    assert oracle[-2:] == [
        "Preview exceeds one Zigbee frame",
        "Too many color runs for one Zigbee frame",
    ]
    for f in frames[-2:]:
        with pytest.raises(ValueError):
            segment_scene(f, len(f))
    with pytest.raises(ValueError):
        segment_scene(frames[1], 128)
    with pytest.raises(ValueError):
        effect_scene(DynamicEffect(EffectType.BREATHING, 10, [BLACK]))


ENTITY = "light.strip"
EFFECT = DynamicEffect(EffectType.BREATHING, 24, [RED])


@pytest.fixture
def backend(cluster):
    raw = cluster.endpoint.device
    wrapper = SimpleNamespace(device=raw, model="Strip")
    gateway = SimpleNamespace(devices={raw.ieee: wrapper})
    entry = MagicMock()
    entry.runtime_data.aqara_devices = {
        str(raw.ieee): SimpleNamespace(model_id=MODEL_T2_STRIP)
    }
    backend = ZHABackend(MagicMock(), entry)
    backend._entity_to_ieee[ENTITY] = str(raw.ieee)
    with patch(
        "homeassistant.components.zha.helpers.get_zha_gateway", return_value=gateway
    ):
        yield backend


BASELINE = "4c0500" + "0200210100210200" * 5
WRITE_SERVICE = "test_t2_palette"


@pytest.fixture
async def palette(hass, hass_admin_user, backend, cluster, tmp_path):
    from homeassistant.core import Context
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    from pytest_homeassistant.common import MockConfigEntry
    from custom_components.aqara_advanced_lighting.services import async_setup_services

    hass.config.config_dir = str(tmp_path)
    storage = tmp_path / ".storage"
    storage.mkdir(exist_ok=True)
    backend.hass = hass
    hass.data[DOMAIN] = {"entries": {"test": {"backend": backend}}, "entity_routing": {ENTITY: "test"}}
    entry = MockConfigEntry(domain="zha", data={})
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("zha", str(cluster.endpoint.device.ieee))}
    )
    light = er.async_get(hass).async_get_or_create(
        "light", "zha", "strip", suggested_object_id="strip", device_id=device.id, config_entry=entry
    )
    assert light.entity_id == ENTITY
    await async_setup_services(hass)

    async def call(mode, expected=BASELINE, user=hass_admin_user.id, **extra):
        return await hass.services.async_call(
            DOMAIN, WRITE_SERVICE,
            {"entity_id": ENTITY, "mode": mode, "expected_original": expected, **extra},
            blocking=True, return_response=True, context=Context(user_id=user),
        )

    state = SimpleNamespace(call=call, hass=hass, current=BASELINE, frames=[], writes=[],
                            journal=storage / f"{DOMAIN}.t2_palette.json", hook=None)

    async def request(**kwargs):
        data = kwargs["data"]
        assert kwargs["cluster"] == 0xFC0F and kwargs["expect_reply"] and kwargs["retries"] == 0
        assert kwargs["timeout"] == 3.5
        assert data[:3] == bytes.fromhex("045f11")
        body = data[4:].hex()
        state.frames.append(body)
        if body == "001700":
            response = "0117000048" + state.current
        else:
            assert body.startswith("02170048")
            assert json.loads(state.journal.read_text())["original"] == BASELINE
            state.current = body[8:]
            state.writes.append(state.current)
            response = "0400"
        if state.hook:
            response = await state.hook(body, response)
        return cluster.deserialize(bytes.fromhex("1c5f11") + data[3:4] + bytes.fromhex(response))[1]

    with patch.object(cluster.endpoint, "request", side_effect=request):
        yield state


async def test_palette_check(palette, hass):
    from homeassistant.core import SupportsResponse

    assert hass.services.supports_response(DOMAIN, WRITE_SERVICE) is SupportsResponse.ONLY
    assert not palette.frames
    assert await palette.call("check") == {"mode": "check", "verified": True}
    assert palette.frames == ["001700", "001700", "02170048" + BASELINE, "001700"]
    assert not palette.journal.exists()


async def test_palette_trial(palette):
    from custom_components.aqara_advanced_lighting.payload_builder import rgb_to_xy_bytes

    with pytest.raises(HomeAssistantError):
        await palette.call("seahawks")
    assert not palette.frames
    await palette.call("check")
    result = await palette.call("seahawks")
    assert result == {"mode": "seahawks", "verified": True, "restored": True}
    colors = ["002244", "69be28", "a5acaf", "69be28", "002244"]
    expected = "4c0500"
    for color in colors:
        xy = rgb_to_xy_bytes(*bytes.fromhex(color))
        expected += "020021" + xy[:2][::-1].hex() + "21" + xy[2:][::-1].hex()
    assert palette.writes == [BASELINE, expected, BASELINE]
    assert palette.frames[4:] == [
        "001700", "001700", "02170048" + expected, "001700",
        "001700", "02170048" + BASELINE, "001700",
    ]
    assert not palette.journal.exists()
    with pytest.raises(HomeAssistantError):
        await palette.call("seahawks")
    assert len(palette.writes) == 3


@pytest.mark.parametrize("failure", ["timeout", "default", "rejected", "readback"])
async def test_palette_failed_check(palette, failure):
    async def hook(body, response):
        if body.startswith("02"):
            if failure == "timeout":
                raise TimeoutError
            if failure == "default":
                return "0b0200"
            if failure == "rejected":
                return "04861700"
        elif palette.writes and failure == "readback":
            return "0117000048" + BASELINE.replace("0100", "0300")
        return response

    palette.hook = hook
    with pytest.raises(HomeAssistantError, match="check"):
        await palette.call("check")
    assert palette.journal.exists()
    palette.hook = None
    with pytest.raises(HomeAssistantError):
        await palette.call("seahawks")
    assert await palette.call("restore") == {"mode": "restore", "restored": True, "wrote": False}
    assert palette.writes == [BASELINE]
    assert not palette.journal.exists()


async def test_palette_guards(palette, hass_read_only_user, backend):
    import voluptuous as vol
    from homeassistant.exceptions import Unauthorized

    with pytest.raises(Unauthorized):
        await palette.call("check", user=hass_read_only_user.id)
    with pytest.raises(HomeAssistantError):
        await palette.call("check", user=None)
    for payload in ("", BASELINE[:-2], BASELINE + "00", BASELINE.replace("21", "20"),
                    BASELINE.replace("4c05", "4c04"), BASELINE.replace("0200", "0100")):
        with pytest.raises(vol.Invalid):
            await palette.call("check", payload)
    with pytest.raises(vol.Invalid):
        await palette.call("check", attribute=0x17)
    with pytest.raises(vol.Invalid):
        await palette.call("write")
    with pytest.raises(HomeAssistantError):
        await palette.call("restore")
    async with backend._strip_operation(ENTITY):
        with pytest.raises(HomeAssistantError, match="busy"):
            async with asyncio.timeout(0.2):
                await palette.call("check")
    assert not palette.frames


@pytest.mark.parametrize("when", ["before", "after_backup", "stale", "wrong_type", "disk"])
async def test_palette_preflight(palette, backend, when):
    async def hook(body, response):
        if when == "stale" and len(palette.frames) == 2:
            backend._entity_to_ieee.clear()
        if when == "wrong_type":
            return "011700004101ff"
        if when == "before" or (when == "after_backup" and len(palette.frames) == 2):
            return response.replace("210100", "210300")
        return response

    if when == "disk":
        palette.journal.write_text("pending")
    palette.hook = hook
    with pytest.raises(HomeAssistantError):
        await palette.call("check")
    assert not palette.writes
    if when == "disk":
        assert palette.journal.read_text() == "pending"
    else:
        assert not palette.journal.exists()


@pytest.mark.parametrize("fault", ["timeout", "wrong_readback", "default", "external", "restore_ack", "restore_read"])
async def test_palette_rollback(palette, fault):
    await palette.call("check")
    original_frames = len(palette.frames)
    external = BASELINE.replace("210100", "210300")

    async def hook(body, response):
        step = len(palette.frames) - original_frames
        if step == 3:
            if fault == "timeout":
                raise TimeoutError
            if fault == "default":
                return "0b0200"
        if step == 4:
            if fault == "wrong_readback":
                return "0117000048" + BASELINE
            if fault == "external":
                palette.current = external
        if step == 6 and fault == "restore_ack":
            palette.current = palette.writes[1]
            raise TimeoutError
        if step == 7 and fault == "restore_read":
            return "0117000048" + external
        return response

    palette.hook = hook
    failed_restore = fault in ("external", "restore_ack", "restore_read")
    with pytest.raises(HomeAssistantError, match="restore not verified" if failed_restore else "original confirmed"):
        await palette.call("seahawks")
    assert palette.journal.exists() == failed_restore
    palette.hook = None
    if fault == "external":
        assert palette.current == external
        with pytest.raises(HomeAssistantError):
            await palette.call("restore")
        assert len(palette.writes) == 2 and palette.journal.exists()
        return
    if failed_restore:
        from custom_components.aqara_advanced_lighting.services import async_setup_services
        # Simulate loss of in-memory state; registration must not touch the strip.
        count = len(palette.frames)
        await async_setup_services(palette.hass)
        assert len(palette.frames) == count
        with pytest.raises(HomeAssistantError):
            await palette.call("restore", external)
        assert len(palette.frames) == count
        result = await palette.call("restore")
        assert result["wrote"] == (fault == "restore_ack")
    assert not palette.journal.exists() and palette.current == BASELINE
    assert palette.writes[-1] == BASELINE


async def test_palette_trial_expired(palette):
    from custom_components.aqara_advanced_lighting.services import palette as diagnostic

    with patch.object(diagnostic, "monotonic", return_value=0):
        await palette.call("check")
    with patch.object(diagnostic, "monotonic", return_value=121):
        with pytest.raises(HomeAssistantError):
            await palette.call("seahawks")
    assert palette.writes == [BASELINE]


async def test_palette_stalled_trial(palette):
    from custom_components.aqara_advanced_lighting.services import palette as diagnostic

    async def hook(body, response):
        if body.startswith("02") and len(palette.writes) == 2:
            await asyncio.sleep(0.3)
        return response

    await palette.call("check")
    palette.hook = hook
    with patch.object(diagnostic, "_WRITE_LIMIT", 0.05):
        with pytest.raises(HomeAssistantError, match="original confirmed"):
            await palette.call("seahawks")
    assert palette.current == BASELINE and not palette.journal.exists()


async def test_palette_ambiguous_timeout_then_late_delivery(palette):
    async def hook(body, response):
        if body.startswith("02"):
            palette.current = BASELINE
            raise TimeoutError
        return response

    await palette.call("check")
    palette.hook = hook
    with pytest.raises(HomeAssistantError, match="recovery"):
        await palette.call("seahawks")
    assert palette.journal.exists()
    palette.hook = None
    palette.current = palette.writes[1]
    assert (await palette.call("restore"))["wrote"]
    assert palette.current == BASELINE and not palette.journal.exists()


async def test_palette_different_admin_and_baseline(palette, hass_owner_user):
    await palette.call("check")
    with pytest.raises(HomeAssistantError):
        await palette.call("seahawks", user=hass_owner_user.id)
    await palette.call("check")
    palette.current = BASELINE.replace("210100", "210400")
    with pytest.raises(HomeAssistantError):
        await palette.call("seahawks", palette.current)
    assert palette.writes == [BASELINE, BASELINE]


async def test_palette_cancellation_and_overlap(palette):
    await palette.call("check")
    writing, release = asyncio.Event(), asyncio.Event()
    restoring, finish = asyncio.Event(), asyncio.Event()

    async def hook(body, response):
        if body.startswith("02"):
            if len(palette.writes) == 2:
                writing.set()
                await release.wait()
            else:
                restoring.set()
                await finish.wait()
        return response

    palette.hook = hook
    task = asyncio.create_task(palette.call("seahawks"))
    async with asyncio.timeout(5):
        await writing.wait()
        task.cancel()
        release.set()
        await restoring.wait()
        task.cancel()
        with pytest.raises(HomeAssistantError, match="already running"):
            await palette.call("restore")
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert palette.writes[-1] == BASELINE and len(palette.writes) == 3
    assert not palette.journal.exists()


async def test_palette_service(hass, backend, cluster):
    import voluptuous as vol
    from homeassistant.core import SupportsResponse
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    from pytest_homeassistant.common import MockConfigEntry
    from custom_components.aqara_advanced_lighting import async_unload_entry
    from custom_components.aqara_advanced_lighting.services import async_setup_services

    name = "read_t2_palette"
    instance = {"backend": backend}
    hass.data[DOMAIN] = {"entries": {"test": instance}, "entity_routing": {ENTITY: "test"}}
    backend.hass = hass
    _, reply = cluster.deserialize(bytes.fromhex("1c5f110701170000410200ff"))

    async def call(data, response=True):
        return await hass.services.async_call(
            DOMAIN, name, data, blocking=True, return_response=response
        )

    with patch.object(cluster.endpoint, "request", AsyncMock(return_value=reply)) as tx:
        await async_setup_services(hass)
        assert hass.services.supports_response(DOMAIN, name) is SupportsResponse.ONLY
        for data in ({}, {"entity_id": [ENTITY]}, {"entity_id": "switch.other"},
                     {"entity_id": ENTITY, "attribute": 0x12}):
            with pytest.raises(vol.Invalid):
                await call(data)
        with pytest.raises(HomeAssistantError):
            await call({"entity_id": ENTITY}, response=False)
        with pytest.raises(HomeAssistantError):
            await call({"entity_id": "light.unknown"})
        instance["backend"] = MagicMock()
        with pytest.raises(HomeAssistantError):
            await call({"entity_id": ENTITY})
        tx.assert_not_awaited()
        instance["backend"] = backend
        # A stale routing entry must not trigger a read after removal or rename.
        with pytest.raises(HomeAssistantError):
            await call({"entity_id": ENTITY})
        tx.assert_not_awaited()
        entry = MockConfigEntry(domain="zha", data={})
        entry.add_to_hass(hass)
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("zha", str(cluster.endpoint.device.ieee))},
        )
        light = er.async_get(hass).async_get_or_create(
            "light", "zha", "strip", suggested_object_id="strip",
            device_id=device.id, config_entry=entry,
        )
        assert light.entity_id == ENTITY
        for _ in range(2):
            assert await call({"entity_id": ENTITY}) == {"zcl_type": 65, "payload_hex": "0200ff"}
        assert tx.await_count == 2

        # Services persist across entry reloads, but the old route must be gone.
        assert await async_unload_entry(hass, MockConfigEntry(domain=DOMAIN, entry_id="test"))
        assert hass.services.supports_response(DOMAIN, name) is SupportsResponse.ONLY
        assert not hass.data[DOMAIN]["entries"]
        assert ENTITY not in hass.data[DOMAIN]["entity_routing"]
        assert backend.get_device_for_entity(ENTITY) is None
        with pytest.raises(HomeAssistantError):
            await call({"entity_id": ENTITY})
        assert tx.await_count == 2


@pytest.mark.parametrize("typed", [
    "410300ff01", "43030000ff01", "482102003412ffff", "213412", "4c020021341220ff",
    pytest.param("484c0500" + "0200210100210200" * 5, id="five-xy-structures"),
    pytest.param("48480500" + "21020001000200" * 5, id="five-uint16-arrays"),
])
async def test_palette_read(backend, cluster, typed):
    assert 0x17 not in cluster.attributes
    _, reply = cluster.deserialize(bytes.fromhex("1c5f110701170000" + typed))
    assert reply.status_records[0].value.serialize() == bytes.fromhex(typed)
    with patch.object(cluster.endpoint, "request", AsyncMock(return_value=reply)) as tx:
        result = await backend.async_read_t2_palette(ENTITY)
        assert result == {"zcl_type": int(typed[:2], 16), "payload_hex": typed[2:]}
        tx.assert_awaited_once()
        data = tx.call_args.kwargs["data"]
        assert data == bytes.fromhex("045f11") + data[3:4] + bytes.fromhex("001700")
        assert tx.call_args.kwargs["cluster"] == 0xFC0F
        assert tx.call_args.kwargs["expect_reply"] is True
        assert tx.call_args.kwargs["retries"] == 0


async def test_palette_inconsistent_type(backend, cluster):
    _, reply = cluster.deserialize(bytes.fromhex("1c5f110701170000213412"))
    reply.status_records[0].value.type = types.uint8_t(0x20)
    with patch.object(cluster.endpoint, "request", AsyncMock(return_value=reply)):
        with pytest.raises(HomeAssistantError):
            await backend.async_read_t2_palette(ENTITY)


@pytest.mark.parametrize("body", [
    "0b0000", "01", "011800002001", "01170086", "0117000020011700002002",
    "01170000ff", "0117000000", "011700004202ff00", "01170000430101" + "ab" * 257,
    "01170000f1" + "00" * 16,
    pytest.param("01170000484c020001002101000100420161", id="text-in-second-structure"),
    pytest.param("011700004848020021010001003901000000803f", id="float-in-second-array"),
    pytest.param("0117000048480100420000", id="empty-nested-text-array"),
])
async def test_palette_bad_reply(backend, cluster, body):
    _, reply = cluster.deserialize(bytes.fromhex("1c5f1107" + body))
    with patch.object(cluster.endpoint, "request", AsyncMock(return_value=reply)) as tx:
        with pytest.raises(HomeAssistantError):
            await backend.async_read_t2_palette(ENTITY)
        tx.assert_awaited_once()


@pytest.mark.parametrize("failure", [TimeoutError(), KeyError("private"), ValueError("private")])
async def test_palette_error(backend, cluster, failure):
    with patch.object(cluster.endpoint, "request", AsyncMock(side_effect=failure)) as tx:
        with pytest.raises(HomeAssistantError) as exc:
            await backend.async_read_t2_palette(ENTITY)
        assert "private" not in str(exc.value)
        tx.assert_awaited_once()


@pytest.mark.parametrize("bad", ["entity", "mapped_model", "model", "cluster", "server", "endpoint"])
async def test_palette_target(backend, cluster, bad):
    if bad == "mapped_model":
        backend.get_device_for_entity(ENTITY).model_id = "other"
    elif bad == "model":
        cluster.endpoint.device.model = "other"
    elif bad == "cluster":
        cluster.cluster_id = 0xFFFF
    elif bad == "server":
        cluster._type = zigpy.zcl.ClusterType.Client
    elif bad == "endpoint":
        cluster.endpoint._endpoint_id = 2
    with patch.object(cluster.endpoint, "request", AsyncMock()) as tx:
        with pytest.raises(HomeAssistantError):
            await backend.async_read_t2_palette("light.other" if bad == "entity" else ENTITY)
        tx.assert_not_awaited()


async def test_unavailable_gateway(backend):
    with patch(
        "homeassistant.components.zha.helpers.get_zha_gateway",
        side_effect=ValueError("ZHA not loaded"),
    ):
        assert backend.is_entity_supported(ENTITY) == (False, "zha_gateway_unavailable")


async def test_capability(backend, cluster):
    device = SimpleNamespace(device=cluster.endpoint.device, model="Strip")
    assert _resolve_zha_model(device) == MODEL_T2_STRIP
    gateway = SimpleNamespace(devices={1: device})
    assert not find_devices_without_aqara_quirk(gateway)
    assert backend.is_entity_supported(ENTITY)[0]
    cluster.endpoint.in_clusters.pop(0xFC0F)
    assert find_devices_without_aqara_quirk(gateway)
    assert not backend.is_entity_supported(ENTITY)[0]
    with pytest.raises(HomeAssistantError):
        await backend.async_send_effect(ENTITY, EFFECT)


@pytest.mark.parametrize("stop", [False, True])
@pytest.mark.parametrize(
    "case", ["ok", "wrong_id", "rejected", "missing", "no_status", "timeout", "default"]
)
async def test_response(backend, cluster, stop, case):
    command = 12 if stop else 10
    response = command + 1 if case != "wrong_id" else (11 if stop else 13)
    _, reply = cluster.deserialize(
        bytes([0x1D, 0x5F, 0x11, 7, response, int(case == "rejected")])
    )
    if case == "no_status":
        reply = cluster.client_commands[response].schema()
    if case == "default":
        _, reply = cluster.deserialize(bytes([0x1C, 0x5F, 0x11, 7, 11, command, 0]))
    tx = AsyncMock(
        return_value=None if case == "missing" else reply,
        side_effect=TimeoutError if case == "timeout" else None,
    )
    with (
        patch.object(cluster.endpoint, "request", tx),
        patch.object(
            cluster, "read_attributes", AsyncMock(return_value=({0x13: False}, {}))
        ),
    ):
        call = (
            backend.async_stop_effect(ENTITY)
            if stop
            else backend.async_send_effect(ENTITY, EFFECT)
        )
        if case == "ok":
            await call
        else:
            with pytest.raises(HomeAssistantError):
                await call
        assert tx.await_count == 1
        data = tx.call_args.kwargs["data"]
        assert data[:3] == bytes.fromhex("155f11") and data[4] == command
        assert tx.call_args.kwargs["expect_reply"]
        backend.hass.services.async_call.assert_not_called()


def transactions(cluster, *frames):
    # Decode synthetic device replies using zigpy, not mock status objects.
    return patch.object(
        cluster.endpoint,
        "request",
        AsyncMock(
            side_effect=[cluster.deserialize(bytes.fromhex(f))[1] for f in frames]
        ),
    )


MASK = "0c5f110701120000410185"
OFF = "0c5f1107011300001000"
ON = "0c5f1107011300001001"
ACK = "0c5f11070400"
OK = "1d5f11070b00"


async def test_sequence(backend, cluster):
    manager = SegmentSequenceManager(backend.hass, backend, state_manager=MagicMock())
    sequence = SegmentSequence(
        steps=[
            SegmentSequenceStep(
                segments="all",
                colors=[RED],
                mode="individual",
                activation_pattern="all",
                duration=0,
                hold=0,
                segment_colors=[SegmentColor(1, RED)],
            )
        ],
        loop_mode="once",
        end_behavior="maintain",
    )
    with (
        transactions(cluster, MASK, MASK, MASK, OFF, OK) as tx,
        patch.object(
            _helpers,
            "_get_instance_components_for_entity",
            return_value=(backend, None, None),
        ),
    ):
        assert (
            await _helpers._get_actual_segment_count(
                backend.hass, ENTITY, MODEL_T2_STRIP
            )
            == 3
        )
        assert await manager._prepare_execution(ENTITY, sequence)
        await manager._send_step_colors(ENTITY, [SegmentColor(1, RED)])
        packets = [call.kwargs["data"] for call in tx.await_args_list]
        assert packets[0][4:] == bytes.fromhex("001200")
        assert packets[-1][4] == 10
        assert packets[-1][7:] == bytes.fromhex(
            "0100a4000301040f021082a10902a2041aa3d6547b0901"
        )


@pytest.mark.parametrize("mask", [b"", bytes(1), bytes([255]) * 17, None])
async def test_invalid_mask(backend, cluster, mask):
    with (
        patch.object(
            cluster, "read_attributes", AsyncMock(return_value=({18: mask}, {}))
        ),
        patch.object(cluster.endpoint, "request", AsyncMock()) as tx,
    ):
        with pytest.raises(HomeAssistantError):
            await backend.async_get_t2_strip_segment_count(ENTITY)
        tx.assert_not_awaited()


@pytest.mark.parametrize(
    ("batch", "send", "payload"),
    [
        ("async_send_batch_effects", "async_send_effect", EFFECT),
        (
            "async_send_batch_segments",
            "async_send_segment_pattern",
            [SegmentColor(1, RED)],
        ),
    ],
)
@pytest.mark.parametrize(
    ("first", "failure"),
    [
        (None, RuntimeError),
        (None, asyncio.CancelledError),
        (HomeAssistantError, RuntimeError),
        (RuntimeError, asyncio.CancelledError),
        (HomeAssistantError, asyncio.CancelledError),
    ],
)
async def test_batch_propagates_failure(backend, batch, send, payload, first, failure):
    with patch.object(backend, send, side_effect=[first, failure]) as sender:
        with pytest.raises(failure):
            await getattr(backend, batch)([(ENTITY, payload), ("light.other", payload)])
        assert sender.await_count == 2


async def test_batch_frame_rejected(backend, cluster):
    with transactions(cluster, "0c5f1107011200004101ff") as tx:
        with pytest.raises(HomeAssistantError):
            await backend.async_send_batch_segments(
                [
                    (
                        ENTITY,
                        [SegmentColor(i + 1, c) for i, c in enumerate([RED, BLUE] * 4)],
                    )
                ]
            )
        assert tx.await_count == 1


async def test_editor_count(backend, cluster):
    from custom_components.aqara_advanced_lighting.panel import (
        DOMAIN,
        SupportedEntitiesView,
    )

    hass = backend.hass
    hass.data = {
        DOMAIN: {
            "entries": {"test": {"backend": backend}},
            "entity_routing": {ENTITY: "test"},
        }
    }
    hass.config_entries.async_get_entry.return_value = backend.entry
    backend.entry.title = "Test"
    backend.entry.runtime_data.backend_type = "zha"
    device = backend.get_device_for_entity(ENTITY)
    device.name = "Strip"
    device.identifier = "test"
    with transactions(cluster, MASK):
        response = await SupportedEntitiesView().get(
            SimpleNamespace(app={"hass": hass})
        )
    entity = json.loads(response.body)["entities"][0]
    assert entity["device_type"] == "t2_strip" and entity["segment_count"] == 3


@pytest.mark.parametrize(
    "effect,code",
    [
        ("t2_default", 1),
        ("t2_flash", 2),
        ("running", 3),
        ("t2_alternating", 4),
        ("t2_white_flash", 5),
    ],
)
async def test_music(backend, cluster, effect, code):
    with transactions(cluster, ACK, ACK, ON + f"150000300{code}", ACK, OFF) as tx:
        await backend.async_send_music_sync(ENTITY, True, "low", effect)
        await backend.async_stop_music_sync(ENTITY)
        assert [call.kwargs["data"][4:].hex() for call in tx.await_args_list] == [
            f"021500300{code}",
            "0213001001",
            "0013001500",
            "0213001000",
            "001300",
        ]


@pytest.mark.parametrize(
    "frames",
    [
        ("0c5f110704861500",),
        (ACK, ACK, OFF + "1500003003"),
        (ACK, ACK, ON + "1500003002"),
        (ACK, ACK, ON, "0c5f110701150086"),
    ],
)
async def test_music_failure(backend, cluster, frames):
    with transactions(cluster, *frames) as tx:
        with pytest.raises(HomeAssistantError):
            await backend.async_send_music_sync(ENTITY, True, "low", "running")
        assert tx.await_count == len(frames)


async def test_preview_turns_off_music(backend, cluster):
    with transactions(cluster, ON, ACK, OFF, OK) as tx:
        await backend.async_send_effect(ENTITY, EFFECT)
    assert tx.await_count == 4
    with transactions(cluster, ON, ACK, ON) as tx:
        with pytest.raises(HomeAssistantError):
            await backend.async_send_batch_effects([(ENTITY, EFFECT)])
        assert tx.await_count == 3


async def test_unsupported_controls(backend, cluster):
    with transactions(cluster) as tx:
        with pytest.raises(HomeAssistantError):
            await backend.async_send_music_sync(ENTITY, True, "high", "running")
        with pytest.raises(HomeAssistantError):
            await backend.async_send_music_sync(ENTITY, True, "low", "random")
        with pytest.raises(HomeAssistantError):
            await backend.async_write_effect_speed(ENTITY, 50)
        tx.assert_not_awaited()


async def test_rejected_sequence_clear(backend, cluster):
    manager = SegmentSequenceManager(backend.hass, backend, state_manager=MagicMock())
    with (
        transactions(cluster, MASK, MASK, OFF, "1d5f11070b01"),
        pytest.raises(HomeAssistantError),
    ):
        await manager._prepare_execution(ENTITY, SimpleNamespace(clear_segments=True))
    assert ENTITY not in manager._t2_frames


async def test_offline_actions(hass, cluster):
    """Run the integration's services in memory with a simulated gateway and no persistence."""
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.aqara_advanced_lighting.const import (
        CONF_BACKEND_TYPE,
        DOMAIN,
    )

    raw = cluster.endpoint.device
    gateway = SimpleNamespace(
        devices={
            raw.ieee: SimpleNamespace(
                device=raw, model="Strip", manufacturer="Aqara", name="Strip"
            )
        }
    )
    zha_entry = MockConfigEntry(domain="zha", data={})
    zha_entry.add_to_hass(hass)
    zha_entry.mock_state(hass, ConfigEntryState.LOADED)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=zha_entry.entry_id,
        identifiers={("zha", str(raw.ieee))},
        name="Strip",
    )
    light = er.async_get(hass).async_get_or_create(
        "light", "zha", "strip", device_id=device.id, config_entry=zha_entry
    )
    hass.states.async_set(light.entity_id, "on")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_BACKEND_TYPE: "zha"},
        unique_id="zha",
        version=1,
        minor_version=3,
    )
    entry.add_to_hass(hass)

    async def action(name, **kwargs):
        await hass.services.async_call(
            DOMAIN, name, {"entity_id": light.entity_id, **kwargs}, blocking=True
        )

    with (
        patch(
            "custom_components.aqara_advanced_lighting.state_manager.StateManager._schedule_save"
        ),
        patch(
            "homeassistant.components.zha.helpers.get_zha_gateway", return_value=gateway
        ),
        transactions(
            cluster, OFF, OK, MASK, MASK, OFF, OK, "1d5f11070d00", OFF, "1d5f11070b01"
        ) as tx,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        await action(
            "set_dynamic_effect", effect="color_wipe", speed=30, color_1=[255, 0, 0]
        )
        await action(
            "set_segment_pattern",
            segment_colors=[{"segment": "1-3", "color": RED.to_dict()}],
        )
        await action("stop_effect", restore_state=False)
        with pytest.raises(HomeAssistantError, match="rejected"):
            await action(
                "set_dynamic_effect", effect="breathing", speed=30, color_1=[255, 0, 0]
            )
        assert [call.kwargs["data"][4] for call in tx.await_args_list] == [
            0,
            10,
            0,
            0,
            0,
            10,
            12,
            0,
            10,
        ]
        assert await hass.config_entries.async_unload(entry.entry_id)


def test_frame_boundary():
    from custom_components.aqara_advanced_lighting.t2_strip import segment_scene

    # Seven runs with two or three multi-byte CBOR run lengths.
    frames = []
    for n in (1, 25):
        colors = [RED] * 24 + [BLUE] * 27 + [RED] * n + [BLUE, RED, BLUE, BLACK]
        frames.append([SegmentColor(i + 1, c) for i, c in enumerate(colors)])
    requests = [
        {
            "operation": "segments",
            "count": len(frame),
            "segments": [s.to_dict() for s in frame],
        }
        for frame in frames
    ]
    accepted, rejected = json.loads(
        subprocess.check_output(
            ["node", "tests/t2_oracle.mjs"], input=json.dumps(requests), text=True
        )
    )
    assert len(bytes.fromhex(accepted)) == 70
    assert segment_scene(frames[0], 56).hex() == accepted
    assert rejected == "Preview exceeds one Zigbee frame"
    with pytest.raises(ValueError, match="one Zigbee frame"):
        segment_scene(frames[1], 80)


async def test_incomplete_cluster_is_not_supported(backend, cluster):
    with patch.object(cluster, "client_commands", {11: cluster.client_commands[11]}):
        assert not backend.is_entity_supported(ENTITY)[0]
        with pytest.raises(HomeAssistantError, match="quirk"):
            await backend.async_stop_effect(ENTITY)
