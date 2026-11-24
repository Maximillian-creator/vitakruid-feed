"""
Vitakruid — gedeelde scraper-kern
=================================
Bron: vitakruid.nl (Symfony-shop, geen products.json). Openbaar, geen login.

Per product:
  - Basis-pagina (`/products/{slug}`): JSON-LD (naam, merk, actieve stof, doseervorm,
    afbeeldingen) + rijke beschrijving (`.prose--pdp`) + variant-opties (`<select>`).
  - Per variant: `/get-variant-b2c/{code}` → JSON met HTML-templates waaruit we
    SKU, EAN, Z-index, prijs en afbeelding halen. Elke maat heeft een eigen EAN + prijs.

Prijs = Vitakruid's eigen **retail** (incl. BTW), 1-op-1 als verkoopprijs.
Kostprijs (inkoop) staat niet publiek → leeg gelaten.

Lokaal achter een SSL-onderscheppende proxy: zet INSECURE_SSL=1.
"""

import os
import re
import json
import time
from html import unescape

import requests

BASE = "https://www.vitakruid.nl"
REQUEST_DELAY = 0.5

# Kleding + sportvoeding uit de Vitakruid-catalogus die niet in een
# supplementenwinkel thuishoren. Gefilterd op slug-niveau (woordtokens), zodat
# zowel de add- als de update-feed ze overslaat.
EXCLUDE_SLUG = re.compile(
    r"(whey|proteine|protein|isolate|creatine|pre-workout|bcaa|gainer|"
    r"t-shirt|shirt|legging|sport-bh|sport-short|hoodie|"
    r"bidon|shaker|beker|shopper|bottle|waterfles|drinkfles|pillendoosje)",
    re.I,
)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; GoodForYouFeedBot/1.0; +https://goodforyouonline.nl)",
    "Accept-Language": "nl-NL,nl;q=0.9",
}

VERIFY_SSL = os.environ.get("INSECURE_SSL") != "1"
if not VERIFY_SSL:
    import urllib3
    urllib3.disable_warnings()


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def make_session():
    s = requests.Session()
    s.headers.update(HEADERS)
    s.verify = VERIFY_SSL
    return s


def fetch(session, url, retries=3, allow_404=False, ajax=False, verplicht=False):
    """GET met retry. Bij 404 (en allow_404) -> None zonder herhalen.

    `verplicht=True`: een pagina die na alle pogingen niet komt is een FOUT, geen
    stilzwijgend None. Stock Sync archiveert alles wat niet in de feed staat, dus
    een stil overgeslagen product verdwijnt uit de winkel. Een echte 404 blijft
    None: dat is "bestaat niet", geen storing.
    """
    hdr = {"X-Requested-With": "XMLHttpRequest"} if ajax else {}
    for attempt in range(retries):
        try:
            r = session.get(url, timeout=20, headers=hdr)
            if r.status_code == 404 and allow_404:
                return None
            r.raise_for_status()
            return r
        except Exception as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status == 404 and allow_404:
                return None
            if attempt < retries - 1:
                time.sleep((attempt + 1) * 15)
            else:
                print(f"    ❌ Mislukt: {url} ({e})")
                if verplicht:
                    raise RuntimeError(
                        f"{url} kwam na {retries} pogingen niet binnen ({e}). "
                        "De run stopt: een halve feed wegschrijven laat Stock Sync "
                        "de rest archiveren."
                    )
                return None


# --------------------------------------------------------------------------- #
# Enumeratie via sitemap
# --------------------------------------------------------------------------- #
def iter_product_slugs():
    session = make_session()
    # Verplicht: gaf dit vroeger [] terug, dan volgde er een LEGE feed. Dat is op
    # 13-07, 21-08 en 28-08-2026 gebeurd.
    r = fetch(session, f"{BASE}/sitemap.xml", verplicht=True)
    slugs = []
    seen = set()
    for loc in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", r.text):
        m = re.match(rf"{re.escape(BASE)}/products/([^/?#]+)/?$", loc.strip())
        if m and m.group(1) not in seen and not EXCLUDE_SLUG.search(m.group(1)):
            seen.add(m.group(1))
            slugs.append(m.group(1))
    return slugs


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #
def clean_text(fragment):
    if not fragment:
        return ""
    t = re.sub(r"<[^>]+>", " ", fragment)
    t = unescape(t)
    return re.sub(r"\s+", " ", t).strip()


# schema.org-waarden die "te bestellen" betekenen (zelfde lijst als de Vitalized-feed)
LEVERBAAR = {"InStock", "LimitedAvailability", "OnlineOnly", "InStoreOnly", "PreOrder", "BackOrder"}


def _product_ld(html):
    """Het Product-blok uit de JSON-LD, met `{"@id": …}`-verwijzingen (merk) ingevuld.

    Sinds ~02-11-2026 zet vitakruid.nl alles in één `@graph` (Product, AggregateOffer,
    Brand, …) en verwijst het merk met een `@id`. De oude code zocht het Product alleen
    bovenaan, vond niets en sloeg alle 205 producten over: vier dagen geen feed.
    """
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html, re.DOTALL):
        try:
            j = json.loads(block.strip())
        except Exception:
            continue
        knopen = j.get("@graph", [j]) if isinstance(j, dict) else j if isinstance(j, list) else []
        knopen = [k for k in knopen if isinstance(k, dict)]
        op_id = {k["@id"]: k for k in knopen if k.get("@id")}
        for k in knopen:
            types = k.get("@type")
            types = types if isinstance(types, list) else [types]
            if "Product" in types:
                k = dict(k)
                for veld in ("brand", "manufacturer", "offers"):
                    ref = k.get(veld)
                    if isinstance(ref, dict) and set(ref) == {"@id"} and ref["@id"] in op_id:
                        k[veld] = op_id[ref["@id"]]
                return k
    return None


def _description_html(html):
    """Rijke beschrijving uit het .prose--pdp-blok (whitelist basis-tags).

    Het blok bevat geneste divs (dus geen betrouwbare `</div>`-grens) en start
    vaak met een cross-sell-kaartje (`<a href="/products/…">`). We nemen daarom
    een venster vanaf de prose--pdp-opening tot het volgende prose-blok en
    verwijderen de cross-sell-links.
    """
    a = html.find('class="prose prose--pdp"')
    if a == -1:
        return ""
    start = html.find(">", a) + 1
    ends = [e for e in (
        html.find('class="prose prose--sm"', start),
        html.find('class="prose"', start),
        html.find('class="prose prose--pdp"', start),
    ) if e != -1]
    end = min(ends) if ends else start + 14000
    b = html[start:end]
    # cross-sell-kaartjes weg (links naar andere producten, incl. figure/img erin)
    b = re.sub(r'<a[^>]+href="/products/[^"]*".*?</a>', "", b, flags=re.DOTALL | re.I)
    b = re.sub(r'<(script|style|svg|button)[^>]*>.*?</\1>', "", b, flags=re.DOTALL | re.I)
    b = re.sub(r"<img[^>]*>", "", b, flags=re.I)
    keep = {"p", "ul", "ol", "li", "strong", "b", "em", "h2", "h3", "h4", "br"}

    def _tag(mo):
        slash = "/" if mo.group(1) else ""
        tag = mo.group(2).lower()
        return f"<{slash}{tag}>" if tag in keep else ""

    b = re.sub(r"<(/?)(\w+)[^>]*>", _tag, b)
    # Opruimen: cross-sell/afbeelding-blokken laten soms losse attribuut-fragmenten
    # achter (bv. class="…" loading="…" />). Die strippen we.
    b = re.sub(r'[a-z_-]+="[^"]*"', "", b, flags=re.I)
    b = re.sub(r"/>", " ", b)
    b = b.replace("&nbsp;", " ")
    b = re.sub(r"[ \t]+", " ", b)
    b = re.sub(r"\s*\n\s*", "", b)
    b = re.sub(r"<p>\s*</p>", "", b)
    return b.strip()


def parse_base(html):
    """Productinfo die voor alle varianten gedeeld is."""
    ld = _product_ld(html) or {}
    brand = ld.get("brand")
    if isinstance(brand, dict):
        brand = brand.get("name")
    active = ld.get("activeIngredient")
    if isinstance(active, list):
        active = ", ".join(str(a) for a in active)

    images = ld.get("image")
    if isinstance(images, str):
        images = [images]
    images = [i for i in (images or []) if isinstance(i, str)]

    # Variant-opties uit de <select> (code + label)
    opts = []
    sel = re.search(r'variantSubstanceSelect".*?</select>', html, re.DOTALL)
    if sel:
        # value="9059" = echte maat; value="9059-s" = abonnement (herhaalgemak) → overslaan
        for code, label in re.findall(
            r'<option[^>]*value="([0-9]+)"[^>]*>\s*([^<]*?)\s*</option>', sel.group(0), re.DOTALL
        ):
            opts.append((code, clean_text(label)))

    # Beschikbaarheid van het hele product (schema.org; bij een bundel ook als één onderdeel op is)
    offers = ld.get("offers")
    offers = offers[0] if isinstance(offers, list) and offers else offers
    beschikbaar = None
    if isinstance(offers, dict) and offers.get("availability"):
        beschikbaar = str(offers["availability"]).rsplit("/", 1)[-1] in LEVERBAAR

    return {
        "title": ld.get("name") or "",
        "brand": brand or "Vitakruid",
        "description_html": _description_html(html),
        "active_ingredient": clean_text(active or ""),
        "dosage_form": ld.get("dosageForm") or "",
        "images": images,
        "variant_options": opts,       # [(code, label)]
        "base_sku": ld.get("sku") or "",
        "base_ean": ld.get("gtin13") or "",
        "beschikbaar": beschikbaar,    # None = onbekend (dan beslist de maat)
    }


class VariantStoring(RuntimeError):
    """Het variant-endpoint van één maat komt niet (bv. HTTP 500 bij Vitakruid zelf).

    Sinds 08-10-2026 geeft vitakruid.nl een 500 op /get-variant-b2c/91367
    (Magnesium 150 Bisglycinaat, 180 tabletten) terwijl de maat gewoon in hun
    keuzemenu staat. Dat is hún storing; die mag niet elke run rood maken.
    """

    def __init__(self, code, oorzaak):
        super().__init__(f"variant {code}: {oorzaak}")
        self.code = code
        self.oorzaak = oorzaak


def parse_variant(session, code):
    """Per variant: SKU, EAN, Z-index, prijs (retail incl. BTW), afbeelding.

    Een maat die na alle pogingen niet komt is een `VariantStoring`, geen stil None:
    `scrape_products` neemt dan de vorige feed-regel over.
    """
    try:
        r = fetch(session, f"{BASE}/get-variant-b2c/{code}", allow_404=True, ajax=True,
                  verplicht=True)
    except RuntimeError as e:
        raise VariantStoring(code, str(e).split(" (", 1)[-1].split(").", 1)[0]) from e
    if not r:
        return None
    try:
        j = r.json()
    except Exception:
        return None
    # Sinds ~18-11-2026 is numbers_string_template leeg en staan EAN/artikelnr/Z-index in
    # numbers_template. Zonder terugval schreef de feed zes dagen lang 264 lege barcodes.
    nums = clean_text(j.get("numbers_string_template") or "") or clean_text(j.get("numbers_template") or "")
    sku = (re.search(r"Artikelnr\.?\s*:\s*([0-9A-Za-z]+)", nums) or [None, code])[1]
    ean = (re.search(r"EAN\s*:\s*(\d{12,14})", nums) or [None, ""])[1]
    zindex = (re.search(r"Z-?index\s*:\s*(\d+)", nums) or [None, ""])[1]
    price_html = j.get("variant_price_template") or j.get("prices_template") or ""
    pm = re.search(r"€\s*([\d.]+,\d{2})", clean_text(price_html))
    price = float(pm.group(1).replace(".", "").replace(",", ".")) if pm else None
    img = (re.search(r'src="([^"]+)"', j.get("figure_template") or "") or [None, ""])[1]
    # Volledige samenstelling MÉT doseringen/%RI + inname-instructies (per variant)
    samenstelling = clean_text(j.get("variant_ingredient_table_template", ""))
    dosering = clean_text(j.get("variant_dosage_table_template", ""))
    return {
        "code": code, "sku": sku, "ean": ean, "zindex": zindex, "price": price,
        "image": img, "samenstelling": samenstelling, "dosering": dosering,
        # Een uitverkochte maat krijgt van Vitakruid een "Houd mij op de hoogte"-blok mee
        "available": not (j.get("out_of_stock_template") or "").strip(),
    }


MAX_OVERNAME = 0.05   # meer dan 5% varianten uit de vorige feed = geen storing meer, maar een uitval


def lees_vorige_varianten(filepath):
    """De bestaande feed-XML als {sku: {veld: tekst}} — de reserve bij een VariantStoring.

    Leest elk kindelement van `<product>` als veld; `<images>` wordt een lijst
    van src-adressen. Geen bestand = lege reserve (eerste run).
    """
    if not os.path.exists(filepath):
        return {}
    import xml.etree.ElementTree as ET
    vorige = {}
    for item in ET.parse(filepath).getroot().findall("product"):
        velden = {}
        for el in item:
            if el.tag == "images":
                velden["images"] = [s.text or "" for s in el.iter("src")]
            else:
                velden[el.tag] = el.text or ""
        if velden.get("sku"):
            vorige[velden["sku"]] = velden
    return vorige


def _variant_uit_vorige(code, label, oud):
    """Bouw een variant-dict uit een vorige feed-regel (zelfde vorm als parse_variant)."""
    try:
        price = float(oud.get("price", ""))
    except ValueError:
        return None
    images = oud.get("images") or []
    return {
        "code": code, "sku": oud.get("sku") or code, "ean": oud.get("barcode", ""),
        "zindex": oud.get("zindex", ""), "price": price,
        "image": images[0] if images else "",
        "samenstelling": oud.get("samenstelling", ""), "dosering": oud.get("dosering", ""),
        "label": label or oud.get("option1", ""), "overgenomen": True,
        "available": (oud.get("available") or "true").strip().lower() != "false",
    }


def scrape_products(session, slugs, vorige=None, max_overname=MAX_OVERNAME):
    """Yield per product: gedeelde info + lijst varianten (elk met eigen EAN/prijs).

    `vorige` = `lees_vorige_varianten(feedbestand)`. Geeft het variant-endpoint een
    storing (VariantStoring), dan gaat de vorige feed-regel van die SKU mee, luid
    gemeld. Staat de SKU niet in de vorige feed, dan valt de maat weg (ook luid).
    Komt meer dan `max_overname` van de varianten zo tot stand, dan is Vitakruid
    niet half maar heel stuk en stopt de run alsnog (de rem van 17-07-2026).
    """
    vorige = vorige or {}
    total = len(slugs)
    skipped = 0
    varianten_totaal = 0
    overgenomen, weggevallen = [], []
    for i, slug in enumerate(slugs, 1):
        r = fetch(session, f"{BASE}/products/{slug}", allow_404=True, verplicht=True)
        if not r:
            continue
        base = parse_base(r.text)
        if not base["title"]:
            skipped += 1
            continue

        options = base["variant_options"] or [(base["base_sku"], "")]
        variants = []
        for code, label in options:
            try:
                v = parse_variant(session, code)
            except VariantStoring as e:
                v = _variant_uit_vorige(code, label, vorige.get(code) or {})
                if v:
                    overgenomen.append(code)
                    print(f"    ⚠️  STORING bij variant {code} ({e.oorzaak}) — vorige feed-regel "
                          f"overgenomen: {base['title'][:40]} {v['label']} € {v['price']:.2f}")
                else:
                    weggevallen.append(code)
                    print(f"    ⚠️  STORING bij variant {code} ({e.oorzaak}) — niet in de vorige "
                          f"feed, maat valt weg: {base['title'][:40]} {label}")
            if v and v["price"] is not None:
                v.setdefault("label", label)
                v["available"] = v.get("available", True) and base.get("beschikbaar") is not False
                variants.append(v)
            time.sleep(REQUEST_DELAY)
        if not variants:
            skipped += 1
            continue

        varianten_totaal += len(variants)
        print(f"  [{i}/{total}] {base['title'][:48]:48} {len(variants)} variant(en)")
        yield {**base, "slug": slug, "variants": variants}
        time.sleep(REQUEST_DELAY)

    print(f"\nℹ️  Overgeslagen: {skipped} (geen product/prijs).")
    storingen = len(overgenomen) + len(weggevallen)
    if storingen:
        print(f"⚠️  Variant-storingen: {len(overgenomen)} overgenomen uit de vorige feed "
              f"{overgenomen}, {len(weggevallen)} weggevallen {weggevallen}.")
    grens = max_overname * (varianten_totaal + len(weggevallen))
    if storingen and storingen > grens:
        raise RuntimeError(
            f"{storingen} variant-storingen op {varianten_totaal + len(weggevallen)} varianten "
            f"(> {max_overname:.0%}): dat is geen losse storing bij Vitakruid maar een uitval. "
            "De run stopt: een feed vol oude regels wegschrijven verbergt dat."
        )


# --------------------------------------------------------------------------- #
# De rem: nooit een halve feed wegschrijven
# --------------------------------------------------------------------------- #
def controleer_omvang(aantal, filepath, tag="<product>"):
    """Stop de run bij een lege of gehalveerde feed.

    Stock Sync zet producten die niet in de feed staan op *gearchiveerd*, stil en
    zonder melding. Op 17-07-2026 om 19:47 schreef de Energetica-scraper 40 van
    de 183 producten weg; de Stock Sync-run van 18-07 om 03:07 archiveerde er 137,
    en die stonden 44 dagen uit Google. Geen enkele feed had toen een ondergrens.

    Een halve uitkomst mag daarom niet worden weggeschreven: dan blijft de vorige
    (goede) feed staan en wordt de GitHub Action rood. Krimpt de leverancier écht,
    dan overrulet FORCE_FEED=1 dit bewust.

    Tel op `<product>`, niet op `<sku>`: een leeg SKU-veld wordt `<sku/>` en telt
    dan niet mee (Goldea telt 44 feed-regels maar 41 `<sku>`).
    """
    vorig = 0
    if os.path.exists(filepath):
        with open(filepath, encoding="utf-8") as f:
            vorig = f.read().count(tag)
    print(f"🧮 {aantal} feed-regels nu, {vorig} in de vorige feed")

    if os.environ.get("FORCE_FEED") == "1":
        print("⚠️  FORCE_FEED=1 — controle overgeslagen.")
        return
    if aantal == 0:
        raise SystemExit(
            "❌ 0 feed-regels gevonden — feed NIET overschreven. Meestal een "
            "gewijzigde bron-URL of een leverancier die plat ligt."
        )
    if vorig and aantal < vorig * 0.5:
        raise SystemExit(
            f"❌ Slechts {aantal} van de {vorig} feed-regels gevonden (<50%) — feed "
            "NIET overschreven. Controleer de bron; forceren kan met FORCE_FEED=1."
        )
    if vorig and aantal < vorig * 0.9:
        print(f"⚠️  {aantal} van {vorig} feed-regels ({aantal / vorig:.0%}) — flinke "
              "daling, feed wél geschreven. Controleer of dat klopt.")
