"""Complete three-model treatment queue and independent human adjudication."""
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlencode
import json,secrets,sqlite3,threading,gzip
import pandas as pd
from .plot_year_review import now,digest
from .review_image_cache import ReviewImageCache

STATE_LABELS = [
    ('R', 'Housing present'), ('N', 'Nonresidential principal building'),
    ('B', 'Principal building with unknown use'), ('C', 'Construction or demolition in progress'),
    ('A', 'Accessory structure only'), ('Y', 'Side yard'),
    ('O', 'Other active open-land use'), ('V', 'Unused vacant land'),
]

class TreatedParcelReview:
    def __init__(self,root,catalog):
        self.root=Path(root);self.catalog=catalog
        self.base_directory=self.root/'data/interim/research/treated_parcel_review_v1'
        self.directory=self.base_directory
        self.db_path=self.root/'data/annotations/treated_parcel_review_v1/judgments.sqlite3'
        self.db_path.parent.mkdir(parents=True,exist_ok=True)
        self.lock=threading.RLock();self.shown=set();self.version=None;self.items=[];self.by_id={};self.images={};self.ready={}
        self.image_cache=ReviewImageCache(self.root/'data/cache/treated_review_images')
        self.image_session=secrets.token_hex(8);self.served=set()
        self.scores={};self.evidence_manifest={};self.cached_evidence={};self.reference_labels={}
        self.label_db=self.root/'data/annotations/treated_site_state_v1/labels.sqlite3'
        self.label_db.parent.mkdir(parents=True,exist_ok=True)
        with closing(sqlite3.connect(self.label_db)) as db,db:
            db.execute('CREATE TABLE IF NOT EXISTS labels(plot_id TEXT,year INTEGER,revision INTEGER,payload TEXT NOT NULL,PRIMARY KEY(plot_id,year))')
            db.execute('CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY,plot_id TEXT,year INTEGER,payload TEXT NOT NULL)')
        with closing(sqlite3.connect(self.db_path)) as db,db:
            db.execute('CREATE TABLE IF NOT EXISTS judgments(plot_id TEXT PRIMARY KEY,revision INTEGER,payload TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY,plot_id TEXT,payload TEXT NOT NULL)')

    def refresh(self):
        pointer=self.base_directory/'ACTIVE_REVIEW.json'
        directory=self.base_directory
        if pointer.exists():
            directory=(self.root/json.loads(pointer.read_text())['directory']).resolve()
            if not directory.is_relative_to((self.root/'data/interim/research').resolve()):raise ValueError('Review directory is outside the workspace research data')
        path=directory/'READY.json'
        if not path.exists():return
        version=str(directory)+':'+digest(path)
        if version==self.version:return
        with self.lock:
            self.directory=directory
            ready=json.loads(path.read_text())
            for name,key in [('queue.json','queue_sha256'),('images.parquet','images_sha256')]:
                if digest(self.directory/name)!=ready[key]:raise ValueError('Treatment review input changed')
            self.items=json.loads((self.directory/'queue.json').read_text());self.by_id={r['plot_id']:r for r in self.items}
            self.images={(r['plot_id'],int(r['year']),r['view']):r for r in pd.read_parquet(self.directory/'images.parquet').to_dict('records')}
            self.scores={};self.evidence_manifest={};self.cached_evidence={};self.reference_labels={}
            if ready.get('scores_sha256'):
                scores=self.directory/'scores.parquet'
                if digest(scores)!=ready['scores_sha256']:raise ValueError('Review scores changed')
                self.scores={(r['plot_id'],int(r['year'])):r for r in json.loads(pd.read_parquet(scores).to_json(orient='records'))}
            if ready.get('evidence_manifest_sha256'):
                manifest=self.directory/'EVIDENCE_READY.json'
                if digest(manifest)!=ready['evidence_manifest_sha256']:raise ValueError('Cached review evidence changed')
                self.evidence_manifest=json.loads(manifest.read_text())['parcels']
            if ready.get('human_snapshot_sha256'):
                snapshot=self.directory/'human_labels_snapshot.parquet'
                if digest(snapshot)!=ready['human_snapshot_sha256']:raise ValueError('Human reference snapshot changed')
                for row in json.loads(pd.read_parquet(snapshot).to_json(orient='records')):
                    if row['plot_id'] in self.by_id:self.reference_labels.setdefault(row['plot_id'],[]).append(row)
            self.ready=ready;self.version=version

    def judgments(self):
        with closing(sqlite3.connect(self.db_path)) as db:return [json.loads(r[0]) for r in db.execute('SELECT payload FROM judgments ORDER BY plot_id')]

    def review_focus(self):
        path=self.directory/self.ready.get('focus_filename','REPLACEMENT_FOCUS.json')
        if not path.exists():return None
        focus=json.loads(path.read_text(encoding='utf-8'))
        ids=[r['plot_id'] for r in focus['items']]
        if focus['queue_sha256']!=self.ready.get('queue_sha256') or len(set(ids))!=len(ids) or not set(ids)<=self.by_id.keys():
            raise ValueError('Review focus does not match the frozen candidate queue')
        return focus

    def administrative_evidence(self,plot):
        if plot not in self.evidence_manifest:return self.catalog.evidence(plot)
        if plot not in self.cached_evidence:
            entry=self.evidence_manifest[plot];path=self.directory/'evidence'/entry['file']
            if digest(path)!=entry['sha256']:raise ValueError('Cached parcel evidence changed')
            with gzip.open(path,'rt',encoding='utf-8') as stream:value=json.load(stream)
            with self.lock:
                if len(self.cached_evidence)>50:self.cached_evidence.pop(next(iter(self.cached_evidence)))
                self.cached_evidence[plot]=value
        return self.cached_evidence[plot]

    def image(self,plot,year,view):
        self.refresh();r=self.images.get((plot,year,view))
        if r is None:raise ValueError('Image unavailable')
        data=self.image_cache.read(r)
        if not view.endswith('mask'):
            with self.lock:
                self.shown.add((plot,year));self.served.add((plot,year,view,r['sha256']))
        return data,'image/png' if view.endswith('mask') else 'image/jpeg'

    def labels(self,plot=None):
        with closing(sqlite3.connect(self.label_db)) as db:
            rows=db.execute('SELECT payload FROM labels'+(' WHERE plot_id=?' if plot else '')+' ORDER BY plot_id,year',[plot] if plot else [])
            return [json.loads(r[0]) for r in rows]

    def label_progress(self):
        effective={(p,r['year']):r.get('site_state') for p,rows in self.reference_labels.items() for r in rows}
        for r in self.labels():
            effective[(r['plot_id'],r['year'])]=r.get('site_state')
        counts={}
        for (plot,_),code in effective.items():
            if code:counts[plot]=counts.get(plot,0)+1
        return counts

    def parcel(self,plot):
        """The labeling hot path does not query the administrative catalog."""
        if plot not in self.by_id:raise ValueError('Unknown treatment-review parcel')
        item=self.by_id[plot];years=[]
        for year in range(2010,2026):
            images={};hashes={}
            for view in ('close','wide','wide_mask'):
                row=self.images.get((plot,year,view))
                if row:
                    hashes[view]=row['sha256']
                    images[view]='/api/treated-review/image?'+urlencode(dict(id=plot,year=year,view=view,sha=row['sha256'],session=self.image_session))
            score=self.scores.get((plot,year),{})
            years.append(dict(year=year,images=images,image_sha256=hashes,
                models={v:item[v+'_history'][year-2010] for v in self.ready.get('display_models',['baseline','addition','replacement'])},
                probabilities={c:score.get('replacement_p_'+c) for c,_ in STATE_LABELS},common_prediction_eligible=score.get('common_prediction_eligible')))
        result=dict(parcel=item,years=years,labels=self.labels(plot),reference_labels=self.reference_labels.get(plot,[]),
            model_label=item.get('model_label',self.ready.get('model_label','Replacement')),
            prediction_models=item.get('prediction_models',self.ready.get('models',{})))
        if self.evidence_manifest:result['evidence']=self.administrative_evidence(plot)
        return result

    def save_label(self,payload):
        self.refresh()
        allowed={'plot_id','year','revision','site_state','view','image_sha256','note','admin_consulted','queue_sha256'}
        if not isinstance(payload,dict) or set(payload)-allowed or 'site_state' not in payload:raise ValueError('Invalid label fields')
        if self.ready.get('review_mode') in ('cmap_transitions','replacement_priorities') and payload.get('queue_sha256')!=self.ready.get('queue_sha256'):
            raise ValueError('The review queue changed. Reload before labeling.')
        plot=payload.get('plot_id');year=payload.get('year');code=payload.get('site_state')
        if plot not in self.by_id or type(year) is not int or year not in range(2010,2026):raise ValueError('Unknown plot or image year')
        if code is not None and code not in dict(STATE_LABELS):raise ValueError('Choose one of the eight site states')
        revision=payload.get('revision');view=payload.get('view');note=payload.get('note','')
        if type(revision) is not int or revision<0:raise ValueError('Invalid revision')
        if not isinstance(note,str) or len(note)>4000:raise ValueError('Notes must be at most 4,000 characters')
        if type(payload.get('admin_consulted',False)) is not bool:raise ValueError('Invalid evidence flag')
        image=self.images.get((plot,year,view)) if view in ('close','wide') else None
        if not image or payload.get('image_sha256')!=image['sha256']:raise ValueError('Image identity changed. Reload before labeling.')
        with self.lock:
            if (plot,year,view,image['sha256']) not in self.served:raise ValueError('Load the aerial before labeling')
            with closing(sqlite3.connect(self.label_db)) as db,db:
                db.execute('BEGIN IMMEDIATE')
                old=db.execute('SELECT revision FROM labels WHERE plot_id=? AND year=?',[plot,year]).fetchone()
                if revision!=(old[0] if old else 0):raise ValueError('This label changed in another window. Reload before saving.')
                record=dict(plot_id=plot,member_pins=self.by_id[plot].get('member_pins',[]),year=year,site_state=code,site_state_label=dict(STATE_LABELS).get(code),
                    revision=revision+1,note=note,view=view,image_sha256=image['sha256'],
                    image_source={k:image[k] for k in ('bucket','object','generation','member') if k in image},
                    reviewer='Jacob',reviewer_kind='human',label_origin='human_site_state_review',
                    model_assisted=True,model_predictions_visible=True,admin_consulted=payload.get('admin_consulted',False),
                    unused_vacant_land=None if code is None else int(code=='V'),
                    housing_present=None if code in (None,'B','C') else int(code=='R'),
                    reviewed_utc=now(),queue_sha256=self.ready['queue_sha256'],model_sha256=self.by_id[plot].get('prediction_models',self.ready['models']),
                    model_predictions={v:self.by_id[plot][v+'_history'][year-2010] for v in self.ready.get('display_models',['baseline','addition','replacement'])},
                    annotation_purpose='site_state',annotation_target='displayed_image',rubric_version='site-state-labeling-v1',
                    review_mode=self.ready.get('review_mode','treated_edge_cases'),cmap_inventory_visible=self.ready.get('review_mode') in ('cmap_transitions','replacement_priorities'))
                raw=json.dumps(record,sort_keys=True)
                db.execute('INSERT OR REPLACE INTO labels VALUES(?,?,?,?)',[plot,year,record['revision'],raw])
                db.execute('INSERT INTO history(plot_id,year,payload) VALUES(?,?,?)',[plot,year,raw])
                return record

    def evidence(self,plot):
        if plot not in self.by_id:raise ValueError('Unknown treatment-review parcel')
        item=self.by_id[plot];value=self.administrative_evidence(plot)
        for r in value['years']:
            year=int(r['year']);r['models']={v:item[v+'_history'][year-2010] for v in self.ready.get('display_models',['baseline','addition','replacement'])}
            r['images']={v:f'/api/treated-review/image?id={plot}&year={year}&view={v}' for v in ['close','wide','wide_mask'] if (plot,year,v) in self.images}
        return dict(parcel=item,evidence=value,judgment=next((j for j in self.judgments() if j['plot_id']==plot),None))

    def save(self,payload):
        self.refresh()
        allowed={'plot_id','revision','decision','treatment_year','note','full_history_checked'}
        if not isinstance(payload,dict) or set(payload)-allowed:raise ValueError('Invalid review fields')
        plot=payload.get('plot_id');decision=payload.get('decision');year=payload.get('treatment_year')
        if plot not in self.by_id or decision not in ['confirmed','rejected','uncertain']:raise ValueError('Choose a treatment-review decision')
        if payload.get('full_history_checked') is not True:raise ValueError('Confirm you checked the parcel history before saving')
        if decision=='confirmed' and (type(year) is not int or year not in range(2011,2026)):raise ValueError('Choose the verified treatment year')
        if decision!='confirmed':year=None
        note=payload.get('note','')
        if not isinstance(note,str) or len(note)>4000:raise ValueError('Notes must be at most 4,000 characters')
        revision=payload.get('revision')
        if type(revision) is not int or revision<0:raise ValueError('Invalid revision')
        with self.lock:
            viewed={y for p,y in self.shown if p==plot}
            if not viewed and decision!='uncertain':raise ValueError('Load the aerial evidence before saving, or mark uncertain if evidence is unavailable')
            if decision=='confirmed' and not (any(y<year for y in viewed) and any(y>=year for y in viewed)):
                raise ValueError('Load aerials before and at or after the treatment year before confirming')
            with closing(sqlite3.connect(self.db_path)) as db,db:
                db.execute('BEGIN IMMEDIATE')
                old=db.execute('SELECT revision FROM judgments WHERE plot_id=?',[plot]).fetchone()
                if revision!=(old[0] if old else 0):raise ValueError('This review changed in another window. Reload before saving.')
                record=dict(plot_id=plot,decision=decision,treatment_year=year,note=note,full_history_checked=True,
                    revision=revision+1,reviewed_utc=now(),reviewer='Jacob',queue_sha256=self.ready['queue_sha256'],
                    model_sha256=self.by_id[plot].get('prediction_models',self.ready['models']),viewed_years=sorted(viewed),annotation_purpose='Independent treatment adjudication; predictions and annual labels preserved')
                raw=json.dumps(record,sort_keys=True)
                db.execute('INSERT OR REPLACE INTO judgments VALUES(?,?,?)',[plot,record['revision'],raw])
                db.execute('INSERT INTO history(plot_id,payload) VALUES(?,?)',[plot,raw])
                return record

    def get(self,handler,url,token):
        self.refresh();assets=Path(__file__).parent/'plot_review_web'
        pages={'/':('treated-review.html','text/html'),'/treated-review':('treated-review.html','text/html'),'/treated-review.js':('treated-review.js','text/javascript'),'/treated-review.css':('treated-review.css','text/css')}
        if self.ready.get('review_mode') in ('cmap_transitions','replacement_priorities'):
            pages={path:(name.replace('treated-review','parcel-history-scroll'),mime) for path,(name,mime) in pages.items()}
        if url.path in pages:
            name,mime=pages[url.path];return handler.send(200,(assets/name).read_bytes(),mime+'; charset=utf-8')
        q=parse_qs(url.query);route=url.path.removeprefix('/api/treated-review/')
        if route=='state':return handler.send(200,dict(ready=bool(self.version),summary=self.ready,items=self.items,judgments=self.judgments(),token=token,
            review_focus=self.review_focus(),labels=[dict(code=c,label=l) for c,l in STATE_LABELS],label_progress=self.label_progress(),
            available_years={p:[y for y in range(2010,2026) if (p,y,'close') in self.images or (p,y,'wide') in self.images] for p in self.by_id}))
        if route=='parcel':return handler.send(200,self.parcel(q.get('id',[''])[0]))
        if route=='plot':return handler.send(200,self.evidence(q.get('id',[''])[0]))
        if route=='image':
            plot=q.get('id',[''])[0];year=int(q.get('year',['0'])[0]);view=q.get('view',['close'])[0]
            checksum=q.get('sha',[''])[0]
            if checksum and self.images.get((plot,year,view),{}).get('sha256')!=checksum:raise ValueError('Image identity changed')
            data,mime=self.image(plot,year,view)
            return handler.send(200,data,mime,cache_control='private, max-age=31536000, immutable' if checksum else 'no-store')
        if route=='labels-export':return handler.send(200,dict(queue_sha256=self.ready.get('queue_sha256'),labels=self.labels()),download='human_site_state_labels.json')
        if route=='export':return handler.send(200,dict(models=self.ready.get('models'),judgments=self.judgments()),download='treated_parcel_judgments.json')
        return handler.send(404,{'error':'Unknown treatment-review endpoint'})

    def post(self,handler):
        if handler.path not in ('/api/treated-review/judgment','/api/treated-review/label'):return handler.send(404,{'error':'Unknown endpoint'})
        try:
            n=int(handler.headers.get('Content-Length','0'))
            if not 0<n<=16000:raise ValueError('Invalid review payload size')
            save=self.save_label if handler.path.endswith('/label') else self.save
            return handler.send(200,save(json.loads(handler.rfile.read(n))))
        except (ValueError,TypeError,KeyError,json.JSONDecodeError) as exc:return handler.send(400,{'error':str(exc)})
