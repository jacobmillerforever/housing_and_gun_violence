"""Original documents, bounded ArcGIS extraction and Census API support."""
import gzip
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urljoin,urlparse,unquote
from collections import Counter
from bs4 import BeautifulSoup
from openpyxl import load_workbook
from shapely.geometry import shape,Polygon,GeometryCollection
from shapely.ops import unary_union,transform
from shapely.prepared import prep
from pyproj import Transformer
from .http import Client,AccessError
from .metadata import now,atomic_json,fingerprint,file_info,digest
from .derive import json_rows_parquet

def esri_shape(geometry):
    if not geometry or not geometry.get('rings'):return GeometryCollection()
    shells=[];holes=[]
    for ring in geometry['rings']:
        p=Polygon(ring)
        (holes if p.exterior.is_ccw else shells).append(p)
    if not shells:shells,holes=holes,[]
    result=unary_union(shells)
    if holes:result=result.difference(unary_union(holes))
    return result if result.is_valid else result.buffer(0)

class Run:
    def __init__(self,root,source,refresh=False):
        self.root=root;self.source=source;self.client=Client();self.clock=time.monotonic()
        cp=root/'metadata/checkpoints'/f"{source['name']}-document-{fingerprint(source)}.json";self.cp=cp
        self.skip=False
        if cp.exists() and not refresh:
            self.path=root/json.loads(cp.read_text(encoding='utf8'))['manifest'];self.m=json.loads(self.path.read_text(encoding='utf8'))
            self.raw=root/self.m['raw_dir']
            self.skip=self.m['status']=='complete_for_scope'
        else:
            ident=now().replace(':','').replace('+','').replace('.','')
            self.raw=root/'data/raw'/source['name']/ident;self.raw.mkdir(parents=True)
            self.path=root/'metadata/manifests'/source['name']/(ident+'.json')
            self.m={'source':source['name'],'run':ident,'source_id':source.get('url'),'started_at':now(),'raw_dir':self.raw.relative_to(root).as_posix(),'raw_geography':source.get('geography'),'rows':0,'files':[],'status':'partial','scope':source}
        self.derivative=root/'data/interim'/source['name']/self.m['run'];self.derivative.mkdir(parents=True,exist_ok=True)
    def save(self):
        self.m['updated_at']=now();self.m['elapsed_seconds_this_process']=round(time.monotonic()-self.clock,2)
        atomic_json(self.path,self.m);atomic_json(self.cp,{'manifest':self.path.relative_to(self.root).as_posix()})
    def add(self,path,**extra):
        info=file_info(path,self.root);info.update(extra)
        self.m['files']=[x for x in self.m['files'] if x['path']!=info['path']]+[info];self.save()
    def original(self,name,body,**extra):
        p=self.raw/name;p.parent.mkdir(parents=True,exist_ok=True)
        if p.exists():
            if p.read_bytes()!=body:raise AccessError('Immutable document differs; use --refresh')
        else:p.write_bytes(body)
        self.add(p,**extra);return p
    def boundary(self):
        p=self.raw/'chicago_boundary_2017.json'
        if p.exists():j=json.loads(p.read_bytes())
        else:
            url='https://data.cityofchicago.org/resource/qqq8-j68g.json'
            r,j=self.client.json(url,{'$limit':10});self.original(p.name,r.content,url=url,crs='EPSG:4326',vintage='June 2017')
        return unary_union([shape(x['the_geom']) for x in j])
    def document(self,url,kind,name=None):
        name=name or (unquote(Path(urlparse(url).path).name) or 'index.html')
        existing=self.raw/name
        if existing.exists():
            known=next((f for f in self.m['files'] if f['path']==existing.relative_to(self.root).as_posix()),None)
            if known:
                if digest(existing)!=known['sha256']:raise AccessError('Original document checksum changed; restore the original or use --refresh')
                return existing
        r=self.client.get(url);body=r.content
        if kind=='pdf' and not body.lstrip().startswith(b'%PDF'):raise AccessError('Not a PDF response')
        if kind=='xlsx' and not body.startswith(b'PK'):raise AccessError('Not an XLSX ZIP response')
        if kind=='index' and (b'<html' not in body.lower() or re.search(b'captcha|access denied|request rejected|please enable javascript',body[:30000],re.I)):
            raise AccessError('Index is not a usable HTML page or is an access challenge')
        return self.original(name,body,url=url,retrieved_at=now(),content_type=r.headers.get('Content-Type'))
    def workbook(self,path):
        wb=load_workbook(path,read_only=True,data_only=False)
        tabs=[]
        for idx,ws in enumerate(wb.worksheets):
            rows=[];headers=None
            for number,values in enumerate(ws.iter_rows(values_only=True),1):
                if headers is None:headers=[None if x is None else str(x) for x in values]
                for col,value in enumerate(values,1):
                    if value is not None:rows.append({'source_tab':ws.title,'source_row':number,'source_column':col,'source_column_name':headers[col-1] if col<=len(headers) else None,'value':str(value),'python_value_type':type(value).__name__})
            dest=self.derivative/f'tab-{idx:03}.parquet';json_rows_parquet(rows,dest);self.add(dest)
            tabs.append({'tab':ws.title,'columns':headers,'source_rows':ws.max_row,'derivative_cells':len(rows),'path':dest.relative_to(self.root).as_posix()})
        wb.close();self.m['rows']=sum(tab['derivative_cells'] for tab in tabs);self.m['workbook_tabs']=tabs;self.save()
    def index(self,path):
        soup=BeautifulSoup(path.read_bytes(),'html.parser');links=[]
        for a in soup.find_all('a',href=True):
            url=urljoin(self.source['url'],a['href']);label=a.get_text(' ',strip=True)
            if urlparse(url).scheme not in ('http','https'):continue
            links.append({'url':url,'text':label})
        p=self.raw/'link_inventory.json';self.original(p.name,json.dumps(links,ensure_ascii=False,indent=2).encode())
        counts=Counter(x['url'] for x in links);self.m['duplicate_links']={u:n for u,n in counts.items() if n>1}
        if self.source['name']=='cclba_index':
            targets={x['url']:x for x in links if urlparse(x['url']).hostname in ('cookcountylandbank.org','www.cookcountylandbank.org') and urlparse(x['url']).path.lower().endswith('.pdf') and 'transact' in (x['url']+' '+x['text']).lower()}
            reports=[]
            for url,x in targets.items():
                report=dict(x)
                try:
                    f=self.document(url,'pdf',fingerprint(url)+'-'+unquote(Path(urlparse(url).path).name));report['status']='complete_for_scope';report['path']=f.relative_to(self.root).as_posix()
                except Exception as e:report['status']='blocked';report['error']=str(e)
                # Keep date evidence rather than inventing a periodic reporting schedule.
                report['date_evidence']=re.findall(r'(?:20\d{2}|Jan\w*|Feb\w*|Mar\w*|Apr\w*|May|Jun\w*|Jul\w*|Aug\w*|Sep\w*|Oct\w*|Nov\w*|Dec\w*)',url+' '+x['text'],re.I)
                reports.append(report);self.m['transaction_reports']=reports;self.save()
            self.m['report_gap_note']='Index is a snapshot, not a complete chronological ledger. Date evidence and duplicate URLs retained; missing periods cannot be distinguished from unpublished reports.'
            month_numbers={m:i+1 for i,m in enumerate(['jan','feb','mar','apr','may','jun','jul','aug','sep','oct','nov','dec'])}
            dated=[]
            for report in reports:
                evidence=unquote(Path(urlparse(report['url']).path).name)+' '+report['text']
                match=re.search(r'(Jan\w*|Feb\w*|Mar\w*|Apr\w*|May|Jun\w*|Jul\w*|Aug\w*|Sep\w*|Oct\w*|Nov\w*|Dec\w*)[.\s_-]*(20\d{2})',evidence,re.I)
                if match:
                    year=int(match[2]);month=month_numbers[match[1][:3].lower()]
                    report['inferred_report_month']=f'{year}-{month:02}';dated.append(year*12+month-1)
                else:report['inferred_report_month']=None
            if dated:
                self.m['unlinked_calendar_months_between_inferred_endpoints']=[f'{n//12}-{n%12+1:02}' for n in range(min(dated),max(dated)+1) if n not in dated]
            self.m['transaction_reports']=reports
            if any(r['status']=='blocked' for r in reports):self.m['incomplete_reason']='Some directly linked transaction reports failed'
    def arcgis(self,url,boundary=None,where='1=1',prefix='features'):
        r,meta=self.client.json(url,{'f':'json'})
        parcel_mode=self.source.get('parcel_history_fallback',False)
        if parcel_mode:
            required=set(self.source['required_fields'])
            if not required.issubset({f['name'] for f in meta.get('fields',[])}):raise AccessError('Required parcel fields missing')
            if str(self.source['vintage']) not in meta.get('name','') or meta.get('geometryType')!='esriGeometryPolygon':raise AccessError('Unexpected parcel layer vintage/type')
            from .arcgis_geometry import NativeIntersection
            self.m['prior_socrata_attempts']=[{'manifest':p.relative_to(self.root).as_posix(),'status':old['status'],'raw_dir':old['raw_dir'],'source_id':old.get('source_id')} for p in (self.root/'metadata/manifests'/self.source['name']).glob('*.json') if (old:=json.loads(p.read_text(encoding='utf8'))).get('scope',{}).get('source',{}).get('kind')=='socrata']
            proof=self.root/'metadata/parcel_history_preflight.json'
            if proof.exists():
                checked=json.loads(proof.read_text(encoding='utf8'))
                self.m['anonymous_preflight']=[p for p in checked['results'] if p['url']==url and p['status']=='passed']
            if not self.m.get('anonymous_preflight'):raise AccessError('Run scripts/probe_parcel_history.py successfully before parcel bulk acquisition')
        prior=self.raw/(prefix+'-service.json')
        if prior.exists():
            old=json.loads(prior.read_bytes())
            if any(old.get(k)!=meta.get(k) for k in ('fields','editingInfo','extent','objectIdField')):raise AccessError('ArcGIS schema or editing revision changed; use --refresh')
            self.original(prefix+'-service-check-'+fingerprint(now())+'.json',r.content,url=url,params={'f':'json'})
        else:self.original(prefix+'-service.json',r.content,url=url,params={'f':'json'})
        oid=meta.get('objectIdField') or next((f['name'] for f in meta.get('fields',[]) if f.get('type')=='esriFieldTypeOID'),None)
        if not oid:raise AccessError('No ArcGIS object ID field')
        boundary=boundary if boundary is not None else self.boundary()
        prepared_boundary=prep(boundary)
        xmin,ymin,xmax,ymax=boundary.bounds
        params={'f':'json','where':where,'geometry':f'{xmin},{ymin},{xmax},{ymax}','geometryType':'esriGeometryEnvelope','inSR':4326,'spatialRel':'esriSpatialRelIntersects','returnIdsOnly':'true'}
        count_params={k:v for k,v in params.items() if k!='returnIdsOnly'};count_params['returnCountOnly']='true'
        count_before=None
        if parcel_mode:
            response,count=self.client.json(url+'/query',count_params)
            count_before=count.get('count')
            if not isinstance(count_before,int):raise AccessError('Invalid ArcGIS count response')
            self.original(prefix+'-count-before-'+fingerprint(now())+'.json',response.content,url=url+'/query',params=count_params)
            response,parent=self.client.json(url.rsplit('/',1)[0],{'f':'json'})
            self.original('map-service-'+fingerprint(now())+'.json',response.content,url=url.rsplit('/',1)[0],params={'f':'json'})
        r,j=self.client.json(url+'/query',params)
        prior=self.raw/(prefix+'-ids.json')
        if prior.exists():
            old=json.loads(prior.read_bytes())
            if set(old.get('objectIds') or [])!=set(j.get('objectIds') or []):raise AccessError('ArcGIS object IDs changed; use --refresh')
            self.original(prefix+'-ids-check-'+fingerprint(now())+'.json',r.content,url=url+'/query',params=params)
        else:self.original(prefix+'-ids.json',r.content,url=url+'/query',params=params)
        if 'objectIds' not in j:raise AccessError('ArcGIS ID enumeration missing objectIds')
        ids=sorted(j.get('objectIds') or [])
        if j.get('exceededTransferLimit'):raise AccessError('ArcGIS ID enumeration truncated')
        if len(ids)!=len(set(ids)) or (count_before is not None and count_before!=len(ids)):raise AccessError('ArcGIS count and unique object IDs disagree')
        # Hosted FeatureServer supports read-only POST queries, avoiding its GET URL
        # length limit. Keep GET chunks short for Census MapServer layers.
        post=self.source.get('query_method')=='POST' or '/FeatureServer/' in url
        page_size=min(self.source.get('batch_size',500 if post else 100),meta.get('maxRecordCount',500));total=0
        native_intersection=None
        self.m.update(object_id_field=oid,batch_size=page_size,expected_object_count=len(ids))
        for offset in range(0,len(ids),page_size):
            wanted=ids[offset:offset+page_size]
            name=f'{prefix}-{offset:07}.json.gz';p=self.raw/name;dest=self.derivative/f'{prefix}-{offset:07}.parquet'
            params={'f':'json','objectIds':','.join(map(str,wanted)),'outFields':'*','returnGeometry':'true'}
            if p.exists():j=json.loads(gzip.decompress(p.read_bytes()))
            else:
                r,j=(self.client.post_json if post else self.client.json)(url+'/query',params)
                got=[f['attributes'][oid] for f in j.get('features',[])]
                if j.get('exceededTransferLimit') or set(got)!=set(wanted) or len(got)!=len(wanted):raise AccessError('ArcGIS feature chunk truncated or IDs differ')
                self.original(name,gzip.compress(r.content,mtime=0),url=url+'/query',params=params,method='POST' if post else 'GET')
            got=[f['attributes'][oid] for f in j.get('features',[])]
            if j.get('exceededTransferLimit') or set(got)!=set(wanted) or len(got)!=len(wanted):raise AccessError('Cached/current ArcGIS chunk IDs differ; use --refresh for incompatible chunk boundaries')
            if parcel_mode and any(not set(self.source['required_fields']).issubset(f['attributes']) for f in j['features']):raise AccessError('Parcel response omitted required attributes')
            if not any(x['path']==p.relative_to(self.root).as_posix() for x in self.m['files']):self.add(p,url=url+'/query',params=params,method='POST' if post else 'GET')
            known=next((x for x in self.m['files'] if x['path']==dest.relative_to(self.root).as_posix()),None)
            if parcel_mode and known and dest.exists():
                raw_info=next(x for x in self.m['files'] if x['path']==p.relative_to(self.root).as_posix())
                if digest(p)!=raw_info['sha256'] or digest(dest)!=known['sha256']:raise AccessError('Committed ArcGIS chunk checksum changed')
                total+=len(got);continue
            sr=j.get('spatialReference',meta.get('extent',{}).get('spatialReference',{}));wkid=sr.get('latestWkid',sr.get('wkid'))
            if not wkid:raise AccessError('ArcGIS response CRS missing')
            rows=[]
            if parcel_mode:
                if native_intersection is None:native_intersection=NativeIntersection(boundary,sr)
                if native_intersection.wkid!=wkid:raise AccessError('CRS changed between parcel chunks')
                rows=native_intersection.rows(j['features'],self.source['vintage'],p.relative_to(self.root).as_posix())
            project=Transformer.from_crs(wkid,4326,always_xy=True).transform
            for f in ([] if parcel_mode else j['features']):
                polygon=esri_shape(f.get('geometry'));wgs=transform(project,polygon)
                intersects=prepared_boundary.intersects(wgs)
                positive=intersects and (wgs.area>0 if prepared_boundary.covers(wgs) else wgs.intersection(boundary).area>0)
                row=dict(f['attributes']);row.update(_geometry_esri=f.get('geometry'),_geometry_crs=sr,_intersects_chicago=intersects,_chicago_intersection_positive_area=positive,_geometry_vintage=self.source.get('vintage'),_bbox_selection=True)
                rows.append(row)
            json_rows_parquet(rows,dest);self.add(dest);total+=len(rows)
            self.m['rows']=max(self.m.get('rows',0),total);self.save();print(self.source['name'],prefix,total,'/',len(ids),flush=True)
        after_params={'f':'json','where':where,'geometry':f'{xmin},{ymin},{xmax},{ymax}','geometryType':'esriGeometryEnvelope','inSR':4326,'spatialRel':'esriSpatialRelIntersects','returnIdsOnly':'true'}
        response,after=self.client.json(url+'/query',after_params)
        if parcel_mode:self.original(prefix+'-ids-after-'+fingerprint(now())+'.json',response.content,url=url+'/query',params=after_params)
        if 'objectIds' not in after or set(after.get('objectIds') or [])!=set(ids):raise AccessError('ArcGIS IDs changed during extraction')
        count_after=None
        if parcel_mode:
            response,count=self.client.json(url+'/query',count_params);count_after=count.get('count')
            self.original(prefix+'-count-after-'+fingerprint(now())+'.json',response.content,url=url+'/query',params=count_params)
            if count_after!=count_before or total!=count_before:raise AccessError('ArcGIS before/after/returned counts disagree')
        r,meta_after=self.client.json(url,{'f':'json'})
        self.original(prefix+'-service-after.json',r.content,url=url,params={'f':'json'})
        if any(meta.get(k)!=meta_after.get(k) for k in ('editingInfo','fields','extent','objectIdField')):raise AccessError('ArcGIS schema or editing revision changed during acquisition')
        self.m['rows']=total
        self.m.setdefault('arcgis_extracts',[]).append({'url':url,'id_count':len(ids),'returned':total,'count_before':count_before,'count_after':count_after,'bbox':[xmin,ymin,xmax,ymax],'native_crs':meta.get('extent',{}).get('spatialReference'),'editing_info_before':meta.get('editingInfo'),'revision_limitation':'No editingInfo supplied; matching IDs/counts/schema do not establish a transactional snapshot' if meta.get('editingInfo') is None else None})
        return ids
    def census(self):
        outcomes=[]
        for year in self.source['years']:
            url=self.source['url'].format(year=year)
            vars=['NAME']+[v+suffix for v in self.source['variables'] for suffix in ('E','M')]
            public={'get':','.join(vars),'for':'tract:*','in':'state:17 county:031'}
            params=dict(public)
            if os.environ.get('CENSUS_API_KEY'):params['key']=os.environ['CENSUS_API_KEY']
            try:
                r,j=self.client.json(url,params)
                if not isinstance(j,list) or not j or not isinstance(j[0],list):raise AccessError('Unexpected Census response shape')
                self.original(f'acs-{year}.json',r.content,url=url,params=public)
                # Official decennial geography consistent with each release's tract vintage.
                vintage=2010 if year<2020 else 2020
                service=f'https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/tigerWMS_Census{vintage}/MapServer'
                r,meta=self.client.json(service,{'f':'json'});self.original(f'tiger-{vintage}-service.json',r.content,url=service)
                layer=next(x['id'] for x in meta['layers'] if x['name']=='Census Tracts')
                self.arcgis(service+'/'+str(layer),where="STATE='17' AND COUNTY='031'",prefix=f'tracts-{vintage}')
                import pyarrow.parquet as pq
                eligible=set()
                for f in self.derivative.glob(f'tracts-{vintage}-*.parquet'):
                    for row in pq.read_table(f).to_pylist():
                        if row['_chicago_intersection_positive_area']=='True':eligible.add(row.get('GEOID') or row.get('GEOID10'))
                rows=[]
                for values in j[1:]:
                    row=dict(zip(j[0],values));geoid=row['state']+row['county']+row['tract']
                    row['_intersects_chicago']=geoid in eligible;row['_release_year']=year
                    for v in vars[1:]:
                        value=row.get(v);row[v+'_is_sentinel']=value is not None and value.startswith('-')
                    rows.append(row)
                dest=self.derivative/f'acs-{year}-county-with-chicago-flag.parquet';json_rows_parquet(rows,dest);self.add(dest);self.m['rows']+=len(rows)
                outcomes.append({'year':year,'status':'complete_for_scope','county_rows':len(rows),'chicago_intersecting_rows':sum(x['_intersects_chicago'] for x in rows)})
            except Exception as e:
                message=str(e)
                if os.environ.get('CENSUS_API_KEY'):message=message.replace(os.environ['CENSUS_API_KEY'],'[REDACTED]')
                outcomes.append({'year':year,'status':'blocked','error':message})
        self.m['releases']=outcomes
        self.m['rows']=sum(x.get('county_rows',0) for x in outcomes)
        if not all(x['status']=='complete_for_scope' for x in outcomes):
            self.m['status']='partial' if self.m['rows'] else 'blocked'
            self.m['incomplete_reason']='Some ACS releases blocked'
            self.m['error']='; '.join(str(x) for x in outcomes if x['status']=='blocked')+' Free key: https://api.census.gov/data/key_signup.html . Set CENSUS_API_KEY and rerun.'

def download_other(root,source,refresh=False):
    r=Run(root,source,refresh)
    if r.skip:return r.m
    try:
        kind=source['kind'];r.m['status']='partial';r.m.pop('incomplete_reason',None);r.m.pop('error',None)
        if kind in ('pdf','xlsx','index'):
            path=r.document(source['url'],kind)
            if kind=='xlsx':r.workbook(path)
            if kind=='index':r.index(path)
        elif kind=='arcgis':r.arcgis(source['url'],where=source.get('where','1=1'))
        elif kind=='acs':r.census()
        else:r.m['status']='manual'
        if not r.m.get('incomplete_reason') and kind!='manual':r.m['status']='complete_for_scope'
    except Exception as e:
        r.m['status']='partial' if r.m.get('rows') else 'blocked';r.m['error']=f'{type(e).__name__}: {e}'
        print(source['name'],'ERROR',str(e),flush=True)
    r.m['finished_at']=now();r.save();return r.m
