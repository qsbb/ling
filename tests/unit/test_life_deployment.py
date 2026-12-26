"""The API and the worker must agree on access to private creations."""

from pathlib import Path

import pytest
import yaml

from ling.config import Settings

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
FLAGS = {"LING_AUTONOMOUS_LIFE_ENABLED": "autonomous_life_enabled", "LING_LIFE_MOTIVES_ENABLED": "life_motives_enabled"}


@pytest.mark.parametrize("filename", ["compose.yaml", "compose.image.yaml"])
def test_life_deployment_flags(filename):
    services = yaml.safe_load((DEPLOY / filename).read_text())["services"]
    example = (DEPLOY / "env.example").read_text().splitlines()
    for flag in FLAGS:
        assert [line for line in example if line.startswith(flag + "=")] == [flag + "=0"]
        for service in ("api", "worker"):
            assert services[service]["environment"][flag] == "${" + flag + ":-0}"


@pytest.mark.parametrize("selected", [None, *FLAGS])
def test_existing_install_is_opt_in_and_flags_are_independent(monkeypatch, selected):
    for flag in FLAGS:
        monkeypatch.delenv(flag, raising=False)
    if selected:
        monkeypatch.setenv(selected, "1")
    settings = Settings(database_url="postgresql+asyncpg://localhost/ling_test")
    for flag, field in FLAGS.items():
        assert getattr(settings, field) is (flag == selected)
