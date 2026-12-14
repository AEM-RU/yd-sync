"""Значки состояния: рисуются кодом (QPainter), ничего скачивать не нужно.

Облако со значком-кружком в углу:
    ok      зелёный с галочкой   — всё синхронизировано
    sync    синий со стрелкой    — идёт синхронизация
    paused  серый с паузой        — автоматическая синхронизация выключена
    error   красный с восклицанием — ошибка
    disk    янтарный с восклицанием — диск не подключён
    idle    серый с часами        — ещё ни разу не синхронизировалось
"""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (QBrush, QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap,
                           QPolygonF)

BADGE = {
    "ok": "#3fb950",
    "sync": "#4a9eff",
    "paused": "#8b949e",
    "error": "#f0564a",
    "disk": "#d29922",
    "idle": "#6e7681",
}
OUTLINE = "#15181d"
CLOUD = "#eef1f5"
CLOUD_DIM = "#b9c0c9"
SIZES = (16, 22, 24, 32, 44, 48, 64, 128)


def _cloud(p: QPainter, color: QColor) -> None:
    path = QPainterPath()
    path.setFillRule(Qt.FillRule.WindingFill)   # перекрывающиеся фигуры = единое облако, без «дыр»
    path.addEllipse(QPointF(24, 26), 12, 12)
    path.addEllipse(QPointF(40, 29), 11, 11)
    path.addEllipse(QPointF(14, 38), 9, 9)
    path.addEllipse(QPointF(41, 38), 9, 9)
    path.addRect(QRectF(14, 30, 27, 17))
    # Сначала жирный контур по всем фигурам, затем заливка поверх: остаётся только
    # внешний контур (облако видно и на светлой, и на тёмной панели).
    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(QColor(OUTLINE), 3.4))
    p.drawPath(path)
    p.setPen(Qt.NoPen)
    p.setBrush(QBrush(color))
    p.drawPath(path)


def _badge(p: QPainter, state: str) -> None:
    p.setPen(QPen(QColor(OUTLINE), 3.4))
    p.setBrush(QBrush(QColor(BADGE.get(state, BADGE["idle"]))))
    p.drawEllipse(QPointF(46, 45), 14, 14)


def _glyph(p: QPainter, state: str) -> None:
    white = QColor("#ffffff")
    if state == "ok":
        path = QPainterPath(QPointF(39.6, 45.6))
        path.lineTo(QPointF(44.2, 50.2))
        path.lineTo(QPointF(52.6, 40.4))
        p.setPen(QPen(white, 3.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)
    elif state == "sync":
        pen = QPen(white, 3.2, Qt.SolidLine, Qt.RoundCap)
        arc = QPainterPath()
        rect = QRectF(39.5, 38.5, 13, 13)
        arc.arcMoveTo(rect, 300)
        arc.arcTo(rect, 300, 295)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawPath(arc)
        head = QPolygonF([QPointF(45.7, 52.7), QPointF(39.3, 52.6), QPointF(43.5, 46.8)])
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(white))
        p.drawPolygon(head)
    elif state == "paused":
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(white))
        p.drawRoundedRect(QRectF(40.6, 38.8, 3.9, 12.4), 1.5, 1.5)
        p.drawRoundedRect(QRectF(47.5, 38.8, 3.9, 12.4), 1.5, 1.5)
    elif state in ("error", "disk"):
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(white))
        p.drawRoundedRect(QRectF(44.4, 36.4, 3.2, 11.0), 1.6, 1.6)
        p.drawEllipse(QPointF(46, 52.2), 2.2, 2.2)
    else:  # idle: часы
        p.setPen(QPen(white, 2.6))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(QRectF(39.8, 38.8, 12.4, 12.4))
        hands = QPainterPath(QPointF(46, 40.4))
        hands.lineTo(QPointF(46, 45))
        hands.lineTo(QPointF(49.6, 46.8))
        p.setPen(QPen(white, 2.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPath(hands)


def _draw(p: QPainter, state: str) -> None:
    p.setRenderHint(QPainter.Antialiasing)
    _cloud(p, QColor(CLOUD_DIM if state in ("paused", "idle") else CLOUD))
    _badge(p, state)
    _glyph(p, state)


def make(state: str) -> QIcon:
    """Значок состояния в нескольких размерах (чёткий и в трее, и в заголовке окна)."""
    icon = QIcon()
    for size in SIZES:
        pixmap = QPixmap(size * 2, size * 2)
        pixmap.fill(Qt.transparent)
        painter = QPainter(pixmap)
        try:
            painter.scale(size / 32.0, size / 32.0)   # рисуем в системе 64×64, вдвое крупнее
            _draw(painter, state)
        finally:
            painter.end()
        pixmap.setDevicePixelRatio(2.0)
        icon.addPixmap(pixmap)
    return icon


def all_icons() -> dict[str, QIcon]:
    return {state: make(state) for state in BADGE}
