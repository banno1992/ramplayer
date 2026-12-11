"""Draw ramplayer.ico (A|B split tile with a play triangle). Run once."""
import os
import sys

from PySide6 import QtCore, QtGui

app = QtGui.QGuiApplication(sys.argv)
out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ramplayer.ico")
img = QtGui.QImage(256, 256, QtGui.QImage.Format_ARGB32)
img.fill(QtCore.Qt.transparent)
p = QtGui.QPainter(img)
p.setRenderHint(QtGui.QPainter.Antialiasing)
tile = QtGui.QPainterPath()
tile.addRoundedRect(QtCore.QRectF(8, 8, 240, 240), 44, 44)
p.setClipPath(tile)
p.fillRect(0, 0, 128, 256, QtGui.QColor(220, 140, 40))   # A
p.fillRect(128, 0, 128, 256, QtGui.QColor(60, 110, 200))  # B
p.fillRect(124, 0, 8, 256, QtGui.QColor(30, 30, 30))      # wipe line
p.setClipping(False)
p.setPen(QtCore.Qt.NoPen)
p.setBrush(QtGui.QColor(255, 255, 255))
p.drawPolygon(QtGui.QPolygonF([QtCore.QPointF(92, 70), QtCore.QPointF(92, 186), QtCore.QPointF(190, 128)]))
p.end()
print("saved" if img.save(out) else "FAILED", out)
