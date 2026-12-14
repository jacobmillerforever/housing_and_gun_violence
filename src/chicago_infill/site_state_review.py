"""Versioned categorical image annotations, isolated from legacy labels and predictions."""
from __future__ import annotations

import csv
import hashlib
import html
import io
import json
from pathlib import Path
import re
import shutil
import sqlite3
from urllib.parse import parse_qs, urlencode

from .plot_year_review import DecisionStore, ConflictError, canonical, digest, now


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, default=str) + '\n', encoding='utf-8')


def table_checksums(connection):
    result = {}
    for (table,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"):
        rows = connection.execute('SELECT * FROM "' + table.replace('"', '""') + '" ORDER BY rowid').fetchall()
        result[table] = dict(rows=len(rows), sha256=hashlib.sha256(canonical(rows).encode()).hexdigest())
    return result


def prepare_pass(catalog, legacy_store, output, schema_path, guide_path, expected_plots=600):
    """Idempotent freeze. No legacy decision is copied into the new annotation DB."""
    output = Path(output).resolve()
    if output == legacy_store.output or output.is_relative_to(legacy_store.output):
        raise ValueError('The new pass must have its own annotation directory')
    if not catalog.bundle or len(catalog.bundle.ids) != expected_plots:
        raise ValueError('Expected the unchanged original labeling roster')
    output.mkdir(parents=True, exist_ok=True)
    manifest_path = output / 'pass.json'
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        if manifest['bundle_sha256'] != digest(catalog.bundle.directory / 'bundle.json'):
            raise ValueError('Existing pass belongs to another frozen sample')
        return manifest
    if (output / 'decisions.sqlite3').exists():
        raise ValueError('Refusing to initialize over an unbound annotation database')
    stamp = now().replace(':', '').replace('-', '').replace('.', '_')
    archive = legacy_store.output / 'archives' / (stamp + '_before_site_state_v1')
    archive.mkdir(parents=True, exist_ok=False)
    with legacy_store.lock, legacy_store.connect() as source, sqlite3.connect(archive / 'decisions.sqlite3') as destination:
        source.backup(destination)
        before = table_checksums(destination)
        with (archive / 'hand_labels.jsonl').open('w', encoding='utf-8') as handle:
            for pid, year, annotation, revision in destination.execute('SELECT plot_id,year,annotation,revision FROM decisions ORDER BY plot_id,year'):
                handle.write(canonical(dict(json.loads(annotation), plot_id=pid, year=year, revision=revision)) + '\n')
        with (archive / 'events.jsonl').open('w', encoding='utf-8') as handle:
            destination.row_factory = sqlite3.Row
            for row in destination.execute('SELECT * FROM events ORDER BY id'):
                handle.write(canonical(dict(row)) + '\n')
    observations = legacy_store.output / 'plot_observations.json'
    if observations.exists():
        shutil.copyfile(observations, archive / observations.name)
    write_json(archive / 'manifest.json', dict(created_at_utc=now(), source=str(legacy_store.db_path),
        purpose='Immutable original binary labels before site-state pass', tables=before,
        artifacts={p.name:digest(p) for p in archive.iterdir() if p.is_file()}))
    shutil.copyfile(schema_path, output / 'rubric.json')
    shutil.copyfile(guide_path, output / 'rubric.md')
    write_json(output / 'roster.json', catalog.bundle.selection)
    manifest = dict(pass_id='site-state-labeling-v1', created_at_utc=now(),
        authorization='User requested a fresh pass for the same 600 plots; preserve old labels separately.',
        annotation_purpose='site_state', bundle_directory=str(catalog.bundle.directory),
        bundle_sha256=digest(catalog.bundle.directory / 'bundle.json'),
        plots=len(catalog.bundle.ids), available_images=sum(len(r['available_years']) for r in catalog.bundle.selection),
        years=catalog.metadata['years'], legacy_archive=str(archive),
        legacy_archive_manifest_sha256=digest(archive / 'manifest.json'),
        original_labels_prefilled=False, model_scores_shown=False,
        excluded_plots_retained=True, automatic_year_propagation=False,
        artifacts={name:digest(output / name) for name in ('rubric.json', 'rubric.md', 'roster.json')})
    write_json(manifest_path, manifest)
    return manifest


class SiteStateStore(DecisionStore):
    def __init__(self, output, metadata):
        output = Path(output).resolve()
        self.manifest = json.loads((output / 'pass.json').read_text(encoding='utf-8'))
        for name, checksum in self.manifest['artifacts'].items():
            if digest(output / name) != checksum:
                raise ValueError('Frozen site-state pass changed: ' + name)
        self.roster = json.loads((output / 'roster.json').read_text(encoding='utf-8'))
        self.ids = {r['plot_id'] for r in self.roster}
        self.rubric = json.loads((output / 'rubric.json').read_text(encoding='utf-8'))
        self.labels = {r['code']:r for r in self.rubric['labels']}
        self.instructions = {}
        for line in (output/'rubric.md').read_text(encoding='utf-8').splitlines():
            if line.startswith('|'):
                cells=[cell.strip() for cell in line.strip('|').split('|')]
                if len(cells)==3 and cells[0] in self.labels and cells[0] not in self.instructions:
                    self.instructions[cells[0]]=cells[2]
        super().__init__(output, metadata, purpose='site_state')
        binding = digest(output / 'pass.json')
        with self.connect() as con:
            previous = con.execute("SELECT value FROM settings WHERE key='site_pass'").fetchone()
            if previous and previous[0] != binding:
                raise ValueError('Site-state pass metadata changed')
            con.execute("INSERT OR IGNORE INTO settings VALUES ('site_pass',?)", [binding])
            con.execute('''CREATE TABLE IF NOT EXISTS exposures(session TEXT,plot_id TEXT,year INTEGER,
                kind TEXT,sha256 TEXT,created_at TEXT,PRIMARY KEY(session,plot_id,year,kind,sha256))''')

    def progress(self):
        # Read only summary fields; evidence-exposure histories can be large.
        with self.lock, self.connect() as con:
            rows=con.execute("""SELECT plot_id,json_extract(annotation,'$.site_state'),
                json_extract(annotation,'$.label_origin'),json_extract(annotation,'$.reviewer_kind')
                FROM decisions WHERE json_extract(annotation,'$.site_state') IS NOT NULL""").fetchall()
        counts = {k:sum(r[1]==k for r in rows) for k in self.labels}
        converted=sum(r[2]=='legacy_label_and_residential_card_rule' for r in rows)
        assistant=sum(r[3]=='assistant' for r in rows)
        return dict(reviewed_images=len(rows), reviewed_plots=len({r[0] for r in rows}), counts=counts,
                    converted_images=converted,manually_labeled_images=len(rows)-converted-assistant,
                    assistant_reviewed_images=assistant)

    def reviewed_years(self):
        with self.lock, self.connect() as con:
            return con.execute("SELECT plot_id,year FROM decisions WHERE json_extract(annotation,'$.site_state') IS NOT NULL").fetchall()

    def record_exposure(self, session, identity, year, kind, payload):
        if not re.fullmatch(r'[A-Za-z0-9_-]{16,100}', session):
            raise ValueError('Invalid labeling session')
        encoded = canonical(payload)
        checksum = hashlib.sha256(encoded.encode()).hexdigest()
        with self.lock, self.connect() as con:
            con.execute('INSERT OR IGNORE INTO evidence VALUES (?,?)', (checksum, encoded))
            con.execute('INSERT OR IGNORE INTO exposures VALUES (?,?,?,?,?,?)',
                        (session, identity, year, kind, checksum, now()))
        return checksum

    def save(self, payload, evidence):
        identity = payload.get('plot_id')
        year = payload.get('year')
        code = payload.get('site_state')
        if identity not in self.ids or evidence['plot']['plot_id'] != identity:
            raise ValueError('Plot is not in this frozen labeling pass')
        if type(year) is not int or year not in self.metadata['years']:
            raise ValueError('Unknown image year')
        row = next((r for r in evidence['years'] if r['year']==year), None)
        if not row:
            raise ValueError('Unknown image year')
        if code is not None and code not in self.labels:
            raise ValueError('Choose a state from the saved rubric')
        revision = payload.get('revision', 0)
        if type(revision) is not int or revision < 0:
            raise ValueError('Invalid revision')
        notes, reviewer = payload.get('notes', ''), payload.get('reviewer', 'Jacob')
        reviewer = self.manifest.get('reviewer_name', reviewer)
        if not isinstance(notes, str) or len(notes)>4000 or not isinstance(reviewer, str) or len(reviewer)>100:
            raise ValueError('Invalid notes or reviewer')
        annual = row.get('annual') or {}
        image_id, image_sha = annual.get('image_id'), row.get('image_sha256')
        if code is not None and (row.get('image_status')!='available' or not image_id or not image_sha or
                payload.get('image_id')!=image_id or payload.get('displayed_image_sha256')!=image_sha):
            raise ValueError('A verified displayed image is required, including for U and X')
        if payload.get('secondary_flags', []) not in ([], None):
            raise ValueError('Secondary flags are not enabled in this pass')
        with self.lock, self.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            previous = con.execute('SELECT annotation,revision FROM decisions WHERE plot_id=? AND year=?', (identity, year)).fetchone()
            if revision != (previous[1] if previous else 0):
                raise ConflictError('This image changed in another tab. Reload before saving.')
            exposures = [dict(year=y,kind=k,sha256=s,provided_at_utc=t) for y,k,s,t in con.execute(
                'SELECT year,kind,sha256,created_at FROM exposures WHERE session=? AND plot_id=? ORDER BY created_at,year,kind',
                (payload.get('session',''), identity))]
            if code is not None and not any(e['year']==year and e['kind']=='model_image' for e in exposures):
                raise ValueError('Load this image in this labeling session before saving')
            prediction = row.get('visible_prediction')
            if code is not None and prediction and not any(e['year']==year and e['kind']=='outline_image' for e in exposures):
                raise ValueError('Wait for the parcel outline to load before labeling')
            if code is not None and self.manifest.get('pass_id','').startswith('paired-review-'):
                provided={e['kind'] for e in exposures if e['year']==year}
                if not {'model_prediction','administrative_context','surroundings_image'} <= provided:
                    raise ValueError('Load the prediction, wide aerial and historical records for this year before saving')
            # Keep all source evidence privately for reproducibility; the UI only receives whitelisted fields.
            snapshot = dict(plot=evidence['plot'], year=row, source_versions=evidence.get('source_versions'),
                            exposures=exposures, pass_manifest_sha256=digest(self.output/'pass.json'))
            encoded = canonical(snapshot)
            checksum = hashlib.sha256(encoded.encode()).hexdigest()
            derived = self.labels[code]['derived_targets'] if code else dict(unused_vacant_land=None,housing_present=None)
            annotation = dict(site_state=code, site_state_label=self.labels[code]['label'] if code else None,
                **derived, notes=notes, reviewer=reviewer, reviewed_at_utc=now(), annotation_purpose=self.purpose,
                label_origin=('assistant_site_state_review' if self.manifest.get('reviewer_kind')=='assistant' else 'human_site_state_review'),
                reviewer_kind=self.manifest.get('reviewer_kind','human'),
                model_assisted=bool(prediction or self.manifest.get('model_scores_shown') or
                                    any(e['kind']=='model_prediction' for e in exposures)),
                machine_predictions_sha256=prediction['histories_sha256'] if prediction else self.manifest.get('machine_predictions_sha256'),
                independent_image_only_validation=False,
                annotation_target='displayed_image', rubric_version=self.rubric['rubric_version'],
                rubric_sha256=self.manifest['artifacts']['rubric.json'], pass_id=self.manifest['pass_id'],
                dataset_version=self.metadata['dataset_version'], image_id=image_id, image_sha256=image_sha,
                imagery_acquisition_date=annual.get('imagery_acquisition_date'),
                imagery_date_precision=annual.get('imagery_date_precision'), member_pins=evidence['plot']['member_pins'],
                spatial_split=annual.get('spatial_split'), population_excluded=bool(evidence['plot'].get('population',{}).get('excluded')),
                evidence_sha256=checksum, context_provided=any(e['kind']=='administrative_context' for e in exposures),
                evidence_exposures=exposures)
            if previous:
                old=json.loads(previous[0])
                for field in ('legacy_label_reference','conversion_batch_id','rule_id'):
                    if field in old: annotation[field]=old[field]
            value = canonical(annotation)
            con.execute('INSERT OR IGNORE INTO evidence VALUES (?,?)', (checksum, encoded))
            con.execute('INSERT OR REPLACE INTO decisions VALUES (?,?,?,?)', (identity,year,value,revision+1))
            con.execute('INSERT INTO events(plot_id,year,before_json,after_json,created_at) VALUES (?,?,?,?,?)',
                        (identity,year,previous[0] if previous else None,value,annotation['reviewed_at_utc']))
        return dict(annotation, plot_id=identity, year=year, revision=revision+1)

    def export(self):
        fields = ['plot_id','year','site_state','site_state_label','unused_vacant_land','housing_present','notes','reviewer',
            'image_id','image_sha256','imagery_acquisition_date','imagery_date_precision','member_pins','spatial_split',
            'population_excluded','context_provided','evidence_exposures','rubric_version','rubric_sha256','pass_id',
            'annotation_purpose','annotation_target','dataset_version','evidence_sha256','reviewed_at_utc','revision',
            'label_origin','reviewer_kind','model_assisted','machine_predictions_sha256','rule_id','conversion_batch_id','legacy_label_reference','administrative_rule_applied','independent_image_only_validation']
        buf = io.StringIO(newline='')
        writer = csv.DictWriter(buf, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        for row in sorted(self.decisions(), key=lambda r:(r['plot_id'],r['year'])):
            if row.get('site_state') is None:
                continue
            for k,v in list(row.items()):
                if isinstance(v,(dict,list)):
                    row[k]=canonical(v)
                elif isinstance(v,str) and v.lstrip().startswith(('=','+','-','@')):
                    row[k]="'"+v
            writer.writerow(row)
        return buf.getvalue().encode('utf-8-sig')


ADMIN_FIELDS = ('year','addresses','characteristics','universe','values','cmap','city_permits','assessor_permits',
                'annual_exempt_owners','ownership_events','zoning','tax_sales','commercial_assessor')


def guide_html(markdown):
    """Small escaped renderer for the frozen, local rubric (no raw HTML execution)."""
    def inline(s):
        s = html.escape(s)
        s = re.sub(r'\[([^\]]+)\]\((https://[^\s)]+)\)', r'<a href="\2" target="_blank" rel="noopener noreferrer">\1</a>', s)
        return re.sub(r'\*\*([^*]+)\*\*', r'<strong>\1</strong>', s)
    blocks=[]
    table=False
    for line in markdown.splitlines():
        if line.startswith('|'):
            if re.match(r'^\|[-: |]+\|$',line):
                continue
            if not table:
                blocks.append('<table>'); table=True
            blocks.append('<tr>'+''.join('<td>'+inline(c.strip())+'</td>' for c in line.strip('|').split('|'))+'</tr>')
        else:
            if table:
                blocks.append('</table>');table=False
            if line.startswith('#'):
                level=min(4,len(line)-len(line.lstrip('#'))+1)
                blocks.append(f'<h{level}>'+inline(line.lstrip('# ').strip())+f'</h{level}>')
            elif line.strip():
                blocks.append('<p>'+inline(line)+'</p>')
    if table: blocks.append('</table>')
    return ''.join(blocks)


class SiteStateService:
    def __init__(self, catalog, store):
        self.catalog, self.store = catalog, store
        if catalog.bundle.ids != store.ids or digest(catalog.bundle.directory/'bundle.json') != store.manifest['bundle_sha256']:
            raise ValueError('Site-state sample differs from original frozen 600')
        self.assets = Path(__file__).parent/'plot_review_web'
        self._evidence_cache={}

    def evidence(self, identity):
        if identity not in self.store.ids:
            raise ValueError('Unknown plot in this pass')
        with self.store.lock:
            if identity not in self._evidence_cache:
                if len(self._evidence_cache)>=8:self._evidence_cache.pop(next(iter(self._evidence_cache)))
                self._evidence_cache[identity]=self.catalog.evidence(identity)
            return self._evidence_cache[identity]

    def queue(self, query):
        reviews={}
        for identity, year in self.store.reviewed_years():
            reviews.setdefault(identity,set()).add(year)
        result=[]; completed=0
        q=query.get('q',[''])[0].lower().strip()
        remaining=query.get('remaining',['0'])[0]=='1'
        for row in self.store.roster:
            seen=reviews.get(row['plot_id'],set()) & set(row['available_years'])
            left=len(row['available_years'])-len(seen)
            completed+=bool(row['available_years']) and left==0
            public={k:row[k] for k in ('plot_id','address','member_pins','available_years','display_order')}
            public.update(reviewed_images=len(seen),remaining_images=left,
                          population_excluded=row['plot_id'] in self.catalog.bundle.excluded_ids)
            hay=' '.join([public['address'],public['plot_id'],*public['member_pins']]).lower()
            if q and q not in hay and q.replace('-','') not in hay: continue
            if remaining and not left: continue
            result.append(public)
        return dict(items=result, total_plots=len(self.store.roster), total_available_images=self.store.manifest['available_images'],
                    completed_plots=completed, progress=self.store.progress())

    def get(self, handler, url, token):
        query=parse_qs(url.query); path=url.path
        if path in ('/','/site-state','/site-state.js','/site-state.css','/site-state-evidence.js'):
            name='site-state.html' if path in ('/','/site-state') else path[1:]
            mime='text/html' if name.endswith('.html') else 'text/css' if name.endswith('.css') else 'text/javascript'
            content = (self.assets/name).read_bytes()
            if name == 'site-state.html' and self.store.manifest.get('queue_title'):
                title = html.escape(self.store.manifest['queue_title'])
                content = content.replace(b'Same 600 plots', f'{title} ({len(self.store.roster)})'.encode())
                content = re.sub(rb'<nav class="section-nav".*?</nav>', b'', content, count=1, flags=re.S)
                content = re.sub(rb'<a href="/api/label-archive-download[^"]*">[^<]*</a>', b'', content)
                content = content.replace(b' Original labels remain archived.', b'')
            return handler.send(200,content,mime+'; charset=utf-8')
        if path=='/api/site-state/state':
            return handler.send(200,dict(token=token, pass_id=self.store.manifest['pass_id'],
                rubric={**self.store.rubric,'labels':[{**label,'instruction':self.store.instructions.get(label['code'],'')}
                    for label in self.store.rubric['labels']]},
                progress=self.store.progress(), plots=len(self.store.roster), available_images=self.store.manifest['available_images']))
        if path=='/api/site-state/rubric':
            return handler.send(200,dict(html=guide_html((self.store.output/'rubric.md').read_text(encoding='utf-8'))))
        if path=='/api/site-state/queue':
            return handler.send(200,self.queue(query))
        if path=='/api/site-state/export':
            return handler.send(200,self.store.export(),'text/csv; charset=utf-8','site_state_labels_v1.csv')
        if path=='/api/site-state/plot':
            identity=query.get('id',[''])[0]; value=self.evidence(identity)
            plot={k:value['plot'].get(k) for k in ('plot_id','address','member_pins','member_count','grouping_status','population','geography')}
            plot['assessor_record_years'] = [row['year'] for row in value['years'] if row.get('universe') or row.get('values')]
            years=[]
            for row in value['years']:
                annual=row.get('annual') or {}
                public={k:row.get(k) for k in ('year','image_status','image_sha256')}
                if row.get('visible_prediction'):
                    prediction = row['visible_prediction']
                    public['prediction'] = dict(version=prediction['version'], code=prediction['code'],
                                                label=self.store.labels[prediction['code']]['label'])
                public['annual']={k:annual.get(k) for k in ('image_id','imagery_acquisition_date','imagery_date_precision')}
                public['image_url']='/api/site-state/image?'+urlencode(dict(id=annual.get('image_id'))) if row.get('image_status')=='available' else None
                years.append(public)
            return handler.send(200,dict(plot=plot,years=years,decisions=self.store.decisions(identity)))
        if path=='/api/site-state/context':
            identity=query.get('id',[''])[0]; year=int(query.get('year',['0'])[0]); value=self.evidence(identity)
            row=next((r for r in value['years'] if r['year']==year),None)
            if row is None: raise ValueError('Unknown year')
            public={k:row.get(k) for k in ADMIN_FIELDS}
            if 'physical_site_assessor' in row:
                public['physical_site_assessor'] = row['physical_site_assessor']
            context=dict(year=public, ownership=value.get('ownership'),assessor_class_dictionary=value.get('assessor_class_dictionary'),
                         source_versions=value.get('source_versions'))
            checksum=self.store.record_exposure(query.get('session',[''])[0],identity,year,'administrative_context',context)
            return handler.send(200,dict(**context,exposure_sha256=checksum))
        if path=='/api/site-state/image':
            image_id=query.get('id',[''])[0]; view=query.get('view',['model'])[0]
            row=self.catalog.bundle.images.get(image_id)
            if row is None or row['plot_id'] not in self.store.ids: raise ValueError('Unknown image')
            content,mime=self.catalog.bundle.image(image_id,view)
            exposure = dict(image_id=image_id,view=view,sha256=hashlib.sha256(content).hexdigest())
            if view == 'outline' and row.get('visible_prediction'):
                exposure.update(mask_sha256=row['mask_sha256'], prediction=row['visible_prediction'])
            self.store.record_exposure(query.get('session',[''])[0],row['plot_id'],int(row['year']),view+'_image',exposure)
            return handler.send(200,content,mime)
        return handler.send(404,dict(error='Unknown site-state endpoint'))

    def post(self, handler):
        if handler.path!='/api/site-state/decision':
            return handler.send(404,dict(error='Unknown site-state endpoint'))
        try:
            size=int(handler.headers.get('Content-Length','0'))
            if not 0<size<=20000: raise ValueError('Invalid request size')
            payload=json.loads(handler.rfile.read(size))
            if not isinstance(payload,dict): raise ValueError('Expected a decision object')
            value=self.evidence(payload.get('plot_id',''))
            if payload.get('site_state') is not None:
                # Reverify bytes on disk, even after an earlier image request.
                self.catalog.bundle.image(payload.get('image_id'))
            saved=self.store.save(payload,value)
            return handler.send(200,dict(decision=saved,progress=self.store.progress()))
        except ConflictError as exc:
            return handler.send(409,dict(error=str(exc)))
        except (ValueError,TypeError,KeyError) as exc:
            return handler.send(400,dict(error=str(exc)))
        except (OSError,sqlite3.Error):
            return handler.send(500,dict(error='Save not confirmed. Keep this page open and retry.'))
