"""What the Clips page is made of: a card for every clip, and the seek bar with a mark for everything that happens in it."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
import math
from pathlib import Path
import re
from typing import Callable

from PySide6.QtCore import QEvent, QMargins, QPoint, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QImageReader,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
    QPixmapCache,
    QPolygonF,
    QTextLayout,
    QTextOption,
)
from PySide6.QtWidgets import (
    QListWidget,
    QListWidgetItem,
    QSlider,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionSlider,
    QStyleOptionViewItem,
    QToolTip,
    QWidget,
)

from apex_clipper.clip_info import ClipInfo, event_label, parse_clip_name, when_text

# Both themes: rules that gui.py adds to its style sheets, and the colors of what is painted here.
DARK_RULES = """
QPushButton#ClipFilter {
    padding: 5px 10px;
}
QPushButton#ClipFilter:checked {
    background-color: #46536b;
    border-color: #8a9bb5;
    color: #ffffff;
}
QSlider::handle:horizontal:focus {
    width: 9px;
    height: 9px;
    border: 2px solid #ffffff;
}
"""
LIGHT_RULES = """
QPushButton#ClipFilter {
    padding: 5px 10px;
}
QPushButton#ClipFilter:checked {
    background-color: #475569;
    border-color: #475569;
    color: #ffffff;
}
QSlider::handle:horizontal:focus {
    width: 9px;
    height: 9px;
    border: 2px solid #1f2937;
}
"""
_DARK = {
    "muted": "#a3b0c4", "gold": "#fbbf24", "star edge": "#fbbf24", "wipe edge": "#121418", "mark": "#f1f5f9", "mark edge": "#121418",
    "tag": "#2b2212", "tag edge": "#f59e0b", "tag text": "#fcd34d",
}
_LIGHT = {
    "muted": "#526071", "gold": "#fbbf24", "star edge": "#a16207", "wipe edge": "#a16207", "mark": "#1f2937", "mark edge": "#f5f6f8",
    "tag": "#fef6e4", "tag edge": "#d97706", "tag text": "#92400e",
}

_PICTURE = QSize(128, 72)
_CARD_EDGE = QMargins(11, 12, 11, 12)  # margin, border and padding of QListWidget::item in the style sheets
_STAR_SIZE = 28  # the part of a card that reacts to a click on the star
_LTR = Qt.LayoutDirection.LeftToRight


def _colors(widget: QWidget) -> dict[str, str]:
    """Light text means the dark theme."""
    return _DARK if widget.palette().text().color().lightness() > 127 else _LIGHT


def clock_text(sec: float) -> str:
    """For example: 0:44"""
    return f"{int(sec) // 60}:{int(sec) % 60:02d}"


@dataclass(frozen=True)
class Clip:
    path: Path
    size: int
    mtime: float
    session: str  # name of its folder in the clips folder, empty if it is directly in the clips folder

    @cached_property
    def info(self) -> ClipInfo | None:
        return parse_clip_name(self.path.name)

    @cached_property
    def start(self) -> float:
        """When it was played, in seconds since 1970. For a file that the app did not name: the time of the file."""
        begin = self.info and self.info.start
        return begin.timestamp() if begin else self.mtime

    @property
    def title(self) -> str:
        return self.info.title if self.info else self.path.stem

    @property
    def when(self) -> str:
        return when_text(datetime.fromtimestamp(max(0, self.start)))  # Windows knows no local time before 1970


class ClipItem(QListWidgetItem):
    """A clip in the list, with what is painted on its card. The list is sorted by order."""

    def set_facts(self, clip: Clip, *, order: tuple, picture: str, length_sec: float, silent: bool, starred: bool) -> None:
        self.clip, self.order, self.picture, self.silent, self.starred = clip, order, picture, silent, starred
        self.length = clock_text(length_sec) if length_sec else ""
        self.setData(Qt.ItemDataRole.UserRole, str(clip.path))
        facts = (clip.title, clip.when, self.length, "No sound" if silent else "", "Starred" if starred else "")
        self.setText(", ".join(fact for fact in facts if fact))  # for screen readers
        self.setToolTip(f"{clip.path.name}\n{clip.size / (1024 * 1024):.1f} MB")
        if self.listWidget() is not None:
            self.listWidget().viewport().update()

    def __lt__(self, other: ClipItem) -> bool:
        return self.order < other.order


def _card_picture(path: str, pixel_ratio: float) -> QPixmap:
    """The picture in the size of the card. The files are much larger, so they are never kept as they are."""
    key = f"{path}@{pixel_ratio}"
    pixmap = QPixmapCache.find(key)
    if pixmap is None:
        reader = QImageReader(path)
        reader.setScaledSize(reader.size().scaled(_PICTURE * pixel_ratio, Qt.AspectRatioMode.KeepAspectRatio))
        pixmap = QPixmap.fromImageReader(reader)
        pixmap.setDevicePixelRatio(pixel_ratio)
        QPixmapCache.insert(key, pixmap)
    return pixmap


def _star_shape(center: QPointF, radius: float) -> QPolygonF:
    star = QPolygonF()
    for i in range(10):  # the five tips, and the five corners between them
        r, angle = radius * (0.45 if i % 2 else 1.0), i * math.pi / 5
        star.append(center + QPointF(r * math.sin(angle), -r * math.cos(angle)))
    return star


class _CardPainter(QStyledItemDelegate):
    def sizeHint(self, _option, _index) -> QSize:
        return _PICTURE.grownBy(_CARD_EDGE)  # the list makes it as wide as itself

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        view: ClipList = option.widget
        item: ClipItem = view.item(index.row())
        colors = _colors(view)
        frame = QStyleOptionViewItem(option)
        self.initStyleOption(frame, index)
        frame.text = ""
        view.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, frame, painter, view)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        card = option.rect.marginsRemoved(_CARD_EDGE)
        box = QRect(card.topLeft(), _PICTURE)
        star = view.star_rect(option.rect)
        words = QRect(QPoint(box.right() + 11, card.top()), QPoint(star.left() - 1, box.bottom()))

        painter.fillRect(box, QColor("#090a0d"))
        if item.picture:
            picture = _card_picture(item.picture, painter.device().devicePixelRatioF())
            size = picture.deviceIndependentSize().toSize()
            painter.drawPixmap(QStyle.alignedRect(_LTR, Qt.AlignmentFlag.AlignCenter, size, box), picture)

        font = QFont(view.font())
        font.setPixelSize(11)
        font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)
        if item.length:
            corner = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom
            self._draw_tag(painter, box.adjusted(0, 0, -3, -3), corner, item.length, "#ffffff", QColor(0, 0, 0, 200))
        if item.silent:
            corner = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom
            self._draw_tag(painter, words, corner, "No sound", colors["tag text"], QColor(colors["tag"]), colors["tag edge"])

        painter.setPen(QPen(QColor(colors["star edge"] if item.starred else colors["muted"]), 1.3))
        painter.setBrush(QColor(colors["gold"]) if item.starred else Qt.BrushStyle.NoBrush)
        painter.drawPolygon(_star_shape(QRectF(star).center(), 8.5))

        font.setPixelSize(13)
        font.setWeight(QFont.Weight.Bold)
        painter.setFont(font)
        painter.setPen(view.palette().text().color())
        y = words.top() - 2
        for line in self._two_lines(item.clip.title, font, words.width()):
            y += painter.fontMetrics().height()
            painter.drawText(words.left(), y - painter.fontMetrics().descent(), line)
        font.setPixelSize(12)
        font.setWeight(QFont.Weight.Normal)
        painter.setFont(font)
        painter.setPen(QColor(colors["muted"]))
        painter.drawText(words.left(), y + painter.fontMetrics().height(), item.clip.when)
        painter.restore()

    @staticmethod
    def _two_lines(text: str, font: QFont, width: int) -> list[str]:
        """Break it into at most two lines, and cut the second one with ... if there is more."""
        text = re.sub(r"(\d) ", "\\1\u00a0", text)  # a number stays with its word
        layout = QTextLayout(text, font)
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(option)
        layout.beginLayout()
        line = layout.createLine()
        line.setLineWidth(width)
        layout.endLayout()
        # Qt counts an emoji as two characters, Python as one.
        end = len(text.encode("utf-16-le", "surrogatepass")[: line.textLength() * 2].decode("utf-16-le", "surrogatepass"))
        first, rest = text[:end], text[end:]
        return [first, QFontMetrics(font).elidedText(rest, Qt.TextElideMode.ElideRight, width)] if rest else [first]

    @staticmethod
    def _draw_tag(
        painter: QPainter, area: QRect, corner: Qt.AlignmentFlag, text: str, color: str, back: QColor, edge: str = "transparent"
    ) -> None:
        rect = QStyle.alignedRect(_LTR, corner, QSize(painter.fontMetrics().horizontalAdvance(text) + 10, 16), area)
        painter.setPen(QColor(edge))
        painter.setBrush(back)
        painter.drawRoundedRect(QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5), 3, 3)
        painter.setPen(QColor(color))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)


class ClipList(QListWidget):
    """The clips as cards. A click on a star changes only the star: the clip is not selected and does not play."""

    star_clicked = Signal(QListWidgetItem)

    def __init__(self) -> None:
        super().__init__()
        self.setItemDelegate(_CardPainter(self))
        self.setUniformItemSizes(True)
        self.setSpacing(2)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.verticalScrollBar().setSingleStep(_PICTURE.height() // 2)  # the mouse wheel moves about one card
        self._pressed_star: QListWidgetItem | None = None

    def put_in_place(self, item: ClipItem) -> None:
        """Sort a clip in. At the top of the list new clips show up."""
        self._keep_view(item, self.sortItems)

    def take_out(self, item: ClipItem) -> None:
        self._keep_view(item, lambda: self.takeItem(self.row(item)))

    def _keep_view(self, item: ClipItem, change: Callable[[], object]) -> None:
        """Move a card or take it out. The other cards on the screen stay where they are."""
        card = self.itemAt(20, 5) or self.itemAt(20, 10)  # one of the two may be in the gap between two cards
        if card is item:
            card = self.item(self.row(card) + 1)
        before = self.visualItemRect(card).y() if card is not None else 0
        change()
        bar = self.verticalScrollBar()
        if card is not None and bar.value() > 0:
            moved = self.visualItemRect(card).y() - before  # at the end of the list this changes the value of the bar
            bar.setValue(bar.value() + moved)

    @staticmethod
    def star_rect(card: QRect) -> QRect:
        """The star is in the middle of this."""
        card = card.marginsRemoved(_CARD_EDGE)
        return QRect(card.right() + 6 - _STAR_SIZE, card.top() - 6, _STAR_SIZE, _STAR_SIZE)

    def _star_at(self, pos: QPoint) -> QListWidgetItem | None:
        item = self.itemAt(pos)
        return item if item is not None and self.star_rect(self.visualItemRect(item)).contains(pos) else None

    def viewportEvent(self, event: QEvent) -> bool:
        kind = event.type()
        if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
            self._pressed_star = (
                self._star_at(event.position().toPoint()) if event.button() == Qt.MouseButton.LeftButton else None
            )
            if self._pressed_star is not None:
                return True
        elif kind in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonRelease) and self._pressed_star is not None:
            if kind == QEvent.Type.MouseButtonRelease:
                pressed, self._pressed_star = self._pressed_star, None
                if self._star_at(event.position().toPoint()) is pressed:
                    self.star_clicked.emit(pressed)
            return True
        return super().viewportEvent(event)


class SeekBar(QSlider):
    """The place in the video, in milliseconds, with a mark for everything that happens in the clip."""

    def __init__(self) -> None:
        super().__init__(Qt.Orientation.Horizontal)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._marks: list[tuple[float, str]] = []

    def set_marks(self, marks: list[tuple[float, str]]) -> None:
        """(seconds into the clip, kind of event), as in SessionCache.clip_events"""
        self._marks = marks
        self.update()

    def _way(self) -> tuple[float, float]:
        """Where the middle of the handle is at the start of the clip, and how far it goes."""
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        groove, handle = (
            self.style().subControlRect(QStyle.ComplexControl.CC_Slider, option, part, self)
            for part in (QStyle.SubControl.SC_SliderGroove, QStyle.SubControl.SC_SliderHandle)
        )
        return groove.left() + handle.width() / 2, groove.width() - handle.width()

    def _marks_with_place(self) -> list[tuple[float, float, str]]:
        """(x, seconds into the clip, kind of event)"""
        if self.maximum() <= 0:
            return []
        start, way = self._way()
        return [(start + way * sec * 1000 / self.maximum(), sec, kind) for sec, kind in self._marks]

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            start, way = self._way()
            self.setValue(round((event.position().x() - start) / way * self.maximum()))
            # The handle is under the mouse now, so QSlider drags it. It looks at the height too: a press above it counts.
            event = QMouseEvent(
                event.type(), QPointF(event.position().x(), self.height() / 2), event.globalPosition(),
                event.button(), event.buttons(), event.modifiers(),
            )
        super().mousePressEvent(event)

    def event(self, event: QEvent) -> bool:
        if event.type() == QEvent.Type.ToolTip:
            near = [
                f"{event_label(kind)} at {clock_text(sec)}"
                for x, sec, kind in self._marks_with_place()
                if abs(x - event.pos().x()) <= 6
            ]
            QToolTip.showText(event.globalPos(), "\n".join(near), self)
            return True
        return super().event(event)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        colors = _colors(self)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        y = self.height() / 2
        for x, _sec, kind in sorted(self._marks_with_place(), key=lambda mark: mark[2] == "squad_wipe"):  # these on top
            if kind == "squad_wipe":
                painter.setPen(QColor(colors["wipe edge"]))
                painter.setBrush(QColor(colors["gold"]))
                painter.drawPolygon([QPointF(x, y - 7), QPointF(x + 6, y), QPointF(x, y + 7), QPointF(x - 6, y)])
            else:
                painter.setPen(QColor(colors["mark edge"]))
                painter.setBrush(QColor(colors["mark"]))
                painter.drawRect(QRectF(x - 2, y - 6, 4, 12))
        painter.end()
