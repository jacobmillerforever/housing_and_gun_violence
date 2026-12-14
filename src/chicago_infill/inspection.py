import json
from pathlib import Path
import duckdb
import yaml
from datetime import date
from .derive import parse_year
from .metadata import atomic_json,now
from .source_runs import active_runs, LOCK

def manifests(root,include_smoke=False):
    if include_smoke:
        raise ValueError("Smoke downloads are listed by status only")
    return active_runs(root)[0]

def parquet_files(root,m):
    files=[]
    for part in m.get('partitions',{}).values():
        files.extend(str(root/p['parquet']['path']) for p in part.get('pages',[]))
    files.extend(str(root/f['path']) for f in m.get('files',[]) if f['path'].endswith('.parquet'))
    if m.get('source')=='acs':files=[p for p in files if Path(p).name.startswith('acs-')]
    return files

def sqlstr(s):return "'"+str(s).replace("'","''")+"'"

def connection(root):
    con=duckdb.connect()
    con.execute("SET memory_limit='768MB'")
    con.execute("SET threads=3")
    con.execute("SET preserve_insertion_order=false")
    temp=root/'data/interim/.duckdb_tmp';temp.mkdir(parents=True,exist_ok=True)
    con.execute('SET temp_directory='+sqlstr(temp.as_posix()))
    all_manifests, local = active_runs(root)
    for name,m in all_manifests.items():
        files=parquet_files(root,m)
        if '_geo_supplement_' not in name:
            for extra,extra_m in all_manifests.items():
                if extra.startswith(name+'_geo_supplement_'):files+=parquet_files(root,extra_m)
        if files:
            extra=''
            if name=='universe':
                census_city="census_place_geoid='1714000'"
                municipal_city="upper(cook_municipality_name) IN ('CHICAGO','CITY OF CHICAGO')"
                census_other="coalesce(census_place_geoid,'') NOT IN ('','1714000')"
                municipal_other="upper(coalesce(cook_municipality_name,'')) NOT IN ('','CHICAGO','CITY OF CHICAGO')"
                extra=f", (({census_city} AND {municipal_other}) OR ({municipal_city} AND {census_other}) OR (triad_name='City' AND ({census_other} OR {municipal_other})) OR (coalesce(triad_name,'') NOT IN ('','City') AND ({census_city} OR {municipal_city}))) AS _geography_conflict"
            con.execute(f'CREATE VIEW "{name}" AS SELECT *{extra} FROM read_parquet({files!r},union_by_name=true,hive_partitioning=false)')
    if local:
        for derivative in local['derivatives']:
            path=root/derivative['path']
            if not path.is_file() or path.stat().st_size != derivative['bytes']:
                raise ValueError(f"Missing or changed crime derivative at {path}")
            view=derivative['name'].replace('"','""')
            con.execute(f'CREATE VIEW "{view}" AS SELECT * FROM read_parquet({sqlstr(path.as_posix())})')
    return con

def status(root):
    cfg=yaml.safe_load((root/'config/sources.yaml').read_text(encoding='utf8'))
    # Unselected attempts remain visible, including at a new acquisition root.
    # No attempt is promoted by a refresh, smoke download or status check.
    existing=manifests(root) if (root/LOCK).exists() else {}
    unselected=[]
    for path in sorted((root/'metadata/manifests').glob('*/*.json')):
        if existing.get(path.parent.name,{}).get('run') == path.stem:
            continue
        item=json.loads(path.read_bytes())
        unselected.append(dict(source=item['source'], run=item['run'], status=item['status'],
                               smoke=bool(item.get('scope',{}).get('smoke'))))
    records=[]
    for s in cfg['sources']:
        m=existing.get(s['name'],{})
        rawdir=root/m['raw_dir'] if m.get('raw_dir') else None
        rawbytes=sum(f.stat().st_size for f in rawdir.rglob('*') if f.is_file()) if rawdir and rawdir.exists() else 0
        files=parquet_files(root,m)
        if s['kind']=='acs':files=[str(root/f['path']) for f in m.get('files',[]) if f['path'].endswith('.parquet')]
        derivativebytes=sum(Path(f).stat().st_size for f in files if Path(f).exists())
        parts=m.get('partitions',{})
        rec={'dataset':s['name'],'kind':s['kind'],'status':m.get('status','manual' if s['kind']=='manual' else 'not_attempted'),'rows':m.get('rows',0),'raw_bytes':rawbytes,'parquet_bytes':derivativebytes,'path':m.get('raw_dir',''),'geography':m.get('raw_geography',s.get('geography')),'completed_partitions':[y for y,p in parts.items() if p.get('status')=='complete_for_scope'],'error':m.get('error'),'elapsed_seconds':m.get('elapsed_seconds_this_process',0)}
        records.append(rec)
        rec['nonempty_partitions']=[y for y,p in parts.items() if p.get('rows',0)>0]
        if s['kind']=='acs':
            rec['completed_partitions']=[str(r['year']) for r in m.get('releases',[]) if r['status']=='complete_for_scope']
            rec['nonempty_partitions']=[str(r['year']) for r in m.get('releases',[]) if r.get('county_rows',0)>0]
        rec['geography']={'city':'Chicago source coverage','universe':'Historical Chicago parcel candidates; includes flagged geographic conflicts','township':'City township records plus unknown townships; supplemental Chicago PIN histories linked separately','geometry':'Chicago municipality or unknown; exact spatial subset in research derivatives'}.get(rec['geography'],rec['geography'])
    registered={s['name'] for s in cfg['sources']}
    for name,m in sorted(existing.items()):
        if name in registered:continue
        raw=root/m['raw_dir'];files=parquet_files(root,m);parts=m.get('partitions',{})
        records.append({'dataset':name,'kind':'targeted_socrata','status':m['status'],'rows':m.get('rows',0),'raw_bytes':sum(p.stat().st_size for p in raw.rglob('*') if p.is_file()),'parquet_bytes':sum(Path(p).stat().st_size for p in files),'path':m['raw_dir'],'geography':m.get('raw_geography'),'completed_partitions':[y for y,p in parts.items() if p['status']=='complete_for_scope'],'nonempty_partitions':[y for y,p in parts.items() if p['rows']>0],'error':m.get('error'),'elapsed_seconds':m.get('elapsed_seconds_this_process',0)})
    atomic_json(root/'metadata/download_status.json',{'at':now(),'sources':records,'unselected':unselected})
    lines=['# Download status','',f'Generated {now()}. Counts describe stored source rows, including county raw where stated. The longitudinal requested scope is recorded per manifest (initially 2006–2025); nonempty partitions below show actual observed coverage. A zero with blocked/not_attempted is not a verified zero-row extract.','', '| Dataset | Status | Rows | Raw bytes | Parquet bytes | Nonempty partitions | Raw scope | Path |','|---|---|---:|---:|---:|---|---|---|']
    for r in records:
        row_label=f"{r['rows']:,}" if r['kind'] not in ('pdf','index','manual') else 'n/a'
        if r['kind']=='xlsx':row_label+=' cells'
        lines.append(f"| {r['dataset']} | {r['status']} | {row_label} | {r['raw_bytes']:,} | {r['parquet_bytes']:,} | {', '.join(r['nonempty_partitions'])} | {r['geography']} | {r['path']} |")
    if unselected:
        lines+=['','## Unselected retrievals','',
                'These attempts are excluded from inspection. The active runs are listed in `config/source-runs.json`.','']
        for item in unselected:
            description = 'smoke' if item['smoke'] else item['status']
            lines.append(f"- {item['source']} `{item['run']}` ({description})")
        print(f"{len(unselected)} unselected retrievals listed in metadata/download_status.json")
    lines+=['','## Access and execution limitations','']
    lines += [f"- {r['dataset']}: {r['error']}" for r in records if r['error']]
    lines+=['','Resume compatible unfinished core runs: `uv run infill download --profile core`. Supplementary: `uv run infill download --profile supplementary`. Changed revisions require explicit `--refresh` (new raw run).','',f"Stored bytes in listed extracts: {sum(r['raw_bytes']+r['parquet_bytes'] for r in records):,}. Dependencies, smoke/probe files and derived analysis outputs add storage. No paid data or services used."]
    (root/'docs').mkdir(exist_ok=True)
    (root/'docs/download_status.md').write_text('\n'.join(lines),encoding='utf8')
    for r in records:print(f"{r['dataset']:28} {r['status']:20} {r['rows']:>12,} rows {r['raw_bytes']+r['parquet_bytes']:>14,} bytes")
    return records

def inspect(root,source_names=None):
    previous={}
    if source_names:
        prior=root/'metadata/inspection.json'
        if not prior.exists():raise ValueError('Run a full inspection before refreshing selected sources')
        previous=json.loads(prior.read_text(encoding='utf8'))
    status(root)
    con=connection(root)
    available={r[0] for r in con.execute('SHOW TABLES').fetchall()}
    cfg=yaml.safe_load((root/'config/sources.yaml').read_text(encoding='utf8'))
    if source_names:
        unknown=set(source_names)-{s['name'] for s in cfg['sources']}
        if unknown:raise ValueError('Unknown inspection sources: '+', '.join(sorted(unknown)))
    results=previous.get('sources',{})
    source_manifests=manifests(root)
    for s in cfg['sources']:
        name=s['name']
        if source_names and name not in source_names:continue
        if name not in available:
            if source_names:results.pop(name,None)
            continue
        cols={r[0] for r in con.execute(f'DESCRIBE "{name}"').fetchall()}
        d={'rows':con.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]}
        manifest=source_manifests.get(name,{})
        if s['kind']=='local_csv':
            quality=manifest.get('quality',{})
            d['rows_by_source_year']=quality.get('rows_by_year')
            d['local_import_quality']=quality
            d['observation_unit']=s['observation_unit']
            d['upstream_completeness']='Not established; all selected supplied file records retained'
        requested=manifest.get('scope',{})
        if manifest.get('time_diagnostics') and 'start_year' in requested:
            before=after=future=invalid=0
            for item in manifest['time_diagnostics']:
                year=parse_year(item.get('source_year'));count=int(item['n'])
                if year is None:invalid+=count
                elif year<requested['start_year']:before+=count
                elif year>requested['end_year']:after+=count
                if year is not None and year>date.today().year:future+=count
            d['time_exclusions']={'before_requested_window':before,'after_requested_window':after,'future_source_years_after_current_calendar_year':future,'implausible_or_unknown_times_retained_separately':invalid,'raw_time_field':manifest.get('time_semantics')}
        if '_year_parsed' in cols:
            d['source_year_anomalies']=con.execute(f'SELECT count(*) FILTER(WHERE coalesce(year,\'\')<>\'\' AND _year_parsed IS NULL), count(*) FILTER(WHERE _year_parsed>{date.today().year}) FROM "{name}"').fetchone()
        if '_extract_partition' in cols:d['rows_by_partition']=con.execute(f'SELECT _extract_partition,count(*) FROM "{name}" GROUP BY 1 ORDER BY 1').fetchall()
        if s.get('time_field') in cols:
            field=s['time_field']
            expr=f'try_cast("{field}" AS DOUBLE)' if field in ('year','report_year','tax_sale_year') else f'year(try_cast("{field}" AS TIMESTAMP))'
            d['rows_by_source_year']=con.execute(f'SELECT {expr},count(*) FROM "{name}" GROUP BY 1 ORDER BY 1').fetchall()
        if '_socrata_id' in cols:d['duplicate_system_ids']=con.execute(f'SELECT count(*)-count(DISTINCT _socrata_id) FROM "{name}"').fetchone()[0]
        keys=[k for k in s.get('expected_keys',[]) if k in cols]
        d['missing_expected_keys']=[k for k in s.get('expected_keys',[]) if k not in cols]
        if keys:
            keysql=','.join('"'+k+'"' for k in keys)
            d['duplicate_key_groups']=con.execute(f'SELECT count(*) FROM (SELECT {keysql},count(*) n FROM "{name}" GROUP BY {keysql} HAVING n>1)').fetchone()[0]
            d['keys_checked']=keys
        essentials=keys+['pin','pin_list','issue_date','sale_date','date_issued','permit_status','status','char_yrblt','char_bldg_sf','char_land_sf','char_apts','census_place_geoid','lon','lat','latitude','longitude']
        extras={
            'city_permits':['permit_type','work_description','permit_condition','application_start_date','reported_cost','street_number','street_name'],
            'values':['mailed_land','mailed_bldg','mailed_tot','certified_land','certified_bldg','certified_tot','board_land','board_bldg','board_tot'],
            'sales':['sale_price','doc_no','is_mydec_date','deed_type','is_multisale','num_parcels_sale'],
            'assessor_permits':['local_permit_number','permit_number','estimated_date_of_completion','amount','municipality','work_description'],
            'city_land':['property_status','managing_organization','date_of_acquisition','date_of_disposition','land_value','valuation_date'],
            'addresses':['prop_address_full','prop_address_city_name'],
        }
        essentials+=extras.get(name,[])
        if name=='city_permits':essentials += [f for f in cols if 'fee' in f]
        if s.get('parcel_history_fallback'):essentials+=['PIN10','PIN14','PARCELTYPE']
        if name=='acs':essentials += [v+suffix for v in s['variables'] for suffix in ('E','M')]
        essential=sorted(set(essentials)&cols)
        if essential:
            expressions=','.join(f'count(*) FILTER(WHERE "{f}" IS NULL OR "{f}"=\'\')' for f in essential)
            d['missingness']=dict(zip(essential,con.execute(f'SELECT {expressions} FROM "{name}"').fetchone()))
        else:d['missingness']={}
        d['status_distributions']={f:con.execute(f'SELECT "{f}",count(*) FROM "{name}" GROUP BY 1 ORDER BY 2 DESC LIMIT 30').fetchall() for f in ('status','permit_status','permit_milestone') if f in cols}
        if name=='universe':
            d['geography_by_year']=con.execute("SELECT year,count(*) n,count(*) FILTER(WHERE coalesce(census_place_geoid,'')='') missing_census_place,count(*) FILTER(WHERE coalesce(cook_municipality_name,'')='') missing_municipality,count(*) FILTER(WHERE coalesce(lon,'')='' OR coalesce(lat,'')='') missing_coordinates FROM universe GROUP BY 1 ORDER BY try_cast(year AS DOUBLE)").fetchall()
            d['geography_conflict_rows']=con.execute('SELECT count(*) FROM universe WHERE _geography_conflict').fetchone()[0]
        if name=='acs':
            d['rows_by_source_year']=con.execute('SELECT _release_year,count(*) FROM acs GROUP BY 1 ORDER BY 1').fetchall()
            d['geography_by_release']=con.execute("SELECT _release_year,count(*),count(*) FILTER(WHERE _intersects_chicago='True') FROM acs GROUP BY 1 ORDER BY 1").fetchall()
            flags=sorted(f for f in cols if f.endswith('_is_sentinel'))
            if flags:
                expressions=','.join(f'count(*) FILTER(WHERE "{f}"=\'True\')' for f in flags)
                d['sentinel_counts']=dict(zip(flags,con.execute('SELECT '+expressions+' FROM acs').fetchone()))
            dest=root/'data/interim/research/acs_chicago.parquet';dest.parent.mkdir(parents=True,exist_ok=True)
            con.execute(f"COPY (SELECT * FROM acs WHERE _intersects_chicago='True') TO {sqlstr(dest.as_posix())} (FORMAT PARQUET,COMPRESSION ZSTD)")
            d['chicago_derivative_rows']=sum(r[2] for r in d['geography_by_release'])
            d['releases']=manifest.get('releases',[])
        if s.get('parcel_history_fallback'):
            d['parcel_type_counts']=con.execute(f'SELECT PARCELTYPE,count(*) FROM "{name}" GROUP BY 1 ORDER BY 1').fetchall()
            d['intersection_counts']=con.execute(f'SELECT _intersects_chicago,_chicago_intersection_positive_area,count(*) FROM "{name}" GROUP BY 1,2 ORDER BY 1,2').fetchall()
            d['chicago_derivative_rows']=con.execute(f'SELECT count(*) FROM "{name}" WHERE _intersects_chicago=\'True\'').fetchone()[0]
            d['identifier_diagnostics']=dict(zip(['invalid_nonempty_PIN10','invalid_nonempty_PIN14','PIN10_PIN14_prefix_disagreement'],con.execute(f"SELECT count(*) FILTER(WHERE coalesce(PIN10,'')<>'' AND NOT regexp_full_match(PIN10,'[0-9]{{10}}')), count(*) FILTER(WHERE coalesce(PIN14,'')<>'' AND NOT regexp_full_match(PIN14,'[0-9]{{14}}')), count(*) FILTER(WHERE regexp_full_match(PIN10,'[0-9]{{10}}') AND regexp_full_match(PIN14,'[0-9]{{14}}') AND PIN10<>left(PIN14,10)) FROM \"{name}\"").fetchone()))
        results[name]=d
        print(f"Inspected {name}: {d['rows']:,} source rows",flush=True)
    if source_names:available=set()
    # Preserve an all-years eligibility table; do not select only from the latest roll.
    derived=root/'data/interim/research';derived.mkdir(parents=True,exist_ok=True)
    if 'universe' in available:
        dest=derived/'chicago_eligibility.parquet'
        con.execute(f"COPY (SELECT DISTINCT pin,pin10,year,_geography_evidence,_geography_conflict,census_place_geoid,census_data_year,cook_municipality_name,cook_municipality_data_year FROM universe) TO {sqlstr(dest.as_posix())} (FORMAT PARQUET,COMPRESSION ZSTD)")
        bridge=derived/'historical_pin10_pin14_bridge.parquet'
        con.execute(f"COPY (SELECT DISTINCT pin10,pin AS pin14 FROM universe WHERE regexp_full_match(pin10,'[0-9]{{10}}') AND regexp_full_match(pin,'[0-9]{{14}}')) TO {sqlstr(bridge.as_posix())} (FORMAT PARQUET,COMPRESSION ZSTD)")
        # Build the membership hash once per distinct historical PIN, rather than
        # hashing every annual universe row for each county-table join.
        con.execute("CREATE TEMP TABLE historical_chicago_pins AS SELECT DISTINCT pin FROM universe WHERE coalesce(pin,'')<>''")
        for name,evidence in [('addresses',"upper(prop_address_city_name)='CHICAGO'"),('assessor_permits',"upper(municipality) IN ('CHICAGO','CITY OF CHICAGO')"),('scavenger',"township IN ('Hyde Park','Jefferson','Lake','Lake View','North Chicago','Rogers Park','South Chicago','West Chicago')")]:
            if name not in available:continue
            dest=derived/(name+'_chicago.parquet')
            con.execute(f"COPY (SELECT t.*, CASE WHEN {evidence} THEN 'source_situs_or_municipality' ELSE 'historical_universe_pin' END AS _chicago_selection FROM \"{name}\" t WHERE {evidence} OR EXISTS (SELECT 1 FROM historical_chicago_pins u WHERE u.pin=t._pin14)) TO {sqlstr(dest.as_posix())} (FORMAT PARQUET,COMPRESSION ZSTD)")
            results[name]['chicago_derivative_rows']=con.execute('SELECT count(*) FROM read_parquet('+sqlstr(dest.as_posix())+')').fetchone()[0]
            results[name]['derivative_eligibility_complete']=source_manifests['universe']['status']=='complete_for_scope'
            print(f"Derived {name}: {results[name]['chicago_derivative_rows']:,} Chicago rows",flush=True)
        # Situs/municipality evidence and historical eligibility are retained separately.
        for name,field in [('addresses','prop_address_city_name'),('assessor_permits','municipality')]:
            if name not in available:continue
            dest=derived/(name+'_unresolved_geography.parquet')
            con.execute(f"COPY (SELECT t.* FROM \"{name}\" t WHERE coalesce(\"{field}\",'')='' AND NOT EXISTS (SELECT 1 FROM historical_chicago_pins u WHERE u.pin=t._pin14)) TO {sqlstr(dest.as_posix())} (FORMAT PARQUET,COMPRESSION ZSTD)")
            results[name]['unresolved_geography_rows']=con.execute('SELECT count(*) FROM read_parquet('+sqlstr(dest.as_posix())+')').fetchone()[0]
    # Explicit one-to-many PIN links. Never pad PIN10 or replace a PIN with a made-up lineage.
    if 'city_permits' in available:
        dest=derived/'city_permit_pin_links.parquet'
        cols={r[0] for r in con.execute('DESCRIBE city_permits').fetchall()}
        if 'pin_list' in cols:
            con.execute(f"""COPY (
                WITH tokens AS (
                    SELECT id,permit_,pin_list,trim(unnest(regexp_split_to_array(pin_list,'[|,;]'))) AS pin_original
                    FROM city_permits WHERE coalesce(pin_list,'')<>''
                ), normalized AS (
                    SELECT *,regexp_replace(pin_original,'[-[:space:]]','','g') AS digits FROM tokens
                )
                SELECT id,permit_,pin_list,pin_original,
                    CASE WHEN regexp_full_match(digits,'[0-9]{{14}}') THEN digits END AS pin14,
                    CASE WHEN regexp_full_match(digits,'[0-9]{{10}}|[0-9]{{14}}') THEN left(digits,10) END AS pin10,
                    CASE WHEN regexp_full_match(digits,'[0-9]{{14}}') THEN 'PIN14' WHEN regexp_full_match(digits,'[0-9]{{10}}') THEN 'PIN10' ELSE 'unrecognized' END AS identifier_type
                FROM normalized
            ) TO {sqlstr(dest.as_posix())} (FORMAT PARQUET,COMPRESSION ZSTD)""")
            results['city_permits']['pin_link_types']=con.execute('SELECT identifier_type,count(*) FROM read_parquet('+sqlstr(dest.as_posix())+') GROUP BY 1').fetchall()
    examples=[('3221 W Crystal St','16022280150000','100535359'),('1122 N Christiana Ave','16024080410000','100549305'),('6316 S Evans Ave','20222060210000','100958346'),('2326 N Knox Ave','13341020310000','100710450')]
    traces=previous.get('property_traces',[])
    for address,pin,permit in ([] if source_names else examples):
        for name in ('city_permits','city_land','universe','addresses','characteristics','values','sales','assessor_permits'):
            table='trace_'+name if 'trace_'+name in available else name
            if table not in available:traces.append({'address':address,'pin':pin,'source':name,'rows':0,'link_status':'source_not_available'});continue
            cols={r[0] for r in con.execute(f'DESCRIBE "{table}"').fetchall()}
            pred=f"_pin14={sqlstr(pin)}" if '_pin14' in cols else 'false'
            if name=='city_permits':pred=f"permit_={sqlstr(permit)} OR contains(coalesce(pin_list,''),{sqlstr(pin)})"
            if name=='city_land':
                pincol=next((x for x in cols if x.lower() in ('pin','property_index_number','pin14')),None)
                if pincol:pred=f"replace(\"{pincol}\",'-','')={sqlstr(pin)}"
            dest=derived/(name+'_'+pin+'.parquet')
            con.execute(f'COPY (SELECT * FROM "{table}" WHERE {pred}) TO {sqlstr(dest.as_posix())} (FORMAT PARQUET,COMPRESSION ZSTD)')
            n=con.execute(f'SELECT count(*) FROM "{table}" WHERE {pred}').fetchone()[0]
            traces.append({'address':address,'pin':pin,'source':name,'rows':n,'link_status':'observed' if n else 'no_exact_link_observed','coverage':'all available years (includes current partial)' if table.startswith('trace_') else 'configured extraction window','path':dest.relative_to(root).as_posix()})
    refreshed=now()
    for name,d in results.items():
        if not source_names or name in source_names:d['inspected_at']=refreshed
        else:d.setdefault('inspected_at',previous['at'])
    atomic_json(root/'metadata/inspection.json',{'at':refreshed,'sources':results,'property_traces':traces})
    text=['# Data inventory','',f'Actual locally stored data inspected {now()}. See [download status](download_status.md) for extraction completeness and raw scope, and [crime data](crime_data.md) for local imports.','', '|Source|Stored rows|Duplicate key groups|Chicago derived rows|','|---|---:|---:|---:|']
    text += [f"|{n}|{d['rows']:,}|{d.get('duplicate_key_groups','n/a')}|{d.get('chicago_derivative_rows','n/a')}|" for n,d in results.items()]
    text+=['','## Four debugging properties','', '|Address|Source|Rows|Link status|','|---|---|---:|---|']
    text += [f"|{t['address']}|{t['source']}|{t['rows']}|{t['link_status']}|" for t in traces]
    text+=['','Knox has a documented subdivision complication. These exact-PIN checks do not establish predecessor/successor PIN lineage or a representative treatment sample. Full available parcel histories, including the current partial year, are saved separately as trace Parquet files. City permit traces use the four supplied permit numbers. The main longitudinal extract remains 2006 through 2025.','', 'Detailed coverage, missingness, status frequencies and key diagnostics: `metadata/inspection.json`.']
    (root/'docs/data_inventory.md').write_text('\n'.join(text),encoding='utf8')
    con.close()
    from .spatial import derive_geometry
    if not source_names:derive_geometry(root)
    elif any(n.startswith('geometry_') for n in source_names):derive_geometry(root,source_names=source_names)
    return results
