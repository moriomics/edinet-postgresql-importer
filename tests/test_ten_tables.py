"""人工データで数値・文字列の分類、XBRL補足、10テーブルの整合性を確認する。

DB結合試験はEDINET_TEST_HOSTを指定した専用テストDBに限る。
"""
import csv,io,json,os,threading,tempfile,unittest,zipfile
from dataclasses import replace
from pathlib import Path
from decimal import Decimal
from unittest.mock import patch
import edinet_core as core
from edinet_store import classify_value,NUM_COLUMNS,TEXT_COLUMNS
from test_core import csv_bytes,doc,ROWS
import test_core as fixtures
from edinet_xbrl import parse_contexts

class ValueTests(unittest.TestCase):
    def test_unit_controls_type_and_preserves_text(self):
        for unit in ('',None,' ','-','－'):
            self.assertEqual(classify_value(unit,'123'),('text',None))
        for unit in ('JPY','JPYPerShares','pure','ares','custom'):
            for value in ('－','-','—','−',' '):self.assertEqual(classify_value(unit,value),('num',None))
            self.assertEqual(classify_value(unit,'-123.50'),('num',Decimal('-123.50')))
    def test_bad_numeric_is_error(self):
        for value in ('1,00','NaN','Infinity','100円','--','ー'):
            with self.assertRaises(ValueError):classify_value('JPY',value)
    def test_decimal_no_float_rounding(self):
        self.assertEqual(classify_value('JPY','123,456,789,012,345,678.25')[1],Decimal('123456789012345678.25'))
    def test_strict_csv_columns_and_missing_id(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'a.csv'
            for raw in (csv_bytes([['']+ROWS[0][1:]]),csv_bytes([ROWS[0]+['extra']])):
                p.write_bytes(raw)
                with self.assertRaises(ValueError):list(core.iter_edinet_facts(p))
    def test_xbrl_period_dimension_and_accounting_standard(self):
        xml='''<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:xbrldi="http://xbrl.org/2006/xbrldi" xmlns:t="urn:test"><t:AccountingStandardsDEI>IFRS</t:AccountingStandardsDEI><xbrli:context id="CurrentYearDuration"><xbrli:entity><xbrli:identifier scheme="urn:edinet">E00942</xbrli:identifier></xbrli:entity><xbrli:period><xbrli:startDate>2024-04-01</xbrli:startDate><xbrli:endDate>2025-03-31</xbrli:endDate></xbrli:period><xbrli:scenario><xbrldi:explicitMember dimension="t:Axis">t:Member</xbrldi:explicitMember></xbrli:scenario></xbrli:context></xbrli:xbrl>'''
        b=io.BytesIO()
        with zipfile.ZipFile(b,'w') as z:z.writestr('XBRL/PublicDoc/report.xbrl',xml)
        data=parse_contexts(b.getvalue());c=data['contexts']['CurrentYearDuration']
        self.assertEqual(data['accounting_standard'],'IFRS');self.assertEqual(c['start_date'],'2024-04-01')
        self.assertEqual(c['dimensions'][0]['axis'],'{urn:test}Axis')
    def test_xbrl_entity_expansion_rejected(self):
        b=io.BytesIO()
        with zipfile.ZipFile(b,'w') as z:z.writestr('PublicDoc/a.xbrl','<!DOCTYPE x [<!ENTITY e "secret">]><x>&e;</x>')
        with self.assertRaises(Exception):parse_contexts(b.getvalue())

@unittest.skipUnless(os.environ.get('EDINET_TEST_HOST'),'EDINET_TEST_HOST is not set')
class TenTableDatabaseTests(unittest.TestCase):
    setUp=fixtures.PostgresIntegrationTests.setUp
    tearDown=fixtures.PostgresIntegrationTests.tearDown
    query_one=fixtures.PostgresIntegrationTests.query_one
    def domestic(self):return replace(self.company,submitter_type='内国法人・組合',capital=Decimal('1491'),consolidated='有',fiscal_year_end='5月31日',name_en='Test',name_kana='テスト',address='東京',corporate_number='0012345678901')
    def execute(self,sql,args=()):
        with self.store.conn.cursor() as cur:cur.execute(sql,args)
        self.store.conn.commit()
    def count(self,name):return self.query_one(f'SELECT count(*) FROM {self.store.s}.{name}')[0]
    def seed(self):
        rows=[ROWS[0],['x:text','文章','c','当期','連結','期間','－','－','123'],['x:nil','空欄','c','当期','連結','期間','JPYPerShares','円','－']]
        (self.path/'facts.csv').write_bytes(csv_bytes(rows))
        self.store.import_document_csvs(doc(),self.domestic(),self.path)
    def test_exact_ten_tables_columns_types_and_triggers(self):
        self.assertEqual(set(self.store.table_counts()),set(core.OBJECT_NAMES))
        self.assertEqual(self.query_one(f"SELECT count(*) FROM information_schema.tables WHERE table_schema='{self.config.schema}' AND table_type='BASE TABLE'")[0],10)
        self.assertEqual(self.query_one(f"SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='{self.config.schema}' AND NOT t.tgisinternal")[0],12)
        for name,cols in [('fd_num',NUM_COLUMNS),('fd_dom_num',NUM_COLUMNS),('fd_text',TEXT_COLUMNS),('fd_dom_text',TEXT_COLUMNS)]:
            with self.store.conn.cursor() as cur:
                cur.execute('SELECT column_name FROM information_schema.columns WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position',(self.config.schema,name))
                self.assertEqual(tuple(r[0] for r in cur.fetchall()),cols)
    def test_split_and_domestic_copy(self):
        self.seed()
        self.assertEqual([self.count(n) for n in ('fd_num','fd_text','fd_dom_num','fd_dom_text')],[2,1,2,1])
        self.assertEqual(self.query_one(f"SELECT value_numeric,value_text FROM {self.store.s}.fd_num WHERE element_id='x:nil'"),(None,'－'))
        self.assertEqual(self.query_one(f'SELECT capital,fiscal_year_end,corporate_number FROM {self.store.s}.companies'),(Decimal('1491'),'5月31日','0012345678901'))
        self.assertEqual(self.query_one(f'SELECT fact_count,num_count,text_count,parser_version FROM {self.store.s}.document_imports'),(3,2,1,'4.0.0'))
    def test_company_type_change_delete_insert_and_truncate(self):
        self.seed()
        self.execute(f"UPDATE {self.store.s}.companies SET submitter_type='外国法人' WHERE edinet_code='E00942'")
        self.assertEqual((self.count('fd_dom_num'),self.count('fd_num')),(0,2))
        self.execute(f"UPDATE {self.store.s}.companies SET submitter_type='内国法人・組合'")
        self.assertEqual(self.count('fd_dom_text'),1)
        self.execute(f'DELETE FROM {self.store.s}.companies');self.assertEqual(self.count('fd_dom_num'),0)
        self.store.sync_companies([self.domestic()]);self.assertEqual(self.count('fd_dom_num'),2)
        self.execute(f'TRUNCATE {self.store.s}.companies');self.assertEqual(self.count('fd_dom_text'),0);self.assertEqual(self.count('fd_num'),2)
    def test_fact_update_key_change_delete_truncate(self):
        self.seed()
        self.execute(f"UPDATE {self.store.s}.fd_num SET source_row=source_row+100,value_numeric=5")
        self.assertEqual(self.query_one(f'SELECT min(source_row),min(value_numeric) FROM {self.store.s}.fd_dom_num'),(102,Decimal('5')))
        self.execute(f"DELETE FROM {self.store.s}.fd_num WHERE element_id='x:nil'");self.assertEqual(self.count('fd_dom_num'),1)
        self.execute(f'TRUNCATE {self.store.s}.fd_num');self.assertEqual(self.count('fd_dom_num'),0);self.assertEqual(self.count('fd_dom_text'),1)
    def test_large_statement_insert_and_update(self):
        (self.path/'facts.csv').write_bytes(csv_bytes([ROWS[0]]*1200))
        self.store.import_document_csvs(doc(),self.domestic(),self.path)
        self.assertEqual(self.count('fd_dom_num'),1200)
        self.execute(f"UPDATE {self.store.s}.fd_num SET value_numeric=0")
        self.assertEqual(self.query_one(f'SELECT count(*) FROM {self.store.s}.fd_dom_num WHERE value_numeric=0')[0],1200)
    def test_late_bad_numeric_preserves_previous_data_and_receipt(self):
        self.seed();before=self.query_one(f'SELECT completed_at FROM {self.store.s}.document_imports');self.store.conn.commit()
        (self.path/'a.csv').write_bytes(csv_bytes([ROWS[0]]*1200))
        invalid=ROWS[0].copy();invalid[-1]='bad'
        (self.path/'z.csv').write_bytes(csv_bytes([invalid]))
        with self.assertRaises(ValueError):self.store.import_document_csvs(doc(),self.domestic(),self.path)
        self.assertEqual([self.count(n) for n in ('fd_num','fd_text','fd_dom_num','fd_dom_text')],[2,1,2,1])
        self.assertEqual(self.query_one(f'SELECT completed_at FROM {self.store.s}.document_imports'),before)
    def test_failure_in_second_table_rolls_back_first_and_domestic(self):
        self.seed();self.store.conn.commit()
        self.execute(f"CREATE FUNCTION {self.store.s}.reject_text() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'test failure'; END $$; CREATE TRIGGER reject_text BEFORE INSERT ON {self.store.s}.fd_text FOR EACH STATEMENT EXECUTE FUNCTION {self.store.s}.reject_text()")
        with self.assertRaises(Exception):self.store.import_document_csvs(doc(),self.domestic(),self.path)
        self.assertEqual([self.count(n) for n in ('fd_num','fd_text','fd_dom_num','fd_dom_text')],[2,1,2,1])
    def test_copy_and_batch_equivalent(self):
        self.seed();before=self.query_one(f'SELECT array_agg(value_text ORDER BY source_row) FROM {self.store.s}.fd_num');self.store.conn.commit()
        self.store.config=replace(self.config,load_method='batch')
        self.store.import_document_csvs(doc(),self.domestic(),self.path)
        self.assertEqual(self.query_one(f'SELECT array_agg(value_text ORDER BY source_row) FROM {self.store.s}.fd_num'),before)
    def test_actual_count_split_mismatch_detected(self):
        self.seed();self.assertTrue(self.store.is_import_complete('S1000001'))
        self.execute(f"UPDATE {self.store.s}.document_imports SET num_count=1,text_count=2")
        self.assertFalse(self.store.is_import_complete('S1000001'))
    def test_metadata_update_and_unchanged_row(self):
        self.seed();before=self.query_one(f'SELECT xmin::text FROM {self.store.s}.documents');self.store.conn.commit()
        self.store.sync_document_metadata(doc(),self.domestic())
        self.assertEqual(self.query_one(f'SELECT xmin::text FROM {self.store.s}.documents'),before);self.store.conn.commit()
        self.store.sync_document_metadata(doc(filerName='変更名'),self.domestic())
        self.assertEqual(self.query_one(f'SELECT min(company_name) FROM {self.store.s}.fd_dom_num'),('変更名',))
        self.assertEqual(self.count('document_metadata_history'),2)
    def test_contexts_and_accounting_standard(self):
        metadata={'accounting_standard':'IFRS','contexts':{'CurrentYearDuration':{'start_date':'2024-04-01','end_date':'2025-03-31','dimensions':[],'status':'exact'}}}
        (self.path/'_xbrl_contexts.json').write_text(json.dumps(metadata))
        self.store.import_document_csvs(doc(),self.domestic(),self.path)
        self.assertEqual(self.query_one(f'SELECT accounting_standard FROM {self.store.s}.documents'),('IFRS',))
        self.assertEqual(self.query_one(f"SELECT status,start_date::text FROM {self.store.s}.xbrl_contexts WHERE context_id='CurrentYearDuration'"),('exact','2024-04-01'))
    def test_setup_is_repeatable_and_does_not_rewrite_financial_rows(self):
        self.seed();before=self.query_one(f'SELECT xmin::text FROM {self.store.s}.fd_num LIMIT 1');self.store.conn.commit()
        self.store.ensure_schema();self.store.ensure_schema()
        self.assertEqual(self.query_one(f'SELECT xmin::text FROM {self.store.s}.fd_num LIMIT 1'),before)
    def test_type_mismatch_aborts_setup_without_deleting_data(self):
        self.seed();self.execute(f'ALTER TABLE {self.store.s}.fd_dom_num ALTER COLUMN value_numeric TYPE TEXT')
        with self.assertRaises(ValueError):self.store.ensure_schema()
        self.assertEqual(self.count('fd_num'),2)
    def test_explicit_domestic_repair_preserves_base(self):
        self.seed();self.execute(f'DELETE FROM {self.store.s}.fd_dom_text')
        self.assertEqual(self.count('fd_dom_text'),0)
        self.store.rebuild_domestic_tables();self.assertEqual(self.count('fd_dom_text'),1);self.assertEqual(self.count('fd_text'),1)
    def test_delete_document_cascades_and_no_other_documents_lost(self):
        self.seed();self.store.import_document_csvs(doc('S1000002'),self.domestic(),self.path)
        self.execute(f"DELETE FROM {self.store.s}.documents WHERE doc_id='S1000001'")
        self.assertEqual(self.count('fd_num'),2);self.assertEqual(self.count('fd_dom_text'),1)
