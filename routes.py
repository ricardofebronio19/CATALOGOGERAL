import collections
import io
import json
import os
import shutil
import sqlite3
from typing import Any, cast

# --- Gerenciamento de Tarefas em Segundo Plano ---
import subprocess
import sys
import threading
import zipfile
from datetime import datetime

import requests
from flask import (
    Blueprint,
    Response,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    url_for,
)
from flask_login import current_user, login_required, login_user, logout_user
from sqlalchemy import func, or_, text
from sqlalchemy.orm import selectinload
from werkzeug.utils import secure_filename

from app import APP_DATA_PATH, carregar_config_aparencia, carregar_config_loja, db, salvar_config_aparencia, salvar_config_loja
from core_utils import (
    _atualizar_similares_simetricamente,
    _build_search_query,
    _get_form_datalists,
    _parse_year_range,
    _ranges_overlap,
    allowed_file,
    _normalize_for_search,
    _processar_medidas_estruturadas,
    _parsear_medidas_para_dict,
)
from utils.cache_system import invalidate_search_cache
from utils.image_utils import download_image_from_url
from utils.cart_utils import (
    add_to_cart,
    remove_from_cart,
    update_cart_item,
    clear_cart,
    get_cart_items,
    get_cart_count,
    get_cart_summary
)
from models import Aplicacao, ImagemProduto, Produto, User, SugestaoIgnorada, Contato, similares_association

# Importação da função de busca externa (importada separadamente para debugging)
# Importações removidas - busca externa desabilitada
# try:
#     from utils.external_search import buscar_produto_externo
# except ImportError as e:
#     print(f"Erro ao importar busca externa: {e}")
#     def buscar_produto_externo(codigo, marca, timeout=10):
#         return [{"titulo": "Busca externa indisponível", "codigo": codigo, "marca": marca, "descricao": "Módulo de busca externa não carregado", "imagem_url": "", "url": "", "conversoes": [], "fonte": "Sistema"}]
#     def _buscar_produto_externo(codigo, marca, timeout=10):
#         return [{"titulo": "Funcionalidade temporariamente indisponível", "codigo": codigo, "marca": marca, "descricao": "Erro na importação do módulo de busca externa", "imagem_url": "", "url": "", "conversoes": []}]

TASK_STATUS = {"status": "Ocioso", "output": ""}


def _selectinload_relationship(attr: Any) -> Any:
    return selectinload(cast(Any, attr))


def _relation_list(value: Any) -> list[Any]:
    return list(value or []) if value is not None else []


def _parse_price_value(raw_value: Any) -> float:
    """Converte valor monetário em float, aceitando vírgula ou ponto."""
    if raw_value is None:
        return 0.0
    text = str(raw_value).strip().replace(".", "").replace(",", ".")
    try:
        return float(text) if text else 0.0
    except (TypeError, ValueError):
        return 0.0


def _parse_int_value(raw_value: Any, default: int = 0) -> int:
    """Converte valor inteiro, retornando fallback seguro em caso de entrada inválida."""
    if raw_value is None:
        return default
    try:
        return int(str(raw_value).strip())
    except (TypeError, ValueError):
        return default


def _build_application_relationship_index(aplicacoes: list[Aplicacao] | None) -> dict[str, Any]:
    """Prepara um índice de aplicações para comparar relacionamento entre produtos."""
    vehicles: set[str] = set()
    motors: set[str] = set()
    makers: set[str] = set()
    vehicle_year_ranges: dict[str, list[tuple[int, int]]] = {}
    exact_app_signatures: set[tuple[str, str, str]] = set()

    for app in aplicacoes or []:
        veiculo_norm = _normalize_for_search(app.veiculo or "")
        motor_norm = _normalize_for_search(app.motor or "")
        ano_norm = _normalize_for_search(app.ano or "")
        maker_norm = _normalize_for_search(app.montadora or "")

        if veiculo_norm:
            vehicles.add(veiculo_norm)
        if motor_norm:
            motors.add(motor_norm)
        if maker_norm:
            makers.add(maker_norm)

        if veiculo_norm and ano_norm:
            year_range = _parse_year_range(app.ano)
            if year_range != (-1, -1):
                vehicle_year_ranges.setdefault(veiculo_norm, []).append(year_range)

        exact_app_signatures.add((veiculo_norm, ano_norm, motor_norm))

    return {
        "vehicles": vehicles,
        "motors": motors,
        "makers": makers,
        "vehicle_year_ranges": vehicle_year_ranges,
        "exact_app_signatures": exact_app_signatures,
    }


def _build_exact_application_signature_set(aplicacoes: list[Aplicacao] | None) -> set[tuple[str, str, str]]:
    """Gera assinaturas canônicas das aplicações para comparação estrita."""
    signatures: set[tuple[str, str, str]] = set()

    for app in aplicacoes or []:
        veiculo_norm = _normalize_for_search(app.veiculo or "")
        motor_norm = _normalize_for_search(app.motor or "")
        ano_norm = _normalize_for_search(app.ano or "")

        if veiculo_norm and ano_norm:
            signatures.add((veiculo_norm, ano_norm, motor_norm))

    return signatures


def _score_related_product_relationship(produto: Produto, candidate: Produto) -> int:
    """Calcula um score de relacionamento entre dois produtos usando código, veículo, ano e motor."""
    score = 0

    selected_group_norm = _normalize_for_search(produto.grupo or "")
    candidate_group_norm = _normalize_for_search(candidate.grupo or "")
    if not selected_group_norm or not candidate_group_norm or selected_group_norm != candidate_group_norm:
        return 0

    selected_apps = _relation_list(produto.aplicacoes)
    candidate_apps = _relation_list(candidate.aplicacoes)
    selected_index = _build_application_relationship_index(selected_apps)
    candidate_index = _build_application_relationship_index(candidate_apps)

    selected_vehicles: set[str] = selected_index["vehicles"]
    candidate_vehicles: set[str] = candidate_index["vehicles"]
    shared_vehicles = selected_vehicles & candidate_vehicles

    # Quando há dados de aplicação em ambos os lados, exige ao menos um veículo em comum.
    if selected_vehicles and candidate_vehicles:
        if not shared_vehicles:
            return 0
        score += 180 + (min(len(shared_vehicles), 3) * 35)
    # Se somente um dos lados possui veículo, não há base confiável para sugerir.
    elif selected_vehicles or candidate_vehicles:
        return 0

    selected_code_norm = _normalize_for_search(produto.codigo or "")
    candidate_code_norm = _normalize_for_search(candidate.codigo or "")
    if selected_code_norm and candidate_code_norm:
        if selected_code_norm == candidate_code_norm:
            score += 400
        elif selected_code_norm[:4] and candidate_code_norm.startswith(selected_code_norm[:4]):
            score += 90

    selected_conversions_norm = _normalize_for_search(produto.conversoes or "")
    candidate_conversions_norm = _normalize_for_search(candidate.conversoes or "")
    if selected_code_norm and candidate_conversions_norm and selected_code_norm in candidate_conversions_norm:
        score += 220
    if candidate_code_norm and selected_conversions_norm and candidate_code_norm in selected_conversions_norm:
        score += 220

    score += 120

    selected_supplier_norm = _normalize_for_search(produto.fornecedor or "")
    candidate_supplier_norm = _normalize_for_search(candidate.fornecedor or "")
    if selected_supplier_norm and candidate_supplier_norm and selected_supplier_norm == candidate_supplier_norm:
        score += 60

    selected_app_signatures = _build_exact_application_signature_set(selected_apps)
    candidate_app_signatures = _build_exact_application_signature_set(candidate_apps)
    exact_overlap = selected_app_signatures & candidate_app_signatures
    if exact_overlap:
        score += min(len(exact_overlap), 4) * 140

    shared_motors = selected_index["motors"] & candidate_index["motors"]
    if shared_motors:
        score += min(len(shared_motors), 3) * 50

    shared_makers = selected_index["makers"] & candidate_index["makers"]
    if shared_makers:
        score += min(len(shared_makers), 2) * 20

    if shared_vehicles:
        overlapping_vehicle_ranges = 0
        for veiculo_norm in shared_vehicles:
            selected_ranges = selected_index["vehicle_year_ranges"].get(veiculo_norm, [])
            candidate_ranges = candidate_index["vehicle_year_ranges"].get(veiculo_norm, [])
            if selected_ranges and candidate_ranges and any(
                _ranges_overlap(selected_range, candidate_range)
                for selected_range in selected_ranges
                for candidate_range in candidate_ranges
            ):
                overlapping_vehicle_ranges += 1
        if overlapping_vehicle_ranges:
            score += min(overlapping_vehicle_ranges, 3) * 90

    for app in candidate_apps:
        veiculo_norm = _normalize_for_search(app.veiculo or "")
        motor_norm = _normalize_for_search(app.motor or "")
        ano_norm = _normalize_for_search(app.ano or "")
        maker_norm = _normalize_for_search(app.montadora or "")

        if veiculo_norm and veiculo_norm in selected_index["vehicles"]:
            score += 55
        if motor_norm and motor_norm in selected_index["motors"]:
            score += 45
        if maker_norm and maker_norm in selected_index["makers"]:
            score += 15

        if (veiculo_norm, ano_norm, motor_norm) in selected_index["exact_app_signatures"]:
            score += 120
        elif veiculo_norm and motor_norm:
            if veiculo_norm in selected_index["vehicles"] and motor_norm in selected_index["motors"]:
                score += 70
            elif veiculo_norm in selected_index["vehicles"] or motor_norm in selected_index["motors"]:
                score += 35

        if veiculo_norm and veiculo_norm in selected_index["vehicle_year_ranges"]:
            current_range = _parse_year_range(app.ano)
            if current_range != (-1, -1):
                ranges = selected_index["vehicle_year_ranges"].get(veiculo_norm, [])
                if any(_ranges_overlap(r, current_range) for r in ranges):
                    score += 50

    return score


def _is_conversion_brand_line(line: str) -> bool:
    """Heurística para identificar linhas de marca/fornecedor em conversões."""
    cleaned = (line or "").strip()
    if not cleaned:
        return False

    partes = cleaned.split()
    digit_count = sum(c.isdigit() for c in cleaned)

    def _token_looks_like_brand(token: str) -> bool:
        token = token.strip()
        if not token:
            return False

        token_sem_separadores = (
            token.replace("-", "")
            .replace("&", "")
            .replace("/", "")
            .replace(".", "")
            .replace("'", "")
        )
        return bool(token_sem_separadores) and token_sem_separadores.isalpha()

    # Linhas com dígitos e hífen costumam ser códigos, não fabricantes.
    if len(partes) == 1:
        return digit_count == 0 and _token_looks_like_brand(partes[0])

    # Compatibilidade com marcas com múltiplas palavras (ex.: "METAL LEVE").
    # Só aceita termos sem dígitos e com aparência de nome de fabricante.
    if 1 < len(partes) <= 4 and digit_count == 0 and all(_token_looks_like_brand(parte) for parte in partes):
        return True

    return False


# --- Criação dos Blueprints ---
main_bp = Blueprint("main", __name__)
auth_bp = Blueprint("auth", __name__)
admin_bp = Blueprint(
    "admin", __name__, url_prefix="/admin"
)  # Rotas de admin terão prefixo /admin

# --- Rotas Principais (main_bp) ---


@main_bp.route("/")
def index():
    """Página inicial que exibe a busca e a lista de montadoras com seus veículos."""
    aplicacoes = (
        db.session.query(Aplicacao.montadora, Aplicacao.veiculo)
        .distinct()
        .filter(Aplicacao.montadora.isnot(None), Aplicacao.montadora != "")
        .order_by(Aplicacao.montadora, Aplicacao.veiculo)
        .all()
    )

    montadoras_com_veiculos = collections.defaultdict(list)
    for montadora, veiculo in aplicacoes:
        montadoras_com_veiculos[montadora.strip().title()].append(veiculo)

    marcas_disponiveis = (
        db.session.query(Produto.fornecedor)
        .filter(Produto.fornecedor.isnot(None), Produto.fornecedor != "")
        .distinct()
        .order_by(Produto.fornecedor.asc())
        .all()
    )
    marcas_disponiveis = sorted({item[0].strip() for item in marcas_disponiveis if item and item[0]}, key=str.casefold)

    linhas_disponiveis = (
        db.session.query(Produto.grupo)
        .filter(Produto.grupo.isnot(None), Produto.grupo != "")
        .distinct()
        .order_by(Produto.grupo.asc())
        .all()
    )
    linhas_disponiveis = sorted({item[0].strip() for item in linhas_disponiveis if item and item[0]}, key=str.casefold)

    carousel_media = []
    try:
        latest_produtos = (
            Produto.query.filter(Produto.imagens.any())
            .order_by(Produto.id.desc())
            .limit(4) # type: ignore
            .options(selectinload(Produto.imagens)) # type: ignore
            .all()
        )
        for produto in latest_produtos:
            if not produto.imagens:
                continue
            imagem = produto.imagens[0]
            fname = imagem.filename
            _, ext = os.path.splitext(fname)
            ext = ext.lower().lstrip(".")
            media_type = "image" if ext in {"png", "jpg", "jpeg", "gif"} else "video"
            media_url = url_for("uploaded_file", filename=fname)
            carousel_media.append(
                {
                    "link_url": url_for("main.detalhe_peca", id=produto.id),
                    "url": media_url,
                    "type": media_type,
                    "filename": fname,
                    "produto_id": produto.id,
                    "alt": produto.nome,
                }
            )

        if not carousel_media:
            carousel_dir = os.path.join(APP_DATA_PATH, "uploads", "carousel")
            if os.path.exists(carousel_dir):
                allowed = {"png", "jpg", "jpeg", "gif", "mp4", "webm"}
                for fname in sorted(os.listdir(carousel_dir)):
                    if not fname or fname.startswith("."):
                        continue
                    _, ext = os.path.splitext(fname)
                    ext = ext.lower().lstrip(".")
                    if ext in allowed:
                        media_type = "image" if ext in {"png", "jpg", "jpeg", "gif"} else "video"
                        media_url = url_for("uploaded_file", filename=f"carousel/{fname}")
                        carousel_media.append({"url": media_url, "type": media_type, "filename": fname})
    except Exception:
        carousel_media = []

    return render_template(
        "index.html",
        montadoras_com_veiculos=dict(sorted(montadoras_com_veiculos.items())),
        marcas_disponiveis=marcas_disponiveis,
        linhas_disponiveis=linhas_disponiveis,
        show_top_search=False,
        carousel_media=carousel_media,
    )


@main_bp.route("/loja")
@login_required
def loja():
    """Loja interna do catálogo, acessível apenas para usuários autenticados."""
    config = carregar_config_loja()
    termo = request.args.get("termo", "").strip()
    montadora = request.args.get("montadora", "").strip()
    veiculo = request.args.get("veiculo", "").strip()
    grupo = request.args.get("grupo", "").strip()
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 24, type=int)
    sort_by = request.args.get("sort_by", "nome")
    sort_dir = request.args.get("sort_dir", "asc")
    preco_min = request.args.get("preco_min", type=float)
    preco_max = request.args.get("preco_max", type=float)

    allowed_per_page = {12, 24, 48, 96}
    if per_page not in allowed_per_page:
        per_page = 24
    if sort_by not in {"nome", "preco", "codigo"}:
        sort_by = "nome"
    if sort_dir not in {"asc", "desc"}:
        sort_dir = "asc"

    if preco_min is not None and preco_min < 0:
        preco_min = 0.0
    if preco_max is not None and preco_max < 0:
        preco_max = 0.0

    query = Produto.query.filter(Produto.ativo_loja.is_(True)).options(selectinload(Produto.imagens))
    if termo or montadora or veiculo or grupo:
        query = _build_search_query(
            termo=termo,
            codigo_produto="",
            montadora=montadora,
            aplicacao_termo=veiculo,
            grupo=grupo,
            medidas="",
            marca="",
        )
        query = query.filter(Produto.ativo_loja.is_(True))

    if preco_min is not None:
        query = query.filter((Produto.preco_loja.isnot(None)) & (Produto.preco_loja >= preco_min))
    if preco_max is not None:
        query = query.filter((Produto.preco_loja.isnot(None)) & (Produto.preco_loja <= preco_max))

    if sort_by == "preco":
        query = query.order_by(Produto.preco_loja.is_(None), Produto.preco_loja.asc() if sort_dir == "asc" else Produto.preco_loja.desc())
    elif sort_by == "codigo":
        query = query.order_by(Produto.codigo.asc() if sort_dir == "asc" else Produto.codigo.desc())
    else:
        query = query.order_by(Produto.nome.asc() if sort_dir == "asc" else Produto.nome.desc())

    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    produtos = pagination.items
    max_catalogo_total = 120
    if current_user.is_authenticated:
        max_catalogo_total = 180
    catalogo_total = (
        Produto.query
        .order_by(Produto.nome.asc())
        .limit(max_catalogo_total)
        .options(selectinload(Produto.imagens))
        .all()
    )

    montadoras_loja = (
        db.session.query(Aplicacao.montadora, Aplicacao.veiculo)
        .join(Produto, Produto.id == Aplicacao.produto_id)
        .filter(
            Produto.ativo_loja.is_(True),
            Aplicacao.montadora.isnot(None),
            Aplicacao.montadora != "",
            Aplicacao.veiculo.isnot(None),
            Aplicacao.veiculo != "",
        )
        .distinct()
        .order_by(Aplicacao.montadora.asc(), Aplicacao.veiculo.asc())
        .all()
    )
    montadoras_com_veiculos = collections.defaultdict(list)
    for montadora_db, veiculo_db in montadoras_loja:
        montadoras_com_veiculos[montadora_db.strip().title()].append(veiculo_db.strip())

    categorias_loja = (
        db.session.query(Produto.grupo)
        .filter(
            Produto.ativo_loja.is_(True),
            Produto.grupo.isnot(None),
            Produto.grupo != "",
        )
        .distinct()
        .order_by(Produto.grupo.asc())
        .all()
    )
    categorias_disponiveis = sorted(
        {item[0].strip() for item in categorias_loja if item and item[0]},
        key=str.casefold,
    )

    carousel_media = []
    try:
        latest_produtos = (
            Produto.query
            .filter(Produto.ativo_loja.is_(True), Produto.imagens.any())
            .order_by(Produto.id.desc())
            .limit(6)
            .options(selectinload(Produto.imagens))
            .all()
        )
        for produto in latest_produtos:
            if not produto.imagens:
                continue
            primeira_imagem = produto.imagens[0]
            media_url = url_for("uploaded_file", filename=primeira_imagem.filename)
            carousel_media.append(
                {
                    "url": media_url,
                    "type": "image",
                    "produto_id": produto.id,
                    "alt": produto.nome,
                    "name": produto.nome,
                    "preco": produto.preco_loja,
                }
            )
    except Exception:
        carousel_media = []

    return render_template(
        "loja/index.html",
        produtos=produtos,
        pagination=pagination,
        catalogo_total=catalogo_total,
        carousel_media=carousel_media,
        config_loja=config,
        termo_busca=termo,
        montadoras_com_veiculos=dict(sorted(montadoras_com_veiculos.items())),
        categorias_disponiveis=categorias_disponiveis,
        filtro_montadora=montadora,
        filtro_veiculo=veiculo,
        filtro_grupo=grupo,
        per_page=per_page,
        sort_by=sort_by,
        sort_dir=sort_dir,
    )


@main_bp.route("/loja/produto/<int:id>")
@login_required
def loja_produto(id):
    """Detalhe do produto em loja, com todas as aplicações e sugestões compatíveis."""
    produto = (
        db.session.query(Produto)
        .options(
            _selectinload_relationship(Produto.aplicacoes),
            _selectinload_relationship(Produto.imagens),
            _selectinload_relationship(Produto.similares),
        )
        .filter_by(id=id)
        .one_or_none()
    )
    if not produto or not produto.ativo_loja:
        flash("Este item não está disponível na loja no momento.", "warning")
        return redirect(url_for("main.loja"))

    aplicacoes_agrupadas = collections.defaultdict(list)
    for aplicacao in sorted(
        _relation_list(produto.aplicacoes),
        key=lambda app: (
            (app.montadora or "").strip(),
            (app.veiculo or "").strip(),
            (app.ano or "").strip(),
            (app.motor or "").strip(),
        ),
    ):
        montadora_chave = aplicacao.montadora or "Sem montadora"
        aplicacoes_agrupadas[montadora_chave].append(aplicacao)

    ids_ja_relacionados = {p.id for p in _relation_list(produto.similares)} | {produto.id}
    ignored_rows = (
        db.session.query(SugestaoIgnorada.sugestao_id)
        .filter(SugestaoIgnorada.produto_id == produto.id)
        .all()
    )
    ignored_ids = {r[0] for r in ignored_rows} if ignored_rows else set()

    query_sugestoes = Produto.query.filter(Produto.id.notin_(ids_ja_relacionados), Produto.ativo_loja.is_(True))
    if ignored_ids:
        query_sugestoes = query_sugestoes.filter(Produto.id.notin_(ignored_ids))
    if produto.grupo:
        query_sugestoes = query_sugestoes.filter(Produto.grupo == produto.grupo)

    candidatos = (
        query_sugestoes
        .options(
            _selectinload_relationship(Produto.aplicacoes),
            _selectinload_relationship(Produto.imagens),
        )
        .limit(80)
        .all()
    )

    sugestoes_similares_ranked = {}
    for candidato in candidatos:
        score = _score_related_product_relationship(produto, candidato)
        if score > 0:
            sugestoes_similares_ranked[candidato.id] = {"produto": candidato, "score": score}

    sugestoes_similares = [
        item["produto"]
        for item in sorted(
            sugestoes_similares_ranked.values(),
            key=lambda item: (-item["score"], _normalize_for_search(item["produto"].codigo or "")),
        )[:4]
    ]

    return render_template(
        "loja/produto.html",
        produto=produto,
        aplicacoes_agrupadas=dict(sorted(aplicacoes_agrupadas.items(), key=lambda item: item[0].casefold())),
        sugestoes_similares=sugestoes_similares,
    )


@main_bp.route("/debug_busca")
def debug_busca():
    """Rota de debug para verificar se o sistema de busca está funcionando"""
    if not current_user.is_authenticated or not (hasattr(current_user, 'is_admin') and current_user.is_admin):
        flash("Acesso restrito a administradores", "danger")
        return redirect(url_for('main.index'))
    
    import json
    from datetime import datetime
    
    debug_info: dict[str, Any] = {
        'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'status': 'OK'
    }
    
    try:
        # Testa conexão com banco
        total_produtos = Produto.query.count()
        total_aplicacoes = Aplicacao.query.count()
        debug_info['banco'] = {
            'produtos': total_produtos,
            'aplicacoes': total_aplicacoes,
            'status': 'Conectado'
        }
        
        # Testa função de busca
        query_teste = _build_search_query('', '', '', '', '', '')
        resultado_teste = query_teste.limit(1).all()
        debug_info['busca'] = {
            'funcional': True,
            'primeiro_produto': resultado_teste[0].nome if resultado_teste else 'N/A',
            'function_loaded': '_build_search_query carregada'
        }
        
    except Exception as e:
        debug_info['status'] = 'ERRO'
        debug_info['erro'] = str(e)
    
    return f"""
    <html><head><title>Debug Sistema CGI</title></head><body>
    <h1>🔍 Debug Sistema de Busca CGI</h1>
    <pre style="background:#f5f5f5;padding:20px;border-radius:5px;font-family:monospace;">
{json.dumps(debug_info, indent=2, ensure_ascii=False)}
    </pre>
    <p><a href="/">← Voltar à página inicial</a></p>
    </body></html>
    """


@main_bp.route("/buscar")
def buscar():
    """Página de resultados da busca."""
    page = request.args.get("page", 1, type=int)
    termo = request.args.get("termo", "")
    codigo_produto = request.args.get("codigo_produto", "")
    marca = request.args.get("marca", "")
    montadora = request.args.get("montadora", "")
    aplicacao_termo = request.args.get("aplicacao", "")
    grupo = request.args.get("grupo", "")
    medidas = request.args.get("medidas", "")
    
    # Novos parâmetros de medidas estruturadas
    largura = request.args.get("largura", "")
    altura = request.args.get("altura", "")
    comprimento = request.args.get("comprimento", "")
    diametro_externo = request.args.get("diametro_externo", "")
    diametro_interno = request.args.get("diametro_interno", "")
    elo = request.args.get("elo", "")
    estrias_internas = request.args.get("estrias_internas", "")
    estrias_externas = request.args.get("estrias_externas", "")
    
    sort_by = request.args.get("sort_by", "codigo")
    sort_dir = request.args.get("sort_dir", "asc")
    selected_id = request.args.get("selected_id", type=int)

    # A tela de resultados usa rolagem interna na tabela, então carregamos todos
    # os itens na primeira página para que o restante possa ser acessado pelo scroll.
    PER_PAGE = 5000
    query = _build_search_query(
        termo, codigo_produto, montadora, aplicacao_termo, grupo, medidas,
        largura=largura, altura=altura, comprimento=comprimento,
        diametro_externo=diametro_externo, diametro_interno=diametro_interno,
        elo=elo, estrias_internas=estrias_internas, estrias_externas=estrias_externas,
        marca=marca,
    )
    # A lista de resultados exibe apenas campos básicos. Carregar todas as
    # relações para milhares de produtos adiciona consultas e dados que não
    # são usados; aplicações só precisam ser antecipadas para o agrupamento.
    if montadora or aplicacao_termo:
        query = query.options(_selectinload_relationship(Produto.aplicacoes))

    # Define a coluna de ordenação
    order_column = Produto.codigo
    if sort_by in {"nome", "descricao"}:
        order_column = Produto.nome
    elif sort_by == "grupo":
        order_column = Produto.grupo
    elif sort_by == "fornecedor":
        order_column = Produto.fornecedor

    # Aplica a direção da ordenação
    if sort_dir == "desc":
        query = query.order_by(order_column.desc())
    else:
        query = query.order_by(order_column.asc())

    # Se a busca for por montadora ou aplicação, agrupamos os resultados por veículo.
    # Caso contrário, apenas paginamos a lista de produtos.
    resultados_agrupados = collections.defaultdict(list)
    if montadora or aplicacao_termo:
        pagination = query.distinct().paginate(
            page=page, per_page=PER_PAGE, error_out=False
        )
        produtos_paginados = pagination.items

        for produto in produtos_paginados:
            aplicacoes_relevantes = []
            for app in produto.aplicacoes:
                monta_ok = True
                if montadora:
                    monta_ok = _normalize_for_search(montadora) == _normalize_for_search(app.montadora or "")

                aplic_ok = True
                if aplicacao_termo:
                    aplicacao_normalizada = _normalize_for_search(aplicacao_termo)
                    veiculo_normalizado = _normalize_for_search(app.veiculo or "")
                    motor_normalizado = _normalize_for_search(app.motor or "")
                    aplic_ok = (aplicacao_normalizada == veiculo_normalizado or aplicacao_normalizada == motor_normalizado)

                if monta_ok and aplic_ok:
                    aplicacoes_relevantes.append(app)
            for aplicacao in aplicacoes_relevantes:
                chave_agrupamento = f"{aplicacao.montadora} {aplicacao.veiculo} {aplicacao.ano or ''}".strip()
                if produto not in resultados_agrupados[chave_agrupamento]:
                    resultados_agrupados[chave_agrupamento].append(produto)
        resultados_agrupados = dict(sorted(resultados_agrupados.items()))
    else:
        pagination = query.distinct().paginate(
            page=page, per_page=PER_PAGE, error_out=False
        )

    selected_produto = None
    if pagination.items:
        if selected_id:
            selected_produto = next((p for p in pagination.items if p.id == selected_id), None)
        selected_produto = selected_produto or pagination.items[0]

    # --- Lógica para agrupar conversões por marca ---
    grouped_conversions = collections.defaultdict(list)
    if selected_produto and selected_produto.conversoes:
        # Processa o campo de conversões linha por linha para manter a estrutura original
        linhas = [linha.strip() for linha in selected_produto.conversoes.splitlines() if linha.strip()]
        
        marca_atual = None
        for linha in linhas:
            # Heurística para identificar se a linha é uma marca/fornecedor ou um código.
            e_marca_provavel = _is_conversion_brand_line(linha)

            if e_marca_provavel:
                marca_atual = linha
                # Garante que a marca seja adicionada ao dicionário mesmo se não tiver códigos
                if marca_atual not in grouped_conversions:
                    grouped_conversions[marca_atual] = []
            elif marca_atual:
                # Se já temos uma marca, esta linha é um código associado a ela
                grouped_conversions[marca_atual].append(linha)

    related_products = []
    if selected_produto:
        ignored_rows = (
            db.session.query(SugestaoIgnorada.sugestao_id)
            .filter(SugestaoIgnorada.produto_id == selected_produto.id)
            .all()
        )
        ignored_ids = {r[0] for r in ignored_rows} if ignored_rows else set()

        selected_group_norm = _normalize_for_search(selected_produto.grupo or "")
        selected_supplier_norm = _normalize_for_search(selected_produto.fornecedor or "")
        selected_name_norm = _normalize_for_search(selected_produto.nome or "")
        selected_code_norm = _normalize_for_search(selected_produto.codigo or "")
        selected_measures_norm = _normalize_for_search(selected_produto.medidas or "")

        selected_name_tokens = {
            token
            for token in selected_name_norm.split()
            if len(token) >= 3
        }

        selected_apps = list(selected_produto.aplicacoes or [])
        selected_vehicles = {
            _normalize_for_search(app.veiculo or "")
            for app in selected_apps
            if app.veiculo
        }
        selected_motors = {
            _normalize_for_search(app.motor or "")
            for app in selected_apps
            if app.motor
        }
        selected_makers = {
            _normalize_for_search(app.montadora or "")
            for app in selected_apps
            if app.montadora
        }
        selected_vehicle_year_ranges = {}
        for app in selected_apps:
            veiculo_norm = _normalize_for_search(app.veiculo or "")
            year_range = _parse_year_range(app.ano)
            if veiculo_norm and year_range != (-1, -1):
                selected_vehicle_year_ranges.setdefault(veiculo_norm, []).append(year_range)

        ranked_related_map = {}

        def _register_related_candidate(candidate, score):
            if not candidate or candidate.id == selected_produto.id:
                return
            if candidate.id in ignored_ids:
                return
            previous = ranked_related_map.get(candidate.id)
            if not previous or score > previous["score"]:
                ranked_related_map[candidate.id] = {"produto": candidate, "score": score}

        def _score_product_similarity(candidate):
            return _score_related_product_relationship(selected_produto, candidate)

        # Similares definidos manualmente seguem prioridade alta, mas ainda respeitam ignorados.
        for similar in selected_produto.similares or []:
            _register_related_candidate(similar, 10000)

        # Filtros para encontrar candidatos relevantes
        candidate_filters = [Produto.id != selected_produto.id]
        if ignored_ids:
            candidate_filters.append(Produto.id.notin_(ignored_ids))

        # A busca por candidatos agora é restrita ao mesmo grupo.
        if selected_group_norm:
            candidate_filters.append(Produto.grupo == selected_produto.grupo)
        
        candidate_pool = (
            Produto.query
            .filter(*candidate_filters)
            .options(
                _selectinload_relationship(Produto.aplicacoes),
                _selectinload_relationship(Produto.imagens),
            )
            .limit(150) # Reduzido para focar em qualidade
            .all()
        )

        for candidate in candidate_pool:
            base_score = _score_product_similarity(candidate)
            if base_score > 0:
                _register_related_candidate(candidate, base_score)

        ranked_related = sorted(
            ranked_related_map.values(),
            key=lambda item: (
                -item["score"],
                _normalize_for_search(item["produto"].codigo or ""),
            ),
        )
        related_products = [item["produto"] for item in ranked_related[:4]]

    related_products_apps_sorted = {}
    if related_products:
        termo_normalizado = _normalize_for_search(termo)
        montadora_normalizada = _normalize_for_search(montadora)
        aplicacao_normalizada = _normalize_for_search(aplicacao_termo)
        selected_vehicles_for_related = set()
        selected_motors_for_related = set()
        selected_makers_for_related = set()
        if selected_produto:
            selected_vehicles_for_related = {
                _normalize_for_search(app.veiculo or "")
                for app in selected_produto.aplicacoes
                if app.veiculo
            }
            selected_motors_for_related = {
                _normalize_for_search(app.motor or "")
                for app in selected_produto.aplicacoes
                if app.motor
            }
            selected_makers_for_related = {
                _normalize_for_search(app.montadora or "")
                for app in selected_produto.aplicacoes
                if app.montadora
            }

        def _score_related_app(app):
            score = 0
            montadora_app = _normalize_for_search(app.montadora or "")
            veiculo_app = _normalize_for_search(app.veiculo or "")
            motor_app = _normalize_for_search(app.motor or "")
            conf_mtr_app = _normalize_for_search(app.conf_mtr or "")
            ano_app = _normalize_for_search(app.ano or "")

            if montadora_normalizada and montadora_app == montadora_normalizada:
                score += 90

            if aplicacao_normalizada:
                if veiculo_app == aplicacao_normalizada:
                    score += 120
                elif aplicacao_normalizada in veiculo_app:
                    score += 80

                if motor_app == aplicacao_normalizada:
                    score += 100
                elif aplicacao_normalizada in motor_app:
                    score += 70

                if conf_mtr_app == aplicacao_normalizada:
                    score += 90
                elif aplicacao_normalizada in conf_mtr_app:
                    score += 60

            if termo_normalizado:
                for campo in (veiculo_app, motor_app, conf_mtr_app, ano_app, montadora_app):
                    if campo == termo_normalizado:
                        score += 30
                    elif termo_normalizado in campo:
                        score += 15

            if veiculo_app and veiculo_app in selected_vehicles_for_related:
                score += 90
            if motor_app and motor_app in selected_motors_for_related:
                score += 55
            if montadora_app and montadora_app in selected_makers_for_related:
                score += 45

            # Critério de desempate leve: favorece linhas com mais dados preenchidos.
            score += int(bool(app.veiculo)) + int(bool(app.ano)) + int(bool(app.motor)) + int(bool(app.conf_mtr))
            return score

        for related in related_products:
            apps_ordenadas = sorted(
                related.aplicacoes,
                key=lambda app: (
                    -_score_related_app(app),
                    _normalize_for_search(app.veiculo or ""),
                    _normalize_for_search(app.ano or ""),
                ),
            )
            related_products_apps_sorted[related.id] = apps_ordenadas

    # Prepare search_args for template
    # search_args = {
    #     'termo': termo,
    #     'codigo_produto': codigo_produto,
    #     'montadora': montadora,
    #     'aplicacao': aplicacao_termo,
    #     'grupo': grupo,
    #     'medidas': medidas,
    #     'largura': largura,
    #     'altura': altura,
    #     'comprimento': comprimento,
    #     'diametro_externo': diametro_externo,
    #     'diametro_interno': diametro_interno,
    #     'elo': elo,
    #     'estrias_internas': estrias_internas,
    #     'estrias_externas': estrias_externas,
    #     'sort_by': sort_by,
    #     'sort_dir': sort_dir,
    # }
    search_args = request.args.copy()
    if selected_id:
        search_args['selected_id'] = str(selected_id)

    # Remove 'page' para que o macro de paginação possa injetá-lo sem duplicata
    search_args = {k: v for k, v in search_args.items() if v and k != 'page'}

    return render_template(
        "resultados.html",
        pagination=pagination,
        termo=termo,
        montadora=montadora,
        aplicacao_termo=aplicacao_termo,
        sort_by=sort_by,
        sort_dir=sort_dir,
        selected_produto=selected_produto,
        grouped_conversions=dict(grouped_conversions), # Passa os dados agrupados para o template
        related_products=related_products,
        related_products_apps_sorted=related_products_apps_sorted,
        resultados_agrupados=resultados_agrupados,
        search_args=search_args,
        is_admin=current_user.is_authenticated and getattr(current_user, 'is_admin', False),
        endpoint=request.endpoint,
        medidas_dict=_parsear_medidas_para_dict(selected_produto.medidas) if selected_produto else {},
    )


# Busca por placa removida — rota /api/lookup_plate excluída


@main_bp.route("/peca/<int:id>")
def detalhe_peca(id):
    """Exibe a página de detalhes de um produto específico."""
    
    # Captura contexto da pesquisa para priorizar aplicação
    veiculo_context = request.args.get("veiculo_context", "")
    montadora_context = request.args.get("montadora_context", "")
    
    produto = (
        db.session.query(Produto)
        .options(
            _selectinload_relationship(Produto.aplicacoes),
            _selectinload_relationship(Produto.imagens),
        )
        .filter_by(id=id)
        .one_or_none()
    )
    if not produto:
        flash("Produto não encontrado.", "danger")
        return redirect(url_for("main.index"))

    # Registra visualização no histórico de favoritos (se usuário autenticado)
    if current_user.is_authenticated:
        try:
            from routes_favoritos import registrar_visualizacao
            registrar_visualizacao(produto.id, origem='web')
        except Exception as e:
            # Log error silently but don't break page
            current_app.logger.warning(f"Erro ao registrar visualização: {str(e)}")

    aplicacoes_agrupadas = collections.defaultdict(list)
    
    # Função de ordenação que prioriza o veículo pesquisado
    def prioridade_aplicacao(app):
        # Normaliza para comparação (sem acentos, minúsculas)
        veiculo_app = _normalize_for_search(app.veiculo or "")
        montadora_app = _normalize_for_search(app.montadora or "")
        
        # Contexto normalizado da pesquisa
        veiculo_pesquisado = _normalize_for_search(veiculo_context)
        montadora_pesquisada = _normalize_for_search(montadora_context)
        
        # Verificação por contém (não exata): 'gol' bate 'vw gol', 'gol 1.0', etc.
        def _match(termo, campo):
            return bool(termo) and bool(campo) and (termo in campo or campo in termo)

        veic_match = _match(veiculo_pesquisado, veiculo_app)
        monta_match = _match(montadora_pesquisada, montadora_app)

        # Peso de prioridade (menor = maior prioridade)
        if veic_match and monta_match:
            peso_prioridade = 0
        elif veic_match:
            peso_prioridade = 1
        elif monta_match:
            peso_prioridade = 2
        else:
            peso_prioridade = 3
            
        # Retorna tupla: (peso_prioridade, montadora_ordenacao, veiculo_ordenacao)
        return (peso_prioridade, app.montadora or "ZZZ", app.veiculo or "")
    
    aplicacoes_produto = _relation_list(produto.aplicacoes)
    sorted_aplicacoes = sorted(aplicacoes_produto, key=prioridade_aplicacao)
    
    for aplicacao in sorted_aplicacoes:
        montadora_chave = aplicacao.montadora or "Sem Montadora"
        aplicacoes_agrupadas[montadora_chave].append(aplicacao)

    # Lógica para encontrar produtos sugeridos com base em código, veículo, ano e motor.
    ids_ja_relacionados = (
        {p.id for p in _relation_list(produto.similares)}
        | {p.id for p in _relation_list(getattr(produto, "similar_to", []))}
        | {produto.id}
    )

    # Carrega sugestões ignoradas para este produto e evita listá-las
    ignored_rows = (
        db.session.query(SugestaoIgnorada.sugestao_id)
        .filter(SugestaoIgnorada.produto_id == produto.id)
        .all()
    )
    ignored_ids = {r[0] for r in ignored_rows} if ignored_rows else set()

    query_sugestoes = Produto.query.filter(Produto.id.notin_(ids_ja_relacionados))
    if ignored_ids:
        query_sugestoes = query_sugestoes.filter(Produto.id.notin_(ignored_ids))
    selected_group_norm = _normalize_for_search(produto.grupo or "")
    if selected_group_norm:
        query_sugestoes = query_sugestoes.filter(Produto.grupo == produto.grupo)

    try:
        candidatos = (
            query_sugestoes
            .options(
                _selectinload_relationship(Produto.aplicacoes),
                _selectinload_relationship(Produto.imagens),
            )
            .limit(200)
            .all()
        )

        sugestoes_similares_ranked = {}
        for candidato in candidatos:
            score = _score_related_product_relationship(produto, candidato)
            if score > 0:
                sugestoes_similares_ranked[candidato.id] = {"produto": candidato, "score": score}

        sugestoes_similares = [
            item["produto"]
            for item in sorted(
                sugestoes_similares_ranked.values(),
                key=lambda item: (
                    -item["score"],
                    _normalize_for_search(item["produto"].codigo or ""),
                ),
            )[:4]
        ]
    except Exception as e:
        current_app.logger.error(f"Erro ao gerar sugestões similares para produto {produto.id}: {e}")
        sugestoes_similares = []

    # Agrupa conversões por marca (mesmo algoritmo da tela de resultados)
    grouped_conversions_detail = collections.defaultdict(list)
    if produto.conversoes:
        linhas = [l.strip() for l in produto.conversoes.splitlines() if l.strip()]
        marca_atual = None
        for linha in linhas:
            e_marca_provavel = _is_conversion_brand_line(linha)
            if e_marca_provavel:
                marca_atual = linha
                if marca_atual not in grouped_conversions_detail:
                    grouped_conversions_detail[marca_atual] = []
            elif marca_atual:
                grouped_conversions_detail[marca_atual].append(linha)
            else:
                grouped_conversions_detail.setdefault("", []).append(linha)

    voltar_url = request.referrer or url_for("main.index")
    ignore_referrer = [
        "/login",
        "/adicionar_peca",
        "/editar",
        "/configuracoes",
        "/gerenciar_usuarios",
    ]
    if any(x in voltar_url for x in ignore_referrer):
        # Se veio de uma página administrativa, voltar para a busca com os argumentos preservados
        # é mais útil do que voltar para o index.
        search_args = request.args.copy()
        search_args.pop(
            "page", None # type: ignore
        )  # Remove a página para voltar à primeira página da busca # type: ignore
        voltar_url = url_for("main.buscar", **search_args)  # type: ignore[arg-type]

    return render_template(
        "detalhe_peca.html",
        produto=produto,
        aplicacoes_agrupadas=aplicacoes_agrupadas,
        sugestoes_similares=sugestoes_similares,
        grouped_conversions=dict(grouped_conversions_detail),
        medidas_dict=_parsear_medidas_para_dict(produto.medidas),
        voltar_url=voltar_url,
        veiculo_context=veiculo_context,
        montadora_context=montadora_context,
    )


# --- Rotas de Autenticação (auth_bp) ---


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:  # type: ignore
        return redirect(url_for("main.index"))
    if request.method == "POST":
        username = request.form["username"]
        password = request.form["password"]
        remember_me = request.form.get("remember_me") == "on"
        user = User.query.filter_by(username=username).first()
        if user is None or not user.check_password(password):
            flash("Usuário ou senha inválidos.", "danger")
            return redirect(url_for("auth.login"))
        login_user(user, remember=remember_me)
        return redirect(url_for("main.index"))
    return render_template("login.html")


@auth_bp.route("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("main.index"))


# --- Rotas de Administração (admin_bp) ---


@admin_bp.before_request
@login_required
def require_admin():
    """Garante que todas as rotas neste blueprint sejam acessadas apenas por admins."""
    if not current_user.is_admin:  # type: ignore
        flash(
            "Acesso não autorizado. Apenas administradores podem acessar esta área.",
            "danger",
        )
        return redirect(url_for("main.index"))


@admin_bp.route("/peca/adicionar", methods=["GET", "POST"])
def adicionar_peca():
    if request.method == "POST":
        nome = request.form.get("nome", "").strip().upper()
        codigo = request.form.get("codigo", "").strip().upper()
        fornecedor = request.form.get("fornecedor", "").strip().upper()
        if not nome or not codigo:
            flash("Nome da Peça e Código são campos obrigatórios.", "danger")
            return redirect(url_for("admin.adicionar_peca"))

        # Permite códigos duplicados desde que sejam de fornecedores diferentes
        existente_mesmo_fornecedor = Produto.query.filter(
            func.upper(Produto.codigo) == codigo,
            func.upper(Produto.fornecedor) == fornecedor,
        ).first()
        if existente_mesmo_fornecedor:
            flash(
                f'O código "{codigo}" já está em uso para o fornecedor "{fornecedor}". Por favor, escolha outro.',
                "danger",
            )
            return redirect(url_for("admin.adicionar_peca"))

        try:
            # Processa os campos de medidas estruturados
            medidas_formatadas = _processar_medidas_estruturadas(request.form)
            
            novo_produto = Produto()
            novo_produto.nome = nome
            novo_produto.codigo = codigo
            novo_produto.grupo = request.form.get("grupo", "").strip().upper()
            novo_produto.fornecedor = request.form.get("fornecedor", "").strip().upper()
            novo_produto.conversoes = request.form.get("conversoes", "").strip().upper()
            novo_produto.medidas = medidas_formatadas
            novo_produto.observacoes = request.form.get("observacoes", "").strip().upper()
            db.session.add(novo_produto)
            db.session.flush()

            # Lógica de upload e download de imagens
            # A rota 'uploaded_file' está no app principal, não em um blueprint.
            # O caminho para salvar o arquivo deve ser o caminho do sistema, não uma URL.
            proxima_ordem = 0
            files = request.files.getlist("imagens")
            for file in files:
                if file and file.filename and allowed_file(file.filename):
                    _, ext = os.path.splitext(file.filename or "")
                    timestamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
                    imagem_filename = secure_filename( # type: ignore
                        f"{novo_produto.codigo}_{timestamp}{ext}"
                    )
                    file.save(os.path.join(APP_DATA_PATH, "uploads", imagem_filename))
                    nova_imagem = ImagemProduto()
                    nova_imagem.filename = imagem_filename
                    nova_imagem.ordem = proxima_ordem
                    novo_produto.imagens.append(nova_imagem)
                    proxima_ordem += 1

            for url_field in ("imagem_url", "imagem_url_2", "imagem_url_3"):
                imagem_url = request.form.get(url_field)
                if imagem_url:
                    downloaded_filename = download_image_from_url(
                        imagem_url,
                        os.path.join(APP_DATA_PATH, "uploads"),
                        product_code=novo_produto.codigo,
                    )
                    if downloaded_filename:
                        nova_imagem = ImagemProduto()
                        nova_imagem.filename = downloaded_filename
                        nova_imagem.ordem = proxima_ordem
                        novo_produto.imagens.append(nova_imagem)
                        proxima_ordem += 1

            # Lógica de similares
            similares_ids = [
                int(id)
                for id in request.form.get("similares_ids", "").split(",")
                if id.isdigit()
            ]
            produtos_similares = (
                Produto.query.filter(Produto.id.in_(similares_ids)).all()
                if similares_ids
                else []
            )
            _atualizar_similares_simetricamente(novo_produto, produtos_similares)

            # Processa aplicações
            aplicacoes_form = {}
            for key, value in request.form.items():
                if key.startswith("aplicacoes-"):
                    parts = key.split("-")
                    index, field = parts[1], parts[2]
                    aplicacoes_form.setdefault(index, {})[field] = value.strip().upper()

            for data in aplicacoes_form.values():
                if data.get("veiculo"):
                    # Nunca envie 'id' ao criar uma nova Aplicacao
                    filtered = {k: v for k, v in data.items() if k != "id"}
                    nova_aplicacao = Aplicacao()
                    nova_aplicacao.produto_id = novo_produto.id
                    for field, value in filtered.items():
                        setattr(nova_aplicacao, field, value)
                    db.session.add(nova_aplicacao)

            db.session.commit()
            invalidate_search_cache()
            flash("Produto adicionado com sucesso!", "success")
            return redirect(url_for("main.detalhe_peca", id=novo_produto.id))
        except Exception as e:
            db.session.rollback()
            flash(f"Ocorreu um erro inesperado ao adicionar o produto: {e}", "danger")

    datalists = _get_form_datalists(app_context=current_app)
    return render_template("adicionar_peca.html", **datalists)


@admin_bp.route("/loja/ativar-produto", methods=["POST"])
@login_required
def ativar_produto_loja():
    """Ativa um produto na loja interna com preço e estoque básicos."""
    if not current_user.is_authenticated or not getattr(current_user, "is_admin", False):
        flash("Acesso restrito a administradores.", "danger")
        return redirect(url_for("main.index"))

    produto_id = request.form.get("produto_id", type=int)
    if not produto_id:
        flash("Produto não informado para ativar na loja.", "danger")
        return redirect(url_for("main.index"))

    produto = Produto.query.get_or_404(produto_id)
    produto.ativo_loja = True
    if produto.preco_loja is None:
        produto.preco_loja = 0.0
    if produto.estoque_loja is None:
        produto.estoque_loja = 0

    db.session.commit()
    flash(f'Produto "{produto.nome}" ativado na loja com sucesso.', "success")
    return redirect(request.referrer or url_for("main.detalhe_peca", id=produto.id))


@admin_bp.route("/loja/desativar-produto", methods=["POST"])
@login_required
def desativar_produto_loja():
    """Remove um produto da loja interna sem excluir o cadastro do catálogo."""
    if not current_user.is_authenticated or not getattr(current_user, "is_admin", False):
        flash("Acesso restrito a administradores.", "danger")
        return redirect(url_for("main.index"))

    produto_id = request.form.get("produto_id", type=int)
    if not produto_id:
        flash("Produto não informado para remover da loja.", "danger")
        return redirect(url_for("main.index"))

    produto = Produto.query.get_or_404(produto_id)
    produto.ativo_loja = False
    db.session.commit()
    flash(f'Produto "{produto.nome}" removido da loja com sucesso.', "success")
    return redirect(request.referrer or url_for("main.detalhe_peca", id=produto.id))


@admin_bp.route("/loja/ativar-em-lote", methods=["POST"])
@login_required
def ativar_produtos_loja_em_lote():
    """Ativa vários produtos na loja interna em uma única operação."""
    if not current_user.is_authenticated or not getattr(current_user, "is_admin", False):
        flash("Acesso restrito a administradores.", "danger")
        return redirect(url_for("main.index"))

    produto_ids = request.form.getlist("produto_ids")
    ids_validos = []
    for valor in produto_ids:
        try:
            ids_validos.append(int(valor))
        except (TypeError, ValueError):
            continue

    if not ids_validos:
        flash("Selecione pelo menos um produto para adicionar à loja.", "warning")
        return redirect(request.referrer or url_for("main.index"))

    produtos = Produto.query.filter(Produto.id.in_(ids_validos)).all()
    if not produtos:
        flash("Nenhum produto válido foi encontrado para ativar na loja.", "warning")
        return redirect(request.referrer or url_for("main.index"))

    for produto in produtos:
        produto.ativo_loja = True
        if produto.preco_loja is None:
            produto.preco_loja = 0.0
        if produto.estoque_loja is None:
            produto.estoque_loja = 0

    db.session.commit()
    flash(f"{len(produtos)} produto(s) ativado(s) na loja com sucesso.", "success")
    return redirect(request.referrer or url_for("main.index"))


@admin_bp.route("/peca/<int:id>/editar", methods=["GET", "POST"])
def editar_peca(id):
    produto = (
        db.session.query(Produto)
        .options(
            _selectinload_relationship(Produto.aplicacoes), # type: ignore
            _selectinload_relationship(Produto.imagens), # type: ignore
            _selectinload_relationship(Produto.similares), # type: ignore
        )
        .get(id)
    )
    # Adiciona um cache de aplicações do produto principal para otimizar a comparação
    # com os similares. Isso evita recalcular a normalização para cada similar.
    if produto:
        produto.cached_app_signatures = {
            (
                _normalize_for_search(app.veiculo or ""),
                _normalize_for_search(app.ano or ""),
                _normalize_for_search(app.motor or ""),
            )
            for app in produto.aplicacoes
        }
    else:
        # Se o produto não for encontrado, redireciona com uma mensagem de erro.
        flash("Produto não encontrado.", "danger")
        return redirect(url_for("main.index"))


    if not produto:
        flash("Produto não encontrado.", "danger")
        return redirect(url_for("main.index"))

    voltar_url = request.referrer or url_for("main.detalhe_peca", id=id)

    if request.method == "POST":
        nome = request.form.get("nome", "").strip().upper()
        codigo = request.form.get("codigo", "").strip().upper()
        fornecedor = request.form.get("fornecedor", "").strip().upper()
        if not nome or not codigo:
            flash("Nome da Peça e Código são campos obrigatórios.", "danger")
            return redirect(url_for("admin.editar_peca", id=id))

        produto_existente = Produto.query.filter(
            func.upper(Produto.codigo) == codigo,
            func.upper(Produto.fornecedor) == fornecedor,
            Produto.id != id,
        ).first()
        if produto_existente:
            flash(
                f'O código "{codigo}" já está em uso para o fornecedor "{fornecedor}" pelo produto "{produto_existente.nome}".',
                "danger",
            )
            return redirect(url_for("admin.editar_peca", id=id))

        try:
            # Processa os campos de medidas estruturados
            medidas_formatadas = _processar_medidas_estruturadas(request.form)
            
            produto.nome = nome
            produto.codigo = codigo
            produto.grupo = request.form.get("grupo", "").strip().upper()
            produto.fornecedor = request.form.get("fornecedor", "").strip().upper()
            produto.conversoes = request.form.get("conversoes", "").strip().upper()
            produto.medidas = medidas_formatadas
            produto.observacoes = request.form.get("observacoes", "").strip().upper()
            produto.preco_loja = _parse_price_value(request.form.get("preco_loja"))
            produto.ativo_loja = request.form.get("ativo_loja") == "on"
            produto.estoque_loja = _parse_int_value(request.form.get("estoque_loja"), default=0)
            produto.descricao_loja = request.form.get("descricao_loja", "").strip()
            produto.mercado_livre_url = request.form.get("mercado_livre_url", "").strip() or None

            similares_ids = [
                int(id)
                for id in request.form.get("similares_ids", "").split(",")
                if id.isdigit()
            ]
            produtos_similares = (
                Produto.query.filter(Produto.id.in_(similares_ids)).all()
                if similares_ids
                else []
            )
            _atualizar_similares_simetricamente(produto, produtos_similares)

            aplicacoes_form = {}
            for key, value in request.form.items():
                if key.startswith("aplicacoes-"):
                    parts = key.split("-")
                    index, field = parts[1], parts[2]
                    aplicacoes_form.setdefault(index, {})[field] = value.strip().upper()

            aplicacoes_existentes_map = {
                str(app.id): app for app in _relation_list(produto.aplicacoes) if app.id
            }
            ids_aplicacoes_no_form = {
                data.get("id") for data in aplicacoes_form.values() if data.get("id")
            }

            for data in aplicacoes_form.values():
                if not data.get("veiculo"):
                    continue
                app_id = data.get("id")
                if app_id and app_id in aplicacoes_existentes_map:
                    aplicacao = aplicacoes_existentes_map[app_id]
                    for field, value in data.items():
                        if field != "id":
                            setattr(aplicacao, field, value)
                elif data.get("veiculo"):
                    # Nunca envie 'id' ao criar uma nova Aplicacao
                    filtered_new = {k: v for k, v in data.items() if k != "id"}
                    nova_aplicacao = Aplicacao()
                    nova_aplicacao.produto_id = produto.id
                    for field, value in filtered_new.items():
                        setattr(nova_aplicacao, field, value)
                    db.session.add(nova_aplicacao)

            ids_para_remover = (
                set(aplicacoes_existentes_map.keys()) - ids_aplicacoes_no_form
            )
            for app_id in ids_para_remover:
                db.session.delete(aplicacoes_existentes_map[app_id])

            proxima_ordem = max([img.ordem for img in _relation_list(produto.imagens)] + [-1]) + 1
            files = request.files.getlist("imagens")
            for file in files:
                if file and file.filename and allowed_file(file.filename):
                    _, ext = os.path.splitext(file.filename or "")
                    timestamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
                    imagem_filename = secure_filename( # type: ignore
                        f"{produto.codigo}_{timestamp}{ext}"
                    )
                    file.save(os.path.join(APP_DATA_PATH, "uploads", imagem_filename))
                    nova_imagem = ImagemProduto()
                    nova_imagem.filename = imagem_filename
                    nova_imagem.ordem = proxima_ordem
                    produto.imagens.append(nova_imagem)
                    proxima_ordem += 1

            for url_field in ("imagem_url", "imagem_url_2", "imagem_url_3"):
                imagem_url = request.form.get(url_field)
                if imagem_url:
                    downloaded_filename = download_image_from_url(
                        imagem_url,
                        os.path.join(APP_DATA_PATH, "uploads"),
                        product_code=produto.codigo,
                    )
                    if downloaded_filename:
                        nova_imagem = ImagemProduto()
                        nova_imagem.filename = downloaded_filename
                        nova_imagem.ordem = proxima_ordem
                        produto.imagens.append(nova_imagem)
                        proxima_ordem += 1

            ordem_imagens_str = request.form.get("ordem_imagens")
            if ordem_imagens_str:
                ordem_ids = ordem_imagens_str.split(",")
                imagens_existentes_map = {
                    str(img.id): img for img in _relation_list(produto.imagens) if img.id is not None
                }
                for i, img_id in enumerate(ordem_ids):
                    if img_id in imagens_existentes_map:
                        imagens_existentes_map[img_id].ordem = i

                novas_imagens = [img for img in _relation_list(produto.imagens) if img.id is None]
                for i, nova_img in enumerate(novas_imagens, start=len(ordem_ids)):
                    nova_img.ordem = i

            db.session.commit()
            invalidate_search_cache()
            flash("Produto atualizado com sucesso!", "success")
            return redirect(url_for("main.detalhe_peca", id=produto.id))
        except Exception as e:
            db.session.rollback()
            flash(f"Ocorreu um erro inesperado ao atualizar o produto: {e}", "danger")

    datalists = _get_form_datalists(app_context=current_app)
    medidas_dict = _parsear_medidas_para_dict(produto.medidas)
    return render_template(
        "editar_peca.html", produto=produto, voltar_url=voltar_url, 
        medidas_dict=medidas_dict, **datalists
    )


def _clonar_peca_impl(id):
    produto_original = (
        db.session.query(Produto)
        .options(
            db.joinedload(Produto.imagens),
            db.joinedload(Produto.aplicacoes),
            db.joinedload(Produto.similares),
        )
        .filter_by(id=id)
        .one_or_none()
    )

    if not produto_original:
        flash("Produto original não encontrado.", "danger")
        return redirect(url_for("main.index"))

    clone_suffix = f"CLONE-{datetime.now().strftime('%H%M%S')}"
    novo_produto = Produto()
    novo_produto.nome = produto_original.nome
    novo_produto.codigo = f"{produto_original.codigo}-{clone_suffix}"
    novo_produto.grupo = produto_original.grupo
    novo_produto.fornecedor = produto_original.fornecedor
    novo_produto.conversoes = produto_original.conversoes
    novo_produto.medidas = produto_original.medidas
    novo_produto.observacoes = produto_original.observacoes

    for imagem_original in _relation_list(produto_original.imagens):
        nova_imagem = ImagemProduto()
        nova_imagem.filename = imagem_original.filename
        nova_imagem.ordem = imagem_original.ordem
        novo_produto.imagens.append(nova_imagem)

    for similar in _relation_list(produto_original.similares):
        novo_produto.similares.append(similar)

    db.session.add(novo_produto)
    db.session.flush()

    for aplicacao_original in _relation_list(produto_original.aplicacoes):
        nova_aplicacao = Aplicacao()
        for c in aplicacao_original.__table__.columns:
            if c.name not in ["id", "produto_id"]:
                setattr(nova_aplicacao, c.name, getattr(aplicacao_original, c.name))
        novo_produto.aplicacoes.append(nova_aplicacao)

    db.session.commit()
    invalidate_search_cache()

    flash(
        "Produto clonado com sucesso! Por favor, revise o código e os outros dados.",
        "success",
    )
    return redirect(url_for("admin.editar_peca", id=novo_produto.id))


@admin_bp.route("/peca/<int:id>/clonar", methods=["GET"])
@login_required
def clonar_peca(id):
    if not current_user.is_admin:
        flash(
            "Acesso não autorizado. Apenas administradores podem acessar esta área.",
            "danger",
        )
        return redirect(url_for("main.index"))
    return _clonar_peca_impl(id)


@main_bp.route("/peca/<int:id>/clonar", methods=["GET"])
@login_required
def clonar_peca_alias(id):
    if not current_user.is_admin:
        flash(
            "Acesso não autorizado. Apenas administradores podem acessar esta área.",
            "danger",
        )
        return redirect(url_for("main.index"))
    return _clonar_peca_impl(id)


@admin_bp.route("/peca/<int:id>/excluir", methods=["POST"])
def excluir_peca(id):
    produto = (
        db.session.query(Produto)
        .options(db.joinedload(Produto.imagens))
        .filter_by(id=id)
        .one_or_none()
    )
    if not produto:
        flash("Produto não encontrado.", "danger")
        return redirect(url_for("main.index"))

    try:
        # 1. Remove todas as sugestões ignoradas relacionadas a este produto
        # (tanto como produto_id quanto como sugestao_id)
        db.session.query(SugestaoIgnorada).filter(
            db.or_(
                SugestaoIgnorada.produto_id == id,
                SugestaoIgnorada.sugestao_id == id
            )
        ).delete()

        # 2. Remove relações de similaridade (ambos os lados)
        db.session.query(similares_association).filter(
            db.or_(
                similares_association.c.produto_id == id,
                similares_association.c.similar_id == id
            )
        ).delete()

        # 3. Deleta as imagens do disco
        if produto.imagens:
            filenames_to_check = {img.filename for img in _relation_list(produto.imagens)}
            filenames_in_use_elsewhere = {
                res[0]
                for res in db.session.query(ImagemProduto.filename)
                .filter(
                    ImagemProduto.filename.in_(filenames_to_check),
                    ImagemProduto.produto_id != produto.id,
                )
                .distinct()
            }
            files_to_delete = filenames_to_check - filenames_in_use_elsewhere
            for filename in files_to_delete:
                try:
                    os.remove(os.path.join(APP_DATA_PATH, "uploads", filename))
                except OSError as e:
                    print(f"Erro ao tentar remover o arquivo de imagem {filename}: {e}")

        # 4. Deleta o produto
        db.session.delete(produto)
        db.session.commit()
        invalidate_search_cache()

        flash("Produto excluído com sucesso.", "success")
        return redirect(url_for("main.index"))
    except Exception as e:
        db.session.rollback()
        print(f"Erro ao excluir produto: {e}")
        flash(f"Erro ao excluir o produto: {str(e)}", "danger")
        return redirect(request.referrer or url_for("main.index"))


@admin_bp.route("/peca/<int:produto_id>/similar/<int:similar_id>/remover", methods=["POST", "DELETE"])
def remover_similar(produto_id, similar_id):
    """Remove a relação de similaridade entre dois produtos de forma simétrica.

    Suporta POST (form) e DELETE (AJAX). Retorna JSON em caso de DELETE, ou
    faz redirect de volta para a página de detalhe em caso de POST.
    """
    produto = db.session.get(Produto, produto_id)
    similar = db.session.get(Produto, similar_id)

    if not produto or not similar:
        if request.method == "DELETE":
            return {"success": False, "message": "Produto não encontrado."}, 404
        flash("Produto não encontrado.", "danger")
        return redirect(request.referrer or url_for("main.index"))

    try:
        # Remove a relação simétrica se existir
        if similar in produto.similares: # type: ignore
            produto.similares.remove(similar)
        if produto in similar.similares: # type: ignore
            similar.similares.remove(produto)

        db.session.commit()
        invalidate_search_cache()

        if request.method == "DELETE":
            return {"success": True, "message": "Similar removido com sucesso."}

        flash("Similar removido com sucesso.", "success")
        return redirect(url_for("main.detalhe_peca", id=produto.id))

    except Exception as e:
        db.session.rollback()
        if request.method == "DELETE":
            return {"success": False, "message": f"Erro no servidor: {e}"}, 500
        flash(f"Erro ao remover similar: {e}", "danger")
        return redirect(request.referrer or url_for("main.detalhe_peca", id=produto.id))


@admin_bp.route("/imagem/<int:id>/excluir", methods=["POST", "DELETE"])
def excluir_imagem(id):
    imagem = db.session.get(ImagemProduto, id)
    if not imagem:
        return (
            ({"success": False, "message": "Imagem não encontrada"}, 404)
            if request.method == "DELETE"
            else redirect(request.referrer or url_for("main.index"))
        )

    produto_id = imagem.produto_id
    filename = imagem.filename
    db.session.delete(imagem)
    db.session.commit()
    invalidate_search_cache()

    if ImagemProduto.query.filter_by(filename=filename).count() == 0:
        filepath = os.path.join(APP_DATA_PATH, "uploads", filename)
        if os.path.exists(filepath):
            try:
                os.remove(filepath)
            except OSError as e:
                print(f"Erro ao tentar remover o arquivo de imagem {filename}: {e}")

    if request.method == "DELETE":
        return {"success": True, "message": "Imagem excluída com sucesso."}
    else:
        flash("Imagem excluída com sucesso.", "success")
        return redirect(url_for("admin.editar_peca", id=produto_id))


@admin_bp.route("/aplicacao/<int:id>/excluir_ajax", methods=["DELETE"])
def excluir_aplicacao_ajax(id):
    """Exclui uma aplicação via AJAX e retorna uma resposta JSON."""
    aplicacao = db.session.get(Aplicacao, id)
    if not aplicacao:
        return {"success": False, "message": "Aplicação não encontrada"}, 404

    try:
        db.session.delete(aplicacao)
        db.session.commit()
        return {"success": True, "message": "Aplicação excluída com sucesso"}

    except Exception as e:
        db.session.rollback()
        print(f"Erro ao excluir aplicação: {e}")
        return {"success": False, "message": "Erro no servidor"}, 500


@admin_bp.route("/aplicacao/adicionar", methods=["GET", "POST"])
def adicionar_aplicacao():
    # Espera produto_id em query string ou form
    produto_id = request.values.get("produto_id", type=int)
    produto = db.session.get(Produto, produto_id) if produto_id else None
    if request.method == "POST":
        veiculo = request.form.get("veiculo", "").strip().upper()
        ano = request.form.get("ano", "").strip().upper()
        motor = request.form.get("motor", "").strip().upper()
        conf_mtr = request.form.get("conf_mtr", "").strip().upper()
        montadora = request.form.get("montadora", "").strip().upper()
        if not produto:
            flash("Produto não encontrado para adicionar aplicação.", "danger")
            return redirect(url_for("main.index"))
        if not veiculo:
            flash("Veículo é obrigatório.", "danger")
            return redirect(
                url_for("admin.gerenciar_aplicacoes", produto_id=produto.id)
            )
        nova = Aplicacao()
        nova.produto_id = produto.id
        nova.veiculo = veiculo
        nova.ano = ano
        nova.motor = motor
        nova.conf_mtr = conf_mtr
        nova.montadora = montadora
        db.session.add(nova)
        db.session.commit()
        flash("Aplicação adicionada com sucesso.", "success")
        return redirect(url_for("main.detalhe_peca", id=produto.id))

    # GET: renderiza o formulário mínimo
    return render_template("adicionar_aplicacao.html", produto=produto)


@admin_bp.route("/aplicacao/<int:id>/editar", methods=["GET", "POST"])
def editar_aplicacao(id):
    aplicacao = db.session.get(Aplicacao, id)
    if not aplicacao:
        flash("Aplicação não encontrada.", "danger")
        return redirect(url_for("main.index"))

    if request.method == "POST":
        aplicacao.veiculo = request.form.get("veiculo", "").strip().upper()
        aplicacao.ano = request.form.get("ano", "").strip().upper()
        aplicacao.motor = request.form.get("motor", "").strip().upper()
        aplicacao.conf_mtr = request.form.get("conf_mtr", "").strip().upper()
        db.session.commit()
        flash("Aplicação atualizada com sucesso.", "success")
        return redirect(url_for("main.detalhe_peca", id=aplicacao.produto_id))

    return render_template("editar_aplicacao.html", aplicacao=aplicacao)


@admin_bp.route("/aplicacoes/<int:produto_id>", methods=["GET", "POST"])
def gerenciar_aplicacoes(produto_id):
    produto = db.session.get(Produto, produto_id)
    if not produto:
        flash("Produto não encontrado.", "danger")
        return redirect(url_for("main.index"))

    if request.method == "POST":
        veiculo = request.form.get("veiculo", "").strip().upper()
        ano = request.form.get("ano", "").strip().upper()
        motor = request.form.get("motor", "").strip().upper()
        conf_mtr = request.form.get("conf_mtr", "").strip().upper()
        if not veiculo:
            flash("Veículo é obrigatório para a aplicação.", "danger")
            return redirect(
                url_for("admin.gerenciar_aplicacoes", produto_id=produto.id)
            )
        nova = Aplicacao()
        nova.produto_id = produto.id
        nova.veiculo = veiculo
        nova.ano = ano
        nova.motor = motor
        nova.conf_mtr = conf_mtr
        db.session.add(nova)
        db.session.commit()
        flash("Aplicação adicionada com sucesso.", "success")
        return redirect(url_for("admin.gerenciar_aplicacoes", produto_id=produto.id))

    return render_template("gerenciar_aplicacoes.html", produto=produto)


@admin_bp.route("/aplicacao/<int:id>/excluir", methods=["POST"])
def excluir_aplicacao(id):
    aplicacao = db.session.get(Aplicacao, id)
    if not aplicacao:
        flash("Aplicação não encontrada.", "danger")
        return redirect(url_for("main.index"))
    produto_id = aplicacao.produto_id
    try:
        db.session.delete(aplicacao)
        db.session.commit()
        flash("Aplicação excluída com sucesso.", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Erro ao excluir aplicação: {e}", "danger")
    return redirect(url_for("admin.gerenciar_aplicacoes", produto_id=produto_id))


@admin_bp.route("/gerenciar_usuarios")
def gerenciar_usuarios():
    _repair_null_user_ids()
    usuarios = User.query.filter(User.id.isnot(None)).order_by(User.id).all()
    return render_template("gerenciar_usuarios.html", usuarios=usuarios)


def _repair_null_user_ids():
    """Corrige IDs nulos de usuários em bancos legados mal migrados.

    Em algumas bases antigas, a coluna `user.id` ficou sem PK/auto incremento,
    permitindo inserções com `id` nulo. Isso quebra templates/rotas que dependem
    de `user.id`. Esta rotina atribui IDs sequenciais para registros nulos.
    """
    with db.engine.begin() as connection:
        missing_rows = connection.execute(
            text('SELECT rowid FROM "user" WHERE id IS NULL ORDER BY rowid')
        ).fetchall()

        if not missing_rows:
            return

        max_id = connection.execute(
            text('SELECT COALESCE(MAX(id), 0) FROM "user"')
        ).scalar() or 0

        for row in missing_rows:
            max_id += 1
            connection.execute(
                text('UPDATE "user" SET id = :new_id WHERE rowid = :row_id'),
                {"new_id": max_id, "row_id": row[0]},
            )


@admin_bp.route("/adicionar_usuario", methods=["POST"])
def adicionar_usuario():
    _repair_null_user_ids()
    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""

    if not username or not password:
        flash("Nome de usuário e senha são obrigatórios.", "danger")
        return redirect(url_for("admin.gerenciar_usuarios"))

    if User.query.filter_by(username=username).first():
        flash(f'O nome de usuário "{username}" já existe.', "danger")
    else:
        next_user_id = (db.session.query(func.max(User.id)).scalar() or 0) + 1
        new_user = User( # type: ignore
            username=username, # type: ignore
            is_admin=request.form.get("is_admin") == "on", # type: ignore
        )
        new_user.set_password(password) # type: ignore
        db.session.add(new_user)
        db.session.commit()
        flash(f'Usuário "{username}" criado com sucesso!', "success")

    return redirect(url_for("admin.gerenciar_usuarios"))


@admin_bp.route("/excluir_usuario/<int:user_id>", methods=["POST"])
def excluir_usuario(user_id):
    user_to_delete = db.session.get(User, user_id)
    if user_to_delete and user_to_delete.id != current_user.id and user_to_delete.username != "admin":  # type: ignore
        db.session.delete(user_to_delete)
        db.session.commit()
        flash(f'Usuário "{user_to_delete.username}" excluído com sucesso.', "success")
    else:
        flash(
            "Não é possível excluir este usuário (você mesmo, ou o admin principal).",
            "danger",
        )
    return redirect(url_for("admin.gerenciar_usuarios"))


@admin_bp.route("/mudar_senha_usuario/<int:user_id>", methods=["POST"])
def mudar_senha_usuario(user_id):
    user_to_update = db.session.get(User, user_id)
    new_password = request.form.get("new_password")
    if user_to_update and new_password:
        user_to_update.set_password(new_password)
        db.session.commit()
        flash(
            f'Senha do usuário "{user_to_update.username}" alterada com sucesso.',
            "success",
        )
    else:
        flash("Não foi possível alterar a senha.", "danger")
    return redirect(url_for("admin.gerenciar_usuarios"))


@admin_bp.route("/configuracoes", methods=["GET", "POST"])
def configuracoes():
    config = carregar_config_aparencia()
    loja_config = carregar_config_loja()

    if request.method == "POST":
        def form_value(name: str, default: Any) -> Any:
            return request.form.get(name, default) if name in request.form else default

        allowed_themes = {"padrao", "natal", "independencia", "corporativo"}
        if "tema" in request.form:
            tema = (request.form.get("tema", "padrao") or "padrao").strip().lower()
            config["tema"] = tema if tema in allowed_themes else config.get("tema", "padrao")
        else:
            config["tema"] = config.get("tema", "padrao")

        # Cor principal
        config["cor_principal"] = form_value("cor_principal", config.get("cor_principal", "#ff6600"))
        # Cores das colunas em Detalhes do Produto
        config["cor_coluna_conversoes"] = form_value("cor_coluna_conversoes", config.get("cor_coluna_conversoes", "#fff3cd"))
        config["cor_coluna_medidas"] = form_value("cor_coluna_medidas", config.get("cor_coluna_medidas", "#d1ecf1"))
        
        # Configurações de plano de fundo
        config["background_tipo"] = form_value("background_tipo", config.get("background_tipo", "cor"))
        config["background_cor"] = form_value("background_cor", config.get("background_cor", "#ffffff"))
        config["background_repeat"] = form_value("background_repeat", config.get("background_repeat", "no-repeat"))
        config["background_position"] = form_value("background_position", config.get("background_position", "center center"))
        config["background_size"] = form_value("background_size", config.get("background_size", "cover"))
        
        # Opacidade do plano de fundo
        if "background_opacity" in request.form:
            try:
                opacity = float(request.form.get("background_opacity", 1.0))
                config["background_opacity"] = max(0.0, min(1.0, opacity))
            except (ValueError, TypeError):
                config["background_opacity"] = config.get("background_opacity", 1.0)

        # Configurações visuais avançadas
        allowed_font_families = {"segoe", "roboto", "arial", "verdana", "georgia"}
        if "interface_font_family" in request.form:
            font_family = (request.form.get("interface_font_family", "segoe") or "segoe").strip().lower()
            config["interface_font_family"] = (
                font_family if font_family in allowed_font_families else config.get("interface_font_family", "segoe")
            )

        if "interface_font_size" in request.form:
            try:
                font_size = int(request.form.get("interface_font_size", 16))
            except (ValueError, TypeError):
                font_size = int(config.get("interface_font_size", 16))
            config["interface_font_size"] = max(13, min(22, font_size))

        if "card_border_radius" in request.form:
            try:
                card_radius = int(request.form.get("card_border_radius", 18))
            except (ValueError, TypeError):
                card_radius = int(config.get("card_border_radius", 18))
            config["card_border_radius"] = max(8, min(28, card_radius))

        allowed_shadow_levels = {"soft", "medium", "strong"}
        if "card_shadow_intensity" in request.form:
            shadow_level = (request.form.get("card_shadow_intensity", "medium") or "medium").strip().lower()
            config["card_shadow_intensity"] = (
                shadow_level if shadow_level in allowed_shadow_levels else config.get("card_shadow_intensity", "medium")
            )

        allowed_sidebar_positions = {"right", "left", "bottom"}
        if "results_sidebar_position" in request.form:
            sidebar_position = (request.form.get("results_sidebar_position", "right") or "right").strip().lower()
            config["results_sidebar_position"] = (
                sidebar_position if sidebar_position in allowed_sidebar_positions else config.get("results_sidebar_position", "right")
            )

        # Configurações da Loja Interna (arquivo separado do catálogo)
        loja_config = carregar_config_loja()
        loja_config["loja_titulo"] = form_value("loja_titulo", loja_config.get("loja_titulo", "Loja Interna")).strip() or "Loja Interna"
        loja_config["loja_subtitulo"] = form_value("loja_subtitulo", loja_config.get("loja_subtitulo", "Produtos disponíveis para venda dentro do catálogo.")).strip() or "Produtos disponíveis para venda dentro do catálogo."
        loja_config["loja_banner_cor"] = form_value("loja_banner_cor", loja_config.get("loja_banner_cor", "#0c2c52")).strip() or "#0c2c52"
        loja_config["loja_destaque_cor"] = form_value("loja_destaque_cor", loja_config.get("loja_destaque_cor", "#ff8c1a")).strip() or "#ff8c1a"
        loja_config["loja_carrossel_ativo"] = request.form.get("loja_carrossel_ativo") in {"on", "true", "1"}
        if "loja_itens_por_linha" in request.form:
            try:
                itens_por_linha = int(request.form.get("loja_itens_por_linha", 4))
                loja_config["loja_itens_por_linha"] = max(2, min(6, itens_por_linha))
            except (ValueError, TypeError):
                loja_config["loja_itens_por_linha"] = loja_config.get("loja_itens_por_linha", 4)
        salvar_config_loja(loja_config)
        
        # Pesquisa externa desabilitada permanentemente
        config["pesquisa_externa_ativa"] = False

        # Layout da página de resultados
        if "results_layout_columns" in request.form or "results_layout_order" in request.form:
            results_layout = config.get("results_layout", {})
            results_layout["columns"] = form_value(
                "results_layout_columns",
                results_layout.get("columns", "minmax(0, 1fr) minmax(0, 1fr) minmax(0, 1fr)"),
            )
            order_str = form_value("results_layout_order", "conversions,applications,details")
            ordered_blocks = [item.strip() for item in str(order_str).split(',') if item.strip()]
            if not ordered_blocks:
                ordered_blocks = ["conversions", "applications", "details"]
            results_layout["order"] = ordered_blocks
            config["results_layout"] = results_layout

        # Logo principal do sistema
        if "logo" in request.files:
            file = request.files["logo"]
            if file and file.filename and allowed_file(file.filename):
                logo_filename = "logo" + os.path.splitext(file.filename or "")[1]
                file.save(os.path.join(APP_DATA_PATH, "uploads", logo_filename))
                config["logo_path"] = logo_filename

        # Imagem de plano de fundo
        if "background_imagem" in request.files:
            file = request.files["background_imagem"]
            if file and file.filename and allowed_file(file.filename):
                bg_filename = "background" + os.path.splitext(file.filename or "")[1]
                file.save(os.path.join(APP_DATA_PATH, "uploads", bg_filename))
                config["background_imagem"] = bg_filename

        # Upload de ícones por montadora (inputs com nome: icon_<slug>)
        # Slug padrão: montadora em minúsculas, espaços -> '-', remover duplos '--'
        updated_icons = config.get("montadora_icons", {})
        for field_name, storage in request.files.items():
            if not field_name.startswith("icon_"):
                continue
            file = storage
            if not file or file.filename == "" or not allowed_file(file.filename):
                continue
            slug = field_name[len("icon_"):].strip().lower()
            # Garante um nome de arquivo consistente: icon_<slug>.<ext>
            _, ext = os.path.splitext(file.filename or "")
            safe_name = f"icon_{slug}{ext.lower()}"
            file.save(os.path.join(APP_DATA_PATH, "uploads", safe_name))
            updated_icons[slug] = safe_name

        config["montadora_icons"] = updated_icons

        salvar_config_aparencia(config)
        flash("Configurações salvas com sucesso!", "success")
        return redirect(url_for("admin.configuracoes"))

    # Montadoras distintas do banco para exibir na UI
    montadoras = (
        db.session.query(Aplicacao.montadora)
        .distinct()
        .filter(Aplicacao.montadora.isnot(None), Aplicacao.montadora != "")
        .order_by(Aplicacao.montadora)
        .all()
    )
    montadoras = [m[0] for m in montadoras]

    return render_template("configuracoes.html", config=config, config_loja=loja_config, montadoras=montadoras)


@admin_bp.route("/configuracoes/restaurar_cores", methods=["POST"])
def restaurar_cores_padrao():
    """Restaura as cores de aparência para os padrões originais do sistema."""
    config = carregar_config_aparencia()
    config["cor_principal"] = "#ff6600"
    config["cor_coluna_conversoes"] = "#fff3cd"
    config["cor_coluna_medidas"] = "#d1ecf1"
    config["background_tipo"] = "cor"
    config["background_cor"] = "#ffffff"
    config["background_imagem"] = None
    config["background_repeat"] = "no-repeat"
    config["background_position"] = "center center"
    config["background_size"] = "cover"
    config["background_opacity"] = 1.0
    config["interface_font_family"] = "segoe"
    config["interface_font_size"] = 16
    config["card_border_radius"] = 18
    config["card_shadow_intensity"] = "medium"
    config["results_sidebar_position"] = "right"
    config["tema"] = "padrao"
    salvar_config_aparencia(config)

    loja_config = carregar_config_loja()
    loja_config["loja_titulo"] = "Loja Interna"
    loja_config["loja_subtitulo"] = "Produtos disponíveis para venda dentro do catálogo."
    loja_config["loja_banner_cor"] = "#0c2c52"
    loja_config["loja_destaque_cor"] = "#ff8c1a"
    loja_config["loja_carrossel_ativo"] = True
    loja_config["loja_itens_por_linha"] = 4
    salvar_config_loja(loja_config)

    flash("Cores e configurações de aparência restauradas para o padrão com sucesso!", "success")
    return redirect(url_for("admin.configuracoes"))

@admin_bp.route("/catalogo/pdf")
@login_required
def catalogo_pdf():
    """Gera PDF com todo o catálogo de produtos (estilo semelhante ao PDF do carrinho)."""
    if not current_user.is_admin:
        flash('Acesso negado: apenas administradores podem gerar o catálogo.', 'danger')
        return redirect(url_for('admin.configuracoes'))

    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image as RLImage
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    import tempfile
    import time

    temp_file = tempfile.NamedTemporaryFile(delete=False, suffix='.pdf', prefix='catalogo_')
    temp_path = temp_file.name
    temp_file.close()

    try:
        produtos = Produto.query.options(
        _selectinload_relationship(Produto.imagens),
        _selectinload_relationship(Produto.aplicacoes),
    ).order_by(Produto.nome).all()
 # type: ignore
        doc = SimpleDocTemplate(temp_path, pagesize=A4, topMargin=2*cm, bottomMargin=2*cm, leftMargin=2*cm, rightMargin=2*cm)
        styles = getSampleStyleSheet()
        title_style = ParagraphStyle('Title', parent=styles['Heading1'], fontSize=18, textColor=colors.darkblue, alignment=TA_CENTER, spaceAfter=20)
        normal_style = styles['Normal']; normal_style.fontSize = 9
        name_style = ParagraphStyle('NameStyle', parent=normal_style, fontSize=10, leading=12, wordWrap='CJK')
        small_style = ParagraphStyle('SmallCell', parent=normal_style, fontSize=7, leading=8)

        story = []
        story.append(Paragraph('CATÁLOGO DE PEÇAS', title_style))
        story.append(Spacer(1,12))

        import re
        def wrap_and_truncate(text, chunk=20, max_total=800):
            if not text:
                return ''
            t = str(text)
            if len(t) > max_total:
                t = t[:max_total-3] + '...'
            pattern = re.compile(r"(\S{%d})" % chunk)
            return pattern.sub(lambda m: m.group(1) + '\u200b', t)

        table_data = []
        table_data.append([
            Paragraph('<b>Imagem</b>', normal_style),
            Paragraph('<b>Código</b>', normal_style),
            Paragraph('<b>Nome</b>', normal_style),
            Paragraph('<b>Fornecedor</b>', normal_style),
            Paragraph('<b>Ano</b>', normal_style),
            Paragraph('<b>Aplicações</b>', normal_style),
            Paragraph('<b>Motor</b>', normal_style),
        ])

        for produto in produtos:
            img_flowable = ''
            try:
                if produto.imagens:
                    fname = produto.imagens[0].filename
                    uploads_folder = current_app.config.get('UPLOAD_FOLDER')
                    if uploads_folder:
                        img_path = os.path.join(uploads_folder, fname)
                        if os.path.exists(img_path):
                            img_flowable = RLImage(img_path, width=1.8*cm, height=1.8*cm)
            except Exception:
                img_flowable = ''

            code_cell = Paragraph(produto.codigo or '', normal_style)
            name_text = wrap_and_truncate(produto.nome or '', chunk=20, max_total=300)
            name_cell = Paragraph(name_text, name_style)
            supplier_cell = Paragraph(produto.fornecedor or '', normal_style)

            apps_lines = []
            anos_list = []
            motors_list = []
            for aplicacao in produto.aplicacoes:
                parts = []
                if aplicacao.montadora:
                    parts.append(aplicacao.montadora)
                if aplicacao.veiculo:
                    parts.append(aplicacao.veiculo)
                apps_lines.append(' '.join(parts))
                anos_list.append(str(aplicacao.ano).strip() if aplicacao.ano else '')
                motors_list.append(str(aplicacao.motor).strip() if aplicacao.motor else '')

            if not apps_lines:
                apps_lines = ['Não informadas']
            if not anos_list:
                anos_list = ['']
            if not motors_list:
                motors_list = ['']

            app_list = [wrap_and_truncate(a, chunk=25, max_total=800) for a in apps_lines]
            max_rows = max(len(app_list), len(anos_list), len(motors_list))
            for i in range(max_rows):
                year_cell = anos_list[i] if i < len(anos_list) else ''
                motor_cell = motors_list[i] if i < len(motors_list) else ''
                app_cell = app_list[i] if i < len(app_list) else ''

                year_par = Paragraph(year_cell.replace('\n','<br/>'), small_style) if year_cell else Paragraph('', small_style)
                app_par = Paragraph(app_cell.replace('\n','<br/>'), small_style) if app_cell else Paragraph('', small_style)
                motor_par = Paragraph(motor_cell, small_style) if motor_cell else Paragraph('', small_style)

                if i == 0:
                    table_data.append([img_flowable, code_cell, name_cell, supplier_cell, year_par, app_par, motor_par])
                else:
                    table_data.append(['', '', '', '', year_par, app_par, motor_par])

        col_widths = [1.8*cm, 2.5*cm, 5.0*cm, 2.0*cm, 1.6*cm, 2.2*cm, 1.4*cm]
        products_table = Table(table_data, colWidths=col_widths, hAlign='LEFT')
        products_table.setStyle(TableStyle([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('GRID', (0, 0), (-1, -1), 0.4, colors.lightgrey),
            ('BACKGROUND', (0, 0), (-1, 0), colors.whitesmoke),
            ('FONTSIZE', (0, 0), (-1, -1), 8),
            ('LEFTPADDING', (0,0), (-1,-1), 4),
            ('RIGHTPADDING', (0,0), (-1,-1), 4),
        ]))

        story.append(products_table)
        story.append(Spacer(1, 16))

        footer = Paragraph('Documento gerado automaticamente pelo Sistema de Catálogo de Peças', ParagraphStyle('Footer', parent=normal_style, fontSize=8, textColor=colors.grey, alignment=TA_CENTER))
        story.append(footer)

        doc.build(story)

        return send_file(temp_path, as_attachment=True, download_name=f'catalogo_{datetime.now().strftime("%Y%m%d_%H%M%S")}.pdf', mimetype='application/pdf')

    except Exception as e:
        try:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
        except Exception:
            pass
        flash(f'Erro ao gerar catálogo PDF: {e}', 'danger')
        return redirect(url_for('admin.configuracoes'))


@admin_bp.route("/tarefas", methods=["GET"])
def pagina_tarefas():
    """Exibe a página para executar tarefas de importação e vinculação."""
    return render_template("tarefas.html", task_status=TASK_STATUS)


@admin_bp.route("/tarefas/status", methods=["GET"])
def status_tarefa():
    """Endpoint AJAX para obter o status da tarefa atual."""
    return jsonify(TASK_STATUS)


def _run_task_in_background(command_args, log_file_path):
    """Função genérica para executar um comando CLI em um subprocesso."""
    try:
        # Redireciona a saída padrão e de erro para um arquivo de log (modo binário para evitar problemas de encoding)
        # O processo filho escreverá bytes brutos; ao ler o log, o leitor poderá tentar decodificar com utf-8 e
        # fazer fallback para latin-1 se necessário.
        with open(log_file_path, "wb") as log_file:
            # Encontra o caminho para o executável python do ambiente virtual
            python_executable = sys.executable
            process = subprocess.Popen(
                [python_executable, "run.py"] + command_args,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
            process.wait()  # Espera o processo terminar

        # Lê o log para o status final (tenta decodificar em utf-8 com fallback)
        output = ""
        try:
            with open(log_file_path, "rb") as log_file:
                data = log_file.read()
            try:
                output = data.decode("utf-8")
            except Exception:
                output = data.decode("latin-1", errors="replace")
        except Exception as e:
            output = f"(não foi possível ler o arquivo de log: {e})"

        if process.returncode == 0:
            TASK_STATUS["status"] = (
                f"Concluído com sucesso às {datetime.now().strftime('%H:%M:%S')}"
            )
        else:
            TASK_STATUS["status"] = f"Falhou às {datetime.now().strftime('%H:%M:%S')}"

        TASK_STATUS["output"] = output

    except Exception as e:
        TASK_STATUS["status"] = "Erro crítico ao iniciar a tarefa."
        TASK_STATUS["output"] = str(e)


@admin_bp.route("/tarefas/importar_csv", methods=["POST"])
def tarefa_importar_csv():
    global TASK_STATUS
    if TASK_STATUS["status"].startswith("Executando"):
        flash("Uma tarefa já está em execução. Aguarde a sua conclusão.", "warning")
        return redirect(url_for("admin.pagina_tarefas"))

    if "csv_file" not in request.files or request.files["csv_file"].filename == "":
        flash("Nenhum arquivo CSV foi enviado.", "danger")
        return redirect(url_for("admin.pagina_tarefas"))

    file = request.files["csv_file"]
    filename = (file.filename or "").strip()
    if not filename.lower().endswith(".csv"):
        flash("Arquivo inválido. Por favor, envie um arquivo .csv.", "danger")
        return redirect(url_for("admin.pagina_tarefas"))

    temp_csv_path = os.path.join(
        APP_DATA_PATH,
        secure_filename(f"import_{datetime.now().strftime('%Y%m%d%H%M%S')}.csv"),
    )
    file.save(temp_csv_path)

    TASK_STATUS = {
        "status": "Executando: Importação de CSV...",
        "output": "Iniciando...",
    }
    log_file = os.path.join(APP_DATA_PATH, "task_import.log")
    thread = threading.Thread(
        target=_run_task_in_background, args=(["import-csv", temp_csv_path], log_file)
    )
    thread.start()

    flash("A importação foi iniciada em segundo plano.", "info")
    return redirect(url_for("admin.pagina_tarefas"))


@admin_bp.route("/tarefas/vincular_imagens", methods=["POST"])
def tarefa_vincular_imagens():
    global TASK_STATUS
    if TASK_STATUS["status"].startswith("Executando"):
        flash("Uma tarefa já está em execução. Aguarde a sua conclusão.", "warning")
        return redirect(url_for("admin.pagina_tarefas"))

    TASK_STATUS = {
        "status": "Executando: Vinculação de Imagens...",
        "output": "Iniciando...",
    }
    log_file = os.path.join(APP_DATA_PATH, "task_link_images.log")
    thread = threading.Thread(
        target=_run_task_in_background, args=(["link-images"], log_file)
    )
    thread.start()

    flash("A vinculação de imagens foi iniciada em segundo plano.", "info")
    return redirect(url_for("admin.pagina_tarefas"))


def _gerar_sql_dump_banco(db_path: str) -> str:
    """Gera um dump SQL completo do banco, forçando o checkpoint do WAL antes do backup.

    O SQLite em modo WAL pode manter transações recentes apenas no arquivo WAL até
    que o checkpoint seja executado. Se o backup for gerado antes disso, o dump SQL
    pode restaurar um estado antigo e ocultar as últimas alterações.
    """
    conn = sqlite3.connect(db_path)
    backup_conn = None
    try:
        try:
            conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
        except sqlite3.DatabaseError:
            # Bancos sem WAL ou em estados incompatíveis devem continuar com o dump.
            pass

        conn.commit()
        backup_conn = sqlite3.connect(":memory:")
        conn.backup(backup_conn)
        return "\n".join(backup_conn.iterdump())
    finally:
        if backup_conn is not None:
            backup_conn.close()
        conn.close()


def _verificar_foreign_keys_banco(db_path):
    """Verifica integridade das foreign keys no banco de dados"""
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        
        # Verifica especificamente problemas em compartilhamento_lista
        cursor.execute("""
            SELECT COUNT(*) FROM compartilhamento_lista 
            WHERE compartilhado_por NOT IN (SELECT id FROM user)
            OR compartilhado_com NOT IN (SELECT id FROM user)
        """)
        problemas = cursor.fetchone()[0]
        
        conn.close()
        return problemas == 0, problemas
    except Exception:
        return False, 0

def _corrigir_foreign_keys_automatico(db_path):
    """Correção automática de foreign keys órfãos"""
    try:
        print("[BACKUP] Corrigindo foreign keys órfãos automaticamente...")
        
        # Faz backup antes da correção
        backup_path = f"{db_path}.backup_before_fk_fix"
        import shutil
        shutil.copy2(db_path, backup_path)
        
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        
        # Remove registros órfãos
        cursor.execute("""
            DELETE FROM compartilhamento_lista 
            WHERE compartilhado_por NOT IN (SELECT id FROM user)
            OR compartilhado_com NOT IN (SELECT id FROM user)
        """)
        
        removidos = cursor.rowcount
        conn.commit()
        conn.close()
        
        print(f"[BACKUP] ✓ {removidos} registros órfãos removidos")
        return True
        
    except Exception as e:
        print(f"[BACKUP] ✗ Erro na correção automática: {e}")
        return False

@admin_bp.route("/backup")
@login_required
def backup():
    """Cria um backup completo do banco de dados e arquivos da aplicação."""
    print("[BACKUP] Iniciando processo de backup (streaming em memória)...")
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    backup_filename = f"backup_catalogo_{timestamp}.zip"
    source_db_path = os.path.join(APP_DATA_PATH, "catalogo.db")

    try:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            # Backup do banco de dados como SQL dump
            if os.path.exists(source_db_path):
                print("[BACKUP] Verificando integridade do banco...")
                
                # Verifica foreign keys antes do backup
                fk_integro, problemas_count = _verificar_foreign_keys_banco(source_db_path)
                
                if not fk_integro:
                    print(f"[BACKUP] ⚠ {problemas_count} problemas de foreign key detectados")
                    
                    # Tenta correção automática
                    if _corrigir_foreign_keys_automatico(source_db_path):
                        print("[BACKUP] ✓ Foreign keys corrigidos automaticamente")
                        flash("Problemas de integridade detectados e corrigidos automaticamente durante o backup.", "info")
                    else:
                        print("[BACKUP] ✗ Falha na correção automática")
                        flash("Problemas de integridade detectados. Backup pode falhar.", "warning")
                
                print("[BACKUP] Fazendo dump do banco de dados...")

                try:
                    db_dump = _gerar_sql_dump_banco(source_db_path)
                    zf.writestr("catalogo.db.sql", db_dump)
                    print("[BACKUP] ✓ Dump SQL do banco concluído")

                except sqlite3.OperationalError as e:
                    if "foreign key mismatch" in str(e):
                        print("[BACKUP] ⚠ Erro de foreign key no dump, tentando backup direto do arquivo...")
                        zf.write(source_db_path, "catalogo.db")
                        flash("Backup do arquivo de banco criado (SQL dump falhou devido a inconsistências)", "warning")
                        print("[BACKUP] ✓ Backup direto do arquivo .db concluído")
                    else:
                        raise e
                        
            else:
                print(f"[BACKUP] ⚠ Banco de dados não encontrado em: {source_db_path}")

            # Adiciona todos os outros arquivos (uploads, configs, etc)
            file_count = 0
            for root, _, files in os.walk(APP_DATA_PATH):
                for file in files:
                    if file.startswith("catalogo.db"):
                        continue
                    file_path = os.path.join(root, file)
                    arcname = os.path.relpath(file_path, APP_DATA_PATH)
                    zf.write(file_path, arcname)
                    file_count += 1
            
            print(f"[BACKUP] ✓ {file_count} arquivos adicionados ao backup")

        # Prepara buffer para envio
        buf.seek(0)
        print(f"[BACKUP] ✓ Backup preparado em memória: {backup_filename}")
        flash(f"Backup criado com sucesso! Iniciando download: {backup_filename}", "success")
        return send_file(buf, as_attachment=True, download_name=backup_filename, mimetype="application/zip")

    except Exception as e:
        print(f"[BACKUP] ✗ ERRO: {e}")
        import traceback
        traceback.print_exc()
        flash(f"Erro ao criar o backup: {e}", "danger")
        return redirect(url_for("admin.configuracoes"))


@admin_bp.route("/restaurar", methods=["POST"])
def restaurar():
    if "backup_file" not in request.files:
        flash("Nenhum arquivo de backup foi enviado.", "danger")
        return redirect(url_for("admin.configuracoes"))

    file = request.files["backup_file"]
    filename = (file.filename or "").strip()
    if filename == "" or not filename.lower().endswith(".zip"):
        flash("Arquivo inválido. Por favor, envie um arquivo .zip.", "danger") # type: ignore
        return redirect(url_for("admin.configuracoes"))

    restore_filepath = os.path.join(APP_DATA_PATH, "backup_para_restaurar.zip")
    file.save(restore_filepath)

    is_sql_backup = False
    with zipfile.ZipFile(restore_filepath, "r") as zf:
        if "catalogo.db.sql" in zf.namelist():
            is_sql_backup = True

    if is_sql_backup:
        # Evita tentar sobrescrever o banco em tempo de execução (causa
        # "arquivo em uso" no Windows). Em vez disso, grava o zip recebido
        # e solicita um reinício para que a restauração seja feita na
        # inicialização (seguro, pois a app estará parada).
        restart_trigger_file = os.path.join(APP_DATA_PATH, "RESTART_REQUIRED")
        try:
            with open(restart_trigger_file, "w") as f:
                f.write("restart")
        except Exception:
            # Se não conseguir escrever o gatilho, ao menos informe o usuário
            flash(
                "Backup recebido, mas não foi possível agendar a restauração. Pare o servidor manualmente e coloque 'backup_para_restaurar.zip' em APP_DATA_PATH.",
                "warning",
            )
            return redirect(url_for("admin.configuracoes"))

        # Mostra tela de reiniciando (a lógica em run.py irá executar a restauração
        # ao detectar o arquivo 'backup_para_restaurar.zip' durante a inicialização).
        return render_template("reiniciando.html")
    else:
        restart_trigger_file = os.path.join(APP_DATA_PATH, "RESTART_REQUIRED")
        with open(restart_trigger_file, "w") as f:
            f.write("restart")
        return render_template("reiniciando.html")


@admin_bp.route("/exportar/csv")
def exportar_csv():
    # Reutiliza os mesmos parâmetros da busca
    args = request.args.copy()
    query = _build_search_query(
        args.get("termo", ""),
        args.get("codigo_produto", ""),
        args.get("montadora", ""),
        args.get("aplicacao", ""),
        args.get("grupo", ""),
        args.get("medidas", ""),
    )
    resultados = query.options(db.joinedload(Produto.aplicacoes)).all()

    def generate():
        yield "codigo,nome,grupo,fornecedor,conversoes,medidas,observacoes,aplicacoes_json\n"
        for produto in resultados:
            aplicacoes_list = [
                {
                    "veiculo": app.veiculo,
                    "ano": app.ano,
                    "motor": app.motor,
                    "conf_mtr": app.conf_mtr,
                    "montadora": app.montadora,
                }
                for app in produto.aplicacoes
            ]
            aplicacoes_json = json.dumps(aplicacoes_list, ensure_ascii=False)
            row_data = [
                produto.codigo or "",
                produto.nome or "",
                produto.grupo or "",
                produto.fornecedor or "",
                produto.conversoes or "",
                produto.medidas or "",
                produto.observacoes or "",
                aplicacoes_json,
            ]
            # Escapa aspas duplas dentro dos campos e envolve cada campo com aspas
            row = (
                ",".join(
                    [f'"{str(field).replace(chr(34), chr(34) * 2)}"' for field in row_data]
                )
                + "\n"
            )
            yield row

    return Response(
        generate(),
        mimetype="text/csv",
        headers={"Content-disposition": "attachment; filename=export_pecas.csv"},
    )


# --- Rotas de API (para AJAX) ---


@main_bp.route("/api/check_codigo")
@login_required
def check_codigo():
    """Verifica se um código de produto já existe no banco de dados (via AJAX)."""
    codigo = request.args.get("codigo", type=str)
    produto_id = request.args.get("produto_id", type=int)

    if not codigo:
        return {"exists": False}

    query = Produto.query.filter(Produto.codigo == codigo)
    if produto_id is not None:
        query = query.filter(Produto.id != int(produto_id))

    produto_existente = query.first()
    return {
        "exists": bool(produto_existente),
        "nome": getattr(produto_existente, "nome", None),
    }


@main_bp.route("/api/buscar_pecas_similares")
@login_required
def buscar_pecas_similares():
    """Busca peças para o campo de autocompletar de similares."""
    termo_busca = request.args.get("q", "").strip()
    produto_atual_id = request.args.get("exclude_id", type=int)

    if not termo_busca or len(termo_busca) < 2:
        return {"items": []}

    query = Produto.query.filter(
        or_(
            Produto.codigo.ilike(f"%{termo_busca}%"),
            Produto.nome.ilike(f"%{termo_busca}%"),
        )
    )
    if produto_atual_id:
        query = query.filter(Produto.id != produto_atual_id)

    resultados = query.limit(10).all()
    items = [{"id": p.id, "codigo": p.codigo, "nome": p.nome} for p in resultados]
    return {"items": items}


@main_bp.route("/api/get_montadora")
@login_required
def get_montadora_for_veiculo():
    """Busca a montadora mais provável para um determinado veículo."""
    veiculo = request.args.get("veiculo", "").strip().upper()
    if not veiculo:
        return {"montadora": None}

    # Usa comparação exata para evitar matches parciais (ex: A1 vs A10)
    aplicacao = (
        Aplicacao.query.filter(func.upper(Aplicacao.veiculo) == veiculo)
        .order_by(Aplicacao.id.desc())
        .first()
    )
    
    # Se não encontrar com comparação exata, tenta busca mais flexível
    if not aplicacao:
        aplicacao = (
            Aplicacao.query.filter(
                db.or_(
                    Aplicacao.veiculo.ilike(f"% {veiculo} %"),
                    Aplicacao.veiculo.ilike(f"{veiculo} %"),
                    Aplicacao.veiculo.ilike(f"% {veiculo}"),
                    Aplicacao.veiculo.ilike(veiculo)
                )
            )
            .order_by(Aplicacao.id.desc())
            .first()
        )
    return {"montadora": aplicacao.montadora if aplicacao else None}


# --- Rota de Atualização da Aplicação ---


@admin_bp.route("/atualizar_aplicacao", methods=["POST"])
def atualizar_aplicacao():
    """
    Baixa o pacote de atualização, o salva e cria o gatilho para
    que o run.py possa instalar a atualização ao reiniciar.
    """
    update_info = current_app.config.get("UPDATE_INFO")
    if not update_info or "download_url" not in update_info:
        flash("Nenhuma informação de atualização encontrada.", "danger")
        return redirect(url_for("main.index"))

    try:
        print(f"Baixando atualização de: {update_info['download_url']}")
        response = requests.get(
            update_info["download_url"], stream=True, timeout=300
        )  # Timeout de 5 minutos
        response.raise_for_status()

        update_package_path = os.path.join(APP_DATA_PATH, "update_package.zip")
        with open(update_package_path, "wb") as f:
            shutil.copyfileobj(response.raw, f)

        # Cria o arquivo "gatilho" para sinalizar que a aplicação deve reiniciar e atualizar
        restart_trigger_file = os.path.join(APP_DATA_PATH, "RESTART_FOR_UPDATE")
        with open(restart_trigger_file, "w") as f:
            f.write("restart_for_update")

        return render_template(
            "reiniciando.html",
            mensagem="Atualização baixada! A aplicação será reiniciada para instalar...",
        )

    except requests.exceptions.RequestException as e:
        flash(f"Erro ao baixar o pacote de atualização: {e}", "danger")
        return redirect(url_for("main.index"))


@admin_bp.route("/peca/<int:produto_id>/sugestao/<int:sugestao_id>/ignorar", methods=["POST", "DELETE"])
def ignorar_sugestao(produto_id, sugestao_id):
    """Marca uma sugestão como ignorada (POST) ou remove a marcação (DELETE).

    POST: cria registro em SugestaoIgnorada para persistir que a sugestão não deve
    mais ser exibida para o produto.

    DELETE: remove o registro, permitindo que a sugestão volte a aparecer.
    Retorna JSON para uso por AJAX e faz redirect/flash quando chamada por POST em formulários.
    """
    produto = db.session.get(Produto, produto_id)
    sugestao = db.session.get(Produto, sugestao_id)

    if not produto or not sugestao:
        if request.method == "DELETE":
            return {"success": False, "message": "Produto ou sugestão não encontrado."}, 404
        flash("Produto ou sugestão não encontrado.", "danger")
        return redirect(request.referrer or url_for("main.index"))

    try:
        existing = (
            db.session.query(SugestaoIgnorada)
            .filter_by(produto_id=produto.id, sugestao_id=sugestao.id)
            .one_or_none()
        )

        if request.method == "POST":
            if not existing:
                novo = SugestaoIgnorada()
                novo.produto_id = produto.id
                novo.sugestao_id = sugestao.id
                db.session.add(novo)
                db.session.commit()
            if request.is_json or request.method == "POST":
                return {"success": True, "message": "Sugestão ignorada."}
            flash("Sugestão ignorada.", "success")
            return redirect(url_for("main.detalhe_peca", id=produto.id))

        # DELETE
        if existing:
            db.session.delete(existing)
            db.session.commit()
        return {"success": True, "message": "Ignorar removido."}

    except Exception as e:
        db.session.rollback()
        if request.method == "DELETE":
            return {"success": False, "message": f"Erro: {e}"}, 500
        flash(f"Erro ao processar a solicitação: {e}", "danger")
        return redirect(request.referrer or url_for("main.detalhe_peca", id=produto.id))


# --- Rotas de Contatos ---

@main_bp.route("/contatos")
@login_required
def listar_contatos():
    """Lista todos os contatos"""
    page = request.args.get('page', 1, type=int)
    termo = request.args.get('termo', '', type=str)
    favoritos_apenas = request.args.get('favoritos', False, type=bool)
    
    query = Contato.query
    
    if termo:
        termo_norm = _normalize_for_search(termo)
        query = query.filter(
            or_(
                func.lower(Contato.nome).contains(termo_norm),
                func.lower(Contato.empresa).contains(termo_norm),
                func.lower(Contato.telefone).contains(termo_norm),
                func.lower(Contato.email).contains(termo_norm)
            )
        )
    
    if favoritos_apenas:
        query = query.filter(Contato.favorito == True)
    
    contatos = query.order_by(Contato.favorito.desc(), Contato.nome).paginate(
        page=page, per_page=20, error_out=False
    )
    
    return render_template('contatos/listar_contatos.html', 
                         contatos=contatos, 
                         termo=termo, 
                         favoritos_apenas=favoritos_apenas)


@main_bp.route("/contatos/adicionar", methods=['GET', 'POST'])
@login_required
def adicionar_contato():
    """Adiciona um novo contato"""
    if request.method == 'POST':
        try:
            contato = Contato()
            contato.nome = request.form['nome'].strip()
            contato.empresa = request.form.get('empresa', '').strip() or None
            contato.telefone = request.form.get('telefone', '').strip() or None
            contato.whatsapp = request.form.get('whatsapp', '').strip() or None
            contato.email = request.form.get('email', '').strip() or None
            contato.cargo = request.form.get('cargo', '').strip() or None
            contato.endereco = request.form.get('endereco', '').strip() or None
            contato.observacoes = request.form.get('observacoes', '').strip() or None
            contato.favorito = bool(request.form.get('favorito'))
            
            db.session.add(contato)
            db.session.commit()
            
            flash('Contato adicionado com sucesso!', 'success')
            return redirect(url_for('main.listar_contatos'))
            
        except Exception as e:
            db.session.rollback()
            flash(f'Erro ao adicionar contato: {str(e)}', 'danger')
    
    return render_template('contatos/adicionar_contato.html')


@main_bp.route("/contatos/<int:id>/editar", methods=['GET', 'POST'])
@login_required
def editar_contato(id):
    """Edita um contato existente"""
    contato = Contato.query.get_or_404(id)
    
    if request.method == 'POST':
        try:
            contato.nome = request.form['nome'].strip()
            contato.empresa = request.form.get('empresa', '').strip() or None
            contato.telefone = request.form.get('telefone', '').strip() or None
            contato.whatsapp = request.form.get('whatsapp', '').strip() or None
            contato.email = request.form.get('email', '').strip() or None
            contato.cargo = request.form.get('cargo', '').strip() or None
            contato.endereco = request.form.get('endereco', '').strip() or None
            contato.observacoes = request.form.get('observacoes', '').strip() or None
            contato.favorito = bool(request.form.get('favorito'))
            
            db.session.commit()
            
            flash('Contato atualizado com sucesso!', 'success')
            return redirect(url_for('main.listar_contatos'))
            
        except Exception as e:
            db.session.rollback()
            flash(f'Erro ao atualizar contato: {str(e)}', 'danger')
    
    return render_template('contatos/editar_contato.html', contato=contato)


@main_bp.route("/contatos/<int:id>/deletar", methods=['POST'])
@login_required
def deletar_contato(id):
    """Deleta um contato"""
    if not current_user.is_admin:
        flash('Apenas administradores podem deletar contatos.', 'danger')
        return redirect(url_for('main.listar_contatos'))
    
    contato = Contato.query.get_or_404(id)
    
    try:
        db.session.delete(contato)
        db.session.commit()
        flash(f'Contato "{contato.nome}" deletado com sucesso!', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Erro ao deletar contato: {str(e)}', 'danger')
    
    return redirect(url_for('main.listar_contatos'))


@main_bp.route("/contatos/<int:id>/favorito", methods=['POST'])
@login_required
def toggle_favorito_contato(id):
    """Alterna o status de favorito de um contato"""
    contato = Contato.query.get_or_404(id)
    
    try:
        contato.favorito = not contato.favorito
        db.session.commit()
        
        status = "adicionado aos" if contato.favorito else "removido dos"
        flash(f'Contato {status} favoritos!', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Erro ao atualizar favorito: {str(e)}', 'danger')
    
    return redirect(request.referrer or url_for('main.listar_contatos'))


@main_bp.route("/contatos/<int:id>/whatsapp")
@login_required
def abrir_whatsapp(id):
    """Abre o WhatsApp para o contato"""
    contato = Contato.query.get_or_404(id)
    
    if not contato.whatsapp:
        flash('Este contato não possui WhatsApp cadastrado.', 'warning')
        return redirect(url_for('main.listar_contatos'))
    
    numero_formatado = contato.whatsapp_formatado
    if not numero_formatado:
        flash('Número de WhatsApp inválido.', 'danger')
        return redirect(url_for('main.listar_contatos'))
    
    # Redireciona para o WhatsApp Web
    whatsapp_url = f"https://wa.me/{numero_formatado}"
    
    return redirect(whatsapp_url)


# ==================== ROTAS DO CARRINHO ====================

@main_bp.route("/carrinho")
@login_required
def visualizar_carrinho():
    """Exibe os itens do carrinho"""
    summary = get_cart_summary()
    return render_template('carrinho/visualizar_carrinho.html', 
                         cart_summary=summary)


@main_bp.route("/carrinho/adicionar", methods=["POST"])
@login_required
def adicionar_ao_carrinho():
    """Adiciona um produto ao carrinho"""
    produto_id = request.form.get('produto_id', type=int)
    quantidade = request.form.get('quantidade', 1, type=int)
    observacoes = request.form.get('observacoes', '')
    
    if not produto_id:
        flash('Produto não encontrado.', 'danger')
        return redirect(request.referrer or url_for('main.index'))
    
    produto = Produto.query.get_or_404(produto_id)
    
    if add_to_cart(produto_id, quantidade, observacoes):
        flash(f'"{produto.nome}" foi adicionado ao carrinho!', 'success')
    else:
        flash('Erro ao adicionar produto ao carrinho.', 'danger')
    
    return redirect(request.referrer or url_for('main.visualizar_carrinho'))


@main_bp.route("/carrinho/remover", methods=["POST"])
@login_required
def remover_do_carrinho():
    """Remove um produto do carrinho"""
    produto_id = request.form.get('produto_id', type=int)
    
    if not produto_id:
        flash('Produto não encontrado.', 'danger')
        return redirect(url_for('main.visualizar_carrinho'))
    
    produto = Produto.query.get_or_404(produto_id)
    
    if remove_from_cart(produto_id):
        flash(f'"{produto.nome}" foi removido do carrinho.', 'success')
    else:
        flash('Erro ao remover produto do carrinho.', 'danger')
    
    return redirect(url_for('main.visualizar_carrinho'))


@main_bp.route("/carrinho/atualizar", methods=["POST"])
@login_required
def atualizar_carrinho():
    """Atualiza quantidades e observações dos itens do carrinho"""
    for key, value in request.form.items():
        if key.startswith('quantidade_'):
            produto_id = int(key.split('_')[1])
            quantidade = int(value) if value else 0
            observacoes = request.form.get(f'observacoes_{produto_id}', '')
            
            if quantidade <= 0:
                remove_from_cart(produto_id)
            else:
                update_cart_item(produto_id, quantidade, observacoes)
    
    flash('Carrinho atualizado com sucesso!', 'success')
    return redirect(url_for('main.visualizar_carrinho'))


@main_bp.route("/carrinho/limpar", methods=["POST"])
@login_required
def limpar_carrinho():
    """Limpa todos os itens do carrinho"""
    clear_cart()
    flash('Carrinho foi esvaziado.', 'success')
    return redirect(url_for('main.visualizar_carrinho'))


@main_bp.route("/carrinho/contatos-whatsapp")
@login_required
def carrinho_contatos_whatsapp():
    """Retorna JSON com contatos que possuem WhatsApp cadastrado"""
    contatos = Contato.query.filter(
        Contato.whatsapp.isnot(None),
        Contato.whatsapp != ''
    ).order_by(Contato.favorito.desc(), Contato.nome).all()
    
    resultado = []
    for c in contatos:
        resultado.append({
            'id': c.id,
            'nome': c.nome,
            'empresa': c.empresa or '',
            'whatsapp': c.whatsapp_formatado,
            'favorito': c.favorito
        })
    
    return jsonify(resultado)


@main_bp.route("/carrinho/pdf")
@login_required
def carrinho_pdf():
    """Gera PDF do carrinho"""
    from datetime import datetime
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image as RLImage
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    import tempfile
    import os
    import threading
    import time
    
    # Criar arquivo temporário com nome único
    temp_file = tempfile.NamedTemporaryFile(delete=False, suffix='.pdf', 
                                           prefix='carrinho_')
    temp_path = temp_file.name
    temp_file.close()
    
    try:
        # Obter itens do carrinho
        cart_summary = get_cart_summary()
        
        if not cart_summary['items']:
            flash('O carrinho está vazio. Adicione itens antes de gerar o PDF.', 'warning')
            return redirect(url_for('main.visualizar_carrinho'))
        
        # Configurar documento PDF
        doc = SimpleDocTemplate(temp_path, pagesize=A4,
                               topMargin=2*cm, bottomMargin=2*cm,
                               leftMargin=2*cm, rightMargin=2*cm)
        
        # Estilos
        styles = getSampleStyleSheet()
        title_style = ParagraphStyle('CustomTitle', parent=styles['Heading1'],
                                   fontSize=18, textColor=colors.darkblue,
                                   alignment=TA_CENTER, spaceAfter=30)
        
        normal_style = styles['Normal']
        normal_style.fontSize = 10
        
        # Conteúdo do PDF
        story = []
        
        # Título
        story.append(Paragraph("LISTA DE PEÇAS - CARRINHO", title_style))
        story.append(Spacer(1, 20))
        
        # Informações do usuário e data
        info_data = [
            ['Usuário:', current_user.username],
            ['Data:', datetime.now().strftime('%d/%m/%Y %H:%M')],
            ['Total de itens:', str(cart_summary['count'])],
            ['Produtos diferentes:', str(cart_summary['total_produtos'])]
        ]
        
        info_table = Table(info_data, colWidths=[4*cm, 6*cm])
        info_table.setStyle(TableStyle([
            ('FONTNAME', (0, 0), (-1, -1), 'Helvetica'),
            ('FONTSIZE', (0, 0), (-1, -1), 10),
            ('ALIGN', (1, 0), (1, -1), 'LEFT'),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('GRID', (0, 0), (-1, -1), 1, colors.lightgrey),
        ]))
        
        story.append(info_table)
        story.append(Spacer(1, 30))
        
        # Montar tabela semelhante à lista de resultados: Imagem | Código | Nome | Fornecedor | Ano | Aplicações (todas)
        from flask import current_app
        import re

        # Helper: insere zero-width spaces em sequências longas sem espaços e trunca textos muito longos
        def wrap_and_truncate(text, chunk=20, max_total=800):
            if not text:
                return ''
            # Trunca o texto total se for muito grande
            t = str(text)
            if len(t) > max_total:
                t = t[:max_total-3] + '...'
            # Insere ZWSP em sequências contínuas de caracteres sem espaços para permitir quebra
            # Substitui cada sequência de não-brancos longos por grupos com ZWSP
            pattern = re.compile(r"(\S{%d})" % chunk)
            # Use lambda to insert the zero-width space character to avoid \u escapes in string literals
            return pattern.sub(lambda m: m.group(1) + '\u200b', t)

        table_data = []
        # Estilo específico para a coluna Nome (permite quebra de linha)
        name_style = ParagraphStyle('NameStyle', parent=normal_style, fontSize=10, leading=12, wordWrap='CJK')
        # Estilo reduzido para células de Ano/Aplicações/Motor (evita quebras de linha)
        small_style = ParagraphStyle('SmallCell', parent=normal_style, fontSize=7, leading=8)

        # Cabeçalho
        table_data.append([
            Paragraph('<b>Imagem</b>', normal_style),
            Paragraph('<b>Código</b>', normal_style),
            Paragraph('<b>Nome</b>', normal_style),
            Paragraph('<b>Fornecedor</b>', normal_style),
            Paragraph('<b>Ano</b>', normal_style),
            Paragraph('<b>Aplicações</b>', normal_style),
            Paragraph('<b>Motor</b>', normal_style)
        ])

        for item in cart_summary['items']:
            produto = item['produto']

            # Imagem (usar primeira imagem se existir)
            img_flowable = ''
            try:
                if produto.imagens:
                    fname = produto.imagens[0].filename
                    uploads_folder = current_app.config.get('UPLOAD_FOLDER')
                    if uploads_folder:
                        img_path = os.path.join(uploads_folder, fname)
                        if os.path.exists(img_path):
                            img_flowable = RLImage(img_path, width=2*cm, height=2*cm)
            except Exception:
                img_flowable = ''

            # Código, Nome, Fornecedor
            code_cell = Paragraph(produto.codigo or '', normal_style)
            name_text = wrap_and_truncate(produto.nome or '', chunk=20, max_total=300)
            name_cell = Paragraph(name_text, name_style)
            supplier_cell = Paragraph(produto.fornecedor or '', normal_style)

            # Todas as aplicações — extrair anos separadamente e listar demais campos em Aplicações
            apps_lines = []
            anos_set = []
            motors_set = []
            for aplicacao in produto.aplicacoes:
                parts = []
                if aplicacao.montadora:
                    parts.append(aplicacao.montadora)
                if aplicacao.veiculo:
                    parts.append(aplicacao.veiculo)
                if aplicacao.motor:
                    # Não adicionar o texto do motor em 'parts' (coluna Aplicações);
                    # apenas colecionar o motor para a coluna 'Motor'.
                    try:
                        motor_str = str(aplicacao.motor).strip()
                        if motor_str and motor_str not in motors_set:
                            motors_set.append(motor_str)
                    except Exception:
                        pass
                if aplicacao.ano:
                    # coletar anos para coluna separada
                    try:
                        ano_str = str(aplicacao.ano).strip()
                        if ano_str and ano_str not in anos_set:
                            anos_set.append(ano_str)
                    except Exception:
                        pass
                if parts:
                    apps_lines.append(" ".join(parts))

            # Preparar listas alinhadas por aplicação: ano, aplicação, motor
            if apps_lines:
                # aplicaçoes já contém montadora+veiculo (sem motor)
                app_list = apps_lines
            else:
                app_list = ['Não informadas']

            # Garantir que anos_set e motors_set estejam alinhados com as aplicações na mesma ordem
            # Aqui, coletamos listas na mesma ordem das aplicações originais
            anos_list = []
            motors_list = []
            for aplicacao in produto.aplicacoes:
                try:
                    anos_list.append(str(aplicacao.ano).strip() if aplicacao.ano else '')
                except Exception:
                    anos_list.append('')
                try:
                    motors_list.append(str(aplicacao.motor).strip() if aplicacao.motor else '')
                except Exception:
                    motors_list.append('')

            # Se não houver aplicações, criar uma linha vazia para ano/motor
            if not anos_list:
                anos_list = ['']
            if not motors_list:
                motors_list = ['']

            # Trunca e insere ZWSP nos textos de aplicações
            app_list = [wrap_and_truncate(a, chunk=25, max_total=800) for a in app_list]

            # Agora criar uma linha por aplicação, alinhando ano/aplicação/motor
            max_rows = max(len(app_list), len(anos_list), len(motors_list))
            for i in range(max_rows):
                year_cell = anos_list[i] if i < len(anos_list) else ''
                motor_cell = motors_list[i] if i < len(motors_list) else ''
                app_cell = app_list[i] if i < len(app_list) else ''

                year_par = Paragraph(year_cell.replace('\n', '<br/>'), small_style) if year_cell else Paragraph('', small_style)
                app_par = Paragraph(app_cell.replace('\n', '<br/>'), small_style) if app_cell else Paragraph('', small_style)
                motor_par = Paragraph(motor_cell, small_style) if motor_cell else Paragraph('', small_style)

                if i == 0:
                    table_data.append([img_flowable, code_cell, name_cell, supplier_cell, year_par, app_par, motor_par])
                else:
                    # linhas seguintes sem imagem/código/nome/fornecedor repetidos
                    table_data.append(['', '', '', '', year_par, app_par, motor_par])

        # Ajuste de larguras para caber dentro da área imprimível (A4 - margens 2cm)
        # Soma aproximada deve ficar <= 17cm (21cm largura total - 4cm margens)
        col_widths = [1.8*cm, 2.5*cm, 5.0*cm, 2.0*cm, 1.6*cm, 2.2*cm, 1.4*cm]
        products_table = Table(table_data, colWidths=col_widths, hAlign='LEFT')
        products_table.setStyle(TableStyle([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('GRID', (0, 0), (-1, -1), 0.4, colors.lightgrey),
            ('BACKGROUND', (0, 0), (-1, 0), colors.whitesmoke),
            ('FONTSIZE', (0, 0), (-1, -1), 8),
            ('LEFTPADDING', (0,0), (-1,-1), 4),
            ('RIGHTPADDING', (0,0), (-1,-1), 4),
            ('ALIGN', (0,0), (0,-1), 'CENTER'),
            ('ALIGN', (1,0), (1,-1), 'LEFT'),
            ('ALIGN', (2,0), (2,-1), 'LEFT'),
            ('ALIGN', (3,0), (3,-1), 'LEFT'),
            ('ALIGN', (4,0), (4,-1), 'LEFT'),
            ('ALIGN', (5,0), (5,-1), 'LEFT'),
            ('ALIGN', (6,0), (6,-1), 'LEFT'),
        ]))

        story.append(products_table)
        
        story.append(Spacer(1, 20))
        
        # Rodapé
        footer = Paragraph(f"Documento gerado automaticamente pelo Sistema de Catálogo de Peças", 
                         ParagraphStyle('Footer', parent=normal_style, 
                                      fontSize=8, textColor=colors.grey, 
                                      alignment=TA_CENTER))
        story.append(footer)
        
        # Gerar PDF
        doc.build(story)
        
        # Função para deletar arquivo após delay (em thread separada)
        def delayed_cleanup(file_path, delay=30):
            """Tenta deletar o arquivo após um delay"""
            time.sleep(delay)
            try:
                if os.path.exists(file_path):
                    os.unlink(file_path)
            except (PermissionError, OSError):
                pass  # Arquivo ainda pode estar em uso
        
        # Iniciar cleanup em background
        cleanup_thread = threading.Thread(target=delayed_cleanup, args=(temp_path,))
        cleanup_thread.daemon = True
        cleanup_thread.start()
        
        # Enviar arquivo
        return send_file(temp_path, 
                        as_attachment=True,
                        download_name=f'carrinho_{datetime.now().strftime("%Y%m%d_%H%M%S")}.pdf',
                        mimetype='application/pdf')
    
    except Exception as e:
        # Em caso de erro, tentar deletar o arquivo imediatamente
        try:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
        except (PermissionError, OSError):
            pass
        
        flash(f'Erro ao gerar PDF: {str(e)}', 'danger')
        return redirect(url_for('main.visualizar_carrinho'))


# ==================== ROTAS DO DASHBOARD ANALYTICS ====================

@admin_bp.route("/dashboard")
@login_required
def dashboard():
    """Dashboard de analytics e estatísticas do sistema"""
    try:
        # Coleta estatísticas
        stats_data = collect_dashboard_stats()
        chart_data = prepare_chart_data()
        
        return render_template('dashboard.html', 
                             stats=stats_data, 
                             chart_data=chart_data)
                             
    except Exception as e:
        flash(f'Erro ao carregar dashboard: {str(e)}', 'danger')
        return redirect(url_for('main.index'))


@admin_bp.route("/dashboard/refresh")
@login_required
def dashboard_refresh():
    """Endpoint AJAX para atualizar dados do dashboard"""
    try:
        stats_data = collect_dashboard_stats()
        
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({
                'success': True,
                'stats': stats_data,
                'timestamp': datetime.now().isoformat()
            })
        else:
            return redirect(url_for('admin.dashboard'))
            
    except Exception as e:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({
                'success': False,
                'error': str(e)
            }), 500
        else:
            flash(f'Erro ao atualizar dados: {str(e)}', 'danger')
            return redirect(url_for('admin.dashboard'))


def collect_dashboard_stats():
    """Coleta todas as estatísticas para o dashboard"""
    from datetime import datetime, timedelta
    
    stats = {
        'timestamp': datetime.now(),
        'produtos': {},
        'aplicacoes': {},
        'fornecedores': {},
        'imagens': {},
        'cache': {},
        'fts': {},
        'db_size_mb': 0,
        'produtos_populares': [],
        'montadoras_ranking': []
    }
    
    # Estatísticas de produtos
    total_produtos = Produto.query.count()
    stats['produtos'] = {
        'total': total_produtos,
        'crescimento_texto': 'Catálogo completo'
    }
    
    # Estatísticas de aplicações
    total_aplicacoes = Aplicacao.query.count()
    stats['aplicacoes'] = {
        'total': total_aplicacoes,
        'crescimento_texto': 'Aplicações compatíveis'
    }
    
    # Estatísticas de fornecedores
    total_fornecedores = db.session.query(Produto.fornecedor).distinct().count()
    stats['fornecedores'] = {
        'total': total_fornecedores,
        'crescimento_texto': 'Fornecedores cadastrados'
    }
    
    # Estatísticas de imagens
    total_imagens = ImagemProduto.query.count()
    stats['imagens'] = {
        'total': total_imagens,
        'crescimento_texto': 'Imagens no catálogo'
    }
    
    # Estatísticas de cache (se disponível)
    try:
        from utils.cache_system import get_cache_stats
        cache_stats = get_cache_stats()
        stats['cache'] = {
            'hit_rate': cache_stats['app_cache']['hit_rate'],
            'total_keys': cache_stats['app_cache']['size']
        }
    except (ImportError, Exception):
        stats['cache'] = {
            'hit_rate': 0,
            'total_keys': 0
        }
    
    # Estatísticas FTS5 (se disponível) 
    try:
        from utils.fts_search import get_fts_manager
        fts_manager = get_fts_manager()
        fts_stats = fts_manager.get_stats()
        stats['fts'] = {
            'ativo': fts_stats['exists'],
            'total_records': fts_stats['total_records']
        }
    except (ImportError, Exception):
        stats['fts'] = {
            'ativo': False,
            'total_records': 0
        }
    
    # Tamanho do banco de dados
    try:
        import os
        from app import APP_DATA_PATH
        db_path = os.path.join(APP_DATA_PATH, 'catalogo.db')
        if os.path.exists(db_path):
            size_bytes = os.path.getsize(db_path)
            stats['db_size_mb'] = round(size_bytes / (1024 * 1024), 1)
    except Exception:
        stats['db_size_mb'] = 0
    
    # Produtos mais populares (por número de aplicações)
    produtos_populares_raw = db.session.query(
        Produto,
        func.count(func.distinct(Aplicacao.id)).label('total_aplicacoes'),
        func.count(func.distinct(ImagemProduto.id)).label('total_imagens'),
        func.count(func.distinct(similares_association.c.similar_id)).label('total_similares')
    ).outerjoin(Aplicacao).outerjoin(ImagemProduto).outerjoin(
        similares_association, Produto.id == similares_association.c.produto_id
    ).group_by(Produto.id).order_by(
        func.count(func.distinct(Aplicacao.id)).desc()
    ).limit(10).all()
    
    produtos_populares = []
    for row in produtos_populares_raw:
        p = row[0]
        p.total_aplicacoes = row[1]
        p.total_imagens = row[2]
        p.total_similares = row[3]
        produtos_populares.append(p)
    
    stats['produtos_populares'] = produtos_populares
    
    # Ranking de montadoras
    montadoras_stats = db.session.query(
        Aplicacao.montadora,
        func.count(Aplicacao.id).label('total_aplicacoes'),
        func.count(func.distinct(Aplicacao.produto_id)).label('produtos_unicos')
    ).filter(
        Aplicacao.montadora.isnot(None),
        Aplicacao.montadora != ''
    ).group_by(Aplicacao.montadora).order_by(
        func.count(Aplicacao.id).desc()
    ).limit(10).all()
    
    # Calcula percentuais
    total_apps = sum(m[1] for m in montadoras_stats)
    montadoras_ranking = []
    for nome, total_apps_montadora, produtos_unicos in montadoras_stats:
        percentual = (total_apps_montadora / total_apps * 100) if total_apps > 0 else 0
        montadoras_ranking.append({
            'montadora': nome,
            'total_aplicacoes': total_apps_montadora,
            'produtos_unicos': produtos_unicos,
            'percentual': percentual
        })
    
    stats['montadoras_ranking'] = montadoras_ranking
    
    return stats


def prepare_chart_data():
    """Prepara dados para os gráficos no dashboard"""
    chart_data = {
        'fornecedores': {'labels': [], 'data': []},
        'montadoras': {'labels': [], 'data': []},
        'grupos': {'labels': [], 'data': []},
        'imagens': {'labels': [], 'data': []}
    }
    
    # Top 10 fornecedores por número de produtos
    fornecedores_data = db.session.query(
        Produto.fornecedor,
        func.count(Produto.id).label('total')
    ).filter(
        Produto.fornecedor.isnot(None),
        Produto.fornecedor != ''
    ).group_by(Produto.fornecedor).order_by(
        func.count(Produto.id).desc()
    ).limit(10).all()
    
    chart_data['fornecedores']['labels'] = [f[0] for f in fornecedores_data]
    chart_data['fornecedores']['data'] = [f[1] for f in fornecedores_data]
    
    # Top 10 montadoras por número de aplicações
    montadoras_data = db.session.query(
        Aplicacao.montadora,
        func.count(Aplicacao.id).label('total')
    ).filter(
        Aplicacao.montadora.isnot(None),
        Aplicacao.montadora != ''
    ).group_by(Aplicacao.montadora).order_by(
        func.count(Aplicacao.id).desc()
    ).limit(10).all()
    
    chart_data['montadoras']['labels'] = [m[0] for m in montadoras_data]
    chart_data['montadoras']['data'] = [m[1] for m in montadoras_data]
    
    # Grupos de produtos
    grupos_data = db.session.query(
        Produto.grupo,
        func.count(Produto.id).label('total')
    ).filter(
        Produto.grupo.isnot(None),
        Produto.grupo != ''
    ).group_by(Produto.grupo).order_by(
        func.count(Produto.id).desc()
    ).limit(10).all()
    
    chart_data['grupos']['labels'] = [g[0] for g in grupos_data]
    chart_data['grupos']['data'] = [g[1] for g in grupos_data]
    
    # Simplificado: produtos com/sem imagens
    produtos_com_img = db.session.query(func.count(func.distinct(ImagemProduto.produto_id))).scalar() or 0
    produtos_sem_img = Produto.query.count() - produtos_com_img
    
    chart_data['imagens']['labels'] = ['Com Imagens', 'Sem Imagens']
    chart_data['imagens']['data'] = [produtos_com_img, produtos_sem_img]
    
    return chart_data
