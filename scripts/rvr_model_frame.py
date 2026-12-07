"""Join versioned annual predictors and verify frozen-generation inference on the new queue."""
import json
import numpy as np
import pandas as pd
from catboost import CatBoostClassifier
from rvr_model_inputs import ROOT,DATA,RESEARCH,OUT,QUEUE,KEY
from site_state_close_features import CLOSE
from site_state_cmap_transfer_common import HIDDEN
from context_cloud_common import sha,atomic_json
from scipy.special import softmax

V8=RESEARCH/'site_state_temporal_v8'
V9=RESEARCH/'site_state_temporal_v9'
CLASSES=list('RNBCAYOV')
def metadata():
    if (OUT/'input_schema.json').is_file():
        schema=json.loads((OUT/'input_schema.json').read_text())
        return schema['features'],schema['categorical']
    lock=json.loads((ROOT/'output/site-state-temporal-v9/MODEL_LOCKED.json').read_text())
    cats=json.loads((V9/'protocol.json').read_text())['categorical']
    return lock['features'],cats


def prepare_tabular(wanted=None,destination=DATA):
    import duckdb
    names,_=metadata()
    base=[c for c in names if c not in set(HIDDEN+CLOSE+['close_image_available'])]
    if wanted is None:
        wanted=pd.read_parquet(QUEUE/'split_manifest.parquet',columns=['plot_id'])
    quoted=','.join('p."'+c+'"' for c in ['plot_id',*base])
    with duckdb.connect(config={'threads':3,'memory_limit':'1200MB'}) as con:
        con.register('wanted',wanted)
        def read(src):
            return con.execute(f'SELECT {quoted} FROM read_parquet(?) p SEMI JOIN wanted USING(plot_id)',[str(src)]).df()
        primary=read(RESEARCH/'vacancy_tabular_v1/full_universe_features/*.parquet')
        missing=set(wanted.plot_id)-set(primary.plot_id)
        if missing:
            extra=read(RESEARCH/'homework_cmap2010_v1/features/*.parquet')
            primary=pd.concat([primary,extra[extra.plot_id.isin(missing)]],ignore_index=True)
    assert len(primary)==len(wanted)*16 and not primary.duplicated(KEY).any(),(len(primary),set(wanted.plot_id)-set(primary.plot_id))
    primary.to_parquet(destination/'queue_tabular.parquet',index=False)


def build():
    ids=pd.read_parquet(DATA/'split_manifest.parquet')
    names,cats=metadata()
    base=[c for c in names if c not in set(CLOSE+HIDDEN+['close_image_available'])]
    legacy=pd.read_parquet(V8/'labeled_plot_feature_histories.parquet',columns=['plot_id',*base])
    for n in ['cmap_hidden_features','close_frozen_features']:
        legacy=legacy.merge(pd.read_parquet(V9/(n+'.parquet')),on=KEY,validate='one_to_one')
    q=pd.read_parquet(DATA/'queue_tabular.parquet').merge(pd.read_parquet(DATA/'queue_embeddings.parquet'),on=KEY,validate='one_to_one')
    assert set(names)<=set(q) and len(q)==1584
    f=pd.concat([legacy[~legacy.plot_id.isin(q.plot_id)][['plot_id',*names]],q[['plot_id',*names]]],ignore_index=True)
    f=f.merge(ids,on='plot_id',validate='many_to_one').sort_values(KEY).reset_index(drop=True)
    assert not f.duplicated(KEY).any()
    assert np.array_equal(f.year.to_numpy().reshape(-1,16),np.broadcast_to(np.arange(2010,2026),(len(ids),16)))
    for c in names:
        if c in cats:
            f[c]=f[c].astype('string').fillna('__MISSING__').astype(str)
        else:
            f[c]=pd.to_numeric(f[c],errors='raise').astype(np.float32)
    f.to_parquet(DATA/'model_inputs.parquet',index=False,compression='zstd')
    pred=f[KEY].copy()
    for v in ['v7','v9']:
        directory=ROOT/('output/site-state-temporal-'+v)
        lock=json.loads((directory/'MODEL_LOCKED.json').read_text())
        assert sha(directory/'model.cbm')==lock['model_sha256'] and lock['features']==names
        model=CatBoostClassifier()
        model.load_model(str(directory/'model.cbm'))
        prob=softmax(np.log(np.maximum(model.predict_proba(f[names],thread_count=4),1e-15))/lock['temperature'],axis=1)
        for j,c in enumerate(CLASSES):pred[v+'_p_'+c]=prob[:,j]
        params=json.loads((directory/'ALL_CHOICES_LOCKED.json').read_text())['selected']
        codes=np.asarray(CLASSES)[prob.argmax(axis=1)]
        if any(params.values()):
            from site_state_sequence_decode import decode_frame
            z=f[KEY].copy()
            z['raw_state']=codes;z['predicted_state']=codes
            for j,c in enumerate(CLASSES):z['p_'+c]=prob[:,j]
            obs=pd.read_parquet(RESEARCH/'site_state_temporal_v6/full_cmap_observations.parquet',filters=[('plot_id','in',ids.plot_id.tolist())])
            codes=decode_frame(z,obs,CLASSES,params).predicted_state.to_numpy()
        pred[v+'_state']=codes
    replay=pred.merge(pd.read_parquet(QUEUE/'scores.parquet'),on=KEY,validate='one_to_one')
    mismatched=replay.v7_state.ne(replay.replacement_state)
    check=dict(queue_rows=len(replay),state_disagreements=int(mismatched.sum()),
               largest_available_probability_delta=float(np.nanmax(abs(replay[['v7_p_'+c for c in CLASSES]].to_numpy()-replay[['replacement_p_'+c for c in CLASSES]].to_numpy()))))
    atomic_json(DATA/'baseline_replay.json',check)
    print(check,flush=True)
    # Published GPU/CPU feature extraction can differ slightly near a tree cut.
    # Preserve the actual frozen V7 output as the comparison on every sampled plot.
    pstate=pd.Series(replay.replacement_state.to_numpy(),index=pd.MultiIndex.from_frame(replay[KEY]))
    keys=pd.MultiIndex.from_frame(pred[KEY]);use=keys.isin(pstate.index)
    pred.loc[use,'v7_state']=pstate.reindex(keys[use]).to_numpy()
    pred.to_parquet(DATA/'baseline_predictions.parquet',index=False)


if __name__=='__main__':
    import argparse
    p=argparse.ArgumentParser()
    p.add_argument('stage',choices=['tabular','assemble'])
    {'tabular':prepare_tabular,'assemble':build}[p.parse_args().stage]()
