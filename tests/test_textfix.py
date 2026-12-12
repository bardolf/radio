import unittest

from radio_archive.textfix import (fix_cp1250, make_key, parse_icy_title, safe_name, similarity, split_part,
                                   split_title)


class TextFixTest(unittest.TestCase):
    def test_cp1250_mojibake(self):
        # skutečné hodnoty z AzuraCastu Comedy Clubu
        self.assertEqual(fix_cp1250("Miloslav Šimek, Ludìk Sobota, Petr Náro\x9ený"),
                         "Miloslav Šimek, Luděk Sobota, Petr Nárožný")
        self.assertEqual(fix_cp1250("Radíme hospodyòkám (8. díl, 1975)"), "Radíme hospodyňkám (8. díl, 1975)")
        self.assertEqual(fix_cp1250("Náv\x9atìvní den 1"), "Návštěvní den 1")
        self.assertEqual(fix_cp1250("Š+G - Dobrý veèer"), "Š+G - Dobrý večer")
        self.assertEqual(fix_cp1250("Èistá láska vítìzí"), "Čistá láska vítězí")

    def test_cp1250_keeps_correct_czech(self):
        for s in ("Miloň Čepelka", "Josef Mladý, Josef Alois Náhlovský - Erotika", "Žluťoučký kůň úpěl ďábelské ódy",
                  "ÁÉÍÓÚÝ áéíóúý ěščřžůňťď ĚŠČŘŽŮŇŤĎ", "Jiří Sovák"):
            self.assertEqual(fix_cp1250(s), s)

    def test_key(self):
        self.assertEqual(make_key("Kaiser & Lábus", "Uklízečka a pěvec"), make_key("KAISER a LÁBUS", "Uklízečka a pěvec"))
        self.assertEqual(make_key("MILOŠ KOPECKÝ", "Otázky"), make_key("Miloš Kopecký", "Otázky"))
        self.assertNotEqual(make_key("A", "Díl 1"), make_key("A", "Díl 2"))

    def test_similarity_icy_vs_api(self):
        # ve streamu Diany se „ž“ ztratí, v API zůstane
        icy = fix_cp1250("Miloslav Šimek, Ludìk Sobota, Petr Nároný - Radíme hospodyòkám (8. díl, 1975)")
        api = fix_cp1250("Miloslav Šimek, Ludìk Sobota, Petr Náro\x9ený - Radíme hospodyòkám (8. díl, 1975)")
        self.assertGreater(similarity(icy, api), 0.95)
        self.assertLess(similarity("Šimek & Krampol - Jak jsem cestoval", "Felix Holzmann - Astrologie"), 0.5)

    def test_split(self):
        self.assertEqual(split_title("Bolek Polívka a hosté - Bolkoviny II."), ("Bolek Polívka a hosté", "Bolkoviny II."))
        self.assertEqual(split_title("Pepa - Kecičky - aneb máslo"), ("Pepa", "Kecičky - aneb máslo"))
        self.assertEqual(split_title("Jen název"), ("", "Jen název"))
        self.assertEqual(split_part("Dobrodružství hraběte Lydericha (6.část)"), ("Dobrodružství hraběte Lydericha", 6))
        self.assertEqual(split_part("Radíme hospodyňkám (8. díl, 1975)"), ("Radíme hospodyňkám", 8))
        self.assertIsNone(split_part("Bolkoviny II."))

    def test_icy(self):
        m = "StreamTitle='Šimek & Krampol - Reportáž z n.p. Špuntana';".encode() + b"\0" * 10
        self.assertEqual(parse_icy_title(m), "Šimek & Krampol - Reportáž z n.p. Špuntana")
        self.assertEqual(parse_icy_title(b"StreamTitle='Rock';n'roll';StreamUrl='';"), "Rock';n'roll")
        self.assertEqual(parse_icy_title(b"StreamTitle='';"), "")
        self.assertIsNone(parse_icy_title(b"StreamUrl='x';"))

    def test_safe_name(self):
        self.assertEqual(safe_name('Co je "nového"? A/B'), "Co je _nového__ A_B")
        self.assertEqual(safe_name("..."), "_")
        self.assertLessEqual(len(safe_name("ž" * 300).encode()), 180)


if __name__ == "__main__":
    unittest.main()
