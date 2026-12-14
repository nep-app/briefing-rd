"""Briefing RD: recolhe notícias e artigos sobre drogas e redução de riscos no mundo,
filtra com o Gemini pelo que serve à Europa, e publica uma página, um arquivo e um RSS.

Corre sozinho no GitHub Actions. Sem GEMINI_API_KEY corre na mesma, sem filtro nem resumos.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.parse
from pathlib import Path

import feedparser
import requests
import yaml

RAIZ = Path(__file__).parent
DOCS = RAIZ / "docs"
DADOS = RAIZ / "data"
HOJE = dt.datetime.now(dt.timezone.utc)
UA = {"User-Agent": "briefing-rd/1.0 (+https://github.com/nep-app/briefing-rd)"}

relatorio: list[str] = []  # o que correu e o que falhou, vai para o fundo da página


def log(msg: str) -> None:
    print(msg, flush=True)
    relatorio.append(msg)


# ---------------------------------------------------------------- utilidades

def chave(url: str) -> str:
    return hashlib.sha1(url.strip().lower().encode()).hexdigest()[:16]


def titulo_norm(t: str) -> str:
    return re.sub(r"[^a-z0-9à-ÿ ]", "", t.lower()).strip()[:90]


def sem_tags(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(s or ""))).strip()


def dominio(url: str) -> str:
    d = urllib.parse.urlparse(url).netloc.lower()
    return d[4:] if d.startswith("www.") else d


def item(titulo, url, fonte, data, origem, lingua="", pais="", texto=""):
    return {
        "id": chave(url), "titulo": sem_tags(titulo), "url": url, "fonte": fonte or dominio(url),
        "data": data, "origem": origem, "lingua": lingua, "pais": pais, "texto": sem_tags(texto)[:400],
    }


# ---------------------------------------------------------------- recolha

def recolher_gdelt(consultas, dias):
    out, inicio, recusas = [], time.monotonic(), 0
    for q in consultas:
        params = {"query": q, "mode": "ArtList", "format": "json", "maxrecords": "150",
                  "timespan": f"{dias}d", "sort": "DateDesc"}
        if time.monotonic() - inicio > 300 or recusas >= 3:
            log("GDELT: parei (limite de 5 minutos ou 3 recusas seguidas); o resto da recolha segue.")
            break
        try:
            # O GDELT limita a um pedido a cada 5 s por endereço, e os servidores do GitHub são partilhados:
            # quando recusa, espera uma vez e tenta de novo.
            for espera in (0, 15):
                time.sleep(espera)
                r = requests.get("https://api.gdeltproject.org/api/v2/doc/doc", params=params, headers=UA, timeout=30)
                if "limit requests" not in r.text[:200]:
                    break
            if not r.text.strip().startswith("{"):
                recusas += 1
                log(f"GDELT recusou «{q[:50]}»: {r.text.strip()[:80]}")
            else:
                recusas = 0
                arts = r.json().get("articles", [])
                for a in arts:
                    data = a.get("seendate", "")
                    data = f"{data[:4]}-{data[4:6]}-{data[6:8]}" if len(data) >= 8 else ""
                    out.append(item(a.get("title", ""), a.get("url", ""), a.get("domain", ""), data,
                                    "GDELT", a.get("language", ""), a.get("sourcecountry", "")))
                log(f"GDELT «{q[:50]}»: {len(arts)}")
        except Exception as e:  # noqa: BLE001
            recusas += 1
            log(f"GDELT falhou «{q[:50]}»: {str(e)[:80]}")
        time.sleep(8)  # o GDELT pede no máximo um pedido a cada 5 segundos
    return out


def ler_google_news(url):
    """Pede um feed do Google News; se vier vazio ou bloqueado, espera e tenta mais uma vez."""
    for espera in (0, 20):
        time.sleep(espera)
        r = requests.get(url, headers=UA, timeout=60)
        f = feedparser.parse(r.content)
        if r.status_code == 200 and f.entries:
            return f, ""
        motivo = f"HTTP {r.status_code}" + ("" if r.status_code != 200 else " sem itens")
        if b"<rss" not in r.content[:500]:
            motivo += " (não veio RSS: provável bloqueio do Google)"
    return f, motivo


def recolher_google_news(consultas, dias):
    out = []
    for c in consultas:
        url = ("https://news.google.com/rss/search?q=" + urllib.parse.quote(f"{c['q']} when:{dias}d")
               + f"&hl={c['hl']}&gl={c['gl']}&ceid={urllib.parse.quote(c['ceid'])}")
        rotulo = c.get("nome") or f"{c['hl']}/{c['gl']}"
        try:
            f, motivo = ler_google_news(url)
            for e in f.entries:
                fonte = getattr(getattr(e, "source", None), "title", "") or ""
                titulo = e.get("title", "")
                if fonte and titulo.endswith(" - " + fonte):
                    titulo = titulo[: -len(fonte) - 3]
                data = ""
                if e.get("published_parsed"):
                    data = time.strftime("%Y-%m-%d", e.published_parsed)
                out.append(item(titulo, e.get("link", ""), fonte, data, "Google News", c["hl"], c["gl"],
                                e.get("summary", "")))
            log(f"Google News {rotulo}: {len(f.entries)}" + (f" — {motivo}" if motivo else ""))
        except Exception as e:  # noqa: BLE001
            log(f"Google News {rotulo} falhou: {str(e)[:100]}")
        time.sleep(3)
    return out


# GDELT em ficheiros brutos: publicados de 15 em 15 minutos, sem o limite de pedidos da pesquisa.
GDELT_BASE = "http://data.gdeltproject.org/gdeltv2/"


def _ler_gkg(nome, termos):
    import io
    import zipfile
    try:
        r = requests.get(GDELT_BASE + nome, headers=UA, timeout=60)
        if r.status_code != 200:
            return None, []
        z = zipfile.ZipFile(io.BytesIO(r.content))
        achados = []
        with z.open(z.namelist()[0]) as fh:
            for linha in io.TextIOWrapper(fh, encoding="utf-8", errors="ignore"):
                low = linha.lower()
                if not any(t in low for t in termos):
                    continue
                col = linha.rstrip("\n").split("\t")
                if len(col) < 27:
                    continue
                url = col[4]
                m = re.search(r"<PAGE_TITLE>(.*?)</PAGE_TITLE>", col[26])
                titulo = html.unescape(m.group(1)) if m else ""
                alvo = (titulo + " " + url).lower()
                forca = sum(t in alvo for t in termos)
                if forca and titulo:
                    achados.append((forca, col[1][:8], url, titulo, col[3]))
        return True, achados
    except Exception:  # noqa: BLE001
        return False, []


def recolher_gdelt_ficheiros(cfg):
    from concurrent.futures import ThreadPoolExecutor
    horas = cfg.get("gdelt_horas", 26)
    termos = [t.lower() for t in cfg["gdelt_termos"]]
    agora = HOJE.replace(minute=HOJE.minute - HOJE.minute % 15, second=0, microsecond=0) - dt.timedelta(minutes=15)
    nomes = []
    for k in range(horas * 4):
        t = (agora - dt.timedelta(minutes=15 * k)).strftime("%Y%m%d%H%M%S")
        nomes += [f"{t}.gkg.csv.zip", f"{t}.translation.gkg.csv.zip"]
    ok = falhou = 0
    vistos_url, achados = set(), []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for res, lista in ex.map(lambda n: _ler_gkg(n, termos), nomes):
            if res:
                ok += 1
            else:
                falhou += 1
            for a in lista:
                if a[2] not in vistos_url:
                    vistos_url.add(a[2])
                    achados.append(a)
    achados.sort(key=lambda a: -a[0])
    maximo = cfg.get("gdelt_max", 200)
    out = [item(t, u, fonte, f"{d[:4]}-{d[4:6]}-{d[6:8]}", "GDELT") for _, d, u, t, fonte in achados[:maximo]]
    log(f"GDELT (ficheiros): {ok} ficheiros lidos, {falhou} falhados, {len(achados)} artigos com os termos, {len(out)} seguem")
    return out


def recolher_ue(cfg):
    """Chamadas abertas e a abrir no portal Funding & Tenders da Comissão Europeia."""
    out = []
    consulta = {"bool": {"must": [{"terms": {"type": ["1", "2", "8"]}},
                                  {"terms": {"status": ["31094501", "31094502"]}}]}}
    for texto in cfg.get("ue_termos", []):
        try:
            r = requests.post("https://api.tech.ec.europa.eu/search-api/prod/rest/search",
                              params={"apiKey": "SEDIA", "text": texto, "pageSize": "50", "pageNumber": "1"},
                              files={"query": ("blob", json.dumps(consulta), "application/json"),
                                     "languages": ("blob", '["en"]', "application/json")},
                              headers=UA, timeout=60)
            r.raise_for_status()
            res = r.json().get("results", [])
            for x in res:
                md = x.get("metadata", {}) or {}
                titulo = (md.get("title") or [x.get("title") or x.get("content") or ""])[0]
                ident = (md.get("identifier") or [""])[0]
                prazo = (md.get("deadlineDate") or [""])[0][:10]
                url = x.get("url") or (f"https://ec.europa.eu/info/funding-tenders/opportunities/portal/screen/opportunities/topic-details/{ident.lower()}" if ident else "")
                out.append(item(f"{titulo} ({ident})" if ident else titulo, url, "Comissão Europeia — Funding & Tenders",
                                HOJE.strftime("%Y-%m-%d"), "UE", "en", "UE", f"Prazo: {prazo}. {(md.get('description') or [''])[0]}"))
            log(f"UE Funding & Tenders «{texto}»: {len(res)}")
        except Exception as e:  # noqa: BLE001
            log(f"UE Funding & Tenders «{texto}» falhou: {str(e)[:100]}")
    return out


def recolher_reliefweb(cfg):
    """Ofertas de trabalho e consultorias no ReliefWeb (precisa de um appname aprovado: variável RELIEFWEB_APPNAME)."""
    appname = os.environ.get("RELIEFWEB_APPNAME", "").strip()
    if not appname:
        return []
    out = []
    try:
        corpo = {"profile": "list", "limit": 60, "sort": ["date.created:desc"],
                 "query": {"value": " OR ".join(f'"{t}"' for t in cfg.get("trabalho_termos", [])), "operator": "OR"},
                 "fields": {"include": ["title", "url", "source.name", "country.name", "date.closing", "date.created", "body"]}}
        r = requests.post(f"https://api.reliefweb.int/v2/jobs?appname={urllib.parse.quote(appname)}", json=corpo,
                          headers=UA, timeout=60)
        r.raise_for_status()
        for x in r.json().get("data", []):
            f = x.get("fields", {})
            fonte = ", ".join(s["name"] for s in f.get("source", [])[:1])
            pais = ", ".join(c["name"] for c in f.get("country", [])[:2])
            prazo = (f.get("date", {}) or {}).get("closing", "")[:10]
            out.append(item(f.get("title", ""), f.get("url", ""), fonte, (f.get("date", {}) or {}).get("created", "")[:10],
                            "ReliefWeb", "en", pais, f"Prazo: {prazo}. {f.get('body', '')[:300]}"))
        log(f"ReliefWeb (trabalho): {len(out)}")
    except Exception as e:  # noqa: BLE001
        log(f"ReliefWeb falhou: {str(e)[:100]}")
    return out


def resumo_openalex(inv):
    if not inv:
        return ""
    pos = sorted((p, w) for w, ps in inv.items() for p in ps)
    return " ".join(w for _, w in pos[:80])


def recolher_openalex(consultas, dias):
    out = []
    desde = (HOJE - dt.timedelta(days=dias)).strftime("%Y-%m-%d")
    base = {"filter": f"from_publication_date:{desde}", "per_page": "50", "sort": "publication_date:desc"}
    if os.environ.get("OPENALEX_API_KEY"):
        base["api_key"] = os.environ["OPENALEX_API_KEY"]
    for q in consultas:
        try:
            p = {**base, "filter": base["filter"] + f",title_and_abstract.search:{q}"}
            r = requests.get("https://api.openalex.org/works", params=p, headers=UA, timeout=60)
            r.raise_for_status()
            res = r.json().get("results", [])
            for w in res:
                url = w.get("doi") or w.get("id", "")
                fonte = ((w.get("primary_location") or {}).get("source") or {}).get("display_name", "")
                autores = ", ".join(a["author"]["display_name"] for a in (w.get("authorships") or [])[:3])
                out.append(item(w.get("display_name") or "", url, fonte or "OpenAlex", w.get("publication_date", ""),
                                "OpenAlex", w.get("language") or "", "",
                                f"Autores: {autores}. {resumo_openalex(w.get('abstract_inverted_index'))}"))
            log(f"OpenAlex «{q[:40]}»: {len(res)}")
        except Exception as e:  # noqa: BLE001
            log(f"OpenAlex falhou «{q[:40]}»: {e}")
        time.sleep(1)
    return out


def recolher_rss(feeds):
    out = []
    corte = (HOJE - dt.timedelta(days=7)).strftime("%Y-%m-%d")
    for url in feeds:
        try:
            f = feedparser.parse(requests.get(url, headers=UA, timeout=60).content)
            n = 0
            for e in f.entries:
                data = time.strftime("%Y-%m-%d", e.published_parsed) if e.get("published_parsed") else ""
                if data and data < corte:
                    continue
                out.append(item(e.get("title", ""), e.get("link", ""), f.feed.get("title", dominio(url)), data,
                                "RSS", texto=e.get("summary", "")))
                n += 1
            log(f"RSS {dominio(url)}: {n}")
        except Exception as e:  # noqa: BLE001
            log(f"RSS {url} falhou: {e}")
    return out


# ---------------------------------------------------------------- limpeza

def limpar(itens, vistos, excluir, maximo):
    out, urls, titulos = [], set(), set()
    for i in sorted(itens, key=lambda x: x["data"], reverse=True):
        if not i["url"].startswith("http") or len(i["titulo"]) < 15:
            continue
        if any(dominio(i["url"]).endswith(d) for d in excluir):
            continue
        t = titulo_norm(i["titulo"])
        if i["id"] in vistos or i["id"] in urls or t in titulos:
            continue
        urls.add(i["id"])
        titulos.add(t)
        out.append(i)
    log(f"Candidatos depois de tirar repetidos e já vistos: {len(out)} (máximo {maximo})")
    return out[:maximo]


# ---------------------------------------------------------------- filtro com Gemini

SECCOES = ["UE e ONU", "Europa", "Portugal", "Escócia e Reino Unido", "Investigação",
           "Alertas de substâncias", "Trabalho e oportunidades", "Mundo"]

INSTRUCOES = f"""És o filtro de um briefing diário sobre drogas, política de drogas e redução de riscos e danos,
feito para uma assistente social e ativista europeia que é ela própria pessoa que usa drogas, trabalha
em redes europeias de pessoas que usam drogas e de redução de riscos e segue a política de drogas na ONU.
Visão: direitos humanos, anti-proibicionista, liderada por pares, crítica do paternalismo.

O critério não é «é da Europa», é «serve a quem trabalha nisto na Europa». Entra:
- tudo o que é europeu sobre o tema (UE, Conselho da Europa, países, cidades, tribunais, dados, serviços);
- o que vem de fora (ONU, Américas, África, Ásia, Oceânia) quando traz um precedente, dados, uma decisão,
  uma prática ou uma luta que pode ser usada ou aprendida na Europa — mesmo que seja de um sítio remoto;
- investigação científica sobre o tema, de qualquer país;
- alertas sobre substâncias;
- OPORTUNIDADES para ela: ofertas de emprego, consultorias, bolsas, fellowships, chamadas de propostas, financiamento,
  consultas públicas, apelos a contributos e candidaturas, em drogas, redução de riscos, VIH e hepatites, direitos
  humanos, juventude, trabalho social ou saúde pública, em organizações europeias ou internacionais, ou remotas. Vão
  para a secção «Trabalho e oportunidades» e o resumo diz quem, o quê, onde e o prazo (AAAA-MM-DD) se vier no texto.
Fica de fora: notícias locais dos EUA sem lição geral; apreensões, detenções e crime sem ângulo de política;
«harm reduction» usado noutro sentido (eleições, política externa, tabaco, jogo); publicidade de clínicas;
páginas de etiqueta ou listas; conteúdo repetido.

Para cada item recebes id, título, fonte, país, língua e às vezes um excerto. Devolve SÓ um array JSON com um
objeto por item que ENTRA (os que ficam de fora não aparecem), com estes campos:
- "id": o id recebido
- "nota": 1 a 5 (5 = muda alguma coisa para a Europa; 3 = vale a pena saber). Investigação científica só leva 4 ou 5
  se trouxer dados novos ou resultados que mudam práticas ou políticas; artigos de rotina levam 2.
- "seccao": uma destas: {", ".join(SECCOES)}
- "resumo": uma ou duas frases em português de Portugal (AO90) sobre o que é e o que muda. Usa SÓ o que está no
  título e no excerto; não inventes números, nomes nem factos. Não escrevas «toxicodependente», «abuso de drogas»
  nem «adictos».
- "porque": só para itens de fora da Europa, uma frase sobre porque serve à Europa; senão "".
- "pais": o país ou região a que diz respeito, em português.
"""


GEMINI = "https://generativelanguage.googleapis.com/v1beta/models"


def candidatos_modelo(chave_api):
    """Modelos a experimentar, por ordem. GEMINI_MODEL (variável do repositório) vai sempre à frente."""
    fixo = os.environ.get("GEMINI_MODEL", "").strip()
    r = requests.get(GEMINI, headers={"x-goog-api-key": chave_api}, params={"pageSize": 200}, timeout=60)
    r.raise_for_status()
    nomes = [m["name"].split("/", 1)[1] for m in r.json().get("models", [])
             if "generateContent" in m.get("supportedGenerationMethods", [])]
    log("Gemini: modelos disponíveis: " + ", ".join(nomes[:25]))
    flash = [n for n in nomes if "flash" in n and not re.search(r"image|tts|audio|live|thinking|embed|omni", n)]
    # estáveis antes de preview, normais antes de lite, mais recentes primeiro
    flash.sort(key=lambda n: (bool(re.search(r"preview|exp", n)), "lite" in n, [-int(x) for x in re.findall(r"\d+", n)]))
    resto = [n for n in nomes if "flash" in n and n not in flash]
    return ([fixo] if fixo else []) + flash + resto


def pedir(modelo, chave_api, texto):
    corpo = {"contents": [{"parts": [{"text": texto}]}],
             "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2}}
    return requests.post(f"{GEMINI}/{modelo}:generateContent", headers={"x-goog-api-key": chave_api},
                         json=corpo, timeout=180)


def filtrar(itens, cfg):
    chave_api = os.environ.get("GEMINI_API_KEY", "").strip()
    if not chave_api:
        log("Sem GEMINI_API_KEY: sem filtro nem resumos (só os 60 mais recentes).")
        return [{**i, "nota": 3, "seccao": "Mundo", "resumo": "", "porque": "", "pais": i["pais"]} for i in itens[:60]], set()
    try:
        modelos = candidatos_modelo(chave_api)
    except Exception as e:  # noqa: BLE001
        log(f"Gemini: não consegui listar os modelos: {str(e)[:150]}")
        return [], set()
    # Experimenta cada modelo com um pedido mínimo e fica com o primeiro que responde (o nível gratuito não cobre todos).
    modelo = None
    for m in modelos[:8]:
        r = pedir(m, chave_api, 'Responde só com o JSON {"ok": true}')
        if r.status_code == 200:
            modelo = m
            break
        log(f"Gemini: {m} recusou ({r.status_code}): {r.text[:120]}")
        time.sleep(5)
    if not modelo:
        log("Gemini: nenhum modelo aceitou pedidos com esta chave.")
        return [], set()
    log(f"Gemini: modelo {modelo}")
    por_id = {i["id"]: i for i in itens}
    ficam, processados, falhas_seguidas = [], set(), 0
    lote = cfg["lote"]
    for n in range(0, len(itens), lote):
        if falhas_seguidas >= 2:
            log("Gemini: parei depois de 2 lotes falhados seguidos; o que ficou por ler volta na próxima corrida.")
            break
        parte = [{k: i[k] for k in ("id", "titulo", "fonte", "pais", "lingua", "texto")} for i in itens[n:n + lote]]
        texto_pedido = INSTRUCOES + "\n\nITENS:\n" + json.dumps(parte, ensure_ascii=False)
        ok = False
        for tentativa in range(3):
            try:
                r = pedir(modelo, chave_api, texto_pedido)
                if r.status_code == 429:
                    log(f"Gemini 429 no lote {n // lote + 1}: {r.text[:120]}")
                    time.sleep(30)
                    continue
                r.raise_for_status()
                texto = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                for d in json.loads(texto):
                    i = por_id.get(str(d.get("id")))
                    if i and int(d.get("nota", 0)) >= cfg["nota_minima"]:
                        sec = d.get("seccao") if d.get("seccao") in SECCOES else "Mundo"
                        ficam.append({**i, "nota": int(d["nota"]), "seccao": sec, "resumo": d.get("resumo", ""),
                                      "porque": d.get("porque", ""), "pais": d.get("pais", "") or i["pais"]})
                processados.update(p["id"] for p in parte)
                ok = True
                break
            except Exception as e:  # noqa: BLE001
                log(f"Gemini falhou no lote {n // lote + 1} (tentativa {tentativa + 1}): {str(e)[:150]}")
                time.sleep(10)
        falhas_seguidas = 0 if ok else falhas_seguidas + 1
        time.sleep(cfg["pausa_ia_s"])
    log(f"Gemini: ficaram {len(ficam)} de {len(itens)} (lidos pela IA: {len(processados)})")
    return ficam, processados


# ---------------------------------------------------------------- página, arquivo, RSS

CSS = """
body{font:17px/1.55 Georgia,serif;max-width:46rem;margin:0 auto;padding:1.5rem 1rem 4rem;color:#111;background:#fbfaf7}
h1{font:800 2rem/1.1 Helvetica,Arial,sans-serif;letter-spacing:-.02em;margin:.2rem 0}
h2{font:700 1.05rem Helvetica,Arial,sans-serif;text-transform:uppercase;letter-spacing:.06em;border-top:3px solid #111;padding-top:.5rem;margin-top:2.2rem}
.sub{font:14px Helvetica,Arial,sans-serif;color:#555}
.it{margin:1rem 0}.it a{color:#111;font-weight:bold;text-decoration-thickness:1px}
.meta{font:13px Helvetica,Arial,sans-serif;color:#666}
.porque{font-style:italic;color:#333}
.essencial{background:#111;color:#fbfaf7;padding:1rem 1.2rem}.essencial a{color:#fbfaf7}
.rodape{font:13px Helvetica,Arial,sans-serif;color:#666;margin-top:3rem;border-top:1px solid #ccc;padding-top:1rem}
nav a{margin-right:1rem}
"""


def e(s):
    return html.escape(s or "")


def bloco(i):
    meta = " · ".join(x for x in (i["fonte"], i.get("pais", ""), i["data"]) if x)
    porque = f'<div class="porque">Porque serve à Europa: {e(i["porque"])}</div>' if i.get("porque") else ""
    return (f'<div class="it"><a href="{e(i["url"])}">{e(i["titulo"])}</a><div class="meta">{e(meta)}</div>'
            f'<div>{e(i.get("resumo", ""))}</div>{porque}</div>')


MAX_INV = 8


def limitar_investigacao(itens, maximo):
    inv = sorted([i for i in itens if i["seccao"] == "Investigação"], key=lambda x: -x["nota"])
    fora = {i["id"] for i in inv[maximo:]}
    if fora:
        log(f"Investigação: ficaram os {maximo} melhores artigos, {len(fora)} deixados de fora")
    return [i for i in itens if i["id"] not in fora]


def pagina(itens, dia, arquivo_html):
    ordem = sorted(sorted(itens, key=lambda x: x["data"], reverse=True), key=lambda x: -x["nota"])
    top = ordem[:3]
    partes = [f"<!doctype html><html lang='pt-PT'><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
              f"<title>Briefing RD — {dia}</title><link rel='alternate' type='application/rss+xml' href='feed.xml'><style>{CSS}</style>"
              f"<nav class='sub'><a href='index.html'>Hoje</a><a href='arquivo.html'>Arquivo</a><a href='feed.xml'>RSS</a></nav>"
              f"<h1>Briefing RD</h1><div class='sub'>Drogas, política de drogas e redução de riscos — do mundo, para a Europa · {dia}</div>"]
    if not itens:
        partes.append("<p>Nada de novo que valha a pena nesta corrida.</p>")
    if top:
        partes.append("<h2>O essencial</h2><div class='essencial'>" + "".join(bloco(i) for i in top) + "</div>")
    for s in SECCOES:
        sec = [i for i in ordem[3:] if i["seccao"] == s]
        if sec:
            partes.append(f"<h2>{e(s)}</h2>" + "".join(bloco(i) for i in sec))
    partes.append("<div class='rodape'>Feito automaticamente: recolha no GDELT, Google News, OpenAlex e portal de financiamento da UE, filtro e resumos "
                  "com IA a partir do título e do excerto. Confirma na fonte antes de usar.<br>"
                  + "<br>".join(e(x) for x in relatorio) + "</div></html>")
    return "".join(partes)


def rss(itens_recentes):
    entradas = "".join(
        f"<item><title>{e(i['titulo'])}</title><link>{e(i['url'])}</link><guid isPermaLink='false'>{i['id']}</guid>"
        f"<description>{e(i.get('resumo', ''))}</description><pubDate>{e(i['dia_briefing'])}</pubDate></item>"
        for i in itens_recentes)
    return ("<?xml version='1.0' encoding='UTF-8'?><rss version='2.0'><channel><title>Briefing RD</title>"
            "<link>https://nep-app.github.io/briefing-rd/</link><description>Drogas e redução de riscos, do mundo para a Europa</description>"
            f"<language>pt-PT</language>{entradas}</channel></rss>")


def publicar(ficam):
    dia = HOJE.strftime("%Y-%m-%d")
    (DADOS / "dias").mkdir(parents=True, exist_ok=True)
    (DOCS / "dias").mkdir(parents=True, exist_ok=True)
    # Se já houve corrida hoje, junta (não perde o que saiu de manhã).
    f_dia = DADOS / "dias" / f"{dia}.json"
    antes = json.loads(f_dia.read_text()) if f_dia.exists() else []
    ids = {i["id"] for i in antes}
    todos = limitar_investigacao(antes + [i for i in ficam if i["id"] not in ids], MAX_INV)
    f_dia.write_text(json.dumps(todos, ensure_ascii=False, indent=1))

    html_dia = pagina(todos, dia, None)
    (DOCS / "dias" / f"{dia}.html").write_text(html_dia.replace("href='index.html'", "href='../index.html'")
                                                .replace("href='arquivo.html'", "href='../arquivo.html'")
                                                .replace("href='feed.xml'", "href='../feed.xml'"))
    (DOCS / "index.html").write_text(html_dia)

    dias = sorted((p.stem for p in (DADOS / "dias").glob("*.json")), reverse=True)
    lista = "".join(f"<li><a href='dias/{d}.html'>{d}</a> — {len(json.loads((DADOS / 'dias' / f'{d}.json').read_text()))} itens</li>"
                    for d in dias)
    (DOCS / "arquivo.html").write_text(
        f"<!doctype html><html lang='pt-PT'><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>Arquivo — Briefing RD</title><style>{CSS}</style><nav class='sub'><a href='index.html'>Hoje</a></nav>"
        f"<h1>Arquivo</h1><ul>{lista}</ul></html>")

    recentes = []
    for d in dias[:7]:
        for i in json.loads((DADOS / "dias" / f"{d}.json").read_text()):
            recentes.append({**i, "dia_briefing": d})
    (DOCS / "feed.xml").write_text(rss(recentes[:150]))
    (DOCS / ".nojekyll").write_text("")
    return len(todos)


# ---------------------------------------------------------------- principal

def main():
    cfg = yaml.safe_load((RAIZ / "config.yaml").read_text())
    DADOS.mkdir(exist_ok=True)
    f_vistos = DADOS / "vistos.json"
    vistos = json.loads(f_vistos.read_text()) if f_vistos.exists() else {}
    corte = (HOJE - dt.timedelta(days=cfg["dias_memoria"])).strftime("%Y-%m-%d")
    vistos = {k: v for k, v in vistos.items() if v >= corte}

    brutos = (recolher_gdelt_ficheiros(cfg)
              + recolher_google_news(cfg["google_news"], cfg["janela_dias"])
              + recolher_ue(cfg)
              + recolher_reliefweb(cfg)
              + recolher_openalex(cfg["openalex"], cfg["openalex_dias"])
              + recolher_rss(cfg.get("rss") or []))
    log(f"Recolhidos: {len(brutos)}")
    candidatos = limpar(brutos, vistos, cfg["excluir_dominios"], cfg["max_candidatos"])
    ficam, processados = filtrar(candidatos, cfg)
    global MAX_INV
    MAX_INV = cfg.get("max_investigacao", 8)

    # só se marca como visto o que a IA leu, para nada se perder numa corrida que falhe
    for k in processados:
        vistos[k] = HOJE.strftime("%Y-%m-%d")
    f_vistos.write_text(json.dumps(vistos))
    total = publicar(ficam)
    print(f"Publicados hoje: {total}")


if __name__ == "__main__":
    sys.exit(main())
