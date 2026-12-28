#!/usr/bin/env python3
"""Gera mercado-itens.json: catálogo completo da Feira Livre (18 mil+ itens).

Fontes oficiais públicas, sem chave:
- furnidata_json BR (todos os mobis de chão/parede + visuais, com classname,
  nome PT, categoria, negociável, furniline)
- classificacao.json + wardrobe.json do repo (cabide e peça representativa
  dos visuais, pra foto sair dos tiles pré-gerados)

Formato compacto (arrays, pra JSON leve; carrega só ao abrir a aba Mercado):
  {"gerado_em":..., "total":N, "categorias":[[chave,rotulo],...],
   "itens":[[classname, nome, categoriaIdx, tipo, cabideIdx, negociavel,
              tileRep?], ...]}
  tipo: 0 mobi (chão), 1 parede, 2 visual
  cabideIdx: 0 amarelo, 1 vermelho, 2 azul, 3 nft, 4 sem-cabide
  tileRep (só visuais com tile): "tipo:id:genero" da peça representativa

Uso: python3 scripts/gerar-mercado-itens.py [--furnidata-file caminho.json]
"""
import json
import re
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UA = "Mozilla/5.0 (compatible; habbo-nft-market catalogo; +https://github.com/vhzinhu/habbo-nft-market)"
FURNIDATA_URLS = [
    "https://www.habbo.com.br/gamedata/furnidata_json/1",
    "https://www.habbo.com/gamedata/furnidata_json/1",
]

CATEGORIAS = {
    "other": "Outros", "chair": "Cadeiras e sofás", "table": "Mesas",
    "lighting": "Iluminação", "divider": "Divisórias", "gate": "Portões",
    "wired": "Wired", "wired_effect": "Wired — efeitos",
    "wired_condition": "Wired — condições", "wired_add_on": "Wired — extras",
    "wired_trigger": "Wired — gatilhos", "vending_machine": "Máquinas de venda",
    "bed": "Camas", "rug": "Tapetes", "games": "Jogos", "pets": "Pets",
    "music": "Música", "trophy": "Troféus", "floor": "Pisos",
    "shelf": "Estantes", "credit": "Moedas e créditos", "food": "Comida",
    "teleport": "Teleportos", "sound_fx": "Efeitos sonoros",
    "present": "Presentes", "wall_decoration": "Decoração de parede",
    "roller": "Rollers", "tent": "Tendas", "extras": "Extras",
    "fortuna": "Fortuna", "leaderboards": "Placares", "window": "Janelas",
    "dimmer": "Dimmers", "wallpaper": "Papéis de parede",
    "floor_pattern": "Padrões de piso", "landscape": "Paisagens",
    "visual": "Visuais",
}
CABIDES = ["amarelo", "vermelho", "azul", "nft", "sem-cabide"]
# Peça representativa do visual: tronco/cabeça primeiro (foto reconhecível).
TIPO_PRIORIDADE = ["ch", "cc", "ha", "hr", "lg", "ca", "he", "sh", "fa",
                   "ea", "wa", "hd", "mc", "pt", "cp"]


def fetch_furnidata():
    if "--furnidata-file" in sys.argv:
        p = Path(sys.argv[sys.argv.index("--furnidata-file") + 1])
        return json.loads(p.read_text(encoding="utf-8"))
    for url in FURNIDATA_URLS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=90) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            print(f"urllib falhou {url}: {e}", file=sys.stderr)
        try:  # curl segue o redirect 307 do gamedata melhor neste ambiente
            out = subprocess.run(
                ["curl", "-sL", "-A", UA, url],
                capture_output=True, timeout=120, check=True).stdout
            return json.loads(out.decode("utf-8"))
        except Exception as e:
            print(f"curl falhou {url}: {e}", file=sys.stderr)
    raise SystemExit("Sem furnidata; mantendo mercado-itens.json anterior.")


def cabide_de(item):
    cn = item["classname"]
    line = item.get("furniline") or ""
    if cn.startswith("clothing_nft") or cn.startswith("nft_") or line.startswith("nft"):
        return "nft"
    if re.search(r"_r\d{2}_", cn) or re.match(r"clothing_ltd\d{2}_", cn) \
            or line in ("rare", "bonusrare"):
        return "vermelho"
    if cn.startswith("clothing_nt_") or not item.get("tradeable", True):
        return "azul"
    return "amarelo"


def main():
    furnidata = fetch_furnidata()
    classificacao = json.loads((ROOT / "classificacao.json").read_text(encoding="utf-8"))
    wardrobe = json.loads((ROOT / "wardrobe.json").read_text(encoding="utf-8"))

    # classname -> cabide oficial do provador + peças (pra tile representativo)
    por_id = {}
    for tipo, info in wardrobe["settypes"].items():
        for s in info["sets"]:
            por_id.setdefault((tipo, s["id"]), s)
    cabide_visual = {}
    pecas_visual = {}
    prioridade = {"nft": 4, "vermelho": 3, "azul": 2, "amarelo": 1, "sem-cabide": 0}
    for id_str, c in classificacao["sets"].items():
        cn = c.get("classname")
        if not cn:
            continue
        if cn not in cabide_visual or prioridade[c["cabide"]] > prioridade[cabide_visual[cn]]:
            cabide_visual[cn] = c["cabide"]
        sid = int(id_str)
        set_ = por_id.get((c["tipo"], sid))
        pecas_visual.setdefault(cn, []).append(
            (c["tipo"], sid, set_["g"] if set_ else "U"))

    def tile_rep(cn):
        pecas = pecas_visual.get(cn)
        if not pecas:
            return None
        tipo, sid, genero = sorted(
            pecas,
            key=lambda p: (TIPO_PRIORIDADE.index(p[0]) if p[0] in TIPO_PRIORIDADE else 99,
                           {"U": 0, "M": 1, "F": 2}.get(p[2], 3), p[1]))[0]
        return f"{tipo}:{sid}:{genero}"

    categorias = []
    cat_idx = {}

    def idx_categoria(chave):
        if chave not in cat_idx:
            cat_idx[chave] = len(categorias)
            categorias.append([chave, CATEGORIAS.get(chave, chave)])
        return cat_idx[chave]

    itens = []
    vistos = set()
    contagens = {"mobi": 0, "parede": 0, "visual": 0}
    for tipo_base, lista in ((0, furnidata["roomitemtypes"]["furnitype"]),
                             (1, furnidata["wallitemtypes"]["furnitype"])):
        for item in lista:
            cn = item["classname"]
            if cn in vistos or "test" in cn:
                continue
            vistos.add(cn)
            visual = cn.startswith("clothing_") or item.get("specialtype") == 23
            tipo = 2 if visual else tipo_base
            contagens[["mobi", "parede", "visual"][tipo]] += 1
            nome = (item.get("name") or "").strip() or cn
            cabide = cabide_visual.get(cn) if visual else None
            if cabide is None:
                cabide = cabide_de(item)
            categoria = "visual" if visual else (item.get("category") or "other")
            linha = [cn, nome, idx_categoria(categoria), tipo,
                     CABIDES.index(cabide), 1 if item.get("tradeable") else 0]
            rep = tile_rep(cn) if visual else None
            if rep:
                linha.append(rep)
            itens.append(linha)

    itens.sort(key=lambda l: (l[1].lower(), l[0]))
    saida = {
        "gerado_em": datetime.now(timezone.utc).isoformat(),
        "fonte": "furnidata_json oficial BR + classificacao/wardrobe do repo",
        "total": len(itens),
        "contagens": contagens,
        "categorias": categorias,
        "itens": itens,
    }
    texto = json.dumps(saida, ensure_ascii=False, separators=(",", ":"))
    (ROOT / "mercado-itens.json").write_text(texto, encoding="utf-8")
    print(f"mercado-itens.json: {len(itens)} itens {contagens}, "
          f"{len(texto.encode('utf-8')) / 1024:.0f} KiB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
