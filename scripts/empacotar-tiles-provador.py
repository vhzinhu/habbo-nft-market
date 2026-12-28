#!/usr/bin/env python3
"""Empacota os tiles pré-gerados do provador em atlas por subcategoria+gênero.

Entrada (gerada por outro processo, fora do repo):
    <tiles-raw>/<tipo>-<genero>/<id>.png     tiles crus 64x64 RGBA
    <tiles-raw>/manifest.json                opcional; se existir, manda nele

Saída (prevista para o GitHub Pages):
    repo/tiles/<tipo>-<genero>.webp.b64|.png.b64
                                             um atlas por tipo+gênero, em
                                             texto base64 (o push pro GitHub
                                             aqui só aceita UTF-8; o site
                                             decodifica pra Blob URL e o
                                             index.json aponta pro nome
                                             original, sem o .b64)
    repo/tiles/index.json                    tipo/gênero/id -> atlas, x, y

Regras:
  * célula fixa de 64x64, grade o mais quadrada possível, sem padding
    (a exibição é 64px inteiros, então não há sangramento entre células);
  * tiles idênticos (hash dos pixels RGBA normalizados) dividem a mesma
    célula dentro do atlas — reedições legadas não ocupam espaço de novo;
  * se os atlas de M e F de um tipo forem idênticos célula a célula
    (tipos só com peças unissex: ha, ea, fa, pt...), sai UM arquivo
    <tipo>-U.<ext> e os dois gêneros apontam para ele;
  * tile totalmente transparente não entra no atlas: vai para a lista
    "vazios" do índice, para o site mostrar o placeholder com nome sem
    gastar requisição (peça que o imaging não renderiza isolada);
  * id ausente do índice = sem tile pré-gerado -> o site cai para o
    recorte no navegador (comportamento atual), nunca para buraco branco;
  * formato: mede WebP lossless e PNG otimizado de cada atlas e, no modo
    "auto" (padrão), grava o menor dos dois por atlas. O índice carrega o
    nome do arquivo, então misturar extensões é transparente para o site.

Uso:
    python3 scripts/empacotar-tiles-provador.py            # tiles-raw -> repo/tiles
    python3 scripts/empacotar-tiles-provador.py --raw /tmp/tiles-raw --out /tmp/tiles
    python3 scripts/empacotar-tiles-provador.py --exigir-completo   # falha se faltar id do wardrobe.json
    python3 scripts/empacotar-tiles-provador.py --formato webp      # força um formato

Só depende de Pillow. Não edita index.html; a integração está descrita em
~/workspace/catalogo-habbo/qa/integracao.md (fora do repo).
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import io
import json
import math
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image

CELL = 64
TIPOS = ["hd", "hr", "ch", "cc", "lg", "sh", "ha", "he", "ea", "fa", "ca", "wa", "cp", "pt", "mc"]
GENEROS = ["M", "F"]
PASTA_RE = re.compile(r"^([a-z]{2})-([MF])$")


@dataclass
class Tile:
    tipo: str
    genero: str
    id: int
    caminho: Path | None = None
    imagem: Image.Image | None = None  # RGBA normalizada
    hash: str = ""
    vazio: bool = False
    pixels_opacos: int = 0

    @property
    def grupo(self) -> str:
        return f"{self.tipo}-{self.genero}"


@dataclass
class Atlas:
    nome: str  # ex.: "hr-M" ou "ha-U" (M e F idênticos)
    grupos: list[str] = field(default_factory=list)  # grupos que apontam p/ ele
    celulas: list[Tile] = field(default_factory=list)  # tiles únicos, em ordem
    cols: int = 0
    rows: int = 0
    arquivo: str = ""
    formato: str = ""
    bytes_webp: int = 0
    bytes_png: int = 0
    bytes_final: int = 0
    hash_arquivo: str = ""

    @property
    def largura(self) -> int:
        return self.cols * CELL

    @property
    def altura(self) -> int:
        return self.rows * CELL


# --------------------------------------------------------------------------
# Leitura dos tiles crus (manifest.json se houver; senão, varre as pastas)
# --------------------------------------------------------------------------

def _normalizar(img: Image.Image) -> Image.Image:
    """RGBA com RGB zerado onde alpha=0 (melhora hash, dedup e compressão;
    pixel invisível não pode diferenciar dois tiles visualmente iguais)."""
    img = img.convert("RGBA")
    dados = bytearray(img.tobytes())
    for i in range(3, len(dados), 4):
        if dados[i] == 0:
            dados[i - 3] = dados[i - 2] = dados[i - 1] = 0
    return Image.frombytes("RGBA", img.size, bytes(dados))


def _carregar(tile: Tile, avisos: list[str], aceitar_tamanho: bool) -> bool:
    if tile.caminho is None or not tile.caminho.is_file():
        avisos.append(f"{tile.grupo}/{tile.id}: arquivo não encontrado ({tile.caminho})")
        return False
    with Image.open(tile.caminho) as bruto:
        img = _normalizar(bruto)
    if img.size != (CELL, CELL):
        if not aceitar_tamanho:
            avisos.append(
                f"{tile.grupo}/{tile.id}: tamanho {img.size[0]}x{img.size[1]} != {CELL}x{CELL} "
                "(use --aceitar-tamanho-diferente p/ centralizar com corte/preenchimento)"
            )
            return False
        tela = Image.new("RGBA", (CELL, CELL), (0, 0, 0, 0))
        tela.paste(img, ((CELL - img.width) // 2, (CELL - img.height) // 2))
        img = tela
        avisos.append(f"{tile.grupo}/{tile.id}: tamanho ajustado para {CELL}x{CELL} (centralizado)")
    tile.imagem = img
    tile.hash = hashlib.sha256(img.tobytes()).hexdigest()
    alpha = img.getchannel("A")
    tile.pixels_opacos = sum(1 for a in alpha.tobytes() if a > 0)
    tile.vazio = tile.pixels_opacos == 0
    if 0 < tile.pixels_opacos < 4:
        avisos.append(f"{tile.grupo}/{tile.id}: só {tile.pixels_opacos}px visível(is) — conferir no QA")
    return True


def _tiles_do_manifest(raw: Path) -> list[Tile] | None:
    """Aceita os formatos plausíveis de manifest.json; None se não houver.

    Suportados:
      [{"tipo":"hr","genero":"M","id":100,"arquivo":"hr-M/100.png"}, ...]
      {"tiles": [ ...idem... ]}
      {"hr-M": {"100": "hr-M/100.png"}}  /  {"hr": {"M": {"100": "..."}}}
    Chaves em inglês (type/gender/file/path) também são aceitas. Entrada com
    "vazio"/"empty": true ou "status": "vazio"/"empty" entra sem arquivo.
    """
    caminho = raw / "manifest.json"
    if not caminho.is_file():
        return None
    dados = json.loads(caminho.read_text(encoding="utf-8"))
    tiles: list[Tile] = []

    def add(tipo, genero, id_, arquivo, vazio=False):
        p = None
        if arquivo:
            p = Path(arquivo)
            if not p.is_absolute():
                p = raw / p
        t = Tile(str(tipo), str(genero).upper(), int(id_), p)
        t.vazio = bool(vazio)
        tiles.append(t)

    def de_lista(lista):
        for e in lista:
            if not isinstance(e, dict):
                continue
            tipo = e.get("tipo") or e.get("type")
            genero = e.get("genero") or e.get("gender") or e.get("g")
            grupo = e.get("grupo") or e.get("group")
            if (not tipo or not genero) and grupo and PASTA_RE.match(str(grupo)):
                tipo, genero = PASTA_RE.match(str(grupo)).groups()
            arquivo = e.get("arquivo") or e.get("file") or e.get("path") or e.get("caminho")
            if not arquivo and tipo and genero and e.get("id") is not None:
                arquivo = f"{tipo}-{str(genero).upper()}/{e['id']}.png"
            vazio = e.get("vazio") or e.get("empty") or str(e.get("status", "")).lower() in ("vazio", "empty")
            if tipo and genero and e.get("id") is not None:
                add(tipo, genero, e["id"], None if vazio else arquivo, vazio)

    if isinstance(dados, list):
        de_lista(dados)
    elif isinstance(dados, dict) and isinstance(dados.get("tiles"), list):
        de_lista(dados["tiles"])
    elif isinstance(dados, dict):
        for chave, valor in dados.items():
            m = PASTA_RE.match(chave)
            if m and isinstance(valor, dict):
                for id_, arquivo in valor.items():
                    add(m.group(1), m.group(2), id_, arquivo if isinstance(arquivo, str) else None)
            elif chave in TIPOS and isinstance(valor, dict):
                for genero, por_id in valor.items():
                    if isinstance(por_id, dict):
                        for id_, arquivo in por_id.items():
                            add(chave, genero, id_, arquivo if isinstance(arquivo, str) else None)
    return tiles or None


def _tiles_das_pastas(raw: Path) -> list[Tile]:
    tiles = []
    if not raw.is_dir():
        return tiles
    for pasta in sorted(raw.iterdir()):
        m = PASTA_RE.match(pasta.name) if pasta.is_dir() else None
        if not m:
            continue
        for arq in sorted(pasta.glob("*.png")):
            if arq.stem.isdigit():
                tiles.append(Tile(m.group(1), m.group(2), int(arq.stem), arq))
    return tiles


def ler_tiles(raw: Path, aceitar_tamanho: bool = False) -> tuple[list[Tile], list[str], str]:
    """Lê todos os tiles crus. Retorna (tiles carregados, avisos, fonte)."""
    avisos: list[str] = []
    tiles = _tiles_do_manifest(raw)
    fonte = "manifest.json"
    if tiles is None:
        tiles = _tiles_das_pastas(raw)
        fonte = "pastas <tipo>-<genero>/<id>.png (sem manifest.json)"
    # Última ocorrência vence se o manifest repetir um id.
    por_chave: dict[tuple[str, str, int], Tile] = {}
    for t in tiles:
        if (t.tipo, t.genero, t.id) in por_chave:
            avisos.append(f"{t.grupo}/{t.id}: duplicado na entrada; mantida a última ocorrência")
        por_chave[(t.tipo, t.genero, t.id)] = t
    carregados = []
    for t in sorted(por_chave.values(), key=lambda x: (x.tipo, x.genero, x.id)):
        if t.vazio and t.caminho is None:
            carregados.append(t)  # vazio declarado no manifest, sem arquivo
        elif _carregar(t, avisos, aceitar_tamanho):
            carregados.append(t)
    return carregados, avisos, fonte


def ids_esperados(wardrobe_json: Path) -> dict[str, set[int]]:
    """Ids visíveis por tipo-gênero, replicando wrSetsFor() do index.html:
    gênero igual ou 'U', fora os sets de teste 4207-4278 sem nome, sem repetir id."""
    dados = json.loads(wardrobe_json.read_text(encoding="utf-8"))
    esperado: dict[str, set[int]] = {}
    for tipo in TIPOS:
        sets = dados.get("settypes", {}).get(tipo, {}).get("sets", [])
        for genero in GENEROS:
            ids = set()
            for s in sets:
                if s.get("g") not in (genero, "U"):
                    continue
                if not s.get("n") and 4207 <= s["id"] <= 4278:
                    continue
                ids.add(int(s["id"]))
            esperado[f"{tipo}-{genero}"] = ids
    return esperado


# --------------------------------------------------------------------------
# Montagem dos atlas
# --------------------------------------------------------------------------

def montar_atlas(tiles: list[Tile]) -> tuple[dict[str, Atlas], dict[str, dict[int, tuple[str, int, int]]], dict[str, list[int]]]:
    """Retorna (atlas por nome, mapa grupo->{id:(atlas,x,y)}, vazios por grupo)."""
    por_grupo: dict[str, list[Tile]] = defaultdict(list)
    for t in tiles:
        por_grupo[t.grupo].append(t)

    # Células únicas por grupo (dedup por hash, ordem do menor id).
    celulas_grupo: dict[str, list[Tile]] = {}
    posicao: dict[str, dict[int, int]] = {}  # grupo -> id -> índice da célula
    vazios: dict[str, list[int]] = {}
    for grupo, lista in sorted(por_grupo.items()):
        unicas: list[Tile] = []
        indice_por_hash: dict[str, int] = {}
        posicao[grupo] = {}
        vazios[grupo] = []
        for t in sorted(lista, key=lambda x: x.id):
            if t.vazio:
                vazios[grupo].append(t.id)
                continue
            if t.hash not in indice_por_hash:
                indice_por_hash[t.hash] = len(unicas)
                unicas.append(t)
            posicao[grupo][t.id] = indice_por_hash[t.hash]
        celulas_grupo[grupo] = unicas

    # Atlas idêntico entre M e F do mesmo tipo vira um arquivo só (<tipo>-U).
    atlas_por_nome: dict[str, Atlas] = {}
    nome_do_grupo: dict[str, str] = {}
    for tipo in TIPOS:
        gm, gf = f"{tipo}-M", f"{tipo}-F"
        tem_m, tem_f = gm in celulas_grupo, gf in celulas_grupo
        identicos = (
            tem_m and tem_f
            and [t.hash for t in celulas_grupo[gm]] == [t.hash for t in celulas_grupo[gf]]
            and posicao[gm] == posicao[gf]
        )
        if identicos:
            nome = f"{tipo}-U"
            atlas_por_nome[nome] = Atlas(nome=nome, grupos=[gm, gf], celulas=celulas_grupo[gm])
            nome_do_grupo[gm] = nome_do_grupo[gf] = nome
        else:
            for grupo in (gm, gf):
                if grupo in celulas_grupo:
                    atlas_por_nome[grupo] = Atlas(nome=grupo, grupos=[grupo], celulas=celulas_grupo[grupo])
                    nome_do_grupo[grupo] = grupo
    # Grupos fora da lista conhecida (não deveria acontecer) também entram.
    for grupo, unicas in celulas_grupo.items():
        if grupo not in nome_do_grupo:
            atlas_por_nome[grupo] = Atlas(nome=grupo, grupos=[grupo], celulas=unicas)
            nome_do_grupo[grupo] = grupo

    for atlas in atlas_por_nome.values():
        n = len(atlas.celulas)
        atlas.cols = max(1, math.ceil(math.sqrt(n))) if n else 0
        atlas.rows = math.ceil(n / atlas.cols) if n else 0

    mapa: dict[str, dict[int, tuple[str, int, int]]] = {}
    for grupo, por_id in posicao.items():
        nome = nome_do_grupo[grupo]
        cols = atlas_por_nome[nome].cols
        mapa[grupo] = {
            id_: (nome, (cel % cols) * CELL, (cel // cols) * CELL)
            for id_, cel in sorted(por_id.items())
        }
    return atlas_por_nome, mapa, {g: sorted(v) for g, v in vazios.items() if v}


def renderizar(atlas: Atlas) -> Image.Image:
    img = Image.new("RGBA", (max(atlas.largura, 1), max(atlas.altura, 1)), (0, 0, 0, 0))
    for i, tile in enumerate(atlas.celulas):
        img.paste(tile.imagem, ((i % atlas.cols) * CELL, (i // atlas.cols) * CELL))
    return img


def codificar(img: Image.Image, formato: str, metodo_webp: int = 6) -> bytes:
    buf = io.BytesIO()
    if formato == "webp":
        # Lossless (pixel art + alpha semitransparente nas bordas). Sem
        # exact=True: o RGB de pixel 100% transparente pode mudar na
        # codificação, o que é invisível e economiza bytes; todo pixel
        # visível é preservado (conferido por round-trip célula a célula).
        # method=6 é o esforço máximo (~5% menor que method=4 no teste
        # sintético, ~5x mais lento): arquivo de build, não de runtime.
        # Para iteração rápida, --metodo-webp 4.
        img.save(buf, "WEBP", lossless=True, quality=100, method=metodo_webp)
    else:
        img.save(buf, "PNG", optimize=True, compress_level=9)
    return buf.getvalue()


def indice_json(atlas_por_nome, mapa, vazios, codificacao: str) -> dict:
    atlases = {
        nome: {
            "arquivo": a.arquivo,
            "cols": a.cols,
            "rows": a.rows,
            "largura": a.largura,
            "altura": a.altura,
            "hash": a.hash_arquivo,
        }
        for nome, a in sorted(atlas_por_nome.items())
        if a.celulas
    }
    if codificacao == "compacto":
        # ids[] e celulas[] paralelos; x=(c%cols)*64, y=(c//cols)*64.
        grupos = {}
        for grupo in sorted(set(mapa) | set(vazios)):
            por_id = mapa.get(grupo, {})
            nome = next(iter(por_id.values()))[0] if por_id else None
            cols = atlas_por_nome[nome].cols if nome else 1
            grupos[grupo] = {
                "atlas": nome,
                "ids": list(por_id.keys()),
                "celulas": [(y // CELL) * cols + (x // CELL) for _, x, y in por_id.values()],
                **({"vazios": vazios[grupo]} if grupo in vazios else {}),
            }
        return {"v": 1, "celula": CELL, "codificacao": "compacto", "atlases": atlases, "grupos": grupos}
    # "mapa": leitura direta tipo/gênero/id -> [x, y] (+ atlas do grupo).
    grupos = {}
    for grupo in sorted(set(mapa) | set(vazios)):
        por_id = mapa.get(grupo, {})
        nome = next(iter(por_id.values()))[0] if por_id else None
        grupos[grupo] = {
            "atlas": nome,
            "tiles": {str(id_): [x, y] for id_, (_, x, y) in por_id.items()},
            **({"vazios": vazios[grupo]} if grupo in vazios else {}),
        }
    return {"v": 1, "celula": CELL, "codificacao": "mapa", "atlases": atlases, "grupos": grupos}


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv=None) -> int:
    repo = Path(__file__).resolve().parents[1]
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--raw", type=Path, default=repo.parent / "tiles-raw",
                    help="pasta dos tiles crus (padrão: ../tiles-raw ao lado do repo)")
    ap.add_argument("--out", type=Path, default=repo / "tiles",
                    help="pasta de saída dos atlas + index.json (padrão: repo/tiles)")
    ap.add_argument("--formato", choices=["auto", "webp", "png", "ambos"], default="auto",
                    help="auto = menor arquivo por atlas; ambos = grava os dois p/ comparar")
    ap.add_argument("--indice", choices=["mapa", "compacto"], default="mapa",
                    help="codificação do index.json (os dois tamanhos são medidos e impressos)")
    ap.add_argument("--wardrobe", type=Path, default=repo / "wardrobe.json",
                    help="wardrobe.json p/ conferir completude (ids esperados por grupo)")
    ap.add_argument("--exigir-completo", action="store_true",
                    help="falha sem gravar se faltar qualquer id esperado do wardrobe.json")
    ap.add_argument("--aceitar-tamanho-diferente", action="store_true",
                    help="centraliza tiles fora de 64x64 em vez de rejeitar")
    ap.add_argument("--metodo-webp", type=int, default=6, choices=range(7),
                    help="esforço do WebP lossless (padrão 6; 4 é ~5x mais rápido e ~5%% maior)")
    ap.add_argument("--relatorio", type=Path, default=None,
                    help="grava também um JSON com as medições neste caminho")
    args = ap.parse_args(argv)

    tiles, avisos, fonte = ler_tiles(args.raw, args.aceitar_tamanho_diferente)
    print(f"entrada: {args.raw} ({fonte}) — {len(tiles)} tiles carregados")
    for a in avisos:
        print(f"  AVISO: {a}")
    if not tiles:
        print("nenhum tile encontrado; nada gravado.", file=sys.stderr)
        return 2

    # Completude contra o wardrobe.json (só avisa, salvo --exigir-completo).
    faltando: dict[str, list[int]] = {}
    if args.wardrobe.is_file():
        esperado = ids_esperados(args.wardrobe)
        presentes: dict[str, set[int]] = defaultdict(set)
        for t in tiles:
            presentes[t.grupo].add(t.id)
        for grupo, ids in sorted(esperado.items()):
            falta = sorted(ids - presentes.get(grupo, set()))
            if falta:
                faltando[grupo] = falta
        total_falta = sum(len(v) for v in faltando.values())
        print(f"completude: {sum(len(v) for v in esperado.values()) - total_falta}/"
              f"{sum(len(v) for v in esperado.values())} ids esperados presentes"
              + (f"; faltam {total_falta} em {len(faltando)} grupos" if total_falta else ""))
        for grupo, falta in faltando.items():
            print(f"  {grupo}: faltam {len(falta)} (ex.: {falta[:8]})")
        if faltando and args.exigir_completo:
            print("--exigir-completo: nada gravado.", file=sys.stderr)
            return 2

    atlas_por_nome, mapa, vazios = montar_atlas(tiles)
    args.out.mkdir(parents=True, exist_ok=True)

    total_webp = total_png = total_final = 0
    linhas = []
    for nome, atlas in sorted(atlas_por_nome.items()):
        if not atlas.celulas:
            continue
        img = renderizar(atlas)
        dados = {"webp": codificar(img, "webp", args.metodo_webp), "png": codificar(img, "png")}
        atlas.bytes_webp, atlas.bytes_png = len(dados["webp"]), len(dados["png"])
        if args.formato == "ambos":
            escolhidos = ["webp", "png"]
            atlas.formato = "webp"  # o índice aponta p/ o webp; png é só comparação
        elif args.formato == "auto":
            escolhidos = [min(dados, key=lambda f: len(dados[f]))]
            atlas.formato = escolhidos[0]
        else:
            escolhidos = [args.formato]
            atlas.formato = args.formato
        for formato in escolhidos:
            # Publicado como texto base64 (.b64): o push só aceita UTF-8.
            (args.out / f"{nome}.{formato}.b64").write_bytes(
                base64.encodebytes(dados[formato]))
        atlas.arquivo = f"{nome}.{atlas.formato}"
        atlas.bytes_final = len(dados[atlas.formato])
        atlas.hash_arquivo = hashlib.sha256(dados[atlas.formato]).hexdigest()[:12]
        total_webp += atlas.bytes_webp
        total_png += atlas.bytes_png
        total_final += atlas.bytes_final
        n_tiles = sum(len(mapa[g]) for g in atlas.grupos)
        linhas.append({
            "atlas": nome, "grupos": atlas.grupos, "tiles": n_tiles,
            "unicos": len(atlas.celulas), "duplicados": n_tiles - len(atlas.celulas),
            "cols": atlas.cols, "rows": atlas.rows,
            "webp": atlas.bytes_webp, "png": atlas.bytes_png,
            "formato": atlas.formato, "bytes": atlas.bytes_final,
        })
        print(f"  {nome:8s} {n_tiles:4d} tiles -> {len(atlas.celulas):4d} células "
              f"({atlas.cols}x{atlas.rows}, {atlas.largura}x{atlas.altura})  "
              f"webp {atlas.bytes_webp/1024:7.1f} KiB | png {atlas.bytes_png/1024:7.1f} KiB "
              f"-> {atlas.arquivo} ({atlas.bytes_final/1024:.1f} KiB)")

    # Mede as duas codificações do índice; grava a escolhida.
    tamanhos_indice = {}
    for cod in ("mapa", "compacto"):
        bruto = json.dumps(indice_json(atlas_por_nome, mapa, vazios, cod),
                           ensure_ascii=False, separators=(",", ":")).encode()
        tamanhos_indice[cod] = {"bytes": len(bruto), "gzip": len(gzip.compress(bruto, 9))}
        if cod == args.indice:
            (args.out / "index.json").write_bytes(bruto)
    n_vazios = sum(len(v) for v in vazios.values())
    print(f"total atlas: webp {total_webp/1024:.1f} KiB | png {total_png/1024:.1f} KiB | "
          f"gravado ({args.formato}) {total_final/1024:.1f} KiB em {len(linhas)} arquivos")
    print(f"índice gravado ({args.indice}): {tamanhos_indice[args.indice]['bytes']/1024:.1f} KiB "
          f"(gzip {tamanhos_indice[args.indice]['gzip']/1024:.1f} KiB); "
          f"alternativa: " + ", ".join(
              f"{c} {t['bytes']/1024:.1f} KiB/gzip {t['gzip']/1024:.1f} KiB"
              for c, t in tamanhos_indice.items() if c != args.indice))
    print(f"vazios (fora do atlas, placeholder no site): {n_vazios}")
    print(f"saída: {args.out}")

    if args.relatorio:
        args.relatorio.parent.mkdir(parents=True, exist_ok=True)
        args.relatorio.write_text(json.dumps({
            "fonte": fonte, "tiles": len(tiles), "avisos": avisos,
            "faltando": {g: len(v) for g, v in faltando.items()},
            "atlas": linhas, "total_webp": total_webp, "total_png": total_png,
            "total_gravado": total_final, "indice": tamanhos_indice,
            "vazios": n_vazios,
        }, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
