#!/usr/bin/env python3
import os
import sys
import signal
import shutil
import subprocess
import re
import socket
import tempfile
import threading
from pathlib import Path
from datetime import datetime

from PySide6.QtCore import Qt, QTimer, QSettings, Signal, QRectF, QPointF, QSizeF, QProcess
from PySide6.QtGui import QFont, QAction, QKeySequence, QColor, QPen, QBrush
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QComboBox, QCheckBox, QLineEdit, QFileDialog,
    QFrame, QMessageBox, QMenu, QSlider, QSplitter,
    QGraphicsView, QGraphicsScene
)

try:
    from PySide6.QtMultimedia import QScreenCapture, QMediaCaptureSession
    from PySide6.QtMultimediaWidgets import QGraphicsVideoItem
    HAVE_LIVE_PREVIEW = True
except Exception:  # QtMultimedia is not installed
    HAVE_LIVE_PREVIEW = False


if HAVE_LIVE_PREVIEW:
    class MovableScreenItem(QGraphicsVideoItem):
        """Картинка экрана как источник в OBS: тащи мышью, масштабируй за углы."""

        def __init__(self):
            super().__init__()
            self.setFlags(
                QGraphicsVideoItem.GraphicsItemFlag.ItemIsMovable
                | QGraphicsVideoItem.GraphicsItemFlag.ItemIsSelectable
            )
            self.setAcceptHoverEvents(True)
            self._corner = None
            self._anchor = QPointF()
            self.user_modified = False

        def _px(self):
            views = self.scene().views() if self.scene() else []
            vs = views[0].transform().m11() if views else 1.0
            return 1.0 / (vs * max(self.scale(), 0.0001))  # 1 пиксель экрана в координатах элемента

        def _corners(self):
            w, h = self.size().width(), self.size().height()
            return {"tl": QPointF(0, 0), "tr": QPointF(w, 0),
                    "bl": QPointF(0, h), "br": QPointF(w, h)}

        def _corner_at(self, pos):
            if not self.isSelected():
                return None
            r = 14 * self._px()
            for name, pt in self._corners().items():
                if abs(pos.x() - pt.x()) <= r and abs(pos.y() - pt.y()) <= r:
                    return name
            return None

        def paint(self, painter, option, widget=None):
            super().paint(painter, option, widget)
            if not self.isSelected():
                return
            pen = QPen(QColor("#e03b3b"))
            pen.setCosmetic(True)
            pen.setWidth(2)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(QRectF(QPointF(0, 0), self.size()))
            hs = 10 * self._px()
            painter.setBrush(QBrush(QColor("#e03b3b")))
            for pt in self._corners().values():
                x = pt.x() - hs if pt.x() > 0 else pt.x()
                y = pt.y() - hs if pt.y() > 0 else pt.y()
                painter.drawRect(QRectF(x, y, hs, hs))

        def hoverMoveEvent(self, event):
            c = self._corner_at(event.pos())
            if c in ("tl", "br"):
                self.setCursor(Qt.CursorShape.SizeFDiagCursor)
            elif c in ("tr", "bl"):
                self.setCursor(Qt.CursorShape.SizeBDiagCursor)
            else:
                self.setCursor(Qt.CursorShape.SizeAllCursor)
            super().hoverMoveEvent(event)

        def mousePressEvent(self, event):
            c = self._corner_at(event.pos()) if event.button() == Qt.MouseButton.LeftButton else None
            if c:
                opposite = {"tl": "br", "tr": "bl", "bl": "tr", "br": "tl"}[c]
                self._corner = c
                self._anchor = self.mapToScene(self._corners()[opposite])
                event.accept()
                return
            super().mousePressEvent(event)

        def mouseMoveEvent(self, event):
            if not self._corner:
                self.user_modified = True
                super().mouseMoveEvent(event)
                return
            self.user_modified = True
            w, h = self.size().width(), self.size().height()
            m = event.scenePos()
            ox, oy = self._anchor.x(), self._anchor.y()
            k = max(abs(m.x() - ox) / w, abs(m.y() - oy) / h, 0.05)
            px = ox - k * w if self._corner in ("tl", "bl") else ox
            py = oy - k * h if self._corner in ("tl", "tr") else oy
            self.setScale(k)
            self.setPos(px, py)
            event.accept()

        def mouseReleaseEvent(self, event):
            if self._corner:
                self._corner = None
                event.accept()
                return
            super().mouseReleaseEvent(event)

        def wheelEvent(self, event):
            k = self.scale() * (1.1 if event.delta() > 0 else 1 / 1.1)
            center = self.mapToScene(QPointF(self.size().width() / 2, self.size().height() / 2))
            self.user_modified = True
            self.setScale(max(0.05, k))
            new_center = self.mapToScene(QPointF(self.size().width() / 2, self.size().height() / 2))
            self.setPos(self.pos() + center - new_center)
            event.accept()

        def reset(self):
            self.user_modified = False
            self.setScale(1.0)
            self.setPos(0, 0)


    class CanvasView(QGraphicsView):
        """Холст как в OBS: чёрное поле размером с экран, всегда вписано в окно."""

        def __init__(self, canvas_rect):
            super().__init__()
            self.canvas_rect = canvas_rect
            self.setFrameShape(QFrame.Shape.NoFrame)
            self.setStyleSheet("background:#111;border:1px solid #444;")
            self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
            self.setOptimizationFlags(
                QGraphicsView.OptimizationFlag.DontSavePainterState
                | QGraphicsView.OptimizationFlag.DontAdjustForAntialiasing
            )
            self.setCacheMode(QGraphicsView.CacheModeFlag.CacheNone)
            self.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)

        def refit(self):
            # Холст = вся область превью (без чёрных полос по краям).
            w = max(1, self.viewport().width())
            h = max(1, self.viewport().height())
            rect = QRectF(0, 0, w, h)
            self.canvas_rect = rect
            self.resetTransform()
            if self.scene():
                self.scene().setSceneRect(rect)
                bg = getattr(self, "bg_item", None)
                if bg is not None:
                    bg.setRect(rect)
                item = getattr(self, "video_item", None)
                if item is not None and not item.user_modified:
                    item.setSize(QSizeF(w, h))
                    item.reset()

        def resizeEvent(self, event):
            super().resizeEvent(event)
            self.refit()

        def showEvent(self, event):
            super().showEvent(event)
            self.refit()

APP_NAME = "Opties"


class Recorder(QMainWindow):
    global_toggle_requested = Signal()
    global_pause_requested = Signal()

    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setMinimumSize(920, 620)
        self.resize(1180, 760)
        self.settings = QSettings("FADEOUT", "Recorder")
        self.process = None
        self.started_at = None
        self.output_path = None
        self.session_dir = None
        self.segments = []
        self.mic_source_name = None
        self._pending_volume = {}
        self._volume_timer = QTimer(self)
        self._volume_timer.setSingleShot(True)
        self._volume_timer.timeout.connect(self._apply_volumes)
        self.paused = False
        self.paused_total = 0.0
        self.pause_started = None

        self.setStyleSheet("""
            QMainWindow, QWidget { color:#e4e6eb; background:#141518; }
            QLabel, QCheckBox { background:transparent; }
            QMenuBar { background:#1a1c21; color:#c9ccd4; font-size:10px; padding:2px; }
            QMenuBar::item { padding:5px 10px; border-radius:4px; }
            QMenuBar::item:selected, QMenu::item:selected { background:#262930; }
            QMenu { background:#1a1c21; color:#e4e6eb; border:1px solid #2a2d34; padding:3px; }
            QMenu::item { padding:6px 20px 6px 10px; border-radius:4px; }

            QFrame#dock { background:#1a1c21; border:1px solid #262930; border-radius:8px; }
            QLabel#docktitle { color:#7d8391; font-size:9px; font-weight:700; letter-spacing:1px; padding:2px 0 6px 0; }
            QLabel#brand { color:#f2f3f5; font-size:18px; font-weight:700; letter-spacing:1px; padding:2px 4px; }
            QLabel#muted { color:#7d8391; font-size:9px; padding-top:4px; }
            QLabel#preview { background:#0e0f11; border:1px solid #262930; border-radius:6px; color:#6a6f7c; font-size:13px; }
            QLabel#status { color:#9aa0ad; font-size:10px; padding:0 2px; }
            QLabel#timer { color:#f2f3f5; font-size:26px; font-weight:600; font-family:monospace; padding:6px 0; }

            QComboBox, QLineEdit {
                background:#111215; color:#e4e6eb; border:1px solid #2a2d34;
                border-radius:6px; padding:6px 9px; min-height:20px; font-size:11px;
            }
            QComboBox:hover, QLineEdit:hover { border:1px solid #434a58; }
            QComboBox:focus, QLineEdit:focus { border:1px solid #5a8fc4; }
            QComboBox QAbstractItemView {
                background:#1a1c21; color:#e4e6eb; border:1px solid #2a2d34;
                selection-background-color:#2c4a68; outline:0;
            }

            QCheckBox { color:#d5d8df; spacing:8px; font-size:10px; }
            QCheckBox::indicator { width:14px; height:14px; border-radius:4px; }
            QCheckBox::indicator:unchecked { background:#111215; border:1px solid #4a505c; }
            QCheckBox::indicator:checked { background:#5a8fc4; border:1px solid #5a8fc4; }

            QPushButton {
                background:#22252b; color:#d9dce3; border:1px solid #2c3037;
                border-radius:6px; padding:8px 12px; font-size:11px;
            }
            QPushButton:hover { background:#2a2e35; border:1px solid #3a3f49; }
            QPushButton:pressed { background:#1d2025; }
            QPushButton:disabled { color:#555a66; background:#181a1e; border:1px solid #22252b; }

            QPushButton#record {
                background:#4a86c5; color:#ffffff; border:1px solid #4a86c5;
                font-weight:600; min-height:38px;
            }
            QPushButton#record:hover { background:#5a94d0; border:1px solid #5a94d0; }
            QPushButton#record:pressed { background:#3f76b0; }
            QPushButton#record:disabled { background:#1c2631; color:#52606f; border:1px solid #1c2631; }

            QPushButton#pause, QPushButton#stop { min-height:32px; }
            QPushButton#stop:hover:enabled { color:#f08a8a; border:1px solid #6b3b3b; }
            QPushButton#pause:hover:enabled { color:#e6c27a; border:1px solid #6b5a33; }
            QPushButton#secondary { background:#22252b; }

            QSlider::groove:horizontal { height:4px; background:#2a2d34; border-radius:2px; }
            QSlider::sub-page:horizontal { background:#5a8fc4; border-radius:2px; }
            QSlider::handle:horizontal { background:#e9ebef; width:12px; height:12px; margin:-4px 0; border-radius:6px; }

            QSplitter::handle { background:#141518; width:6px; }
            QToolTip { background:#1a1c21; color:#e4e6eb; border:1px solid #2a2d34; padding:3px; }
            QStatusBar { background:#1a1c21; color:#7d8391; border-top:1px solid #262930; font-size:9px; }
        """)

        self.build_menu()

        central = QWidget()
        outer = QVBoxLayout(central)
        outer.setContentsMargins(5, 5, 5, 3)
        outer.setSpacing(4)

        top = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(0)
        brand = QLabel("Opties")
        brand.setObjectName("brand")
        title_col.addWidget(brand)
        top.addLayout(title_col)
        top.addStretch()
        outer.addLayout(top)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        outer.addWidget(splitter, 1)

        # Center: preview workspace. No fake live feed is presented because
        # the existing GPU Screen Recorder backend does not expose preview frames.
        center = QWidget()
        center_col = QVBoxLayout(center)
        center_col.setContentsMargins(0, 0, 0, 0)
        center_col.setSpacing(4)
        preview_box = self.dock("PREVIEW")
        preview_l = QVBoxLayout(preview_box)
        preview_l.setContentsMargins(7, 5, 7, 7)
        preview_header = QHBoxLayout()
        preview_header.addWidget(self.dock_title("PREVIEW"))
        preview_header.addStretch(1)
        self.preview_toggle_btn = QPushButton("Show preview")
        self.preview_toggle_btn.setObjectName("secondary")
        self.preview_toggle_btn.setToolTip("Live preview uses extra GPU/CPU resources. Keep it hidden while gaming.")
        self.preview_toggle_btn.clicked.connect(self.toggle_preview)
        preview_header.addWidget(self.preview_toggle_btn)
        preview_l.addLayout(preview_header)
        self.preview_stack = QWidget()
        stack_l = QVBoxLayout(self.preview_stack)
        stack_l.setContentsMargins(0, 0, 0, 0)
        preview = QLabel("Preview is off to save performance.\nClick “Show preview” when needed.")
        preview.setObjectName("preview")
        preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        preview.setMinimumHeight(250)
        self.preview_label = preview
        stack_l.addWidget(preview, 1)
        self.video_widget = None
        self.video_item = None
        self.screen_capture = None
        self.capture_session = None
        self.preview_enabled = False
        if HAVE_LIVE_PREVIEW:
            screen_size = QApplication.primaryScreen().size()
            canvas = QRectF(0, 0, screen_size.width(), screen_size.height())
            scene = QGraphicsScene(self)
            scene.setItemIndexMethod(QGraphicsScene.ItemIndexMethod.NoIndex)
            scene.setSceneRect(canvas)
            scene.setBackgroundBrush(QBrush(QColor("#111")))
            bg_item = scene.addRect(canvas, QPen(Qt.PenStyle.NoPen), QBrush(QColor("#000")))
            bg_item.setZValue(-10)
            self.video_item = MovableScreenItem()
            self.video_item.setSize(QSizeF(canvas.width(), canvas.height()))
            self.video_item.setAspectRatioMode(Qt.AspectRatioMode.IgnoreAspectRatio)
            scene.addItem(self.video_item)
            self.video_widget = CanvasView(canvas)
            self.video_widget.setScene(scene)
            self.video_widget.bg_item = bg_item
            self.video_widget.video_item = self.video_item
            self.video_widget.setMinimumHeight(250)
            reset_action = QAction("Сбросить положение и размер", self.video_widget)
            reset_action.triggered.connect(lambda: (self.video_item.reset(), self.video_widget.refit()))
            self.video_widget.addAction(reset_action)
            self.video_widget.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)
            self.video_widget.hide()
            stack_l.addWidget(self.video_widget, 1)
            self.preview_toggle_btn.setEnabled(True)
        else:
            preview.setText("Live preview unavailable: install PySide6 QtMultimedia.")
            self.preview_toggle_btn.setEnabled(False)
        preview_l.addWidget(self.preview_stack, 1)
        center_col.addWidget(preview_box, 1)

        audio_box = self.dock("AUDIO")
        audio_l = QVBoxLayout(audio_box)
        audio_l.setContentsMargins(9, 5, 9, 8)
        audio_l.addWidget(self.dock_title("AUDIO"))
        self.desktop_audio = QCheckBox("Desktop sound")
        self.desktop_audio.setChecked(self.settings.value("desktop_audio", True, type=bool))
        self.mic_audio = QCheckBox("Microphone")
        self.mic_audio.setChecked(self.settings.value("mic_audio", False, type=bool))
        for cb in (self.desktop_audio, self.mic_audio):
            cb.setMinimumWidth(120)

        # Громкость системного звука (desktop sound)
        desk_row = QHBoxLayout()
        desk_row.addWidget(self.desktop_audio)
        self.desktop_volume = QSlider(Qt.Orientation.Horizontal)
        self.desktop_volume.setRange(0, 100)
        self.desktop_volume.setSingleStep(1)
        self.desktop_volume.setPageStep(10)
        self.desktop_volume.setValue(self.read_desktop_volume())
        self.desktop_volume.valueChanged.connect(self.on_desktop_volume_changed)
        desk_row.addWidget(self.desktop_volume, 1)
        self.desktop_volume_value = QLabel(f"{self.desktop_volume.value()}%")
        self.desktop_volume_value.setMinimumWidth(38)
        desk_row.addWidget(self.desktop_volume_value)
        audio_l.addLayout(desk_row)

        # Громкость микрофона
        mic_row = QHBoxLayout()
        mic_row.addWidget(self.mic_audio)
        self.mic_volume = QSlider(Qt.Orientation.Horizontal)
        self.mic_volume.setRange(0, 100)
        self.mic_volume.setSingleStep(1)
        self.mic_volume.setPageStep(10)
        self.mic_volume.setValue(int(self.settings.value("mic_volume", 100)))
        self.mic_volume.valueChanged.connect(self.on_mic_volume_changed)
        mic_row.addWidget(self.mic_volume, 1)
        self.mic_volume_value = QLabel(f"{self.mic_volume.value()}%")
        self.mic_volume_value.setMinimumWidth(38)
        mic_row.addWidget(self.mic_volume_value)
        audio_l.addLayout(mic_row)
        center_col.addWidget(audio_box)
        splitter.addWidget(center)

        # Right: existing capture options and transport controls.
        right = QWidget()
        right.setMinimumWidth(245)
        right_col = QVBoxLayout(right)
        right_col.setContentsMargins(0, 0, 0, 0)
        right_col.setSpacing(8)

        settings_box = self.dock("RECORDING SETTINGS")
        settings_l = QVBoxLayout(settings_box)
        settings_l.setContentsMargins(12, 8, 12, 12)
        settings_l.setSpacing(3)
        settings_l.addWidget(self.dock_title("RECORDING SETTINGS"))

        self.fps = QComboBox()
        self.fps.addItems(["30 FPS", "60 FPS"])
        self.fps.setCurrentText(self.settings.value("fps", "30 FPS"))
        self.resolution = QComboBox()
        self.resolution.addItems(["1280x720", "1920x1080", "Original"])
        self.resolution.setCurrentText(self.settings.value("resolution", "1280x720"))
        self.format = QComboBox()
        self.format.addItems(["MP4", "MKV"])
        self.format.setCurrentText(self.settings.value("format", "MP4"))
        self.codec = QComboBox()
        self.codec.addItems(["Auto (recommended)", "H.264", "HEVC"])
        self.codec.setCurrentText(self.settings.value("codec", "Auto (recommended)"))

        for label_text, widget in [
            ("Frame rate", self.fps), ("Resolution", self.resolution),
            ("Container format", self.format), ("Video codec", self.codec)
        ]:
            label = QLabel(label_text)
            label.setObjectName("muted")
            settings_l.addWidget(label)
            settings_l.addWidget(widget)

        self.game_mode = QCheckBox("Gaming mode (recommended)")
        self.game_mode.setToolTip(
            "Uses 720p at 30 FPS and turns off the live preview while recording. "
            "This reduces capture overhead; it cannot guarantee zero FPS loss."
        )
        self.game_mode.setChecked(self.settings.value("game_mode", True, type=bool))
        settings_l.addWidget(self.game_mode)
        right_col.addWidget(settings_box)

        # Панель RECORDING OUTPUT убрана: видео сохраняются в ~/Videos/FADEOUT
        self.folder = QLineEdit()
        self.folder.setText(self.settings.value("folder", str(Path.home() / "Videos" / "FADEOUT")))

        control_box = self.dock("CONTROLS")
        controls_l = QVBoxLayout(control_box)
        controls_l.setContentsMargins(12, 8, 12, 12)
        controls_l.setSpacing(8)
        controls_l.addWidget(self.dock_title("CONTROLS"))
        self.status = QLabel("●  READY")
        self.status.setObjectName("status")
        controls_l.addWidget(self.status)
        self.timer_label = QLabel("00:00:00")
        self.timer_label.setObjectName("timer")
        self.timer_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        controls_l.addWidget(self.timer_label)
        self.record_btn = QPushButton("Start recording")
        self.record_btn.setObjectName("record")
        self.record_btn.clicked.connect(self.start_recording)
        self.pause_btn = QPushButton("Pause")
        self.pause_btn.setObjectName("pause")
        self.pause_btn.setEnabled(False)
        self.pause_btn.clicked.connect(self.toggle_pause)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setObjectName("stop")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop_recording)
        controls_l.addWidget(self.record_btn)
        row = QHBoxLayout()
        row.addWidget(self.pause_btn, 1)
        row.addWidget(self.stop_btn, 1)
        controls_l.addLayout(row)
        right_col.addWidget(control_box)
        right_col.addStretch(1)
        splitter.addWidget(right)
        splitter.setSizes([900, 285])

        outer.addWidget(QLabel("GLOBAL HOTKEYS:  Ctrl + R  Start/Stop     •     Ctrl + T  Pause/Resume"))
        self.setCentralWidget(central)
        self.statusBar().showMessage("Ready")

        self.clock = QTimer(self)
        self.clock.setInterval(500)
        self.clock.timeout.connect(self.update_timer)
        self.global_toggle_requested.connect(self.toggle_recording)
        self.global_pause_requested.connect(self.toggle_pause)
        self.check_engine()
        self.setup_global_hotkey_server()

    def dock(self, title):
        frame = QFrame()
        frame.setObjectName("dock")
        return frame

    def dock_title(self, title):
        label = QLabel(title)
        label.setObjectName("docktitle")
        return label

    def build_menu(self):
        file_menu = self.menuBar().addMenu("File")
        open_folder = QAction("Open recordings folder", self)
        open_folder.triggered.connect(self.open_folder)
        file_menu.addAction(open_folder)
        file_menu.addSeparator()
        quit_action = QAction("Quit", self)
        quit_action.setShortcut(QKeySequence.StandardKey.Quit)
        quit_action.triggered.connect(self.close)
        file_menu.addAction(quit_action)

        help_menu = self.menuBar().addMenu("Help")
        about_action = QAction("About Opties", self)
        about_action.triggered.connect(self.show_about)
        help_menu.addAction(about_action)

    def setup_global_hotkey_server(self):
        runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR", f"/tmp/fadeout-{os.getuid()}"))
        runtime_dir.mkdir(parents=True, exist_ok=True)
        self.hotkey_socket_path = runtime_dir / "fadeout-recorder-toggle.sock"
        try:
            self.hotkey_socket_path.unlink(missing_ok=True)
            self.hotkey_server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.hotkey_server.bind(str(self.hotkey_socket_path))
            os.chmod(self.hotkey_socket_path, 0o600)
            self.hotkey_server.listen(5)
            self.hotkey_server.settimeout(1.0)
        except OSError as exc:
            self.hotkey_server = None
            self.status.setText(f"●  GLOBAL HOTKEY SERVER ERROR: {exc}")
            return

        self.hotkey_thread = threading.Thread(target=self._hotkey_listener, daemon=True)
        self.hotkey_thread.start()

    def _hotkey_listener(self):
        while getattr(self, "hotkey_server", None):
            try:
                connection, _ = self.hotkey_server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                command = connection.recv(32).decode("utf-8", "ignore").strip()
                if command == "toggle":
                    self.global_toggle_requested.emit()
                elif command == "pause":
                    self.global_pause_requested.emit()
            except OSError:
                pass
            finally:
                connection.close()

    def is_recording_active(self):
        return (self.process is not None and self.process.poll() is None) or self.paused

    def toggle_recording(self):
        if self.is_recording_active():
            self.stop_recording()
        else:
            self.start_recording()

    def panel(self):
        frame = QFrame()
        frame.setObjectName("panel")
        return frame

    def section(self, text):
        label = QLabel(text)
        label.setObjectName("section")
        return label

    def check_engine(self):
        # Индикатор движка убран; отсутствие gpu-screen-recorder
        # проверяется при старте записи.
        pass

    def get_default_microphone(self):
        pactl = shutil.which("pactl")
        if not pactl:
            return None
        try:
            source = subprocess.check_output(
                [pactl, "get-default-source"],
                text=True, stderr=subprocess.DEVNULL, timeout=2
            ).strip()
            if source and source != "@DEFAULT_SOURCE@":
                return source
        except (subprocess.SubprocessError, OSError):
            pass
        return None

    def set_microphone_volume(self, value):
        pactl = shutil.which("pactl")
        if not pactl:
            self.status.setText("●  Install pipewire-pulse to control microphone volume")
            self.status.setStyleSheet("color:#ffbd70;font-size:11px;")
            return False
        source = self.get_default_microphone()
        if not source:
            self.status.setText("●  Could not find the default microphone")
            self.status.setStyleSheet("color:#ffbd70;font-size:11px;")
            return False
        try:
            subprocess.run(
                [pactl, "set-source-volume", source, f"{value}%"],
                check=True, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, text=True, timeout=3
            )
            self.mic_source_name = source
            return True
        except (subprocess.SubprocessError, OSError):
            self.status.setText("●  Could not change microphone volume")
            self.status.setStyleSheet("color:#ffbd70;font-size:11px;")
            return False

    def read_desktop_volume(self):
        pactl = shutil.which("pactl")
        if pactl:
            try:
                out = subprocess.check_output(
                    [pactl, "get-sink-volume", "@DEFAULT_SINK@"],
                    text=True, stderr=subprocess.DEVNULL, timeout=2
                )
                m = re.search(r"(\d+)%", out)
                if m:
                    return max(0, min(100, int(m.group(1))))
            except (subprocess.SubprocessError, OSError):
                pass
        return int(self.settings.value("desktop_volume", 100))

    def set_desktop_volume(self, value):
        pactl = shutil.which("pactl")
        if not pactl:
            self.status.setText("●  Install pipewire-pulse to control desktop volume")
            self.status.setStyleSheet("color:#ffbd70;font-size:11px;")
            return False
        try:
            subprocess.run(
                [pactl, "set-sink-volume", "@DEFAULT_SINK@", f"{value}%"],
                check=True, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, text=True, timeout=3
            )
            return True
        except (subprocess.SubprocessError, OSError):
            self.status.setText("●  Could not change desktop volume")
            self.status.setStyleSheet("color:#ffbd70;font-size:11px;")
            return False

    def _queue_volume(self, kind, value):
        # Не запускаем pactl на каждый пиксель ползунка: ждём 80 мс и берём последнее значение.
        self._pending_volume[kind] = value
        self._volume_timer.start(80)

    def _apply_volumes(self):
        pactl = shutil.which("pactl")
        pending, self._pending_volume = self._pending_volume, {}
        if not pactl:
            self.status.setText("●  Install pipewire-pulse to control volume")
            self.status.setStyleSheet("color:#ffbd70;font-size:11px;")
            return
        if "desktop" in pending:
            QProcess.startDetached(pactl, ["set-sink-volume", "@DEFAULT_SINK@", f"{pending['desktop']}%"])
        if "mic" in pending:
            source = self.mic_source_name or self.get_default_microphone()
            if source:
                self.mic_source_name = source
                QProcess.startDetached(pactl, ["set-source-volume", source, f"{pending['mic']}%"])

    def on_desktop_volume_changed(self, value):
        self.desktop_volume_value.setText(f"{value}%")
        self.settings.setValue("desktop_volume", value)
        self._queue_volume("desktop", value)

    def on_mic_volume_changed(self, value):
        self.mic_volume_value.setText(f"{value}%")
        self.settings.setValue("mic_volume", value)
        self._queue_volume("mic", value)

    def choose_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self, "Choose recording folder", self.folder.text()
        )
        if folder:
            self.folder.setText(folder)

    def open_folder(self):
        folder = Path(self.folder.text()).expanduser()
        folder.mkdir(parents=True, exist_ok=True)
        if shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", str(folder)])

    def reveal_recording(self, path):
        if not path:
            return
        path = Path(path)
        if not path.exists():
            self.open_folder()
            return
        dolphin = shutil.which("dolphin")
        if dolphin:
            subprocess.Popen([dolphin, "--select", str(path)])
        elif shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", str(path.parent)])

    def show_about(self):
        QMessageBox.about(
            self, "About",
            "Opties\nLightweight screen capture for KDE Wayland.\n"
            "Recording engine: GPU Screen Recorder."
        )

    def _build_gsr_args(self, target_file):
        executable = shutil.which("gpu-screen-recorder")
        extension = self.format.currentText().lower()
        codec = {
            "Auto (recommended)": "auto",
            "H.264": "h264",
            "HEVC": "hevc",
        }[self.codec.currentText()]

        args = [
            executable, "-w", "screen",
            "-f", self.fps.currentText().split()[0],
            "-k", codec, "-c", extension, "-cursor", "yes",
        ]
        resolution = self.resolution.currentText()
        if resolution != "Original":
            args += ["-s", resolution]

        audio_sources = []
        if self.desktop_audio.isChecked():
            audio_sources.append("default_output")
        if self.mic_audio.isChecked():
            self.set_microphone_volume(self.mic_volume.value())
            mic_source = self.get_default_microphone() or "default_input"
            audio_sources.append(mic_source)

        if audio_sources:
            args += ["-a", "|".join(audio_sources)]
        args += ["-o", str(target_file)]
        return args

    def _spawn_segment(self):
        extension = self.format.currentText().lower()
        seg_path = self.session_dir / f"part_{len(self.segments):03d}.{extension}"
        args = self._build_gsr_args(seg_path)
        proc = subprocess.Popen(
            args, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True
        )
        self.process = proc
        self.segments.append(seg_path)

    def start_recording(self):
        if self.is_recording_active():
            return

        # The live preview is a second screen-capture pipeline. Disable it
        # before recording games so it does not compete for GPU/CPU resources.
        if self.game_mode.isChecked():
            self.fps.setCurrentText("30 FPS")
            self.resolution.setCurrentText("1280x720")
            self.toggle_preview(force_off=True)

        executable = shutil.which("gpu-screen-recorder")
        if not executable:
            QMessageBox.warning(
                self, "Recording engine missing",
                "GPU Screen Recorder is not installed.\n\n"
                "Install it in Konsole with:\nparu -S gpu-screen-recorder"
            )
            return

        folder = Path(self.folder.text()).expanduser()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            QMessageBox.critical(self, "Folder error", str(exc))
            return

        extension = self.format.currentText().lower()
        output = folder / f"Opties_{datetime.now():%Y-%m-%d_%H-%M-%S}.{extension}"
        self.session_dir = Path(tempfile.mkdtemp(prefix="fadeout_rec_"))
        self.segments = []

        self.settings.setValue("folder", str(folder))
        self.settings.setValue("fps", self.fps.currentText())
        self.settings.setValue("resolution", self.resolution.currentText())
        self.settings.setValue("format", self.format.currentText())
        self.settings.setValue("codec", self.codec.currentText())
        self.settings.setValue("game_mode", self.game_mode.isChecked())
        self.settings.setValue("desktop_audio", self.desktop_audio.isChecked())
        self.settings.setValue("mic_audio", self.mic_audio.isChecked())

        try:
            self._spawn_segment()
        except Exception as exc:
            self.process = None
            shutil.rmtree(self.session_dir, ignore_errors=True)
            self.session_dir = None
            QMessageBox.critical(self, "Could not start recording", str(exc))
            return

        self.output_path = output
        self.started_at = datetime.now()
        self.paused = False
        self.paused_total = 0.0
        self.pause_started = None
        self.pause_btn.setText("Pause")
        self.status.setText("●  STARTING — full screen capture")
        self.status.setStyleSheet("color:#ffbd70;font-size:11px;")
        self.record_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.pause_btn.setEnabled(True)
        self.clock.start()

    def _stop_current_segment(self, callback):
        """Gracefully finalize the active segment without losing frames."""
        proc = self.process
        self.process = None
        if not proc or proc.poll() is not None:
            callback()
            return
        try:
            os.killpg(proc.pid, signal.SIGINT)
        except ProcessLookupError:
            callback()
            return

        def check_done(attempt=0):
            if proc.poll() is not None:
                callback()
            elif attempt >= 25:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                QTimer.singleShot(300, callback)
            else:
                QTimer.singleShot(120, lambda: check_done(attempt + 1))

        QTimer.singleShot(120, lambda: check_done(0))

    def toggle_pause(self):
        """Real segment-based pause: stops current segment on pause, starts a new one on resume, merges on stop."""
        if not self.is_recording_active():
            return
        if not self.paused:
            self.paused = True
            self.pause_started = datetime.now()
            self.pause_btn.setEnabled(False)
            self.pause_btn.setText("Resume")
            self.status.setText("❚❚  PAUSING...")
            self.status.setStyleSheet("color:#ffbd70;font-size:11px;")

            def on_paused():
                if self.paused:
                    self.pause_btn.setEnabled(True)
                    self.status.setText("❚❚  PAUSED")

            self._stop_current_segment(on_paused)
        else:
            self.pause_btn.setEnabled(False)
            try:
                self._spawn_segment()
            except Exception as exc:
                self.pause_btn.setEnabled(True)
                QMessageBox.critical(self, "Could not resume recording", str(exc))
                return
            self.paused = False
            if self.pause_started:
                self.paused_total += (datetime.now() - self.pause_started).total_seconds()
            self.pause_started = None
            self.pause_btn.setText("Pause")
            self.pause_btn.setEnabled(True)
            self.status.setText("●  RECORDING")
            self.status.setStyleSheet("color:#20b982;font-size:11px;")

    def _merge_segments_and_finish(self):
        valid_segments = [p for p in self.segments if p.exists() and p.stat().st_size > 0]
        completed_file = self.output_path

        if len(valid_segments) == 1 and completed_file:
            shutil.move(str(valid_segments[0]), str(completed_file))
        elif len(valid_segments) > 1 and completed_file:
            ffmpeg = shutil.which("ffmpeg")
            if ffmpeg and self.session_dir:
                concat_list = self.session_dir / "concat.txt"
                with open(concat_list, "w", encoding="utf-8") as f:
                    for seg in valid_segments:
                        safe_path = str(seg).replace("'", "'\\''")
                        f.write(f"file '{safe_path}'\n")
                subprocess.run(
                    [ffmpeg, "-y", "-f", "concat", "-safe", "0",
                     "-i", str(concat_list), "-c", "copy", str(completed_file)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
            if not completed_file.exists() or completed_file.stat().st_size == 0:
                shutil.move(str(valid_segments[0]), str(completed_file))

        if self.session_dir:
            shutil.rmtree(self.session_dir, ignore_errors=True)
            self.session_dir = None
        self.segments = []
        self.finish_recording()

    def stop_recording(self):
        if not self.is_recording_active():
            return
        self.status.setText("●  FINALIZING RECORDING")
        self.status.setStyleSheet("color:#ffbd70;font-size:11px;")
        self.stop_btn.setEnabled(False)
        self.pause_btn.setEnabled(False)
        self.paused = False
        self._stop_current_segment(self._merge_segments_and_finish)

    def finish_recording(self):
        self.clock.stop()
        self.process = None
        self.record_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self.pause_btn.setEnabled(False)
        self.pause_btn.setText("Pause")
        self.paused = False
        self.paused_total = 0.0
        self.pause_started = None
        self.timer_label.setText("00:00:00")
        self.status.setText("●  RECORDING SAVED — opening video location")
        self.status.setStyleSheet("color:#20b982;font-size:11px;")
        completed_file = self.output_path
        self.output_path = None
        if completed_file:
            QTimer.singleShot(650, lambda p=completed_file: self.reveal_recording(p))
        QTimer.singleShot(3500, self.reset_ready_status)

    def reset_ready_status(self):
        if not self.is_recording_active():
            self.status.setText("●  READY")
            self.status.setStyleSheet("color:#9aa7b8;font-size:11px;")

    def update_timer(self):
        if not self.is_recording_active():
            return
        if not self.paused and self.process and self.process.poll() is not None:
            self._merge_segments_and_finish()
            return
        now = datetime.now()
        paused_now = (now - self.pause_started).total_seconds() if (self.paused and self.pause_started) else 0.0
        elapsed = max(0, int((now - self.started_at).total_seconds() - self.paused_total - paused_now))
        hours, remainder = divmod(elapsed, 3600)
        minutes, seconds = divmod(remainder, 60)
        text = f"{hours:02d}:{minutes:02d}:{seconds:02d}"
        if self.timer_label.text() != text:
            self.timer_label.setText(text)
        state = "paused" if self.paused else "recording"
        if getattr(self, "_shown_state", None) != state:
            self._shown_state = state
            if self.paused:
                self.status.setText("❚❚  PAUSED")
                self.status.setStyleSheet("color:#ffbd70;font-size:11px;")
            else:
                self.status.setText("●  RECORDING")
                self.status.setStyleSheet("color:#20b982;font-size:11px;")

    def toggle_preview(self, force_off=False):
        """Toggle the optional live preview; keep it off during game recording."""
        if force_off or self.preview_enabled:
            self.stop_live_preview()
            self.preview_label.setText(
                "Preview is off to save performance.\\nClick “Show preview” when needed."
            )
            self.preview_label.show()
            if self.video_widget is not None:
                self.video_widget.hide()
            self.preview_toggle_btn.setText("Show preview")
            self.preview_enabled = False
            return

        self.start_live_preview()

    def start_live_preview(self):
        """Start live desktop preview only when the user explicitly requests it."""
        if not HAVE_LIVE_PREVIEW or self.preview_enabled:
            return
        try:
            self.screen_capture = QScreenCapture()
            self.screen_capture.setScreen(QApplication.primaryScreen())
            self.capture_session = QMediaCaptureSession()
            self.capture_session.setScreenCapture(self.screen_capture)
            self.capture_session.setVideoOutput(self.video_item)
            self.screen_capture.errorOccurred.connect(self.on_preview_error)
            self.screen_capture.start()
            self.preview_enabled = True
            self.preview_label.hide()
            self.video_widget.show()
            self.preview_toggle_btn.setText("Hide preview")
        except Exception as exc:
            self.on_preview_error(None, str(exc))

    def on_preview_error(self, error, text=""):
        self.stop_live_preview()
        self.video_widget.hide()
        self.preview_label.setText("Preview unavailable: " + str(text))
        self.preview_label.show()
        self.preview_toggle_btn.setText("Show preview")

    def stop_live_preview(self):
        capture = self.screen_capture
        self.screen_capture = None
        self.capture_session = None
        self.preview_enabled = False
        if capture is not None:
            try:
                capture.stop()
            except Exception:
                pass
            try:
                capture.deleteLater()
            except Exception:
                pass

    def closeEvent(self, event):
        if self.is_recording_active():
            answer = QMessageBox.question(
                self, "Recording active",
                "Recording is active. Stop it and close the app?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            if self.process and self.process.poll() is None:
                try:
                    os.killpg(self.process.pid, signal.SIGINT)
                except ProcessLookupError:
                    pass
                self.process = None
            if self.session_dir:
                shutil.rmtree(self.session_dir, ignore_errors=True)
        if getattr(self, "hotkey_server", None):
            try:
                self.hotkey_server.close()
            except OSError:
                pass
        if getattr(self, "hotkey_socket_path", None):
            try:
                self.hotkey_socket_path.unlink(missing_ok=True)
            except OSError:
                pass
        self.stop_live_preview()
        event.accept()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setFont(QFont("Noto Sans", 9))
    window = Recorder()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
