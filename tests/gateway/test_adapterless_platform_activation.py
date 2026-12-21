"""WB-1801: an adapterless platform plugin (``platforms/werkbank``) still starts in the gateway.

Upstream materializes deferred platform plugins only with *activation evidence*
(``gateway/platform_activation.py``); the Werkbank plugin has no ``platforms.<name>`` block, env prefix or
credential pool — only ``plugins.entries.werkbank.enabled: true``. That entry counts as evidence, and the
gateway's startup lookup (``_start_check_access_policy``, inside the started process) materializes it.
"""
from types import SimpleNamespace

from gateway.platform_activation import activation_predicate


def test_enabled_plugin_entry_is_activation_evidence(tmp_path):
    cfg = {"plugins": {"entries": {"werkbank": {"enabled": True, "port": 8767},
                                   "platforms/other": {"enabled": True},
                                   "consent_only": {"allow_gateway_injection": True},
                                   "off": {"enabled": False}}}}
    has = activation_predicate(yaml_cfg=cfg, home=tmp_path)
    assert has("werkbank") and has("other")
    assert not has("consent_only") and not has("off") and not has("telegram")


def test_no_entries_no_evidence(tmp_path):
    has = activation_predicate(yaml_cfg={"plugins": {"enabled": ["werkbank"]}}, home=tmp_path)
    assert not has("werkbank")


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
