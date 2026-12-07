"""Independent local inspection of the immutable temporal CMAP reconstruction."""
from __future__ import annotations
import csv
import io
import json
from pathlib import Path
import sqlite3
import threading
from contextlib import closing
from urllib.parse import parse_qs

import pandas as pd
from .plot_year_review import digest,now

class CmapTemporalReview:
    def __init__(self,root):
        self.root=Path(root);self.directory=self.root/'data/interim/research/cmap_temporal_review_400_v1'
        self.ready=json.loads((self.directory/'READY.json').read_text(encoding='utf-8'))
        for filename,key in [('queue.json','queue_sha256'),('image_manifest.parquet','image_manifest_sha256'),('selection.parquet','selection_sha256')]:
            if digest(self.directory/filename)!=self.ready[key]:raise ValueError('CMAP review artifact changed: '+filename)
        self.items=json.loads((self.directory/'queue.json').read_text(encoding='utf-8'));self.ids={r['plot_id'] for r in self.items}
        self.images={(r['plot_id'],r['year'],r['view']):r for r in pd.read_parquet(self.directory/'image_manifest.parquet').to_dict('records')}
        self.codebook=json.loads((self.root/'config/cmap_review_codebook_v1.json').read_text(encoding='utf-8'))
        self.summary=json.loads((self.root/'output/cmap-temporal-review-v1/ANALYSIS_SUMMARY.json').read_text(encoding='utf-8'))
        self.selection=json.loads((self.directory/'selection_report.json').read_text(encoding='utf-8'))
        self.lock=threading.RLock();self.shown=set()
        annotations=self.root/'data/annotations/cmap_temporal_review_v1';annotations.mkdir(parents=True,exist_ok=True)
        self.db_path=annotations/'judgments.sqlite3'
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS judgments(plot_id TEXT,year INTEGER,revision INTEGER,payload TEXT NOT NULL,PRIMARY KEY(plot_id,year))')
            db.execute('CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY AUTOINCREMENT,plot_id TEXT,year INTEGER,payload TEXT NOT NULL)')

    def judgments(self):
        with closing(sqlite3.connect(self.db_path)) as db:return [json.loads(r[0]) for r in db.execute('SELECT payload FROM judgments ORDER BY plot_id,year')]

    def evidence(self,plot):
        if plot not in self.ids:raise ValueError('Unknown review parcel')
        path=self.directory/'evidence'/f'{plot}.json'
        if digest(path)!=self.ready['evidence_hashes'][plot]:raise ValueError('Immutable parcel evidence changed')
        value=json.loads(path.read_text(encoding='utf-8'))
        for row in value['years']:
            row['images']={view:f'/api/cmap-temporal-review/image?id={plot}&year={row["year"]}&view={view}'
                for view in ['close','close_rgb','wide','close_mask','wide_mask'] if (plot,row['year'],view) in self.images}
        value['judgments']=[r for r in self.judgments() if r['plot_id']==plot]
        return value

    def image(self,plot,year,view):
        rec=self.images.get((plot,year,view))
        if rec is None:raise ValueError('Unavailable image view')
        path=(self.directory/rec['path']).resolve()
        if not path.is_relative_to((self.directory/'images').resolve()):raise ValueError('Image escaped review directory')
        if digest(path)!=rec['sha256']:raise ValueError('Image checksum changed')
        with self.lock:self.shown.add((plot,year))
        return path.read_bytes(),'image/png' if path.suffix=='.png' else 'image/jpeg'

    def save(self,payload):
        allowed={'plot_id','year','revision','judgment','note','treatment_status'}
        if not isinstance(payload,dict) or set(payload)-allowed:raise ValueError('Only separate review judgments can be saved')
        plot,year=payload.get('plot_id'),payload.get('year')
        if plot not in self.ids or type(year) is not int or year not in range(2010,2026):raise ValueError('Invalid parcel or year')
        if payload.get('judgment') not in ['agree','disagree','uncertain']:raise ValueError('Select a review judgment')
        if payload.get('treatment_status') not in ['unreviewed','confirmed_new_housing','rejected_new_housing','uncertain']:raise ValueError('Invalid housing judgment')
        note=payload.get('note','')
        if not isinstance(note,str) or len(note)>4000:raise ValueError('Note must contain at most 4,000 characters')
        if type(payload.get('revision')) is not int or payload['revision']<0:raise ValueError('Invalid review revision')
        with self.lock:
            if (plot,year) not in self.shown:raise ValueError('Load this year’s aerial before saving a judgment')
            with closing(sqlite3.connect(self.db_path)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                old=db.execute('SELECT revision FROM judgments WHERE plot_id=? AND year=?',(plot,year)).fetchone()
                if payload['revision']!=(old[0] if old else 0):raise ValueError('A newer judgment exists. Reload this parcel before saving.')
                result={**payload,'revision':payload['revision']+1,'reviewed_utc':now(),
                    'evidence_sha256':self.ready['evidence_hashes'][plot],
                    'model_sha256':self.ready['model_sha256'],'source_panel_identity':self.ready['source_panel_identity'],
                    'image_sha256':self.images[(plot,year,'wide')]['sha256'],
                    'annotation_purpose':'Independent human review; immutable predictions unchanged'}
                content=json.dumps(result,sort_keys=True)
                db.execute('INSERT OR REPLACE INTO judgments VALUES(?,?,?,?)',(plot,year,result['revision'],content))
                db.execute('INSERT INTO history(plot_id,year,payload) VALUES(?,?,?)',(plot,year,content))
                return result

    def get(self,handler,url,token):
        files={'/cmap-temporal-review':('cmap-temporal-review.html','text/html'),
            '/cmap-temporal-review.js':('cmap-temporal-review.js','text/javascript'),
            '/cmap-temporal-review.css':('cmap-temporal-review.css','text/css')}
        if url.path in files:
            name,kind=files[url.path];return handler.send(200,(Path(__file__).parent/'plot_review_web'/name).read_bytes(),kind+'; charset=utf-8')
        query=parse_qs(url.query);path=url.path.removeprefix('/api/cmap-temporal-review/')
        if path=='state':return handler.send(200,dict(items=self.items,codebook=self.codebook,summary=self.summary,selection=self.selection,ready=self.ready,judgments=self.judgments(),token=token))
        if path=='plot':return handler.send(200,self.evidence(query.get('id',[''])[0]))
        if path=='image':
            content,kind=self.image(query.get('id',[''])[0],int(query.get('year',['0'])[0]),query.get('view',['wide'])[0]);return handler.send(200,content,kind)
        if path=='export':return handler.send(200,(self.directory/'inspection_index.csv').read_bytes(),'text/csv; charset=utf-8','cmap_400_parcel_review_index.csv')
        if path=='export-judgments':
            rows=self.judgments();stream=io.StringIO();fields=['plot_id','year','judgment','note','treatment_status','revision','reviewed_utc','model_sha256','image_sha256','evidence_sha256','source_panel_identity','annotation_purpose']
            writer=csv.DictWriter(stream,fieldnames=fields);writer.writeheader();writer.writerows(rows)
            return handler.send(200,stream.getvalue().encode('utf-8-sig'),'text/csv; charset=utf-8','cmap_review_judgments.csv')
        return handler.send(404,{'error':'Unknown CMAP review endpoint'})

    def post(self,handler):
        if handler.path!='/api/cmap-temporal-review/judgment':return handler.send(404,{'error':'Unknown endpoint'})
        try:
            length=int(handler.headers.get('Content-Length','0'))
            if not 0<length<=20000:raise ValueError('Invalid judgment request size')
            return handler.send(200,{'judgment':self.save(json.loads(handler.rfile.read(length)))})
        except (ValueError,TypeError,KeyError) as exc:return handler.send(400,{'error':str(exc)})
        except (OSError,sqlite3.Error):return handler.send(500,{'error':'Save not confirmed. Keep your note and retry.'})
