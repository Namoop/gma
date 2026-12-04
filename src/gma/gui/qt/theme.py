"""Small palettes over standard Qt controls; no custom widget skin."""

from .binding import QtCore, QtGui, QtWidgets as W


def palette_for(name):
    app = W.QApplication.instance()
    if app.property('gmaOriginalPalette') is None:
        app.setProperty('gmaOriginalPalette', QtGui.QPalette(app.palette()))
    if name == 'system':
        scheme = app.styleHints().colorScheme()
        if scheme == QtCore.Qt.ColorScheme.Unknown:
            return QtGui.QPalette(app.property('gmaOriginalPalette'))
        name = 'dark' if scheme == QtCore.Qt.ColorScheme.Dark else 'light'
    dark = name == 'dark'
    colors = {
        'Window': '#1b2028' if dark else '#f5f6f8',
        'Base': '#151a22' if dark else '#ffffff',
        'AlternateBase': '#222a35' if dark else '#eef2f7',
        'WindowText': '#e5eaf2' if dark else '#1f2937',
        'Text': '#e5eaf2' if dark else '#1f2937',
        'Button': '#293240' if dark else '#e9edf3',
        'ButtonText': '#e5eaf2' if dark else '#1f2937',
        'Highlight': '#3979e6', 'HighlightedText': '#ffffff',
        'ToolTipBase': '#293240' if dark else '#ffffff',
        'ToolTipText': '#e5eaf2' if dark else '#1f2937',
        'PlaceholderText': '#93a0af' if dark else '#697586',
        'BrightText': '#ff8585' if dark else '#b42318',
        'Link': '#70a5ff' if dark else '#2460c3',
    }
    palette = QtGui.QPalette(app.property('gmaOriginalPalette'))
    for role, color in colors.items():
        palette.setColor(getattr(QtGui.QPalette.ColorRole, role), QtGui.QColor(color))
    return palette
