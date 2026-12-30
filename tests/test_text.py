import unittest

from ev_price_data.text import repaired


class RepairedTest(unittest.TestCase):
    def test_utf8_read_in_a_wrong_encoding(self):
        for encoding in ("mac_roman", "latin-1", "cp1252"):
            for name in ("Aéroport", "Hôtel du Chêne", "CHÂTEAU"):
                with self.subTest(encoding=encoding, name=name):
                    self.assertEqual(name, repaired(name.encode().decode(encoding)))

    def test_wrong_encoding_twice(self):
        for encoding in ("mac_roman", "latin-1"):
            for name in ("Aliénor", "CHÂTEAU", "Carrière"):
                once = name.encode().decode(encoding)
                with self.subTest(encoding=encoding, name=name):
                    self.assertEqual(name, repaired(once.encode().decode(encoding)))

    def test_character_references(self):
        self.assertEqual("L'Île & Co", repaired("L&#039;&Icirc;le &amp; Co"))

    def test_correct_names_stay(self):
        for name in (
            "Place de l’église",
            "Aire d’Écot",
            "SÃO JOÃO",
            "PÂTISSERIE Â",
            "Škoda Žďár",
            "Größe 5 √",
            "R&D; A&B &unknown;",
            "Marktplatz",
            "",
        ):
            with self.subTest(name):
                self.assertEqual(name, repaired(name))

    def test_what_is_not_certain_stays(self):
        # A lost character, and a name of which only a part was misread.
        for name in ("H\ufffdndelstraat", "a√©roport \u0160"):
            with self.subTest(name):
                self.assertEqual(name, repaired(name))


if __name__ == "__main__":
    unittest.main()
