from pathlib import Path

import pytest

from bomprice import config

VARS = ("BOMPRICE_HOME", "CLAUDE_PLUGIN_DATA", "BOMPRICE_DB", *config._KEY_VARS)


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    for v in VARS:
        monkeypatch.delenv(v, raising=False)
    monkeypatch.chdir(tmp_path)  # no stray ./.env
    fake_root = tmp_path / "checkout"
    fake_root.mkdir()
    monkeypatch.setattr(config, "PROJECT_ROOT", fake_root)
    return monkeypatch, tmp_path, fake_root


def test_checkout_is_default_home(clean_env):
    _, _, root = clean_env
    assert config.home_dir() == root
    assert config.load_settings().db_path == root / "data" / "bomprice.sqlite"


def test_plugin_data_dir_holds_env_and_db(clean_env):
    mp, tmp, _ = clean_env
    data = tmp / "plugin-data"
    data.mkdir()
    (data / ".env").write_text("MOUSER_API_KEY=from-home\n", encoding="utf-8")
    mp.setenv("CLAUDE_PLUGIN_DATA", str(data))
    s = config.load_settings()
    assert s.mouser_api_key == "from-home"
    assert s.db_path == data / "data" / "bomprice.sqlite"


def test_bomprice_home_beats_plugin_data(clean_env):
    mp, tmp, _ = clean_env
    mp.setenv("CLAUDE_PLUGIN_DATA", str(tmp / "a"))
    mp.setenv("BOMPRICE_HOME", str(tmp / "b"))
    assert config.home_dir() == tmp / "b"


def test_unexpanded_placeholder_is_ignored(clean_env):
    mp, _, root = clean_env
    mp.setenv("CLAUDE_PLUGIN_DATA", "${CLAUDE_PLUGIN_DATA}")
    assert config.home_dir() == root


@pytest.mark.parametrize("blank", ["", "  ", "${user_config.mouser_api_key}"])
def test_blank_env_key_does_not_hide_dotenv(clean_env, blank):
    mp, _, root = clean_env
    (root / ".env").write_text("MOUSER_API_KEY=from-file\n", encoding="utf-8")
    mp.setenv("MOUSER_API_KEY", blank)
    assert config.load_settings().mouser_api_key == "from-file"


def test_env_value_beats_dotenv(clean_env):
    mp, _, root = clean_env
    (root / ".env").write_text("MOUSER_API_KEY=from-file\n", encoding="utf-8")
    mp.setenv("MOUSER_API_KEY", "from-plugin-option")
    assert config.load_settings().mouser_api_key == "from-plugin-option"
