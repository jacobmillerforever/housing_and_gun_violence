"""Build small camera tiles from the verified historical O'Hare aerial supplements."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import io
import math

import numpy as np
from PIL import Image

from build_city_aerials import HALF, MAX_Z, OUTPUT, SIZE, cloud_upload, encode
from city_aerial_sources import checksum, read, save
from verify_city_aerials import PREFIX, client


def build(year,stage):
    directory=OUTPUT/str(year)
    edge=read(directory/'edge.json')
    raw=(directory/'edge-photo.webp').read_bytes()
    if checksum(raw)!=edge['sha256']:raise ValueError('Airport source image changed')
    photo=Image.open(io.BytesIO(raw)).convert('RGBA')
    w,s,e,n=edge['bounds3857']
    dx,dy=(e-w)/photo.width,(n-s)/photo.height
    if abs(dx-dy)>1e-8 or abs(dx-2*HALF/(2**MAX_Z)/SIZE)>1e-8:
        raise ValueError('Airport grid changed')
    prefix=f'citywide/aerial/{year}/'
    tile_dir=directory/'edge-tiles-v1'
    tile_dir.mkdir(exist_ok=True)
    patches=[]
    paths=[]
    for top in range(0,photo.height,SIZE):
        for left in range(0,photo.width,SIZE):
            crop=photo.crop((left,top,left+SIZE,top+SIZE))
            footprint=crop.getchannel('A').getbbox()
            if not footprint:continue
            col,row,right,bottom=footprint
            tile=crop.crop(footprint)
            path=tile_dir/f'{left//SIZE}-{top//SIZE}.webp'
            tile.save(path,'WEBP',quality=90,method=4,exact=True)
            original=np.array(tile)
            with Image.open(path) as encoded:display=np.array(encoded.convert('RGBA'))
            if not np.array_equal(original[:,:,3],display[:,:,3]):raise ValueError('Airport alpha mask changed')
            valid=original[:,:,3]>127
            # The source is already WebP. Use lossless encoding when another
            # WebP pass would shift a visible channel by more than 2.5 RMS levels.
            rms=float(np.sqrt(np.mean((original[valid,:3].astype(float)-display[valid,:3])**2)))
            if rms>2.5:
                tile.save(path,'WEBP',lossless=True,method=3,exact=True)
                rms=0.
            patches.append({'image':prefix+path.relative_to(directory).as_posix(),'bounds3857':[
                w+(left+col)*dx,n-(top+bottom)*dy,w+(left+right)*dx,n-(top+row)*dy],
                'pixels':int(valid.sum()),'bytes':path.stat().st_size,'channelRms':round(rms,3),
                'sha256':checksum(path.read_bytes())})
            paths.append(path)
    if sum(p['pixels'] for p in patches)!=edge['pixels']:raise ValueError('Airport source footprint changed')
    medium=directory/'edge-medium-v1.webp'
    photo.thumbnail((800,math.ceil(800*photo.height/photo.width)),Image.Resampling.LANCZOS)
    encode(medium,photo,77)
    index=directory/'edge-tile-index-v1.json'
    save(index,patches)
    info={'index':prefix+index.name,'medium':prefix+medium.name,'sourceSha256':edge['sha256'],
          'indexSha256':checksum(index.read_bytes()),'mediumSha256':checksum(medium.read_bytes()),
          'tiles':len(patches),'pixels':edge['pixels'],'bytes':sum(p['bytes'] for p in patches)}
    ready=directory/'edge-navigation-v1.json'
    save(ready,info)
    if stage:
        session=client()
        def upload(path):
            target=path.relative_to(directory).as_posix()
            cloud_upload(session,path,f'{PREFIX}/{year}/{target}')
        with ThreadPoolExecutor(6) as pool:list(pool.map(upload,[*paths,medium,index]))
        upload(ready)
    print(year,len(patches),'airport tiles, largest',max(p['bytes'] for p in patches),
          'bytes, maximum RGB RMS',max(p['channelRms'] for p in patches),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--years',nargs='+',type=int,choices=range(2010,2016),default=list(range(2010,2016)))
    parser.add_argument('--stage',action='store_true')
    args=parser.parse_args()
    for year in args.years:build(year,args.stage)
