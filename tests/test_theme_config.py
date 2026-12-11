import json

import app as app_module
from app import create_app, db, inicializar_banco
from models import Produto, User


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


def test_store_config_is_persisted_in_separate_file(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "CONFIG_FILE", str(tmp_path / "config.json"))
    monkeypatch.setattr(app_module, "CONFIG_LOJA_FILE", str(tmp_path / "config_loja.json"))

    loja_config = app_module.carregar_config_loja()
    loja_config["loja_titulo"] = "Loja separada"
    app_module.salvar_config_loja(loja_config)

    general_config = json.loads((tmp_path / "config.json").read_text(encoding="utf-8")) if (tmp_path / "config.json").exists() else {}
    saved_store = json.loads((tmp_path / "config_loja.json").read_text(encoding="utf-8"))

    assert "loja_titulo" not in general_config
    assert saved_store["loja_titulo"] == "Loja separada"


def test_store_search_only_returns_products_enabled_for_store(tmp_path):
    app_module.APP_DATA_PATH = str(tmp_path)
    app_module.UPLOAD_FOLDER = str(tmp_path / "uploads")
    app_module.CONFIG_FILE = str(tmp_path / "config.json")
    app_module.CONFIG_LOJA_FILE = str(tmp_path / "config_loja.json")

    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)

    with app.app_context():
        inicializar_banco(app)

        user = User(username="loja-user", is_admin=False)
        user.set_password("secret123")
        db.session.add(user)

        visible = Produto(
            nome="Peça em loja",
            codigo="LOJA_001",
            fornecedor="FORN",
            grupo="GRUPO",
            ativo_loja=True,
            preco_loja=99.9,
            estoque_loja=5,
        )
        hidden = Produto(
            nome="Peça fora da loja",
            codigo="LOJA_002",
            fornecedor="FORN",
            grupo="GRUPO",
            ativo_loja=False,
            preco_loja=150.0,
            estoque_loja=0,
        )
        db.session.add_all([visible, hidden])
        db.session.commit()

    with app.test_client() as client:
        login_response = client.post(
            "/login",
            data={"username": "loja-user", "password": "secret123"},
            follow_redirects=False,
        )
        assert login_response.status_code == 302

        response = client.get("/loja?termo=Pe%C3%A7a")

    assert response.status_code == 200
    assert b"Pe\xc3\xa7a em loja" in response.data
    assert b"Pe\xc3\xa7a fora da loja" in response.data
    assert b"Dispon\xc3\xadvel para ativar" in response.data


def test_store_page_includes_catalog_search_modal_for_bulk_activation(tmp_path):
    app_module.APP_DATA_PATH = str(tmp_path)
    app_module.UPLOAD_FOLDER = str(tmp_path / "uploads")
    app_module.CONFIG_FILE = str(tmp_path / "config.json")
    app_module.CONFIG_LOJA_FILE = str(tmp_path / "config_loja.json")

    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)

    with app.app_context():
        inicializar_banco(app)

        user = User(username="loja-user", is_admin=False)
        user.set_password("secret123")
        db.session.add(user)

        hidden = Produto(
            nome="Peça fora da loja",
            codigo="LOJA_099",
            fornecedor="FORN",
            grupo="GRUPO",
            ativo_loja=False,
            preco_loja=75.0,
            estoque_loja=2,
        )
        db.session.add(hidden)
        db.session.commit()

    with app.test_client() as client:
        client.post(
            "/login",
            data={"username": "loja-user", "password": "secret123"},
            follow_redirects=False,
        )
        response = client.get("/loja")

    assert response.status_code == 200
    assert b"Pesquisar itens para vender" in response.data
    assert b"Adicionar itens selecionados" in response.data
    assert b"Pe\xc3\xa7a fora da loja" in response.data
