import json

import app as app_module


def test_default_theme_is_standard(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "CONFIG_FILE", str(tmp_path / "config.json"))
    config = app_module.carregar_config_aparencia()

    assert config["tema"] == "padrao"


def test_save_theme_persists_selected_theme(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "CONFIG_FILE", str(tmp_path / "config.json"))

    config = app_module.carregar_config_aparencia()
    config["tema"] = "natal"
    app_module.salvar_config_aparencia(config)

    saved = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert saved["tema"] == "natal"
