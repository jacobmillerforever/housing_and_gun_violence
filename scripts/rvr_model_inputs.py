"""Extract only the 99 reviewed sites from the immutable aerial/CMAP feature archives."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
from pathlib import Path
import struct
import threading
import zipfile

import numpy as np
import pandas as pd
from context_cloud_common import atomic_json,sha
from site_state_cmap_transfer_common import PREDICTOR_TENSORS,HIDDEN
from site_state_close_features import CLOSE

ROOT=Path(__file__).resolve().parents[1]
RESEARCH=ROOT/'data/interim/research'
DATA=RESEARCH/'site_state_reversal_v10'
OUT=ROOT/'output/site-state-reversal-v10'
QUEUE=RESEARCH/'rvr_label_review100_v1'
KEY=['plot_id','year']


def take_rows(stream,archive,key,ix):
    info=archive.getinfo(key+'.npy')
    assert info.compress_type==zipfile.ZIP_STORED
    stream.seek(info.header_offset)
    local=stream.read(30)
    assert local[:4]==b'PK\x03\x04'
    name,extra=struct.unpack('<HH',local[26:30])
    stream.seek(info.header_offset+30+name+extra)
    version=np.lib.format.read_magic(stream)
    reader={1:np.lib.format.read_array_header_1_0,2:np.lib.format.read_array_header_2_0}[version[0]]
    shape,fortran,dtype=reader(stream)
    assert not fortran and not dtype.hasobject
    offset=stream.tell()
    width=int(np.prod(shape[1:]))*dtype.itemsize
    vals=[]
    for i in ix:
        stream.seek(offset+int(i)*width)
        vals.append(np.frombuffer(stream.read(width),dtype=dtype).reshape(shape[1:]))
    return np.stack(vals)


def fetch(wanted=None,destination=DATA,byte_limit=2**30,request_limit=5000,cloud=None):
    from cmap_training_release import GCSZip
    from context_local_cloud import LocalCloud
    files=destination/'tensors'
    files.mkdir(parents=True,exist_ok=True)
    inputs=json.loads((RESEARCH/'site_state_v7_full_panel_v1/full_inputs.json').read_text())
    s=pd.read_parquet(QUEUE/'split_manifest.parquet') if wanted is None else wanted[['plot_id']].copy()
    s['shard']=s.plot_id.map(lambda p:int(hashlib.md5(p.encode()).hexdigest()[:8],16)%128)
    cloud=cloud or LocalCloud(inputs['hidden_bucket'])
    request=cloud.session.request
    guard=threading.Lock()
    ledger_path=destination/'cloud_read_meter.json'
    ledger=json.loads(ledger_path.read_text()) if ledger_path.exists() else dict(bytes_reserved=0,requests=0)
    def metered(method,url,**kwargs):
        assert method=='GET'
        hdr=kwargs.get('headers',{}).get('Range')
        size=65536
        if hdr:
            a,b=map(int,hdr.removeprefix('bytes=').split('-'))
            size=b-a+1
        with guard:
            if ledger['bytes_reserved']+size>byte_limit or ledger['requests']>=request_limit:
                raise RuntimeError('Reached the configured cloud read limit')
            ledger['bytes_reserved']+=size
            ledger['requests']+=1
            atomic_json(ledger_path,ledger)
        return request(method,url,**kwargs)
    cloud.session.request=metered
    def read(part):
        i,subset=part
        target=files/f'part_{i:03}.npz'
        if target.exists():
            with np.load(target,allow_pickle=False) as z:
                assert set(z['plot_ids'].astype(str))==set(subset.plot_id)
            return
        pointer=inputs['tensor_parts'][i]
        bucket,name=pointer['uri'][5:].split('/',1)
        assert bucket==inputs['hidden_bucket']
        with GCSZip(cloud,name,pointer['generation']) as stream,zipfile.ZipFile(stream) as archive:
            idx=np.load(io.BytesIO(archive.read('plot_ids.npy')),allow_pickle=False).astype(str)
            ix=np.flatnonzero(np.isin(idx,subset.plot_id))
            assert set(idx[ix])==set(subset.plot_id),(i,subset.plot_id.tolist(),idx[ix])
            rows={key:take_rows(stream,archive,key,ix) for key in PREDICTOR_TENSORS}
        assert np.all(rows['years']==np.arange(2010,2026))
        tmp=target.with_suffix('.tmp')
        with tmp.open('wb') as f:
            np.savez_compressed(f,plot_ids=idx[ix],**rows)
        tmp.replace(target)
    with ThreadPoolExecutor(max_workers=7) as pool:
        for j,_ in enumerate(pool.map(read,s.groupby('shard')),1):
            if j%12==0:print('Extracted archive groups:',j,flush=True)
    print('Completed read meter',ledger,flush=True)


def embed(destination=DATA,expected_plots=99):
    import torch
    from cmap_temporal_model import ParcelTimeline
    inputs=json.loads((RESEARCH/'site_state_v7_full_panel_v1/full_inputs.json').read_text())
    h=inputs['encoder']['sha256']
    cpfile=next((RESEARCH/'cmap_training_sample_v1/temporal_training').glob('*/inference_probes/'+h+'_model.pt'))
    assert sha(cpfile)==h
    checkpoint=torch.load(cpfile,map_location='cpu',weights_only=False)
    spec=checkpoint['spec']
    assert checkpoint['source_panel_identity']==inputs['panel_identity']
    torch.set_num_threads(3)
    model=ParcelTimeline(len(spec['numeric']),len(spec['categorical']),len(spec['cmap_classes']),checkpoint['config'])
    model.load_state_dict(checkpoint['state_dict']);model.eval()
    saved=[]
    hook=model.cmap.register_forward_pre_hook(lambda m,a:saved.append(a[0].detach().numpy()))
    frames=[]
    for path in sorted((destination/'tensors').glob('*.npz')):
        with np.load(path,allow_pickle=False) as z:
            batch={k:torch.from_numpy(z[k]) for k in PREDICTOR_TENSORS}
            batch['image_features']=batch['image_features'].float()
            with torch.inference_mode():model(batch)
            f=pd.DataFrame(saved.pop().reshape(-1,192),columns=HIDDEN)
            close=pd.DataFrame(batch['image_features'][:,:,0,:].reshape(-1,512).numpy(),columns=CLOSE)
            f=pd.concat([f,close],axis=1)
            f['close_image_available']=z['image_available'][:,:,0].reshape(-1).astype('int8')
            f['plot_id']=np.repeat(z['plot_ids'],16);f['year']=z['years'].ravel()
            frames.append(f)
    hook.remove()
    out=pd.concat(frames,ignore_index=True)
    assert len(out)==expected_plots*16 and not out.duplicated(KEY).any()
    out.to_parquet(destination/'queue_embeddings.parquet',index=False)


if __name__=='__main__':
    fetch()
    embed()
