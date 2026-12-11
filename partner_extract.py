"""
Lecture des annonces partenaires : prix affiché, charge des honoraires (+ net vendeur, %), DPE/GES.

Module partagé (copie identique dans partner-monitor/) :
  - apimo-integration/compliance.py  → complète les données AVANT création dans Apimo
  - partner-monitor/apimo_check.py   → contrôle quotidien partenaire ↔ Apimo + suivi DPE

Règles validées le 10-11/12/2026 sur ~710 annonces (audit publicité). Ne rien deviner :
quand une valeur n'est pas lisible, on renvoie None et l'appelant la signale.
"""
from __future__ import annotations

import base64
import hashlib
import html as H
import io
import re
from urllib.parse import urljoin, urlparse

P = r'(\d{1,3}(?:[ .  ]?\d{3})+|\d{4,8})'

PARTNERS = {
    "abafim.fr": "ABF", "www.beautifulsouth66.com": "BFS", "gelas-immobilier.com": "GCI",
    "www.agcentraleimmo.com": "AC", "www.sovimo-immobilier-confolens.fr": "SOI", "www.py-immobilier.fr": "TCY",
    "www.chateauxetpatrimoine.com": "CPSB", "www.ami09.com": "CPA", "www.orpi.com": "BTG",
    "www.agence-de-bretagne.fr": "BTG", "www.maximmo.fr": "MI", "www.iadfrance.fr": "DA",
    "www.immobilier-lot-garonne.com": "MIH", "openimmobilier.io": "ISB", "www.bo-immobilier.eu": "OBI",
}
APIMO_CMS = {"www.beautifulsouth66.com", "gelas-immobilier.com", "abafim.fr"}
LBI = {"www.agcentraleimmo.com", "www.py-immobilier.fr", "www.sovimo-immobilier-confolens.fr"}  # La Boîte Immo


def text(h: str) -> str:
    t = re.sub(r'(?is)<(script|style|noscript)\b.*?</\1>', ' ', h)
    t = H.unescape(re.sub(r'<[^>]+>', ' ', t))
    return re.sub(r'[\s  ]+', ' ', t)


def num(s: str | None) -> int | None:
    s = re.sub(r'[^\d]', '', s or '')
    return int(s) if s else None


def first(rx: str, s: str, flags=re.I) -> int | None:
    m = re.search(rx, s, flags)
    return num(m.group(1)) if m else None


# ── Prix affiché (honoraires inclus) ─────────────────────────────────────────
def price(dom: str, h: str, t: str) -> int | None:
    if dom in APIMO_CMS:
        return first(r'"listing_price":(\d+)', h) or first(r'class="price">\s*' + P, h)
    if dom == 'www.agcentraleimmo.com':
        return first(r'Prix de vente ' + P + r' ?€', t) or first(r'Prix ' + P + r' ?€ Ref', t)
    if dom == 'www.chateauxetpatrimoine.com':
        return first(r'Prix ?: ?' + P + r' ?€', t)
    if dom == 'www.immobilier-lot-garonne.com':
        return first(r'prix ?: ?' + P + r' ?€', t)
    if dom == 'www.iadfrance.fr':
        return first(r'Prix de vente (?:Prix de vente )?' + P + r' ?€', t)
    if dom in ('www.sovimo-immobilier-confolens.fr', 'www.py-immobilier.fr'):
        return first(r'<title>[^<]*?(\d{4,9}) ?€', h)
    if dom == 'www.ami09.com':
        return first(r'(?<!\d)(\d{1,3}(?: \d{3})+) ?€ Numéro de mandat', t)
    if dom == 'openimmobilier.io':
        return first(r'class="property-price">\s*' + P, h)
    if dom == 'www.orpi.com':
        return first(r'<title>[^<]*?' + P + r' ?€ \| Orpi', h)
    if dom == 'www.maximmo.fr':
        return first(r'Prix: ' + P + r' ?€', t)
    if dom == 'www.agence-de-bretagne.fr':
        return first(r'Prix</div><div class="col-sm-6"><b>(\d+) EUR', h)
    return None


# ── Honoraires ───────────────────────────────────────────────────────────────
ACQ = r"charge (?:de l'|de l’|des |du |d'|d’)?(?:acqu[ée]reur|acheteur)s?|honoraires d'agence non inclus|charge acqu"
VEN = r"charge (?:du |des )?vendeurs?\b|charge vendeur"


def fees(dom: str, h: str, t: str) -> str | None:
    """'acquéreur' | 'vendeur' | 'ambigu' | None (non indiqué)."""
    a = len(re.findall(ACQ, t, re.I))
    v = len(re.findall(VEN, t, re.I))
    both = len(re.findall(r"charge (?:du vendeur|de l'acqu[ée]reur) (?:ou|et|/) (?:du vendeur|de l'acqu[ée]reur)", t, re.I))
    a -= both
    v -= both
    if a and not v:
        return 'acquéreur'
    if v and not a:
        return 'vendeur'
    if a and v:
        return 'ambigu'
    if dom == 'www.orpi.com' and '&quot;fees&quot;&#x3A;&quot;&quot;' in h:
        return 'vendeur'            # Orpi n'affiche rien quand les honoraires sont à la charge du vendeur
    return None


def fee_detail(t: str) -> tuple[int | None, str | None]:
    """(net vendeur, % honoraires acquéreur) quand le partenaire les affiche."""
    net = None
    for rx in [r'honoraires TTC exclus ' + P + r' ?€', r'Prix net vendeur ' + P, r'\(\s*' + P + r' ?€ ?Hors Honoraires',
               r'Mentions légales ' + P + r' ?€ Honoraires d.agence non inclus', r'\| ' + P + r' ?€ hors honoraires',
               P + r' ?€ hors honoraires']:
        net = first(rx, t)
        if net:
            break
    m = (re.search(r"(?i)(?:charge (?:de l'|d')?acqu[ée]reur|Honoraires(?: d'agence non inclus)? ?:?)\s*(\d{1,2}(?:[.,]\d{1,2})?) ?%", t)
         or re.search(r"(?i)(\d{1,2}(?:[.,]\d{1,2})?) ?% ?(?:TTC )?(?:à la )?charge (?:de l'|d')?acqu", t))
    return net, (m.group(1).replace(',', '.') if m else None)


def buyer_fees(dom: str, h: str, t: str, fai: int | None) -> dict:
    """Champs Apimo pour un bien à honoraires acquéreur : net, montant, % (le % est recalculé si absent)."""
    net, pct = fee_detail(t)
    if not fai or not net or net >= fai:
        return {}
    if not pct:
        pct = f"{(fai - net) / net * 100:.2f}"
    return {"price_net": net, "honoraires_eur": fai - net, "honoraires_pct": pct}


# ── DPE / GES ────────────────────────────────────────────────────────────────
DPE_COLORS = ["#00A06D", "#52B153", "#A5CC74", "#F4E70F", "#F0B40F", "#EB8235", "#D7221F"]
GES_COLORS = ["#A4DBF8", "#8CB4D3", "#7792B1", "#606F8F", "#4D5271", "#393551", "#281B35"]
LBI_ROWS = [0.06, 0.17, 0.29, 0.40, 0.52, 0.63, 0.75]   # haut du cadre noir de la classe sur l'image (A→G)


def _svg_class(svg: str, colors: list[str]) -> str | None:
    fills = re.findall(r'fill="(#[0-9A-Fa-f]{6})"', svg)
    for prev, cur in zip(fills, fills[1:]):
        if cur.upper() == "#111111" and prev.upper() in colors:
            return "ABCDEFG"[colors.index(prev.upper())]
    return None


def lbi_label_class(img: bytes, kind: str = "dpe") -> str | None:
    """Classe d'une étiquette La Boîte Immo (admin/dpe.php) : position du cadre noir. Nécessite Pillow."""
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        im = Image.open(io.BytesIO(img)).convert("RGB")
    except Exception:
        return None
    w, h = im.size
    for xf in ((0.31,) if kind == "dpe" else (0.01,)):   # DPE : barres à droite des valeurs ; GES : bord gauche
        ys = [y / h for y in range(h) if sum(im.getpixel((int(w * xf), y))) < 120]
        if ys:
            top = min(ys)
            i = min(range(7), key=lambda k: abs(LBI_ROWS[k] - top))
            if abs(LBI_ROWS[i] - top) < 0.04:
                return "ABCDEFG"[i]
    return None


def dpe_info(dom: str, url: str, h: str, t: str, get_bytes=None) -> dict:
    """
    status : 'valeurs' (classe lue) | 'NA' | 'en cours' | 'vierge' | 'ancienne version' | 'image' | 'aucun'
    get_bytes(url) -> bytes : optionnel, pour lire les étiquettes image (La Boîte Immo).
    fp : empreinte de ce que le partenaire affiche (pour détecter un changement d'un jour à l'autre).
    """
    out = {"status": "aucun", "dpe_class": None, "dpe_value": None, "ges_class": None, "ges_value": None, "images": []}

    def done(**kw):
        out.update(kw)
        key = "|".join(str(out[k]) for k in ("status", "dpe_class", "dpe_value", "ges_class", "ges_value")) + "|" + out.get("img_hash", "")
        out["fp"] = hashlib.sha1(key.encode()).hexdigest()[:12]
        return out

    if dom in APIMO_CMS:
        i = h.find('class="energy-diagnostics"')
        if i < 0 or 'no-information' in h[i:i + 300]:
            return done()
        for b in re.findall(r"data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)", h[i:i + 60000])[:2]:
            svg = base64.b64decode(b).decode("utf-8", "ignore")
            txt = [x.strip() for x in re.findall(r"<text[^>]*>([^<]*)<", svg) if x.strip()]
            nums = [int(x) for x in txt if x.isdigit()]
            if "Non applicable" in txt:
                out["status"] = "NA"
            elif "En cours" in txt:
                out["status"] = "en cours"
            elif "CLASSE ÉNERGIE" in txt:
                out.update(status="valeurs", dpe_class=_svg_class(svg, DPE_COLORS), dpe_value=nums[0] if nums else None)
            elif "CLASSE CLIMAT" in txt:
                out.update(ges_class=_svg_class(svg, GES_COLORS), ges_value=nums[0] if nums else None)
                if out["status"] == "aucun":
                    out["status"] = "valeurs"
        return done()

    if dom in LBI:
        m = re.search(r"(?i)DPE (non concern[ée]|en cours|vierge|ancienne version)", t)
        if m:
            s = m.group(1).lower()
            return done(status={"non concerné": "NA", "non concerne": "NA"}.get(s, s))
        imgs = []
        for src in re.findall(r'(?:src|href)="([^"]*admin/dpe\.php[^"]*)"', h):
            src = H.unescape(src).replace("/admin/dpe.php/admin/dpe.php", "/admin/dpe.php")
            u = urljoin(url, src)
            if u not in imgs:
                imgs.append(u)
        imgs = [u for u in imgs if "size=A4" in u or "size=" not in u or "size=Web" in u][:2]
        if not imgs:
            return done()
        out["images"] = imgs
        if not get_bytes:
            return done(status="image")
        hashes = []
        for u in imgs:
            b = get_bytes(u) or b""
            hashes.append(hashlib.sha1(b).hexdigest()[:8])
            cls = lbi_label_class(b, "ges" if "type=GES" in u else "dpe") if b else None
            out["ges_class" if "type=GES" in u else "dpe_class"] = cls
        out["img_hash"] = "".join(hashes)
        return done(status="valeurs" if out["dpe_class"] else "image")

    if dom == "www.chateauxetpatrimoine.com":
        if re.search(r"(?i)DPE ?:? ?(?:Non concern|non soumis|Non applicable)", t):
            return done(status="NA")
        if re.search(r"(?i)DPE ?:? ?En cours", t):
            return done(status="en cours")
        if re.search(r"(?i)DPE ?:? ?Vierge", t):
            return done(status="vierge")
        m = re.search(r"DPE ?:? ?(\d{2,3}) ?([A-G])\b.{0,15}?GES ?:? ?(\d{1,3}) ?([A-G])\b", t)
        if m:
            return done(status="valeurs", dpe_value=int(m.group(1)), dpe_class=m.group(2), ges_value=int(m.group(3)), ges_class=m.group(4))
        m = re.search(r"DPE ?:? ?([A-G]) ?(\d{2,3})?\b[ .,)]{0,3}GES ?:? ?([A-G]) ?(\d{1,3})?\b", t)
        if m:
            return done(status="valeurs", dpe_class=m.group(1), dpe_value=num(m.group(2)), ges_class=m.group(3), ges_value=num(m.group(4)))
        m = re.search(r"DPE ?/ ?GES ?:? ?([A-G]) ?/ ?([A-G])\b", t)
        if m:
            return done(status="valeurs", dpe_class=m.group(1), ges_class=m.group(2))
        return done()

    if dom == "www.ami09.com":
        if re.search(r"(?i)pas soumis[^.]{0,40}DPE|non soumis[^.]{0,20}DPE", t):
            return done(status="NA")
        d = re.search(r"type=dpe[^\"']*?valeur=(\d+)[^\"']*?lettre=([a-g])", h, re.I)
        g = re.search(r"type=ges[^\"']*?valeur=(\d+)[^\"']*?lettre=([a-g])", h, re.I)
        if d:
            return done(status="valeurs", dpe_value=int(d.group(1)), dpe_class=d.group(2).upper(),
                        ges_value=int(g.group(1)) if g else None, ges_class=g.group(2).upper() if g else None)
        return done()

    if dom == "www.agence-de-bretagne.fr":
        if re.search(r"(?i)Soumis \S{0,2} ?l'affichage du DPE Non", t):
            return done(status="NA")
        d = re.search(r"Consommation \S{0,2}nergie primaire ([A-G])\b", t)
        dv = first(r"Valeur consommation \S{0,2}nergie primaire (\d+)", t)
        g = re.search(r"Gaz Effet de Serre ([A-G])\b", t)
        gv = first(r"Valeur Gaz Effet de serre (\d+)", t)
        if d:
            return done(status="valeurs", dpe_class=d.group(1), dpe_value=dv, ges_class=g.group(1) if g else None, ges_value=gv)
        return done()

    if dom == "www.orpi.com":
        u = H.unescape(h)
        if '"dpeDisplay":false' in u:
            return done(status="aucun")
        g = lambda k: first(r'"' + k + r'":(\d+)', u)
        ci, cv, ei, ev = g("consumptionIndex"), g("consumptionValue"), g("emissionIndex"), g("emissionValue")
        L = lambda i: "ABCDEFG"[i - 1] if i and 1 <= i <= 7 else None
        if ci:
            return done(status="valeurs", dpe_class=L(ci), dpe_value=cv, ges_class=L(ei), ges_value=ev)
        return done()

    if dom == "www.maximmo.fr":
        m = re.search(r'(/Handlers/EnergyDiagramGenerator\.ashx\?houseid=\d+)', h)
        if not m:
            return done()
        u = urljoin(url, m.group(1))
        out["images"] = [u]
        if get_bytes:
            out["img_hash"] = hashlib.sha1(get_bytes(u) or b"").hexdigest()[:8]
        return done(status="image")     # valeurs lues par OCR à l'import (scrape_maximmo.py)

    if dom == "www.iadfrance.fr":
        if re.search(r"Diagnostic de performance énergétique \(DPE\) Non requis", t):
            return done(status="NA")
        d = re.search(r"Diagnostic de performance énergétique \(DPE\) ([A-G])\b", t)
        if d:
            return done(status="valeurs", dpe_class=d.group(1))
        return done()

    if re.search(r'(?i)src="[^"]*dpe_vierge', h):
        return done(status="vierge")
    return done()


def is_sold(dom: str, h: str, t: str, code: int) -> str | None:
    if code in (404, 410):
        return f"HTTP {code}"
    if dom == 'openimmobilier.io' and re.search(r'<title>\s*Vendu', h):
        return 'Étiquette "Vendu"'
    if dom in ('www.py-immobilier.fr', 'www.sovimo-immobilier-confolens.fr'):
        m = re.search(r'Partager ce bien (Vendu|Sous compromis|Sous offre)', t)
        if m:
            return f'Étiquette "{m.group(1)}"'
    return None


def domain(url: str) -> str:
    return urlparse(url or "").netloc


# ── Téléchargement (rythme par domaine, décodage utf-8 / latin-1) ────────────
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
SLOW = {"www.agcentraleimmo.com": 4, "www.py-immobilier.fr": 4, "www.sovimo-immobilier-confolens.fr": 4}


def decode(b: bytes) -> str:
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode("cp1252", "replace")


def fetch(url: str, session=None, timeout: int = 30) -> tuple[int, str, str]:
    """(code HTTP, URL finale, html). 2 essais si erreur serveur/réseau."""
    import time
    import requests
    s = session or requests
    for attempt in range(2):
        try:
            r = s.get(url, headers={"User-Agent": UA, "Accept-Language": "fr-FR,fr;q=0.9"}, timeout=timeout, allow_redirects=True)
            if r.status_code < 500:
                return r.status_code, r.url, decode(r.content)
        except Exception:
            pass
        time.sleep(8)
    return 0, url, ""


def get_bytes(url: str) -> bytes | None:
    import requests
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=30)
        return r.content if r.ok else None
    except Exception:
        return None


def read_listing(url: str, session=None, with_images: bool = True) -> dict:
    """Tout ce qu'on sait lire d'une annonce partenaire."""
    code, final, h = fetch(url, session)
    dom = domain(final) or domain(url)
    t = text(h) if h else ""
    out = {"url": url, "final": final, "code": code, "domain": dom}
    out["sold"] = is_sold(dom, h, t, code)
    if code != 200 or not h:
        return out
    p = price(dom, h, t)
    fe = fees(dom, h, t)
    out.update(price=p, fees=fe, dpe=dpe_info(dom, final, h, t, get_bytes if with_images else None))
    if fe == "acquéreur":
        out.update(buyer_fees(dom, h, t, p))
    return out


def scan(urls: dict, skip_domains=(), with_images: bool = True, log=print) -> dict:
    """urls = {clé: url}. Un fil par domaine, rythme SLOW/1,5 s. Renvoie {clé: read_listing(...)}."""
    import collections
    import threading
    import time
    import requests
    by = collections.defaultdict(list)
    for k, u in urls.items():
        d = domain(u)
        if d and d not in skip_domains:
            by[d].append((k, u))
    res, lock = {}, threading.Lock()

    def work(d, L):
        s = requests.Session()
        for k, u in L:
            r = read_listing(u, s, with_images)
            with lock:
                res[k] = r
            time.sleep(SLOW.get(d, 1.5))
        log(f"  {d}: {len(L)} pages")

    th = [threading.Thread(target=work, args=(d, L)) for d, L in by.items()]
    [x.start() for x in th]
    [x.join() for x in th]
    return res
