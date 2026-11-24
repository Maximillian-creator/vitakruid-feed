"""
Vitakruid UPDATE-feed
=====================
Lichte feed om bestaande producten bij te werken: titel + verkoopprijs +
beschikbaarheid, per variant (elke maat = eigen SKU/EAN/prijs). Matcht in
Stock Sync op SKU of barcode.

Bewust GEEN beschrijving/Body HTML: die wordt in de shop door de AI-pipeline
(gfy-pd) verzorgd en mag niet door een sync worden overschreven.
Output: vitakruid_feed.xml
"""

import os
import time
import xml.etree.ElementTree as ET
from xml.dom import minidom

import vitakruid_common as vc

OUTPUT_FILE = "vitakruid_feed.xml"


def build_xml(products):
    root = ET.Element("products")
    for p in products:
        for v in p["variants"]:
            item = ET.SubElement(root, "product")

            def add(tag, value):
                el = ET.SubElement(item, tag)
                el.text = "" if value is None else str(value)

            add("handle", p["slug"])
            add("title", p["title"])
            add("vendor", p["brand"])
            add("sku", v["sku"])
            add("barcode", v["ean"])
            add("price", f"{v['price']:.2f}")     # retail incl. BTW
            add("available", "true" if v.get("available", True) else "false")
            add("quantity", "")
    return root


MAX_UITVERKOCHT = 0.30


def controleer_uitverkocht(root):
    """Tot 12-11-2026 stond elke maat op "true", ook als Vitakruid hem uitverkocht had (3 producten
    die dag). Nu komt de beschikbaarheid echt mee. Rem zoals bij Vitalized: normaal is ~1-2% op;
    meer dan 30% betekent dat het lezen niet klopt, en dan blijft de vorige feed staan in plaats
    van dat Stock Sync alles op niet-bestelbaar zet. FORCE_FEED=1 overrulet."""
    regels = root.findall("product")
    niet = sum(1 for e in regels if e.findtext("available") == "false")
    print(f"🧮 {niet} van {len(regels)} maten uitverkocht bij Vitakruid")
    if regels and niet > MAX_UITVERKOCHT * len(regels) and os.environ.get("FORCE_FEED") != "1":
        raise SystemExit(f"❌ {niet} van {len(regels)} zouden uitverkocht worden (>30%) - feed NIET "
                         "overschreven. Controleer de bron; forceren kan met FORCE_FEED=1.")


MAX_ZONDER_BARCODE = 0.15


def controleer_barcodes(root):
    """Normaal heeft ~7% geen EAN (20 van 284: de bundels en 2 losse maten). Van 18 t/m 24-11-2026
    stonden er 264 leeg omdat Vitakruid de nummers naar een ander blok verplaatste, en niemand
    stopte het. Meer dan 15% zonder barcode = het lezen klopt niet: vorige feed blijft staan."""
    regels = root.findall("product")
    leeg = sum(1 for e in regels if not (e.findtext("barcode") or "").strip())
    print(f"🧮 {leeg} van {len(regels)} maten zonder barcode")
    if regels and leeg > MAX_ZONDER_BARCODE * len(regels) and os.environ.get("FORCE_FEED") != "1":
        raise SystemExit(f"❌ {leeg} van {len(regels)} maten zonder barcode (>15%) - feed NIET "
                         "overschreven. Is het EAN-blok bij Vitakruid verplaatst? FORCE_FEED=1 forceert.")


def save_xml(root, filepath):
    xml_str = ET.tostring(root, encoding="unicode")
    pretty = minidom.parseString(xml_str).toprettyxml(indent="  ")
    lines = pretty.split("\n")
    if lines[0].startswith("<?xml"):
        lines[0] = '<?xml version="1.0" encoding="UTF-8"?>'
    with open(filepath, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print(f"\n💾 XML opgeslagen: {filepath}")


def main():
    print("🚀 Vitakruid UPDATE-feed gestart\n")
    start = time.time()
    session = vc.make_session()
    slugs = vc.iter_product_slugs()
    print(f"📦 {len(slugs)} producten te verwerken\n")
    vorige = vc.lees_vorige_varianten(OUTPUT_FILE)
    products = list(vc.scrape_products(session, slugs, vorige=vorige))
    root = build_xml(products)
    vc.controleer_omvang(len(root.findall("product")), OUTPUT_FILE)
    controleer_uitverkocht(root)
    controleer_barcodes(root)
    import prijsrem
    print(prijsrem.verslag(prijsrem.pas_toe(root, OUTPUT_FILE)))
    save_xml(root, OUTPUT_FILE)
    n = sum(len(p["variants"]) for p in products)
    print(f"⏱️  Klaar in {time.time() - start:.0f}s — {n} varianten in de feed")
    print("\n📋 Feed-URL voor Stock Sync (Update):")
    print("https://raw.githubusercontent.com/Maximillian-creator/vitakruid-feed/main/vitakruid_feed.xml")


if __name__ == "__main__":
    main()
