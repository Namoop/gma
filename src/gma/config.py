"""Versioned JSON configuration shared by CLI and future GUI clients."""

from dataclasses import asdict
import json
from pathlib import Path

from gma.models import AcquisitionConfig, ProcessingConfig, RunConfig


def config_from_dict(values: dict) -> RunConfig:
    if not isinstance(values, dict):
        raise ValueError("run configuration must be an object")
    values = dict(values)
    try:
        values["acquisition"] = AcquisitionConfig(**values.get("acquisition", {}))
        values["processing"] = ProcessingConfig(**values.get("processing", {}))
        return RunConfig(**values)
    except TypeError as error:
        raise ValueError(f"invalid configuration field/type: {error}") from error


def config_json(config: RunConfig) -> str:
    return json.dumps({"schema_version": 1, "run": asdict(config)}, indent=2, allow_nan=False)


def load_config(path: str | Path) -> RunConfig:
    values = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(values, dict) or set(values) != {"schema_version", "run"} or type(values["schema_version"]) is not int or values["schema_version"] != 1:
        raise ValueError("configuration needs schema_version=1 and a run object")
    return config_from_dict(values["run"])
