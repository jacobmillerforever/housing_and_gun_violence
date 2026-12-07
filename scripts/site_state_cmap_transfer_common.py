"""Contracts for the matched CMAP-to-site-state feature experiment."""
import numpy as np
import pandas as pd

VARIANTS = ['baseline', 'addition', 'replacement']
HIDDEN = [f'cmap_hidden_{i:03d}' for i in range(192)]
PREDICTOR_TENSORS = ['years', 'numeric', 'numeric_missing', 'categorical',
                    'context_valid', 'image_available', 'mask_available', 'image_features']


def feature_sets(baseline, schema):
    definitions = {x['name']: x for x in schema['features']}
    removed = [n for n in baseline if definitions[n]['group'] == 'image'
               or n.startswith(('p_vacant', 'score_', 'image_pc_', 'image_pca_', 'available_score_years_'))
               or n in ['construction_score_response', 'demolition_score_response',
                        'building_high_score', 'vacant_class_low_score']]
    kept = [n for n in baseline if n not in removed]
    assert removed and kept and not set(baseline).intersection(HIDDEN)
    return dict(baseline=list(baseline), addition=list(baseline)+HIDDEN,
                replacement=kept+HIDDEN), removed


def join_hidden(frame, hidden):
    keys = ['plot_id', 'year']
    if frame.duplicated(keys).any() or hidden.duplicated(keys).any():
        raise ValueError('Repeated plot-year feature identity')
    joined = frame.merge(hidden[keys+HIDDEN], on=keys, how='left', validate='one_to_one',
                         sort=False, indicator=True)
    if not joined._merge.eq('both').all():
        raise ValueError('Missing CMAP hidden features in matched sample')
    if not np.isfinite(joined[HIDDEN].to_numpy()).all():
        raise ValueError('Nonfinite CMAP hidden features')
    if not joined[keys].reset_index(drop=True).equals(frame[keys].reset_index(drop=True)):
        raise ValueError('Feature join changed observation order')
    return joined.drop(columns='_merge')


def assert_separate(frame):
    for key in ['plot_id', 'original_spatial_block', 'image_sha256']:
        if frame.groupby(key).tabular_split.nunique().max() > 1:
            raise ValueError('Cross-split overlap: '+key)
    train = frame[frame.tabular_split.eq('train')]
    if train.groupby('original_spatial_block').tabular_cv_fold.nunique().max() > 1:
        raise ValueError('Spatial block crosses CV folds')


def histories(frame, column, ids):
    return (frame.pivot(index='plot_id', columns='year', values=column)
            .reindex(index=ids, columns=range(2010, 2026)).fillna('?').agg(''.join, axis=1))
