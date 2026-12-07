"""Reference geography for orientation, separate from annual evidence/features."""
from functools import lru_cache
import json
from pathlib import Path

import duckdb
from pyproj import Transformer
import shapely
from shapely.geometry import shape
from shapely.ops import transform

from .assessor_commercial import digest


def boundary_overlaps(geometry,geometries,records,code_field,label_field=None):
    if geometry is None or geometry.is_empty or geometry.area<=0:return []
    threshold=max(1.0,geometry.area*0.000001)
    hits=[]
    for boundary,record in zip(geometries,records):
        if not geometry.intersects(boundary):continue
        area=geometry.intersection(boundary).area
        if area<=threshold:continue
        code=str(record[code_field])
        if code.replace('.','',1).isdigit():code=str(int(float(code)))
        hits.append(dict(code=code,name=str(record.get(label_field) or code) if label_field else code,
                         area_sqft=area,area_share=area/geometry.area))
    return sorted(hits,key=lambda hit:(-hit['area_sqft'],hit['code']))


class PlotReferenceGeography:
    def __init__(self,root):
        self.root=Path(root);self.directory=self.root/'data/raw/plot_review_geography_v1'
        self.manifest=json.loads((self.directory/'manifest.json').read_text(encoding='utf-8'))
        self.checksum=digest(self.directory/'manifest.json')
        self.inventory=self.root/self.manifest['inventory']
        if digest(self.inventory)!=self.manifest['inventory_sha256']:raise ValueError('Reference plot inventory changed')
        self.officials = None
        self.officials_path = self.root/'data/raw/plot_review_officials_v1/manifest.json'
        if self.officials_path.is_file():
            self.officials = json.loads(self.officials_path.read_text(encoding='utf-8'))
            self.officials_checksum = digest(self.officials_path)
            for source in self.officials['sources']:
                if digest(self.officials_path.parent/source['path']) != source['sha256']:
                    raise ValueError('Officials source snapshot changed')
        project=Transformer.from_crs(4326,3435,always_xy=True).transform
        self.layers=[]
        for layer in self.manifest['layers']:
            path=self.directory/layer['data_file']
            if digest(path)!=layer['data_sha256']:raise ValueError('Boundary snapshot changed')
            records=json.loads(path.read_bytes())
            geometries=[shapely.make_valid(transform(project,shape(r['the_geom']))) for r in records]
            self.layers.append((layer,records,geometries))

    @lru_cache(maxsize=1024)
    def lookup(self,plot_id):
        with duckdb.connect(config={'threads':1,'memory_limit':'512MB'}) as con:
            row=con.execute('SELECT geometry_wkb,reference_geometry_year FROM read_parquet(?) WHERE plot_id=?',
                            [str(self.inventory),plot_id]).fetchone()
        geometry=shapely.make_valid(shapely.from_wkb(row[0])) if row and row[0] else None
        result=dict(reference_geometry_year=row[1] if row else None,
                    retrieved_at_utc=self.manifest['retrieved_at_utc'],manifest_sha256=self.checksum,layers=[])
        for layer,records,geometries in self.layers:
            matches=boundary_overlaps(geometry,geometries,records,layer['code_field'],layer['label_field'])
            if self.officials:
                for match in matches:
                    official=self.officials['officials'].get(layer['kind'],{}).get(match['code'])
                    if official:match['official']=official
                    elif layer['kind'] in ('ward','police'):match['official_status']='not_listed'
            result['layers'].append(dict(kind=layer['kind'],period=layer['period'],source_url=layer['url'],
                source_sha256=layer['data_sha256'],matches=matches))
        if self.officials:
            result['officials_checked_date']=self.officials['checked_date']
            result['officials_manifest_sha256']=self.officials_checksum
        return result

    def apply(self,evidence):
        evidence['plot']['geography']=self.lookup(evidence['plot']['plot_id'])
        evidence.setdefault('source_versions',{})['reference_geography']=[dict(
            manifest=str(self.directory/'manifest.json'),sha256=self.checksum,method=self.manifest['method'])]
        if self.officials:
            evidence['source_versions']['reference_officials']=[dict(manifest=str(self.officials_path),
                sha256=self.officials_checksum,checked_date=self.officials['checked_date'],
                temporal_scope=self.officials['temporal_scope'])]
        return evidence
