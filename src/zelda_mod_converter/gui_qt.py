"""PyQt6 desktop GUI for Zelda Mod Converter with multi-file batch drag-in and drag-out support."""

from __future__ import annotations

import sys
import threading
from pathlib import Path

from PyQt6.QtCore import QFileInfo, QMimeData, QPoint, QThread, QTimer, QUrl, Qt, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QDrag, QIcon, QMouseEvent
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFileIconProvider,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .converter import (
    BatchConversionResult,
    BatchItemResult,
    ConversionTarget,
    convert_mods_batch,
)
from .emulators import (
    EMULATORS,
    EMULATOR_BY_ID,
    detect_emulators,
    find_emulator_base_dir,
    find_emulator_mod_dir,
    install_zip_to_emulator,
    pick_default_emulator,
)
from .merger import MergeResult, merge_switch_mods
from .models import Game, Platform
from .progress import ProgressEtaTracker, format_duration

PRESET_ITEMS: list[tuple[str, str]] = [
    ("BotW — Wii U (1.5.0)", "botw_wiiu_1.5.0"),
    ("BotW — Switch (1.5.0)", "botw_switch_1.5.0"),
    ("BotW — Switch (1.6.0)", "botw_switch_1.6.0"),
    ("BotW — Switch / Switch 2 (1.9.0)", "botw_switch_1.9.0"),
    ("TotK — Switch (1.0.0)", "totk_switch_1.0.0"),
    ("TotK — Switch (1.1.0)", "totk_switch_1.1.0"),
    ("TotK — Switch (1.1.1)", "totk_switch_1.1.1"),
    ("TotK — Switch (1.1.2)", "totk_switch_1.1.2"),
    ("TotK — Switch (1.2.0)", "totk_switch_1.2.0"),
    ("TotK — Switch (1.2.1)", "totk_switch_1.2.1"),
    ("TotK — Switch / Switch 2 (1.4.0)", "totk_switch_1.4.0"),
]


class BatchConvertWorker(QThread):
    progress = pyqtSignal(int, str)
    item_started = pyqtSignal(int, int, str)
    item_finished = pyqtSignal(int, int, object)
    batch_finished = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(
        self,
        source_paths: list[Path],
        source_spec: str,
        target_spec: str,
        out_dir: Path,
        cfg_path: Path | None,
    ) -> None:
        super().__init__()
        self.source_paths = list(source_paths)
        self.source_spec = source_spec
        self.target_spec = target_spec
        self.out_dir = out_dir
        self.cfg_path = cfg_path
        self._cancel_event = threading.Event()

    def request_cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        try:
            target = ConversionTarget.parse(self.target_spec)
            src_override = (
                None if self.source_spec == "auto" else ConversionTarget.parse(self.source_spec)
            )
            batch = convert_mods_batch(
                source_paths=self.source_paths,
                target=target,
                output_dir=self.out_dir,
                source_override=src_override,
                dumps_config_path=self.cfg_path,
                progress_cb=lambda pct, msg: self.progress.emit(pct, msg),
                item_start_cb=lambda idx, total, src: self.item_started.emit(idx, total, str(src)),
                item_done_cb=lambda idx, total, item: self.item_finished.emit(idx, total, item),
                stop_check=self._cancel_event.is_set,
            )
            self.batch_finished.emit(batch)
        except Exception as exc:
            self.failed.emit(str(exc))


# Backwards-compatible alias
ConvertWorker = BatchConvertWorker


class MergeWorker(QThread):
    progress = pyqtSignal(int, str)
    finished_merge = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(
        self,
        source_paths: list[Path],
        target_spec: str,
        out_dir: Path,
        merged_name: str,
        cfg_path: Path | None,
    ) -> None:
        super().__init__()
        self.source_paths = list(source_paths)
        self.target_spec = target_spec
        self.out_dir = out_dir
        self.merged_name = merged_name
        self.cfg_path = cfg_path

    def run(self) -> None:
        try:
            target = ConversionTarget.parse(self.target_spec)
            res = merge_switch_mods(
                source_paths=self.source_paths,
                output_dir=self.out_dir,
                target=target,
                merged_name=self.merged_name,
                dumps_config_path=self.cfg_path,
                progress_cb=lambda pct, msg: self.progress.emit(pct, msg),
            )
            self.finished_merge.emit(res)
        except Exception as exc:
            self.failed.emit(str(exc))


class MergeDialog(QDialog):
    """Dialog to pick 2+ Switch BotW mod folders or .zip archives in priority order."""

    def __init__(
        self,
        parent: QWidget | None = None,
        initial_paths: list[Path] | None = None,
        default_output_dir: Path | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Merge Switch BotW Mods")
        self.resize(560, 380)
        self.setAcceptDrops(True)
        self._paths: list[Path] = []
        self._default_output_dir = default_output_dir

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Drag & drop multiple mod folders or .zip archives here (bottom = highest priority):"))

        self.list_widget = QListWidget()
        self.list_widget.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        layout.addWidget(self.list_widget, 1)

        btn_row = QHBoxLayout()
        add_files_btn = QPushButton("Add Archive(s)…")
        add_files_btn.clicked.connect(self._add_archives)
        add_folder_btn = QPushButton("Add Folder…")
        add_folder_btn.clicked.connect(self._add_folder)
        remove_btn = QPushButton("Remove")
        remove_btn.clicked.connect(self._remove_selected)
        up_btn = QPushButton("Up")
        up_btn.clicked.connect(lambda: self._move(-1))
        down_btn = QPushButton("Down")
        down_btn.clicked.connect(lambda: self._move(1))
        for b in (add_files_btn, add_folder_btn, remove_btn, up_btn, down_btn):
            btn_row.addWidget(b)
        layout.addLayout(btn_row)

        name_row = QHBoxLayout()
        name_row.addWidget(QLabel("Merged pack name:"))
        self.name_edit = QLineEdit("merged_mods")
        name_row.addWidget(self.name_edit, 1)
        layout.addLayout(name_row)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.ok_btn = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.ok_btn.setText("Merge")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

        for p in initial_paths or []:
            self._append_path(p)
        self._sync_ok()

    def _append_path(self, p: Path) -> None:
        if p in self._paths:
            return
        self._paths.append(p)
        kind = "[Folder]" if p.is_dir() else "[Archive]"
        item = QListWidgetItem(f"{kind} {p.name}")
        item.setToolTip(str(p))
        self.list_widget.addItem(item)
        self._sync_ok()

    def _add_archives(self) -> None:
        out_cand = self._default_output_dir or Path("outputs")
        start_dir = str(out_cand.resolve()) if out_cand.is_dir() else str(Path.home())
        files, _ = QFileDialog.getOpenFileNames(
            self, "Select Switch BotW Mod Archive(s)", start_dir, "Mod Archives (*.zip *.7z);;All Files (*)"
        )
        for f in files:
            self._append_path(Path(f))

    def _add_folder(self) -> None:
        start_path = Path.home()
        emu = pick_default_emulator(Platform.SWITCH)
        if emu is not None:
            mod_dir = find_emulator_mod_dir(emu.id, Game.BOTW)
            if mod_dir is not None and mod_dir.is_dir():
                start_path = mod_dir
        folder = QFileDialog.getExistingDirectory(self, "Select Switch BotW Mod Folder", str(start_path))
        if folder:
            self._append_path(Path(folder))

    def _remove_selected(self) -> None:
        rows = sorted((self.list_widget.row(i) for i in self.list_widget.selectedItems()), reverse=True)
        for r in rows:
            self.list_widget.takeItem(r)
            del self._paths[r]
        self._sync_ok()

    def _move(self, delta: int) -> None:
        row = self.list_widget.currentRow()
        new_row = row + delta
        if row < 0 or not (0 <= new_row < len(self._paths)):
            return
        self._paths[row], self._paths[new_row] = self._paths[new_row], self._paths[row]
        item = self.list_widget.takeItem(row)
        self.list_widget.insertItem(new_row, item)
        self.list_widget.setCurrentRow(new_row)

    def _sync_ok(self) -> None:
        self.ok_btn.setEnabled(len(self._paths) >= 2)

    def dragEnterEvent(self, event) -> None:  # type: ignore[override]
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:  # type: ignore[override]
        if not event.mimeData().hasUrls():
            event.ignore()
            return
        added = False
        for url in event.mimeData().urls():
            p = Path(url.toLocalFile())
            if p.exists():
                self._append_path(p)
                added = True
        if added:
            event.acceptProposedAction()
        else:
            event.ignore()

    def selected_paths(self) -> list[Path]:
        return list(self._paths)

    def merged_name(self) -> str:
        raw = self.name_edit.text().strip()
        return raw or "merged_mods"


class DropZone(QFrame):
    file_dropped = pyqtSignal(Path)
    files_dropped = pyqtSignal(list)

    def __init__(self) -> None:
        super().__init__()
        self.setAcceptDrops(True)
        self.setObjectName("dropZone")
        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title = QLabel("Drop one or more mod files / folders here (.zip, .bnp, .7z, romfs/content)")
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sub = QLabel("Drop multiple mods at once to batch convert, or use the buttons below")
        self.sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.title)
        layout.addWidget(self.sub)

    def dragEnterEvent(self, event) -> None:  # type: ignore[override]
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            self.setProperty("dragging", True)
            self.style().polish(self)

    def dragLeaveEvent(self, event) -> None:  # type: ignore[override]
        self.setProperty("dragging", False)
        self.style().polish(self)

    def dropEvent(self, event) -> None:  # type: ignore[override]
        self.setProperty("dragging", False)
        self.style().polish(self)
        urls = event.mimeData().urls()
        paths = [Path(u.toLocalFile()) for u in urls if u.toLocalFile()]
        if paths:
            self.files_dropped.emit(paths)
            if len(paths) == 1:
                self.file_dropped.emit(paths[0])


class DraggableOutputCard(QFrame):
    """Output file card supporting native OS drag-out of one or multiple converted .zip files."""

    install_requested = pyqtSignal()

    def __init__(self) -> None:
        super().__init__()
        self.output_paths: list[Path] = []
        self._drag_start: QPoint | None = None
        self._icon_provider = QFileIconProvider()
        self.setObjectName("outputCard")

        row = QHBoxLayout(self)
        self.icon_label = QLabel()
        self.icon_label.setFixedSize(40, 40)
        self.info_label = QLabel("Converted output(s) will appear here — grab & drag anywhere")
        self.info_label.setWordWrap(True)
        self.reveal_btn = QPushButton("Open Folder")
        self.reveal_btn.setEnabled(False)
        self.reveal_btn.clicked.connect(self._open_folder)

        self.install_btn = QPushButton("Install to Emulator")
        self.install_btn.setEnabled(False)
        self.install_btn.clicked.connect(self.install_requested.emit)
        self._game: Game = Game.BOTW
        self._platform: Platform = Platform.SWITCH
        self._base_install_label = "Install to Emulator"

        row.addWidget(self.icon_label)
        row.addWidget(self.info_label, 1)
        row.addWidget(self.install_btn)
        row.addWidget(self.reveal_btn)

    @property
    def output_path(self) -> Path | None:
        return self.output_paths[0] if self.output_paths else None

    def set_install_button_label(self, label: str) -> None:
        self._base_install_label = label
        self._refresh_install_button_text()

    def _refresh_install_button_text(self) -> None:
        n = len(self.output_paths)
        if n > 1:
            base = self._base_install_label
            if base.startswith("Install "):
                self.install_btn.setText(f"Install All ({n}) {base[len('Install '):]}")
            else:
                self.install_btn.setText(f"{base} ({n})")
        else:
            self.install_btn.setText(self._base_install_label)

    def clear_outputs(self) -> None:
        self.output_paths = []
        self.icon_label.clear()
        self.info_label.setText("Converted output(s) will appear here — grab & drag anywhere")
        self.reveal_btn.setEnabled(False)
        self.install_btn.setEnabled(False)
        self.unsetCursor()
        self._refresh_install_button_text()

    def set_output(self, path: Path, game: Game = Game.BOTW, platform: Platform = Platform.SWITCH) -> None:
        self.set_outputs([path], game=game, platform=platform)

    def set_outputs(
        self, paths: list[Path], game: Game = Game.BOTW, platform: Platform = Platform.SWITCH
    ) -> None:
        valid = [p for p in paths if p.exists()]
        if not valid:
            self.clear_outputs()
            return
        self.output_paths = valid
        self._game = game
        self._platform = platform

        icon = self._icon_provider.icon(QFileInfo(str(valid[0])))
        self.icon_label.setPixmap(icon.pixmap(36, 36))
        if len(valid) == 1:
            size_kb = valid[0].stat().st_size / 1024.0
            self.info_label.setText(
                f"{valid[0].name}\n({size_kb:,.1f} KB — Drag me out or click Install!)"
            )
        else:
            total_mb = sum(p.stat().st_size for p in valid) / (1024.0 * 1024.0)
            self.info_label.setText(
                f"{len(valid)} converted mods ready ({total_mb:,.1f} MB total)\n"
                "Grab & drag this card to copy all files at once, or click Install All!"
            )
        self.reveal_btn.setEnabled(True)
        self.install_btn.setEnabled(True)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self._refresh_install_button_text()

    def _open_folder(self) -> None:
        if not self.output_paths:
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.output_paths[0].parent)))

    def mousePressEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        if event.button() == Qt.MouseButton.LeftButton and self.output_paths:
            self._drag_start = event.pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        if (
            self.output_paths
            and self._drag_start is not None
            and (event.pos() - self._drag_start).manhattanLength()
            >= QApplication.startDragDistance()
        ):
            drag = QDrag(self)
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(p)) for p in self.output_paths])
            drag.setMimeData(mime)
            pix = self.icon_label.pixmap()
            if not pix.isNull():
                drag.setPixmap(pix)
            drag.exec(Qt.DropAction.CopyAction | Qt.DropAction.MoveAction)
            self._drag_start = None


class ConverterWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Zelda Mod Converter")
        self.resize(740, 680)
        self.queued_inputs: list[Path] = []
        self._queue_finished = False
        self._converting = False
        self._log_lines: list[str] = []
        self._batch_outputs: list[Path] = []
        self.worker: BatchConvertWorker | None = None
        self.project_root = Path(__file__).resolve().parents[2]
        icon_file = self.project_root / "gui" / "icon.png"
        if icon_file.exists():
            self.setWindowIcon(QIcon(str(icon_file)))
        self.output_dir = self.project_root / "outputs"
        self.dumps_cfg = self.project_root / "dumps.toml"

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setSpacing(10)
        root.setContentsMargins(16, 16, 16, 16)

        # Top version selectors
        ver_row = QHBoxLayout()
        self.src_combo = QComboBox()
        self.src_combo.addItem("Auto-detect Source", "auto")
        for label, key in PRESET_ITEMS:
            self.src_combo.addItem(label, key)

        arrow = QLabel("→")
        arrow.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.dst_combo = QComboBox()
        for label, key in PRESET_ITEMS:
            self.dst_combo.addItem(label, key)
        self.dst_combo.setCurrentIndex(1)  # BotW Switch 1.5.0
        self.dst_combo.currentIndexChanged.connect(self._on_target_changed)

        ver_row.addWidget(QLabel("From:"))
        ver_row.addWidget(self.src_combo, 1)
        ver_row.addWidget(arrow)
        ver_row.addWidget(QLabel("To:"))
        ver_row.addWidget(self.dst_combo, 1)
        root.addLayout(ver_row)

        # Drop zone
        self.drop_zone = DropZone()
        self.drop_zone.setMinimumHeight(96)
        self.drop_zone.files_dropped.connect(self._on_files_dropped)
        root.addWidget(self.drop_zone)

        # File selection & conversion buttons
        btn_row = QHBoxLayout()
        self.browse_btn = QPushButton("Choose Mod Files…")
        self.browse_btn.clicked.connect(self._browse_files)
        self.browse_dir_btn = QPushButton("Add Mod Folder…")
        self.browse_dir_btn.clicked.connect(self._browse_folder)
        self.remove_btn = QPushButton("Remove")
        self.remove_btn.setEnabled(False)
        self.remove_btn.clicked.connect(self._remove_selected_queue_items)
        self.clear_btn = QPushButton("Clear")
        self.clear_btn.setEnabled(False)
        self.clear_btn.clicked.connect(self._clear_queue)
        self.ukmm_btn = QPushButton("Open UKMM")
        self.ukmm_btn.clicked.connect(self._open_ukmm)
        self.merge_btn = QPushButton("Merge Mods…")
        self.merge_btn.setToolTip("Merge 2+ Switch BotW mods (from outputs, queue, or file picker) into one unified .zip")
        self.merge_btn.clicked.connect(self._on_merge_clicked)
        self.convert_btn = QPushButton("Convert")
        self.convert_btn.setEnabled(False)
        self.convert_btn.clicked.connect(self._on_convert_or_cancel_clicked)
        btn_row.addWidget(self.browse_btn)
        btn_row.addWidget(self.browse_dir_btn)
        btn_row.addWidget(self.remove_btn)
        btn_row.addWidget(self.clear_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(self.ukmm_btn)
        btn_row.addWidget(self.merge_btn)
        btn_row.addWidget(self.convert_btn)
        root.addLayout(btn_row)

        # Batch queue list (auto-shown when 1+ mods are queued)
        self.queue_header = QLabel("Batch Queue (0 mods):")
        self.queue_header.setObjectName("statusLabel")
        self.queue_list = QListWidget()
        self.queue_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.queue_list.setMaximumHeight(130)
        self.queue_list.itemSelectionChanged.connect(self._update_queue_buttons)
        self.queue_header.hide()
        self.queue_list.hide()
        root.addWidget(self.queue_header)
        root.addWidget(self.queue_list)

        # Multi-emulator auto-install bar (lists all popular emulators)
        emu_row = QHBoxLayout()
        self.auto_install_chk = QCheckBox("Auto-install to:")
        self.emu_combo = QComboBox()
        self._custom_emu_dirs: dict[str, Path] = {}
        self._populate_emulator_combo()
        self.emu_combo.currentIndexChanged.connect(self._update_install_button_label)
        self.emu_browse_btn = QPushButton("Set Folder…")
        self.emu_browse_btn.setToolTip("Optional: pick a custom/portable folder for the selected emulator")
        self.emu_browse_btn.clicked.connect(self._choose_emulator_folder)
        emu_row.addWidget(self.auto_install_chk)
        emu_row.addWidget(self.emu_combo, 1)
        emu_row.addWidget(self.emu_browse_btn)
        root.addLayout(emu_row)

        # Progress bar & live status + ETA timer
        self._eta = ProgressEtaTracker()
        self._current_stage_msg = "Ready"
        self._eta_timer = QTimer(self)
        self._eta_timer.setInterval(1000)
        self._eta_timer.timeout.connect(self._refresh_eta_display)

        self.status_label = QLabel("Ready")
        self.status_label.setObjectName("statusLabel")
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setFixedHeight(24)
        self.progress_bar.hide()
        root.addWidget(self.status_label)
        root.addWidget(self.progress_bar)

        # Output draggable card
        root.addWidget(QLabel("Output (grab & drag anywhere):"))
        self.output_card = DraggableOutputCard()
        self.output_card.setMinimumHeight(74)
        self.output_card.install_requested.connect(self._install_current_outputs)
        root.addWidget(self.output_card)

        self._sync_emulator_for_target()

        # Log area
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setPlaceholderText("Conversion summary and warnings will appear here...")
        root.addWidget(self.log, 1)

        self.setStyleSheet(
            """
            QWidget { background: #181a20; color: #e8eaed; font-size: 13px; }
            QComboBox, QPushButton {
                background: #252832; border: 1px solid #3a3f4d; border-radius: 6px; padding: 6px 10px;
            }
            QPushButton:hover { background: #303543; }
            QPushButton:disabled { color: #6e7681; }
            QFrame#dropZone {
                border: 2px dashed #4a90e2; border-radius: 10px; background: #1e222b;
            }
            QFrame#dropZone[dragging="true"] {
                border-color: #63d297; background: #222b29;
            }
            QFrame#outputCard {
                border: 1px solid #3a3f4d; border-radius: 10px; background: #21252f; padding: 8px;
            }
            QFrame#dropZone QLabel, QFrame#outputCard QLabel {
                background: transparent;
            }
            QListWidget {
                background: #14171d; border: 1px solid #2c303a; border-radius: 6px; padding: 4px;
            }
            QListWidget::item { padding: 3px 6px; border-radius: 4px; }
            QListWidget::item:selected { background: #2b3446; }
            QTextEdit {
                background: #121419; border: 1px solid #2c303a; border-radius: 6px; padding: 6px;
            }
            QLabel#statusLabel { color: #9aa4b2; font-size: 12px; }
            QProgressBar {
                background: #1e222b; border: 1px solid #3a3f4d; border-radius: 6px;
                text-align: center; color: #ffffff; font-weight: 600;
            }
            QProgressBar::chunk {
                border-radius: 5px;
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #38bdf8, stop:1 #f59e0b);
            }
            """
        )

    @property
    def current_input(self) -> Path | None:
        return self.queued_inputs[0] if self.queued_inputs else None

    def _is_running(self) -> bool:
        return self._converting or (self.worker is not None and self.worker.isRunning())

    def _populate_emulator_combo(self) -> None:
        self.emu_combo.clear()
        self.emu_combo.addItem("Auto-detect Installed Emulator", "auto")
        for spec, detected_path in detect_emulators():
            tag = " (Detected)" if detected_path is not None else ""
            self.emu_combo.addItem(f"{spec.name} [{spec.badge}]{tag}", spec.id)

    def _on_target_changed(self) -> None:
        self._sync_emulator_for_target()

    def _sync_emulator_for_target(self) -> None:
        target = ConversionTarget.parse(self.dst_combo.currentData())
        cur_emu = self.emu_combo.currentData()
        if cur_emu != "auto" and cur_emu in EMULATOR_BY_ID:
            if EMULATOR_BY_ID[cur_emu].platform != target.platform:
                cur_emu = "auto"

        if cur_emu == "auto":
            default_spec = pick_default_emulator(target.platform)
            if default_spec is not None:
                idx = self.emu_combo.findData(default_spec.id)
                if idx >= 0:
                    self.emu_combo.setCurrentIndex(idx)
                self.auto_install_chk.setChecked(True)
            else:
                first_compat = next((e.id for e in EMULATORS if e.platform == target.platform), "auto")
                idx = self.emu_combo.findData(first_compat)
                if idx >= 0:
                    self.emu_combo.setCurrentIndex(idx)
                self.auto_install_chk.setChecked(False)
        self._update_install_button_label()

    def _update_install_button_label(self) -> None:
        emu_id = self.emu_combo.currentData()
        if emu_id == "auto":
            self.output_card.set_install_button_label("Install (Auto)")
        elif emu_id in EMULATOR_BY_ID:
            self.output_card.set_install_button_label(f"Install to {EMULATOR_BY_ID[emu_id].name}")
        else:
            self.output_card.set_install_button_label("Install to Emulator")

    def _choose_emulator_folder(self) -> None:
        emu_id = self.emu_combo.currentData()
        if emu_id == "auto":
            target = ConversionTarget.parse(self.dst_combo.currentData())
            default_spec = pick_default_emulator(target.platform)
            emu_id = default_spec.id if default_spec else "eden"
        label = EMULATOR_BY_ID[emu_id].name if emu_id in EMULATOR_BY_ID else emu_id
        chosen = QFileDialog.getExistingDirectory(
            self, f"Select {label} Data / SD Folder", str(Path.home())
        )
        if chosen:
            self._custom_emu_dirs[emu_id] = Path(chosen)
            self.auto_install_chk.setChecked(True)
            self.status_label.setText(f"{label} folder set to: {chosen}")

    def _install_zip_with_selected_emulator(
        self, zip_path: Path, game: Game, platform: Platform, prompt_if_missing: bool = False
    ) -> tuple[str, Path]:
        emu_id = self.emu_combo.currentData() or "auto"
        custom_dir = self._custom_emu_dirs.get(emu_id)
        if (
            prompt_if_missing
            and emu_id != "auto"
            and custom_dir is None
            and find_emulator_base_dir(emu_id) is None
        ):
            label = EMULATOR_BY_ID[emu_id].name if emu_id in EMULATOR_BY_ID else emu_id
            chosen = QFileDialog.getExistingDirectory(
                self, f"Locate {label} Data / SD Folder", str(Path.home())
            )
            if chosen:
                custom_dir = Path(chosen)
                self._custom_emu_dirs[emu_id] = custom_dir
        spec, dest = install_zip_to_emulator(
            zip_path,
            game=game,
            platform=platform,
            emulator_id=emu_id,
            custom_base_dir=custom_dir,
        )
        return spec.name, dest

    def _install_current_outputs(self) -> None:
        if not self.output_card.output_paths:
            return
        installed: list[str] = []
        errors: list[str] = []
        emu_name = "Emulator"
        for idx, out_p in enumerate(self.output_card.output_paths):
            try:
                emu_name, dest = self._install_zip_with_selected_emulator(
                    out_p,
                    self.output_card._game,
                    self.output_card._platform,
                    prompt_if_missing=(idx == 0),
                )
                installed.append(f"{out_p.name} -> {dest}")
            except Exception as exc:
                errors.append(f"{out_p.name}: {exc}")

        if len(self.output_card.output_paths) == 1:
            if installed:
                self.output_card.info_label.setText(f"Installed to {emu_name}:\n{installed[0].split(' -> ', 1)[1]}")
                self.status_label.setText(f"Installed to {emu_name}!")
            else:
                self.output_card.info_label.setText(f"Install failed: {errors[0]}")
        else:
            msg = f"Installed {len(installed)}/{len(self.output_card.output_paths)} mod(s) to {emu_name}"
            if errors:
                msg += f" ({len(errors)} failed)"
            self.output_card.info_label.setText(msg)
            self.status_label.setText(msg)
            self._append_log("")
            self._append_log(msg + ":")
            for line in installed:
                self._append_log(f"  ✓ {line}")
            for err in errors:
                self._append_log(f"  ! {err}")

    def _on_merge_clicked(self) -> None:
        if self._is_running():
            return
        initial = (
            list(self.output_card.output_paths)
            if len(self.output_card.output_paths) >= 2
            else list(self.queued_inputs)
        )
        dlg = MergeDialog(self, initial_paths=initial, default_output_dir=self.output_dir)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        sources = dlg.selected_paths()
        if len(sources) < 2:
            self.status_label.setText("Select at least 2 Switch BotW mods to merge.")
            return
        merged_name = dlg.merged_name()

        target_spec = self.dst_combo.currentData() or "botw_switch_1.5.0"
        out_dir = self.output_dir
        cfg_path = self.dumps_cfg if self.dumps_cfg.is_file() else None

        self._converting = True
        _set_active_mod_paths(sources)
        self.merge_btn.setEnabled(False)
        self.convert_btn.setEnabled(False)
        self._eta.reset()
        self._current_stage_msg = f"Merging {len(sources)} mods…"
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.show()
        self._eta_timer.start()
        self._refresh_eta_display()
        self._append_log(f"\n=== Merging {len(sources)} Switch BotW mods ===")
        for s in sources:
            self._append_log(f"  + {s.name}")

        self._merge_worker = MergeWorker(
            source_paths=sources,
            target_spec=target_spec,
            out_dir=out_dir,
            merged_name=merged_name,
            cfg_path=cfg_path,
        )
        self._merge_worker.progress.connect(self._on_merge_progress)
        self._merge_worker.finished_merge.connect(self._on_merge_finished)
        self._merge_worker.failed.connect(self._on_merge_failed)
        self._merge_worker.start()

    def _on_merge_progress(self, pct: int, msg: str) -> None:
        self._current_stage_msg = msg
        self._eta.update(pct)
        self.progress_bar.setValue(max(0, min(100, pct)))
        self._refresh_eta_display()

    def _on_merge_finished(self, res: MergeResult) -> None:
        self._converting = False
        self._eta_timer.stop()
        total_str = format_duration(self._eta.elapsed())
        self.merge_btn.setEnabled(True)
        self.convert_btn.setEnabled(bool(self.queued_inputs))
        self.progress_bar.setValue(100)
        self.progress_bar.setFormat(f"100%  •  Merged in {total_str}")
        self.status_label.setText(f"Merged {len(res.merged_mods)} mods in {total_str} -> {res.output_zip_path.name}")
        self._append_log(
            f"Merged {len(res.merged_mods)} mods in {total_str} -> {res.output_zip_path}\n"
            f"Files: {res.total_files} | SARCs merged: {res.merged_sarcs} | "
            f"RSTB entries: {res.merged_rstb_entries} | DLC: {'yes' if res.has_dlc else 'no'} | "
            f"Validation: {'PASSED' if res.validation_passed else 'FAILED'}"
        )
        for issue in res.validation_issues[:10]:
            self._append_log(f"  ! {issue}")
        self.output_card.set_output(res.output_zip_path, game=Game.BOTW, platform=Platform.SWITCH)
        self._update_install_button_label()
        if self.auto_install_chk.isChecked():
            self._install_current_outputs()

    def _on_merge_failed(self, err: str) -> None:
        self._converting = False
        self._eta_timer.stop()
        self.merge_btn.setEnabled(True)
        self.convert_btn.setEnabled(bool(self.queued_inputs))
        self.progress_bar.hide()
        self.status_label.setText(f"Merge failed: {err}")
        self._append_log(f"ERROR (merge): {err}")

    def _open_ukmm(self) -> None:
        import os
        import shutil
        import subprocess

        ukmm_bin = shutil.which("ukmm") or str(Path.home() / ".local" / "bin" / "ukmm")
        if Path(ukmm_bin).exists():
            env = os.environ.copy()
            env.pop("LD_PRELOAD", None)
            subprocess.Popen([ukmm_bin], env=env)
        else:
            self.log.setPlainText("ukmm not found at ~/.local/bin/ukmm")

    def _browse_files(self) -> None:
        if self._is_running():
            return
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "Select One or More Mod Archives",
            str(Path.home()),
            "Mod Archives (*.zip *.bnp *.tkcl *.7z *.rar *.tar.gz *.tgz);;All Files (*)",
        )
        if paths:
            self.add_inputs([Path(p) for p in paths], auto_start=False)

    def _browse_folder(self) -> None:
        if self._is_running():
            return
        path = QFileDialog.getExistingDirectory(self, "Select Mod Folder", str(Path.home()))
        if path:
            self.add_inputs([Path(path)], auto_start=False)

    def _on_files_dropped(self, paths: list[Path]) -> None:
        if self._is_running():
            self.status_label.setText("Wait for the current conversion batch to finish before dropping more files.")
            return
        # If the queue was empty or already finished an earlier batch, replace it and start right away
        replace = (not self.queued_inputs) or self._queue_finished
        self.add_inputs(paths, replace=replace, auto_start=replace)

    def add_inputs(
        self, paths: list[Path], *, replace: bool = False, auto_start: bool = False
    ) -> None:
        """Add one or more mod files/folders into the conversion queue."""
        if replace or self._queue_finished:
            self.queued_inputs = []
            self.queue_list.clear()
            self._queue_finished = False

        existing = {p.resolve() for p in self.queued_inputs}
        for p in paths:
            rp = p.resolve()
            if rp not in existing:
                existing.add(rp)
                self.queued_inputs.append(p)
                item = QListWidgetItem(f"⏳  {p.name}   —   Queued")
                item.setToolTip(str(p))
                self.queue_list.addItem(item)

        self._sync_queue_ui()
        if auto_start and self.queued_inputs:
            self._run_conversion()

    def _remove_selected_queue_items(self) -> None:
        if self._is_running():
            return
        rows = sorted((idx.row() for idx in self.queue_list.selectedIndexes()), reverse=True)
        for row in rows:
            if 0 <= row < len(self.queued_inputs):
                self.queued_inputs.pop(row)
                self.queue_list.takeItem(row)
        self._sync_queue_ui()

    def _clear_queue(self) -> None:
        if self._is_running():
            return
        self.queued_inputs = []
        self._queue_finished = False
        self.queue_list.clear()
        self._sync_queue_ui()

    def _update_queue_buttons(self) -> None:
        running = self._converting
        has_items = bool(self.queued_inputs)
        self.browse_btn.setEnabled(not running)
        self.browse_dir_btn.setEnabled(not running)
        self.remove_btn.setEnabled((not running) and bool(self.queue_list.selectedItems()))
        self.clear_btn.setEnabled((not running) and has_items)
        if running:
            self.convert_btn.setEnabled(True)
            self.convert_btn.setText("Cancel Batch" if len(self.queued_inputs) > 1 else "Converting…")
            if len(self.queued_inputs) <= 1:
                self.convert_btn.setEnabled(False)
        else:
            self.convert_btn.setEnabled(has_items)
            n = len(self.queued_inputs)
            self.convert_btn.setText(f"Convert All ({n})" if n > 1 else "Convert")

    def _sync_queue_ui(self) -> None:
        n = len(self.queued_inputs)
        if n == 0:
            self.drop_zone.title.setText(
                "Drop one or more mod files / folders here (.zip, .bnp, .7z, romfs/content)"
            )
            self.drop_zone.sub.setText(
                "Drop multiple mods at once to batch convert, or use the buttons below"
            )
            self.queue_header.hide()
            self.queue_list.hide()
        elif n == 1:
            self.drop_zone.title.setText(f"Loaded: {self.queued_inputs[0].name}")
            self.drop_zone.sub.setText(
                f"{self.queued_inputs[0]}  (drop or add more files to batch convert)"
            )
            self.queue_header.setText("Batch Queue (1 mod):")
            self.queue_header.show()
            self.queue_list.show()
        else:
            self.drop_zone.title.setText(f"Batch Queue Ready: {n} mods")
            self.drop_zone.sub.setText("Drop more files/folders to append, or click Convert All")
            self.queue_header.setText(f"Batch Queue ({n} mods):")
            self.queue_header.show()
            self.queue_list.show()
        self._update_queue_buttons()

    def _set_queue_row_status(self, idx: int, badge: str, detail: str) -> None:
        item = self.queue_list.item(idx)
        if item is not None and 0 <= idx < len(self.queued_inputs):
            item.setText(f"{badge}  {self.queued_inputs[idx].name}   —   {detail}")

    def _append_log(self, line: str) -> None:
        self._log_lines.append(line)
        self.log.setPlainText("\n".join(self._log_lines))
        sb = self.log.verticalScrollBar()
        if sb is not None:
            sb.setValue(sb.maximum())

    def _on_convert_or_cancel_clicked(self) -> None:
        if self._is_running():
            if self.worker is not None:
                self.worker.request_cancel()
                self.convert_btn.setEnabled(False)
                self.convert_btn.setText("Cancelling…")
                self.status_label.setText("Cancelling after current mod finishes…")
            return
        self._run_conversion()

    def _run_conversion(self) -> None:
        if not self.queued_inputs or self._is_running():
            return
        self._queue_finished = False
        self._converting = True
        _set_active_mod_paths(list(self.queued_inputs))
        self._batch_outputs = []
        self._log_lines = []
        self.output_card.clear_outputs()
        for idx in range(len(self.queued_inputs)):
            self._set_queue_row_status(idx, "⏳", "Queued")

        self._eta.reset()
        n = len(self.queued_inputs)
        self._current_stage_msg = (
            f"Starting batch conversion ({n} mods)…"
            if n > 1
            else f"Starting conversion for {self.queued_inputs[0].name}…"
        )
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setFormat("Working…")
        self.progress_bar.show()
        self.status_label.setText(self._current_stage_msg)
        self._eta_timer.start()
        self._append_log(self._current_stage_msg)

        src_spec = self.src_combo.currentData()
        dst_spec = self.dst_combo.currentData()
        cfg = self.dumps_cfg if self.dumps_cfg.exists() else None
        self.worker = BatchConvertWorker(
            list(self.queued_inputs), src_spec, dst_spec, self.output_dir, cfg
        )
        self.worker.progress.connect(self._on_progress)
        self.worker.item_started.connect(self._on_item_started)
        self.worker.item_finished.connect(self._on_item_finished)
        self.worker.batch_finished.connect(self._on_batch_finished)
        self.worker.failed.connect(self._on_error)
        self.worker.finished.connect(self._on_worker_thread_done)
        self.worker.start()
        self._update_queue_buttons()

    def _on_worker_thread_done(self) -> None:
        self._converting = False
        self._update_queue_buttons()

    def _refresh_eta_display(self) -> None:
        elapsed_str = format_duration(self._eta.elapsed())
        eta_sec = self._eta.current_eta()
        if self._eta.last_pct < 0:
            self.progress_bar.setFormat(f"Working…  •  Elapsed {elapsed_str}")
            self.status_label.setText(f"{self._current_stage_msg}  (Elapsed: {elapsed_str})")
        elif eta_sec is not None:
            eta_str = format_duration(eta_sec)
            self.progress_bar.setFormat(f"%p%  •  ~{eta_str} left")
            self.status_label.setText(
                f"{self._current_stage_msg}  (Elapsed: {elapsed_str} • Est. remaining: ~{eta_str})"
            )
        else:
            self.progress_bar.setFormat("%p%  •  Estimating time…")
            self.status_label.setText(f"{self._current_stage_msg}  (Elapsed: {elapsed_str})")

    def _on_progress(self, percent: int, message: str) -> None:
        self._current_stage_msg = message
        self._eta.update(percent)
        if percent < 0:
            self.progress_bar.setRange(0, 0)
        else:
            if self.progress_bar.maximum() == 0:
                self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(max(0, min(100, percent)))
        self._refresh_eta_display()

    def _on_item_started(self, idx: int, total: int, src_str: str) -> None:
        self._set_queue_row_status(idx, "⚙️", "Converting…")
        self.queue_list.setCurrentRow(idx)
        if total > 1:
            self._append_log(f"\n── [{idx + 1}/{total}] {Path(src_str).name} ──")

    def _on_item_finished(self, idx: int, total: int, item: BatchItemResult) -> None:
        if item.ok and item.result is not None:
            res = item.result
            out_path = Path(res.output_zip_path)
            self._batch_outputs.append(out_path)
            game_enum = Game(res.target_game)
            plat_enum = Platform(res.target_platform)
            self.output_card.set_outputs(list(self._batch_outputs), game_enum, plat_enum)

            val_tag = "PASSED" if res.validation_passed else f"ISSUES ({len(res.validation_issues)})"
            self._append_log(
                f"Converted {res.source_game}/{res.source_platform} ({res.source_version}) "
                f"-> {res.target_game}/{res.target_platform} ({res.target_version})"
            )
            self._append_log(f"Output: {out_path}")
            self._append_log(
                f"Converted: {res.converted_files} | Copied: {res.copied_files} | "
                f"3-way merged: {res.merged_3way_files} | Skipped code: {res.skipped_code_files} | "
                f"Validation: {val_tag}"
            )

            status_note = f"Done ({val_tag})"
            if self.auto_install_chk.isChecked():
                try:
                    emu_name, emu_dest = self._install_zip_with_selected_emulator(
                        out_path, game_enum, plat_enum, prompt_if_missing=False
                    )
                    self._append_log(f"Installed to {emu_name}: {emu_dest}")
                    status_note = f"Done & Installed ({emu_name})"
                except Exception as exc:
                    self._append_log(f"Emulator install failed: {exc}")
                    status_note = "Done (install failed)"

            self._set_queue_row_status(idx, "✅", status_note)
            if res.warnings:
                self._append_log("Notes / Warnings:")
                for w in res.warnings:
                    self._append_log(f"  • {w}")
            if res.validation_issues:
                self._append_log("Validation Issues:")
                for issue in res.validation_issues[:15]:
                    self._append_log(f"  ! {issue}")
        else:
            err = item.error or "Unknown error"
            self._set_queue_row_status(idx, "❌", f"Failed: {err[:60]}")
            self._append_log(f"Error converting {Path(item.source_path).name}: {err}")

    def _on_batch_finished(self, batch: BatchConversionResult) -> None:
        self._converting = False
        self._eta_timer.stop()
        self._queue_finished = True
        total_str = format_duration(self._eta.elapsed())

        # Mark any unstarted rows as Skipped if user cancelled mid-batch
        if batch.cancelled:
            for idx in range(len(batch.items), len(self.queued_inputs)):
                self._set_queue_row_status(idx, "⏭", "Cancelled")

        self.progress_bar.setRange(0, 100)
        if batch.total == 1 and batch.failed == 1:
            self.progress_bar.setValue(0)
            self.progress_bar.hide()
            self.status_label.setText("Conversion failed")
        elif batch.cancelled:
            pct = int(round((len(batch.items) * 100.0) / max(1, batch.total)))
            self.progress_bar.setValue(pct)
            self.progress_bar.setFormat(f"{pct}%  •  Cancelled ({batch.succeeded}/{batch.total} done)")
            self.status_label.setText(
                f"Cancelled after {total_str} ({batch.succeeded}/{batch.total} converted)"
            )
        else:
            self.progress_bar.setValue(100)
            if batch.total > 1:
                summary = f"{batch.succeeded}/{batch.total} converted"
                if batch.failed:
                    summary += f", {batch.failed} failed"
                self.progress_bar.setFormat(f"100%  •  {summary} in {total_str}")
                self.status_label.setText(f"Batch finished in {total_str}: {summary}")
                self._append_log(f"\n=== Batch complete in {total_str}: {summary} ===")
            else:
                self.progress_bar.setFormat(f"100%  •  Done in {total_str}")
                self.status_label.setText(f"Done in {total_str}!")

        self._update_queue_buttons()

    def _on_error(self, message: str) -> None:
        self._converting = False
        self._eta_timer.stop()
        self._queue_finished = True
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.hide()
        self.status_label.setText("Conversion failed")
        self._append_log(f"Error: {message}")
        self._update_queue_buttons()


CRASH_LOG_PATH = Path.home() / ".local" / "share" / "zelda-mod-converter" / "crash.log"
_ACTIVE_MOD_PATHS: list[Path] = []


def _set_active_mod_paths(paths: list[Path]) -> None:
    _ACTIVE_MOD_PATHS.clear()
    _ACTIVE_MOD_PATHS.extend(paths)


def _open_gmail_crash_report(exc_summary: str, tb_text: str, mod_paths: list[Path]) -> None:
    import os
    import urllib.parse

    to_addr = os.environ.get("ZMC_REPORT_EMAIL", "").strip()
    mod_lines = "\n".join(f"  - {p.name} ({p})" for p in mod_paths) if mod_paths else "  (none)"
    subject = f"[ZMC Crash Report] {exc_summary}"
    body = (
        f"Zelda Mod Converter Crash Report\n\n"
        f"Error: {exc_summary}\n\n"
        f"Mod(s) being processed:\n{mod_lines}\n\n"
        f"Crash log file: {CRASH_LOG_PATH}\n"
        f"(Attach crash.log and the mod file(s) listed above if possible.)\n\n"
        f"Traceback:\n{tb_text[-1800:]}"
    )
    params = {"view": "cm", "fs": "1", "su": subject, "body": body}
    if to_addr:
        params["to"] = to_addr
    url = "https://mail.google.com/mail/?" + urllib.parse.urlencode(params)
    QDesktopServices.openUrl(QUrl(url))
    # Also open the crash log directory so the user can drag crash.log into Gmail
    if CRASH_LOG_PATH.parent.is_dir():
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(CRASH_LOG_PATH.parent)))


def _write_crash_log(exc_type: type[BaseException], exc_value: BaseException, exc_tb) -> str:
    import datetime
    import traceback

    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    mods_info = (
        "\n".join(f"  - {p}" for p in _ACTIVE_MOD_PATHS) if _ACTIVE_MOD_PATHS else "  (none)"
    )
    entry = f"\n=== CRASH {ts} ===\nActive mod(s):\n{mods_info}\n{tb_text}"
    try:
        CRASH_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with CRASH_LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(entry)
    except Exception:
        pass
    print(entry, file=sys.stderr, flush=True)
    return tb_text


def _install_crash_logger() -> None:
    def _sys_hook(exc_type: type[BaseException], exc_value: BaseException, exc_tb) -> None:
        tb_text = _write_crash_log(exc_type, exc_value, exc_tb)
        app = QApplication.instance()
        if app is not None:
            try:
                exc_summary = f"{exc_type.__name__}: {exc_value}"
                box = QMessageBox()
                box.setIcon(QMessageBox.Icon.Critical)
                box.setWindowTitle("Zelda Mod Converter — Error")
                box.setText(f"An unexpected error occurred:\n\n{exc_summary}")
                box.setInformativeText(f"Full traceback saved to:\n{CRASH_LOG_PATH}")
                gmail_btn = box.addButton("Send via Gmail…", QMessageBox.ButtonRole.ActionRole)
                box.addButton(QMessageBox.StandardButton.Close)
                box.exec()
                if box.clickedButton() == gmail_btn:
                    _open_gmail_crash_report(exc_summary, tb_text, list(_ACTIVE_MOD_PATHS))
            except Exception:
                pass

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is not None and args.exc_value is not None:
            _write_crash_log(args.exc_type, args.exc_value, args.exc_traceback)

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook


def main() -> int:
    _install_crash_logger()
    app = QApplication(sys.argv)
    win = ConverterWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
