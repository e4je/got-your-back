"""Presentation primitives shared by the GYB desktop pages."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from PySide6.QtCore import QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QFrame, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QSizePolicy, QSpinBox, QStyle, QStyleOptionComboBox,
    QStyleOptionSpinBox, QTableView, QVBoxLayout, QWidget,
)

CANVAS = "#F5F7FA"
SURFACE = "#FFFFFF"
NAVY = "#122E4A"
BLUE = "#0F6CBD"
HOVER = "#115EA3"
PRESSED = "#0F548C"
TINT = "#EAF2FA"
TEXT = "#1B2A3A"
MUTED = "#5A6B7D"
SUBTLE = "#8494A7"
BORDER = "#DFE6EE"
OUTLINE = "#CBD6E2"
SUCCESS = "#107C41"
WARNING = "#B7791F"
DANGER = "#C42B1C"
# Darker amber keeps small warning text legible against the yellow surface.
AMBER_TEXT = "#865614"
TONES = {
    "info": (BLUE, TINT),
    "ok": (SUCCESS, "#E6F4EA"),
    "warn": (AMBER_TEXT, "#FFF4D6"),
    "bad": (DANGER, "#FDECEA"),
}
FONTS = ["Microsoft YaHei UI", "Microsoft YaHei", "Noto Sans CJK SC", "PingFang SC", "sans-serif"]

# Original single-stroke icons on a 24-unit grid. No filenames or system fonts
# are involved, including when the application is launched from a frozen build.
_PATHS = {
    "brand": "M3 6l9 7 9-7M12 19H4q-2 0-2-2V7q0-2 2-2h16q2 0 2 2v5M15 17l2.5 2.5L22 15",
    "mail": "M4 5h16q2 0 2 2v10q0 2-2 2H4q-2 0-2-2V7q0-2 2-2ZM3 7l9 6 9-6",
    "users": "M3 20v-1a6 5 0 0 1 6-5 6 5 0 0 1 6 5v1M13 7.5a4 4 0 1 1-8 0 4 4 0 1 1 8 0M16 4a4 4 0 0 1 0 7.5M17 14a5 5 0 0 1 4 5v1",
    "layers": "M2 7l10-5 10 5-10 5ZM2 12l10 5 10-5M2 17l10 5 10-5",
    "shield": "M12 2q4 3 9 3v6q0 7-9 11-9-4-9-11V5q5 0 9-3ZM8 12l3 3 5-6",
    "settings": "M3 5h4m5 0h9M3 12h11m5 0h2M3 19h4m5 0h9M12 5a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0M19 12a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0M12 19a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0",
    "terminal": "M4 4h16q2 0 2 2v12q0 2-2 2H4q-2 0-2-2V6q0-2 2-2ZM6 9l3 3-3 3m6 0h5",
    "folder": "M2 7q0-2 2-2h5l2 2h9q2 0 2 2v9q0 2-2 2H4q-2 0-2-2ZM3 10h18",
    "disk": "M3 14l2-9q.3-1 2-1h10q1.7 0 2 1l2 9M5 13h14q2 0 2 2v3q0 2-2 2H5q-2 0-2-2v-3q0-2 2-2ZM7 16.5h.2m3 0h.2",
    "list": "M9 6h12M9 12h12M9 18h12M3 6h1M3 12h1M3 18h1",
    "download": "M12 3v12m-5-5 5 5 5-5M3 15v4q0 2 2 2h14q2 0 2-2v-4",
    "upload": "M12 15V3m-5 5 5-5 5 5M3 15v4q0 2 2 2h14q2 0 2-2v-4",
    "paste": "M9 5H6Q4 5 4 7v13q0 2 2 2h12q2 0 2-2V7q0-2-2-2h-3M9 3h6v4H9ZM9 12h6m-6 4h4",
    "refresh": "M3 11a9 9 0 0 1 16-5l2 2M21 3v5h-5M21 13A9 9 0 0 1 5 18l-2-2M3 21v-5h5",
    "clock": "M21.5 12a9.5 9.5 0 1 1-19 0 9.5 9.5 0 1 1 19 0ZM12 6v6l4 2",
    "activity": "M2 12h5l3-9 4 18 3-9h5",
    "chart": "M4 20h16M6 16v-5m6 5V4m6 12V8",
    "gauge": "M4 18a10 10 0 1 1 16 0ZM12 14l5-6M5 12h1m6-7v1m6 6h1",
    "check": "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0ZM7.5 12l3 3 6-6",
    "info": "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0ZM12 11v5m0-9v.3",
    "error": "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0ZM12 7v6m0 3v.3",
    "warning": "M10.5 4q1.5-2.6 3 0l8.3 14.4Q23 21 20 21H4q-3 0-1.8-2.6ZM12 9v5m0 3v.2",
    "search": "M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0ZM15 15l6 6",
    "filter": "M3 4h18l-7 8v7l-4 2v-9Z",
    "close": "M6 6l12 12M6 18 18 6",
    "plus": "M5 12h14M12 5v14",
    "play": "M6 4l14 8-14 8Z",
    "pause": "M8 5v14M16 5v14",
    "save": "M5 3h12l4 4v12q0 2-2 2H5q-2 0-2-2V5q0-2 2-2ZM8 3v6h8V3M7 21v-7h10v7",
    "trash": "M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7M14 10v7",
    "network": "M15 5a3 3 0 1 1-6 0 3 3 0 1 1 6 0ZM12 8v4m-7 4v-4h14v4M2 16h6v5H2ZM16 16h6v5h-6Z",
}


def pixmap(name: str, color: str, size: int, gap: int = 0) -> QPixmap:
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
           f'<path d="{_PATHS[name]}" stroke="{color}" stroke-width="1.8" '
           'fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>')
    pixmap = QPixmap((size + gap) * 3, size * 3)
    pixmap.fill(Qt.transparent)
    pixmap.setDevicePixelRatio(3)
    painter = QPainter(pixmap)
    QSvgRenderer(svg.encode()).render(painter, QRectF(0, 0, size, size))
    painter.end()
    return pixmap


def icon(name: str, color: str = BLUE) -> QIcon:
    result = QIcon(pixmap(name, color, 20))
    result.addPixmap(pixmap(name, SUBTLE, 20), QIcon.Disabled)
    return result


def nav_icon(name: str) -> QIcon:
    result = QIcon(pixmap(name, "#C5D9EB", 20, gap=8))
    result.addPixmap(pixmap(name, BLUE, 20, gap=8), QIcon.Normal, QIcon.On)
    return result


# MailVault brand mark: gradient folded-band "M" (modern option 1, chosen
# 2026-12-27). The SVG ships as a bundled data file in the frozen build
# (sys._MEIPASS/assets/...) and lives in ./assets in a source checkout.
# assets/mailvault.ico is generated from the same SVG for the exe icon.
BRAND_ICON_SVG = "mailvault-icon-modern-1.svg"


def _brand_svg_path() -> Path | None:
    roots = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    roots.append(Path(__file__).resolve().parent)
    roots.append(Path(os.getcwd()))
    for root in roots:
        candidate = root / "assets" / BRAND_ICON_SVG
        if candidate.is_file():
            return candidate
    return None


def brand_pixmap(size: int) -> QPixmap:
    path = _brand_svg_path()
    if path is not None:
        renderer = QSvgRenderer(str(path))
        if renderer.isValid():
            image = QPixmap(size * 3, size * 3)
            image.fill(Qt.transparent)
            image.setDevicePixelRatio(3)
            painter = QPainter(image)
            renderer.render(painter, QRectF(0, 0, size, size))
            painter.end()
            return image
    # Asset missing (stripped checkout): fall back to the stroke glyph so
    # the window still gets a mark instead of a blank icon.
    return pixmap("brand", SURFACE, size)


def brand_icon() -> QIcon:
    result = QIcon()
    for size in (16, 24, 32, 48, 64, 128, 256):
        result.addPixmap(brand_pixmap(size))
    return result


def brand_label(size: int = 40) -> QLabel:
    image = QLabel()
    image.setPixmap(brand_pixmap(size))
    image.setAlignment(Qt.AlignCenter)
    image.setFixedSize(size, size)
    return image


def _chevron(widget, option, control, part, *, up=False, enabled=True):
    # QSS replaces the native button face. Use Qt's own hit rectangle for
    # the glyph so mouse, keyboard and accessibility behaviour stay native.
    rect = widget.style().subControlRect(control, option, part, widget)
    color = MUTED if widget.isEnabled() and enabled else SUBTLE
    painter = QPainter(widget)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.translate(rect.center())
    painter.setPen(QPen(QColor(color), 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    y = -2 if up else 2
    painter.drawPolyline([QPointF(-4, -y), QPointF(0, y), QPointF(4, -y)])
    painter.end()


class ComboBox(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        opt = QStyleOptionComboBox()
        self.initStyleOption(opt)
        _chevron(self, opt, QStyle.CC_ComboBox, QStyle.SC_ComboBoxArrow)


class SpinBox(QSpinBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        opt = QStyleOptionSpinBox()
        self.initStyleOption(opt)
        _chevron(self, opt, QStyle.CC_SpinBox, QStyle.SC_SpinBoxUp, up=True,
                  enabled=opt.stepEnabled & self.StepEnabledFlag.StepUpEnabled)
        _chevron(self, opt, QStyle.CC_SpinBox, QStyle.SC_SpinBoxDown,
                  enabled=opt.stepEnabled & self.StepEnabledFlag.StepDownEnabled)


class WrappedLabel(QLabel):
    """Keep unbroken paths and service-account names inside their card."""

    def __init__(self, text: str = "", role: str = "hint"):
        super().__init__()
        self.setTextFormat(Qt.PlainText)
        self.setWordWrap(True)
        self.setProperty("class", role)
        self.setText(text)

    def minimumSizeHint(self):
        return QSize(0, super().minimumSizeHint().height())

    def heightForWidth(self, width):
        if 0 < width < super().minimumSizeHint().width():
            return self.fontMetrics().boundingRect(
                QRect(0, 0, width, 0), Qt.TextWrapAnywhere, self.text()).height()
        return super().heightForWidth(width)

    def paintEvent(self, event):
        if self.width() >= super().minimumSizeHint().width():
            return super().paintEvent(event)
        painter = QPainter(self)
        painter.setPen(self.palette().windowText().color())
        painter.drawText(self.contentsRect(), Qt.TextWrapAnywhere | Qt.AlignVCenter, self.text())
        painter.end()


def rule(sidebar: bool = False) -> QFrame:
    line = QFrame()
    line.setProperty("class", "sideRule" if sidebar else "rule")
    line.setFixedHeight(1)
    return line


def icon_label(name: str, color: str = BLUE, size: int = 18) -> QLabel:
    image = QLabel()
    image.setPixmap(pixmap(name, color, size))
    image.setAlignment(Qt.AlignCenter)
    return image


class Banner(QFrame):
    """An icon and readable message with the same semantic state."""

    def __init__(self, name: str, state: str, text: str = ""):
        super().__init__()
        self.setObjectName(name)
        self.setProperty("class", "banner")
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(16, 12, 16, 12)
        self.row.setSpacing(12)
        self.symbol = QLabel()
        self.message = WrappedLabel(text, "message")
        self.row.addWidget(self.symbol)
        self.row.addWidget(self.message, 1)
        self.set_state(state)

    def set_state(self, state: str) -> None:
        if self.property("state") == state:
            return
        set_state(self, state)
        set_state(self.message, state)
        glyph = {"info": "info", "ok": "check", "warn": "warning", "bad": "error"}[state]
        self.symbol.setPixmap(pixmap(glyph, TONES[state][0], 18))


def _style_property(widget: QWidget, name: str, value) -> None:
    if widget.property(name) != value:
        widget.setProperty(name, value)
        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()


def set_state(widget: QWidget, state: str) -> None:
    _style_property(widget, "state", state)


def set_metric(value: QLabel, text: str) -> None:
    """Allow a long duration or counter to fit without widening the page."""
    _style_property(value, "compact", len(text) > 9)
    value.setText(text)


def label(text: str, role: str) -> QLabel:
    widget = QLabel(text)
    widget.setTextFormat(Qt.PlainText)
    widget.setProperty("class", role)
    return widget


def button(text: str, role: str = "", icon: str | None = None) -> QPushButton:
    widget = QPushButton(text)
    widget.setObjectName(role)
    widget.setCursor(Qt.PointingHandCursor)
    if icon:
        color = {"primary": SURFACE, "danger": DANGER, "ghost": BLUE}.get(role, MUTED)
        symbol = QIcon(pixmap(icon, color, 16))
        symbol.addPixmap(pixmap(icon, SUBTLE, 16), QIcon.Disabled)
        widget.setIcon(symbol)
        widget.setIconSize(QSize(16, 16))
    return widget


def page_layout(page: QWidget) -> QVBoxLayout:
    """Scroll each page independently without changing its stack identity."""
    outer = QVBoxLayout(page)
    outer.setContentsMargins(0, 0, 0, 0)
    scroll = QScrollArea()
    scroll.setObjectName("pageScroll")
    scroll.setFrameShape(QFrame.NoFrame)
    scroll.setWidgetResizable(True)
    outer.addWidget(scroll)
    body = QWidget()
    body.setObjectName("pageBody")
    layout = QVBoxLayout(body)
    layout.setContentsMargins(20, 24, 20, 24)
    layout.setSpacing(16)
    scroll.setWidget(body)
    return layout


def page_heading(title: str, description: str, *buttons: QWidget) -> QHBoxLayout:
    row = QHBoxLayout()
    row.setSpacing(8)
    headings = QVBoxLayout()
    headings.setSpacing(2)
    headings.addWidget(label(title, "pageTitle"))
    subtitle = label(description, "hint")
    subtitle.setWordWrap(True)
    headings.addWidget(subtitle)
    row.addLayout(headings, 1)
    for action in buttons:
        row.addWidget(action, 0, Qt.AlignVCenter)
    return row


def card(title: str | None = None, icon: str | None = None) -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setProperty("class", "card")
    body = QVBoxLayout(frame)
    body.setContentsMargins(20, 20, 20, 20)
    body.setSpacing(12)
    if title:
        row = QHBoxLayout()
        row.setSpacing(8)
        if icon:
            row.addWidget(icon_label(icon))
        row.addWidget(label(title, "cardTitle"), 1)
        body.addLayout(row)
    return frame, body


def metric(title: str, icon: str, tone: str = "") -> tuple[QFrame, QLabel]:
    frame, layout = card()
    layout.setContentsMargins(16, 12, 16, 12)
    layout.setSpacing(4)
    heading = QHBoxLayout()
    title_label = label(title, "statLabel")
    title_label.setMinimumWidth(0)
    title_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    heading.addWidget(title_label, 1)
    heading.addWidget(icon_label(icon, TONES[tone][0] if tone else SUBTLE, 16))
    layout.addLayout(heading)
    value = label("—", "statValue")
    value.setMinimumWidth(0)
    value.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    frame.setMinimumWidth(0)
    value.setProperty("state", tone)
    layout.addWidget(value)
    return frame, value


def empty_state(icon: str, text: str, button: QPushButton) -> QFrame:
    frame = QFrame()
    frame.setProperty("class", "emptyState")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(12, 16, 12, 16)
    layout.setSpacing(8)
    layout.addStretch()
    layout.addWidget(icon_label(icon, SUBTLE, 32), 0, Qt.AlignCenter)
    caption = label(text, "emptyText")
    caption.setAlignment(Qt.AlignCenter)
    caption.setWordWrap(True)
    layout.addWidget(caption)
    layout.addWidget(button, 0, Qt.AlignCenter)
    layout.addStretch()
    return frame


def setup_table(table: QTableView) -> None:
    table.setShowGrid(False)
    table.setAlternatingRowColors(True)
    table.setMouseTracking(True)
    table.setSelectionBehavior(QAbstractItemView.SelectRows)
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
    table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
    table.verticalHeader().hide()
    table.verticalHeader().setDefaultSectionSize(36)
    table.horizontalHeader().setMinimumHeight(36)


QSS = f"""
* {{ font-family: {', '.join(f'"{font}"' for font in FONTS)}; font-size: 14px; color: {TEXT}; }}
QMainWindow, QWidget#root, QWidget#pageBody, QScrollArea#pageScroll {{ background: {CANVAS}; }}
QDialog, QMessageBox {{ background: {SURFACE}; }}
QFrame#header {{ background: {SURFACE}; border-bottom: 1px solid {BORDER}; }}
QLabel#appTitle {{ font-size: 20px; font-weight: 600; }}
QLabel#appSubtitle, QLabel.hint, QLabel.statLabel, QStatusBar {{ color: {MUTED}; font-size: 12px; }}
QStatusBar {{ background: {SURFACE}; border-top: 1px solid {BORDER}; }}
QLabel#versionChip {{ color: {MUTED}; font-size: 12px; }}
QLabel#authPill {{ background: {TINT}; color: {BLUE}; border-radius: 13px;
    font-size: 12px; font-weight: 600; padding: 4px 12px; min-height: 18px; }}
QFrame#sidebar {{ background: {NAVY}; }}
QLabel#logo {{ background: transparent; }}
QLabel#brandName {{ color: white; font-size: 17px; font-weight: 600; }}
QLabel#brandSubtitle, QLabel#sidebarFoot {{ color: #A6BDD3; font-size: 12px; }}
QLabel.navGroup {{ color: #99B4CE; font-size: 12px; font-weight: 600; padding: 14px 12px 4px; }}
QLabel.footTitle {{ color: #D4E2EF; font-size: 13px; font-weight: 600; }}
QFrame.sideRule {{ background: #2C4863; }}
QFrame.rule {{ background: {BORDER}; }}
QFrame.card {{ background: {SURFACE}; border: 1px solid {BORDER}; border-radius: 10px; }}
QFrame.inset, QFrame.emptyState {{ background: {CANVAS}; border-radius: 8px; }}
QLabel.emptyText {{ font-size: 13px; color: {MUTED}; }}
QLabel.pageTitle {{ font-size: 18px; font-weight: 600; }}
QLabel.cardTitle {{ font-size: 15px; font-weight: 600; }}
QLabel.fieldLabel, QLabel#quotaValue {{ font-size: 13px; font-weight: 600; }}
QLabel.statValue {{ font-size: 26px; font-weight: 600; }}
QLabel.statValue[compact="true"] {{ font-size: 18px; min-height: 36px; }}
QLabel.progressValue {{ font-size: 24px; font-weight: 600; }}
QLabel#percent {{ color: {BLUE}; font-size: 15px; font-weight: 600; }}
QLabel.message {{ font-size: 13px; }}
QFrame.banner {{ background: {TINT}; border-radius: 8px; }}
QLabel#wait {{ color: {AMBER_TEXT}; font-size: 13px; font-weight: 600; }}

QPushButton {{ background: {SURFACE}; border: 1px solid {OUTLINE}; border-radius: 6px;
    padding: 5px 14px; min-height: 22px; font-size: 13px; }}
QPushButton:hover {{ background: #F6FAFF; border-color: {BLUE}; color: {HOVER}; }}
QPushButton:pressed {{ background: {TINT}; color: {PRESSED}; }}
QPushButton#primary {{ color: white; background: {BLUE}; border-color: {BLUE}; font-weight: 600; }}
QPushButton#primary:hover {{ background: {HOVER}; border-color: {HOVER}; }}
QPushButton#primary:pressed {{ background: {PRESSED}; border-color: {PRESSED}; }}
QPushButton#ghost {{ color: {BLUE}; border-color: transparent; background: transparent; padding: 5px 8px; }}
QPushButton#ghost:hover {{ background: {TINT}; color: {HOVER}; }}
QPushButton#ghost:pressed {{ background: #D8E9FB; }}
QPushButton#danger {{ border-color: #E8A9A2; color: {DANGER}; }}
QPushButton#danger:hover {{ background: #FDECEA; border-color: {DANGER}; }}
QPushButton#danger:pressed {{ background: #FADBD7; }}
QPushButton:focus, QPushButton#ghost:focus, QPushButton#danger:focus {{ border-color: {BLUE}; }}
QPushButton#primary:focus {{ border: 2px solid #003D77; padding: 4px 13px; }}
QPushButton:disabled, QPushButton#danger:disabled {{
    background: {CANVAS}; border-color: {BORDER}; color: {SUBTLE}; }}
QPushButton#ghost:disabled {{ color: {SUBTLE}; background: transparent; }}
QPushButton#primary:disabled {{ color: {MUTED}; background: #E5ECF4; border-color: {BORDER}; }}
QPushButton#nav {{ background: transparent; color: #D3E1EF; padding: 8px 14px;
    text-align: left; font-size: 14px; min-height: 24px; border-radius: 7px;
    border: 1px solid transparent; border-left: 3px solid transparent; }}
QPushButton#nav:hover {{ background: #214564; color: white; }}
QPushButton#nav:checked {{ background: {TINT}; color: {PRESSED}; font-weight: 600;
    border-left-color: #479FEA; }}
QPushButton#nav:focus {{ border-color: #6FBAFF; }}

QLineEdit, QSpinBox, QComboBox, QPlainTextEdit {{
    color: {TEXT}; background: white; border: 1px solid {OUTLINE}; border-radius: 6px;
    min-height: 22px; padding: 5px 10px; selection-background-color: {BLUE};
    selection-color: white; placeholder-text-color: {SUBTLE}; }}
QLineEdit:hover, QSpinBox:hover, QComboBox:hover {{ border-color: #94B7D7; }}
QLineEdit:focus, QSpinBox:focus, QComboBox:focus, QPlainTextEdit:focus {{
    border: 2px solid {BLUE}; padding: 4px 9px; }}
QLineEdit:disabled, QSpinBox:disabled, QComboBox:disabled {{
    background: {CANVAS}; color: {SUBTLE}; border-color: {BORDER}; }}
QSpinBox {{ max-height: 24px; }}
ComboBox::drop-down {{ width: 28px; border: none; background: transparent; }}
SpinBox::up-button, SpinBox::down-button {{ border: none; background: transparent; width: 24px; }}
SpinBox::up-button:hover, SpinBox::down-button:hover {{ background: {TINT}; border-radius: 4px; }}
QComboBox QAbstractItemView {{ color: {TEXT}; background: white; border: 1px solid {OUTLINE};
    selection-background-color: {TINT}; selection-color: {PRESSED}; }}
QCheckBox, QRadioButton {{ font-size: 13px; spacing: 8px; padding: 4px 2px;
    border: 1px solid transparent; border-radius: 5px; }}
QRadioButton {{ padding: 9px 8px; border: 1px solid {BORDER}; border-radius: 8px; font-weight: 600; }}
QRadioButton:hover {{ border-color: {BLUE}; }}
QRadioButton:checked {{ color: {PRESSED}; background: {TINT}; border-color: {BLUE}; }}
QRadioButton::indicator {{ width: 14px; height: 14px; border: 1px solid {SUBTLE};
    border-radius: 8px; background: white; }}
QRadioButton::indicator:checked {{ width: 6px; height: 6px; border: 5px solid {BLUE}; }}
QCheckBox:focus, QRadioButton:focus {{ border-color: {BLUE}; }}
QCheckBox:disabled, QRadioButton:disabled {{ color: {SUBTLE}; }}
QSlider::groove:horizontal {{ height: 5px; border-radius: 2px; background: {BORDER}; }}
QSlider::sub-page:horizontal {{ border-radius: 2px; background: {BLUE}; }}
QSlider::handle:horizontal {{ background: {SURFACE}; border: 2px solid {BLUE}; border-radius: 8px;
    width: 12px; margin: -6px 0; }}
QSlider::handle:horizontal:focus {{ background: {TINT}; border-color: {PRESSED}; }}
QProgressBar {{ border: none; background: #E5ECF4; min-height: 8px; max-height: 8px; border-radius: 4px; }}
QProgressBar::chunk {{ background: {BLUE}; border-radius: 4px; }}
QProgressBar[state="ok"]::chunk {{ background: {SUCCESS}; }}
QProgressBar[state="warn"]::chunk {{ background: {WARNING}; }}
QProgressBar[state="bad"]::chunk {{ background: {DANGER}; }}

QTableView {{ background: white; alternate-background-color: #F9FBFD;
    border: 1px solid {BORDER}; border-radius: 6px; selection-background-color: {TINT};
    selection-color: {PRESSED}; }}
QHeaderView::section {{ background: {CANVAS}; color: {MUTED}; font-size: 13px;
    font-weight: 600; padding: 6px 8px; border: none; border-bottom: 1px solid {BORDER}; }}
QTableView::item {{ padding: 0 8px; border-bottom: 1px solid #EFF3F7; }}
QTableView::item:hover {{ background: #F0F6FD; }}
QTableView::item:selected {{ color: {PRESSED}; background: #DBEBFB; }}
QTableView:focus {{ border-color: {BLUE}; }}
QPlainTextEdit#log {{ background: #102337; color: #DBE7F5; border: 1px solid #102337;
    border-radius: 8px; padding: 14px; font-family: "Cascadia Mono", "Consolas",
    "Noto Sans Mono CJK SC", "DejaVu Sans Mono", monospace; font-size: 12px; }}
QPlainTextEdit#log:focus {{ border-color: {BLUE}; }}
QScrollBar:vertical {{ background: transparent; width: 12px; margin: 0; }}
QScrollBar:horizontal {{ background: transparent; height: 12px; margin: 0; }}
QScrollBar::handle {{ background: #B6C6D5; border: 3px solid transparent; border-radius: 6px; }}
QScrollBar::handle:vertical {{ min-height: 32px; }}
QScrollBar::handle:horizontal {{ min-width: 32px; }}
QScrollBar::handle:hover {{ background: {SUBTLE}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
"""
for state, (foreground, background) in TONES.items():
    QSS += f"""
    QLabel#authPill[state="{state}"], QFrame.banner[state="{state}"] {{
        background: {background}; color: {foreground}; }}
    QLabel.statValue[state="{state}"], QLabel.message[state="{state}"],
    QLabel.hint[state="{state}"], QLabel#percent[state="{state}"] {{ color: {foreground}; }}
    """
