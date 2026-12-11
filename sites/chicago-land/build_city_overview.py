"""Encode the citywide choropleth's exact counts and zoomed-out display geometry."""
import gzip
import json

import numpy as np
from shapely import STRtree
from shapely.geometry import Polygon

from build_citywide_geography import DEST,geography,read
from build_geo import OWNERS,drawing_rings


TARGET=DEST.parent/'assets/chicago-groups.bin.gz'
FIELDS=('total','vacant','baseline','developed','converted','everConverted','certificateAny','shootings')
STEPS=(60000,3000,100,1)  # nanodegrees, maximum ordinary rounding error ~4.2 m in Chicago


def put(buffer,value):
    value=int(value)
    if value<0: raise ValueError('Negative unsigned count')
    while value>=128:
        buffer.append((value&127)+128);value>>=7
    buffer.append(value)


def signed(v):
    return 2*v if v>=0 else -2*v-1


def quantized(rings, min_tier=0):
    result=[]
    for ring in rings:
        orig=np.rint(np.asarray(ring)*1e9).astype(np.int64)
        source_polygon=Polygon(orig)
        for tier in range(min_tier,len(STEPS)):
            step=STEPS[tier];q=np.rint(orig/step).astype(np.int64)*step;poly=Polygon(q)
            if tier==len(STEPS)-1 or (poly.is_valid and poly.area>0 and .85*source_polygon.area<=poly.area<=1.15*source_polygon.area
                           and poly.covers(source_polygon.representative_point())):
                break
        result.append((tier,q,float(np.abs(q-orig).max())/1e9))
    return result


def main():
    source=read(DEST/'geography/groups.json.gz');areas=source['areas']
    labels={a['community'] or '0':a['communityName'] for a in areas}
    header=json.dumps([len(areas),source['city'],labels],separators=(',',':')).encode()
    blob=bytearray(b'CBG1');put(blob,len(header));blob.extend(header)
    fields=[];last=0
    for area in areas:
        uid=int(area['id']);row=[uid-last,*[area[k] for k in FIELDS]];last=uid
        row.extend([area['total']-area['inventory'],area['total']-area['study'],signed(area['studyVacant']-area['vacant']),
                    (area['first'] or 2010)-2010,int(area['paperGroup']),int(area['community'] or 0)])
        row.extend(area['owners'][k] for k in OWNERS);fields.append(row)
    # Adjacent values of the same metric compress better across neighbouring BGs.
    for column in zip(*fields,strict=True):
        for v in column:put(blob,v)
    _,_,exact,_=geography()
    hit_points=STRtree([exact[a['id']].representative_point() for a in areas])
    px,py=-88000000000,41600000000;tiers=[0]*len(STEPS);max_displacement=0
    headers=bytearray();east=bytearray();north=bytearray()
    for index,area in enumerate(areas):
        rings=area['rings']
        detailed=any(Polygon(r).area<=0 for r in rings)
        if detailed: rings=read(DEST/'areas/groups'/f'{area["id"]}.json.gz')['rings']
        shape=exact[area['id']];encoded=quantized(rings)
        def correct_hits():
            hits=set()
            for _,q,_ in encoded:
                hits.symmetric_difference_update(hit_points.query(Polygon(q/1e9),predicate='covers'))
            return hits=={index}
        if not correct_hits():
            # A clipped highway/airport sliver may disappear even at sub-pixel
            # tolerances. Preserve a clickable interior point for every area.
            for tolerance,tier in ((.000008,1),(.000001,2),(0,len(STEPS)-1)):
                geom=shape.simplify(tolerance,preserve_topology=True) if tolerance else shape
                encoded=quantized(drawing_rings(geom,9),tier)
                if correct_hits(): break
            if not correct_hits():raise ValueError(f"Interior hit mismatch for {area['id']}")
        put(headers,len(encoded))
        for tier,q,error in encoded:
            step=STEPS[tier];tiers[tier]+=1;max_displacement=max(max_displacement,error)
            put(headers,len(STEPS)*len(q)+tier)
            x0,y0=px//step,py//step
            for x,y in q.tolist():
                qx,qy=x//step,y//step
                put(east,signed(qx-x0));put(north,signed(qy-y0));x0,y0=qx,qy
            px,py=x0*step,y0*step
    put(blob,len(headers));put(blob,len(east));blob.extend(headers);blob.extend(east);blob.extend(north)
    TARGET.write_bytes(gzip.compress(bytes(blob),compresslevel=9,mtime=0))
    print(f'{len(areas)} block groups, {tiers} rings by precision, maximum per-coordinate rounding {max_displacement:.8f} degrees, {TARGET.stat().st_size:,} bytes.')


if __name__=='__main__':main()
