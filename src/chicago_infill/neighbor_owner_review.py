"""A frozen re-review queue that edits the originating human label stores."""
from __future__ import annotations

import csv
import hashlib
import io
import json
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pandas as pd

from .paired_site_review import _ResponseAdapter
from .plot_year_review import digest
from .plot_context_images import PlotContextImages


class NeighborOwnerReview:
    route = 'ownership-review'

    def __init__(self, root, original, paired, *, directory_name='neighbor_owner_review_v1', route='ownership-review'):
        self.root = Path(root).resolve()
        self.directory = self.root/'data/interim/research'/directory_name
        self.route = route
        ready = json.loads((self.directory/'READY.json').read_text())
        for name, checksum in ready['artifacts'].items():
            path = (self.directory/name).resolve()
            if path.parent != self.directory or digest(path) != checksum:
                raise ValueError('Ownership review evidence changed: '+name)
        self.policy = json.loads((self.directory/'policy.json').read_text())
        self.items = json.loads((self.directory/'selection.json').read_text())
        self.by_id = {row['plot_id']: row for row in self.items}
        self.details = json.loads((self.directory/'ownership_evidence.json').read_text())
        self.wide = json.loads((self.directory/'wide_images.json').read_text())
        self.services = {'original': original, 'paired': paired.services['human']}
        frame = pd.read_parquet(self.directory/'predictions.parquet')
        self.predictions = {r['image_id']: r for r in json.loads(frame.to_json(orient='records'))}
        self.images = {}
        for item in self.items:
            service = self.service(item['plot_id'])
            if service.store.manifest.get('reviewer_kind', 'human') != 'human':
                raise ValueError('Ownership re-review requires human annotation stores')
            for iid, row in service.catalog.bundle.images.items():
                if row['plot_id'] != item['plot_id']:
                    continue
                self.images[iid] = row
                prediction = self.predictions.get(iid)
                if prediction and prediction['image_sha256'] != row['image_sha256']:
                    raise ValueError('Ownership review prediction/image mismatch')
                wide = self.wide.get(iid)
                if wide and (wide['plot_id'], wide['year'], wide['model_image_sha256']) != (
                        row['plot_id'], row['year'], row['image_sha256']):
                    raise ValueError('Ownership review wide image mismatch')
        supplement_directory = self.directory/'surroundings_missing_v1'
        if (supplement_directory/'READY.json').is_file():
            supplemental = PlotContextImages(supplement_directory,
                {iid: row for iid, row in self.images.items() if iid not in self.wide})
            self.wide.update({iid: dict(row, absolute_path=str((supplement_directory/row['path']).resolve()))
                              for iid, row in supplemental.records.items() if row['status']=='available'})
        self.assets = Path(__file__).parent/'plot_review_web'

    def refresh_wide(self, identity=None):
        """Expose newly committed aerials while the requested supplement is rendering."""
        if self.route != 'original-review':
            return
        directory = self.directory/'surroundings_missing_v1'
        for iid, image in self.images.items():
            if iid in self.wide or (identity and image['plot_id'] != identity):
                continue
            receipt = directory/'receipts'/(iid+'.json')
            if not receipt.is_file():
                continue
            row = json.loads(receipt.read_text())
            if (row['plot_id'], row['year'], row['model_image_sha256']) != (
                    image['plot_id'], image['year'], image['image_sha256']):
                raise ValueError('New wide aerial does not match the displayed image')
            if row['status'] == 'available':
                self.wide[iid] = dict(row, absolute_path=str((directory/row['path']).resolve()))

    def wide_metadata(self, iid, session):
        wide = self.wide.get(iid)
        pending = self.route == 'original-review' and not (self.directory/'surroundings_missing_v1/READY.json').is_file()
        value = {k:v for k,v in wide.items() if k not in ('absolute_path','path')} if wide else dict(status='pending' if pending else 'unavailable')
        value['url'] = '/api/'+self.route+'/image?'+urlencode(dict(id=iid,session=session,view='surroundings'))
        return value

    def service(self, identity):
        if identity not in self.by_id:
            raise ValueError('Plot is not in the neighbor ownership review')
        return self.services[self.by_id[identity]['source']]

    def health(self):
        self.refresh_wide()
        return dict(plots=len(self.items), flagged_plot_years=self.policy['flagged_plot_years'],
                    active=self.policy['active'], source_plots=self.policy['source_plots'],
                    wide_aerials=len(self.wide), annual_images=len(self.images))

    def queue(self, query):
        q = query.get('q', [''])[0].lower().strip()
        remaining = query.get('remaining', ['0'])[0] == '1'
        started = datetime.fromisoformat(self.policy['created_at_utc'])
        result = []; completed = reviewed = 0
        for item in self.items:
            decisions = self.service(item['plot_id']).store.decisions(item['plot_id'])
            seen = {r['year'] for r in decisions if r.get('site_state') and r.get('reviewer') == 'Jacob'
                    and r.get('reviewer_kind') != 'assistant'
                    and datetime.fromisoformat(r['reviewed_at_utc'].replace('Z', '+00:00')) >= started}
            seen &= set(item['flagged_years'])
            left = len(item['flagged_years'])-len(seen)
            reviewed += len(seen); completed += left == 0
            hay = ' '.join([item['address'], item['plot_id'], *item['member_pins']]).lower()
            if q and q not in hay and q.replace('-', '') not in hay:
                continue
            if remaining and not left:
                continue
            result.append(dict(item, reviewed_images=len(seen), remaining_images=left,
                               rechecked_years=sorted(seen)))
        return dict(items=result, total_plots=len(self.items), completed_plots=completed,
                    total_available_images=self.policy['flagged_plot_years'],
                    progress=dict(reviewed_images=reviewed))

    def get(self, handler, url, token):
        if url.path == '/'+self.route:
            return handler.send(200, (self.assets/(self.route+'.html')).read_bytes(), 'text/html; charset=utf-8')
        query = parse_qs(url.query)
        if query.get('reviewer', ['human'])[0] != 'human':
            raise ValueError('This queue edits Jacob human labels only')
        route = url.path.replace('/api/'+self.route+'/', '/api/site-state/', 1)
        session = query.get('session', [''])[0]
        if route == '/api/site-state/queue':
            return handler.send(200, self.queue(query))
        if route == '/api/site-state/export':
            rows = []
            for service in self.services.values():
                rows.extend(r for r in csv.DictReader(io.StringIO(service.store.export().decode('utf-8-sig')))
                            if r['plot_id'] in self.by_id)
            buf = io.StringIO(newline='')
            writer = csv.DictWriter(buf, fieldnames=list(rows[0]) if rows else ['plot_id', 'year', 'site_state'])
            writer.writeheader(); writer.writerows(rows)
            return handler.send(200, buf.getvalue().encode('utf-8-sig'), 'text/csv; charset=utf-8', self.route+'.csv')
        identity = query.get('id', [''])[0]
        if route == '/api/site-state/wide':
            self.service(identity)
            self.refresh_wide(identity)
            return handler.send(200, {iid:self.wide_metadata(iid,session) for iid,row in self.images.items()
                                     if row['plot_id'] == identity})
        if route == '/api/site-state/plot':
            self.refresh_wide(identity)
        if route == '/api/site-state/image':
            image = self.images.get(identity)
            if image is None:
                raise ValueError('Image is not in the neighbor ownership review')
            service = self.service(image['plot_id'])
            if query.get('view', [''])[0] == 'surroundings':
                wide = self.wide.get(identity)
                if not wide:
                    raise ValueError('Expanded aerial is not available')
                path = Path(wide['absolute_path']).resolve()
                if not path.is_relative_to(self.root/'data/interim/research'):
                    raise ValueError('Wide image escaped the saved evidence directory')
                content = path.read_bytes()
                if hashlib.sha256(content).hexdigest() != wide['sha256']:
                    raise ValueError('Expanded aerial checksum changed')
                service.store.record_exposure(session, image['plot_id'], int(image['year']),
                    'surroundings_image', dict(image_id=identity, sha256=wide['sha256'], metadata=wide))
                return handler.send(200, content, 'image/jpeg')
        elif route in ('/api/site-state/state', '/api/site-state/rubric'):
            service = self.services['original']
        else:
            service = self.service(identity)

        def transform(content):
            if route == '/api/site-state/state':
                content.update(reviewer='human', reviewer_name='Jacob', plots=len(self.items),
                               available_images=self.policy['flagged_plot_years'], progress=self.queue({})['progress'])
            elif route == '/api/site-state/plot':
                content['ownership_review'] = {k: v for k, v in self.details[identity].items() if k != 'years'}
                for row in content['years']:
                    iid = row['annual']['image_id']; original = self.images[iid]
                    p = self.predictions.get(iid, dict(site_state_prediction_eligible=False))
                    row['prediction'] = {k: v for k, v in p.items() if k.startswith('p_') or
                        k in ('predicted_state', 'model_sha256', 'site_state_prediction_eligible')}
                    row['ownership_flagged'] = row['year'] in self.by_id[identity]['flagged_years']
                    row['original_context_available'] = bool(original.get('context_path') and original.get('mask_path'))
                    row['image_url'] = '/api/'+self.route+'/image?'+urlencode(dict(id=iid, session=session))
                    row['wide'] = self.wide_metadata(iid,session)
                    service.store.record_exposure(session, identity, row['year'], 'model_prediction', row['prediction'])
            elif route == '/api/site-state/context':
                year = int(query['year'][0])
                detail = dict(year=year, matches=self.details[identity]['years'].get(str(year), []),
                              flagged=year in self.by_id[identity]['flagged_years'])
                if self.route == 'original-review':
                    detail['selection_reasons'] = self.details[identity]['year_reasons'].get(str(year), [])
                content['ownership_review'] = detail
                service.store.record_exposure(session, identity, year,
                    'review_selection_context' if self.route == 'original-review' else 'adjacent_ownership_context', detail)
            return content

        return service.get(_ResponseAdapter(handler, route, transform), url._replace(path=route), token)

    def post(self, handler):
        url = urlsplit(handler.path)
        if url.path != '/api/'+self.route+'/decision':
            return handler.send(404, dict(error='Unknown ownership review endpoint'))
        try:
            if parse_qs(url.query).get('reviewer', ['human'])[0] != 'human':
                raise ValueError('This queue edits Jacob human labels only')
            size = int(handler.headers.get('Content-Length', '0'))
            if not 0 < size <= 20000:
                raise ValueError('Invalid request size')
            body = handler.rfile.read(size)
            payload = json.loads(body)
            if not isinstance(payload, dict) or payload.get('reviewer') != 'Jacob':
                raise ValueError('Expected a Jacob human decision')
            service = self.service(payload.get('plot_id', ''))
            adapter = _ResponseAdapter(handler, '/api/site-state/decision')
            adapter.rfile = io.BytesIO(body)
            return service.post(adapter)
        except (ValueError, TypeError, KeyError) as exc:
            return handler.send(400, dict(error=str(exc)))
