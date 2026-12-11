"""Reconcile citywide release files with the paper, scored plot years and map counts."""
from collections import Counter,defaultdict
import json

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import shapely

from build_citywide_geography import DEST,ORIGIN,read
from build_geo import TO_WORLD,packed_rings,projected
from build_pilot import SAMPLE,STUDY,YEARS


def check():
    manifest=json.loads((DEST/'geography-release.json').read_bytes())
    official=pd.read_parquet(STUDY/'treatment_panel.parquet').set_index(['block_group_geoid','year'])
    ids=set(); all_states=np.zeros((16,8),int); codes='RVBCNAYO'
    counts={'wards':defaultdict(Counter),'groups':defaultdict(Counter)}
    annual={layer:defaultdict(lambda:np.zeros((16,9),dtype=np.int64)) for layer in counts}
    locations={'wards':defaultdict(set),'groups':defaultdict(set)}
    case_frequency={'wards':Counter(),'groups':Counter()};case_ids=set();samples={}
    nref=variants=n_study=arrivals=0
    for path in (DEST/'shootings').glob('*.json.gz'):
        ward=path.name.split('.')[0]
        for case in read(path):
            assert case['caseNumber'] not in case_ids
            case_ids.add(case['caseNumber'])
            assert case['fatal']+case['nonfatal']+case['unknown']==case['total']>0
            for layer,region in [('wards',ward),('groups',case['group'])]:
                case_frequency[layer][region,case['year']]+=1
    for name,gids in manifest['shards'].items():
        base=read(DEST/'plots'/f'{name}.json.gz'); prior=read(DEST/'footprints'/f'{name}.json.gz')
        assert base.keys()==prior.keys()==set(gids)
        for gid in gids:
            rows=base[gid]['rows']; g=prior[gid]; variants+=len(g['shapes'])
            assert base[gid]['origin']==ORIGIN.tolist()
            assert rows==sorted(rows,key=lambda r:r[0]); cohort=np.array([bool(r[16]) for r in rows]);n_study+=cohort.sum()
            states=np.array([r[14] for r in rows],dtype='S16').view('S1').reshape(-1,16)
            all_states+=np.stack([(states==c.encode()).sum(axis=0) for c in codes],axis=1)
            ward_ids=np.array([r[7] for r in rows]); index=np.arange(len(rows))
            for layer,key,idx in [('groups',gid,index)]+[('wards',w,index[ward_ids==w]) for w in np.unique(ward_ids) if w]:
                annual[layer][key][:,:8]+=np.stack([(states[idx]==c.encode()).sum(axis=0) for c in codes],axis=1)
                annual[layer][key][:,8]+=(states[idx[cohort[idx]]]==b'V').sum(axis=0)
            arr=dict(base[gid]['arrivals']);arrivals+=len(arr)
            assert set(arr)=={i for i,r in enumerate(rows) if r[6]}
            for i,r in enumerate(rows):
                assert r[17]==gid and r[0] not in ids and r[14][-1]==r[3] and len(r[14])==16 and r[10]
                ids.add(r[0])
                if i in arr: assert r[14][arr[i]-2010]=='R' and r[6]<=arr[i]
                for layer,region in [('groups',gid),('wards',r[7])]:
                    if region:
                        locations[layer][region].add(name)
                        counts[layer][region].update(total=1,study=r[16],inventory=r[11])
                if r[0][5:9]=='ab00' or (gid in ('170317709022','170318233044','170314207003') and i in (0,3,11)):
                    samples[r[0]]=(i,r,g)
            for y in YEARS:
                obj=g['years'][str(y)]; changes=dict(obj['overrides']); refs=dict(obj['referenceYears']);nref+=len(refs)
                assert len(changes)==len(obj['overrides']) and len(refs)==len(obj['referenceYears'])
                assert all(0<=i<len(rows) and 0<=j<len(g['shapes']) for i,j in changes.items())
                assert all(0<=i<len(rows) and j==int(j) and 2010<=j<=2025 for i,j in refs.items())
    assert len(ids)==498820 and n_study==488506 and arrivals==2729
    assert (all_states.sum(axis=1)==498820).all() and all_states[-1,codes.index('V')]>30000
    assert nref==98729 and variants==306351
    for layer,nexpected in [('groups',2313),('wards',50)]:
        overview=read(DEST/'geography'/f'{layer}.json.gz'); areas=overview['areas']
        assert len(areas)==len({a['id'] for a in areas})==nexpected
        source_count=0
        for a in areas:
            gid=a['id'];detail=read(DEST/'areas'/layer/f'{gid}.json.gz')
            assert set(detail['plotShards'])==locations[layer][gid]
            assert all(detail[k]==counts[layer][gid][k] for k in ('study','inventory','total'))
            assert detail['rings'] and detail['bounds'][0]<detail['bounds'][2] and detail['bounds'][1]<detail['bounds'][3]
            assert len(detail['years'])==16 and [row['year'] for row in detail['years']]==list(YEARS)
            for row in detail['years']:
                y=row['year'];assert sum(row['states'].values())==detail['total']
                reconstructed=annual[layer][gid][y-2010]
                assert list(reconstructed)==[row['states'][c] for c in codes]+[row['studyVacant']]
                assert row['shootings']==case_frequency[layer][gid,y]
                if layer=='groups' and a['paperGroup']:
                    record=official.loc[gid,y]
                    assert int(record.shootings)==row['shootings']
                    if y==2010:
                        assert pd.isna(record.construction_onset) and row['conversions']==0
                    else:
                        assert int(record.construction_onset)==row['conversions']
                    source_count+=1
        if layer=='groups': assert source_count==2167*16 and sum(not a['total'] for a in areas)==153
    if len(samples)<10: raise ValueError('Insufficient independent source verification plots')
    for y in YEARS:
        t=pq.read_table(SAMPLE/f'annual/plots_{y}.parquet',columns=['plot_id','geometry_wkb','geometry_year'],
                        filters=[('plot_id','in',list(samples))]); data=t.to_pydict()
        raw=np.array(data['geometry_wkb'],dtype=object); rings=packed_rings(raw,ORIGIN)
        xy=shapely.get_coordinates(projected(shapely.point_on_surface(shapely.from_wkb(raw)),TO_WORLD)).round(6).tolist()
        assert set(data['plot_id'])==samples.keys()
        for pid,point,poly,gy in zip(data['plot_id'],xy,rings,data['geometry_year'],strict=True):
            i,r,g=samples[pid];current=g['years'][str(y)];changes=dict(current['overrides'])
            geom=g['shapes'][changes[i]] if i in changes else [r[1],r[2],r[10]]
            assert geom==point+[poly] and dict(current['referenceYears']).get(i,y)==gy, (pid,y)
    print(f'Verified {len(ids):,} plots, 7,981,120 plot-years, 2,313 block groups, 50 wards, '
          f'{len(case_ids):,} cases, {len(samples)*16} source-reconstructed sample footprints. '
          f'{nref:,} reference-year plot outlines, {variants:,} alternative geometries.')


if __name__=='__main__':
    check()
