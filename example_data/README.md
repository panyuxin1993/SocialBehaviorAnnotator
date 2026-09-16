# Example data

## `TQT.csv` (tracking)

Per-frame animal poses for overlay on video. Columns may use centers and/or keypoints.

| Column | Description |
|--------|-------------|
| `clip` | Optional clip / session id |
| `timestamp` | Frame time (unix seconds or ns, same normalization as timestamp files) |
| `{temp_id}_{bodypart}_x`, `{temp_id}_{bodypart}_y` | Pixel coordinates per object/bodypart (e.g. `rat003_center_x`, `obj1_kp0_y`) |
| `{temp_id}_area`, `{temp_id}_perimeter` | Optional shape metrics per subject (shown in Kinematics when present) |

`bodypart` can be `center`, `kp0`, `kp1`, etc. Primary pose for kinematics prefers `center` when available.

Load via **Tracking → Load tracking CSV…**, or optionally from **File → Open project inputs**. Use **Tracking → Map IDs…** to link temporary tracking IDs to annotation animal names (saved as `{tracking_stem}.id_mapping.json`). After mapping, **Tracking → Export tracking CSV with mapped names…** writes a copy of the tracking CSV with temp ID prefixes replaced by animal names (default `{stem}_named.csv`). Use the **Show tracking** checkbox on the video panel to toggle the overlay.

## `behavior_event_df.csv`

Example behavior annotation table (project-specific schema).
