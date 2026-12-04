import json

import pytest

from gma.config import config_from_dict, config_json, load_config
from gma.models import RunConfig


def test_config_roundtrip_and_unknown_fields(tmp_path, config):
    path = tmp_path / "settings.json"
    path.write_text(config_json(config))
    assert load_config(path) == config
    assert config_from_dict({}) == RunConfig()
    with pytest.raises(ValueError, match="invalid configuration"):
        config_from_dict({"acquisition": {"typo": 1}})


@pytest.mark.parametrize("value", [[], {}, {"schema_version": True, "run": {}},
                                    {"schema_version": 2, "run": {}},
                                    {"schema_version": 1, "run": {}, "typo": 1}])
def test_unsupported_config_envelope(tmp_path, value):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError):
        load_config(path)
