"""Verified bounded cloud reads and reusable frozen-encoder features."""
from collections import OrderedDict
import hashlib
import io
from pathlib import Path
import sqlite3
import zipfile

import numpy as np
from PIL import Image
import torch

from context_cloud_common import Cloud
from cmap_training_release import GCSZip
from cmap_temporal_data import require_space


class FrozenImages:
    def __init__(self,path,encoder_identity,model,device,cloud_factory=Cloud,minimum_free_gib=5):
        self.path=Path(path);self.path.parent.mkdir(parents=True,exist_ok=True)
        self.identity=encoder_identity;self.model=model;self.device=device
        self.cloud_factory=cloud_factory;self.clouds={};self.archives=OrderedDict();self.minimum_free=minimum_free_gib
        self.db=sqlite3.connect(self.path)
        self.db.execute('CREATE TABLE IF NOT EXISTS features(key TEXT PRIMARY KEY,value BLOB NOT NULL)')

    def archive(self,row,kind):
        bucket=row[kind+'_bucket'];name=row[kind+'_archive_object'];generation=str(row[kind+'_generation'])
        key=(bucket,name,generation)
        if key not in self.archives:
            cloud=self.clouds.setdefault(bucket,self.cloud_factory(bucket)) if bucket not in self.clouds else self.clouds[bucket]
            remote=GCSZip(cloud,name,generation)
            self.archives[key]=(remote,zipfile.ZipFile(remote))
        self.archives.move_to_end(key)
        while len(self.archives)>8:
            _,(remote,archive)=self.archives.popitem(last=False);archive.close();remote.close()
        return self.archives[key][1]

    @staticmethod
    def has_mask(row,kind):
        return isinstance(row.get(kind+'_mask_member'),str) and isinstance(row.get(kind+'_mask_sha256'),str)

    def key(self,row,kind):
        parts=[self.identity,'rgb-normalized-global-plus-target-pool-v1',row[kind+'_image_sha256'],
            row[kind+'_mask_sha256'] if self.has_mask(row,kind) else 'mask-unavailable']
        return hashlib.sha256('|'.join(parts).encode()).hexdigest()

    def pixels(self,row,kind):
        archive=self.archive(row,kind)
        content=archive.read(row[kind+'_member'])
        if hashlib.sha256(content).hexdigest()!=row[kind+'_image_sha256']:raise ValueError('Image checksum changed')
        with Image.open(io.BytesIO(content)) as image:
            image.load()
            if image.mode!='RGB' or image.size!=(384,384):raise ValueError('Unexpected image format')
            pixels=np.asarray(image,dtype=np.float32)/255.
        mask=np.zeros((384,384),dtype=np.float32)
        if self.has_mask(row,kind):
            content=archive.read(row[kind+'_mask_member'])
            if hashlib.sha256(content).hexdigest()!=row[kind+'_mask_sha256']:raise ValueError('Mask checksum changed')
            with Image.open(io.BytesIO(content)) as image:
                image.load()
                if image.size!=(384,384) or image.mode not in ['1','L']:raise ValueError('Unexpected mask format')
                mask=(np.asarray(image)>0).astype(np.float32)
        pixels=(pixels-np.array([.485,.456,.406],dtype=np.float32))/np.array([.229,.224,.225],dtype=np.float32)
        return torch.from_numpy(np.concatenate([pixels.transpose(2,0,1),mask[None]],axis=0))

    def fill(self,batch):
        b,t=batch['years'].shape;dimension=self.model.image_dimension
        result=np.zeros((b*t,2,dimension),dtype=np.float32);pending=[]
        masks=np.zeros((b*t,2),dtype=bool)
        def flush():
            if not pending:return
            require_space(self.path.parent,self.minimum_free)
            values=self.model.encode_images(torch.stack([p[3] for p in pending]).to(self.device)).float().cpu().numpy()
            for (i,k,key,_),value in zip(pending,values):
                packed=value.astype(np.float16);result[i,k]=packed.astype(np.float32)
                self.db.execute('INSERT OR IGNORE INTO features VALUES (?,?)',(key,packed.tobytes()))
            self.db.commit();pending.clear()
        for i,row in enumerate(batch['rows']):
            for k,kind in enumerate(['close','wide']):
                if not row[kind+'_available']:continue
                masks[i,k]=self.has_mask(row,kind);key=self.key(row,kind)
                cached=self.db.execute('SELECT value FROM features WHERE key=?',(key,)).fetchone()
                if cached:
                    value=np.frombuffer(cached[0],dtype=np.float16)
                    if len(value)!=dimension or not np.isfinite(value).all():raise ValueError('Encoder cache is invalid')
                    result[i,k]=value.astype(np.float32)
                else:
                    pending.append((i,k,key,self.pixels(row,kind)))
                    if len(pending)>=self.model.config['image_chunk_size']:flush()
        flush();batch['image_features']=result.reshape(b,t,2,dimension);batch['mask_available']=masks.reshape(b,t,2)
        return batch

    def close(self):
        for remote,archive in self.archives.values():archive.close();remote.close()
        self.db.close()
