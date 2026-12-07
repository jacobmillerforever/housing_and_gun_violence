"""Dated assessment entities, kept separate from frozen plots and human targets."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re
import sqlite3

METRICS=('tot_units','apt','bldgsf','gross_building_area','yearbuilt','stories','landsf')
PIN=re.compile(r'(?<!\d)(?:\d{2}-\d{2}-\d{3}-\d{3}-\d{4}|\d{13,14})(?!\d)')

def digest(path):
    with Path(path).open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()

def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False)
def identity(prefix,value):return prefix+hashlib.sha256(canonical(value).encode()).hexdigest()[:24]

def pin14(value):
    compact=str(value or '').strip().replace('-','')
    if compact.isdigit() and len(compact) in (13,14) and int(compact):return compact.zfill(14)
    return None

def numeric(value):
    try:
        n=Decimal(str(value).strip())
        return float(n) if n.is_finite() and n>=0 else None
    except (InvalidOperation,ValueError,TypeError):return None

def parse_members(value,key):
    """Expand only explicit within-block parcel ranges or within-PIN condo ranges."""
    known={key} if key else set();errors=[]
    if not str(value or '').strip():return sorted(known),['member_list_missing']
    for part in re.split(r'[,;\n]',str(value)):
        part=part.strip()
        if not part:continue
        match=re.fullmatch(r'(.+?)\s+(?:thru|through|to)\s+(.+)',part,re.I)
        if match:
            first=pin14(match[1]);last_text=match[2].strip();last=pin14(last_text)
            if first and re.fullmatch(r'-?\d{3}-\d{4}',last_text):last=first[:7]+last_text.replace('-','')
            if first:known.add(first)
            if last:known.add(last)
            if first and last and first[:7]==last[:7] and first[10:]==last[10:]:
                start,end=int(first[7:10]),int(last[7:10])
                if 0<=end-start<=999:
                    known.update(first[:7]+f'{n:03d}'+first[10:] for n in range(start,end+1));continue
            if first and last and first[:10]==last[:10]:
                start,end=int(first[10:]),int(last[10:])
                if 0<=end-start<=1000:
                    known.update(first[:10]+f'{n:04d}' for n in range(start,end+1));continue
            errors.append('unsupported_range:'+part);continue
        normalized=pin14(part)
        if normalized:known.add(normalized)
        else:
            tokens=PIN.findall(part);known.update(pin14(token) for token in tokens)
            if not tokens or re.sub(r'\s|&|\band\b','',PIN.sub('',part),flags=re.I):
                errors.append('unparsed_member_text:'+part)
    return sorted(known),errors

def normalize_records(raw_rows):
    records=[];by_entity=defaultdict(list);invalid=[]
    for raw in raw_rows:
        key=pin14(raw.get('keypin'));year=numeric(raw.get('year'))
        if not key or year is None or year!=int(year) or not 2010<=year<=2025:
            invalid.append(raw);continue
        year=int(year);members,errors=parse_members(raw.get('pins'),key)
        entity=identity('commercial_', [year,key])
        record=dict(record_id=raw['source_row_id'],entity_id=entity,year=year,key_pin14=key,
            member_pin14s=members,parse_errors=errors,raw_json=canonical(raw),
            source_file=raw['_source_file'],source_sha256=raw['_source_sha256'],source_row=raw['_source_row'])
        records.append(record);by_entity[entity].append(record)
    groups=[]
    for entity,items in sorted(by_entity.items()):
        variants={tuple(r['member_pin14s']) for r in items};members=sorted({p for r in items for p in r['member_pin14s']})
        raw=[json.loads(r['raw_json']) for r in items];errors=sorted({e for r in items for e in r['parse_errors']})
        group=dict(entity_id=entity,year=items[0]['year'],key_pin14=items[0]['key_pin14'],
            member_pin14s=members,member_pin10s=sorted({p[:10] for p in members}),
            member_set_id=identity('members_',members),source_record_ids=[r['record_id'] for r in items],
            record_count=len(items),membership_conflict=len(variants)>1,parse_errors=errors,
            addresses=sorted({r['address'] for r in raw if r.get('address')}),
            classes=sorted({r['class_es'] for r in raw if r.get('class_es')}),
            models=sorted({r.get('model') or r.get('sheet') for r in raw if r.get('model') or r.get('sheet')}))
        group['metrics']={};group['metric_values']={};group['metric_conflicts']=[]
        for field in METRICS:
            values=sorted({n for r in raw if (n:=numeric(r.get(field))) is not None})
            group['metric_values'][field]=values
            group['metrics'][field]=values[0] if len(values)==1 else None
            if len(values)>1:group['metric_conflicts'].append(field)
        group['grouping_usable']=not errors and len(variants)==1
        groups.append(group)
    claims=defaultdict(set)
    for group in groups:
        for pin in group['member_pin10s']:claims[(group['year'],pin)].add(group['entity_id'])
    for group in groups:
        overlap=sorted({eid for p in group['member_pin10s'] for eid in claims[(group['year'],p)] if eid!=group['entity_id']})
        group['overlapping_entity_ids']=overlap
        group['grouping_usable'] &= not overlap
    return records,groups,invalid

class CommercialSupplement:
    def __init__(self,directory,catalog_hash=None):
        self.directory=Path(directory);path=self.directory/'manifest.json'
        self.metadata=json.loads(path.read_text(encoding='utf-8'));self.checksum=digest(path)
        if not self.metadata.get('ready'):raise ValueError('Commercial supplement is incomplete')
        if catalog_hash and self.metadata['catalog_sha256']!=catalog_hash:raise ValueError('Commercial source catalog differs')
        self.db=self.directory/'app.sqlite3'
        if digest(self.db)!=self.metadata['artifacts']['app.sqlite3']:raise ValueError('Commercial app context changed')

    def apply(self,evidence):
        pid=evidence['plot']['plot_id'];mapping={}
        with sqlite3.connect('file:'+self.db.as_posix()+'?mode=ro',uri=True) as con:
            for year,payload in con.execute('SELECT year,payload FROM plot_context WHERE plot_id=? ORDER BY year',[pid]):
                mapping[year]=json.loads(payload)
        for row in evidence['years']:
            year=row['year'];context=mapping.get(year)
            row['commercial_assessor']=context or dict(year=year,status='source_unavailable_for_year' if year not in self.metadata['source_years'] else 'no_matching_dated_record',groups=[],
                explanation='Commercial records are reassessment-year observations. Missing records do not establish absent buildings or separate ownership.')
            row['commercial_assessor']['supplement_sha256']=self.checksum
        evidence['source_versions']={**evidence.get('source_versions',{}),'commercial_assessor':[dict(
            manifest=str(self.directory/'manifest.json'),sha256=self.checksum,policy=self.metadata['policy'])]}
        return evidence
