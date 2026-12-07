"""Bounded parcel-panel preparation, masks and yearly prediction provenance."""
import hashlib
import json
from pathlib import Path
import shutil

import duckdb
import numpy as np
import pandas as pd

from context_cloud_common import atomic_json,sha
from cmap_training_release import open_catalog,safe_destination


def stable_number(value):
    return int.from_bytes(hashlib.blake2b(str(value).encode(),digest_size=8).digest(),'little')


def require_space(path,minimum):
    if shutil.disk_usage(path).free<minimum*1024**3:raise RuntimeError('Preparation would breach the configured disk reserve')


def append_year_manifest(base,extension):
    """Compose an audited new year without changing any old asset or class vocabulary."""
    year=int(extension['year'])
    if year in base['image_years'] or year<=max(base['image_years']):raise ValueError('Append a new later year')
    if not extension.get('ready_for_inference'):raise ValueError('New-year source/identity audits have not passed')
    if extension['expected_properties']!=base['expected_properties']:raise ValueError('Reconcile parcel identities before appending a year')
    required={f'{name}/year_{year}.parquet' for name in ['predictors','metadata','images']}
    if not required<={a['path'] for a in extension['assets']}:raise ValueError('New-year features, metadata and imagery are required')
    old={a['path'] for a in base['assets']}
    if old.intersection(a['path'] for a in extension['assets']):raise ValueError('An extension cannot overwrite original assets')
    return dict(base,assets=base['assets']+extension['assets'],image_years=base['image_years']+[year],
        base_dataset_version=base.get('base_dataset_version',base['version']),inference_extension_years=base.get('inference_extension_years',[])+[year])


def feature_spec(c,contract,config):
    types=dict((r[0],r[1]) for r in c.execute('DESCRIBE training_predictors').fetchall())
    names=contract['features']
    if list(types)!=['plot_id']+names:raise ValueError('Predictor schema differs from the frozen feature contract')
    if any(n.startswith('cmap_') or n in ['plot_id','image_id','owner_signature','account_signature','annotation_json'] for n in names):
        raise ValueError('Targets or identifiers entered the predictor contract')
    categorical=[n for n in names if any(t in types[n] for t in ['VARCHAR','STRING'])]
    numeric=[n for n in names if n not in categorical]
    expressions=[]
    for n in numeric:
        value=f'TRY_CAST("{n}" AS DOUBLE)'
        transformed=f'CASE WHEN isfinite({value}) THEN sign({value})*ln(1+abs({value})) END'
        expressions += [f'avg({transformed})',f'stddev_pop({transformed})']
    values=c.execute('SELECT '+','.join(expressions)+' FROM training_predictors').fetchone()
    means=[0. if values[2*i] is None else values[2*i] for i in range(len(numeric))]
    scales=[1. if values[2*i+1] is None or values[2*i+1]<1e-6 else values[2*i+1] for i in range(len(numeric))]
    counts=c.execute('SELECT cmap_target,count(*) FROM cmap_targets WHERE target_available GROUP BY 1 ORDER BY 1').fetchall()
    return dict(numeric=numeric,categorical=categorical,means=means,scales=scales,
        cmap_classes=[r[0] for r in counts],class_counts=[r[1] for r in counts],
        categorical_buckets=config['categorical_buckets'],normalization='signed log1p then frozen mean/scale; missing=0 plus explicit mask')


def prepare_panel(data,manifest,output,contract,config,*,frozen_spec=None):
    data=Path(data);output=Path(output);output.mkdir(parents=True,exist_ok=True)
    if not manifest.get('ready_for_training'):raise ValueError('Full source release is incomplete')
    years=manifest['image_years']
    if years[:len(config['years'])]!=config['years']:raise ValueError('The complete 2010-2025 panel must remain present')
    if manifest.get('base_dataset_version',manifest['version'])!=config['dataset_version']:raise ValueError('Unexpected base dataset')
    if years!=sorted(set(years)):raise ValueError('Years must be unique and ordered')
    if years!=config['years'] and frozen_spec is None:raise ValueError('An appended year requires checkpoint-frozen preprocessing')
    for asset in manifest['assets']:
        path=safe_destination(data,asset['path'])
        if not path.exists() or sha(path)!=asset['sha256']:raise ValueError('Download and verify source asset '+asset['path'])
    c=open_catalog(data,manifest)
    try:
        c.execute('SET memory_limit=\'1000MB\'');c.execute('SET threads=2');c.execute('SET preserve_insertion_order=false')
        spec=frozen_spec or feature_spec(c,contract,config)
        if set(spec['numeric']+spec['categorical'])!=set(contract['features']):raise ValueError('Checkpoint feature contract changed')
        source_hash=hashlib.sha256(json.dumps(manifest,sort_keys=True).encode()).hexdigest()
        identity=hashlib.sha256(json.dumps([source_hash,spec,config,sha(Path(__file__))],sort_keys=True).encode()).hexdigest()
        preparing=output/'PREPARING.json'
        if preparing.exists() and json.loads(preparing.read_text())['identity']!=identity:raise ValueError('Use a new directory for changed panel inputs')
        atomic_json(preparing,dict(identity=identity))
        ready=output/'PANEL_READY.json'
        if ready.exists():
            previous=json.loads(ready.read_text())
            if previous['identity']!=identity:raise ValueError('Use a new prepared directory for changed inputs')
            for file,digest in previous['files'].items():
                if sha(safe_destination(output,file))!=digest:raise ValueError('Prepared panel changed')
            return previous
        files={}
        mismatches=c.execute('''SELECT count(*) FROM training_metadata m JOIN training_images i USING(plot_id,year)
            WHERE m.image_id IS DISTINCT FROM i.image_id OR m.geometry_sha256 IS DISTINCT FROM i.geometry_sha256
                OR m.geometry_year IS DISTINCT FROM i.geometry_year OR m.image_geometry_basis IS DISTINCT FROM i.image_geometry_basis''').fetchone()[0]
        if mismatches:raise ValueError('Image and metadata identities disagree')
        for year in years:
            require_space(output,config['minimum_free_gib'])
            folder=output/str(year);folder.mkdir(exist_ok=True)
            receipt=folder/'YEAR_READY.json'
            if receipt.exists():
                previous=json.loads(receipt.read_text())
                if previous['identity']!=identity:raise ValueError('Annual preparation inputs changed')
                for name,digest in previous['files'].items():
                    if sha(safe_destination(output,name))!=digest:raise ValueError('Annual shard changed')
                files.update(previous['files']);continue
            query=f'''SELECT p.*,m.image_id,m.geometry_sha256,m.geometry_year,m.image_geometry_basis,
                m.training_geometry_hold,m.geographic_training_eligible,m.assigned_split,
                i.* EXCLUDE(plot_id,year,image_id,geometry_sha256,geometry_year,image_geometry_basis),
                t.cmap_target observed_cmap_target,t.major_code observed_cmap_major_code,
                coalesce(t.target_available,false) observed_cmap_available,
                coalesce(s.training_eligible,false) cmap_eligible,
                h.site_state human_site_state,h.binary_vacant human_binary_vacant,
                coalesce(h.matches_collected_close_image,false) human_image_matches,
                coalesce(d.duplicate_image_split_conflict,false) duplicate_image_split_conflict,
                CAST('0x'||substr(md5(p.plot_id),1,8) AS UBIGINT)%{config['panel_partitions']} shard
                FROM training_predictors p JOIN training_metadata m USING(plot_id,year)
                JOIN training_images i USING(plot_id,year)
                LEFT JOIN cmap_targets t USING(plot_id,year)
                LEFT JOIN supervised_cmap_rows s ON p.plot_id=s.plot_id AND p.year=s.year
                LEFT JOIN human_labels_with_image_identity h ON p.plot_id=h.plot_id AND p.year=h.year
                LEFT JOIN image_duplicate_holds d ON p.plot_id=d.plot_id
                WHERE p.year={int(year)}'''
            count,unique=c.execute('SELECT count(*),count(DISTINCT plot_id) FROM ('+query+')').fetchone()
            if count!=unique or count!=manifest['expected_properties']:raise ValueError('Annual parcel coverage is not reconciled')
            c.execute(f"COPY ({query} ORDER BY p.plot_id) TO '{folder.as_posix()}' (FORMAT PARQUET,PARTITION_BY(shard),COMPRESSION ZSTD,OVERWRITE_OR_IGNORE)")
            annual={p.relative_to(output).as_posix():sha(p) for p in folder.glob('shard=*/*.parquet')}
            atomic_json(receipt,dict(identity=identity,year=year,rows=count,files=annual));files.update(annual)
        result=dict(identity=identity,source_manifest_sha256=source_hash,years=years,spec=spec,config=config,
            expected_properties=manifest['expected_properties'],files=files,training_started=False,
            source_release_version=manifest['version'],inference_only=bool(manifest.get('inference_extension_years')))
        atomic_json(ready,result);return result
    finally:c.close()


def encode_frame(frame,spec,config,years):
    """Return one full timeline per plot; labels never enter predictor tensors."""
    frame=frame.sort_values(['plot_id','year']).reset_index(drop=True)
    ids=frame.plot_id.drop_duplicates().tolist();length=len(years)
    expected=pd.MultiIndex.from_product([ids,years],names=['plot_id','year'])
    actual=pd.MultiIndex.from_frame(frame[['plot_id','year']])
    if frame.duplicated(['plot_id','year']).any() or not actual.equals(expected):raise ValueError('Every parcel must have exactly one row for every panel year')
    raw=np.column_stack([pd.to_numeric(frame[n],errors='coerce').to_numpy(dtype=np.float64,na_value=np.nan) for n in spec['numeric']])
    missing=~np.isfinite(raw);raw[missing]=0
    numeric=np.sign(raw)*np.log1p(np.abs(raw))
    numeric=(numeric-np.array(spec['means']))/np.array(spec['scales']);numeric[missing]=0
    numeric=np.clip(numeric,-12,12).astype(np.float32)
    cats=np.zeros((len(frame),len(spec['categorical'])),dtype=np.int64)
    for i,name in enumerate(spec['categorical']):
        cats[:,i]=[0 if pd.isna(x) else 1+stable_number(name+'='+str(x))%(spec['categorical_buckets']-1) for x in frame[name]]
    shape=(len(ids),length)
    result=dict(plot_ids=ids,rows=frame.to_dict('records'),years=np.tile(np.array(years,dtype=np.int64),(len(ids),1)),
        numeric=numeric.reshape(*shape,-1),numeric_missing=missing.reshape(*shape,-1),categorical=cats.reshape(*shape,-1),
        context_valid=np.ones(shape,dtype=bool),image_available=np.stack([frame.close_available,frame.wide_available],axis=-1).astype(bool).reshape(*shape,2),
        mask_available=np.zeros((*shape,2),dtype=bool))
    held=np.array([stable_number(f'{p}:{y}:{config["seed"]}')%10000<10000*config['validation_fraction'] for p,y in zip(frame.plot_id,frame.year)])
    quality_ok=(~frame.training_geometry_hold.fillna(True)&frame.geographic_training_eligible.fillna(False)&
        ~frame.duplicate_image_split_conflict.fillna(True)).to_numpy(dtype=bool)
    human_ok=frame.human_image_matches.fillna(False).to_numpy(dtype=bool)&quality_ok
    mappings={'cmap':{v:i for i,v in enumerate(spec['cmap_classes'])},'site':{v:i for i,v in enumerate(config['human_site_classes'])}}
    values={'cmap':frame.observed_cmap_target,'site':frame.human_site_state,'binary':frame.human_binary_vacant}
    for head in ['cmap','site','binary']:
        if head=='binary':labels=np.array([int(v) if pd.notna(v) and v in [0,1] else -100 for v in values[head]],dtype=np.int64)
        else:labels=np.array([mappings[head].get(v,-100) if pd.notna(v) else -100 for v in values[head]],dtype=np.int64)
        eligible=(frame.cmap_eligible.fillna(False).to_numpy(dtype=bool)&quality_ok if head=='cmap' else human_ok)&(labels>=0)
        validation=held.copy()
        if head=='cmap':
            counts=np.array(spec['class_counts']);validation &= np.array([counts[v]>=10 if v>=0 else False for v in labels])
        result[head+'_target']=labels.reshape(shape)
        result[head+'_observed_mask']=eligible.reshape(shape)
        result[head+'_fit_mask']=(eligible&~validation).reshape(shape)
        result[head+'_validation_mask']=(eligible&validation).reshape(shape)
    return result


def iter_panel_batches(root,prepared,*,shuffle=False,epoch=0):
    root=Path(root);config=prepared['config'];rng=np.random.default_rng(config['seed']+epoch)
    partitions=list(range(config['panel_partitions']))
    if shuffle:rng.shuffle(partitions)
    for shard in partitions:
        pieces=[]
        for year in prepared['years']:
            paths=sorted((root/str(year)/f'shard={shard}').glob('*.parquet'))
            if not paths:raise ValueError('Prepared panel partition is missing')
            pieces.extend(pd.read_parquet(path) for path in paths)
        frame=pd.concat(pieces,ignore_index=True);ids=frame.plot_id.drop_duplicates().to_numpy()
        frame=frame.set_index('plot_id',drop=False)
        if shuffle:rng.shuffle(ids)
        for start in range(0,len(ids),config['batch_size']):
            wanted=ids[start:start+config['batch_size']]
            yield encode_frame(frame.loc[wanted].reset_index(drop=True),prepared['spec'],config,prepared['years'])


def prediction_rows(batch,probabilities,spec):
    flat=probabilities.reshape(-1,len(spec['cmap_classes']))
    if not np.isfinite(flat).all() or not np.allclose(flat.sum(axis=1),1,atol=1e-5):raise ValueError('Invalid prediction probabilities')
    rows=[]
    for source,probability in zip(batch['rows'],flat):
        index=int(probability.argmax());predicted=spec['cmap_classes'][index]
        observed=source.get('observed_cmap_target');preserve=bool(source.get('observed_cmap_available')) and pd.notna(observed)
        rows.append(dict(plot_id=source['plot_id'],year=int(source['year']),image_id=source['image_id'],
            observed_cmap_target=observed if pd.notna(observed) else None,observed_cmap_major_code=source.get('observed_cmap_major_code'),
            model_cmap_target=predicted,model_confidence=float(probability[index]),
            filled_cmap_target=observed if preserve else predicted,label_source='observed_cmap' if preserve else 'model_inferred',
            class_probabilities=probability.tolist(),close_available=bool(source['close_available']),wide_available=bool(source['wide_available']),
            training_geometry_hold=bool(source['training_geometry_hold']),context_start_year=int(batch['years'].min()),context_end_year=int(batch['years'].max())))
    return rows
