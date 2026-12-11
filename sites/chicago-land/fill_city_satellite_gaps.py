"""Use additional clear observations from the selected year to fill remaining satellite gaps."""
import argparse
import hashlib
import io
import math
from pathlib import Path

import numpy as np
from PIL import Image
from scipy.ndimage import binary_dilation

from build_city_aerials import HALF, MAX_Z, OUTPUT, REGION, SIZE, bounds, cloud_upload, encode, mask, response
from city_aerial_sources import STAC, WORK, asset_window, checksum, city_shape, read, save
from verify_city_aerials import PREFIX, api, client


def expanded_observations(year):
    work=WORK/"satellite"/str(year)
    dst,receipt=work/"additional.webp",work/"additional.json"
    if dst.exists() and receipt.exists():return Image.open(dst).convert("RGBA"),read(receipt)
    original=read(work/"coverage.json")
    before=Image.open(work/"rgb.webp").convert("RGBA")
    w,h=before.size;b=original["bounds"]
    # Edge-centred pixels have usable observation support on both sides of the
    # municipal line; the high-resolution final output is clipped to the line.
    needed=binary_dilation(mask(b,w,h),iterations=2)&(np.array(before.getchannel("A"))<128)
    out=np.zeros((h,w,4),dtype="uint8")
    params={"collections":"sentinel-2-l2a","bbox":",".join(map(str,city_shape().bounds)),
            "datetime":f"{year}-01-01/{year}-12-31","limit":100,"sortby":"+properties.eo:cloud_cover",
            "query":'{"eo:cloud_cover":{"lt":75}}'}
    path=work/"alternative-scenes.json"
    if not path.exists():save(path,response(STAC+"/search",params).json()["features"])
    scenes=read(path)
    seen={s["id"] for s in original["items"]}
    first=sorted(scenes,key=lambda s:(s["properties"]["eo:cloud_cover"],s["id"]))
    # Different acquisition dates can resolve clouds/shadow in the interior.
    order=sorted(first,key=lambda q:q["id"] in seen)
    evidence=[]
    for item in order:
        if not needed.any():break
        if item["properties"]["datetime"][:4]!=str(year):raise ValueError("Wrong acquisition year")
        scl,valid=asset_window(item,"SCL",[1],b,w,h)
        use=needed & valid & np.isin(scl[0],[2,4,5,6,7])
        if not use.any():continue
        rgb,covered=asset_window(item,"visual",[1,2,3],b,w,h)
        use &= covered
        if not use.any():continue
        out[use,:3]=rgb.transpose(1,2,0)[use];out[use,3]=255;needed[use]=False
        evidence.append({"item":item["id"],"date":item["properties"]["datetime"][:10],"pixels":int(use.sum())})
        print(year,"additional scene",evidence[-1]["date"],int(use.sum()),"remaining",int(needed.sum()),flush=True)
        # A handful of unresolved 10 m boundary sample points is disclosed.
        if needed.sum()<25:break
    if not evidence:raise RuntimeError(f"No new same-year observations in {year}")
    im=Image.fromarray(out);encode(dst,im,86)
    info={"bounds":b,"items":evidence,"remainingDesiredCells":int(needed.sum())}
    save(receipt,info)
    return im,info


def additional_tiles(year):
    session=client();d=OUTPUT/str(year);record=read(d/"coverage.json")
    work=WORK/"satellite"/str(year)
    archive=d/"tiles.bin"
    if not archive.exists():
        archive=work/"baseline.bin"
        if not archive.exists() or archive.stat().st_size!=record["bytes"]:
            with session.get(api(year,"tiles.bin"),params={"alt":"media"},stream=True,timeout=(15,180)) as resp:
                resp.raise_for_status()
                stage=archive.with_suffix(".part")
                with stage.open("wb") as output:
                    for payload in resp.iter_content(1024*1024):output.write(payload)
                stage.replace(archive)
    with archive.open("rb") as fp:
        if hashlib.file_digest(fp,"sha256").hexdigest()!=record["sha256"]:raise ValueError("Wrong baseline archive")
    asset,extra=expanded_observations(year)
    city_pixel_count=record["cityPixels"]
    sw,ss,se,sn=extra["bounds"];dx,dy=asset.width/(se-sw),asset.height/(sn-ss)
    idx=read(d/"index.json")[str(MAX_Z)]
    groups={}
    for sy,row in idx.items():
        y=int(sy)
        for x,start,count in zip(row[0::3],row[1::3],row[2::3]):
            groups.setdefault((x//4*4,y//4*4),[]).append((x,y,start,count))
    summary={"preview":Image.open(d/"preview.webp").convert("RGBA"),"overview":Image.open(d/"overview.webp").convert("RGBA")}
    patches=[];recovered=0
    with archive.open("rb") as src:
        for (mx,my),cells in sorted(groups.items()):
            patch=Image.new("RGBA",(4*SIZE,4*SIZE));samples=0
            for x,y,start,count in cells:
                b=bounds(MAX_Z,x,y)
                window=((b[0]-sw)*dx,(sn-b[3])*dy,(b[2]-sw)*dx,(sn-b[1])*dy)
                cover=asset.transform((SIZE,SIZE),Image.Transform.EXTENT,window,resample=Image.Resampling.NEAREST)
                alpha=np.array(cover.getchannel("A"))>127
                if not alpha.any():continue
                src.seek(start)
                with Image.open(io.BytesIO(src.read(count))) as original:
                    old=np.array(original.convert("RGBA").getchannel("A"))>127
                add=alpha&~old&mask(b,SIZE,SIZE)
                if not add.any():continue
                cover.putalpha(Image.fromarray(add.astype(np.uint8)*255))
                patch.paste(cover,((x-mx)*SIZE,(y-my)*SIZE));samples+=int(add.sum())
            if not samples:continue
            clip=patch.getchannel("A").getbbox();patch=patch.crop(clip)
            origin=bounds(MAX_Z,mx,my)
            scale=(origin[2]-origin[0])/SIZE
            b=[origin[0]+clip[0]*scale,origin[3]-clip[3]*scale,origin[0]+clip[2]*scale,origin[3]-clip[1]*scale]
            key=f"{mx}-{my}.webp"; file=d/"gaps"/key
            display=patch.resize((max(1,math.ceil(patch.width/4)),max(1,math.ceil(patch.height/4))),Image.Resampling.LANCZOS)
            encode(file,display,72)
            patches.append({"bounds3857":b,"image":f"citywide/aerial/{year}/gaps/"+key,"pixels":samples})
            recovered+=samples
            for im in summary.values():
                x0=math.floor((b[0]-sw)/(se-sw)*im.width);x1=math.ceil((b[2]-sw)/(se-sw)*im.width)
                y0=math.floor((sn-b[3])/(sn-ss)*im.height);y1=math.ceil((sn-b[1])/(sn-ss)*im.height)
                if x1>x0 and y1>y0:im.alpha_composite(patch.resize((x1-x0,y1-y0),Image.Resampling.LANCZOS),(x0,y0))
    if not patches:raise RuntimeError("Additional observations do not overlap actual municipal gaps")
    for kind,image in summary.items():encode(d/f"gap-{kind}.webp",image,65 if kind=="preview" else 74)
    prefix=f"citywide/aerial/{year}/"
    info={"year":year,"source":"10 m Copernicus Sentinel-2 satellite imagery","dates":sorted({s["date"] for s in extra["items"]}),
          "pixels":recovered,"coverage":recovered/city_pixel_count,"index":prefix+"gap-index.json",
          "cityPreview":prefix+"gap-preview.webp","cityOverview":prefix+"gap-overview.webp"}
    save(d/"gap-index.json",patches);save(d/"gap.json",info)
    if archive.parent==work and archive.name=="baseline.bin":archive.unlink()
    return patches,info


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--year",type=int,choices=(2020,2022,2024),required=True)
    parser.add_argument("--stage",action="store_true")
    args=parser.parse_args();year=args.year;d=OUTPUT/str(year)
    if (d/"gap.json").exists():patches,info=read(d/"gap-index.json"),read(d/"gap.json")
    else:patches,info=additional_tiles(year)
    if args.stage:
        session=client()
        from concurrent.futures import ThreadPoolExecutor
        files=[d/"gaps"/Path(p["image"]).name for p in patches]+[d/"gap-preview.webp",d/"gap-overview.webp",d/"gap-index.json"]
        with ThreadPoolExecutor(5) as pool:
            list(pool.map(lambda p:cloud_upload(session,p,f"{PREFIX}/{year}/"+p.relative_to(d).as_posix()),files))
        cloud_upload(session,d/"gap.json",f"{PREFIX}/{year}/gap.json")
    print(year,info["pixels"],"recovered pixels in",len(patches),"supplementary windows",flush=True)
