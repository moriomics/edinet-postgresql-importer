"""検証済み財務行をPostgreSQLの10テーブル構成へ登録する。

入力は会社情報・書類メタデータ・展開CSV、出力は財務行と完了記録。
全CSVの検証後に書類単位で確定し、失敗時はその書類の変更を戻す。
"""
from pathlib import Path
from decimal import Decimal, InvalidOperation
from datetime import date, datetime, timezone
import hashlib
import json
import re
import unicodedata

OBJECT_NAMES=('companies','documents','document_imports','document_metadata_history',
              'fd_num','fd_text','fd_dom_num','fd_dom_text','schema_migrations','xbrl_contexts')
PARSER_VERSION='4.0.0'
COMPANY_COLUMNS=('edinet_code','submitter_type','listed','consolidated','capital','fiscal_year_end',
                 'company_name','company_name_en','company_name_kana','address','industry','sec_code','corporate_number')
PUBLIC_COLUMNS=('edinet_code','company_name','fiscal_period_end','submit_date','element_id','element_name_ja',
                'context_id','relative_year','consolidated_type','period_type','unit_id','unit_name')
NUM_COLUMNS=(*PUBLIC_COLUMNS,'value_numeric','doc_id','source_file','source_row','value_text','imported_at')
TEXT_COLUMNS=(*PUBLIC_COLUMNS,'value_text','doc_id','source_file','source_row','imported_at')
REQUIRED_COLUMNS={
 'companies':(*COMPANY_COLUMNS,'updated_at'),
 'documents':('doc_id','edinet_code','filer_name','submit_date','submit_datetime','period_start','period_end',
              'doc_type_code','doc_description','source_json','imported_at','parent_doc_id','withdrawal_status',
              'disclosure_status','legal_status','metadata_updated_at','available_at','observed_at',
              'metadata_effective_at','metadata_hash','accounting_standard'),
 'document_imports':('doc_id','import_signature','fact_count','completed_at','parser_version','source_hash',
                     'context_count','context_requested','num_count','text_count'),
 'document_metadata_history':('id','doc_id','observed_at','effective_at','source_json','metadata_hash','temporal_quality'),
 'fd_num':NUM_COLUMNS,'fd_dom_num':NUM_COLUMNS,'fd_text':TEXT_COLUMNS,'fd_dom_text':TEXT_COLUMNS,
 'schema_migrations':('version','applied_at'),
 'xbrl_contexts':('doc_id','context_id','start_date','end_date','instant_date','dimensions','status','source_file','entity_identifier','entity_scheme')}


def object_names(config):
    """10テーブルの固定名を検証し、未対応の旧テーブル指定を拒否する。"""
    unknown=set(config.object_names)-set(OBJECT_NAMES)
    if unknown or any(v!=k for k,v in config.object_names.items()):
        raise ValueError('提示された10テーブルの固定名を使用してください。旧PG_TABLE_* / PG_VIEW_*設定は新しい例に合わせて更新してください。')
    return {k:k for k in OBJECT_NAMES}


def render_schema_sql(config):
    """設定されたSQLのスキーマ識別子を検証・置換し、実行用DDLを返す。"""
    import edinet_core as core
    object_names(config)
    path=config.schema_file or Path(__file__).with_name('database_schema.sql')
    script=path.read_text(encoding='utf-8-sig')
    def sub(match):
        if match[1].strip()!='schema':
            raise ValueError('旧SQL定義は使用できません。新しいdatabase_schema.sqlを指定してください。')
        return '"'+core.validate_schema_name(config.schema)+'"'
    if not script.strip():raise ValueError('SQL定義ファイルが空です。')
    return re.sub(r'\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}',sub,script)


def classify_value(unit, value):
    """単位IDでnum/textを決め、数値は厳格にDecimalへ変換する。

    単位なしは文字列、単位付きの空欄・単独ハイフンは数値NULLとして扱う。
    元表記は呼出元でvalue_textに保持し、無効値を0へ置き換えない。
    """
    # 単位IDの有無で振り分け、文字列を数値へ勝手に解釈しない。
    normalized=unicodedata.normalize('NFKC',unit or '').strip()
    if not normalized or normalized=='-':return 'text',None
    s=unicodedata.normalize('NFKC',value or '').strip()
    # 単位付きの空欄・単独ハイフンは欠測として扱い、数値0へ置換しない。
    if not s or s in {'-','‐','‑','‒','–','—','―','−'}:return 'num',None
    pattern=r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
    if ',' in s:
        if not re.fullmatch(r'[+-]?\d{1,3}(?:,\d{3})+(?:\.\d*)?(?:[eE][+-]?\d+)?',s):
            raise ValueError('数値の桁区切りが不正です。')
        s=s.replace(',','')
    if not re.fullmatch(pattern,s):raise ValueError('単位がある値を数値に変換できません。')
    try:number=Decimal(s)
    except InvalidOperation:raise ValueError('数値が不正です。') from None
    if not number.is_finite():raise ValueError('有限の数値ではありません。')
    return 'num',number


def source_state(directory):
    """CSVとXBRL補足JSONのハッシュ・ファイル属性を記録し、処理中の変更検出に使う。"""
    files=sorted(p for p in directory.rglob('*') if p.is_file() and
                 (p.suffix.lower()=='.csv' or p.name=='_xbrl_contexts.json'))
    state={}
    for path in files:
        st=path.stat();digest=hashlib.sha256()
        with path.open('rb') as f:
            for block in iter(lambda:f.read(1024*1024),b''):digest.update(block)
        state[path.relative_to(directory).as_posix()]=(digest.hexdigest(),st.st_size,st.st_mtime_ns,st.st_ctime_ns,st.st_ino)
    return state


def company_values(c):
    """会社マスタをDB列の定義順に並べたタプルへ変換する。"""
    return (c.edinet,c.submitter_type,c.listed,c.consolidated,c.capital,c.fiscal_year_end,
            c.name,c.name_en,c.name_kana,c.address,c.industry,c.sec_code,c.corporate_number)


def date_value(value):
    """ISO日付の先頭10文字を解析し、解析できなければNoneを返す。"""
    try:return date.fromisoformat(str(value or '')[:10])
    except ValueError:return None


class PostgresStore:
    """接続中のPostgreSQLで、会社・書類・財務行・完了記録を管理する。"""
    def __init__(self,config):
        import edinet_core as core
        if core.psycopg is None:raise RuntimeError('psycopgをインストールしてください。')
        self.config=config;self.schema=core.validate_schema_name(config.schema);self.names=object_names(config)
        if config.load_method not in ('copy','batch'):raise ValueError('登録方式はcopyまたはbatchです。')
        self.conn=core.psycopg.connect(host=config.host,port=config.port,dbname=config.dbname,user=config.user,
              password=config.password,sslmode=config.sslmode,connect_timeout=7,application_name='edinet_importer',
              **({'sslrootcert':config.sslrootcert} if config.sslrootcert else {}))
    @property
    def s(self):return '"'+self.schema+'"'
    def table(self,name):
        """許可済みテーブル名だけを、検証したスキーマ名と連結する。"""
        if name not in OBJECT_NAMES:raise ValueError('未対応テーブルです。')
        return self.s+'."'+name+'"'
    def close(self):self.conn.close()
    def test_info(self):
        """接続先のDB名とPostgreSQLバージョンを取得する。"""
        with self.conn.cursor() as cur:
            cur.execute('SELECT current_database(),version()');row=cur.fetchone()
        self.conn.commit();return row
    def ensure_schema(self):
        # 既存データを保つため、旧テーブルの削除・改名・所有者変更・暗黙の全件再同期は行わない。
        """10テーブルと同期処理を準備し、必須列・財務列順・型を検証する。"""
        try:
            with self.conn.cursor() as cur:
                # 同じスキーマや書類への並行操作を調整するため、トランザクション内のロックを取る。
                cur.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('edinet-schema:'+self.schema,))
                cur.execute(render_schema_sql(self.config),prepare=False)
                cur.execute('SELECT table_name,column_name,data_type FROM information_schema.columns WHERE table_schema=%s ORDER BY ordinal_position',(self.schema,))
                columns={};types={}
                for table,column,kind in cur.fetchall():
                    columns.setdefault(table,[]).append(column);types[(table,column)]=kind
                # 列の取り違えを防ぐため、既存DBの必須列と財務列の順序・型を確認する。
                for table,required in REQUIRED_COLUMNS.items():
                    missing=set(required)-set(columns.get(table,()))
                    if missing:raise ValueError(f'{table}の必須列が不足しています: '+','.join(sorted(missing)))
                for base,dom in [('fd_num','fd_dom_num'),('fd_text','fd_dom_text')]:
                    if columns[base]!=list(REQUIRED_COLUMNS[base]) or columns[dom]!=columns[base]:
                        raise ValueError(f'{base}/{dom}の列順・追加列が提示定義と一致しません。自動変更しません。')
                    for col in columns[base]:
                        expected=('numeric' if col=='value_numeric' else 'integer' if col=='source_row' else
                                  'date' if col in ('submit_date','fiscal_period_end') else
                                  'timestamp with time zone' if col=='imported_at' else 'text')
                        if types[(base,col)]!=expected or types[(dom,col)]!=expected:
                            raise ValueError(f'{base}/{dom}.{col}の型が提示定義と一致しません。')
            self.conn.commit()
        except Exception:self.conn.rollback();raise
    def _upsert_company(self,c):
        """会社の属性に差がある場合だけ、会社マスタを更新する。"""
        cols=COMPANY_COLUMNS
        with self.conn.cursor() as cur:
            cur.execute(f'INSERT INTO {self.table("companies")} AS old ('+','.join(cols)+') VALUES ('+','.join(['%s']*len(cols))+') ON CONFLICT(edinet_code) DO UPDATE SET '+
                ','.join(f'{k}=EXCLUDED.{k}' for k in cols[1:])+',updated_at=now() WHERE ('+','.join('old.'+k for k in cols[1:])+') IS DISTINCT FROM ('+','.join('EXCLUDED.'+k for k in cols[1:])+')',company_values(c))
    def sync_companies(self,companies):
        """会社マスタを一括照合し、差のある会社だけを登録して変更件数を返す。"""
        try:
            # 不要な書換えを避けるため、既存マスタを一度読み、変更がある会社だけを更新する。
            with self.conn.cursor() as cur:
                cur.execute('SELECT '+','.join(COMPANY_COLUMNS)+' FROM '+self.table('companies'))
                existing={r[0]:r for r in cur.fetchall()}
            changed=0
            for c in companies:
                if existing.get(c.edinet)!=company_values(c):self._upsert_company(c);changed+=1
            self.conn.commit();return changed
        except Exception:self.conn.rollback();raise
    def _upsert_document(self,doc,company):
        """書類情報のハッシュを照合し、変更時だけ履歴と財務行の表示属性を更新する。"""
        payload=json.dumps(doc,sort_keys=True,ensure_ascii=False,separators=(',',':'))
        digest=hashlib.sha256(payload.encode()).hexdigest();doc_id=doc['docID']
        with self.conn.cursor() as cur:
            cur.execute(f'SELECT metadata_hash FROM {self.table("documents")} WHERE doc_id=%s',(doc_id,))
            old=cur.fetchone()
            if old and old[0]==digest:return False
            raw=doc.get('submitDateTime') or ''
            try:effective=datetime.fromisoformat(raw).replace(tzinfo=timezone(__import__('datetime').timedelta(hours=9)))
            except ValueError:effective=datetime.now(timezone.utc)
            cols=('doc_id','edinet_code','filer_name','submit_date','submit_datetime','period_start','period_end',
                  'doc_type_code','doc_description','source_json','parent_doc_id','withdrawal_status','disclosure_status',
                  'legal_status','metadata_updated_at','available_at','metadata_effective_at','metadata_hash')
            values=(doc_id,company.edinet,doc.get('filerName') or company.name,date_value(raw),raw,date_value(doc.get('periodStart')),date_value(doc.get('periodEnd')),
                    doc.get('docTypeCode'),doc.get('docDescription'),payload,doc.get('parentDocID'),str(doc.get('withdrawalStatus') or '0'),str(doc.get('disclosureStatus') or '0'),
                    doc.get('legalStatus'),datetime.now(timezone.utc),effective,effective,digest)
            cur.execute(f'INSERT INTO {self.table("documents")} ('+','.join(cols)+') VALUES ('+','.join(['%s']*len(cols))+') ON CONFLICT(doc_id) DO UPDATE SET '+','.join(k+'=EXCLUDED.'+k for k in cols[1:])+',observed_at=now()',values)
            cur.execute(f'INSERT INTO {self.table("document_metadata_history")}(doc_id,effective_at,source_json,metadata_hash,temporal_quality) VALUES(%s,%s,%s,%s,%s) ON CONFLICT(doc_id,metadata_hash) DO NOTHING',
                        (doc_id,effective,payload,digest,'submission_time' if date_value(raw) else 'observed_time'))
            for table in ('fd_num','fd_text'):
                cur.execute(f'UPDATE {self.table(table)} SET company_name=%s,fiscal_period_end=%s,submit_date=%s WHERE doc_id=%s AND (company_name,fiscal_period_end,submit_date) IS DISTINCT FROM (%s,%s,%s)',
                            (values[2],values[6],values[3],doc_id,values[2],values[6],values[3]))
        return True
    def sync_document_metadata(self,doc,company):
        """財務値の取込とは独立したトランザクションで、書類情報を同期する。"""
        try:changed=self._upsert_document(doc,company);self.conn.commit();return changed
        except Exception:self.conn.rollback();raise
    def is_import_complete(self,doc_id,signature='all'):
        """完了記録・解析版・実際のnum/text件数が一致するか確認する。"""
        with self.conn.cursor() as cur:
            cur.execute(f'''SELECT import_signature,parser_version,fact_count,num_count,text_count,
             (SELECT count(*) FROM {self.table('fd_num')} f WHERE f.doc_id=i.doc_id),
             (SELECT count(*) FROM {self.table('fd_text')} f WHERE f.doc_id=i.doc_id)
             FROM {self.table('document_imports')} i WHERE doc_id=%s''',(doc_id,));row=cur.fetchone()
        self.conn.commit()
        return bool(row and signature==row[0]=='all' and row[1]==PARSER_VERSION and row[2]==row[5]+row[6] and (row[3],row[4])==(row[5],row[6]))
    def import_document_csvs(self,doc,company,csv_dir,import_mode='all',stop_event=None):
        """全CSVを一時ステージで検証し、書類単位で財務行と完了記録を確定する。

        入力CSVと任意のXBRL補足情報は、前後のハッシュ・属性も照合する。
        不正値・途中失敗・中止なら、この呼出しのDB変更をロールバックする。
        """
        import edinet_core as core
        if import_mode!='all':raise ValueError('全要素登録のみ対応します。')
        doc_id=doc.get('docID');csv_dir=Path(csv_dir)
        if not doc_id:raise ValueError('docIDがありません。')
        files=sorted(csv_dir.rglob('*.csv'))
        if not files:raise ValueError('登録するCSVがありません。')
        # 検証後のファイル差替えを検出するため、開始前のハッシュと属性を記録する。
        before=source_state(csv_dir);counts={'num':0,'text':0}
        def stopped():
            if stop_event and stop_event.is_set():raise InterruptedError('DB登録を中止しました。この書類はロールバックされます。')
        stagecols=(*PUBLIC_COLUMNS,'value_numeric','value_text','doc_id','source_file','source_row','value_kind')
        def rows():
            for path in files:
                for f in core.iter_edinet_facts(path):
                    stopped();counts[f['value_kind']]+=1
                    yield (company.edinet,doc.get('filerName') or company.name,date_value(doc.get('periodEnd')),date_value(doc.get('submitDateTime')),
                           *(f[k] for k in PUBLIC_COLUMNS[4:]),f['value_numeric'],f['value_text'],doc_id,path.relative_to(csv_dir).as_posix(),f['source_row'],f['value_kind'])
        try:
            with self.conn.cursor() as cur:
                # 同じスキーマや書類への並行操作を調整するため、トランザクション内のロックを取る。
                cur.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',(self.schema+':'+doc_id,))
                # 本テーブルの旧データを保つため、全CSVを一時テーブルへ読み込んで検証する。
                cur.execute('CREATE TEMP TABLE edinet_fact_stage (LIKE '+self.table('fd_num')+' INCLUDING DEFAULTS) ON COMMIT DROP')
                cur.execute('ALTER TABLE edinet_fact_stage ADD COLUMN value_kind TEXT')
                insert='INSERT INTO edinet_fact_stage ('+','.join(stagecols)+') VALUES ('+','.join(['%s']*len(stagecols))+')'
                if self.config.load_method=='copy':
                    with cur.copy('COPY edinet_fact_stage ('+','.join(stagecols)+') FROM STDIN') as cp:
                        for row in rows():cp.write_row(row)
                else:
                    batch=[]
                    for row in rows():
                        batch.append(row)
                        if len(batch)>=1000:cur.executemany(insert,batch);batch.clear()
                    if batch:cur.executemany(insert,batch)
                if not sum(counts.values()):raise ValueError('CSVに財務行がありません。')
                if before!=source_state(csv_dir):raise ValueError('検証中にCSV・XBRL情報が変更されました。')
                stopped()
                # 全行の検証が完了してから、対象書類の財務行と完了記録を同時に更新する。
                self._upsert_company(company);self._upsert_document(doc,company)
                for kind,cols in [('num',NUM_COLUMNS),('text',TEXT_COLUMNS)]:
                    cur.execute(f'DELETE FROM {self.table("fd_"+kind)} WHERE doc_id=%s',(doc_id,))
                    cols=cols[:-1]
                    cur.execute('INSERT INTO '+self.table('fd_'+kind)+' ('+','.join(cols)+') SELECT '+','.join(cols)+' FROM edinet_fact_stage WHERE value_kind=%s',(kind,))
                    cur.execute('SELECT count(*) FROM '+self.table('fd_'+kind)+' WHERE doc_id=%s',(doc_id,))
                    if cur.fetchone()[0]!=counts[kind]:raise ValueError('実登録件数が一致しません。')
                # XBRL補足がないIDはunresolvedとして保存し、期間を推測で作らない。
                metadata={};context_path=csv_dir/'_xbrl_contexts.json'
                if context_path.exists():metadata=json.loads(context_path.read_text(encoding='utf-8'))
                cur.execute(f'DELETE FROM {self.table("xbrl_contexts")} WHERE doc_id=%s',(doc_id,))
                cur.execute('SELECT DISTINCT context_id FROM edinet_fact_stage WHERE context_id IS NOT NULL AND context_id<>%s',('',))
                ids=[r[0] for r in cur.fetchall()]
                for cid in ids:
                    c=metadata.get('contexts',{}).get(cid,{})
                    cur.execute(f'INSERT INTO {self.table("xbrl_contexts")} VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                         (doc_id,cid,c.get('start_date'),c.get('end_date'),c.get('instant_date'),json.dumps(c.get('dimensions',[])),
                          c.get('status','unresolved'),c.get('source_file'),c.get('entity_identifier'),c.get('entity_scheme')))
                standard=metadata.get('accounting_standard')
                if standard:
                    cur.execute(f'UPDATE {self.table("documents")} SET accounting_standard=%s WHERE doc_id=%s AND accounting_standard IS DISTINCT FROM %s',(standard,doc_id,standard))
                source_hash=hashlib.sha256(json.dumps(before,sort_keys=True).encode()).hexdigest()
                cur.execute(f'''INSERT INTO {self.table('document_imports')}(doc_id,import_signature,fact_count,parser_version,source_hash,context_count,context_requested,num_count,text_count)
                 VALUES(%s,'all',%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(doc_id) DO UPDATE SET import_signature='all',
                 fact_count=EXCLUDED.fact_count,parser_version=EXCLUDED.parser_version,source_hash=EXCLUDED.source_hash,
                 context_count=EXCLUDED.context_count,context_requested=EXCLUDED.context_requested,num_count=EXCLUDED.num_count,
                 text_count=EXCLUDED.text_count,completed_at=now()''',(doc_id,sum(counts.values()),PARSER_VERSION,source_hash,len(ids),bool(metadata),counts['num'],counts['text']))
                if before!=source_state(csv_dir):raise ValueError('登録中にCSV・XBRL情報が変更されました。')
                stopped()
            self.conn.commit();return sum(counts.values())
        except Exception:self.conn.rollback();raise
    def table_counts(self):
        """定義した10テーブルそれぞれの現在の行数を返す。"""
        result={}
        with self.conn.cursor() as cur:
            for name in OBJECT_NAMES:
                cur.execute('SELECT count(*) FROM '+self.table(name));result[name]=cur.fetchone()[0]
        self.conn.commit();return result
    def rebuild_domestic_tables(self):
        """明示操作として国内法人2テーブルを元テーブルから全件再同期する。"""
        try:
            with self.conn.cursor() as cur:
                # 同じスキーマや書類への並行操作を調整するため、トランザクション内のロックを取る。
                cur.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',(self.schema+':dom-sync',))
                for base,dom in [('fd_num','fd_dom_num'),('fd_text','fd_dom_text')]:
                    cur.execute('DELETE FROM '+self.table(dom))
                    cur.execute('INSERT INTO '+self.table(dom)+' SELECT f.* FROM '+self.table(base)+' f JOIN '+self.table('companies')+" c USING(edinet_code) WHERE c.submitter_type='内国法人・組合'")
            self.conn.commit()
        except Exception:self.conn.rollback();raise
