import {zipped} from "./cartography.js";

let grid;
const images = new Map();

async function coverage() {
  if (!grid) grid = zipped(new URL("./ward27/detail/coverage.json", import.meta.url)).then(data => ({
    ...data, years:Object.fromEntries(Object.entries(data.years).map(([year,keys])=>[year,new Set(keys)]))
  })).catch(error => { grid = null; throw error; });
  return grid;
}

export async function wardDetailTiles(year, bounds3857) {
  const index = await coverage(), keys = index.years[year];
  if (!keys || !bounds3857?.every(Number.isFinite)) return [];
  const [west,, ,north] = index.bounds3857;
  const [left,bottom,right,top] = bounds3857;
  const span = index.step*index.tileSize;
  const out = [];
  const lastCol = Math.ceil((Math.min(right,index.bounds3857[2])-west)/span);
  const lastRow = Math.ceil((north-Math.max(bottom,index.bounds3857[1]))/span);
  for(let row=Math.max(0,Math.floor((north-top)/span));row<lastRow;row++) {
    for(let col=Math.max(0,Math.floor((left-west)/span));col<lastCol;col++) {
      const key = col + "_" + row;
      if (!keys.has(key)) continue;
      const x = west + col*span, y = north - row*span;
      out.push({url:new URL("./ward27/detail/"+year+"/"+key+".webp",import.meta.url).href,
        bounds3857:[x,y-span,x+span,y]});
    }
  }
  return out;
}

export function loadWardTile(url) {
  if (!images.has(url)) {
    if (images.size>=40) images.delete(images.keys().next().value);
    const img = new Image();
    img.src = url;
    const promise = img.decode().then(()=>img).catch(error=>{
      if (images.get(url)===promise) images.delete(url);
      throw error;
    });
    images.set(url,promise);
  }
  return images.get(url);
}

export async function wardParcelDetail(year, bounds) {
  const tiles = await wardDetailTiles(year,bounds);
  if (!tiles.length) return null;
  const [left,bottom,right,top] = bounds;
  const size = 384;
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = size;
  const ctx = canvas.getContext("2d",{willReadFrequently:true});
  const [dx,dy]=[size/(right-left),size/(top-bottom)];
  await Promise.all(tiles.map(async ({url,bounds3857})=>{
    const [w,s,e,n] = bounds3857;
    ctx.drawImage(await loadWardTile(url),(w-left)*dx,(top-n)*dy,(e-w)*dx,(n-s)*dy);
  }));
  const center = ctx.getImageData(176,176,32,32).data;
  if (!center.some((value,i)=>i%4===3 && value>127)) return null;
  return {src:canvas.toDataURL("image/png"), source:"Cook County aerial, "+year+" · locally served parcel detail",
    sourceName:"Cook County GIS",sourceUrl:"https://gis.cookcountyil.gov/imagery/rest/services"};
}
