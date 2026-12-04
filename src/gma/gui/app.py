"""Optional Qt desktop entry point; headless imports never load this module."""

from .qt.app import main
from .qt.window import MainWindow

# Retain the import name for explicit device-injection launchers.
Application = MainWindow

if __name__ == "__main__":
    raise SystemExit(main())
