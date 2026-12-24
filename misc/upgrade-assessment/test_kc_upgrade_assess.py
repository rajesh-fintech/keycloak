import importlib.util
import pathlib
import unittest
import xml.etree.ElementTree as ET

_path = pathlib.Path(__file__).with_name("kc-upgrade-assess.py")
_spec = importlib.util.spec_from_file_location("kc_upgrade_assess", _path)
assess = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(assess)

NS = 'xmlns="http://www.liquibase.org/xml/ns/dbchangelog"'


def element(xml):
    """Parse a fragment in the Liquibase namespace, as the changelogs declare it."""
    return ET.fromstring(f"<databaseChangeLog {NS}>{xml}</databaseChangeLog>")[0]


def level(xml):
    return assess.classify(element(xml)).level


class ClassifyTest(unittest.TestCase):

    def test_nullable_column_is_additive(self):
        self.assertEqual(level('<addColumn tableName="T"><column name="C" type="INT"/></addColumn>'),
                         assess.ADDITIVE)

    def test_not_null_column_without_default_is_destructive(self):
        self.assertEqual(level('<addColumn tableName="T"><column name="C" type="INT">'
                               '<constraints nullable="false"/></column></addColumn>'), assess.DESTRUCTIVE)

    def test_not_null_column_with_default_is_additive(self):
        self.assertEqual(level('<addColumn tableName="T"><column name="C" type="INT" defaultValueNumeric="0">'
                               '<constraints nullable="false"/></column></addColumn>'), assess.ADDITIVE)

    def test_drop_and_rename_are_destructive(self):
        self.assertEqual(level('<dropColumn tableName="T" columnName="C"/>'), assess.DESTRUCTIVE)
        self.assertEqual(level('<renameColumn tableName="T" oldColumnName="A" newColumnName="B"/>'),
                         assess.DESTRUCTIVE)

    def test_unique_index_needs_review(self):
        self.assertEqual(level('<createIndex tableName="T" indexName="I" unique="true"/>'), assess.REVIEW)
        self.assertEqual(level('<createIndex tableName="T" indexName="I"/>'), assess.ADDITIVE)

    def test_unknown_change_needs_review(self):
        self.assertEqual(level('<somethingNew tableName="T"/>'), assess.REVIEW)


class NewTableTest(unittest.TestCase):

    def changeset(self, *changes):
        cs = assess.ChangeSet("id", "keycloak", "file")
        cs.changes = [assess.classify(element(c)) for c in changes]
        return cs

    def test_keys_on_new_table_are_additive_but_reference_to_existing_table_is_not(self):
        cs = self.changeset('<createTable tableName="NEW"/>',
                            '<addPrimaryKey tableName="NEW" columnNames="ID"/>',
                            '<addForeignKeyConstraint baseTableName="NEW" referencedTableName="USER_ENTITY"/>',
                            '<addForeignKeyConstraint baseTableName="NEW" referencedTableName="USER_ENTITY" '
                            'onDelete="CASCADE"/>')
        assess.relax_new_tables([cs])
        self.assertEqual([c.level for c in cs.changes],
                         [assess.ADDITIVE, assess.ADDITIVE, assess.REVIEW, assess.ADDITIVE])

    def test_key_on_existing_table_stays_under_review(self):
        cs = self.changeset('<addPrimaryKey tableName="OLD" columnNames="ID"/>')
        assess.relax_new_tables([cs])
        self.assertEqual(cs.level, assess.REVIEW)


class DbmsTest(unittest.TestCase):

    def allows(self, xml, dbms="postgresql"):
        cs = element(xml)
        return assess.applies_to(cs, dbms) and assess.preconditions_allow(cs, dbms)

    def test_changeset_attribute(self):
        self.assertFalse(self.allows('<changeSet dbms="mssql"/>'))
        self.assertTrue(self.allows('<changeSet dbms="postgresql,mysql"/>'))
        self.assertFalse(self.allows('<changeSet dbms="!postgresql"/>'))

    def test_dbms_inside_and(self):
        self.assertFalse(self.allows('<changeSet><preConditions><and><dbms type="mssql"/>'
                                     '<not><indexExists tableName="T" indexName="I"/></not></and>'
                                     '</preConditions></changeSet>'))

    def test_not_dbms(self):
        self.assertFalse(self.allows('<changeSet><preConditions><not><dbms type="postgresql"/></not>'
                                     '</preConditions></changeSet>'))
        self.assertTrue(self.allows('<changeSet><preConditions><not><dbms type="oracle"/></not>'
                                    '</preConditions></changeSet>'))

    def test_schema_precondition_is_assumed_to_pass(self):
        self.assertTrue(self.allows('<changeSet><preConditions><not><columnExists tableName="T" columnName="C"/>'
                                    '</not></preConditions></changeSet>'))


class VersionTest(unittest.TestCase):

    def test_image_tag_is_reduced_to_release(self):
        self.assertEqual(assess.tag_for("26.8.2-internal-2026111623"), "26.8.2")

    def test_bad_version_is_rejected(self):
        with self.assertRaises(SystemExit):
            assess.tag_for("latest")


if __name__ == "__main__":
    unittest.main()
