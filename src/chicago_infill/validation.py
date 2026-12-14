import json
import pyarrow.parquet as pq
import pyarrow as pa
from .metadata import atomic_json,digest,now
from .source_runs import active_runs

def validate(root):
    results=[];ok=True
    selected, crime = active_runs(root)
    for name,m in selected.items():
        path=root/'metadata/manifests'/name/(m['run']+'.json')
        issues=[];files=[]
        for p in m.get('partitions',{}).values():
            for page in p.get('pages',[]):
                files.extend([page['raw'],page['parquet']])
                parquet=root/page['parquet']['path']
                if parquet.exists() and pq.ParquetFile(parquet).metadata.num_rows!=page['rows']:issues.append('Parquet row count mismatch: '+page['parquet']['path'])
            if sum(x['rows'] for x in p.get('pages',[]))!=p['rows']:issues.append('Checkpoint page sum differs from partition rows')
            if p.get('status')=='complete_for_scope' and not (p['rows']==p['expected_before']==p['expected_after']):issues.append('count mismatch')
        files.extend(m.get('files',[]))
        for proof in m.get('anonymous_preflight',[]):files.extend(proof.get('files',[]))
        if m.get('partitions') and sum(x['rows'] for x in m['partitions'].values())!=m['rows']:issues.append('Manifest row sum differs from partitions')
        document_parquet=[f for f in m.get('files',[]) if f['path'].endswith('.parquet')]
        if m['source']=='acs':document_parquet=[f for f in document_parquet if f['path'].split('/')[-1].startswith('acs-')]
        if not m.get('partitions') and document_parquet and m['status']=='complete_for_scope':
            actual=sum(pq.ParquetFile(root/f['path']).metadata.num_rows for f in document_parquet if (root/f['path']).exists())
            if actual!=m['rows']:issues.append('Supplementary Parquet row count differs from manifest')
        if m.get('scope',{}).get('parcel_history_fallback') and m['status']=='complete_for_scope':
            expected=set(json.loads((root/m['raw_dir']/'features-ids.json').read_bytes())['objectIds'])
            expected_count=len(expected);remaining=set(expected);seen=0
            for f in document_parquet:
                parquet=pq.ParquetFile(root/f['path']);schema=parquet.schema_arrow
                for field in ('PIN10','PIN14','PARCELTYPE'):
                    if field not in schema.names or schema.field(field).type!=pa.string():issues.append('Parcel source field missing or not preserved as string: '+field)
                for batch in parquet.iter_batches(batch_size=10000,columns=[m['object_id_field']]):
                    for value in batch.column(0).to_pylist():
                        oid=int(value);seen+=1
                        if oid not in remaining:
                            if 'Duplicate/unexpected parcel object ID' not in issues:issues.append('Duplicate/unexpected parcel object ID')
                        else:remaining.remove(oid)
            if remaining or seen!=expected_count or expected_count!=m['rows']:issues.append('Parcel object-ID coverage mismatch')
            checks=m['arcgis_extracts'][-1]
            if not (checks['count_before']==checks['count_after']==seen):issues.append('Parcel before/after counts disagree')
            after=[f for f in m['files'] if '/features-ids-after-' in f['path']][-1]
            if set(json.loads((root/after['path']).read_bytes())['objectIds'])!=expected:issues.append('Parcel before/after object-ID sets disagree')
        for f in files:
            local=root/f['path']
            if not local.exists():issues.append('missing '+f['path'])
            elif digest(local)!=f['sha256']:issues.append('checksum '+f['path'])
        ok=ok and not issues
        results.append({'manifest':str(path.relative_to(root)),'source':m['source'],'status':m['status'],'files_checked':len(files),'issues':issues})
    research=[];declared=[]
    inspection=root/'metadata/inspection.json'
    if inspection.exists():
        inspected=json.loads(inspection.read_text(encoding='utf8'))
        for name,d in inspected['sources'].items():
            for key,suffix in [('chicago_derivative_rows','chicago'),('unresolved_geography_rows','unresolved_geography')]:
                if key in d:declared.append({'path':f'data/interim/research/{name}_{suffix}.parquet','rows':d[key]})
        declared += [{'path':t['path'],'rows':t['rows']} for t in inspected['property_traces'] if t.get('path')]
    spatial=root/'metadata/spatial_inspection.json'
    if spatial.exists():
        for d in json.loads(spatial.read_text(encoding='utf8')).values():
            if d.get('derivative'):declared.append({**d['derivative'],'rows':d['chicago_intersections']})
    for d in declared:
        path=root/d['path'];issues=[]
        if not path.exists():issues.append('missing derivative')
        else:
            if pq.ParquetFile(path).metadata.num_rows!=d['rows']:issues.append('derivative row count mismatch')
            if d.get('sha256') and digest(path)!=d['sha256']:issues.append('derivative checksum mismatch')
        ok=ok and not issues;research.append({'path':d['path'],'expected_rows':d['rows'],'issues':issues})
    from .crime import validate_crime
    # The standalone crime validator reads this alias. Never validate a different
    # batch from the one used to construct the inspection views.
    if crime is None:
        crime_result={'passed':True,'status':'not_selected','issues':[]}
    elif (not (root/'metadata/crime/latest.json').is_file()
          or json.loads((root/'metadata/crime/latest.json').read_bytes()) != crime):
        raise ValueError('Crime validation alias differs from the selected source run')
    else:
        crime_result=validate_crime(root)
    ok=ok and crime_result['passed']
    atomic_json(root/'metadata/validation.json',{'at':now(),'passed':ok,'results':results,'research_derivatives':research,'crime':crime_result})
    research_count=len({r['path'] for r in research})
    print(f'Integrity validation: {"PASS" if ok else "FAIL"}; {len(results)} retrieval manifests and {research_count} research derivatives. Partial/blocked runs remain partial/blocked.')
    return ok
