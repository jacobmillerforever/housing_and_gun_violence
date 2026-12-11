"""Restore small, verified display derivatives of the private County photo archive."""
import argparse
import io
import math
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

import pyarrow.parquet as pq
import shapely
from PIL import Image
from shapely.geometry import box

from build_ward_aerial_archive import discover_native_tiles, restore
from build_ward_aerials import NATIVE
from city_aerial_sources import MOSAIC_YEARS, NATIVE_CACHE, ROOT, WORK, checksum, city_shape, read, save


def city_keys():
    geom = shapely.transform(city_shape(), NATIVE.transform, interleaved=False)
    shapely.prepare(geom)
    w,s,e,n = (math.floor(v / 1024) for v in geom.bounds)
    return [f"{x}_{y}.jpg" for x in range(w,e+1) for y in range(s,n+1)
            if geom.intersects(box(x*1024,y*1024,(x+1)*1024,(y+1)*1024))]


def cache_derivative(year, key, content, provenance):
    if checksum(content) != provenance["sha256"]:
        raise ValueError(f"Source digest disagreement in {year}/{key}")
    path = NATIVE_CACHE / str(year) / Path(key).with_suffix(".jpg")
    path.parent.mkdir(parents=True,exist_ok=True)
    with Image.open(io.BytesIO(content)) as im:
        if im.size != (2048,2048) or im.format != "JPEG":
            raise ValueError(f"Unexpected native photograph in {year}/{key}")
        im.draft("RGB",(512,512))
        photo = im.convert("RGB").resize((384,384),Image.Resampling.LANCZOS)
        with NamedTemporaryFile(dir=path.parent,delete=False) as staged:
            photo.save(staged,format="JPEG",quality=86,optimize=False)
    Path(staged.name).replace(path)
    save(path.with_suffix(".json"), {**provenance,"derivativeSha256":checksum(path.read_bytes())})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--years",nargs="+",type=int,choices=MOSAIC_YEARS,default=MOSAIC_YEARS)
    parser.add_argument("--workers",type=int,default=10)
    args = parser.parse_args()
    sys.path.append(str(ROOT/"model"))
    from imagery import drive_session
    from context_local_cloud import LocalCloud
    import chicago_infill
    legacy=ROOT/"archive/legacy-workspace"
    sys.path.append(str(legacy/"scripts"))
    chicago_infill.__path__.append(str(legacy/"src/chicago_infill"))
    directory=ROOT/"data/interim/research/cmap_training_sample_v1"
    cfg=read(directory/"cloud_job/data/config.json")
    cloud=LocalCloud(cfg["output_bucket"])
    keys=city_keys()
    index={row["key"]:row for row in pq.read_table(directory/"images/source_tiles.parquet").to_pylist()}
    listing=WORK/"source-index.json"
    objects=read(listing) if listing.exists() else {}
    missing=[y for y in args.years if str(y) not in objects]
    if missing:
        objects.update(discover_native_tiles(cloud,keys,cfg["version"],missing))
        save(listing,objects)
    with drive_session("windows") as auth:
        for year in args.years:
            restore(year,keys,index,objects,auth,cloud,args.workers,"both",NATIVE_CACHE,".jpg",cache_derivative)
            save(NATIVE_CACHE/str(year)/"complete.json",{"year":year,"cityGridCount":len(keys)})


if __name__ == "__main__":
    main()
