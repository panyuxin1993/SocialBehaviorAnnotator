from __future__ import annotations

from datetime import datetime
from time import perf_counter

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSplitter,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from app.config_loader import EventTypeSpec
from app.gui.ephys_raster_widget import EphysRasterPanel
from app.gui.ethogram_widget import EthogramWidget


def _type_match_keys(abbr: str, full_name: str) -> set[str]:
    keys: set[str] = set()
    for token in (abbr, full_name):
        cleaned = (token or "").strip().lower()
        if cleaned:
            keys.add(cleaned)
    return keys


class EventFilterButton(QToolButton):
    """Toolbar button whose menu is a checklist. All checked means no filter."""

    selection_changed = Signal()

    def __init__(self, noun: str, tooltip: str) -> None:
        super().__init__()
        self._noun = noun
        self._unchecked: set[str] = set()
        self._signature: tuple[tuple[str, tuple[str, ...]], ...] | None = None
        self.setText(f"{noun}: all")
        self.setToolTip(tooltip)
        self.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)

        self._menu = QMenu(self)
        self._menu.setMinimumWidth(220)
        panel = QWidget()
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(8, 8, 8, 8)
        panel_layout.setSpacing(6)

        button_row = QHBoxLayout()
        all_btn = QPushButton("All")
        none_btn = QPushButton("None")
        all_btn.clicked.connect(lambda: self._set_all(True))
        none_btn.clicked.connect(lambda: self._set_all(False))
        button_row.addWidget(all_btn)
        button_row.addWidget(none_btn)
        button_row.addStretch(1)
        panel_layout.addLayout(button_row)

        self._scroll = QScrollArea()
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setMinimumWidth(200)
        self._scroll.setMaximumHeight(220)
        self._host = QWidget()
        self._checks = QVBoxLayout(self._host)
        self._checks.setContentsMargins(0, 0, 0, 0)
        self._checks.setSpacing(2)
        self._scroll.setWidget(self._host)
        panel_layout.addWidget(self._scroll)

        action = QWidgetAction(self._menu)
        action.setDefaultWidget(panel)
        self._menu.addAction(action)
        self.setMenu(self._menu)
        self._refresh_caption()

    def set_options(self, options: list[tuple[str, set[str]]]) -> None:
        """Replace the checklist. ``options`` is ``(label, match keys)``."""
        normalized: list[tuple[str, frozenset[str]]] = []
        seen: set[frozenset[str]] = set()
        for label, keys in options:
            keyset = frozenset(
                str(key).strip().lower() for key in keys if str(key).strip()
            )
            text = (label or "").strip()
            if not text or not keyset or keyset in seen:
                continue
            seen.add(keyset)
            normalized.append((text, keyset))
        signature = tuple((text, tuple(sorted(keyset))) for text, keyset in normalized)
        if signature == self._signature:
            return
        self._signature = signature
        while self._checks.count():
            item = self._checks.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        if not normalized:
            empty = QLabel(f"No {self._noun.lower()} loaded")
            empty.setStyleSheet("color: #666666;")
            self._checks.addWidget(empty)
        for text, keyset in normalized:
            box = QCheckBox(text)
            box.setProperty("match_keys", list(keyset))
            box.setChecked(not keyset.issubset(self._unchecked))
            box.toggled.connect(self._on_toggled)
            self._checks.addWidget(box)
        self._checks.addStretch(1)
        self._refresh_caption()

    def selected_match_keys(self) -> set[str] | None:
        """Checked keys, or ``None`` when every option is checked (or there are none)."""
        boxes = self._checkboxes()
        if not boxes:
            return None
        selected: set[str] = set()
        checked_count = 0
        for box in boxes:
            if not box.isChecked():
                continue
            checked_count += 1
            selected.update(str(key) for key in (box.property("match_keys") or []) if key)
        if checked_count == len(boxes):
            return None
        return selected

    def _checkboxes(self) -> list[QCheckBox]:
        boxes: list[QCheckBox] = []
        for index in range(self._checks.count()):
            widget = self._checks.itemAt(index).widget()
            if isinstance(widget, QCheckBox):
                boxes.append(widget)
        return boxes

    def _on_toggled(self, checked: bool) -> None:
        box = self.sender()
        if not isinstance(box, QCheckBox):
            return
        keys = {str(key) for key in (box.property("match_keys") or []) if key}
        if checked:
            self._unchecked.difference_update(keys)
        else:
            self._unchecked.update(keys)
        self._refresh_caption()
        self.selection_changed.emit()

    def _set_all(self, checked: bool) -> None:
        boxes = self._checkboxes()
        keys: set[str] = set()
        for box in boxes:
            keys.update(str(key) for key in (box.property("match_keys") or []) if key)
        if checked:
            self._unchecked.difference_update(keys)
        else:
            self._unchecked.update(keys)
        for box in boxes:
            box.blockSignals(True)
            box.setChecked(checked)
            box.blockSignals(False)
        self._refresh_caption()
        self.selection_changed.emit()

    def _refresh_caption(self) -> None:
        boxes = self._checkboxes()
        total = len(boxes)
        checked = [box.text() for box in boxes if box.isChecked()]
        if total == 0:
            caption = f"{self._noun}: —"
        elif len(checked) == total:
            caption = f"{self._noun}: all"
        elif not checked:
            caption = f"{self._noun}: none"
        elif len(checked) == 1:
            label = checked[0]
            if len(label) > 18:
                label = label[:17] + "…"
            caption = f"{self._noun}: {label}"
        else:
            caption = f"{self._noun}: {len(checked)}"
        self.setText(f"{caption} ▾")


class AmbiguousFilterButton(QToolButton):
    """Checklist of ambiguity flags. Nothing checked means every event is kept."""

    selection_changed = Signal()

    _OPTIONS = (
        ("Event type", "event_type"),
        ("Initiation role", "initiation_role"),
        ("Outcome role", "outcome_role"),
    )

    def __init__(self) -> None:
        super().__init__()
        self.setToolTip(
            "Previous and next visit events marked ambiguous on a checked flag. "
            "Leave every box unchecked to include all events. "
            "Check every box to review any ambiguous event."
        )
        self.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)

        self._menu = QMenu(self)
        self._menu.setMinimumWidth(220)
        panel = QWidget()
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(8, 8, 8, 8)
        panel_layout.setSpacing(6)

        button_row = QHBoxLayout()
        any_btn = QPushButton("Any")
        off_btn = QPushButton("Off")
        any_btn.setToolTip("Review events with any ambiguity flag set to TRUE.")
        off_btn.setToolTip("Include events whether or not they are marked ambiguous.")
        any_btn.clicked.connect(lambda: self._set_all(True))
        off_btn.clicked.connect(lambda: self._set_all(False))
        button_row.addWidget(any_btn)
        button_row.addWidget(off_btn)
        button_row.addStretch(1)
        panel_layout.addLayout(button_row)

        self._boxes: list[QCheckBox] = []
        for label, key in self._OPTIONS:
            box = QCheckBox(label)
            box.setProperty("filter_key", key)
            box.setChecked(False)
            box.toggled.connect(self._on_toggled)
            panel_layout.addWidget(box)
            self._boxes.append(box)

        action = QWidgetAction(self._menu)
        action.setDefaultWidget(panel)
        self._menu.addAction(action)
        self.setMenu(self._menu)
        self._refresh_caption()

    def selected_keys(self) -> set[str] | None:
        """Checked ambiguity keys, or ``None`` when the filter is off."""
        selected = {
            str(box.property("filter_key"))
            for box in self._boxes
            if box.isChecked() and box.property("filter_key")
        }
        if not selected:
            return None
        return selected

    def _on_toggled(self, _checked: bool) -> None:
        self._refresh_caption()
        self.selection_changed.emit()

    def _set_all(self, checked: bool) -> None:
        for box in self._boxes:
            box.blockSignals(True)
            box.setChecked(checked)
            box.blockSignals(False)
        self._refresh_caption()
        self.selection_changed.emit()

    def _refresh_caption(self) -> None:
        checked = [box.text() for box in self._boxes if box.isChecked()]
        if not checked:
            caption = "Ambiguous: off"
        elif len(checked) == len(self._boxes):
            caption = "Ambiguous: any"
        elif len(checked) == 1:
            caption = f"Ambiguous: {checked[0]}"
        else:
            caption = f"Ambiguous: {len(checked)}"
        self.setText(f"{caption} ▾")


def _event_type_filter_options(
    specs: list[EventTypeSpec],
    extra_types: list[str],
) -> list[tuple[str, set[str]]]:
    options: list[tuple[str, set[str]]] = []
    seen: set[str] = set()
    for spec in specs:
        if len(spec) == 3:
            abbr, full, _color = spec  # type: ignore[misc]
        else:
            abbr, full, _color, _env = spec
        full = (full or "").strip()
        abbr = (abbr or "").strip()
        if not full and not abbr:
            continue
        label = full or abbr
        if abbr and full and abbr.lower() != full.lower():
            label = f"{full} ({abbr})"
        keys = _type_match_keys(abbr, full)
        if not keys or keys & seen:
            continue
        seen.update(keys)
        options.append((label, keys))
    for raw in extra_types:
        token = (raw or "").strip()
        if not token:
            continue
        key = token.lower()
        if key in seen:
            continue
        seen.add(key)
        options.append((token, {key}))
    return options


class NavigatorPanel(QWidget):
    seek_to_frame = Signal(int)
    seek_to_datetime = Signal(str)
    next_event_requested = Signal()
    previous_event_requested = Signal()
    navigation_filter_changed = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.total_frames = 1

        layout = QVBoxLayout(self)
        top_row = QHBoxLayout()

        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(0, 0)
        self.slider.sliderPressed.connect(self.pause_playback)
        self.slider.valueChanged.connect(self._on_slider_value_changed)

        self.jump_input = QLineEdit()
        self.jump_input.setPlaceholderText("Frame index or datetime (YYYY-MM-DD HH:MM:SS)")
        self.jump_input.returnPressed.connect(self._on_jump_enter)

        self.play_pause_btn = QPushButton("Play")
        self.play_pause_btn.clicked.connect(self.toggle_play_pause)

        self.playback_speed_spin = QDoubleSpinBox()
        self.playback_speed_spin.setRange(0.05, 64.0)
        self.playback_speed_spin.setDecimals(2)
        self.playback_speed_spin.setSingleStep(0.25)
        self.playback_speed_spin.setValue(1.0)
        self.playback_speed_spin.setFixedWidth(88)
        self.playback_speed_spin.setToolTip(
            "Playback speed as a multiple of real time (uses video FPS). "
            "Shortcuts: Space play/pause; ←/→ or Ctrl+←/→ step one frame."
        )
        self.playback_speed_spin.valueChanged.connect(self._on_playback_speed_changed)

        self._playback_fps: float = 30.0
        self._playing = False
        self._current_frame_idx: int = 0
        self._play_timer = QTimer(self)
        self._play_timer.timeout.connect(self._advance_play_frame)
        self._actual_fps_ema: float | None = None
        self._actual_last_t: float | None = None
        self._actual_last_frame: int | None = None

        self.previous_btn = QPushButton("Previous event")
        self.next_btn = QPushButton("Next event")
        self.previous_btn.setToolTip(
            "Jump to the previous event that matches the animal, type, and ambiguity filters."
        )
        self.next_btn.setToolTip(
            "Jump to the next event that matches the animal, type, and ambiguity filters."
        )
        self.previous_btn.clicked.connect(self.previous_event_requested.emit)
        self.next_btn.clicked.connect(self.next_event_requested.emit)

        self._animal_filter = EventFilterButton(
            "Animals",
            "Previous and next visit events that include a checked animal in any role "
            "(initiator, victim, and the others). Leave every animal checked to include "
            "all events, including ones with no animal.",
        )
        self._type_filter = EventFilterButton(
            "Event types",
            "Previous and next visit events whose type is checked. "
            "Leave every type checked to include all events.",
        )
        self._ambiguous_filter = AmbiguousFilterButton()
        self._animal_filter.selection_changed.connect(self.navigation_filter_changed.emit)
        self._type_filter.selection_changed.connect(self.navigation_filter_changed.emit)
        self._ambiguous_filter.selection_changed.connect(self.navigation_filter_changed.emit)
        self.nav_match_label = QLabel("")
        self.nav_match_label.setToolTip(
            "How many events previous and next can visit with the current filters."
        )

        self.status_label = QLabel("frame: - / -")

        top_row.addWidget(QLabel("Navigator"))
        top_row.addWidget(self.play_pause_btn)
        top_row.addWidget(QLabel("× speed"))
        top_row.addWidget(self.playback_speed_spin)
        top_row.addWidget(self.slider, stretch=2)
        top_row.addWidget(self.jump_input, stretch=1)
        self.playback_status_label = QLabel("actual: - fps")
        self.playback_status_label.setMinimumWidth(110)
        top_row.addWidget(self.playback_status_label)
        top_row.addWidget(self.status_label)

        self.ethogram = EthogramWidget()

        etho_row = QHBoxLayout()
        etho_row.addWidget(QLabel("Ethogram ± (s)"))
        self.ethogram_window_spin = QDoubleSpinBox()
        self.ethogram_window_spin.setRange(0.5, 86400.0)
        self.ethogram_window_spin.setDecimals(1)
        self.ethogram_window_spin.setSingleStep(5.0)
        self.ethogram_window_spin.setToolTip(
            "Half-width of the ethogram time window in seconds (each side of the playhead). "
            "The window can extend to the annotation file; time outside the video is gray."
        )
        self.ethogram_window_spin.setValue(self.ethogram.window_radius_seconds)
        self.ethogram_window_spin.valueChanged.connect(self.ethogram.set_window_radius_seconds)
        etho_row.addWidget(self.ethogram_window_spin)
        etho_row.addSpacing(12)
        self.compare_caption = QLabel("")
        self.compare_caption.setVisible(False)
        self.compare_caption.setToolTip(
            "Upper half of each animal row is the first annotation set; "
            "lower half is the comparison file."
        )
        etho_row.addWidget(self.compare_caption)
        self.ethogram.comparison_changed.connect(self._on_comparison_changed)
        etho_row.addSpacing(12)
        etho_row.addWidget(QLabel("Legend"))
        self._legend_scroll = QScrollArea()
        self._legend_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._legend_scroll.setWidgetResizable(True)
        self._legend_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._legend_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._legend_scroll.setMaximumHeight(30)
        self._legend_host = QWidget()
        self._legend_inner = QHBoxLayout(self._legend_host)
        self._legend_inner.setContentsMargins(0, 0, 0, 0)
        self._legend_inner.setSpacing(0)
        self._legend_scroll.setWidget(self._legend_host)
        etho_row.addWidget(self._legend_scroll, stretch=1)
        self.ethogram.legend_items_changed.connect(self._populate_ethogram_legend)
        self.ethogram.refresh_legend()

        self.ephys_raster = EphysRasterPanel()
        self.ephys_raster.hide()
        self.ephys_raster.inset_changed.connect(self.ethogram.set_right_inset)

        self._time_splitter = QSplitter(Qt.Vertical)
        self._time_splitter.setChildrenCollapsible(False)
        self._time_splitter.addWidget(self.ethogram)
        self._time_splitter.addWidget(self.ephys_raster)
        self._time_splitter.setStretchFactor(0, 1)
        self._time_splitter.setStretchFactor(1, 1)
        self._time_splitter.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        nav_row = QHBoxLayout()
        nav_row.addWidget(QLabel("Navigate"))
        nav_row.addWidget(self._animal_filter)
        nav_row.addWidget(self._type_filter)
        nav_row.addWidget(self._ambiguous_filter)
        nav_row.addWidget(self.previous_btn)
        nav_row.addWidget(self.next_btn)
        nav_row.addWidget(self.nav_match_label)
        nav_row.addStretch(1)

        layout.addLayout(top_row)
        layout.addLayout(nav_row)
        layout.addLayout(etho_row)
        layout.addWidget(self._time_splitter, stretch=1)

        prev_frame_shortcut = QShortcut(QKeySequence(Qt.Modifier.CTRL | Qt.Key.Key_Left), self)
        prev_frame_shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
        prev_frame_shortcut.activated.connect(lambda: self.step_frame(-1))

        next_frame_shortcut = QShortcut(QKeySequence(Qt.Modifier.CTRL | Qt.Key.Key_Right), self)
        next_frame_shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
        next_frame_shortcut.activated.connect(lambda: self.step_frame(1))

    def set_navigation_filters(
        self,
        animal_names: list[str],
        type_specs: list[EventTypeSpec],
        extra_types: list[str],
    ) -> None:
        """Refresh the animal and event-type checklists, keeping the user's checks."""
        animals: list[tuple[str, set[str]]] = []
        seen: set[str] = set()
        for raw in animal_names:
            name = (raw or "").strip()
            if not name:
                continue
            key = name.casefold()
            if key in seen:
                continue
            seen.add(key)
            animals.append((name, {key}))
        self._animal_filter.set_options(animals)
        self._type_filter.set_options(_event_type_filter_options(type_specs, extra_types))

    def navigation_filters(self) -> tuple[set[str] | None, set[str] | None, set[str] | None]:
        """``(type_keys, animal_keys, ambiguous_keys)``. ``None`` means that filter is not applied."""
        return (
            self._type_filter.selected_match_keys(),
            self._animal_filter.selected_match_keys(),
            self._ambiguous_filter.selected_keys(),
        )

    def set_navigation_match_count(self, count: int | None) -> None:
        if count is None:
            self.nav_match_label.clear()
            return
        noun = "event" if count == 1 else "events"
        self.nav_match_label.setText(f"{count} matching {noun}")

    def set_ephys_visible(self, visible: bool) -> None:
        """Show or hide the raster under the ethogram and keep their time axes aligned."""
        visible = bool(visible)
        self.ephys_raster.setVisible(visible)
        self.ethogram.set_match_ephys_gutter(visible)
        if visible:
            height = max(self._time_splitter.height(), 2)
            self._time_splitter.setSizes([height // 2, height // 2])
            self.ephys_raster.sync_inset()
        else:
            self.ethogram.set_right_inset(0)

    def _on_comparison_changed(self, top: str, bottom: str) -> None:
        if not top and not bottom:
            self.compare_caption.clear()
            self.compare_caption.setVisible(False)
            return
        self.compare_caption.setText(f"Top: {top}  ·  Bottom: {bottom}")
        self.compare_caption.setVisible(True)

    def step_frame(self, delta: int) -> None:
        """Seek one frame backward (delta=-1) or forward (delta=1)."""
        self.pause_playback()
        last = max(0, self.total_frames - 1)
        nxt = max(0, min(self._current_frame_idx + int(delta), last))
        if nxt != self._current_frame_idx:
            self.seek_to_frame.emit(nxt)

    def _on_slider_value_changed(self, value: int) -> None:
        self.seek_to_frame.emit(int(value))

    def set_playback_fps(self, fps: float) -> None:
        """Video frame rate for play timing (call after loading a clip)."""
        self._playback_fps = float(fps) if fps and fps > 0 else 30.0
        self._update_play_timer_interval()

    def _on_playback_speed_changed(self, _value: float) -> None:
        self._update_play_timer_interval()
        self._refresh_playback_status()

    def _update_play_timer_interval(self) -> None:
        fps = max(self._playback_fps, 0.001)
        speed = max(float(self.playback_speed_spin.value()), 0.01)
        ms = int(round(1000.0 / (fps * speed)))
        ms = max(1, min(ms, 2000))
        self._play_timer.setInterval(ms)

    def _refresh_playback_status(self) -> None:
        if self._actual_fps_ema is None:
            self.playback_status_label.setText("actual: - fps")
        else:
            self.playback_status_label.setText(f"actual: {self._actual_fps_ema:.2f} fps")

    def _reset_actual_fps_tracking(self) -> None:
        self._actual_fps_ema = None
        self._actual_last_t = perf_counter()
        self._actual_last_frame = int(self._current_frame_idx)

    def _update_actual_fps(self, frame_index: int) -> None:
        now = perf_counter()
        if self._actual_last_t is None or self._actual_last_frame is None:
            self._actual_last_t = now
            self._actual_last_frame = int(frame_index)
            return
        dt = now - self._actual_last_t
        df = int(frame_index) - int(self._actual_last_frame)
        self._actual_last_t = now
        self._actual_last_frame = int(frame_index)
        if dt <= 0 or df <= 0:
            return
        inst = float(df) / float(dt)
        if self._actual_fps_ema is None:
            self._actual_fps_ema = inst
        else:
            self._actual_fps_ema = 0.20 * inst + 0.80 * self._actual_fps_ema

    def start_playback(self) -> None:
        last = max(0, self.total_frames - 1)
        if last <= 0:
            return
        if self._current_frame_idx >= last:
            return
        self._playing = True
        self._update_play_timer_interval()
        self._reset_actual_fps_tracking()
        self._play_timer.start()
        self.play_pause_btn.setText("Pause")
        self._refresh_playback_status()

    def pause_playback(self) -> None:
        self._playing = False
        self._play_timer.stop()
        self.play_pause_btn.setText("Play")
        self._refresh_playback_status()

    def toggle_play_pause(self) -> None:
        if self._playing:
            self.pause_playback()
        else:
            self.start_playback()

    def _advance_play_frame(self) -> None:
        if not self._playing:
            return
        last = max(0, self.total_frames - 1)
        nxt = min(self._current_frame_idx + 1, last)
        if nxt <= self._current_frame_idx:
            self.pause_playback()
            return
        self.seek_to_frame.emit(nxt)

    def _populate_ethogram_legend(self, items: object) -> None:
        layout = self._legend_inner
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        pairs = list(items) if items is not None else []
        for name, color_hex in pairs:
            group = QWidget()
            h = QHBoxLayout(group)
            h.setContentsMargins(0, 0, 12, 0)
            h.setSpacing(4)
            swatch = QLabel()
            swatch.setFixedSize(12, 12)
            swatch.setStyleSheet(
                f"background-color: {color_hex}; border: 1px solid #888888; border-radius: 2px;"
            )
            h.addWidget(swatch)
            h.addWidget(QLabel(str(name)))
            layout.addWidget(group)
        layout.addStretch(1)

    def _on_jump_enter(self) -> None:
        self.pause_playback()
        text = self.jump_input.text().strip()
        if not text:
            return
        if text.isdigit():
            self.seek_to_frame.emit(int(text))
            return
        try:
            datetime.fromisoformat(text)
            self.seek_to_datetime.emit(text)
        except ValueError:
            self.jump_input.setText("")
            self.jump_input.setPlaceholderText("Invalid input. Use frame index or datetime.")

    def set_current_frame(self, frame_index: int, total_frames: int) -> None:
        self.total_frames = max(1, total_frames)
        self._current_frame_idx = max(0, min(int(frame_index), self.total_frames - 1))
        if self._playing:
            self._update_actual_fps(self._current_frame_idx)
        self.slider.blockSignals(True)
        self.slider.setRange(0, max(0, self.total_frames - 1))
        self.slider.setValue(self._current_frame_idx)
        self.slider.blockSignals(False)
        self._refresh_playback_status()
        self.status_label.setText(f"frame: {self._current_frame_idx} / {self.total_frames - 1}")

