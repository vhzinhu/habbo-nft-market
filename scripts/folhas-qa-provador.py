#!/usr/bin/env python3
"""Folhas de contato de QA dos tiles do provador, por subcategoria+gênero.

Lê os mesmos tiles crus do empacotador (tiles-raw/<tipo>-<genero>/<id>.png
+ manifest.json opcional) e gera, em ~/workspace/catalogo-habbo/qa/ por
padrão, páginas PNG de no máximo 12x12 tiles:

    qa/<tipo>-<genero>-p01.png, -p02.png, ...

Cada célula reproduz o tile do site: fundo #2f3e55 de 80x80, peça 64x64
centrada, borda como a do .wr-swatch, e o id rotulado embaixo. Marcações:
  * tile vazio (transparente): X vermelho + "vazio" — é o placeholder que
    o site mostra; conferir se a peça realmente não renderiza isolada;
  * duplicado visual (mesmo hash de um id menor do grupo): ponto laranja
    no canto e sufixo "*" no rótulo — no site ele é escondido (dedup) e
    no atlas divide a célula do primeiro;
  * cabeçalho da página: grupo, página, faixa de ids e contagens.

Também grava qa/indice.md listando as folhas geradas. As folhas são para
revisão humana (não vão para o repo/site).

Uso:
    python3 scripts/folhas-qa-provador.py                 # tiles-raw -> ../qa
    python3 scripts/folhas-qa-provador.py --raw /tmp/tiles-raw --out /tmp/qa
    python3 scripts/folhas-qa-provador.py --grupos hr-M,ch-F
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parent))
from importlib import import_module

empacotar = import_module("empacotar-tiles-provador")

FUNDO_TILE = (0x2F, 0x3E, 0x55)      # .wr-swatch background-color
BORDA_TILE = (0x47, 0x55, 0x69)      # .wr-swatch border
FUNDO_FOLHA = (0x1B, 0x27, 0x40)     # --wr-bg
TEXTO = (0xEE, 0xF1, 0xFB)
MUTED = (0xA7, 0xB2, 0xD1)
LARANJA = (0xFF, 0x8C, 0x3D)
VERMELHO = (0xF8, 0x71, 0x71)

TILE = 80          # tamanho do tile no site
CELULA_W = 88      # tile + respiro
ROTULO_H = 18      # faixa do id embaixo do tile
CELULA_H = TILE + ROTULO_H + 6
CABECALHO_H = 44
MAX_COLS = 12
MAX_ROWS = 12


def _fonte(tamanho: int) -> ImageFont.ImageFont:
    for caminho in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    ):
        if Path(caminho).is_file():
            return ImageFont.truetype(caminho, tamanho)
    return ImageFont.load_default()


def gerar_folhas(tiles, out: Path, grupos: set[str] | None = None) -> list[Path]:
    por_grupo: dict[str, list] = defaultdict(list)
    for t in tiles:
        if grupos is None or t.grupo in grupos:
            por_grupo[t.grupo].append(t)

    fonte_id = _fonte(12)
    fonte_cab = _fonte(17)
    fonte_sub = _fonte(12)
    geradas: list[Path] = []
    out.mkdir(parents=True, exist_ok=True)

    for grupo in sorted(por_grupo):
        lista = sorted(por_grupo[grupo], key=lambda t: t.id)
        # Primeiro id de cada hash; os demais são duplicados visuais.
        primeiro_do_hash: dict[str, int] = {}
        duplicado_de: dict[int, int] = {}
        for t in lista:
            if t.vazio:
                continue
            if t.hash in primeiro_do_hash:
                duplicado_de[t.id] = primeiro_do_hash[t.hash]
            else:
                primeiro_do_hash[t.hash] = t.id
        n_vazios = sum(1 for t in lista if t.vazio)

        por_pagina = MAX_COLS * MAX_ROWS
        paginas = [lista[i:i + por_pagina] for i in range(0, len(lista), por_pagina)] or [[]]
        for n_pag, pagina in enumerate(paginas, 1):
            cols = min(MAX_COLS, max(1, len(pagina)))
            rows = max(1, (len(pagina) + cols - 1) // cols)
            folha = Image.new("RGB", (cols * CELULA_W + 8, CABECALHO_H + rows * CELULA_H + 8), FUNDO_FOLHA)
            d = ImageDraw.Draw(folha)
            faixa = f"ids {pagina[0].id}–{pagina[-1].id}" if pagina else "sem tiles"
            d.text((10, 6), f"{grupo}  ·  página {n_pag}/{len(paginas)}  ·  {faixa}", font=fonte_cab, fill=TEXTO)
            d.text((10, 27),
                   f"{len(lista)} tiles · {len(primeiro_do_hash)} únicos · "
                   f"{len(duplicado_de)} duplicados (*) · {n_vazios} vazios (X) · fundo #2f3e55",
                   font=fonte_sub, fill=MUTED)

            for i, t in enumerate(pagina):
                cx = 4 + (i % cols) * CELULA_W
                cy = CABECALHO_H + (i // cols) * CELULA_H
                x0, y0 = cx + (CELULA_W - TILE) // 2, cy + 2
                d.rounded_rectangle([x0, y0, x0 + TILE - 1, y0 + TILE - 1], radius=8,
                                    fill=FUNDO_TILE, outline=BORDA_TILE, width=2)
                if t.vazio or t.imagem is None:
                    d.line([x0 + 14, y0 + 14, x0 + TILE - 14, y0 + TILE - 14], fill=VERMELHO, width=3)
                    d.line([x0 + TILE - 14, y0 + 14, x0 + 14, y0 + TILE - 14], fill=VERMELHO, width=3)
                    rotulo, cor = f"{t.id} vazio", VERMELHO
                else:
                    folha.paste(t.imagem, (x0 + 8, y0 + 8), t.imagem)
                    if t.id in duplicado_de:
                        d.ellipse([x0 + TILE - 13, y0 + 4, x0 + TILE - 5, y0 + 12], fill=LARANJA)
                        rotulo, cor = f"{t.id}*", LARANJA
                    else:
                        rotulo, cor = str(t.id), TEXTO
                largura = d.textlength(rotulo, font=fonte_id)
                d.text((cx + (CELULA_W - largura) / 2, y0 + TILE + 3), rotulo, font=fonte_id, fill=cor)

            destino = out / f"{grupo}-p{n_pag:02d}.png"
            folha.save(destino, "PNG", optimize=True)
            geradas.append(destino)
    return geradas


def main(argv=None) -> int:
    repo = Path(__file__).resolve().parents[1]
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--raw", type=Path, default=repo.parent / "tiles-raw")
    ap.add_argument("--out", type=Path, default=repo.parent / "qa",
                    help="pasta das folhas (padrão: ../qa ao lado do repo)")
    ap.add_argument("--grupos", default=None, help="só estes grupos, ex.: hr-M,ch-F")
    ap.add_argument("--aceitar-tamanho-diferente", action="store_true")
    args = ap.parse_args(argv)

    tiles, avisos, fonte = empacotar.ler_tiles(args.raw, args.aceitar_tamanho_diferente)
    print(f"entrada: {args.raw} ({fonte}) — {len(tiles)} tiles")
    for a in avisos:
        print(f"  AVISO: {a}")
    if not tiles:
        print("nenhum tile encontrado; nenhuma folha gerada.", file=sys.stderr)
        return 2

    grupos = set(args.grupos.split(",")) if args.grupos else None
    geradas = gerar_folhas(tiles, args.out, grupos)
    for g in geradas:
        print(f"  {g.name} ({g.stat().st_size/1024:.0f} KiB)")

    indice = args.out / "indice.md"
    linhas = ["# Folhas de contato de QA — tiles do provador", "",
              f"Geradas de `{args.raw}` ({fonte}), {len(tiles)} tiles. "
              "Célula = tile do site (80px, fundo #2f3e55, peça 64px) + id embaixo. "
              "`*` laranja = duplicado visual (escondido no site, mesma célula no atlas); "
              "X vermelho = tile vazio (placeholder com nome no site).", ""]
    por_grupo: dict[str, list[Path]] = defaultdict(list)
    for g in geradas:
        por_grupo[g.name.rsplit("-p", 1)[0]].append(g)
    for grupo in sorted(por_grupo):
        linhas.append(f"## {grupo}")
        linhas += [f"- [{g.name}]({g.name})" for g in por_grupo[grupo]]
        linhas.append("")
    indice.write_text("\n".join(linhas), encoding="utf-8")
    print(f"{len(geradas)} folhas + indice.md em {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
