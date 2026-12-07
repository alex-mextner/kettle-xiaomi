# ODROID deployed kettle source snapshot

This branch preserves the two integration directories actually installed on
odroidn2 on 7 December 2026. The files were copied without changing the running
Home Assistant deployment. It is a recovery snapshot, not a new release or a
claim that the integration has completed its acceptance testing.

- `custom_components/kettle_cutoff`: the deployed adaptive cutoff integration.
- `custom_components/yunmi_kettle`: the deployed Yunmi BLE integration, reporting
  version 0.2.0, including the local polling and connection patches.
- The Yunmi upstream is https://github.com/opravdin/hass-yunmi-kettle-ble.

The previously saved adaptive cutoff candidate is retained separately at
`chore/odroid-sync-20261207`, commit
`ed4bee01e9e13aa086f6003da5197d20a2e9d0c6`. That candidate includes its original
regression tests and additional plug-restoration guards absent from the deployed
copy. Neither this snapshot nor publishing the candidate changes production.
Applying those guards is a separate runtime change requiring its normal checks.
