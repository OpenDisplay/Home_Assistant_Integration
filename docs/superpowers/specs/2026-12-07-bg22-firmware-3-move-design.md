# Offer the firmware 3 move to 2.x BG22 displays

Date: 2026-12-07. Status: approved design, not yet planned.

## Why

A Home Assistant user with a Silicon Labs (EFR32BG22) display on Firmware_Silabs 2.x cannot
move to firmware 3 from Home Assistant today. Outside it the move needs a phone app (Simplicity
Connect) plus the website Toolbox in its edit mode, which end users do not find on their own
(Discord, 2026-12-07). Home Assistant can already flash a BG22 over a Bluetooth proxy, and since
4.0.0 it repairs a 3.x display that has no drive data (PR #173). The only thing missing is the
offer.

## What changes

- **The update entity of a 2.x BG22 offers the latest Firmware_Unified release** as an ordinary
  update, installed with `opendisplay-bg22-ota.gbl` over the AppLoader (the manifest's
  `ble-ota-from-2x` flow).
- **It warns before the install.** For a 2.x → 3.x move, the release summary (shown above
  Install) and the start of the release notes say: this is a move to firmware 3; afterwards the
  display stays blank until you confirm the repair "<name> cannot draw its panel", which adds
  the drive data for its panel (<panel name>).
- **After the install the existing repair takes over** (repairs.py, PR #173): it names the
  panel, asks again for presets not yet watched on glass (`equivalent`), saves a backup and
  writes the drive data. No change to it is planned; this work is its first real BG22 run.
- **Only when the panel can be migrated.** The offer is made only if the migration plan for the
  cached config is not blocked. A display whose panel has no preset keeps seeing only 2.x
  releases. The panel name in the warning comes from the same plan.

## Goals, non-goals, anti-goals

- Goal: a 2.x BG22 user goes to firmware 3 in Home Assistant alone, with a panel that draws.
- Non-goal: ESP32 and nRF52840 (their move needs USB), 2.x nRF52811 (Firmware_NRF), and any
  change to the repair flow.
- Anti-goal: an update that leaves a display blank with no way back in Home Assistant. Hence
  the blocked-plan check, and no silent drive-data write after install.

## Approaches considered

- **A. Ordinary update plus warning, repair afterwards: chosen** (user, 2026-12-07) as the
  cleanest: it reuses the update entity and the repair as they are.
- B. A separate guided "move to firmware 3" repair that installs and migrates in one flow, the
  update entity staying on 2.x. Keeps an explicit step but duplicates the install path.
- C. Like A, but the install writes the drive data itself. Removes the repair's confirmation,
  against the earlier decision that HA surfaces such changes rather than writing them.

## Constraints and facts

- `update.py` today: 2.x watches `firmware_release_repo(ic_type)` (Firmware_Silabs) and installs
  BG22 with `perform_silabs_ota`; 3.x watches Firmware_Unified and installs through the
  library's `update()` once the display reports its board. `version_is_newer` refuses another
  major (`_same_major`); that rule is lifted only for the BG22 2.x → 3.x case.
- Firmware_Silabs is frozen at 2.3.0; for these displays "latest" is the newest Firmware_Unified
  release.
- BG22 has no rollback slot. The config survives the OTA (verified on a real 2.3.0 → 3.3.2 move,
  OD1F9BE2, 2026-12-07, with Simplicity Connect + Toolbox).
- macOS cannot run the AppLoader OTA (CoreBluetooth returns the cached app GATT table), so
  hardware tests go through an ESPHome Bluetooth proxy.

## Left to the builder

- Planning from the cached config: `opendisplay.panels.plan_migration(config, profile, db)`
  works without a connection, but a 2.x profile has no firmware target, which the planner
  treats specially. Use what `opendisplay migrate --dry-run` / `prepare_v3_upgrade` do for a 2.x
  BG22.
- Where the warning text lives (strings/translations) and its exact wording within the
  summary's length limit.
- **Encrypted 2.x displays (open, check before shipping):** the key carries over the OTA, and the
  integration's key store replaces a 2.x key on the first 3.x connection (SECURITY_V2 § 10.5).
  Confirm that path works through the install → reload → repair sequence, or exclude encrypted
  displays from the offer and say so.

## Test plan

- Unit: the offer appears for a 2.x BG22 with a plannable panel, not for a blocked one, not for
  other chips; the warning is present for the cross-major case only; install picks the `.gbl`.
- Hardware, through an ESPHome Bluetooth proxy: a BG22 on 2.x (OD1F9C04 on 2.2.1, or OD1F9BE2
  put back on 2.3.0 with Simplicity Connect): update offered with the warning → install → repair
  raised → fix → image correct on glass. Then once with an encrypted 2.x display.
