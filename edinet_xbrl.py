"""XBRL ZIPから期間・ディメンション・会計基準の補足情報を抽出する。

入力はXBRL ZIPのbytes、出力はコンテキスト辞書と一意な会計基準。
財務値はCSV由来のまま扱い、矛盾する同名コンテキストを推測で統合しない。
"""
import io
import zipfile
from pathlib import PurePosixPath
from datetime import date
from defusedxml import ElementTree as ET
X='http://www.xbrl.org/2003/instance'
D='http://xbrl.org/2006/xbrldi'

def parse_contexts(content):
    """ZIP内のPublicDocを解析し、期間・軸・会計基準の補足情報を返す。

    同一IDで内容が矛盾するコンテキストはambiguousとし、推測で補完しない。
    defusedxmlでXMLを読み、ZIPと個別インスタンスのサイズ上限を確認する。
    """
    contexts={};standards=set();ambiguous=set()
    if len(content)>256*1024*1024:raise ValueError('XBRL ZIPが大きすぎます。')
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        if len(z.infolist())>20000 or sum(i.file_size for i in z.infolist())>1024*1024*1024:
            raise ValueError('XBRL展開サイズが上限を超えています。')
        # 提出本文の補足情報だけを対象とするため、PublicDoc配下のXBRLを選ぶ。
        files=[i for i in z.infolist() if i.filename.lower().endswith('.xbrl') and 'publicdoc' in [p.lower() for p in PurePosixPath(i.filename).parts]]
        if not files:raise ValueError('PublicDocにXBRLインスタンスがありません。')
        for info in files:
            if info.file_size>100*1024*1024:raise ValueError('XBRLインスタンスが大きすぎます。')
            # 名前空間の接頭辞が変わっても軸を照合できるよう、要素ごとの名前空間を保持する。
            scopes={};stack=[];pending=[];root=None
            for event,node in ET.iterparse(io.BytesIO(z.read(info)),events=('start-ns','start','end')):
                if event=='start-ns':pending.append(node)
                elif event=='start':
                    scope=dict(stack[-1]) if stack else {};scope.update(pending);pending.clear();stack.append(scope);scopes[id(node)]=scope
                    if root is None:root=node
                else:stack.pop()
            def expand(value,node):
                ns=scopes[id(node)]
                if ':' in value:
                    prefix,local=value.split(':',1);return '{'+ns[prefix]+'}'+local if prefix in ns else value
                return '{'+ns['']+'}'+value if '' in ns else value
            for node in root.iter():
                if node.tag.rsplit('}',1)[-1]=='AccountingStandardsDEI' and node.text:standards.add(node.text.strip())
            for node in root.iter('{'+X+'}context'):
                cid=node.get('id')
                if not cid:continue
                period=node.find('{'+X+'}period')
                def dt(name):
                    value=period.findtext('{'+X+'}'+name) if period is not None else None
                    try:return date.fromisoformat(value.strip()).isoformat() if value else None
                    except ValueError:return None
                start,end,instant=dt('startDate'),dt('endDate'),dt('instant')
                dims=[]
                for member in node.iter():
                    if member.tag=='{'+D+'}explicitMember':dims.append({'axis':expand(member.get('dimension',''),member),'member':expand((member.text or '').strip(),member),'kind':'explicit'})
                    elif member.tag=='{'+D+'}typedMember':dims.append({'axis':expand(member.get('dimension',''),member),'member':''.join(ET.tostring(c,encoding='unicode') for c in member),'kind':'typed'})
                dims.sort(key=lambda d:(d['axis'],d['member']))
                entity=node.find('{'+X+'}entity/{'+X+'}identifier')
                item=dict(start_date=start,end_date=end,instant_date=instant,dimensions=dims,
                          status='exact' if instant or (start and end) else 'unresolved',source_file=info.filename,
                          entity_identifier=entity.text if entity is not None else None,entity_scheme=entity.get('scheme') if entity is not None else None)
                # 同じIDの定義が複数ファイルで食い違う場合、どちらかを採用せず曖昧状態にする。
                if cid in contexts and {k:v for k,v in contexts[cid].items() if k!='source_file'}!={k:v for k,v in item.items() if k!='source_file'}:ambiguous.add(cid)
                else:contexts[cid]=item
    for cid in ambiguous:contexts[cid]={'status':'ambiguous','dimensions':[]}
    return {'contexts':contexts,'accounting_standard':next(iter(standards)) if len(standards)==1 else None}
