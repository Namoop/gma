"""Public headless entry points. No Tk, Matplotlib, emulator, or SDK imports."""

from gma.acquisition.session import Session
from gma.models import AcquisitionConfig, ProcessingConfig, RunConfig
from gma.storage.csv import export_csv, import_csv
from gma.storage.recording import Recording, open_recording
from gma.storage.dataset import CsvDataset, open_csv


def create_session(config, device, destination, **kwargs) -> Session:
    return Session(config, device, destination, **kwargs)


__all__ = ["Session", "AcquisitionConfig", "ProcessingConfig", "RunConfig",
           "create_session", "export_csv", "import_csv", "Recording", "open_recording",
           "CsvDataset", "open_csv"]
