"""Conservative same-page parameter-count consistency check; no model calls."""
import re


def chinese_integer(text):
    if re.fullmatch(r'\d+(?:\.\d+)?',text):return float(text)
    digits=dict(zip('零〇一二三四五六七八九', [0,0,1,2,3,4,5,6,7,8,9]));digits['两']=2
    units={'十':10,'百':100,'千':1000}
    if not text or any(c not in digits and c not in units for c in text):return None
    if not any(c in units for c in text):return int(''.join(str(digits[c]) for c in text))
    total=current=0
    for c in text:
        if c in digits:current=digits[c]
        else:total+=(current or 1)*units[c];current=0
    return total+current


def parameter_mismatches(delivery):
    findings=[]
    for page in delivery['slides']:
        for block in page['blocks']:
            for m in re.finditer(r'([A-Za-z][A-Za-z0-9_-]*)\s*([零〇一二三四五六七八九两十百千\d.]+)\s*(亿|万)\s*(?:个)?参数',block['text']):
                entity,num,unit=m.groups(); value=chinese_integer(num)
                if value is None:continue
                value*=1e8 if unit=='亿' else 1e4
                matches=[]
                for other in page['blocks']:
                    if other['block_id']==block['block_id']:continue
                    for e in re.finditer(r'(?<![A-Za-z0-9])'+re.escape(entity)+r'[-\s]*(\d+(?:\.\d+)?)\s*([BMT])\b',other['text']):
                        scaled=float(e.group(1))*{'B':1e9,'M':1e6,'T':1e12}[e.group(2)]
                        matches.append((scaled,other,e.group()))
                # Multiple model sizes sharing a name are ambiguous, so do not flag.
                values={v for v,_,_ in matches}
                if len(values)!=1 or value in values:continue
                expected,other,label=matches[0]
                key=(page['page'],entity,value,expected)
                if any(f['_key']==key for f in findings):continue
                findings.append({'_key':key,'id':f'N{len(findings)+1}','status':'error','detector':'deterministic_parameter_units',
                    'claim_relation':m.group(), 'source_relation':label,
                    'reason':f'同页同名模型参数量不一致：{m.group()}={value:g}，{label}={expected:g}。',
                    'calculation':f'{num}×{1e8 if unit=="亿" else 1e4:g}={value:g}; {label}={expected:g}',
                    'original_blocks':[other,block],'evidence_ids':[],'evidence':[]})
    for f in findings:del f['_key']
    return findings
