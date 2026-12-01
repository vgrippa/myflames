"""Version-aware native read functions and MariaDB PREPARE expressions.

Security findings SA3b ST2 and ST4: the native read-function and grammar-word
lists depend on engine and version, and PREPARE ... FROM <expression> is a
read only when the source is a string literal or a user variable, because
MariaDB evaluates any other expression at PREPARE time.
"""
import unittest

from myflames import dbops


def kind(sql, **facts):
    return dbops.classify(sql, _use_cache=False, **facts)["kind"]


class TestHashFunctionsPerVersion(unittest.TestCase):
    # MySQL 9.6.0 moved MD5, SHA and SHA1 out of sql/item_create.cc into the
    # classic_hashing component (WL#16956, ddb866169ca, first tag mysql-9.6.0);
    # an uninstalled component name resolves to a stored function
    # (sql/parse_tree_items.cc).
    def test_md5_sha_sha1_risky_on_mysql_9_6_and_9_7(self):
        for version in ("9.6.0", "9.7.2"):
            for name in ("MD5", "SHA", "SHA1"):
                with self.subTest(version=version, name=name):
                    self.assertEqual(kind("SELECT %s('a')" % name,
                                          engine="mysql", server_version=version), "risky")

    def test_hash_functions_read_before_mysql_9_6(self):
        for version in ("5.7.44", "8.0.46", "9.5.0"):
            with self.subTest(version=version):
                self.assertEqual(kind("SELECT MD5('a'), SHA('a'), SHA1('a')",
                                      engine="mysql", server_version=version), "read")

    def test_hash_functions_read_on_mariadb(self):
        self.assertEqual(kind("SELECT MD5('a'), SHA1('a')",
                              engine="mariadb", server_version="11.4.5"), "read")

    def test_sha2_stays_native_everywhere(self):
        self.assertEqual(kind("SELECT SHA2('a', 256)", engine="mysql", server_version="9.7.2"), "read")


class TestWindowFunctionsPerVersion(unittest.TestCase):
    WINDOW = ("RANK", "LAG", "LEAD", "NTILE", "ROW_NUMBER", "CUME_DIST", "DENSE_RANK",
              "FIRST_VALUE", "LAST_VALUE", "NTH_VALUE", "PERCENT_RANK")

    def test_window_functions_risky_on_mysql_5_7(self):
        # MySQL 5.7 has no window functions (mysql-5.7.44 sql/lex.h), so an
        # unqualified RANK() can resolve to a stored function; MySQL 8.0 added
        # them (mysql-8.0.46 sql/lex.h).
        for name in self.WINDOW:
            with self.subTest(name=name):
                self.assertEqual(kind("SELECT %s() OVER (ORDER BY x) FROM t" % name,
                                      engine="mysql", server_version="5.7.44"), "risky")
                self.assertEqual(kind("SELECT %s() OVER (ORDER BY x) FROM t" % name,
                                      engine="mysql", server_version="8.4.0"), "read")

    def test_window_functions_read_on_mariadb(self):
        # MariaDB 10.11 has window functions and the OVER keyword
        # (mariadb-10.11.1 sql/lex.h, sql/item_create.cc).
        self.assertEqual(kind("SELECT RANK() OVER (ORDER BY x) FROM t",
                              engine="mariadb", server_version="10.11.1"), "read")

    def test_over_except_intersect_not_words_on_mysql_5_7(self):
        # OVER, EXCEPT and INTERSECT are keywords only from MySQL 8.0; below
        # that they name functions.
        for word in ("OVER", "EXCEPT", "INTERSECT"):
            with self.subTest(word=word):
                self.assertEqual(kind("SELECT %s(1)" % word,
                                      engine="mysql", server_version="5.7.44"), "risky")
                self.assertEqual(kind("SELECT %s(1)" % word,
                                      engine="mysql", server_version="8.4.0"), "read")

    def test_rank_and_over_read_on_mysql_8_4(self):
        self.assertEqual(kind("SELECT RANK() OVER (ORDER BY x) FROM t",
                              engine="mysql", server_version="8.4.0"), "read")


class TestUnknownFactsUseIntersection(unittest.TestCase):
    def test_unknown_facts_drop_version_specific_names(self):
        # The intersection over every supported version (MySQL 5.7+, MariaDB
        # 10.11+) excludes the hash names (absent from MySQL 9.6+) and the
        # window names (absent from MySQL 5.7).
        for sql in ("SELECT MD5('a')", "SELECT SHA1('a')", "SELECT RANK() OVER (ORDER BY x) FROM t",
                    "SELECT OVER(1)", "SELECT EXCEPT(1)", "SELECT INTERSECT(1)"):
            with self.subTest(sql=sql):
                self.assertEqual(kind(sql), "risky")

    def test_unknown_mysql_version_uses_intersection(self):
        self.assertEqual(kind("SELECT MD5('a')", engine="mysql"), "risky")
        self.assertEqual(kind("SELECT RANK() OVER (ORDER BY x) FROM t", engine="mysql"), "risky")

    def test_unknown_version_keeps_shared_names(self):
        self.assertEqual(kind("SELECT SHA2('a', 256)"), "read")
        self.assertEqual(kind("SELECT ABS(-1), CONCAT('a', 'b'), ROW_COUNT()"), "read")


class TestPrepareFromExpression(unittest.TestCase):
    def test_literal_and_user_variable_stay_read(self):
        for sql in ("PREPARE s FROM 'SELECT 1'", "PREPARE s FROM @q"):
            with self.subTest(sql=sql):
                for facts in ({}, {"engine": "mariadb", "server_version": "11.4.5"},
                              {"engine": "mysql", "server_version": "8.4.0"}):
                    with self.subTest(facts=facts):
                        self.assertEqual(kind(sql, **facts), "read")

    def test_function_and_assignment_sources_are_not_read(self):
        # MariaDB evaluates the FROM expression at PREPARE
        # (sql/sql_prepare.cc get_dynamic_sql_string).
        for sql, category in (("PREPARE s FROM GET_LOCK('x', 0)", "lock"),
                              ("PREPARE s FROM @v := 'SELECT 1'", "session"),
                              ("PREPARE s FROM RELEASE_ALL_LOCKS()", "lock")):
            with self.subTest(sql=sql):
                verdict = dbops.classify(sql, _use_cache=False, engine="mariadb", server_version="11.4.5")
                self.assertNotEqual(verdict["kind"], "read")
                self.assertEqual(verdict["category"], category)


if __name__ == "__main__":
    unittest.main()
