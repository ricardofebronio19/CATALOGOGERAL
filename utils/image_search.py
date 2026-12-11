"""Busca de imagens de produtos na web (DuckDuckGo Images com fallback para Bing)."""
import html
import re
from urllib.parse import quote_plus

import requests

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
}

_GENERIC_QUERY_WORDS = {
    "auto",
    "automovel",
    "automóvel",
    "carro",
    "carros",
    "veiculo",
    "veículo",
    "veiculos",
    "veículos",
    "produto",
    "produtos",
    "peca",
    "peça",
    "pecas",
    "peças",
    "imagem",
    "imagens",
    "foto",
    "fotos",
    "catalogo",
    "catálogo",
    "logo",
    "banner",
    "background",
    "illustration",
    "stock",
    "photo",
    "placeholder",
    "icon",
    "icons",
    "kit",
    "conjunto",
}


def _first_relevant_product_term(nome: str | None) -> str:
    """Retorna o primeiro termo útil do nome do produto para compor a busca."""
    if not nome:
        return ""

    for token in re.split(r"[\s\-_/]+", nome):
        cleaned = re.sub(r"[^A-Za-z0-9À-ÖØ-öø-ÿ]", "", token).strip()
        if not cleaned:
            continue
        normalized = cleaned.lower()
        if len(normalized) <= 2 or normalized in _GENERIC_QUERY_WORDS:
            continue
        return normalized
    return ""


def _search_duckduckgo(query: str, timeout: int) -> list[str]:
    page = requests.get(
        f"https://duckduckgo.com/?q={quote_plus(query)}&iax=images&ia=images",
        headers=_HEADERS,
        timeout=timeout,
    )
    match = re.search(r"vqd=['\"]?([\d-]+)", page.text)
    if not match:
        return []
    resp = requests.get(
        "https://duckduckgo.com/i.js",
        params={"l": "br-pt", "o": "json", "q": query, "vqd": match.group(1), "f": ",,,,,", "p": "1"},
        headers={**_HEADERS, "Referer": "https://duckduckgo.com/"},
        timeout=timeout,
    )
    if resp.status_code != 200:
        return []
    return [r["image"] for r in resp.json().get("results", []) if r.get("image")]


def _search_bing(query: str, timeout: int) -> list[str]:
    resp = requests.get(
        f"https://www.bing.com/images/search?q={quote_plus(query)}&form=HDRSC2",
        headers=_HEADERS,
        timeout=timeout,
    )
    if resp.status_code != 200:
        return []
    return re.findall(r'"murl":"(https?://[^"]+)"', html.unescape(resp.text))


def _query_terms(*parts: str | None) -> list[str]:
    terms: list[str] = []
    for part in parts:
        if not part:
            continue
        for token in re.findall(r"[A-Za-z0-9À-ÖØ-öø-ÿ]+", part):
            norm = token.lower()
            if len(norm) <= 2 or norm in _GENERIC_QUERY_WORDS:
                continue
            terms.append(norm)
    return terms


def _url_looks_relevant(url: str, *query_parts: str | None) -> bool:
    if not url or not url.lower().startswith(("http://", "https://")):
        return False

    lowered = url.lower()
    terms = _query_terms(*query_parts)
    if not terms:
        return False

    # Requer pelo menos um termo de identificação do produto, como código, marca ou nome.
    # URLs genéricas de carros, backgrounds, logos e imagens de estoque não contêm estes termos.
    return any(term in lowered for term in terms)


def buscar_urls_imagens(
    codigo: str,
    marca: str | None = None,
    limite: int = 6,
    timeout: int = 10,
    *,
    nome_produto: str | None = None,
) -> list[str]:
    """Retorna URLs candidatas de imagem usando código, marca e o primeiro termo útil do nome do produto."""
    primeiro_termo = _first_relevant_product_term(nome_produto)
    query_terms = [part for part in (codigo, marca, primeiro_termo) if part]
    query = " ".join(query_terms)
    urls: list[str] = []
    for engine in (_search_duckduckgo, _search_bing):
        try:
            for url in engine(query, timeout):
                if not _url_looks_relevant(url, codigo, marca, primeiro_termo):
                    continue
                if url not in urls:
                    urls.append(url)
        except Exception:
            continue
        if len(urls) >= limite:
            break
    return urls[:limite]
