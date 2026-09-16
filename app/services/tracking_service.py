from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from app.services.timestamp_service import TimestampService


# ``{temp_id}_{bodypart}_x`` / ``_y`` — bodypart is the final token before axis.
_BODYPART_XY_RE = re.compile(r"^(.+)_([^_]+)_(x|y)$", re.IGNORECASE)
_SUBJECT_AREA_RE = re.compile(r"^(.+)_area$", re.IGNORECASE)
_SUBJECT_PERIMETER_RE = re.compile(r"^(.+)_perimeter$", re.IGNORECASE)

# Prefer these bodyparts (in order) when choosing a primary pose for kinematics/overlay labels.
_PRIMARY_BODYPART_PREFERENCE = ("center", "centroid", "body", "nose", "head", "kp0")


@dataclass(frozen=True)
class SubjectFrame:
    """One tracked object at a single timestamp, with optional keypoints."""

    keypoints: dict[str, tuple[float, float]] = field(default_factory=dict)
    area: float | None = None
    perimeter: float | None = None

    @property
    def x(self) -> float:
        return self.primary_xy()[0]

    @property
    def y(self) -> float:
        return self.primary_xy()[1]

    def primary_xy(self) -> tuple[float, float]:
        if not self.keypoints:
            raise ValueError("SubjectFrame has no keypoints")
        for name in _PRIMARY_BODYPART_PREFERENCE:
            if name in self.keypoints:
                return self.keypoints[name]
        # Fall back to the first bodypart in stable sorted order.
        first = sorted(self.keypoints.keys(), key=str.lower)[0]
        return self.keypoints[first]


class TrackingService:
    """Per-frame object poses from a tracking CSV.

    Supports columns like:
    - ``{temp_id}_center_x`` / ``{temp_id}_center_y``
    - ``{temp_id}_{bodypart}_x`` / ``{temp_id}_{bodypart}_y`` (e.g. ``kp0``, ``kp1``)
    - optional ``{temp_id}_area`` / ``{temp_id}_perimetuer``
    """

    def __init__(self) -> None:
        self.source_path: Path | None = None
        self.subjects: list[str] = []
        self.bodyparts: list[str] = []
        self._unix_times: list[float] = []
        self._frames: list[dict[str, SubjectFrame]] = []
        self._clip_ids: list[str] = []
        #: Max |video_ts - tracking_ts| for a row to count as available (derived on load).
        self._max_match_delta: float = 0.1

    @property
    def is_loaded(self) -> bool:
        return bool(self._unix_times)

    @property
    def row_count(self) -> int:
        return len(self._unix_times)

    def clear(self) -> None:
        self.source_path = None
        self.subjects = []
        self.bodyparts = []
        self._unix_times = []
        self._frames = []
        self._clip_ids = []
        self._max_match_delta = 0.1

    def load_file(self, tracking_path: str | Path) -> None:
        path = Path(tracking_path)
        if not path.is_file():
            raise FileNotFoundError(f"Tracking file not found: {path}")

        df = pd.read_csv(path, encoding="utf-8-sig")
        if df.empty:
            raise ValueError(f"Tracking file is empty: {path}")

        columns = [str(c).strip() for c in df.columns]
        df.columns = columns

        keypoint_cols = _keypoint_column_map(columns)
        area_cols = _subject_scalar_column_map(columns, _SUBJECT_AREA_RE)
        perimeter_cols = _subject_scalar_column_map(columns, _SUBJECT_PERIMETER_RE)
        if not keypoint_cols:
            raise ValueError(
                "No tracking position columns found. Expected pairs like "
                "'{temp_id}_center_x'/'_y' or '{temp_id}_{bodypart}_x'/'_y' "
                "(e.g. 'obj1_kp0_x', 'obj1_kp0_y')."
            )

        time_col = _pick_column(columns, ("timestamp", "unix_timestamp", "time", "cam_frame_time"))
        if time_col is None:
            raise ValueError("Tracking CSV must include a 'timestamp' column.")

        clip_col = _pick_column(columns, ("clip", "clip_id", "video_id"))

        subjects = sorted(keypoint_cols.keys())
        bodyparts = sorted(
            {bp for parts in keypoint_cols.values() for bp in parts.keys()},
            key=str.lower,
        )
        unix_times: list[float] = []
        frames: list[dict[str, SubjectFrame]] = []
        clip_ids: list[str] = []

        for _, row in df.iterrows():
            raw_ts = row.get(time_col)
            if pd.isna(raw_ts):
                continue
            try:
                unix_times.append(TimestampService._normalize_unix_seconds(float(raw_ts)))
            except (TypeError, ValueError):
                continue

            frame_data: dict[str, SubjectFrame] = {}
            for subject_id, bodypart_cols in keypoint_cols.items():
                keypoints: dict[str, tuple[float, float]] = {}
                for bodypart, (x_col, y_col) in bodypart_cols.items():
                    xy = _read_xy(row.get(x_col), row.get(y_col))
                    if xy is not None:
                        keypoints[bodypart] = xy
                if not keypoints:
                    continue
                area_col = area_cols.get(subject_id)
                perim_col = perimeter_cols.get(subject_id)
                area = _read_positive_scalar(row.get(area_col)) if area_col else None
                perimeter = _read_positive_scalar(row.get(perim_col)) if perim_col else None
                frame_data[subject_id] = SubjectFrame(
                    keypoints=keypoints, area=area, perimeter=perimeter
                )
            frames.append(frame_data)
            if clip_col is not None:
                clip_ids.append(str(row.get(clip_col, "")).strip())
            else:
                clip_ids.append("")

        if not unix_times:
            raise ValueError(f"No valid timestamps parsed from {path}")

        self.source_path = path
        self.subjects = subjects
        self.bodyparts = bodyparts
        self._unix_times = unix_times
        self._frames = frames
        self._clip_ids = clip_ids
        self._max_match_delta = _median_step_seconds(unix_times) * 2.0

    def poses_for_frame(
        self,
        frame_index: int,
        video_timestamps: list[float],
    ) -> dict[str, tuple[float, float]]:
        """Return subject_id → primary (x, y) for the closest tracking row to this video frame."""
        keypoints = self.keypoints_for_frame(frame_index, video_timestamps)
        return {sid: _primary_xy(parts) for sid, parts in keypoints.items()}

    def poses_for_unix(self, target_unix: float) -> dict[str, tuple[float, float]]:
        """Return subject_id → primary (x, y) for the closest tracking row to ``target_unix``."""
        keypoints = self.keypoints_for_unix(target_unix)
        return {sid: _primary_xy(parts) for sid, parts in keypoints.items()}

    def keypoints_for_frame(
        self,
        frame_index: int,
        video_timestamps: list[float],
    ) -> dict[str, dict[str, tuple[float, float]]]:
        """Return subject_id → bodypart → (x, y) for the closest tracking row."""
        row_idx = self._row_index_for_frame(frame_index, video_timestamps)
        if row_idx is None:
            return {}
        return self._keypoints_at_row(row_idx)

    def keypoints_for_unix(self, target_unix: float) -> dict[str, dict[str, tuple[float, float]]]:
        """Return subject_id → bodypart → (x, y) for the closest tracking row."""
        if not self.is_loaded:
            return {}
        if not self._timestamp_in_range(target_unix):
            return {}
        row_idx = self._nearest_row_index(target_unix)
        if abs(self._unix_times[row_idx] - target_unix) > self._max_match_delta:
            return {}
        return self._keypoints_at_row(row_idx)

    def _row_index_for_frame(
        self,
        frame_index: int,
        video_timestamps: list[float],
    ) -> int | None:
        if not self.is_loaded:
            return None

        if video_timestamps:
            idx = max(0, min(int(frame_index), len(video_timestamps) - 1))
            target_unix = float(video_timestamps[idx])
            if not self._timestamp_in_range(target_unix):
                return None
            row_idx = self._nearest_row_index(target_unix)
            if abs(self._unix_times[row_idx] - target_unix) > self._max_match_delta:
                return None
            return row_idx

        row_idx = int(frame_index)
        if row_idx < 0 or row_idx >= len(self._frames):
            return None
        return row_idx

    def _keypoints_at_row(self, row_idx: int) -> dict[str, dict[str, tuple[float, float]]]:
        if row_idx < 0 or row_idx >= len(self._frames):
            return {}
        frame = self._frames[row_idx]
        if not frame:
            return {}
        return {sid: dict(sf.keypoints) for sid, sf in frame.items() if sf.keypoints}

    def _poses_at_row(self, row_idx: int) -> dict[str, tuple[float, float]]:
        return {sid: _primary_xy(parts) for sid, parts in self._keypoints_at_row(row_idx).items()}

    def _timestamp_in_range(self, target_unix: float) -> bool:
        times = self._unix_times
        margin = self._max_match_delta
        return (times[0] - margin) <= target_unix <= (times[-1] + margin)

    def samples_in_unix_range(
        self,
        t_min: float,
        t_max: float,
    ) -> list[tuple[float, dict[str, SubjectFrame]]]:
        """Return ``(unix_time, subject frames)`` for rows in ``[t_min, t_max]``."""
        if not self.is_loaded or t_max < t_min:
            return []
        out: list[tuple[float, dict[str, SubjectFrame]]] = []
        for t, frame in zip(self._unix_times, self._frames):
            if t < t_min or t > t_max:
                continue
            if frame:
                out.append((t, dict(frame)))
        return out

    def _nearest_row_index(self, target_unix: float) -> int:
        times = self._unix_times
        pos = bisect.bisect_left(times, target_unix)
        if pos <= 0:
            return 0
        if pos >= len(times):
            return len(times) - 1
        before = pos - 1
        if abs(times[before] - target_unix) <= abs(times[pos] - target_unix):
            return before
        return pos


def _primary_xy(keypoints: dict[str, tuple[float, float]]) -> tuple[float, float]:
    for name in _PRIMARY_BODYPART_PREFERENCE:
        if name in keypoints:
            return keypoints[name]
    first = sorted(keypoints.keys(), key=str.lower)[0]
    return keypoints[first]


def rewrite_tracking_columns_with_mapping(
    columns: list[str],
    mapping: dict[str, str],
) -> tuple[list[str], int]:
    """Rename ``{temp_id}_*`` columns using ``mapping`` (temp_id → animal name).

    Returns ``(new_columns, renamed_subject_count)``. Unmapped subjects keep their IDs.
    """
    cleaned = {
        str(temp).strip(): str(animal).strip()
        for temp, animal in mapping.items()
        if str(temp).strip() and str(animal).strip()
    }
    if not cleaned:
        return list(columns), 0

    # Longest temp IDs first so prefixes like ``obj`` vs ``obj1`` do not collide.
    temps = sorted(cleaned.keys(), key=lambda t: (-len(t), t.lower()))
    renamed_subjects: set[str] = set()
    new_columns: list[str] = []

    for col in columns:
        replaced = False
        for temp_id in temps:
            animal = cleaned[temp_id]
            prefix = f"{temp_id}_"
            if col == temp_id:
                new_columns.append(animal)
                renamed_subjects.add(temp_id)
                replaced = True
                break
            if col.startswith(prefix):
                new_columns.append(f"{animal}_{col[len(prefix):]}")
                renamed_subjects.add(temp_id)
                replaced = True
                break
        if not replaced:
            new_columns.append(col)

    # Detect collisions after rename (two temps mapping to same animal would collide,
    # but 1:1 mapping already prevents that; still guard against existing name columns).
    seen: dict[str, int] = {}
    for name in new_columns:
        seen[name] = seen.get(name, 0) + 1
    dupes = [name for name, count in seen.items() if count > 1]
    if dupes:
        raise ValueError(
            "Renamed tracking columns collide: "
            + ", ".join(sorted(dupes)[:8])
            + ("" if len(dupes) <= 8 else "…")
        )

    return new_columns, len(renamed_subjects)


def export_tracking_csv_with_mapped_names(
    source_path: str | Path,
    dest_path: str | Path,
    mapping: dict[str, str],
) -> tuple[Path, int]:
    """Write a tracking CSV copy with temp IDs renamed to mapped animal names.

    Returns ``(dest_path, renamed_subject_count)``.
    """
    src = Path(source_path)
    dst = Path(dest_path)
    if not src.is_file():
        raise FileNotFoundError(f"Tracking file not found: {src}")
    if not mapping:
        raise ValueError("ID mapping is empty — map at least one temporary ID first.")

    df = pd.read_csv(src, encoding="utf-8-sig")
    if df.empty:
        raise ValueError(f"Tracking file is empty: {src}")

    columns = [str(c).strip() for c in df.columns]
    new_columns, renamed = rewrite_tracking_columns_with_mapping(columns, mapping)
    if renamed == 0:
        raise ValueError(
            "No tracking columns matched mapped temporary IDs. "
            "Check that id_mapping keys match subject prefixes in the CSV."
        )

    out = df.copy()
    out.columns = new_columns
    dst.parent.mkdir(parents=True, exist_ok=True)
    out.to_csv(dst, index=False, encoding="utf-8-sig")
    return dst, renamed


def _pick_column(columns: list[str], candidates: tuple[str, ...]) -> str | None:
    lower_map = {c.lower(): c for c in columns}
    for name in candidates:
        if name in lower_map:
            return lower_map[name]
    return None


def _subject_scalar_column_map(columns: list[str], pattern: re.Pattern[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for col in columns:
        m = pattern.match(col)
        if m:
            out[m.group(1)] = col
    return out


def _read_positive_scalar(value: object) -> float | None:
    if pd.isna(value):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(v) or v < 0:
        return None
    return v


def _keypoint_column_map(columns: list[str]) -> dict[str, dict[str, tuple[str, str]]]:
    """Map ``temp_id → bodypart → (x_col, y_col)`` from ``{id}_{bodypart}_x/y`` headers."""
    x_cols: dict[tuple[str, str], str] = {}
    y_cols: dict[tuple[str, str], str] = {}
    for col in columns:
        m = _BODYPART_XY_RE.match(col)
        if not m:
            continue
        temp_id, bodypart, axis = m.group(1), m.group(2), m.group(3).lower()
        key = (temp_id, bodypart)
        if axis == "x":
            x_cols[key] = col
        else:
            y_cols[key] = col

    out: dict[str, dict[str, tuple[str, str]]] = {}
    for key in sorted(set(x_cols) | set(y_cols), key=lambda item: (item[0].lower(), item[1].lower())):
        if key not in x_cols or key not in y_cols:
            continue
        temp_id, bodypart = key
        out.setdefault(temp_id, {})[bodypart] = (x_cols[key], y_cols[key])
    return out


def _median_step_seconds(times: list[float]) -> float:
    if len(times) < 2:
        return 0.1
    diffs = [times[i + 1] - times[i] for i in range(len(times) - 1) if times[i + 1] > times[i]]
    if not diffs:
        return 0.1
    diffs.sort()
    median = diffs[len(diffs) // 2]
    return max(0.05, float(median))


def _read_xy(x_val: object, y_val: object) -> tuple[float, float] | None:
    if pd.isna(x_val) or pd.isna(y_val):
        return None
    try:
        x = float(x_val)
        y = float(y_val)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(x) or not np.isfinite(y):
        return None
    if x < 0 or y < 0:
        return None
    return (x, y)
