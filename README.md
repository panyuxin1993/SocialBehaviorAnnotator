# Social Behavior Annotator

Desktop toolbox for manual social-behavior annotation from video and timestamps.

## Features
- Load a video file (`.mp4`, `.avi`, `.mov`, `.mkv`)
- Load timestamps from `.npy` or `.json`
- Load or create annotation table in `.csv` / `.xlsx`
- Optional tracking CSV overlay (per-frame subject centers, e.g. `example_data/TQT.csv`)
- GUI layout:
  - **Left:** video (top) and navigator + ethogram (bottom)
  - **Right:** full-height event controls, role table, and a bottom **Console** log
- Save event annotations back to the table format
- Export MP4 clips of the current event, selected event types (with padding), or a custom start/end window, each with a matching `{clip}_ts.npy` timestamp file and an optional ethogram strip (selected animals and event types, playhead moving with the clip)
- Optional full-frame extraction fallback for slow random video access

## Requirements
- Python 3.10+
- PySide6
- opencv-python
- numpy
- pandas
- openpyxl

Install:

```bash
pip install PySide6 opencv-python numpy pandas openpyxl matplotlib
```

## Launch

```bash
python -m app
```

## Quick Start
1. Launch app.
2. `File -> Open project inputs`.
3. In the dialog, set or browse to:
   - video file
   - timestamp file (`.npy` or `.json`)
   - annotation table (use **Open…** for an existing `.csv`/`.xlsx`, or **Save as new…** for a new file)
   - optional tracking CSV (same basename as video, e.g. `TQT.csv` next to `TQT.mp4`)
4. If a new table is created, enter comma-separated animal names when prompted.
5. Navigate frames with slider or jump box.
6. In right panel:
   - set event start/end
   - choose event type
   - select roles per animal (then click frame to capture role coordinate)
   - add notes
   - submit event
7. Save anytime via `File -> Save annotations`.
8. Export clips via `File -> Export video clips…` (current event, selected types with padding, or a custom time window marked from the playhead). Each clip is written with a `{clip}_ts.npy` sidecar so it can be reopened as a project. Optionally burn an ethogram under the video with selected animals, event types, and a moving playhead.

## Timestamp JSON Format
Supported JSON payloads:

```json
[1712499000.123, 1712499000.156, 1712499000.189]
```

or

```json
{"timestamps": [1712499000.123, 1712499000.156]}
```

## Configuration

Default event types (abbreviation, full name, ethogram color) live in [`config/event_types.csv`](config/event_types.csv). See [`config/README.md`](config/README.md) for the CSV format and example files.

## Notes
- `winner` and `loser` are only valid for rows where `initiator` or `victim` is checked.
- Saved table stores both datetime and unix timestamp fields.
- Use `File -> Extract all frames (fallback mode)` when direct frame seeking is too slow.

