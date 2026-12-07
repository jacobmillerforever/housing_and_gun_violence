"""Dated zoning context layered onto the unchanged frozen review sample."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

import shapely


DESCRIPTION_SOURCE = "https://gisapps.chicago.gov/gisimages/zoning_pds/PD991a.pdf"


def sha256(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def closest_year(year, available):
    return min(available, key=lambda candidate: (abs(candidate-year), candidate))


def district_description(code):
    """District names, not an interpretation of historic permitted uses."""
    compact = re.sub(r'[\s-]', '', code.upper())
    if compact.startswith('PMD'):
        return 'Planned manufacturing district ' + compact[3:]
    if compact.startswith('PD'):
        return 'Planned development ' + compact[2:] + ' (site-specific zoning)'
    if compact.startswith('RS'):
        return 'Residential single-unit (detached house)'
    if compact.startswith('RT'):
        return ('Residential two-flat or townhouse' if compact == 'RT3.5'
                else 'Residential two-flat, townhouse and multi-unit')
    if compact.startswith('RM'):
        return {'RM6':'Mid-rise and high-rise residential',
                'RM6.5':'High-rise residential'}.get(compact, 'Multi-unit residential')
    descriptions = {'B1':'Neighborhood shopping', 'B2':'Neighborhood mixed-use',
        'B3':'Community shopping', 'C1':'Neighborhood commercial',
        'C2':'Motor vehicle-related commercial', 'C3':'Commercial, manufacturing and employment',
        'M1':'Limited manufacturing / business park', 'M2':'Light industry', 'M3':'Heavy industry',
        'DC':'Downtown core', 'DX':'Downtown mixed-use', 'DR':'Downtown residential',
        'DS':'Downtown service', 'POS1':'Regional or community park',
        'POS2':'Neighborhood park, mini-park or playlot', 'POS3':'Open space or nature area',
        'POS4':'Cemetery', 'T':'Transportation'}
    return descriptions.get(compact, descriptions.get(compact[:2], 'Description unavailable'))


class ZoningLayer:
    def __init__(self, codes, geometries):
        self.codes = codes
        self.geometries = shapely.make_valid(geometries)
        self.tree = shapely.STRtree(self.geometries)

    def overlap(self, geometry):
        if geometry is None or geometry.is_empty or geometry.area <= 0:
            return dict(status='plot_geometry_unavailable', districts=[], covered_share=None,
                        unzoned_share=None, overlapping_district_share=None)
        geometry = shapely.make_valid(geometry)
        by_code, features, all_cuts = {}, {}, []
        for index in self.tree.query(geometry, predicate='intersects'):
            cut = geometry.intersection(self.geometries[index])
            if cut.area <= 0:
                continue
            code = self.codes[index]
            by_code.setdefault(code, []).append(cut)
            features.setdefault(code, []).append(int(index))
            all_cuts.append(cut)
        districts = []
        for code, cuts in by_code.items():
            area = float(shapely.union_all(cuts).area)
            districts.append(dict(code=code, description=district_description(code),
                area_sqft=area, area_share=min(1.0, area/geometry.area),
                source_feature_rows=sorted(features[code])))
        districts.sort(key=lambda row: (-row['area_share'], row['code']))
        covered = min(1.0, float(shapely.union_all(all_cuts).area/geometry.area)) if all_cuts else 0.0
        return dict(status='observed' if districts else 'no_zoning_overlap', districts=districts,
            covered_share=covered, unzoned_share=max(0.0, 1-covered),
            overlapping_district_share=max(0.0, sum(r['area_share'] for r in districts)-covered))


class ZoningSupplement:
    def __init__(self, directory, bundle_directory):
        self.directory = Path(directory)
        manifest = self.directory/'manifest.json'
        self.metadata = json.loads(manifest.read_text(encoding='utf-8'))
        self.manifest_sha256 = sha256(manifest)
        if self.metadata['base_bundle_sha256'] != sha256(Path(bundle_directory)/'bundle.json'):
            raise ValueError('Zoning context belongs to a different frozen review bundle')

    def apply(self, evidence):
        identity = evidence['plot']['plot_id']
        expected = self.metadata['plot_hashes'].get(identity)
        if expected is None:
            return evidence
        path = self.directory/'plots'/f'{identity}.json'
        if sha256(path) != expected:
            raise ValueError('Saved zoning context changed')
        zoning = json.loads(path.read_text(encoding='utf-8'))
        result = {**evidence, 'years':[{**row, 'zoning':{
            **zoning[str(row['year'])], 'supplement_sha256':self.manifest_sha256}}
            for row in evidence['years']]}
        result['source_versions'] = {**evidence.get('source_versions', {}),
            'review_zoning':[dict(manifest=str(self.directory/'manifest.json'),
                sha256=self.manifest_sha256, policy=self.metadata['policy'])]}
        return result
