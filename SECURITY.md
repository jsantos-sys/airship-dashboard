# Security and data-handling notes

This repository is designed as a read-only engineering telemetry tool, but flight-test data can still be sensitive.

## Do not commit by default

The `.gitignore` excludes common RosBag, ArduPilot and local-flight-data formats, including `.db3`, `.mcap`, `.bag`, `.tlog`, `.ulg` and local `flight_data/` contents.

Before every public push, review:

```powershell
git status
git diff --cached
```

Check for:

- raw flight-test data;
- vehicle identifiers or private coordinates;
- API tokens, credentials or SSH keys;
- internal URLs or infrastructure details;
- proprietary message definitions not approved for publication;
- third-party logos or material without publication permission.

## Flight-control boundary

The application must remain read-only unless a separate, formally reviewed control architecture is approved. Do not expose vehicle-command, arming, mission-upload or failsafe-changing endpoints from this dashboard by default.
