"""One explicit Qt binding for both widgets and plotting."""
import os

os.environ["PYQTGRAPH_QT_LIB"] = "PySide6"

from PySide6 import QtCore, QtGui, QtWidgets
import pyqtgraph as pg

pg.setConfigOptions(useOpenGL=False, antialias=False)


def assert_gui_thread():
    app = QtWidgets.QApplication.instance()
    if app is not None and QtCore.QThread.currentThread() != app.thread():
        raise RuntimeError("Qt widgets and models must be accessed on the GUI thread")
