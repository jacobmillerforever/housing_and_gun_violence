"""Socrata downloader with immutable pages and query/revision-bound checkpoints."""
import gzip
import json
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from .metadata import now, atomic_json, fingerprint, file_info, digest
from .http import Client, AccessError
from .derive import read_csv, parquet_from_csv, parquet_from_export

def quote(s):return "'"+str(s).replace("'","''")+"'"

def geography(source,fields):
    if source.get('where_override'):return source['where_override']
    mode=source['geography']
    if mode=='universe':
        return "(triad_name='City' OR census_place_geoid='1714000' OR upper(cook_municipality_name) in ('CHICAGO','CITY OF CHICAGO') OR triad_name IS NULL)"
    if mode=='township':return "(township_code in ('70','71','72','73','74','75','76','77') OR township_code IS NULL)"
    if mode=='geometry' and 'municipality' in fields:return "(upper(municipality)='CHICAGO' OR municipality IS NULL)"
    return '1=1'

def partitions(source,start,end,fields,smoke=False):
    geo=geography(source,fields)
    field=source.get('time_field')
    if not field:return [('snapshot',geo)]
    numeric=field in ('year','report_year','tax_sale_year')
    years=[end] if smoke else range(start,end+1)
    parts=[]
    for year in years:
        pred=f'{field}={year}' if numeric else f"{field}>='{year}-01-01T00:00:00' AND {field}<'{year+1}-01-01T00:00:00'"
        parts.append((str(year),f'({geo}) AND ({pred})'))
    # Preserve undated and implausible time records, separately from the longitudinal scope.
    bad=f'{field} IS NULL'
    if numeric:bad+=f' OR {field}<1800 OR {field}>2200 OR {field}!=floor({field})'
    else:bad+=f" OR {field}<'1800-01-01T00:00:00' OR {field}>='2201-01-01T00:00:00'"
    if not smoke:parts.append(('invalid_or_unknown_time',f'({geo}) AND ({bad})'))
    return parts

def revision(meta):
    return {k:meta.get(k) for k in ('rowsUpdatedAt','viewLastModified','publicationDate')}

def resolve(client,source,rawdir):
    endpoint=f"https://{source['domain']}/api/views/{source['id']}.json"
    r,meta=client.json(endpoint)
    (rawdir/'schema.json').write_bytes(r.content)
    if not meta.get('columns'):
        # Old catalogue IDs sometimes identify maps, not their underlying tables.
        underlying=meta.get('modifyingViewUid')
        vifs=meta.get('displayFormat',{}).get('visualizationCanvasMetadata',{}).get('vifs',[])
        for vif in vifs:
            for series in vif.get('series',[]):underlying=series.get('dataSource',{}).get('datasetUid',underlying)
        if not underlying:raise AccessError('No tabular fields or resolvable underlying dataset')
        r,meta=client.json(f"https://{source['domain']}/api/views/{underlying}.json")
        (rawdir/'underlying_schema.json').write_bytes(r.content)
    if not meta.get('columns'):raise AccessError('Underlying dataset has no fields')
    return meta

class Socrata:
    def __init__(self,root,source,start,end,refresh=False,smoke=False,page_size=25000,client=None,streaming=True):
        self.root=Path(root);self.source=source;self.start=start;self.end=end
        self.refresh=refresh;self.smoke=smoke;self.page_size=page_size
        self.client=client or Client()
        self.streaming=streaming
        self.parallel_years=source.get('time_field')=='year' and not smoke and streaming
        self.lock=threading.RLock()
        self.name=source['name'];self.started=time.monotonic()
        self.scope={'start_year':start,'end_year':end,'source':source,'smoke':smoke,'page_size':page_size,'pipeline_version':3}
        self.key=fingerprint(self.scope)
        self.checkpoint=self.root/'metadata/checkpoints'/f'{self.name}-{self.key}.json'

    def save(self):
        with self.lock:
            self.m['updated_at']=now();self.m['elapsed_seconds_this_process']=round(time.monotonic()-self.started,2)
            atomic_json(self.manifest,self.m)
            atomic_json(self.checkpoint,{'manifest':self.manifest.relative_to(self.root).as_posix()})

    def count(self,where):
        params={'$select':'count(*) as n','$where':where}
        response,j=self.client.json(self.endpoint+'.json',params)
        if not isinstance(j,list) or len(j)!=1 or 'n' not in j[0]:raise AccessError('Invalid count response')
        self.m.setdefault('count_checks',[]).append({'query':params,'at':now(),'response':response.content.decode('utf8'),'count':int(j[0]['n'])})
        return int(j[0]['n'])

    def run(self):
        if self.checkpoint.exists() and not self.refresh:
            cp=json.loads(self.checkpoint.read_text(encoding='utf8'))
            self.manifest=self.root/cp['manifest'];self.m=json.loads(self.manifest.read_text(encoding='utf8'))
            if self.m['status']=='complete_for_scope':return self.m
            if 'metadata_endpoint' not in self.m:
                # A failed initial metadata request has no resumable data/revision yet.
                # Preserve its failed run and retry discovery in a separate run.
                self.refresh=True
                return self.run()
            self.rawdir=self.root/self.m['raw_dir']
            _,meta=self.client.json(self.m['metadata_endpoint'])
            if revision(meta)!=self.m['revision_before']:
                self.m['error']='Source revision changed; use --refresh to start a separate run.';self.m['status']='partial';self.save();return self.m
        else:
            run=now().replace(':','').replace('+','').replace('.','')+'-'+self.key[:6]
            self.rawdir=self.root/'data/raw'/self.name/run;self.rawdir.mkdir(parents=True)
            self.manifest=self.root/'metadata/manifests'/self.name/(run+'.json')
            self.m={'source':self.name,'source_id':self.source.get('id'),'run':run,'scope':self.scope,'status':'partial','started_at':now(),'raw_dir':self.rawdir.relative_to(self.root).as_posix(),'partitions':{},'files':[],'rows':0,'raw_geography':self.source['geography']}
            self.save()
            meta=resolve(self.client,self.source,self.rawdir)
            self.m['resolved_id']=meta['id'];self.m['metadata_endpoint']=f"https://{self.source['domain']}/api/views/{meta['id']}.json"
            self.m['revision_before']=revision(meta)
            self.m['schema_columns']=[{'name':c['fieldName'],'type':c['dataTypeName'],'description':c.get('description')} for c in meta['columns']]
            self.m['source_description']=meta.get('description')
            self.save()
        self.endpoint=f"https://{self.source['domain']}/resource/{meta['id']}"
        fields=[c['fieldName'] for c in meta['columns']]
        self.m['geographic_predicate']=geography(self.source,fields)
        if self.source['geography']=='geometry' and 'municipality' not in fields:self.m['raw_geography']='county; Chicago spatial derivative required'
        elif self.source['geography']=='county':self.m['raw_geography']='Cook County; Chicago subset in research derivatives'
        self.m['endpoint']=self.endpoint+'.csv'
        if not (self.rawdir/'sample.json').exists():
            r,j=self.client.json(self.endpoint+'.json',{'$limit':3})
            if not isinstance(j,list):raise AccessError('Invalid sample')
            (self.rawdir/'sample.json').write_bytes(r.content)
        if not self.m.get('time_diagnostics') and self.source.get('time_field'):
            field=self.source['time_field'];geo=geography(self.source,fields)
            # Server GROUP BY retains all observed years, including current partial/future/invalid years.
            expr=field if field in ('year','report_year','tax_sale_year') else f'date_extract_y({field})'
            r,coverage=self.client.json(self.endpoint+'.json',{'$select':f'{expr} as source_year,count(*) as n','$where':geo,'$group':expr,'$order':expr,'$limit':10000})
            (self.rawdir/'coverage.json').write_bytes(r.content)
            self.m['time_diagnostics']=coverage
            self.m['time_semantics']=field
            self.save()
        for path in self.rawdir.glob('*.json'):
            info=file_info(path,self.root)
            if not any(f['path']==info['path'] for f in self.m['files']):self.m['files'].append(info)
        dictionary=self.root/'metadata/schemas'/self.name/(self.m['run']+'.json')
        atomic_json(dictionary,{'source_id':meta['id'],'revision':revision(meta),'columns':self.m['schema_columns'],'metadata':meta.get('metadata'),'description':meta.get('description')})
        self.save()
        parts=partitions(self.source,self.start,self.end,fields,self.smoke)
        self.m.setdefault('count_checks',[])
        if self.parallel_years:
            # Disjoint annual streams; a global network semaphore caps all HTTP at three.
            for label,where in parts:self.m['partitions'].setdefault(label,{'where':where,'rows':0,'pages':[],'status':'partial','last_id':None})
            with ThreadPoolExecutor(max_workers=3) as pool:
                for _ in pool.map(lambda args:self.partition(*args),parts):pass
            # One grouped count verifies every annual stream without repeatedly scanning
            # the entire very wide county history for individual count queries.
            field=self.source['time_field'];geo=geography(self.source,fields)
            params={'$select':f'{field} as source_year,count(*) as n','$where':geo,'$group':field,'$order':field,'$limit':10000}
            r,after_counts=self.client.json(self.endpoint+'.json',params)
            counts_path=self.rawdir/'coverage_after.json'
            if not counts_path.exists():counts_path.write_bytes(r.content)
            self.m['files'].append(file_info(counts_path,self.root))
            self.m['time_diagnostics_after']=after_counts
            for label,p in self.m['partitions'].items():
                if label.isdigit():
                    n=sum(int(x['n']) for x in after_counts if x.get('source_year') is not None and float(x['source_year'])==int(label))
                    p['expected_after']=n;p['status']='complete_for_scope' if p['rows']==p['expected_before']==n else 'partial'
            self.save()
        else:
            for label,where in parts:self.partition(label,where)
        r,after=self.client.json(self.m['metadata_endpoint'])
        afterpath=self.rawdir/'schema_after.json'
        if not afterpath.exists():afterpath.write_bytes(r.content)
        self.m['files'].append(file_info(afterpath,self.root))
        self.m['revision_after']=revision(after)
        self.m['source_changed']=self.m['revision_before']!=self.m['revision_after']
        all_ok=all(p['status']=='complete_for_scope' for p in self.m['partitions'].values())
        self.m['status']='complete_for_scope' if all_ok and not self.m['source_changed'] and not self.smoke else 'partial'
        if self.smoke:self.m['note']='Bounded live smoke pages, not a complete extract'
        if self.m['source_changed']:self.m['note']='Live source changed during acquisition; not a transactional snapshot'
        self.m['finished_at']=now();self.save()
        return self.m

    def partition(self,label,where):
        p=self.m['partitions'].setdefault(label,{'where':where,'rows':0,'pages':[],'status':'partial','last_id':None})
        if p['status']=='complete_for_scope':return
        if 'expected_before' not in p:
            if self.parallel_years and label.isdigit() and self.m.get('time_diagnostics'):
                count=sum(int(x['n']) for x in self.m['time_diagnostics'] if x.get('source_year') is not None and float(x['source_year'])==int(label))
                with self.lock:p['count_before_source']='coverage.json (grouped count before retrieval)'
            else:count=self.count(where)
            with self.lock:p['expected_before']=count;self.save()
        # Verify every committed page before resuming. A torn/uncommitted page is replaced only
        # if it is byte-identical; otherwise the run stops instead of overwriting source data.
        for page in p['pages']:
            for kind in ('raw','parquet'):
                f=self.root/page[kind]['path']
                if not f.exists() or digest(f)!=page[kind]['sha256']:raise AccessError('Checkpoint file missing or changed: '+str(f))
        if not self.smoke and self.streaming:
            return self.export_partition(label,where,p)
        while True:
            if self.smoke and len(p['pages'])>=2:break
            limit=2 if self.smoke else self.page_size
            predicate=where
            if p['last_id']:predicate+=f" AND :id>{quote(p['last_id'])}"
            params={'$select':'*,:id as _socrata_id','$where':predicate,'$order':':id','$limit':limit}
            before=now();r=self.client.get(self.endpoint+'.csv',params)
            body=r.content;fields,rows=read_csv(body)
            if not rows:
                p['terminal_empty_at']=now();break
            ids=[row['_socrata_id'] for row in rows]
            if len(set(ids))!=len(ids) or (p['last_id'] and ids[0]==p['last_id']):raise AccessError('Non-advancing/duplicate pagination cursor')
            index=len(p['pages']);raw=self.rawdir/label/f'page-{index:06}.csv.gz'
            raw.parent.mkdir(parents=True,exist_ok=True)
            compressed=gzip.compress(body,compresslevel=3,mtime=0)
            if raw.exists() and raw.read_bytes()!=compressed:raise AccessError('Uncommitted raw page differs; refresh required')
            if not raw.exists():raw.write_bytes(compressed)
            pq=self.root/'data/interim'/self.name/self.m['run']/label/f'page-{index:06}.parquet'
            parquet_from_csv(body,pq,self.source,label,raw.relative_to(self.root).as_posix())
            page={'raw':file_info(raw,self.root),'parquet':file_info(pq,self.root),'rows':len(rows),'query':params,'retrieved_started':before,'retrieved_finished':now(),'last_id':ids[-1]}
            p['pages'].append(page);p['rows']+=len(rows);p['last_id']=ids[-1]
            self.m['rows']+=len(rows);self.save()
            print(f'{self.name} {label}: {p["rows"]:,}/{p["expected_before"]:,}',flush=True)
            if len(rows)<limit:break
        p['expected_after']=self.count(where)
        p['status']='complete_for_scope' if p['rows']==p['expected_before']==p['expected_after'] else 'partial'
        if p['rows']!=p['expected_after'] and not self.smoke:raise AccessError(f'Count mismatch {label}: got {p["rows"]}, expected {p["expected_after"]}')
        self.save()

    def export_partition(self,label,where,p):
        """Reliable streamed response replaces repeated sorting; count verifies no API cap."""
        if p.get('export_finished'):
            count=p['rows'] if self.parallel_years and label.isdigit() else self.count(where)
            with self.lock:p['expected_after']=count
        else:
            remaining=where
            if p['last_id']:remaining+=f" AND :id>{quote(p['last_id'])}"
            params={'$select':'*,:id as _socrata_id','$where':remaining,'$limit':max(1,p['expected_before']-p['rows']+1)}
            raw=self.rawdir/label/f'export-after-{p["rows"]:09}.csv.gz'
            raw.parent.mkdir(parents=True,exist_ok=True)
            before=now()
            if not raw.exists():self.client.stream_gzip(self.endpoint+'.csv',params,raw)
            pq=self.root/'data/interim'/self.name/self.m['run']/label/f'export-after-{p["rows"]:09}.parquet'
            n=parquet_from_export(raw,pq,self.source,label,raw.relative_to(self.root).as_posix())
            page={'raw':file_info(raw,self.root),'parquet':file_info(pq,self.root),'rows':n,'query':params,'retrieved_started':before,'retrieved_finished':now(),'method':'single streamed response, before/after count verification'}
            with self.lock:
                p['pages'].append(page)
                p['rows']+=n;self.m['rows']+=n;p['export_finished']=True;self.save()
            count=p['rows'] if self.parallel_years and label.isdigit() else self.count(where)
            with self.lock:p['expected_after']=count
        p['status']='complete_for_scope' if p['rows']==p['expected_before']==p['expected_after'] else 'partial'
        if self.parallel_years and label.isdigit():
            p['expected_after']=None;p['status']='partial'
            self.save();print(f'{self.name} {label}: {p["rows"]:,}/{p["expected_before"]:,} downloaded; final grouped count pending',flush=True)
            if p['rows']!=p['expected_before']:raise AccessError('Stream differs from pre-extraction grouped count')
            return
        self.save()
        print(f'{self.name} {label}: {p["rows"]:,}/{p["expected_before"]:,} {p["status"]}',flush=True)
        if p['status']!='complete_for_scope':raise AccessError(f'Stream count mismatch {label}: {p["rows"]} vs {p["expected_after"]}')

def download_socrata(root,source,**options):
    runner=Socrata(root,source,**options)
    try:return runner.run()
    except Exception as e:
        if hasattr(runner,'m'):
            runner.m['status']='partial' if runner.m.get('rows') else 'blocked'
            runner.m['error']=f'{type(e).__name__}: {e}';runner.save()
        print(source['name']+' ERROR '+str(e),flush=True)
        return getattr(runner,'m',{'source':source['name'],'status':'blocked','error':str(e)})
