"""Windows向けGUIで設定を編集し、CLIの処理を別プロセスで起動する。

入力は画面の設定と操作、出力は.env・進捗・ログ・CLIの終了状態。
GUIは日本語で表示し、設定を保存してから取得計画と実行へ進む。
"""
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog,messagebox,ttk,font as tkfont
from env_settings import read_env

ROOT=Path(__file__).resolve().parent
TABLE_ROLES={
 'companies':'会社マスタ13項目','documents':'書類情報・会計基準',
 'document_imports':'書類ごとの完了記録・件数','document_metadata_history':'書類情報の変更履歴',
 'fd_num':'全提出者の数値データ','fd_text':'全提出者の文字列データ',
 'fd_dom_num':'内国法人・組合の数値（自動同期）','fd_dom_text':'内国法人・組合の文字列（自動同期）',
 'schema_migrations':'DB構造の準備記録','xbrl_contexts':'正確な期間・ディメンション'}
FIELDS={
 'EDINET_API_KEY':('EDINET APIキー',''), 'PGHOST':('Host','localhost'),'PGPORT':('Port','5432'),
 'PGDATABASE':('Database','postgres'),'PGUSER':('User','postgres'),'PGPASSWORD':('Password',''),
 'PGSCHEMA':('Schema','edinet'),'PG_SSLMODE':('SSL','prefer'),
 'COMPANIES_CSV':('会社マスタCSV','EdinetcodeDlInfo.csv'),'EDINET_CODES':('EDINETコード（空欄でマスタ全社）',''),
 'OUTPUT_DIR':('実行記録・CSV保存先','downloaded_csvs'),'DB_SCHEMA_FILE':('DB定義SQL','database_schema.sql'),
 'PERIOD_MODE':('期間指定方法','submission'),'START_DATE':('開始日 YYYY-MM-DD','2025-01-01'),
 'END_DATE':('終了日 YYYY-MM-DD','2025-12-31'),'REQUEST_INTERVAL':('API通信間隔（秒、最小1）','3'),
 'DB_LOAD_METHOD':('DB登録方式','copy')}
FLAGS={'SAVE_CSV':('CSVファイルを保存する',False),'DATABASE_IMPORT':('PostgreSQLへ登録する',True),
       'FETCH_XBRL':('XBRLから期間・会計基準を補う',True),'INCLUDE_CORRECTIONS':('訂正報告書を含める',False),
       'ALL_PERIODS':('全期間を対象（約10年）',False),'REFRESH_LISTS':('提出書類一覧を強制更新する',False)}


def command(env_file,action):
    """GUIの操作を、保存済み設定を使うCLIの引数列へ変換する。"""
    args=[sys.executable,'-u',str(ROOT/'edinet_importer.py'),'--env-file',str(env_file),'--non-interactive']
    if action in ('plan','check','init-db','db-counts','repair-dom'):args.append('--'+action)
    elif action!='import':raise ValueError('不明な操作です。')
    return args


def write_settings(path,updates):
    """引用符とWindowsパスを保持して設定を保存し、値をコードとして実行しない。"""
    existing=read_env(path) if path.exists() else read_env(ROOT/'.env.example')
    # 設定の誤りをCLIで診断できるよう、未知のキーを黙って削除しない。
    existing.update(updates)
    for k,v in existing.items():
        if '\n' in v or '\r' in v or '\x00' in v:raise ValueError('設定値には改行・NULLを含められません。')
    text='# EDINET Financial Data DB Importer 1.0.0 / 認証情報を含みます。共有しないでください。\n'
    text+='\n'.join(k+'='+json.dumps(v,ensure_ascii=False) for k,v in existing.items())+'\n'
    temp=path.with_name(path.name+'.tmp')
    try:
        with temp.open('w',encoding='utf-8') as f:f.write(text)
        try:temp.chmod(0o600)
        except OSError:pass
        temp.replace(path)
    finally:
        if temp.exists():temp.unlink()


class App(tk.Tk):
    """設定・DB構成・ログの3タブと、CLI処理の起動・進捗・中止を管理する。"""
    def __init__(self):
        super().__init__()
        self.title('EDINET Financial Data DB Importer 1.0.0');self.geometry('1040x830');self.minsize(860,700)
        self.option_add('*Font',('Meiryo UI',10))
        for n in tkfont.names(self):tkfont.nametofont(n,root=self).configure(family='Meiryo UI')
        ttk.Style(self).configure('.',font=('Meiryo UI',10))
        # 認証情報の暗黙保存を避けるため、画面の値と保存済み設定を区別する。
        self.selected=tk.StringVar(value=str(ROOT/'.env'));self.status=tk.StringVar(value='設定を確認して保存し、取得計画から実行してください。')
        self.elapsed=tk.StringVar(value='経過 00:00:00');self.events=queue.Queue();self.busy=False;self.cancel_file=None;self.started=None
        self.values={k:tk.StringVar(value=default) for k,(_,default) in FIELDS.items()}
        self.flags={k:tk.BooleanVar(value=default) for k,(_,default) in FLAGS.items()}
        self.controls=[]
        outer=ttk.Frame(self,padding=10);outer.pack(fill='both',expand=True);outer.columnconfigure(0,weight=1);outer.rowconfigure(2,weight=1)
        top=ttk.Frame(outer);top.grid(row=0,column=0,sticky='ew');top.columnconfigure(1,weight=1)
        ttk.Label(top,text='設定ファイル').grid(row=0,column=0)
        entry=ttk.Entry(top,textvariable=self.selected);entry.grid(row=0,column=1,sticky='ew',padx=5);self.controls.append(entry)
        for label,cmd in [('参照',self.choose),('読込',self.load),('設定を保存',self.save)]:
            b=ttk.Button(top,text=label,command=cmd);b.grid(row=0,column=len(self.controls)+1,padx=2);self.controls.append(b)
        ttk.Label(outer,text='設定の保存先.envにはAPIキー・DBパスワードも保存されます。共有・配布しないでください。').grid(row=1,column=0,sticky='w',pady=5)
        self.notebook=ttk.Notebook(outer);self.notebook.grid(row=2,column=0,sticky='nsew')
        config=ttk.Frame(self.notebook,padding=10);db=ttk.Frame(self.notebook,padding=10);logs=ttk.Frame(self.notebook,padding=5)
        self.notebook.add(config,text='取得・接続設定');self.notebook.add(db,text='DB構成');self.notebook.add(logs,text='ログ')
        for col in (1,3):config.columnconfigure(col,weight=1)
        for i,(key,(label,default)) in enumerate(FIELDS.items()):
            row=i//2;col=(i%2)*2;ttk.Label(config,text=label).grid(row=row,column=col,sticky='w',padx=4,pady=4)
            choices={'PG_SSLMODE':('disable','prefer','require','verify-ca','verify-full'),'PERIOD_MODE':('submission','fiscal'),'DB_LOAD_METHOD':('copy','batch')}.get(key)
            widget=ttk.Combobox(config,textvariable=self.values[key],values=choices,width=24) if choices else ttk.Entry(config,textvariable=self.values[key],show='*' if key in ('EDINET_API_KEY','PGPASSWORD') else '',width=26)
            widget.grid(row=row,column=col+1,sticky='ew',padx=4,pady=4);self.controls.append(widget)
        start=(len(FIELDS)+1)//2
        for i,(key,(label,default)) in enumerate(FLAGS.items()):
            b=ttk.Checkbutton(config,text=label,variable=self.flags[key]);b.grid(row=start+i//2,column=(i%2)*2,columnspan=2,sticky='w',pady=4);self.controls.append(b)
        ttk.Label(config,text='submission＝提出日、fiscal＝書類の決算日。複数期間PERIODS等の詳細設定は.envを編集してください。\n正常登録済みは実件数を確認してスキップします。XBRL補足の不足だけでは洗い替えしません。\n数値・文字列の振り分け: 単位IDが空欄・ハイフンなら文字列、それ以外は数値。',wraplength=950).grid(row=start+3,column=0,columnspan=4,sticky='w',pady=8)
        db.columnconfigure(0,weight=1);db.rowconfigure(1,weight=1)
        ttk.Label(db,text='提示された10テーブルを使用します。fd_dom_*は現在の会社マスタ区分に同期する実テーブルです。',wraplength=920).grid(row=0,column=0,sticky='w')
        self.tables=ttk.Treeview(db,columns=('role',),show='tree headings',height=12);self.tables.heading('#0',text='テーブル');self.tables.heading('role',text='用途');self.tables.column('#0',width=230);self.tables.column('role',width=500)
        self.tables.grid(row=1,column=0,sticky='nsew',pady=10)
        for name,role in TABLE_ROLES.items():self.tables.insert('',tk.END,text=name,values=(role,))
        buttons=ttk.Frame(db);buttons.grid(row=2,column=0,sticky='w')
        for key,label in [('init-db','必要テーブル・同期処理を作成'),('db-counts','テーブル件数を確認'),('repair-dom','国内法人テーブルを全件再同期')]:
            b=ttk.Button(buttons,text=label,command=lambda a=key:self.run(a));b.pack(side='left',padx=3);self.controls.append(b)
        ttk.Label(db,text='既存テーブルの削除・所有者変更はしません。旧financial_facts等の自動移行は行いません。\n全件再同期は国内法人テーブルだけを作り直します。元のfd_num／fd_textは保持します。',wraplength=920).grid(row=3,column=0,sticky='w',pady=8)
        logs.columnconfigure(0,weight=1);logs.rowconfigure(0,weight=1)
        self.log=tk.Text(logs,wrap='word',state='disabled');self.log.grid(row=0,column=0,sticky='nsew')
        scroll=ttk.Scrollbar(logs,command=self.log.yview);scroll.grid(row=0,column=1,sticky='ns');self.log.configure(yscrollcommand=scroll.set)
        actionbar=ttk.Frame(outer);actionbar.grid(row=3,column=0,sticky='ew',pady=8)
        for action,label in [('plan','取得計画'),('check','接続確認'),('import','取得・DB登録開始')]:
            b=ttk.Button(actionbar,text=label,command=lambda a=action:self.run(a));b.pack(side='left',padx=3);self.controls.append(b)
        self.stop_button=ttk.Button(actionbar,text='中止',command=self.stop,state='disabled');self.stop_button.pack(side='left',padx=5)
        ttk.Label(actionbar,textvariable=self.elapsed).pack(side='right')
        self.progress=ttk.Progressbar(outer,maximum=100);self.progress.grid(row=4,column=0,sticky='ew')
        ttk.Label(outer,textvariable=self.status,wraplength=970).grid(row=5,column=0,sticky='w',pady=4)
        self.protocol('WM_DELETE_WINDOW',self.close)
        self.load(silent=True);self.after(100,self.poll)
    def choose(self):
        path=filedialog.askopenfilename(initialdir=ROOT,title='設定ファイルを選択')
        if path:self.selected.set(path);self.load()
    def load(self,silent=False):
        """選択した設定を画面へ読み込み、未設定時は設定例を表示する。"""
        try:
            path=Path(self.selected.get());values=read_env(path if path.exists() else ROOT/'.env.example')
            for key,var in self.values.items():var.set(values.get(key,FIELDS[key][1]))
            for key,var in self.flags.items():var.set(values.get(key,str(FLAGS[key][1])).lower() in ('true','yes','on','1'))
            if not silent:self.status.set('設定を読み込みました。環境変数がある場合は実行時にそちらが優先されます。')
        except Exception as e:
            if not silent:messagebox.showerror('設定読込',str(e))
    def save(self):
        """画面の値を選択した.envへ保存し、成功したかを返す。"""
        try:
            path=Path(self.selected.get()).expanduser().resolve()
            updates={k:v.get() for k,v in self.values.items()};updates.update({k:str(v.get()).lower() for k,v in self.flags.items()})
            write_settings(path,updates);self.status.set('設定を保存しました。');return True
        except Exception as e:messagebox.showerror('設定保存',str(e));return False
    def append(self,text):
        self.log.configure(state='normal');self.log.insert('end',text);self.log.see('end');self.log.configure(state='disabled')
    def run(self,action):
        """保存済み設定でCLIを別プロセス起動し、画面更新用キューへ出力を渡す。"""
        if self.busy:return
        path=Path(self.selected.get()).expanduser().resolve()
        # 認証情報を暗黙に保存せず、計画・確認・取込はいずれも保存済み設定を使う。
        if not path.is_file():messagebox.showerror('設定ファイル','先に「設定を保存」を押してください。');return
        if action=='repair-dom' and not messagebox.askyesno('国内法人の再同期','fd_dom_num／fd_dom_textを全件再同期します。大規模DBでは時間がかかります。実行しますか？'):return
        args=command(path,action)
        self.cancel_dir=tempfile.TemporaryDirectory(prefix='edinet_cancel_');self.cancel_file=Path(self.cancel_dir.name)/'cancel'
        if action=='import':args+=['--cancel-file',str(self.cancel_file),'--verbose']
        self.busy=True;self.started=time.monotonic();self.progress['value']=0;self.status.set('処理中');self.notebook.select(2)
        for widget in self.controls:widget.configure(state='disabled')
        self.stop_button.configure(state='normal' if action=='import' else 'disabled')
        self.append('\n--- '+action+' ---\n')
        # GUIを固めないため、CLIの出力読取を別スレッドで行い、画面更新はpollへ渡す。
        def worker():
            try:
                with subprocess.Popen(args,cwd=ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                    env={**os.environ,'PYTHONIOENCODING':'utf-8'},text=True,encoding='utf-8',errors='replace',creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)) as proc:
                    for line in proc.stdout:self.events.put(('log',line))
                    self.events.put(('done',proc.wait()))
            except OSError as e:self.events.put(('log',str(e)+'\n'));self.events.put(('done',1))
        threading.Thread(target=worker,daemon=True).start()
    def stop(self):
        """中止ファイルを作成し、CLIへ協調的な停止を要求する。"""
        if self.busy and self.cancel_file:self.cancel_file.touch();self.status.set('中止要求を受け付けました。通信・現在の処理の終了を待っています。');self.stop_button.configure(state='disabled')
    def poll(self):
        """キューの進捗・ログ・終了状態をGUIのスレッドで反映する。"""
        if self.busy:
            seconds=int(time.monotonic()-self.started);self.elapsed.set(f'経過 {seconds//3600:02}:{seconds//60%60:02}:{seconds%60:02}')
        for _ in range(200):
            try:kind,value=self.events.get_nowait()
            except queue.Empty:break
            if kind=='log':
                self.append(value)
                if value.startswith('進捗:'):
                    try:self.progress['value']=float(value.split(':')[1].strip().rstrip('%'))
                    except ValueError:pass
            else:
                self.busy=False
                for widget in self.controls:widget.configure(state='normal')
                self.stop_button.configure(state='disabled');self.cancel_dir.cleanup();self.cancel_file=None
                if value==0:self.progress['value']=100
                self.status.set('完了' if value==0 else '中止しました。完了済み書類は保持しています。' if value==130 else f'終了コード {value}。ログを確認してください。')
        self.after(100,self.poll)
    def close(self):
        """実行中は終了を抑止し、終了可能なときだけウィンドウを閉じる。"""
        if self.busy:messagebox.showinfo('処理中','中止を押し、終了を待ってから閉じてください。')
        else:self.destroy()


def main():
    """GUIを起動し、ウィンドウの操作を受け付ける。"""
    App().mainloop()
if __name__=='__main__':main()
