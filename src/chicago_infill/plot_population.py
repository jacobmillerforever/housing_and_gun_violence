"""Verified population exclusions layered over immutable inference and review data."""
from pathlib import Path
import json

import pandas as pd

from .plot_year_review import digest


def population_directory(root):
    base = Path(root) / 'data/interim/research'
    cemetery = base / 'residential_plot_population_v4'
    if (cemetery / 'manifest.json').is_file():
        return cemetery
    road = base / 'residential_plot_population_v3'
    return road if (road / 'manifest.json').is_file() else base / 'residential_plot_population_v2'


class PlotPopulation:
    def __init__(self, directory, catalog_hash=None):
        self.directory = Path(directory)
        self.manifest_path = self.directory / 'manifest.json'
        self.metadata = json.loads(self.manifest_path.read_text(encoding='utf-8'))
        for name, checksum in self.metadata['artifacts'].items():
            if digest(self.directory / name) != checksum:
                raise ValueError('Population artifact changed: ' + name)
        source_key = 'data/interim/research/plot_year_review_v1/catalog.duckdb'
        inputs = {k.replace('\\','/'):v for k,v in self.metadata['inputs'].items()}
        if catalog_hash and inputs[source_key] != catalog_hash:
            raise ValueError('Population screen belongs to another source catalog')
        table = pd.read_parquet(self.directory / 'eligibility.parquet')
        self.rr_ids = set(table.loc[table.assessor_rr_excluded,'plot_id'])
        self.road_ids = set(table.loc[table.persistent_road_excluded,'plot_id']) if 'persistent_road_excluded' in table else set()
        self.cemetery_ids = set(table.loc[table.cemetery_excluded,'plot_id']) if 'cemetery_excluded' in table else set()
        self.cemetery_partial_ids = set(table.loc[table.cemetery_partial_quarantine,'plot_id']) if 'cemetery_partial_quarantine' in table else set()
        self.reviewer_flag_ids = set(table.loc[table.reviewer_sample_flagged,'plot_id']) if 'reviewer_sample_flagged' in table else set()
        self.excluded_ids = set(table.loc[table.population_excluded,'plot_id'])
        sampling = table.review_sampling_eligible if 'review_sampling_eligible' in table else table.population_eligible
        self.eligible_ids = set(table.loc[sampling,'plot_id'])
        self.rr_evidence = pd.read_parquet(self.directory / 'rr_evidence.parquet')
        self.road_evidence = pd.read_parquet(self.directory / 'road_evidence.parquet') if self.road_ids else pd.DataFrame(columns=['plot_id'])
        self.cemetery_evidence = pd.read_parquet(self.directory / 'cemetery_evidence.parquet') if (self.directory / 'cemetery_evidence.parquet').exists() else pd.DataFrame(columns=['plot_id'])
        self.checksum = digest(self.manifest_path)

    def apply(self, evidence):
        plot = evidence['plot']
        excluded = plot['plot_id'] in self.excluded_ids
        records = self.rr_evidence[self.rr_evidence.plot_id.eq(plot['plot_id'])]
        reasons = (['Assessor class RR (railroad)'] if plot['plot_id'] in self.rr_ids else [])
        reasons += ['Persistent CMAP roadway in all four inventories'] if plot['plot_id'] in self.road_ids else []
        reasons += ['Cemetery majority overlap in a historical inventory'] if plot['plot_id'] in self.cemetery_ids else []
        reasons += ['Partial cemetery overlap: quarantined from modeling'] if plot['plot_id'] in self.cemetery_partial_ids else []
        reasons += ['Reviewer sample exclusion frozen for the tabular dataset'] if plot['plot_id'] in self.reviewer_flag_ids else []
        roads = self.road_evidence[self.road_evidence.plot_id.eq(plot['plot_id'])]
        scope = dict(version=self.metadata['version'],excluded=excluded,
            rr_excluded=plot['plot_id'] in self.rr_ids, road_excluded=plot['plot_id'] in self.road_ids,
            reason='; '.join(reasons) or None,
            temporal_scope=self.metadata['policy']['temporal_scope'],
            evidence=json.loads(records.to_json(orient='records')),
            road_evidence=json.loads(roads.to_json(orient='records')))
        scope['cemetery_excluded'] = plot['plot_id'] in self.cemetery_ids
        scope['cemetery_partial_quarantine'] = plot['plot_id'] in self.cemetery_partial_ids
        scope['cemetery_evidence'] = json.loads(self.cemetery_evidence[self.cemetery_evidence.plot_id.eq(plot['plot_id'])].to_json(orient='records'))
        return {**evidence, 'plot':{**plot,'population':scope},
                'source_versions':{**evidence['source_versions'],'population_screen':[
                    dict(file=str(self.manifest_path),sha256=self.checksum)]}}
