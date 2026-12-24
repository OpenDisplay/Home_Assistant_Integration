# Changelog

## [4.4.0](https://github.com/OpenDisplay/Home_Assistant_Integration/compare/4.3.0...4.4.0) (2026-12-24)


### Features

* draw icons from other icon sets in drawcustom ([6662a0c](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/6662a0cc007727ea3d8e5bc664f9fe6c48d11916))


### Bug Fixes

* require odl-renderer 0.5.18 so icons are drawn without anti-aliasing ([7c75fc2](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/7c75fc28e589e1d3d9fc0e1649a55569117de9ac))

## [4.3.0](https://github.com/OpenDisplay/Home_Assistant_Integration/compare/4.2.0...4.3.0) (2026-12-10)


### Features

* keep a display's settings when it moves to firmware 3 over USB ([ce939ef](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/ce939effeafa45a834e4b0af47ce0e9ca18fc835))
* move a 2.x ESP32 display to firmware 3 over USB ([cbef7f3](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/cbef7f3e76daee0b547a927617b71410fc7e339c))
* move a 2.x nRF52840 display to firmware 3 over USB ([98a99e6](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/98a99e639328dd8db5cc651039e409d28c514400))
* restore a display's settings after a move over USB lost them ([c7b4e0e](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/c7b4e0e8950eb05cfb665e352534b407c5b1aed7))


### Bug Fixes

* let a display draw at once after its settings are restored ([b9298e1](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/b9298e1cdeae44ab2bd108148ca1dd3c2b4ab50f))
* offer the USB move to firmware 3 when the config has drive data ([b9ad6bb](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/b9ad6bb3dc56150f5ca43ae392d972e374e3683d))
* require py-opendisplay 8.14.1 for USB moves through an ESPHome proxy ([48df948](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/48df948a0484f1054ce01fb2e6dfa8aa2a34b3ad))
* set up a display without a config instead of crashing ([ae2ce95](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/ae2ce956c614f433ef4916c34ab1a2aa19a380df))

## [4.2.0](https://github.com/OpenDisplay/Home_Assistant_Integration/compare/4.1.1...4.2.0) (2026-12-09)


### Features

* draw in a display's drive modes, chosen per device or per call ([a82cee0](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/a82cee0da5b9b0d9a934f364be5e192a8165780f))


### Bug Fixes

* stop the firmware update entity failing after an install ([d856016](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/d8560164f87ff9d6f9dd025e7671347535ade6ef))
* translate every drawcustom option and move service text out of services.yaml ([21cd63d](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/21cd63dbdff170a89048ff87472eab13bce49f62))

## [4.1.1](https://github.com/OpenDisplay/Home_Assistant_Integration/compare/4.1.0...4.1.1) (2026-12-08)


### Bug Fixes

* **deps:** py-opendisplay 8.10.2, which updates claimed nRF displays through a proxy ([a1bcbbb](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/a1bcbbb5da552479b26dfb2dd216247cda8be30b)), closes [#196](https://github.com/OpenDisplay/Home_Assistant_Integration/issues/196)
* stop reading a display's config before every upload ([ac32812](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/ac3281252ced2f10902cca826e70fe58fa207d36)), closes [#206](https://github.com/OpenDisplay/Home_Assistant_Integration/issues/206)

## [4.1.0](https://github.com/OpenDisplay/Home_Assistant_Integration/compare/4.0.1...4.1.0) (2026-12-07)


### Features

* decide the firmware 3 move with py-opendisplay's plan_move ([76956e7](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/76956e75c4965c4478db62b80e173100be8cd15d))
* decide whether a 2.x BG22 display can move to firmware 3 ([74d953c](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/74d953c1748646ff6da2526ac55303a70486841b))
* install the firmware 3 move with py-opendisplay's update() ([b2938c5](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/b2938c5f33a37e1464f637c736e7b4c81b618e9c))
* offer firmware 3 to 2.x displays the release can move ([2d0c3cd](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/2d0c3cdf359e8aa1836cdc1bf63960d867b44450))
* show the firmware 3 move warning as a warning box ([bf025ae](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/bf025ae7b85b0f818b3e3db83c0d982b70b91905))


### Bug Fixes

* **deps:** py-opendisplay 8.10.1, which reads a config again when a chunk is lost ([2d241ee](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/2d241eeed721c91548a4b54d268700c16fce7553))
* keep the update entity when a release download times out; say that a moved key is replaced ([edbd504](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/edbd504ad9b4da06a2318b47226cb54ae6f1dd95))

## [4.0.1](https://github.com/OpenDisplay/Home_Assistant_Integration/compare/4.0.0...4.0.1) (2026-12-06)


### Bug Fixes

* **deps:** bump odl-renderer to 0.5.17 ([22d85bf](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/22d85bf05fafc202baed37c1b4c4d88cfd62d17f))
* **deps:** bump py-opendisplay to 8.9.1 ([46ae377](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/46ae3779e530399b6181c20b78730a36e3a3db7d))
* **deps:** bump py-opendisplay to 8.9.2 ([0ccd0fa](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/0ccd0fafabc8ab5cebd1319cce401de3c3d47d97))
* **deps:** declare epaper-dithering and cap py-opendisplay below 9 ([6f4075c](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/6f4075cf103019819e52cbcfce35d3dec916185b))
* keep button entities when set up from a cache written before 4.0.0 ([de71cfa](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/de71cfab11f68fc01e93194839523079a9553f4f))

## [4.0.0](https://github.com/OpenDisplay/Home_Assistant_Integration/compare/3.2.0...4.0.0) (2026-12-04)


### ⚠ BREAKING CHANGES

* drawcustom's dither field accepts only names (none, burkes, ordered, ...); numeric values fail validation.

### Features

* move to py-opendisplay 8 and drop numeric dither values ([a784528](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/a784528e25cf8b02da9153dd3adcc1cb199f482e))
* report button presses as press_start and press_end ([65372d6](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/65372d6f4c89685728f7aab087bc77b49f901d18))
* require Home Assistant 2026.11.0 or newer ([33774a8](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/33774a820d908957826760769116f93f4b8be6b7))
* **services:** offer device upload for the upload_image action ([2a5fdbb](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/2a5fdbb6dec823e53a869bfc1c808fa77365c47c))
* show the dithered frame on the display content image ([7e5a782](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/7e5a7823d574cda50ad70d571369ab503026726a))
* update firmware 3.x displays from Firmware_Unified, never across a major version ([6864649](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/6864649786589ba734b0baff31de31a577e7fa1d))
* update firmware 3.x displays, ESP32 included, by the board they report ([bab0176](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/bab0176680d4c5efac81aac047b3d29cd0034918))
* use measured palettes by default for drawcustom ([b44f927](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/b44f927f3cb5f5e1484dad448687adac5769be35))


### Bug Fixes

* accept any odl-renderer 0.5.x from 0.5.15 so OpenEPaperLink can be installed alongside ([fc2282a](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/fc2282a1f0b71435b649aa0b4b22bf53fe06aabe))
* offer no firmware update for displays on third-party firmware ([3d63a6d](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/3d63a6d5a55ad98a82588f22282cf7254573d605))
* redact the FindMy config from diagnostics and require py-opendisplay 8.2.0 ([9b084dd](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/9b084dd41876391dc57c682517d67eadbdc959dc))
* require py-opendisplay 8.1.0 for preview_image ([3494429](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/3494429adfb332d0d8b72092e4be3d775a71107b))
* require py-opendisplay 8.5.0 so firmware 3.2 keeps dual-controller Spectra displays drawing ([8dea4d5](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/8dea4d5dafc4476948d22213911d8c21abd00b4f))
* require py-opendisplay 8.5.1 ([880f3a8](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/880f3a8916e1353f5fbd9c9cbd8d730537c10145))
* show the colour scheme name in the device model again ([01281e1](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/01281e175fb4a95fafc8e5cd90c29ca7ca174fc6))

## [3.2.0](https://github.com/OpenDisplay/Home_Assistant_Integration/compare/3.1.0...3.2.0) (2026-10-28)


### Features

* **update:** optional GitHub token for firmware update checks ([2c13eb8](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/2c13eb8c5fbf61322b9277ed74bc385c10452ef7))


### Bug Fixes

* keep Home Assistant responsive while drawcustom renders ([f6941c9](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/f6941c9b456a04cfd3608be367c1091f021847a6))

## [3.1.0](https://github.com/OpenDisplay/Home_Assistant_Integration/compare/3.0.2...3.1.0) (2026-10-12)


### Features

* add a connectivity binary sensor ([a7635e7](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/a7635e71f98d4ade62733da583b0c3cec57909f9))
* add a refine dithering option to image uploads ([3df2171](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/3df21710dfd5374e22984a73fbf0b86b8704231b))


### Bug Fixes

* only offer devices that advertise as OpenDisplay ([02e5e79](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/02e5e790053edf6a0077a0b87e62bfac591974a1))
* require py-opendisplay&gt;=7.18.1 instead of an exact pin ([735ceb8](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/735ceb8d201715997657dbb04476c8d347b8f3ee))
* take camera and image snapshots from the entity directly ([9dd46e4](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/9dd46e498746e93f5914111f1b29330757b8c15f))
* translate the setup errors ([9124594](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/9124594124b071b86fa5168988e27586a6b9e54b))
* update py-opendisplay to 7.18.1 ([1ad2af9](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/1ad2af9f2c42273cbf27b06acf1dfb9db1146471))

## [3.0.2](https://github.com/OpenDisplay/Home_Assistant_Integration/compare/3.0.1...3.0.2) (2026-08-26)


### Bug Fixes

* declare silabs-ble-ota explicitly in the manifest ([b27f123](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/b27f123697a114e220f904df15e291ca609bfde9))
* fetch camera and image sources from their still endpoint ([5589a94](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/5589a940529ea17e71806bba4427745bb699129d))
* register the mDNS service type in the manifest ([8096fc4](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/8096fc4b83252388f1296c9d4fa1ed8a22509053))
* update py-opendisplay to 7.16.0 ([516ff5c](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/516ff5c95f0d79c029b925b0f595e48158717c3e))

## [3.0.1](https://github.com/OpenDisplay/Home_Assistant_Integration/compare/3.0.0...3.0.1) (2026-08-22)


### Bug Fixes

* attach the HACS zip from the release-please job ([bc1cf86](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/bc1cf8694d52672ca28028d98cef660ad7e1c82c))
* **delivery:** report "auth" not a stale expiry when submitting while paused ([098704f](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/098704f8842dc08c263f251c9bd575286a733669)), closes [#91](https://github.com/OpenDisplay/Home_Assistant_Integration/issues/91)
* **delivery:** stop the auth retry loop on a pending config resync ([3caca90](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/3caca90461c8ddc9d2b9777accf2367750e54026)), closes [#91](https://github.com/OpenDisplay/Home_Assistant_Integration/issues/91)
* never set up the event platform for a base model ([4929c5c](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/4929c5c4b8f4ea18b502a7a17a253540894b8235))
* redact the AES key and device identity from diagnostics ([e831ba7](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/e831ba7a12a50a533d87c5b2be80b4b8c3e02fbb))
* **translations:** more natural German terminology ([#104](https://github.com/OpenDisplay/Home_Assistant_Integration/issues/104)) ([4198741](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/41987414a7072e86b4f3117ef6f3db5a968249e0))

## [3.0.0](https://github.com/OpenDisplay/Home_Assistant_Integration/compare/v3.0.0-beta.10...3.0.0) (2026-08-21)


### Features

* rewrite integration (3.0.0) ([6ddd641](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/6ddd6410a323009f72bce7a41971195dc34ec244))


### Miscellaneous Chores

* prepare 3.0.0 stable release ([882df96](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/882df961b82c841ea4732ee9012bc4309afe887a))

## [2.0.2](https://github.com/OpenDisplay/Home_Assistant_Integration/compare/2.0.1...2.0.2) (2026-05-12)


### Performance Improvements

* keep drawcustom images as PIL until upload ([e72b609](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/e72b609c2d0ffbe925033db5aeaf67863ce3608c))
* log drawcustom upload timings ([fc034d4](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/fc034d4083513fe7e1c5ff83b49f2902632ba5f1))
* optimize BLE image preparation ([c6fabd1](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/c6fabd1f619de2fcf0914eec33a87470ed1fb98b))
* select direct write compression by payload size ([1233130](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/1233130780da1c6439c98a6273b7155709814c1d))

## [2.0.1](https://github.com/OpenDisplay/Home_Assistant_Integration/compare/2.0.0...2.0.1) (2026-02-25)


### Bug Fixes

* fix repo URL in update.py ([4ca46c5](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/4ca46c523483f3fd21912e09aba77784e1d7b064))
* Fix tests and rename images ([#7](https://github.com/OpenDisplay/Home_Assistant_Integration/issues/7)) ([e2e64ee](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/e2e64ee54603118ef901c7e0b32382389e026023))
* loading tag types from GitHub, workflow for fallback_definitions ([#8](https://github.com/OpenDisplay/Home_Assistant_Integration/issues/8)) ([00a623c](https://github.com/OpenDisplay/Home_Assistant_Integration/commit/00a623cecd98d832dbb6dee81de358e1757f777c))

## [2.0.0](https://github.com/OpenDisplay-org/Home_Assistant_Integration/compare/1.0.0...2.0.0) (2026-01-12)


### ⚠ BREAKING CHANGES

* change domain to opendisplay

### Code Refactoring

* change domain to opendisplay ([74128a8](https://github.com/OpenDisplay-org/Home_Assistant_Integration/commit/74128a80812c9170bf9fbff30007b9faa9322b48))

## Changelog
