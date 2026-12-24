#!/usr/bin/env python3
"""Gera classificacao.json (cabide por set) e precos-feira.json (feira BR).

Fontes oficiais públicas, sem chave:
- furnidata_json (join set -> classname via customparams)
- wardrobe.json do repo (sets do provador)
- API pública da feira: POST habbo.com.br/api/public/marketplace/stats/batch
  em lotes de 20 com pausa. Se tomar 429/463, salva parcial com data.

Uso: python3 scripts/gerar-classificacao-e-precos.py [--sem-precos]
"""
import json
import re
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UA = {"User-Agent": "Mozilla/5.0 (compatible; habbo-nft-market catalogo; +https://github.com/vhzinhu/habbo-nft-market)"}
FURNIDATA_URLS = [
    "https://www.habbo.com.br/gamedata/furnidata_json/1",
    "https://www.habbo.com/gamedata/furnidata_json/1",
]
MARKET_URL = "https://www.habbo.com.br/api/public/marketplace/stats/batch"

# Prioridade quando um set é liberado por vários furnis.
PRIORITY = {"nft": 4, "vermelho": 3, "azul": 2, "amarelo": 1, "sem-cabide": 0}


def fetch_json(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def classify_furni(item):
    cn = item.get("classname", "")
    line = (item.get("furniline") or "")
    if cn.startswith("clothing_nft") or cn.startswith("nft_") or line.startswith("nft"):
        return "nft"
    if re.search(r"_r\d{2}_", cn) or re.match(r"clothing_ltd\d{2}_", cn) or line == "rare":
        return "vermelho"
    if cn.startswith("clothing_nt_") or not item.get("tradeable", True):
        return "azul"
    return "amarelo"


def main():
    sem_precos = "--sem-precos" in sys.argv
    wardrobe = json.loads((ROOT / "wardrobe.json").read_text(encoding="utf-8"))
    overrides_path = ROOT / "cabide-overrides.json"
    overrides = {}
    if overrides_path.exists():
        overrides = json.loads(overrides_path.read_text(encoding="utf-8"))

    furnidata = None
    for url in FURNIDATA_URLS:
        try:
            furnidata = fetch_json(url)
            print(f"furnidata ok: {url}")
            break
        except Exception as e:
            print(f"furnidata falhou {url}: {e}", file=sys.stderr)
    if furnidata is None:
        print("Sem furnidata; mantendo classificacao.json anterior.", file=sys.stderr)
        return 1

    # set id -> melhor furni (classificação mais forte)
    by_set = {}
    for item in furnidata["roomitemtypes"]["furnitype"]:
        if item.get("specialtype") != 23:
            continue
        cn = item.get("classname", "")
        if "test" in cn:
            continue
        cabide = classify_furni(item)
        for raw in str(item.get("customparams") or "").replace(";", ",").split(","):
            raw = raw.strip()
            if not raw.isdigit():
                continue
            sid = int(raw)
            cur = by_set.get(sid)
            entry = {
                "cabide": cabide,
                "classname": cn,
                "furniline": item.get("furniline"),
                "tradeable": bool(item.get("tradeable", True)),
            }
            if cur is None or PRIORITY[cabide] > PRIORITY[cur["cabide"]]:
                by_set[sid] = entry

    sets = {}
    counts = {}
    for tipo, info in wardrobe["settypes"].items():
        for s in info["sets"]:
            sid = s["id"]
            entry = by_set.get(sid)
            if entry is None:
                entry = {"cabide": "sem-cabide", "classname": None,
                         "furniline": None, "tradeable": False,
                         "club": s.get("c") == 2}
            else:
                entry = dict(entry)
            if str(sid) in overrides:
                entry["cabide"] = overrides[str(sid)]
            entry["tipo"] = tipo
            sets[str(sid)] = entry
            counts[entry["cabide"]] = counts.get(entry["cabide"], 0) + 1

    now = datetime.now(timezone.utc).isoformat()
    (ROOT / "classificacao.json").write_text(json.dumps(
        {"gerado_em": now, "contagens": counts, "sets": sets},
        ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print("classificacao:", counts)

    if sem_precos:
        return 0

    # Preços da feira: classnames únicos amarelo/vermelho negociáveis.
    classnames = sorted({e["classname"] for e in sets.values()
                         if e["classname"] and e["cabide"] in ("amarelo", "vermelho", "azul")
                         and e["tradeable"]})
    precos = {}
    parcial = False
    for i in range(0, len(classnames), 20):
        lote = classnames[i:i + 20]
        body = json.dumps({"roomItems": lote, "wallItems": []}).encode()
        req = urllib.request.Request(MARKET_URL, data=body, method="POST",
                                     headers={**UA, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            print(f"feira HTTP {e.code} no lote {i // 20}; salvando parcial.", file=sys.stderr)
            parcial = True
            break
        except Exception as e:
            print(f"feira erro no lote {i // 20}: {e}; salvando parcial.", file=sys.stderr)
            parcial = True
            break
        for it in data.get("roomItemData", []) or []:
            cn = it.get("item") or it.get("classname")
            if not cn:
                continue
            precos[cn] = {
                "media30d": it.get("averagePrice"),
                "menorOferta": it.get("currentPrice"),
                "ofertas": it.get("currentOpenOffers"),
            }
        print(f"lote {i // 20 + 1}/{(len(classnames) + 19) // 20}: {len(precos)} preços")
        time.sleep(1.2)

    # Não apaga preços bons anteriores se a coleta falhou no início.
    anterior = {}
    p = ROOT / "precos-feira.json"
    if p.exists():
        try:
            anterior = json.loads(p.read_text(encoding="utf-8")).get("precos", {})
        except Exception:
            anterior = {}
    if len(precos) < len(anterior):
        merged = dict(anterior)
        merged.update(precos)
        precos = merged
        parcial = True

    p.write_text(json.dumps(
        {"gerado_em": now, "hotel": "br", "parcial": parcial,
         "total_classnames": len(classnames), "precos": precos},
        ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"precos-feira: {len(precos)}/{len(classnames)} classnames, parcial={parcial}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
