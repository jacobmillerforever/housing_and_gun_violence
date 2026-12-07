"""Same-evidence human/assistant review with strictly separate annotation stores."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pandas as pd

from .plot_year_review import ReviewCatalog, digest
from .plot_context_images import PlotContextImages
from .site_state_review import SiteStateService, SiteStateStore


class _ResponseAdapter:
    def __init__(self, handler, path, transform=None):
        self.handler, self.path, self.transform = handler, path, transform

    def __getattr__(self, name):
        return getattr(self.handler, name)

    def send(self, status, content, kind='application/json; charset=utf-8', download=None):
        if status == 200 and self.transform and isinstance(content, dict):
            content = self.transform(content)
        return self.handler.send(status, content, kind, download)


class PairedSiteReview:
    def __init__(self, root, catalog_path):
        self.root = Path(root)
        self.directory = self.root/'data/interim/research/paired_review_600_v1'
        ready = json.loads((self.directory/'READY.json').read_text())
        for key, name in [('bundle_sha256','bundle.json'),('predictions_sha256','site_predictions.parquet'),
                          ('surroundings_sha256','surroundings_v1/READY.json')]:
            if ready[key] != digest(self.directory/name):
                raise ValueError('Paired-review frozen evidence changed: '+name)
        self.catalog = ReviewCatalog(catalog_path, bundle_directory=self.directory)
        self.wide = PlotContextImages(self.directory/'surroundings_v1', self.catalog.bundle.images)
        frame = pd.read_parquet(self.directory/'site_predictions.parquet')
        self.predictions = {r['image_id']:r for r in json.loads(frame.to_json(orient='records'))}
        self.services = {}
        for who in ('human','assistant'):
            store = SiteStateStore(self.root/'data/annotations/paired_review_600_v1'/who, self.catalog.metadata)
            if store.manifest.get('reviewer_kind') != who:
                raise ValueError('Incorrect paired-review store identity')
            if store.manifest['machine_predictions_sha256'] != ready['predictions_sha256']:
                raise ValueError('Prediction panel changed')
            self.services[who] = SiteStateService(self.catalog, store)
        if self.services['human'].store.db_path == self.services['assistant'].store.db_path:
            raise ValueError('Reviewers require separate databases')
        for image_id, record in self.catalog.bundle.images.items():
            if self.predictions[image_id]['image_sha256'] != record['image_sha256']:
                raise ValueError('Prediction/image identity mismatch')
        self.assets = Path(__file__).parent/'plot_review_web'

    def health(self):
        return dict(plots=len(self.catalog.bundle.ids), surrounding_aerials=True,
                    reviewers={who:service.store.progress() for who,service in self.services.items()})

    def service(self, query):
        who = query.get('reviewer',['human'])[0]
        if who not in self.services:
            raise ValueError('Choose human or assistant reviewer')
        return who, self.services[who]

    def get(self, handler, url, token):
        if url.path in ('/paired-review','/paired-review.js','/paired-review.css'):
            name='paired-review.html' if url.path=='/paired-review' else url.path[1:]
            kind='text/html' if name.endswith('.html') else 'text/css' if name.endswith('.css') else 'text/javascript'
            return handler.send(200,(self.assets/name).read_bytes(),kind+'; charset=utf-8')
        query=parse_qs(url.query)
        who, service=self.service(query)
        session=query.get('session',[''])[0]
        route=url.path.replace('/api/paired-review/','/api/site-state/',1)
        if route=='/api/site-state/export':
            return handler.send(200,service.store.export(),'text/csv; charset=utf-8',
                                'paired_review_600_v1_'+who+'.csv')
        if route=='/api/site-state/image' and query.get('view',[''])[0]=='surroundings':
            image_id=query.get('id',[''])[0]
            row=self.catalog.bundle.images.get(image_id)
            if not row or row['plot_id'] not in service.store.ids:
                raise ValueError('Unknown paired-review image')
            content,mime=self.wide.image(image_id)
            service.store.record_exposure(session,row['plot_id'],int(row['year']),'surroundings_image',
                dict(image_id=image_id,sha256=hashlib.sha256(content).hexdigest(),metadata=self.wide.metadata(image_id)))
            return handler.send(200,content,mime)

        def transform(content):
            if route=='/api/site-state/state':
                content.update(reviewer=who,reviewer_name=service.store.manifest['reviewer_name'])
            if route=='/api/site-state/plot':
                for row in content['years']:
                    image_id=row['annual']['image_id']
                    prediction=self.predictions[image_id]
                    row['prediction']={k:v for k,v in prediction.items() if k.startswith('p_') or
                        k in ('predicted_state','site_state_model_sha256','site_state_prediction_eligible')}
                    row['wide']=self.wide.metadata(image_id)
                    original=self.catalog.bundle.images[image_id]
                    row['original_context_available']=bool(original.get('context_path') and original.get('mask_path'))
                    args=dict(id=image_id,reviewer=who,session=session)
                    row['image_url']='/api/paired-review/image?'+urlencode(args)
                    row['wide']['url']=row['image_url']+'&view=surroundings'
                    service.store.record_exposure(session,content['plot']['plot_id'],row['year'],
                                                  'model_prediction',row['prediction'])
            return content

        return service.get(_ResponseAdapter(handler,route,transform),url._replace(path=route),token)

    def post(self, handler):
        url=urlsplit(handler.path)
        try:
            _, service=self.service(parse_qs(url.query))
        except ValueError as exc:
            return handler.send(400,dict(error=str(exc)))
        route=url.path.replace('/api/paired-review/','/api/site-state/',1)
        return service.post(_ResponseAdapter(handler,route))
