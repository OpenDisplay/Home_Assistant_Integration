# BG22 firmware 3 move — Implementation Plan (revision 2, on py-opendisplay 8.10.0)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A 2.x display whose chip the latest Firmware_Unified release can move over Bluetooth (today: EFR32BG22) is offered that release in its update entity, with a warning; installing it moves the display with the library's `update()` and reloads, so the existing drive-data repair appears.

**Architecture:** Revision 1 kept the move logic in `update.py`; py-opendisplay 8.10.0 (PR #305) now provides it: `plan_move`, `ReleaseManifest.move_from_2x`, `ReleaseDownloader(fetch=, store=False)`, and `update()` on a 2.x BG22. `update.py` keeps only HA policy: who is offered (2.x, a move exists, the plan is not blocked), the warning, the repo it follows, the install around `update()`, and the reload. `repairs.py` is unchanged.

**Tech Stack:** HA custom integration (Python 3.14, pytest-homeassistant), py-opendisplay 8.10.0.

**Spec:** `docs/superpowers/specs/2026-12-07-bg22-firmware-3-move-design.md` (its "BG22 only" wording is superseded: the chip comes from the manifest's `ble-ota-from-2x` flow, user-approved 2026-12-07).

## Global Constraints

- Offered only to a display on firmware major 2 (with or without a key; user, 2026-12-07), whose chip `manifest.move_from_2x(ic_type)` returns a board for, and whose `plan_move(config, db, firmware=<release>)` is needed and not blocked; the release's major must be 3.
- Otherwise the entity follows its 2.x repo exactly as today.
- The release summary is `_move_summary(panel_name)`, ≤ 255 characters (copy unchanged from revision 1).
- `repairs.py` unchanged; after a successful move the entry reloads.
- Requirements: `manifest.json` `py-opendisplay[silabs-ota]>=8.10.0,<9`; `pyproject.toml` `==8.10.0`; `uv lock`.
- Tests: `scripts/test` and `scripts/test --min-ha`; lint `scripts/lint`. Conventional Commits, named files only.

## Review Focus

1. The manifest is fetched once per release tag, not on every poll. Task 2 test.
2. The panel database load is blocking: executor only, once per release tag. Task 2 test.
3. A release whose manifest has no move for the chip, or whose move file fails the SHA-256 check, offers nothing / refuses the install and flashes nothing. Tasks 2 and 3 tests.
4. `update()` returning WAITING_IN_BOOTLOADER or NOT_UPDATED: the install raises `firmware_update_failed` with the result's detail, no reload. Task 3 test.
5. Another major (latest 4.0.0 on a 2.x display) is still refused at install. Task 3 test.

---

### Task 1: Library 8.10.0, and the move decision on library calls

**Files:** Modify `custom_components/opendisplay/manifest.json`, `pyproject.toml`, `uv.lock`, `custom_components/opendisplay/update.py` (the helpers from revision 1's Task 1), `tests/test_update_move.py`.

**Interfaces — produces (module-level in `update.py`):**
- `_move_candidate(firmware: FirmwareVersion) -> bool` — `firmware["major"] == 2` (the chip check moves to the manifest; displays with a key are included).
- `_move_panel_name(config: GlobalConfig, firmware: FirmwareVersion) -> str | None` — blocking: `plan_move(config, PanelDatabase.load(), firmware=firmware)`; the entry's name when needed, not blocked, entry set.
- `_move_summary(panel_name: str) -> str` — unchanged.
- Remove `_move_plan` and `_MOVED_FIRMWARE` (now `plan_move`).

- [ ] Steps: bump the three requirement files (`uv lock --refresh-package py-opendisplay`); adapt the Task 1 tests (candidate without IC type; `_move_panel_name(fixture, 3.3.2)` is `"EP154YR_200x200"`; panel `0x0001` → None); watch them fail; change the helpers; `scripts/test tests/test_update_move.py`; commit `feat: decide the firmware 3 move with py-opendisplay's plan_move`.

### Task 2: The offer

**Files:** `update.py` (`__init__`, `version_is_newer`, `async_update`), `tests/test_update_move.py`, `tests/test_update_v3.py`. Start from stash `task2-wip` (its tests and `version_is_newer`/`async_update` changes), reworked as below.

**Interfaces — produces:** `self._move_panel: str | None` and `self._move_file: str | None` (set per release tag), `async def _async_release(self, tag: str) -> ReleaseDownloader` (one per tag, `fetch=` the HA aiohttp session's GET returning bytes, `store=False`, kept on the entity).

Behaviour: for a candidate (`_move_candidate(runtime.firmware)`), `async_update` asks Firmware_Unified's latest release; if its major is 3, it loads that tag's manifest (once per tag), takes `board = manifest.move_from_2x(ic_type)`, and plans `_move_panel_name(config, firmware=<tag parsed>)` in the executor (once per tag). Offer = board and panel name: `_firmware_repo = UNIFIED`, latest = tag, summary + notes as in revision 1. No offer → follow the 2.x repo as today.

- [ ] Steps: tests from the stash adapted (offer; notes start with the warning; no preset → Silabs; a display with a key is offered too; manifest without a move for the chip → no offer; manifest and plan loaded once across two polls); watch them fail; implement; `scripts/test tests/test_update.py tests/test_update_v3.py tests/test_update_move.py`; commit `feat: offer firmware 3 to 2.x displays the release can move`.

### Task 3: Install with the library's `update()`

**Files:** `update.py` (`async_install`), `README.md` (firmware update section), `tests/test_update_move.py`.

Behaviour for a move tag: keep the sleep check; `image = await (await self._async_release(tag)).fetch(self._move_file)` (`DownloadError` → `firmware_release_unusable`); under `ble_connection(...)` and the existing deadline, `async with connect(address=..., ble_device=..., key_store=EntryKeyStore(...)) as device: result = await firmware_update(device, image, on_progress=..., find_device=...)`; UPDATED → `async_schedule_reload`; otherwise `firmware_update_failed` with `result.detail`. Other majors still raise `firmware_other_major`.

- [ ] Steps: tests (the move installs through `update()` with the `.gbl` from the manifest and reloads; SHA mismatch refused, nothing flashed; WAITING_IN_BOOTLOADER → error with detail, no reload; latest 4.0.0 refused); watch them fail; implement; README paragraph (as revision 1); `scripts/test && scripts/test --min-ha && scripts/lint`; commit `feat: install the firmware 3 move with py-opendisplay's update()`.

### Task 4: existing install paths on library calls (included by the user)

`_async_install_unified` takes its image from `ReleaseDownloader.fetch` (drop HA's manifest/SHA code); the 2.x BG22 patch install uses `connect()` + `update()`, and its "already in the AppLoader" recovery `flash_apploader()`. Existing tests keep passing; behaviour unchanged.

### Task 5: Hardware, through the dev HA's ESPHome proxy (with the user)

OD1F9BE2 back on 2.3.0 with a 2.x config (proxy downgrade as on 2026-12-07); add it to the dev HA; offer with warning → install → reload → repair → fix → four-colour image correct. Then once more with a 2.x key on the display (set on OD1F9BE2 after its downgrade, or OD1F9C04): the move must reconnect with the same key and the repair must work; if it fails, restore the no-key rule before the PR. The repair's config read-back through the proxy may hit the ~16-chunk notification loss; record what happens.
