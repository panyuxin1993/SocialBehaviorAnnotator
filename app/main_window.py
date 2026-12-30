from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt, QSettings
from PySide6.QtGui import QCloseEvent, QColor, QKeyEvent
from PySide6.QtWidgets import (
    QDialog,
    QInputDialog,
    QApplication,
    QAbstractButton,
    QAbstractItemView,
    QAbstractSpinBox,
    QComboBox,
    QFileDialog,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressDialog,
    QTextEdit,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from app.gui.ephys_load_worker import EphysLoadWorker
from app.gui.load_ephys_dialog import LoadEphysDialog
from app.gui.open_project_dialog import OpenProjectDialog
from app.gui.video_panel import VideoPanel
from app.gui.control_panel import ControlPanel
from app.gui.navigator_panel import NavigatorPanel
from app.gui.event_type_editor import EventTypeEditor
from app.gui.export_clips_dialog import (
    SCOPE_CURRENT,
    SCOPE_CUSTOM,
    SCOPE_TYPES,
    ExportClipsDialog,
)
from app.gui.export_annotations_dialog import (
    SCOPE_ALL as ANNOTATION_SCOPE_ALL,
    SCOPE_WINDOW as ANNOTATION_SCOPE_WINDOW,
    ExportAnnotationsDialog,
)
from app.gui.animal_list_editor import AnimalListEditor
from app.gui.compare_annotations_dialog import CompareLabelsDialog
from app.gui.colors import ANIMAL_COLORS
from app.config_loader import repo_config_dir
from app.gui.import_events_dialog import ImportTimeToleranceDialog
from app.services.annotation_import_service import (
    DEFAULT_TIME_TOLERANCE_S,
    BehaviorImportResult,
    format_time_tolerance,
    merge_behavior_events,
)
from app.services.annotation_service import AnnotationService, annotation_datetime_to_unix
from app.services.table_store import TableStore
from app.services.annotation_export_service import AnnotationExportService
from app.services.clip_export_service import ClipEthogramOverlay, ClipExportService, row_type_matches
from app.services.ephys_service import EphysLoadRequest, LoadedEphys
from app.services.id_mapping_service import (
    IdMappingService,
    hit_radius_px,
    nearest_temp_id,
)
from app.services.timestamp_service import TimestampService
from app.services.tracking_service import TrackingService, export_tracking_csv_with_mapped_names
from app.services.video_service import VideoService

_BATCH_EXPORT_CONFIRM_THRESHOLD = 20




class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Social Behavior Annotator")
        self.resize(1600, 900)

        self.video_service = VideoService()
        self.timestamp_service = TimestampService()
        self.tracking_service = TrackingService()
        self.annotation_service = AnnotationService()
        self.id_mapping_service = IdMappingService()
        self.clip_export_service = ClipExportService()
        self.annotation_export_service = AnnotationExportService()
        self._id_mapping_mode = False
        self._export_clips_dialog: ExportClipsDialog | None = None
        self._export_annotations_dialog: ExportAnnotationsDialog | None = None
        self._ephys_request: EphysLoadRequest | None = None
        self._ephys_worker: EphysLoadWorker | None = None
        self._ephys_progress: QProgressDialog | None = None
        self._ephys_cancel: threading.Event | None = None

        self.video_panel = VideoPanel()
        self.control_panel = ControlPanel()
        self.navigator_panel = NavigatorPanel()

        self._init_layout()
        self._connect_signals()
        self._init_menu()
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

    def closeEvent(self, event: QCloseEvent) -> None:  # type: ignore[override]
        if self._ephys_cancel is not None:
            self._ephys_cancel.set()
        if self._ephys_worker is not None and self._ephys_worker.isRunning():
            self._ephys_worker.wait(3000)
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        super().closeEvent(event)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # type: ignore[override]
        if event.type() != QEvent.Type.KeyPress:
            return False
        if not isinstance(watched, QWidget):
            return False
        if not self.isAncestorOf(watched):
            return False
        if self._navigation_shortcuts_blocked():
            return False
        ke = event
        if not isinstance(ke, QKeyEvent):
            return False
        if ke.key() == Qt.Key_Space:
            if isinstance(watched, QAbstractButton):
                return False
            self.navigator_panel.toggle_play_pause()
            return True
        if ke.modifiers() != Qt.KeyboardModifier.NoModifier:
            return False
        if ke.key() == Qt.Key_Left:
            self.navigator_panel.step_frame(-1)
            return True
        if ke.key() == Qt.Key_Right:
            self.navigator_panel.step_frame(1)
            return True
        return False

    def _init_layout(self) -> None:
        central = QWidget()
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)

        # Left column: video on top, navigator at bottom; right column: full-height control panel + console
        left_column = QSplitter(Qt.Vertical)
        left_column.addWidget(self.video_panel)
        left_column.addWidget(self.navigator_panel)
        left_column.setStretchFactor(0, 4)
        left_column.setStretchFactor(1, 1)

        main_splitter = QSplitter(Qt.Horizontal)
        main_splitter.addWidget(left_column)
        main_splitter.addWidget(self.control_panel)
        main_splitter.setStretchFactor(0, 3)
        main_splitter.setStretchFactor(1, 2)

        root_layout.addWidget(main_splitter)
        self.setCentralWidget(central)

    def _connect_signals(self) -> None:
        self.video_panel.frame_clicked.connect(self._on_frame_clicked)
        self.video_panel.tracking_toggle.toggled.connect(self.control_panel.set_show_tracking_overlay)
        self.control_panel.request_seek_frame.connect(self._seek_to_frame)
        self.navigator_panel.seek_to_frame.connect(self._seek_to_frame)
        self.navigator_panel.seek_to_datetime.connect(self._seek_to_datetime)
        self.control_panel.submit_event_requested.connect(self._on_submit_event)
        self.control_panel.delete_event_requested.connect(self._on_delete_event)

        self.navigator_panel.next_event_requested.connect(self._jump_to_next_event)
        self.navigator_panel.previous_event_requested.connect(self._jump_to_previous_event)
        self.navigator_panel.navigation_filter_changed.connect(self._update_navigation_match_count)
        self._sync_navigation_filters()
        self.control_panel.bind_set_time_actions()
        self.control_panel.kinematics_refresh_requested.connect(self.control_panel.refresh_kinematics)
        self.navigator_panel.ethogram.events_changed.connect(self._sync_ephys_events)
        self.navigator_panel.ethogram_window_spin.valueChanged.connect(self._sync_ephys_view)

    def _init_menu(self) -> None:
        file_menu = self.menuBar().addMenu("File")
        load_action = file_menu.addAction("Open project inputs")
        load_action.triggered.connect(self._open_project_inputs)

        frame_extract_action = file_menu.addAction("Extract all frames (fallback mode)")
        frame_extract_action.triggered.connect(self._extract_frames_mode)

        save_action = file_menu.addAction("Save annotations")
        save_action.triggered.connect(self._save_annotations)
        import_events_action = file_menu.addAction("Import behavior events…")
        import_events_action.triggered.connect(self._import_behavior_events)

        export_clips_action = file_menu.addAction("Export video clips…")
        export_clips_action.triggered.connect(self._open_export_clips_dialog)
        export_annotations_action = file_menu.addAction("Export annotations…")
        export_annotations_action.triggered.connect(self._open_export_annotations_dialog)

        tracking_menu = self.menuBar().addMenu("Tracking")
        load_tracking_action = tracking_menu.addAction("Load tracking CSV…")
        load_tracking_action.triggered.connect(self._load_tracking_csv)
        clear_tracking_action = tracking_menu.addAction("Clear tracking")
        clear_tracking_action.triggered.connect(lambda: self._clear_tracking())
        tracking_menu.addSeparator()
        self._map_ids_action = tracking_menu.addAction("Map IDs…")
        self._map_ids_action.setCheckable(True)
        self._map_ids_action.triggered.connect(self._toggle_id_mapping_mode)
        reload_mapping_action = tracking_menu.addAction("Reload ID mapping")
        reload_mapping_action.triggered.connect(self._reload_id_mapping)
        save_mapping_action = tracking_menu.addAction("Save ID mapping")
        save_mapping_action.triggered.connect(self._save_id_mapping)
        export_named_tracking_action = tracking_menu.addAction(
            "Export tracking CSV with mapped names…"
        )
        export_named_tracking_action.triggered.connect(self._export_tracking_with_mapped_names)

        ephys_menu = self.menuBar().addMenu("Ephys")
        load_ephys_action = ephys_menu.addAction("Load ephys session…")
        load_ephys_action.triggered.connect(self._load_ephys_session)
        self._ephys_choose_action = ephys_menu.addAction("Choose neurons…")
        self._ephys_choose_action.setEnabled(False)
        self._ephys_choose_action.triggered.connect(self._choose_ephys_neurons)
        ephys_menu.addSeparator()
        self._ephys_clear_action = ephys_menu.addAction("Clear ephys")
        self._ephys_clear_action.setEnabled(False)
        self._ephys_clear_action.triggered.connect(self._clear_ephys)

        annotation_menu = self.menuBar().addMenu("Annotation")
        edit_types_action = annotation_menu.addAction("Event types…")
        edit_types_action.triggered.connect(self._edit_event_types)
        edit_animals_action = annotation_menu.addAction("Animals…")
        edit_animals_action.triggered.connect(self._edit_animals)
        annotation_menu.addSeparator()
        compare_action = annotation_menu.addAction("Compare annotations…")
        compare_action.triggered.connect(self._compare_annotations)
        self._clear_compare_action = annotation_menu.addAction("Clear comparison")
        self._clear_compare_action.setEnabled(False)
        self._clear_compare_action.triggered.connect(self._clear_annotation_comparison)

    def _load_ephys_session(self) -> None:
        self._open_ephys_dialog(restore_selection=False)

    def _choose_ephys_neurons(self) -> None:
        self._open_ephys_dialog(restore_selection=True)

    def _open_ephys_dialog(self, *, restore_selection: bool) -> None:
        if self._ephys_worker is not None and self._ephys_worker.isRunning():
            QMessageBox.information(self, "Ephys", "Ephys data is still loading.")
            return
        request = self._ephys_request
        dialog = LoadEphysDialog(
            self,
            annotation_animals=list(self.annotation_service.animal_names),
            rec_dir=str(request.session.rec_dir) if request is not None else "",
            offset_csv=str(request.offset_csv) if request is not None else "",
            selections=list(request.selections) if request is not None and restore_selection else None,
        )
        if dialog.exec() != QDialog.Accepted:
            return
        try:
            self._start_ephys_load(dialog.load_request())
        except ValueError as exc:
            QMessageBox.warning(self, "Ephys", str(exc))

    def _start_ephys_load(self, request: EphysLoadRequest) -> None:
        self._ephys_request = request
        self._ephys_choose_action.setEnabled(True)
        self._ephys_cancel = threading.Event()
        progress = QProgressDialog("Loading ephys…", "Cancel", 0, 100, self)
        progress.setWindowTitle("Loading ephys")
        progress.setWindowModality(Qt.WindowModality.ApplicationModal)
        progress.setMinimumDuration(0)
        progress.setValue(0)
        progress.canceled.connect(self._ephys_cancel.set)
        self._ephys_progress = progress
        worker = EphysLoadWorker(request, self._ephys_cancel)
        worker.progress.connect(self._on_ephys_progress)
        worker.succeeded.connect(self._on_ephys_loaded)
        worker.failed.connect(self._on_ephys_failed)
        self._ephys_worker = worker
        worker.start()
        progress.show()

    def _on_ephys_progress(self, message: str, percent: int) -> None:
        progress = self._ephys_progress
        if progress is None:
            return
        progress.setLabelText(message)
        progress.setValue(max(0, min(100, int(percent))))

    def _on_ephys_loaded(self, loaded: object) -> None:
        if self._ephys_progress is not None:
            self._ephys_progress.reset()
        if self._ephys_cancel is not None and self._ephys_cancel.is_set():
            self.control_panel.append_log("Ephys load cancelled.")
            return
        if not isinstance(loaded, LoadedEphys):
            return
        self.navigator_panel.ephys_raster.set_loaded(loaded)
        self.navigator_panel.set_ephys_visible(True)
        self._sync_ephys_events()
        self._ephys_clear_action.setEnabled(True)
        n_neurons = len(loaded.neurons)
        n_spikes = sum(int(neuron.spike_camera_s.size) for neuron in loaded.neurons)
        animals = ", ".join(animal.folder_name for animal in loaded.animals)
        self.control_panel.append_log(
            f"Ephys loaded: {loaded.rec_dir.name} · {animals} · {n_neurons} neurons · {n_spikes} spikes"
        )
        for warning in loaded.warnings:
            self.control_panel.append_log(f"WARNING: {warning}")
        self.statusBar().showMessage("Ephys loaded.", 4000)

    def _on_ephys_failed(self, message: str) -> None:
        if self._ephys_progress is not None:
            self._ephys_progress.reset()
        if not message:
            self.control_panel.append_log("Ephys load cancelled.")
            return
        QMessageBox.warning(self, "Ephys load failed", message)
        self.control_panel.append_log(f"ERROR: ephys load — {message}")

    def _clear_ephys(self) -> None:
        if self._ephys_cancel is not None:
            self._ephys_cancel.set()
        self.navigator_panel.ephys_raster.set_loaded(None)
        self.navigator_panel.set_ephys_visible(False)
        self._ephys_clear_action.setEnabled(False)
        self.control_panel.append_log("Ephys cleared.")

    def _sync_ephys_view(self, *_args: object) -> None:
        raster = self.navigator_panel.ephys_raster
        if not raster.has_neurons():
            return
        ethogram = self.navigator_panel.ethogram
        window_start, window_end = ethogram.frame_window()
        raster.set_view(
            window_start,
            window_end,
            ethogram.current_frame,
            self.timestamp_service.timestamps,
        )

    def _sync_ephys_events(self) -> None:
        raster = self.navigator_panel.ephys_raster
        if not raster.has_neurons():
            return
        raster.refresh_events(self.navigator_panel.ethogram)
        self._sync_ephys_view()

    def _open_project_inputs(self) -> None:
        dialog = OpenProjectDialog(self)
        if dialog.exec() != QDialog.Accepted:
            return

        video_path = dialog.video_path()
        timestamp_path = dialog.timestamp_path()
        table_path = dialog.annotation_path()
        tracking_path = dialog.tracking_path()

        if not video_path:
            QMessageBox.warning(self, "Missing video", "Please set the video file path.")
            return
        if not Path(video_path).is_file():
            QMessageBox.warning(self, "Invalid video", f"Video file not found:\n{video_path}")
            return
        if not timestamp_path:
            QMessageBox.warning(self, "Missing timestamps", "Please set the timestamp file path.")
            return
        if not Path(timestamp_path).is_file():
            QMessageBox.warning(self, "Invalid timestamps", f"Timestamp file not found:\n{timestamp_path}")
            return
        if not table_path:
            table_path = str(OpenProjectDialog._default_annotation_path(Path(video_path).parent))

        table_file = AnnotationService.resolve_table_path(table_path, video_path=video_path)
        table_path = str(table_file)

        try:
            self.video_service.load_video(video_path)
            self.timestamp_service.load_file(timestamp_path)
            self._load_or_clear_tracking(tracking_path)

            animal_names: list[str] = []
            creating_new_table = not table_file.exists()
            if creating_new_table:
                if self.tracking_service.is_loaded and self.tracking_service.subjects:
                    animal_names = list(self.tracking_service.subjects)
                else:
                    text, ok = QInputDialog.getText(
                        self,
                        "Animal names",
                        "Annotation table not found — a new one will be created.\n"
                        "Enter comma-separated animal names (optional; edit later via Annotation → Animals…):",
                    )
                    if ok and text.strip():
                        animal_names = [name.strip() for name in text.split(",") if name.strip()]

            self.annotation_service.load_or_create_table(
                table_path,
                animal_names,
                video_path=video_path,
            )
            id_images_dir = self._resolve_id_images_dir(
                self.annotation_service.id_images_dir,
                video_path=video_path,
                table_path=table_path,
            )
            if id_images_dir:
                self.annotation_service.id_images_dir = id_images_dir
            if creating_new_table:
                self.control_panel.append_log(
                    f"New annotation table will be created on first Submit event: {table_path}"
                )
            self._sync_tracking_to_control_panel()
            self.control_panel.set_animal_names(self.annotation_service.animal_names)
            self.control_panel.set_id_images_dir(self.annotation_service.id_images_dir or None)
            self.navigator_panel.ethogram.clear_comparison()
            self._clear_compare_action.setEnabled(False)
            self.navigator_panel.ethogram.set_data(
                self.annotation_service.annotations,
                0,
                self.video_service.total_frames,
                self.timestamp_service.timestamps,
                animal_names=self.annotation_service.animal_names,
                fps=self.video_service.fps,
                type_colors=self.control_panel.event_type_color_map(),
                type_legend_labels=self.control_panel.event_type_legend_label_map(),
                environmental_types=self.control_panel.environmental_type_keys(),
            )
            self.navigator_panel.set_playback_fps(self.video_service.fps)
            self.navigator_panel.pause_playback()
            self._sync_navigation_filters()
            self._seek_to_frame(0)
            self.statusBar().showMessage("Project loaded.", 4000)
            video_frames = int(self.video_service.total_frames)
            ts_frames = len(self.timestamp_service.timestamps)
            self.control_panel.append_log(f"Project loaded: video={video_path}")
            self.control_panel.append_log(f"Timestamps: {timestamp_path}")
            self.control_panel.append_log(
                f"Frame count: video={video_frames}, timestamps={ts_frames}"
                + ("" if video_frames == ts_frames else " (MISMATCH)")
            )
            self.control_panel.append_log(f"Annotations: {table_path}")
            if self.tracking_service.is_loaded and self.tracking_service.source_path is not None:
                bodyparts = ", ".join(self.tracking_service.bodyparts) or "—"
                self.control_panel.append_log(
                    f"Tracking: {self.tracking_service.source_path} "
                    f"({self.tracking_service.row_count} rows, "
                    f"{len(self.tracking_service.subjects)} subjects, "
                    f"bodyparts=[{bodyparts}])"
                )
            if self.annotation_service.id_images_dir and Path(self.annotation_service.id_images_dir).is_dir():
                self.control_panel.append_log(f"ID images: {self.annotation_service.id_images_dir}")
        except Exception as exc:
            QMessageBox.critical(self, "Failed to load project", str(exc))
            self.control_panel.append_log(f"ERROR: load failed — {exc}")

    @staticmethod
    def _id_images_dir_candidates(search_dir: Path) -> list[Path]:
        return [
            search_dir / "id_images",
            search_dir / "ID_images",
            search_dir / "id_photos",
        ]

    def _resolve_id_images_dir(
        self,
        stored_dir: str,
        *,
        video_path: str,
        table_path: str,
    ) -> str:
        stored = (stored_dir or "").strip()
        if stored:
            p = Path(stored).expanduser()
            if p.is_dir():
                return str(p)

        settings = QSettings("SocialBehaviorAnnotator", "SocialBehaviorAnnotator")
        from_csv = str(settings.value(f"paths/id_images_for/{table_path}", "")).strip()
        if from_csv and Path(from_csv).expanduser().is_dir():
            return str(Path(from_csv).expanduser())

        video_parent = Path(video_path).parent
        for candidate in self._id_images_dir_candidates(video_parent):
            if candidate.is_dir():
                return str(candidate)
        table_parent = Path(table_path).parent
        if table_parent != video_parent:
            for candidate in self._id_images_dir_candidates(table_parent):
                if candidate.is_dir():
                    return str(candidate)
        return stored

    def _persist_id_images_dir_for_table(self, table_path: Path, id_images_dir: str) -> None:
        if table_path.suffix.lower() != ".csv":
            return
        table_path = table_path.expanduser().resolve()
        value = (id_images_dir or "").strip()
        settings = QSettings("SocialBehaviorAnnotator", "SocialBehaviorAnnotator")
        key = f"paths/id_images_for/{table_path}"
        if value:
            settings.setValue(key, value)
        else:
            settings.remove(key)

    @staticmethod
    def _navigation_shortcuts_blocked() -> bool:
        w = QApplication.focusWidget()
        while w is not None:
            if isinstance(
                w,
                (QLineEdit, QPlainTextEdit, QTextEdit, QAbstractSpinBox, QAbstractItemView, QComboBox),
            ):
                return True
            w = w.parentWidget()
        return False

    def _seek_to_frame(self, frame_index: int) -> None:
        try:
            frame = self.video_service.get_frame(frame_index)
        except Exception as exc:
            self.navigator_panel.pause_playback()
            QMessageBox.warning(self, "Seek error", str(exc))
            self.control_panel.append_log(f"Seek error (frame {frame_index}): {exc}")
            return

        actual_index = int(self.video_service.current_frame_index)
        dt_value, unix_value, ts_raw = self.timestamp_service.timestamp_for_frame(actual_index)
        tracking_poses = self._tracking_poses_for_frame(actual_index)
        self._apply_tracking_overlay(tracking_poses, refresh=False)
        self.video_panel.set_frame(frame, actual_index, dt_value, unix_value)
        self.control_panel.set_current_frame_image(frame)
        self.control_panel.set_current_time(actual_index, dt_value, unix_value, ts_raw)
        self.navigator_panel.set_current_frame(actual_index, self.video_service.total_frames)
        self.navigator_panel.ethogram.set_playhead(actual_index)
        self.control_panel.update_kinematics_playhead(unix_value)
        self._sync_ephys_view()

    def _sync_tracking_to_control_panel(self) -> None:
        self.control_panel.set_tracking_service(
            self.tracking_service,
            id_mapping=self.id_mapping_service.mapping,
        )
        self.control_panel.set_show_tracking_overlay(self.video_panel.tracking_toggle.isChecked())
        self.control_panel.refresh_kinematics()

    def _load_id_mapping_for_tracking(self, tracking_path: str | Path) -> None:
        loaded = self.id_mapping_service.load_sidecar(tracking_path)
        if loaded and self.id_mapping_service.path is not None:
            n = len(self.id_mapping_service.mapping)
            self.control_panel.append_log(
                f"ID mapping loaded: {self.id_mapping_service.path} ({n} entries)"
            )
        elif self.id_mapping_service.path is not None:
            self.control_panel.append_log(
                f"ID mapping: no sidecar yet ({self.id_mapping_service.path.name})"
            )

    def _tracking_overlay_labels(self) -> dict[str, str]:
        return {
            sid: self.id_mapping_service.label_for(sid)
            for sid in self.tracking_service.subjects
        }

    def _tracking_overlay_colors(self) -> dict[str, QColor]:
        colors: dict[str, QColor] = {}
        animals = self.annotation_service.animal_names
        for sid in self.tracking_service.subjects:
            animal = self.id_mapping_service.animal_for(sid)
            if animal and animal in animals:
                idx = animals.index(animal)
                colors[sid] = QColor(ANIMAL_COLORS[idx % len(ANIMAL_COLORS)])
        return colors

    def _load_or_clear_tracking(self, tracking_path: str) -> None:
        path = (tracking_path or "").strip()
        if not path:
            self._clear_tracking(log=False)
            return
        if not Path(path).is_file():
            self._clear_tracking(log=False)
            self.control_panel.append_log(f"Tracking file not found (skipped): {path}")
            return
        self.tracking_service.load_file(path)
        self._load_id_mapping_for_tracking(path)
        self._apply_tracking_overlay({})
        self._sync_tracking_to_control_panel()

    def _tracking_poses_for_frame(self, frame_index: int) -> dict[str, dict[str, tuple[float, float]]]:
        if not self.tracking_service.is_loaded:
            return {}
        return self.tracking_service.keypoints_for_frame(
            frame_index,
            self.timestamp_service.timestamps,
        )

    def _apply_tracking_overlay(
        self,
        poses: dict[str, dict[str, tuple[float, float]]],
        *,
        refresh: bool = True,
    ) -> None:
        if not self.tracking_service.is_loaded:
            self.video_panel.set_tracking_overlay({}, loaded=False, refresh=refresh)
            return
        name = self.tracking_service.source_path.name if self.tracking_service.source_path else ""
        self.video_panel.set_tracking_overlay(
            poses,
            subjects=self.tracking_service.subjects,
            labels=self._tracking_overlay_labels(),
            colors=self._tracking_overlay_colors(),
            loaded=True,
            source_name=name,
            refresh=refresh,
        )

    def _update_tracking_overlay(self, frame_index: int) -> None:
        self._apply_tracking_overlay(self._tracking_poses_for_frame(frame_index))

    def _load_tracking_csv(self) -> None:
        start_dir = ""
        if self.tracking_service.source_path is not None:
            start_dir = str(self.tracking_service.source_path.parent)
        elif self.annotation_service.table_path is not None:
            start_dir = str(self.annotation_service.table_path.parent)
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Load tracking CSV",
            start_dir,
            "CSV files (*.csv);;All Files (*)",
        )
        if not path:
            return
        try:
            self.tracking_service.load_file(path)
            self._load_id_mapping_for_tracking(path)
            self._apply_tracking_overlay(
                self._tracking_poses_for_frame(self.video_service.current_frame_index)
            )
            self._sync_tracking_to_control_panel()
            bodyparts = ", ".join(self.tracking_service.bodyparts) or "—"
            self.control_panel.append_log(
                f"Tracking loaded: {path} ({self.tracking_service.row_count} rows, "
                f"{len(self.tracking_service.subjects)} subjects, bodyparts=[{bodyparts}])"
            )
            self.statusBar().showMessage("Tracking loaded.", 3000)
        except Exception as exc:
            QMessageBox.warning(self, "Tracking load failed", str(exc))
            self.control_panel.append_log(f"ERROR: tracking load — {exc}")

    def _clear_tracking(self, *, log: bool = True) -> None:
        self.tracking_service.clear()
        self.id_mapping_service.clear()
        self._set_id_mapping_mode(False)
        self.video_panel.set_tracking_overlay({}, loaded=False)
        self._sync_tracking_to_control_panel()
        if log:
            self.control_panel.append_log("Tracking cleared.")
            self.statusBar().showMessage("Tracking cleared.", 3000)

    def _toggle_id_mapping_mode(self, checked: bool) -> None:
        self._set_id_mapping_mode(bool(checked))

    def _set_id_mapping_mode(self, enabled: bool) -> None:
        if enabled and not self.tracking_service.is_loaded:
            QMessageBox.warning(self, "Map IDs", "Load a tracking CSV first.")
            self._map_ids_action.blockSignals(True)
            self._map_ids_action.setChecked(False)
            self._map_ids_action.blockSignals(False)
            self._id_mapping_mode = False
            self.video_panel.set_mapping_mode(False)
            return
        self._id_mapping_mode = enabled
        self._map_ids_action.blockSignals(True)
        self._map_ids_action.setChecked(enabled)
        self._map_ids_action.blockSignals(False)
        self.video_panel.set_mapping_mode(enabled)
        if enabled:
            self.control_panel.append_log(
                "ID mapping mode ON — click a tracked object, then choose an animal name."
            )
            self.statusBar().showMessage("ID mapping mode: click a tracked object.", 5000)
        else:
            self.control_panel.append_log("ID mapping mode OFF.")

    def _reload_id_mapping(self) -> None:
        if self.tracking_service.source_path is None:
            QMessageBox.warning(self, "Reload ID mapping", "Load a tracking CSV first.")
            return
        try:
            self._load_id_mapping_for_tracking(self.tracking_service.source_path)
            self._apply_tracking_overlay(
                self._tracking_poses_for_frame(self.video_service.current_frame_index)
            )
            self._sync_tracking_to_control_panel()
            self.statusBar().showMessage("ID mapping reloaded.", 3000)
        except Exception as exc:
            QMessageBox.warning(self, "Reload ID mapping failed", str(exc))
            self.control_panel.append_log(f"ERROR: ID mapping reload — {exc}")

    def _save_id_mapping(self) -> None:
        if self.tracking_service.source_path is None:
            QMessageBox.warning(self, "Save ID mapping", "Load a tracking CSV first.")
            return
        if self.id_mapping_service.path is None:
            self.id_mapping_service.bind_tracking_path(self.tracking_service.source_path)
        try:
            path = self.id_mapping_service.save_sidecar()
            if path is None:
                raise RuntimeError("No ID mapping path configured.")
            self.control_panel.append_log(
                f"ID mapping saved: {path} ({len(self.id_mapping_service.mapping)} entries)"
            )
            self.statusBar().showMessage("ID mapping saved.", 3000)
        except Exception as exc:
            QMessageBox.warning(self, "Save ID mapping failed", str(exc))
            self.control_panel.append_log(f"ERROR: ID mapping save — {exc}")

    def _export_tracking_with_mapped_names(self) -> None:
        if self.tracking_service.source_path is None:
            QMessageBox.warning(
                self,
                "Export tracking",
                "Load a tracking CSV first.",
            )
            return
        if not self.id_mapping_service.mapping:
            QMessageBox.warning(
                self,
                "Export tracking",
                "ID mapping is empty.\nMap temporary IDs first (Tracking → Map IDs…).",
            )
            return

        src = self.tracking_service.source_path
        default_path = src.with_name(f"{src.stem}_named{src.suffix}")
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export tracking CSV with mapped names",
            str(default_path),
            "CSV files (*.csv);;All Files (*)",
        )
        if not path:
            return
        try:
            dest, renamed = export_tracking_csv_with_mapped_names(
                src,
                path,
                self.id_mapping_service.mapping,
            )
            unmapped = [
                sid
                for sid in self.tracking_service.subjects
                if sid not in self.id_mapping_service.mapping
            ]
            msg = (
                f"Exported mapped tracking CSV: {dest} "
                f"({renamed} subject{'s' if renamed != 1 else ''} renamed)"
            )
            if unmapped:
                msg += f"; kept temp IDs for: {', '.join(unmapped[:12])}"
                if len(unmapped) > 12:
                    msg += "…"
            self.control_panel.append_log(msg)
            self.statusBar().showMessage("Mapped tracking CSV exported.", 4000)
            QMessageBox.information(self, "Export complete", msg)
        except Exception as exc:
            QMessageBox.warning(self, "Export tracking failed", str(exc))
            self.control_panel.append_log(f"ERROR: mapped tracking export — {exc}")

    def _on_frame_clicked(self, x: float, y: float) -> None:
        # Always keep zoom preview updated.
        self.control_panel.handle_frame_click_for_role(x, y)
        if self._id_mapping_mode:
            self._handle_id_mapping_click(x, y)

    def _handle_id_mapping_click(self, x: float, y: float) -> None:
        if not self.tracking_service.is_loaded:
            return
        frame = self.video_panel.current_frame
        if frame is None:
            return
        height, width = int(frame.shape[0]), int(frame.shape[1])
        px = float(max(0.0, min(1.0, x)) * (width - 1 if width > 1 else 0))
        py = float(max(0.0, min(1.0, y)) * (height - 1 if height > 1 else 0))
        keypoints = self._tracking_poses_for_frame(self.video_service.current_frame_index)
        if not keypoints:
            self.control_panel.append_log("No tracked object near click.")
            return
        temp_id = nearest_temp_id(
            keypoints,
            px,
            py,
            radius_px=hit_radius_px(width, height),
        )
        if temp_id is None:
            self.control_panel.append_log("No tracked object near click.")
            return
        self._assign_animal_to_temp_id(temp_id)

    def _assign_animal_to_temp_id(self, temp_id: str) -> None:
        animals = list(self.annotation_service.animal_names)
        if not animals:
            QMessageBox.warning(
                self,
                "Map IDs",
                "No annotation animal names configured.\n"
                "Add them via Annotation → Animals… first.",
            )
            return

        current = self.id_mapping_service.animal_for(temp_id)
        items: list[str] = ["(Unmap)"]
        for name in animals:
            owner = self.id_mapping_service.temp_id_for(name)
            if owner and owner != temp_id:
                items.append(f"{name}  [currently {owner}]")
            elif owner == temp_id:
                items.append(f"{name}  [current]")
            else:
                items.append(name)

        default_idx = 0
        if current:
            for i, item in enumerate(items):
                if item == current or item.startswith(f"{current}  "):
                    default_idx = i
                    break

        choice, ok = QInputDialog.getItem(
            self,
            "Map tracking ID",
            f"Assign animal name to temporary ID “{temp_id}”:",
            items,
            default_idx,
            False,
        )
        if not ok:
            return

        try:
            if choice == "(Unmap)":
                self.id_mapping_service.unmap(temp_id)
                self.control_panel.append_log(f"Unmapped tracking ID {temp_id}")
            else:
                animal_name = choice.split("  [", 1)[0].strip()
                self.id_mapping_service.assign(temp_id, animal_name)
                self.control_panel.append_log(f"Mapped {temp_id} → {animal_name}")
            if self.id_mapping_service.path is None and self.tracking_service.source_path is not None:
                self.id_mapping_service.bind_tracking_path(self.tracking_service.source_path)
            saved = self.id_mapping_service.save_sidecar()
            if saved is not None:
                self.control_panel.append_log(f"ID mapping saved: {saved}")
            self._apply_tracking_overlay(
                self._tracking_poses_for_frame(self.video_service.current_frame_index)
            )
            self._sync_tracking_to_control_panel()
        except Exception as exc:
            QMessageBox.warning(self, "Map IDs failed", str(exc))
            self.control_panel.append_log(f"ERROR: ID mapping — {exc}")
    def _seek_to_datetime(self, dt_text: str) -> None:
        if not self.timestamp_service.timestamps:
            return
        try:
            from datetime import datetime

            target_unix = datetime.fromisoformat(dt_text).timestamp()
        except Exception:
            return
        closest_idx = min(
            range(len(self.timestamp_service.timestamps)),
            key=lambda idx: abs(self.timestamp_service.timestamps[idx] - float(target_unix)),
        )
        self._seek_to_frame(closest_idx)

    def _max_video_frame_index(self) -> int | None:
        """Last valid frame index for the loaded video (None if unknown)."""
        tf = self.video_service.total_frames
        if tf <= 0:
            return None
        return max(0, tf - 1)

    def _sync_navigation_filters(self) -> None:
        self.navigator_panel.set_navigation_filters(
            self.annotation_service.animal_names,
            self.control_panel.event_type_specs(),
            self._annotation_table_types(),
        )
        self._update_navigation_match_count()

    def _update_navigation_match_count(self) -> None:
        if not self.timestamp_service.timestamps:
            self.navigator_panel.set_navigation_match_count(None)
            return
        type_keys, animal_keys, ambiguous_keys = self.navigator_panel.navigation_filters()
        count = self.annotation_service.navigable_event_count(
            self.timestamp_service.timestamps,
            max_frame_index=self._max_video_frame_index(),
            type_keys=type_keys,
            animal_keys=animal_keys,
            ambiguous_keys=ambiguous_keys,
        )
        self.navigator_panel.set_navigation_match_count(count)

    def _jump_to_next_event(self) -> None:
        max_idx = self._max_video_frame_index()
        if max_idx is None:
            return
        type_keys, animal_keys, ambiguous_keys = self.navigator_panel.navigation_filters()
        frame_index, event, iloc = self.annotation_service.next_event_from_current_time(
            self.video_service.current_frame_index,
            self.timestamp_service.timestamps,
            max_frame_index=max_idx,
            current_iloc=self.control_panel._editing_iloc,
            type_keys=type_keys,
            animal_keys=animal_keys,
            ambiguous_keys=ambiguous_keys,
        )
        if frame_index is None:
            self.statusBar().showMessage(
                "No later event matches the current filters.", 4000
            )
            return
        self._seek_to_frame(frame_index)
        if event is not None and iloc is not None:
            self.control_panel.populate_from_event(event, iloc=iloc, seek_frame=frame_index)

    def _jump_to_previous_event(self) -> None:
        max_idx = self._max_video_frame_index()
        if max_idx is None:
            return
        type_keys, animal_keys, ambiguous_keys = self.navigator_panel.navigation_filters()
        frame_index, event, iloc = self.annotation_service.previous_event_from_current_time(
            self.video_service.current_frame_index,
            self.timestamp_service.timestamps,
            max_frame_index=max_idx,
            current_iloc=self.control_panel._editing_iloc,
            type_keys=type_keys,
            animal_keys=animal_keys,
            ambiguous_keys=ambiguous_keys,
        )
        if frame_index is None:
            self.statusBar().showMessage(
                "No earlier event matches the current filters.", 4000
            )
            return
        self._seek_to_frame(frame_index)
        if event is not None and iloc is not None:
            self.control_panel.populate_from_event(event, iloc=iloc, seek_frame=frame_index)

    def _on_submit_event(self, event) -> None:
        try:
            prev_rows = len(self.annotation_service.annotations)
            if event.editing_iloc is not None:
                self.annotation_service.update_event_at_iloc(event.editing_iloc, event)
            else:
                if not (event.event_id or "").strip():
                    event.event_id = self.annotation_service.generate_event_id()
                self.annotation_service.append_event(event)
                if len(self.annotation_service.annotations) <= prev_rows:
                    raise RuntimeError("Event was not added to the annotation table.")
            self._save_annotations()
        except Exception as exc:
            QMessageBox.critical(self, "Save failed", str(exc))
            self.control_panel.append_log(f"ERROR: event save failed — {exc}")
            return

        self.navigator_panel.ethogram.set_data(
            self.annotation_service.annotations,
            self.video_service.current_frame_index,
            self.video_service.total_frames,
            self.timestamp_service.timestamps,
            animal_names=self.annotation_service.animal_names,
            fps=self.video_service.fps,
            type_colors=self.control_panel.event_type_color_map(),
            type_legend_labels=self.control_panel.event_type_legend_label_map(),
            environmental_types=self.control_panel.environmental_type_keys(),
        )
        self._sync_navigation_filters()
        if event.editing_iloc is not None:
            iloc = event.editing_iloc
            row_dict = self.annotation_service.annotations.iloc[iloc].to_dict()
            eid = str(row_dict.get("event_id", "")).strip()
            self.control_panel.populate_from_event(row_dict, iloc=iloc, seek_frame=None)
            QMessageBox.information(self, "Saved", f"Event {eid} updated.")
            self.control_panel.append_log(f"Updated event {eid} ({event.event_type})")
        else:
            QMessageBox.information(self, "Saved", f"Event {event.event_id} saved.")
            self.control_panel.append_log(f"Saved event {event.event_id} ({event.event_type})")
            self.control_panel.reset_new_event_form()

    def _on_delete_event(self, iloc: int) -> None:
        try:
            deleted = self.annotation_service.delete_event_at_iloc(int(iloc))
            eid = str(deleted.get("event_id", "")).strip() or "(unknown)"
            event_type = str(deleted.get("type", "")).strip()
            self._save_annotations(allow_empty=True)
        except Exception as exc:
            QMessageBox.critical(self, "Delete failed", str(exc))
            self.control_panel.append_log(f"ERROR: event delete failed — {exc}")
            return

        self.navigator_panel.ethogram.set_data(
            self.annotation_service.annotations,
            self.video_service.current_frame_index,
            self.video_service.total_frames,
            self.timestamp_service.timestamps,
            animal_names=self.annotation_service.animal_names,
            fps=self.video_service.fps,
            type_colors=self.control_panel.event_type_color_map(),
            type_legend_labels=self.control_panel.event_type_legend_label_map(),
            environmental_types=self.control_panel.environmental_type_keys(),
        )
        self._sync_navigation_filters()
        self.control_panel.btn_mode_create.setChecked(True)
        self.control_panel.reset_new_event_form()
        QMessageBox.information(self, "Deleted", f"Event {eid} deleted.")
        self.control_panel.append_log(
            f"Deleted event {eid}" + (f" ({event_type})" if event_type else "")
        )

    def _import_behavior_events(self) -> None:
        """Merge events from a CSV or Excel file into the current annotation and save."""
        if self.annotation_service.table_path is None:
            QMessageBox.warning(
                self,
                "Import behavior events",
                "Open a project with an annotation table before importing events.",
            )
            return
        tolerance_s = self._ask_import_time_tolerance()
        if tolerance_s is None:
            return
        start_dir = str(self.annotation_service.table_path.parent)
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Import behavior events",
            start_dir,
            "Annotation tables (*.csv *.xlsx *.xls);;CSV files (*.csv);;Excel files (*.xlsx *.xls);;All Files (*)",
        )
        if not path:
            return
        try:
            incoming, _names, _id_images_dir = TableStore().load(path)
            result = merge_behavior_events(
                self.annotation_service.annotations,
                incoming,
                list(self.annotation_service.animal_names),
                time_tolerance_s=tolerance_s,
            )
        except Exception as exc:
            QMessageBox.warning(self, "Import behavior events", str(exc))
            self.control_panel.append_log(f"ERROR: behavior import failed — {exc}")
            return

        names_changed = result.animal_names != list(self.annotation_service.animal_names)
        if result.added == 0 and not names_changed:
            self._report_import_without_changes(path, result)
            return
        if result.skipped_identical > 0:
            if not self._confirm_import_only_new(path, result):
                self.control_panel.append_log(
                    "Import cancelled. Events already in the annotation were not imported, "
                    "and new events were not saved."
                )
                return
        elif result.overlaps and not self._confirm_import_with_overlaps(result):
            self.control_panel.append_log(
                "Import cancelled — a rat initiates more than one overlapping event. "
                "Annotation was not saved."
            )
            for overlap in result.overlaps:
                self.control_panel.append_log(f"WARNING: {overlap.message}")
            return

        previous_annotations = self.annotation_service.annotations
        previous_names = list(self.annotation_service.animal_names)
        self.annotation_service.annotations = result.annotations
        self.annotation_service.animal_names = list(result.animal_names)
        try:
            self.annotation_service.save()
        except Exception as exc:
            self.annotation_service.annotations = previous_annotations
            self.annotation_service.animal_names = previous_names
            QMessageBox.warning(self, "Import behavior events", str(exc))
            self.control_panel.append_log(f"ERROR: behavior import save failed — {exc}")
            return

        if names_changed:
            self.control_panel.set_animal_names(self.annotation_service.animal_names)
        self._refresh_annotation_views()
        summary = self._import_summary(path, result)
        if result.overlaps:
            summary += (
                f" Saved with {len(result.overlaps)} initiator overlap"
                f"{'s' if len(result.overlaps) != 1 else ''} still in the annotation."
            )
            for overlap in result.overlaps:
                self.control_panel.append_log(f"WARNING: {overlap.message}")
        self.control_panel.append_log(summary)
        self.statusBar().showMessage("Behavior events imported.", 4000)
        QMessageBox.information(self, "Import behavior events", summary)

    def _ask_import_time_tolerance(self) -> float | None:
        settings = QSettings("SocialBehaviorAnnotator", "SocialBehaviorAnnotator")
        stored = settings.value("import/time_tolerance_s", DEFAULT_TIME_TOLERANCE_S)
        try:
            current = float(stored)
        except (TypeError, ValueError):
            current = DEFAULT_TIME_TOLERANCE_S
        dialog = ImportTimeToleranceDialog(self, seconds=current)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        seconds = dialog.seconds()
        settings.setValue("import/time_tolerance_s", seconds)
        return seconds

    def _same_event_phrase(self, result: BehaviorImportResult) -> str:
        return (
            "same initiator and victims, start and end within "
            f"{format_time_tolerance(result.time_tolerance_s)}"
        )

    def _report_import_without_changes(self, path: str, result: BehaviorImportResult) -> None:
        if result.skipped_identical:
            skipped = result.skipped_identical
            summary = (
                f"No new events in {Path(path).name}. "
                f"{skipped} event{'s' if skipped != 1 else ''} "
                f"{'are' if skipped != 1 else 'is'} already in the annotation "
                f"({self._same_event_phrase(result)})."
            )
        else:
            summary = f"No behavior events found in {Path(path).name}."
        if result.overlaps:
            summary += (
                "\n\nThe current annotation already has a rat initiating more than one "
                "overlapping event:\n"
                + "\n".join(overlap.message for overlap in result.overlaps[:8])
            )
            if len(result.overlaps) > 8:
                summary += f"\n… and {len(result.overlaps) - 8} more."
            for overlap in result.overlaps:
                self.control_panel.append_log(f"WARNING: {overlap.message}")
        self.control_panel.append_log(summary.replace("\n", " "))
        QMessageBox.information(self, "Import behavior events", summary)

    def _confirm_import_only_new(self, path: str, result: BehaviorImportResult) -> bool:
        """Ask to save only incoming events that are not already in the annotation."""
        skipped = result.skipped_identical
        added = result.added
        box = QMessageBox(self)
        box.setWindowTitle("Import behavior events")
        box.setText("Duplicate events found.")
        box.setInformativeText(
            f"{skipped} event{'s' if skipped != 1 else ''} in {Path(path).name} "
            f"{'match' if skipped != 1 else 'matches'} an event already in the annotation "
            f"({self._same_event_phrase(result)}).\n\n"
            f"{added} event{'s' if added != 1 else ''} "
            f"{'are' if added != 1 else 'is'} not in the current annotation."
        )
        if result.overlaps:
            box.setIcon(QMessageBox.Icon.Warning)
            preview = [overlap.message for overlap in result.overlaps[:8]]
            if len(result.overlaps) > 8:
                preview.append(f"… and {len(result.overlaps) - 8} more (see Details).")
            box.setInformativeText(
                box.informativeText()
                + "\n\nA rat is also the initiator of overlapping events:\n\n"
                + "\n\n".join(preview)
            )
            box.setDetailedText("\n\n".join(overlap.message for overlap in result.overlaps))
        else:
            box.setIcon(QMessageBox.Icon.Question)
        import_button = box.addButton(
            "Import only new events",
            QMessageBox.ButtonRole.AcceptRole,
        )
        cancel_button = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel_button if result.overlaps else import_button)
        box.exec()
        return box.clickedButton() is import_button

    def _confirm_import_with_overlaps(self, result: BehaviorImportResult) -> bool:
        preview = [overlap.message for overlap in result.overlaps[:8]]
        if len(result.overlaps) > 8:
            preview.append(f"… and {len(result.overlaps) - 8} more (see Details).")
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Import behavior events")
        box.setText(
            "A rat is involved in overlapping events and is the initiator of more than one of them."
        )
        box.setInformativeText(
            "The merged annotation has not been saved.\n\n" + "\n\n".join(preview)
        )
        box.setDetailedText("\n\n".join(overlap.message for overlap in result.overlaps))
        save_button = box.addButton("Save anyway", QMessageBox.ButtonRole.AcceptRole)
        cancel_button = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel_button)
        box.exec()
        return box.clickedButton() is save_button

    def _import_summary(self, path: str, result: BehaviorImportResult) -> str:
        added = result.added
        skipped = result.skipped_identical
        parts = [
            f"Added {added} event{'s' if added != 1 else ''} from {Path(path).name}.",
            (
                f"Skipped {skipped} event{'s' if skipped != 1 else ''} already in the annotation "
                f"({self._same_event_phrase(result)})."
                if skipped
                else "No identical events were skipped."
            ),
        ]
        if result.added_without_start_time:
            parts.append(
                f"{result.added_without_start_time} added event"
                f"{'s have' if result.added_without_start_time != 1 else ' has'} "
                "no parseable start time, so they were left out of the overlap check."
            )
        if result.added_without_end_time:
            parts.append(
                f"{result.added_without_end_time} added event"
                f"{'s have' if result.added_without_end_time != 1 else ' has'} "
                "no end time; each of those was treated as an instant at its start."
            )
        if not result.overlaps:
            parts.append(
                "Overlap check passed: no rat is the initiator of more than one event at the same time."
            )
        parts.append(f"Saved to {self.annotation_service.table_path}.")
        return " ".join(parts)

    def _refresh_annotation_views(self) -> None:
        self.navigator_panel.ethogram.set_data(
            self.annotation_service.annotations,
            self.video_service.current_frame_index,
            self.video_service.total_frames,
            self.timestamp_service.timestamps,
            animal_names=self.annotation_service.animal_names,
            fps=self.video_service.fps,
            type_colors=self.control_panel.event_type_color_map(),
            type_legend_labels=self.control_panel.event_type_legend_label_map(),
            environmental_types=self.control_panel.environmental_type_keys(),
        )
        self._sync_navigation_filters()

    def _save_annotations(self, *, allow_empty: bool = False) -> None:
        try:
            row_count = len(self.annotation_service.annotations)
            if row_count == 0 and not allow_empty:
                self.control_panel.append_log(
                    "WARNING: no events in memory — use Submit event to save annotations."
                )
            self.annotation_service.save(allow_empty=allow_empty)
            table_path = self.annotation_service.table_path
            path_text = str(table_path) if table_path is not None else "(unknown path)"
            self.statusBar().showMessage("Annotations saved.", 3000)
            self.control_panel.append_log(
                f"Annotations saved to disk: {path_text} ({row_count} event{'s' if row_count != 1 else ''})"
            )
        except Exception as exc:
            QMessageBox.warning(self, "Save failed", str(exc))
            self.control_panel.append_log(f"ERROR: save failed — {exc}")

    def _open_export_clips_dialog(self) -> None:
        if self.video_service.video_path is None:
            QMessageBox.warning(self, "No video", "Load project inputs first.")
            return
        if self._export_clips_dialog is None:
            dialog = ExportClipsDialog(self)
            dialog.set_helpers(
                get_playhead=self._export_playhead,
                resolve_text=self._export_resolve_text,
            )
            dialog.export_requested.connect(self._run_export_clips)
            dialog.settings_changed.connect(self._update_export_clips_preview)
            default_dir = self.video_service.video_path.parent / "event_clips"
            dialog.set_output_dir(default_dir)
            self._export_clips_dialog = dialog
        self._refresh_export_clips_dialog()
        self._export_clips_dialog.show()
        self._export_clips_dialog.raise_()
        self._export_clips_dialog.activateWindow()

    def _refresh_export_clips_dialog(self) -> None:
        dialog = self._export_clips_dialog
        if dialog is None:
            return
        has_event = self.control_panel._editing_iloc is not None
        dialog.set_current_event_available(has_event)
        extra_types = self._annotation_table_types()
        specs = self.control_panel.event_type_specs()
        dialog.set_type_options(specs, extra_types)
        dialog.set_ethogram_type_options(specs, extra_types)
        dialog.set_animal_options(self.annotation_service.animal_names)
        if self.video_service.video_path is not None and not dialog.output_dir().as_posix():
            dialog.set_output_dir(self.video_service.video_path.parent / "event_clips")
        self._update_export_clips_preview()

    def _export_playhead(self) -> tuple[int, str] | None:
        if self.video_service.video_path is None:
            return None
        frame = int(self.video_service.current_frame_index)
        dt_value, _unix, _raw = self.timestamp_service.timestamp_for_frame(frame)
        return frame, dt_value

    def _export_resolve_text(self, text: str) -> tuple[int, str] | None:
        max_idx = self._max_video_frame_index()
        frame = self.annotation_service.frame_from_user_text(
            text,
            self.timestamp_service.timestamps,
            max_frame_index=max_idx,
        )
        if frame is None:
            return None
        dt_value, _unix, _raw = self.timestamp_service.timestamp_for_frame(frame)
        return int(frame), dt_value

    def _annotation_table_types(self) -> list[str]:
        df = self.annotation_service.annotations
        if df.empty or "type" not in df.columns:
            return []
        seen: set[str] = set()
        out: list[str] = []
        for value in df["type"].tolist():
            if value is None:
                continue
            text = str(value).strip()
            if not text or text.lower() == "nan":
                continue
            key = text.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(text)
        return out

    def _matching_event_ilocs(self, selected_keys: set[str]) -> list[int]:
        df = self.annotation_service.annotations
        if df.empty or "type" not in df.columns:
            return []
        matches: list[int] = []
        for iloc in range(len(df)):
            if row_type_matches(df.iloc[iloc].get("type"), selected_keys):
                matches.append(iloc)
        return matches

    def _update_export_clips_preview(self) -> None:
        dialog = self._export_clips_dialog
        if dialog is None:
            return
        scope = dialog.scope()
        if scope == SCOPE_CURRENT:
            if self.control_panel._editing_iloc is None:
                dialog.set_count_preview("No event loaded. Jump to an event first.")
            else:
                dialog.set_count_preview("1 event")
            return
        if scope == SCOPE_TYPES:
            n = len(self._matching_event_ilocs(dialog.selected_type_keys()))
            dialog.set_count_preview(
                f"{n} event{'s' if n != 1 else ''} of selected types"
            )
            return
        start = self.annotation_service.frame_from_user_text(
            dialog.custom_start_text(),
            self.timestamp_service.timestamps,
            max_frame_index=self._max_video_frame_index(),
        )
        end = self.annotation_service.frame_from_user_text(
            dialog.custom_end_text(),
            self.timestamp_service.timestamps,
            max_frame_index=self._max_video_frame_index(),
        )
        if start is None or end is None:
            dialog.set_count_preview("1 custom clip — set start and end")
            return
        if end < start:
            dialog.set_count_preview("Custom window: end must be at or after start")
            return
        n_frames = end - start + 1
        fps = float(self.video_service.fps) if self.video_service.fps and self.video_service.fps > 0 else 30.0
        seconds = n_frames / fps
        dialog.set_count_preview(f"1 custom clip, {seconds:.1f} seconds ({n_frames} frames)")

    def _export_ethogram_overlay(self, dialog: ExportClipsDialog) -> ClipEthogramOverlay | None:
        if not dialog.ethogram_enabled():
            return None
        animals = dialog.selected_ethogram_animals()
        if not animals:
            return None
        total = int(self.video_service.total_frames) if self.video_service.total_frames > 0 else 1
        return ClipEthogramOverlay(
            events=self.annotation_service.annotations,
            timestamps=list(self.timestamp_service.timestamps),
            total_frames=total,
            animal_names=animals,
            type_keys=dialog.selected_ethogram_type_keys(),
            type_colors=self.control_panel.event_type_color_map(),
            type_legend_labels=self.control_panel.event_type_legend_label_map(),
            environmental_types=self.control_panel.environmental_type_keys(),
            fps=float(self.video_service.fps or 0.0),
        )

    def _run_export_clips(self) -> None:
        dialog = self._export_clips_dialog
        if dialog is None:
            return
        if self.video_service.video_path is None:
            QMessageBox.warning(self, "No video", "Load project inputs first.")
            return
        if not dialog.folder_edit.text().strip():
            QMessageBox.warning(self, "No output folder", "Choose an output folder.")
            return
        out_dir = dialog.output_dir()
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.warning(self, "Output folder", f"Could not create folder:\n{exc}")
            return

        jobs, skipped = self._build_export_jobs(out_dir)
        if not jobs and not skipped:
            QMessageBox.information(self, "Nothing to export", "No clips match the current settings.")
            return
        if not jobs:
            detail = "\n".join(skipped[:8])
            extra = f"\n… and {len(skipped) - 8} more." if len(skipped) > 8 else ""
            QMessageBox.warning(
                self,
                "Nothing to export",
                f"No clips could be resolved.\n\n{detail}{extra}",
            )
            return

        if dialog.scope() == SCOPE_TYPES and len(jobs) >= _BATCH_EXPORT_CONFIRM_THRESHOLD:
            answer = QMessageBox.question(
                self,
                "Export many clips",
                f"Export {len(jobs)} clips to\n{out_dir}?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        total_frames = max(1, sum(max(0, job.end_frame - job.start_frame + 1) for job in jobs))
        progress = QProgressDialog("Exporting clips…", "Cancel", 0, total_frames, self)
        progress.setWindowTitle("Export video clips")
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(0)
        progress.setValue(0)

        def on_progress(step: int, total: int, message: str) -> None:
            progress.setMaximum(total)
            progress.setValue(min(step, total))
            progress.setLabelText(message)
            QApplication.processEvents()

        result = self.clip_export_service.export_jobs(
            self.video_service.video_path,
            jobs,
            self.video_service.fps,
            raw_timestamps=self.timestamp_service.raw_timestamps,
            ethogram=self._export_ethogram_overlay(dialog),
            progress_callback=on_progress,
            should_cancel=progress.wasCanceled,
        )
        progress.setValue(progress.maximum())
        result.skipped.extend(skipped)
        self._report_export_result(result, out_dir)

    def _build_export_jobs(self, out_dir: Path):
        dialog = self._export_clips_dialog
        assert dialog is not None
        jobs = []
        skipped: list[str] = []
        reserved: set[Path] = set()
        max_idx = self._max_video_frame_index()
        timestamps = self.timestamp_service.timestamps
        scope = dialog.scope()

        if scope == SCOPE_CUSTOM:
            start = self.annotation_service.frame_from_user_text(
                dialog.custom_start_text(),
                timestamps,
                max_frame_index=max_idx,
            )
            end = self.annotation_service.frame_from_user_text(
                dialog.custom_end_text(),
                timestamps,
                max_frame_index=max_idx,
            )
            if start is None or end is None:
                QMessageBox.warning(
                    self,
                    "Invalid custom window",
                    "Set both start and end as a frame index or datetime.",
                )
                return [], []
            if end < start:
                QMessageBox.warning(
                    self,
                    "Invalid custom window",
                    "End must be at or after start.",
                )
                return [], []
            _dt, start_unix, _raw = self.timestamp_service.timestamp_for_frame(start)
            jobs.append(
                self.clip_export_service.build_custom_job(
                    start_frame=start,
                    end_frame=end,
                    start_unix=start_unix or None,
                    output_dir=out_dir,
                    reserved_paths=reserved,
                )
            )
            return jobs, skipped

        ilocs: list[int]
        if scope == SCOPE_CURRENT:
            iloc = self.control_panel._editing_iloc
            if iloc is None:
                QMessageBox.warning(
                    self,
                    "No event loaded",
                    "Jump to an event in the navigator first (Modify current event).",
                )
                return [], []
            ilocs = [int(iloc)]
        else:
            ilocs = self._matching_event_ilocs(dialog.selected_type_keys())

        df = self.annotation_service.annotations
        pad_before = dialog.pad_before_s()
        pad_after = dialog.pad_after_s()
        for iloc in ilocs:
            if iloc < 0 or iloc >= len(df):
                skipped.append(f"row {iloc}: no longer in the table")
                continue
            built = self.clip_export_service.build_event_job(
                df.iloc[iloc],
                iloc,
                annotation_service=self.annotation_service,
                video_timestamps=timestamps,
                max_frame_index=max_idx,
                pad_before_s=pad_before,
                pad_after_s=pad_after,
                output_dir=out_dir,
                reserved_paths=reserved,
            )
            if isinstance(built, str):
                skipped.append(built)
            else:
                jobs.append(built)
        return jobs, skipped

    def _report_export_result(self, result, out_dir: Path) -> None:
        written_n = len(result.written)
        sidecar_n = len(getattr(result, "sidecars", []) or [])
        skipped_n = len(result.skipped)
        failed_n = len(result.failed)
        parts = [f"Wrote {written_n} clip{'s' if written_n != 1 else ''} to {out_dir}."]
        if sidecar_n:
            parts.append(f"Wrote {sidecar_n} timestamp file{'s' if sidecar_n != 1 else ''}.")
        elif written_n:
            parts.append("No timestamp sidecars written.")
        if result.cancelled:
            parts.append("Export cancelled.")
        if skipped_n:
            parts.append(f"Skipped {skipped_n}.")
        if failed_n:
            parts.append(f"Failed {failed_n}.")
        detail_lines = []
        for path in result.written[:12]:
            detail_lines.append(f"wrote {path.name}")
            self.control_panel.append_log(f"Exported clip: {path}")
        if written_n > 12:
            detail_lines.append(f"… and {written_n - 12} more written.")
        for path in result.sidecars[:12]:
            detail_lines.append(f"wrote {path.name}")
            self.control_panel.append_log(f"Exported timestamps: {path}")
        if sidecar_n > 12:
            detail_lines.append(f"… and {sidecar_n - 12} more timestamp files.")
        for reason in result.skipped[:8]:
            detail_lines.append(f"skipped {reason}")
            self.control_panel.append_log(f"Clip export skipped: {reason}")
        for reason in result.failed[:8]:
            detail_lines.append(f"failed {reason}")
            self.control_panel.append_log(f"ERROR: clip export — {reason}")
        if skipped_n > 8:
            detail_lines.append(f"… and {skipped_n - 8} more skipped.")
        if failed_n > 8:
            detail_lines.append(f"… and {failed_n - 8} more failed.")
        message = " ".join(parts)
        if detail_lines:
            message = message + "\n\n" + "\n".join(detail_lines)
        if result.failed or (not result.written and result.skipped):
            QMessageBox.warning(self, "Export finished", message)
        else:
            QMessageBox.information(self, "Export finished", message)
        self.statusBar().showMessage(
            f"Exported {written_n} clip{'s' if written_n != 1 else ''}.",
            5000,
        )
        if written_n:
            self.control_panel.append_log(
                f"Clip export finished: {written_n} written, {sidecar_n} timestamp file(s), "
                f"{skipped_n} skipped, {failed_n} failed"
                + (" (cancelled)" if result.cancelled else "")
            )

    def _default_annotation_export_path(self) -> Path:
        table_path = self.annotation_service.table_path
        if table_path is not None:
            return table_path.with_name(f"{table_path.stem}_filtered{table_path.suffix}")
        if self.video_service.video_path is not None:
            return self.video_service.video_path.with_name(
                f"{self.video_service.video_path.stem}_annotations.csv"
            )
        return Path.home() / "annotations_export.csv"

    def _open_export_annotations_dialog(self) -> None:
        if self.annotation_service.table_path is None and self.annotation_service.annotations.empty:
            QMessageBox.warning(self, "No annotations", "Load project inputs first.")
            return
        if self._export_annotations_dialog is None:
            dialog = ExportAnnotationsDialog(self)
            dialog.set_helpers(
                get_playhead=self._export_playhead,
                resolve_text=self._export_resolve_text,
            )
            dialog.export_requested.connect(self._run_export_annotations)
            dialog.settings_changed.connect(self._update_export_annotations_preview)
            dialog.set_output_path(self._default_annotation_export_path())
            self._export_annotations_dialog = dialog
        self._refresh_export_annotations_dialog()
        self._export_annotations_dialog.show()
        self._export_annotations_dialog.raise_()
        self._export_annotations_dialog.activateWindow()

    def _refresh_export_annotations_dialog(self) -> None:
        dialog = self._export_annotations_dialog
        if dialog is None:
            return
        extra_types = self._annotation_table_types()
        specs = self.control_panel.event_type_specs()
        dialog.set_type_options(specs, extra_types)
        dialog.set_animal_options(self.annotation_service.animal_names)
        if not dialog.file_edit.text().strip():
            dialog.set_output_path(self._default_annotation_export_path())
        self._update_export_annotations_preview()

    def _annotation_export_unix(self, text: str) -> float | None:
        value = (text or "").strip()
        if not value:
            return None
        signed_digits = value[1:] if value.startswith("-") and len(value) > 1 else value
        if signed_digits.isdigit():
            frame = self.annotation_service.frame_from_user_text(
                value,
                self.timestamp_service.timestamps,
                max_frame_index=self._max_video_frame_index(),
            )
            if frame is None:
                return None
            _dt, unix, _raw = self.timestamp_service.timestamp_for_frame(frame)
            return float(unix) if unix else None
        return annotation_datetime_to_unix(value)

    def _annotation_export_window(self) -> tuple[float | None, float | None] | str:
        dialog = self._export_annotations_dialog
        if dialog is None:
            return "Export dialog is not open."
        if dialog.scope() != ANNOTATION_SCOPE_WINDOW:
            return None, None
        start_text = dialog.custom_start_text()
        end_text = dialog.custom_end_text()
        if not start_text or not end_text:
            return "Set both start and end as a frame index or datetime."
        start_u = self._annotation_export_unix(start_text)
        end_u = self._annotation_export_unix(end_text)
        if start_u is None or end_u is None:
            return "Could not resolve the custom time window."
        if end_u < start_u:
            return "End must be at or after start."
        return start_u, end_u

    def _filtered_annotations(self):
        dialog = self._export_annotations_dialog
        if dialog is None:
            return None, "Export dialog is not open."
        window = self._annotation_export_window()
        if isinstance(window, str):
            return None, window
        start_u, end_u = window
        return (
            self.annotation_export_service.filter_annotations(
                self.annotation_service.annotations,
                annotation_service=self.annotation_service,
                type_keys=dialog.selected_type_keys(),
                selected_animals=dialog.selected_animals(),
                all_animal_names=self.annotation_service.animal_names,
                window_start_unix=start_u,
                window_end_unix=end_u,
            ),
            None,
        )

    def _update_export_annotations_preview(self) -> None:
        dialog = self._export_annotations_dialog
        if dialog is None:
            return
        if self.annotation_service.animal_names and not dialog.selected_animals():
            dialog.set_count_preview("Select at least one animal")
            return
        if not dialog.selected_type_keys():
            dialog.set_count_preview("Select at least one event type")
            return
        filtered, error = self._filtered_annotations()
        if error:
            dialog.set_count_preview(error)
            return
        assert filtered is not None
        n = len(filtered)
        if dialog.scope() == ANNOTATION_SCOPE_ALL:
            dialog.set_count_preview(
                f"{n} event{'s' if n != 1 else ''} match the selected animals and types"
            )
            return
        dialog.set_count_preview(
            f"{n} event{'s' if n != 1 else ''} match the window, animals, and types"
        )

    def _run_export_annotations(self) -> None:
        dialog = self._export_annotations_dialog
        if dialog is None:
            return
        if self.annotation_service.animal_names and not dialog.selected_animals():
            QMessageBox.warning(self, "No animals selected", "Select at least one animal.")
            return
        if not dialog.selected_type_keys():
            QMessageBox.warning(self, "No event types selected", "Select at least one event type.")
            return
        dest_text = dialog.file_edit.text().strip()
        if not dest_text:
            QMessageBox.warning(self, "No output file", "Choose an output file.")
            return
        dest = dialog.output_path()
        live_table = self.annotation_service.table_path
        if live_table is not None and dest.resolve() == Path(live_table).expanduser().resolve():
            QMessageBox.warning(
                self,
                "Would overwrite project table",
                "Choose a different file so you do not overwrite the open annotation table.",
            )
            return

        filtered, error = self._filtered_annotations()
        if error:
            QMessageBox.warning(self, "Invalid export settings", error)
            return
        assert filtered is not None
        if filtered.empty:
            QMessageBox.information(
                self,
                "Nothing to export",
                "No annotations match the current time window, animals, and event types.",
            )
            return

        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            written = self.annotation_export_service.write(
                dest,
                filtered,
                self.annotation_service.animal_names,
                self.annotation_service.id_images_dir,
            )
        except Exception as exc:
            QMessageBox.warning(self, "Export annotations failed", str(exc))
            self.control_panel.append_log(f"ERROR: annotation export — {exc}")
            return

        n = len(filtered)
        msg = f"Exported {n} event{'s' if n != 1 else ''} to {written}"
        self.control_panel.append_log(msg)
        self.statusBar().showMessage("Annotations exported.", 4000)
        QMessageBox.information(self, "Export complete", msg)

    def _compare_annotations(self) -> None:
        """Load a second annotation table into the lower half of each ethogram lane."""
        if self.video_service.video_path is None:
            QMessageBox.warning(
                self,
                "Compare annotations",
                "Open a project video before comparing annotations.",
            )
            return
        start_dir = ""
        if self.annotation_service.table_path is not None:
            start_dir = str(self.annotation_service.table_path.parent)
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Compare annotations",
            start_dir,
            "Annotation tables (*.csv *.xlsx *.xls);;CSV files (*.csv);;Excel files (*.xlsx *.xls);;All Files (*)",
        )
        if not path:
            return
        try:
            frame, names, _id_images_dir = TableStore().load(path)
        except Exception as exc:
            QMessageBox.warning(self, "Compare annotations", str(exc))
            self.control_panel.append_log(f"ERROR: comparison load failed — {exc}")
            return

        stem = Path(path).stem or "Pred"
        dialog = CompareLabelsDialog(self, top_default="GT", bottom_default=stem)
        if dialog.exec() != QDialog.Accepted:
            return
        top_label, bottom_label = dialog.labels()
        self.navigator_panel.ethogram.set_comparison(
            frame,
            top_label=top_label,
            bottom_label=bottom_label,
        )
        self._clear_compare_action.setEnabled(True)

        project_names = {n.strip() for n in self.annotation_service.animal_names if str(n).strip()}
        compare_names = {n.strip() for n in names if str(n).strip()}
        if project_names and compare_names and project_names.isdisjoint(compare_names):
            self.control_panel.append_log(
                "WARNING: comparison animals ("
                + ", ".join(sorted(compare_names))
                + ") do not overlap project animals ("
                + ", ".join(sorted(project_names))
                + ")."
            )
        n = len(frame)
        self.control_panel.append_log(
            f"Comparing annotations: top={top_label}, bottom={bottom_label} "
            f"({path}, {n} event{'s' if n != 1 else ''})"
        )
        self.statusBar().showMessage("Comparison annotations loaded.", 4000)

    def _clear_annotation_comparison(self) -> None:
        self.navigator_panel.ethogram.clear_comparison()
        self._clear_compare_action.setEnabled(False)
        self.control_panel.append_log("Cleared annotation comparison.")

    def _edit_event_types(self) -> None:
        """Open a dialog to edit the list of event types shown in the control panel."""
        specs = self.control_panel.event_type_specs()
        default_csv_dir = str(repo_config_dir())
        if self.annotation_service.table_path is not None:
            default_csv_dir = str(self.annotation_service.table_path.parent)
        dialog = EventTypeEditor(specs, self, default_csv_dir=default_csv_dir)
        if dialog.exec() != QDialog.Accepted:
            return
        triples = dialog.value_triples()
        if not triples:
            return
        self.control_panel.set_event_type_specs(triples)
        # Full ``set_data`` (not only ``apply_type_color_map``) so the timeline cache and legend
        # always rebuild like on project load / save; matches ``type`` column to new overrides.
        self.navigator_panel.ethogram.set_data(
            self.annotation_service.annotations,
            self.video_service.current_frame_index,
            self.video_service.total_frames,
            self.timestamp_service.timestamps,
            animal_names=self.annotation_service.animal_names,
            fps=self.video_service.fps,
            type_colors=self.control_panel.event_type_color_map(),
            type_legend_labels=self.control_panel.event_type_legend_label_map(),
            environmental_types=self.control_panel.environmental_type_keys(),
        )
        self._sync_navigation_filters()

    def _edit_animals(self) -> None:
        """Open a dialog to edit the list of animals used in the project."""
        current_animals = list(self.annotation_service.animal_names)
        default_xlsx_dir = ""
        if self.annotation_service.table_path is not None:
            default_xlsx_dir = str(self.annotation_service.table_path.parent)
        elif self.video_service.video_path is not None:
            default_xlsx_dir = str(self.video_service.video_path.parent)
        dialog = AnimalListEditor(
            current_animals,
            self,
            default_xlsx_dir=default_xlsx_dir,
            id_images_dir=self.annotation_service.id_images_dir,
        )
        if dialog.exec() != QDialog.Accepted:
            return
        new_animals = dialog.values()
        if not new_animals:
            return
        new_id_images_dir = dialog.id_images_dir()
        self.annotation_service.animal_names = new_animals
        self.annotation_service.id_images_dir = new_id_images_dir
        self.control_panel.set_animal_names(new_animals)
        self.control_panel.set_id_images_dir(new_id_images_dir or None)
        if self.tracking_service.is_loaded:
            self._apply_tracking_overlay(
                self._tracking_poses_for_frame(self.video_service.current_frame_index)
            )
            self._sync_tracking_to_control_panel()
        self._sync_navigation_filters()
        if self.annotation_service.table_path is not None:
            self._persist_id_images_dir_for_table(
                self.annotation_service.table_path,
                new_id_images_dir,
            )
        # Persist updated animal list metadata when possible.
        try:
            self.annotation_service.save()
            self.statusBar().showMessage("Animal list updated.", 3000)
        except Exception as exc:
            # Non-fatal; project can continue even if save fails.
            self.control_panel.append_log(f"WARNING: failed to save updated animal list — {exc}")

    def _extract_frames_mode(self) -> None:
        if self.video_service.video_path is None:
            QMessageBox.warning(self, "No video", "Load project inputs first.")
            return
        workspace = self.video_service.video_path.parent
        video_id = self.video_service.video_path.stem
        try:
            out_dir = self.video_service.enable_frame_extraction_mode(workspace, video_id)
            self.statusBar().showMessage(f"Frame fallback enabled: {out_dir}", 6000)
            self.control_panel.append_log(f"Frame extraction mode: {out_dir}")
        except Exception as exc:
            QMessageBox.warning(self, "Extraction failed", str(exc))
            self.control_panel.append_log(f"ERROR: frame extraction — {exc}")

