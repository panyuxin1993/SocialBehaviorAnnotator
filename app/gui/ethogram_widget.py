from __future__ import annotations

import bisect
import math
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


class EthogramWidget(QWidget):
    """Timeline of events over a sliding frame window (see rat_city ethogram_view layering)."""

    #: Emitted when ``set_data`` loads annotations — ``list[tuple[str, str]]`` of (type label, ``#RRGGBB``).
    legend_items_changed = Signal(list)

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
        self._emit_legend_items()
        self.update()
        self.repaint()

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
        n_lanes = max(1, len(self.animal_names))
        self.setMinimumHeight(max(90, min(22 * n_lanes + 24, 400)))
        self._emit_legend_items()
        self.update()

    def _emit_legend_items(self) -> None:
        """Publish unique event types and colors for the navigator legend."""
        pairs: list[tuple[str, str]] = []
        seen: set[str] = set()
        df = self._unique_events_df()
        if not df.empty and "type" in df.columns:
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
            for t in ("fight", "chase", "push", "defend", "rob", "other"):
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

    def _frame_window(self) -> tuple[int, int]:
        """[start, end] frame indices visible in the ethogram (inclusive)."""
        tf = max(0, self.total_frames - 1)
        current = max(0, min(self.current_frame, tf))
        ts = self.video_timestamps
        half_sec = max(0.001, float(self.window_radius_seconds))

        if len(ts) >= 2:
            n = min(len(ts), self.total_frames)
            if n <= 1:
                return 0, tf
            fi = min(current, n - 1)
            u = float(ts[fi])
            arr = [float(ts[i]) for i in range(n)]
            lo = bisect.bisect_left(arr, u - half_sec)
            hi = bisect.bisect_right(arr, u + half_sec) - 1
            lo = max(0, lo)
            hi = max(lo, hi)
            hi = min(hi, tf)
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
        return start, end

    def _unix_for_frame(self, frame_index: int) -> float | None:
        ts = self.video_timestamps
        if not ts:
            return None
        fi = max(0, min(int(frame_index), len(ts) - 1))
        return float(ts[fi])

    def _frame_from_unix(self, target_unix: float) -> int | None:
        ts = self.video_timestamps
        if not ts:
            return None
        return int(min(range(len(ts)), key=lambda i: abs(float(ts[i]) - target_unix)))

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

    def _unique_events_df(self) -> pd.DataFrame:
        if self.events.empty:
            return self.events
        if "start_time" in self.events.columns:
            dedupe_cols = [c for c in ["start_time", "type", "other_notes"] if c in self.events.columns]
            if dedupe_cols:
                return self.events.drop_duplicates(subset=dedupe_cols)
        if "event_id" in self.events.columns:
            return self.events.drop_duplicates(subset=["event_id"])
        return self.events

    @staticmethod
    def _frame_to_cache_x(frame_index: int, cache_w: int, last_frame_index: int) -> int:
        if cache_w <= 1 or last_frame_index <= 0:
            return 0
        f = max(0, min(int(frame_index), last_frame_index))
        return int(f * (cache_w - 1) / last_frame_index)

    def _ensure_timeline_cache(self) -> None:
        if self._timeline_cache is not None and not self._timeline_cache.isNull():
            return
        self._build_timeline_cache()

    def _build_timeline_cache(self) -> None:
        """Rasterize the full timeline once (rest, daytime, events) for fast pan/zoom in paintEvent."""
        tf = max(1, self.total_frames)
        last_f = max(0, tf - 1)
        cache_w = min(_MAX_TIMELINE_CACHE_WIDTH, max(1, tf))
        animals = self.animal_names
        n_lanes = max(1, len(animals))
        cache_h = max(48, int(18 * n_lanes + 20))

        img = QImage(cache_w, cache_h, QImage.Format_RGB32)
        img.fill(QColor(245, 245, 245))
        p = QPainter(img)
        try:
            p.setRenderHint(QPainter.Antialiasing, True)
            lane_h = max(14.0, (cache_h - 4) / n_lanes)
            ts = self.video_timestamps
            n_ts = min(len(ts), tf) if ts else 0
            arr = [float(ts[i]) for i in range(n_ts)] if n_ts >= 2 else []

            for lane in range(n_lanes):
                y0 = int(2 + lane * lane_h)
                y1 = int(min(cache_h - 2, y0 + int(lane_h) - 2))
                rh = max(1, y1 - y0)

                p.fillRect(0, y0, cache_w, rh, QColor(255, 255, 255))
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
                        p.fillRect(xa, y0, max(1, xb - xa + 1), rh, QColor(218, 218, 218))

            unique_events = self._unique_events_df()
            if not unique_events.empty:
                for _, row in unique_events.iterrows():
                    start_f, end_f = self._event_frame_span(row)
                    if start_f is None or end_f is None:
                        continue

                    event_type = str(row.get("type", row.get("event_type", "other")))
                    base_color = self._color_for_event_type(event_type)
                    initiators = self._names_in_cell(row.get("initiator", ""))
                    victims = self._names_in_cell(row.get("victim", ""))
                    is_environmental = self._is_environmental_event(row)

                    xa = self._frame_to_cache_x(start_f, cache_w, last_f)
                    xb = self._frame_to_cache_x(end_f, cache_w, last_f) + 1
                    if xb <= xa:
                        xb = min(cache_w - 1, xa + 1)
                    patch_w = max(2, xb - xa)

                    if is_environmental:
                        y0 = 2
                        y1 = cache_h - 2
                        rh = max(1, y1 - y0)
                        c = self._ethogram_fill_color(base_color)
                        p.fillRect(xa, y0, patch_w, rh, c)
                        p.setPen(QPen(QColor(0, 0, 0, 70), 1))
                        p.drawRect(xa, y0, max(1, patch_w - 1), max(1, rh - 1))
                        continue

                    if animals:
                        for lane, name in enumerate(animals):
                            y0 = int(2 + lane * lane_h)
                            y1 = int(min(cache_h - 2, y0 + int(lane_h) - 2))
                            rh = max(1, y1 - y0)
                            draw_init = name in initiators
                            draw_vict = name in victims
                            if not draw_init and not draw_vict:
                                continue
                            if draw_init:
                                c = QColor(base_color)
                                c.setAlpha(255)
                                p.fillRect(xa, y0, patch_w, rh, c)
                            if draw_vict:
                                c = QColor(base_color)
                                c.setAlpha(128)
                                p.fillRect(xa, y0, patch_w, rh, c)
                    else:
                        y0 = 2
                        y1 = cache_h - 2
                        rh = max(1, y1 - y0)
                        xa = self._frame_to_cache_x(start_f, cache_w, last_f)
                        xb = self._frame_to_cache_x(end_f, cache_w, last_f) + 1
                        if xb <= xa:
                            xb = min(cache_w - 1, xa + 1)
                        c = QColor(base_color)
                        c.setAlpha(230)
                        p.fillRect(xa, y0, max(2, xb - xa), rh, c)
        finally:
            if p.isActive():
                p.end()

        self._timeline_cache = img
        self._cache_w = cache_w
        self._cache_h = cache_h

    def paintEvent(self, event) -> None:  # type: ignore[override]
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            width = max(1, self.width())
            height = self.height()

            painter.fillRect(self.rect(), self.palette().window())
            painter.setPen(QPen(QColor("#909090"), 1))
            painter.drawRect(0, 0, width - 1, height - 1)

            margin = 6
            animals = self.animal_names
            n_lanes = max(1, len(animals))
            label_w = min(120, width // 4) if animals else 0
            plot_x0 = margin + label_w
            plot_w = max(1, width - plot_x0 - margin)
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
            last_f = max(0, self.total_frames - 1)

            self._ensure_timeline_cache()
            plot_rect_h = max(1, height - 2 * margin)
            if self._timeline_cache is not None and not self._timeline_cache.isNull() and self._cache_w > 0:
                sx0 = self._frame_to_cache_x(window_start, self._cache_w, last_f)
                sx1 = self._frame_to_cache_x(window_end, self._cache_w, last_f) + 1
                sw = max(1, min(self._cache_w - sx0, sx1 - sx0))
                painter.drawImage(
                    QRect(int(plot_x0), margin, int(plot_w), int(plot_rect_h)),
                    self._timeline_cache,
                    QRect(int(sx0), 0, int(sw), int(self._timeline_cache.height())),
                )
            else:
                # Fallback if cache failed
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

    def _frame_from_datetime_str(self, date_value, time_value) -> int | None:
        """Map ``date`` + ``start_time`` / ``end_time`` cells to a frame index."""
        if not self.video_timestamps:
            return None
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
            target_unix = annotation_datetime_to_unix(t)
        elif date_str:
            target_unix = annotation_datetime_to_unix(date_str, t)
        else:
            target_unix = annotation_datetime_to_unix(t)

        if target_unix is None:
            return None
        try:
            return self._frame_from_unix(target_unix)
        except Exception:
            return None
