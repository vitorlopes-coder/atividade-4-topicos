"""Suíte de testes automatizados (CT-01 a CT-05) para o coletor das IES do Piauí."""

from __future__ import annotations

import csv
import json
import logging
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from selenium.common.exceptions import TimeoutException

RAIZ_PROJETO = Path(__file__).resolve().parent.parent
if str(RAIZ_PROJETO) not in sys.path:
    sys.path.insert(0, str(RAIZ_PROJETO))

import coletor_ies_piaui as coletor


def _gerar_html_ufpi(quantidade: int = 6) -> str:
    cards = []
    for i in range(1, quantidade + 1):
        cards.append(
            f"""
            <div class="newsflash-container">
              <a href="/ultimas-noticias-ufpi/{7000 + i}-noticia-ufpi-{i}">
                <img src="/images/foto-{i}.jpg" alt="" />
              </a>
              <div class="text-overlay">
                <h2 class="newsflash-title">
                  <a href="/ultimas-noticias-ufpi/{7000 + i}-noticia-ufpi-{i}">
                    UFPI divulga edital e notícia acadêmica nº {i} no Piauí
                  </a>
                </h2>
                <p>Resumo detalhado da publicação acadêmica {i} na Universidade Federal do Piauí.</p>
              </div>
            </div>
            """
        )
    return f"<html><body><main>{''.join(cards)}</main></body></html>"


def _gerar_html_uespi(quantidade: int = 6) -> str:
    cards = []
    for i in range(1, quantidade + 1):
        tag_titulo = "h5" if i <= 4 else "h2"
        cards.append(
            f"""
            <article class="eael-grid-post eael-post-grid-column" data-id="{264300 + i}">
              <div class="eael-grid-post-holder">
                <div class="eael-entry-wrapper">
                  <header class="eael-entry-header">
                    <{tag_titulo} class="eael-entry-title">
                      <a class="eael-grid-post-link"
                         href="https://uespi.br/comunicado-edital-{i}/"
                         title="UESPI publica seleção e edital nº {i}/2026">
                        UESPI publica seleção e edital nº {i}/2026
                      </a>
                    </{tag_titulo}>
                  </header>
                </div>
              </div>
            </article>
            """
        )
    return f"<html><body><section>{''.join(cards)}</section></body></html>"


def _gerar_html_ifpi(quantidade: int = 6) -> str:
    itens = []
    for i in range(1, quantidade + 1):
        itens.append(
            f"""
            <div class="tileItem visualIEFloatFix tile-collective-nitf-content">
              <div class="tileContent">
                <h2 class="tileHeadline">
                  <a href="https://www.ifpi.edu.br/noticias/processo-seletivo-{i}" class="summary url">
                    IFPI abre inscrições para processo seletivo e edição nº {i}
                  </a>
                </h2>
              </div>
              <span class="documentByLine">
                <span class="summary-view-icon"><i class="icon-day"></i>14/12/2026</span>
                <span class="summary-view-icon"><i class="icon-hour"></i>17h0{i}</span>
                <span class="summary-view-icon"><i class="icon-news"></i>Notícia</span>
              </span>
            </div>
            """
        )
    return f"<html><body><div id='content-core'>{''.join(itens)}</div></body></html>"


ROBOTS_PERMISSIVO = "User-agent: *\nDisallow:\n"


def test_ct01_coleta_multi_portal() -> None:
    """CT-01: Coleta normal nos portais UFPI, UESPI e IFPI via HTTPX + BS4."""
    html_por_url = {
        "https://ufpi.br/robots.txt": ROBOTS_PERMISSIVO,
        "https://ufpi.br/": _gerar_html_ufpi(6),
        "https://uespi.br/robots.txt": ROBOTS_PERMISSIVO,
        "https://uespi.br/": _gerar_html_uespi(6),
        "https://www.ifpi.edu.br/robots.txt": ROBOTS_PERMISSIVO,
        "https://www.ifpi.edu.br/noticias": _gerar_html_ifpi(6),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        conteudo = html_por_url.get(str(request.url))
        if conteudo is None:
            return httpx.Response(404, text="Not found")
        return httpx.Response(200, text=conteudo)

    delays_registrados: list[float] = []
    with httpx.Client(transport=httpx.MockTransport(handler)) as cliente:
        registros, relatorio = coletor.coletar_todos_portais(
            limite=5,
            delay_segundos=1.2,
            client=cliente,
            sleep_fn=delays_registrados.append,
        )

    assert len(registros) == 15
    assert delays_registrados == [1.2, 1.2]

    for sigla in ("UFPI", "UESPI", "IFPI"):
        assert relatorio[sigla]["status"] == "sucesso"
        assert relatorio[sigla]["quantidade"] == 5
        por_ies = [r for r in registros if r.instituicao == sigla]
        assert len(por_ies) == 5
        assert all(str(r.url).startswith("https://") for r in por_ies)
        assert all(r.metodo_coleta == "estatico" for r in por_ies)

    ufpi_itens = [r for r in registros if r.instituicao == "UFPI"]
    assert all(r.resumo is not None and "Universidade Federal" in r.resumo for r in ufpi_itens)

    ifpi_itens = [r for r in registros if r.instituicao == "IFPI"]
    assert all(r.data_publicacao is not None and "14/12/2026" in r.data_publicacao for r in ifpi_itens)


def test_ct02_validacao_robots_txt_bloqueado_e_timeout(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CT-02: Verifica bloqueio por Disallow em robots.txt e fallback defensivo em timeout."""
    caplog.set_level(logging.INFO)
    urls_requisitadas: list[str] = []

    def handler_bloqueado(request: httpx.Request) -> httpx.Response:
        urls_requisitadas.append(str(request.url))
        if str(request.url) == "https://www.ifpi.edu.br/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /noticias\n")
        return httpx.Response(200, text=_gerar_html_ifpi(5))

    portal_ifpi = next(p for p in coletor.PORTAIS_PIAUI if p.sigla == "IFPI")
    with httpx.Client(transport=httpx.MockTransport(handler_bloqueado)) as cliente:
        registros = coletor.coletar_portal(portal_ifpi, cliente)

    assert registros == []
    assert urls_requisitadas == ["https://www.ifpi.edu.br/robots.txt"]
    assert "BLOQUEADA" in caplog.text

    def handler_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Timeout simulado no robots.txt", request=request)

    with httpx.Client(transport=httpx.MockTransport(handler_timeout)) as cliente_timeout:
        permitido = coletor.verificar_permissao_robots(
            "https://ufpi.br",
            "https://ufpi.br/",
            timeout=2.0,
            client=cliente_timeout,
        )

    assert permitido is False
    assert "Falha ao consultar robots.txt" in caplog.text


def test_ct03_resiliencia_a_falha_isolada(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CT-03: Timeout ou HTTP 500 em um portal não interrompe a coleta dos demais."""
    caplog.set_level(logging.INFO)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/robots.txt"):
            return httpx.Response(200, text=ROBOTS_PERMISSIVO)
        if url == "https://uespi.br/":
            return httpx.Response(500, text="Internal Server Error")
        if url == "https://ufpi.br/":
            raise httpx.ReadTimeout("Read timeout simulado na UFPI", request=request)
        if url == "https://www.ifpi.edu.br/noticias":
            return httpx.Response(200, text=_gerar_html_ifpi(5))
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as cliente:
        registros, relatorio = coletor.coletar_todos_portais(
            limite=5,
            delay_segundos=0.0,
            client=cliente,
        )

    assert relatorio["UESPI"]["status"] == "erro"
    assert relatorio["UFPI"]["status"] == "erro"
    assert relatorio["IFPI"]["status"] == "sucesso"
    assert relatorio["IFPI"]["quantidade"] == 5
    assert len(registros) == 5
    assert all(r.instituicao == "IFPI" for r in registros)
    assert "Falha isolada durante coleta" in caplog.text


def test_ct04_fallback_dinamico_selenium(monkeypatch: pytest.MonkeyPatch) -> None:
    """CT-04: Aciona fallback Selenium com WebDriverWait e driver.quit() em try/finally."""
    portal_uespi = next(p for p in coletor.PORTAIS_PIAUI if p.sigla == "UESPI")

    def handler_spa_vazia(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/robots.txt"):
            return httpx.Response(200, text=ROBOTS_PERMISSIVO)
        return httpx.Response(200, text="<html><body><div id='app'></div></body></html>")

    chamadas_fallback: list[tuple[str, str, float]] = []

    def fake_selenium_fetcher(url: str, seletor: str, timeout: float) -> str:
        chamadas_fallback.append((url, seletor, timeout))
        return _gerar_html_uespi(6)

    with httpx.Client(transport=httpx.MockTransport(handler_spa_vazia)) as cliente:
        registros = coletor.coletar_portal(
            portal_uespi,
            cliente,
            limite=5,
            selenium_fetcher=fake_selenium_fetcher,
        )

    assert len(chamadas_fallback) == 1
    assert chamadas_fallback[0][0] == portal_uespi.url_alvo
    assert chamadas_fallback[0][1] == portal_uespi.seletor_espera_css
    assert len(registros) == 5
    assert all(r.metodo_coleta == "selenium_fallback" for r in registros)

    class FakeDriver:
        def __init__(self, html_resultado: str) -> None:
            self.page_source = html_resultado
            self.urls_visitadas: list[str] = []
            self.quit_chamado = False
            self.timeout_configurado: float | None = None

        def set_page_load_timeout(self, timeout: float) -> None:
            self.timeout_configurado = timeout

        def get(self, url: str) -> None:
            self.urls_visitadas.append(url)

        def quit(self) -> None:
            self.quit_chamado = True

    class FakeWaitSucesso:
        chamadas_until: int = 0

        def __init__(self, driver: Any, timeout: float) -> None:
            self.driver = driver
            self.timeout = timeout

        def until(self, condicao: Any) -> list[str]:
            FakeWaitSucesso.chamadas_until += 1
            return ["elemento"]

    driver_ok = FakeDriver("<html><body><h1>Renderizado</h1></body></html>")
    monkeypatch.setattr(coletor, "WebDriverWait", FakeWaitSucesso)
    html_retornado = coletor.coletar_html_selenium(
        "https://uespi.br/",
        "article.eael-grid-post",
        timeout=12.0,
        driver_factory=lambda: driver_ok,
    )

    assert "Renderizado" in html_retornado
    assert FakeWaitSucesso.chamadas_until == 1
    assert driver_ok.timeout_configurado == 12.0
    assert driver_ok.quit_chamado is True

    class FakeWaitTimeout:
        def __init__(self, driver: Any, timeout: float) -> None:
            pass

        def until(self, condicao: Any) -> None:
            raise TimeoutException("Tempo esgotado simulado")

    driver_erro = FakeDriver("")
    monkeypatch.setattr(coletor, "WebDriverWait", FakeWaitTimeout)
    with pytest.raises(TimeoutException):
        coletor.coletar_html_selenium(
            "https://uespi.br/",
            "article.eael-grid-post",
            timeout=5.0,
            driver_factory=lambda: driver_erro,
        )

    assert driver_erro.quit_chamado is True


def test_ct05_validacao_pydantic_e_exportacao_utf8(tmp_path: Path) -> None:
    """CT-05: Valida schema PublicacaoIES e exportação UTF-8 para JSON e CSV."""
    resumo_longo = "Texto de seleção acadêmica no Piauí. " * 12
    pub = coletor.PublicacaoIES(
        instituicao="UFPI",
        titulo="  Edital\t\n nº 86/2026 — Seleção   no Piauí  ",
        url="  https://ufpi.br/noticias/edital-86  ",
        resumo=resumo_longo,
        data_publicacao="  14/12/2026  ",
    )

    assert pub.titulo == "Edital nº 86/2026 — Seleção no Piauí"
    assert str(pub.url) == "https://ufpi.br/noticias/edital-86"
    assert pub.data_publicacao == "14/12/2026"
    assert pub.resumo is not None
    assert len(pub.resumo) <= coletor.TAMANHO_MAXIMO_RESUMO
    assert pub.resumo.endswith("...")

    with pytest.raises(ValidationError):
        coletor.PublicacaoIES(instituicao="UFPI", titulo="Título válido", url="")

    with pytest.raises(ValidationError):
        coletor.PublicacaoIES(
            instituicao="UFPI",
            titulo="Título válido",
            url="nota-url-sem-esquema",
        )

    with pytest.raises(ValidationError):
        coletor.PublicacaoIES(
            instituicao="IFPI",
            titulo="   ",
            url="https://www.ifpi.edu.br/noticias/item",
        )

    registros = [
        pub,
        coletor.PublicacaoIES(
            instituicao="IFPI",
            titulo="Notícia com acentuação: Edição Especial em Teresina",
            url="https://www.ifpi.edu.br/noticias/edicao-especial",
            resumo=None,
            data_publicacao="14/12/2026 17h05",
            metodo_coleta="selenium_fallback",
        ),
    ]

    caminho_json = tmp_path / "ies_piaui_dados.json"
    caminho_csv = tmp_path / "ies_piaui_dados.csv"

    coletor.exportar_json(registros, caminho_json)
    coletor.exportar_csv(registros, caminho_csv)

    conteudo_json = caminho_json.read_text(encoding="utf-8")
    assert "\n  {" in conteudo_json
    assert "Seleção no Piauí" in conteudo_json
    dados_json = json.loads(conteudo_json)
    assert len(dados_json) == 2
    assert dados_json[0]["instituicao"] == "UFPI"
    assert dados_json[1]["metodo_coleta"] == "selenium_fallback"

    with caminho_csv.open("r", encoding="utf-8", newline="") as arquivo_csv:
        leitor = csv.DictReader(arquivo_csv, delimiter=",")
        assert tuple(leitor.fieldnames or ()) == coletor.CAMPOS_CSV
        linhas = list(leitor)

    assert len(linhas) == 2
    assert linhas[0]["titulo"] == "Edital nº 86/2026 — Seleção no Piauí"
    assert linhas[1]["resumo"] == ""
    assert linhas[1]["data_publicacao"] == "14/12/2026 17h05"
