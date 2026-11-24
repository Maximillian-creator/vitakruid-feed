"""
Pint vast dat de UPDATE-feed de echte beschikbaarheid van Vitakruid meegeeft.

Aanleiding: tot 12-11-2026 schreef scraper.py voor elke maat `<available>true</available>`.
Op 12-11 had Vitakruid 3 producten uitverkocht (Psyllium Glucomannan, Multi Dag Mama 60 + 180,
Bloedsuiker en Gewicht Bundel), en de feed bleef ze als leverbaar melden.
Twee signalen:
  - per maat: het variant-endpoint geeft een `out_of_stock_template` ("Houd mij op de hoogte");
  - per product: schema.org `availability` in de AggregateOffer (een bundel heeft geen eigen
    maat-blok, maar staat wel op OutOfStock als een onderdeel op is).

Draaien: python test_beschikbaar.py
"""

import os
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

import scraper
import vitakruid_common as vc

GRAPH = """<script type="application/ld+json">{"@context":"https://schema.org","@graph":[
 {"@type":"Product","@id":"p#product","name":"Bloedsuiker en Gewicht Bundel","sku":"bloedsuiker",
  "brand":{"@id":"b"},"offers":{"@id":"p#offers"}},
 {"@type":"AggregateOffer","@id":"p#offers","availability":"https://schema.org/%s","lowPrice":"60.0"},
 {"@type":"Brand","@id":"b","name":"Vitakruid"}]}</script>"""


class _Antwoord:
    def __init__(self, j):
        self._j = j

    def json(self):
        return self._j


def _variant_json(uitverkocht):
    j = {"numbers_string_template": "Artikelnr.: 90629 EAN: 8717438690629",
         "variant_price_template": "<span>€ 24,90</span>"}
    if uitverkocht:
        j["out_of_stock_template"] = ('<div data-controller="product--out-of-stock-container">'
                                      '<button>Houd mij op de hoogte</button></div>')
    return j


class Beschikbaarheid(unittest.TestCase):
    def test_product_niveau_uit_de_graph(self):
        self.assertIs(vc.parse_base(GRAPH % "OutOfStock")["beschikbaar"], False)
        self.assertIs(vc.parse_base(GRAPH % "InStock")["beschikbaar"], True)
        self.assertIs(vc.parse_base(GRAPH % "LimitedAvailability")["beschikbaar"], True)
        oud = '<script type="application/ld+json">{"@type":"Product","name":"x"}</script>'
        self.assertIsNone(vc.parse_base(oud)["beschikbaar"])          # onbekend: de maat beslist

    def test_maat_niveau_uit_het_variant_endpoint(self):
        for uitverkocht in (True, False):
            with mock.patch.object(vc, "fetch", lambda *a, **k: _Antwoord(_variant_json(uitverkocht))):
                v = vc.parse_variant(None, "90629")
            self.assertEqual(v["available"], not uitverkocht)
            self.assertEqual((v["sku"], v["price"]), ("90629", 24.90))

    def test_product_op_maakt_elke_maat_niet_leverbaar(self):
        class Pagina:
            text = GRAPH % "OutOfStock"
        with mock.patch.object(vc, "fetch", lambda *a, **k: Pagina()), \
             mock.patch.object(vc, "parse_variant", lambda s, c: {"code": c, "sku": c, "price": 60.0,
                                                                  "available": True}), \
             mock.patch.object(vc.time, "sleep"):
            p = list(vc.scrape_products(None, ["bloedsuiker-en-gewicht-bundel"]))
        self.assertEqual([v["available"] for v in p[0]["variants"]], [False])

    def test_overgenomen_regel_houdt_zijn_vorige_stand(self):
        v = vc._variant_uit_vorige("91367", "", {"sku": "91367", "price": "58.90", "available": "false"})
        self.assertFalse(v["available"])
        v = vc._variant_uit_vorige("91367", "", {"sku": "91367", "price": "58.90"})
        self.assertTrue(v["available"])

    def test_nummers_uit_het_nieuwe_blok(self):
        """Sinds ~18-11 is numbers_string_template leeg; de nummers staan in numbers_template."""
        j = {"numbers_string_template": "", "variant_price_template": "<span>€ 24,90</span>",
             "numbers_template": "<dl><dt>EAN:</dt><dd>8717438690988</dd><dt>Notificatienr.:</dt><dd>-</dd>"
                                 "<dt>Artikelnr.:</dt><dd>90988</dd><dt>Z-index:</dt><dd>16257960</dd></dl>"}
        with mock.patch.object(vc, "fetch", lambda *a, **k: _Antwoord(j)):
            v = vc.parse_variant(None, "90988")
        self.assertEqual((v["sku"], v["ean"], v["zindex"]), ("90988", "8717438690988", "16257960"))

    def test_rem_op_lege_barcodes(self):
        prods = [{"slug": "a", "title": "A", "brand": "Vitakruid",
                  "variants": [{"sku": str(i), "ean": "87" if i >= 15 else "", "price": 10.0} for i in range(100)]}]
        scraper.controleer_barcodes(scraper.build_xml(prods))              # 15 van 100: mag nog
        prods[0]["variants"][20]["ean"] = ""
        with self.assertRaises(SystemExit):
            scraper.controleer_barcodes(scraper.build_xml(prods))          # 16 van 100: stop

    def test_xml_en_rem(self):
        prods = [{"slug": "a", "title": "A", "brand": "Vitakruid",
                  "variants": [{"sku": str(i), "ean": "", "price": 10.0, "available": i >= 3} for i in range(10)]}]
        root = scraper.build_xml(prods)
        self.assertEqual([e.findtext("available") for e in root.findall("product")][:4],
                         ["false", "false", "false", "true"])
        scraper.controleer_uitverkocht(root)                           # 3 van 10 = 30%: mag nog
        root.findall("product")[3].find("available").text = "false"     # 4 van 10 > 30%: stop
        with self.assertRaises(SystemExit):
            scraper.controleer_uitverkocht(root)
        with mock.patch.dict(os.environ, {"FORCE_FEED": "1"}):
            scraper.controleer_uitverkocht(root)


if __name__ == "__main__":
    unittest.main(verbosity=2)
