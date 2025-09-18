# scrape_ml.py
import asyncio
import csv
import json
from os import name
import re
from pathlib import Path
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

OUTPUT_CSV = Path("produtos.csv")

async def extrair_jsonld(detail_page):
    """Retorna o primeiro objeto JSON-LD que pareça conter informações do produto."""
    try:
        scripts = await detail_page.locator("script[type='application/ld+json']").evaluate_all(
            "nodes => nodes.map(n => n.textContent)"
        )
    except:
        return None

    for s in scripts:
        if not s:
            continue
        # às vezes o JSON-LD contém várias entidades (lista) ou está 'duplicado' — tentamos carregar com segurança
        try:
            data = json.loads(s)
        except:
            # pode haver texto antes/depois — ignoramos
            continue

        # normaliza para lista
        candidates = data if isinstance(data, list) else [data]
        for obj in candidates:
            if not isinstance(obj, dict):
                continue
            typ = obj.get("@type") or obj.get("type") or ""
            # Procuramos um Product ou algo com offers (preço) — heurística
            if ("Product" in str(typ)) or ("offers" in obj) or ("price" in obj):
                return obj
    return None

def extrair_numero_vendidos(texto):
    """Procura por padrões como '1.234 vendidos' ou '12 vendidos' no texto."""
    if not texto:
        return None
    # aceita pontos como milhar e vírgula como decimal (mas mantemos string)
    m = re.search(r'(\d{1,3}(?:[.\s]\d{3})*(?:,\d+)?)(?=\s+vendid)', texto, flags=re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # fallback simples
    m2 = re.search(r'(\d+)\s+vendid', texto, flags=re.IGNORECASE)
    if m2:
        return m2.group(1)
    return None

async def pegar_text_or_none(locator, timeout=1500):
    try:
        return (await locator.inner_text(timeout=timeout)).strip()
    except:
        return None

async def scrape_mercado_livre(produto, max_itens=10):
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)   # trocar para True se quiser sem abrir janela
        context = await browser.new_context()
        page = await context.new_page()
        url = f"https://lista.mercadolivre.com.br/{produto.replace(' ', '-')}"
        await page.goto(url, timeout=60000)

        # espera os títulos na listagem
        try:
            await page.wait_for_selector("a.poly-component__title", timeout=30000)
        except PlaywrightTimeoutError:
            print("Não encontrou elementos na página de listagem.")
            await browser.close()
            return []

        # pega título + link direto da listagem (rápido e confiável)
        itens = await page.locator("a.poly-component__title").evaluate_all(
            "nodes => nodes.map(n => ({title: n.innerText.trim(), href: n.href}))"
        )

        if not itens:
            print("Nenhum item coletado na listagem.")
            await browser.close()
            return []

        itens = itens[:max_itens]
        resultados = []
        print(f"Itens para processar: {len(itens)} (limite {max_itens})")

        for idx, it in enumerate(itens, start=1):
            titulo_lista = it.get("title") or ""
            link = it.get("href")
            print(f"[{idx}/{len(itens)}] Acessando: {titulo_lista}")

            # abre uma nova página para o detalhe
            detail = await context.new_page()
            try:
                await detail.goto(link, timeout=60000)
                # espera carregamento JS
                try:
                    await detail.wait_for_load_state("networkidle", timeout=10000)
                except:
                    # se não aguardar, continuamos: algumas infos podem vir depois
                    pass

                # 1) tenta extrair JSON-LD
                jsonld = await extrair_jsonld(detail)
                titulo = None
                preco = None
                loja = None
                qtd_vendida = None

                if jsonld:
                    # título
                    titulo = jsonld.get("name") or jsonld.get("headline") or titulo_lista

                    # ofertas -> preço e vendedor
                    offers = jsonld.get("offers") or {}
                    if isinstance(offers, list) and offers:
                        offers = offers[0]
                    if isinstance(offers, dict):
                        preco = offers.get("price") or offers.get("priceSpecification", {}).get("price")
                        # seller pode ser dict com 'name'
                        seller = offers.get("seller") or {}
                        if isinstance(seller, dict):
                            loja = seller.get("name") or seller.get("nickname")
                        else:
                            loja = seller or None

                # 2) fallbacks por seletores caso jsonld não tenha ou esteja incompleto
                if not titulo:
                    titulo = await pegar_text_or_none(detail.locator("h1, h1.ui-pdp-title, h1#productTitle")) or titulo_lista

                if not preco:
                    # tenta várias possibilidades de seletor para preço
                    preco = await pegar_text_or_none(detail.locator("span.price-tag-fraction"))
                    if not preco:
                        preco = await pegar_text_or_none(detail.locator("span.andes-money-amount__fraction"))
                    # pode haver centavos em outro span
                    cents = await pegar_text_or_none(detail.locator("span.price-tag-cents")) or await pegar_text_or_none(detail.locator("span.andes-money-amount__decimals"))
                    if preco and cents:
                        preco = f"R$ {preco},{cents}"
                    elif preco:
                        preco = f"R$ {preco}"

                if not loja:
                    # tenta alguns seletores comuns de vendedor/loja
                    loja = await pegar_text_or_none(detail.locator("a.ui-pdp-seller__link"))
                    if not loja:
                        loja = await pegar_text_or_none(detail.locator("p.ui-pdp-seller_title, span.ui-pdp-seller_title"))
                    if not loja:
                        # às vezes aparece 'Loja oficial' em um span específico
                        loja = await pegar_text_or_none(detail.locator("p.ui-pdp-seller_status, span.ui-pdp-seller_status"))

                if not qtd_vendida:
                    # procura por "xxx vendidos" no texto da página (heurística)
                    body_text = await detail.locator("body").inner_text()
                    qtd_vendida = extrair_numero_vendidos(body_text)

                # normaliza valores
                titulo = titulo or titulo_lista or "Não disponível"
                preco = preco or "Não informado"
                loja = loja or "Não informado"
                qtd_vendida = qtd_vendida or "Não informado"

                resultados.append({
                    "titulo": titulo,
                    "preco": preco,
                    "loja": loja,
                    "qtd_vendida": qtd_vendida,
                    "link": link
                })

            except Exception as e:
                print(f"Erro ao processar {link}: {e}")
            finally:
                # fecha a página de detalhe
                try:
                    await detail.close()
                except:
                    pass

        # fecha browser/context
        await browser.close()
        return resultados

def salvar_csv(produtos, arquivo="resultados.csv"):
    campos = ["titulo", "preco", "loja", "qtd_vendida", "link"]
    with open(arquivo, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=campos)
        writer.writeheader()
        writer.writerows(produtos)
    print(f"✅ Salvou {len(produtos)} produtos em '{arquivo}'")

if __name__ == "__main__":
    termo = "smart tv samsung"
    produtos = asyncio.run(scrape_mercado_livre(termo, max_itens=5 ))
    print("\n📋 Produtos coletados:")
    for i, p in enumerate(produtos, start=1):
        print(f"{i}. {p['titulo']} | Preço: {p['preco']} | Loja: {p['loja']} | Vendidos: {p['qtd_vendida']}")
    salvar_csv(produtos, OUTPUT_CSV)
