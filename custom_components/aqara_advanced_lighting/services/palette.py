"""Manual, single-strip T2 palette experiment. No startup or scheduled work."""

import asyncio
import json
import logging
import os
from pathlib import Path
import re
from struct import pack
from time import monotonic
from typing import Any
from weakref import ref

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .. import t2_strip
from ..const import DOMAIN, MODEL_T2_STRIP
from ..payload_builder import rgb_to_xy
from ..quirks import AQARA_MANUFACTURER_CODE, T2_CLUSTER_ID
from ._helpers import _get_backend_for_entity

_LOGGER = logging.getLogger(__name__)
_WRITE_LIMIT = 8  # Independent bound on shielded write + readback.
XY_PAYLOAD = re.compile(r"\A4c0500(?:020021[0-9a-f]{4}21[0-9a-f]{4}){5}\Z")


class _Failure(HomeAssistantError):
    """Safe, fixed diagnostic message without target or payload details."""


def _seahawks() -> str:
    pairs = bytearray.fromhex("4c0500")
    for color in ("002244", "69BE28", "A5ACAF", "69BE28", "002244"):
        x, y = rgb_to_xy(*bytes.fromhex(color))
        pairs.extend(pack("<HBHBH", 2, 0x21, round(x * 65535), 0x21, round(y * 65535)))
    return pairs.hex()


async def _settle(work):
    """Keep the strip lock until dispatched I/O finishes, then propagate cancellation."""
    task = asyncio.ensure_future(work)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


def _load(path: Path) -> dict[str, str]:
    return json.loads(path.read_text(encoding="utf-8"))


def _save(path: Path, record: dict[str, str]) -> None:
    """Never overwrite pending recovery data, even after an interrupted save."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(record, stream)
        stream.flush()
        os.fsync(stream.fileno())
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    if _load(path) != record:
        raise OSError("Recovery record verification failed")


class _Target:
    def __init__(self, backend: Any, entity: str, cluster: Any) -> None:
        self.backend = backend
        self.entity = entity
        self.cluster = cluster
        self.ieee = str(cluster.endpoint.device.ieee)

    def validate(self) -> None:
        backend, cluster = self.backend, self.cluster
        if (
            _get_backend_for_entity(backend.hass, self.entity) is not backend
            or not backend.is_current_zha_light(self.entity)
            or backend._entity_to_ieee.get(self.entity) != self.ieee
            or not backend._is_t2_strip(self.entity)
            or backend._strip_cluster(self.ieee) is not cluster
            or cluster.cluster_id != T2_CLUSTER_ID
            or not cluster.is_server
            or cluster.endpoint.endpoint_id != 1
            or cluster.endpoint.device.model != MODEL_T2_STRIP
            or str(cluster.endpoint.device.ieee) != self.ieee
        ):
            raise ServiceValidationError("T2 palette target changed")

    async def read(self) -> str:
        self.validate()
        result = await t2_strip.read_palette(self.cluster)
        self.validate()
        if result["zcl_type"] != 0x48:
            raise HomeAssistantError("Unexpected T2 palette type")
        return str(result["payload_hex"])

    async def write_verified(self, payload: str) -> None:
        async with asyncio.timeout(_WRITE_LIMIT):
            await self._write(payload)
            if await self.read() != payload:
                raise HomeAssistantError("T2 palette readback mismatch")

    async def _write(self, payload: str) -> None:
        from zigpy.zcl import foundation

        if not XY_PAYLOAD.fullmatch(payload):
            raise _Failure("Expected exactly five uint16 XY structures")
        raw = bytes.fromhex("48" + payload)
        value, rest = foundation.TypeValue.deserialize(raw)
        if rest or value.serialize() != raw:
            raise HomeAssistantError("T2 palette encoding failed")
        self.validate()
        reply = await self.cluster.write_attributes_raw(
            [foundation.Attribute(attrid=0x0017, value=value)],
            manufacturer_code=AQARA_MANUFACTURER_CODE, timeout=3.5, retries=0,
        )
        if (
            not isinstance(reply, foundation.WriteAttributesResponseSchema)
            or len(reply.status_records) != 1
            or reply.status_records[0].status != foundation.Status.SUCCESS
            or reply.status_records[0].attrid is not None
        ):
            raise HomeAssistantError("T2 palette write not acknowledged")


class PaletteDiagnostic:
    """One integration-wide experiment at a time, plus the normal strip lock."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.path = Path(hass.config.path(".storage", f"{DOMAIN}.t2_palette.json"))
        self.lock = asyncio.Lock()
        self.checked = None

    async def handle(self, call: ServiceCall) -> dict[str, Any]:
        from ..zha_backend import ZHABackend

        entity = call.data["entity_id"]
        backend = _get_backend_for_entity(self.hass, entity)
        if not call.context.user_id or not isinstance(backend, ZHABackend):
            raise ServiceValidationError("Requires an administrator and a ZHA light")
        if self.lock.locked():
            raise ServiceValidationError("A T2 palette diagnostic is already running")
        ieee = backend._entity_to_ieee.get(entity)
        if ieee and (lock := backend._strip_locks.get(ieee)) and lock.locked():
            raise ServiceValidationError("T2 strip busy; no diagnostic queued")
        async with self.lock:
            try:
                async with backend._strip_operation(entity) as cluster:
                    target = _Target(backend, entity, cluster)
                    target.validate()
                    return await self._run(target, call)
            except _Failure:
                raise
            except Exception:
                raise HomeAssistantError(
                    "T2 palette operation failed; inspect recovery record before retrying"
                ) from None

    async def _run(self, target: _Target, call: ServiceCall) -> dict[str, Any]:
        mode = call.data["mode"]
        original = call.data["expected_original"]
        trial = _seahawks()
        binding = (
            ref(target.backend), ref(target.cluster), target.entity, target.ieee,
            original, call.context.user_id,
        )
        checked, self.checked = self.checked, None
        record = {"ieee": target.ieee, "original": original, "mode": mode, "trial": trial}
        if mode == "restore":
            try:
                pending = await self.hass.async_add_executor_job(_load, self.path)
                if pending not in (dict(record, mode="check"), dict(record, mode="seahawks")):
                    raise _Failure("Recovery record does not match the target and original")
                wrote = await _settle(self._restore(target, pending))
                return {"mode": mode, "restored": True, "wrote": wrote}
            except Exception:
                raise _Failure("Guarded restore not verified; check target and recovery record") from None

        if mode == "seahawks" and (
            not checked or checked[0] != binding or monotonic() >= checked[1]
        ):
            raise _Failure("Run a fresh check first for this original and strip")
        if original == trial:
            raise _Failure("Original already matches the trial")
        if await target.read() != original:
            raise _Failure("Original palette mismatch; no write attempted")
        try:
            await _settle(self.hass.async_add_executor_job(_save, self.path, record))
        except OSError:
            raise _Failure("Recovery record pending or unavailable; no write attempted") from None
        try:
            if await target.read() != original:
                raise _Failure("Palette changed during backup; no write attempted")
        except (Exception, asyncio.CancelledError):
            # Nothing dispatched yet. Do not leave authority to undo someone else's change.
            await _settle(self.hass.async_add_executor_job(self.path.unlink))
            raise
        if mode == "check":
            try:
                await _settle(target.write_verified(original))
                await _settle(self.hass.async_add_executor_job(self.path.unlink))
            except Exception:
                raise _Failure("Unchanged check failed; use guarded restore to reconcile") from None
            self.checked = (binding, monotonic() + 120)
            return {"mode": mode, "verified": True}

        verified = False
        try:
            await _settle(target.write_verified(trial))
            verified = True
            await asyncio.sleep(2)
        except Exception:
            raise _Failure("Trial not verified; original confirmed during cleanup") from None
        finally:
            try:
                await _settle(self._restore(target, record, uncertain=not verified))
            except Exception:
                _LOGGER.error("T2 palette restore not verified; manual recovery required")
                raise _Failure("Automatic restore not verified; recovery record retained") from None
        return {"mode": mode, "verified": True, "restored": True}

    async def _restore(
        self, target: _Target, record: dict[str, str], *, uncertain: bool = False
    ) -> bool:
        async with asyncio.timeout(12):
            current = await target.read()
            wrote = current != record["original"]
            if uncertain and not wrote:
                # The timed-out write could still arrive after this read. Keep the journal.
                raise _Failure("Trial delivery uncertain; guarded recovery required")
            if wrote:
                if record["mode"] != "seahawks" or current != record["trial"]:
                    raise _Failure("Refusing to overwrite a different palette")
                await target.write_verified(record["original"])
            await self.hass.async_add_executor_job(self.path.unlink)
            return wrote
