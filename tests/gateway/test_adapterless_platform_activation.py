"""WB-1801: an adapterless platform plugin (``platforms/werkbank``) still starts in the gateway.

Upstream materializes deferred platform plugins only with *activation evidence*
(``gateway/platform_activation.py``); the Werkbank plugin has no ``platforms.<name>`` block, env prefix or
credential pool — only ``plugins.entries.werkbank.enabled: true``. That entry counts as evidence, for exactly
the platform plugin (manifest ``kind: platform``) it names, and the gateway's startup lookup
(``_start_check_access_policy``, inside the started process) materializes it.
"""
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway.platform_activation import activation_predicate
from gateway.platform_registry import PlatformRegistry

REPO = Path(__file__).resolve().parents[2]

_PROBE = textwrap.dedent("""
    import json, sys
    from gateway.config import load_gateway_config
    load_gateway_config()
    prefix = "hermes_plugins.platforms__"
    loaded = {m[len(prefix):].split(".")[0] for m in sys.modules if m.startswith(prefix)}
    print(json.dumps(sorted(loaded - {"a2a"})))  # a2a's tools import its package in every profile
""")


def _loaded_platforms(tmp_path, *entries):
    """The platform plugins a cold config load of a profile with these enabled plugin entries imports."""
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text(
        "plugins:\n  entries:\n" + "".join(f"    {key}:\n      enabled: true\n" for key in entries), encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if k in {"PATH", "LANG", "TZ", "HERMES_RUNTIME_DIR", "TMPDIR", "SYSTEMROOT"}}
    env.update(HOME=str(tmp_path), HERMES_HOME=str(home), PYTHONPATH=str(REPO))
    out = subprocess.run([sys.executable, "-c", _PROBE], cwd=str(REPO), env=env,
                         capture_output=True, text=True, timeout=120, check=False)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def _registry():
    registry = PlatformRegistry()
    registry.note_plugin_keys("werkbank", ["platforms/werkbank", "werkbank"])
    registry.note_plugin_keys("telegram", ["platforms/telegram", "telegram-platform"])
    registry.note_plugin_keys("slack", ["platforms/slack", "slack-platform"])
    return registry


@pytest.mark.parametrize("key", ["werkbank", "platforms/werkbank"])
def test_enabled_plugin_entry_is_activation_evidence(tmp_path, key):
    has = activation_predicate(yaml_cfg={"plugins": {"entries": {key: {"enabled": True, "port": 8767}}}},
                               home=tmp_path, registry=_registry())
    assert has("werkbank") and not has("telegram") and not has("slack")


@pytest.mark.parametrize("key, value", [
    ("telegram_tools", {"enabled": True}), ("memory/slack_x", {"enabled": True}),
    ("memory/slack", {"enabled": True}), ("werkbank_extra", {"enabled": True}),
    ("platforms/werkbank", {"allow_gateway_injection": True}), ("werkbank", {"enabled": False}),
])
def test_other_plugin_entries_are_no_evidence(tmp_path, key, value):
    has = activation_predicate(yaml_cfg={"plugins": {"entries": {key: value}}}, home=tmp_path, registry=_registry())
    assert not has("werkbank") and not has("telegram") and not has("slack")


def test_no_entries_no_evidence(tmp_path):
    has = activation_predicate(yaml_cfg={"plugins": {"enabled": ["werkbank"]}}, home=tmp_path, registry=_registry())
    assert not has("werkbank")


def test_cold_load_ignores_plugins_that_only_resemble_a_platform(tmp_path):
    assert _loaded_platforms(tmp_path, "telegram_tools", "memory/slack_x") == []


@pytest.mark.parametrize("key", ["werkbank", "platforms/werkbank"])
def test_cold_load_materializes_the_enabled_platform_plugin(tmp_path, key):
    assert _loaded_platforms(tmp_path, key) == ["werkbank"]


def test_startup_lookup_materializes_configured_adapterless_platforms(monkeypatch):
    import gateway.platform_activation as activation
    from gateway.platform_registry import platform_registry
    from gateway.run_startup import GatewayStartupMixin
    seen = []
    entry = SimpleNamespace(name="werkbank", source="plugin", allowed_users_env=None, allow_all_env=None)

    def configured(registry, **_kw):
        seen.append(registry)
        return [entry]
    monkeypatch.setattr(activation, "configured_plugin_entries", configured)
    monkeypatch.setattr(platform_registry, "loaded_entries", lambda: [])
    from gateway.config import GatewayConfig
    runner = object.__new__(type("Runner", (GatewayStartupMixin,), {}))
    runner.config = GatewayConfig()
    assert runner._start_check_access_policy() is False
    assert seen == [platform_registry]
