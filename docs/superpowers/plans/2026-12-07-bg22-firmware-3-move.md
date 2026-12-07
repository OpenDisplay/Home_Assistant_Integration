# BG22 firmware 3 move — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A 2.x EFR32BG22 display's update entity offers the latest Firmware_Unified release, warns that it is a move to firmware 3, installs it over the AppLoader, and reloads so the existing drive-data repair appears.

**Architecture:** Private helpers in `update.py` decide, without a connection, whether a display may be offered the move (BG22, firmware 2.x, no stored key, migration plan from the cached config not blocked) and writes the warning text. The entity watches Firmware_Unified instead of Firmware_Silabs, lets that one cross-major update through, takes the `.gbl` from the release manifest's `ble-ota-from-2x` flow, flashes it with the existing AppLoader code, and schedules a reload. `repairs.py` (PR #173) is unchanged and does the rest.

**Tech Stack:** Home Assistant custom integration (Python 3.14, pytest-homeassistant), py-opendisplay 8.9.2 (`build_profile`, `plan_migration`, `PanelDatabase`, `ReleaseManifest`, `perform_silabs_ota`).

**Spec:** `docs/superpowers/specs/2026-12-07-bg22-firmware-3-move-design.md`

## Global Constraints

- Only `ICType.EFR32BG22` displays on firmware major 2 get the offer; the offered release must have major 3.
- No offer when the migration plan for the cached config is blocked; the display then keeps following its 2.x repo exactly as today.
- No offer for a display with a stored encryption key (entry data `CONF_ENCRYPTION_KEY`). This settles the spec's open encrypted-display item for this piece; supporting them is later work after a hardware test.
- `repairs.py` is not changed.
- The release summary is at most 255 characters (HA's limit).
- py-opendisplay stays `>=8.9.2,<9`; no library change is needed.
- Tests: `scripts/test` (latest HA) and `scripts/test --min-ha`; lint: `scripts/lint`. CI runs `ruff check .` and `ruff format --check .`.
- Commits follow Conventional Commits; never `git add -A`/`.`, stage named files.

## Review Focus

1. A display set up from cache (asleep at HA start) has `device_config` from the cache: the offer must be decided from that, with no connection. Covered by Task 1 (pure function) and Task 2 (entity uses runtime data only).
2. The panel database load is blocking file I/O: it must run in the executor, once per entity, never in the event loop. Task 2 test patches the loader and asserts one call.
3. A release whose manifest lacks a `ble-ota-from-2x` file for the BG22 board, or whose `.gbl` fails the SHA-256 check, must refuse with `firmware_release_unusable` and flash nothing. Task 3 tests both.
4. A failed flash must not schedule the reload, and must leave the entity reporting 2.x. Task 3 test.
5. HA's own install action bypasses `version_is_newer`; the install-time major guard must still refuse a major other than the offered move (e.g. latest 4.0.0 on a 2.x display). Task 3 test.

---

### Task 1: Decide the offer without a connection

**Files:**
- Modify: `custom_components/opendisplay/update.py` (module-level helpers, next to `_same_major`)
- Create: `tests/fixtures/bg22_2x_config.json`
- Test: `tests/test_update_move.py`

**Interfaces:**
- Produces (module-level in `update.py`):
  - `_MOVE_MAJOR: Final = 3`
  - `def _move_candidate(ic_type: int, firmware: FirmwareVersion, encrypted: bool) -> bool` — `ic_type == ICType.EFR32BG22 and firmware["major"] == 2 and not encrypted`.
  - `def _move_plan(config: GlobalConfig, db: PanelDatabase) -> MigrationPlan` — the plan for the profile the display will have on firmware 3: `build_profile(FirmwareVersion(major=3, minor=0, patch=0, sha=""), config, None)`, then `plan_migration(config, profile, db)`.
  - `def _move_panel_name(config: GlobalConfig) -> str | None` — loads `PanelDatabase.load()` (blocking; callers run it in the executor), returns `plan.entry.name` when `plan.needed and not plan.blocked and plan.entry is not None`, else `None`.
  - `def _move_summary(panel_name: str) -> str` — the fixed copy below, ≤ 255 characters.

Copy for `_move_summary` (exact):

```
This moves the display to firmware 3. Afterwards it stays blank until you confirm the repair "cannot draw its panel" under Settings → Repairs, which adds the drive data for its panel ({panel_name}).
```

- [ ] **Step 1: Create the fixture** from the real 2.3.0 config of OD1F9BE2 (BG22, panel GDEM0154F51H 0x0038), without secrets:

```bash
cd ~/Developer/OpenDisplay/py-opendisplay && uv run python -c "
import json
from opendisplay.models.config_json import config_from_json, config_to_json
from opendisplay.setup.configure import strip_secrets
c = strip_secrets(config_from_json(json.load(open('scratch/bg22-test/OD1F9BE2-2x.json'))))
json.dump(config_to_json(c), open('$HOME/Developer/Home_Assistant/custom_integrations/opendisplay/tests/fixtures/bg22_2x_config.json', 'w'), indent=2)"
```

Expected: the file exists and `grep -c findmy tests/fixtures/bg22_2x_config.json` prints 0 (or the key is present with no key material — check by eye).

- [ ] **Step 2: Write the failing tests** in `tests/test_update_move.py` (load the fixture with `config_from_json`):
  - `test_a_2x_bg22_without_a_key_is_a_candidate`: `_move_candidate(ICType.EFR32BG22, V2, encrypted=False) is True`.
  - `test_other_chips_majors_and_encrypted_displays_are_not` (parametrize): `(ICType.NRF52840, V2, False)`, `(ICType.EFR32BG22, V3, False)`, `(ICType.EFR32BG22, V2, True)` → all `False`.
  - `test_the_fixture_panel_has_a_preset`: `_move_panel_name(fixture) == plan.entry.name` and that name contains `"0154"` or the database's name for 0x0038 (assert `_move_plan(fixture, PanelDatabase.load()).blocked is False` and `.needed is True`).
  - `test_an_unknown_panel_gets_no_offer`: fixture with `displays[0].panel_ic_type = 0` → `_move_panel_name(...) is None`.
  - `test_the_summary_fits`: `len(_move_summary("x" * 40)) <= 255` and `"GDEM0154F51H" in _move_summary("GDEM0154F51H")`.

- [ ] **Step 3: Run them to verify they fail**

Run: `scripts/test tests/test_update_move.py -v`
Expected: FAIL, `ImportError: cannot import name '_move_candidate'`

- [ ] **Step 4: Implement the helpers in `update.py`** with the signatures above.

- [ ] **Step 5: Run them to verify they pass**

Run: `scripts/test tests/test_update_move.py -v`
Expected: 7 passed. If `test_the_fixture_panel_has_a_preset` fails because the plan is blocked, stop and report the plan's `reason`: it means planning a 2.x config with a 3.x profile does not work as the spec assumes.

- [ ] **Step 6: Commit**

```bash
git add custom_components/opendisplay/update.py tests/test_update_move.py tests/fixtures/bg22_2x_config.json
git commit -m "feat: decide whether a 2.x BG22 display can move to firmware 3"
```

### Task 2: Offer the move in the update entity

**Files:**
- Modify: `custom_components/opendisplay/update.py` (`__init__`, `version_is_newer`, `async_added_to_hass`, `async_update`)
- Modify: `tests/test_update_v3.py` (replace `test_a_2x_display_is_never_offered_3x`)
- Test: `tests/test_update_move.py`

**Interfaces:**
- Consumes: `_move_candidate`, `_move_panel_name`, `_move_summary`, `_MOVE_MAJOR` (Task 1).
- Produces on `OpenDisplayFirmwareUpdateEntity`: `self._move_panel: str | None` — set in `async_added_to_hass` (before the first `async_update`) to `await hass.async_add_executor_job(_move_panel_name, runtime.device_config)` when `_move_candidate(ic_type, firmware, _get_encryption_key(entry) is not None)`, else `None`. When it is not `None`, `self._firmware_repo = _UNIFIED_REPO`.

Behaviour:
- `version_is_newer(latest, installed)`: unchanged, except it also returns `super().version_is_newer(...)` when `self._move_panel is not None` and `AwesomeVersion(latest).major == _MOVE_MAJOR`.
- `async_update`: when `self._move_panel is not None` and the fetched tag's major is `_MOVE_MAJOR`, set `_attr_release_summary = _move_summary(self._move_panel)` and `_attr_release_notes = summary + "\n\n" + body`; otherwise `_attr_release_summary = None`.

- [ ] **Step 1: Add the failing tests** to `tests/test_update_move.py` (reuse the `setup_seen` / `platforms` fixture pattern of `tests/test_update_v3.py`; `firmware_version` = 2.3.0; `device_config` = the Task 1 fixture; mock `UNIFIED_LATEST` with `tag_name "3.3.2"`; patch `custom_components.opendisplay.update._move_panel_name` to return `"GDEM0154F51H"` unless stated):
  - `test_a_2x_bg22_is_offered_firmware_3`: state `"on"`, `ATTR_LATEST_VERSION == "3.3.2"`, `release_url` ends with `Firmware_Unified/releases/tag/3.3.2`, `ATTR_RELEASE_SUMMARY == _move_summary("GDEM0154F51H")`, `INSTALL` in supported features.
  - `test_the_release_notes_start_with_the_warning`: `async_release_notes()` (via `update/release_notes` websocket or the entity) starts with the summary.
  - `test_no_offer_without_a_preset`: `_move_panel_name` returns `None` → the entity requests the Silabs `GITHUB_LATEST` URL, not Unified; state `"off"` with Silabs latest `"v2.3.0"`; no release summary.
  - `test_no_offer_for_an_encrypted_display`: with `mock_encrypted_config_entry` → `_move_panel_name` patch not called; follows Silabs.
  - `test_the_panel_database_is_loaded_once`: after setup plus two `async_update_entity` calls, the `_move_panel_name` patch has `call_count == 1`.
- In `tests/test_update_v3.py`, replace `test_a_2x_display_is_never_offered_3x` with `test_a_2x_bg22_without_a_preset_is_not_offered_3x` (same body, `_move_panel_name` patched to `None`).

- [ ] **Step 2: Run them to verify they fail**

Run: `scripts/test tests/test_update_move.py tests/test_update_v3.py -v`
Expected: the new offer tests FAIL (state `"off"`, Silabs URL requested).

- [ ] **Step 3: Implement** the behaviour above in `update.py`.

- [ ] **Step 4: Run the update tests**

Run: `scripts/test tests/test_update.py tests/test_update_v3.py tests/test_update_move.py -v`
Expected: all pass, including the unchanged 2.x and 3.x tests.

- [ ] **Step 5: Commit**

```bash
git add custom_components/opendisplay/update.py tests/test_update_move.py tests/test_update_v3.py
git commit -m "feat: offer firmware 3 to 2.x BG22 displays with a warning"
```

### Task 3: Install the move and hand over to the repair

**Files:**
- Modify: `custom_components/opendisplay/update.py` (`async_install`, `_async_install_unified`, the 2.x AppLoader block)
- Modify: `README.md` (the firmware update section)
- Test: `tests/test_update_move.py`

**Interfaces:**
- Consumes: `self._move_panel`, `_MOVE_MAJOR` (Tasks 1–2).
- Produces (private, in `update.py`):
  - `async def _download_from_manifest(self, tag: str, file_of: Callable[[ReleaseManifest], str | None], missing: str) -> bytes` — the manifest download, `file_of` lookup, artefact lookup and SHA-256 check now inline in `_async_install_unified`, raising `_ReleaseUnusableError(tag, missing)` when `file_of` returns `None`. `_async_install_unified` calls it with `lambda m: m.ble_ota_file(board)`.
  - `async def _async_flash_apploader(self, tag: str, image: bytes) -> None` — the existing 2.x block from `ble_device = async_ble_device_from_address(...)` through the `finally:` that clears progress, unchanged in behaviour, now taking the image instead of downloading it. The 2.x path becomes download → `_async_flash_apploader`.
  - The move's file: `lambda m: next((b.from_2x_files[0] for b in m.boards_for_chip("efr32bg22") if b.from_2x_files), None)`.

Behaviour of `async_install` for a move (`self._move_panel is not None` and the tag's major is `_MOVE_MAJOR`): skip the `_same_major` refusal; keep the sleep check; image from `_download_from_manifest(..., missing="it has no first move from 2.x for this display")`; `_async_flash_apploader(tag, image)`; on success `self.hass.config_entries.async_schedule_reload(self._entry.entry_id)`. Any other major still raises `firmware_other_major`.

- [ ] **Step 1: Write the failing tests** in `tests/test_update_move.py` (manifest like `_manifest()` in `test_update_v3.py` but with a board `{"board": "bg22", "chip": "efr32bg22", "flows": {"ble-ota": {...}, "ble-ota-from-2x": {"files": ["opendisplay-bg22-ota.gbl"], "protocol": "silabs-apploader"}}}` and its artefact; patch `perform_silabs_ota` and `OpenDisplayDevice` as `tests/test_update.py`'s `mock_ota` does; patch `hass.config_entries.async_schedule_reload`):
  - `test_install_flashes_the_2x_move_file_and_reloads`: `perform_silabs_ota` awaited with the `.gbl` bytes; `async_schedule_reload` called once with the entry id.
  - `test_a_release_without_a_2x_move_is_refused`: board has no `ble-ota-from-2x` → `HomeAssistantError` with `translation_key == "firmware_release_unusable"`; OTA not awaited; no reload.
  - `test_a_file_that_fails_the_checksum_is_refused`: download returns other bytes → same error; OTA not awaited.
  - `test_a_failed_flash_does_not_reload`: `perform_silabs_ota` raises `OTAError` → `HomeAssistantError`; no reload; `ATTR_INSTALLED_VERSION == "2.3.0"`.
  - `test_another_major_is_still_refused`: Unified latest `"4.0.0"` → install raises `firmware_other_major`.

- [ ] **Step 2: Run them to verify they fail**

Run: `scripts/test tests/test_update_move.py -v`
Expected: the five new tests FAIL (install refused with `firmware_other_major`).

- [ ] **Step 3: Implement** the two helpers and the move branch of `async_install`.

- [ ] **Step 4: Update `README.md`**: in the firmware update section, one paragraph: a BG22 display on firmware 2.x is offered firmware 3 when its panel has drive data; the update shows a warning; afterwards confirm the repair "cannot draw its panel" (Settings → Repairs) to add the drive data; displays with an encryption key are not offered the move yet.

- [ ] **Step 5: Run the whole suite and lint**

Run: `scripts/test && scripts/test --min-ha && scripts/lint && git diff --stat`
Expected: both test runs pass; lint leaves no changes beyond the task's files.

- [ ] **Step 6: Commit**

```bash
git add custom_components/opendisplay/update.py tests/test_update_move.py README.md
git commit -m "feat: install the firmware 3 move on BG22 and hand over to the repair"
```

### Task 4: Hardware check through a Bluetooth proxy (manual, with the user)

**Files:** none (results go into the PR description).

- [ ] **Step 1:** Load this branch in the dev HA (its released py-opendisplay 8.9.2 requirement suffices; no local library). The dev instance has an ESPHome Bluetooth proxy (added 2026-12-07): keep the tag next to it so HA reaches it through the proxy, not through the Mac's own Bluetooth (macOS cannot run the AppLoader OTA).
- [ ] **Step 2:** Prepare a 2.x BG22 without a key: OD1F9C04 (2.2.1), or OD1F9BE2 put back on 2.3.0 with Simplicity Connect (Partial OTA, `opendisplay-bg22-v2.3.0.gbl`) and a 2.x config written. Add it to HA.
- [ ] **Step 3:** Expected: the update entity shows 3.3.2 with the warning summary. Install. Expected: progress, then the entry reloads, firmware shows 3.3.2, and the repair "… cannot draw its panel" appears.
- [ ] **Step 4:** Fix the repair (confirm the untested step if asked). Expected: issue gone; `opendisplay.drawcustom` with a four-colour test image draws correctly on glass.
- [ ] **Step 5:** Record each step's result in a table for the PR description, as PR #173 did.
