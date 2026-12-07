"""Direct close-crop feature contract and training-only PCA."""
import numpy as np
import pandas as pd
from sklearn.decomposition import PCA

CLOSE=[f'close_resnet_{i:03d}' for i in range(512)]
PCS=[f'close_pc_{i:03d}' for i in range(128)]

def join_close(frame,features):
    keys=['plot_id','year']
    if frame.duplicated(keys).any() or features.duplicated(keys).any():raise ValueError('Duplicate close feature identity')
    result=frame.merge(features,on=keys,how='left',validate='one_to_one',sort=False,indicator=True)
    if not result._merge.eq('both').all():raise ValueError('Missing close feature row')
    if not result[keys].reset_index(drop=True).equals(frame[keys].reset_index(drop=True)):raise ValueError('Close join changed row order')
    if not np.isfinite(result[CLOSE].to_numpy()).all():raise ValueError('Invalid close feature values')
    return result.drop(columns='_merge')

def fit_close_pca(train,seed):
    available=train.close_image_available.eq(1)
    if int(available.sum())<=128:raise ValueError('Too few available training crops for PCA')
    pca=PCA(n_components=128,whiten=False,svd_solver='full',random_state=seed)
    pca.fit(train.loc[available,CLOSE].to_numpy(dtype=np.float32))
    return pca

def close_variant(frame,kind,pca=None):
    result=frame.copy();missing=result.close_image_available.ne(1)
    if kind=='plus_close512':
        result.loc[missing,CLOSE]=np.nan
        return result,CLOSE+['close_image_available']
    if kind=='plus_close_pca128':
        if pca is None:raise ValueError('Training PCA required')
        values=result[CLOSE].to_numpy(dtype=np.float32).copy();values[missing]=pca.mean_
        reduced=pd.DataFrame(pca.transform(values),columns=PCS,index=result.index)
        return pd.concat([result,reduced],axis=1),PCS+['close_image_available']
    if kind=='current_inputs_refit':return result,[]
    raise ValueError('Unknown close feature variant')
