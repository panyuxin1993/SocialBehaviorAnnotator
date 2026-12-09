# Social Behavior Annotator

Desktop toolbox for manual social-behavior annotation from video and timestamps.

## Features
- Load a video file (`.mp4`, `.avi`, `.mov`, `.mkv`)
- Load timestamps from `.npy` or `.json`
- Load or create annotation table in `.csv` / `.xlsx`
- Optional tracking CSV overlay (per-frame subject centers, e.g. `example_data/TQT.csv`)
- GUI layout:
  - **Left:** video (top), ethogram, and an ephys raster when a session is loaded (bottom)
  - **Right:** full-height event controls, role table, and a bottom **Console** log
- Save event annotations back to the table format
- Import behavior events from another `.csv` or `.xlsx`, skipping rows with the same start, end, initiator, and victims, then warn if one rat initiates overlapping events before saving
- Export MP4 clips of the current event, selected event types (with padding), or a custom start/end window, each with a matching `{clip}_ts.npy` timestamp file and an optional ethogram strip (selected animals and event types, playhead moving with the clip)
- Export a filtered annotation table (CSV or XLSX) for a custom time window, selected animals, and selected behavior event types
- Optional full-frame extraction fallback for slow random video access
- Load a Trodes/Kilosort session and show a spike raster on the same time axis as the ethogram, with each animal's behavior drawn on its neurons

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
9. Export a subset of the annotation table via `File -> Export annotations…`. Choose the entire recording or a custom start/end window (frame index or datetime, markable from the playhead), then select animals and behavior event types. Matching rows are written to a new `.csv` or `.xlsx` file.

## Ephys
1. `Ephys -> Load ephys session…`.
2. Choose the `.rec` folder. `camera_windows_offset_clean.csv` is filled in when it sits next to that folder.
3. Check animals, map each to an annotation animal, and check neurons. The list opens on Kilosort `good` units, and nothing is drawn until units are checked.
4. The raster opens under the ethogram. Both follow the playhead and the **Ethogram ± (s)** window. Initiator, victim, and environmental events for the mapped animal are drawn across that animal's spike rows.
5. `Ephys -> Choose neurons…` changes the selection. `Ephys -> Clear ephys` hides the raster.

Spike times are Kilosort sample indices into `timestamps.dat` (not `sample / sample_rate`, because the Trodes clock has gaps). Each timestamp is anchored with the `Din1.dat` header (`System_time_at_creation`, `Timestamp_at_creation`, `Clockrate`), then converted from Windows time to camera time with the offset CSV so it lines up with the video timestamps.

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

