#!/usr/bin/env python3
"""Genera un Reel vertical (1080x1920, mp4) de Viajar por Viajar a partir de un JSON de guia de viaje.

Uso: python generate.py guia.json salida.mp4

Filosofia v3: el reel es para SOÑAR con el sitio, no para leer una ficha. Fotos a pantalla completa (con zoom/paneo
suave y fundidos), un plano nuevo cada ~2,4 s, una sola frase corta encima. Las fotos de cada lugar se buscan en
Wikimedia Commons (reales, grandes, licencias que permiten uso comercial; el credito va en el propio video) y, si no
hay, se usan las del articulo.

Formato del JSON (mismos campos que antes, ver examples/granada.json):
{
  "name": "granada-en-diciembre",
  "photo_url": "https://.../foto.jpg",       (portada de reserva)
  "titulo": ["Ruta por", "Granada"],          (el destino; se limpia "Ruta por", "Que ver en"...)
  "gancho": [...],                            (opcional: si trae "sueno" se usa como frase de portada)
  "lugares": ["La Alhambra", "Albaicin", ...],(cada lugar = un plano con su foto)
  "post_id": 89786,
  "pasos": [{"titulo": [...], "texto": ["..."]}, ...],  (si una frase menciona un lugar, sale como dato bajo su foto)
  "cta": "viajarporviajar.com"
}
"""
import glob
import html
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import wave

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H = 1080, 1920
FPS = 30
OV = 0.30            # fundido encadenado entre planos (s)
HERE = os.path.dirname(os.path.abspath(__file__))
FONT_TITLE = os.path.join(HERE, "fonts", "CormorantGaramond.ttf")
FONT_BODY = os.path.join(HERE, "fonts", "Lora.ttf")

ORANGE = (190, 112, 62, 255)
TEAL = (238, 172, 120, 255)
CREAM = (255, 250, 244, 255)
BRAND = "VIAJAR POR VIAJAR"
SAFE_BOTTOM = 1640   # la interfaz de Facebook tapa el borde inferior
SS = 2
UA = "ViajarReelsBot/1.0 (https://github.com/franmrr7-ctrl/reels-viajar; reel generator for viajarporviajar.com) python-urllib"

HOOK_LINES = [
    "Un lugar para quedarte sin palabras",
    "El viaje que vas a querer hacer",
    "Prepárate para enamorarte",
    "Así de espectacular es",
    "Apunta este destino ya",
    "Cierra los ojos y piensa: aquí",
]

STOP = {"de", "del", "la", "las", "el", "los", "y", "e", "en", "un", "una", "su", "sus", "al", "por", "para", "con",
        "the", "of", "and", "a", "o", "ruta", "parque", "nacional"}


def font(size, weight="Bold", kind="title"):
    if kind == "title":
        f = ImageFont.truetype(FONT_TITLE, int(size * 1.2 * SS))  # Cormorant tiene poca altura de x: se amplia
        try:
            f.set_variation_by_name(weight)
        except Exception:
            pass
    else:
        f = ImageFont.truetype(FONT_BODY, int(size * SS))
        try:  # Lora variable: peso 560
            f.set_variation_by_axes([560])
        except Exception:
            pass
    return f


def wrap(draw, text, fnt, maxw):
    """Ajusta el texto al ancho; evita lineas finales de una sola palabra corta (viudas como 'vel / 3')."""
    best = _wrap(draw, text, fnt, maxw)
    for k in (0.9, 0.82, 0.74, 0.66):
        if len(best) < 2 or len(best[-1]) >= 9:
            break
        best = _wrap(draw, text, fnt, maxw * k)
    return best


def _wrap(draw, text, fnt, maxw):
    lines, cur = [], ""
    # une la cifra con su unidad (20 €, 3 km...) para que no se separen al saltar de linea
    text = re.sub(r"(\d) (?=(?:€|°|º|min\b|h\b|km\b|días\b|dias\b|euros\b))", lambda m: m.group(1) + "\u00a0", text)
    for word in text.split(" "):
        t = (cur + " " + word).strip()
        if draw.textlength(t, font=fnt) <= maxw:
            cur = t
        else:
            if cur:
                lines.append(cur)
            cur = word
    lines.append(cur)
    return lines



import unicodedata


def norm(s):
    return "".join(c for c in unicodedata.normalize("NFD", str(s).lower()) if unicodedata.category(c) != "Mn")


def as_lines(v):
    if isinstance(v, str):
        return [s for s in v.replace("\\n", "\n").split("\n") if s.strip()]
    return list(v)


def tokens_of(text):
    return [t for t in re.findall(r"[a-z0-9]{4,}", norm(text)) if t not in STOP]


def clean_destino(lines):
    t = " ".join(lines).strip()
    for _ in range(3):
        t2 = re.sub(r"(?i)^(ruta|gu[ií]a|viaje|escapada|itinerario|qu[eé] ver|descubre|visitar|visita|los mejores lugares)"
                    r"(\s+(por|en|a|de|el|la|los|las))*\s+", "", t).strip()
        if t2 == t:
            break
        t = t2
    t = re.sub(r"(?i)\s+(en|durante)\s+(enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|octubre|noviembre|"
               r"diciembre|invierno|verano|oto[ñn]o|primavera|semana santa|navidad)\b.*", "", t).strip()
    return t or " ".join(lines).strip()


def clean_place(p):
    p = re.sub(r"\(.*?\)", "", p)
    p = re.sub(r"(?i)^(el|la|los|las|un|una)\s+", "", p.strip())
    p = re.sub(r"(?i)\s+(y|e)\s+(su|sus|el|la|los|las)\b.*", "", p)
    p = re.sub(r"(?i)\s+en\s+(canoa|barco|bici|bicicleta|coche|tren|globo|kayak)\b.*", "", p)
    p = re.sub(r"(?i)^(la\s+)?(aguja|ruta|visita|paseo)\s+(de|por)\s+", "", p.strip())
    return p.strip()


# ---------------------------------------------------------------- fotos: Wikimedia Commons y articulo
def http_get(url, tries=3, timeout=60):
    cdir = os.environ.get("REEL_CACHE")  # solo para pruebas locales: evita repetir descargas
    cf = os.path.join(cdir, re.sub(r"\W", "_", url)[-180:]) if cdir else None
    if cf and os.path.exists(cf):
        return open(cf, "rb").read()
    blob = _http_get(url, tries, timeout)
    if cf:
        os.makedirs(cdir, exist_ok=True)
        open(cf, "wb").write(blob)
    return blob


def _http_get(url, tries, timeout):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as ex:
            if i == tries - 1:
                raise
            time.sleep(5 * (i + 1) if "429" in str(ex) else 1.5 * (i + 1))


BAD_TITLE = re.compile(r"\b(map|mapa|flag|bandera|logo|coat of arms|escudo|locator|diagram|chart|poster|stamp|graph|"
                       r"banknote|painting|print|engraving|postcard|illustration|drawing|satellite|landsat|"
                       r"portrait|interior|statue|plaque|sign|signs|menu|ticket|screenshot|rendering)\b", re.I)
SCENIC = re.compile(r"\b(landscape|sunset|sunrise|view|views|panorama|panoramic|mountain|mountains|lake|beach|coast|"
                    r"skyline|valley|canyon|rock|falls|waterfall|aerial|bay|river|cliff|island|temple|castle|bridge|"
                    r"old town|square|plaza|harbor|harbour|hills|sea|ocean|desert|glacier|forest)\b", re.I)


def strip_html(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def commons_search(query, limit=14):
    params = {"action": "query", "generator": "search", "gsrsearch": query + " filetype:bitmap", "gsrnamespace": 6,
              "gsrlimit": limit, "prop": "imageinfo", "iiprop": "url|size|mime|extmetadata", "iiurlwidth": 1920,
              "format": "json"}
    url = "https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(params)
    try:
        d = json.loads(http_get(url, timeout=40).decode("utf-8", "ignore"))
    except Exception as ex:
        print("commons no disponible:", ex)
        return []
    pages = list((d.get("query") or {}).get("pages", {}).values())
    pages.sort(key=lambda p: p.get("index", 99))
    return pages


def aesthetics(im):
    """Puntuacion barata de 'foto bonita': contraste y color (las fotos veladas o grises puntuan poco)."""
    sm = im.copy()
    sm.thumbnail((240, 240))
    g = np.asarray(sm.convert("L"), dtype=np.float32)
    hsv = np.asarray(sm.convert("HSV"), dtype=np.float32)
    return float(g.std()) / 50.0 + 2.0 * float(hsv[..., 1].mean()) / 255.0, float(g.std())


def commons_pick(queries, toks, used, want_scenic=False, must=None, top_k=4):
    """Mejor foto grande y bonita, sin duplicar y que de verdad mencione el lugar.
    Devuelve (PIL.Image, credito, titulo, puntos) o None."""
    cands = []
    for q in queries:
        for p in commons_search(q):
            ii = (p.get("imageinfo") or [{}])[0]
            w, h = ii.get("width", 0), ii.get("height", 0)
            title = p.get("title", "")
            if ii.get("mime") not in ("image/jpeg", "image/webp") or w < 1600 or h < 1000:
                continue
            if not (0.45 <= w / h <= 3.0) or BAD_TITLE.search(title) or title in used:
                continue
            if re.search(r"\b1\d{3}\b", title):  # escaneos antiguos
                continue
            meta = ii.get("extmetadata") or {}
            lic = (meta.get("LicenseShortName") or {}).get("value", "")
            if not re.search(r"cc|public domain|pd", lic, re.I) or re.search(r"\b(nc|nd)\b|-n[cd]|fair|gfdl$", lic, re.I):
                continue
            text = norm(title + " " + strip_html((meta.get("ImageDescription") or {}).get("value", "")) + " " +
                        (meta.get("Categories") or {}).get("value", ""))
            if re.search(r"satellite|landsat|remote sensing|\bnasa\b|orthophoto|\bmap\b|diagram|infographic|collage", text):
                continue
            if toks and not any(t in text for t in toks):
                continue
            if must and not any(t in text for t in must):
                continue
            rel = (-0.4 * p.get("index", 99) + (3 if (want_scenic and SCENIC.search(title)) else 0) +
                   (1 if w >= 2400 else 0) + (2 if h >= 1900 or w >= 2800 else 0) -
                   (4 if re.search(r"aerial|airplane|window|from the air", text) else 0))
            artist = strip_html((meta.get("Artist") or {}).get("value", "")) or "Wikimedia Commons"
            cands.append((rel, title, ii.get("thumburl") or ii.get("url"), artist[:40], lic))
        if cands:
            break
        time.sleep(0.4)
    cands.sort(key=lambda c: -c[0])
    best = None
    for rel, title, url, artist, lic in cands[:top_k]:
        try:
            im = Image.open(io.BytesIO(http_get(url))).convert("RGB")
        except Exception as ex:
            print("no se pudo bajar", title, ex)
            continue
        aes, sd = aesthetics(im)
        print(f"   candidata {title[:48]!r} rel={rel:.1f} aes={aes:.2f} contraste={sd:.0f}")
        if sd < 30:  # velada / gris
            continue
        total = rel + 4 * aes
        if best is None or total > best[0]:
            best = (total, im, f"Foto: {artist} · {lic}", title)
        time.sleep(0.8)
    if not best:
        return None
    used.add(best[3])
    return best[1], best[2], best[3], best[0]


def article_images(post_id):
    """Fotos del propio articulo (reserva): lista de (url, texto alternativo)."""
    if not post_id:
        return []
    try:
        d = json.loads(http_get(f"https://viajarporviajar.com/wp-json/wp/v2/posts/{post_id}?_fields=content").decode())
    except Exception as ex:
        print("no se pudo leer el articulo:", ex)
        return []
    out, seen = [], set()
    for m in re.finditer(r"<img[^>]*>", d["content"]["rendered"]):
        tag = m.group(0)
        src = re.search(r'\ssrc="([^"]+)"', tag)
        if not src:
            continue
        u = html.unescape(src.group(1))
        k = re.sub(r"-\d{2,4}x\d{2,4}(?=\.)", "", u).rsplit("/", 1)[-1].lower()
        if k in seen or "logo" in u.lower() or "avatar" in u.lower():
            continue
        seen.add(k)
        alt = re.search(r'\salt="([^"]*)"', tag)
        out.append((u, html.unescape(alt.group(1)) if alt else ""))
    return out


def load_url(url):
    cands = [re.sub(r"-\d{2,4}x\d{2,4}(\.[A-Za-z]+)$", r"\1", url), url]
    for u in dict.fromkeys(cands):
        try:
            return Image.open(io.BytesIO(http_get(u))).convert("RGB")
        except Exception as ex:
            print("foto no disponible:", u, ex)
    return None


# ---------------------------------------------------------------- texto
class TL:
    """Medidor que devuelve anchos en px del video aunque se dibuje al doble (SS)."""
    def __init__(self, d):
        self.d = d

    def textlength(self, t, font=None):
        return self.d.textlength(t, font=font) / SS


def title_font(size):
    f = ImageFont.truetype(FONT_TITLE, int(size * 1.2 * SS))
    try:
        f.set_variation_by_name("Bold")
    except Exception:
        pass
    return f


def body_font(size):
    f = ImageFont.truetype(FONT_BODY, int(size * SS))
    try:
        f.set_variation_by_axes([560])
    except Exception:
        pass
    return f


def draw_txt(d, xy, t, fnt, fill, anchor=None):
    try:
        d.text((xy[0] * SS, xy[1] * SS), t, font=fnt, fill=fill, anchor=anchor, features=["lnum"])
    except Exception:
        d.text((xy[0] * SS, xy[1] * SS), t, font=fnt, fill=fill, anchor=anchor)


def build_text(kicker, title, subs, credit, tsize, bottom, ssize=52, brand=True):
    """Capa de texto (RGBA a tamano de video) anclada abajo: kicker cobre, titulo grande, frases cortas, credito."""
    mk = lambda: Image.new("RGBA", (W * SS, H * SS), (0, 0, 0, 0))
    layer, shadow = mk(), mk()
    dl, ds = ImageDraw.Draw(layer), ImageDraw.Draw(shadow)
    tl = TL(dl)
    # el titulo se ajusta a 2 lineas como maximo y a 960 px de ancho
    size = tsize
    while True:
        f = title_font(size)
        lines = []
        for part in title:
            lines += wrap(tl, part, f, 940)
        if (len(lines) <= 2 and all(tl.textlength(l, font=f) <= 940 for l in lines)) or size <= 70:
            break
        size -= 6
    bf = body_font(ssize)
    sub_lines = []
    for s in subs:
        sub_lines += wrap(tl, s, bf, 900)[:2]
    h_title = int(size * 1.15) * len(lines)
    h_subs = int(ssize * 1.38) * len(sub_lines)
    total_h = (84 if kicker else 0) + h_title + (28 + h_subs if sub_lines else 0)
    y = bottom - total_h
    if kicker:
        for dd, col in ((ds, (0, 0, 0, 255)), (dl, TEAL)):
            draw_txt(dd, (60, y), kicker, title_font(46), col)
        y += 84
    for ln in lines:
        for dd, col in ((ds, (0, 0, 0, 255)), (dl, CREAM)):
            draw_txt(dd, (60, y), ln, title_font(size), col)
        y += int(size * 1.15)
    if sub_lines:
        y += 28
        for ln in sub_lines:
            for dd, col in ((ds, (0, 0, 0, 255)), (dl, CREAM)):
                draw_txt(dd, (60, y), ln, bf, col)
            y += int(ssize * 1.38)
    if credit:
        cf = body_font(27)
        for dd, col in ((ds, (0, 0, 0, 255)), (dl, (255, 250, 244, 200))):
            draw_txt(dd, (60, SAFE_BOTTOM - 14), credit, cf, col)
    if brand:
        bff = title_font(40)
        tw = tl.textlength(BRAND, font=bff)
        dl.rounded_rectangle((60 * SS, 56 * SS, (60 + tw + 44) * SS, 124 * SS), radius=14 * SS, fill=ORANGE)
        draw_txt(dl, (82, 90), BRAND, bff, CREAM, anchor="lm")
    shadow = shadow.filter(ImageFilter.GaussianBlur(7 * SS))
    sh_a = shadow.getchannel("A").point(lambda v: int(v * 0.75))
    shadow = Image.merge("RGBA", (*shadow.split()[:3], sh_a))
    out = Image.alpha_composite(shadow, layer).resize((W, H), Image.LANCZOS)
    return out


def gradient_masks():
    """Mascaras L (H,W): oscurecen abajo (texto legible) y un poco arriba (marca), sin tocar el centro."""
    ys = np.arange(H, dtype=np.float32)
    a = np.zeros(H, dtype=np.float32)
    b0 = 660.0
    m = ys > b0
    a[m] = 0.86 * (((ys[m] - b0) / (H - b0)) ** 1.2)
    m2 = ys < 330
    a[m2] = np.maximum(a[m2], 0.38 * (1 - ys[m2] / 330.0) ** 1.5)
    col = Image.fromarray((a * 255).astype(np.uint8)[:, None].repeat(W, axis=1), "L")
    return col, col.point(lambda v: int(v * 0.6))


GRAD_FULL = GRAD_SQ = None


# ---------------------------------------------------------------- planos
def ease(u):
    u = min(max(u, 0.0), 1.0)
    return u * u * (3 - 2 * u)


class Scene:
    def __init__(self, img, dur, idx, text_img, first=False):
        self.dur, self.first = dur, first
        w, h = img.size
        s0 = max(W / w, H / h)
        self.full = s0 <= 1.85         # foto suficientemente grande para ir a pantalla completa
        if self.full and s0 < 0.9:     # fotos enormes: se reducen una vez para que cada fotograma sea barato
            k = 0.9 / s0
            img = img.resize((int(w * k), int(h * k)), Image.LANCZOS)
            w, h = img.size
            s0 = max(W / w, H / h)
        self.img, self.w, self.h, self.s0 = img, w, h, s0
        z0, z1 = (1.0, 1.12) if idx % 3 == 0 else (1.04, 1.13) if idx % 3 == 1 else (1.12, 1.02)
        a, b = (0.2, 0.8) if idx % 2 else (0.8, 0.2)
        self.z0, self.z1, self.p0, self.p1 = z0, z1, a, b
        if not self.full:
            # foto pequena: cuadrado de 1080 x 1080 (recorte con paneo) sobre un fondo desenfocado de la propia foto
            sc = max(W / w, H / h)
            bg = img.resize((int(w * sc) + 2, int(h * sc) + 2), Image.BILINEAR)
            bg = bg.crop(((bg.width - W) // 2, (bg.height - H) // 2, (bg.width - W) // 2 + W, (bg.height - H) // 2 + H))
            bg = bg.filter(ImageFilter.GaussianBlur(38))
            self.bg = Image.blend(bg, Image.new("RGB", (W, H), (20, 14, 12)), 0.55)
            self.sq, self.top = 1080, 300
        bb = text_img.getchannel("A").getbbox() or (0, 0, 8, 8)
        self.tb = bb
        crop = text_img.crop(bb)
        self.t_rgb, self.t_a = crop.convert("RGB"), crop.getchannel("A")

    def photo(self, u):
        e = ease(u)
        z = self.z0 + (self.z1 - self.z0) * e
        p = self.p0 + (self.p1 - self.p0) * e
        if self.full:
            cw, ch = W / (self.s0 * z), H / (self.s0 * z)
            wide = self.w * H > self.h * W
            x0 = (self.w - cw) * (p if wide else 0.5)
            y0 = (self.h - ch) * (0.5 if wide else p)
            return self.img.resize((W, H), Image.BICUBIC, box=(x0, y0, x0 + cw, y0 + ch))
        side = min(self.w, self.h) / z
        x0 = (self.w - side) * (p if self.w > self.h else 0.5)
        y0 = (self.h - side) * (0.5 if self.w >= self.h else p)
        out = self.bg.copy()
        out.paste(self.img.resize((self.sq, self.sq), Image.BICUBIC, box=(x0, y0, x0 + side, y0 + side)), (0, self.top))
        return out

    def frame(self, t):
        im = self.photo(t / self.dur)
        im.paste((0, 0, 0), (0, 0), GRAD_FULL if self.full else GRAD_SQ)
        fa = 1.0 if self.first else ease((t - 0.25) / 0.35)
        if fa > 0:
            mask = self.t_a if fa >= 1 else self.t_a.point(lambda v: int(v * fa))
            im.paste(self.t_rgb, (self.tb[0], self.tb[1]), mask)
        return im


def main(src, dst):
    data = json.load(open(src, encoding="utf-8"))
    tmp = tempfile.mkdtemp(prefix="reel_")
    titulo = as_lines(data["titulo"])
    destino = clean_destino(titulo)
    d_up = destino.upper()
    places = [p for p in as_lines(data["lugares"]) if p.strip()][:5]
    key = sum(ord(c) for c in str(data.get("name", data["titulo"])))
    print("destino:", destino, "| lugares:", places)

    # datos: frase de los apartados que menciona el lugar
    sents = []
    for p in data.get("pasos", []):
        for ln in as_lines(p.get("texto", [])):
            sents += [s.strip() for s in re.split(r"(?<=[.!?])\s+", ln) if 14 <= len(s.strip()) <= 78]

    def fact_for(place):
        toks = tokens_of(clean_place(place))
        for s in sents:
            if toks and any(t in norm(s) for t in toks):
                return s
        return None

    used = set()
    dest_toks = tokens_of(destino)
    arts = article_images(data.get("post_id"))
    art_used = set()

    def article_for(place):
        toks = tokens_of(place)
        best = None
        for i, (u, alt) in enumerate(arts):
            if i in art_used:
                continue
            sc = sum(t in norm(alt) for t in toks)
            if best is None or sc > best[0]:
                best = (sc, i, u)
        if best:
            art_used.add(best[1])
            return load_url(best[2])
        return None

    # --- 1) foto de cada lugar (Commons, con el destino como contexto); 2) la mas espectacular abre el reel
    found = []
    for i, pl in enumerate(places, 1):
        q = clean_place(pl)
        toks = tokens_of(q) or dest_toks
        got = commons_pick([f"{q} {destino}", q], toks, used, want_scenic=True, must=dest_toks)
        if got:
            found.append(dict(place=pl, img=got[0], cr=got[1], score=got[3], fact=fact_for(pl)))
        else:
            im = article_for(pl)
            found.append(dict(place=pl, img=im, cr=None, score=-99, fact=fact_for(pl)))
        time.sleep(1.0)
    cands = [f for f in found if f["cr"]]
    if cands:
        top = max(cands, key=lambda f: f["score"])
        found.remove(top)               # su plano es la portada: no se repite luego
        hero_img, hero_credit, hero_kicker = top["img"], top["cr"], top["place"].upper()
    else:
        hero = commons_pick([f"{destino} landscape", destino], dest_toks, used, want_scenic=True)
        hero_img = hero[0] if hero else (load_url(data["photo_url"]) or next((f["img"] for f in found if f["img"]), None))
        if hero_img is None:
            raise RuntimeError("sin foto de portada")
        hero_credit, hero_kicker = (hero[1] if hero else None), "DESCUBRE"
    plan = [dict(img=hero_img, kicker=hero_kicker, title=[d_up.title() if len(d_up) > 14 else d_up],
                 subs=[data.get("sueno") or HOOK_LINES[key % len(HOOK_LINES)]], credit=hero_credit, dur=2.8, hook=True)]
    credits = [hero_credit] if hero_credit else []
    for i, f in enumerate(found, 1):
        plan.append(dict(img=f["img"] or hero_img, kicker=f"{i:02d}  ·  {d_up}", title=[f["place"]],
                         subs=[f["fact"]] if f["fact"] else [], credit=f["cr"], dur=2.4 + (0.8 if f["fact"] else 0.0)))
        if f["cr"]:
            credits.append(f["cr"])
    cta = data.get("cta", "viajarporviajar.com")
    plan.append(dict(img=hero_img, kicker=cta.upper(), title=["Guía completa"],
                     subs=["Todos los datos, precios y mapa. Enlace en el primer comentario."], credit=hero_credit, dur=2.8,
                     hook=True))

    scenes = []
    for i, pl in enumerate(plan):
        hook = pl.get("hook")
        txt = build_text(pl["kicker"], pl["title"], pl["subs"], pl["credit"], tsize=215 if (hook and i == 0) else 150 if hook else 128,
                         bottom=1480 if hook else 1500, ssize=56 if hook else 50)
        scenes.append(Scene(pl["img"], pl["dur"], i, txt, first=(i == 0)))
    starts, t = [], 0.0
    for sc in scenes:
        starts.append(t)
        t += sc.dur - OV
    total = t + OV
    n = int(round(total * FPS))
    print(f"{len(scenes)} planos, {total:.1f} s, {n} fotogramas")

    global GRAD_FULL, GRAD_SQ
    GRAD_FULL, GRAD_SQ = gradient_masks()
    silent = os.path.join(tmp, "silent.mp4")
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS),
           "-i", "-", "-vf", "scale=1080:1920:flags=lanczos+accurate_rnd+full_chroma_int:out_color_matrix=bt709,format=yuv420p",
           "-c:v", "libx264", "-crf", "17", "-preset", "medium", "-tune", "film", "-g", "60", "-pix_fmt", "yuv420p",
           "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", silent]
    pr = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    for f in range(n):
        T = f / FPS
        act = [i for i, sc in enumerate(scenes) if starts[i] <= T < starts[i] + sc.dur] or [len(scenes) - 1]
        cur = act[-1]
        img = scenes[cur].frame(min(T - starts[cur], scenes[cur].dur - 1e-3))
        if len(act) > 1:
            prev = act[0]
            img = Image.blend(scenes[prev].frame(min(T - starts[prev], scenes[prev].dur - 1e-3)), img,
                              ease((T - starts[cur]) / OV))
        bw = int(W * (T / total))
        if bw > 0:
            ImageDraw.Draw(img).rectangle((0, 0, bw, 9), fill=ORANGE[:3])
        pr.stdin.write(img.tobytes())
    pr.stdin.close()
    if pr.wait() != 0:
        raise RuntimeError("ffmpeg fallo")

    # musica: pista CC0 real (carpeta music/) rotando por guia; si falla, musica sintetica
    tracks = sorted(glob.glob(os.path.join(HERE, "music", "*.m4a")))
    wav = os.path.join(tmp, "musica.wav")
    done = False
    if tracks:
        tr = tracks[key % len(tracks)]
        off = 4 + (key * 7) % 50
        r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", str(off), "-i", tr,
                            "-t", str(total + 0.5), "-ac", "2", "-ar", "44100", wav])
        done = r.returncode == 0 and os.path.exists(wav)
    if not done:
        make_music(wav, total + 0.5, variant=key % len(MUSIC_PRESETS))
    part = dst + ".part.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", silent, "-i", wav,
                    "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
                    "-af", f"loudnorm=I=-18:TP=-2:LRA=7,afade=t=in:st=0:d=0.8,afade=t=out:st={total-1.5}:d=1.5",
                    "-t", str(total), "-movflags", "+faststart", part], check=True)
    os.replace(part, dst)
    with open(dst + ".credits.txt", "w", encoding="utf-8") as fh:
        fh.write("\n".join(credits))
    print(f"ok: {dst} ({total:.1f} s)")


MUSIC_PRESETS = [
    # (bpm, acordes (4 por ciclo), raices, swing del hi-hat, nombre)
    (84, [[60, 64, 67, 71], [57, 60, 64, 67], [53, 57, 60, 64], [55, 59, 62, 64]], [36, 33, 29, 31], 0.14),  # Cmaj7 Am7 Fmaj7 G6
    (92, [[62, 65, 69, 72], [58, 62, 65, 69], [55, 58, 62, 65], [57, 61, 64, 67]], [38, 34, 31, 33], 0.10),  # Dm7 Bbmaj7 Gm7 A7
    (78, [[65, 69, 72, 76], [62, 65, 69, 72], [58, 62, 65, 69], [60, 64, 67, 70]], [41, 38, 34, 36], 0.17),  # Fmaj7 Dm7 Bbmaj7 C7
    (88, [[67, 71, 74, 78], [64, 67, 71, 74], [60, 64, 67, 71], [62, 66, 69, 72]], [43, 40, 36, 38], 0.12),  # Gmaj7 Em7 Cmaj7 D7
]


def make_music(path, seconds, sr=32000, variant=0):
    """Base lo-fi tranquila generada por codigo (sin derechos): piano electrico, bajo y percusion suave."""
    import numpy as np

    bpm, chords, roots, swing = MUSIC_PRESETS[variant % len(MUSIC_PRESETS)]
    beat = 60.0 / bpm
    n = int(seconds * sr)
    t = np.arange(n) / sr
    mix = np.zeros(n)
    rng = np.random.default_rng(7)

    def midi(m):
        return 440.0 * 2 ** ((m - 69) / 12)

    # una barra de 4 tiempos por acorde

    def add(start, sig):
        i = int(start * sr)
        if i >= n:
            return
        seg = sig[: n - i]
        mix[i : i + len(seg)] += seg

    def epiano(freq, dur, vel):
        tt = np.arange(int(dur * sr)) / sr
        env = np.exp(-2.6 * tt) * (1 - np.exp(-tt * 90))
        mod = np.sin(2 * np.pi * freq * tt) * 1.4 * np.exp(-5 * tt)
        return vel * env * (np.sin(2 * np.pi * freq * tt + mod) + 0.25 * np.sin(2 * np.pi * freq * 2 * tt) * np.exp(-4 * tt))

    bar = 0
    while bar * 4 * beat < seconds:
        k = bar % 4
        t0 = bar * 4 * beat
        notes = chords[k]
        # acorde en el tiempo 1 y sincopado en el "y" del 2, con rasgueo suave
        for hit, vel in ((0.0, 0.16), (1.5, 0.11), (2.75, 0.09)):
            for j, m in enumerate(notes):
                add(t0 + hit * beat + j * 0.018, epiano(midi(m), 2.2, vel))
        # bajo en 1 y 3
        for hit in (0.0, 2.0):
            d = np.arange(int(1.4 * sr)) / sr
            f = midi(roots[k])
            add(t0 + hit * beat, 0.34 * np.exp(-2.2 * d) * (np.sin(2 * np.pi * f * d) + 0.3 * np.sin(4 * np.pi * f * d)))
        # bombo en 1 y 3
        for hit in (0.0, 2.0):
            d = np.arange(int(0.3 * sr)) / sr
            add(t0 + hit * beat, 0.42 * np.exp(-14 * d) * np.sin(2 * np.pi * (48 + 90 * np.exp(-30 * d)) * d))
        # caja suave en 2 y 4
        for hit in (1.0, 3.0):
            d = np.arange(int(0.22 * sr)) / sr
            noise = rng.standard_normal(len(d))
            noise = np.convolve(noise, np.ones(6) / 6, mode="same")
            add(t0 + hit * beat, 0.16 * np.exp(-18 * d) * noise)
        # hi-hat en corcheas con swing
        for q in range(8):
            off = (q * 0.5) + (swing if q % 2 else 0.0)
            d = np.arange(int(0.06 * sr)) / sr
            noise = rng.standard_normal(len(d))
            noise = noise - np.convolve(noise, np.ones(4) / 4, mode="same")
            add(t0 + off * beat, (0.07 if q % 2 else 0.045) * np.exp(-60 * d) * noise)
        bar += 1

    # filtro paso bajo suave (sonido calido) y normalizacion
    kern = np.ones(3) / 3
    mix = np.convolve(mix, kern, mode="same")
    peak = np.max(np.abs(mix)) or 1.0
    mix = mix / peak * 0.55
    pcm = (mix * 32767).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())



if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
