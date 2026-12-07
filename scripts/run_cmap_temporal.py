"""Prepare/check/train/apply the parcel-timeline model. Never allocates compute."""
import argparse
from datetime import datetime,timezone
import json
from pathlib import Path
import time

import numpy as np
import pandas as pd
import torch

from context_cloud_common import atomic_json,sha
from cmap_temporal_data import prepare_panel,iter_panel_batches,prediction_rows,append_year_manifest
from cmap_temporal_model import ParcelTimeline,masked_loss,endpoint_batch
from cmap_temporal_images import FrozenImages


def tensors(batch,device):
    return {k:torch.from_numpy(v).to(device) for k,v in batch.items() if isinstance(v,np.ndarray)}


def checkpoint(path,model,prepared,encoder_identity,epoch,steps,metrics):
    temporary=Path(path).with_suffix('.tmp')
    torch.save(dict(state_dict=model.state_dict(),spec=prepared['spec'],config=prepared['config'],
        encoder_identity=encoder_identity,source_panel_identity=prepared['identity'],epoch=epoch,optimizer_steps=steps,
        trained=steps>0,metrics=metrics),temporary)
    temporary.replace(path)


def check_bound(deadline,output):
    if time.time()>=deadline or (output/'STOP').exists():raise TimeoutError('Training stopped at its explicit bound or STOP marker')


def evaluate(model,prepared,root,cache,device,deadline,output):
    model.eval();loss_sum=0.;correct=0;count=0
    with torch.inference_mode():
        for batch in iter_panel_batches(root,prepared):
            check_bound(deadline,output)
            values=tensors(cache.fill(batch),device);outputs=model(values)
            mask=values['cmap_validation_mask']
            if mask.any():
                target=values['cmap_target'][mask];logits=outputs['cmap'][mask]
                loss_sum+=float(torch.nn.functional.cross_entropy(logits,target,reduction='sum'))
                correct+=int((logits.argmax(-1)==target).sum());count+=len(target)
    return dict(masked_label_rows=count,masked_label_loss=loss_sum/count if count else None,
        masked_label_accuracy=correct/count if count else None,
        interpretation='Artificial missing-label reconstruction within the observed panel; not a new-parcel forecast score')


def fit(args,prepared):
    if not args.allow_training:raise PermissionError('Training is disabled. A later explicit authorization and --allow-training are required.')
    if not args.max_hours or args.max_hours<=0:raise ValueError('Supply a separately authorized positive training duration')
    if prepared.get('inference_only'):raise ValueError('Appended-year panels are inference inputs, not an automatic retraining request')
    if not args.encoder_weights or not args.encoder_weights.exists():raise ValueError('Verified ImageNet encoder weights are required')
    output=args.output;output.mkdir(parents=True,exist_ok=True)
    if any(output.iterdir()):raise ValueError('Use an empty output directory; never overwrite an existing run')
    config=prepared['config'];spec=prepared['spec'];torch.manual_seed(config['seed']);torch.set_num_threads(2)
    device=torch.device(args.device);deadline=time.time()+args.max_hours*3600
    model=ParcelTimeline(len(spec['numeric']),len(spec['categorical']),len(spec['cmap_classes']),config,args.encoder_weights).to(device)
    identity=sha(args.encoder_weights)
    cache=FrozenImages(args.panel/'image_features.sqlite',identity,model,device,minimum_free_gib=config['minimum_free_gib'])
    optimizer=torch.optim.AdamW([p for p in model.parameters() if p.requires_grad],lr=config['learning_rate'],weight_decay=config['weight_decay'])
    counts=np.maximum(1,np.array(spec['class_counts'],dtype=float))
    weights=torch.tensor(np.minimum(np.sqrt(counts.max()/counts),5),dtype=torch.float32,device=device)
    rng=np.random.default_rng(config['seed']);steps=0;best=float('inf');metrics={}
    atomic_json(output/'RUNNING.json',dict(utc=datetime.now(timezone.utc).isoformat(),training_started=True,
        source_panel_identity=prepared['identity'],deadline_unix=deadline,device=str(device),context='full_panel_bidirectional'))
    epoch=0
    try:
        for epoch in range(config['epochs']+config['final_refit_epochs']):
            refit=epoch>=config['epochs']
            if epoch==config['epochs'] and (output/'best.pt').exists():
                model.load_state_dict(torch.load(output/'best.pt',map_location=device,weights_only=True)['state_dict'])
                optimizer=torch.optim.AdamW([p for p in model.parameters() if p.requires_grad],lr=config['learning_rate']/3,weight_decay=config['weight_decay'])
            model.train()
            for batch in iter_panel_batches(args.panel,prepared,shuffle=True,epoch=epoch):
                check_bound(deadline,output)
                values=tensors(cache.fill(batch),device)
                check_bound(deadline,output)
                mask_name='observed_mask' if refit else 'fit_mask'
                supervised=values['cmap_'+mask_name]|values['site_'+mask_name]|values['binary_'+mask_name]
                if not supervised.any():continue
                optimizer.zero_grad(set_to_none=True)
                loss,_=masked_loss(model(values),values,config,mask_name=mask_name,class_weights=weights)
                cutoffs=[]
                for i in range(len(batch['plot_ids'])):
                    indices=torch.where(supervised[i])[0].cpu().numpy()
                    chosen=int(rng.choice(indices)) if len(indices) else 0
                    cutoffs.append(int(values['years'][i,chosen]))
                endpoint=endpoint_batch(values,torch.tensor(cutoffs,device=device),spec['numeric'],spec['categorical'])
                extra,_=masked_loss(model(endpoint),endpoint,config,mask_name=mask_name,class_weights=weights)
                loss=loss+config['endpoint_auxiliary_weight']*extra
                if not torch.isfinite(loss):raise ValueError('Non-finite training loss')
                loss.backward();torch.nn.utils.clip_grad_norm_(model.parameters(),1.);optimizer.step();steps+=1
                if steps%100==0:atomic_json(output/'progress.json',dict(epoch=epoch+1,optimizer_steps=steps,loss=float(loss.detach()),refit_all_observed=refit))
            if not refit:
                metrics=evaluate(model,prepared,args.panel,cache,device,deadline,output)
                score=metrics['masked_label_loss']
                if score is None or score<best:
                    best=float('inf') if score is None else score
                    checkpoint(output/'best.pt',model,prepared,identity,epoch,steps,metrics)
            checkpoint(output/'last.pt',model,prepared,identity,epoch,steps,metrics)
        checkpoint(output/'model.pt',model,prepared,identity,epoch,steps,metrics)
        atomic_json(output/'COMPLETE.json',dict(trained=True,optimizer_steps=steps,model_sha256=sha(output/'model.pt'),validation=metrics,full_panel_refit_epochs=config['final_refit_epochs']))
    except Exception as exc:
        checkpoint(output/'last.pt',model,prepared,identity,epoch,steps,metrics)
        atomic_json(output/'STOPPED.json',dict(error=type(exc).__name__,detail=str(exc),optimizer_steps=steps,complete=False))
        raise
    finally:cache.close()


def predict(args,prepared):
    state=torch.load(args.checkpoint,map_location='cpu',weights_only=True)
    if not state.get('trained') or state.get('optimizer_steps',0)<1:raise ValueError('A fitted checkpoint is required; no labels can be filled yet')
    if prepared['spec']!=state['spec']:raise ValueError('Prepare the inference panel using this checkpoint frozen preprocessing')
    config=state['config'];spec=state['spec'];device=torch.device(args.device)
    model=ParcelTimeline(len(spec['numeric']),len(spec['categorical']),len(spec['cmap_classes']),config).to(device)
    model.load_state_dict(state['state_dict']);model.eval();torch.set_num_threads(2)
    args.output.mkdir(parents=True,exist_ok=True)
    if any(args.output.iterdir()):raise ValueError('Use an empty prediction output directory')
    cache=FrozenImages(args.panel/'image_features.sqlite',state['encoder_identity'],model,device,minimum_free_gib=config['minimum_free_gib'])
    files={};rows=0
    try:
        with torch.inference_mode():
            for index,batch in enumerate(iter_panel_batches(args.panel,prepared)):
                probability=model(tensors(cache.fill(batch),device))['cmap'].softmax(-1).cpu().numpy()
                frame=pd.DataFrame(prediction_rows(batch,probability,spec))
                path=args.output/f'part_{index:07d}.parquet';frame.to_parquet(path,index=False,compression='zstd')
                files[path.name]=sha(path);rows+=len(frame)
        atomic_json(args.output/'COMPLETE.json',dict(complete=True,rows=rows,years=prepared['years'],classes=spec['cmap_classes'],
            checkpoint_sha256=sha(args.checkpoint),panel_identity=prepared['identity'],files=files,
            policy='Observed labels are preserved. Predictions and inferred replacements remain explicitly identified.'))
    finally:cache.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__);sub=parser.add_subparsers(dest='action',required=True)
    p=sub.add_parser('prepare');p.add_argument('--data',type=Path,required=True);p.add_argument('--manifest',type=Path,required=True)
    p.add_argument('--output',type=Path,required=True);p.add_argument('--config',type=Path,required=True)
    p.add_argument('--checkpoint',type=Path,help='Use frozen preprocessing when preparing an appended inference year')
    p=sub.add_parser('append-year');p.add_argument('--manifest',type=Path,required=True)
    p.add_argument('--extension',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
    p=sub.add_parser('fetch');p.add_argument('--manifest',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
    for name in ['fit','predict']:
        p=sub.add_parser(name);p.add_argument('--panel',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
        p.add_argument('--device',default='cpu')
        if name=='fit':
            p.add_argument('--allow-training',action='store_true');p.add_argument('--max-hours',type=float)
            p.add_argument('--encoder-weights',type=Path)
        else:p.add_argument('--checkpoint',type=Path,required=True)
    args=parser.parse_args()
    # Guard before reading data, loading weights, constructing an optimizer or touching CUDA.
    if args.action=='fit' and not args.allow_training:raise PermissionError('Training remains disabled; explicit later authorization is required')
    if args.action=='fetch':
        from cmap_training_release import fetch_assets
        manifest=json.loads(args.manifest.read_text())
        if not manifest.get('ready_for_training'):raise ValueError('Base release must be complete')
        fetch_assets(manifest,args.output)
        atomic_json(args.output/'manifest.json',manifest)
    elif args.action=='append-year':
        if args.output.exists():raise ValueError('Use a new combined manifest path')
        atomic_json(args.output,append_year_manifest(json.loads(args.manifest.read_text()),json.loads(args.extension.read_text())))
    elif args.action=='prepare':
        manifest=json.loads(args.manifest.read_text());config=json.loads(args.config.read_text())
        contract=json.loads((args.data/'feature_contract.json').read_text())
        spec=torch.load(args.checkpoint,map_location='cpu',weights_only=True)['spec'] if args.checkpoint else None
        print(json.dumps(prepare_panel(args.data,manifest,args.output,contract,config,frozen_spec=spec)))
    else:
        prepared=json.loads((args.panel/'PANEL_READY.json').read_text())
        for name,digest in prepared['files'].items():
            if sha(args.panel/name)!=digest:raise ValueError('Prepared panel changed')
        (fit if args.action=='fit' else predict)(args,prepared)


if __name__=='__main__':main()
