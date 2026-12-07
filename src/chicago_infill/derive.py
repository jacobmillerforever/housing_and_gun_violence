"""Minimal derivatives: all CSV source fields are strings, parsed fields are additional."""
import csv
import gzip
import io
import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
import pyarrow as pa
import pyarrow.csv as pacsv
import pyarrow.compute as pc
import pyarrow.parquet as pq
csv.field_size_limit(64*1024*1024)

def pin_parts(value):
    cleaned=re.sub(r'[\s-]','',str(value or ''))
    if re.fullmatch(r'\d{14}',cleaned):return cleaned,cleaned[:10]
    if re.fullmatch(r'\d{10}',cleaned):return None,cleaned
    return None,None

def parse_year(value):
    try:
        d=Decimal(str(value))
        return int(d) if d.is_finite() and d==int(d) and 1800<=d<=2200 else None
    except (InvalidOperation,ValueError,TypeError):return None

def read_csv(body):
    if body.lstrip().startswith((b'<',b'{',b'[')):raise ValueError('Rejected non-CSV payload')
    reader=csv.DictReader(io.StringIO(body.decode('utf-8-sig'),newline=''))
    if not reader.fieldnames or '_socrata_id' not in reader.fieldnames:raise ValueError('CSV missing required system row ID')
    rows=list(reader)
    if any(None in row for row in rows):raise ValueError('Malformed CSV row')
    return reader.fieldnames,rows

def parquet_from_csv(body,path,source,partition,raw_path):
    fields,rows=read_csv(body)
    table=rows_table(fields,rows,source,partition,raw_path)
    Path(path).parent.mkdir(parents=True,exist_ok=True)
    pq.write_table(table,path,compression='zstd')
    return rows

def rows_table(fields,rows,source,partition,raw_path,start_row=2):
    arrays={name:pa.array([r.get(name) for r in rows],type=pa.string()) for name in fields}
    arrays['_extract_partition']=pa.array([str(partition)]*len(rows),type=pa.string())
    arrays['_raw_file']=pa.array([raw_path]*len(rows),type=pa.string())
    arrays['_source_row']=pa.array(range(start_row,len(rows)+start_row),type=pa.int64())
    if 'pin' in fields:
        parts=[pin_parts(r.get('pin')) for r in rows]
        arrays['_pin14']=pa.array([p[0] for p in parts],type=pa.string())
        arrays['_pin10']=pa.array([p[1] for p in parts],type=pa.string())
    if 'year' in fields:arrays['_year_parsed']=pa.array([parse_year(r.get('year')) for r in rows],type=pa.int32())
    if source['name']=='universe':
        def membership(r):
            place=r.get('census_place_geoid');muni=(r.get('cook_municipality_name') or '').upper()
            if place=='1714000' or muni in ('CHICAGO','CITY OF CHICAGO'):return 'confirmed_spatial_chicago'
            if r.get('triad_name')=='City':return 'city_triad_missing_or_conflicting_spatial'
            return 'uncertain'
        arrays['_geography_evidence']=pa.array([membership(r) for r in rows],type=pa.string())
    return pa.table(arrays)

def parquet_from_export(raw,path,source,partition,raw_path):
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_suffix('.parquet.inprogress')
    total=0;writer=None
    try:
        with gzip.open(raw,'rt',encoding='utf-8-sig',newline='') as f:fields=next(csv.reader(f))
        if not fields or '_socrata_id' not in fields:raise ValueError('Export missing system row ID')
        reader=pacsv.open_csv(pa.input_stream(str(raw),compression='gzip'),read_options=pacsv.ReadOptions(block_size=8*1024*1024),parse_options=pacsv.ParseOptions(newlines_in_values=True),convert_options=pacsv.ConvertOptions(column_types={f:pa.string() for f in fields},strings_can_be_null=False))
        for batch in reader:
            table=pa.Table.from_batches([batch]);n=len(table)
            additions={'_extract_partition':pa.array([str(partition)]*n),'_raw_file':pa.array([raw_path]*n),'_source_row':pa.array(range(total+2,total+n+2),type=pa.int64())}
            if 'pin' in fields:
                cleaned=pc.replace_substring_regex(table['pin'],r'[\s-]','')
                additions['_pin14']=pc.if_else(pc.match_substring_regex(cleaned,r'^\d{14}$'),cleaned,None)
                additions['_pin10']=pc.if_else(pc.match_substring_regex(cleaned,r'^(\d{10}|\d{14})$'),pc.utf8_slice_codeunits(cleaned,0,10),None)
            if 'year' in fields:additions['_year_parsed']=pa.array([parse_year(v) for v in table['year'].to_pylist()],type=pa.int32())
            if source['name']=='universe' or source['name']=='trace_universe':
                yes=pc.or_(pc.equal(table['census_place_geoid'],'1714000'),pc.is_in(pc.utf8_upper(table['cook_municipality_name']),value_set=pa.array(['CHICAGO','CITY OF CHICAGO'])))
                additions['_geography_evidence']=pc.if_else(yes,'confirmed_spatial_chicago',pc.if_else(pc.equal(table['triad_name'],'City'),'city_triad_missing_or_conflicting_spatial','uncertain'))
            for k,v in additions.items():table=table.append_column(k,v)
            if writer is None:writer=pq.ParquetWriter(temporary,table.schema,compression='zstd')
            writer.write_table(table,row_group_size=25000);total+=n
        if writer is None:
            table=rows_table(fields,[],source,partition,raw_path)
            writer=pq.ParquetWriter(temporary,table.schema,compression='zstd');writer.write_table(table)
    finally:
        if writer:writer.close()
    temporary.replace(path)
    return total

def json_rows_parquet(rows,path):
    fields=sorted(set().union(*(r.keys() for r in rows))) if rows else []
    normalized={k:[None if r.get(k) is None else (json.dumps(r[k],ensure_ascii=False) if isinstance(r[k],(dict,list)) else str(r[k])) for r in rows] for k in fields}
    Path(path).parent.mkdir(parents=True,exist_ok=True)
    pq.write_table(pa.table({k:pa.array(v,type=pa.string()) for k,v in normalized.items()}),path,compression='zstd')
