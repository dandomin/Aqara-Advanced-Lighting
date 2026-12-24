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

## Hardware checklist (pending, requires separate approval)

1. Back up the instance and previous integration version. Save the existing controller configuration, automation references and pairing material privately. Confirm the vendor's Zigbee and Matter mode-switch and recovery instructions before changing anything. Changing mode may require a reset and recommissioning.
2. In a test environment, verify firmware, manufacturer, model, endpoint, applied quirk and normal light controls. This integration may reload ZHA during setup if quirks are missing. Plan for an interruption. Stop if the signature or cluster differs.
3. Compare the editor count with the physical strip. Use the [action examples](README.md) adjusted to the actual length. Check a two-color split, black zones, orientation, breathing at two speeds and stop. Record reply IDs, statuses and visible results separately.
4. Check sequential zone updates, stop and restore. Confirm an oversized pattern produces an error without a partial preview. Verify microphone enable, audible response, disable and the transition back to a scene. Check ordinary light controls and other devices afterward.
5. On unexpected behavior, stop testing. If responsive, stop the preview and disable music. Restore the previous integration and configuration, then verify normal controls. If transport changed, follow the vendor's recovery procedure to restore the original mode, recommission if necessary and repair automation targets. A software backup alone cannot reverse a radio mode change.
