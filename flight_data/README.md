# Local flight data

Place RosBag flight-test data here for local use, for example:

```text
flight_data/test_001/
├── metadata.yaml
└── airship_data_2026-01-16_21-08-20_0.db3
```

The repository `.gitignore` excludes this directory's contents by default so raw flight data is not accidentally pushed to GitHub.

From the repository root with the Dashboard environment activated, run:

```bash
python -m airship_dashboard.main --source rosbag --bag-dir flight_data/test_001
```

On Windows PowerShell, you can also run:

```powershell
.\scripts\run_rosbag.ps1 -BagDirectory ".\flight_data\test_001"
```
