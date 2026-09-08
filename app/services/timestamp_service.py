from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import numpy as np


class TimestampService:
    def __init__(self) -> None:
        self._raw_timestamps: list[int | float] = []
        self._unix_timestamps: list[float] = []

    def load_file(self, timestamp_path: str | Path) -> None:
        path = Path(timestamp_path)
        suffix = path.suffix.lower()

        if suffix == ".npy":
            values = np.load(path)
            if values.ndim > 1:
                values = values.reshape(-1)
            if np.issubdtype(values.dtype, np.integer):
                self._raw_timestamps = [int(v) for v in values.tolist()]
            else:
                self._raw_timestamps = [float(v) for v in values.tolist()]
            self._unix_timestamps = [
                self._normalize_unix_seconds(float(v)) for v in self._raw_timestamps
            ]
            return

        if suffix == ".json":
            with path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
            self._raw_timestamps, self._unix_timestamps = self._parse_json(payload)
            return

        raise ValueError(f"Unsupported timestamp file type: {path.suffix}")

    def _parse_json(self, payload: object) -> tuple[list[int | float], list[float]]:
        if isinstance(payload, list):
            if not payload:
                raise ValueError("Timestamp json list is empty.")
            first = payload[0]
            if isinstance(first, dict):
                if "cam_frame_time" in first:
                    raw = [
                        self._coerce_raw_value(item["cam_frame_time"])
                        for item in payload
                        if isinstance(item, dict) and "cam_frame_time" in item
                    ]
                elif "timestamp" in first:
                    raw = [
                        self._coerce_raw_value(item["timestamp"])
                        for item in payload
                        if isinstance(item, dict) and "timestamp" in item
                    ]
                else:
                    raise ValueError(
                        "Unsupported json list[dict] timestamp format. "
                        "Expected key 'cam_frame_time' or 'timestamp'."
                    )
            else:
                raw = [self._coerce_raw_value(v) for v in payload]
            return raw, [self._normalize_unix_seconds(float(v)) for v in raw]

        if isinstance(payload, dict):
            if "timestamps" in payload and isinstance(payload["timestamps"], list):
                raw = [self._coerce_raw_value(v) for v in payload["timestamps"]]
                return raw, [self._normalize_unix_seconds(float(v)) for v in raw]
            if "unix_timestamps" in payload and isinstance(payload["unix_timestamps"], list):
                raw = [self._coerce_raw_value(v) for v in payload["unix_timestamps"]]
                return raw, [self._normalize_unix_seconds(float(v)) for v in raw]

        raise ValueError(
            "Unsupported json timestamp format. Expected one of: "
            "list[number], list[{cam_frame_time|timestamp}], or {timestamps|unix_timestamps: [...]}"
        )

    @staticmethod
    def _coerce_raw_value(value: object) -> int | float:
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            return value
        return float(value)

    @staticmethod
    def _normalize_unix_seconds(value: float) -> float:
        """
        Normalize unix timestamps to seconds.
        Accepts common units:
        - seconds (~1e9..1e10)
        - milliseconds (~1e12..1e13)
        - microseconds (~1e15..1e16)
        - nanoseconds (~1e18..1e19)
        """
        abs_value = abs(value)
        if abs_value >= 1e18:  # nanoseconds
            return value / 1e9
        if abs_value >= 1e15:  # microseconds
            return value / 1e6
        if abs_value >= 1e12:  # milliseconds
            return value / 1e3
        return value

    @staticmethod
    def format_raw_timestamp(value: int | float) -> str:
        """Format a timestamp file value for ``ts_start`` / ``ts_end`` without unit conversion."""
        if isinstance(value, int):
            return str(value)
        if not np.isfinite(value):
            return ""
        if value == int(value):
            return str(int(value))
        return format(value, ".15g")

    def timestamp_for_frame(self, frame_index: int) -> tuple[str, float, str]:
        if not self._unix_timestamps:
            return "", 0.0, ""
        idx = max(0, min(frame_index, len(self._unix_timestamps) - 1))
        unix_value = float(self._unix_timestamps[idx])
        raw_text = self.format_raw_timestamp(self._raw_timestamps[idx])
        try:
            dt_value = datetime.fromtimestamp(unix_value).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        except (OverflowError, OSError, ValueError):
            dt_value = ""
        return dt_value, unix_value, raw_text

    def raw_timestamp_for_frame(self, frame_index: int) -> str:
        if not self._raw_timestamps:
            return ""
        idx = max(0, min(frame_index, len(self._raw_timestamps) - 1))
        return self.format_raw_timestamp(self._raw_timestamps[idx])

    def slice_raw(self, start_frame: int, end_frame: int) -> list[int | float]:
        """Raw timestamp-file values for an inclusive frame range."""
        if not self._raw_timestamps:
            return []
        start = max(0, int(start_frame))
        end = min(len(self._raw_timestamps) - 1, int(end_frame))
        if end < start:
            return []
        return list(self._raw_timestamps[start : end + 1])

    @staticmethod
    def save_raw_npy(path: str | Path, values: list[int | float]) -> Path:
        """Write raw timestamp values as ``{stem}_ts.npy`` (same convention as project load)."""
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        if all(isinstance(v, int) and not isinstance(v, bool) for v in values):
            array = np.asarray(values, dtype=np.int64)
        else:
            array = np.asarray(values, dtype=np.float64)
        np.save(out, array)
        return out

    @staticmethod
    def sidecar_path_for_video(video_path: str | Path) -> Path:
        """``clip.mp4`` → ``clip_ts.npy``, matching Open-project auto-suggest."""
        video = Path(video_path)
        return video.with_name(f"{video.stem}_ts.npy")

    @property
    def raw_timestamps(self) -> list[int | float]:
        return self._raw_timestamps

    @property
    def timestamps(self) -> list[float]:
        return self._unix_timestamps
