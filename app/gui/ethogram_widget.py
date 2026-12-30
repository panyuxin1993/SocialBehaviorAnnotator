from __future__ import annotations

import bisect
import math
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
from PySide6.QtCore import QRect, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from PySide6.QtWidgets import QWidget

# Max horizontal resolution for pre-rendered timeline (memory vs sharpness).
_MAX_TIMELINE_CACHE_WIDTH = 12000

from app.color_utils import fallback_event_type_hex, parse_event_color_hex
from app.config_loader import default_type_color_map
from app.services.annotation_service import annotation_datetime_to_unix, looks_like_full_datetime

_NY = ZoneInfo("America/New_York")
_CLIP_LEGEND_H = 22
PLOT_MARGIN = 6
# Time the loaded video does not cover. Darker than the in-video night (white) and day (218) bands.
OUTSIDE_VIDEO_BG = QColor(176, 176, 176)
OUTSIDE_VIDEO_BG_BOTTOM = QColor(158, 158, 158)


@dataclass(frozen=True)
class _CachedEthogramEvent:
    """Drawable event geometry, computed once when annotations or mapping change."""

    start_f: int
    end_f: int
    event_type: str
    type_key: str
    base_color: QColor
    initiators: frozenset[str]
    victims: frozenset[str]
    is_environmental: bool
    half: str


def plot_gutter(inner_width: int, has_labels: bool) -> tuple[int, int, int]:
    """Shared ethogram / ephys gutter: ``(margin, plot_x0, plot_w)``."""
    inner = max(1, int(inner_width))
    label_w = min(120, inner // 4) if has_labels else 0
    plot_x0 = PLOT_MARGIN + label_w
    plot_w = max(1, inner - plot_x0 - PLOT_MARGIN)
    return PLOT_MARGIN, plot_x0, plot_w


class EthogramWidget(QWidget):
    """Timeline of events over a sliding time window.

    The window is the playhead ± radius, and it may extend past the video to the
    annotation file. Time with no video frames is drawn on a gray background.
    """

    #: Emitted when ``set_data`` loads annotations — ``list[tuple[str, str]]`` of (type label, ``#RRGGBB``).
    legend_items_changed = Signal(list)
    #: ``(top_label, bottom_label)``. Both empty when comparison is cleared.
    comparison_changed = Signal(str, str)
    #: Project events or type colors changed. Ephys overlay listens for this.
    events_changed = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumHeight(90)
        self.events = pd.DataFrame()
        self.current_frame = 0
        self.total_frames = 1
        self.video_timestamps: list[float] = []
        self.animal_names: list[str] = []
        #: Half-width of the visible timeline in **seconds** (± around playhead).
        self.window_radius_seconds: float = 60.0
        #: Video FPS from project (used only when there is no per-frame timestamp list).
        self._video_fps: float = 0.0
        #: Full-video timeline raster; rebuilt only in ``set_data`` (not on every seek).
        self._timeline_cache: QImage | None = None
        self._cache_w: int = 0
        self._cache_h: int = 0
        #: Lowercased event ``type`` string → ``#RRGGBB`` from Annotation → Event types…
        self._type_color_overrides: dict[str, str] = {}
        #: Lowercased stored ``type`` cell (often abbr) → legend label (usually full type name).
        self._type_legend_labels: dict[str, str] = {}
        #: Lowercased ``type`` / ``abbr`` tokens for environmental (stimulus) events.
        self._environmental_types: set[str] = set()
        #: Second annotation table drawn in the lower half of each animal lane. ``None`` disables the split.
        self.compare_events: pd.DataFrame | None = None
        self.compare_top_label: str = "GT"
        self.compare_bottom_label: str = ""
        #: Empty strip on the right so the plot lines up with the ephys scrollbar.
        self._right_inset: int = 0
        #: Use the label gutter even when this ethogram has no animal names.
        self._match_ephys_gutter: bool = False
        #: Video timestamps trimmed to ``total_frames``, rebuilt in ``set_data``.
        self._ts_prefix: list[float] = []
        self._domain_lo: int = 0
        self._domain_hi: int = 0
        self._domain_ready: bool = False
        #: Unique primary / comparison events with axis frames already resolved.
        self._cached_events: list[_CachedEthogramEvent] = []
        self._cached_compare_events: list[_CachedEthogramEvent] = []
        #: Min/max axis frames from every parseable annotation, including duplicates.
        self._annotation_frame_lo: int | None = None
        self._annotation_frame_hi: int | None = None
        self._event_geometry_ready: bool = False

    @staticmethod
    def _color_hex(c: QColor) -> str:
        return f"#{c.red():02x}{c.green():02x}{c.blue():02x}"

    def set_playhead(self, frame: int) -> None:
        """Update current frame for drawing without rebuilding the timeline cache."""
        self.current_frame = int(frame)
        self.update()

    def set_window_radius_seconds(self, seconds: float) -> None:
        """Set ethogram half-window in seconds (± around current time) and repaint."""
        s = float(seconds)
        if s < 0.5:
            s = 0.5
        if s > 86400.0:
            s = 86400.0
        self.window_radius_seconds = s
        self.update()

    def frame_window(self) -> tuple[int, int]:
        """Inclusive axis frames visible around the playhead.

        Values can fall outside ``0 .. total_frames-1`` when the window reaches
        annotation times the video does not cover. Those frames use the video's
        average frame interval.
        """
        return self._frame_window()

    def set_right_inset(self, pixels: int) -> None:
        """Reserve ``pixels`` on the right so the plot matches the ephys raster."""
        px = max(0, int(pixels))
        if px == self._right_inset:
            return
        self._right_inset = px
        self.update()

    def set_match_ephys_gutter(self, enabled: bool) -> None:
        """Match the ephys label column so the time axes share a left edge."""
        enabled = bool(enabled)
        if enabled == self._match_ephys_gutter:
            return
        self._match_ephys_gutter = enabled
        self.update()

    def set_type_color_overrides(self, mapping: dict[str, str] | None) -> None:
        """Set per-type ethogram colors (keys matched case-insensitively on ``type``)."""
        self._type_color_overrides = {}
        if not mapping:
            return
        for k, v in mapping.items():
            key = str(k).strip().lower()
            if not key:
                continue
            raw = str(v).strip() if v is not None else ""
            nh = parse_event_color_hex(raw) if raw else None
            if not nh and raw:
                c = QColor(raw)
                if c.isValid():
                    nh = f"#{c.red():02x}{c.green():02x}{c.blue():02x}"
            if nh:
                self._type_color_overrides[key] = nh

    def apply_type_color_map(self, mapping: dict[str, str] | None) -> None:
        """Update colors only (e.g. after Event types…); rebuilds the timeline raster."""
        self.set_type_color_overrides(mapping)
        self._timeline_cache = None
        self._invalidate_event_geometry()
        self._emit_legend_items()
        self.update()
        self.repaint()
        self.events_changed.emit()

    def set_data(
        self,
        events: pd.DataFrame,
        current_frame: int,
        total_frames: int,
        video_timestamps: list[float] | None = None,
        animal_names: list[str] | None = None,
        fps: float | None = None,
        type_colors: dict[str, str] | None = None,
        type_legend_labels: dict[str, str] | None = None,
        environmental_types: set[str] | None = None,
    ) -> None:
        # Annotation / video metadata changed — drop cached bitmap (expensive rebuild once).
        self._timeline_cache = None
        self.events = events
        self.current_frame = current_frame
        self.total_frames = max(total_frames, 1)
        self.video_timestamps = video_timestamps or []
        self._ts_prefix = []
        self._domain_ready = False
        self._invalidate_event_geometry()
        self.animal_names = list(animal_names or [])
        if fps is not None and fps > 0:
            self._video_fps = float(fps)
        if type_colors is not None:
            self.set_type_color_overrides(type_colors)
        if type_legend_labels is not None:
            self._type_legend_labels = {
                str(k).strip().lower(): str(v).strip()
                for k, v in type_legend_labels.items()
                if str(k).strip() and str(v).strip()
            }
        else:
            self._type_legend_labels = {}
        if environmental_types is not None:
            self.set_environmental_types(environmental_types)
        self._apply_min_height()
        self._emit_legend_items()
        self.update()
        self.events_changed.emit()

    def set_comparison(
        self,
        events: pd.DataFrame,
        *,
        top_label: str = "GT",
        bottom_label: str = "",
    ) -> None:
        """Show ``events`` in the lower half of each lane. The project table stays on top."""
        self.compare_events = events
        self.compare_top_label = (top_label or "GT").strip() or "GT"
        self.compare_bottom_label = (bottom_label or "").strip() or "Pred"
        self._domain_ready = False
        self._timeline_cache = None
        self._invalidate_event_geometry()
        self._apply_min_height()
        self._emit_legend_items()
        self.comparison_changed.emit(self.compare_top_label, self.compare_bottom_label)
        self.update()

    def clear_comparison(self) -> None:
        """Restore single-layer lanes. No-op when comparison is already off."""
        if self.compare_events is None:
            return
        self.compare_events = None
        self.compare_top_label = "GT"
        self.compare_bottom_label = ""
        self._domain_ready = False
        self._timeline_cache = None
        self._invalidate_event_geometry()
        self._apply_min_height()
        self._emit_legend_items()
        self.comparison_changed.emit("", "")
        self.update()

    def _apply_min_height(self) -> None:
        n_lanes = max(1, len(self.animal_names))
        if self.compare_events is not None:
            self.setMinimumHeight(max(90, min(36 * n_lanes + 24, 520)))
        else:
            self.setMinimumHeight(max(90, min(22 * n_lanes + 24, 400)))

    def _emit_legend_items(self) -> None:
        """Publish unique event types and colors for the navigator legend."""
        pairs: list[tuple[str, str]] = []
        seen: set[str] = set()
        frames = [self._unique_events_df()]
        if self.compare_events is not None:
            frames.append(self._unique_events_df(self.compare_events))
        for df in frames:
            if df.empty or "type" not in df.columns:
                continue
            for _, row in df.iterrows():
                t = str(row.get("type", "")).strip()
                if not t or t.lower() == "nan":
                    continue
                key = t.lower()
                if key in seen:
                    continue
                seen.add(key)
                c = self._color_for_event_type(t)
                label = self._type_legend_labels.get(key, t)
                pairs.append((label, self._color_hex(c)))
        if not pairs:
            for t in ("fight", "chase", "head-butt", "defense", "rob food", "other"):
                c = self._color_for_event_type(t)
                pairs.append((t, self._color_hex(c)))
        self.legend_items_changed.emit(pairs)

    def refresh_legend(self) -> None:
        """Recompute legend entries from current events (call after wiring ``legend_items_changed``)."""
        self._emit_legend_items()

    @staticmethod
    def _to_int_or_none(value) -> int | None:
        if value is None:
            return None
        try:
            if isinstance(value, float) and math.isnan(value):
                return None
            if pd.isna(value):
                return None
            return int(float(value))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _names_in_cell(value) -> set[str]:
        if value is None:
            return set()
        try:
            if isinstance(value, float) and math.isnan(value):
                return set()
            if pd.isna(value):
                return set()
        except (TypeError, ValueError):
            return set()
        s = str(value).strip()
        if not s or s.lower() == "nan":
            return set()
        return {p.strip() for p in s.split(",") if p.strip()}

    def set_environmental_types(self, keys: set[str] | None) -> None:
        self._environmental_types = {str(k).strip().lower() for k in (keys or set()) if str(k).strip()}
        self._timeline_cache = None
        self._invalidate_event_geometry()

    def _event_type_key(self, row) -> str:
        return str(row.get("type", row.get("event_type", ""))).strip().lower()

    def _is_environmental_event(self, row) -> bool:
        """Arena-wide stimulus events span all ethogram lanes."""
        event_type = self._event_type_key(row)
        if event_type and event_type in self._environmental_types:
            return True
        return not self._names_in_cell(row.get("initiator", ""))

    def _ethogram_fill_color(self, base_color: QColor, *, alpha: int = 210) -> QColor:
        """Ensure light type colors remain visible on the white lane background."""
        c = QColor(base_color)
        if c.lightness() > 215:
            c = QColor(base_color).darker(125)
        c.setAlpha(alpha)
        return c

    def _color_for_event_type(self, event_type: str) -> QColor:
        key = event_type.strip().lower()
        ov = self._type_color_overrides.get(key)
        if ov:
            c = QColor(ov)
            if c.isValid():
                return c
        hex_color = default_type_color_map().get(key)
        if hex_color is None:
            h = (hash(key) % 360 + 360) % 360
            return QColor.fromHsl(h, 160, 150)
        c = QColor(hex_color)
        if not c.isValid():
            return QColor("#78909C")
        return c

    def _infer_fps(self) -> float:
        """Average frames-per-second from timestamps, else a safe default."""
        ts = self.video_timestamps
        tf = self.total_frames
        n = min(len(ts), tf) if ts and tf else 0
        if n >= 2:
            span = float(ts[n - 1]) - float(ts[0])
            if span > 0:
                return (n - 1) / span
        return 30.0

    def _radius_frames(self) -> int:
        """±window in frames when timestamps are unavailable (fps × seconds)."""
        fps = float(self._video_fps) if self._video_fps > 0 else self._infer_fps()
        return max(1, int(self.window_radius_seconds * fps))

    def _ensure_ts_prefix(self) -> list[float]:
        """Video timestamps limited to ``total_frames`` (the frames that can be shown)."""
        ts = self.video_timestamps
        n = min(len(ts), self.total_frames) if ts else 0
        if n >= 2 and len(self._ts_prefix) != n:
            self._ts_prefix = [float(ts[i]) for i in range(n)]
            self._domain_ready = False
            self._invalidate_event_geometry()
        elif n < 2 and self._ts_prefix:
            self._ts_prefix = []
            self._domain_ready = False
            self._invalidate_event_geometry()
        return self._ts_prefix

    def _timestamp_fps(self) -> float | None:
        """Average frame rate across the loaded timestamps."""
        arr = self._ensure_ts_prefix()
        if len(arr) >= 2:
            span = float(arr[-1]) - float(arr[0])
            if span > 0:
                return (len(arr) - 1) / span
        if self._video_fps > 0:
            return float(self._video_fps)
        inferred = self._infer_fps()
        return inferred if inferred > 0 else None

    def _axis_frame_for_unix(self, unix: float) -> int | None:
        """Map a unix time onto the ethogram axis.

        Times inside the video snap to the nearest video frame. Times outside
        continue at the average frame interval so annotation events keep their
        real spacing past the first and last timestamp.
        """
        arr = self._ensure_ts_prefix()
        if len(arr) < 2:
            return self._frame_from_unix(unix)
        t0 = float(arr[0])
        t1 = float(arr[-1])
        if t0 <= unix <= t1:
            return self._frame_from_unix(unix)
        fps = self._timestamp_fps()
        if fps is None or fps <= 0:
            return self._frame_from_unix(unix)
        if unix < t0:
            return int(round((unix - t0) * fps))
        return (len(arr) - 1) + int(round((unix - t1) * fps))

    def _window_edge_frame(self, unix: float, *, upper: bool) -> int:
        """Axis frame for one edge of the requested time window."""
        arr = self._ensure_ts_prefix()
        if len(arr) < 2:
            return 0
        last = len(arr) - 1
        t0 = float(arr[0])
        t1 = float(arr[-1])
        fps = self._timestamp_fps()
        if unix < t0 and fps:
            return int(round((unix - t0) * fps))
        if unix > t1 and fps:
            return last + int(round((unix - t1) * fps))
        if upper:
            return max(0, bisect.bisect_right(arr, unix) - 1)
        return min(last, max(0, bisect.bisect_left(arr, unix)))

    def _invalidate_event_geometry(self) -> None:
        self._event_geometry_ready = False
        self._cached_events = []
        self._cached_compare_events = []
        self._annotation_frame_lo = None
        self._annotation_frame_hi = None

    def _annotation_axis_frames(self) -> list[int]:
        """Axis frames of every parseable annotation start and end, including comparison."""
        self._ensure_event_geometry()
        frames: list[int] = []
        if self._annotation_frame_lo is not None:
            frames.append(self._annotation_frame_lo)
        if self._annotation_frame_hi is not None:
            frames.append(self._annotation_frame_hi)
        return frames

    def _axis_domain(self) -> tuple[int, int]:
        """Inclusive axis limits: the video, extended to the annotation file."""
        if self._domain_ready:
            return self._domain_lo, self._domain_hi
        last = max(0, self.total_frames - 1)
        lo, hi = 0, last
        self._ensure_event_geometry()
        if self._annotation_frame_lo is not None:
            lo = min(lo, self._annotation_frame_lo)
        if self._annotation_frame_hi is not None:
            hi = max(hi, self._annotation_frame_hi)
        if hi < lo:
            hi = lo
        self._domain_lo = lo
        self._domain_hi = hi
        self._domain_ready = True
        return lo, hi

    def _frame_window(self) -> tuple[int, int]:
        """[start, end] axis frames visible in the ethogram (inclusive)."""
        tf = max(0, self.total_frames - 1)
        current = max(0, min(self.current_frame, tf))
        half_sec = max(0.001, float(self.window_radius_seconds))
        domain_lo, domain_hi = self._axis_domain()
        arr = self._ensure_ts_prefix()

        if len(arr) >= 2:
            fi = min(current, len(arr) - 1)
            u = float(arr[fi])
            lo = self._window_edge_frame(u - half_sec, upper=False)
            hi = self._window_edge_frame(u + half_sec, upper=True)
            lo = max(domain_lo, min(lo, domain_hi))
            hi = max(lo, min(hi, domain_hi))
            return lo, hi

        radius = self._radius_frames()
        start = max(0, current - radius)
        end = min(tf, current + radius)
        target_span = min(tf, 2 * radius) if tf > 0 else 0
        actual_span = end - start
        if target_span > 0 and actual_span < target_span:
            missing = target_span - actual_span
            shift_left = min(start, missing)
            start -= shift_left
            end = min(tf, end + (missing - shift_left))
        start = max(domain_lo, min(start, domain_hi))
        end = max(start, min(end, domain_hi))
        return start, end

    def _unix_for_frame(self, frame_index: int) -> float | None:
        ts = self.video_timestamps
        if not ts:
            return None
        fi = max(0, min(int(frame_index), len(ts) - 1))
        return float(ts[fi])

    @staticmethod
    def _nearest_timestamp_index(ts: list[float], target_unix: float) -> int:
        """Nearest index in a sorted timestamp list. Ties keep the earlier frame."""
        n = len(ts)
        if n <= 1:
            return 0
        i = bisect.bisect_left(ts, target_unix)
        if i <= 0:
            return 0
        if i >= n:
            return n - 1
        before = ts[i - 1]
        after = ts[i]
        if abs(target_unix - before) <= abs(after - target_unix):
            return i - 1
        return i

    def _frame_from_unix(self, target_unix: float) -> int | None:
        arr = self._ensure_ts_prefix()
        if arr:
            return self._nearest_timestamp_index(arr, float(target_unix))
        ts = self.video_timestamps
        if not ts:
            return None
        floats = ts if ts and isinstance(ts[0], float) else [float(t) for t in ts]
        return self._nearest_timestamp_index(floats, float(target_unix))

    def _daytime_unix_segments(self, unix_lo: float, unix_hi: float) -> list[tuple[float, float]]:
        """9:00–21:00 America/New_York per calendar day, intersected with [unix_lo, unix_hi]."""
        if unix_hi <= unix_lo:
            return []
        start_dt = datetime.fromtimestamp(unix_lo, tz=_NY)
        end_dt = datetime.fromtimestamp(unix_hi, tz=_NY)
        out: list[tuple[float, float]] = []
        day = start_dt.date()
        end_day = end_dt.date()
        while day <= end_day:
            t0 = datetime.combine(day, time(9, 0, 0), tzinfo=_NY).timestamp()
            t1 = datetime.combine(day, time(21, 0, 0), tzinfo=_NY).timestamp()
            lo = max(t0, unix_lo)
            hi = min(t1, unix_hi)
            if lo < hi:
                out.append((lo, hi))
            day += timedelta(days=1)
        return out

    def _event_frame_span(self, row) -> tuple[int | None, int | None]:
        start = self._frame_from_datetime_str(row.get("date", None), row.get("start_time", None))
        end = self._frame_from_datetime_str(row.get("date", None), row.get("end_time", None))
        if end is None:
            end = start
        if start is None:
            return None, None
        end = max(end, start)
        return start, end

    def _unique_events_df(self, events: pd.DataFrame | None = None) -> pd.DataFrame:
        df = self.events if events is None else events
        if df is None or df.empty:
            return df if df is not None else pd.DataFrame()
        if "start_time" in df.columns:
            dedupe_cols = [c for c in ["start_time", "type", "other_notes"] if c in df.columns]
            if dedupe_cols:
                return df.drop_duplicates(subset=dedupe_cols)
        if "event_id" in df.columns:
            return df.drop_duplicates(subset=["event_id"])
        return df

    def _note_annotation_frame(self, frame: int) -> None:
        if self._annotation_frame_lo is None or frame < self._annotation_frame_lo:
            self._annotation_frame_lo = frame
        if self._annotation_frame_hi is None or frame > self._annotation_frame_hi:
            self._annotation_frame_hi = frame

    def _collect_annotation_frames(self, events: pd.DataFrame | None) -> None:
        """Record min/max axis frames from every parseable start and end."""
        if events is None or events.empty:
            return
        for _, row in events.iterrows():
            date_value = row.get("date", None)
            for column in ("start_time", "end_time"):
                unix = self._unix_from_datetime_cells(date_value, row.get(column, None))
                if unix is None:
                    continue
                frame = self._axis_frame_for_unix(unix)
                if frame is not None:
                    self._note_annotation_frame(int(frame))

    def _cached_event_from_row(self, row, half: str) -> _CachedEthogramEvent | None:
        start_f, end_f = self._event_frame_span(row)
        if start_f is None or end_f is None:
            return None
        event_type = str(row.get("type", row.get("event_type", "other")))
        return _CachedEthogramEvent(
            start_f=int(start_f),
            end_f=int(end_f),
            event_type=event_type,
            type_key=self._event_type_key(row),
            base_color=self._color_for_event_type(event_type),
            initiators=frozenset(self._names_in_cell(row.get("initiator", ""))),
            victims=frozenset(self._names_in_cell(row.get("victim", ""))),
            is_environmental=self._is_environmental_event(row),
            half=half,
        )

    def _records_from_events(self, events: pd.DataFrame | None, half: str) -> list[_CachedEthogramEvent]:
        unique_events = self._unique_events_df(events)
        if unique_events is None or unique_events.empty:
            return []
        records: list[_CachedEthogramEvent] = []
        for _, row in unique_events.iterrows():
            record = self._cached_event_from_row(row, half)
            if record is not None:
                records.append(record)
        return records

    def _ensure_event_geometry(self) -> None:
        """Resolve event axis frames once, until annotations or timestamps change."""
        if self._event_geometry_ready:
            return
        self._ensure_ts_prefix()
        self._annotation_frame_lo = None
        self._annotation_frame_hi = None
        self._collect_annotation_frames(self.events)
        comparing = self.compare_events is not None
        if comparing:
            self._collect_annotation_frames(self.compare_events)
            self._cached_events = self._records_from_events(self.events, "top")
            self._cached_compare_events = self._records_from_events(self.compare_events, "bottom")
        else:
            self._cached_events = self._records_from_events(self.events, "full")
            self._cached_compare_events = []
        self._event_geometry_ready = True

    @staticmethod
    def _frame_to_cache_x(
        frame_index: int,
        cache_w: int,
        last_frame_index: int,
        origin: int = 0,
    ) -> int:
        span = int(last_frame_index) - int(origin)
        if cache_w <= 1 or span <= 0:
            return 0
        f = max(int(origin), min(int(frame_index), int(last_frame_index)))
        return int((f - int(origin)) * (cache_w - 1) / span)

    @staticmethod
    def _lane_band(y0: int, rh: int, half: str) -> tuple[int, int]:
        """Pixel band inside a lane: full height, or the top/bottom half around a 1px divider."""
        if half == "full" or rh < 3:
            return y0, max(1, rh)
        mid = rh // 2
        if half == "top":
            return y0, max(1, mid)
        bot_y = y0 + mid + 1
        bot_h = (y0 + rh) - bot_y
        if bot_h < 1:
            return y0 + mid, max(1, rh - mid)
        return bot_y, bot_h

    def _cache_lane_rects(self, cache_h: int, n_lanes: int) -> list[tuple[int, int]]:
        lane_h = max(14.0, (cache_h - 4) / max(1, n_lanes))
        rects: list[tuple[int, int]] = []
        for lane in range(n_lanes):
            y0 = int(2 + lane * lane_h)
            y1 = int(min(cache_h - 2, y0 + int(lane_h) - 2))
            rects.append((y0, max(1, y1 - y0)))
        return rects

    def _paint_cached_events(
        self,
        painter: QPainter,
        events: pd.DataFrame | None,
        lane_rects: list[tuple[int, int]],
        half: str,
        cache_w: int,
        last_f: int,
        cache_h: int,
    ) -> None:
        if events is None:
            return
        self._ensure_event_geometry()
        records = self._cached_compare_events if events is self.compare_events else self._cached_events
        if not records:
            return
        animals = self.animal_names
        video_last = max(0, int(last_f))
        for record in records:
            start_f, end_f = record.start_f, record.end_f
            # The bitmap covers the video only. The parts past the timestamps are drawn live.
            if end_f < 0 or start_f > video_last:
                continue
            start_f = max(0, int(start_f))
            end_f = min(video_last, int(end_f))

            base_color = record.base_color
            initiators = record.initiators
            victims = record.victims
            is_environmental = record.is_environmental

            xa = self._frame_to_cache_x(start_f, cache_w, video_last)
            xb = self._frame_to_cache_x(end_f, cache_w, video_last) + 1
            if xb <= xa:
                xb = min(cache_w - 1, xa + 1)
            patch_w = max(2, xb - xa)

            if is_environmental:
                if half == "full":
                    bands = [(2, max(1, cache_h - 4))]
                else:
                    bands = [self._lane_band(y0, rh, half) for y0, rh in lane_rects]
                fill = self._ethogram_fill_color(base_color)
                for y0, rh in bands:
                    painter.fillRect(xa, y0, patch_w, rh, fill)
                    painter.setPen(QPen(QColor(0, 0, 0, 70), 1))
                    painter.drawRect(xa, y0, max(1, patch_w - 1), max(1, rh - 1))
                continue

            if animals:
                for lane, name in enumerate(animals):
                    if lane >= len(lane_rects):
                        break
                    y0, rh = lane_rects[lane]
                    if half != "full":
                        y0, rh = self._lane_band(y0, rh, half)
                    draw_init = name in initiators
                    draw_vict = name in victims
                    if not draw_init and not draw_vict:
                        continue
                    if draw_init:
                        c = QColor(base_color)
                        c.setAlpha(255)
                        painter.fillRect(xa, y0, patch_w, rh, c)
                    if draw_vict:
                        c = QColor(base_color)
                        c.setAlpha(128)
                        painter.fillRect(xa, y0, patch_w, rh, c)
                continue

            if half == "full":
                y0, rh = 2, max(1, cache_h - 4)
            else:
                y0, rh = lane_rects[0] if lane_rects else (2, max(1, cache_h - 4))
                y0, rh = self._lane_band(y0, rh, half)
            c = QColor(base_color)
            c.setAlpha(230)
            painter.fillRect(xa, y0, patch_w, rh, c)

    def _ensure_timeline_cache(self) -> None:
        if self._timeline_cache is not None and not self._timeline_cache.isNull():
            return
        self._build_timeline_cache()

    def _build_timeline_cache(self) -> None:
        """Rasterize the video timeline once (rest, daytime, events) for fast pan/zoom in paintEvent."""
        tf = max(1, self.total_frames)
        last_f = max(0, tf - 1)
        cache_w = min(_MAX_TIMELINE_CACHE_WIDTH, max(1, tf))
        n_lanes = max(1, len(self.animal_names))
        comparing = self.compare_events is not None
        row_px = 32 if comparing else 18
        cache_h = max(48, int(row_px * n_lanes + 20))

        img = QImage(cache_w, cache_h, QImage.Format_RGB32)
        img.fill(QColor(245, 245, 245))
        p = QPainter(img)
        try:
            p.setRenderHint(QPainter.Antialiasing, True)
            lane_rects = self._cache_lane_rects(cache_h, n_lanes)
            arr = self._ensure_ts_prefix()

            for y0, rh in lane_rects:
                p.fillRect(0, y0, cache_w, rh, QColor(255, 255, 255))
                if comparing:
                    by, bh = self._lane_band(y0, rh, "bottom")
                    p.fillRect(0, by, cache_w, bh, QColor(232, 232, 232))
                p.setPen(QPen(QColor(0, 0, 0, 50), 1))
                p.drawRect(0, y0, cache_w - 1, rh - 1)

                if len(arr) >= 2:
                    u0, u1 = arr[0], arr[-1]
                    for lo_u, hi_u in self._daytime_unix_segments(u0, u1):
                        fa = bisect.bisect_left(arr, lo_u)
                        fb = bisect.bisect_right(arr, hi_u) - 1
                        fa = max(0, min(fa, last_f))
                        fb = max(0, min(fb, last_f))
                        xa = self._frame_to_cache_x(fa, cache_w, last_f)
                        xb = self._frame_to_cache_x(fb, cache_w, last_f)
                        span_w = max(1, xb - xa + 1)
                        if comparing:
                            ty, th = self._lane_band(y0, rh, "top")
                            by, bh = self._lane_band(y0, rh, "bottom")
                            p.fillRect(xa, ty, span_w, th, QColor(218, 218, 218))
                            p.fillRect(xa, by, span_w, bh, QColor(208, 208, 208))
                        else:
                            p.fillRect(xa, y0, span_w, rh, QColor(218, 218, 218))

            if comparing:
                self._paint_cached_events(
                    p, self.events, lane_rects, "top", cache_w, last_f, cache_h
                )
                self._paint_cached_events(
                    p, self.compare_events, lane_rects, "bottom", cache_w, last_f, cache_h
                )
                for y0, rh in lane_rects:
                    if rh < 3:
                        continue
                    p.fillRect(0, y0 + rh // 2, cache_w, 1, QColor(60, 60, 60))
            else:
                self._paint_cached_events(
                    p, self.events, lane_rects, "full", cache_w, last_f, cache_h
                )
        finally:
            if p.isActive():
                p.end()

        self._timeline_cache = img
        self._cache_w = cache_w
        self._cache_h = cache_h

    def _scaled_lane_rects(self, margin: int, plot_h: int) -> list[tuple[int, int]]:
        """Lane rectangles in widget pixels, matching the scaled timeline cache."""
        n_lanes = max(1, len(self.animal_names))
        cache_h = max(1, self._cache_h)
        rects: list[tuple[int, int]] = []
        for cy, ch in self._cache_lane_rects(cache_h, n_lanes):
            y = margin + int(cy * plot_h / cache_h)
            h = max(1, int(ch * plot_h / cache_h))
            rects.append((y, h))
        return rects

    @staticmethod
    def _axis_x(frame: int, window_start: int, window_span: int, plot_x0: int, plot_w: int) -> int:
        return int(plot_x0 + (int(frame) - int(window_start)) / max(1, window_span) * plot_w)

    def _outside_video_bands(
        self,
        *,
        window_start: int,
        window_end: int,
        window_span: int,
        video_last: int,
        plot_x0: int,
        plot_w: int,
    ) -> list[tuple[int, int]]:
        """Pixel x-ranges of the plot that fall before frame 0 or after the last video frame."""
        bands: list[tuple[int, int]] = []
        plot_x1 = plot_x0 + plot_w
        if window_start < 0:
            x_cut = self._axis_x(0, window_start, window_span, plot_x0, plot_w)
            width = max(0, min(plot_w, int(x_cut) - plot_x0))
            if width > 0:
                bands.append((plot_x0, width))
        if window_end > video_last:
            x_cut = self._axis_x(video_last, window_start, window_span, plot_x0, plot_w)
            x0 = min(plot_x1, max(plot_x0, int(x_cut)))
            width = plot_x1 - x0
            if width > 0:
                bands.append((x0, width))
        return bands

    def _paint_gray_lanes(
        self,
        painter: QPainter,
        lane_rects: list[tuple[int, int]],
        plot_x0: int,
        plot_w: int,
        *,
        window_start: int,
        window_end: int,
        window_span: int,
        video_last: int,
    ) -> None:
        """Flat gray lanes for annotation time the video does not cover."""
        comparing = self.compare_events is not None
        bands = self._outside_video_bands(
            window_start=window_start,
            window_end=window_end,
            window_span=window_span,
            video_last=video_last,
            plot_x0=plot_x0,
            plot_w=plot_w,
        )
        for y0, rh in lane_rects:
            for x0, width in bands:
                painter.fillRect(x0, y0, width, rh, OUTSIDE_VIDEO_BG)
                if comparing:
                    by, bh = self._lane_band(y0, rh, "bottom")
                    painter.fillRect(x0, by, width, bh, OUTSIDE_VIDEO_BG_BOTTOM)
            painter.setPen(QPen(QColor(0, 0, 0, 50), 1))
            painter.drawRect(plot_x0, y0, max(1, plot_w - 1), max(1, rh - 1))
            if comparing and rh >= 3:
                painter.fillRect(plot_x0, y0 + rh // 2, plot_w, 1, QColor(60, 60, 60))

    def _paint_events_outside_video(
        self,
        painter: QPainter,
        lane_rects: list[tuple[int, int]],
        *,
        window_start: int,
        window_end: int,
        plot_x0: int,
        plot_w: int,
    ) -> None:
        """Draw annotation bars on the gray region past the first and last video frame."""
        self._ensure_event_geometry()
        video_last = max(0, self.total_frames - 1)
        span = max(1, window_end - window_start)
        records = list(self._cached_events)
        if self.compare_events is not None:
            records.extend(self._cached_compare_events)
        animals = self.animal_names
        for record in records:
            start_f, end_f = record.start_f, record.end_f
            segments: list[tuple[int, int]] = []
            if start_f < 0:
                seg_a = max(int(start_f), window_start)
                seg_b = min(int(end_f), 0, window_end)
                if seg_b >= seg_a:
                    segments.append((seg_a, seg_b))
            if end_f > video_last:
                seg_a = max(int(start_f), video_last, window_start)
                seg_b = min(int(end_f), window_end)
                if seg_b >= seg_a:
                    segments.append((seg_a, seg_b))
            if not segments:
                continue
            for seg_a, seg_b in segments:
                xa = self._axis_x(seg_a, window_start, span, plot_x0, plot_w)
                xb = self._axis_x(seg_b, window_start, span, plot_x0, plot_w) + 1
                xa = max(plot_x0, min(plot_x0 + plot_w - 1, xa))
                xb = max(xa + 1, min(plot_x0 + plot_w, xb))
                patch_w = max(2, xb - xa)
                self._fill_event_bar(
                    painter,
                    xa,
                    patch_w,
                    lane_rects,
                    record.half,
                    record.base_color,
                    record.initiators,
                    record.victims,
                    record.is_environmental,
                    animals,
                )

    def _fill_event_bar(
        self,
        painter: QPainter,
        xa: int,
        patch_w: int,
        lane_rects: list[tuple[int, int]],
        half: str,
        base_color: QColor,
        initiators: set[str] | frozenset[str],
        victims: set[str] | frozenset[str],
        is_environmental: bool,
        animals: list[str],
    ) -> None:
        if is_environmental:
            if half == "full" and lane_rects:
                y0 = lane_rects[0][0]
                y1 = lane_rects[-1][0] + lane_rects[-1][1]
                bands = [(y0, max(1, y1 - y0))]
            elif half == "full":
                bands = [(0, 1)]
            else:
                bands = [self._lane_band(y0, rh, half) for y0, rh in lane_rects]
            fill = self._ethogram_fill_color(base_color)
            for y0, rh in bands:
                painter.fillRect(xa, y0, patch_w, rh, fill)
                painter.setPen(QPen(QColor(0, 0, 0, 70), 1))
                painter.drawRect(xa, y0, max(1, patch_w - 1), max(1, rh - 1))
            return
        if animals:
            for lane, name in enumerate(animals):
                if lane >= len(lane_rects):
                    break
                y0, rh = lane_rects[lane]
                if half != "full":
                    y0, rh = self._lane_band(y0, rh, half)
                if name in initiators:
                    c = QColor(base_color)
                    c.setAlpha(255)
                    painter.fillRect(xa, y0, patch_w, rh, c)
                if name in victims:
                    c = QColor(base_color)
                    c.setAlpha(128)
                    painter.fillRect(xa, y0, patch_w, rh, c)
            return
        if half == "full":
            y0, rh = lane_rects[0] if lane_rects else (0, 1)
        else:
            y0, rh = lane_rects[0] if lane_rects else (0, 1)
            y0, rh = self._lane_band(y0, rh, half)
        c = QColor(base_color)
        c.setAlpha(230)
        painter.fillRect(xa, y0, patch_w, rh, c)

    def paintEvent(self, event) -> None:  # type: ignore[override]
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            width = max(1, self.width())
            height = self.height()

            painter.fillRect(self.rect(), self.palette().window())
            animals = self.animal_names
            inner_w = max(1, width - self._right_inset)
            use_labels = bool(animals) or self._match_ephys_gutter
            margin, plot_x0, plot_w = plot_gutter(inner_w, use_labels)
            label_w = plot_x0 - margin
            painter.setPen(QPen(QColor("#909090"), 1))
            painter.drawRect(0, 0, inner_w - 1, height - 1)

            n_lanes = max(1, len(animals))
            lane_h = max(14.0, (height - 2 * margin) / n_lanes)

            for lane in range(n_lanes):
                y0 = int(margin + lane * lane_h)
                y1 = int(min(height - margin, y0 + lane_h - 2))
                if y1 <= y0:
                    continue
                if animals and lane < len(animals):
                    painter.setPen(QColor("#404040"))
                    painter.drawText(
                        margin,
                        y0,
                        label_w - 4,
                        y1 - y0,
                        Qt.AlignRight | Qt.AlignVCenter,
                        animals[lane],
                    )

            window_start, window_end = self._frame_window()
            window_span = max(1, window_end - window_start)
            video_last = max(0, self.total_frames - 1)

            self._ensure_timeline_cache()
            plot_rect_h = max(1, height - 2 * margin)
            extends_past_video = window_start < 0 or window_end > video_last
            cache_ready = (
                self._timeline_cache is not None
                and not self._timeline_cache.isNull()
                and self._cache_w > 0
            )
            if cache_ready and not extends_past_video:
                sx0 = self._frame_to_cache_x(window_start, self._cache_w, video_last)
                sx1 = self._frame_to_cache_x(window_end, self._cache_w, video_last) + 1
                sw = max(1, min(self._cache_w - sx0, sx1 - sx0))
                painter.drawImage(
                    QRect(int(plot_x0), margin, int(plot_w), int(plot_rect_h)),
                    self._timeline_cache,
                    QRect(int(sx0), 0, int(sw), int(self._timeline_cache.height())),
                )
            elif cache_ready:
                lane_rects = self._scaled_lane_rects(margin, plot_rect_h)
                painter.fillRect(plot_x0, margin, plot_w, plot_rect_h, QColor(245, 245, 245))
                self._paint_gray_lanes(
                    painter,
                    lane_rects,
                    plot_x0,
                    plot_w,
                    window_start=window_start,
                    window_end=window_end,
                    window_span=window_span,
                    video_last=video_last,
                )
                vis_lo = max(window_start, 0)
                vis_hi = min(window_end, video_last)
                if vis_hi >= vis_lo:
                    sx0 = self._frame_to_cache_x(vis_lo, self._cache_w, video_last)
                    sx1 = self._frame_to_cache_x(vis_hi, self._cache_w, video_last) + 1
                    sw = max(1, min(self._cache_w - sx0, sx1 - sx0))
                    dx0 = self._axis_x(vis_lo, window_start, window_span, plot_x0, plot_w)
                    dx1 = self._axis_x(vis_hi, window_start, window_span, plot_x0, plot_w)
                    # Keep the right edge flush when the video runs to the end of the window.
                    if vis_hi >= window_end:
                        dx1 = plot_x0 + plot_w
                    if vis_lo <= window_start:
                        dx0 = plot_x0
                    painter.drawImage(
                        QRect(int(dx0), margin, max(1, int(dx1 - dx0)), int(plot_rect_h)),
                        self._timeline_cache,
                        QRect(int(sx0), 0, int(sw), int(self._timeline_cache.height())),
                    )
                self._paint_events_outside_video(
                    painter,
                    lane_rects,
                    window_start=window_start,
                    window_end=window_end,
                    plot_x0=plot_x0,
                    plot_w=plot_w,
                )
            else:
                painter.fillRect(plot_x0, margin, plot_w, plot_rect_h, QColor(250, 250, 250))

            cursor_x = plot_x0 + int((self.current_frame - window_start) / window_span * plot_w)
            cursor_x = max(plot_x0, min(plot_x0 + plot_w - 1, cursor_x))
            painter.setPen(QPen(QColor("#E53935"), 2))
            painter.drawLine(cursor_x, margin, cursor_x, height - margin)
        finally:
            if painter.isActive():
                painter.end()

    @staticmethod
    def clip_strip_height(n_animals: int, video_height: int) -> int:
        """Pixel height for a stacked clip ethogram, capped at one-third of the video."""
        n_lanes = max(1, int(n_animals))
        raw = 18 * n_lanes + 28 + _CLIP_LEGEND_H
        cap = max(48 + _CLIP_LEGEND_H, int(video_height) // 3) if video_height > 0 else raw
        return max(48 + _CLIP_LEGEND_H, min(raw, cap))

    @staticmethod
    def _clip_window_x(frame_index: int, window_start: int, window_end: int, plot_w: int) -> int:
        span = max(1, int(window_end) - int(window_start))
        f = max(int(window_start), min(int(window_end), int(frame_index)))
        if plot_w <= 1:
            return 0
        return int((f - int(window_start)) * (plot_w - 1) / span)

    def _clip_strip_layout(
        self,
        width: int,
        height: int,
        animal_names: list[str],
    ) -> tuple[int, int, int, int, float, int]:
        margin = 6
        animals = list(animal_names)
        label_w = min(120, width // 4) if animals else 0
        plot_x0 = margin + label_w
        plot_w = max(1, width - plot_x0 - margin)
        n_lanes = max(1, len(animals))
        legend_h = min(_CLIP_LEGEND_H, max(0, height - 2 * margin - 16))
        plot_h = max(1, height - 2 * margin - legend_h)
        lane_h = max(8.0, plot_h / n_lanes)
        return margin, plot_x0, plot_w, n_lanes, lane_h, legend_h

    def render_clip_base_strip(
        self,
        width: int,
        height: int,
        window_start: int,
        window_end: int,
        animal_names: list[str],
        type_keys: set[str] | None,
    ) -> QImage:
        """Static clip-window ethogram (lanes + events, no playhead)."""
        width = max(1, int(width))
        height = max(1, int(height))
        img = QImage(width, height, QImage.Format.Format_RGB32)
        img.fill(QColor(245, 245, 245))

        animals = list(animal_names)
        w0, w1 = int(window_start), int(window_end)
        if w1 < w0:
            w0, w1 = w1, w0
        keys = {str(k).strip().lower() for k in (type_keys or set()) if str(k).strip()}
        margin, plot_x0, plot_w, n_lanes, lane_h, legend_h = self._clip_strip_layout(
            width, height, animals
        )

        painter = QPainter(img)
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.setPen(QPen(QColor("#909090"), 1))
            painter.drawRect(0, 0, width - 1, height - 1)

            lane_rects: list[tuple[int, int]] = []
            for lane in range(n_lanes):
                y0 = int(margin + lane * lane_h)
                y1 = int(min(height - margin, y0 + lane_h - 2))
                rh = max(1, y1 - y0)
                lane_rects.append((y0, rh))
                painter.fillRect(plot_x0, y0, plot_w, rh, QColor(255, 255, 255))
                painter.setPen(QPen(QColor(0, 0, 0, 50), 1))
                painter.drawRect(plot_x0, y0, max(1, plot_w - 1), max(1, rh - 1))
                if animals and lane < len(animals):
                    painter.setPen(QColor("#404040"))
                    painter.drawText(
                        margin,
                        y0,
                        max(1, plot_x0 - margin - 4),
                        rh,
                        Qt.AlignRight | Qt.AlignVCenter,
                        animals[lane],
                    )

            unique_events = self._unique_events_df()
            if unique_events.empty or not keys:
                unique_events = None

            if unique_events is not None:
                for _, row in unique_events.iterrows():
                    if self._event_type_key(row) not in keys:
                        continue
                    start_f, end_f = self._event_frame_span(row)
                    if start_f is None or end_f is None:
                        continue
                    if end_f < w0 or start_f > w1:
                        continue
                    clip_a = max(w0, int(start_f))
                    clip_b = min(w1, int(end_f))
                    xa = plot_x0 + self._clip_window_x(clip_a, w0, w1, plot_w)
                    xb = plot_x0 + self._clip_window_x(clip_b, w0, w1, plot_w) + 1
                    if xb <= xa:
                        xb = min(plot_x0 + plot_w, xa + 2)
                    patch_w = max(2, xb - xa)

                    event_type = str(row.get("type", row.get("event_type", "other")))
                    base_color = self._color_for_event_type(event_type)
                    initiators = self._names_in_cell(row.get("initiator", ""))
                    victims = self._names_in_cell(row.get("victim", ""))
                    is_environmental = self._is_environmental_event(row)

                    if is_environmental:
                        y0 = lane_rects[0][0]
                        y1 = lane_rects[-1][0] + lane_rects[-1][1]
                        rh = max(1, y1 - y0)
                        c = self._ethogram_fill_color(base_color)
                        painter.fillRect(xa, y0, patch_w, rh, c)
                        painter.setPen(QPen(QColor(0, 0, 0, 70), 1))
                        painter.drawRect(xa, y0, max(1, patch_w - 1), max(1, rh - 1))
                        continue

                    if not animals:
                        y0, rh = lane_rects[0]
                        c = QColor(base_color)
                        c.setAlpha(230)
                        painter.fillRect(xa, y0, patch_w, rh, c)
                        continue

                    for lane, name in enumerate(animals):
                        y0, rh = lane_rects[lane]
                        draw_init = name in initiators
                        draw_vict = name in victims
                        if not draw_init and not draw_vict:
                            continue
                        if draw_init:
                            c = QColor(base_color)
                            c.setAlpha(255)
                            painter.fillRect(xa, y0, patch_w, rh, c)
                        if draw_vict:
                            c = QColor(base_color)
                            c.setAlpha(128)
                            painter.fillRect(xa, y0, patch_w, rh, c)

            self._paint_clip_legend(
                painter,
                width=width,
                height=height,
                margin=margin,
                plot_x0=plot_x0,
                legend_h=legend_h,
                type_keys=keys,
                window_start=w0,
                window_end=w1,
            )
        finally:
            if painter.isActive():
                painter.end()
        return img

    def stamp_clip_playhead(
        self,
        base: QImage,
        window_start: int,
        window_end: int,
        playhead_frame: int,
        animal_names: list[str],
    ) -> QImage:
        """Copy ``base`` and draw the red playhead for this clip frame."""
        img = QImage(base)
        width = max(1, img.width())
        height = max(1, img.height())
        w0, w1 = int(window_start), int(window_end)
        if w1 < w0:
            w0, w1 = w1, w0
        margin, plot_x0, plot_w, _n_lanes, _lane_h, legend_h = self._clip_strip_layout(
            width, height, list(animal_names)
        )
        cursor_x = plot_x0 + self._clip_window_x(playhead_frame, w0, w1, plot_w)
        cursor_x = max(plot_x0, min(plot_x0 + plot_w - 1, cursor_x))
        lane_bottom = max(margin, height - margin - legend_h)
        painter = QPainter(img)
        try:
            painter.setPen(QPen(QColor("#E53935"), 2))
            painter.drawLine(cursor_x, margin, cursor_x, lane_bottom)
        finally:
            if painter.isActive():
                painter.end()
        return img

    def _clip_legend_items(
        self,
        type_keys: set[str],
        window_start: int,
        window_end: int,
    ) -> list[tuple[str, QColor]]:
        """Unique (label, color) for event types drawn in this clip window."""
        pairs: list[tuple[str, QColor]] = []
        seen: set[str] = set()
        df = self._unique_events_df()
        if not df.empty and type_keys:
            for _, row in df.iterrows():
                key = self._event_type_key(row)
                if key not in type_keys:
                    continue
                start_f, end_f = self._event_frame_span(row)
                if start_f is None or end_f is None:
                    continue
                if end_f < window_start or start_f > window_end:
                    continue
                stored = str(row.get("type", row.get("event_type", ""))).strip()
                label = self._type_legend_labels.get(key, stored or key)
                label_key = label.strip().lower()
                if not label_key or label_key in seen:
                    continue
                seen.add(label_key)
                pairs.append((label, self._color_for_event_type(stored or key)))
        if pairs:
            return pairs
        for key in sorted(type_keys):
            label = self._type_legend_labels.get(key, key)
            label_key = label.strip().lower()
            if not label_key or label_key in seen:
                continue
            seen.add(label_key)
            pairs.append((label, self._color_for_event_type(key)))
        return pairs

    def _paint_clip_legend(
        self,
        painter: QPainter,
        *,
        width: int,
        height: int,
        margin: int,
        plot_x0: int,
        legend_h: int,
        type_keys: set[str],
        window_start: int,
        window_end: int,
    ) -> None:
        if legend_h <= 0 or not type_keys:
            return
        items = self._clip_legend_items(type_keys, window_start, window_end)
        if not items:
            return
        legend_y = height - margin - legend_h
        font = painter.font()
        font.setPointSize(max(7, font.pointSize() - 1))
        painter.setFont(font)
        fm = painter.fontMetrics()
        x = plot_x0
        right = width - margin
        swatch = 10
        for label, color in items:
            text_w = fm.horizontalAdvance(label)
            need = swatch + 4 + text_w + 12
            if x + need - 12 > right:
                break
            c = QColor(color)
            c.setAlpha(255)
            painter.fillRect(x, legend_y + max(0, (legend_h - swatch) // 2), swatch, swatch, c)
            painter.setPen(QPen(QColor(0, 0, 0, 80), 1))
            painter.drawRect(x, legend_y + max(0, (legend_h - swatch) // 2), swatch - 1, swatch - 1)
            painter.setPen(QColor("#404040"))
            painter.drawText(
                x + swatch + 4,
                legend_y,
                text_w + 2,
                legend_h,
                Qt.AlignLeft | Qt.AlignVCenter,
                label,
            )
            x += need

    def _unix_from_datetime_cells(self, date_value, time_value) -> float | None:
        """Parse ``date`` + ``start_time`` / ``end_time`` cells to Unix seconds."""
        if time_value is None:
            return None
        try:
            if isinstance(time_value, float) and math.isnan(time_value):
                return None
            if pd.isna(time_value):
                return None
        except (TypeError, ValueError):
            return None

        t = str(time_value).strip()
        if not t or t.lower() == "nan":
            return None

        date_str: str | None = None
        if date_value is not None:
            try:
                if isinstance(date_value, float) and math.isnan(date_value):
                    date_str = None
                elif pd.isna(date_value):
                    date_str = None
                else:
                    ds = str(date_value).strip()
                    date_str = ds if ds and ds.lower() != "nan" else None
            except (TypeError, ValueError):
                date_str = None

        if looks_like_full_datetime(t):
            return annotation_datetime_to_unix(t)
        if date_str:
            return annotation_datetime_to_unix(date_str, t)
        return annotation_datetime_to_unix(t)

    def _frame_from_datetime_str(self, date_value, time_value) -> int | None:
        """Map ``date`` + ``start_time`` / ``end_time`` cells to an axis frame."""
        if not self.video_timestamps:
            return None
        target_unix = self._unix_from_datetime_cells(date_value, time_value)
        if target_unix is None:
            return None
        try:
            return self._axis_frame_for_unix(target_unix)
        except Exception:
            return None
