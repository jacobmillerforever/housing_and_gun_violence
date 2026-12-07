"""Read the immutable sample bundle; human decisions live separately in SQLite."""
from __future__ import annotations
import csv
import io
import json
from pathlib import Path

import pandas as pd

from .plot_year_review import digest


class ReviewBundle:
    def __init__(self, directory):
        self.directory=Path(directory).resolve()
        self.metadata=json.loads((self.directory/'bundle.json').read_text(encoding='utf-8'))
        for name,sha in self.metadata['artifacts'].items():
            if digest(self.directory/name)!=sha:
                raise ValueError('Review bundle artifact changed: '+name)
        self.selection=json.loads((self.directory/'queue.json').read_text(encoding='utf-8'))
        self.ids={r['plot_id'] for r in self.selection}
        self.excluded_ids=set()
        images=pd.read_parquet(self.directory/'image_manifest.parquet')
        self.images={r['image_id']:r for r in json.loads(images.to_json(orient='records'))}

    def evidence(self, identity):
        if identity not in self.ids:
            return None
        path=self.directory/'evidence'/f'{identity}.json'
        expected=self.metadata['evidence_hashes'][identity]
        if digest(path)!=expected:
            raise ValueError('Frozen plot evidence changed')
        return json.loads(path.read_text(encoding='utf-8'))

    def image(self, image_id, view='model'):
        if view not in ('model','context','mask'):
            raise ValueError('Unknown image view')
        record=self.images.get(image_id)
        if record is None:
            raise ValueError('Unknown review image')
        path_key,hash_key=('local_path','image_sha256') if view=='model' else (view+'_path',view+'_sha256')
        if not record.get(path_key) or not record.get(hash_key):
            raise ValueError('Image view unavailable')
        path=(self.directory/record[path_key]).resolve()
        if not path.is_relative_to(self.directory/'images'):
            raise ValueError('Image path escaped the review bundle')
        content=path.read_bytes()
        import hashlib
        if hashlib.sha256(content).hexdigest()!=record[hash_key]:
            raise ValueError('Review image checksum changed')
        return content, 'image/png' if view=='mask' else 'image/jpeg'

    def queue(self, decisions, query='', category='', remaining=False, sample_flags=None, flagged_only=False):
        sample_flags = sample_flags or {}
        reviewed={}
        for d in decisions:
            if d['vacant'] is not None:
                reviewed.setdefault(d['plot_id'],set()).add(d['year'])
        q=query.strip().lower()
        compact=q.replace('-','').replace(' ','')
        items=[]
        active=[r for r in self.selection if r['plot_id'] not in self.excluded_ids]
        for item in active:
            row=dict(item)
            row['sample_flagged'] = bool(sample_flags.get(row['plot_id'], {}).get('flagged'))
            if flagged_only and not row['sample_flagged']:
                continue
            years=reviewed.get(row['plot_id'],set()) & set(row['available_years'])
            row['reviewed_images']=len(years)
            row['remaining_images']=len(row['available_years'])-len(years)
            if category and category not in row['tags'] and category!=row['primary_stratum']:
                continue
            if remaining and row['remaining_images']==0:
                continue
            if q and q not in row['address'].lower() and q not in row['plot_id'] and not any(compact in p for p in row['member_pins']):
                continue
            items.append(row)
        total_available=sum(len(r['available_years']) for r in active)
        total_reviewed=sum(len(reviewed.get(r['plot_id'],set()) & set(r['available_years'])) for r in active)
        complete=sum(bool(r['available_years']) and set(r['available_years']).issubset(reviewed.get(r['plot_id'],set())) for r in active)
        return dict(items=items,total_plots=len(active),original_sample_size=len(self.selection),
            flagged_plots=sum(bool(sample_flags.get(r['plot_id'], {}).get('flagged')) for r in active),
            excluded_plots=len(self.selection)-len(active),total_available_images=total_available,
            reviewed_images=total_reviewed,completed_plots=complete,
            categories=sorted({t for r in active for t in [r['primary_stratum'],*r['tags']]}))

    def export_features(self, decisions):
        features=pd.read_parquet(self.directory/'tabular_features.parquet')
        features=features[~features.plot_id.isin(getattr(self,'excluded_ids',set()))]
        labels=pd.DataFrame([dict(plot_id=d['plot_id'],year=d['year'],human_vacant=d['vacant'],
            image_id=d.get('image_id'),image_sha256=d.get('image_sha256'),
            evidence_sha256=d['evidence_sha256'],reviewed_at_utc=d['reviewed_at_utc']) for d in decisions
            if d['vacant'] is not None and d['plot_id'] in self.ids and d.get('annotation_target')=='displayed_image'],
            columns=['plot_id','year','image_id','image_sha256','human_vacant','evidence_sha256','reviewed_at_utc'])
        result=features.merge(labels,on=['plot_id','year','image_id','image_sha256'],validate='one_to_one')
        return result.to_csv(index=False).encode('utf-8-sig')
