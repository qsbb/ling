"""接入可以提供主动联系通道，联系人和发送授权仍由投递流程另行核实。"""

from pathlib import Path

import pytest
import yaml
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig

from ling.capabilities import channels
from ling.capabilities.channels import onebot_config
from ling.settings.connector_overrides import (
    build_onebot_config_from,
    build_qqbot_config_from,
    defaults_only,
)

KEY = "LING_ONEBOT_PROACTIVE"
ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(("stored", "enabled"), [(None, True), ("0", False), ("1", True)])
def test_active_onebot_inherits_send_capability_unless_limited(monkeypatch, stored, enabled):
    monkeypatch.setenv("LING_ONEBOT_API_BASE", "http://192.0.2.10:5700")
    monkeypatch.delenv(KEY, raising=False)
    values = defaults_only("onebot")
    values["LING_ONEBOT_API_BASE"] = "http://192.0.2.10:5700"
    if stored is not None:
        monkeypatch.setenv(KEY, stored)
        values[KEY] = stored
    for cfg in (onebot_config(), build_onebot_config_from(values)):
        caps = OneBotV11Connector(cfg).capabilities()
        assert caps.enabled and caps.supports_proactive is enabled
    assert not build_qqbot_config_from(defaults_only("qqbot")).supports_proactive


def test_old_snapshots_and_unavailable_connection(monkeypatch):
    assert OneBotConfig().supports_proactive
    assert build_onebot_config_from({}).supports_proactive
    assert not build_onebot_config_from({KEY: False}).supports_proactive
    unavailable = OneBotV11Connector(OneBotConfig(api_base=""))
    caps = unavailable.capabilities()
    assert caps.supports_proactive and not caps.enabled
    monkeypatch.setattr(channels, "build_onebot_connector", lambda: unavailable)
    monkeypatch.setattr(channels, "qqbot_connector_status", lambda: (None, None))
    assert channels.proactive_connector_status()[0] is None


@pytest.mark.parametrize("filename", ["compose.yaml", "compose.image.yaml"])
def test_deployment_inherits_default_and_keeps_explicit_override(filename):
    services = yaml.safe_load((ROOT / "deploy" / filename).read_text())["services"]
    for name in ("api", "worker"):
        assert services[name]["environment"][KEY] == "${LING_ONEBOT_PROACTIVE:-1}"
    env = dict(
        line.split("=", 1)
        for line in (ROOT / "deploy/env.example").read_text().splitlines()
        if not line.startswith("#") and "=" in line
    )
    assert env[KEY] == "1"
