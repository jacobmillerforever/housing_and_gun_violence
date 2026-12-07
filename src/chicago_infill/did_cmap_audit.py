"""Read-only inspection of frozen DiD histories and same-year CMAP disagreements."""
from __future__ import annotations

import json
import csv
import io
import sqlite3
import threading
from pathlib import Path
from urllib.parse import parse_qs

from .plot_year_review import digest, add_class_descriptions, now, ConflictError
from .plot_review_bundle import ReviewBundle
from .plot_context_images import PlotContextImages

SURVEY_YEARS = (2010, 2015, 2020, 2023)
STATE_NAMES = {
    'R': 'Housing present', 'N': 'Nonresidential principal building',
    'B': 'Principal building with unknown use', 'C': 'Construction or demolition in progress',
    'A': 'Accessory structure only', 'Y': 'Side yard', 'O': 'Other active open-land use',
    'V': 'Unused vacant land',
}


def comparison(prediction, cmap):
    """Do not turn missing predictions/coverage into nonvacancy or an agreement."""
    state = prediction.get('predicted_state')
    eligible = bool(prediction.get('site_state_prediction_eligible')) and state in STATE_NAMES
    coverage = cmap.get('coverage_share')
    unclassified = cmap.get('unclassified_share')
    known = coverage - unclassified if coverage is not None and unclassified is not None else None
    share = cmap.get('vacant_share')
    comparable = eligible and known is not None and known >= .99 and share is not None
    cm_vacant = share >= .5 if share is not None else None
    model_vacant = state == 'V' if eligible else None
    if not comparable:
        reason = ('Site-state prediction is unavailable or excluded.' if not eligible else
                  'Less than 99% of the plot has known CMAP land use; no vacancy comparison is assigned.')
        status = 'not_comparable'
    else:
        status = ('model_only' if model_vacant else 'cmap_only') if model_vacant != cm_vacant else 'agreement'
        reason = (f"Model: {state} — {STATE_NAMES[state]}. CMAP maps {share * 100:.1f}% of the plot "
                  f"as vacant land, {'at or above' if cm_vacant else 'below'} the 50% threshold.")
        if status == 'model_only':
            reason += f" Its dominant land use is {cmap.get('major_name', 'unavailable')} ({cmap.get('major_code', 'unknown')})."
        elif status == 'cmap_only':
            reason += f" {state} is excluded from the model's unused-vacant-land definition."
    return dict(status=status, comparable=comparable, model_vacant=model_vacant,
                cmap_vacant=cm_vacant, known_coverage_share=known, reason=reason)


class DidCmapAuditService:
    def __init__(self, catalog, directory):
        self.directory = Path(directory).resolve()
        self.catalog = catalog
        self.ready = json.loads((self.directory/'READY.json').read_text(encoding='utf-8'))
        self.is_comparison = self.ready['version'] == 'embedding-disagreement-review-100-v1'
        for name, sha in self.ready['artifacts'].items():
            if digest(self.directory/name) != sha:
                raise ValueError('Audit artifact changed: '+name)
        self.bundle = ReviewBundle(self.directory)
        supplement = self.directory/'surroundings_v1'
        self.surroundings = PlotContextImages(supplement, self.bundle.images) if (supplement/'READY.json').exists() else None
        if self.bundle.metadata['source_catalog_sha256'] != digest(catalog.path):
            raise ValueError('Audit source catalog changed')
        self.context = json.loads((self.directory/'audit_context.json').read_text(encoding='utf-8'))
        self.summary = json.loads((self.directory/'audit_summary.json').read_text(encoding='utf-8'))
        self.report = json.loads((self.directory/'selection_report.json').read_text(encoding='utf-8'))
        self.items = [{**r, **self.context[r['plot_id']]['selection']} for r in self.bundle.selection]
        self.items.sort(key=lambda r:r['display_order'])
        for item in self.items:
            item['checkable_years'] = [int(y) for y,r in self.context[item['plot_id']]['years'].items()
                if r['site_state_prediction_eligible'] and self.bundle.images[r['image_id']]['image_status']=='available']
        self.cache = {}
        self.lock = threading.RLock()
        self.shown = set()
        root = Path(catalog.metadata['source_root'])/'data/annotations'
        self.feedback = (ModelComparisonFeedbackStore(root/'embedding_disagreement_review_v1') if self.is_comparison
                         else AuditFeedbackStore(root/'did_cmap_audit_v1'))

    def plot(self, identity):
        if identity not in self.bundle.ids:
            raise ValueError('Plot is not in this active inspection sample')
        with self.lock:
            if identity not in self.cache:
                value = add_class_descriptions(self.bundle.evidence(identity))
                if self.catalog.commercial:
                    value = self.catalog.commercial.apply(value)
                audit = self.context[identity]
                value['audit'] = audit
                value['plot']['geography'] = audit['geography']
                for row in value['years']:
                    for key in ('image_url', 'context_url', 'mask_url'):
                        if row.get(key):
                            row[key] = row[key].replace('/api/image', '/api/did-cmap/image')
                    row['site_model'] = audit['years'][str(row['year'])]
                    row['surroundings'] = self.surroundings.metadata(row['site_model']['image_id']) if self.surroundings else None
                    # The old viewer's vacant-only CMAP overlay is not the full inventory.
                    row['cmap'] = audit['cmap'].get(str(row['year']))
                if len(self.cache) >= 16:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[identity] = value
            return {**self.cache[identity], 'feedback':self.feedback.records(identity)}

    def get(self, handler, url, token):
        files = {'/did-cmap':('did-cmap.html','text/html'), '/did-cmap.js':('did-cmap.js','text/javascript'),
                 '/did-cmap.css':('did-cmap.css','text/css')}
        if url.path in files:
            name, kind = files[url.path]
            if self.is_comparison and name in ('did-cmap.html','did-cmap.js'):
                name = name.replace('did-cmap','embedding-comparison')
            return handler.send(200, (Path(__file__).parent/'plot_review_web'/name).read_bytes(), kind+'; charset=utf-8')
        q = parse_qs(url.query)
        if url.path == '/api/did-cmap/state':
            return handler.send(200, dict(items=self.items, summary=self.summary, report=self.report, state_names=STATE_NAMES,
                token=token, feedback=self.feedback.records()))
        if url.path == '/api/did-cmap/plot':
            return handler.send(200, self.plot(q.get('id',[''])[0]))
        if url.path == '/api/did-cmap/image':
            identity, view = q.get('id',[''])[0], q.get('view',['model'])[0]
            if view == 'surroundings':
                if self.surroundings is None:
                    raise ValueError('Surrounding imagery is not available')
                content, kind = self.surroundings.image(identity)
            else:
                content, kind = self.bundle.image(identity, view)
            if view in ('model','surroundings'):
                with self.lock:
                    self.shown.add(identity)
            return handler.send(200, content, kind)
        if url.path == '/api/did-cmap/export-feedback':
            return handler.send(200, self.feedback.export(), 'text/csv; charset=utf-8', 'site_state_agreement_checks.csv')
        if url.path == '/api/did-cmap/export':
            return handler.send(200, (self.directory/'inspection_index.csv').read_bytes(),
                                'text/csv; charset=utf-8', 'active_plot_inspection_index.csv')
        return handler.send(404, {'error':'Unknown inspection endpoint'})

    def post(self, handler):
        if handler.path != '/api/did-cmap/feedback':
            return handler.send(404, {'error':'Unknown inspection endpoint'})
        try:
            size = int(handler.headers.get('Content-Length','0'))
            if not 0 < size <= 4000:
                raise ValueError('Invalid feedback request')
            payload = json.loads(handler.rfile.read(size))
            if not isinstance(payload,dict) or set(payload)-{'plot_id','year','judgment','revision'}:
                raise ValueError('Only an agreement check is accepted; model assignments cannot be edited')
            identity, year = payload.get('plot_id'), payload.get('year')
            if identity not in self.bundle.ids or type(year) is not int or year not in range(2010,2026):
                raise ValueError('Unknown plot-year')
            row = self.context[identity]['years'][str(year)]
            if not row['site_state_prediction_eligible']:
                raise ValueError('No site-state prediction to check for this year')
            with self.lock:
                if row['image_id'] not in self.shown:
                    raise ValueError('Load this plot-year aerial or model crop before recording a check')
            self.bundle.image(row['image_id'])
            saved = self.feedback.save(row, payload.get('judgment'), payload.get('revision'))
            return handler.send(200, {'feedback':saved})
        except ConflictError as exc:
            return handler.send(409, {'error':str(exc)})
        except (ValueError, TypeError, KeyError) as exc:
            return handler.send(400, {'error':str(exc)})
        except (OSError, sqlite3.Error):
            return handler.send(500, {'error':'Agreement check was not confirmed saved. Please retry.'})


class AuditFeedbackStore:
    """Judgments about immutable predictions; never a replacement class or training label."""
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True,exist_ok=True)
        self.path = self.directory/'agreement_checks.sqlite3'
        with sqlite3.connect(self.path) as con:
            con.execute('''CREATE TABLE IF NOT EXISTS checks (
                plot_id TEXT NOT NULL, year INTEGER NOT NULL, image_id TEXT NOT NULL,
                image_sha256 TEXT NOT NULL, model_sha256 TEXT NOT NULL, predicted_state TEXT NOT NULL,
                judgment TEXT, revision INTEGER NOT NULL, updated_at_utc TEXT NOT NULL,
                PRIMARY KEY(plot_id,year), CHECK(judgment IN ('agree','disagree') OR judgment IS NULL))''')
            con.execute('CREATE TABLE IF NOT EXISTS events (payload TEXT NOT NULL)')

    def records(self, identity=None):
        with sqlite3.connect(self.path) as con:
            con.row_factory = sqlite3.Row
            sql='SELECT * FROM checks'+(' WHERE plot_id=?' if identity else '')+' ORDER BY plot_id,year'
            return [dict(r) for r in con.execute(sql,[identity] if identity else [])]

    def save(self, prediction, judgment, revision):
        if judgment not in ('agree','disagree',None) or type(revision) is not int or revision<0:
            raise ValueError('Choose agree, disagree, or clear the check')
        frozen = {k:prediction[k] for k in ('plot_id','year','image_id','image_sha256','model_sha256','predicted_state')}
        with sqlite3.connect(self.path) as con:
            con.row_factory=sqlite3.Row
            con.execute('BEGIN IMMEDIATE')
            previous=con.execute('SELECT * FROM checks WHERE plot_id=? AND year=?',[frozen['plot_id'],frozen['year']]).fetchone()
            if revision != (previous['revision'] if previous else 0):
                raise ConflictError('This check changed in another tab. Reload the plot before saving.')
            if previous and any(previous[k]!=v for k,v in frozen.items()):
                raise ValueError('Frozen prediction identity changed; the check was not saved')
            saved={**frozen,'judgment':judgment,'revision':revision+1,'updated_at_utc':now()}
            con.execute('INSERT OR REPLACE INTO checks VALUES (?,?,?,?,?,?,?,?,?)',list(saved.values()))
            con.execute('INSERT INTO events VALUES (?)',[json.dumps(saved,sort_keys=True)])
        return saved

    def export(self):
        buf=io.StringIO(newline='')
        fields=['plot_id','year','image_id','image_sha256','model_sha256','predicted_state','judgment','revision','updated_at_utc']
        writer=csv.DictWriter(buf,fieldnames=fields);writer.writeheader();writer.writerows(self.records())
        return buf.getvalue().encode('utf-8')


class ModelComparisonFeedbackStore:
    """Store judgments bound to both immutable models, separately from old checks/labels."""
    def __init__(self, directory):
        self.directory=Path(directory).resolve();self.directory.mkdir(parents=True,exist_ok=True)
        self.path=self.directory/'model_comparison_checks.sqlite3'
        with sqlite3.connect(self.path) as con:
            con.execute('CREATE TABLE IF NOT EXISTS checks (plot_id TEXT, year INTEGER, payload TEXT NOT NULL, PRIMARY KEY(plot_id,year))')
            con.execute('CREATE TABLE IF NOT EXISTS events (payload TEXT NOT NULL)')

    def records(self, identity=None):
        with sqlite3.connect(self.path) as con:
            rows=con.execute('SELECT payload FROM checks'+(' WHERE plot_id=?' if identity else '')+' ORDER BY plot_id,year',[identity] if identity else [])
            return [json.loads(row[0]) for row in rows]

    def save(self, prediction, judgment, revision):
        if judgment not in ('old','new','both','neither','uncertain',None) or type(revision) is not int or revision<0:
            raise ValueError('Choose previous model, embeddings model, both, neither, or unsure')
        old=prediction['old_model']
        frozen={k:prediction[k] for k in ('plot_id','year','image_id','image_sha256')}
        frozen.update(old_model_sha256=old['model_sha256'],new_model_sha256=prediction['model_sha256'],
            old_state=old['predicted_state'],new_state=prediction['predicted_state'])
        if any(old[k]!=prediction[k] for k in ('plot_id','year','image_id','image_sha256')):
            raise ValueError('Models do not reference the same image')
        if judgment=='both' and frozen['old_state']!=frozen['new_state']:
            raise ValueError('Both labels differ; choose a model, neither, or unsure')
        with sqlite3.connect(self.path) as con:
            con.execute('BEGIN IMMEDIATE')
            row=con.execute('SELECT payload FROM checks WHERE plot_id=? AND year=?',[frozen['plot_id'],frozen['year']]).fetchone()
            previous=json.loads(row[0]) if row else None
            if revision != (previous['revision'] if previous else 0):
                raise ConflictError('This check changed in another tab. Reload the plot before saving.')
            if previous and any(previous[k]!=v for k,v in frozen.items()):
                raise ValueError('Frozen comparison identity changed; the check was not saved')
            saved={**frozen,'judgment':judgment,'revision':revision+1,'updated_at_utc':now()}
            payload=json.dumps(saved,sort_keys=True)
            con.execute('INSERT OR REPLACE INTO checks VALUES (?,?,?)',[frozen['plot_id'],frozen['year'],payload])
            con.execute('INSERT INTO events VALUES (?)',[payload])
        return saved

    def export(self):
        buf=io.StringIO(newline='')
        fields=['plot_id','year','image_id','image_sha256','old_model_sha256','new_model_sha256','old_state','new_state','judgment','revision','updated_at_utc']
        writer=csv.DictWriter(buf,fieldnames=fields);writer.writeheader();writer.writerows(self.records())
        return buf.getvalue().encode('utf-8')
