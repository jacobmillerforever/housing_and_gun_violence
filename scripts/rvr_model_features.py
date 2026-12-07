"""Retrospective within-parcel appearance and administrative change features."""
import warnings
import numpy as np
import pandas as pd
from sklearn.decomposition import PCA
from threadpoolctl import threadpool_limits
from site_state_close_features import CLOSE
from site_state_cmap_transfer_common import HIDDEN
from rvr_model_inputs import OUT
from rvr_model_frame import metadata

ADMIN=['structural_presence','building_area_max','units_max','year_built_newest','assessed_building_positive',
       'assessed_building_fraction','class_residential_member_share','class_vacant_member_share','explicit_vacant_land',
       'cmap_nearest_residential_share','cmap_nearest_vacant_share','cmap_nearest_open_space_share']


def tensor(frame,cols):
    return frame[cols].to_numpy(dtype='float32',na_value=np.nan).reshape(-1,16,len(cols))


def neighbor(a,offset):
    return a[:,np.clip(np.arange(16)+offset,0,15)]


def cosine(a,b):
    return 1-(a*b).sum(axis=-1)/np.maximum(np.linalg.norm(a,axis=-1)*np.linalg.norm(b,axis=-1),1e-8)


def features(frame,fit=False,directory=OUT):
    assert not frame.duplicated(['plot_id','year']).any()
    assert frame.groupby('plot_id',sort=False).size().eq(16).all()
    assert np.all(frame.year.to_numpy().reshape(-1,16)==np.arange(2010,2026))
    assert np.all(frame.plot_id.to_numpy().reshape(-1,16)==frame.plot_id.to_numpy().reshape(-1,16)[:,:1])
    proj={}
    if not fit:
        with np.load(directory/'projections.npz',allow_pickle=False) as archive:
            proj={k:archive[k] for k in archive.files}
    derived={};edge=[]
    for name,cols in [('aerial',CLOSE),('context',HIDDEN)]:
        raw=tensor(frame,cols)
        if fit:
            rows=frame.tabular_split.eq('train').to_numpy(dtype=bool,copy=True)
            if name=='aerial':rows &= frame.close_image_available.to_numpy().astype(bool)
            with threadpool_limits(limits=3):
                pca=PCA(n_components=24,svd_solver='randomized',random_state=711)
                pca.fit(raw.reshape(-1,len(cols))[rows])
            proj[name+'_mean']=pca.mean_;proj[name+'_basis']=pca.components_
        with threadpool_limits(limits=3):
            pcs=(raw-proj[name+'_mean'])@proj[name+'_basis'].T
        if fit:
            train_plots=frame.tabular_split.eq('train').to_numpy().reshape(-1,16)[:,0]
            anchor=pcs[train_plots]
            proj[name+'_vintage_offset']=np.median(anchor-np.median(anchor,axis=1,keepdims=True),axis=0)
        adjusted=pcs-proj[name+'_vintage_offset']
        # Endpoint padding keeps the observed endpoint and never wraps across a parcel.
        left=(neighbor(pcs,-2)+neighbor(pcs,-1))*.5
        right=(neighbor(pcs,1)+neighbor(pcs,2))*.5
        median=np.median(np.stack([neighbor(pcs,i) for i in [-2,-1,0,1,2]]),axis=0)
        for tag,value in [('level',pcs),('median5',median),('before',left),('after',right),
                           ('next_image',neighbor(pcs,1)),('center_contrast',pcs-(left+right)*.5),
                           ('adjusted_consensus',np.median(np.stack([neighbor(adjusted,i) for i in [-2,-1,0,1,2]]),axis=0))]:
            for k in range(value.shape[-1]):
                derived[f'{name}_{tag}_{k}']=value[:,:,k].ravel()
        for tag,a,b in [('previous',raw,neighbor(raw,-1)),('next',raw,neighbor(raw,1)),
                        ('across',neighbor(raw,-1),neighbor(raw,1)),
                        ('sustained',(neighbor(raw,-2)+neighbor(raw,-1))*.5,(raw+neighbor(raw,1))*.5)]:
            key=name+'_distance_'+tag
            derived[key]=cosine(a,b).ravel()
            edge.append(key)
    if fit:np.savez(directory/'projections.npz',**proj)
    for col in ADMIN:
        a=tensor(frame,[col])[:,:,0]
        with warnings.catch_warnings():
            warnings.simplefilter('ignore',RuntimeWarning)
            surrounding=np.nanmedian(np.stack([neighbor(a,i) for i in [-2,-1,0,1,2]]),axis=0)
        derived[col+'_median5']=surrounding.ravel()
        for tag,other in [('delta_previous',neighbor(a,-1)),('delta_next',neighbor(a,1))]:
            k=col+'_'+tag
            derived[k]=(a-other).ravel();edge.append(k)
    extra=pd.DataFrame(derived,index=frame.index)
    names,cats=metadata()
    compact=[c for c in names if c not in set(CLOSE+HIDDEN)]+extra.columns.tolist()
    edge+= [c for c in compact if c.startswith(('permit_','demolition_','construction_','cmap_bracket_')) and c not in cats]
    edge+=['geometry_changed_lag1','close_image_available','year']
    return pd.concat([frame,extra],axis=1),compact,list(dict.fromkeys(edge))


def decode(prob,gate,*,switch,reversal,adaptive):
    """Viterbi on pairs of successive states, with edge-specific costs for changing use."""
    n,times,classes=prob.shape
    rank=np.arange(classes)
    unequal=(rank[:,None]!=rank[None,:]).astype(float)
    backtrack=(rank[:,None,None]==rank[None,None,:]) & (rank[:,None,None]!=rank[None,:,None])
    change_cost=switch+adaptive*np.clip(np.log((1-gate)/np.maximum(gate,1e-6)),-1,3)
    change_cost=np.maximum(change_cost,0)
    logp=np.log(np.clip(prob,1e-12,1))
    # No artificial predecessor for the first observed image.
    dp=logp[:,0,:,None]+logp[:,1,None,:]-change_cost[:,1,None,None]*unequal
    parents=[]
    for t in range(2,times):
        weights=dp[:,:,:,None]-reversal*backtrack[None,:,:,:]
        parents.append(weights.argmax(axis=1).astype(np.int8))
        dp=weights.max(axis=1)+logp[:,t,None,:]-change_cost[:,t,None,None]*unequal
    best=dp.reshape(n,-1).argmax(axis=1)
    path=np.empty((n,times),dtype=np.int8)
    path[:,-2]=best//classes;path[:,-1]=best%classes
    for t in range(times-1,1,-1):
        path[:,t-2]=parents[t-2][np.arange(n),path[:,t-1],path[:,t]]
    return path
