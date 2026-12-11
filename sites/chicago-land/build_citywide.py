"""Build shared citywide parcel, area and shooting assets for all sixteen years.

Run build_citywide_footprints.py alongside this script, then --check to reconcile
both releases with the source cohorts, vintages, incident series and cohorts.
"""
from collections import Counter, defaultdict
import argparse
import json
import re

import duckdb
import numpy as np
import pandas as pd
import shapely

from build_citywide_geography import (DEST, ORIGIN, WORK, area_shape, base_input,
                                     geography, read, roster, write)
from build_geo import (COUNTS, OUT, OWNERS, PORTAL, RESEARCH, TO_LOCAL, area_name,
                       assign, projected)
from build_pilot import DATA, ROOT, SAMPLE, STUDY, SUPPLEMENT, YEARS, address_key, compact
from build_pilot_shootings import incident_records, selected_cases


STATESCODES='RVBCNAYO'
SOURCE={'model':'V12 annual plot histories, 2010–2025',
        'boundaries':'2020 Census TIGER/Line block groups and City of Chicago wards effective May 2023',
        'permits':'https://data.cityofchicago.org/d/ydr8-5enu',
        'shootings':'https://data.cityofchicago.org/d/gumc-mgzr'}


def spatial_groups(lon,lat):
    city, groups, _, _ = geography()
    pts=shapely.points(lon,lat)
    result=assign(pts,groups)
    result[~shapely.covers(city,pts)]=''
    return result


def spatial_wards(lon,lat):
    _, _, _, wards=geography()
    ordered=sorted(wards,key=int)
    boundaries=pd.Series(projected([wards[i] for i in ordered],TO_LOCAL),index=ordered)
    return assign(projected(shapely.points(lon,lat),TO_LOCAL),boundaries)


def shooting_release():
    cases=selected_cases(YEARS,lambda c: np.ones(len(c),dtype=bool))
    cases['group']=cases.block_group.fillna('').astype(str)
    outside=cases.group.eq('')
    cases.loc[outside,'group']=spatial_groups(cases.loc[outside,'longitude'], cases.loc[outside,'latitude'])
    cases['ward']=spatial_wards(cases.longitude,cases.latitude)
    official=pd.read_parquet(STUDY/'treatment_panel.parquet').set_index(['block_group_geoid','year']).shootings
    actual=cases.groupby(['group','year']).size().reindex(official.index,fill_value=0)
    if not np.array_equal(official.values,actual.values):
        raise ValueError('Assigned shooting counts diverge from the fixed paper panel')
    associations=defaultdict(set)
    for ward,table in cases.groupby('ward'):
        shard=ward or '0'
        counts=table.groupby(['group','year']).size()
        for g,_ in counts.index:
            if g:
                associations[g].add(shard)
        records=[dict(**rec,group=bg) for rec,bg in zip(incident_records(table),table.group,strict=True)
                 if ward or bg]
        if records:
            write(DEST/'shootings'/f'{shard}.json.gz',records)
    frequency={key:cases.groupby([col,'year']).size().to_dict() for key,col in [('groups','group'),('wards','ward')]}
    print(f'Shooting cases: {len(cases):,} geocoded, {int((cases.group.ne("")|cases.ward.ne("")).sum()):,} mapped.',flush=True)
    return frequency,associations


def permits(db):
    folder=ROOT/'data/interim/city_permits/2026-09-21T1652530420770000-1c9873'
    files=[str(p) for p in folder.glob('*/*.parquet') if p.parent.name in set(map(str,YEARS))]
    permits=db.execute("""select distinct permit_ as number,cast(try_cast(issue_date as date) as varchar) as date,
        concat_ws(' ',street_number,street_direction,street_name) as address,work_description as description,
        case when regexp_matches(upper(permit_type),'WRECK|DEMOLITION') then 'demolition' else 'construction' end as kind,
        try_cast(longitude as double) as lon,try_cast(latitude as double) as lat
        from read_parquet(?) where regexp_matches(upper(permit_type),'WRECK|DEMOLITION|NEW CONSTRUCTION')
        and year(try_cast(issue_date as date)) between 2010 and 2025 and lon is not null and lat is not null
        order by date,number""",[files]).df().drop_duplicates('number')
    permits['group']=spatial_groups(permits.lon,permits.lat)
    permits['ward']=spatial_wards(permits.lon,permits.lat)
    return permits.loc[permits.group.ne('')|permits.ward.ne('')].copy()


def attributes(db,assignments,events,onsets):
    fixed_path=ROOT/'output/site-state-v12/parcel_histories_2010_2025.parquet'
    fixed=dict(db.execute('select plot_id,replacement_history from read_parquet(?)',[str(fixed_path)]).fetchall())
    additional=dict(db.execute("""select a.plot_id,string_agg(a.predicted_state,'' order by a.year)
        from read_parquet(?) a anti join read_parquet(?) f using(plot_id) group by a.plot_id
        having count(*)=16 and count(distinct year)=16 and min(year)=2010 and max(year)=2025""",
        [str(SUPPLEMENT/'annual_scores/*.parquet'),str(fixed_path)]).fetchall())
    histories={**fixed,**{pid:history for pid,history in additional.items() if pid in assignments}}
    if histories.keys()!=assignments.keys() or len(fixed)!=488506 or any(
            len(h)!=16 or not set(h).issubset(STATESCODES) for h in histories.values()):
        raise ValueError('Incomplete or ambiguous plot histories')
    print('Reconciled all annual score histories.',flush=True)
    members=str(SAMPLE/'parcel_plot_crosswalk.parquet')
    pins=dict(db.execute('select plot_id,list(pin10 order by pin10) from read_parquet(?) group by plot_id',[members]).fetchall())
    event_keys={address_key(a) for a in events.address}
    by_address=defaultdict(set)
    display={}
    def consider(rows):
        for pid,addr in rows:
            if pid not in assignments or not addr:
                continue
            display.setdefault(pid,addr)
            key=address_key(addr)
            if key in event_keys:
                by_address[key].add(pid)
    addrfiles=[str(p) for p in (ROOT/'data/interim/addresses').glob('*/2025/*.parquet')]
    db.execute("""select distinct plot_id,upper(trim(prop_address_full)) a from read_parquet(?)
        join read_parquet(?) using(pin10) where nullif(trim(prop_address_full),'') is not null order by 1,2""",[members,addrfiles])
    while rows:=db.fetchmany(25000):
        consider(rows)
    with duckdb.connect(str(RESEARCH/'plot_year_review_v1/catalog.duckdb'),read_only=True) as catalog:
        catalog.execute("select plot_id,address from search_index where trim(address)<>'' order by plot_id")
        while rows:=catalog.fetchmany(25000):
            consider(rows)
    nums=defaultdict(set)
    db.execute('select distinct plot_id,number from read_parquet(?) where number is not null',
        [str(RESEARCH/'vacancy_tabular_v1/events/permit_events.parquet')])
    while rows:=db.fetchmany(25000):
        for pid,num in rows:
            if pid in assignments:
                nums[str(num).upper().lstrip('B')].add(pid)
    exhibits=[]
    for ev in events.itertuples():
        matches=by_address.get(address_key(ev.address),set())
        linked=matches & nums.get(ev.number.upper().lstrip('B'),set())
        method='linked permit number and parcel address' if linked else 'city permit and parcel address'
        ids=linked or matches
        if len(ids)!=1:
            continue
        pid=next(iter(ids))
        if ev.kind=='construction' and not (pid in onsets and 0<=onsets[pid]-int(ev.date[:4])<=2):
            continue
        exhibits.append(dict(plotId=pid,number=ev.number,date=ev.date,address=ev.address,
                             description=ev.description,kind=ev.kind,matchMethod=method))
    WORK.mkdir(parents=True,exist_ok=True)
    links=pd.DataFrame(exhibits)
    links.to_parquet(WORK/'permit-links.parquet',index=False)
    print(f'Linked {len(exhibits):,} supplemental permits by number and/or parcel address.',flush=True)
    return histories,fixed,display,pins,links


def annual_summary():
    return {'states':np.zeros((16,8),np.int32),'studyVacant':np.zeros(16,np.int32),
            'conversions':Counter(), 'counts':Counter(), 'owners':Counter(),'examples':{},'shards':set()}


def order_ward_shards():
    # The initial camera fits the ward bounds. Rank by distance to that view's
    # center, considering only parcel points actually assigned to the ward.
    views={p.name.split('.')[0]:read(p) for p in (DEST/'areas/wards').glob('*.json.gz')}
    centers={}
    for ward,view in views.items():
        west,south,east,north=view['bounds']
        centers[ward]=((east+west)/2,(south+north)/2,np.cos(np.deg2rad((south+north)/2)))
    scores=defaultdict(dict)
    for f in (DEST/'plots').glob('*.json.gz'):
        shard=f.name.split('.')[0]; distances=defaultdict(list)
        for group in read(f).values():
            for row in group['rows']:
                ward=row[7]
                if ward:
                    lon,lat,cos_lat=centers[ward]
                    distances[ward].append(((row[1]-lon)*cos_lat)**2+(row[2]-lat)**2)
        for ward,d in distances.items():
            scores[ward][shard]=float(np.median(d))
    for ward,view in views.items():
        if set(view['plotShards'])!=scores[ward].keys(): raise ValueError('Incomplete ward loading order')
        view['plotShards']=sorted(scores[ward],key=lambda s:(scores[ward][s],s))
        write(DEST/'areas/wards'/f'{ward}.json.gz',view)


def build():
    shards,index,assignments=roster()
    _,groups,clipped,wards=geography()
    old=read(OUT/'groups.json.gz')
    panel={r['id']:r for r in old['areas']}
    ward_records={r['id']:r for r in read(OUT/'wards.json.gz')['areas']}
    area_stats={'groups':{gid:annual_summary() for gid in groups.index},
                'wards':{w:annual_summary() for w in wards}}
    episodes=pd.read_csv(STUDY/'parcel_episodes.csv',dtype={'block_group_geoid':str})
    onsets=episodes.groupby('plot_id').construction_onset.min().to_dict()
    arrivals=episodes.groupby('plot_id').housing_arrival.min().to_dict()
    if len(episodes)!=2730 or len(onsets)!=2729:
        raise ValueError('Frozen treatment roster mismatch')
    shoots,shot_files=shooting_release()
    with duckdb.connect(config={'threads':2,'memory_limit':'360MB'}) as db:
        events=permits(db)
        histories,fixed,addresses,pins,links=attributes(db,assignments,events,onsets)
    demos=events[events.kind.eq('demolition')].assign(year=lambda d:d.date.str[:4].astype(int))
    democount={key:demos.groupby([col,'year']).size().to_dict() for key,col in [('groups','group'),('wards','ward')]}
    demolition_plots=set(links.loc[links.kind.eq('demolition'),'plotId'])
    community_names=pd.read_csv(DATA/'community_areas.csv',dtype={'community_area':str}).set_index('community_area').community_name
    community=defaultdict(Counter)
    ward_for_episode={}
    def update_group(stats,batch,shard):
        if not batch:
            return
        codes=np.array([r[14] for r in batch],dtype='S16').view('S1').reshape(-1,16)
        cohort=np.array([bool(r[16]) for r in batch])
        stats['states']+=np.stack([(codes==c.encode()).sum(axis=0) for c in STATESCODES],axis=1)
        stats['studyVacant']+=(codes[cohort]==b'V').sum(axis=0)
        stats['shards'].add(shard)
        for r in batch:
            pid,_,_,state,owner,cert,onset=r[:7]
            inv,hist,study=r[11],r[14],r[16]
            c=stats['counts']; c['total']+=1; c['inventory']+=inv; c['study']+=study
            c['vacant']+=inv and state=='V'; c['studyVacant']+=study and state=='V'
            c['converted']+=state=='R' and bool(onset); c['everConverted']+=bool(onset)
            c['baseline']+=study and hist[0]=='V'; c['developed']+=bool(onset) and hist[0]=='V'
            c['certificateAny']+=cert
            if state=='V' and owner:
                stats['owners'][owner]+=1
            ex=stats['examples']
            if onset and state=='R': ex.setdefault('conversion',pid)
            if pid in demolition_plots and state=='V' and 'R' in hist: ex.setdefault('demolition',pid)
            if hist=='V'*16: ex.setdefault('vacant',pid)
            if hist=='R'*16: ex.setdefault('housing',pid)
    for shard,group_ids in shards.items():
        bundle={}
        wardrows=defaultdict(list)
        for gid in group_ids:
            inp=base_input(gid); rows=inp['rows']; delta=np.rint((np.array(inp['origin'])-ORIGIN)*1e6).astype(int).tolist()
            arrival=[]
            for i,row in enumerate(rows):
                pid=row[0]; hist=histories[pid]; isfixed=int(pid in fixed)
                if row[3]!=hist[-1] or row[6]!=onsets.get(pid,0):
                    raise ValueError(f'Plot release disagrees with scored cohort: {pid}')
                row[10]=[[value+delta[j%2] for j,value in enumerate(ring)] for ring in row[10]]
                first=panel.get(gid,{}).get('first') if isfixed else None
                row.extend([addresses.get(pid),hist,pins[pid],isfixed,gid,first])
                if pid in arrivals:
                    if hist[arrivals[pid]-2010]!='R': raise ValueError('Confirmed housing date mismatch')
                    ward_for_episode[pid]=row[7]; arrival.append([i,arrivals[pid]])
                if row[7]: wardrows[row[7]].append(row)
                if row[8]: community[gid][row[8]]+=1
            bundle[gid]={'origin':ORIGIN.tolist(),'rows':rows,'arrivals':arrival}
            update_group(area_stats['groups'][gid],rows,shard)
        for ward,rows in wardrows.items(): update_group(area_stats['wards'][ward],rows,shard)
        write(DEST/'plots'/f'{shard}.json.gz',bundle)
    for ep in episodes.itertuples():
        if assignments[ep.plot_id][0]!=ep.block_group_geoid: raise ValueError('Episode geocoding changed')
        area_stats['groups'][ep.block_group_geoid]['conversions'][ep.construction_onset]+=1
        ward=ward_for_episode[ep.plot_id]
        if ward: area_stats['wards'][ward]['conversions'][ep.construction_onset]+=1
    totals={}
    for layer,regions in area_stats.items():
        overview=[]
        for id,stats in regions.items():
            is_bg=layer=='groups'
            geometry=clipped[id] if is_bg else wards[id]
            counts={k:int(stats['counts'][k]) for k in COUNTS}
            owners={k:stats['owners'][k] for k in OWNERS}
            first=panel.get(id,{}).get('first') if is_bg else None
            years=[]
            for i,y in enumerate(YEARS):
                states=dict(zip(STATESCODES,map(int,stats['states'][i]),strict=True))
                years.append(dict(year=y,states=states,vacant=states['V'],housing=states['R'],construction=states['C'],
                    studyVacant=int(stats['studyVacant'][i]),conversions=stats['conversions'][y],
                    shootings=shoots[layer].get((id,y),0),demolitionPermits=democount[layer].get((id,y),0)))
            record=dict(id=id,name=area_name(id) if is_bg else f'Ward {id}',**counts,owners=owners,
                first=first,shootings=years[-1]['shootings'],paperGroup=(id in panel if is_bg else None))
            if is_bg:
                record['community']=panel.get(id,{}).get('community') or next(iter(dict(community[id].most_common(1))),None)
                record['communityName']=str(community_names.get(record['community'],'Chicago')).title()
            existing=(panel if is_bg else ward_records).get(id)
            if existing and any(existing[k]!=record[k] for k in COUNTS):
                raise ValueError(f'2025 area totals changed for {layer} {id}')
            if existing and existing['shootings']!=record['shootings']:
                raise ValueError(f'2025 shooting totals changed for {layer} {id}')
            overview.append({**record,**area_shape(geometry.simplify(0.00008,preserve_topology=True),7)})
            detail={**record,**area_shape(geometry,9),'eligible':counts['total'], 'inventoryVacant':counts['vacant'],
                'eligibleVacant':years[-1]['vacant'],'vacant':years[-1]['vacant'],'shootings':sum(r['shootings'] for r in years),
                'shootings2025':years[-1]['shootings'],'demolitionPermits':sum(r['demolitionPermits'] for r in years),
                'years':years, 'sources':SOURCE, 'examples':stats['examples'],'plotShards':sorted(stats['shards']),
                'shootingShards':sorted(shot_files[id]) if is_bg else ([id] if any(y['shootings'] for y in years) else [])}
            write(DEST/'areas'/layer/f'{id}.json.gz',detail)
        city=dict(old['city']);city['shootings']=sum(r['shootings'] for r in overview)
        write(DEST/'geography'/f'{layer}.json.gz',{'city':city,'areas':overview})
        totals[layer]=dict(count=len(overview),plots=sum(r['total'] for r in overview),shootings2025=city['shootings'])
    compact(DEST/'geography-release.json',dict(firstYear=2010,lastYear=2025,scoredPlots=len(assignments),paperPlots=len(fixed),
            geographicBlockGroups=len(groups),paperBlockGroups=len(panel),wards=len(wards),areas=totals,shards=shards,
            census='2020 TIGER/Line Illinois block groups',cityBoundary='Chicago city limits, June 2017 (qqq8-j68g)',
            wardBoundary='Chicago wards effective May 2023 (p293-wvbd)'))
    order_ward_shards()
    print(json.dumps(totals),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser();mode=parser.add_mutually_exclusive_group();mode.add_argument('--check',action='store_true');mode.add_argument('--order-wards',action='store_true');args=parser.parse_args()
    if args.check:
        from check_citywide import check
        check()
    elif args.order_wards:
        order_ward_shards()
    else:
        build()
