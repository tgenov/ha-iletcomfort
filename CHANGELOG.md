# Changelog

## [0.71.2](https://github.com/tgenov/ha-iletcomfort/compare/v0.71.1...v0.71.2) (2027-01-02)


### Bug Fixes

* **coordinator:** run getEnergyLatest before on_poll_complete to prevent push regression ([#129](https://github.com/tgenov/ha-iletcomfort/issues/129)) ([#582](https://github.com/tgenov/ha-iletcomfort/issues/582)) ([aeba9c8](https://github.com/tgenov/ha-iletcomfort/commit/aeba9c8f8943149dbd4cca072ae550d243fb7d2f))

## [0.71.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.71.0...v0.71.1) (2026-12-26)


### Bug Fixes

* **energy:** replace fallback rows when the v3 energy data recovers ([#578](https://github.com/tgenov/ha-iletcomfort/issues/578)) ([6ef367f](https://github.com/tgenov/ha-iletcomfort/commit/6ef367fcd0dace6d5f71d98c93c5c188bbb49859))

## [0.71.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.70.0...v0.71.0) (2026-12-20)


### Features

* **atw:** add opt-in TBH switch and push TBH Running diagnostic sensor ([#190](https://github.com/tgenov/ha-iletcomfort/issues/190)) ([#567](https://github.com/tgenov/ha-iletcomfort/issues/567)) ([a2c8604](https://github.com/tgenov/ha-iletcomfort/commit/a2c86046455a57f932f253bd76c4ad1b75e17c82))

## [0.70.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.69.1...v0.70.0) (2026-12-20)


### Features

* **energy:** import COP long-term mean statistics from copInfoListDTOS ([#563](https://github.com/tgenov/ha-iletcomfort/issues/563)) ([#564](https://github.com/tgenov/ha-iletcomfort/issues/564)) ([52a0c16](https://github.com/tgenov/ha-iletcomfort/commit/52a0c1680735690416cfdbd6d749103a1df81308))

## [0.69.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.69.0...v0.69.1) (2026-12-19)


### Bug Fixes

* **atw:** refuse water-target writes while weather curve is active ([#555](https://github.com/tgenov/ha-iletcomfort/issues/555)) ([#559](https://github.com/tgenov/ha-iletcomfort/issues/559)) ([5042d91](https://github.com/tgenov/ha-iletcomfort/commit/5042d9155144d0a557eebcdfae753d674999b4d0))

## [0.69.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.68.0...v0.69.0) (2026-12-19)


### Features

* **atw:** map sn8 000H120F to ATW dialect ([#556](https://github.com/tgenov/ha-iletcomfort/issues/556)) ([#557](https://github.com/tgenov/ha-iletcomfort/issues/557)) ([e29220a](https://github.com/tgenov/ha-iletcomfort/commit/e29220aa4fdde95dbb7072013367ac979a95798a))

## [0.68.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.67.0...v0.68.0) (2026-12-18)


### Features

* **energy:** fall back to /thermal/analysis/result hourly totals when v3 is empty ([#529](https://github.com/tgenov/ha-iletcomfort/issues/529)) ([#553](https://github.com/tgenov/ha-iletcomfort/issues/553)) ([4e132b4](https://github.com/tgenov/ha-iletcomfort/commit/4e132b4a8dc11dd6eb84fcdc13b9bcb0a1c1daef))

## [0.67.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.66.1...v0.67.0) (2026-12-18)


### Features

* **diagnostics:** add T4 outdoor-temperature overlap check to thermal analysis probe ([#529](https://github.com/tgenov/ha-iletcomfort/issues/529)) ([#551](https://github.com/tgenov/ha-iletcomfort/issues/551)) ([b455aa1](https://github.com/tgenov/ha-iletcomfort/commit/b455aa1ec0597c1f3e7a06f3752fb7dfa4f0ab99))

## [0.66.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.66.0...v0.66.1) (2026-12-18)


### Bug Fixes

* **diagnostics:** floor /thermal/analysis/result timestamps to hour buckets for v3 overlap ([#529](https://github.com/tgenov/ha-iletcomfort/issues/529)) ([#549](https://github.com/tgenov/ha-iletcomfort/issues/549)) ([5006337](https://github.com/tgenov/ha-iletcomfort/commit/500633757d6e6c9bc8d79ba5c8f368c95e5c2d1e))

## [0.66.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.65.0...v0.66.0) (2026-12-18)


### Features

* **diagnostics:** add privacy-safe v3 cross-check for /thermal/analysis/result ([#529](https://github.com/tgenov/ha-iletcomfort/issues/529)) ([#547](https://github.com/tgenov/ha-iletcomfort/issues/547)) ([ea91185](https://github.com/tgenov/ha-iletcomfort/commit/ea91185dbcc9dd51a82e3d64c7fa47e52e44ec58))

## [0.65.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.64.0...v0.65.0) (2026-12-17)


### Features

* **diagnostics:** probe KJR-86T3 table 700 (error_info) in capture_probe ([#543](https://github.com/tgenov/ha-iletcomfort/issues/543)) ([7a7fd13](https://github.com/tgenov/ha-iletcomfort/commit/7a7fd13503a3b5cb04fa81de00c89afb18e30968))

## [0.64.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.63.0...v0.64.0) (2026-12-17)


### Features

* **tools:** add ibuildinghvac.com plugin source and record Weex bundle audit ([#541](https://github.com/tgenov/ha-iletcomfort/issues/541)) ([d91b7c8](https://github.com/tgenov/ha-iletcomfort/commit/d91b7c8ec9b38f7c86a3075a98e624dfd2759f22))

## [0.63.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.62.0...v0.63.0) (2026-12-17)


### Features

* **diagnostics:** probe legacy /thermal/analysis/result in energy_schema ([#539](https://github.com/tgenov/ha-iletcomfort/issues/539)) ([43d80fa](https://github.com/tgenov/ha-iletcomfort/commit/43d80fa8ddd310d2ca8a4df5fce0157bd28532f6))

## [0.62.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.61.0...v0.62.0) (2026-12-17)


### Features

* **diagnostics:** probe WEEK/MONTH/YEAR periods in energy_schema ([#529](https://github.com/tgenov/ha-iletcomfort/issues/529)) ([#537](https://github.com/tgenov/ha-iletcomfort/issues/537)) ([8ed9105](https://github.com/tgenov/ha-iletcomfort/commit/8ed91050ab77ef629aac977b824f5c838bc1d72b))

## [0.61.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.60.0...v0.61.0) (2026-12-17)


### Features

* **energy:** fall back to daily totals when hourly history is empty ([#529](https://github.com/tgenov/ha-iletcomfort/issues/529)) ([#535](https://github.com/tgenov/ha-iletcomfort/issues/535)) ([fb46e30](https://github.com/tgenov/ha-iletcomfort/commit/fb46e300f07b78fbaf94b5957c4c088acc3dd607))

## [0.60.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.59.1...v0.60.0) (2026-12-17)


### Features

* **diagnostics:** add energy_schema mode to capture_probe ([#533](https://github.com/tgenov/ha-iletcomfort/issues/533)) ([fdca4e3](https://github.com/tgenov/ha-iletcomfort/commit/fdca4e3273fb1fde6b464a55a0b793c553085862))

## [0.59.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.59.0...v0.59.1) (2026-12-17)


### Bug Fixes

* **atw:** accept 0x05 mode tag in idle 0x02 schedule slots ([#530](https://github.com/tgenov/ha-iletcomfort/issues/530)) ([#531](https://github.com/tgenov/ha-iletcomfort/issues/531)) ([04eadeb](https://github.com/tgenov/ha-iletcomfort/commit/04eadeb833f857634ca0ba31af61e9757ceee9b9))

## [0.59.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.58.2...v0.59.0) (2026-12-16)


### Features

* **kjrh120l:** reflect Zone-1 mode in dual climate view and decode 0x10 energy & EXV ([#131](https://github.com/tgenov/ha-iletcomfort/issues/131)) ([#527](https://github.com/tgenov/ha-iletcomfort/issues/527)) ([98d81af](https://github.com/tgenov/ha-iletcomfort/commit/98d81aff1fd41a99eba17d28a76b696088ba9817))

## [0.58.2](https://github.com/tgenov/ha-iletcomfort/compare/v0.58.1...v0.58.2) (2026-12-11)


### Bug Fixes

* **atw:** accept 3+ distinct idle slot temperatures in 0x02 schedule templates ([#508](https://github.com/tgenov/ha-iletcomfort/issues/508)) ([#509](https://github.com/tgenov/ha-iletcomfort/issues/509)) ([6d40d0a](https://github.com/tgenov/ha-iletcomfort/commit/6d40d0a9dfca30a35d5b170b1743c4b30860d1db))

## [0.58.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.58.0...v0.58.1) (2026-12-11)


### Bug Fixes

* replace white brand icon background with transparent alpha ([#495](https://github.com/tgenov/ha-iletcomfort/issues/495)) ([82c48b0](https://github.com/tgenov/ha-iletcomfort/commit/82c48b0264b453b06b87c837280a33dcc39117d3))

## [0.58.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.57.0...v0.58.0) (2026-12-09)


### Features

* **kjrh120l:** add read-only Zone 1 Active Target sensor ([#489](https://github.com/tgenov/ha-iletcomfort/issues/489)) ([#491](https://github.com/tgenov/ha-iletcomfort/issues/491)) ([c730f91](https://github.com/tgenov/ha-iletcomfort/commit/c730f91c4db634ceec144805c04eaba76c8fc002))

## [0.57.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.56.3...v0.57.0) (2026-12-09)


### Features

* **kjr86t3:** add power ON/OFF and Eco/Disparo Boost TLV controls ([#485](https://github.com/tgenov/ha-iletcomfort/issues/485)) ([3a9b2cc](https://github.com/tgenov/ha-iletcomfort/commit/3a9b2cccabb14b0873aded745fff254866a33957))

## [0.56.3](https://github.com/tgenov/ha-iletcomfort/compare/v0.56.2...v0.56.3) (2026-12-09)


### Bug Fixes

* **atw,aquapura:** accept empty idle schedule slots and preserve AQUAPURA restore mode ([#483](https://github.com/tgenov/ha-iletcomfort/issues/483)) ([2bf4b1f](https://github.com/tgenov/ha-iletcomfort/commit/2bf4b1f90e1c9c4e6d8124c802e539badc19d3d4))

## [0.56.2](https://github.com/tgenov/ha-iletcomfort/compare/v0.56.1...v0.56.2) (2026-12-09)


### Bug Fixes

* **aquapura:** map status mode 3 to Cool and mode 2 (DHW) to Heat ([#481](https://github.com/tgenov/ha-iletcomfort/issues/481)) ([0991b46](https://github.com/tgenov/ha-iletcomfort/commit/0991b46a25d66f325530bd788d9d10392c7eaccf))

## [0.56.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.56.0...v0.56.1) (2026-12-09)


### Bug Fixes

* **mqtt:** log broker SUBACK rejections and pin Inventor ATS04S corpus ([#479](https://github.com/tgenov/ha-iletcomfort/issues/479)) ([b20eb20](https://github.com/tgenov/ha-iletcomfort/commit/b20eb201ad4c99976d0bce795075c72df281ea7b))

## [0.56.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.55.4...v0.56.0) (2026-12-09)


### Features

* **kjrh120l:** decode 0x10 and 0x0A hardware-verified telemetry ([#131](https://github.com/tgenov/ha-iletcomfort/issues/131)) ([#477](https://github.com/tgenov/ha-iletcomfort/issues/477)) ([d4a8e3d](https://github.com/tgenov/ha-iletcomfort/commit/d4a8e3da36c599f7ff03fd6588d8e107d2af27b5))

## [0.55.4](https://github.com/tgenov/ha-iletcomfort/compare/v0.55.3...v0.55.4) (2026-12-08)


### Bug Fixes

* mask the account password in config, reauth and reconfigure forms ([#473](https://github.com/tgenov/ha-iletcomfort/issues/473)) ([b3ca204](https://github.com/tgenov/ha-iletcomfort/commit/b3ca204f5e5464e3c41da3de4ba8b99df0353476))

## [0.55.3](https://github.com/tgenov/ha-iletcomfort/compare/v0.55.2...v0.55.3) (2026-12-08)


### Bug Fixes

* report unknown ATW error_code on non-C3 frames and split config flow API errors ([#469](https://github.com/tgenov/ha-iletcomfort/issues/469)) ([502153d](https://github.com/tgenov/ha-iletcomfort/commit/502153dd052be804bf10999d92de55e206233060))

## [0.55.2](https://github.com/tgenov/ha-iletcomfort/compare/v0.55.1...v0.55.2) (2026-12-07)


### Bug Fixes

* **compat:** import HA platform constants from top-level modules ([#138](https://github.com/tgenov/ha-iletcomfort/issues/138)) ([#460](https://github.com/tgenov/ha-iletcomfort/issues/460)) ([93fad5e](https://github.com/tgenov/ha-iletcomfort/commit/93fad5e68ab578af218cbe00e70f41356aac33ce))

## [0.55.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.55.0...v0.55.1) (2026-12-07)


### Miscellaneous Chores

* trigger release 0.55.1 ([#457](https://github.com/tgenov/ha-iletcomfort/issues/457)) ([79cfb10](https://github.com/tgenov/ha-iletcomfort/commit/79cfb10088b959a62153331d0e0d54ff441e3348))

## [0.55.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.54.0...v0.55.0) (2026-12-07)


### Features

* **atw:** support Cool mode switching and remove unsupported Boost switch ([#138](https://github.com/tgenov/ha-iletcomfort/issues/138)) ([#450](https://github.com/tgenov/ha-iletcomfort/issues/450)) ([eccb8ca](https://github.com/tgenov/ha-iletcomfort/commit/eccb8ca21bb547e4cc604f7a50f777304057e485))
* **kjrh120l:** probe subtype 0x10 for water outlet temperature ([#413](https://github.com/tgenov/ha-iletcomfort/issues/413)) ([#449](https://github.com/tgenov/ha-iletcomfort/issues/449)) ([d199536](https://github.com/tgenov/ha-iletcomfort/commit/d1995363e504f27971fabe5c66f748c30d7079c7))

## [0.54.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.53.0...v0.54.0) (2026-12-05)


### Features

* **i18n:** add EU community localizations (de, pl, fr, it, es, pt, nl, bg) and CI validation ([#447](https://github.com/tgenov/ha-iletcomfort/issues/447)) ([2debb27](https://github.com/tgenov/ha-iletcomfort/commit/2debb27b06ad58c06dbec1bb1b86f5ca1c0822ce))

## [0.53.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.52.2...v0.53.0) (2026-12-05)


### Features

* upgrade integration for Gold and Platinum HA Quality Scale standards ([#441](https://github.com/tgenov/ha-iletcomfort/issues/441)) ([4354395](https://github.com/tgenov/ha-iletcomfort/commit/4354395de905e37c78c5094c80f5f06f9d0cf070))

## [0.52.2](https://github.com/tgenov/ha-iletcomfort/compare/v0.52.1...v0.52.2) (2026-12-05)


### Bug Fixes

* guard unknown energy region, return None on missing state, and narrow _poll catches ([#425](https://github.com/tgenov/ha-iletcomfort/issues/425)) ([#435](https://github.com/tgenov/ha-iletcomfort/issues/435)) ([f2f287c](https://github.com/tgenov/ha-iletcomfort/commit/f2f287c56e2f9fdae77759ba49c62d5c76553e20))

## [0.52.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.52.0...v0.52.1) (2026-12-05)


### Bug Fixes

* **atw:** detect all-idle 0x02 schedule frames with mixed slot temps ([#419](https://github.com/tgenov/ha-iletcomfort/issues/419)) ([#422](https://github.com/tgenov/ha-iletcomfort/issues/422)) ([dd91bcc](https://github.com/tgenov/ha-iletcomfort/commit/dd91bcc2ab9e4fb2eeffb9a758a2c61b5ba5b764))
* **health:** detect sustained 0x04 operating-flag contradictions in combined mode ([#385](https://github.com/tgenov/ha-iletcomfort/issues/385)) ([#420](https://github.com/tgenov/ha-iletcomfort/issues/420)) ([be53839](https://github.com/tgenov/ha-iletcomfort/commit/be53839febb8efa953f5c46eadb134c34a430b6f))

## [0.52.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.51.2...v0.52.0) (2026-12-04)


### Features

* **energy:** poll cloud getEnergyLatest for live electrical and thermal power ([#412](https://github.com/tgenov/ha-iletcomfort/issues/412)) ([#417](https://github.com/tgenov/ha-iletcomfort/issues/417)) ([ef4c028](https://github.com/tgenov/ha-iletcomfort/commit/ef4c0281c308dfad3f6ab1bdd9a6ce17a61a27c6))

## [0.51.2](https://github.com/tgenov/ha-iletcomfort/compare/v0.51.1...v0.51.2) (2026-12-04)


### Bug Fixes

* **probe:** use dialect build_query in subtypes probe and preserve KJRH-120L 0x10 telemetry ([#413](https://github.com/tgenov/ha-iletcomfort/issues/413)) ([#414](https://github.com/tgenov/ha-iletcomfort/issues/414)) ([1502ff7](https://github.com/tgenov/ha-iletcomfort/commit/1502ff773637c2dc4513ffcee693dc5f40f6d33f))

## [0.51.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.51.0...v0.51.1) (2026-12-03)


### Bug Fixes

* **health:** keep mqtt_status_fresh None when periodic status push is unsupported ([#385](https://github.com/tgenov/ha-iletcomfort/issues/385)) ([#410](https://github.com/tgenov/ha-iletcomfort/issues/410)) ([a3784ba](https://github.com/tgenov/ha-iletcomfort/commit/a3784baa2ec6e870dd6669946e711d90c3457323))

## [0.51.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.50.0...v0.51.0) (2026-12-03)


### Features

* **atw:** decode instantaneous electrical and renewable power from 0x10 body[83..86] ([#408](https://github.com/tgenov/ha-iletcomfort/issues/408)) ([270cbcf](https://github.com/tgenov/ha-iletcomfort/commit/270cbcf8633428001c875b9a5b366111c78102e9))
* **kjrh120l2:** decode 0x2F10 pump/IBH outputs and component run hours ([#406](https://github.com/tgenov/ha-iletcomfort/issues/406)) ([1a6a501](https://github.com/tgenov/ha-iletcomfort/commit/1a6a501f7b1f096ae5bf2066d145a003a986414c))
* **kjrh120l2:** decode 0x2F10 Tp, Th, Tf, T1, T2, T2b, and buffer tank temperatures ([#272](https://github.com/tgenov/ha-iletcomfort/issues/272)) ([#409](https://github.com/tgenov/ha-iletcomfort/issues/409)) ([0830a02](https://github.com/tgenov/ha-iletcomfort/commit/0830a02dab3082ebd88032760ed6dcd3ebdae288))

## [0.50.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.49.0...v0.50.0) (2026-12-02)


### ⚠ BREAKING CHANGES

* enable the energy history import ([#280](https://github.com/tgenov/ha-iletcomfort/issues/280)) (#296)

### Features

* enable the energy history import ([#280](https://github.com/tgenov/ha-iletcomfort/issues/280)) ([#296](https://github.com/tgenov/ha-iletcomfort/issues/296)) ([b97274d](https://github.com/tgenov/ha-iletcomfort/commit/b97274db997b8f72726c55a5458ec0894bbdb5a4))

## [0.49.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.48.0...v0.49.0) (2026-12-02)


### Features

* **atw:** decode pressure_l and pump_outdoor from 0x10 unit telemetry ([#399](https://github.com/tgenov/ha-iletcomfort/issues/399)) ([18ef6e4](https://github.com/tgenov/ha-iletcomfort/commit/18ef6e47f5868abea7101c89c852fbddbbed5c9b))
* **atw:** decode voltage0 from 0x04 push body[156] ([#129](https://github.com/tgenov/ha-iletcomfort/issues/129)) ([#400](https://github.com/tgenov/ha-iletcomfort/issues/400)) ([08c5a1d](https://github.com/tgenov/ha-iletcomfort/commit/08c5a1d145d331a70d4cc8a25e61c13b614819bd))
* **kjrh120l2:** decode fan speed, low pressure, target freq, capacity, and error_code ([#402](https://github.com/tgenov/ha-iletcomfort/issues/402)) ([02a5f68](https://github.com/tgenov/ha-iletcomfort/commit/02a5f68e0e646448f9b5bc47665174ec76e0ba2d))
* **kjrh120l:** decode error_code from 0x01 body[50] ([#401](https://github.com/tgenov/ha-iletcomfort/issues/401)) ([83b0cf6](https://github.com/tgenov/ha-iletcomfort/commit/83b0cf6080ea64358539044cdf1a53adb077e4cf))

## [0.48.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.47.1...v0.48.0) (2026-12-02)


### Features

* **aquapura:** decode outdoor fan speed and compressor run time from 0x01 body[32..35] ([#397](https://github.com/tgenov/ha-iletcomfort/issues/397)) ([aed10f3](https://github.com/tgenov/ha-iletcomfort/commit/aed10f3d302a8ab0dffac0feec8e3b1d7f19ec44))
* **atw:** decode 0x0A fan and heater lifetime run hours ([#392](https://github.com/tgenov/ha-iletcomfort/issues/392)) ([c8507cf](https://github.com/tgenov/ha-iletcomfort/commit/c8507cfdb100b153bf0d63a15a6a12d544626d36))
* **kjrh120l:** decode DHW tank temperature from 0x01 body[49] gated on dhw_enable ([#131](https://github.com/tgenov/ha-iletcomfort/issues/131)) ([#394](https://github.com/tgenov/ha-iletcomfort/issues/394)) ([dd80aa6](https://github.com/tgenov/ha-iletcomfort/commit/dd80aa63278adcd9aae697117352826b7e7b04ff))
* **kjrh120l:** decode live DHW setpoint bounds from 0x01 body[47..48] ([#396](https://github.com/tgenov/ha-iletcomfort/issues/396)) ([340696e](https://github.com/tgenov/ha-iletcomfort/commit/340696eac9c3c8bed44676e10a1d33f9c209ee17))


### Bug Fixes

* **kjrh120l2:** align Auto mode, 0xFF sentinel, and 0x2010 limits with Lua spec ([#395](https://github.com/tgenov/ha-iletcomfort/issues/395)) ([daa99a1](https://github.com/tgenov/ha-iletcomfort/commit/daa99a185f18eb7b449f0555e35ae83c3782b353))
* **standard:** apply 51-byte 0x01/0x02 Lua layout offsets to STANDARD dialect ([#398](https://github.com/tgenov/ha-iletcomfort/issues/398)) ([248557e](https://github.com/tgenov/ha-iletcomfort/commit/248557e24327b759c8748133b90b103bf6c7fef6))

## [0.47.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.47.0...v0.47.1) (2026-12-02)


### Bug Fixes

* **aquapura:** fix 51-byte status and sensor offsets from official 171000AU Lua spec ([#389](https://github.com/tgenov/ha-iletcomfort/issues/389)) ([735bf25](https://github.com/tgenov/ha-iletcomfort/commit/735bf2592ea964a25042338c0fa0be8f0c7297fd))
* **aquapura:** preserve echo bytes, enable flags, DHW mode, and live bounds on SET writes ([#390](https://github.com/tgenov/ha-iletcomfort/issues/390)) ([c5099d7](https://github.com/tgenov/ha-iletcomfort/commit/c5099d78d586fe59f4ec14b5985cc92585cb19e9))
* **atw:** decode signed tank_actual_temp with 0xFF sentinel and support Auto mode in C3 basic ([#387](https://github.com/tgenov/ha-iletcomfort/issues/387)) ([29b3706](https://github.com/tgenov/ha-iletcomfort/commit/29b3706d185806bb06f269a043538c45a9bb20ac))
* **kjrh120l:** fix cool-mode curve field, accept Silent level_3, and strict dhw_power decode ([#388](https://github.com/tgenov/ha-iletcomfort/issues/388)) ([cc7b97c](https://github.com/tgenov/ha-iletcomfort/commit/cc7b97cd8e00b1a3f1619befa3e4c81beb3071bf))

## [0.47.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.46.0...v0.47.0) (2026-12-02)


### Features

* **diagnostics:** add remote read-only capture_probe action ([#377](https://github.com/tgenov/ha-iletcomfort/issues/377)) ([#382](https://github.com/tgenov/ha-iletcomfort/issues/382)) ([7743ade](https://github.com/tgenov/ha-iletcomfort/commit/7743adec6bacd6e05316da4ab8a0c04c0fd8b1c2))
* **kjrh120l2:** add validated Zone 1 power and target temperature writes ([#272](https://github.com/tgenov/ha-iletcomfort/issues/272)) ([#378](https://github.com/tgenov/ha-iletcomfort/issues/378)) ([6fba22f](https://github.com/tgenov/ha-iletcomfort/commit/6fba22fa67529e87c87c30c50aeb436fd14724e6))
* **scripts:** add --temp-days outdoor temperature profile to energy_probe ([#281](https://github.com/tgenov/ha-iletcomfort/issues/281)) ([#379](https://github.com/tgenov/ha-iletcomfort/issues/379)) ([0e41ec1](https://github.com/tgenov/ha-iletcomfort/commit/0e41ec11fb92ff705bb8baf82abdf2c70214559b))


### Bug Fixes

* **push:** clear stale 0x10 live telemetry on phone-app push rebuilds ([#372](https://github.com/tgenov/ha-iletcomfort/issues/372)) ([#380](https://github.com/tgenov/ha-iletcomfort/issues/380)) ([8d6bbe6](https://github.com/tgenov/ha-iletcomfort/commit/8d6bbe69abdd81d2a300f68df4bbf8cf3202ee31))

## [0.46.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.45.0...v0.46.0) (2026-12-01)


### Features

* **scripts:** add a read-only page-query command to c3_probe ([#129](https://github.com/tgenov/ha-iletcomfort/issues/129)) ([#375](https://github.com/tgenov/ha-iletcomfort/issues/375)) ([0bd893e](https://github.com/tgenov/ha-iletcomfort/commit/0bd893e3454467f8dde12624e3bb7e53917a8061))

## [0.45.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.44.0...v0.45.0) (2026-12-01)


### Features

* **atw:** add a diagnostic Heating Active binary sensor from the 0x04 heating bit ([#367](https://github.com/tgenov/ha-iletcomfort/issues/367)) ([506f186](https://github.com/tgenov/ha-iletcomfort/commit/506f186cf2b202d8615be717e2f1975191154dc1))
* **atw:** add capacity, suction temp, target frequency, run time, fan and compressor current sensors ([#366](https://github.com/tgenov/ha-iletcomfort/issues/366)) ([#371](https://github.com/tgenov/ha-iletcomfort/issues/371)) ([bc1245d](https://github.com/tgenov/ha-iletcomfort/commit/bc1245d44b624b0dcf9341c893cdd0fa09ee8b83))


### Bug Fixes

* **push:** mark the 0x04 flags stale after a long MQTT outage in phone app mode ([#373](https://github.com/tgenov/ha-iletcomfort/issues/373)) ([db11907](https://github.com/tgenov/ha-iletcomfort/commit/db1190797cc04ea00a8779e1f2debfbc47dbc202))

## [0.44.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.43.0...v0.44.0) (2026-12-01)


### Features

* **kjrh120l:** add Auto, weather curve, Fast DHW, TBH and Silent controls ([#356](https://github.com/tgenov/ha-iletcomfort/issues/356)) ([3c26a1f](https://github.com/tgenov/ha-iletcomfort/commit/3c26a1f035302a1966f9805a5cbcb51df41f0305)), closes [#69](https://github.com/tgenov/ha-iletcomfort/issues/69)


### Bug Fixes

* keep no field from the ATW 0x02 template ([#341](https://github.com/tgenov/ha-iletcomfort/issues/341)) ([#357](https://github.com/tgenov/ha-iletcomfort/issues/357)) ([8b8850e](https://github.com/tgenov/ha-iletcomfort/commit/8b8850e0823987cac1f57b1b067e0640a76cb6c9))
* simplify the combined-mode state and keep the counter source across restarts ([#347](https://github.com/tgenov/ha-iletcomfort/issues/347)) ([#354](https://github.com/tgenov/ha-iletcomfort/issues/354)) ([2938917](https://github.com/tgenov/ha-iletcomfort/commit/2938917e6262f31f34b36b204b050c1fd513f5af)), closes [#343](https://github.com/tgenov/ha-iletcomfort/issues/343)

## [0.43.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.42.0...v0.43.0) (2026-11-30)


### Features

* show the counter source and push merge state in diagnostics ([#345](https://github.com/tgenov/ha-iletcomfort/issues/345)) ([#352](https://github.com/tgenov/ha-iletcomfort/issues/352)) ([297ef6c](https://github.com/tgenov/ha-iletcomfort/commit/297ef6cca8b1f702f3240008e491393be2ae5286)), closes [#343](https://github.com/tgenov/ha-iletcomfort/issues/343)


### Bug Fixes

* apply energy counters only from a latched source ([#344](https://github.com/tgenov/ha-iletcomfort/issues/344)) ([#349](https://github.com/tgenov/ha-iletcomfort/issues/349)) ([9e61adb](https://github.com/tgenov/ha-iletcomfort/commit/9e61adbb4c75b07763ab3852ff0c2539ee86f4f7)), closes [#343](https://github.com/tgenov/ha-iletcomfort/issues/343)
* drop status and energy frames from a stopped MQTT client ([#346](https://github.com/tgenov/ha-iletcomfort/issues/346)) ([#351](https://github.com/tgenov/ha-iletcomfort/issues/351)) ([fc3037e](https://github.com/tgenov/ha-iletcomfort/commit/fc3037e5d703a4b1d7f075fd046ed706a2304a7d)), closes [#343](https://github.com/tgenov/ha-iletcomfort/issues/343)

## [0.42.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.41.7...v0.42.0) (2026-11-30)


### Features

* receive MQTT push in HA-primary mode for 171H120F units ([#312](https://github.com/tgenov/ha-iletcomfort/issues/312)) ([#340](https://github.com/tgenov/ha-iletcomfort/issues/340)) ([fedde7a](https://github.com/tgenov/ha-iletcomfort/commit/fedde7a915d16b6f4ca5cf57bda84cde2a70339f))

## [0.41.7](https://github.com/tgenov/ha-iletcomfort/compare/v0.41.6...v0.41.7) (2026-11-30)


### Bug Fixes

* keep availability on polling and gate push-only data on the MQTT link ([#315](https://github.com/tgenov/ha-iletcomfort/issues/315)) ([#338](https://github.com/tgenov/ha-iletcomfort/issues/338)) ([425a527](https://github.com/tgenov/ha-iletcomfort/commit/425a527a99b139c6dbdd0862c107acf2e4bec01d))

## [0.41.6](https://github.com/tgenov/ha-iletcomfort/compare/v0.41.5...v0.41.6) (2026-11-30)


### Bug Fixes

* ignore a lower energy counter from a retained MQTT 0x04 frame ([#334](https://github.com/tgenov/ha-iletcomfort/issues/334)) ([#336](https://github.com/tgenov/ha-iletcomfort/issues/336)) ([5a33e9f](https://github.com/tgenov/ha-iletcomfort/commit/5a33e9fcc8cad1f9546cd63ed4ecf967f8981635))
* treat 0 and 0xFFFF in the 16-bit cumulative counters as unknown ([#234](https://github.com/tgenov/ha-iletcomfort/issues/234)) ([#335](https://github.com/tgenov/ha-iletcomfort/issues/335)) ([ee1273a](https://github.com/tgenov/ha-iletcomfort/commit/ee1273a41433eaefbccda4d15baeb7d5d24553f8))
* treat 0 and 0xFFFF in the 16-bit cumulative counters as unknown ([#234](https://github.com/tgenov/ha-iletcomfort/issues/234)) ([#335](https://github.com/tgenov/ha-iletcomfort/issues/335)) ([c7de929](https://github.com/tgenov/ha-iletcomfort/commit/c7de929d3878d683c04505a6dfa3bdbd2488763b))

## [0.41.5](https://github.com/tgenov/ha-iletcomfort/compare/v0.41.4...v0.41.5) (2026-11-30)


### Bug Fixes

* add native temperature names to climate and water heater ([#219](https://github.com/tgenov/ha-iletcomfort/issues/219)) ([#333](https://github.com/tgenov/ha-iletcomfort/issues/333)) ([813ac51](https://github.com/tgenov/ha-iletcomfort/commit/813ac51160f56fa7a76acafb6618abc84bf262b7))
* merge polled and pushed data in HA-primary mode and keep counters on skipped probes ([#314](https://github.com/tgenov/ha-iletcomfort/issues/314)) ([#331](https://github.com/tgenov/ha-iletcomfort/issues/331)) ([3c3358c](https://github.com/tgenov/ha-iletcomfort/commit/3c3358c03629d3bb9a91c5b1c67d41651dfe1edb))

## [0.41.4](https://github.com/tgenov/ha-iletcomfort/compare/v0.41.3...v0.41.4) (2026-11-30)


### Bug Fixes

* mask the unit serial in ATW 0x10 frames, diagnostics and logs ([#327](https://github.com/tgenov/ha-iletcomfort/issues/327)) ([de1516a](https://github.com/tgenov/ha-iletcomfort/commit/de1516a8068c12141b9b1bed988605657ba129cc))

## [0.41.3](https://github.com/tgenov/ha-iletcomfort/compare/v0.41.2...v0.41.3) (2026-11-30)


### Bug Fixes

* report the error code as unknown on KJR-86T3, KJRH-120L and KJRH-120L2 ([#319](https://github.com/tgenov/ha-iletcomfort/issues/319)) ([#324](https://github.com/tgenov/ha-iletcomfort/issues/324)) ([38d8cfa](https://github.com/tgenov/ha-iletcomfort/commit/38d8cfa8e77008710c6d1d265a3e827d9d45e68b))

## [0.41.2](https://github.com/tgenov/ha-iletcomfort/compare/v0.41.1...v0.41.2) (2026-11-30)


### Bug Fixes

* keep the raw reply out of the KJRH-120L2 read error ([#320](https://github.com/tgenov/ha-iletcomfort/issues/320)) ([#322](https://github.com/tgenov/ha-iletcomfort/issues/322)) ([8bdb5c9](https://github.com/tgenov/ha-iletcomfort/commit/8bdb5c98b11bbee3a25f2966d125854d0d68f56e))

## [0.41.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.41.0...v0.41.1) (2026-11-30)


### Bug Fixes

* mask the KJR-86T3 unit serial in diagnostics and logs ([#130](https://github.com/tgenov/ha-iletcomfort/issues/130)) ([#318](https://github.com/tgenov/ha-iletcomfort/issues/318)) ([d6488d9](https://github.com/tgenov/ha-iletcomfort/commit/d6488d9e5ea842634431bd944a3841e4e6df2817))

## [0.41.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.40.0...v0.41.0) (2026-11-30)


### Features

* add read-only KJRH-120L2 page dialect ([#272](https://github.com/tgenov/ha-iletcomfort/issues/272)) ([#305](https://github.com/tgenov/ha-iletcomfort/issues/305)) ([f3c5cdf](https://github.com/tgenov/ha-iletcomfort/commit/f3c5cdf14d9a56fb264cd6794cf8c081a5775742))


### Bug Fixes

* keep the KJR-86T3 table status when a 0x01 push arrives ([#308](https://github.com/tgenov/ha-iletcomfort/issues/308)) ([#311](https://github.com/tgenov/ha-iletcomfort/issues/311)) ([7b8afee](https://github.com/tgenov/ha-iletcomfort/commit/7b8afee7940331ce5d9adc0cc528b51322e967cd))
* report IBH running as unknown on KJR-86T3 and KJRH-120L ([#130](https://github.com/tgenov/ha-iletcomfort/issues/130)) ([#307](https://github.com/tgenov/ha-iletcomfort/issues/307)) ([fb98804](https://github.com/tgenov/ha-iletcomfort/commit/fb98804d44936e8168f33421ad647c2b8accdffd))
* retry a read once on a stale keep-alive connection ([#306](https://github.com/tgenov/ha-iletcomfort/issues/306)) ([#310](https://github.com/tgenov/ha-iletcomfort/issues/310)) ([89889e5](https://github.com/tgenov/ha-iletcomfort/commit/89889e5f5e6a39f25591c3cdf64d7d46afe56b84))

## [0.40.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.39.0...v0.40.0) (2026-11-30)


### Features

* decode the ATW fault code and 0x04 operation flags, add data-age sensors ([#129](https://github.com/tgenov/ha-iletcomfort/issues/129)) ([#303](https://github.com/tgenov/ha-iletcomfort/issues/303)) ([c673ece](https://github.com/tgenov/ha-iletcomfort/commit/c673ece33dae3227ee7af31350fdbad3d9f02f56))

## [0.39.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.38.1...v0.39.0) (2026-11-30)


### Features

* add energy history status sensors ([#275](https://github.com/tgenov/ha-iletcomfort/issues/275)) ([#294](https://github.com/tgenov/ha-iletcomfort/issues/294)) ([90dbe54](https://github.com/tgenov/ha-iletcomfort/commit/90dbe54a8f08cb3f24ec9b172690ca02471b3395))
* import the vendor energy history into long-term statistics ([#278](https://github.com/tgenov/ha-iletcomfort/issues/278)) ([#290](https://github.com/tgenov/ha-iletcomfort/issues/290)) ([132c5d1](https://github.com/tgenov/ha-iletcomfort/commit/132c5d15043a705e6bdce40886442a9699e2cb8f))


### Bug Fixes

* clear the stale energy sync reason when a run can import ([#293](https://github.com/tgenov/ha-iletcomfort/issues/293)) ([f8eef07](https://github.com/tgenov/ha-iletcomfort/commit/f8eef07c12882577b91881d610ec1a4c84dfab0b))

## [0.38.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.38.0...v0.38.1) (2026-11-30)


### Bug Fixes

* use allEnergyProduce as the thermal statistic and record the 14005 evidence ([#287](https://github.com/tgenov/ha-iletcomfort/issues/287)) ([b896d6c](https://github.com/tgenov/ha-iletcomfort/commit/b896d6cd86f254c122718d043c2a148e7c8d8ca4))

## [0.38.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.37.0...v0.38.0) (2026-11-30)


### Features

* add the energy history parser and statistics planner ([#276](https://github.com/tgenov/ha-iletcomfort/issues/276)) ([#286](https://github.com/tgenov/ha-iletcomfort/issues/286)) ([4e3cd7a](https://github.com/tgenov/ha-iletcomfort/commit/4e3cd7a9bbccd6081bf3c3075995e9674676f02a))
* add the signed energy-statistics cloud client ([#277](https://github.com/tgenov/ha-iletcomfort/issues/277)) ([#284](https://github.com/tgenov/ha-iletcomfort/issues/284)) ([2d7af9a](https://github.com/tgenov/ha-iletcomfort/commit/2d7af9a5cce521e52c531389a719bc50e60b88c1))

## [0.37.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.36.1...v0.37.0) (2026-11-30)


### Features

* add --checks to the energy probe ([#281](https://github.com/tgenov/ha-iletcomfort/issues/281)) ([#282](https://github.com/tgenov/ha-iletcomfort/issues/282)) ([06ce319](https://github.com/tgenov/ha-iletcomfort/commit/06ce3199cb8dcf283f9b9dbf2757a34fc4ab1f24))

## [0.36.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.36.0...v0.36.1) (2026-11-29)


### Bug Fixes

* sign energy probe requests and use the iBUILDING hosts ([#265](https://github.com/tgenov/ha-iletcomfort/issues/265)) ([#273](https://github.com/tgenov/ha-iletcomfort/issues/273)) ([dca4248](https://github.com/tgenov/ha-iletcomfort/commit/dca4248c1d75d44a7d3c27ccbc4b6bb5fe6a30dc))

## [0.36.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.35.4...v0.36.0) (2026-11-28)


### Features

* add read-only energy-statistics probe script ([#265](https://github.com/tgenov/ha-iletcomfort/issues/265)) ([#270](https://github.com/tgenov/ha-iletcomfort/issues/270)) ([fb1612f](https://github.com/tgenov/ha-iletcomfort/commit/fb1612f6f74b5fe89b020a1cb8622dd350b4043e))


### Bug Fixes

* add translations/en.json so Home Assistant shows the UI text ([#269](https://github.com/tgenov/ha-iletcomfort/issues/269)) ([bfc06b9](https://github.com/tgenov/ha-iletcomfort/commit/bfc06b9cf6c4517c6ac26ebf662c32a4b8a75957))

## [0.35.4](https://github.com/tgenov/ha-iletcomfort/compare/v0.35.3...v0.35.4) (2026-11-28)


### Bug Fixes

* show read-only entities in phone app coexistence mode ([#267](https://github.com/tgenov/ha-iletcomfort/issues/267)) ([b845ff1](https://github.com/tgenov/ha-iletcomfort/commit/b845ff102db22a0fbbf41c4d87acdbb73e7898ec)), closes [#266](https://github.com/tgenov/ha-iletcomfort/issues/266)

## [0.35.3](https://github.com/tgenov/ha-iletcomfort/compare/v0.35.2...v0.35.3) (2026-11-27)


### Bug Fixes

* derive sn8 from the serial when the cloud field is empty and log the selected dialect ([#263](https://github.com/tgenov/ha-iletcomfort/issues/263)) ([e251b97](https://github.com/tgenov/ha-iletcomfort/commit/e251b976762c82993f5725a27d5ff996a6d4b58f))

## [0.35.2](https://github.com/tgenov/ha-iletcomfort/compare/v0.35.1...v0.35.2) (2026-11-27)


### Bug Fixes

* debug-log every applied MQTT push frame with the retain flag ([#261](https://github.com/tgenov/ha-iletcomfort/issues/261)) ([7be4a4a](https://github.com/tgenov/ha-iletcomfort/commit/7be4a4ae4f12be0141b440697451419d6a8dcf3a))

## [0.35.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.35.0...v0.35.1) (2026-11-27)


### Bug Fixes

* build the MQTT TLS context without ssl.PROTOCOL_TLSv1_2 ([#256](https://github.com/tgenov/ha-iletcomfort/issues/256)) ([936a159](https://github.com/tgenov/ha-iletcomfort/commit/936a15987fe0e5e5c19db4fb928dbdd874c179d6))
* publish unknown for the AQUAPURA null-fill water temperature block ([#255](https://github.com/tgenov/ha-iletcomfort/issues/255)) ([bd998de](https://github.com/tgenov/ha-iletcomfort/commit/bd998dea0b46e8c5279db5f8aed07638f72e5063))

## [0.35.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.34.0...v0.35.0) (2026-11-27)


### Features

* decode C3 basic body[24] flags for diagnostics ([#253](https://github.com/tgenov/ha-iletcomfort/issues/253)) ([bfaa53f](https://github.com/tgenov/ha-iletcomfort/commit/bfaa53f4603e808f6c5a9d3db2a69db3274ce9a0))


### Bug Fixes

* publish unknown for null-fill tank temperature and zero ITS energy ([#252](https://github.com/tgenov/ha-iletcomfort/issues/252)) ([58a4adc](https://github.com/tgenov/ha-iletcomfort/commit/58a4adc4ca90bb570ae1e40780547d3b7b9cc1cd))

## [0.34.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.33.5...v0.34.0) (2026-11-27)


### Features

* KJR-86T3 table dialect with DHW setpoint and silent mode ([#126](https://github.com/tgenov/ha-iletcomfort/issues/126)) ([#248](https://github.com/tgenov/ha-iletcomfort/issues/248)) ([c58a4b3](https://github.com/tgenov/ha-iletcomfort/commit/c58a4b388362d9be846962dd97205b877567b1cf))

## [0.33.5](https://github.com/tgenov/ha-iletcomfort/compare/v0.33.4...v0.33.5) (2026-11-27)


### Bug Fixes

* **atw:** detect 75-byte active-schedule 0x02 template so 0x10 telemetry is probed ([#120](https://github.com/tgenov/ha-iletcomfort/issues/120)) ([#244](https://github.com/tgenov/ha-iletcomfort/issues/244)) ([e9d3476](https://github.com/tgenov/ha-iletcomfort/commit/e9d3476e7b8dab75a4234c04ca3df0b66cc9054f))
* **atw:** report DHW tank temperature as unavailable when the unit has no DHW ([#138](https://github.com/tgenov/ha-iletcomfort/issues/138)) ([#247](https://github.com/tgenov/ha-iletcomfort/issues/247)) ([8a3fa11](https://github.com/tgenov/ha-iletcomfort/commit/8a3fa11b4dd5e5a5c958d06b6566b75fd562bc1a))
* **kjrh120l:** treat 0x02 sensor fields and compressor state as unknown ([#131](https://github.com/tgenov/ha-iletcomfort/issues/131), [#136](https://github.com/tgenov/ha-iletcomfort/issues/136), [#142](https://github.com/tgenov/ha-iletcomfort/issues/142)) ([#246](https://github.com/tgenov/ha-iletcomfort/issues/246)) ([b2a3d13](https://github.com/tgenov/ha-iletcomfort/commit/b2a3d13e0b41289e02b3577afe21ada093542131))

## [0.33.4](https://github.com/tgenov/ha-iletcomfort/compare/v0.33.3...v0.33.4) (2026-11-27)


### Bug Fixes

* translate 0x05 QUERY flags to SET flags for C3 Silent Level 2 ([#139](https://github.com/tgenov/ha-iletcomfort/issues/139)) ([#242](https://github.com/tgenov/ha-iletcomfort/issues/242)) ([eff8fd4](https://github.com/tgenov/ha-iletcomfort/commit/eff8fd43852b99e1a22ed7ed35509a15c1c70f44))

## [0.33.3](https://github.com/tgenov/ha-iletcomfort/compare/v0.33.2...v0.33.3) (2026-11-26)


### Bug Fixes

* **atw:** ignore sentinel 0x10 energy counters to protect HA energy statistics ([#232](https://github.com/tgenov/ha-iletcomfort/issues/232)) ([#233](https://github.com/tgenov/ha-iletcomfort/issues/233)) ([00cb4a3](https://github.com/tgenov/ha-iletcomfort/commit/00cb4a3c7aa02d7122ae9c9a82ec07696256ca18))

## [0.33.2](https://github.com/tgenov/ha-iletcomfort/compare/v0.33.1...v0.33.2) (2026-11-26)


### Bug Fixes

* **coordinator:** preserve ATW subtype overlays on MQTT status push ([#225](https://github.com/tgenov/ha-iletcomfort/issues/225)) ([#228](https://github.com/tgenov/ha-iletcomfort/issues/228)) ([bd8e6b9](https://github.com/tgenov/ha-iletcomfort/commit/bd8e6b915b7d8e28dd351a63741e877db0db96dc))

## [0.33.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.33.0...v0.33.1) (2026-11-26)


### Bug Fixes

* follow MQTT link liveness for ATW units in phone-app mode ([#226](https://github.com/tgenov/ha-iletcomfort/issues/226)) ([ed8403a](https://github.com/tgenov/ha-iletcomfort/commit/ed8403aaf440e8fba3c1d48e4ba7daa4431dad9d))

## [0.33.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.32.1...v0.33.0) (2026-11-26)


### Features

* handle ATW MQTT 0x04 energy pushes and suppress fake pressure zeros ([#217](https://github.com/tgenov/ha-iletcomfort/issues/217)) ([a7442c0](https://github.com/tgenov/ha-iletcomfort/commit/a7442c090c57c3cbe212e8b022e8fe64bac16d90))

## [0.32.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.32.0...v0.32.1) (2026-11-26)


### Bug Fixes

* prevent ATW zero-energy resets on transient 0x10 errors and add total thermal energy ([#211](https://github.com/tgenov/ha-iletcomfort/issues/211)) ([cfbfe2a](https://github.com/tgenov/ha-iletcomfort/commit/cfbfe2ab8961c6312187a68c1beae4f878631f32))

## [0.32.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.31.0...v0.32.0) (2026-11-26)


### Features

* add dual-zone ATW (171H120F) Zone 2 climate and curve support ([#208](https://github.com/tgenov/ha-iletcomfort/issues/208)) ([3462494](https://github.com/tgenov/ha-iletcomfort/commit/34624945b4478859572046b9663d5c25246b467f))

## [0.31.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.30.0...v0.31.0) (2026-11-26)


### Features

* extend opt-in ATW (171H120F) C3 basic control ([#206](https://github.com/tgenov/ha-iletcomfort/issues/206)) ([3a6221e](https://github.com/tgenov/ha-iletcomfort/commit/3a6221e051cac51d3646960967ed0b1b0292b19a))

## [0.30.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.29.0...v0.30.0) (2026-11-26)


### Features

* **atw:** unify 171H120F C3BasicStatus read decoding across all masks ([#204](https://github.com/tgenov/ha-iletcomfort/issues/204)) ([56ad33f](https://github.com/tgenov/ha-iletcomfort/commit/56ad33f716fefb5d5096de2990d65be07f40a6f4))

## [0.29.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.28.0...v0.29.0) (2026-11-26)


### Features

* **atw:** probe and decode 0x05 Silent/Super-Silent and 0x07 ECO ([#201](https://github.com/tgenov/ha-iletcomfort/issues/201)) ([49665c4](https://github.com/tgenov/ha-iletcomfort/commit/49665c4150b9b584a196b39cc87ffdd28b9e5296))

## [0.28.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.27.1...v0.28.0) (2026-11-26)


### Features

* opt-in control of 171H120F units via standard Midea C3 SET ([#42](https://github.com/tgenov/ha-iletcomfort/issues/42)) ([#143](https://github.com/tgenov/ha-iletcomfort/issues/143)) ([3e6fc2b](https://github.com/tgenov/ha-iletcomfort/commit/3e6fc2b87d8be423b68f86423aefdcbbf69706f7))

## [0.27.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.27.0...v0.27.1) (2026-11-26)


### Bug Fixes

* **coordinator,atw:** fix MQTT watchdog callback thread-safety and Cool-tag schedule placeholders ([#199](https://github.com/tgenov/ha-iletcomfort/issues/199)) ([c370641](https://github.com/tgenov/ha-iletcomfort/commit/c370641160fa5bdeaf0e110137c2703cb18fd820))

## [0.27.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.26.0...v0.27.0) (2026-11-26)


### Features

* **kjrh120l:** add DHW power switch for dual Zone-1 units ([#196](https://github.com/tgenov/ha-iletcomfort/issues/196)) ([debf4e1](https://github.com/tgenov/ha-iletcomfort/commit/debf4e1f183c4dbc32206a10a499e87ac472f0ad))

## [0.26.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.25.0...v0.26.0) (2026-11-26)


### Features

* add integration brand icon and enable full HACS validation ([#185](https://github.com/tgenov/ha-iletcomfort/issues/185)) ([f8f327f](https://github.com/tgenov/ha-iletcomfort/commit/f8f327f3439ebcd62e80164b857dfe9da8400f93))

## [0.25.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.24.0...v0.25.0) (2026-11-26)


### Features

* **atw:** expose verified 0x10 sensors (water flow, DC bus, EXV) ([#178](https://github.com/tgenov/ha-iletcomfort/issues/178)) ([f0588d1](https://github.com/tgenov/ha-iletcomfort/commit/f0588d11fccf8388e9a47736f163db547480a6dd))


### Bug Fixes

* address EPIC [#173](https://github.com/tgenov/ha-iletcomfort/issues/173) code review findings and require clean-context self-review ([#184](https://github.com/tgenov/ha-iletcomfort/issues/184)) ([108e17b](https://github.com/tgenov/ha-iletcomfort/commit/108e17b58cdc853111666f3515e4070f88ae7ac8))

## [0.24.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.23.0...v0.24.0) (2026-11-26)


### Features

* **diagnostics:** preserve raw frames per subtype and expose protocol probe state ([#174](https://github.com/tgenov/ha-iletcomfort/issues/174)) ([eeb767f](https://github.com/tgenov/ha-iletcomfort/commit/eeb767f3d39a7cb4c70ef720ca1031fe5aa94c8e))

## [0.23.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.22.0...v0.23.0) (2026-11-26)


### Features

* **atw:** poll subtype 0x0A for compressor run hours ([#164](https://github.com/tgenov/ha-iletcomfort/issues/164)) ([7a4b257](https://github.com/tgenov/ha-iletcomfort/commit/7a4b257f519a1a4295b2bf56e26f747ef62b755f))

## [0.22.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.21.0...v0.22.0) (2026-11-25)


### Features

* decode the C3 basic layout of 171H120F units ([#124](https://github.com/tgenov/ha-iletcomfort/issues/124)) ([#146](https://github.com/tgenov/ha-iletcomfort/issues/146)) ([cd3f759](https://github.com/tgenov/ha-iletcomfort/commit/cd3f759cbc8fcc70d5acf70f0c7661c37167066e))

## [0.21.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.20.1...v0.21.0) (2026-11-25)


### Features

* **atw:** poll subtype 0x10 live telemetry when supported ([#160](https://github.com/tgenov/ha-iletcomfort/issues/160)) ([980eb6a](https://github.com/tgenov/ha-iletcomfort/commit/980eb6aecb4950bf79612f4a9c8632124c0994fc))

## [0.20.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.20.0...v0.20.1) (2026-11-25)


### Bug Fixes

* **kjrh120l:** keep DHW setpoint and climate consistent when Zone 1 is off ([#158](https://github.com/tgenov/ha-iletcomfort/issues/158)) ([7e8924a](https://github.com/tgenov/ha-iletcomfort/commit/7e8924a4df7e224a165782a4e1596cbf54a81b92))

## [0.20.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.19.1...v0.20.0) (2026-11-25)


### Features

* **kjrh120l:** decode outdoor temperature from status body[57] ([#156](https://github.com/tgenov/ha-iletcomfort/issues/156)) ([f9cf9a3](https://github.com/tgenov/ha-iletcomfort/commit/f9cf9a3d108ebafa06397b8b26229be78dc6b9e2))

## [0.19.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.19.0...v0.19.1) (2026-11-25)


### Bug Fixes

* suppress ATW active schedule-slot sensor frames ([#153](https://github.com/tgenov/ha-iletcomfort/issues/153)) ([cca9a2b](https://github.com/tgenov/ha-iletcomfort/commit/cca9a2bf5ef5a1d6fbe00f6f6991f1762512c185))

## [0.19.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.18.4...v0.19.0) (2026-11-25)


### Features

* **kjrh120l:** control Zone 1 setpoint, run mode and Zone 1 power ([#149](https://github.com/tgenov/ha-iletcomfort/issues/149)) ([52982cd](https://github.com/tgenov/ha-iletcomfort/commit/52982cd19e557669a5ea3e9738b4c0e3643b0dd3))

## [0.18.4](https://github.com/tgenov/ha-iletcomfort/compare/v0.18.3...v0.18.4) (2026-11-17)


### Bug Fixes

* decode NØRDIS 27-byte ATW status and template sensor frames ([#137](https://github.com/tgenov/ha-iletcomfort/issues/137)) ([64ab779](https://github.com/tgenov/ha-iletcomfort/commit/64ab77983f2b92664732d2c9b611deb60eeceddf))

## [0.18.3](https://github.com/tgenov/ha-iletcomfort/compare/v0.18.2...v0.18.3) (2026-09-21)


### Bug Fixes

* decode Galmet ATW power state ([#116](https://github.com/tgenov/ha-iletcomfort/issues/116)) ([d761410](https://github.com/tgenov/ha-iletcomfort/commit/d761410f770ee46a63b767e9698f2f80b57eae6f))

## [0.18.2](https://github.com/tgenov/ha-iletcomfort/compare/v0.18.1...v0.18.2) (2026-09-21)


### Bug Fixes

* decode Galmet ATW status variant ([#114](https://github.com/tgenov/ha-iletcomfort/issues/114)) ([db4acc4](https://github.com/tgenov/ha-iletcomfort/commit/db4acc4ce82113b70a61b36e644a9aef150d59d7))

## [0.18.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.18.0...v0.18.1) (2026-09-18)


### Bug Fixes

* suppress ATW placeholder sensor values ([#102](https://github.com/tgenov/ha-iletcomfort/issues/102)) ([97a0335](https://github.com/tgenov/ha-iletcomfort/commit/97a0335a3f3c2266a43b1bbff6deb266f263bce4))

## [0.18.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.17.0...v0.18.0) (2026-09-12)


### Features

* use MQTT status pushes as heartbeat ([#98](https://github.com/tgenov/ha-iletcomfort/issues/98)) ([1b4a331](https://github.com/tgenov/ha-iletcomfort/commit/1b4a33158a9d31498e1b757a2d3a16932a4d0a4e))

## [0.17.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.16.0...v0.17.0) (2026-09-11)


### Features

* show device model in Home Assistant ([#95](https://github.com/tgenov/ha-iletcomfort/issues/95)) ([5d5e3ad](https://github.com/tgenov/ha-iletcomfort/commit/5d5e3adb79d1aaa180311de087a2df8af349f6b8))

## [0.16.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.15.0...v0.16.0) (2026-09-11)


### Features

* add safe semantic parser probe ([#91](https://github.com/tgenov/ha-iletcomfort/issues/91)) ([49d4256](https://github.com/tgenov/ha-iletcomfort/commit/49d42568ac888b1f5d0c9488eff7cd44d89afe9e))
* extract Weex semantic API catalogues ([#89](https://github.com/tgenov/ha-iletcomfort/issues/89)) ([1d9b09e](https://github.com/tgenov/ha-iletcomfort/commit/1d9b09ef8c036b052a8165d71e05cdb7375868ed))


### Bug Fixes

* retain semantic operation direction in findings ([#92](https://github.com/tgenov/ha-iletcomfort/issues/92)) ([853e21a](https://github.com/tgenov/ha-iletcomfort/commit/853e21ae7aee1c19203ae07a99a810ac802da2a7))

## [0.15.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.14.2...v0.15.0) (2026-09-11)


### Features

* **mqtt:** capture scoped command frames ([#79](https://github.com/tgenov/ha-iletcomfort/issues/79)) ([2ee3111](https://github.com/tgenov/ha-iletcomfort/commit/2ee3111291e722d298f9f3ca39ee1f054904a270))

## [0.14.2](https://github.com/tgenov/ha-iletcomfort/compare/v0.14.1...v0.14.2) (2026-09-11)


### Bug Fixes

* fall back to AQUAPURA outlet temperature ([#76](https://github.com/tgenov/ha-iletcomfort/issues/76)) ([0fdd83b](https://github.com/tgenov/ha-iletcomfort/commit/0fdd83b2e7a31e09b6c4fef2d452e28e0a559494))

## [0.14.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.14.0...v0.14.1) (2026-09-11)


### Bug Fixes

* hide temperature controls in fan-only mode ([#73](https://github.com/tgenov/ha-iletcomfort/issues/73)) ([d7776d1](https://github.com/tgenov/ha-iletcomfort/commit/d7776d1663a4f1cc88d8a242812956d3b4902bff))

## [0.14.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.13.0...v0.14.0) (2026-09-11)


### Features

* renew MQTT certificates before expiry ([#70](https://github.com/tgenov/ha-iletcomfort/issues/70)) ([31dcc97](https://github.com/tgenov/ha-iletcomfort/commit/31dcc970b5a4c8e1adf848658141053def5cd8d5))

## [0.13.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.12.1...v0.13.0) (2026-09-10)


### Features

* split KJRH-120L dual setpoint readings ([#67](https://github.com/tgenov/ha-iletcomfort/issues/67)) ([d763bed](https://github.com/tgenov/ha-iletcomfort/commit/d763bed08e9769182e56150df3ed3520d720b9b2))

## [0.12.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.12.0...v0.12.1) (2026-09-10)


### Bug Fixes

* add missing bA outdoor-range fault code ([#65](https://github.com/tgenov/ha-iletcomfort/issues/65)) ([60a918c](https://github.com/tgenov/ha-iletcomfort/commit/60a918cd8608aabc2d644462d73ae1981f8e4188))

## [0.12.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.11.0...v0.12.0) (2026-09-10)


### Features

* add explicit phone app coexistence mode ([#63](https://github.com/tgenov/ha-iletcomfort/issues/63)) ([4273e72](https://github.com/tgenov/ha-iletcomfort/commit/4273e72570d6458ba5d74daa5e5d62de2bf2b6e9))

## [0.11.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.10.0...v0.11.0) (2026-09-10)


### Features

* expose C3 fault details on error sensor ([#61](https://github.com/tgenov/ha-iletcomfort/issues/61)) ([d04d091](https://github.com/tgenov/ha-iletcomfort/commit/d04d0918f2bb9221c9ac46081cd2e5affe02249d))

## [0.10.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.9.0...v0.10.0) (2026-09-10)


### Features

* track known KJRH-120L2 model code ([#59](https://github.com/tgenov/ha-iletcomfort/issues/59)) ([95fc73f](https://github.com/tgenov/ha-iletcomfort/commit/95fc73f04ea4dc49db2d83f71c66f7ab18f725ab))

## [0.9.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.8.3...v0.9.0) (2026-09-08)


### Features

* MQTT real-time status push (opt-in) that survives the login war ([#57](https://github.com/tgenov/ha-iletcomfort/issues/57)) ([e286c0f](https://github.com/tgenov/ha-iletcomfort/commit/e286c0ff97b92a5025435b8f0cbfd7e6994dc60a))

## [0.8.3](https://github.com/tgenov/ha-iletcomfort/compare/v0.8.2...v0.8.3) (2026-09-08)


### Bug Fixes

* reject unrecognized control layouts and recover model metadata ([#50](https://github.com/tgenov/ha-iletcomfort/issues/50)) ([30a42f3](https://github.com/tgenov/ha-iletcomfort/commit/30a42f3e85134fc0a68589eaa5ef20541f823997))

## [0.8.2](https://github.com/tgenov/ha-iletcomfort/compare/v0.8.1...v0.8.2) (2026-07-11)


### Bug Fixes

* only WARN on sustained cache-fallback failures, DEBUG for transient cloud/DNS blips ([#44](https://github.com/tgenov/ha-iletcomfort/issues/44)) ([#45](https://github.com/tgenov/ha-iletcomfort/issues/45)) ([ae74752](https://github.com/tgenov/ha-iletcomfort/commit/ae74752b4b93e5e7371979edd4a70d280514b5c2))

## [0.8.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.8.0...v0.8.1) (2026-06-09)


### Bug Fixes

* decode KJRH-120L power state (body[10]) and widen setpoint range to 20-70 ([#35](https://github.com/tgenov/ha-iletcomfort/issues/35)) ([#39](https://github.com/tgenov/ha-iletcomfort/issues/39)) ([b6eeaca](https://github.com/tgenov/ha-iletcomfort/commit/b6eeaca87117ef18e6a57b1320c17e65bda72f31))

## [0.8.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.7.3...v0.8.0) (2026-06-08)


### Features

* KJRH-120L power/setpoint control via short write commands ([#35](https://github.com/tgenov/ha-iletcomfort/issues/35)) ([#36](https://github.com/tgenov/ha-iletcomfort/issues/36)) ([f44da76](https://github.com/tgenov/ha-iletcomfort/commit/f44da76e1b3bfa57b0cc7e9158101a19cccf7731))

## [0.7.3](https://github.com/tgenov/ha-iletcomfort/compare/v0.7.2...v0.7.3) (2026-06-08)


### Bug Fixes

* clean KJRH-120L decode — correct DHW setpoint, suppress garbage status/temps ([#21](https://github.com/tgenov/ha-iletcomfort/issues/21), [#5](https://github.com/tgenov/ha-iletcomfort/issues/5)) ([#33](https://github.com/tgenov/ha-iletcomfort/issues/33)) ([ce714a0](https://github.com/tgenov/ha-iletcomfort/commit/ce714a0889c344b6f45a16ed06f5314e6924b4e1))

## [0.7.2](https://github.com/tgenov/ha-iletcomfort/compare/v0.7.1...v0.7.2) (2026-06-07)


### Bug Fixes

* send short query command for KJRH-120L (sn8 17100003) so it connects ([#21](https://github.com/tgenov/ha-iletcomfort/issues/21), [#5](https://github.com/tgenov/ha-iletcomfort/issues/5)) ([#31](https://github.com/tgenov/ha-iletcomfort/issues/31)) ([bd75839](https://github.com/tgenov/ha-iletcomfort/commit/bd75839e0400f0a51991f8222d307d253681da43))

## [0.7.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.7.0...v0.7.1) (2026-06-07)


### Bug Fixes

* suffix-mask appliance_code in diagnostics, logs, and repair card to avoid leaking device IDs ([#28](https://github.com/tgenov/ha-iletcomfort/issues/28)) ([ff48084](https://github.com/tgenov/ha-iletcomfort/commit/ff480849f63f2df106a9804c2ff59a658d3e9cb3))

## [0.7.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.6.0...v0.7.0) (2026-06-05)


### Features

* sn8 model-decode profiles (ATW status [#22](https://github.com/tgenov/ha-iletcomfort/issues/22), AQUAPURA water temp [#12](https://github.com/tgenov/ha-iletcomfort/issues/12)) ([#25](https://github.com/tgenov/ha-iletcomfort/issues/25)) ([b74a9b8](https://github.com/tgenov/ha-iletcomfort/commit/b74a9b84fd600b8d8d88d0e6febcc5f96d2b8a20))

## [0.6.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.5.1...v0.6.0) (2026-06-04)


### Features

* surface appliance metadata in diagnostics to enable model-specific decoding ([90f6a98](https://github.com/tgenov/ha-iletcomfort/commit/90f6a98700b2252b5fcd6e5262afcdab8f79c4a3))
* surface appliance metadata in diagnostics to enable model-specific decoding ([2cae197](https://github.com/tgenov/ha-iletcomfort/commit/2cae197ed935c5f498e828245853c7629de6b9ed))

## [0.5.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.5.0...v0.5.1) (2026-05-30)


### Bug Fixes

* correct ODU Current scaling and compressor detection for MSC-70D2N8-A ([#11](https://github.com/tgenov/ha-iletcomfort/issues/11)) ([dd9d862](https://github.com/tgenov/ha-iletcomfort/commit/dd9d8629cc747fe31d764dbd3eff3bbd9b01ac84))

## [0.5.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.4.0...v0.5.0) (2026-05-29)


### Features

* group entities under a Device and add ODU Current sensor ([f72727f](https://github.com/tgenov/ha-iletcomfort/commit/f72727faf3780ece70055dd0ddc0d36d5363164a))
* group entities under a Device and add ODU Current sensor ([5afd917](https://github.com/tgenov/ha-iletcomfort/commit/5afd917d18f3b5fd37fa8316fa79f83a41f8090e))

## [0.4.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.3.0...v0.4.0) (2026-05-29)


### Features

* add diagnostics download, issue forms, and troubleshooting guide ([f916f19](https://github.com/tgenov/ha-iletcomfort/commit/f916f1970ffaa106f3a961daa89c0e166d41396c))
* add diagnostics download, issue forms, and troubleshooting guide ([e6df83d](https://github.com/tgenov/ha-iletcomfort/commit/e6df83de94d538564eca90e3dee96fad1e68ab79))

## [0.3.0](https://github.com/tgenov/ha-iletcomfort/compare/v0.2.1...v0.3.0) (2026-05-28)


### Features

* surface device-offline state as a Home Assistant Repair card ([0578321](https://github.com/tgenov/ha-iletcomfort/commit/0578321f19214d934afca5dcaaac679e1d6c0986))
* surface device-offline state as a Home Assistant Repair card ([153fd38](https://github.com/tgenov/ha-iletcomfort/commit/153fd38426c764c883a0efd3b185e20d8c89926e))

## [0.2.1](https://github.com/tgenov/ha-iletcomfort/compare/v0.2.0...v0.2.1) (2026-05-26)


### Bug Fixes

* handle truncated C3 frames and stop warning spam ([#5](https://github.com/tgenov/ha-iletcomfort/issues/5)) ([5c642be](https://github.com/tgenov/ha-iletcomfort/commit/5c642be5bf5ef5044103e210448590b68bca41fc))
* handle truncated C3 frames and stop warning spam ([#5](https://github.com/tgenov/ha-iletcomfort/issues/5)) ([8d4900f](https://github.com/tgenov/ha-iletcomfort/commit/8d4900f10ae2fd318a84be2e632eff821997618a))
* reject 14-byte sensor frames and stop cache-fallback warning spam ([f0ead5d](https://github.com/tgenov/ha-iletcomfort/commit/f0ead5d7e7fceb40c196e2358ecf2c5c8c3311d1))
* require full sensor data block before accepting a frame ([8f30a10](https://github.com/tgenov/ha-iletcomfort/commit/8f30a10c9a0ebc4e65bbf2684744964139ac90af))
