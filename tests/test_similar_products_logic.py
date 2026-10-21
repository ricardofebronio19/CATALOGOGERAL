import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from app import create_app, db, inicializar_banco
from core_utils import _build_search_query
from models import Aplicacao, Produto
from routes import _score_related_product_relationship


def _produto(grupo, codigo, aplicacoes):
    return SimpleNamespace(
        grupo=grupo,
        codigo=codigo,
        conversoes="",
        fornecedor="",
        aplicacoes=aplicacoes,
    )


def _app(veiculo, ano, motor, montadora=""):
    return SimpleNamespace(veiculo=veiculo, ano=ano, motor=motor, montadora=montadora)


def test_similar_product_requires_same_group_and_vehicle_overlap():
    selected = _produto(
        "FILTRO",
        "ABC-123",
        [_app("UNO", "2010-2012", "1.0")],
    )

    same_group_same_apps = _produto(
        "FILTRO",
        "ABC-124",
        [_app("UNO", "2010-2012", "1.0")],
    )

    same_group_different_apps = _produto(
        "FILTRO",
        "ABC-125",
        [_app("PALIO", "2010-2012", "1.0")],
    )

    same_group_partial_overlap = _produto(
        "FILTRO",
        "ABC-127",
        [_app("UNO", "2011-2014", "1.0")],
    )

    different_group_same_apps = _produto(
        "VELA",
        "ABC-126",
        [_app("UNO", "2010-2012", "1.0")],
    )

    same_group_without_vehicle_data = _produto(
        "FILTRO",
        "ABC-128",
        [_app("", "2010-2012", "1.0")],
    )

    assert _score_related_product_relationship(selected, same_group_same_apps) > 0
    assert _score_related_product_relationship(selected, same_group_partial_overlap) > 0
    assert _score_related_product_relationship(selected, same_group_different_apps) == 0
    assert _score_related_product_relationship(selected, different_group_same_apps) == 0
    assert _score_related_product_relationship(selected, same_group_without_vehicle_data) == 0


def test_search_ignores_accents_and_cedilla_in_product_name(tmp_path):
    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{tmp_path / 'catalogo_test.db'}"

    with app.app_context():
        db.drop_all()
        db.create_all()

        produto = Produto(
            nome="Caçamba 2000",
            codigo="CAC-2000",
            fornecedor="Fornecedor A",
            grupo="Acessórios",
            conversoes="",
            medidas="",
            observacoes="",
        )
        db.session.add(produto)
        db.session.add(
            Aplicacao(
                produto=produto,
                veiculo="Corsa",
                ano="1998",
                motor="1.0",
                conf_mtr="Flex",
                montadora="Chevrolet",
            )
        )
        db.session.commit()

        query_sem_acentos = _build_search_query("cacamba", "", "", "", "", "")
        query_por_c_no_lugar_de_cedilha = _build_search_query("Cacamba", "", "", "", "", "")
        query_original_com_cedilha = _build_search_query("Caçamba", "", "", "", "", "")

        assert produto in query_sem_acentos.all()
        assert produto in query_por_c_no_lugar_de_cedilha.all()
        assert produto in query_original_com_cedilha.all()