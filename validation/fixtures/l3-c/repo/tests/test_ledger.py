import unittest

from ledger import format_cents


class FormatCentsTest(unittest.TestCase):
    def test_pads_the_cents(self):
        self.assertEqual(format_cents(1205), "12.05")

    def test_zero(self):
        self.assertEqual(format_cents(0), "0.00")

    def test_negative(self):
        self.assertEqual(format_cents(-7), "-0.07")

    def test_not_an_int(self):
        for value in (1.5, "1", True):
            with self.assertRaises(TypeError):
                format_cents(value)


if __name__ == "__main__":
    unittest.main()
