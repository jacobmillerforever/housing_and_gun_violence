'use strict';
const $=id=>document.getElementById(id);
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const num=v=>v==null||v===''?'—':Number.isFinite(Number(v))?Number(v).toLocaleString('en-US',{maximumFractionDigits:1}):esc(v);
const unique=xs=>[...new Set(xs.filter(v=>v!==null&&v!==undefined&&v!==''))];
const values=(rows,key,numeric=false)=>unique(rows.map(r=>r[key])).map(v=>numeric?num(v):esc(v)).join(' · ')||'—';
const shortcutKeys=['1','2','3','4','5','6','7','8','9','0'];
const shortcutFor=code=>shortcutKeys[state.labels.findIndex(label=>label.code===code)]||'';
const state={plot:null,decisions:new Map(),queue:[],year:null,loaded:new Set(),busy:false,token:null,labels:[],page:0,loadId:0,session:crypto.randomUUID(),contexts:new Map(),view:'timeline',observer:null};
const remember=(key,value)=>{try{localStorage.setItem('site-state-v1-'+key,value);}catch{}};
const recall=key=>{try{return localStorage.getItem('site-state-v1-'+key);}catch{return null;}};
function notice(message,error=false){$('notice').textContent=message;$('notice').classList.toggle('error',error);}
async function api(path,body){const response=await fetch('/api/site-state/'+path,body?{method:'POST',headers:{'Content-Type':'application/json','X-Review-Token':state.token},body:JSON.stringify(body)}:{});const data=await response.json();if(!response.ok)throw Error(data.error||'Request failed');return data;}
function current(){return state.plot?.years.find(r=>r.year===state.year);}
function dirty(){return !!state.plot&&state.plot.years.some(r=>$('note-'+r.year)?.value!==(state.decisions.get(r.year)?.notes||''));}
function mayLeave(){return !state.busy&&(!dirty()||confirm('A note has not been saved. Leave this plot without saving the note?'));}
async function refreshQueue(){
  const query=new URLSearchParams({q:$('search').value,remaining:$('remaining').checked?'1':'0'});
  const result=await api('queue?'+query);state.queue=result.items;state.page=Math.min(state.page,Math.max(0,Math.ceil(state.queue.length/25)-1));
  $('total-progress').textContent=`${result.progress.reviewed_images.toLocaleString()} / ${result.total_available_images.toLocaleString()} images · ${result.completed_plots} / ${result.total_plots} plots complete${result.progress.converted_images?` · ${result.progress.converted_images.toLocaleString()} converted`:''}`;renderQueue();return result;
}
function renderQueue(){
  const start=state.page*25;
  $('queue').innerHTML=state.queue.slice(start,start+25).map(r=>`<button class="queue-item ${r.plot_id===state.plot?.plot.plot_id?'active':''}" data-plot="${esc(r.plot_id)}" ${state.busy?'disabled':''}>${esc(r.address||r.plot_id)}<span>${esc(r.member_pins.join(', '))}</span><span>${r.reviewed_images} / ${r.available_years.length} images${r.population_excluded?' · scope exclusion':''}</span></button>`).join('')||'<p>No matching plots.</p>';
  $('page-count').textContent=`${state.queue.length?state.page+1:0} / ${Math.ceil(state.queue.length/25)}`;$('prev-page').disabled=state.page===0;$('next-page').disabled=start+25>=state.queue.length;
  const index=state.queue.findIndex(r=>r.plot_id===state.plot?.plot.plot_id);$('plot-position').textContent=index>=0?`Plot ${index+1} of ${state.queue.length}`:'Outside current filter';$('prev-plot').disabled=index<=0||state.busy;$('next-plot').disabled=index<0||index>=state.queue.length-1||state.busy;
}
const enlargedImage = $('enlarged-image');
const enlargedFrame = document.createElement('div');
enlargedFrame.className = 'parcel-aerial enlarged-aerial';
const enlargedOutline = document.createElement('img');
enlargedOutline.className = 'parcel-outline';
enlargedOutline.id = 'enlarged-outline';
enlargedOutline.alt = '';
enlargedImage.replaceWith(enlargedFrame);
enlargedFrame.append(enlargedImage, enlargedOutline);

function yearCard(row){
  const year=row.year,d=state.decisions.get(year),available=row.image_status==='available';
  const imageUrl=row.image_url?row.image_url+'&session='+encodeURIComponent(state.session):'';
  const predicted = row.prediction;
  return `<article class="annual-site-card" id="year-${year}" data-card-year="${year}" tabindex="-1">
    <div class="annual-card-heading">
      <button data-select-year="${year}" class="annual-year">${year}</button>
      <strong class="annual-address">${esc(plotAddress(state.plot.plot))}</strong>
      <strong class="annual-prediction"><span>${esc(predicted.version)}</span> ${esc(predicted.code)} · ${esc(predicted.label)}</strong>
      <span id="status-${year}" role="status"></span><span id="origin-${year}" class="converted-badge"></span>
    </div>
    <div class="annual-card-body"><div class="annual-image">
      <button class="site-image-zoom parcel-aerial" data-zoom-year="${year}" ${available?'':'hidden'}>
        <img data-main-image="${year}" id="image-${year}" loading="lazy" src="${esc(imageUrl)}" alt="Wide aerial of ${esc(state.plot.plot.address)}, ${year}, with the parcel outlined">
        <img class="parcel-outline" id="outline-${year}" loading="lazy" src="${esc(imageUrl+'&view=outline')}" alt="">
      </button>
      ${available?'':'<div class="missing-image">Image unavailable. Leave this year unreviewed.</div>'}
      <p class="image-date">${esc(row.annual.imagery_acquisition_date||'Image year known; exact acquisition date unavailable')} · ${esc(row.annual.imagery_date_precision||'unknown precision')}</p>
    </div><div class="annual-labels"><div class="state-buttons" role="group" aria-label="Site state for ${year}">${state.labels.map(label=>`<button class="site-choice" data-state="${label.code}" data-label-year="${year}" title="${esc(label.instruction||label.label)} · press ${shortcutFor(label.code)}"><kbd>${shortcutFor(label.code)}</kbd><span>${esc(label.label)}</span></button>`).join('')}</div><details class="optional-note"><summary>Optional note${d?.notes?' · saved':''}</summary><label for="note-${year}">Note for ${year}</label><textarea id="note-${year}" maxlength="4000" rows="2">${esc(d?.notes||'')}</textarea><button data-save-note="${year}">Save note</button></details><button data-clear-year="${year}" class="clear">Clear this image’s label</button></div><div class="annual-admin" id="admin-${year}"><p>Historical records load when this year is visible.</p></div></div></article>`;
}
function nextUnfinishedPlot(afterOrder){
  const unfinished = state.queue.filter(plot => plot.remaining_images > 0);
  return unfinished.find(plot => plot.display_order > afterOrder) || unfinished[0];
}

async function openPlot(identity, {firstUnreviewed = false} = {}){
  if(!mayLeave())return;const load=++state.loadId;state.busy=true;controls();notice('Loading plot…');
  try{
    const value=await api('plot?id='+encodeURIComponent(identity));if(load!==state.loadId)return;
    state.observer?.disconnect();state.plot=value;state.decisions=new Map(value.decisions.map(d=>[d.year,d]));state.loaded.clear();state.contexts.clear();
    $('address').textContent=value.plot.address||value.plot.plot_id;$('plot-geography').innerHTML=referenceGeography(value.plot.geography);$('pins').textContent=`PINs: ${value.plot.member_pins.join(', ')} · ${value.plot.member_pins.length} parcel${value.plot.member_pins.length===1?'':'s'}`;
    const scope=value.plot.population,excluded=scope?.excluded||scope?.rr_excluded;$('scope-note').hidden=!excluded;$('scope-note').textContent=excluded?'This plot is excluded under the saved population policy. It remains in this exact roster. Use X for a confirmed exclusion.':'';
    $('workspace').hidden=false;$('timeline').innerHTML=value.years.map(yearCard).join('');
    document.querySelectorAll('[data-main-image]').forEach(image=>{
      const year = Number(image.dataset.mainImage);
      const outline = $('outline-'+year);
      const update = () => {
        if (load !== state.loadId) return;
        if (image.complete && image.naturalWidth && outline.complete && outline.naturalWidth) state.loaded.add(year);
        else state.loaded.delete(year);
        controls();
        if ([image, outline].some(layer => layer.complete && !layer.naturalWidth))
          $('status-'+year).textContent = 'Aerial or outline unavailable · reload to retry';
      };
      image.onload = image.onerror = outline.onload = outline.onerror = update;
      update();
    });
    state.observer=new IntersectionObserver(entries=>entries.forEach(entry=>{if(entry.isIntersecting)loadContext(Number(entry.target.dataset.cardYear));}),{rootMargin:'120px 0px'});
    document.querySelectorAll('[data-card-year]').forEach(card=>state.observer.observe(card));
    const last=Number(recall(identity+'-year'));const first=value.years.find(r=>r.image_status==='available'&&!state.decisions.get(r.year)?.site_state)||value.years[0];state.busy=false;
    activateYear(!firstUnreviewed && value.years.some(r=>r.year===last)?last:first.year,false);remember('last-plot',identity);
    const position=state.queue.findIndex(r=>r.plot_id===identity);if(position>=0)state.page=Math.floor(position/25);renderQueue();
    notice('Site-state labeling · press 1–9 or 0 to save the highlighted year.');
    // Resume at the saved year instead of opening above a long completed timeline.
    scrollToYear(state.year);
  }catch(error){notice(error.message,true);}finally{state.busy=false;controls();}
}
let scrollIntentUntil=0;
function scrollToYear(year){scrollIntentUntil=0;const card=$('year-'+year);const offset=document.querySelector('.timeline-toolbar').getBoundingClientRect().height+16;window.scrollTo({top:window.scrollY+card.getBoundingClientRect().top-offset,behavior:'instant'});card.focus({preventScroll:true});}
function renderYears(){if(!state.plot)return;$('year-strip').innerHTML=state.plot.years.map(r=>{const code=state.decisions.get(r.year)?.site_state;return `<button data-year="${r.year}" class="site-year ${r.year===state.year?'current':''} ${code?'reviewed':''} ${r.image_status!=='available'?'unavailable':''}" aria-current="${r.year===state.year?'true':'false'}">${r.year}${code?' · '+esc(code):r.image_status!=='available'?' —':''}</button>`;}).join('');}
function activateYear(year,scroll=true){
  if(!state.plot?.years.some(r=>r.year===year))return;
  state.year=year;remember(state.plot.plot.plot_id+'-year',year);
  document.querySelectorAll('[data-card-year]').forEach(card=>{const active=Number(card.dataset.cardYear)===year;card.classList.toggle('keyboard-active',active);card.hidden=state.view==='focus'&&!active;});
  $('active-year-label').textContent=`Keyboard labels → ${year}`;$('timeline-view').classList.toggle('active',state.view==='timeline');$('focus-view').classList.toggle('active',state.view==='focus');
  renderYears();loadContext(year);if(scroll)scrollToYear(year);controls();
}
function controls(){
  if(!state.plot)return;
  state.plot.years.forEach(row=>{
    const year=row.year,d=state.decisions.get(year),card=$('year-'+year);if(!card)return;
    const label=d?.site_state;card.classList.toggle('reviewed',!!label);
    card.querySelectorAll('[data-state]').forEach(button=>{button.disabled=state.busy||!state.loaded.has(year);button.classList.toggle('selected',label===button.dataset.state);button.setAttribute('aria-pressed',String(label===button.dataset.state));});
    $('status-'+year).textContent=label?`${label} · ${d.site_state_label}`:row.image_status!=='available'?'Image unavailable · unreviewed':state.loaded.has(year)?'Unreviewed':'Loading image…';
    const converted=d?.label_origin==='legacy_label_and_residential_card_rule';$('origin-'+year).textContent=converted?'Converted from original non-vacant label + 16 years of residential cards':'';
    card.querySelector('[data-clear-year]').disabled=state.busy||!label;card.querySelector('[data-save-note]').disabled=state.busy||!state.loaded.has(year)||!label;
  });renderQueue();
}
async function save(code,year=state.year,advance=true){
  if(state.busy||!state.plot||(!state.loaded.has(year)&&code!==null))return;
  const wasUnlabeled = !state.decisions.get(year)?.site_state;
  // The unfinished-only filter removes this plot as soon as its final save succeeds.
  const plotOrder = state.queue.find(plot => plot.plot_id === state.plot.plot.plot_id)?.display_order;
  const row=state.plot.years.find(r=>r.year===year),identity=state.plot.plot.plot_id;activateYear(year,false);state.busy=true;controls();
  try{
    const result=await api('decision',{plot_id:identity,year,site_state:code,revision:state.decisions.get(year)?.revision||0,notes:$('note-'+year).value,reviewer:'Jacob',image_id:row.annual.image_id,displayed_image_sha256:row.image_sha256,session:state.session});
    state.decisions.set(year,result.decision);notice(code?`Saved ${year}: ${result.decision.site_state_label}.`:`Cleared ${year}; edit history retained.`);renderYears();await refreshQueue();state.busy=false;controls();
    if (advance && code && $('auto-next').checked) {
      const unlabeled = state.plot.years.filter(r => r.image_status === 'available' && !state.decisions.get(r.year)?.site_state);
      const next = unlabeled.find(r => r.year > year) || unlabeled[0];
      if (next) {
        activateYear(next.year);
      } else if (wasUnlabeled) {
        const plot = nextUnfinishedPlot(plotOrder);
        if (plot) await openPlot(plot.plot_id, {firstUnreviewed: true});
        else notice($('search').value.trim() ? 'All matching plots are labeled.' : 'All plots in this queue are labeled.');
      }
    }
  }catch(error){notice(error.message,true);}finally{state.busy=false;controls();}
}
async function movePlot(delta){const index=state.queue.findIndex(r=>r.plot_id===state.plot?.plot.plot_id);if(index>=0&&state.queue[index+delta])await openPlot(state.queue[index+delta].plot_id);}
function moveYear(delta){if(!state.plot||state.busy)return;const index=state.plot.years.findIndex(r=>r.year===state.year);if(state.plot.years[index+delta])activateYear(state.plot.years[index+delta].year);}
function assessorCoverage(row, plot){
  const years = plot.assessor_record_years;
  if (!years || row.universe?.length || row.values?.length) return '';
  const pins = plot.member_pins.length === 1 ? 'this PIN' : 'these PINs';
  if (!years.length) return `<p>No assessor class or valuation records matched ${pins} in any review year.</p>`;
  const ranges = [];
  for (const year of years) {
    const last = ranges[ranges.length - 1];
    if (last && year === last.end + 1) last.end = year;
    else ranges.push({start: year, end: year});
  }
  const dates = ranges.map(({start, end}) => start === end ? start : `${start}–${end}`).join(', ');
  return `<p>Assessor class or valuation records for ${pins} are available in ${esc(dates)}.</p>`;
}
function physicalSiteSummary(site){
  const matched = site.match_status === 'matched';
  const percent = n => num(Math.min(100, n * 100)) + '%';
  const money = n => n == null ? '—' : '$' + num(n);
  const classes = p => p.classes.map(c => [c.code,c.description].filter(Boolean).map(esc).join(' · ')).join(' / ') || 'Class unavailable';
  const heading = matched ? 'Assessor records for the outlined site' : 'County parcels overlapping the outline';
  if (!site.mapped_pins) return `<section class="physical-assessor"><h3>${heading}</h3><p>No parcel on the ${site.year} map met the overlap cutoff for this footprint.</p></section>`;
  const classGroups = new Map();
  for (const p of site.parcels) {
    const key = classes(p);
    classGroups.set(key, (classGroups.get(key) || 0) + 1);
  }
  let summary;
  if (matched) {
    summary = [...classGroups].map(([label, count]) => `<li>${label} · ${count} PIN${count === 1 ? '' : 's'}</li>`).join('');
    summary = `<ul>${summary}</ul>`;
  } else {
    const reason = site.match_status === 'no_records' ? 'No matching assessor records for these PINs this year.' :
      site.parcels.some(p => p.candidate_share < .95) ? 'At least one parcel extends beyond the site. Its records describe the whole parcel.' :
      site.union_share < .95 ? 'The mapped parcels cover only part of the site.' : 'The records could not be assigned uniquely and completely to this site.';
    summary = `<p>${reason}</p>`;
  }
  const pins = site.parcels.map(p => `<li><strong>PIN ${esc(p.pin10)}</strong> · ${classes(p)}<br>
    ${percent(p.former_share)} of site · ${percent(p.candidate_share)} of parcel inside
    <br>Building assessment${p.accounts > 1 ? ' (max across ' + num(p.accounts) + ' accounts)' : ''} ${money(p.max_building_value)}
    ${p.largest_card_sqft == null ? '' : ' · Largest building card ' + num(p.largest_card_sqft) + ' sq ft'}
    ${p.newest_year_built == null ? '' : ' · Newest year built ' + esc(p.newest_year_built)}</li>`).join('');
  return `<section class="physical-assessor"><h3>${heading}</h3>${summary}
    <details><summary>${site.mapped_pins} mapped PIN${site.mapped_pins === 1 ? '' : 's'} · ${percent(site.union_share)} site coverage</summary>
    <p>${site.year} Cook County map and assessor records · site outline from ${site.footprint_year}</p><ul>${pins}</ul></details></section>`;
}

function studyCmapEvidence(cmap) {
  if (!cmap) return '';
  if (!cmap.land_uses) return cmapEvidence(cmap);
  const heading = `<span class="cmap-title">CMAP · ${esc(cmap.inventory_year)}</span>`;
  if (cmap.status !== 'observed') {
    const message = cmap.status === 'plot_geometry_unavailable'
      ? 'No same-year parcel boundary for this plot.'
      : 'No inventory polygon matched the dated plot boundary.';
    return `<div class="cmap">${heading}<p class="pending">${message}</p></div>`;
  }
  const percent = share => share > 0 && share < .001 ? '&lt;0.1%' : `${(100 * share).toFixed(1)}%`;
  const main = cmap.land_uses[0];
  const detail = cmap.land_uses.map(use =>
    `<li>${esc(use.name)} (${esc(use.code)}) · ${percent(use.share)} · ${esc(use.source_key)} ${esc(use.refs)}</li>`
  ).join('');
  const coverage = cmap.conflicting_overlap ? 'Inventory polygons overlap on this plot.' :
    cmap.known_share < .99 ? `Known land use covers ${percent(cmap.known_share)} of the plot.` : '';
  return `<div class="cmap">${heading}<strong class="${cmap.vacant_presence ? 'cmap-positive' : ''}">${esc(main.name)} (${esc(main.code)}) · ${percent(main.share)} of plot</strong>
    ${coverage ? `<p>${coverage}</p>` : ''}<details class="source-detail"><summary>Inventory evidence</summary>
    <ul>${detail}</ul><span class="source-link">${esc(cmap.source)}</span></details></div>`;
}

function administrativeCard(data){
  const r=data.year,year=r.year;
  const physical = r.physical_site_assessor;
  const directRecords = r.universe?.length || r.values?.length || r.characteristics?.length || r.commercial_assessor?.groups?.length;
  const assessor = (physical ? physicalSiteSummary(physical) : assessorCoverage(r,state.plot.plot)) +
    (physical && !directRecords ? '' : buildingSummary(r));
  const permits=[...(r.city_permits||[]).map(p=>({p,a:false,date:p.issue_date})),...(r.assessor_permits||[]).map(p=>({p,a:true,date:p.date_issued}))].sort((a,b)=>String(a.date).localeCompare(String(b.date)));
  return `<h3>Administrative evidence · ${year}</h3>${assessor}<div class="admin-secondary"><div>${studyCmapEvidence(r.cmap)}${annualOwnership(r)}${(r.ownership_events||[]).map(e=>`<p>City / County: ${esc(e.date)} · ${esc(e.event)} · PIN ${esc(e.pin)}</p>${source(e.source||{})}`).join('')}</div><div><h3>Permits · ${year}</h3>${permits.length?permits.slice(0,2).map(x=>permit(x.p,x.a)).join(''):'<p class="empty">No linked permits issued this year.</p>'}${permits.length>2?`<details><summary>${permits.length-2} more permits</summary>${permits.slice(2).map(x=>permit(x.p,x.a)).join('')}</details>`:''}<details><summary>Zoning code and historical snapshot</summary>${annualZoning(r)}</details><details><summary>Tax sales and coverage</summary>${annualTaxSales(r)}</details></div></div><p class="admin-caveat">Historical records can lag. Missing cards or permits do not prove absence. Areas remain separate by card.</p>`;
}
async function loadContext(year){
  if(!state.plot||state.contexts.has(year))return;
  const identity=state.plot.plot.plot_id,load=state.loadId;state.contexts.set(year,'loading');$('admin-'+year).innerHTML='<p>Loading historical records…</p>';
  try{const data=await api('context?'+new URLSearchParams({id:identity,year,session:state.session}));if(load!==state.loadId)return;state.contexts.set(year,data);state.plot.ownership=data.ownership;state.plot.assessor_class_dictionary=data.assessor_class_dictionary;$('admin-'+year).innerHTML=administrativeCard(data);}
  catch(error){if(load!==state.loadId)return;state.contexts.delete(year);$('admin-'+year).innerHTML=`<p>${esc(error.message)}</p><button data-retry-context="${year}">Retry historical records</button>`;}
}
async function openGuide(){try{if(!$('guide-body').innerHTML){const data=await api('rubric');$('guide-body').innerHTML=data.html;}$('guide-dialog').showModal();}catch(error){notice(error.message,true);}}
function trackVisibleYear(){
  if(performance.now()>scrollIntentUntil||!state.plot||state.busy||state.view!=='timeline'||document.querySelector('dialog[open]')||document.activeElement?.closest('input,textarea,[contenteditable=true]'))return;
  const top=document.querySelector('.timeline-toolbar').getBoundingClientRect().bottom+24;
  const card=[...document.querySelectorAll('[data-card-year]')].find(c=>{const r=c.getBoundingClientRect();return !c.hidden&&r.top<=top&&r.bottom>top;});
  if(card&&Number(card.dataset.cardYear)!==state.year)activateYear(Number(card.dataset.cardYear),false);
}
$('search-form').onsubmit=event=>{event.preventDefault();state.page=0;refreshQueue().catch(e=>notice(e.message,true));};$('remaining').onchange=()=>{state.page=0;refreshQueue().catch(e=>notice(e.message,true));};$('prev-page').onclick=()=>{state.page--;renderQueue();};$('next-page').onclick=()=>{state.page++;renderQueue();};
$('queue').onclick=event=>{const target=event.target.closest('[data-plot]');if(target)openPlot(target.dataset.plot);};$('year-strip').onclick=event=>{const target=event.target.closest('[data-year]');if(target&&!state.busy)activateYear(Number(target.dataset.year));};
$('timeline').onclick=event=>{
  let target=event.target.closest('[data-state]');if(target){save(target.dataset.state,Number(target.dataset.labelYear));return;}
  target=event.target.closest('[data-select-year]');if(target&&!state.busy){activateYear(Number(target.dataset.selectYear),false);return;}
  target=event.target.closest('[data-clear-year]');if(target){save(null,Number(target.dataset.clearYear),false);return;}
  target=event.target.closest('[data-save-note]');if(target){const year=Number(target.dataset.saveNote);save(state.decisions.get(year)?.site_state,year,false);return;}
  target=event.target.closest('[data-retry-context]');if(target){loadContext(Number(target.dataset.retryContext));return;}
  target=event.target.closest('[data-zoom-year]');
  if(target){
    const year=Number(target.dataset.zoomYear);
    if(!state.loaded.has(year))return;
    $('enlarged-image').src=$('image-'+year).currentSrc;
    $('enlarged-outline').src=$('outline-'+year).currentSrc;
    $('enlarged-caption').textContent=`${year} · ${state.plot.plot.address} · parcel outlined`;
    $('image-dialog').showModal();
  }
};
$('prev-plot').onclick=()=>movePlot(-1);$('next-plot').onclick=()=>movePlot(1);$('timeline-view').onclick=()=>{state.view='timeline';activateYear(state.year);};$('focus-view').onclick=()=>{state.view='focus';activateYear(state.year);};
$('open-guide').onclick=openGuide;$('open-guide-side').onclick=openGuide;$('close-guide').onclick=()=>$('guide-dialog').close();$('close-image').onclick=()=>$('image-dialog').close();
document.addEventListener('keydown',event=>{
  if(event.defaultPrevented||event.repeat||event.isComposing||event.altKey||event.ctrlKey||event.metaKey||event.target.closest('input,textarea,select,[contenteditable=true]')||document.querySelector('dialog[open]'))return;
  const shortcutIndex=shortcutKeys.indexOf(event.key);
  const code=shortcutIndex>=0?state.labels[shortcutIndex]?.code:null;
  if(code){
    event.preventDefault();if(state.busy||!state.plot)return;
    const card=$('year-'+state.year),rect=card.getBoundingClientRect();
    if(card.hidden||rect.bottom<=0||rect.top>=innerHeight){notice('Bring the highlighted image year into view before using a label shortcut.');return;}
    if(current().image_status!=='available'){notice('No image is available for this year; leave it unreviewed.',true);return;}
    if(!state.loaded.has(state.year)){notice('Wait for this image to load before labeling it.',true);return;}
    save(code);return;
  }
  if(event.shiftKey)return;
  const actions={ArrowLeft:()=>movePlot(-1),ArrowRight:()=>movePlot(1),ArrowUp:()=>moveYear(-1),ArrowDown:()=>moveYear(1)};
  if(actions[event.key]){event.preventDefault();actions[event.key]();}
});
// Only deliberate scrolling changes the keyboard target. Image/admin loading,
// browser focus and automatic advance must not silently select an earlier year.
for(const event of ['wheel','touchmove'])window.addEventListener(event,()=>{scrollIntentUntil=performance.now()+350;},{passive:true});
let scrollPending=false;window.addEventListener('scroll',()=>{if(!scrollPending){scrollPending=true;requestAnimationFrame(()=>{scrollPending=false;trackVisibleYear();});}},{passive:true});
window.addEventListener('beforeunload',event=>{if(state.busy||dirty()){event.preventDefault();event.returnValue='';}});
(async()=>{try{
  const data=await api('state');state.token=data.token;state.labels=data.rubric.labels;
  $('decision-order').innerHTML=data.rubric.decision_order.map(item=>`<li>${esc(item)}</li>`).join('');
  $('quick-labels').innerHTML=state.labels.map(item=>`<details class="quick-label"><summary><kbd>${shortcutFor(item.code)}</kbd> ${esc(item.label)}</summary><p>${esc(item.instruction)}</p></details>`).join('');
  await refreshQueue();
  const last = state.queue.find(plot => plot.plot_id === recall('last-plot'));
  if (last?.remaining_images) await openPlot(last.plot_id);
  else {
    const plot = nextUnfinishedPlot(last?.display_order) || last || state.queue[0];
    if (plot) await openPlot(plot.plot_id, {firstUnreviewed: true});
  }
}catch(error){notice(error.message,true);}})();
