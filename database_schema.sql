-- EDINET Financial Data DB Importer 1.0.0 / supplied ten-table schema.
-- No OWNER/pg_default clause: use the connecting role's privileges and default tablespace.
CREATE SCHEMA IF NOT EXISTS {{schema}};
CREATE TABLE IF NOT EXISTS {{schema}}.companies (
 edinet_code TEXT PRIMARY KEY, submitter_type TEXT, listed TEXT, consolidated TEXT,
 capital NUMERIC, fiscal_year_end TEXT, company_name TEXT NOT NULL, company_name_en TEXT,
 company_name_kana TEXT, address TEXT, industry TEXT, sec_code TEXT, corporate_number TEXT,
 updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS {{schema}}.documents (
 doc_id TEXT PRIMARY KEY, edinet_code TEXT NOT NULL, filer_name TEXT, submit_date DATE,
 submit_datetime TEXT, period_start DATE, period_end DATE, doc_type_code TEXT, doc_description TEXT,
 source_json JSONB, imported_at TIMESTAMPTZ NOT NULL DEFAULT now(), parent_doc_id TEXT,
 withdrawal_status TEXT NOT NULL DEFAULT '0', disclosure_status TEXT NOT NULL DEFAULT '0', legal_status TEXT,
 metadata_updated_at TIMESTAMPTZ, available_at TIMESTAMPTZ, observed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 metadata_effective_at TIMESTAMPTZ, metadata_hash TEXT, accounting_standard TEXT
);
CREATE TABLE IF NOT EXISTS {{schema}}.document_imports (
 doc_id TEXT PRIMARY KEY REFERENCES {{schema}}.documents(doc_id) ON DELETE CASCADE,
 import_signature TEXT NOT NULL, fact_count BIGINT NOT NULL, completed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 parser_version TEXT NOT NULL DEFAULT '4.0.0', source_hash TEXT, context_count INTEGER NOT NULL DEFAULT 0,
 context_requested BOOLEAN NOT NULL DEFAULT false, num_count BIGINT NOT NULL DEFAULT 0, text_count BIGINT NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS {{schema}}.document_metadata_history (
 id BIGSERIAL PRIMARY KEY,
 doc_id TEXT NOT NULL REFERENCES {{schema}}.documents(doc_id) ON DELETE CASCADE,
 observed_at TIMESTAMPTZ NOT NULL DEFAULT now(), effective_at TIMESTAMPTZ NOT NULL,
 source_json JSONB NOT NULL, metadata_hash TEXT NOT NULL, temporal_quality TEXT NOT NULL,
 UNIQUE(doc_id, metadata_hash)
);
CREATE TABLE IF NOT EXISTS {{schema}}.fd_num (
 edinet_code TEXT NOT NULL, company_name TEXT, fiscal_period_end DATE, submit_date DATE,
 element_id TEXT NOT NULL, element_name_ja TEXT, context_id TEXT, relative_year TEXT,
 consolidated_type TEXT, period_type TEXT, unit_id TEXT, unit_name TEXT, value_numeric NUMERIC,
 doc_id TEXT NOT NULL REFERENCES {{schema}}.documents(doc_id) ON DELETE CASCADE,
 source_file TEXT NOT NULL, source_row INTEGER NOT NULL CHECK (source_row > 0), value_text TEXT,
 imported_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY(doc_id, source_file, source_row)
);
CREATE TABLE IF NOT EXISTS {{schema}}.fd_text (
 edinet_code TEXT NOT NULL, company_name TEXT, fiscal_period_end DATE, submit_date DATE,
 element_id TEXT NOT NULL, element_name_ja TEXT, context_id TEXT, relative_year TEXT,
 consolidated_type TEXT, period_type TEXT, unit_id TEXT, unit_name TEXT, value_text TEXT,
 doc_id TEXT NOT NULL REFERENCES {{schema}}.documents(doc_id) ON DELETE CASCADE,
 source_file TEXT NOT NULL, source_row INTEGER NOT NULL CHECK (source_row > 0),
 imported_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY(doc_id, source_file, source_row)
);
CREATE TABLE IF NOT EXISTS {{schema}}.fd_dom_num (
 edinet_code TEXT NOT NULL, company_name TEXT, fiscal_period_end DATE, submit_date DATE,
 element_id TEXT NOT NULL, element_name_ja TEXT, context_id TEXT, relative_year TEXT,
 consolidated_type TEXT, period_type TEXT, unit_id TEXT, unit_name TEXT, value_numeric NUMERIC,
 doc_id TEXT NOT NULL REFERENCES {{schema}}.documents(doc_id) ON DELETE CASCADE,
 source_file TEXT NOT NULL, source_row INTEGER NOT NULL CHECK (source_row > 0), value_text TEXT,
 imported_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY(doc_id, source_file, source_row)
);
CREATE TABLE IF NOT EXISTS {{schema}}.fd_dom_text (
 edinet_code TEXT NOT NULL, company_name TEXT, fiscal_period_end DATE, submit_date DATE,
 element_id TEXT NOT NULL, element_name_ja TEXT, context_id TEXT, relative_year TEXT,
 consolidated_type TEXT, period_type TEXT, unit_id TEXT, unit_name TEXT, value_text TEXT,
 doc_id TEXT NOT NULL REFERENCES {{schema}}.documents(doc_id) ON DELETE CASCADE,
 source_file TEXT NOT NULL, source_row INTEGER NOT NULL CHECK (source_row > 0),
 imported_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY(doc_id, source_file, source_row)
);
CREATE TABLE IF NOT EXISTS {{schema}}.schema_migrations (
 version INTEGER PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS {{schema}}.xbrl_contexts (
 doc_id TEXT NOT NULL REFERENCES {{schema}}.documents(doc_id) ON DELETE CASCADE,
 context_id TEXT NOT NULL, start_date DATE, end_date DATE, instant_date DATE,
 dimensions JSONB NOT NULL DEFAULT '[]'::jsonb, status TEXT NOT NULL, source_file TEXT,
 entity_identifier TEXT, entity_scheme TEXT, PRIMARY KEY(doc_id,context_id)
);
CREATE INDEX IF NOT EXISTS idx_documents_edinet_period ON {{schema}}.documents(edinet_code,period_end);
CREATE INDEX IF NOT EXISTS idx_financial_num_company_period ON {{schema}}.fd_num(edinet_code,fiscal_period_end);
CREATE INDEX IF NOT EXISTS idx_financial_num_element ON {{schema}}.fd_num(element_id);
CREATE INDEX IF NOT EXISTS idx_financial_text_company_period ON {{schema}}.fd_text(edinet_code,fiscal_period_end);
CREATE INDEX IF NOT EXISTS idx_financial_text_element ON {{schema}}.fd_text(element_id);
CREATE INDEX IF NOT EXISTS fd_dom_num_edinet_code_fiscal_period_end_idx ON {{schema}}.fd_dom_num(edinet_code,fiscal_period_end);
CREATE INDEX IF NOT EXISTS fd_dom_num_element_id_idx ON {{schema}}.fd_dom_num(element_id);
CREATE INDEX IF NOT EXISTS fd_dom_text_edinet_code_fiscal_period_end_idx ON {{schema}}.fd_dom_text(edinet_code,fiscal_period_end);
CREATE INDEX IF NOT EXISTS fd_dom_text_element_id_idx ON {{schema}}.fd_dom_text(element_id);

-- Statement triggers use transition tables; all synchronization is in the caller's transaction.
CREATE OR REPLACE FUNCTION {{schema}}.sync_dom_facts() RETURNS trigger
LANGUAGE plpgsql AS $fn$
DECLARE destination TEXT;
BEGIN
 PERFORM pg_advisory_xact_lock(hashtextextended(TG_TABLE_SCHEMA || ':dom-sync',0));
 destination := CASE TG_TABLE_NAME WHEN 'fd_num' THEN 'fd_dom_num' WHEN 'fd_text' THEN 'fd_dom_text' ELSE NULL END;
 IF destination IS NULL THEN RAISE EXCEPTION 'Unsupported source table: %', TG_TABLE_NAME; END IF;
 IF TG_OP = 'TRUNCATE' THEN
  EXECUTE format('TRUNCATE TABLE %I.%I',TG_TABLE_SCHEMA,destination);
  RETURN NULL;
 END IF;
 IF TG_OP IN ('DELETE','UPDATE') THEN
  EXECUTE format('DELETE FROM %I.%I d USING old_rows o WHERE (d.doc_id,d.source_file,d.source_row)=(o.doc_id,o.source_file,o.source_row)',TG_TABLE_SCHEMA,destination);
 END IF;
 IF TG_OP IN ('INSERT','UPDATE') THEN
  EXECUTE format('INSERT INTO %I.%I SELECT n.* FROM new_rows n JOIN %I.companies c ON c.edinet_code=n.edinet_code WHERE c.submitter_type=%L',TG_TABLE_SCHEMA,destination,TG_TABLE_SCHEMA,'内国法人・組合');
 END IF;
 RETURN NULL;
END $fn$;

CREATE OR REPLACE FUNCTION {{schema}}.sync_dom_companies() RETURNS trigger
LANGUAGE plpgsql AS $fn$
DECLARE keys_sql TEXT; source_name TEXT; destination TEXT;
BEGIN
 PERFORM pg_advisory_xact_lock(hashtextextended(TG_TABLE_SCHEMA || ':dom-sync',0));
 IF TG_OP = 'TRUNCATE' THEN
  EXECUTE format('TRUNCATE TABLE %I.fd_dom_num, %I.fd_dom_text',TG_TABLE_SCHEMA,TG_TABLE_SCHEMA);
  RETURN NULL;
 END IF;
 keys_sql := CASE TG_OP
  WHEN 'INSERT' THEN 'SELECT edinet_code FROM new_rows'
  WHEN 'DELETE' THEN 'SELECT edinet_code FROM old_rows'
  WHEN 'UPDATE' THEN 'SELECT edinet_code FROM new_rows UNION SELECT edinet_code FROM old_rows'
 END;
 FOREACH source_name IN ARRAY ARRAY['fd_num','fd_text'] LOOP
  destination := CASE source_name WHEN 'fd_num' THEN 'fd_dom_num' ELSE 'fd_dom_text' END;
  EXECUTE format('DELETE FROM %I.%I WHERE edinet_code IN (%s)',TG_TABLE_SCHEMA,destination,keys_sql);
  EXECUTE format('INSERT INTO %I.%I SELECT f.* FROM %I.%I f JOIN %I.companies c ON c.edinet_code=f.edinet_code WHERE c.submitter_type=%L AND f.edinet_code IN (%s)',TG_TABLE_SCHEMA,destination,TG_TABLE_SCHEMA,source_name,TG_TABLE_SCHEMA,'内国法人・組合',keys_sql);
 END LOOP;
 RETURN NULL;
END $fn$;
DROP TRIGGER IF EXISTS sync_dom_insert ON {{schema}}.companies;
CREATE TRIGGER sync_dom_insert AFTER INSERT ON {{schema}}.companies REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION {{schema}}.sync_dom_companies();
DROP TRIGGER IF EXISTS sync_dom_delete ON {{schema}}.companies;
CREATE TRIGGER sync_dom_delete AFTER DELETE ON {{schema}}.companies REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION {{schema}}.sync_dom_companies();
DROP TRIGGER IF EXISTS sync_dom_update ON {{schema}}.companies;
CREATE TRIGGER sync_dom_update AFTER UPDATE ON {{schema}}.companies REFERENCING NEW TABLE AS new_rows OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION {{schema}}.sync_dom_companies();
DROP TRIGGER IF EXISTS sync_dom_truncate ON {{schema}}.companies;
CREATE TRIGGER sync_dom_truncate AFTER TRUNCATE ON {{schema}}.companies  FOR EACH STATEMENT EXECUTE FUNCTION {{schema}}.sync_dom_companies();
DROP TRIGGER IF EXISTS sync_dom_insert ON {{schema}}.fd_num;
CREATE TRIGGER sync_dom_insert AFTER INSERT ON {{schema}}.fd_num REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION {{schema}}.sync_dom_facts();
DROP TRIGGER IF EXISTS sync_dom_delete ON {{schema}}.fd_num;
CREATE TRIGGER sync_dom_delete AFTER DELETE ON {{schema}}.fd_num REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION {{schema}}.sync_dom_facts();
DROP TRIGGER IF EXISTS sync_dom_update ON {{schema}}.fd_num;
CREATE TRIGGER sync_dom_update AFTER UPDATE ON {{schema}}.fd_num REFERENCING NEW TABLE AS new_rows OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION {{schema}}.sync_dom_facts();
DROP TRIGGER IF EXISTS sync_dom_truncate ON {{schema}}.fd_num;
CREATE TRIGGER sync_dom_truncate AFTER TRUNCATE ON {{schema}}.fd_num  FOR EACH STATEMENT EXECUTE FUNCTION {{schema}}.sync_dom_facts();
DROP TRIGGER IF EXISTS sync_dom_insert ON {{schema}}.fd_text;
CREATE TRIGGER sync_dom_insert AFTER INSERT ON {{schema}}.fd_text REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION {{schema}}.sync_dom_facts();
DROP TRIGGER IF EXISTS sync_dom_delete ON {{schema}}.fd_text;
CREATE TRIGGER sync_dom_delete AFTER DELETE ON {{schema}}.fd_text REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION {{schema}}.sync_dom_facts();
DROP TRIGGER IF EXISTS sync_dom_update ON {{schema}}.fd_text;
CREATE TRIGGER sync_dom_update AFTER UPDATE ON {{schema}}.fd_text REFERENCING NEW TABLE AS new_rows OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION {{schema}}.sync_dom_facts();
DROP TRIGGER IF EXISTS sync_dom_truncate ON {{schema}}.fd_text;
CREATE TRIGGER sync_dom_truncate AFTER TRUNCATE ON {{schema}}.fd_text  FOR EACH STATEMENT EXECUTE FUNCTION {{schema}}.sync_dom_facts();
INSERT INTO {{schema}}.schema_migrations(version) VALUES(5) ON CONFLICT DO NOTHING;
