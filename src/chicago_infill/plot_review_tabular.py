"""Read-only tabular predictions beside the immutable review images and live labels."""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path

import duckdb

from .plot_year_review import digest


FILTERS = ('any', 'tabular_image', 'tabular_label', 'image_label')


def disagreements(row, decision=None):
    image = row.get('p_vacant_image')
    tabular = row.get('p_vacant_tabular')
    human = None
    if (decision and decision.get('annotation_target') == 'displayed_image'
            and row.get('image_id') and row.get('image_sha256')
            and decision.get('image_id') == row['image_id']
            and decision.get('image_sha256') == row['image_sha256']):
        human = decision.get('vacant')
    result = dict(tabular_image=tabular is not None and image is not None and (tabular >= .5) != (image >= .5),
        tabular_label=tabular is not None and human is not None and int(tabular >= .5) != human,
        image_label=image is not None and human is not None and int(image >= .5) != human)
    result['any'] = any(result.values())
    return result


class TabularSupplement:
    def __init__(self, root, bundle=None):
        self.root = Path(root)
        self.path = self.root/'output/vacancy-tabular-v1/plot_year_vacancy_scores.parquet'
        receipt = self.path.parent/'READY.json'
        ready = json.loads(receipt.read_text(encoding='utf-8'))
        expected = {k.replace('\\','/'):v for k,v in ready['artifacts'].items()}[self.path.relative_to(self.root).as_posix()]
        if not ready['ready'] or digest(self.path) != expected:
            raise ValueError('Tabular score completion hash does not match')
        self.metadata = dict(status='available',model_sha256=ready['model_sha256'],score_sha256=expected,
            completed_at_utc=ready['completed_at_utc'],threshold=.5,
            prediction='Calibrated tabular p(vacant); retrospective model with lags and leads',
            source=str(self.path.relative_to(self.root)))
        self.selected = {}
        if bundle:
            for record in self._read(sorted(bundle.ids)):
                self.selected.setdefault(record['plot_id'], {})[record['year']] = record
                image = bundle.images.get(record['image_id'])
                if image and image.get('image_sha256') and record.get('image_sha256') != image['image_sha256']:
                    raise ValueError('Tabular prediction does not match the displayed review image')
        self.analysis_path = self.path.parent/'annual_analysis_v1'
        self.summary = None
        self.analysis_manifest = None
        if (self.analysis_path/'manifest.json').is_file():
            manifest = json.loads((self.analysis_path/'manifest.json').read_text())
            if not manifest['ready'] or manifest['source_sha256'] != expected:
                raise ValueError('Annual analysis uses a different score release')
            for name in ['summary.json','annual_exclude_one_year.csv','annual_all_vacancy.csv','annual_vacancy.png']:
                if digest(self.analysis_path/name) != manifest['artifacts'][name]:
                    raise ValueError('Annual analysis artifact changed: '+name)
            self.summary = json.loads((self.analysis_path/'summary.json').read_text())
            self.analysis_manifest = manifest

    def _read(self, ids):
        with duckdb.connect(config={'threads':2,'memory_limit':'512MB'}) as con:
            result = con.execute('''SELECT plot_id, year, image_id, image_sha256, p_vacant_image,
                p_vacant_tabular, vacant_indicator, tabular_prediction_exclusion_reason,
                tabular_model_sha256, tabular_split, prediction_role
                FROM read_parquet(?) WHERE plot_id IN (SELECT unnest(?)) ORDER BY plot_id,year''',
                [str(self.path),ids])
            columns = [r[0] for r in result.description]
            return [dict(zip(columns,r)) for r in result.fetchall()]

    def apply(self, evidence):
        identity = evidence['plot']['plot_id']
        records = self.selected.get(identity)
        if records is None:
            records = {r['year']:r for r in self._read([identity])}
        for annual in evidence['years']:
            record = records.get(annual['year'])
            if record:
                image_id = (annual.get('annual') or {}).get('image_id')
                if image_id and record['image_id'] != image_id:
                    raise ValueError('Tabular plot/year image identity mismatch')
                if annual.get('image_sha256') and record['image_sha256'] != annual['image_sha256']:
                    raise ValueError('Tabular plot/year image hash mismatch')
                annual['tabular'] = dict(record,status='available' if record['p_vacant_tabular'] is not None else 'unscored')
                # Reference plots outside the review queue have no image-score supplement yet.
                if annual.get('p_vacant') is None and record['p_vacant_image'] is not None:
                    annual.update(p_vacant=record['p_vacant_image'],score_status='available')
            else:
                annual['tabular'] = dict(status='outside_population',p_vacant_tabular=None,
                    tabular_prediction_exclusion_reason='Outside the tabular model population')
        evidence['tabular_model'] = self.metadata
        return evidence

    def filter_queue(self, queue, decisions, selected_filter=''):
        if selected_filter and selected_filter not in FILTERS:
            raise ValueError('Unknown disagreement filter')
        labels = {(d['plot_id'],d['year']):d for d in decisions}
        filtered = []
        counts = dict.fromkeys(FILTERS,0)
        for item in queue['items']:
            matching = {k:[] for k in FILTERS}
            for year,row in self.selected.get(item['plot_id'],{}).items():
                for name,yes in disagreements(row,labels.get((item['plot_id'],year))).items():
                    if yes:
                        matching[name].append(year)
            for name in FILTERS:
                counts[name] += bool(matching[name])
            if not selected_filter or matching[selected_filter]:
                filtered.append(dict(item,disagreement_years=matching))
        return dict(queue,items=filtered,disagreement_plot_counts=counts,disagreement_filter=selected_filter,
            disagreement_threshold=.5)

    def export(self, queue, decisions):
        labels = {(d['plot_id'],d['year']):d for d in decisions}
        records = []
        for item in queue['items']:
            for year,row in self.selected.get(item['plot_id'],{}).items():
                decision = labels.get((item['plot_id'],year))
                flags = disagreements(row,decision)
                exact = (decision and decision.get('annotation_target')=='displayed_image'
                    and row.get('image_sha256') and decision.get('image_id')==row.get('image_id')
                    and decision.get('image_sha256')==row.get('image_sha256'))
                records.append(dict(row,sample_flagged=item.get('sample_flagged',False),human_vacant=decision.get('vacant') if exact else None,
                    human_label_exact_image_match=bool(exact),**{k+'_disagreement':v for k,v in flags.items()}))
        output = io.StringIO(newline='')
        fields = list(records[0]) if records else ['plot_id','year','p_vacant_image','p_vacant_tabular','human_vacant']
        writer = csv.DictWriter(output,fieldnames=fields);writer.writeheader();writer.writerows(records)
        return output.getvalue().encode('utf-8-sig')
