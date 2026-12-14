'use strict';
// Present same-year sources together without adding different measurement scopes.
function buildingNumber(value){
  if(value==null||typeof value==='boolean'||String(value).trim()==='')return null;
  const n=Number(value);return Number.isFinite(n)&&n>=0?n:null;
}
function buildingSameYear(r,year){const y=r.year??r._year_parsed;return y==null||y===''||Number(y)===year;}
function annualBuildingData(row){
  const year=Number(row.year),cards=(row.characteristics||[]).filter(r=>buildingSameYear(r,year));
  const universe=(row.universe||[]).filter(r=>buildingSameYear(r,year)),valuations=(row.values||[]).filter(r=>buildingSameYear(r,year));
  const groups=[...new Map((row.commercial_assessor?.groups||[]).filter(g=>Number(g.year)===year).map(g=>[g.entity_id,g])).values()];
  const fields={yearBuilt:[],area:[],units:[],value:[]};
  const add=(field,value,source,scope,conflict=false)=>{const n=buildingNumber(value);if(n!==null||conflict)fields[field].push({value:n,source,scope,conflict});};
  const residential=new Map();
  cards.forEach((r,i)=>{const key=r.pin&&r.card?`${r.pin}|${r.card}`:`record-${i}`;if(!residential.has(key))residential.set(key,[]);residential.get(key).push(r);});
  for(const records of residential.values()){
    const r=records[0],label=`Residential · PIN ${r.pin||'not recorded'} · card ${r.card||'not recorded'}`;
    for(const [field,raw] of [['yearBuilt','char_yrblt'],['area','char_bldg_sf'],['units','char_apts']]){
      const numbers=[...new Set(records.map(r=>buildingNumber(r[raw])).filter(n=>n!==null))];
      if(numbers.length>1)add(field,null,label,'residential card',true);
      else if(numbers.length)add(field,numbers[0],label,field==='units'?'apartments on residential card':'residential card');
    }
  }
  for(const g of groups){
    const scope=`whole ${g.member_pin10s.length}-parcel assessment group`,label=`Commercial · key PIN ${g.key_pin14}`;
    for(const [field,primary,fallback] of [['yearBuilt','yearbuilt',null],['area','bldgsf','gross_building_area'],['units','tot_units','apt']]){
      const conflicts=g.metric_conflicts||[];
      const key=conflicts.includes(primary)||buildingNumber(g.metrics?.[primary])!==null?primary:fallback||primary;
      const basis=key==='gross_building_area'?' · gross building area':key==='apt'?' · apartments':'';
      add(field,g.metrics?.[key],label,scope+basis,conflicts.includes(key));
    }
  }
  for(const r of valuations)add('value',r.certified_bldg,`Annual valuation · PIN ${r.pin||'not recorded'}`,'assessed value, not market value');
  for(const field of Object.keys(fields))fields[field]=[...new Map(fields[field].map(o=>[JSON.stringify(o),o])).values()];
  const classes=[...universe,...cards].filter(r=>r.class!=null&&r.class!=='');
  if(!classes.length)for(const g of groups)for(const raw of g.classes||[])for(const code of raw.split(/[,;]/)){
    const normalized=code.trim().replace(/^(\d)-(\d\d)$/,'$1$2');
    if(normalized)classes.push({class:normalized,class_description:'Commercial assessment group class'});
  }
  return {year,cards,universe,valuations,groups,fields,classes,residentialCount:residential.size,hasCharacteristics:cards.length>0||groups.length>0,hasAnnualRecords:universe.length>0||valuations.length>0};
}
function buildingMetric(title,observations,year=false){
  const grouped=new Map();
  for(const o of observations){const key=o.conflict?'conflict':String(o.value);if(!grouped.has(key))grouped.set(key,{...o,sources:[]});grouped.get(key).sources.push(`${o.source} · ${o.scope}`);}
  const values=[...grouped.values()].map(o=>`<div class="building-measure"><strong>${o.conflict?'Conflicting records':year?esc(String(o.value)):num(o.value)}</strong><small>${[...new Set(o.sources)].map(esc).join('<br>')}</small></div>`).join('');
  return `<div class="metric building-metric"><span>${title}</span>${values||'<strong class="building-missing">Not recorded</strong>'}</div>`;
}
function commercialGroupDetails(g){
  const warnings=[];
  if(g.parse_errors?.length)warnings.push('Incomplete source PIN list');
  if(g.membership_conflict)warnings.push('Source rows disagree on membership');
  if(g.overlapping_entity_ids?.length||g.competing_frozen_plot_claim)warnings.push('Overlapping group claims require review');
  if(g.outside_registry_pin10s?.length)warnings.push(`${g.outside_registry_pin10s.length} member parcels outside the residential registry`);
  if(g.partially_covered_plot_ids?.length)warnings.push('Group covers only part of a frozen plot');
  if(g.excluded_plot_ids?.length)warnings.push('Group includes excluded plots');
  if(g.metric_conflicts?.length)warnings.push('Reported measures conflict; inspect original records');
  return `<div class="building-group"><p><strong>Assessment group · ${esc(g.year)}</strong> · key PIN ${esc(g.key_pin14)}</p><p>Grouped PINs: ${g.member_pin10s.map(esc).join(' · ')}</p>${warnings.length?`<p class="commercial-warning">${warnings.map(esc).join(' · ')}</p>`:''}<p class="building-source-note">Measures describe the whole group and may extend beyond this image's plot. Values are not added across records. Membership is observed in ${esc(g.year)} only.</p></div>`;
}
function commercialOriginalRecords(g){
  return `<h4>Commercial assessment group · key PIN ${esc(g.key_pin14)}</h4><p>PIN14 members: ${g.member_pin14s.map(esc).join(' · ')}</p><p>Group ID: ${esc(g.entity_id)}</p>${(g.source_records||[]).map(r=>`<div class="source-row"><strong>${esc(r.address||r.keypin)} · ${esc(r.year)}</strong><dl>${Object.entries(r).filter(([k])=>!k.startsWith('_')).map(([k,v])=>`<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('')}</dl><p class="source-link">Source: ${esc(r._source_file)} · row ${esc(r._source_row)}<br>SHA-256: ${esc(r._source_sha256)}</p></div>`).join('')}<p>Any source “vacancy” value is a rental-vacancy assumption, not a land-vacancy label.</p>`;
}
function buildingSummary(row){
  const d=annualBuildingData(row),counts=[];
  if(d.residentialCount)counts.push(`${d.residentialCount} residential card${d.residentialCount===1?'':'s'}`);
  if(d.groups.length)counts.push(`${d.groups.length} commercial assessment group${d.groups.length===1?'':'s'}`);
  const coverage=d.hasCharacteristics?`Characteristics available for ${d.year}: ${counts.join(' · ')}.`:`Building characteristics unavailable for ${d.year}. ${d.hasAnnualRecords?'Assessor class or valuation records are available below.':'No matching class or valuation records were found either.'}`;
  const coverageDetail=row.commercial_assessor?.status==='source_unavailable_for_year'?'The commercial characteristics source begins in 2021.':'Commercial characteristics follow reassessment cycles and are not observed every year.';
  const permits=d.groups.flatMap(g=>g.same_year_group_permits||[]);
  return `<section class="building-summary" data-building-year="${d.year}" aria-label="Building summary for ${d.year}"><h3>Building summary · ${d.year}</h3><p class="building-coverage${d.hasCharacteristics?'':' building-incomplete'}">${coverage}</p><div class="metric-grid"><div class="metric assessor-class"><span>Assessor class</span>${classSummary(d.classes)}</div>${buildingMetric('Year built',d.fields.yearBuilt,true)}${buildingMetric('Building area · sq ft',d.fields.area)}${buildingMetric('Units / apartments',d.fields.units)}${buildingMetric('Building assessed value',d.fields.value)}</div>${d.groups.map(commercialGroupDetails).join('')}<details class="building-records"><summary>Original assessor records & source coverage</summary><p>Only records available for ${d.year} are summarized. ${coverageDetail} Missing characteristics do not establish an absent building. Different cards and assessment groups can cover different structures or areas; their measures are not added.</p>${classDictionarySource()}${d.cards.length?`<h4>Residential building cards · ${d.year}</h4>${characteristicDetails(d.cards)}`:''}${d.groups.map(commercialOriginalRecords).join('')}${d.universe.length?`<h4>Annual classifications · ${d.year}</h4>`:''}${d.universe.map(c=>`<div class="source-row">PIN ${esc(c.pin)} · ${classText(c)}${source(c)}</div>`).join('')}${d.valuations.length?`<h4>Annual valuations · ${d.year}</h4>`:''}${d.valuations.map(v=>`<div class="source-row">PIN ${esc(v.pin)} · building ${num(v.certified_bldg)} · land ${num(v.certified_land)}${source(v)}</div>`).join('')}</details>${permits.length?`<details><summary>Permits linked to assessment-group members in ${d.year} (${permits.length})</summary>${permits.map(p=>`<div class="source-row"><strong>${esc(p.permit_number)} · ${esc(p.issue_date?.slice(0,10))}</strong><p>PIN ${esc(p.linked_pin10)} · ${esc(p.permit_type)}</p><p>${esc(p.work_description)}</p><span class="source-link">${esc(p.source_file)} · row ${esc(p.source_row)}</span></div>`).join('')}</details>`:''}</section>`;
}
function plotAddress(plot){return plot.address||('PINs: '+(plot.member_pins||[]).join(' · '));}
function geographyMatch(kind,match){
  const code=esc(kind==='community'?match.name+' ('+match.code+')':match.code),o=match.official;
  if(!o)return code+(match.official_status==='not_listed'?' · Official not listed':'');
  const role=kind==='police'?esc(o.role)+' ':'';
  return `${code} · ${role}<a href="${esc(o.source_url)}" target="_blank" rel="noopener noreferrer" title="${esc(o.role)} · official source">${esc(o.name)}</a>`;
}
function referenceGeography(geo){
  if(!geo)return '';
  const names={community:'Community area',ward:'Ward',police:'Police district'};
  const items=geo.layers.map(layer=>`<div><span>${names[layer.kind]||esc(layer.kind)}</span><strong>${layer.matches.length?layer.matches.map(m=>geographyMatch(layer.kind,m)).join(' / '):'Not mapped'}</strong></div>`).join('');
  const officials=geo.officials_checked_date?`<p class="officials-date">Current alderpersons and district commanders · checked ${esc(geo.officials_checked_date)}. Names link to official pages.</p>`:'';
  return `<section class="plot-geography" aria-label="Plot location"><div class="geography-grid">${items}</div>${officials}<details><summary>Reference boundaries & sources</summary><p>Plot footprint: ${esc(geo.reference_geometry_year??'year unavailable')}. Boundary snapshots retrieved ${esc(geo.retrieved_at_utc.slice(0,10))}. These are reference locations, not year-by-year boundary or officeholder assignments.</p>${geo.layers.map(l=>`<p><a href="${esc(l.source_url)}" target="_blank" rel="noopener noreferrer">${names[l.kind]||esc(l.kind)}</a> · ${esc(l.period)}${l.matches.length>1?' · crosses boundaries; largest overlap first':''}</p>`).join('')}${geo.officials_checked_date?'<p>Alderperson names come from the <a href="https://www.chicago.gov/city/en/about/wards.html" target="_blank" rel="noopener noreferrer">City ward directory</a>; commander names and acting status come from <a href="https://www.chicagopolice.org/police-districts/" target="_blank" rel="noopener noreferrer">CPD district pages</a>. The checked date records when these pages were read, not when an official took office.</p>':''}</details></section>`;
}
