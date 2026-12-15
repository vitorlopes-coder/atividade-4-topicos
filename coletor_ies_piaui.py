"""Coletor acadêmico para portais oficiais de ensino superior do Piauí (UFPI, UESPI e IFPI).

Implementa fluxo híbrido de raspagem web:
1. Validação de governança via robots.txt e intervalo ético (rate limiting).
2. Coleta estática primária com HTTPX + BeautifulSoup4.
3. Fallback dinâmico com Selenium WebDriver (--headless=new) e esperas explícitas.
4. Validação estrita com Pydantic v2 e isolamento de falhas por portal.
5. Persistência consolidada em JSON e CSV (UTF-8).
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import ssl
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Optional, Sequence
from urllib.parse import urljoin
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup, Tag
from pydantic import BaseModel, Field, HttpUrl, ValidationError, field_validator
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from webdriver_manager.chrome import ChromeDriverManager

logger = logging.getLogger(__name__)

USER_AGENT = (
    "MonitorAcademicoIES-PI/1.0 "
    "(+https://github.com/monitor-ies-piaui; Atividade Academica Python)"
)
TIMEOUT_HTTP_PADRAO: float = 15.0
TIMEOUT_ROBOTS_PADRAO: float = 10.0
DELAY_REQUISICOES_PADRAO: float = 1.5
LIMITE_PADRAO_POR_PORTAL: int = 5
TAMANHO_MAXIMO_RESUMO: int = 280

CAMPOS_CSV: tuple[str, ...] = (
    "instituicao",
    "titulo",
    "url",
    "resumo",
    "data_publicacao",
    "metodo_coleta",
    "coletado_em",
)

InstituicaoSigla = Literal["UFPI", "UESPI", "IFPI"]
MetodoColeta = Literal["estatico", "selenium_fallback"]
ExtratorPortal = Callable[[str, str, int], list[dict[str, Optional[str]]]]


def _normalizar_texto(texto: str) -> str:
    """Remove espaços extras, tabulações e quebras de linha residuais."""
    return " ".join(texto.split())


class PublicacaoIES(BaseModel):
    """Modelo validado de uma publicação extraída dos portais acadêmicos."""

    instituicao: InstituicaoSigla
    titulo: str = Field(..., min_length=3)
    url: HttpUrl
    resumo: Optional[str] = None
    data_publicacao: Optional[str] = None
    metodo_coleta: MetodoColeta = "estatico"
    coletado_em: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @field_validator("titulo", mode="before")
    @classmethod
    def limpar_titulo(cls, valor: Any) -> str:
        if not isinstance(valor, str):
            raise ValueError("O título deve ser uma string válida.")
        limpo = _normalizar_texto(valor)
        if not limpo:
            raise ValueError("O título da publicação não pode ser vazio.")
        return limpo

    @field_validator("url", mode="before")
    @classmethod
    def limpar_url(cls, valor: Any) -> Any:
        if isinstance(valor, str):
            return valor.strip()
        return valor

    @field_validator("resumo", mode="before")
    @classmethod
    def limpar_resumo(cls, valor: Any) -> Optional[str]:
        if valor is None:
            return None
        if not isinstance(valor, str):
            valor = str(valor)
        limpo = _normalizar_texto(valor)
        if not limpo:
            return None
        if len(limpo) > TAMANHO_MAXIMO_RESUMO:
            return f"{limpo[: TAMANHO_MAXIMO_RESUMO - 3].rstrip()}..."
        return limpo

    @field_validator("data_publicacao", mode="before")
    @classmethod
    def limpar_data(cls, valor: Any) -> Optional[str]:
        if valor is None:
            return None
        if not isinstance(valor, str):
            valor = str(valor)
        limpo = _normalizar_texto(valor)
        return limpo or None


@dataclass(frozen=True)
class PortalConfig:
    """Configuração declarativa de um portal monitorado."""

    sigla: InstituicaoSigla
    nome: str
    url_base: str
    url_alvo: str
    seletor_espera_css: str
    extrator: ExtratorPortal


def criar_cliente_http(
    timeout: float = TIMEOUT_HTTP_PADRAO,
    user_agent: str = USER_AGENT,
    forcar_ipv4: bool = True,
) -> httpx.Client:
    """Instancia cliente HTTPX configurado com timeout, redirects e User-Agent.

    Por padrão:
    - Força transporte IPv4 (`0.0.0.0`) para evitar timeouts de rota IPv6
      observados no domínio `uespi.br`.
    - Usa o contexto TLS padrão do sistema (`ssl.create_default_context()`) para
      validar cadeias de certificados confiáveis no repositório do SO (ex.: `ufpi.br`).
    """
    headers = {
        "User-Agent": user_agent,
        "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8",
    }
    ssl_context = ssl.create_default_context()
    transport = (
        httpx.HTTPTransport(local_address="0.0.0.0", verify=ssl_context)
        if forcar_ipv4
        else None
    )
    return httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers=headers,
        verify=ssl_context,
        transport=transport,
    )


def verificar_permissao_robots(
    url_base: str,
    url_alvo: str,
    user_agent: str = USER_AGENT,
    timeout: float = TIMEOUT_ROBOTS_PADRAO,
    client: Optional[httpx.Client] = None,
) -> bool:
    """Consulta `<url_base>/robots.txt` com timeout explícito e verifica permissão."""
    robots_url = f"{url_base.rstrip('/')}/robots.txt"

    def _executar_consulta(cliente_http: httpx.Client) -> bool:
        try:
            resposta = cliente_http.get(robots_url, timeout=timeout)
        except httpx.HTTPError as erro:
            logger.warning(
                "Falha ao consultar robots.txt em %s (%s). Acesso bloqueado por cautela.",
                robots_url,
                erro,
            )
            return False

        if resposta.status_code == 404:
            logger.info(
                "robots.txt ausente em %s (HTTP 404); coleta permitida pela RFC 9309 para %s.",
                robots_url,
                url_alvo,
            )
            return True

        if resposta.status_code in (401, 403):
            logger.warning(
                "Acesso ao robots.txt negado em %s (HTTP %s). Rota %s não será raspada.",
                robots_url,
                resposta.status_code,
                url_alvo,
            )
            return False

        if resposta.status_code >= 400:
            logger.warning(
                "Erro HTTP %s ao ler robots.txt em %s. Acesso bloqueado por cautela.",
                resposta.status_code,
                robots_url,
            )
            return False

        parser = RobotFileParser()
        parser.set_url(robots_url)
        parser.parse(resposta.text.splitlines())
        permitido = parser.can_fetch(user_agent, url_alvo)

        if permitido:
            logger.info(
                "robots.txt (%s): rota '%s' PERMITIDA para User-Agent '%s'.",
                robots_url,
                url_alvo,
                user_agent,
            )
        else:
            logger.warning(
                "robots.txt (%s): rota '%s' BLOQUEADA para User-Agent '%s'.",
                robots_url,
                url_alvo,
                user_agent,
            )
        return permitido

    if client is not None:
        return _executar_consulta(client)

    with criar_cliente_http(timeout=timeout, user_agent=user_agent) as cliente_local:
        return _executar_consulta(cliente_local)


def buscar_html_estatico(url: str, client: httpx.Client) -> str:
    """Executa requisição GET e retorna o HTML bruto após validar o status HTTP."""
    resposta = client.get(url)
    resposta.raise_for_status()
    return resposta.text


def _extrair_texto_elemento(elemento: Optional[Tag]) -> Optional[str]:
    """Retorna texto normalizado de uma tag BeautifulSoup ou None."""
    if elemento is None:
        return None
    texto = _normalizar_texto(elemento.get_text(" ", strip=True))
    return texto or None


def _adicionar_publicacao_bruta(
    resultados: list[dict[str, Optional[str]]],
    urls_vistas: set[str],
    url_base: str,
    href: Optional[str],
    titulo: Optional[str],
    resumo: Optional[str] = None,
    data_publicacao: Optional[str] = None,
) -> bool:
    """Normaliza href com urljoin, evita duplicatas por URL e adiciona o registro bruto."""
    if not href:
        return False
    href_limpo = href.strip()
    if not href_limpo or href_limpo.startswith(("#", "javascript:")):
        return False

    titulo_limpo = _normalizar_texto(titulo) if titulo else ""
    if not titulo_limpo:
        return False

    url_absoluta = urljoin(f"{url_base.rstrip('/')}/", href_limpo)
    if url_absoluta in urls_vistas:
        return False

    urls_vistas.add(url_absoluta)
    resultados.append(
        {
            "titulo": titulo_limpo,
            "url": url_absoluta,
            "resumo": _normalizar_texto(resumo) if resumo else None,
            "data_publicacao": _normalizar_texto(data_publicacao) if data_publicacao else None,
        }
    )
    return True


def extrair_ufpi(
    html: str,
    url_base: str = "https://ufpi.br",
    limite: int = LIMITE_PADRAO_POR_PORTAL,
) -> list[dict[str, Optional[str]]]:
    """Extrai notícias e destaques do portal da UFPI (Joomla)."""
    soup = BeautifulSoup(html, "html.parser")
    resultados: list[dict[str, Optional[str]]] = []
    urls_vistas: set[str] = set()

    cards = soup.select("div.newsflash-container")
    for card in cards:
        if len(resultados) >= limite:
            break
        link = card.select_one("h2.newsflash-title a[href]")
        if link is None:
            continue

        titulo = link.get_text(" ", strip=True) or str(link.get("title") or "")
        resumo = _extrair_texto_elemento(card.select_one(".text-overlay p"))
        data_pub = _extrair_texto_elemento(card.select_one("time, .published, .create"))
        _adicionar_publicacao_bruta(
            resultados,
            urls_vistas,
            url_base,
            link.get("href"),
            titulo,
            resumo=resumo,
            data_publicacao=data_pub,
        )

    if not cards:
        for link in soup.select("a[href*='/ultimas-noticias-ufpi/']"):
            if len(resultados) >= limite:
                break
            titulo = link.get_text(" ", strip=True)
            _adicionar_publicacao_bruta(
                resultados,
                urls_vistas,
                url_base,
                link.get("href"),
                titulo,
            )

    return resultados


def extrair_uespi(
    html: str,
    url_base: str = "https://uespi.br",
    limite: int = LIMITE_PADRAO_POR_PORTAL,
) -> list[dict[str, Optional[str]]]:
    """Extrai notícias, comunicados e editais do portal da UESPI (WordPress/Elementor)."""
    soup = BeautifulSoup(html, "html.parser")
    resultados: list[dict[str, Optional[str]]] = []
    urls_vistas: set[str] = set()

    for card in soup.select("article.eael-grid-post"):
        if len(resultados) >= limite:
            break
        link = card.select_one(
            ".eael-entry-title a.eael-grid-post-link[href], .eael-entry-title a[href]"
        )
        if link is None:
            continue

        titulo = link.get_text(" ", strip=True) or str(link.get("title") or "")
        resumo = _extrair_texto_elemento(
            card.select_one(".eael-grid-post-excerpt p, .eael-entry-content p")
        )
        data_pub = _extrair_texto_elemento(card.select_one("time, .eael-posted-on"))
        _adicionar_publicacao_bruta(
            resultados,
            urls_vistas,
            url_base,
            link.get("href"),
            titulo,
            resumo=resumo,
            data_publicacao=data_pub,
        )

    return resultados


def extrair_ifpi(
    html: str,
    url_base: str = "https://www.ifpi.edu.br",
    limite: int = LIMITE_PADRAO_POR_PORTAL,
) -> list[dict[str, Optional[str]]]:
    """Extrai notícias e processos seletivos da página de notícias do IFPI (Plone/Gov.br)."""
    soup = BeautifulSoup(html, "html.parser")
    resultados: list[dict[str, Optional[str]]] = []
    urls_vistas: set[str] = set()

    itens = soup.select("#content-core div.tileItem") or soup.select("div.tileItem")
    for item in itens:
        if len(resultados) >= limite:
            break
        link = item.select_one("h2.tileHeadline a.summary.url[href], h2.tileHeadline a[href]")
        if link is None:
            continue

        titulo = link.get_text(" ", strip=True)
        resumo = _extrair_texto_elemento(item.select_one("span.description, p.tileBody"))

        dia: Optional[str] = None
        hora: Optional[str] = None
        for span_icone in item.select(".documentByLine .summary-view-icon"):
            if span_icone.select_one("i.icon-day") is not None and dia is None:
                dia = _extrair_texto_elemento(span_icone)
            elif span_icone.select_one("i.icon-hour") is not None and hora is None:
                hora = _extrair_texto_elemento(span_icone)

        data_pub = f"{dia} {hora}".strip() if dia and hora else dia

        _adicionar_publicacao_bruta(
            resultados,
            urls_vistas,
            url_base,
            link.get("href"),
            titulo,
            resumo=resumo,
            data_publicacao=data_pub,
        )

    return resultados


PORTAIS_PIAUI: tuple[PortalConfig, ...] = (
    PortalConfig(
        sigla="UFPI",
        nome="Universidade Federal do Piauí",
        url_base="https://ufpi.br",
        url_alvo="https://ufpi.br/",
        seletor_espera_css="div.newsflash-container h2.newsflash-title a",
        extrator=extrair_ufpi,
    ),
    PortalConfig(
        sigla="UESPI",
        nome="Universidade Estadual do Piauí",
        url_base="https://uespi.br",
        url_alvo="https://uespi.br/",
        seletor_espera_css="article.eael-grid-post .eael-entry-title a",
        extrator=extrair_uespi,
    ),
    PortalConfig(
        sigla="IFPI",
        nome="Instituto Federal do Piauí",
        url_base="https://www.ifpi.edu.br",
        url_alvo="https://www.ifpi.edu.br/noticias",
        seletor_espera_css="#content-core div.tileItem h2.tileHeadline a",
        extrator=extrair_ifpi,
    ),
)


def criar_driver_otimizado(
    headless: bool = True,
    user_agent: str = USER_AGENT,
) -> webdriver.Chrome:
    """Instancia Chrome WebDriver com `--headless=new` e mitigação de detecção."""
    options = Options()
    if headless:
        options.add_argument("--headless=new")

    options.add_argument("--disable-gpu")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-extensions")
    options.add_argument("--disable-notifications")
    options.add_argument("--window-size=1920,1080")
    options.add_argument(f"--user-agent={user_agent}")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)

    try:
        servico = Service(ChromeDriverManager().install())
        return webdriver.Chrome(service=servico, options=options)
    except Exception as erro:
        logger.warning(
            "ChromeDriverManager indisponível (%s); usando Selenium Manager nativo.",
            erro,
        )
        return webdriver.Chrome(options=options)


def coletar_html_selenium(
    url: str,
    seletor_css: str,
    timeout: float = 15.0,
    driver_factory: Callable[[], Any] = criar_driver_otimizado,
) -> str:
    """Renderiza página via Selenium WebDriver usando WebDriverWait e driver.quit() em finally."""
    driver = driver_factory()
    try:
        if hasattr(driver, "set_page_load_timeout"):
            driver.set_page_load_timeout(timeout)
        driver.get(url)
        WebDriverWait(driver, timeout).until(
            EC.presence_of_all_elements_located((By.CSS_SELECTOR, seletor_css))
        )
        return str(driver.page_source)
    finally:
        driver.quit()


def validar_registros(
    itens_brutos: Sequence[dict[str, Optional[str]]],
    instituicao: InstituicaoSigla,
    metodo_coleta: MetodoColeta,
) -> list[PublicacaoIES]:
    """Valida dicionários extraídos com o modelo Pydantic `PublicacaoIES`."""
    validados: list[PublicacaoIES] = []
    for item in itens_brutos:
        try:
            registro = PublicacaoIES(
                instituicao=instituicao,
                titulo=item.get("titulo") or "",
                url=item.get("url") or "",
                resumo=item.get("resumo"),
                data_publicacao=item.get("data_publicacao"),
                metodo_coleta=metodo_coleta,
            )
            validados.append(registro)
        except ValidationError as erro:
            logger.warning(
                "[%s] Registro descartado na validação Pydantic (%s): %s",
                instituicao,
                item.get("url"),
                erro,
            )
    return validados


def coletar_portal(
    portal: PortalConfig,
    client: httpx.Client,
    limite: int = LIMITE_PADRAO_POR_PORTAL,
    timeout_robots: float = TIMEOUT_ROBOTS_PADRAO,
    timeout_selenium: float = 15.0,
    selenium_fetcher: Callable[[str, str, float], str] = coletar_html_selenium,
) -> list[PublicacaoIES]:
    """Executa governança (robots.txt), coleta estática e fallback Selenium para um portal."""
    if not verificar_permissao_robots(
        portal.url_base,
        portal.url_alvo,
        user_agent=USER_AGENT,
        timeout=timeout_robots,
        client=client,
    ):
        logger.warning("[%s] Coleta ignorada por diretiva/bloqueio de robots.txt.", portal.sigla)
        return []

    html_estatico = buscar_html_estatico(portal.url_alvo, client)
    brutos_estaticos = portal.extrator(html_estatico, portal.url_base, limite)
    validados = validar_registros(brutos_estaticos, portal.sigla, "estatico")

    if validados:
        logger.info(
            "[%s] Coleta estática concluída com %d registros válidos.",
            portal.sigla,
            len(validados),
        )
        return validados

    logger.warning(
        "[%s] HTML estático não retornou registros para '%s'. Acionando fallback Selenium.",
        portal.sigla,
        portal.seletor_espera_css,
    )
    html_dinamico = selenium_fetcher(portal.url_alvo, portal.seletor_espera_css, timeout_selenium)
    brutos_dinamicos = portal.extrator(html_dinamico, portal.url_base, limite)
    validados_dinamicos = validar_registros(brutos_dinamicos, portal.sigla, "selenium_fallback")
    logger.info(
        "[%s] Fallback Selenium concluído com %d registros válidos.",
        portal.sigla,
        len(validados_dinamicos),
    )
    return validados_dinamicos


def coletar_todos_portais(
    portais: Sequence[PortalConfig] = PORTAIS_PIAUI,
    limite: int = LIMITE_PADRAO_POR_PORTAL,
    delay_segundos: float = DELAY_REQUISICOES_PADRAO,
    client: Optional[httpx.Client] = None,
    selenium_fetcher: Callable[[str, str, float], str] = coletar_html_selenium,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[list[PublicacaoIES], dict[str, dict[str, Any]]]:
    """Orquestra a coleta multi-portal com rate limiting e isolamento de falhas."""
    consolidados: list[PublicacaoIES] = []
    relatorio: dict[str, dict[str, Any]] = {}

    def _executar_com_cliente(cliente_http: httpx.Client) -> None:
        for indice, portal in enumerate(portais):
            if indice > 0 and delay_segundos > 0:
                logger.info(
                    "Aplicando rate limiting ético de %.2fs antes de consultar %s.",
                    delay_segundos,
                    portal.sigla,
                )
                sleep_fn(delay_segundos)

            try:
                registros = coletar_portal(
                    portal=portal,
                    client=cliente_http,
                    limite=limite,
                    selenium_fetcher=selenium_fetcher,
                )
                consolidados.extend(registros)
                relatorio[portal.sigla] = {
                    "status": "sucesso" if registros else "vazio_ou_bloqueado",
                    "quantidade": len(registros),
                    "erro": None,
                }
            except Exception as erro:
                logger.exception(
                    "[%s] Falha isolada durante coleta em %s: %s",
                    portal.sigla,
                    portal.url_alvo,
                    erro,
                )
                relatorio[portal.sigla] = {
                    "status": "erro",
                    "quantidade": 0,
                    "erro": str(erro),
                }

    if client is not None:
        _executar_com_cliente(client)
    else:
        with criar_cliente_http() as cliente_proprio:
            _executar_com_cliente(cliente_proprio)

    return consolidados, relatorio


def exportar_json(
    registros: Sequence[PublicacaoIES],
    caminho: Path = Path("ies_piaui_dados.json"),
) -> Path:
    """Exporta registros validados para arquivo JSON em UTF-8 com indent=2."""
    destino = Path(caminho)
    destino.parent.mkdir(parents=True, exist_ok=True)
    payload = [registro.model_dump(mode="json") for registro in registros]
    destino.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    logger.info("JSON exportado em %s (%d registros).", destino, len(payload))
    return destino


def exportar_csv(
    registros: Sequence[PublicacaoIES],
    caminho: Path = Path("ies_piaui_dados.csv"),
) -> Path:
    """Exporta registros validados para arquivo CSV em UTF-8 com cabeçalho padrão."""
    destino = Path(caminho)
    destino.parent.mkdir(parents=True, exist_ok=True)
    with destino.open("w", encoding="utf-8", newline="") as arquivo:
        escritor = csv.DictWriter(arquivo, fieldnames=CAMPOS_CSV, delimiter=",")
        escritor.writeheader()
        for registro in registros:
            dados = registro.model_dump(mode="json")
            linha = {
                campo: ("" if dados.get(campo) is None else str(dados[campo]))
                for campo in CAMPOS_CSV
            }
            escritor.writerow(linha)
    logger.info("CSV exportado em %s (%d registros).", destino, len(registros))
    return destino


def _configurar_logging() -> None:
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        )


def _criar_parser_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Coletor acadêmico dos portais UFPI, UESPI e IFPI."
    )
    parser.add_argument(
        "--limite",
        type=int,
        default=LIMITE_PADRAO_POR_PORTAL,
        help="Quantidade máxima de registros por instituição (padrão: 5).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DELAY_REQUISICOES_PADRAO,
        help="Intervalo em segundos entre portais (padrão: 1.5).",
    )
    parser.add_argument(
        "--saida-json",
        type=Path,
        default=Path("ies_piaui_dados.json"),
        help="Caminho do arquivo JSON de saída.",
    )
    parser.add_argument(
        "--saida-csv",
        type=Path,
        default=Path("ies_piaui_dados.csv"),
        help="Caminho do arquivo CSV de saída.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Ponto de entrada CLI do monitor acadêmico das IES do Piauí."""
    _configurar_logging()
    args = _criar_parser_cli().parse_args(argv)

    logger.info("Iniciando coleta consolidada nos portais UFPI, UESPI e IFPI...")
    registros, relatorio = coletar_todos_portais(
        limite=args.limite,
        delay_segundos=args.delay,
    )

    exportar_json(registros, args.saida_json)
    exportar_csv(registros, args.saida_csv)

    logger.info("Resumo por instituição: %s", relatorio)
    logger.info("Total consolidado exportado: %d registros.", len(registros))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
