"""Spreadsheet formula guard for editor CSV and TSV exports.

The guard is on by default everywhere: a value a spreadsheet would read as
a formula (= + - @ after leading spaces or control characters, or a leading
tab, CR or LF) is prefixed with an apostrophe. Plain numbers such as -5 or
-1.5e3 stay unchanged; a leading + always reads as a formula entry, so +7
follows +1 and stays guarded. Turning the option off leaves every value
unchanged.
"""
import unittest

from myflames import editor_session as ed


class CsvFormulaGuardTests(unittest.TestCase):
    COLUMNS = [{"name": "v"}]
    PREFIXED = ["=1+1", " =1+1", "@SUM(1)", "+1", "-cmd", "\t=1", "\rcell", "\ncell"]
    PLAIN = ["-5", "-1.5e3"]

    def rows(self, values):
        return [[v] for v in values]

    def test_guarded_values_prefixed_by_default_in_csv(self):
        text = ed.to_csv(self.COLUMNS, self.rows(self.PREFIXED))
        for value in self.PREFIXED:
            self.assertIn("'%s" % value, text)

    def test_guarded_values_prefixed_by_default_in_tsv(self):
        text = ed.to_tsv(self.COLUMNS, self.rows(self.PREFIXED))
        for value in self.PREFIXED:
            self.assertIn("'%s" % value, text)

    def test_plain_numbers_stay_unchanged(self):
        text = ed.to_csv(self.COLUMNS, self.rows(self.PLAIN))
        self.assertIn("-5\r\n", text)
        self.assertIn("-1.5e3\r\n", text)
        self.assertNotIn("'-5", text)
        self.assertNotIn("'-1.5e3", text)
        tsv_text = ed.to_tsv(self.COLUMNS, self.rows(self.PLAIN))
        self.assertIn("-5\r\n", tsv_text)
        self.assertIn("-1.5e3\r\n", tsv_text)

    def test_leading_plus_follows_the_number_rule(self):
        # Only a leading minus is part of a plain number: a spreadsheet reads
        # a leading plus as a formula entry, so +7 is prefixed like +1.
        text = ed.to_csv(self.COLUMNS, self.rows(["+7"]))
        self.assertIn("'+7", text)

    def test_export_default_guards_csv_and_tsv(self):
        result = {"columns": self.COLUMNS, "rows": [["=1+1"], ["-5"], ["\t=1"]]}
        csv_text = ed.export_result("csv", result)["content"]
        self.assertIn("'=1+1", csv_text)
        self.assertIn("'\t=1", csv_text)
        self.assertIn("-5", csv_text)
        self.assertNotIn("'-5", csv_text)
        tsv_text = ed.export_result("tsv", result)["content"]
        self.assertIn("'=1+1", tsv_text)
        self.assertIn("'\t=1", tsv_text.replace("\r\n", "\n"))

    def test_option_off_leaves_every_value_unchanged(self):
        values = self.PREFIXED + self.PLAIN + ["+7"]
        result = {"columns": self.COLUMNS, "rows": self.rows(values)}
        for fmt in ("csv", "tsv"):
            text = ed.export_result(fmt, result, options={"formula_guard": False})["content"]
            for value in values:
                self.assertNotIn("'%s" % value, text, fmt)

    def test_explicit_guard_on_matches_default(self):
        result = {"columns": self.COLUMNS, "rows": [["=1+1"]]}
        self.assertEqual(
            ed.export_result("csv", result)["content"],
            ed.export_result("csv", result, options={"formula_guard": True})["content"])


if __name__ == "__main__":
    unittest.main()
