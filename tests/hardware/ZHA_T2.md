# Aqara LED Strip T2 on ZHA (experimental)

This implementation targets `lumi.models.4447_6212` and builds on [PR 128](https://github.com/absent42/Aqara-Advanced-Lighting/pull/128) at `a85f14696143f580f0be2e7a641bdb948c458e08`. Only offline tests have run for ZHA. The hardware results in [the converter notes](README.md) refer to Zigbee2MQTT, not this backend. A strip connected through Matter cannot use this Zigbee path.

## Reproduce

Use Python 3.14, uv and Node 22 in the checkout root. Provision dependencies once (requires a package index or a populated cache). The Bluetooth pin keeps the test plugin's `recover_adapter` fixture compatible. Do not install these test dependencies into a running Home Assistant environment.

```sh
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python -r requirements_test.txt \
  pytest-homeassistant==2026.12.3 habluetooth==9.0.0 \
  zha==2.5.2 zha-quirks==2.5.1 zigpy==2.5.2 \
  aiousbwatcher==1.1.2 serialx==1.15.1 aiohasupervisor==0.11.0 \
  universal-silabs-flasher==1.3.0 ha-silabs-firmware-client==0.4.0 \
  pygbl==1.2.0 paho-mqtt==2.1.0
uv pip check --python .venv/bin/python
```

Run offline, with no coordinator or running services. The second command includes the first suite.

```sh
.venv/bin/python -m pytest -q --disable-socket --allow-unix-socket tests/test_zha_t2_strip.py
.venv/bin/python -m pytest -q --disable-socket --allow-unix-socket tests
```

The tests resolve a synthetic zigpy device through the real quirk registry. They capture serialized requests at the endpoint and inject decoded synthetic responses. The action test uses the in-memory Home Assistant fixture. It does not test radio transport, transaction timing or a real device. The editor test checks the supported-entities API, not browser rendering. No new frontend build is required.

`tests/t2_oracle.mjs` runs the original converter's `execute` and encoder functions directly from `aqara_strip_t2_scene_test.mjs` in Node. It skips Z2M imports and registration, supplies a mask and captures the command bytes. It does not import Python or implement an alternative encoder. Tests compare all 11 effects at speeds 1, 23, 24 and 100, black and colored runs, descending order, 128 segments, and the 70/71-byte boundary. A 24-run frame must fail even before the byte budget check.

## Limits and confirmation

- The quirk targets endpoint 1 for `Aqara` and `LUMI`, cluster `0xFC0F`, manufacturer `0x115F`. A missing or incomplete quirk blocks support. The existing T2 editor uses the installed mask population count (1 to 128), not a guessed length. Sparse masks are treated as a count, matching the converter.
- Preview `0x0A` carries a long octet string (two-byte little-endian length). Attribute `0x0012` uses a short octet string. Only the corresponding reply `0x0B` or stop reply `0x0D` with status zero confirms success. Zigpy handles transaction matching. Commands request a 3.5 second timeout and no retries. The backend bounds each operation at 15 seconds after acquiring its per-strip lock.
- Each preview replaces the entire strip. Fill unspecified zones with black. The encoder rejects oversized scenes rather than splitting, truncating or approximating them. Use fewer adjacent color changes. Effects require 1 to 8 non-black colors. Independent live speed writes and effect segment masks are unsupported.
- Music uses the built-in microphone and five converter modes, without sensitivity writes. The service's default low sensitivity is a placeholder. Music enable and effect are read back. A preview first disables active music and verifies it. A later failure does not undo earlier successful writes. After a timeout or readback mismatch, check the actual device before retrying.

## Manual palette read

After separate approval for hardware testing, an administrator can use Developer Tools > Actions.
Replace the example with one registered ZHA T2 strip light. Use `data`, not a group or target.

```yaml
action: aqara_advanced_lighting.read_t2_palette
data:
  entity_id: light.example_strip
```

Request the response (use `response_variable: palette` in a script). Each call sends one
uncached Read Attributes request for `0x0017` on endpoint 1, server `0xFC0F`, manufacturer
`0x115F`, with no application retries. This bypasses the attribute-definition lookup that
can raise `KeyError: 23` before transmission. It neither registers the attribute nor writes,
starts effects, or polls.

`zcl_type` is the returned ZCL type as a decimal integer. `payload_hex` is the serialized
value alone, including length/count prefixes. For example, the **synthetic** type `65`
and payload `0200ff` reconstruct `41 02 00 ff`. This is a zigpy reserialization, not a
packet capture. Zigpy handles transaction matching and does not expose the original frame
header through this API. Only one successful matching record with a lossless typed
round-trip and at most 256 serialized value bytes is accepted. Supported forms are data,
integers, bitmaps, enums, octet strings, nested arrays/sets/bags and structures of supported
values. Text, floats, unknown types, malformed replies and timeouts fail without returning
raw data. Failure does not establish that the attribute is absent.

[Issue 33907](https://github.com/Koenkk/zigbee2mqtt/issues/33907) reports five XY pairs.
One reported hardware read returned type 72 (`0x48`), an array of five structures
(`0x4c`), each containing two little-endian uint16 values (`0x21`). That establishes
the shape for one device, not write support, color interpretation or firmware compatibility.

## Controlled palette write (offline tests only)

**Requires separate hardware approval.** Even `check` writes the device. Work attended,
with no competing controllers, effects or automations. Do not reload or restart during
the experiment. Keep the original read privately outside HA. HA may retain action inputs
in traces or history. Never publish recovery files or device identifiers.

1. Use the read action above. Stop unless the type is 72 and the payload has exactly
   five XY structures. Copy `payload_hex` unchanged, without the `48` type byte.
2. As an administrator, request a response in Developer Tools > Actions. Replace both
   placeholders. This operation rejects an absent user context and accepts no custom colors.

```yaml
action: aqara_advanced_lighting.test_t2_palette
data:
  entity_id: light.example_strip
  mode: check
  expected_original: "<original lowercase payload_hex>"
```

3. Require `mode: check` and `verified: true`. This rewrites the unchanged original once.
   Both check and trial compare fresh reads before and after saving the recovery record.
   Each write requires a successful Write Attributes Response and an exact uncached
   readback. Default responses do not count. No application retries or polling.
4. Only if separately authorized, repeat with `mode: seahawks` within 120 seconds,
   using the same administrator, light and original. The check is single-use and does
   not survive reload. The fixed sequence is navy `#002244`, green `#69BE28`, grey
   `#A5ACAF`, green, navy. The encoder uses sRGB D65 xy scaled by 65535, not brightness.
   It holds for two seconds after verification, then attempts guarded restoration even
   on errors or cancellation. Require `verified: true` and `restored: true`. This does
   not start music, change microphone state or activate a scene. A visible effect is
   not guaranteed. Read back independently before resuming normal use.

### Recovery and limits

The integration exclusively creates `.storage/aqara_advanced_lighting.t2_palette.json`
with private permissions and syncs and verifies it before writing. It stores the target
IEEE, operation, original and fixed test payload. A pending file prevents another test.
There are no startup writes. After a failure, crash or uncertain delivery, let outstanding
traffic settle and read the device. Use the same action with `mode: restore` and the
**original** saved input, not the current trial value. Only a matching local record and
strip qualify. If already original, the action clears the record without writing. Only a
pending trial whose current value exactly matches the test permits a restore write.
Check `restored: true` and `wrote`. A check-only record never authorizes a changed write.
If the file is damaged or values differ, stop for manual review. Do not force a retry.

An uninterrupted HA process shields in-flight writes and cleanup from caller cancellation.
Requests use 3.5-second timeouts; a write plus readback has an eight-second limit and
cleanup has a separate twelve-second limit. The two seconds are not a hard bound on
device state. Power loss, delayed delivery, a lost route, firmware rejection or failed
restore can leave the test palette active. Zigbee has no atomic compare-and-swap here:
another writer between read and write, or one setting identical bytes, cannot be detected.

## Hardware checklist (pending, requires separate approval)

1. Back up the instance and previous integration version. Save the existing controller configuration, automation references and pairing material privately. Confirm the vendor's Zigbee and Matter mode-switch and recovery instructions before changing anything. Changing mode may require a reset and recommissioning.
2. In a test environment, verify firmware, manufacturer, model, endpoint, applied quirk and normal light controls. This integration may reload ZHA during setup if quirks are missing. Plan for an interruption. Stop if the signature or cluster differs.
3. Compare the editor count with the physical strip. Use the [action examples](README.md) adjusted to the actual length. Check a two-color split, black zones, orientation, breathing at two speeds and stop. Record reply IDs, statuses and visible results separately.
4. Check sequential zone updates, stop and restore. Confirm an oversized pattern produces an error without a partial preview. Verify microphone enable, audible response, disable and the transition back to a scene. Check ordinary light controls and other devices afterward.
5. On unexpected behavior, stop testing. If responsive, stop the preview and disable music. Restore the previous integration and configuration, then verify normal controls. If transport changed, follow the vendor's recovery procedure to restore the original mode, recommission if necessary and repair automation targets. A software backup alone cannot reverse a radio mode change.
