"""The API and the worker must agree on access to private creations."""

from pathlib import Path

import pytest
import yaml

from ling.config import Settings

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
FLAGS = {
    "LING_AGENDA_OBSERVATION_ENABLED": ("agenda_observation_enabled", True),
    "LING_AUTONOMOUS_LIFE_ENABLED": ("autonomous_life_enabled", False),
    "LING_LIFE_MOTIVES_ENABLED": ("life_motives_enabled", False),
}


@pytest.mark.parametrize("filename", ["compose.yaml", "compose.image.yaml"])
def test_life_deployment_flags(filename):
    services = yaml.safe_load((DEPLOY / filename).read_text())["services"]
    example = (DEPLOY / "env.example").read_text().splitlines()
    for flag, (_, default) in FLAGS.items():
        value = str(int(default))
        assert [line for line in example if line.startswith(flag + "=")] == [flag + "=" + value]
        for service in ("api", "worker"):
            assert services[service]["environment"][flag] == "${" + flag + ":-" + value + "}"


@pytest.mark.parametrize("selected", [None, *FLAGS])
def test_existing_install_keeps_defaults_and_flags_are_independent(monkeypatch, selected):
    for flag in FLAGS:
        monkeypatch.delenv(flag, raising=False)
    if selected:
        monkeypatch.setenv(selected, str(int(not FLAGS[selected][1])))
    settings = Settings(database_url="postgresql+asyncpg://localhost/ling_test")
    for flag, (field, default) in FLAGS.items():
        assert getattr(settings, field) is (not default if flag == selected else default)
