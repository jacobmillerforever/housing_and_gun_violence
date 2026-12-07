"""Masked annual, boundary, and one-year-reversal metrics for complete prediction histories."""
import numpy as np
import pandas as pd
from rvr_model_frame import CLASSES


def summarize(truth,pred,flag):
    known=truth>=0
    edge=known[:,:-1]&known[:,1:]
    complete=edge[:,:-1]&edge[:,1:]
    true_change=edge&(truth[:,1:]!=truth[:,:-1])
    change=edge&(pred[:,1:]!=pred[:,:-1])
    exact=change&true_change&(pred[:,:-1]==truth[:,:-1])&(pred[:,1:]==truth[:,1:])
    real=complete&(truth[:,:-2]==truth[:,2:])&(truth[:,:-2]!=truth[:,1:-1])
    flip=complete&(pred[:,:-2]==pred[:,2:])&(pred[:,:-2]!=pred[:,1:-1])
    matched=(pred==truth)
    exact_flip=flip&real&matched[:,:-2]&matched[:,1:-1]&matched[:,2:]
    v,r=CLASSES.index('V'),CLASSES.index('R')
    vr=edge&(truth[:,:-1]==v)&(truth[:,1:]==r)
    pvr=edge&(pred[:,:-1]==v)&(pred[:,1:]==r)
    rvr=complete&(truth[:,:-2]==r)&(truth[:,1:-1]==v)&(truth[:,2:]==r)
    prvr=complete&(pred[:,:-2]==r)&(pred[:,1:-1]==v)&(pred[:,2:]==r)
    def arr(x):return int(x.sum())
    def rate(a,b):return float(a/b) if b else None
    errors=arr(known&~matched)
    spurious=arr(flip&~real)
    n=arr(known)
    f1=[]
    for c in range(len(CLASSES)):
        y=known&(truth==c);p=known&(pred==c)
        if y.any():f1.append(2*arr(y&p)/(arr(y)+arr(p)))
    return dict(plots=len(truth),labeled_years=n,annual_errors=errors,accuracy=rate(n-errors,n),
        macro_f1=float(np.mean(f1)),triplets=arr(complete),false_flips=spurious,
        predicted_flips=arr(flip),true_flips=arr(real),exact_true_flips=arr(exact_flip),
        edges=arr(edge),true_changes=arr(true_change),predicted_changes=arr(change),exact_changes=arr(exact),
        exact_change_recall=rate(arr(exact),arr(true_change)),exact_change_precision=rate(arr(exact),arr(change)),
        true_v_to_r=arr(vr),pred_v_to_r=arr(pvr),exact_v_to_r=arr(vr&pvr),
        false_v_to_r=arr(pvr&~vr),v_to_r_recall=rate(arr(vr&pvr),arr(vr)),
        flagged_events=arr(flag&complete),true_flagged_rvr=arr(flag&rvr),
        unsupported_flagged_rvr=arr(flag&prvr&~rvr),confirmed_flagged_rvr_recovered=arr(flag&prvr&rvr))


def encode(states):
    return pd.Series(states).map({c:i for i,c in enumerate(CLASSES)}).fillna(-1).astype('int8').to_numpy()


def context(frame,labels,events):
    keys=frame[['plot_id','year']]
    truth=encode(keys.merge(labels[['plot_id','year','site_state']],on=['plot_id','year'],how='left',
                            validate='one_to_one').site_state).reshape(-1,16)
    roster=frame.iloc[::16][['plot_id','original_spatial_block','cohort','tabular_split']].reset_index(drop=True)
    idx=dict(zip(roster.plot_id,roster.index))
    flag=np.zeros((len(roster),14),dtype=bool)
    for e in events.itertuples():
        if e.plot_id in idx: flag[idx[e.plot_id],int(e.housing_return_year)-2012]=True
    return truth,flag,roster


def cohort_metrics(context,pred):
    truth,flag,roster=context
    groups={'all':np.ones(len(roster),dtype=bool),'review':roster.cohort.eq('reversal_review').to_numpy(),
            'legacy':roster.cohort.ne('reversal_review').to_numpy()}
    return {k:summarize(truth[a],pred[a],flag[a]) for k,a in groups.items() if a.any()}


def selection(metrics,reference):
    # Validation-only ranking: protect genuine transitions and ordinary annual
    # accuracy, then minimize extra errors for spurious short spells.
    a=metrics['all']; ref=reference['all']
    def recall(row):
        return row['exact_changes']/max(1,row['true_changes'])
    violations=max(0,recall(ref)-.10-recall(a))
    for s in ['legacy','review']:
        violations+=max(0,reference[s]['accuracy']-.025-metrics[s]['accuracy'])
    loss=0.
    for s,w in [('legacy',.4),('review',.6)]:
        row=metrics[s]
        loss+=w*(row['annual_errors']/row['labeled_years']+3*row['false_flips']/max(1,row['triplets'])
                 +row['false_v_to_r']/max(1,row['edges']))
    loss+=.10*(1-recall(a))+.06*(1-a['exact_changes']/max(1,a['predicted_changes']))
    return [round(violations,8),round(loss,8)]
