import ast
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import app.plugin_api
import pytest
from app.plugin_api import (
    FRAMEWORK_VERSION,
    PluginConfigError,
    PluginContext,
    SystemClock,
    check_plugin,
    load_plugin_descriptor,
    normalize_config,
)
from app.plugin_api.loading import cleanup_plugin_modules
from app.plugin_api.sources import (
    SOURCES_API_VERSION,
    SOURCES_CAPABILITY_ID,
    SourcesCapability,
)

PLUGIN_DIR = Path(__file__).resolve().parent.parent
HOST_ROOT = Path(app.plugin_api.__file__).resolve().parents[2]


def test_import_has_no_side_effects_and_defers_network_modules() -> None:
    code = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(HOST_ROOT)!r})\n"
        f"sys.path.insert(0, {str(PLUGIN_DIR.parent)!r})\n"
        "import niulai\n"
        "loaded = [name for name in ('httpx2', 'httpcore', 'ssl', 'urllib.request', 'http.client') "
        "if any(mod == name or mod.startswith(name + '.') for mod in sys.modules)]\n"
        "print(json.dumps(loaded))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(completed.stdout) == []


def test_check_plugin_passes_offline_and_redacts_invalid_secret(tmp_path: Path) -> None:
    valid_config = tmp_path / "valid.json"
    valid_config.write_text(json.dumps({"token": "demo-token"}), encoding="utf-8")
    ok, message = check_plugin(
        PLUGIN_DIR,
        config_path=valid_config,
        capability_versions={SOURCES_CAPABILITY_ID: SOURCES_API_VERSION},
    )
    assert ok, message
    assert "niulai" in message
    assert "框架 v2" in message
    assert "sources:v1" in message
    assert "未调用 start()" in message

    bad_config = tmp_path / "bad.json"
    secret_marker = "secret-must-not-appear-in-diagnostic"
    bad_config.write_text(
        json.dumps({"endpoint": "ftp://invalid.example/", "token": secret_marker}),
        encoding="utf-8",
    )
    ok_bad, bad_message = check_plugin(
        PLUGIN_DIR,
        config_path=bad_config,
        capability_versions={SOURCES_CAPABILITY_ID: SOURCES_API_VERSION},
    )
    assert not ok_bad
    assert secret_marker not in bad_message
    assert "ftp://invalid.example/" not in bad_message


def test_plugin_metadata_and_config_validation() -> None:
    from niulai import Plugin

    descriptor = load_plugin_descriptor(
        PLUGIN_DIR,
        capability_versions={SOURCES_CAPABILITY_ID: SOURCES_API_VERSION},
    )
    try:
        manifest = descriptor.manifest
        loaded_plugin = descriptor.plugin_class
        assert manifest.plugin_id == "niulai"
        assert manifest.name == "Niulai 选股来源"
        assert manifest.version == "1.0.0"
        assert manifest.framework_version == FRAMEWORK_VERSION == 2
        assert manifest.requires_python == ">=3.14"
        assert dict(manifest.capabilities) == {SOURCES_CAPABILITY_ID: SOURCES_API_VERSION}
        assert manifest.dependencies == ()

        for legacy_attr in ("plugin_id", "name", "version", "framework_version", "capabilities", "dependencies"):
            assert not hasattr(loaded_plugin, legacy_attr)
            assert not hasattr(Plugin, legacy_attr)
    finally:
        prefix = descriptor.plugin_class.__module__.split(".")[0]
        if prefix.startswith("_plugin_"):
            cleanup_plugin_modules(prefix)

    fields = {field.key: field for field in Plugin.config_fields()}
    assert set(fields) == {"endpoint", "token"}
    assert fields["endpoint"].kind == "text"
    assert fields["endpoint"].default == "https://www.gushi.in/quant_api/v1/"
    assert fields["token"].kind == "secret"
    assert fields["token"].required is True
    assert fields["token"].default is None

    normalized_default = normalize_config(Plugin, {"token": "demo-token"})
    assert normalized_default == {
        "endpoint": "https://www.gushi.in/quant_api/v1/",
        "token": "demo-token",
    }

    normalized_custom = normalize_config(
        Plugin,
        {"endpoint": "  https://api.example.invalid/v1/  ", "token": "demo-token"},
    )
    assert normalized_custom == {
        "endpoint": "https://api.example.invalid/v1/",
        "token": "demo-token",
    }

    secret_marker = "token-secret-should-not-echo"
    for bad in (
        {"endpoint": "https://www.gushi.in/quant_api/v1/"},
        {"endpoint": "https://www.gushi.in/quant_api/v1/", "token": "   "},
        {"endpoint": "https://www.gushi.in/quant_api/v1/", "token": f" {secret_marker} "},
        {"endpoint": "https://www.gushi.in/quant_api/v1/", "token": f"{secret_marker}\n"},
        {"endpoint": "ftp://www.gushi.in/quant_api/v1/", "token": secret_marker},
        {"endpoint": "https:///no-host", "token": secret_marker},
        {"endpoint": "https://user:pass@www.gushi.in/quant_api/v1/", "token": secret_marker},
        {"endpoint": "https://www.gushi.in/quant_api/v1/?key=leak", "token": secret_marker},
        {"endpoint": "https://www.gushi.in/quant_api/v1/#frag", "token": secret_marker},
        {"endpoint": "https://www.gushi.in/quant_api/v1/\n", "token": secret_marker},
    ):
        with pytest.raises(PluginConfigError) as exc:
            normalize_config(Plugin, bad)
        assert secret_marker not in str(exc.value)
        assert "user:pass" not in str(exc.value)


def test_two_step_lifecycle_defers_network_modules_until_start_and_never_loads_httpx2() -> None:
    code = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(HOST_ROOT)!r})\n"
        f"sys.path.insert(0, {str(PLUGIN_DIR.parent)!r})\n"
        "from app.plugin_api import PluginContext, SystemClock\n"
        "from app.plugin_api.sources import SOURCES_CAPABILITY_ID, SourcesCapability\n"
        "from niulai import Plugin\n"
        "plugin = Plugin({'endpoint': 'https://www.gushi.in/quant_api/v1/', 'token': 'tok'}, "
        "PluginContext(clock=SystemClock()))\n"
        "before_urllib = 'urllib.request' in sys.modules\n"
        "before_ssl = 'ssl' in sys.modules\n"
        "before_cap = plugin.capability(SOURCES_CAPABILITY_ID) is None\n"
        "plugin.start()\n"
        "after_urllib = 'urllib.request' in sys.modules\n"
        "after_httpx2 = 'httpx2' in sys.modules\n"
        "cap = plugin.capability(SOURCES_CAPABILITY_ID)\n"
        "is_cap = isinstance(cap, SourcesCapability)\n"
        "unknown_none = plugin.capability('unknown') is None\n"
        "plugin.close()\n"
        "after_close_none = plugin.capability(SOURCES_CAPABILITY_ID) is None\n"
        "plugin.close()\n"
        "print(json.dumps({\n"
        "    'before_urllib': before_urllib,\n"
        "    'before_ssl': before_ssl,\n"
        "    'before_cap': before_cap,\n"
        "    'after_urllib': after_urllib,\n"
        "    'after_httpx2': after_httpx2,\n"
        "    'is_cap': is_cap,\n"
        "    'unknown_none': unknown_none,\n"
        "    'after_close_none': after_close_none,\n"
        "}))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(completed.stdout) == {
        "before_urllib": False,
        "before_ssl": False,
        "before_cap": True,
        "after_urllib": True,
        "after_httpx2": False,
        "is_cap": True,
        "unknown_none": True,
        "after_close_none": True,
    }


def test_close_closes_injected_opener_idempotently() -> None:
    from niulai import Plugin

    opener = Mock()
    plugin = Plugin(
        {"endpoint": "https://www.gushi.in/quant_api/v1/", "token": "tok"},
        PluginContext(clock=SystemClock()),
        opener=opener,
    )
    assert plugin.capability(SOURCES_CAPABILITY_ID) is None
    plugin.start()
    assert isinstance(plugin.capability(SOURCES_CAPABILITY_ID), SourcesCapability)
    plugin.close()
    plugin.close()
    opener.close.assert_called_once_with()
    assert plugin.capability(SOURCES_CAPABILITY_ID) is None


def test_source_modules_only_import_host_types_from_plugin_api_and_never_import_httpx2() -> None:
    forbidden_roots = (
        "app",
        "contracts",
        "execution_rules",
        "factors",
        "management",
        "market",
        "portfolio",
        "scheduler",
        "storage",
    )
    deferred_top_level = ("urllib.request", "http.client", "ssl")
    host_violations: list[str] = []
    httpx_imports: list[str] = []
    top_level_network: list[str] = []
    for path in sorted(PLUGIN_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules.append(node.module)
            for mod in modules:
                if mod in ("httpx2", "httpx") or mod.startswith(("httpx2.", "httpx.")):
                    httpx_imports.append(f"{path.name} -> {mod}")
                if mod == "app.plugin_api" or mod.startswith("app.plugin_api."):
                    continue
                if mod.split(".")[0] in forbidden_roots:
                    host_violations.append(f"{path.name} -> {mod}")
        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                top_level_network.extend(
                    f"{path.name} -> {alias.name}"
                    for alias in stmt.names
                    if any(alias.name == name or alias.name.startswith(name + ".") for name in deferred_top_level)
                )
            elif (
                isinstance(stmt, ast.ImportFrom)
                and stmt.module
                and any(stmt.module == name or stmt.module.startswith(name + ".") for name in deferred_top_level)
            ):
                top_level_network.append(f"{path.name} -> {stmt.module}")
    assert host_violations == []
    assert httpx_imports == []
    assert top_level_network == []
