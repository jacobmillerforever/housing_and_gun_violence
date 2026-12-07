"""Native-CRS ArcGIS polygon conversion and bounded intersection derivatives."""
import shapely
from shapely.geometry import Polygon,MultiPolygon,GeometryCollection
from shapely.ops import transform
from pyproj import Transformer


def polygon_from_rings(geometry):
    rings=(geometry or {}).get('rings',[])
    if not rings:return GeometryCollection(),False
    shells=[];holes=[]
    for ring in rings:
        polygon=Polygon(ring)
        (holes if polygon.exterior.is_ccw else shells).append(polygon)
    repaired=False
    if not shells:shells,holes=holes,[];repaired=True
    interiors=[[] for _ in shells]
    for hole in holes:
        parents=[i for i,shell in enumerate(shells) if shell.covers(hole)]
        if parents:
            parent=min(parents,key=lambda i:shells[i].area)
            interiors[parent].append(list(hole.exterior.coords))
        else:
            shells.append(hole);interiors.append([]);repaired=True
    polygons=[Polygon(shell.exterior.coords,inside) for shell,inside in zip(shells,interiors)]
    result=polygons[0] if len(polygons)==1 else MultiPolygon(polygons)
    if not result.is_valid:result=shapely.make_valid(result);repaired=True
    return result,repaired


class NativeIntersection:
    def __init__(self,boundary,sr):
        self.sr=sr;self.wkid=sr.get('latestWkid',sr.get('wkid'))
        project=Transformer.from_crs(4326,self.wkid,always_xy=True).transform
        self.boundary=transform(project,boundary)
        shapely.prepare(self.boundary)

    def rows(self,features,vintage,raw_file):
        converted=[polygon_from_rings(f.get('geometry')) for f in features]
        polygons=[p for p,_ in converted]
        intersects=shapely.intersects(self.boundary,polygons)
        covers=shapely.covers(self.boundary,polygons)
        area=shapely.area(polygons)
        wkt=shapely.to_wkt(polygons,rounding_precision=-1)
        rows=[]
        for index,(feature,(polygon,repaired)) in enumerate(zip(features,converted)):
            positive=bool(intersects[index] and (area[index]>0 if covers[index] else polygon.intersection(self.boundary).area>0))
            row=dict(feature['attributes'])
            row.update(_geometry_esri=feature.get('geometry'),_geometry_crs=self.sr,
                _geometry_wkt=str(wkt[index]),_geometry_wkt_crs=f'EPSG:{self.wkid}',
                _geometry_repaired_for_intersection=repaired,_geometry_missing=polygon.is_empty,
                _intersects_chicago=bool(intersects[index]),_chicago_intersection_positive_area=positive,
                _geometry_vintage=vintage,_bbox_selection=True,_raw_file=raw_file,_source_feature_index=index)
            rows.append(row)
        return rows
