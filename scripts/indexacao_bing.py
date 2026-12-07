#!/usr/bin/env python3
"""Robô de indexação no Bing.

Todo dia:
1. lê as URLs do sitemap publicado;
2. consulta no Bing Webmaster (GetUrlInfo) as prioritárias e um lote rotativo das demais;
3. reenvia (SubmitUrlBatch, dentro da cota diária) as que o Bing ainda não rastreou,
   prioritárias primeiro e sem repetir a mesma URL antes de `reenviar_apos_dias`;
4. reforça as prioritárias pendentes por IndexNow;
5. grava estado.json, relatorio.md e historico.csv na pasta de estado (branch indexacao-estado).

Nunca derruba o workflow por falha do Bing: anota e segue.
Variáveis: BING_API_KEY (segredo), SITE_BASE_URL, BING_SITE_URL (opcional), ESTADO_DIR.
"""
from __future__ import annotations

import csv
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from xml.etree import ElementTree

import requests

RAIZ = Path(__file__).resolve().parent.parent
API = "https://ssl.bing.com/webmaster/api.svc/json"
BASE = os.environ.get("SITE_BASE_URL", "https://leoappinheiro-commits.github.io/fontes_reforma_tribut-ria").rstrip("/")
SITE_BING = os.environ.get("BING_SITE_URL") or BASE + "/"
CHAVE_API = os.environ.get("BING_API_KEY", "").strip()
ESTADO_DIR = Path(os.environ.get("ESTADO_DIR", RAIZ / "_estado"))
AGORA = datetime.now(timezone.utc)
HOJE = AGORA.strftime("%Y-%m-%d")


def anotar(nivel: str, msg: str) -> None:
    print(f"::{nivel} title=Indexação::{msg}")


def iso(d: datetime | None) -> str | None:
    return d.strftime("%Y-%m-%dT%H:%M:%SZ") if d else None


def ler_iso(s: str | None) -> datetime | None:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) if s else None


def data_bing(valor) -> datetime | None:
    """Converte '/Date(1700000000000-0800)/' do Bing; datas zeradas viram None."""
    m = re.search(r"Date\((-?\d+)", str(valor or ""))
    if not m:
        return None
    ms = int(m.group(1))
    if ms <= 0:  # 0001-01-01 = nunca
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


# ---------- Bing Webmaster API ----------

class ErroBing(Exception):
    pass


def bing(metodo: str, params: dict | None = None, corpo: dict | None = None):
    q = {"apikey": CHAVE_API, **(params or {})}
    url = f"{API}/{metodo}"
    for tentativa in range(3):
        try:
            if corpo is None:
                r = requests.get(url, params=q, timeout=30)
            else:
                r = requests.post(url, params={"apikey": CHAVE_API}, json=corpo, timeout=60)
        except requests.RequestException as e:  # rede: tenta de novo
            erro = f"rede: {type(e).__name__}"
            time.sleep(5 * (tentativa + 1))
            continue
        if r.status_code == 200:
            return (r.json() or {}).get("d")
        erro = f"HTTP {r.status_code} {r.text[:200]}"
        if r.status_code in (429, 500, 502, 503):
            time.sleep(10 * (tentativa + 1))
            continue
        break
    raise ErroBing(erro)


# ---------- entrada ----------

def urls_do_sitemap() -> list[str]:
    r = requests.get(f"{BASE}/sitemap.xml", timeout=60)
    r.raise_for_status()
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    return [e.text.strip() for e in ElementTree.fromstring(r.content).findall("s:url/s:loc", ns)]


def relativo(url: str) -> str:
    return url[len(BASE) + 1:] if url.startswith(BASE + "/") else ("" if url.rstrip("/") == BASE else url)


def norma(url: str) -> str:
    rel = relativo(url)
    return rel.split("/")[0] if "/" in rel else "(raiz)"


def eh_urgente(url: str, conf: dict) -> bool:
    """Normas recém-publicadas: furam a fila e são reenviadas a cada `urgentes_reenviar_apos_dias`."""
    rel = relativo(url)
    return (rel in conf.get("paginas_alteradas", {}).get("paginas", [])
            or any(rel.startswith(p) for p in conf.get("prefixos_urgentes", [])))


def precisa_leitura(url: str, e_: dict, conf: dict) -> bool:
    """O Bing nunca rastreou a página, ou só rastreou a redação anterior à alteração."""
    lida = e_.get("rastreada_em")
    if not lida:
        return True
    alt = conf.get("paginas_alteradas", {})
    return relativo(url) in alt.get("paginas", []) and lida < alt["desde"]


def eh_prioritaria(url: str, conf: dict) -> bool:
    rel = relativo(url)
    return rel in conf["paginas_prioritarias"] or any(rel.startswith(p) for p in conf["prefixos_prioritarios"])


# ---------- rotina ----------

def main() -> int:
    conf = json.loads((RAIZ / "indexacao" / "prioridades.json").read_text(encoding="utf-8"))
    ESTADO_DIR.mkdir(parents=True, exist_ok=True)
    arq_estado = ESTADO_DIR / "estado.json"
    estado: dict[str, dict] = json.loads(arq_estado.read_text(encoding="utf-8")) if arq_estado.exists() else {}

    urls = urls_do_sitemap()
    print(f"{len(urls)} URLs no sitemap")
    for u in urls:
        estado.setdefault(u, {})
    for u in [u for u in estado if u not in set(urls)]:
        estado[u]["fora_do_sitemap"] = True

    prioritarias = [u for u in urls if eh_prioritaria(u, conf) or eh_urgente(u, conf)]
    enviadas_api: list[str] = []
    enviadas_indexnow: list[str] = []
    cota = None
    avisos: list[str] = []

    if CHAVE_API:
        # a cota serve também de teste da chave e do site: se falhar, não checa nada
        try:
            q = bing("GetUrlSubmissionQuota", {"siteUrl": SITE_BING}) or {}
            cota = int(q.get("DailyQuota") or 0)
        except ErroBing as e:
            avisos.append(f"API do Bing recusou a chave ou o site ({SITE_BING}): {e}")
            anotar("error", avisos[-1])
    if not CHAVE_API:
        avisos.append("Segredo BING_API_KEY ausente: nada foi consultado nem reenviado pela API do Bing.")
        anotar("warning", avisos[-1])
    elif cota is not None:
        # 1) checagem: prioritárias todo dia + as demais na ordem de checagem mais antiga
        outras = sorted((u for u in urls if u not in prioritarias),
                        key=lambda u: estado[u].get("checado_em") or "")
        fila = prioritarias + outras[: max(0, conf["checagens_por_dia"] - len(prioritarias))]
        falhas_seguidas = 0
        recusas: list[str] = []
        for i, u in enumerate(fila):
            try:
                info = bing("GetUrlInfo", {"siteUrl": SITE_BING, "url": u}) or {}
                falhas_seguidas = 0
            except ErroBing as e:
                msg = str(e)
                if "Throttle" in msg:  # o Bing limitou as consultas: para, tenta na próxima rodada
                    avisos.append(f"Bing limitou as consultas após {i} URLs (ThrottleHost); o placar pode estar atrasado.")
                    anotar("warning", avisos[-1])
                    break
                if "HTTP 400" in msg:
                    info = {}  # URL desconhecida OU recusa momentânea: não apaga o que já se sabe
                    recusas.append(msg)
                else:
                    falhas_seguidas += 1
                    if falhas_seguidas >= 5:
                        avisos.append(f"Checagem interrompida após {i} URLs: {msg}")
                        anotar("warning", avisos[-1])
                        break
                    continue
            e_ = estado[u]
            e_["checado_em"] = iso(AGORA)
            # uma data de rastreio nunca "desacontece": resposta vazia ou com erro mantém a anterior
            for campo, valor in (("rastreada_em", iso(data_bing(info.get("LastCrawledDate")))),
                                 ("descoberta_em", iso(data_bing(info.get("DiscoveryDate")))),
                                 ("http", info.get("HttpStatus")),
                                 ("links_entrada", info.get("AnchorCount"))):
                e_[campo] = valor if valor is not None else e_.get(campo)
            time.sleep(0.25)

        if recusas:
            print(f"{len(recusas)} consultas recusadas pelo Bing; exemplo: {recusas[0][:160]}")

        # 2) reenvio pela cota diária
        limite_reenvio = AGORA - timedelta(days=conf["reenviar_apos_dias"])

        def pendente(u: str) -> bool:
            e_ = estado[u]
            if not precisa_leitura(u, e_, conf):
                return False
            ult = ler_iso(e_.get("enviada_api_em"))
            if eh_urgente(u, conf):
                lim_u = AGORA - timedelta(days=conf.get("urgentes_reenviar_apos_dias", 1))
                return ult is None or ult < lim_u
            return ult is None or ult < limite_reenvio

        candidatas = sorted((u for u in urls if pendente(u)),
                            key=lambda u: (not eh_urgente(u, conf), u not in prioritarias, estado[u].get("enviada_api_em") or ""))
        lote = candidatas[:cota]
        if lote:
            try:
                bing("SubmitUrlBatch", corpo={"siteUrl": SITE_BING, "urlList": lote})
                for u in lote:
                    estado[u]["enviada_api_em"] = iso(AGORA)
                    estado[u]["envios_api"] = estado[u].get("envios_api", 0) + 1
                enviadas_api = lote
            except ErroBing as e:
                avisos.append(f"SubmitUrlBatch falhou: {e}")
                anotar("warning", avisos[-1])

    # 3) IndexNow: prioritárias ainda não rastreadas, no máximo 1 vez a cada N dias
    limite_in = AGORA - timedelta(days=conf["indexnow_apos_dias"])
    chave_in = json.loads((RAIZ / "fontes.json").read_text(encoding="utf-8"))["indexnow_key"]
    def _lim_in(u):
        return AGORA - timedelta(days=1) if eh_urgente(u, conf) else limite_in
    reforco = [u for u in prioritarias
               if precisa_leitura(u, estado[u], conf)
               and (ler_iso(estado[u].get("indexnow_em")) or datetime.min.replace(tzinfo=timezone.utc)) < _lim_in(u)]
    if reforco:
        try:
            r = requests.post("https://api.indexnow.org/indexnow", timeout=60, json={
                "host": urlparse(BASE).netloc, "key": chave_in,
                "keyLocation": f"{BASE}/{chave_in}.txt", "urlList": reforco})
            if r.status_code in (200, 202):
                for u in reforco:
                    estado[u]["indexnow_em"] = iso(AGORA)
                enviadas_indexnow = reforco
            else:
                avisos.append(f"IndexNow HTTP {r.status_code} {r.text[:200]}")
        except requests.RequestException as e:
            avisos.append(f"IndexNow: {type(e).__name__}")

    # 4) página alterada que o Bing releu: tira de anunciadas.json para o e-mail avisar de novo
    alt = conf.get("paginas_alteradas", {})
    relidas = [u for u in urls if relativo(u) in alt.get("paginas", [])
               and not precisa_leitura(u, estado[u], conf) and estado[u].get("relida_apos") != alt["desde"]]
    arq_anun = ESTADO_DIR / "anunciadas.json"
    if relidas and arq_anun.exists():
        anun = set(json.loads(arq_anun.read_text(encoding="utf-8"))) - set(relidas)
        arq_anun.write_text(json.dumps(sorted(anun), ensure_ascii=False, indent=1), encoding="utf-8")
    for u in relidas:
        estado[u]["relida_apos"] = alt["desde"]

    # 5) relatório
    arq_estado.write_text(json.dumps(estado, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    por_norma: dict[str, list[int]] = {}
    for u in urls:
        t = por_norma.setdefault(norma(u), [0, 0, 0])  # total, checadas, rastreadas
        t[0] += 1
        t[1] += bool(estado[u].get("checado_em"))
        t[2] += bool(estado[u].get("rastreada_em"))
    tot = [sum(v[i] for v in por_norma.values()) for i in range(3)]
    pend_prio = [u for u in prioritarias if precisa_leitura(u, estado[u], conf)]
    urgentes = [u for u in urls if eh_urgente(u, conf)]
    urg_ok = [u for u in urgentes if not precisa_leitura(u, estado[u], conf)]

    linhas = [
        f"# Indexação no Bing: {HOJE}",
        "",
        f"Site: {BASE}/  ·  cota diária do Bing: {cota if cota is not None else 'n/d'}",
        "",
        f"**{tot[2]} de {tot[0]} páginas já rastreadas pelo Bing** ({tot[1]} já checadas pelo robô).",
        f"Hoje: {len(enviadas_api)} reenviadas pela API, {len(enviadas_indexnow)} reforçadas por IndexNow.",
        "",
    ]
    if urgentes:
        linhas += [f"**URGENTES (normas novas e artigos alterados): {len(urg_ok)} de {len(urgentes)} "
                   "já lidas pelo Bing na redação atual.**", ""]
    if avisos:
        linhas += ["## Avisos", ""] + [f"- {a}" for a in avisos] + [""]
    linhas += ["## Por norma", "", "| Norma | Páginas | Checadas | Rastreadas | % |", "|---|---:|---:|---:|---:|"]
    for n, (t, c, r) in sorted(por_norma.items()):
        linhas.append(f"| {n} | {t} | {c} | {r} | {100 * r // t if t else 0}% |")
    linhas += ["", f"## Prioritárias ainda não rastreadas ({len(pend_prio)} de {len(prioritarias)})", ""]
    for u in pend_prio[:80]:
        e_ = estado[u]
        linhas.append(f"- {relativo(u) or '/'}: envios API {e_.get('envios_api', 0)}, último {e_.get('enviada_api_em') or 'nunca'}"
                      f", descoberta {e_.get('descoberta_em') or 'não'}")
    if len(pend_prio) > 80:
        linhas.append(f"- … e mais {len(pend_prio) - 80}")
    if enviadas_api:
        linhas += ["", "## Reenviadas hoje pela API", ""] + [f"- {relativo(u) or '/'}" for u in enviadas_api]
    relatorio = "\n".join(linhas) + "\n"
    (ESTADO_DIR / "relatorio.md").write_text(relatorio, encoding="utf-8")

    hist = ESTADO_DIR / "historico.csv"
    novo = not hist.exists()
    with hist.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if novo:
            w.writerow(["data", "paginas", "checadas", "rastreadas", "prioritarias", "prioritarias_rastreadas",
                        "enviadas_api", "enviadas_indexnow", "cota"])
        w.writerow([HOJE, tot[0], tot[1], tot[2], len(prioritarias), len(prioritarias) - len(pend_prio),
                    len(enviadas_api), len(enviadas_indexnow), cota if cota is not None else ""])

    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(relatorio)
    print(relatorio)
    return 0


if __name__ == "__main__":
    sys.exit(main())
