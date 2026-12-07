"""Soft CMAP-conditioned sequence costs; never alter annual probabilities or labels."""
import numpy as np
import pandas as pd

VINTAGES=(2010,2013,2015,2020,2023)


def stability_edges(observations,years):
    """Flag annual boundaries bracketed by two valid, same-detailed-code inventories."""
    years=np.asarray(years,dtype=int);result=np.zeros(len(years),dtype=bool)
    if observations.duplicated('year').any():raise ValueError('Duplicate CMAP vintage')
    observed={int(r['year']):r for r in observations.to_dict('records')}
    for start,end in zip(VINTAGES,VINTAGES[1:]):
        a,b=observed.get(start),observed.get(end)
        if not a or not b:continue
        if a['cmap_state'] not in 'RVO' or b['cmap_state'] not in 'RVO':continue
        if pd.isna(a['major_code']) or pd.isna(b['major_code']) or str(a['major_code'])!=str(b['major_code']):continue
        if a['cmap_state']!=b['cmap_state']:continue
        if any(not (.99<=r['coverage_share']<=1.001) or r['unknown_share']>.01 or r['major_share']<.5 for r in (a,b)):continue
        result[1:] |= (years[:-1]>=start)&(years[1:]<=end)&(np.diff(years)==1)
    return result


def costs(classes):
    k=len(classes);ids=np.arange(k)
    switch=(ids[:,None]!=ids[None,:]).astype(float)
    c=np.asarray(classes)=='C'
    # Two construction legs cost the same as a direct use change, not less.
    switch[c[:,None]|c[None,:]]*=.5
    a,b,cidx=ids[:,None,None],ids[None,:,None],ids[None,None,:]
    reversal=(a==cidx)&(a!=b)
    singleton=np.isin(np.asarray(classes),['O','Y'])[None,:,None]&(a!=b)&(b!=cidx)
    return switch,(reversal|singleton).astype(float)


def decode(probabilities,classes,switch=0.,reversal=0.,cmap=0.,stable=None):
    p=np.asarray(probabilities,dtype=float);n,k=p.shape
    if k!=len(classes) or n==0 or not np.isfinite(p).all() or (p<0).any() or not np.allclose(p.sum(axis=1),1):raise ValueError('Invalid probabilities')
    if min(switch,reversal,cmap)<0:raise ValueError('Negative temporal cost')
    if stable is None:stable=np.zeros(n,dtype=bool)
    stable=np.asarray(stable,dtype=bool)
    if stable.shape!=(n,):raise ValueError('Stability must describe each annual boundary')
    if n==1 or switch==reversal==cmap==0:return p.argmax(axis=1)
    emission=-np.log(np.clip(p,1e-15,1));change,short=costs(classes)
    pair=emission[0,:,None]+emission[1,None,:]+(switch+cmap*stable[1])*change
    back=np.zeros((n,k,k),dtype=np.int16)
    for t in range(2,n):
        candidate=pair[:,:,None]+reversal*short
        back[t]=candidate.argmin(axis=0)
        pair=candidate.min(axis=0)+emission[t,None,:]+(switch+cmap*stable[t])*change
    path=np.empty(n,dtype=int);path[-2:]=np.unravel_index(pair.argmin(),pair.shape)
    for t in range(n-1,1,-1):path[t-2]=back[t,path[t-1],path[t]]
    return path


def decode_frame(frame,observations,classes,parameters):
    result=frame.copy();classes=np.asarray(classes)
    lookup={p:g for p,g in observations.groupby('plot_id',sort=False)}
    empty=observations.iloc[:0]
    for plot,g in result.groupby('plot_id',sort=False):
        g=g.sort_values('year')
        # Missing/ineligible annual rows start a new independent sequence.
        for segment in np.split(np.arange(len(g)),np.flatnonzero(np.diff(g.year.to_numpy())!=1)+1):
            h=g.iloc[segment]
            stable=stability_edges(lookup.get(plot,empty),h.year.to_numpy())
            result.loc[h.index,'predicted_state']=classes[decode(h[['p_'+c for c in classes]].to_numpy(),classes,stable=stable,**parameters)]
    return result
