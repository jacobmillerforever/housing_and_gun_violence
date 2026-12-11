import {AtlasMap, prepareArea, frame, measures, overlays, xy} from "./cartography.js";
import {loadAerialBoundaries, loadCityOverview, loadRegionOverview, loadRegionPlots, loadRegionShootings} from "./citywide-region.js";
import {renderShootingDetails} from "./shooting-details.js";

const $=id=>document.getElementById(id);
const number=n=>Number(n).toLocaleString("en-US");
const pilotId="170314207003";
const woodlawn={title:"Woodlawn",key:"group",id:pilotId,layer:"groups",subtitle:"Block group 3, census tract 4207"};
const ward27={title:"Ward 27",key:"ward",id:"27",layer:"wards",subtitle:"Current ward boundary · effective May 2023"};
const layerNames={groups:"block group",wards:"ward"};
let pilot=woodlawn;
const states={V:"Vacant and unused",R:"Housing",C:"Construction or demolition",A:"Accessory structure",Y:"Side yard",O:"Other open use",B:"Building of unknown use",N:"Nonresidential building"};
const icons={
  map:"m3 5 6-2 6 2 6-2v16l-6 2-6-2-6 2z M9 3v16 M15 5v16",
  book:"M3 4c4-.6 6 .2 9 2 3-1.8 5-2.6 9-2v14c-4-.5-6 .3-9 2-3-1.7-5-2.5-9-2z M12 6v14",
  layers:"m3 8 9-5 9 5-9 5z M3 12l9 5 9-5 M3 16l9 5 9-5",
  grid:"M3 4h18v16H3z M3 11h18 M10 4v16 M16 11v9",down:"m6 9 6 6 6-6",
  plot:"m3 15 11-8 7 3-11 9z M6 13V9 M15 8V5",house:"m2 11 10-8 10 8 M5 10v11h14V10 M10 21v-7h4v7",
  pulse:"M2 13h5l3-7 4 13 3-8h5",rank:"M4 19V11h4v8 M10 19V7h4v12 M16 19V3h4v16",
  search:"M16 16l5 5 M18 10a8 8 0 1 1-16 0 8 8 0 1 1 16 0",satellite:"m3 11 9-7 9 7-9 8z M5 15l7 6 7-6",
  plus:"M4 12h16 M12 4v16",minus:"M4 12h16",fit:"M3 9V3h6 M15 3h6v6 M21 15v6h-6 M9 21H3v-6",
  info:"M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0 M12 11v6 M12 7v.1",close:"m5 5 14 14 M19 5 5 19",
  undo:"m9 5-6 6 6 6 M4 11h10a6 6 0 0 1 6 6"
};
for(const el of document.querySelectorAll("[data-icon]")){
  el.outerHTML='<svg class="icon" aria-hidden="true" viewBox="0 0 24 24"><path d="'+icons[el.dataset.icon]+'"/></svg>';
}
const layers=new Map(), memo=new Map();
let city,meta,locationArea=null,detail=false,generation=0,plotList=[],matches=[],searchIndex=-1;
let inspectorOpen=false,closingForNavigation=false;
let shootingData=null, cumulativeShootings=false;
const map=new AtlasMap($("canvas"),{hover,pick,camera:updateAerialTiles,
  neighborIntent:()=>inspectorOpen||document.querySelector("dialog[open]")?null:generation,
  boundaryError:index=>{if(detail&&map.boundaries===index)$("retryNeighbors").hidden=false;},
  ready:()=>{$("initialCity").hidden=true;}});
function cached(key,load){
  if(!memo.has(key))memo.set(key,load().catch(error=>{memo.delete(key);throw error;}));
  return memo.get(key);
}
function getLayer(key){
  return cached(key,async()=>{
    const value=await loadCityOverview(key);
    const layer=value.areas.map(prepareArea);
    layers.set(key,layer);
    city=value.city;
    return layer;
  });
}
function alertMap(msg=""){
  $("mapMessage").textContent=msg;$("mapMessage").hidden=!msg;
}
function updateRoute(plot=null,year=displayedYear,replace=false){
  const url=new URL(location.href);url.search="";
  if(detail){
    url.searchParams.set(pilot.key,pilot.id);
    if(plot)url.searchParams.set("plot",plot);
    if(year!==2025)url.searchParams.set("year",String(year));
    if(!$("showShootings").checked)url.searchParams.set("shootings","off");
    if(cumulativeShootings)url.searchParams.set("cumulative","1");
  }else if(map.layer==="wards")url.searchParams.set("layer","wards");
  if(url.href!==location.href)history[replace?"replaceState":"pushState"]({}, "",url);
}
function hover(hit,point,symbol){
  const tip=$("hover");if((!hit&&!symbol)||!point){tip.hidden=true;return;}
  const main=document.createElement("strong"),sub=document.createElement("small");
  if(symbol){
    const first=symbol.incidents[0];
    main.textContent=symbol.count===1?"RD "+first.caseNumber+" · "+first.year:incidentCount(symbol.count);
    sub.textContent=symbol.count===1?first.fatal+" fatal · "+first.nonfatal+" nonfatal":symbol.labels.join(" / ");
  }else if(hit.row){
    main.textContent=address(hit.row);
    sub.textContent=states[hit.row[3]]||"Residential plot";
  }else{
    main.textContent=hit.name;
    const count=hit[map.metric];
    sub.textContent=detail?"Open "+requestedYear+" aerial":number(count)+" "+measures[map.metric].unit(count);
  }
  tip.replaceChildren(main,sub);tip.hidden=false;
  tip.style.left=Math.max(3,Math.min(point[0]+12,map.w-tip.offsetWidth-5))+"px";
  tip.style.top=Math.max(3,Math.min(point[1]+12,map.h-tip.offsetHeight-5))+"px";
}
function address(row){return row[13]||"Parcel "+row[9];}
function pick(hit,symbol){
  if(symbol){
    const plotAction=hit?.row?{label:"Inspect plot at "+address(hit.row),open:()=>{$("dialog").close();inspect(hit);}}:undefined;
    showCases(symbol.incidents,plotAction);
    return;
  }
  if(hit.row){inspect(hit);return;}
  showArea(map.layer,hit,detail?requestedYear:2025);
}
function regionFor(layer,area){
  if(layer==="groups" && area.id===pilotId)return woodlawn;
  if(layer==="wards" && area.id==="27")return ward27;
  return {
    layer, id:area.id, key:layer==="wards"?"ward":"group", title:area.name,
    subtitle:layer==="wards"?"Current ward boundary · effective May 2023":"2020 census block group "+area.id
  };
}
function showArea(key,area,year=2025){return openRegion(null,year,true,regionFor(key,area));}
function setAreas(){
  const all=layers.get(map.layer)||[];
  map.areas=map.layer==="groups"&&$("treatedOnly").checked&&!detail?all.filter(a=>a.first>=2012):all;
  map.drawSoon();
}
async function overview(key="groups",save=true){
  const ticket=++generation;closeInspector();hover(null);searchClose();
  try{await getLayer(key);if(ticket!==generation)return;
    clearZoomDetail();$("search").value="";originalRows.clear();map.plotOverlay=null;detail=false;plotList=[];locationArea=null;map.layer=key;map.group=null;map.scope=null;map.photo=false;map.aerial=null;map.plots=[];map.activePlot=null;
    map.boundaries=null;
    $("geography").value=key;setAreas();map.fit(undefined,true);alertMap();panel();if(save)updateRoute();
    map.loadCityBasemap();
  }catch{if(ticket===generation)fail("The overview could not be loaded.",()=>overview(key,save));}
}
function fail(msg,retry){
  alertMap(msg+" ");const b=document.createElement("button");b.textContent="Retry";b.className="text-link";b.onclick=retry;$("mapMessage").append(b);
}
let displayedYear=2025,requestedYear=2025,previewTimer;
let originalRows=new Map(),annualImagery,plotsReady=false,regionKinds=new Set();
let zoomTimer, zoomKey="", aerialDetailUnavailable=false;
function clearZoomDetail(){
  clearTimeout(zoomTimer);
  zoomKey="";
  map.detailTiles=[];
  aerialDetailUnavailable=false;
}
function aerialViewport(){
  const [x,y]=map.world(0,0), [right,bottom]=map.world(map.w,map.h);
  const [ox,oy]=xy(0,0);
  const box=frame(annualImagery.bounds);
  return [Math.max(x,box.x)-ox,oy-Math.min(bottom,box.y+box.h),
          Math.min(right,box.x+box.w)-ox,oy-Math.max(y,box.y)];
}
function updateAerialTiles(){
  if(!detail || !map.aerial)return;
  const bounds=aerialViewport();
  const year=displayedYear, key=[pilot.key,pilot.id,year,...bounds,map.view.k].join(",");
  if(key===zoomKey)return;
  clearTimeout(zoomTimer);
  zoomKey=key;
  if(bounds[0]>=bounds[2] || bounds[1]>=bounds[3]){
    map.detailTiles=[];aerialDetailUnavailable=false;legend();loadAerialSurroundings();return;
  }
  const metresPerPixel=1/(map.view.k*map.dpr);
  zoomTimer=setTimeout(async()=>{
    try{
      const {cityAerialTiles}=await import("./city-aerial.js");
      if(key!==zoomKey)return;
      const tiles=await cityAerialTiles(year,bounds,metresPerPixel,(_tile,paintOrder)=>{
        if(key!==zoomKey)return;
        map.detailTiles=paintOrder;map.drawSoon();
      },()=>key===zoomKey,Math.max(map.aerial.rect.w/map.aerial.image.width,map.aerial.rect.h/map.aerial.image.height));
      if(key===zoomKey){
        map.detailTiles=tiles;
        aerialDetailUnavailable=!tiles.length;
        legend();map.drawSoon();loadAerialSurroundings();
      }
    }catch{
      if(key===zoomKey){aerialDetailUnavailable=true;legend();}
    }
  },16);
}
function loadAerialSurroundings(){
  const entry=annualImagery;
  if(!entry||!map.aerial?.local||map.backdropRequest===entry)return;
  map.backdropRequest=entry;
  map.image(entry.preview,"low").then(image=>{
    if(detail&&annualImagery===entry){
      map.aerialBackdrop={image,rect:frame(entry.bounds),year:entry.year};
      map.drawSoon();
    }
  }).catch(()=>{if(map.backdropRequest===entry)map.backdropRequest=null;});
}
function setYearControl(year,loading=false){
  requestedYear=year;
  $("aerialYear").value=String(year);$("yearValue").textContent=String(loading?displayedYear:year);
  $("previousAerial").disabled=year===2010;$("nextAerial").disabled=year===2025;
  $("yearLoad").textContent=loading?"Loading "+year+"…":"";
  $("yearLoad").hidden=!loading;
}
async function previewForYear(region,year){
  const {regionPreview}=await import("./city-aerial.js");
  return regionPreview(region,year,(url,priority)=>map.image(url,priority));
}
function queueYear(year,fromInspector=false){
  if(!detail||!Number.isInteger(year)||year<2010||year>2025)return;
  clearTimeout(previewTimer);
  const ticket=++generation;
  setYearControl(year,year!==displayedYear);hover(null);
  previewTimer=setTimeout(()=>{
    if(ticket===generation&&detail)loadRegionYear(pilot,year,ticket,{save:true,replace:true,fromInspector});
  },45);
}
async function openRegion(target=null,year=2025,save=true,region=woodlawn){
  clearTimeout(previewTimer);
  if(!Number.isInteger(year)||year<2010||year>2025)year=2025;
  const ticket=++generation;
  if(detail&&region!==pilot&&inspectorOpen)closeInspector();
  searchClose();hover(null);setYearControl(year,true);
  if(!detail||region!==pilot)alertMap("Opening the "+region.title+" aerial…");
  await loadRegionYear(region,year,ticket,{target,save});
}
function enterAerial(region,summary){
  pilot=region;meta=summary;detail=true;locationArea=null;map.scope=null;map.layer=region.layer;
  map.group=prepareArea(summary);map.areas=[map.group];map.photo=true;map.activePlot=null;
  if(map.boundaries?.layer!==region.layer)map.boundaries=null;
  plotList=[];map.plots=[];shootingData=null;plotsReady=false;
  map.fit(summary.bounds);
  loadNeighborOutlines();
}
async function loadNeighborOutlines(){
  const group=map.group;
  $("retryNeighbors").hidden=true;
  try{
    const index=await loadAerialBoundaries(map.layer);
    if(map.group===group){map.boundaries=index;map.drawSoon();}
  }catch{
    if(map.group===group){
      map.cancelPendingNeighbor();
      $("retryNeighbors").hidden=false;
    }
  }
}
async function loadRegionYear(region,year,ticket,{target=null,save=false,replace=false,fromInspector=false}){
  const opening=!detail || region!==pilot;
  const accumulated=[], originals=new Map(), kinds=new Set();
  let showing=false, targetOpened=false;
  function appendPlots(plots,rows){
    if(ticket!==generation)return;
    for(const row of rows)originals.set(row[0],row);
    const before=kinds.size;
    for(const plot of plots)for(const kind of plot.kinds)kinds.add(kind);
    accumulated.push(...plots);
    if(!showing)return;
    map.plots=plotList=accumulated;
    if(kinds.size!==before)updatePlotControls();
    map.drawSoon();
    if(target && !targetOpened){
      const match=plots.find(p=>p.row[0]===target);
      if(match){targetOpened=true;inspect(match,year,save);}
    }
  }
  try{
    const photo=previewForYear(region,year);
    if(!opening&&map.w){
      const viewport=aerialViewport(),step=1/(map.view.k*map.dpr);
      const warm=()=>import("./city-aerial.js").then(({warmAerialCenter})=>
        warmAerialCenter(year,viewport,step,()=>ticket===generation));
      // A historical block-group sheet already resolves buildings and covers five years.
      // Give that smaller request priority before the full-resolution center tile.
      (region.layer==="groups" ? photo.then(warm) : warm()).catch(()=>{});
    }
    const photoAndArea=Promise.all([loadRegionOverview(region.layer,region.id),photo])
      .then(([summary,photo])=>{
        if(ticket!==generation)return;
        if(opening){
          enterAerial(region,summary);
          $("search").value="";
          if(matchMedia("(max-width:760px)").matches)$("map").scrollIntoView({block:"start"});
        }
        if(displayedYear!==year || opening)clearZoomDetail();
        showing=true;
        annualImagery=photo.asset;displayedYear=year;
        map.aerial={image:photo.image,rect:frame(photo.bounds||summary.bounds),local:!photo.bounds};map.hover=null;
        if(map.aerialBackdrop?.year!==year){map.aerialBackdrop=null;map.backdropRequest=null;}
        originalRows=originals;regionKinds=kinds;map.plots=plotList=accumulated;plotsReady=false;
        setYearControl(year);panel();map.drawSoon();alertMap("Loading plot outlines…");
        if(save)updateRoute(target || map.activePlot,year,replace);
        const match=target && accumulated.find(p=>p.row[0]===target);
        if(match){targetOpened=true;inspect(match,year,save);}
      });
    const [,plots]=await Promise.all([photoAndArea,loadRegionPlots(region.layer,region.id,year,appendPlots,()=>ticket===generation)]);
    if(ticket!==generation)return;
    plotsReady=true;map.plots=plotList=plots;originalRows=originals;
    buildPlotList();$("plotSelect").value=map.activePlot||"";
    panel();map.drawSoon();
    alertMap(plots.length?"":"No plots in this area qualify for the CMAP residential inventory.");
    if($("search").value)search();
    if(targetOpened)return;
    if(target){
      const p=plots.find(p=>p.row[0]===target);
      if(p){inspect(p,year,save);return;}
      alertMap("This plot is outside the mapped residential inventory or belongs to a different area.");
    }else if(inspectorOpen&&!fromInspector){
      const p=plots.find(p=>p.row[0]===map.activePlot);
      if(p)inspect(p,year,false);
    }
    if(save)updateRoute(map.activePlot,year,replace);
  }catch{
    if(ticket!==generation)return;
    setYearControl(displayedYear);
    if(fromInspector&&inspectorOpen){
      const p=plotList.find(p=>p.row[0]===map.activePlot);
      if(p)inspect(p,displayedYear,false);
    }
    const missing=showing?"plot outlines":"aerial";
    fail("The "+year+" "+region.title+" "+missing+" could not be loaded.",()=>openRegion(target,year,save,region));
  }
}
let inspectorModule, inspectorStyles, inspectorRequest=0, getEvidence;
function loadInspectorStyles(){
  if(!inspectorStyles)inspectorStyles=new Promise((resolve,reject)=>{
    const link=document.createElement("link");link.rel="stylesheet";link.href="inspector.css";
    link.onload=resolve;
    link.onerror=()=>{link.remove();inspectorStyles=null;reject(Error("Inspector styles unavailable."));};
    document.head.append(link);
  });
  return inspectorStyles;
}
function closeInspector(){
  inspectorRequest++;closingForNavigation=true;
  try{inspectorModule?.closeInspector();}
  finally{closingForNavigation=false;inspectorOpen=false;}
}
async function cityEvidence(id){
  if(!getEvidence){
    const {createCityEvidenceProvider}=await import("./city-evidence.js");
    getEvidence=createCityEvidenceProvider({assetBase:".",imageBase:""});
  }
  return getEvidence(id);
}
async function inspect(p,year=displayedYear,save=true){
  const original=originalRows.get(p.row[0]) || p.row;
  map.activePlot=p.row[0];map.drawSoon();$("plotSelect").value=p.row[0];inspectorOpen=true;
  if(save)updateRoute(p.row[0],year);
  const request=++inspectorRequest;
  let evidence=cityEvidence(p.row[0]);
  // The dialog owns evidence errors and exposes its existing Retry control.
  evidence.catch(()=>{});
  try{
    [inspectorModule]=await Promise.all([import("./inspector.js"),loadInspectorStyles()]);
  }catch{
    if(request===inspectorRequest)fail("The parcel inspector could not be opened.",()=>inspect(p,year,save));
    return;
  }
  if(request!==inspectorRequest||!inspectorOpen||map.activePlot!==p.row[0])return;
  inspectorModule.openInspector(p.row[0],{pin:p.row[9],conversionYear:original[6],firstGroupYear:original[18]??meta.first,initialYear:year,
    evidenceProvider:id=>{const result=evidence??cityEvidence(id);evidence=null;return result;},
    onYear:y=>{if(inspectorOpen&&y!==requestedYear)queueYear(y,true);},
    onClose:()=>{inspectorOpen=false;map.activePlot=null;map.drawSoon();$("plotSelect").value="";
      if(!closingForNavigation)updateRoute(null,displayedYear,true);}
  });
  searchClose();
}
const addressOrder=new Intl.Collator("en",{numeric:true});
function buildPlotList(){
  $("plotSelect").hidden=$("plotSelectLabel").hidden=pilot.layer==="wards";
  $("findWardPlot").hidden=pilot.layer!=="wards";
  if(pilot.layer!=="wards"){
    const options=document.createDocumentFragment();options.append(new Option("Choose an address or parcel",""));
    for(const p of [...plotList].sort((a,b)=>addressOrder.compare(address(a.row),address(b.row)))){
      options.append(new Option(address(p.row)+" · "+(states[p.row[3]]||p.row[3]),p.row[0]));
    }
    $("plotSelect").replaceChildren(options);
  }
  const examples=$("examples");examples.replaceChildren();
  const kinds=[["conversion","New housing"],["demolition","Demolition"]];
  if(pilot.layer==="wards")kinds.push(["vacant","Vacant land"],["housing","Existing housing"]);
  for(const [kind,label] of kinds){
    const p=plotList.find(p=>p.row[0]===meta.examples?.[kind]);if(!p)continue;
    const btn=document.createElement("button");btn.className="example-link";
    const title=document.createElement("strong"),place=document.createElement("span");
    title.textContent=label;place.textContent=address(p.row);btn.append(title,place);btn.onclick=()=>inspect(p);examples.append(btn);
  }
}
function panel(){
  const a=detail?meta:locationArea||city;if(!a)return;
  const wardLayer=map.layer==="wards";
  $("areaTitle").textContent=detail?pilot.title:locationArea?locationArea.name:"Explore Chicago";
  $("areaIntro").textContent=detail?"Select a plot for its history, or a neighboring "+layerNames[map.layer]+" for its aerial.":locationArea?"Explore this area’s 2025 counts.":wardLayer?"Compare Chicago’s current wards. Select a ward for its aerial, plot histories, and shooting incidents.":"Select a block group to see its aerial and explore how individual plots changed.";
  if(!detail)$("retryNeighbors").hidden=true;
  $("back").hidden=!(detail||locationArea);
  $("geographyControl").hidden=detail;$("metrics").hidden=detail;$("studyFilter").hidden=detail||map.layer!=="groups";
  updatePlotControls();$("shootingLayer").hidden=!detail;$("plotListSection").hidden=!detail||!plotsReady;$("rank").hidden=detail;
  $("layersTitle").lastChild.textContent=detail?"Aerial overlays":"Map layers";
  $("snapshotTitle").textContent=detail?"Residential plots":locationArea?"Area snapshot":"Citywide snapshot";
  const annual=detail?meta.years.find(row=>row.year===displayedYear):null;
  $("aerialTimeline").hidden=!detail;
  $("snapshotYear").textContent=detail?displayedYear:2025;
  $("statVacant").textContent=number(detail?annual.vacant:a.vacant);
  $("statHousing").textContent=number(detail?annual.converted:a.converted);
  $("ownerNote").hidden=!detail||displayedYear===2025;
  $("attribution").textContent=detail?displayedYear+" · "+(annualImagery?.credit||annualImagery?.source||"Cook County GIS"):"U.S. Census Bureau · City of Chicago";
  $("street").setAttribute("aria-pressed",String(!detail));$("aerial").setAttribute("aria-pressed",String(detail));
  $("map").classList.toggle("aerial-view",detail);
  $("map").classList.toggle("ward-view",detail&&pilot.layer==="wards");
  $("search").placeholder=detail?"Search address or parcel number":"Search Chicago areas";
  $("search").setAttribute("aria-label",$("search").placeholder);
  syncShootings();
}
function legend(){
  const box=$("legend");box.replaceChildren();
  const title=document.createElement("div"),sub=document.createElement("div");title.className="legend-title";sub.className="legend-sub";
  box.append(title,sub);
  if(detail){
    title.textContent=pilot.title+" · "+displayedYear+" aerial";sub.textContent=pilot.subtitle;
    if(aerialDetailUnavailable){
      const retry=document.createElement("button");retry.className="legend-inspect";
      retry.textContent="Reload aerial detail";retry.onclick=()=>{clearZoomDetail();updateAerialTiles();};
      box.append(retry);
    }
    if($("showShootings").checked&&shootingData){
      const line=document.createElement("div"),swatch=document.createElement("span");
      line.className="shooting-legend";swatch.className="incident-swatch";swatch.setAttribute("aria-hidden","true");
      line.append(swatch,document.createTextNode(incidentCount(filteredIncidents().length)+" · "+shootingPeriodLabel()));box.append(line);
    }
    if(annualImagery?.coverageNote){
      const source=document.createElement("small");source.className="coverage-note";source.textContent=annualImagery.coverageNote;box.append(source);
    }
    const summary=document.createElement("button");summary.className="legend-inspect";summary.textContent=(pilot.layer==="wards"?"Ward":"Group")+" history and shooting counts";summary.onclick=groupHistory;box.append(summary);return;
  }
  const m=measures[map.metric],breaks=m.limits[map.layer];title.textContent=m.label;
  sub.textContent="Per "+layerNames[map.layer]+" · 2025";const bins=document.createElement("div");bins.className="bins";
  breaks.forEach((v,i)=>{const cell=document.createElement("div"),b=document.createElement("b"),s=document.createElement("small");b.style.background=m.palette[i];const next=breaks[i+1];
    s.textContent=next===undefined?v+"+":next===v+1?String(v):v+"–"+(next-1);
    cell.append(b,s);bins.append(cell);});box.append(bins);
}
function incidentCount(n){return number(n)+(n===1?" shooting incident":" shooting incidents");}
function shootingPeriodLabel(){return cumulativeShootings&&displayedYear>2010?"2010–"+displayedYear:String(displayedYear);}
function filteredIncidents(){
  return shootingData.incidents.filter(r=>cumulativeShootings?r.year>=2010&&r.year<=displayedYear:r.year===displayedYear);
}
async function syncShootings(){
  const region=pilot,enabled=()=>detail&&pilot===region&&$("showShootings").checked;
  $("shootingOptions").hidden=!enabled();$("shootingRetry").hidden=true;$("shootingBreakdown").hidden=true;
  $("cumulativeShootings").setAttribute("aria-pressed",String(cumulativeShootings));
  map.shootingLocations=[];map.shootingSymbols=[];map.drawSoon();legend();
  if(!enabled())return;
  if(!shootingData){
    $("shootingStatus").textContent="Loading historical shootings…";
    try{
      const cases=await loadRegionShootings(region.layer,region.id);if(!enabled())return;shootingData=cases;
    }
    catch{if(enabled()){$("shootingStatus").textContent="Shooting records could not be loaded.";$("shootingRetry").hidden=false;}return;}
  }
  if(!enabled())return;
  const records=filteredIncidents();
  map.shootingLocations=records.map(incident=>{
    const [x,y]=xy(incident.lon,incident.lat);
    return {x,y,incident};
  });
  const count=records.length;
  $("shootingStatus").textContent=incidentCount(count)+" · "+shootingPeriodLabel()+".";
  $("shootingBreakdown").hidden=!count;map.drawSoon();legend();
}
function showCases(records,plotAction){
  const body=dialog(records.length===1?"Shooting incident":"Shooting incidents");
  const sorted=[...records].sort((a,b)=>b.year-a.year||a.caseNumber.localeCompare(b.caseNumber));
  const year=sorted.length&&sorted.every(r=>r.year===sorted[0].year)?sorted[0].year:shootingPeriodLabel();
  renderShootingDetails(body,sorted,{year,source:shootingData.source,plotAction});
}
function shootingBreakdown(){showCases(filteredIncidents());}
function visibleOverlayInputs(){return Array.from($("plotFilters").querySelectorAll("label:not([hidden]) input"));}
function updatePlotControls(){
  $("plotLayers").hidden=!detail||!regionKinds.size;
  if(!detail)return;
  for(const input of $("plotFilters").querySelectorAll("input"))input.parentElement.hidden=!regionKinds.has(input.value);
  overlayButtonLabel();
}
function overlayButtonLabel(){$("togglePlots").textContent=visibleOverlayInputs().some(input=>input.checked)?"Hide all":"Show all";}
function overlayControls(){
  const wrap=$("plotFilters");
  for(const [key,[label,color]] of Object.entries(overlays)){
    const line=document.createElement("label");line.className="plot-check";
    const input=document.createElement("input");input.type="checkbox";input.checked=true;input.value=key;
    const swatch=document.createElement("span");swatch.className="swatch";swatch.style.background=color;
    input.onchange=()=>{if(input.checked)map.enabled.add(key);else map.enabled.delete(key);map.drawSoon();overlayButtonLabel();};
    line.append(input,swatch,document.createTextNode(label));wrap.append(line);
  }
  $("togglePlots").onclick=()=>{
    const visible=visibleOverlayInputs(),show=!visible.some(input=>input.checked);
    // Batches still in transit must inherit a bulk choice made on the first batch.
    const inputs=plotsReady?visible:wrap.querySelectorAll("input");
    for(const input of inputs){
      input.checked=show;
      if(show)map.enabled.add(input.value);else map.enabled.delete(input.value);
    }
    overlayButtonLabel();map.drawSoon();
  };
}
function dialog(title){
  $("dialogTitle").textContent=title;const body=$("dialogBody");body.replaceChildren();if(!$("dialog").open)$("dialog").showModal();return body;
}
function para(parent,text){const p=document.createElement("p");p.textContent=text;parent.append(p);}
function table(parent,head,rows){
  const t=document.createElement("table");t.className="ranking";const tr=t.createTHead().insertRow();
  for(const name of head){const th=document.createElement("th");th.textContent=name;tr.append(th);}
  const body=t.createTBody();for(const row of rows){const line=body.insertRow();for(const val of row){const cell=line.insertCell();if(val instanceof Node)cell.append(val);else cell.textContent=val;}}
  parent.append(t);
}
async function ranking(){
  const body=dialog("Compare wards");
  para(body,"Of the mapped residential plots vacant in 2010, how many converted to housing by 2025? The table uses today’s ward boundaries throughout. A small starting count can produce a large percentage.");
  try{const data=await getLayer("wards");const sorted=[...data].sort((a,b)=>(b.developed/(b.baseline||Infinity))-(a.developed/(a.baseline||Infinity))||Number(a.id)-Number(b.id));
    table(body,["Ward","Vacant in 2010","Developed","Share"],sorted.map(a=>{const btn=document.createElement("button");btn.textContent=a.name;btn.onclick=()=>{$("dialog").close();showArea("wards",a);};return [btn,number(a.baseline),number(a.developed),a.baseline?(100*a.developed/a.baseline).toFixed(1)+"%":"—"]; }));
  }catch{para(body,"Ward data could not be loaded.");}
}
function groupHistory(){
  const body=dialog(pilot.title+" history");
  para(body,"The map follows "+number(meta.inventory)+" qualifying residential plots in this area. Each plot counts once, in the year its first confirmed conversion began. Shooting counts use the published block-level locations.");
  if(pilot.layer==="wards")para(body,"This table uses the ward boundary in effect since May 2023 for all sixteen years.");
  table(body,["Year","Vacant plots","First conversions","Shootings","Wrecking permits"],meta.years.map(y=>[y.year,y.vacant,y.firstConversions,y.shootings,y.demolitionPermits]));
}
function explainCounts(){
  const body=dialog("Which plots are counted?");
  para(body,"The paper follows plots that qualified in 2010. The map also includes 10,314 plots that qualified in 2013, 2015, 2020, or 2023. In each inventory, the Chicago Metropolitan Agency for Planning (CMAP) had to classify at least half the plot as residential or vacant residential. The map’s railroad exclusion removes 627 plots from the paper’s sample.");
  table(body,["Citywide","Map","Paper"],[
    ["Residential plots","498,193","488,506"],["Vacant in 2025","30,499","30,058"],
    ["Converted to housing, 2010–2025","4,876","2,729"]]);
  para(body,"Vacancy is measured in the selected year. Conversions count distinct plots through that year. A conversion starts when housing first appears on unused vacant land, or when construction begins if a later image confirms housing. Of the 4,876 converted plots, 4,836 were still housing in 2025.");
  const link=document.createElement("a");link.href="paper/#ownership-methods";link.textContent="Read the paper’s inventory definition";body.append(link);
}
function dataNotes(){
  const body=dialog("About the data");
  para(body,"This atlas accompanies Jacob Miller’s study of residential construction on vacant land and shooting incidents in Chicago. The paper follows a fixed cohort of 488,506 plots from 2010 through 2025.");
  para(body,"The atlas draws its annual land-use histories from the paper’s V12 model scores and a supplemental scoring run for plots that first qualified in a later CMAP inventory. Both runs classify annual aerial images from 2010 through 2025. The map shows the 498,193 plots in the five-inventory residential roster after the railroad exclusion.");
  para(body,"Shootings are geocoded incidents recorded by the Chicago Police Department. The treated-groups filter shows the paper’s 621 block groups with a first qualifying conversion from 2012 through 2025.");
  para(body,"Ward counts include plots and shooting cases inside the ward boundaries effective May 2023. The atlas applies that boundary to all sixteen years.");
  para(body,"Ownership and forfeited tax certificates describe the 2025 records for vacant land. A certificate can overlap with an ownership category. The county layer includes Cook County and the Cook County Land Bank Authority.");
  const a=document.createElement("a");a.href="paper/index.html#source-sample";a.textContent="Read the paper’s data and methods";body.append(a);
}
function searchClose(){matches=[];searchIndex=-1;$("results").replaceChildren();$("results").hidden=true;$("search").setAttribute("aria-expanded","false");$("search").removeAttribute("aria-activedescendant");}
async function search(){
  const term=$("search").value.trim().toLowerCase();if(!term){searchClose();return;}
  let opts=[];
  if(detail){opts=plotList.filter(p=>[p.row[13],p.row[9],...(p.row[15]||[]),p.row[0]].join(" ").toLowerCase().includes(term)).slice(0,18).map(p=>({name:address(p.row),sub:(states[p.row[3]]||"Plot")+" · "+p.row[9],act:()=>inspect(p)}));}
  else{
    try{await Promise.all(["groups","wards"].map(getLayer));}catch{fail("Area search could not be loaded.",search);return;}
    if(term!==$("search").value.trim().toLowerCase()||detail)return;
    if(("woodlawn block group "+pilotId).includes(term))opts.push({name:"Woodlawn",sub:"Open the whole block group aerial",act:()=>openRegion()});
    for(const key of ["wards","groups"]){for(const a of layers.get(key)){
      const pilotWard=key==="wards"&&a.id==="27";
      const namedWard=pilotWard&&term.split(/\s+/).every(word=>"ward 27th walter red burnett".includes(word));
      if(namedWard||(a.name+" "+a.id).toLowerCase().includes(term))opts.push({name:a.name,sub:pilotWard?"Open the ward aerial":key==="groups"?a.id:layerNames[key],act:()=>key==="groups"&&a.id===pilotId?openRegion():showArea(key,a)});
      if(opts.length>=18)break;
    }if(opts.length>=18)break;}
  }
  searchClose();matches=opts;const box=$("results");box.hidden=false;$("search").setAttribute("aria-expanded","true");
  opts.forEach((o,i)=>{const btn=document.createElement("button"),s=document.createElement("small");btn.setAttribute("role","option");btn.id="result-"+i;btn.type="button";btn.textContent=o.name;s.textContent=o.sub;btn.append(s);btn.onclick=o.act;box.append(btn);});
  if(!opts.length)para(box,detail&&!plotsReady?"Searching the remaining plots…":"No matching "+(detail?"plot":"area")+".");
}
$("search").oninput=search;
$("search").onkeydown=e=>{if(e.key==="Escape"){searchClose();return;}if(!matches.length)return;
  if(e.key==="Enter"){e.preventDefault();matches[Math.max(0,searchIndex)].act();return;}
  if(["ArrowUp","ArrowDown"].includes(e.key)){e.preventDefault();searchIndex=(searchIndex+(e.key==="ArrowDown"?1:-1)+matches.length)%matches.length;
    [...$("results").children].forEach((b,i)=>b.setAttribute("aria-selected",String(i===searchIndex)));$("search").setAttribute("aria-activedescendant","result-"+searchIndex);$("result-"+searchIndex).scrollIntoView({block:"nearest"});}
};
document.addEventListener("pointerdown",e=>{if(!e.target.closest(".search"))searchClose();});
document.addEventListener("keydown",e=>{if(e.key==="/"&&!document.querySelector("dialog[open]")&&!["INPUT","SELECT","TEXTAREA"].includes(e.target.tagName)){e.preventDefault();$("search").focus();}});
$("plotSelect").onchange=()=>{const p=plotList.find(p=>p.row[0]===$("plotSelect").value);if(p)inspect(p);};
$("findWardPlot").onclick=()=>{$("map").scrollIntoView({block:"nearest"});$("search").focus();};
$("aerial").onclick=()=>{
  if(!detail)alertMap("Select a "+layerNames[map.layer]+" on the map or use the search box to open its aerial.");
};
for(const id of ["street","back"]){$(id).onclick=()=>overview(map.layer);}
$("geography").onchange=e=>overview(e.target.value);
$("metrics").onchange=e=>{map.metric=e.target.value;map.drawSoon();legend();};
$("treatedOnly").onchange=()=>{setAreas();alertMap($("treatedOnly").checked?"Showing the 621 treated block groups.":"");};
$("plus").onclick=()=>map.zoom(1.5);$("minus").onclick=()=>map.zoom(1/1.5);
$("retryNeighbors").onclick=()=>{
  if(!map.boundaries){loadNeighborOutlines();return;}
  $("retryNeighbors").hidden=true;
  map.boundaries.retry();map.drawSoon();
};
$("reset").onclick=()=>detail?map.fit(meta.bounds):overview(map.layer);
$("sources").onclick=dataNotes;$("countInfo").onclick=explainCounts;$("rank").onclick=ranking;$("closeDialog").onclick=()=>$("dialog").close();
function shootingControlsChanged(){hover(null);syncShootings();updateRoute(map.activePlot,displayedYear,true);}
$("showShootings").onchange=shootingControlsChanged;
$("cumulativeShootings").onclick=()=>{cumulativeShootings=!cumulativeShootings;shootingControlsChanged();};
$("aerialYear").oninput=e=>queueYear(Number(e.target.value));
$("previousAerial").onclick=()=>queueYear(Math.max(2010,Number($("aerialYear").value)-1));
$("nextAerial").onclick=()=>queueYear(Math.min(2025,Number($("aerialYear").value)+1));
$("shootingRetry").onclick=syncShootings;$("shootingBreakdown").onclick=shootingBreakdown;
overlayControls();
async function reviewRoute(params,ticket){
  alertMap("Loading switcher parcels…");
  const [review,inspector]=await Promise.all([
    import("./switcher-review.js"),import("./inspector.js"),loadInspectorStyles()
  ]);
  if(ticket!==generation)return true;
  inspectorModule=inspector;
  return review.openSwitcherReview(params,{
    current:()=>ticket===generation,
    evidence:cityEvidence,
    present:(id,options)=>{
      inspectorOpen=true;
      alertMap();
      inspector.openInspector(id,options);
    },
    leave:(group,year)=>{
      inspectorOpen=false;
      const url=new URL(location.href);
      for(const key of ["review","plot","scope","cohort"])url.searchParams.delete(key);
      url.searchParams.set("group",group);
      url.searchParams.set("year",year);
      history.replaceState({},"",url);
      route();
    }
  });
}
async function route(){
  const ticket=++generation;
  const params=new URLSearchParams(location.search);closeInspector();
  const period=params.get("shootings");
  $("showShootings").checked=period!=="off";
  cumulativeShootings=params.get("cumulative")==="1";
  const rawYear=Number(params.get("year")||period),year=Number.isInteger(rawYear)&&rawYear>=2010&&rawYear<=2025?rawYear:2025;
  try{
    if(params.get("review")==="switchers"){
      if(await reviewRoute(params,ticket)||ticket!==generation)return;
      // A normal parcel link may have inherited the review query string.
      const url=new URL(location.href);
      for(const key of ["review","scope","cohort"])url.searchParams.delete(key);
      history.replaceState({},"",url);
    }
    const key=params.has("ward")?"wards":params.has("group")?"groups":null;
    if(key){
      const id=params.get(key==="wards"?"ward":"group");
      let area;
      try{area=await loadRegionOverview(key,id);}catch(error){
        if(!/^(?:[1-9]|[1-4]\d|50)$/.test(id) && !/^17\d{10}$/.test(id))area=null;
        else throw error;
      }
      if(ticket!==generation)return;
      if(area){await openRegion(params.get("plot"),year,false,regionFor(key,area));return;}
      const overviewTicket=generation+1;
      await overview(key,false);
      if(overviewTicket===generation)alertMap("That area could not be found. Select a ward or block group on the map.");
    }else await overview(params.get("layer")==="wards"?"wards":"groups",false);
  }catch{if(ticket===generation)fail("The map could not be loaded.",route);}
}
addEventListener("popstate",route);route();
