# Coletor de Portais das IES do Piauí (UFPI, UESPI e IFPI)

Projeto prático desenvolvido para a **Unidade IV — Atividade 1: Coleta em Portais do Piauí** da disciplina de Automação Web com Python.

O coletor (`coletor_ies_piaui.py`) realiza raspagem híbrida e ética de notícias, editais e comunicados recentes das três instituições públicas de ensino superior do Piauí: **UFPI**, **UESPI** e **IFPI**.

## Arquitetura do Fluxo Híbrido

1. **Governança (`robots.txt` e *Rate Limiting*):** consulta `/robots.txt` com `httpx` + timeout explícito e valida permissões via `urllib.robotparser.RobotFileParser` antes de acessar cada domínio, aplicando intervalo configurável entre portais.
2. **Coleta Estática Primária (`HTTPX + BeautifulSoup4`):** utiliza `httpx.Client` com `timeout=15.0`, `follow_redirects=True`, `User-Agent` descritivo, transporte IPv4 (`local_address="0.0.0.0"`, evitando timeouts de rota IPv6 observados em `uespi.br`) e contexto TLS padrão do sistema (`ssl.create_default_context()` para validação completa da cadeia de certificados, incluindo `ufpi.br`).
3. **Fallback Dinâmico (`Selenium WebDriver`):** se a coleta estática não retornar registros para o seletor alvo, aciona Chrome em modo `--headless=new` com `WebDriverWait` + `expected_conditions` e encerramento garantido em `try / finally: driver.quit()`.
4. **Validação e Resiliência (`Pydantic v2`):** valida todos os registros pelo modelo `PublicacaoIES` e isola exceções por portal para que a indisponibilidade de uma instituição não interrompa as demais.
5. **Persistência (`JSON` e `CSV`):** consolida os resultados em `ies_piaui_dados.json` (`indent=2`, UTF-8) e `ies_piaui_dados.csv` (UTF-8 com cabeçalho).

## Portais Monitorados e Seletores Mapeados

| Instituição | Sigla | URL Alvo | Plataforma | `robots.txt` (Rota Alvo) | Seletor CSS Principal |
| :--- | :---: | :--- | :--- | :--- | :--- |
| Universidade Federal do Piauí | **UFPI** | `https://ufpi.br/` | Joomla | Permitido | `div.newsflash-container` / `h2.newsflash-title a` |
| Universidade Estadual do Piauí | **UESPI** | `https://uespi.br/` | WordPress / Elementor | Permitido | `article.eael-grid-post` / `.eael-entry-title a.eael-grid-post-link` |
| Instituto Federal do Piauí | **IFPI** | `https://www.ifpi.edu.br/noticias` | Plone / Gov.br | Permitido | `#content-core div.tileItem` / `h2.tileHeadline a` |

## Instalação e Execução

### Windows (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### Executar a coleta real

```powershell
.\.venv\Scripts\python.exe coletor_ies_piaui.py
```

Opções disponíveis via CLI:

```powershell
.\.venv\Scripts\python.exe coletor_ies_piaui.py --limite 5 --delay 1.5 --saida-json ies_piaui_dados.json --saida-csv ies_piaui_dados.csv
```

### Executar a suíte de testes (`pytest`)

```powershell
.\.venv\Scripts\pytest.exe -v
```

## Casos de Teste Cobertos (`tests/test_coletor_ies_piaui.py`)

- **CT-01 (`test_ct01_coleta_multi_portal`):** coleta completa em UFPI, UESPI e IFPI com URLs absolutas e `>= 5` registros por instituição.
- **CT-02 (`test_ct02_validacao_robots_txt_bloqueado_e_timeout`):** respeito a `Disallow` no `robots.txt` e retorno defensivo (`False`) em caso de timeout.
- **CT-03 (`test_ct03_resiliencia_a_falha_isolada`):** isolamento de erro HTTP 500 e timeout de rede em portais sem interromper os demais.
- **CT-04 (`test_ct04_fallback_dinamico_selenium`):** acionamento automático do Selenium headless quando o HTML estático está vazio, uso de `WebDriverWait` e garantia de `driver.quit()` em sucesso e exceção.
- **CT-05 (`test_ct05_validacao_pydantic_e_exportacao_utf8`):** validação estrita do schema `PublicacaoIES` e exportação UTF-8 íntegra para `ies_piaui_dados.json` e `ies_piaui_dados.csv`.
