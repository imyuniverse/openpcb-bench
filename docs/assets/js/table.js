'use strict';
const filters={cats:new Set(),tags:new Set(),tier:'',query:'',sort:0,dir:1};
// S1 season board: 'human' groups by GitHub contestant (avatar), 'model' groups by LLM vendor (logo).
let s1Mode='human';
const S1_MODES=['human','model'];
// S1 multi-board: the same submissions are re-ranked across metric boards and difficulty boards.
let s1BoardView='overall';
const S1_DIFF_TIERS={entry:'T1_Simple',intermediate:'T2_Medium',challenge:'T3_Hard'};
const S1_DIFF_IDS=['entry','intermediate','challenge'];
const S1_VIEWS=['overall','drc','time','token',...S1_DIFF_IDS];
function solver(id){return id?D.solvers.find(r=>r.id===id):null}
function hasJointScore(r){
 const m=r?.joint_pass;
 return Boolean(m&&!m.placeholder&&typeof lower(m)==='number'&&Number.isFinite(lower(m))&&typeof upper(m)==='number'&&Number.isFinite(upper(m)));
}
const ranked=()=>{
 const rs=D.leaderboard.tracks.canonical.rows.map(r=>({...r,s:solver(r.solver_id)}));
 let n=0;
 return rs.sort((a,b)=>{
  const pa=priority(a),pb=priority(b);
  if(pa!==pb)return pa-pb;
  if(pa===1)return lower(b.joint_pass)-lower(a.joint_pass)||upper(b.joint_pass)-upper(a.joint_pass);
  return 0;
 }).map(r=>({...r,rank:priority(r)===1?++n:null}))
};
function priority(r){
 if(r.degraded||!r.solver_id)return 2;
 if(r.verification==='reference')return 0;
 if(hasJointScore(r))return 1;
 if(!r.joint_pass?.placeholder)return 2;
 return 3;
}
function score(r){
 const m=r?.joint_pass;
 if(!m)return '<span class="num">—</span>';
 if(m.placeholder)return chip('pending');
 return `<div class="score">${r.joint_count?'':metric(m)}${bar(m)}</div>`
}
function solverTags(s){
 return (s?.tags||[]).map(k=>`<span class="tag-pill" data-tag-pill="${k}">#${esc(t('tag_'+k))}</span>`).join('')
}
function fmtLen(m){
 if(!m||m.placeholder||m.value==null)return '<span class="num">—</span>';
 return `<span class="num">${Number(m.value).toFixed(1)} mm${m.n?' ('+t('samplesShort')+'='+m.n+')':''}</span>`
}
function fmtVia(m){
 if(!m||m.placeholder||m.value==null)return '<span class="num">—</span>';
 return `<span class="num">${Number(m.value).toFixed(1).replace(/\.0$/,'')}${m.n?' ('+t('samplesShort')+'='+m.n+')':''}</span>`
}
function fmtTime(r){
 const m=r?.mean_route_time_s;
 const hasAll=Boolean(m&&!m.placeholder&&m.value!=null);
 const ts=r?.time_split;
 const hasSplit=Boolean(ts&&ts.all_n!=null&&ts.fail_n!=null&&ts.routed_n!=null&&ts.routed_mean_s!=null);
 if(!hasAll&&!hasSplit)return '<span class="num">—</span>';
 if(!ts)return metric(m,'dash');
 const okStr=hasSplit?Number(ts.routed_mean_s).toFixed(2)+' s':'';
 const sub=hasAll&&hasSplit
  ? t('timeSplitNote').replace('{all}',ts.all_n).replace('{fail}',ts.fail_n).replace('{ok}',ts.routed_n).replace('{ok_s}',okStr)
  : hasSplit
   ? t('timeRoutedOnly').replace('{fail}',ts.fail_n).replace('{ok}',ts.routed_n).replace('{ok_s}',okStr)
   : ts.all_n!=null?t('timeAllOnly').replace('{all}',ts.all_n):'—';
 return `<div class="splitCell"><b>${hasAll?metric(m,'dash'):'<span class="num">—</span>'}</b><small class="muted">${esc(sub)}</small></div>`
}
// Public continuous metrics (via count / total trace length / per-net), never a hard gate.
function continuousMetricsPanel(){
 const cm = (typeof D !== 'undefined' && D && D.continuousMetrics && D.continuousMetrics.schema === 'nutpcb.continuous-metrics/1' && D.continuousMetrics.tasks && typeof D.continuousMetrics.tasks === 'object') ? D.continuousMetrics.tasks : null;
 if(!cm) return '';
 const ids = Object.keys(cm).filter(id => /^[a-z0-9-]+$/.test(id) && cm[id] && typeof cm[id] === 'object').sort();
 const fmt = (v,d=2) => typeof v === 'number' && Number.isFinite(v) ? v.toFixed(d) : '—';
 const rows = ids.map(id => {
  const v = cm[id];
  const via = Number.isSafeInteger(v.via_count) && v.via_count >= 0 ? v.via_count : null;
  const len = typeof v.total_trace_length_mm === 'number' && Number.isFinite(v.total_trace_length_mm) && v.total_trace_length_mm >= 0 ? v.total_trace_length_mm : null;
  const trk = Number.isSafeInteger(v.track_count) && v.track_count >= 0 ? v.track_count : null;
  if(via === null || len === null || trk === null) return null;
  const nets = v.by_net && typeof v.by_net === 'object' && !Array.isArray(v.by_net)
   ? Object.entries(v.by_net).filter(([,b]) => b && typeof b === 'object' && typeof b.length_mm === 'number' && Number.isFinite(b.length_mm) && b.length_mm >= 0)
     .sort((a,b) => b[1].length_mm - a[1].length_mm).slice(0,3)
   : [];
  const netHtml = nets.length ? nets.map(([n,b]) => `<code>${esc(n)}</code> ${fmt(b.length_mm,1)} mm / ${Number.isSafeInteger(b.via_count)?b.via_count:0} via`).join('<br>') : '—';
  return [
   `<a class="link" href="task.html?id=${esc(id)}">${esc(id)}</a>`,
   String(via),
   `${fmt(len,2)} mm`,
   String(trk),
   netHtml
  ];
 }).filter(Boolean);
 if(!rows.length) return '';
 return `<section class="panel" id="continuous-metrics" aria-label="${esc(t('cmTitle'))}">
  <div class="row"><h2>${T('cmTitle')}</h2><span class="chip reference">hard_gate = false</span></div>
  <p class="s1-note">${esc(t('cmNote'))}</p>
  ${table([T('cmTask'),T('cmVias'),T('cmLen'),T('cmTracks'),T('cmTopNets')], rows, 'metricsTable')}
 </section>`;
}
function drcMatrixPanel(){
 const m=D.drcMatrix;
 if(!m?.rows.length)return '';
 const rows=m.rows.map(r=>[
  esc(r.id),r.errors??'—',r.pads??'—',r.ratio===null?'—':(r.ratio*100).toFixed(2)+'%',r.opens??'—'
 ]);
 return `<section class="panel" id="drc-matrix">
  <div class="row"><h2>${T('drcMatrixTitle')}</h2><small>${esc(m.solver)} · KiCad ${esc(m.kicad)}</small></div>
  ${T('drcMatrixNote','p','s1-note')}
  ${table(['cmTask','drcMatrixCount','drcMatrixPads','drcMatrixRatio','drcMatrixOpens'].map(k=>T(k)),rows,'metricsTable')}
 </section>`;
}
let publicView='scores';

const runLabels={step5:'Step-5',freerouting:'Freerouting'};
const formatRunValue=(value,digits=0)=>value==null?'—':new Intl.NumberFormat(lang==='zh'?'zh-CN':'en',{
 maximumFractionDigits:digits,minimumFractionDigits:0
}).format(value);
const formatRunUnit=(value,digits,unit)=>value==null?'—':`${formatRunValue(value,digits)} ${unit}`;
const runPass=(pass,n)=>pass==null?'—':`${pass}/${n}`;
const makerBadge=maker=>maker==='stepfun'?'<span class="maker-badge stepfun">StepFun</span>'
 :maker==='deepseek'?'<span class="maker-badge deepseek">DeepSeek</span>':'';
const PUBLIC_COLUMNS=['publicEntry','publicPass','runErrors','runOpens','runLength','cmVias','runCraft','runTotalTime','runElectrical'];
let publicSortIndex=-1, publicSortDir=1;
function publicScoreTable(){
 const runs=(D.routingExperiments||[]).filter(run=>run&&run.id);
 const columns=PUBLIC_COLUMNS;
 const num=v=>typeof v==='number'&&Number.isFinite(v)?v:null;
 const rows=runs.map((run,order)=>{
  const n=run.tasks?.length||0;
  const label=runLabels[run.id]||run.id;
  const html=`<tr data-run="${esc(run.id)}">
   <th scope="row"><div class="run-name"><a href="changelog.html#run-${esc(run.id)}">${esc(label)}</a>${run.id==='step5'?makerBadge('stepfun'):''}</div>
    <small>${run.id==='step5'?esc(run.harness||'—')+' · '+T('runInternal')+ ' · '+(run.tokens==null?T('runTokenMissing'):T('publicTokens')+' '+formatRunValue(run.tokens)):T('runClassic')}</small></th>
   <td><strong class="score-number">${runPass(run.pass,n)}</strong></td>
   <td>${formatRunValue(run.errors)}</td><td>${formatRunValue(run.opens)}</td>
   <td>${formatRunUnit(run.length,3,'mm')}</td><td>${formatRunValue(run.vias)}</td>
   <td>${run.craft==null?'—':formatRunValue(run.craft,1)+'/100'}</td>
   <td>${formatRunUnit(run.seconds,3,'s')}</td><td><span class="run-electric">${T('runS2Pending')}</span></td>
  </tr>`;
  return {
   order,id:run.id,group:run.id==='step5'?'publicModels':'publicRouters',html,
   sort:[label.toLowerCase(),run.pass!=null&&n?run.pass/n:null,num(run.errors),num(run.opens),
         num(run.length),num(run.vias),num(run.craft),num(run.seconds),null]
  };
 });
 const sorted=publicSortIndex>=0&&publicSortIndex<columns.length-1;
 const visible=sorted?[...rows].sort((a,b)=>{
  const va=a.sort[publicSortIndex],vb=b.sort[publicSortIndex];
  if(va==null&&vb==null)return a.order-b.order;
  if(va==null)return 1;
  if(vb==null)return -1;
  const d=typeof va==='number'&&typeof vb==='number'
   ?(va-vb)*publicSortDir
   :String(va).localeCompare(String(vb),lang==='zh'?'zh-CN':'en')*publicSortDir;
  return d||a.order-b.order;
 }):rows;
 const head=columns.map((k,i)=>{
  if(k==='runElectrical')return `<th scope="col">${T(k)}</th>`;
  const active=publicSortIndex===i;
  const arrow=active?(publicSortDir===1?'↑':'↓'):'↕';
  const aria=active?(publicSortDir===1?'ascending':'descending'):'none';
  const labelText=t('publicSortLabel').replace('{column}',t(k));
  return `<th scope="col" aria-sort="${aria}"><button type="button" class="sort-btn" data-public-sort="${i}" aria-label="${esc(labelText)}" aria-pressed="${active}">${T(k)}<span class="sort-mark" aria-hidden="true">${arrow}</span></button></th>`;
 }).join('');
 const group=(html,title)=>html?`<tbody><tr class="public-score-group"><th scope="rowgroup" colspan="${columns.length}">${T(title)}</th></tr>${html}</tbody>`:'';
 let body='';
 for(let i=0;i<visible.length;){
  const grp=visible[i].group;
  let html='',j=i;
  while(j<visible.length&&visible[j].group===grp){html+=visible[j].html;j++;}
  body+=group(html,grp);
  i=j;
 }
 const pending=s1BuildRows().filter(r=>r.status==='pending');
 const pendingGroup=pending.length?`<tbody><tr class="public-score-pending"><td colspan="${columns.length}">
  <details><summary>${T('publicPending')} <span>${pending.length}</span></summary><ul>${pending.map(r=>`<li>${T(r.id)}</li>`).join('')}</ul></details>
 </td></tr></tbody>`:'';
 return {head,body:body+pendingGroup};
}
function routingRunDetails(run){
 const catalog=new Map((D.routingTasks||[]).map(task=>[task.id,task]));
 const title=task=>catalog.get(task.id)?.[lang]?.title||task.id;
 const drill=task=>{
  if(!task.drill)return '—';
  const type=task.drill.scope==='project'?'runDrillProject':'runDrillFab';
  return esc(t(type).replace('{measured}',String(task.drill.measured)).replace('{minimum}',String(task.drill.minimum)));
 };
 const rows=run.tasks.map(task=>[
  `<a href="task.html?id=${esc(task.id)}">${esc(title(task))}</a>`,
  task.pass===null?'—':T(task.pass?'pass':'fail'),
  formatRunValue(task.errors),formatRunValue(task.opens),formatRunUnit(task.length,3,'mm'),
  formatRunValue(task.vias),formatRunValue(task.craft),formatRunUnit(task.seconds,3,'s'),drill(task)
 ]);
 const fields=['cmTask','publicPass','runErrors','runOpens','runLength','cmVias','runCraft','runTotalTime','failureReason'];
 const harnessNote=run.id==='step5'&&run.harness&&run.harnessReported&&run.harness!==run.harnessReported
  ?`<p>${esc(t('runHarnessNote').replace('{listing}',run.harness).replace('{source}',run.harnessReported))}</p>`:'';
 const provenance=run.id==='freerouting'
  ?`<a class="link" href="${cfg.REPO_URL}/blob/3511302/results/v0.4/freerouting_rerun.json" target="_blank" rel="noopener noreferrer">${T('source')}${icon('ext')}</a>`
  :`<a class="link" href="data/routing-experiments.json">${T('source')}</a>`;
 return `<details id="run-${run.id}" class="panel run-detail"><summary>${runLabels[run.id]} · ${runPass(run.pass,run.tasks.length)}</summary>
  <p>${run.id==='step5'?T(run.recomputed?'runStepNote':'runInternal'):T('runRouterNote')}</p>
  <p>${T('runTotalTime')} ${formatRunUnit(run.seconds,3,'s')} · ${run.tokens==null?T('runTokenMissing'):T('publicTokens')+' '+formatRunValue(run.tokens)}</p>
  ${harnessNote}<p class="muted">${T('judge')} ${esc(run.judge||'—')} · KiCad ${esc(run.kicad||'—')} · ${provenance}</p>
  ${table(fields.map(k=>T(k)),rows,'run-detail-table')}</details>`;
}


function deepseekRunDetail(){
 const row=s1BuildRows().find(r=>r.cohort==='D4b');
 const pilot=D.raw?.llm_agent_pilot;
 const model=pilot?.solver?.model;
 if(!row||typeof model!=='string'||!model.trim())return '';
 const pass=row.drc?.pass,n=row.n,routed=row.pilotRouted;
 const seconds=row.time!=null&&row.timeSplit?.all_n===row.n?row.time*row.n:null;
 const tokens=D.meta?.api_tokens_spent?.value;
 const tokenText=tokens==null?'—':formatRunValue(tokens);
 const source=cfg?.REPO_URL&&D?.meta?.commit
  ?`<p><a class="link" href="${esc(cfg.REPO_URL)}/blob/${esc(D.meta.commit)}/results/04b_llm_agent_deepseek.json" target="_blank" rel="noopener noreferrer">${T('source')}${icon('ext')}</a></p>`:'';
 return `<details id="run-deepseek" class="panel run-detail"><summary>${T('runLegacy')} · ${esc(model.trim())} · ${runPass(pass,n)}</summary>
  <p>${T('runDeepSeekNote')}</p>
  <p>${T('s1PilotRouted')} ${routed==null||n==null?'—':routed+'/'+n} · ${T('publicPass')} ${runPass(pass,n)} · ${T('runTotalTime')} ${formatRunUnit(seconds,3,'s')} · ${T('s1TokUnit')} ${tokenText}</p>
  <p class="muted">${T('judge')} ${esc(pilot?.judge_version||'—')} · KiCad ${esc(pilot?.kicad_version||'—')}</p>
  ${source}</details>`;
}

function publicMatrixTable(){
 const m=D.drcMatrix;
 const catalog=new Map((D.routingTasks||[]).map(task=>[task.id,task]));
 const rows=m?.rows||[];
 const unique=rows.filter((r,i)=>rows.findIndex(row=>row.id===r.id)===i);
 const head=`<th scope="col">${T('publicEntry')}</th>`+unique.map(r=>{
  const task=catalog.get(r.id);
  return `<th scope="col">${esc(task?.[lang]?.title||task?.name||r.id)}</th>`;
 }).join('');
 const body=unique.length?`<tbody><tr><th scope="row">${m.solver==='Sandbox probe'?T('publicProbe'):esc(m.solver)}</th>
 ${unique.map(r=>`<td><b>${r.errors??'—'} ${T('publicMatrixErrors')}</b>
 <small>${r.opens??'—'} ${T('publicMatrixOpens')}</small>
 <small>${T('publicMatrixRatio')} ${r.ratio==null?'—':(r.ratio*100).toFixed(2)+'%'}</small></td>`).join('')}</tr></tbody>`
 :`<tbody><tr><td>${T('publicMatrixEmpty')}</td></tr></tbody>`;
 return {head,body};
}

function publicTableCells(){
 const {head,body}=publicView==='matrix'?publicMatrixTable():publicScoreTable();
 return `<thead><tr>${head}</tr></thead>${body}`;
}
function publicViewNote(){
 return t(publicView==='matrix'?'publicMatrixNote':'publicBoardNote');
}
function leaderboard(){
 return publicPageHeading('publicBoardTitle','publicBoardIntro')+`
 <section id="s1" class="public-scoreboard">
  <div class="score-controls"><div class="score-switch" role="group" ${label('publicViews')}>
   ${['scores','matrix'].map(view=>`<button type="button" data-public-view="${view}" aria-pressed="${view===publicView}">${T(view==='scores'?'publicScoresView':'publicMatrixView')}</button>`).join('')}
  </div><a class="link" href="reproduce.html#how-scores">${T('publicHow')}${icon('arrow')}</a></div>
  <p class="score-note" id="public-view-note">${esc(publicViewNote())}</p>
  <p class="table-swipe-hint">${T('runScroll')}</p>
  <div class="tableWrap public-table-wrap" tabindex="0" role="region" ${label('publicBoardTitle')}>
   <table id="public-scores" data-view="${publicView}" aria-describedby="public-view-note">${publicTableCells()}</table>
  </div>
 </section>`;
}
function initPublicBoard(){
 const table=$('#public-scores');
 if(table)table.onclick=e=>{
  const btn=e.target.closest('[data-public-sort]');
  if(!btn)return;
  const i=Number(btn.dataset.publicSort);
  if(!Number.isInteger(i)||i<0||i>=PUBLIC_COLUMNS.length)return;
  if(publicSortIndex===i)publicSortDir=-publicSortDir;
  else{publicSortIndex=i;publicSortDir=1;}
  table.innerHTML=publicTableCells();
  const cur=table.querySelector('[data-public-sort="'+i+'"]');
  if(cur&&typeof cur.focus==='function')cur.focus({preventScroll:true});
 };
 $$('[data-public-view]').forEach(button=>button.onclick=()=>{
  publicView=button.dataset.publicView;
  $$('[data-public-view]').forEach(b=>b.setAttribute('aria-pressed',String(b===button)));
  if(!table)return;
  table.dataset.view=publicView;
  table.innerHTML=publicTableCells();
  const note=$('#public-view-note');
  if(note)note.textContent=publicViewNote();
 });
}

function historyResults(){
 const order=['canonical','clean','counterfactual'].filter(k=>Object.hasOwn(D.leaderboard.tracks,k));
 const desc=`<p class="lead s1-lead">${esc(t('s1Desc'))} <a class="link" href="reproduce.html#glossary">${esc(t('s1RulesLink'))} →</a></p>`;
 return `<div class="history-score-head">${desc}${s1Toggle()}</div>`+s1Board()+drcMatrixPanel()+continuousMetricsPanel()+
 `<div class="row subhead s1-detail-head" id="detail"><h2>${T('detailTitle')}</h2></div>${T('detailS2Note','p','muted s1-detail-note')}`+
 `<div class="metaRow">${chip('routingActive','measured')}${chip('placementPlanned','pending')}<span><span id="metaSamples">${T('samplesLabel')} ${metric(D.meta.n_boards)}</span> · ${T('judge')} <span class="mono">${esc(D.meta.judge_version||'—')}</span> · ${T('unrankedNote')}</span><span>${T('cap')} ≤ ${D.meta.layer_cap??'—'} · ${T('frozen')} · <span id="budgetLabel"></span> ${T('budget')} <span id="budget"></span></span></div>
 <div class="tabs">${order.map(k=>`<a href="#${k}">${T(k)}</a>`).join('')}</div>
 <div class="filters">
  ${cats.map(k=>`<button data-cat="${k}" class="${k}" aria-pressed="${filters.cats.has(k)}">${T(k)}</button>`).join('')}
  <span class="filter-sep" aria-hidden="true"></span>
  ${['rsi','byo'].map(k=>`<button data-tag="${k}" class="tag-btn" aria-pressed="${filters.tags.has(k)}">#${esc(t('tag_'+k))}</button>`).join('')}
  <select id="tiers" ${label('tier')}>${['','economy','fine'].map(k=>`<option value="${k}" ${filters.tier===k?'selected':''}>${t(k||'all')}</option>`).join('')}</select>
  <input id="query" type="search" placeholder="${t('search')}" data-i18n-attr="placeholder:search" aria-label="${t('search')}" value="${esc(filters.query)}"><button id="reset">${T('reset')}</button>
 </div>
 <div id="ranked" data-fx="calm" aria-live="polite"></div>
 <div class="notes">${T('tierHelp','p')}${T('costNote','p')+T('pns','p')}<p><a class="link" href="reproduce.html#glossary">${T('rtGlossaryLink')}</a></p></div>`
}
// ---- S1 season board: S1 three-tier bank (open) + D2 canonical comparison, DRC -> time -> token ----
function s1DrcOf(m,n){
 if(!m||m.placeholder||m.value==null||!Number.isInteger(n)||n<=0)return null;
 if(!Number.isInteger(m.value)||m.value<0||m.value>n)return null;
 if(m.n!=null&&m.n!==n)return null;
 return {pass:m.value,n,rate:m.value/n};
}
function s1Num(m){return m&&!m.placeholder&&isNum(m.value)?m.value:null}
// Per-difficulty D2 breakdown (derived from results/02_router_ceiling.json, served as docs/data/s1-tiers.json).
// Every lookup is fail-closed: malformed schema, mismatched board counts or out-of-range values yield null.
function s1TierData(){
 const td=D.s1Tiers;
 if(!td||typeof td!=='object'||td.schema!=='s1-tiers-v1'||!Array.isArray(td.difficulties)||!td.rows||typeof td.rows!=='object'||Array.isArray(td.rows))return null;
 const seen=new Set();
 for(const d of td.difficulties){
  if(!d||typeof d!=='object'||!S1_DIFF_IDS.includes(d.id)||d.tier!==S1_DIFF_TIERS[d.id]||!Number.isInteger(d.n)||d.n<=0||seen.has(d.id))return null;
  seen.add(d.id);
 }
 if(seen.size!==S1_DIFF_IDS.length)return null;
 return td;
}
function s1TierMeta(diff){
 const td=s1TierData();
 if(!td||!S1_DIFF_IDS.includes(diff))return null;
 const d=td.difficulties.find(x=>x.id===diff);
 return d?{id:d.id,tier:d.tier,n:d.n}:null;
}
// Internal tier ids map to natural difficulty names in the UI.
function s1TierName(tier){
 const map={T1_Simple:'s1BoardEntry',T2_Medium:'s1BoardIntermediate',T3_Hard:'s1BoardChallenge'};
 return tier&&map[tier]?t(map[tier]):'—';
}
function s1TierCell(diff,solverId){
 const td=s1TierData(),meta=s1TierMeta(diff);
 if(!td||!meta||typeof solverId!=='string')return null;
 const bySolver=td.rows[solverId];
 if(!bySolver||typeof bySolver!=='object')return null;
 const c=bySolver[diff];
 if(!c||typeof c!=='object')return null;
 if(!Number.isInteger(c.n)||c.n!==meta.n)return null;
 if(!Number.isInteger(c.pass)||c.pass<0||c.pass>c.n)return null;
 if(!isNum(c.mean_route_time_s)||c.mean_route_time_s<=0)return null;
 if(!isNum(c.tokens)||c.tokens<0)return null;
 return {drc:{pass:c.pass,n:c.n,rate:c.pass/c.n},time:c.mean_route_time_s,tokens:c.tokens,cost:c.tokens===0?0:null};
}
function s1RoutingTasks(){
 const rt=Array.isArray(D.routingTasks)?D.routingTasks:[];
 const counts={entry:0,intermediate:0,challenge:0};
 for(const x of rt){if(S1_DIFF_IDS.includes(x?.level))counts[x.level]++}
 const tiers=S1_DIFF_IDS.filter(k=>counts[k]>0).length;
 return {n:rt.length||null,tiers:tiers||null,counts};
}
function s1BuildRows(view='overall'){
 const rows=[];
 const rt=s1RoutingTasks();
 const diff=S1_DIFF_IDS.includes(view)?view:null;
 for(const r of (D.leaderboard.tracks.canonical?.rows||[])){
  if(!r.solver_id||r.degraded)continue;
  const n=r.n_boards?.placeholder||r.n_boards?.value==null?null:r.n_boards.value;
  const pending=Boolean(r.joint_pass?.placeholder||r.drc_clean?.placeholder||r.mean_route_time_s?.placeholder||r.api_tokens?.placeholder);
  if(pending){
   // Registered agents awaiting an S1 three-tier submission; kept out of D2 and model groups.
   rows.push({id:r.solver_id,ident:s1Identity(r.solver_id),cohort:'S1',n:diff?(rt.counts[diff]||null):rt.n,tiers:rt.tiers,status:'pending',drc:null,time:null,tokens:null,cost:null,timeSplit:null,diff});
   continue;
  }
  if(diff){
   // Difficulty boards only rank the D2 canonical baseline, split by per-board difficulty tier.
   const meta=s1TierMeta(diff),cell=s1TierCell(diff,r.solver_id);
   rows.push({
    id:r.solver_id,ident:s1Identity(r.solver_id),cohort:'D2',n:meta?meta.n:null,status:'compare',
    drc:cell?cell.drc:null,time:cell?cell.time:null,tokens:cell?cell.tokens:null,
    cost:cell?cell.cost:null,timeSplit:null,diff,metaTier:meta?meta.tier:null
   });
   continue;
  }
  const tokens=s1Num(r.api_tokens);
  const hg=s1HardGate(r.solver_id);
  rows.push({
   id:r.solver_id,ident:s1Identity(r.solver_id),cohort:'D2',n,status:'compare',
   // DRC pass = hard gate; only when its board count matches the adapted canonical cohort (fail closed otherwise).
   drc:(hg&&Number.isInteger(n)&&hg.n===n)?hg:null,
   time:s1Num(r.mean_route_time_s),tokens,
   cost:tokens===0?0:s1Num(r.api_cost_usd),timeSplit:r.time_split||null,diff:null
  });
 }
 if(diff)return rows;
 for(const r of (D.leaderboard.tracks.counterfactual?.rows||[])){
  if(!r.solver_id||r.degraded)continue;
  const reference=r.verification==='reference';
  const n=r.n_boards?.placeholder||r.n_boards?.value==null?null:r.n_boards.value;
  const tokens=s1Num(r.api_tokens);
  rows.push({
   id:r.solver_id,ident:s1Identity(r.solver_id),cohort:r.solver_id==='pcbroute'?'D4b':'D4',n,
   status:reference?'reference':'pilot',
   // Historical variant rows expose the hard-gate count as hard_gates; never fall back to raw DRC here.
   drc:s1DrcOf(r.repro_ref==='D4b'?r.joint_count:r.hard_gates,n),
   pilotRouted:r.repro_ref==='D4b'?r.time_split?.routed_n:null,
   time:s1Num(r.mean_route_time_s),tokens,
   cost:tokens===0?0:s1Num(r.api_cost_usd),timeSplit:r.time_split||null,diff:null
  });
 }
 return rows;
}
function s1OrderKey(r,view='overall'){
 const drc=r.drc?-(r.drc.rate):-1,n=r.drc?r.drc.n:0,time=r.time==null?Infinity:r.time,tok=r.tokens==null?Infinity:r.tokens;
 if(r.status==='compare'||r.status==='pilot'){
  const base=r.status==='compare'?0:1;
  if(view==='drc')return [base,drc,-n,time,tok];
  if(view==='time')return [base,time,drc,tok];
  if(view==='token')return [base,tok,drc,time];
  return [base,drc,time,tok];
 }
 if(r.status==='reference')return [2,drc];
 return [3,0];
}
function s1CmpKey(a,b){
 for(let i=0;i<Math.max(a.length,b.length);i++){
  const x=a[i]??-Infinity,y=b[i]??-Infinity;
  if(x!==y)return x-y;
 }
 return 0;
}
function s1GroupKey(r){
 if(s1Mode==='model'){
  // Open agents are split into their own group instead of inflating a vendor or "no model" group.
  if(r.status==='pending')return '__pending__';
  if(r.ident.vendor)return 'v:'+r.ident.vendor.id;
  return '__nomodel__';
 }
 return r.ident.github?'g:'+String(r.ident.github).toLowerCase():'__unassigned__';
}
function s1Groups(rows,view='overall'){
 const map=new Map();
 for(const r of rows){
  const key=s1GroupKey(r);
  if(!map.has(key))map.set(key,{key,rows:[]});
  map.get(key).rows.push(r);
 }
 const groups=Array.from(map.values());
 for(const g of groups){
  g.rows.sort((a,b)=>s1CmpKey(s1OrderKey(a,view),s1OrderKey(b,view)));
  g.sortKey=s1OrderKey(g.rows[0],view);
 }
 groups.sort((a,b)=>s1CmpKey(a.sortKey,b.sortKey));
 return groups;
}
function s1GroupMeta(g){
 const id=g.rows[0].ident;
 if(s1Mode==='model'){
  if(g.key==='__pending__')return {name:t('s1PendingGroup'),sub:t('s1PendingGroupSub'),logo:null,mark:'…'};
  if(id.vendor){
   const v=id.vendor;
   return {name:v.name,sub:id.model||'',logo:v.logo||null,mark:v.mark||null};
  }
  return {name:t('s1NoModel'),sub:t('s1NoModelSub'),logo:null,mark:null};
 }
 if(id.github){
  const a=S1_LOCAL_AVATARS[String(id.github).toLowerCase()];
  const name=id.display||id.github;
  return {name,sub:'@'+id.github,avatar:a?'assets/img/avatars/'+a+'.png':null,mark:String(name).slice(0,1).toUpperCase()};
 }
 return {name:t('s1NoContestant'),sub:t('s1UnassignedSub'),avatar:null,mark:null};
}
function s1GroupHead(g){
 const m=s1GroupMeta(g);
 const face=m.avatar?`<span class="s1-ava"><img src="${esc(m.avatar)}" width="34" height="34" alt="" loading="lazy"></span>`
  :m.logo?`<span class="s1-vlogo"><img src="${esc(m.logo)}" width="24" height="24" alt="" loading="lazy"></span>`
  :`<span class="s1-ava" aria-hidden="true">${esc(m.mark||'·')}</span>`;
 const count=`<span>${g.rows.length} ${esc(t(g.rows.length===1?'s1EntryOne':'s1EntriesUnit'))}</span>`;
 return `<div class="s1-ghead">${face}<div class="s1-gname"><b>${esc(m.name)}</b><small>${esc(m.sub||'—')}</small></div><span class="s1-gmeta">${count}</span></div>`;
}
function s1TimeSub(r){
 const ts=r.timeSplit;
 if(!ts||ts.all_n==null||ts.fail_n==null)return '';
 return `<small class="muted">${esc(t('s1TimeSub').replace('{all}',ts.all_n).replace('{fail}',ts.fail_n))}</small>`;
}
function s1Cells(r,cmpRank){
 const cmpNo=r.status==='compare'&&cmpRank?cmpRank.get(r.id):null;
 const rank=r.status==='compare'?`<span class="chip compare">${esc(t('s1CompareShort'))}${cmpNo?' #'+cmpNo:''}</span>`
  :r.status==='pending'?`<span class="chip pending">${esc(t('s1Pending'))}</span>`
  :r.status==='reference'?chip('reference')
  :`<span class="chip pilot">${esc(t('s1Pilot'))}</span>`;
 // In-house source label travels with the entry so it stays visible in both orderings.
 const ih=r.ident.inHouse?` <span class="chip reference s1-ih">${esc(t('s1InHouse'))}</span>`:'';
 let cs;
 if(r.cohort==='D2'){cs=r.diff?`${t('s1CohortD2')} · ${r.n!=null?r.n:'—'} ${t('s1BoardsUnit')}`:`${t('s1CohortD2')} · ${r.n!=null?r.n:'—'} ${t('s1BoardsUnit')}`;}
 else if(r.cohort==='S1'){cs=r.n!=null?`${t('s1CohortS1')} · ${r.n} ${t('heroTasksUnit')}`:t('s1CohortS1');}
 else{cs=`${t('legacyScopeShort')} · ${r.n!=null?r.n:'—'} ${t('s1VariantsUnit')}`;}
 const entry=`<div class="s1-entry"><div class="s1-entry-top"><b>${esc(t(r.id))}</b>${ih}</div><small class="s1-cohort-tag">${esc(cs)}</small></div>`;
 const title=`${rank} · ${esc(t(r.id))}${ih}`;
 const cohort=`<div class="s1-cohort"><small class="muted">${esc(cs)}</small></div>`;
 const pilotSub=r.cohort==='D4b'
  ?`<small class="muted">${esc(t('s1PilotJointPass'))} · ${esc(t('s1PilotRouted'))} ${r.pilotRouted==null||r.n==null?'—':r.pilotRouted+'/'+r.n}</small>`:'';
 const drc=r.drc
  ?`<div class="s1-drc"><div class="s1-drc-line"><b>${r.drc.pass}/${r.drc.n}</b>${r.cohort==='D4b'?'':`<small class="muted">${s1Pct(r.drc.rate)}</small>`}</div>${pilotSub}${bar(real(Math.round(r.drc.rate*1000)/10))}</div>`
  :`<span class="num s1-dash">—</span>`;
 const time=r.time!=null?`<div class="s1-time">${metric(mSec(r.time))}${s1TimeSub(r)}</div>`:'<span class="num s1-dash">—</span>';
 const tok=r.tokens!=null?`<div class="s1-tok">${metric(mTok(r.tokens))}${r.tokens===0?`<small class="muted">${esc(t('s1LocalRun'))}</small>`:''}</div>`:'<span class="num s1-dash">—</span>';
 const cost=r.cost!=null?`<div class="s1-cost">${metric(mUsd(r.cost))}${r.cost>0?`<small class="muted">${esc(t('offpeak'))}</small>`:''}</div>`:'<span class="num s1-dash">—</span>';
 return {rank,entry,title,cohort,drc,time,tok,cost};
}
function s1BoardHtml(view=s1BoardView){
 const v=S1_VIEWS.includes(view)?view:'overall';
 const rows=s1BuildRows(v);
 const cmpRank=new Map();
 rows.filter(r=>r.status==='compare').slice().sort((a,b)=>s1CmpKey(s1OrderKey(a,v),s1OrderKey(b,v))).forEach((r,i)=>cmpRank.set(r.id,i+1));
 const groups=s1Groups(rows,v);
 const head=['s1Rank','s1Entry','s1DrcCol','time','s1TokCol','s1CostCol'].map(k=>`<th scope="col">${esc(t(k))}</th>`).join('');
 const body=groups.map(g=>{
  const gh=`<tr class="s1-group"><th colspan="6" scope="rowgroup">${s1GroupHead(g)}</th></tr>`;
  return gh+g.rows.map(r=>{
   const c=s1Cells(r,cmpRank);
   return `<tr class="s1-row s1-st-${esc(r.status)}"><th scope="row">${c.rank}</th><td>${c.entry}</td><td class="s1-bar-cell">${c.drc}</td><td>${c.time}</td><td>${c.tok}</td><td>${c.cost}</td></tr>`;
  }).join('');
 }).join('');
 const cards=groups.map(g=>`<div class="s1-mgroup">${s1GroupHead(g)}${g.rows.map(r=>{
  const c=s1Cells(r,cmpRank);
  return `<article class="panel rankcard s1-card s1-st-${esc(r.status)}"><div class="row"><span>${c.title}</span>${c.cohort}</div><div class="s1-crow"><span>${esc(t('s1DrcCol'))}</span>${c.drc}</div><div class="s1-crow"><span>${esc(t('time'))}</span>${c.time}</div><div class="s1-crow"><span>${esc(t('s1TokCol'))}</span>${c.tok}</div><div class="s1-crow"><span>${esc(t('s1CostCol'))}</span>${c.cost}</div></article>`;
 }).join('')}</div>`).join('');
 return `<div class="tableWrap s1-tableWrap desktopRanks"><table class="s1-table s1-gdpx"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div><div class="mobileRanks s1-mcards">${cards}</div>`;
}
function s1Toggle(){
 const modeBtn=m=>`<button type="button" data-s1-mode="${m}" aria-pressed="${s1Mode===m}"><b>${esc(t('s1Mode'+(m==='human'?'Human':'Model')))}</b><small>${esc(t('s1Mode'+(m==='human'?'Human':'Model')+'Sub'))}</small></button>`;
 return `<div class="s1-toggle" role="group" ${label('s1ModeLabel')}>${modeBtn('human')}${modeBtn('model')}</div>`;
}
function s1Foot(){
 const prov=D.raw?.meta?.result_provenance||{};
 const d2jRaw=prov.d2_router_baseline?.reevaluated_judge_version||'—';
 const d2j=String(d2jRaw).replace(/^electrical-/,'');
 const d4j=prov.d4_signature_counterfactual?.reevaluated_judge_version||'—';
 const pj=D.raw?.llm_agent_pilot?.judge_version||'—';
 const cj=D.leaderboard.tracks.clean?.judge_version||'—';
 const d4p=d4j===pj?d4j:`${d4j} / ${pj}`;
 const td=s1TierData();
 const tj=td&&typeof td.judge==='string'&&td.judge?td.judge:'—';
 return esc(t('s1Footnote').replace('{d2j}',d2j).replace('{d4p}',d4p).replace('{cj}',cj).replace('{tj}',tj));
}
function s1ViewLabel(view){
 const v=S1_VIEWS.includes(view)?view:'overall';
 return t('s1Board'+v.charAt(0).toUpperCase()+v.slice(1));
}
function s1ViewDesc(view=s1BoardView){
 const v=S1_VIEWS.includes(view)?view:'overall';
 if(S1_DIFF_IDS.includes(v)){
  const meta=s1TierMeta(v),rt=s1RoutingTasks();
  return t('s1DiffNote')
   .replace('{name}',s1ViewLabel(v))
   .replace('{tier}',meta?s1TierName(meta.tier):'—')
   .replace('{n}',meta?String(meta.n):'—')
   .replace('{s1n}',rt.counts&&rt.counts[v]!=null?String(rt.counts[v]):'—');
 }
 return t(v==='overall'?'s1SortOverall':v==='drc'?'s1SortDrc':v==='time'?'s1SortTime':'s1SortToken');
}
function s1BoardTabs(){
 const btn=v=>`<button type="button" class="s1-vbtn" data-s1-view="${v}" aria-pressed="${s1BoardView===v}"><b>${esc(s1ViewLabel(v))}</b></button>`;
 const group=(labelKey,views)=>`<div class="s1-vgroup"><span class="cap">${esc(t(labelKey))}</span>${views.map(btn).join('')}</div>`;
 return `<div class="s1-viewbar" role="group" ${label('s1BoardsLabel')}>${group('s1ViewsMetric',['overall','drc','time','token'])}${group('s1ViewsDiff',S1_DIFF_IDS)}</div>`;
}
function s1Board(){
 const s1Strip=`<div class="s1-strip" data-fx="calm">
  <span class="s1-strip-item"><span class="chip measured">${esc(t('s1Badge'))}</span>${esc(t('s1StripDef'))}</span>
 </div>`;
 return `<section class="s1-board" id="s1" data-fx="calm" aria-label="${esc(t('s1Board'))}" data-i18n-attr="aria-label:s1Board">
 ${s1Strip}
 ${s1BoardTabs()}
 <p class="s1-viewdesc" id="s1ViewDesc">${esc(s1ViewDesc())}</p>
 <div id="s1Board">${s1BoardHtml()}</div>
 <div class="s1-foots">
  <p class="s1-note s1-footnote">${s1Foot()}</p>
  <p class="s1-note">${esc(t('s1StatusFoot'))}</p>
 </div>
 </section>`;
}
function matches(r){
 const s=solver(r.solver_id),q=filters.query.toLowerCase().trim();
 if(r.degraded||!s){
  if(filters.cats.size||filters.tags.size||q)return false;
  return !filters.tier||r.fab_tier===filters.tier;
 }
 const catOk=!filters.cats.size||filters.cats.has(s.category);
 const tagOk=!filters.tags.size||Array.from(filters.tags).every(tg=>(s.tags||[]).includes(tg));
 const tierOk=!filters.tier||r.fab_tier===filters.tier;
 const qOk=(t(s.name_key)+' '+s.id+' '+(s.tags||[]).join(' ')).toLowerCase().includes(q);
 return catOk&&tagOk&&tierOk&&qOk;
}
function canonical(){
 const keys=['rank','solver','category','tier','zero','drc','joint','trackLen','vias','cost','time','tokens','verify','reproduce'];
 const {sort,dir}=filters;
 const get=r=>[r.rank,r.solver_id?t(r.solver_id):null,r.s?.category?t(r.s.category):null,r.fab_tier,r.unconnected_zero?.value,r.drc_clean?.value,lower(r.joint_pass),r.mean_len_mm?.value,r.mean_vias?.value,r.mean_cost_usd?.value,r.mean_route_time_s?.value,r.api_tokens?.value,r.verification,r.repro_ref][sort];
 const cmpVal=(a,b)=>{
  const av=get(a),bv=get(b);
  const aNull=av==null||Number.isNaN(av),bNull=bv==null||Number.isNaN(bv);
  if(aNull&&bNull)return 0;
  if(aNull)return 1;
  if(bNull)return -1;
  return typeof av==='number'&&typeof bv==='number'
   ? dir*(av-bv||(sort===6?upper(a.joint_pass)-upper(b.joint_pass):0))
   : dir*String(av).localeCompare(String(bv));
 };
 const rs=ranked().filter(matches).sort((a,b)=>priority(a)-priority(b)||cmpVal(a,b));
 const headers=keys.map((k,i)=>`<button data-sort="${i}">${T(k)} ${sort===i?dir===1?'↑':'↓':''}</button>`);
 const fields=r=>{
  const repCmd=r.repro_ref?delivery(r.repro_ref)?.command:null;
  const verCell=r.joint_pass?.placeholder?chip('pending'):(r.verification?chip(r.verification):'<span class="num">—</span>');
  return [
   priority(r)===0?chip('reference'):(r.rank??'<span class="num">—</span>'),
   r.solver_id&&r.s?T(r.solver_id,'b'):'<b>—</b>',
   r.s?.category?chip(r.s.category)+solverTags(r.s):'<span class="num">—</span>',
   r.fab_tier?T(r.fab_tier):'<span class="num">—</span>',
   metric(r.unconnected_zero,'ratio'),
   metric(r.drc_clean,'ratio'),
   score(r),
   fmtLen(r.mean_len_mm),
   fmtVia(r.mean_vias),
   metric(r.mean_cost_usd,'dash'),
   metric(r.mean_route_time_s,'dash'),
   metric(r.api_tokens),
   verCell,
   repCmd?copy(repCmd):'—'
  ];
 };
 const mobile=rs.map(r=>{
  const a=fields(r);
  return `<article class="panel rankcard"><div class="row"><span>${a[0]} · ${a[1]}</span>${a[2]}</div>${T('joint','p')+a[6]}<dl>${[3,4,5,7,8,9,10,11,12,13].map(i=>T(keys[i],'dt')+'<dd>'+a[i]+'</dd>').join('')}</dl></article>`
 }).join('');
 return `<div class="row subhead"><h2>${T('canonical')} · ${T('samplesLabel')} = ${metric(D.meta.n_boards)}</h2>${raw('D2')}</div>${rs.length?table(headers,rs.map(fields),'desktopRanks')+`<div class="mobileRanks"><select id="mobileSort" ${label('rank')}>${keys.map((k,i)=>`<option value="${i}" ${sort===i?'selected':''}>${t(k)}</option>`).join('')}</select><button id="direction" ${label('rank')}>${dir===1?'↑':'↓'}</button>${mobile}</div>`:T('none','p','empty')}${T('rankNote','p')}`
}
function failureNoteKey(id,clean){
 if(id==='physics_oracle')return 'reasonOracle';
 if(id==='naive_unadapted')return 'reasonNaive';
 if(id==='freerouting')return clean?'reasonFrClean':'reasonFrHist';
 if(id==='pcbroute')return 'reasonD4b';
 return 'reasonKct';
}
function counter(clean){
 const track=clean?D.leaderboard.tracks.clean:D.leaderboard.tracks.counterfactual;
 const variants=track.variants||D.variants;
 const rs=track.rows.filter(matches);
 const cohortOk=clean?Boolean(track.cohort_valid):(D.meta.n_variants?.value!=null&&variants.length===D.meta.n_variants.value&&variants.every(v=>Boolean(v.id)));
 const header=`<div class="row subhead"><h2>${T('parent')} × ${metric(D.meta.n_parent)} · ${T('samplesLabel')} = ${cohortOk?metric(D.meta.n_variants):'<span class="num">—</span>'}${clean?'':' '+`<span class="chip reference">${T('legacyScopeShort')}</span>`}</h2>${raw(clean?'D4c':'D4')}</div>${T(clean?'cleanNote':'cfNote','p')}`;
 if(!rs.length)return header+`<div class="panel empty-card">${T('none','p')}<button class="btn ghost" type="button" data-reset-inline="1">${T('reset')}</button></div>`;
 const cell=(r,v)=>{
  if(!r.solver_id||r.degraded||!v.id)return '<span class="heat" data-heat="transparent">—</span>';
  const m=v.cells?.[r.solver_id];
  const empty=!m||m.placeholder||m.value==null;
  const tip=m?.failed_rules?.length?` title="${esc(m.failed_rules.join(', '))}"`:'';
  const rawJson=delivery(r.repro_ref)?.raw_json;
  const href=rawJson?cfg.REPO_URL+'/blob/'+D.meta.commit+'/'+rawJson:null;
  const hCls=empty?'heat-empty':m.value===0?'heat-fail':m.value===100?'heat-pass':'heat-mid';
  const heat=`class="heat ${hCls}"${tip}`;
  const label=empty?'—':(m.value===100?'✓ ':m.value===0?'✕ ':'')+T(m.value?'pass':'fail');
  return href?`<a href="${href}"${externalAttrs(href)} ${heat}>${label}</a>`:`<span ${heat}>${label}</span>`
 };
 const th=r=>!r.solver_id||r.degraded?'<b>—</b>':(r.repro_ref==='D4b'?T('pilot')+' · DeepSeek':T(r.solver_id)+(r.verification==='reference'?' '+chip('reference'):''));
 const vtitle=v=>{
  const tierPart=v.fab_tier?T(v.fab_tier):'<span class="num">—</span>';
  if(!v.id)return `<b class="mono">—</b> · ${tierPart}`;
  const pPart=Object.hasOwn(window.OPB_zh||{},v.perturbation_key)?T(v.perturbation_key):esc(v.perturbation_key);
  return `<b class="mono">${esc(v.id)}</b> · ${pPart} · ${tierPart}`;
 };
 const legend=`<div class="legend">${chip('fail')} / ${chip('pass')} · ${T('joint')}</div>`;
 const metricRows=rs.map(r=>{
  const s=solver(r.solver_id);
  const rawM=r.raw_drc||r.drc_clean,hardM=r.hard_gates||r.drc_clean;
  const reasonOk=Boolean(!r.degraded&&r.solver_id&&rawM?.value!=null&&hardM?.value!=null&&r.joint_count?.value!=null&&(r.repro_ref!=='D4b'||r.time_split?.routed_n!=null));
  return [
   th(r),
   s?.category?chip(s.category)+solverTags(s):'<span class="num">—</span>',
   metric(r.unconnected_zero,'ratio'),
   metric(rawM,'ratio'),
   metric(hardM,'ratio'),
   metric(r.joint_count,'ratio'),
   fmtLen(r.mean_len_mm),
   fmtVia(r.mean_vias),
   metric(r.mean_cost_usd,'dash'),
   fmtTime(r),
   reasonOk?T(failureNoteKey(r.solver_id,clean)):'<span class="num">—</span>'
  ];
 });
 const cardHtml=r=>{
  const rawJson=delivery(r.repro_ref)?.raw_json;
  const href=rawJson?`${cfg.REPO_URL}/blob/${D.meta.commit}/${rawJson}`:'#';
  const d4bEf=r.repro_ref==='D4b'?D.efdp.per_solver.find(x=>x.track==='D4b'&&x.solver_id===r.solver_id):null;
  const hasD4bEf=Boolean(d4bEf?.rate&&(d4bEf.rate.value!=null||d4bEf.rate.lo!=null));
  const reRow=!clean?D?.comparison?.rows?.find(x=>x.solver_id===r.solver_id):null;
  const reText=reRow&&typeof reRow.reeval_joint_text==='string'&&reRow.reeval_joint_text?` · ${esc(t('colReeval'))} ${esc(reRow.reeval_joint_text)}`:'';
  return `<a class="panel" href="${href}" target="_blank" rel="noopener noreferrer"><div>${th(r)}</div><strong>${metric(r.joint_count,'ratio')}</strong>${score(r)}${clean&&r.hard_gates?`<small class="muted">${T('hardCount')} ${metric(r.hard_gates,'ratio')} · EFDP ${metric(r.efdp_rate)}</small>`:''}${!clean&&r.repro_ref!=='D4b'?`<small class="muted">${T('legacyScopeShort')}${reText}</small>`:''}${r.repro_ref==='D4b'?`<small class="muted">${metric(D.meta.api_tokens_spent)} ${esc(t('s1TokUnit'))} · ${metric(D.meta.api_cost_offpeak_usd)} · EFDP ${metric(d4bEf?.rate)}${hasD4bEf?` (${T('pilotEfdpBadge')}${reText})`:''}</small>`:''}</a>`;
 };
 return header+
  `<div class="grid four cards summaries${clean?' clean':''}">${rs.map(cardHtml).join('')}</div>`+
  `<div class="row subhead"><h3>${T('stdMetrics')}</h3></div>`+
  table(['solver','category','zero','rawDrc','hardCount','joint','trackLen','vias','cost','time','failureReason'].map(k=>T(k)),metricRows,'metricsTable')+
  `<div class="row subhead"><h3>${T('variantMatrix')}</h3></div>`+
  table([T('variant'),...rs.map(th)],variants.map(v=>[vtitle(v),...rs.map(r=>cell(r,v))]),'desktopRanks cf').replace('</thead>',`<tr><td colspan="${rs.length+1}">${legend}</td></tr></thead>`)+
  `<div class="mobileRanks">${legend}${variants.map(v=>`<article class="panel rankcard"><h3>${vtitle(v)}</h3>${rs.map(r=>`<div class="row">${th(r)+cell(r,v)}</div>`).join('')}</article>`).join('')}</div>`+
  `<div class="panel callout-note"><b>${T('frExplainH')}</b><p>${T('frExplain')}</p><b>${T('zeroViaH')}</b><p>${T('zeroViaExplain')}</p></div>`+
  T('cfMethod','p')+(rs.some(r=>r.repro_ref==='D4b')?pilotCaption()+raw('D4b'):'')+
  `<div class="row subhead"><h3>${T('splitCompare')}</h3>${raw('D4c')}</div>${baselineSplit()}`
}
function sampleSummary(tab){
 if(tab==='canonical')return `${T('samplesLabel')} ${metric(D.meta.n_boards)}`;
 const track=D.leaderboard.tracks[tab];
 const variants=track?.variants||D.variants||[];
 const ok=tab==='clean'?Boolean(track?.cohort_valid):(D.meta.n_variants?.value!=null&&variants.length===D.meta.n_variants.value&&variants.every(v=>Boolean(v.id)));
 const n=ok?metric(D.meta.n_variants):'<span class="num">—</span>';
 return `${T('variantSamplesLabel')} ${n} · ${T('parent')} ${metric(D.meta.n_parent)}`;
}
function updateRanks(){
 const key=location.hash.slice(1);
 const tab=Object.hasOwn(D.leaderboard.tracks,key)?key:'canonical';
 const cf=tab!=='canonical';
 $$('.tabs a').forEach(a=>a.setAttribute('aria-current',a.hash==='#'+tab?'page':'false'));
 if($('#metaSamples'))$('#metaSamples').innerHTML=sampleSummary(tab);
 $('#budgetLabel').textContent=cf?t('counterfactual'):t('canonical');$('#budget').innerHTML=metric(D.meta[cf?'cf_budget_s':'budget_s']);
 $('#ranked').innerHTML=cf?counter(tab==='clean'):canonical();
 $$('[data-sort]').forEach(x=>{if(+x.dataset.sort===filters.sort)x.parentElement.setAttribute('aria-sort',filters.dir===1?'ascending':'descending')});
 enhance($('#ranked'));
}
function initRanks(){
 $$('[data-s1-view]').forEach(b=>b.onclick=()=>{
  const v=b.dataset.s1View;
  if(!S1_VIEWS.includes(v)||v===s1BoardView)return;
  s1BoardView=v;
  $$('[data-s1-view]').forEach(x=>x.setAttribute('aria-pressed',String(x.dataset.s1View===s1BoardView)));
  const host=$('#s1Board');
  if(host){host.innerHTML=s1BoardHtml();enhance(host)}
  const desc=$('#s1ViewDesc');if(desc)desc.textContent=s1ViewDesc();
  const cur=$('[data-s1-view="'+s1BoardView+'"]');
  if(cur&&typeof cur.focus==='function')cur.focus({preventScroll:true});
 });
 $$('[data-s1-mode]').forEach(b=>b.onclick=()=>{
  const m=b.dataset.s1Mode;
  if(!S1_MODES.includes(m)||m===s1Mode)return;
  s1Mode=m;
  $$('[data-s1-mode]').forEach(x=>x.setAttribute('aria-pressed',String(x.dataset.s1Mode===s1Mode)));
  const host=$('#s1Board');
  if(host){host.innerHTML=s1BoardHtml();enhance(host)}
  const cur=$('[data-s1-mode="'+s1Mode+'"]');
  if(cur&&typeof cur.focus==='function')cur.focus({preventScroll:true});
 });
 $('#query').oninput=e=>{filters.query=e.target.value;updateRanks()};
 $('#tiers').onchange=e=>{filters.tier=e.target.value;updateRanks()};
 $('.filters').onclick=e=>{
  let b=e.target.closest('button');if(!b)return;
  if(b.id==='reset'){Object.assign(filters,{cats:new Set(),tags:new Set(),tier:'',query:'',sort:0,dir:1});$('#query').value=$('#tiers').value=''}
  else if(b.dataset.cat){const k=b.dataset.cat;filters.cats.has(k)?filters.cats.delete(k):filters.cats.add(k)}
  else if(b.dataset.tag){const k=b.dataset.tag;filters.tags.has(k)?filters.tags.delete(k):filters.tags.add(k)}
  $$('[data-cat]').forEach(x=>x.setAttribute('aria-pressed',filters.cats.has(x.dataset.cat)));
  $$('[data-tag]').forEach(x=>x.setAttribute('aria-pressed',filters.tags.has(x.dataset.tag)));
  updateRanks()
 };
 $('#ranked').onclick=e=>{
  if(e.target.closest('[data-reset-inline]')){$('#reset')?.click();return}
  const b=e.target.closest('[data-sort],#direction');if(!b)return;
  const i=+(b.dataset.sort??filters.sort);
  filters.dir=filters.sort===i?-filters.dir:[4,5,6,7,8,9,10,11].includes(i)?-1:1;filters.sort=i;
  updateRanks();$(b.id?'#direction':'[data-sort="'+i+'"]').focus({preventScroll:true})
 };
 $('#ranked').onchange=e=>{if(e.target.id==='mobileSort'){filters.sort=+e.target.value;filters.dir=1;updateRanks();$('#mobileSort').focus()}};
 updateRanks()
}
