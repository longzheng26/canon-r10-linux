"""Sleek Qt6 (PySide6) desktop studio for Canon imageFORMULA R10 on Linux.

Features:
  - Modern dark slate & crisp light themes with Canon crimson, emerald, and indigo accents
  - Continuous Scan mode: anticipates newly fed pages and keeps feeding until stopped
    or a 2-minute (120s) idle timeout expires, with a live countdown HUD
  - Smooth cursor-anchored zooming & click-drag panning (QGraphicsView + smooth animation)
  - Real visual page thumbnails with rotate, reorder, delete, and multi-page export
  - Persistent Output Folder selector, auto-timestamped filenames, and optional auto-save
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from PIL import Image
from PySide6.QtCore import (
    QEasingCurve,
    QObject,
    QPointF,
    QSize,
    Qt,
    QTimer,
    QUrl,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QIcon,
    QImage,
    QKeySequence,
    QPainter,
    QPixmap,
    QShortcut,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSplitter,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import __version__
from .processing import save_pages
from .scanner import CanonR10Scanner, SUPPORTED_DPIS, ScanConfig, ScannedPage
from .sense import CanonR10Error, NoPaperError

log = logging.getLogger(__name__)

CONFIG_PATH = Path.home() / ".config" / "canon-r10-linux" / "settings.json"
DEFAULT_IDLE_TIMEOUT_S = 120.0


def _default_output_dir() -> Path:
    docs = Path.home() / "Documents"
    if docs.is_dir():
        return docs / "CanonR10_Scans"
    return Path.home() / "CanonR10_Scans"


def _load_settings() -> dict:
    try:
        if CONFIG_PATH.is_file():
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def _save_settings(data: dict) -> None:
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception as exc:
        log.debug("Could not persist settings: %s", exc)


def _pil_to_qpixmap(im: Image.Image) -> QPixmap:
    """Fast, safe conversion from Pillow Image to QPixmap."""
    if im.mode == "RGB":
        rgb = im
    elif im.mode in ("L", "1"):
        rgb = im.convert("RGB")
    else:
        rgb = im.convert("RGB")
    data = rgb.tobytes("raw", "RGB")
    qimg = QImage(data, rgb.width, rgb.height, rgb.width * 3, QImage.Format.Format_RGB888)
    return QPixmap.fromImage(qimg.copy())


def _asset_icon_path() -> Optional[Path]:
    # Works both in editable source tree and PyInstaller frozen bundle
    candidates = [
        Path(__file__).resolve().parent / "assets" / "canon-r10.svg",
    ]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.insert(0, Path(meipass) / "canon_r10" / "assets" / "canon-r10.svg")
    for p in candidates:
        if p.is_file():
            return p
    return None


def _build_stylesheet(dark: bool) -> str:
    if dark:
        c = {
            "bg": "#0B1120",
            "panel": "#111827",
            "card": "#1A2334",
            "card_border": "#2A3649",
            "input": "#0F172A",
            "text": "#F1F5F9",
            "muted": "#94A3B8",
            "subtle": "#64748B",
            "btn": "#1F2937",
            "btn_hover": "#2D3B52",
            "btn_border": "#334155",
            "canvas": "#070B14",
            "list_sel": "#312E81",
            "list_sel_border": "#6366F1",
            "scroll": "#334155",
        }
    else:
        c = {
            "bg": "#F1F5F9",
            "panel": "#FFFFFF",
            "card": "#F8FAFC",
            "card_border": "#E2E8F0",
            "input": "#FFFFFF",
            "text": "#0F172A",
            "muted": "#475569",
            "subtle": "#64748B",
            "btn": "#FFFFFF",
            "btn_hover": "#F1F5F9",
            "btn_border": "#CBD5E1",
            "canvas": "#E2E8F0",
            "list_sel": "#E0E7FF",
            "list_sel_border": "#4F46E5",
            "scroll": "#CBD5E1",
        }

    return f"""
    QMainWindow, QWidget {{
        background-color: {c['bg']};
        color: {c['text']};
        font-family: "Inter", "Ubuntu", "Cantarell", "Noto Sans", "Segoe UI", sans-serif;
        font-size: 13px;
    }}
    QFrame#TopBar {{
        background-color: {c['panel']};
        border-bottom: 1px solid {c['card_border']};
    }}
    QFrame#Sidebar, QFrame#ThumbPanel {{
        background-color: {c['panel']};
        border-right: 1px solid {c['card_border']};
    }}
    QFrame#Card {{
        background-color: {c['card']};
        border: 1px solid {c['card_border']};
        border-radius: 10px;
    }}
    QFrame#ZoomBar {{
        background-color: {c['panel']};
        border-top: 1px solid {c['card_border']};
    }}
    QFrame#ContinuousBanner {{
        background-color: #064E3B;
        border: 1px solid #10B981;
        border-radius: 10px;
    }}
    QLabel {{
        background-color: transparent;
        color: {c['text']};
    }}
    QLabel#SectionTitle {{
        color: {c['muted']};
        font-size: 11px;
        font-weight: 700;
        letter-spacing: 0.8px;
        text-transform: uppercase;
    }}
    QLabel#MutedLabel {{
        color: {c['muted']};
        font-size: 12px;
    }}
    QLabel#AppTitle {{
        font-size: 15px;
        font-weight: 700;
    }}
    QLabel#PillOk {{
        background-color: rgba(16, 185, 129, 0.16);
        color: #10B981;
        border: 1px solid rgba(16, 185, 129, 0.45);
        border-radius: 11px;
        padding: 3px 10px;
        font-weight: 600;
        font-size: 12px;
    }}
    QLabel#PillWarn {{
        background-color: rgba(245, 158, 11, 0.16);
        color: #F59E0B;
        border: 1px solid rgba(245, 158, 11, 0.45);
        border-radius: 11px;
        padding: 3px 10px;
        font-weight: 600;
        font-size: 12px;
    }}
    QLabel#PillErr {{
        background-color: rgba(244, 63, 94, 0.16);
        color: #F43F5E;
        border: 1px solid rgba(244, 63, 94, 0.45);
        border-radius: 11px;
        padding: 3px 10px;
        font-weight: 600;
        font-size: 12px;
    }}
    QLabel#PillMuted {{
        background-color: rgba(148, 163, 184, 0.14);
        color: {c['muted']};
        border: 1px solid {c['card_border']};
        border-radius: 11px;
        padding: 3px 10px;
        font-weight: 600;
        font-size: 12px;
    }}
    QComboBox, QLineEdit {{
        background-color: {c['input']};
        color: {c['text']};
        border: 1px solid {c['btn_border']};
        border-radius: 7px;
        padding: 6px 10px;
        selection-background-color: #6366F1;
    }}
    QComboBox:hover, QLineEdit:hover {{
        border-color: #6366F1;
    }}
    QComboBox::drop-down {{
        border: none;
        width: 24px;
    }}
    QComboBox QAbstractItemView {{
        background-color: {c['panel']};
        color: {c['text']};
        border: 1px solid {c['card_border']};
        selection-background-color: #4F46E5;
        selection-color: #FFFFFF;
    }}
    QCheckBox {{
        background-color: transparent;
        spacing: 8px;
        color: {c['text']};
    }}
    QCheckBox::indicator {{
        width: 16px;
        height: 16px;
        border-radius: 4px;
        border: 1px solid {c['btn_border']};
        background-color: {c['input']};
    }}
    QCheckBox::indicator:checked {{
        background-color: #6366F1;
        border-color: #6366F1;
    }}
    QPushButton, QToolButton {{
        background-color: {c['btn']};
        color: {c['text']};
        border: 1px solid {c['btn_border']};
        border-radius: 8px;
        padding: 7px 12px;
        font-weight: 600;
    }}
    QPushButton:hover, QToolButton:hover {{
        background-color: {c['btn_hover']};
        border-color: #6366F1;
    }}
    QPushButton:disabled, QToolButton:disabled {{
        opacity: 0.45;
        color: {c['subtle']};
    }}
    QPushButton#PrimaryScanBtn {{
        background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #E11D48, stop:1 #BE123C);
        color: #FFFFFF;
        border: none;
        border-radius: 9px;
        padding: 10px 14px;
        font-size: 13.5px;
        font-weight: 700;
    }}
    QPushButton#PrimaryScanBtn:hover {{
        background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #F43F5E, stop:1 #E11D48);
    }}
    QPushButton#PrimaryScanBtn:disabled {{
        background: #475569;
        color: #94A3B8;
    }}
    QPushButton#ContinuousBtn {{
        background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #059669, stop:1 #0D9488);
        color: #FFFFFF;
        border: none;
        border-radius: 9px;
        padding: 10px 14px;
        font-size: 13.5px;
        font-weight: 700;
    }}
    QPushButton#ContinuousBtn:hover {{
        background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #10B981, stop:1 #14B8A6);
    }}
    QPushButton#ContinuousBtn:disabled {{
        background: #475569;
        color: #94A3B8;
    }}
    QPushButton#StopBtn {{
        background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #DC2626, stop:1 #B91C1C);
        color: #FFFFFF;
        border: none;
        border-radius: 9px;
        padding: 9px 16px;
        font-size: 13px;
        font-weight: 700;
    }}
    QPushButton#StopBtn:hover {{
        background: #EF4444;
    }}
    QPushButton#SaveBtn {{
        background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #4F46E5, stop:1 #4338CA);
        color: #FFFFFF;
        border: none;
        border-radius: 9px;
        padding: 9px 14px;
        font-weight: 700;
    }}
    QPushButton#SaveBtn:hover {{
        background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #6366F1, stop:1 #4F46E5);
    }}
    QPushButton#SaveBtn:disabled {{
        background: #475569;
        color: #94A3B8;
    }}
    QSlider::groove:horizontal {{
        height: 5px;
        background: {c['card_border']};
        border-radius: 3px;
    }}
    QSlider::sub-page:horizontal {{
        background: #6366F1;
        border-radius: 3px;
    }}
    QSlider::handle:horizontal {{
        background: #F8FAFC;
        border: 2px solid #6366F1;
        width: 14px;
        height: 14px;
        margin: -5px 0;
        border-radius: 8px;
    }}
    QProgressBar {{
        background-color: {c['input']};
        border: 1px solid {c['card_border']};
        border-radius: 5px;
        height: 8px;
        text-align: center;
    }}
    QProgressBar::chunk {{
        background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #10B981, stop:1 #34D399);
        border-radius: 4px;
    }}
    QListWidget {{
        background-color: transparent;
        border: none;
        outline: none;
    }}
    QListWidget::item {{
        background-color: {c['card']};
        border: 1px solid {c['card_border']};
        border-radius: 9px;
        padding: 6px;
        margin: 4px 2px;
        color: {c['text']};
    }}
    QListWidget::item:selected {{
        background-color: {c['list_sel']};
        border: 2px solid {c['list_sel_border']};
    }}
    QGraphicsView {{
        background-color: {c['canvas']};
        border: none;
    }}
    QScrollArea {{
        border: none;
        background-color: transparent;
    }}
    QScrollBar:vertical, QScrollBar:horizontal {{
        background: transparent;
        width: 8px;
        height: 8px;
    }}
    QScrollBar::handle:vertical, QScrollBar::handle:horizontal {{
        background: {c['scroll']};
        border-radius: 4px;
        min-height: 24px;
        min-width: 24px;
    }}
    QScrollBar::add-line, QScrollBar::sub-line {{
        width: 0;
        height: 0;
    }}
    """


class SmoothDocumentView(QGraphicsView):
    """High-DPI, smooth cursor-anchored zooming & click-drag panning document viewer."""

    zoomChanged = Signal(float)  # Emits zoom ratio (1.0 = 100%)

    MIN_ZOOM = 0.08
    MAX_ZOOM = 8.0

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)

        self._pixmap_item: Optional[QGraphicsPixmapItem] = None
        self._zoom: float = 1.0
        self._target_zoom: float = 1.0
        self._fit_mode: str = "fit"  # 'fit', 'width', or 'manual'

        self.setRenderHints(
            QPainter.RenderHint.Antialiasing
            | QPainter.RenderHint.SmoothPixmapTransform
            | QPainter.RenderHint.TextAntialiasing
        )
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.SmartViewportUpdate)
        self.setFrameShape(QFrame.Shape.NoFrame)

        # Smooth ease-out zoom animation
        self._zoom_anim = QVariantAnimation(self)
        self._zoom_anim.setDuration(110)
        self._zoom_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._zoom_anim.valueChanged.connect(self._apply_animated_zoom)

        # Empty-state placeholder text
        self._empty_label = QLabel(
            "Insert a sheet into your Canon R10\nand click Scan Stack or Continuous Scan",
            self,
        )
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label.setStyleSheet("color: #64748B; font-size: 15px; font-weight: 500;")
        self._empty_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def has_image(self) -> bool:
        return self._pixmap_item is not None

    def clear_image(self) -> None:
        self._scene.clear()
        self._pixmap_item = None
        self._zoom = 1.0
        self._target_zoom = 1.0
        self._empty_label.show()
        self._center_placeholder()
        self.zoomChanged.emit(1.0)

    def set_pil_image(self, image: Image.Image, preserve_zoom: bool = False) -> None:
        pm = _pil_to_qpixmap(image)
        self._scene.clear()
        self._pixmap_item = self._scene.addPixmap(pm)
        self._pixmap_item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)

        shadow = QGraphicsDropShadowEffect()
        shadow.setBlurRadius(28)
        shadow.setOffset(0, 6)
        shadow.setColor(QColor(0, 0, 0, 120))
        self._pixmap_item.setGraphicsEffect(shadow)

        # Add generous padding around the page so panning feels natural
        margin = 60
        self._scene.setSceneRect(
            -margin, -margin, pm.width() + margin * 2, pm.height() + margin * 2
        )
        self._empty_label.hide()

        if preserve_zoom and self._fit_mode == "manual":
            self._set_zoom_immediate(self._zoom)
        elif self._fit_mode == "width":
            self.fit_width()
        else:
            self.fit_page()

    def _center_placeholder(self) -> None:
        self._empty_label.resize(self.viewport().size())
        self._empty_label.move(0, 0)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._center_placeholder()
        if self._pixmap_item is not None:
            if self._fit_mode == "fit":
                self.fit_page()
            elif self._fit_mode == "width":
                self.fit_width()

    def _set_zoom_immediate(self, factor: float) -> None:
        factor = max(self.MIN_ZOOM, min(self.MAX_ZOOM, factor))
        self.resetTransform()
        self.scale(factor, factor)
        self._zoom = factor
        self._target_zoom = factor
        self.zoomChanged.emit(factor)

    def _apply_animated_zoom(self, value) -> None:
        if self._pixmap_item is None:
            return
        new_z = max(self.MIN_ZOOM, min(self.MAX_ZOOM, float(value)))
        if self._zoom <= 0:
            self._set_zoom_immediate(new_z)
            return
        ratio = new_z / self._zoom
        self.scale(ratio, ratio)
        self._zoom = new_z
        self.zoomChanged.emit(new_z)

    def smooth_zoom_to(self, target: float, anchor_under_mouse: bool = False) -> None:
        if self._pixmap_item is None:
            return
        self._fit_mode = "manual"
        target = max(self.MIN_ZOOM, min(self.MAX_ZOOM, target))
        self._target_zoom = target
        self.setTransformationAnchor(
            QGraphicsView.ViewportAnchor.AnchorUnderMouse
            if anchor_under_mouse
            else QGraphicsView.ViewportAnchor.AnchorViewCenter
        )
        self._zoom_anim.stop()
        self._zoom_anim.setStartValue(self._zoom)
        self._zoom_anim.setEndValue(target)
        self._zoom_anim.start()

    def zoom_step(self, factor: float, anchor_under_mouse: bool = False) -> None:
        self.smooth_zoom_to(self._target_zoom * factor, anchor_under_mouse=anchor_under_mouse)

    def fit_page(self) -> None:
        if self._pixmap_item is None:
            return
        self._fit_mode = "fit"
        self._zoom_anim.stop()
        vw = max(100, self.viewport().width() - 48)
        vh = max(100, self.viewport().height() - 48)
        pm_rect = self._pixmap_item.boundingRect()
        if pm_rect.width() <= 0 or pm_rect.height() <= 0:
            return
        scale = min(vw / pm_rect.width(), vh / pm_rect.height())
        self._set_zoom_immediate(scale)
        self.centerOn(self._pixmap_item)

    def fit_width(self) -> None:
        if self._pixmap_item is None:
            return
        self._fit_mode = "width"
        self._zoom_anim.stop()
        vw = max(100, self.viewport().width() - 48)
        pm_rect = self._pixmap_item.boundingRect()
        if pm_rect.width() <= 0:
            return
        scale = vw / pm_rect.width()
        self._set_zoom_immediate(scale)
        self.centerOn(QPointF(pm_rect.width() / 2.0, min(pm_rect.height() / 2.0, self.viewport().height() / (2 * scale))))

    def zoom_actual_size(self) -> None:
        if self._pixmap_item is None:
            return
        self.smooth_zoom_to(1.0, anchor_under_mouse=False)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if self._pixmap_item is None:
            return
        delta = event.angleDelta().y()
        if delta == 0:
            super().wheelEvent(event)
            return
        # Smooth mouse-wheel zooming directly on the canvas (Shift+Wheel pans horizontally)
        if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            super().wheelEvent(event)
            return
        steps = delta / 120.0
        factor = 1.18 ** steps
        self.zoom_step(factor, anchor_under_mouse=True)
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:
        if self._pixmap_item is None:
            return
        if self._fit_mode == "fit":
            self.zoom_actual_size()
        else:
            self.fit_page()
        event.accept()


class WorkerSignals(QObject):
    connected = Signal(object, str, object)  # inquiry, mount_str, doc_status
    disconnected = Signal(str)
    feederStatus = Signal(object)  # doc_status
    pageScanned = Signal(object)  # ScannedPage
    continuousState = Signal(str, float, int)  # state, remaining_s, count
    scanFinished = Signal(bool, str)  # had_pages, summary_msg
    scanError = Signal(str)


class CanonR10Window(QMainWindow):
    """Main window for the sleek Canon imageFORMULA R10 Linux Studio."""

    def __init__(self, mount_path: Optional[str] = None):
        super().__init__()
        self.mount_path = mount_path
        self.settings = _load_settings()
        self.dark_theme = bool(self.settings.get("dark_theme", True))

        self.scanner: Optional[CanonR10Scanner] = None
        self._scanner_lock = threading.Lock()
        self._scanning = False
        self._continuous_active = False
        self._cancel_event = threading.Event()
        self._session_new_pages = 0

        self.pages: List[ScannedPage] = []
        self.selected_index: Optional[int] = None
        self._syncing_slider = False

        self.signals = WorkerSignals()
        self.signals.connected.connect(self._on_connected)
        self.signals.disconnected.connect(self._on_disconnected)
        self.signals.feederStatus.connect(self._on_feeder_status)
        self.signals.pageScanned.connect(self._on_page_scanned)
        self.signals.continuousState.connect(self._on_continuous_state)
        self.signals.scanFinished.connect(self._on_scan_finished)
        self.signals.scanError.connect(self._on_scan_error)

        self.setWindowTitle(f"Canon imageFORMULA R10 Studio — v{__version__}")
        self.resize(1320, 820)
        self.setMinimumSize(980, 640)

        icon_path = _asset_icon_path()
        if icon_path is not None:
            self.setWindowIcon(QIcon(str(icon_path)))

        self._build_ui()
        self._apply_theme()
        self._restore_preferences()
        self._install_shortcuts()

        # Periodic live feeder sensor polling when idle
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(1500)
        self._poll_timer.timeout.connect(self._poll_feeder_async)
        self._poll_timer.start()

        QTimer.singleShot(150, self._connect_async)

    # ------------------------------------------------------------------ UI setup

    def _build_ui(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        root_lay = QVBoxLayout(root)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(0)

        # ---- Top Header Bar ----
        top_bar = QFrame()
        top_bar.setObjectName("TopBar")
        top_bar.setFixedHeight(56)
        top_lay = QHBoxLayout(top_bar)
        top_lay.setContentsMargins(16, 0, 16, 0)
        top_lay.setSpacing(12)

        brand_dot = QLabel("●")
        brand_dot.setStyleSheet("color: #F43F5E; font-size: 16px;")
        title = QLabel("Canon imageFORMULA R10")
        title.setObjectName("AppTitle")
        subtitle = QLabel("Linux Studio")
        subtitle.setObjectName("MutedLabel")

        top_lay.addWidget(brand_dot)
        top_lay.addWidget(title)
        top_lay.addWidget(subtitle)
        top_lay.addStretch(1)

        self.conn_pill = QLabel("Connecting...")
        self.conn_pill.setObjectName("PillWarn")
        self.feeder_pill = QLabel("Feeder: --")
        self.feeder_pill.setObjectName("PillMuted")

        self.refresh_btn = QPushButton("Reconnect")
        self.refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_btn.clicked.connect(self._connect_async)

        self.theme_btn = QPushButton("Light Mode" if self.dark_theme else "Dark Mode")
        self.theme_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.theme_btn.clicked.connect(self._toggle_theme)

        top_lay.addWidget(self.conn_pill)
        top_lay.addWidget(self.feeder_pill)
        top_lay.addWidget(self.refresh_btn)
        top_lay.addWidget(self.theme_btn)
        root_lay.addWidget(top_bar)

        # ---- Main 3-Pane Splitter ----
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(1)
        root_lay.addWidget(splitter, 1)

        # === Pane 1: Left Controls & Output Folder Sidebar ===
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setMinimumWidth(295)
        sidebar.setMaximumWidth(350)
        sb_outer = QVBoxLayout(sidebar)
        sb_outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        sb_content = QWidget()
        sb_lay = QVBoxLayout(sb_content)
        sb_lay.setContentsMargins(14, 14, 14, 14)
        sb_lay.setSpacing(12)
        scroll.setWidget(sb_content)
        sb_outer.addWidget(scroll)

        # Card 1: Scan Action Buttons
        action_card = self._make_card("SCAN ACTIONS")
        ac_lay = action_card.layout()

        self.scan_btn = QPushButton("Scan Current Stack")
        self.scan_btn.setObjectName("PrimaryScanBtn")
        self.scan_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.scan_btn.clicked.connect(lambda: self._start_scan(continuous=False))

        self.continuous_btn = QPushButton("Continuous Scan (2m Auto-Feed)")
        self.continuous_btn.setObjectName("ContinuousBtn")
        self.continuous_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.continuous_btn.setToolTip(
            "Anticipates newly inserted sheets and feeds continuously until you click Stop\n"
            "or 2 minutes elapse with no new pages."
        )
        self.continuous_btn.clicked.connect(lambda: self._start_scan(continuous=True))

        self.stop_btn = QPushButton("Stop Scanning")
        self.stop_btn.setObjectName("StopBtn")
        self.stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_btn.setEnabled(False)
        self.stop_btn.hide()
        self.stop_btn.clicked.connect(self._stop_scan)

        ac_lay.addWidget(self.scan_btn)
        ac_lay.addWidget(self.continuous_btn)
        ac_lay.addWidget(self.stop_btn)
        sb_lay.addWidget(action_card)

        # Card 2: Scan Settings
        settings_card = self._make_card("SCAN SETTINGS")
        sc_lay = settings_card.layout()

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        col_dpi = QVBoxLayout()
        col_dpi.addWidget(self._muted_label("Resolution"))
        self.dpi_combo = QComboBox()
        for d in SUPPORTED_DPIS:
            self.dpi_combo.addItem(f"{d} DPI", d)
        self.dpi_combo.setCurrentIndex(SUPPORTED_DPIS.index(300))
        col_dpi.addWidget(self.dpi_combo)

        col_mode = QVBoxLayout()
        col_mode.addWidget(self._muted_label("Color Mode"))
        self.mode_combo = QComboBox()
        self.mode_combo.addItem("Color (24-bit)", "color")
        self.mode_combo.addItem("Grayscale (8-bit)", "gray")
        self.mode_combo.addItem("Black & White", "bw")
        col_mode.addWidget(self.mode_combo)

        row1.addLayout(col_dpi)
        row1.addLayout(col_mode)
        sc_lay.addLayout(row1)

        self.duplex_chk = QCheckBox("Duplex (Scan Both Sides)")
        self.autocrop_chk = QCheckBox("Auto-Crop Margins")
        self.autocrop_chk.setChecked(True)
        self.deskew_chk = QCheckBox("Auto-Deskew Slight Tilt")
        self.skip_blank_chk = QCheckBox("Skip Blank Pages")
        self.rotate180_chk = QCheckBox("Upright Feed Orientation (180°)")
        self.rotate180_chk.setChecked(True)

        for chk in (
            self.duplex_chk,
            self.autocrop_chk,
            self.deskew_chk,
            self.skip_blank_chk,
            self.rotate180_chk,
        ):
            sc_lay.addWidget(chk)

        # Brightness & Contrast sliders
        b_hdr = QHBoxLayout()
        b_hdr.addWidget(self._muted_label("Brightness"))
        self.bright_val_lbl = self._muted_label("0")
        b_hdr.addStretch(1)
        b_hdr.addWidget(self.bright_val_lbl)
        sc_lay.addLayout(b_hdr)

        self.bright_slider = QSlider(Qt.Orientation.Horizontal)
        self.bright_slider.setRange(-50, 50)
        self.bright_slider.setValue(0)
        self.bright_slider.valueChanged.connect(lambda v: self.bright_val_lbl.setText(f"{v:+d}" if v else "0"))
        sc_lay.addWidget(self.bright_slider)

        c_hdr = QHBoxLayout()
        c_hdr.addWidget(self._muted_label("Contrast"))
        self.contrast_val_lbl = self._muted_label("0")
        c_hdr.addStretch(1)
        c_hdr.addWidget(self.contrast_val_lbl)
        sc_lay.addLayout(c_hdr)

        self.contrast_slider = QSlider(Qt.Orientation.Horizontal)
        self.contrast_slider.setRange(-50, 50)
        self.contrast_slider.setValue(0)
        self.contrast_slider.valueChanged.connect(lambda v: self.contrast_val_lbl.setText(f"{v:+d}" if v else "0"))
        sc_lay.addWidget(self.contrast_slider)

        sb_lay.addWidget(settings_card)

        # Card 3: Output Folder & Export
        out_card = self._make_card("OUTPUT FOLDER & EXPORT")
        oc_lay = out_card.layout()

        oc_lay.addWidget(self._muted_label("Destination Folder"))
        folder_row = QHBoxLayout()
        folder_row.setSpacing(6)
        self.output_dir_edit = QLineEdit(str(_default_output_dir()))
        self.output_dir_edit.setReadOnly(True)
        self.choose_dir_btn = QPushButton("Browse...")
        self.choose_dir_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.choose_dir_btn.clicked.connect(self._choose_output_folder)
        folder_row.addWidget(self.output_dir_edit, 1)
        folder_row.addWidget(self.choose_dir_btn)
        oc_lay.addLayout(folder_row)

        name_fmt_row = QHBoxLayout()
        name_fmt_row.setSpacing(6)
        self.prefix_edit = QLineEdit("Scan")
        self.prefix_edit.setPlaceholderText("Filename prefix")
        self.format_combo = QComboBox()
        self.format_combo.addItem("PDF", ".pdf")
        self.format_combo.addItem("PNG", ".png")
        self.format_combo.addItem("JPEG", ".jpg")
        self.format_combo.addItem("TIFF", ".tiff")
        name_fmt_row.addWidget(self.prefix_edit, 1)
        name_fmt_row.addWidget(self.format_combo)
        oc_lay.addLayout(name_fmt_row)

        self.autosave_chk = QCheckBox("Auto-save to folder when scan finishes")
        oc_lay.addWidget(self.autosave_chk)

        self.save_folder_btn = QPushButton("Save to Output Folder")
        self.save_folder_btn.setObjectName("SaveBtn")
        self.save_folder_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_folder_btn.setEnabled(False)
        self.save_folder_btn.clicked.connect(self._save_to_output_folder)
        oc_lay.addWidget(self.save_folder_btn)

        sec_save_row = QHBoxLayout()
        sec_save_row.setSpacing(6)
        self.save_as_btn = QPushButton("Save As...")
        self.save_as_btn.setEnabled(False)
        self.save_as_btn.clicked.connect(self._save_as_dialog)
        self.open_dir_btn = QPushButton("Open Folder")
        self.open_dir_btn.clicked.connect(self._open_output_folder)
        sec_save_row.addWidget(self.save_as_btn, 1)
        sec_save_row.addWidget(self.open_dir_btn, 1)
        oc_lay.addLayout(sec_save_row)

        sb_lay.addWidget(out_card)
        sb_lay.addStretch(1)
        splitter.addWidget(sidebar)

        # === Pane 2: Page Thumbnail Strip ===
        thumb_panel = QFrame()
        thumb_panel.setObjectName("ThumbPanel")
        thumb_panel.setMinimumWidth(185)
        thumb_panel.setMaximumWidth(250)
        tp_lay = QVBoxLayout(thumb_panel)
        tp_lay.setContentsMargins(10, 12, 10, 10)
        tp_lay.setSpacing(8)

        tp_hdr = QHBoxLayout()
        self.pages_title_lbl = QLabel("PAGES (0)")
        self.pages_title_lbl.setObjectName("SectionTitle")
        tp_hdr.addWidget(self.pages_title_lbl)
        tp_hdr.addStretch(1)
        tp_lay.addLayout(tp_hdr)

        self.thumb_list = QListWidget()
        self.thumb_list.setIconSize(QSize(132, 170))
        self.thumb_list.setViewMode(QListWidget.ViewMode.IconMode)
        self.thumb_list.setFlow(QListWidget.Flow.TopToBottom)
        self.thumb_list.setWrapping(False)
        self.thumb_list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.thumb_list.setMovement(QListWidget.Movement.Static)
        self.thumb_list.setSpacing(6)
        self.thumb_list.currentRowChanged.connect(self._on_page_selected)
        tp_lay.addWidget(self.thumb_list, 1)

        # Compact page manipulation bar
        p_row1 = QHBoxLayout()
        p_row1.setSpacing(4)
        for text, tip, fn in (
            ("↺", "Rotate Left 90°", lambda: self._rotate_selected(90)),
            ("↻", "Rotate Right 90°", lambda: self._rotate_selected(-90)),
            ("⇅", "Rotate 180°", lambda: self._rotate_selected(180)),
            ("↑", "Move Page Up", lambda: self._move_selected(-1)),
            ("↓", "Move Page Down", lambda: self._move_selected(1)),
        ):
            b = QToolButton()
            b.setText(text)
            b.setToolTip(tip)
            b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            b.clicked.connect(fn)
            p_row1.addWidget(b)
        tp_lay.addLayout(p_row1)

        p_row2 = QHBoxLayout()
        p_row2.setSpacing(6)
        del_btn = QPushButton("Delete")
        del_btn.clicked.connect(self._delete_selected)
        clr_btn = QPushButton("Clear All")
        clr_btn.clicked.connect(self._clear_pages)
        p_row2.addWidget(del_btn, 1)
        p_row2.addWidget(clr_btn, 1)
        tp_lay.addLayout(p_row2)

        splitter.addWidget(thumb_panel)

        # === Pane 3: Live Continuous HUD + Smooth Zoom Document Viewport ===
        viewer_container = QWidget()
        vc_lay = QVBoxLayout(viewer_container)
        vc_lay.setContentsMargins(0, 0, 0, 0)
        vc_lay.setSpacing(0)

        # Live Continuous Scan Banner (hidden when idle)
        self.cont_banner = QFrame()
        self.cont_banner.setObjectName("ContinuousBanner")
        cb_lay = QHBoxLayout(self.cont_banner)
        cb_lay.setContentsMargins(14, 10, 14, 10)
        cb_lay.setSpacing(12)

        cb_left = QVBoxLayout()
        cb_left.setSpacing(4)
        self.cont_status_lbl = QLabel("Continuous Scan Active — Waiting for next page...")
        self.cont_status_lbl.setStyleSheet("color: #ECFDF5; font-weight: 700; font-size: 13px;")
        self.cont_progress = QProgressBar()
        self.cont_progress.setRange(0, int(DEFAULT_IDLE_TIMEOUT_S * 10))
        self.cont_progress.setValue(int(DEFAULT_IDLE_TIMEOUT_S * 10))
        self.cont_progress.setTextVisible(False)
        cb_left.addWidget(self.cont_status_lbl)
        cb_left.addWidget(self.cont_progress)

        self.banner_stop_btn = QPushButton("Stop Continuous Scan")
        self.banner_stop_btn.setObjectName("StopBtn")
        self.banner_stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.banner_stop_btn.clicked.connect(self._stop_scan)

        cb_lay.addLayout(cb_left, 1)
        cb_lay.addWidget(self.banner_stop_btn)
        self.cont_banner.hide()

        banner_wrap = QWidget()
        bw_lay = QVBoxLayout(banner_wrap)
        bw_lay.setContentsMargins(12, 10, 12, 0)
        bw_lay.addWidget(self.cont_banner)
        vc_lay.addWidget(banner_wrap)

        # Smooth Graphics Viewer
        self.viewer = SmoothDocumentView()
        self.viewer.zoomChanged.connect(self._on_viewer_zoom_changed)
        vc_lay.addWidget(self.viewer, 1)

        # Bottom Zoom & Info Bar
        zoom_bar = QFrame()
        zoom_bar.setObjectName("ZoomBar")
        zoom_bar.setFixedHeight(48)
        zb_lay = QHBoxLayout(zoom_bar)
        zb_lay.setContentsMargins(14, 0, 14, 0)
        zb_lay.setSpacing(8)

        self.page_info_lbl = QLabel("Ready — Wheel to zoom, drag to pan, double-click to toggle 100%")
        self.page_info_lbl.setObjectName("MutedLabel")
        zb_lay.addWidget(self.page_info_lbl, 1)

        fit_btn = QPushButton("Fit Page")
        fit_btn.clicked.connect(self.viewer.fit_page)
        fitw_btn = QPushButton("Fit Width")
        fitw_btn.clicked.connect(self.viewer.fit_width)
        z100_btn = QPushButton("100%")
        z100_btn.clicked.connect(self.viewer.zoom_actual_size)

        zout_btn = QToolButton()
        zout_btn.setText("−")
        zout_btn.setFixedWidth(30)
        zout_btn.clicked.connect(lambda: self.viewer.zoom_step(1 / 1.25))

        self.zoom_slider = QSlider(Qt.Orientation.Horizontal)
        self.zoom_slider.setRange(10, 400)
        self.zoom_slider.setValue(100)
        self.zoom_slider.setFixedWidth(130)
        self.zoom_slider.valueChanged.connect(self._on_zoom_slider_moved)

        zin_btn = QToolButton()
        zin_btn.setText("+")
        zin_btn.setFixedWidth(30)
        zin_btn.clicked.connect(lambda: self.viewer.zoom_step(1.25))

        self.zoom_pct_lbl = QLabel("100%")
        self.zoom_pct_lbl.setFixedWidth(44)
        self.zoom_pct_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        for w in (fit_btn, fitw_btn, z100_btn, zout_btn, self.zoom_slider, zin_btn, self.zoom_pct_lbl):
            zb_lay.addWidget(w)

        vc_lay.addWidget(zoom_bar)
        splitter.addWidget(viewer_container)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 0)
        splitter.setStretchFactor(2, 1)

    def _make_card(self, title: str) -> QFrame:
        card = QFrame()
        card.setObjectName("Card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 12)
        lay.setSpacing(8)
        hdr = QLabel(title)
        hdr.setObjectName("SectionTitle")
        lay.addWidget(hdr)
        return card

    def _muted_label(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("MutedLabel")
        return lbl

    def _apply_theme(self) -> None:
        self.setStyleSheet(_build_stylesheet(self.dark_theme))
        self.theme_btn.setText("Light Mode" if self.dark_theme else "Dark Mode")

    def _toggle_theme(self) -> None:
        self.dark_theme = not self.dark_theme
        self._apply_theme()
        self._persist_preferences()

    def _install_shortcuts(self) -> None:
        QShortcut(QKeySequence("Ctrl++"), self, activated=lambda: self.viewer.zoom_step(1.25))
        QShortcut(QKeySequence("Ctrl+="), self, activated=lambda: self.viewer.zoom_step(1.25))
        QShortcut(QKeySequence("Ctrl+-"), self, activated=lambda: self.viewer.zoom_step(1 / 1.25))
        QShortcut(QKeySequence("Ctrl+0"), self, activated=self.viewer.fit_page)
        QShortcut(QKeySequence("Ctrl+1"), self, activated=self.viewer.zoom_actual_size)
        QShortcut(QKeySequence("Escape"), self, activated=self._stop_scan)
        QShortcut(QKeySequence("Delete"), self, activated=self._delete_selected)

    def _restore_preferences(self) -> None:
        s = self.settings
        if "output_dir" in s and s["output_dir"]:
            self.output_dir_edit.setText(str(s["output_dir"]))
        if "prefix" in s:
            self.prefix_edit.setText(str(s["prefix"]))
        if "format" in s:
            idx = self.format_combo.findData(s["format"])
            if idx >= 0:
                self.format_combo.setCurrentIndex(idx)
        if "dpi" in s:
            idx = self.dpi_combo.findData(int(s["dpi"]))
            if idx >= 0:
                self.dpi_combo.setCurrentIndex(idx)
        if "mode" in s:
            idx = self.mode_combo.findData(s["mode"])
            if idx >= 0:
                self.mode_combo.setCurrentIndex(idx)
        self.duplex_chk.setChecked(bool(s.get("duplex", False)))
        self.autocrop_chk.setChecked(bool(s.get("auto_crop", True)))
        self.deskew_chk.setChecked(bool(s.get("deskew", False)))
        self.skip_blank_chk.setChecked(bool(s.get("skip_blank", False)))
        self.rotate180_chk.setChecked(bool(s.get("rotate_180", True)))
        self.autosave_chk.setChecked(bool(s.get("auto_save", False)))

    def _persist_preferences(self) -> None:
        _save_settings(
            {
                "dark_theme": self.dark_theme,
                "output_dir": self.output_dir_edit.text(),
                "prefix": self.prefix_edit.text(),
                "format": self.format_combo.currentData(),
                "dpi": self.dpi_combo.currentData(),
                "mode": self.mode_combo.currentData(),
                "duplex": self.duplex_chk.isChecked(),
                "auto_crop": self.autocrop_chk.isChecked(),
                "deskew": self.deskew_chk.isChecked(),
                "skip_blank": self.skip_blank_chk.isChecked(),
                "rotate_180": self.rotate180_chk.isChecked(),
                "auto_save": self.autosave_chk.isChecked(),
            }
        )

    # ------------------------------------------------------------------ Zoom sync

    def _on_viewer_zoom_changed(self, ratio: float) -> None:
        pct = int(round(ratio * 100))
        self.zoom_pct_lbl.setText(f"{pct}%")
        self._syncing_slider = True
        self.zoom_slider.setValue(max(self.zoom_slider.minimum(), min(self.zoom_slider.maximum(), pct)))
        self._syncing_slider = False

    def _on_zoom_slider_moved(self, val: int) -> None:
        if self._syncing_slider or not self.viewer.has_image():
            return
        self.viewer.smooth_zoom_to(val / 100.0, anchor_under_mouse=False)

    # ------------------------------------------------------------------ Scanner threads

    def _connect_async(self) -> None:
        if self._scanning:
            return
        self._set_pill(self.conn_pill, "Connecting...", "PillWarn")
        threading.Thread(target=self._connect_worker, daemon=True).start()

    def _connect_worker(self) -> None:
        with self._scanner_lock:
            try:
                if self.scanner is not None:
                    try:
                        doc = self.scanner.status()
                        self.signals.connected.emit(
                            self.scanner.inquiry_info, str(self.scanner.transport.mount_path), doc
                        )
                        return
                    except Exception:
                        try:
                            self.scanner.close()
                        except Exception:
                            pass
                        self.scanner = None

                sc = CanonR10Scanner(mount_path=self.mount_path)
                sc.open()
                doc = sc.status()
                self.scanner = sc
                self.signals.connected.emit(sc.inquiry_info, str(sc.transport.mount_path), doc)
            except Exception as exc:
                self.signals.disconnected.emit(str(exc).splitlines()[0])

    def _poll_feeder_async(self) -> None:
        if self._scanning or self.scanner is None:
            return
        if not self._scanner_lock.acquire(blocking=False):
            return

        def _worker():
            try:
                if self.scanner is not None and not self._scanning:
                    doc = self.scanner.status()
                    self.signals.feederStatus.emit(doc)
            except Exception:
                pass
            finally:
                self._scanner_lock.release()

        threading.Thread(target=_worker, daemon=True).start()

    def _build_scan_config(self) -> ScanConfig:
        return ScanConfig(
            dpi=int(self.dpi_combo.currentData()),
            mode=str(self.mode_combo.currentData()),
            duplex=self.duplex_chk.isChecked(),
            auto_crop=self.autocrop_chk.isChecked(),
            deskew=self.deskew_chk.isChecked(),
            skip_blank=self.skip_blank_chk.isChecked(),
            rotate_180=self.rotate180_chk.isChecked(),
            brightness=float(self.bright_slider.value()),
            contrast=float(self.contrast_slider.value()),
        )

    def _start_scan(self, continuous: bool) -> None:
        if self._scanning:
            return
        self._persist_preferences()
        self._scanning = True
        self._continuous_active = continuous
        self._session_new_pages = 0
        self._cancel_event.clear()

        self.scan_btn.setEnabled(False)
        self.continuous_btn.setEnabled(False)
        self.refresh_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.stop_btn.show()

        if continuous:
            self.cont_progress.setRange(0, int(DEFAULT_IDLE_TIMEOUT_S * 10))
            self.cont_progress.setValue(int(DEFAULT_IDLE_TIMEOUT_S * 10))
            self.cont_status_lbl.setText("Continuous Scan — Calibrating sensor...")
            self.cont_banner.show()
        else:
            self.page_info_lbl.setText("Calibrating & scanning stack...")

        cfg = self._build_scan_config()
        threading.Thread(target=self._scan_worker, args=(cfg, continuous), daemon=True).start()

    def _stop_scan(self) -> None:
        if not self._scanning:
            return
        self._cancel_event.set()
        self.stop_btn.setEnabled(False)
        self.banner_stop_btn.setEnabled(False)
        self.cont_status_lbl.setText("Stopping scan cleanly...")

    def _scan_worker(self, cfg: ScanConfig, continuous: bool) -> None:
        with self._scanner_lock:
            try:
                if self.scanner is None:
                    sc = CanonR10Scanner(mount_path=self.mount_path)
                    sc.open()
                    self.scanner = sc
                    doc = sc.status()
                    self.signals.connected.emit(sc.inquiry_info, str(sc.transport.mount_path), doc)

                def on_page(page: ScannedPage) -> None:
                    self._session_new_pages += 1
                    self.signals.pageScanned.emit(page)

                if continuous:
                    def on_status(state: str, remaining: float, count: int) -> None:
                        self.signals.continuousState.emit(state, remaining, count)

                    pages = self.scanner.scan_continuous(
                        cfg,
                        idle_timeout_s=DEFAULT_IDLE_TIMEOUT_S,
                        on_page=on_page,
                        on_status=on_status,
                        cancel_check=self._cancel_event.is_set,
                    )
                    reason = "timeout" if not self._cancel_event.is_set() else "stopped"
                    msg = f"Continuous scan {reason} — {len(pages)} page(s) captured."
                else:
                    pages = self.scanner.scan_batch(
                        cfg,
                        on_page=on_page,
                        cancel_check=self._cancel_event.is_set,
                    )
                    msg = f"Scan complete — {len(pages)} page(s) captured."

                try:
                    self.signals.feederStatus.emit(self.scanner.status())
                except Exception:
                    pass
                self.signals.scanFinished.emit(len(pages) > 0, msg)
            except NoPaperError:
                self.signals.scanError.emit(
                    "No paper detected in the feeder.\n"
                    "Insert a sheet into the Canon R10, or use 'Continuous Scan (2m Auto-Feed)' "
                    "to let the scanner wait for sheets automatically."
                )
            except CanonR10Error as exc:
                self.signals.scanError.emit(str(exc))
            except Exception as exc:
                log.exception("Scan error")
                self.signals.scanError.emit(f"Unexpected error: {exc}")

    # ------------------------------------------------------------------ Signal slots

    def _set_pill(self, label: QLabel, text: str, obj_name: str) -> None:
        label.setText(text)
        label.setObjectName(obj_name)
        label.style().unpolish(label)
        label.style().polish(label)

    def _on_connected(self, inq, mount_str: str, doc) -> None:
        ver = f"fw {inq.revision}" if inq else "ready"
        self._set_pill(self.conn_pill, f"● R10 Connected ({ver})", "PillOk")
        self.conn_pill.setToolTip(f"Mounted at {mount_str}")
        self._on_feeder_status(doc)

    def _on_disconnected(self, err: str) -> None:
        self._set_pill(self.conn_pill, "● R10 Not Found", "PillErr")
        self.conn_pill.setToolTip(err)
        self._set_pill(self.feeder_pill, "Feeder: Offline", "PillMuted")

    def _on_feeder_status(self, doc) -> None:
        if doc.is_card_slot:
            self._set_pill(self.feeder_pill, "Card Ready", "PillOk")
        elif doc.has_paper:
            self._set_pill(self.feeder_pill, "Paper Ready", "PillOk")
        else:
            self._set_pill(self.feeder_pill, "Feeder Empty", "PillMuted")

    def _on_continuous_state(self, state: str, remaining: float, count: int) -> None:
        if state == "calibrating":
            self.cont_status_lbl.setText("Continuous Scan — Calibrating sensor...")
            self.cont_progress.setRange(0, 0)  # indeterminate
        elif state == "scanning":
            self.cont_status_lbl.setText(f"Continuous Scan — Feeding & scanning... ({count} page(s) so far)")
            self.cont_progress.setRange(0, 0)
        elif state == "waiting":
            sec = int(max(0, round(remaining)))
            m, s = divmod(sec, 60)
            self.cont_progress.setRange(0, int(DEFAULT_IDLE_TIMEOUT_S * 10))
            self.cont_progress.setValue(int(remaining * 10))
            self.cont_status_lbl.setText(
                f"Anticipating next page — Insert sheet into feeder  ·  {m}:{s:02d} left  ({count} scanned)"
            )
            self._set_pill(self.feeder_pill, f"Waiting ({m}:{s:02d})", "PillWarn")
        elif state == "timeout":
            self.cont_status_lbl.setText(f"2-minute idle timeout reached ({count} page(s) scanned).")

    def _on_page_scanned(self, page: ScannedPage) -> None:
        self.pages.append(page)
        self._append_thumb_item(len(self.pages) - 1, page)
        self.thumb_list.setCurrentRow(len(self.pages) - 1)
        self._update_export_state()

    def _on_scan_finished(self, had_pages: bool, msg: str) -> None:
        self._finish_scan_controls()
        self.page_info_lbl.setText(msg)
        if had_pages and self.autosave_chk.isChecked():
            self._save_to_output_folder(silent_confirm=True)

    def _on_scan_error(self, msg: str) -> None:
        self._finish_scan_controls()
        self.page_info_lbl.setText("Scan stopped.")
        QMessageBox.warning(self, "Canon R10 Scanner", msg)

    def _finish_scan_controls(self) -> None:
        self._scanning = False
        self._continuous_active = False
        self.scan_btn.setEnabled(True)
        self.continuous_btn.setEnabled(True)
        self.refresh_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self.stop_btn.hide()
        self.banner_stop_btn.setEnabled(True)
        self.cont_banner.hide()
        self._update_export_state()

    # ------------------------------------------------------------------ Thumbnails & pages

    def _make_thumb_icon(self, image: Image.Image) -> QIcon:
        thumb = image.copy()
        thumb.thumbnail((132, 170), Image.Resampling.BILINEAR)
        return QIcon(_pil_to_qpixmap(thumb))

    def _append_thumb_item(self, idx: int, page: ScannedPage) -> None:
        item = QListWidgetItem(
            self._make_thumb_icon(page.image),
            f"Page {idx + 1} · {page.side.title()}\n{page.width_px}×{page.height_px}",
        )
        item.setTextAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.thumb_list.addItem(item)
        self.pages_title_lbl.setText(f"PAGES ({len(self.pages)})")

    def _rebuild_thumb_list(self, select_idx: Optional[int] = None) -> None:
        self.thumb_list.blockSignals(True)
        self.thumb_list.clear()
        for i, p in enumerate(self.pages):
            self._append_thumb_item(i, p)
        self.thumb_list.blockSignals(False)
        self.pages_title_lbl.setText(f"PAGES ({len(self.pages)})")
        self._update_export_state()

        if self.pages:
            idx = 0 if select_idx is None else max(0, min(select_idx, len(self.pages) - 1))
            self.thumb_list.setCurrentRow(idx)
            self._on_page_selected(idx)
        else:
            self.selected_index = None
            self.viewer.clear_image()
            self.page_info_lbl.setText("No pages in document.")

    def _on_page_selected(self, row: int) -> None:
        if 0 <= row < len(self.pages):
            self.selected_index = row
            p = self.pages[row]
            self.viewer.set_pil_image(p.image, preserve_zoom=False)
            self.page_info_lbl.setText(
                f"Page {row + 1} of {len(self.pages)}  ·  {p.side.title()}  ·  "
                f"{p.width_px}×{p.height_px} px @ {p.dpi} DPI ({p.mode})"
            )
        else:
            self.selected_index = None
            self.viewer.clear_image()

    def _rotate_selected(self, angle: int) -> None:
        if self.selected_index is None or not (0 <= self.selected_index < len(self.pages)):
            return
        p = self.pages[self.selected_index]
        rotated = p.image.rotate(angle, expand=True)
        self.pages[self.selected_index] = ScannedPage(
            sheet_index=p.sheet_index, side=p.side, dpi=p.dpi, mode=p.mode, image=rotated
        )
        self._rebuild_thumb_list(select_idx=self.selected_index)

    def _move_selected(self, delta: int) -> None:
        if self.selected_index is None:
            return
        new_idx = self.selected_index + delta
        if 0 <= new_idx < len(self.pages):
            self.pages[self.selected_index], self.pages[new_idx] = (
                self.pages[new_idx],
                self.pages[self.selected_index],
            )
            self._rebuild_thumb_list(select_idx=new_idx)

    def _delete_selected(self) -> None:
        if self.selected_index is None or not (0 <= self.selected_index < len(self.pages)):
            return
        idx = self.selected_index
        self.pages.pop(idx)
        self._rebuild_thumb_list(select_idx=idx)

    def _clear_pages(self) -> None:
        if not self.pages:
            return
        ans = QMessageBox.question(
            self,
            "Clear All Pages",
            f"Remove all {len(self.pages)} scanned page(s) from the workspace?",
        )
        if ans == QMessageBox.StandardButton.Yes:
            self.pages.clear()
            self._rebuild_thumb_list()

    def _update_export_state(self) -> None:
        has = len(self.pages) > 0
        self.save_folder_btn.setEnabled(has)
        self.save_as_btn.setEnabled(has)

    # ------------------------------------------------------------------ Output folder & export

    def _choose_output_folder(self) -> None:
        current = self.output_dir_edit.text() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "Select Output Folder", current)
        if chosen:
            self.output_dir_edit.setText(chosen)
            self._persist_preferences()

    def _open_output_folder(self) -> None:
        out_dir = Path(self.output_dir_edit.text() or str(_default_output_dir()))
        out_dir.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(out_dir)))

    def _next_output_path(self) -> Path:
        out_dir = Path(self.output_dir_edit.text() or str(_default_output_dir()))
        out_dir.mkdir(parents=True, exist_ok=True)
        raw_prefix = (self.prefix_edit.text() or "Scan").strip()
        safe_prefix = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in raw_prefix) or "Scan"
        ext = str(self.format_combo.currentData() or ".pdf")
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        candidate = out_dir / f"{safe_prefix}_{stamp}{ext}"
        counter = 1
        while candidate.exists():
            candidate = out_dir / f"{safe_prefix}_{stamp}_{counter}{ext}"
            counter += 1
        return candidate

    def _save_to_output_folder(self, silent_confirm: bool = False) -> None:
        if not self.pages:
            return
        self._persist_preferences()
        try:
            target = self._next_output_path()
            written = save_pages([p.image for p in self.pages], target, dpi=self.pages[0].dpi)
            summary = f"Saved {len(self.pages)} page(s) → {written[0]}"
            self.page_info_lbl.setText(summary)
            if not silent_confirm:
                QMessageBox.information(
                    self,
                    "Saved Successfully",
                    f"Saved {len(self.pages)} page(s) to:\n\n" + "\n".join(str(p) for p in written[:6]),
                )
        except Exception as exc:
            QMessageBox.critical(self, "Save Failed", str(exc))

    def _save_as_dialog(self) -> None:
        if not self.pages:
            return
        start_dir = self.output_dir_edit.text() or str(_default_output_dir())
        Path(start_dir).mkdir(parents=True, exist_ok=True)
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save Scanned Document",
            str(Path(start_dir) / f"{self.prefix_edit.text() or 'Scan'}.pdf"),
            "PDF Document (*.pdf);;PNG Images (*.png);;JPEG Images (*.jpg *.jpeg);;TIFF Document (*.tiff *.tif)",
        )
        if not path:
            return
        try:
            written = save_pages([p.image for p in self.pages], path, dpi=self.pages[0].dpi)
            self.page_info_lbl.setText(f"Saved {len(self.pages)} page(s) → {written[0]}")
            QMessageBox.information(
                self,
                "Saved Successfully",
                f"Saved {len(self.pages)} page(s) to:\n\n" + "\n".join(str(p) for p in written[:6]),
            )
        except Exception as exc:
            QMessageBox.critical(self, "Save Failed", str(exc))

    def closeEvent(self, event) -> None:
        self._cancel_event.set()
        self._poll_timer.stop()
        self._persist_preferences()
        if self.scanner is not None:
            try:
                self.scanner.close()
            except Exception:
                pass
        super().closeEvent(event)


def run_qt_app(mount_path: Optional[str] = None, self_test: bool = False) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("Canon imageFORMULA R10 Studio")
    app.setApplicationVersion(__version__)
    app.setOrganizationName("CanonR10Linux")

    win = CanonR10Window(mount_path=mount_path)
    if self_test:
        # Headless smoke test for CI / multi-Ubuntu container verification
        sample = Image.new("RGB", (600, 800), (245, 245, 245))
        win._on_page_scanned(ScannedPage(sheet_index=1, side="front", dpi=300, mode="color", image=sample))
        win.viewer.zoom_step(1.25)
        win.viewer.fit_page()
        win.close()
        return 0

    win.show()
    return app.exec()


def main() -> int:
    import argparse

    p = argparse.ArgumentParser(prog="r10gui", description="Sleek Qt6 Studio for Canon imageFORMULA R10.")
    p.add_argument("--mount", default=None, help="Explicit ONTOUCHLITE mount path.")
    p.add_argument("--self-test", action="store_true", help="Run headless UI self-test and exit.")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING)
    return run_qt_app(mount_path=args.mount, self_test=args.self_test)


if __name__ == "__main__":
    raise SystemExit(main())
