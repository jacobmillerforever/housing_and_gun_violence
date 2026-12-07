"""Bounded exact-intersection derivatives; raw geometry is always retained."""
import json
from pathlib import Path
import pyarrow as pa
import pyarrow.parquet as pq
import pyarrow.compute as pc
import shapely
from shapely.geometry import shape
from shapely.ops import unary_union
from .inspection import manifests,parquet_files
from .http import Client
from .metadata import atomic_json,file_info

def derive_geometry(root,source_names=None):
    available=manifests(root)
    boundary=None
    if 'chicago_boundary' in available:
        for file in parquet_files(root,available['chicago_boundary']):
            tab=pq.read_table(file)
            if 'the_geom' in tab.column_names and len(tab):
                boundary=shapely.from_wkt(tab['the_geom'][0].as_py());break
    if boundary is None:return {'status':'blocked','reason':'Official Chicago boundary not downloaded'}
    shapely.prepare(boundary)
    prior=root/'metadata/spatial_inspection.json'
    results=json.loads(prior.read_text(encoding='utf8')) if source_names and prior.exists() else {}
    for name,m in available.items():
        if not name.startswith('geometry_'):continue
        if source_names and name not in source_names:continue
        if m['status']!='complete_for_scope':
            results[name]={'source_status':m['status'],'source_vintage':name[-4:],'derivative':None}
            continue
        dest=root/'data/interim/research'/f'{name}_chicago.parquet';dest.parent.mkdir(parents=True,exist_ok=True)
        writer=None;selected=0;invalid=0;total=0;positive=0;missing_count=0
        parcel_mode=m.get('scope',{}).get('parcel_history_fallback',False)
        try:
            for file in parquet_files(root,m):
                for batch in pq.ParquetFile(file).iter_batches(batch_size=2000):
                    table=pa.Table.from_batches([batch])
                    if parcel_mode:
                        total+=len(table)
                        mask=pc.equal(table['_intersects_chicago'],'True')
                        repaired=pc.equal(table['_geometry_repaired_for_intersection'],'True')
                        missing=pc.equal(table['_geometry_missing'],'True')
                        invalid+=pc.sum(pc.cast(pc.or_(repaired,missing),pa.int64())).as_py() or 0
                        missing_count+=pc.sum(pc.cast(missing,pa.int64())).as_py() or 0
                        positive+=pc.sum(pc.cast(pc.equal(table['_chicago_intersection_positive_area'],'True'),pa.int64())).as_py() or 0
                        table=table.filter(mask)
                        if writer is None:writer=pq.ParquetWriter(dest,table.schema,compression='zstd')
                        writer.write_table(table);selected+=len(table)
                        continue
                    if 'the_geom' not in table.column_names:continue
                    geoms=shapely.from_wkt(table['the_geom'].to_pylist(),on_invalid='ignore')
                    missing=shapely.is_missing(geoms);bad=~shapely.is_valid(geoms);invalid+=int(bad.sum());total+=len(geoms)
                    good=geoms.copy()
                    good[bad & ~missing]=shapely.make_valid(geoms[bad & ~missing])
                    mask=shapely.intersects(boundary,good)
                    table=table.append_column('_intersects_chicago',pa.array(mask)).append_column('_geometry_repaired_for_intersection',pa.array(bad & ~missing)).append_column('_geometry_crs',pa.array(['EPSG:4326']*len(table))).append_column('_geometry_vintage',pa.array([name[-4:]]*len(table)))
                    table=table.filter(pa.array(mask))
                    if writer is None:writer=pq.ParquetWriter(dest,table.schema,compression='zstd')
                    writer.write_table(table);selected+=len(table)
        finally:
            if writer:writer.close()
        results[name]={'raw_rows_checked':total,'chicago_intersections':selected,'invalid_or_missing_geometry':invalid,'boundary_vintage':'June 2017','source_vintage':name[-4:],'derivative':file_info(dest,root) if dest.exists() else None,'source_status':m['status']}
        if parcel_mode:results[name].update(source_run=m['run'],positive_area_intersections=positive,missing_geometry=missing_count,geometry_crs='EPSG:3435',geometry_field='_geometry_wkt',intersection_method='Prepared June 2017 Chicago boundary transformed to native CRS; full intersecting parcel polygons retained',retained_identifier_fields=['PIN10','PIN14','PARCELTYPE'])
        print(f"Spatial subset {name}: {selected:,}/{total:,} intersect Chicago",flush=True)
    atomic_json(root/'metadata/spatial_inspection.json',results);return results
