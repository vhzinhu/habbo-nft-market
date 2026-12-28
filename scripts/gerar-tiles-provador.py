#!/usr/bin/env python3
"""Gera offline os tiles 64x64 do provador (clone da lógica do index.html).

Replica exatamente o que o navegador faz hoje em renderWrSwatches +
wrPieceOnlyDataUrl / wrFaceOnlyDataUrl, mas pré-gerado com PIL:

- figure só com a peça, cores padrão de wrDefaultColors (nc<3: tudo a
  primeira cor selecionável da paleta; nc>=3: A-B-A com sel[16]);
- cp (estampa) com a camisa clássica cinza (cor 64) de base;
- ca/cc de mochila/asas (regex /mochila|\\basas?\\b/i no nome) em
  direction 7, demais em direction 2; gesture=std, size=l (128x220);
- máscara por diferença contra o render base (dist>12 somando os 4
  canais, alpha>=24, alpha original preservado);
- remoção cirúrgica de fragmentos de pele por componente (regras do JS)
  e limpeza pós-remoção;
- tile 64x64, peça centrada em caixa de 60px, teto de ampliação 3.5x,
  redução com suavização de área (BOX, pré-multiplicado como o canvas)
  e ampliação nearest;
- hd (rosto): máscara de maxilar (jaw) aprovada, tile 64x64 nearest.

Fonte: imaging oficial https://www.habbo.com.br/habbo-imaging/avatarimage
Os renders brutos ficam em cache fora do repo (../render-cache) para
reexecução sem rebaixar. Saída em ../tiles-raw/<tipo>-<genero>/<id>.png
+ ../tiles-raw/manifest.json.

Uso:
  python3 scripts/gerar-tiles-provador.py [--concorrencia 10]
      [--tipos hr,hd] [--generos M,F] [--limite N] [--sem-download]

Dependências: Pillow, numpy e (opcional, preferido no download) requests.
--sem-download usa só o cache (falha o que não estiver cacheado).
Se o imaging bloquear de forma persistente (40 falhas seguidas após os
retries), o script para e reporta, sem trocar de fonte.
"""
import argparse
import json
import math
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import numpy as np
from PIL import Image

try:
    import requests
except ImportError:  # cai para o urllib (ver fetch_render)
    requests = None

REPO = Path(__file__).resolve().parent.parent
CATALOGO = REPO.parent
HABBO_IMAGING = "https://www.habbo.com.br/habbo-imaging/avatarimage"
UA = {"User-Agent": "Mozilla/5.0 (compatible; habbo-nft-market catalogo; "
                    "+https://github.com/vhzinhu/habbo-nft-market)"}
# Ordem de montagem da figure (SETTYPE_ORDER do index.html).
SETTYPE_ORDER = ['hd', 'hr', 'ch', 'cc', 'lg', 'sh', 'ha', 'he', 'ea',
                 'fa', 'ca', 'wa', 'cp', 'pt', 'mc']
WR_CLASSIC_DEFAULTS = {
    'M': {'hd': 180, 'hr': 100, 'ch': 210, 'lg': 270, 'sh': 290},
    'F': {'hd': 600, 'hr': 515, 'ch': 630, 'lg': 695, 'sh': 725},
}
W, H = 128, 220
# Limites [esquerda, direita] do maxilar por linha (wrFaceOnlyDataUrl).
JAW = {
    97: (48, 89), 98: (48, 89), 99: (48, 89), 100: (50, 87), 101: (50, 87),
    102: (56, 87), 103: (56, 87), 104: (58, 87), 105: (58, 87),
    106: (60, 85), 107: (60, 85), 108: (62, 83), 109: (62, 83),
    110: (64, 81), 111: (64, 81), 112: (68, 78), 113: (68, 78),
}
DE_COSTAS_RE = re.compile(r"mochila|\basas?\b|guitarra|\bespada\b|aljava",
                          re.IGNORECASE | re.ASCII)
# Capas cc que de frente são só alças/fragmento (verificado nas folhas QA
# e no render bruto); de costas a capa aparece inteira. Capas-casaco
# (chuva/smoking/elegância/bruxa) ficam de frente: o tile já é a peça.
DE_COSTAS_IDS_CC = {3946, 3955, 4179, 4386, 4387, 4942, 5382, 5945,
                    6160, 6423}


def js_round(x):
    """Math.round do JS (meio para cima), não o round bancário do Python."""
    return math.floor(x + 0.5)


# ---------------------------------------------------------------- wardrobe
def wr_is_test_set(s):
    return not s.get('n') and 4207 <= s['id'] <= 4278


def wr_set_order_key(s):
    standard = 0 if (not s.get('n') and s['id'] < 4000) else 1
    return (standard, s.get('c') or 0, s['id'])


def wr_sets_for(wardrobe, tipo, genero):
    info = wardrobe['settypes'].get(tipo)
    if not info:
        return []
    sets = [s for s in info['sets']
            if s['g'] in (genero, 'U') and not wr_is_test_set(s)]
    sets.sort(key=wr_set_order_key)
    seen, out = set(), []
    for s in sets:
        if s['id'] in seen:
            continue
        seen.add(s['id'])
        out.append(s)
    return out


def wr_get_set(wardrobe, tipo, sid):
    info = wardrobe['settypes'].get(tipo)
    if not info:
        return None
    for s in info['sets']:
        if s['id'] == sid:
            return s
    return None


def wr_palette(wardrobe, tipo):
    info = wardrobe['settypes'].get(tipo)
    if not info:
        return []
    return wardrobe['palettes'].get(str(info['paletteid'])) or \
        wardrobe['palettes'].get(info['paletteid']) or []


def wr_default_colors(wardrobe, tipo, set_obj):
    if not set_obj or not set_obj.get('nc'):
        return []
    sel = [c for c in wr_palette(wardrobe, tipo) if c.get('sel')]
    first = sel[0]['id'] if sel else '1'
    if set_obj['nc'] < 3:
        return [first] * set_obj['nc']
    second = None
    for idx in (16, 1, 0):
        if idx < len(sel):
            second = sel[idx]['id']
            break
    if not second:
        second = first
    return [second if i == 1 else first for i in range(set_obj['nc'])]


def build_figure_string(fig):
    parts = []
    for t in SETTYPE_ORDER:
        e = fig.get(t)
        if not e:
            continue
        s = f"{t}-{e['id']}"
        if e.get('colors'):
            s += '-' + '-'.join(str(c) for c in e['colors'])
        parts.append(s)
    return '.'.join(parts)


def figure_url(fig, genero, direction):
    # encodeURIComponent: não escapa -_.!~*'()
    fig_str = urllib.parse.quote(build_figure_string(fig), safe="-_.!~*'()")
    return (f"{HABBO_IMAGING}?figure={fig_str}&gender={genero}&size=l"
            f"&direction={direction}&head_direction={direction}"
            f"&action=std&gesture=std")


def tile_jobs(wardrobe, tipos, generos):
    """Um job por tile visível (tipo+gênero+id), na ordem da grade."""
    jobs = []
    for tipo in tipos:
        for genero in generos:
            for s in wr_sets_for(wardrobe, tipo, genero):
                if tipo == 'hd':
                    fig = {'hd': {'id': s['id'],
                                  'colors': wr_default_colors(wardrobe, 'hd', s)}}
                    jobs.append(dict(tipo=tipo, genero=genero, set=s,
                                     url=figure_url(fig, genero, 2),
                                     base_url=None, base_f_url=None,
                                     direcao=2))
                    continue
                piece_fig = {tipo: {'id': s['id'],
                                    'colors': wr_default_colors(wardrobe, tipo, s)}}
                base_fig = {}
                if tipo == 'cp':
                    classic_ch = WR_CLASSIC_DEFAULTS[genero]['ch']
                    ch_set = wr_get_set(wardrobe, 'ch', classic_ch)
                    ch_entry = {'id': classic_ch,
                                'colors': ['64'] * ch_set['nc']
                                if ch_set and ch_set.get('nc') else []}
                    piece_fig = {'ch': ch_entry, 'cp': piece_fig['cp']}
                    base_fig = {'ch': ch_entry}
                de_costas = tipo in ('ca', 'cc') and (
                    DE_COSTAS_RE.search(s.get('n') or '')
                    or (tipo == 'cc' and s['id'] in DE_COSTAS_IDS_CC))
                direcao = 7 if de_costas else 2
                # Peça só-feminina força a roupa padrão feminina no render;
                # a segunda base é exatamente essa roupa (ch-630 nas cores
                # padrão = camisa branca + calça cinza lg-695 implícita).
                base_f_url = None
                if genero == 'F' and s.get('g') == 'F' and tipo != 'cp':
                    ch630 = wr_get_set(wardrobe, 'ch', 630)
                    base_f_fig = {'ch': {'id': 630, 'colors':
                                         wr_default_colors(wardrobe, 'ch',
                                                           ch630)}}
                    base_f_url = figure_url(base_f_fig, genero, direcao)
                jobs.append(dict(tipo=tipo, genero=genero, set=s,
                                 url=figure_url(piece_fig, genero, direcao),
                                 base_url=figure_url(base_fig, genero, direcao),
                                 base_f_url=base_f_url,
                                 direcao=direcao))
    return jobs


# ---------------------------------------------------------------- download
def cache_path(cache_dir, url):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    fig = q.get('figure', [''])[0] or 'vazia'
    genero = q.get('gender', ['?'])[0]
    direcao = q.get('direction', ['?'])[0]
    return cache_dir / f"{fig}__{genero}__d{direcao}.png"


def valid_render(data):
    try:
        img = Image.open(BytesIO(data))
        return img.format == 'PNG' and img.size == (W, H)
    except Exception:
        return False


def cache_ok(path):
    try:
        return path.exists() and valid_render(path.read_bytes())
    except Exception:
        return False


def fetch_render(url):
    """(status, bytes, headers) do imaging oficial.

    Prefere requests: neste ambiente o urllib corta a conexão sem
    resposta em renders maiores (ex.: mc-6562, 12918 bytes, falhou em
    todas as tentativas via urllib e baixou de primeira via requests/
    curl, mesma URL oficial). Sem requests instalado, usa o urllib.
    """
    if requests is not None:
        r = requests.get(url, headers=UA, timeout=30)
        return r.status_code, r.content, r.headers
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


class Downloader:
    """Concorrência moderada, retry com backoff em 429/463/5xx e rede.

    Para tudo se houver 40 falhas seguidas (bloqueio persistente do
    imaging): nesse caso não trocamos de fonte, só reportamos.
    """

    def __init__(self, cache_dir, concorrencia=10, tentativas=6):
        self.cache_dir = cache_dir
        self.concorrencia = concorrencia
        self.tentativas = tentativas
        self.lock = threading.Lock()
        self.falhas_seguidas = 0
        self.abort = threading.Event()
        self.baixados = 0
        self.do_cache = 0
        self.retries = 0
        self.status_vistos = Counter()

    def _registra(self, ok):
        with self.lock:
            if ok:
                self.falhas_seguidas = 0
                self.baixados += 1
            else:
                self.falhas_seguidas += 1
                if self.falhas_seguidas >= 40:
                    self.abort.set()

    def baixar_um(self, url):
        path = cache_path(self.cache_dir, url)
        if cache_ok(path):
            with self.lock:
                self.do_cache += 1
            return url, None
        erro = 'sem tentativa'
        for tentativa in range(self.tentativas):
            if self.abort.is_set():
                return url, 'abortado (bloqueio persistente)'
            if tentativa:
                with self.lock:
                    self.retries += 1
                espera = min(30.0, 1.0 * (2 ** (tentativa - 1)))
                espera += random.uniform(0, 0.5)
                if self.abort.wait(espera):
                    return url, 'abortado (bloqueio persistente)'
            try:
                status, data, headers = fetch_render(url)
                with self.lock:
                    self.status_vistos[status] += 1
                if status == 200 and valid_render(data):
                    tmp = path.with_suffix(f'.tmp{threading.get_ident()}')
                    tmp.write_bytes(data)
                    tmp.replace(path)
                    self._registra(True)
                    return url, None
                erro = f'HTTP {status}' + ('' if status != 200
                                           else ' (conteúdo não é PNG 128x220)')
                if status not in (429, 463) and status < 500:
                    break
                retry_after = headers.get('Retry-After') if headers else None
                if retry_after and str(retry_after).isdigit():
                    self.abort.wait(min(60.0, float(retry_after)))
            except Exception as e:  # rede, timeout, conexão cortada etc.
                erro = f'{type(e).__name__}: {e}'
        self._registra(False)
        return url, erro

    def baixar_todos(self, urls):
        urls = sorted(set(urls))
        falhas = {}
        feitos = 0
        with ThreadPoolExecutor(max_workers=self.concorrencia) as pool:
            futuros = {pool.submit(self.baixar_um, u): u for u in urls}
            for fut in as_completed(futuros):
                url, erro = fut.result()
                feitos += 1
                if erro:
                    falhas[url] = erro
                if feitos % 500 == 0 or feitos == len(urls):
                    print(f'  downloads {feitos}/{len(urls)} '
                          f'(novos={self.baixados} cache={self.do_cache} '
                          f'falhas={len(falhas)} retries={self.retries})',
                          flush=True)
        return falhas


# ------------------------------------------------------------------ imagem
def load_rgba(path):
    """Render bruto como array RGBA 128x220 (canvas: recorta/preenche)."""
    img = Image.open(path).convert('RGBA')
    if img.size != (W, H):
        canvas = Image.new('RGBA', (W, H), (0, 0, 0, 0))
        canvas.alpha_composite(img, (0, 0))
        img = canvas
    return np.asarray(img).copy()


def find_comps(mask_flat):
    """Componentes 4-conectados dos pixels da máscara (como no JS)."""
    restantes = set(np.flatnonzero(mask_flat).tolist())
    comps = []
    while restantes:
        inicio = restantes.pop()
        comp = [inicio]
        pilha = [inicio]
        while pilha:
            p = pilha.pop()
            x, y = p % W, p // W
            for q in (p - 1 if x > 0 else -1, p + 1 if x < W - 1 else -1,
                      p - W if y > 0 else -1, p + W if y < H - 1 else -1):
                if q in restantes:
                    restantes.discard(q)
                    comp.append(q)
                    pilha.append(q)
        comps.append(comp)
    return comps


def piece_only(a, b, tipo=None, base_f=None):
    """wrPieceOnlyDataUrl: diferença vs base + remoção de pele.

    Com base_f (roupa padrão feminina, peças g='F'), a máscara é a
    interseção das duas diferenças — o que só difere da base vazia por
    ser a roupa padrão sai — exceto na região anatômica de ch/cc/lg,
    onde a peça pode coincidir com a roupa padrão. Em lg, calça quase
    igual à da base ganha o preenchimento da região das pernas.
    """
    # Cores de pele da base (cor exata).
    br, bg, bb, ba = (b[:, :, i].astype(np.int32) for i in range(4))
    pele_base = (ba > 0) & (br > 170) & (br > bg) & (bg > bb) & (br - bb > 40)
    skin_colors = np.unique(
        (br[pele_base] << 16) | (bg[pele_base] << 8) | bb[pele_base])

    dist = np.abs(a.astype(np.int32) - b.astype(np.int32)).sum(axis=2)
    mask = (dist > 12) & (a[:, :, 3] >= 24)
    if base_f is not None:
        dist_f = np.abs(a.astype(np.int32)
                        - base_f.astype(np.int32)).sum(axis=2)
        region = np.zeros((H, W), dtype=bool)
        if tipo in ('ch', 'cc'):
            region[112:162, :] = True
        elif tipo == 'lg':
            region[162:, :] = True
        mask &= ((dist_f > 12) & (a[:, :, 3] >= 24)) | region
    if tipo == 'lg':
        packed = ((a[:, :, 0].astype(np.int32) << 16)
                  | (a[:, :, 1].astype(np.int32) << 8)
                  | a[:, :, 2].astype(np.int32))
        sem_pele = (a[:, :, 3] >= 24) & ~np.isin(packed, skin_colors)
        pernas = np.zeros((H, W), dtype=bool)
        pernas[162:197, :] = True
        preenchimento = pernas & sem_pele
        if preenchimento.sum() > 600 and \
                mask[162:, :].sum() < 0.35 * preenchimento.sum():
            mask |= preenchimento
    out = np.zeros_like(a)
    out[mask] = a[mask]
    packed_a = ((a[:, :, 0].astype(np.int32) << 16)
                | (a[:, :, 1].astype(np.int32) << 8)
                | a[:, :, 2].astype(np.int32))
    skin_mask = mask & np.isin(packed_a, skin_colors)

    mask_flat = mask.ravel().copy()
    skin_flat = skin_mask.ravel()
    out_flat = out.reshape(-1, 4)
    removed_skin = set()

    def erase(p):
        mask_flat[p] = False
        out_flat[p] = (0, 0, 0, 0)  # canvas pré-multiplicado ignora o RGB

    comps = find_comps(mask_flat)
    largest = max((len(c) for c in comps), default=0)
    for comp in comps:
        skin = sum(1 for p in comp if skin_flat[p])
        if not skin:
            continue
        frac = skin / len(comp)
        if frac >= 0.85 or (frac >= 0.45 and len(comp) * 5 < largest):
            for p in comp:
                if skin_flat[p]:
                    removed_skin.add(p)
                erase(p)
        elif frac < 0.6:
            for p in comp:
                if skin_flat[p]:
                    removed_skin.add(p)
                    erase(p)

    rest = find_comps(mask_flat)
    largest_rest = max((len(c) for c in rest), default=0)
    for comp in rest:
        if len(comp) < 4:
            for p in comp:
                erase(p)
            continue
        if len(comp) > 56 or len(comp) >= largest_rest * 0.05:
            continue
        touches = False
        for p in comp:
            x, y = p % W, p // W
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    nx, ny = x + dx, y + dy
                    if 0 <= nx < W and 0 <= ny < H \
                            and (ny * W + nx) in removed_skin:
                        touches = True
                        break
                if touches:
                    break
            if touches:
                break
        if touches:
            for p in comp:
                erase(p)
    return out


def face_only(a):
    """wrFaceOnlyDataUrl: máscara de maxilar, alpha binarizado em 255."""
    out = a.copy()
    keep = np.zeros((H, W), dtype=bool)
    for y in range(40, 114):
        lim = (32, 98) if y <= 96 else JAW.get(y)
        if lim:
            keep[y, lim[0]:lim[1] + 1] = True
    keep &= a[:, :, 3] >= 160
    out[~keep] = (0, 0, 0, 0)
    out[keep, 3] = 255
    return out


def make_tile(out, caixa, teto, suavizar_reducao):
    """Recorta na caixa da peça e centraliza no tile 64x64 (como o JS)."""
    alpha = out[:, :, 3]
    ys, xs = np.nonzero(alpha > 0)
    tile = Image.new('RGBA', (64, 64), (0, 0, 0, 0))
    if len(xs) == 0:
        return tile
    min_x, max_x = int(xs.min()), int(xs.max())
    min_y, max_y = int(ys.min()), int(ys.max())
    bw, bh = max_x - min_x + 1, max_y - min_y + 1
    crop = Image.fromarray(out[min_y:max_y + 1, min_x:max_x + 1], 'RGBA')
    scale = min(caixa / bw, caixa / bh, teto)
    dw = max(1, js_round(bw * scale))
    dh = max(1, js_round(bh * scale))
    dx, dy = js_round((64 - dw) / 2), js_round((64 - dh) / 2)
    if scale < 1 and suavizar_reducao:
        # Canvas reduz pré-multiplicado; sem isso o RGB do transparente
        # sangra na borda. BOX = média de área.
        arr = np.asarray(crop).astype(np.float32)
        arr[:, :, :3] *= (arr[:, :, 3:4] / 255.0)
        premul = Image.fromarray(
            np.clip(np.rint(arr), 0, 255).astype(np.uint8), 'RGBA')
        resized = premul.resize((dw, dh), Image.BOX)
        r = np.asarray(resized).astype(np.float32)
        alfa = r[:, :, 3:4]
        rgb = np.where(alfa > 0, r[:, :, :3] * 255.0 / np.maximum(alfa, 1), 0)
        r[:, :, :3] = np.clip(np.rint(rgb), 0, 255)
        crop = Image.fromarray(r.astype(np.uint8), 'RGBA')
    else:
        crop = crop.resize((dw, dh), Image.NEAREST)
    tile.alpha_composite(crop, (dx, dy))
    return tile


def tile_stats(tile):
    alpha = np.asarray(tile)[:, :, 3]
    ys, xs = np.nonzero(alpha > 0)
    if len(xs) == 0:
        return dict(pixels_opacos=0, pixels_nao_transparentes=0,
                    bbox=None, toca_borda=False, vazio=True)
    bbox = [int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())]
    return dict(
        pixels_opacos=int((alpha == 255).sum()),
        pixels_nao_transparentes=int((alpha > 0).sum()),
        bbox=bbox,
        toca_borda=bool(bbox[0] == 0 or bbox[1] == 0
                        or bbox[2] == 63 or bbox[3] == 63),
        vazio=False,
    )


# -------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--concorrencia', type=int, default=10)
    ap.add_argument('--tipos', help='lista separada por vírgula (padrão: todos)')
    ap.add_argument('--generos', default='M,F')
    ap.add_argument('--limite', type=int, help='só os N primeiros tiles (teste)')
    ap.add_argument('--sem-download', action='store_true',
                    help='usa só o cache de renders')
    ap.add_argument('--cache', type=Path, default=CATALOGO / 'render-cache')
    ap.add_argument('--saida', type=Path, default=CATALOGO / 'tiles-raw')
    args = ap.parse_args()

    inicio = time.time()
    wardrobe = json.loads((REPO / 'wardrobe.json').read_text(encoding='utf-8'))
    tipos = (args.tipos.split(',') if args.tipos
             else list(wardrobe['settypes'].keys()))
    generos = args.generos.split(',')
    jobs = tile_jobs(wardrobe, tipos, generos)
    if args.limite:
        jobs = jobs[:args.limite]
    print(f'tiles visíveis: {len(jobs)} '
          f'({dict(Counter((j["tipo"], j["genero"]) for j in jobs))})')

    args.cache.mkdir(parents=True, exist_ok=True)
    urls = []
    for j in jobs:
        urls.append(j['url'])
        if j['base_url']:
            urls.append(j['base_url'])
        if j.get('base_f_url'):
            urls.append(j['base_f_url'])

    falhas = {}
    downloader = None
    if args.sem_download:
        for u in sorted(set(urls)):
            if not cache_ok(cache_path(args.cache, u)):
                falhas[u] = 'fora do cache (--sem-download)'
    else:
        downloader = Downloader(args.cache, concorrencia=args.concorrencia)
        falhas = downloader.baixar_todos(urls)
        print(f'downloads: novos={downloader.baixados} '
              f'cache={downloader.do_cache} retries={downloader.retries} '
              f'status={dict(downloader.status_vistos)} '
              f'falhas={len(falhas)}')
        if downloader.abort.is_set():
            print('BLOQUEIO PERSISTENTE do imaging oficial: parando sem '
                  'gerar tiles. Rode de novo depois (o cache é reaproveitado) '
                  'ou decida a fonte fallback.', file=sys.stderr)
            return 2

    bases = {}
    manifest_tiles = []
    falhas_tiles = []
    contagens = Counter()
    vazios = []
    for j in jobs:
        faltando = [u for u in (j['url'], j['base_url'],
                                j.get('base_f_url'))
                    if u and u in falhas]
        if faltando:
            falhas_tiles.append(dict(
                tipo=j['tipo'], genero=j['genero'], id=j['set']['id'],
                nome=j['set'].get('n'),
                erro='; '.join(f'{u} -> {falhas[u]}' for u in faltando)))
            continue
        a = load_rgba(cache_path(args.cache, j['url']))
        if j['tipo'] == 'hd':
            out = face_only(a)
            tile = make_tile(out, caixa=64, teto=8, suavizar_reducao=False)
        else:
            if j['base_url'] not in bases:
                bases[j['base_url']] = load_rgba(
                    cache_path(args.cache, j['base_url']))
            base_f = None
            if j.get('base_f_url'):
                if j['base_f_url'] not in bases:
                    bases[j['base_f_url']] = load_rgba(
                        cache_path(args.cache, j['base_f_url']))
                base_f = bases[j['base_f_url']]
            out = piece_only(a, bases[j['base_url']], tipo=j['tipo'],
                             base_f=base_f)
            tile = make_tile(out, caixa=60, teto=3.5, suavizar_reducao=True)
        destino = args.saida / f"{j['tipo']}-{j['genero']}" / f"{j['set']['id']}.png"
        destino.parent.mkdir(parents=True, exist_ok=True)
        tmp = destino.with_suffix('.tmp.png')
        tile.save(tmp, 'PNG')
        tmp.replace(destino)
        stats = tile_stats(tile)
        contagens[(j['tipo'], j['genero'])] += 1
        if stats['vazio']:
            vazios.append(f"{j['tipo']}-{j['genero']}/{j['set']['id']}")
        manifest_tiles.append(dict(
            tipo=j['tipo'], genero=j['genero'], id=j['set']['id'],
            nome=j['set'].get('n'),
            arquivo=f"{j['tipo']}-{j['genero']}/{j['set']['id']}.png",
            **stats))

    args.saida.mkdir(parents=True, exist_ok=True)
    manifest = dict(
        gerado_em=datetime.now(timezone.utc).isoformat(),
        fonte=HABBO_IMAGING,
        tile='64x64',
        total_esperado=len(jobs),
        total_gerado=len(manifest_tiles),
        contagens={f'{t}-{g}': contagens.get((t, g), 0)
                   for t in tipos for g in generos},
        vazios=vazios,
        falhas_download=falhas_tiles,
        tiles=manifest_tiles,
    )
    (args.saida / 'manifest.json').write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding='utf-8')

    print(f'tiles gerados: {len(manifest_tiles)}/{len(jobs)} '
          f'vazios={len(vazios)} falhas={len(falhas_tiles)} '
          f'tempo={time.time() - inicio:.1f}s')
    if vazios:
        print('vazios:', ', '.join(vazios))
    for f in falhas_tiles:
        print(f"falha {f['tipo']}-{f['genero']}/{f['id']}: {f['erro']}",
              file=sys.stderr)
    return 1 if falhas_tiles else 0


if __name__ == '__main__':
    raise SystemExit(main())
