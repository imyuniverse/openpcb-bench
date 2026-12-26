#!/usr/bin/env node
/**
 * Automated missing-field fail-closed, 594-case field-mutation matrix,
 * P1-1/P1-2/P1-3 UI fault-injection assertions, 613-leaf baseline parity,
 * rounding, Wilson CI, and copy hygiene test suite for docs/.
 *
 * Run from repo root:
 *   node tests/test_docs_fail_closed.mjs
 */
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { isDeepStrictEqual } from 'node:util';
import vm from 'node:vm';

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), '..');
const readDoc = rel => fs.readFileSync(path.join(ROOT, rel), 'utf8');

const CONFIG_JS = readDoc('docs/config.js');
const ZH_JS = readDoc('docs/assets/i18n/zh.js');
const EN_JS = readDoc('docs/assets/i18n/en.js');
const I18N_JS = readDoc('docs/assets/js/i18n.js');
const COUNT_UP_JS = readDoc('docs/assets/js/count-up.js');
const DATA_JS = readDoc('docs/assets/js/data.js');
const TABLE_JS = readDoc('docs/assets/js/table.js');
const CHALLENGES_JS = readDoc('docs/assets/js/challenges.js');
const BOARD_VIEW_JS = readDoc('docs/assets/js/board-view.js');
const BG_PCB_JS = readDoc('docs/assets/js/bg-pcb.js');
const APP_JS = readDoc('docs/assets/js/app.js');

const RAW_DATA = JSON.parse(readDoc('docs/data.json'));
const RAW_BOARDS = JSON.parse(readDoc('docs/data/boards.json'));
const RAW_RT = JSON.parse(readDoc('docs/data/routing-tasks.json'));

function loadAdapterRuntime() {
  const ctx = {
    window: {},
    document: { body: { dataset: { page: 'leaderboard' } } },
    matchMedia: () => ({ matches: true }),
    t: k => k,
    chip: k => `[${k}]`,
    $$: () => [],
  };
  vm.createContext(ctx);
  vm.runInContext(ZH_JS, ctx);
  vm.runInContext(EN_JS, ctx);
  ctx.OPB_zh = ctx.window.OPB_zh;
  ctx.OPB_en = ctx.window.OPB_en;
  vm.runInContext(COUNT_UP_JS, ctx);
  vm.runInContext(DATA_JS, ctx);
  return ctx;
}

/**
 * Loads the full rendering runtime (i18n + count-up + data + table + challenges + board-view + app helpers)
 * without triggering loadSite() network fetch, allowing deterministic HTML rendering checks under fault injection.
 */
function loadRenderRuntime(lang = 'zh', pageName = 'leaderboard') {
  const warnings = [];
  const ctx = {
    window: {},
    console: {
      log: () => {},
      warn: (...args) => warnings.push(args.join(' ')),
      error: (...args) => { throw new Error('Console error: ' + args.join(' ')); },
    },
    location: { search: `?lang=${lang}`, hash: '', href: `http://127.0.0.1/${pageName}.html?lang=${lang}` },
    localStorage: { getItem: () => null, setItem: () => {} },
    history: { replaceState: () => {} },
    URL,
    URLSearchParams,
    matchMedia: () => ({ matches: true }),
    addEventListener: () => {},
    requestAnimationFrame: () => {},
    setTimeout: () => {},
    clearTimeout: () => {},
    IntersectionObserver: class { observe() {} unobserve() {} disconnect() {} },
    CustomEvent: class { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
    document: {
      documentElement: { lang: 'zh-CN' },
      title: '',
      hidden: false,
      body: {
        dataset: { page: pageName },
        classList: { remove: () => {}, toggle: () => {}, contains: () => false, add: () => {} },
      },
      head: { append: () => {} },
      addEventListener: () => {},
      dispatchEvent: () => {},
      getElementById: () => null,
      querySelector: () => ({ content: '', innerHTML: '', textContent: '', hidden: true, setAttribute: () => {}, focus: () => {}, inert: false }),
      querySelectorAll: () => [],
    },
  };
  vm.createContext(ctx);
  vm.runInContext(CONFIG_JS, ctx);
  ctx.OPB_CONFIG = ctx.window.OPB_CONFIG;
  vm.runInContext(ZH_JS, ctx);
  vm.runInContext(EN_JS, ctx);
  ctx.OPB_zh = ctx.window.OPB_zh;
  ctx.OPB_en = ctx.window.OPB_en;
  vm.runInContext(I18N_JS, ctx);
  vm.runInContext(COUNT_UP_JS, ctx);
  vm.runInContext(DATA_JS, ctx);
  vm.runInContext(TABLE_JS, ctx);
  vm.runInContext(CHALLENGES_JS, ctx);
  vm.runInContext(BOARD_VIEW_JS, ctx);
  vm.runInContext(BG_PCB_JS, ctx);
  // Strip trailing loadSite() auto-invocation from app.js so we can inject synthetic D directly.
  const appWithoutBoot = APP_JS.replace(/loadSite\(\)\.then\([\s\S]*$/, '');
  vm.runInContext(appWithoutBoot + '\nthis.__setD = v => { D = v; }; this.__ranked = () => ranked();', ctx);
  ctx.__warnings = warnings;
  return ctx;
}

const clone = x => JSON.parse(JSON.stringify(x));
const runtime = loadAdapterRuntime();

function build(rawObj, boardsObj = RAW_BOARDS) {
  const site = runtime.adaptFromDataJson(rawObj);
  if (boardsObj) runtime.enrichLeaderboardFromBoards(site, boardsObj);
  return site;
}

function buildFullSnapshot(rawObj, boardsObj = RAW_BOARDS) {
  const site = runtime.adaptFromDataJson(rawObj);
  runtime.enrichLeaderboardFromBoards(site, boardsObj);
  const synced = runtime.syncBoards(rawObj, boardsObj);
  delete site.raw;
  site.boards = synced.map(b => [b.id, b.stats, b.v030_reeval]);
  return JSON.parse(JSON.stringify(site));
}

function collectNumericLeaves(v, prefix = '', out = {}) {
  if (typeof v === 'number') out[prefix] = v;
  else if (typeof v === 'object' && v !== null) {
    for (const k of Object.keys(v)) collectNumericLeaves(v[k], `${prefix}.${k}`, out);
  }
  return out;
}

const base = build(clone(RAW_DATA), clone(RAW_BOARDS));
const fullBase = buildFullSnapshot(clone(RAW_DATA), clone(RAW_BOARDS));
const findRow = (site, track, id) => site.leaderboard.tracks[track].rows.find(r => r.solver_id === id);
const findEfdp = (site, track, id) => site.efdp.per_solver.find(r => r.track === track && r.solver_id === id);

let passed = 0;
function test(name, fn) {
  fn();
  passed++;
  console.log(`[PASS] ${name}`);
}

// 1. Baseline integrity, 613 numeric leaves, & single-pass unified rounding verification
test('Baseline intact 613 numeric leaves and single-pass unified rounding', () => {
  const leaves = collectNumericLeaves(fullBase);
  const sortedEntries = Object.keys(leaves).sort().map(k => [k, leaves[k]]);
  assert.equal(sortedEntries.length, 613, 'Intact adapted snapshot must contain exactly 613 numeric leaves');
  const leavesSha256 = crypto.createHash('sha256').update(JSON.stringify(sortedEntries)).digest('hex');
  assert.equal(
    leavesSha256,
    '97404c350089266e18cae94f8abf35133865887f08b00ba4b8f2e5d9c11863e6',
    'All 613 numeric leaf paths and values must match 36da74b verbatim (0 diffs)'
  );

  const frD2 = findRow(base, 'canonical', 'freerouting');
  const kctD2 = findRow(base, 'canonical', 'kct_negotiated');
  assert.equal(frD2.unconnected_zero.value, 7);
  assert.equal(frD2.drc_clean.value, 2);
  assert.equal(runtime.metric(frD2.mean_route_time_s, 'dash'), '<span class="num">4.07 s</span>');
  assert.equal(kctD2.unconnected_zero.value, 1);
  assert.equal(kctD2.drc_clean.value, 0);
  assert.equal(runtime.metric(kctD2.mean_route_time_s, 'dash'), '<span class="num">21.80 s</span>');

  const d4b = findRow(base, 'counterfactual', 'pcbroute');
  assert.equal(d4b.unconnected_zero.value, 3);
  assert.equal(d4b.raw_drc.value, 3);
  assert.equal(d4b.hard_gates.value, 3);
  assert.equal(d4b.joint_count.value, 1);
  assert.equal(runtime.metric(d4b.mean_route_time_s, 'dash'), '<span class="num">29.72 s</span>');
  assert.equal(Number(d4b.time_split.routed_mean_s).toFixed(2), '8.31');
  assert.equal(d4b.time_split.all_n, 5);
  assert.equal(d4b.time_split.fail_n, 2);
  assert.equal(d4b.time_split.routed_n, 3);
  assert.equal(Number(d4b.mean_len_mm.value).toFixed(1), '205.4');
  assert.equal(d4b.mean_vias.value, 0);
  assert.equal(runtime.metric(base.meta.api_cost_offpeak_usd), '<span class="num">$0.031</span>');

  const frD4 = findRow(base, 'counterfactual', 'freerouting');
  assert.equal(frD4.unconnected_zero.value, 5);
  assert.equal(Number(frD4.mean_len_mm.value).toFixed(1), '118.5');
  assert.equal(frD4.mean_vias.value, 4);
  assert.equal(runtime.metric(frD4.mean_cost_usd, 'dash'), '<span class="num">$13.71</span>');

  const kctClean = findRow(base, 'clean', 'kct_negotiated');
  assert.equal(kctClean.unconnected_zero.value, null);
  assert.equal(runtime.metric(kctClean.unconnected_zero, 'ratio'), '<span class="num">—</span>');
  assert.equal(kctClean.raw_drc.value, 0);
  assert.equal(kctClean.hard_gates.value, 0);
  assert.equal(kctClean.joint_count.value, 0);

  // Wilson 95% CIs
  assert.equal(findEfdp(base, 'D2', 'freerouting').wilson, null);
  assert.deepEqual({ ...findEfdp(base, 'D4', 'physics_oracle').wilson }, { lo: 0, hi: 43.4 });
  assert.deepEqual({ ...findEfdp(base, 'D4', 'freerouting').wilson }, { lo: 23.1, hi: 88.2 });
  assert.deepEqual({ ...findEfdp(base, 'D4', 'naive_unadapted').wilson }, { lo: 37.6, hi: 96.4 });
  const wD4b = { ...findEfdp(base, 'D4b', 'pcbroute').wilson };
  assert.deepEqual(wD4b, { lo: 20.8, hi: 93.9 });
  assert.equal(Math.round((wD4b.hi - wD4b.lo) * 10) / 10, 73.1);
});

// 2. P1 Original Counterexample 1: deleting/nulling/wrong-typing CF1 openpcb_evaluated
test('P1 Counterexample 1: missing/invalid CF1.openpcb_evaluated fails closed (not 2/5)', () => {
  for (const mode of ['delete', 'null', 'string']) {
    const raw = clone(RAW_DATA);
    const cf1 = raw.llm_agent_pilot.scenarios[1];
    if (mode === 'delete') delete cf1.openpcb_evaluated;
    else if (mode === 'null') cf1.openpcb_evaluated = null;
    else cf1.openpcb_evaluated = 'true';

    const s = build(raw);
    const row = findRow(s, 'counterfactual', 'pcbroute');
    assert.equal(row.unconnected_zero.value, null, `mode=${mode} must yield null, not 2`);
    assert.equal(runtime.metric(row.unconnected_zero, 'ratio'), '<span class="num">—</span>');
    // Unrelated metrics stay unchanged
    assert.equal(row.raw_drc.value, 3);
    assert.equal(row.hard_gates.value, 3);
    assert.equal(row.joint_count.value, 1);
    assert.equal(row.time_split.routed_n, 3);
    assert.equal(Number(row.time_split.routed_mean_s).toFixed(2), '8.31');
    assert.equal(runtime.metric(row.mean_route_time_s, 'dash'), '<span class="num">29.72 s</span>');
    assert.equal(Number(row.mean_len_mm.value).toFixed(1), '205.4');
    assert.equal(row.mean_vias.value, 0);
  }
});

// 3. P1 Original Counterexample 2: deleting/nulling/wrong-typing CF1 status
test('P1 Counterexample 2: missing/invalid CF1.status fails closed (not 2 routed / 7.2 s)', () => {
  for (const mode of ['delete', 'null', 'empty', 'number']) {
    const raw = clone(RAW_DATA);
    const cf1 = raw.llm_agent_pilot.scenarios[1];
    if (mode === 'delete') delete cf1.status;
    else if (mode === 'null') cf1.status = null;
    else if (mode === 'empty') cf1.status = '';
    else cf1.status = 123;

    const s = build(raw);
    const row = findRow(s, 'counterfactual', 'pcbroute');
    assert.equal(row.time_split.routed_n, null, `mode=${mode}: routed_n must be null, not 2`);
    assert.equal(row.time_split.fail_n, null, `mode=${mode}: fail_n must be null`);
    assert.equal(row.time_split.routed_mean_s, null, `mode=${mode}: routed_mean_s must be null, not 7.2`);
    assert.equal(row.mean_len_mm.value, null, `mode=${mode}: mean_len_mm must be null`);
    assert.equal(row.mean_vias.value, null, `mode=${mode}: mean_vias must be null`);
    // Unrelated metrics stay unchanged
    assert.equal(runtime.metric(row.mean_route_time_s, 'dash'), '<span class="num">29.72 s</span>');
    assert.equal(row.unconnected_zero.value, 3);
    assert.equal(row.joint_count.value, 1);
    assert.equal(row.raw_drc.value, 3);
    assert.equal(row.hard_gates.value, 3);
  }
});

// 4. D4b per-scenario numeric/boolean fields & independent routed timing preservation (P1-2c)
test('D4b per-scenario fields: independent routed timing when planning-fail time missing', () => {
  // drc_unconnected missing on evaluated CF1
  {
    const raw = clone(RAW_DATA);
    delete raw.llm_agent_pilot.scenarios[1].drc_unconnected;
    const row = findRow(build(raw), 'counterfactual', 'pcbroute');
    assert.equal(row.unconnected_zero.value, null);
    assert.equal(row.raw_drc.value, 3);
  }
  // container_wall_s missing on CF0 (plan fail) -> total 5-run mean null, 3-routed mean 8.31 s PRESERVED!
  {
    const raw = clone(RAW_DATA);
    delete raw.llm_agent_pilot.scenarios[0].container_wall_s;
    const row = findRow(build(raw), 'counterfactual', 'pcbroute');
    assert.equal(row.mean_route_time_s.value, null);
    assert.equal(row.time_split.routed_n, 3);
    assert.equal(row.time_split.fail_n, 2);
    assert.equal(Number(row.time_split.routed_mean_s).toFixed(2), '8.31');
    assert.equal(Number(row.mean_len_mm.value).toFixed(1), '205.4');
  }
  // container_wall_s missing on CF2 (routed) -> both total & routed_mean_s fail closed, status counts stay 5/2/3
  {
    const raw = clone(RAW_DATA);
    raw.llm_agent_pilot.scenarios[2].container_wall_s = '5.996';
    const row = findRow(build(raw), 'counterfactual', 'pcbroute');
    assert.equal(row.mean_route_time_s.value, null);
    assert.equal(row.time_split.routed_mean_s, null);
    assert.equal(row.time_split.routed_n, 3);
    assert.equal(row.time_split.fail_n, 2);
  }
  // wirelength_mm missing on CF1 -> only mean_len_mm null, mean_vias stays 0
  {
    const raw = clone(RAW_DATA);
    delete raw.llm_agent_pilot.scenarios[1].wirelength_mm;
    const row = findRow(build(raw), 'counterfactual', 'pcbroute');
    assert.equal(row.mean_len_mm.value, null);
    assert.equal(row.mean_vias.value, 0);
  }
  // via_count wrong type on CF2 -> only mean_vias null, mean_len_mm stays 205.4
  {
    const raw = clone(RAW_DATA);
    raw.llm_agent_pilot.scenarios[2].via_count = '0';
    const row = findRow(build(raw), 'counterfactual', 'pcbroute');
    assert.equal(row.mean_vias.value, null);
    assert.equal(Number(row.mean_len_mm.value).toFixed(1), '205.4');
  }
  // kicad_raw_drc_passed missing -> only raw_drc null, hard_gates stays 3
  {
    const raw = clone(RAW_DATA);
    delete raw.llm_agent_pilot.scenarios[1].kicad_raw_drc_passed;
    const row = findRow(build(raw), 'counterfactual', 'pcbroute');
    assert.equal(row.raw_drc.value, null);
    assert.equal(row.hard_gates.value, 3);
  }
  // drc_passed wrong type -> only hard_gates null, raw_drc stays 3
  {
    const raw = clone(RAW_DATA);
    raw.llm_agent_pilot.scenarios[1].drc_passed = 'true';
    const row = findRow(build(raw), 'counterfactual', 'pcbroute');
    assert.equal(row.hard_gates.value, null);
    assert.equal(row.raw_drc.value, 3);
  }
});

// 5. D2 Canonical fields fail-closed (no rate->count back-derivation, no hardcoding kct)
test('D2 canonical fields fail closed without back-derivation', () => {
  {
    const raw = clone(RAW_DATA);
    delete raw.leaderboard_canonical[0].zero_unconn_count;
    const fr = findRow(build(raw), 'canonical', 'freerouting');
    assert.equal(fr.unconnected_zero.value, null);
    assert.equal(fr.drc_clean.value, 2);
  }
  {
    const raw = clone(RAW_DATA);
    delete raw.leaderboard_canonical[0].drc_clean_count;
    const fr = findRow(build(raw), 'canonical', 'freerouting');
    assert.equal(fr.drc_clean.value, null);
    assert.equal(fr.unconnected_zero.value, 7);
  }
  {
    const raw = clone(RAW_DATA);
    delete raw.leaderboard_canonical[0].hard_gate_pass_count;
    const ef = findEfdp(build(raw), 'D2', 'freerouting');
    assert.equal(ef.hard_gates_passed.value, null);
    assert.equal(ef.rate.value, null);
    assert.equal(ef.rate.lo, null);
    assert.equal(ef.wilson, null);
  }
  {
    const raw = clone(RAW_DATA);
    delete raw.leaderboard_canonical[1].hard_gate_pass_count;
    const ef = findEfdp(build(raw), 'D2', 'kct_negotiated');
    assert.equal(ef.hard_gates_passed.value, null);
    assert.equal(runtime.metric(ef.rate), '<span class="num">—</span>');
  }
  {
    const raw = clone(RAW_DATA);
    raw.leaderboard_canonical[0].mean_latency_s = null;
    assert.equal(findRow(build(raw), 'canonical', 'freerouting').mean_route_time_s.value, null);
  }
});

// 6. D4-v0.3 clean baseline fields fail-closed independently
test('D4-v0.3 clean baseline fields fail closed independently (kct never becomes 5/5)', () => {
  {
    const raw = clone(RAW_DATA);
    for (const sc of raw.signature_v030_clean_baseline.scenarios) delete sc.kct.failed_rules;
    const kct = findRow(build(raw), 'clean', 'kct_negotiated');
    assert.equal(kct.unconnected_zero.value, null);
    assert.equal(kct.raw_drc.value, 0);
  }
  {
    const raw = clone(RAW_DATA);
    delete raw.signature_v030_clean_baseline.solvers['physics_oracle_reference'].joint_pass_definite;
    const o = findRow(build(raw), 'clean', 'physics_oracle');
    assert.equal(o.joint_count.value, null);
    assert.equal(o.joint_pass.value, null);
    assert.equal(o.raw_drc.value, 5);
    assert.equal(o.hard_gates.value, 5);
  }
  {
    const raw = clone(RAW_DATA);
    delete raw.signature_v030_clean_baseline.solvers['naive_unadapted'].meta_audit_efdp.efdp_failures_n;
    const ef = findEfdp(build(raw), 'D4c', 'naive_unadapted');
    assert.equal(ef.efdp_failures.value, null);
    assert.equal(ef.rate.value, null);
    assert.equal(ef.wilson, null);
    assert.equal(runtime.metric(ef.rate), '<span class="num">—</span>');
  }
  {
    const raw = clone(RAW_DATA);
    raw.signature_v030_clean_baseline.scenarios[0].oracle.joint_passed = 'false';
    const cell = build(raw).leaderboard.tracks.clean.variants[0].cells.physics_oracle;
    assert.equal(cell.value, null);
  }
  {
    const raw = clone(RAW_DATA);
    delete raw.signature_v030_clean_baseline.scenarios[2].oracle.estimated_cost_usd;
    const o = findRow(build(raw), 'clean', 'physics_oracle');
    assert.equal(o.mean_cost_usd.value, null);
    assert.equal(o.joint_count.value, 5);
  }
});

// 7. Historical D4 + boards.json enrichment fail-closed (no shrinking denominator to 4/4)
test('Historical D4 & boards.json enrichment fail closed without shrinking denominator', () => {
  {
    const boards = clone(RAW_BOARDS);
    const target = boards.find(b => b.id === 'CF1-freerouting');
    delete target.stats.unconnected;
    const fr = findRow(build(clone(RAW_DATA), boards), 'counterfactual', 'freerouting');
    assert.equal(fr.unconnected_zero.value, null);
    assert.equal(Number(fr.mean_len_mm.value).toFixed(1), '118.5');
    assert.equal(fr.mean_vias.value, 4);
  }
  {
    const boards = clone(RAW_BOARDS);
    boards.find(b => b.id === 'CF2-freerouting').stats.track_len_mm.value = null;
    const fr = findRow(build(clone(RAW_DATA), boards), 'counterfactual', 'freerouting');
    assert.equal(fr.mean_len_mm.value, null);
    assert.equal(fr.unconnected_zero.value, 5);
    assert.equal(fr.mean_vias.value, 4);
  }
  {
    const raw = clone(RAW_DATA);
    delete raw.leaderboard_signature[1].efdp_audit_counts;
    const ef = findEfdp(build(raw), 'D4', 'freerouting');
    assert.equal(ef.hard_gates_passed.value, null);
    assert.equal(ef.efdp_failures.value, null);
    assert.equal(ef.rate.value, null);
    assert.equal(ef.wilson, null);
  }
});

// 8. Judge validation, funnel, human oracles, reevaluation flips, meta token totals
test('Judge validation, funnel, human oracles, reeval flips, and meta token totals fail closed', () => {
  const raw = clone(RAW_DATA);
  delete raw.judge_validation.mutations_detected;
  delete raw.data_funnel.funnels.open_schematics.dsn_routable_ready;
  delete raw.human_oracles.admitted_human_oracles[0].lt135_angle_violations;
  delete raw.v0_3_0_historical_reevaluation.d2_router_ceiling.main_leaderboard_score_flips;
  delete raw.llm_agent_pilot.token_and_cost_totals.total_tokens;
  const s = build(raw);
  assert.equal(s.efdp.judge_checks[1].passed.value, null);
  assert.equal(s.efdp.judge_checks[0].passed.value, 4);
  assert.equal(s.funnel.datasets[0].dsn_ready.value, null);
  assert.equal(s.funnel.datasets[0].kicad_load.value, 36);
  assert.equal(s.human_oracles.admitted[0].lt135_angle_violations, null);
  assert.equal(s.comparison.d2_flips, null);
  assert.equal(s.meta.api_tokens_spent.value, null);
});

// 9. Systematic 594-case (198 field locations × 3 modes: delete, null, wrong-type) fail-closed matrix
test('Systematic 594-case (198 fields × 3 modes) adapter fail-closed matrix: 594/594 pass', () => {
  const jobs = [];
  const add = (obj, k, loc, aff) => jobs.push({ obj, k, loc, aff: aff.split(' ') });
  const pilot = 'r.llm_agent_pilot.scenarios.';
  const hist = 'leaderboard.tracks.counterfactual.rows.';
  const canon = 'leaderboard.tracks.canonical.rows.';
  const c = 'r.signature_v030_clean_baseline.';
  const clean = 'leaderboard.tracks.clean.rows.';

  for (let i = 0; i < 5; i++) {
    const sc = RAW_DATA.llm_agent_pilot.scenarios[i];
    const isRouted = sc.status === 'ROUTED_AND_EVALUATED';
    const pilotMap = {
      openpcb_evaluated: 'unconnected_zero',
      status: 'mean_len_mm mean_vias time_split.routed_n time_split.routed_mean_s time_split.fail_n',
      drc_unconnected: 'unconnected_zero',
      wirelength_mm: 'mean_len_mm',
      via_count: 'mean_vias',
      container_wall_s: isRouted ? 'mean_route_time_s time_split.routed_mean_s' : 'mean_route_time_s',
      drc_passed: 'hard_gates drc_clean',
      kicad_raw_drc_passed: 'raw_drc',
    };
    for (const [k, aff] of Object.entries(pilotMap)) {
      if (sc[k] != null) add(pilot + i, k, hist + '4', aff);
    }
    for (const [j, name] of ['physics_oracle', 'freerouting', 'naive_unadapted', 'kct_negotiated'].entries()) {
      for (const [k, aff] of Object.entries({ kicad_raw_drc_passed: 'raw_drc', drc_passed: 'hard_gates drc_clean' })) {
        add(`r.signature_scenarios.${i}.${name}`, k, hist + j, aff);
      }
      add(`${c}scenarios.${i}.${['oracle', 'freerouting', 'naive', 'kct'][j]}`, 'estimated_cost_usd', clean + j, 'mean_cost_usd');
    }
  }
  for (const [j, name] of ['physics_oracle_reference', 'freerouting_2.6.0', 'naive_unadapted', 'kct_0.30.0'].entries()) {
    for (const [k, aff] of Object.entries({ joint_pass_definite: 'joint_count joint_pass', hard_gate_pass_count: 'hard_gates', kicad_raw_drc_pass_count: 'raw_drc' })) {
      add(`${c}solvers.${name}`, k, clean + j, aff);
    }
  }
  for (let i = 0; i < 2; i++) {
    for (const [k, aff] of Object.entries({ zero_unconn_count: 'unconnected_zero', drc_clean_count: 'drc_clean', joint_pass_interval: 'joint_pass', api_tokens_used: 'api_tokens', mean_latency_s: 'mean_route_time_s' })) {
      add(`r.leaderboard_canonical.${i}`, k, canon + i, aff);
    }
  }
  for (let i = 0; i < RAW_BOARDS.length; i++) {
    const j = fullBase.leaderboard.tracks.counterfactual.rows.findIndex(row => RAW_BOARDS[i].id.endsWith('-' + row.solver_id));
    for (const [k, aff] of Object.entries({ unconnected: 'unconnected_zero', track_len_mm: 'mean_len_mm', via_count: 'mean_vias' })) {
      add(`b.${i}.stats.${k}`, 'value', hist + j, aff);
    }
  }
  for (let i = 0; i < 3; i++) {
    for (const [k, aff] of Object.entries({ lt135_angle_violations: 'lt135_angle_violations', schematic_parity_errors: 'schematic_parity_errors', footprint_count: 'footprint_count', min_drill_mm: 'min_drill_mm', copper_layers: 'copper_layers', fab_tier: 'fab_tier' })) {
      add(`r.human_oracles.admitted_human_oracles.${i}`, k, `human_oracles.admitted.${i}`, aff);
    }
  }
  for (const [k, aff] of Object.entries({ total_tokens: 'api_tokens_spent', est_cost_offpeak_usd: 'api_cost_offpeak_usd', est_cost_peak_usd: 'api_cost_peak_usd', llm_calls: 'api_calls' })) {
    add('r.llm_agent_pilot.token_and_cost_totals', k, 'meta', aff);
  }

  assert.equal(jobs.length, 198, `Expected 198 field locations, got ${jobs.length}`);

  const getPath = (v, p) => p.includes('solvers.')
    ? v.r.signature_v030_clean_baseline.solvers[p.split('solvers.')[1]]
    : p.split('.').reduce((x, k) => x?.[k], v);

  let totalCases = 0;
  const failures = [];
  for (const job of jobs) {
    for (const mode of ['delete', 'null', 'type']) {
      totalCases++;
      const { obj, k, loc, aff } = job;
      const r = clone(RAW_DATA);
      const b = clone(RAW_BOARDS);
      const targetObj = getPath({ r, b }, obj);
      const prior = targetObj[k];
      assert.notEqual(prior, undefined, `Missing baseline field ${obj}.${k}`);
      assert.notEqual(prior, null, `Null baseline field ${obj}.${k}`);
      if (mode === 'delete') delete targetObj[k];
      else targetObj[k] = mode === 'null' ? null : (typeof prior === 'string' ? 123 : String(prior));

      const errors = [];
      try {
        const beforeObj = getPath(fullBase, loc);
        const afterSnap = buildFullSnapshot(r, b);
        const afterObj = getPath(afterSnap, loc);
        for (const field of aff) {
          const x = getPath(afterObj, field);
          if (x != null && (!(typeof x === 'object' && 'value' in x) || x.value != null || x.lo != null || x.hi != null)) {
            errors.push([field, 'expected fail-closed null', x]);
          }
        }
        for (const f of Object.keys(beforeObj)) {
          const subAff = aff.filter(x => x === f || x.startsWith(f + '.'));
          if (!subAff.length) {
            if (!isDeepStrictEqual(beforeObj[f], afterObj[f])) {
              errors.push([f, 'unrelated field changed', beforeObj[f], afterObj[f]]);
            }
          } else if (subAff.some(x => x.includes('.')) && beforeObj[f] && typeof beforeObj[f] === 'object') {
            for (const subK of Object.keys(beforeObj[f])) {
              if (!subAff.includes(`${f}.${subK}`) && !isDeepStrictEqual(beforeObj[f][subK], afterObj?.[f]?.[subK])) {
                errors.push([`${f}.${subK}`, 'unrelated sub-field changed', beforeObj[f][subK], afterObj?.[f]?.[subK]]);
              }
            }
          }
        }
      } catch (e) {
        errors.push([String(e)]);
      }
      if (errors.length) failures.push({ obj, k, mode, loc, aff, errors });
    }
  }
  assert.equal(totalCases, 594);
  assert.equal(failures.length, 0, `Expected 0/594 failures, got ${failures.length}: ${JSON.stringify(failures.slice(0, 3))}`);
});

// 10. P1-1: Unscored entries never receive numeric rank; zero hardcoded EFDP 2/3 in summary cards
test('P1-1: missing canonical joint_pass_interval removes numeric rank; missing D4b EFDP renders — on card & table', () => {
  // Missing Freerouting joint_pass_interval -> Freerouting rank is null (renders —), kct becomes rank 1
  {
    const ui = loadRenderRuntime('zh', 'leaderboard');
    const raw = clone(RAW_DATA);
    delete raw.leaderboard_canonical[0].joint_pass_interval;
    const site = ui.adaptFromDataJson(raw);
    ui.enrichLeaderboardFromBoards(site, clone(RAW_BOARDS));
    ui.__setD(site);
    const rows = ui.__ranked();
    const fr = rows.find(r => r.solver_id === 'freerouting');
    const kct = rows.find(r => r.solver_id === 'kct_negotiated');
    assert.equal(fr.rank, null, 'Freerouting without joint_pass_interval must have null rank');
    assert.equal(kct.rank, 1, 'kct with valid joint_pass_interval becomes rank 1');
    assert.ok(rows.indexOf(kct) < rows.indexOf(fr), 'Valid ranked kct must sort ahead of incomplete Freerouting');
    const html = ui.canonical();
    assert.ok(!html.includes('<td><b data-i18n="freerouting">Freerouting</b></td>') || !/<tr><th scope="row">1<\/th><td><b[^>]*>Freerouting/.test(html));
    assert.match(html, /<tr><th scope="row">1<\/th><td><b[^>]*>kct<\/b><\/td>/);
    assert.match(html, /<tr><th scope="row"><span class="num">—<\/span><\/th><td><b[^>]*>Freerouting<\/b><\/td>/);
  }
  // Missing kct joint_pass_interval -> Freerouting rank 1, kct rank null (renders —)
  {
    const ui = loadRenderRuntime('zh', 'leaderboard');
    const raw = clone(RAW_DATA);
    delete raw.leaderboard_canonical[1].joint_pass_interval;
    const site = ui.adaptFromDataJson(raw);
    ui.enrichLeaderboardFromBoards(site, clone(RAW_BOARDS));
    ui.__setD(site);
    const rows = ui.__ranked();
    assert.equal(rows.find(r => r.solver_id === 'freerouting').rank, 1);
    assert.equal(rows.find(r => r.solver_id === 'kct_negotiated').rank, null);
    const html = ui.canonical();
    assert.match(html, /<tr><th scope="row"><span class="num">—<\/span><\/th><td><b[^>]*>kct<\/b><\/td>/);
  }
  // Missing leaderboard_signature[2].efdp_audit_counts -> top summary card AND split comparison both render EFDP — (no hardcoded 2/3)
  {
    const ui = loadRenderRuntime('zh', 'leaderboard');
    const raw = clone(RAW_DATA);
    delete raw.leaderboard_signature[2].efdp_audit_counts;
    const site = ui.adaptFromDataJson(raw);
    ui.enrichLeaderboardFromBoards(site, clone(RAW_BOARDS));
    ui.__setD(site);
    const html = ui.counter(false);
    assert.ok(!html.includes('EFDP 2/3'), 'Top card must not hardcode EFDP 2/3 when efdp_audit_counts is deleted');
    assert.ok(!html.includes('2/3'), 'Rendered counterfactual view must contain zero 2/3 when D4b efdp_audit_counts is deleted');
    assert.match(html, /EFDP <span class="num">—<\/span>/);
  }
  // Intact data still renders EFDP 2/3 WITH full legacy v0.2.2 + n=3 disclosure and v0.3.x re-eval juxtaposed
  {
    const ui = loadRenderRuntime('zh', 'leaderboard');
    const site = ui.adaptFromDataJson(clone(RAW_DATA));
    ui.enrichLeaderboardFromBoards(site, clone(RAW_BOARDS));
    ui.__setD(site);
    const html = ui.counter(false);
    assert.match(html, /EFDP <span class="num">2\/3<\/span> \(<span[^>]*>旧口径 v0\.2\.2 · n=3 · 单 Agent · 单模型<\/span> · 历史板重判 \(v0\.3\.x\) 0\/5\)/);
  }
});

// 11. P1-2: Unknown/whitespace status, contradicted openpcb_evaluated, CF0 time independence, & clean scenario count mismatch
test('P1-2: unknown/blank status, contradicted openpcb_evaluated, CF0 time split, and clean scenario count mismatch', () => {
  // CF1 status = "UNKNOWN" or " " -> routed stats fail closed (never 2 routed / 7.19 s)
  for (const badStatus of ['UNKNOWN', ' ', '   ', 'PENDING']) {
    const ui = loadRenderRuntime('zh', 'leaderboard');
    const raw = clone(RAW_DATA);
    raw.llm_agent_pilot.scenarios[1].status = badStatus;
    const site = ui.adaptFromDataJson(raw);
    ui.enrichLeaderboardFromBoards(site, clone(RAW_BOARDS));
    ui.__setD(site);
    const row = findRow(site, 'counterfactual', 'pcbroute');
    assert.equal(row.time_split.routed_n, null);
    assert.equal(row.time_split.routed_mean_s, null);
    assert.equal(row.mean_len_mm.value, null);
    assert.equal(row.mean_vias.value, null);
    const html = ui.counter(false);
    assert.ok(!html.includes('7.19'), `status=${JSON.stringify(badStatus)} must never shrink routed mean to 7.19 s`);
    assert.ok(!html.includes('样本=2'), `status=${JSON.stringify(badStatus)} must never shrink sample denominator to 2`);
  }
  // CF1 openpcb_evaluated = false while status === ROUTED_AND_EVALUATED -> unconnected_zero & routed split fail closed (never 2/5)
  {
    const raw = clone(RAW_DATA);
    raw.llm_agent_pilot.scenarios[1].openpcb_evaluated = false;
    const site = build(raw);
    const row = findRow(site, 'counterfactual', 'pcbroute');
    assert.equal(row.unconnected_zero.value, null, 'Contradicted openpcb_evaluated=false on routed board must yield null, not 2/5');
    assert.equal(row.time_split.routed_n, null);
    assert.equal(row.mean_len_mm.value, null);
  }
  // Reverse contradiction: CF0 openpcb_evaluated = true while status === GLOBAL_PLAN_VALIDATION_FAILED
  {
    const raw = clone(RAW_DATA);
    raw.llm_agent_pilot.scenarios[0].openpcb_evaluated = true;
    raw.llm_agent_pilot.scenarios[0].drc_unconnected = 0;
    const site = build(raw);
    const row = findRow(site, 'counterfactual', 'pcbroute');
    assert.equal(row.unconnected_zero.value, null);
    assert.equal(row.time_split.routed_n, null);
  }
  // Deleting planning-failed CF0 container_wall_s preserves 8.31 s in rendered fmtTime cell
  {
    const ui = loadRenderRuntime('zh', 'leaderboard');
    const raw = clone(RAW_DATA);
    delete raw.llm_agent_pilot.scenarios[0].container_wall_s;
    const site = ui.adaptFromDataJson(raw);
    ui.enrichLeaderboardFromBoards(site, clone(RAW_BOARDS));
    ui.__setD(site);
    const row = findRow(site, 'counterfactual', 'pcbroute');
    const cellHtml = ui.fmtTime(row);
    assert.match(cellHtml, /<b><span class="num">—<\/span><\/b>/);
    assert.match(cellHtml, /成板3次均值 8\.31 s/);
    assert.equal(ui.__warnings.length, 0);
  }
  // Removing CF0 from clean baseline while n_tasks=5 -> mean_cost_usd, efdp_rate, and sample count all fail closed (never $14.46 or 4)
  {
    const ui = loadRenderRuntime('zh', 'leaderboard');
    const raw = clone(RAW_DATA);
    raw.signature_v030_clean_baseline.scenarios.shift();
    const site = ui.adaptFromDataJson(raw);
    ui.enrichLeaderboardFromBoards(site, clone(RAW_BOARDS));
    ui.__setD(site);
    for (const r of site.leaderboard.tracks.clean.rows) {
      assert.equal(r.mean_cost_usd.value, null, `${r.solver_id} cost must fail closed when scenario count != n_tasks`);
      assert.equal(r.efdp_rate.value, null);
      assert.equal(r.efdp_rate.lo, null);
      assert.equal(r.efdp_rate.n, null);
    }
    const html = ui.counter(true);
    assert.ok(!html.includes('14.46'), 'Truncated clean scenarios must never compute 4-board mean cost $14.46');
    assert.ok(!html.includes('样本数</span> = 4'), 'Header must not report sample count 4 when n_tasks is 5');
  }
});

// 12. P1-3: No default economy/false backfill, tier-vs-drill mismatch detection, and page-level fault isolation
test('P1-3: missing fab_tier, tier/drill mismatch, missing solver/variant IDs, missing board stats, and missing v030_joint', () => {
  // Missing/null/numeric racer-sensors.fab_tier -> renders — (never Economy), min_drill_mm stays 0.254 mm
  for (const val of [undefined, null, 123, 'ultra']) {
    const ui = loadRenderRuntime('zh', 'data');
    const raw = clone(RAW_DATA);
    const racer = raw.human_oracles.admitted_human_oracles.find(o => o.id === 'racer-sensors');
    if (val === undefined) delete racer.fab_tier;
    else racer.fab_tier = val;
    const site = ui.adaptFromDataJson(raw);
    ui.__setD(site);
    const adaptedRacer = site.human_oracles.admitted.find(o => o.id === 'racer-sensors');
    assert.equal(adaptedRacer.fab_tier, null);
    assert.equal(adaptedRacer.min_drill_mm, 0.254);
    const html = ui.humanOraclesSection();
    const racerRow = html.split('<tr>').find(s => s.includes('racer-sensors'));
    assert.ok(!racerRow.includes('经济档'), 'Missing/invalid fab_tier on racer-sensors must never backfill to 经济档');
    assert.ok(racerRow.includes('0.254 mm'));
    assert.equal(ui.__warnings.length, 0);
  }
  // Tier vs drill contradiction (economy with 0.254 mm < 0.30 mm, or fine with 0.20 mm < 0.25 mm) -> BOTH render —
  {
    const raw = clone(RAW_DATA);
    const racer = raw.human_oracles.admitted_human_oracles.find(o => o.id === 'racer-sensors');
    racer.fab_tier = 'economy'; // contradicts 0.254 mm!
    const site = build(raw);
    const adaptedRacer = site.human_oracles.admitted.find(o => o.id === 'racer-sensors');
    assert.equal(adaptedRacer.fab_tier, null, 'Contradicted fab_tier must fail closed to null');
    assert.equal(adaptedRacer.min_drill_mm, null, 'Contradicted min_drill_mm must fail closed to null');
  }
  // Missing solver name in leaderboard_canonical[0], missing clean scenario[1].id, missing boards[0].stats.min_drill_mm -> zero crashes, rest of page intact
  {
    const ui = loadRenderRuntime('zh', 'leaderboard');
    const raw = clone(RAW_DATA);
    delete raw.leaderboard_canonical[0].solver;
    delete raw.leaderboard_signature[0].solver;
    delete raw.signature_v030_clean_baseline.scenarios[1].id;
    const site = ui.adaptFromDataJson(raw);
    ui.enrichLeaderboardFromBoards(site, clone(RAW_BOARDS));
    ui.__setD(site);
    const canonHtml = ui.canonical();
    assert.ok(canonHtml.includes('kct'), 'Intact kct row must still render when canonical[0].solver is missing');
    const cleanHtml = ui.counter(true);
    assert.ok(cleanHtml.includes('CF0') && cleanHtml.includes('CF2'), 'Remaining variants must still render when scenarios[1].id is missing');
    const cfHtml = ui.counter(false);
    assert.ok(cfHtml.includes('Freerouting'), 'Remaining solvers must still render when signature[0].solver is missing');
    const efdpHtml = ui.audit();
    assert.ok(efdpHtml.length > 500);
    const chalHtml = ui.challenges();
    assert.ok(chalHtml.includes('routing-tasks'));
    assert.equal(ui.__warnings.length, 0);
  }
  // Missing boards[0].stats.min_drill_mm and missing per_board_flips[0].v030_joint -> zero crashes, v030Reeval shows — / 待判 (never 失败)
  {
    const ui = loadRenderRuntime('zh', 'data');
    const raw = clone(RAW_DATA);
    const boards = clone(RAW_BOARDS);
    delete boards[0].stats.min_drill_mm;
    delete raw.v0_3_0_historical_reevaluation.d4_signature_counterfactual.score_flips_vs_v0_2_2.per_board_flips[0].v030_joint;
    const site = ui.adaptFromDataJson(raw);
    site.boards = ui.syncBoards(raw, boards);
    ui.__setD(site);
    assert.equal(site.boards[0].v030_reeval.joint_passed, null, 'Missing v030_joint must yield null, never false');
    assert.equal(site.boards[1].v030_reeval.joint_passed, false, 'Intact sibling board re-eval must remain false');
    const statsHtml = ui.boardStats(site.boards[0]);
    const reevalCard = statsHtml.split('<div class="panel">').find(s => s.includes('v030Reeval'));
    assert.ok(reevalCard.includes('—'), 'Missing v030_joint card must render —');
    assert.ok(reevalCard.includes('待判'), 'Missing v030_joint card must render 待判');
    assert.ok(!reevalCard.includes('失败'), 'Missing v030_joint card must never render 失败');
    assert.equal(ui.__warnings.length, 0);
  }
});

// 13. Copy, hygiene, & hardcoded score fraction sweep across docs/
test('Zero internal jargon, personal attributions, /Users/ paths, or hardcoded score fractions in JS renderers', () => {
  const banned = /codex|agy|muse|学长|定死|入仓|落仓|冷审|r2p1|\/Users\//i;
  const walk = dir => {
    for (const ent of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, ent.name);
      if (ent.isDirectory()) walk(full);
      else if (/\.(html|js|css)$/.test(ent.name)) {
        const txt = fs.readFileSync(full, 'utf8');
        const m = txt.match(banned);
        assert.equal(m, null, `Banned token ${m?.[0]} found in ${path.relative(ROOT, full)}`);
      }
    }
  };
  walk(path.join(ROOT, 'docs'));

  // Ensure no JS renderer hardcodes benchmark score fractions like 2/3, 3/5, 1/5, 4/5, 5/5, 7/9, 2/9
  const scoreLiterals = /\b(?:2\/3|1\/5|2\/5|3\/5|4\/5|5\/5|7\/9|2\/9|1\/9|0\/9|0\/5)\b/;
  for (const ent of fs.readdirSync(path.join(ROOT, 'docs/assets/js'))) {
    if (!ent.endsWith('.js')) continue;
    const txt = fs.readFileSync(path.join(ROOT, 'docs/assets/js', ent), 'utf8');
    const stripped = txt.replace(/\/\/.*$/gm, '').replace(/\/\*[\s\S]*?\*\//g, '');
    const m = stripped.match(scoreLiterals);
    assert.equal(m, null, `Hardcoded score fraction ${m?.[0]} found in docs/assets/js/${ent}`);
  }

  const zh = JSON.parse(ZH_JS.split('=').slice(1).join('=').trim().replace(/;$/, ''));
  const en = JSON.parse(EN_JS.split('=').slice(1).join('=').trim().replace(/;$/, ''));
  assert.deepEqual(Object.keys(zh).sort(), Object.keys(en).sort());
});

// 14. S1 season board: D2 comparison scope, hard-gate DRC source, open-agent model group, in-house label, D4c footnote
test('S1 board: D2 baseline comparison, hard-gate DRC, open agents split in LLM view, in-house tag, D4c footnote', () => {
  const setup = (mutate) => {
    const ui = loadRenderRuntime('zh', 'leaderboard');
    const raw = clone(RAW_DATA);
    if (mutate) mutate(raw);
    const site = ui.adaptFromDataJson(raw);
    ui.enrichLeaderboardFromBoards(site, clone(RAW_BOARDS));
    site.routingTasks = clone(RAW_RT.tasks);
    ui.__setD(site);
    return ui;
  };
  {
    const ui = setup();
    const html = ui.historyResults();
    assert.ok(html.includes(ui.t('s1CohortD2')), 'Canonical baseline rows must be labelled in natural language');
    assert.ok(!html.includes('D2 规范基线'), 'Internal codename D2 must not leak into the leaderboard copy');
    assert.ok(!/\bD[0-9][a-z]?\b|KCT_OK|T[123]_(?:Simple|Medium|Hard)/.test(html), 'Leaderboard must not render internal codenames');
    assert.ok(!/三档题（9 板）|三档题 9 板/.test(html), 'The earlier D2 9 boards must not be labelled as the three-tier bank');
    assert.ok(html.includes('S1 三档'), 'Open three-tier entries must be labelled S1 three-tier');
    assert.ok(html.includes('旧 9 板'), 'Footnote must identify the earlier 9-board baseline');
    assert.ok(html.includes('研究预览'), 'Footnote must carry research preview status');
    assert.ok(html.includes('s1-ih'), 'In-house entries must carry the in-house tag');
    assert.ok(!html.includes('efdp.html'), 'Historical score tables must link to the method page');
    // E-plan strict copy budgets: footnotes <= 2 items, <= 40 chars each (using actual rendered version string).
    assert.ok(ui.t('s1Footnote').replace('{d2j}', 'judge-v0.2.2').length <= 40, 's1Footnote must stay <= 40 chars');
    assert.ok(ui.t('s1StatusFoot').length <= 40, 's1StatusFoot must stay <= 40 chars');
    assert.ok(ui.t('s1Desc').length <= 60, 's1Desc must stay <= 60 chars');
    assert.ok(!/DeepSeek/i.test(ui.t('s1Desc')), 'DeepSeek pilot must not appear in leaderboard intro');
    // Homepage hero must not showcase EFDP 2/3 as a selling point.
    const homeUi = loadRenderRuntime('zh', 'index');
    const homeSite = homeUi.adaptFromDataJson(clone(RAW_DATA));
    homeUi.enrichLeaderboardFromBoards(homeSite, clone(RAW_BOARDS));
    homeSite.routingTasks = clone(RAW_RT.tasks);
    homeUi.__setD(homeSite);
    const heroHtml = homeUi.home();
    assert.ok(!heroHtml.includes('2/3'), 'Homepage hero cards must not showcase EFDP 2/3');
    const rows = vm.runInContext('s1BuildRows()', ui);
    const pilot = rows.find(r => r.cohort === 'D4b');
    assert.equal(pilot.drc.pass, 1);
    assert.equal(pilot.drc.n, 5);
    assert.equal(pilot.pilotRouted, 3);
    const pilotScore = vm.runInContext("s1Cells(s1BuildRows().find(r=>r.cohort==='D4b')).drc", ui);
    assert.match(pilotScore, /1\/5/);
    assert.match(pilotScore, /3\/5/);
    const fr = rows.find(r => r.id === 'freerouting' && r.cohort === 'D2');
    assert.equal(fr.drc.pass, 2); assert.equal(fr.drc.n, 9);
    assert.equal(fr.status, 'compare'); assert.equal(fr.rank, undefined);
    assert.ok(rows.every(r => r.cohort !== 'D4c'), 'D4c rows must not be merged into the S1 comparison table');
    const pending = rows.filter(r => r.status === 'pending');
    assert.ok(pending.length >= 2 && pending.every(r => r.cohort === 'S1'), 'Open entries belong to the S1 three-tier cohort');
    assert.equal(ui.__warnings.length, 0);
  }
  // Hard-gate source, not drc_clean_count: editing hard_gate_pass_count must move the S1 cell; invalid values fail closed.
  {
    const ui = setup(raw => { raw.leaderboard_canonical[0].hard_gate_pass_count = 1; });
    const fr = vm.runInContext('s1BuildRows()', ui).find(r => r.id === 'freerouting' && r.cohort === 'D2');
    assert.equal(fr.drc.pass, 1, 'S1 DRC must read hard_gate_pass_count rather than drc_clean_count');
    const ui2 = setup(raw => { raw.leaderboard_canonical[0].hard_gate_pass_count = 12; });
    const fr2 = vm.runInContext('s1BuildRows()', ui2).find(r => r.id === 'freerouting' && r.cohort === 'D2');
    assert.equal(fr2.drc, null, 'Out-of-range hard-gate count must fail closed');
    const ui3 = setup(raw => { delete raw.leaderboard_canonical[0].hard_gate_pass_count; });
    const fr3 = vm.runInContext('s1BuildRows()', ui3).find(r => r.id === 'freerouting' && r.cohort === 'D2');
    assert.equal(fr3.drc, null, 'Missing hard-gate count must fail closed');
  }
  // LLM view: open agents form their own group and are never folded into DeepSeek or the no-model group.
  {
    const ui = setup();
    vm.runInContext('s1Mode="model"', ui);
    const html = ui.historyResults();
    const groups = vm.runInContext('s1Groups(s1BuildRows())', ui);
    const open = groups.find(g => g.key === '__pending__');
    assert.ok(open && open.rows.length === 2 && open.rows.every(r => r.status === 'pending'), 'Open agents need a dedicated group');
    assert.ok(html.includes('待打榜 Agent'), 'Open-agent group title must render in the LLM view');
    const deepseek = groups.find(g => g.key === 'v:deepseek');
    assert.ok(deepseek && deepseek.rows.every(r => r.status !== 'pending'), 'Open agents must not be folded into the DeepSeek group');
    const nomodel = groups.find(g => g.key === '__nomodel__');
    assert.ok(nomodel && nomodel.rows.every(r => r.status !== 'pending'), 'Open agents must not be folded into the no-model group');
    assert.ok(html.includes('s1-ih'), 'LLM view must still label in-house entries');
  }
});


// 15. S1 multi-board: metric boards re-rank the same submissions; difficulty boards split D2 from results/02_router_ceiling.json and fail closed.
test('S1 multi-board: metric + difficulty views, re-ranking, fail-closed tier data, source parity', () => {
  const TIERS = JSON.parse(readDoc('docs/data/s1-tiers.json'));
  const RC = JSON.parse(readDoc('results/02_router_ceiling.json'));
  const TIER_MAP = { entry: 'T1_Simple', intermediate: 'T2_Medium', challenge: 'T3_Hard' };
  assert.equal(TIERS.schema, 's1-tiers-v1');
  assert.equal(TIERS.judge, RC.v0_3_0_reevaluation.judge_version);
  for (const [diff, tier] of Object.entries(TIER_MAP)) {
    const d = TIERS.difficulties.find(x => x.id === diff);
    assert.ok(d && d.tier === tier, `difficulty ${diff} must map to ${tier}`);
    const boards = RC.per_board.filter(b => b.board.tier === tier);
    assert.equal(d.n, boards.length);
    for (const rid of ['freerouting', 'kct_negotiated']) {
      const rows = boards;
      const pass = rows.filter(b => b[rid].drc_clean === true).length;
      const mean = rows.reduce((a, b) => a + b[rid].route_elapsed_s, 0) / rows.length;
      const doc = TIERS.rows[rid][diff];
      assert.equal(doc.n, rows.length);
      assert.equal(doc.pass, pass);
      assert.equal(doc.mean_route_time_s, Math.round(mean * 1000) / 1000);
      assert.equal(doc.tokens, 0);
    }
  }
  const setup = (tierMut) => {
    const ui = loadRenderRuntime('zh', 'leaderboard');
    const site = ui.adaptFromDataJson(clone(RAW_DATA));
    ui.enrichLeaderboardFromBoards(site, clone(RAW_BOARDS));
    site.routingTasks = clone(RAW_RT.tasks);
    site.s1Tiers = clone(TIERS);
    if (tierMut) tierMut(site);
    ui.__setD(site);
    return ui;
  };
  // Default view: overall ordering, 7 view buttons, glossary link, multi-board note.
  {
    const ui = setup();
    const html = ui.historyResults();
    for (const v of ['overall', 'drc', 'time', 'token', 'entry', 'intermediate', 'challenge']) {
      assert.ok(html.includes(`data-s1-view="${v}"`), `view button ${v} must render`);
    }
    assert.ok(html.includes('id="s1ViewDesc"'), 'view description must render');
    assert.ok(html.includes('reproduce.html#glossary'), 'leaderboard must link to on-site definitions');
    assert.ok(html.includes(ui.t('s1StatusFoot')), 'concise status footnote must render');
    assert.ok(html.includes(ui.t('s1SortOverall')));
    const descEntry = vm.runInContext('s1ViewDesc("entry")', ui);
    assert.ok(descEntry.includes(ui.t('s1BoardEntry')) && descEntry.includes('4') && descEntry.includes('3'), 'difficulty description must state the natural-language tier, baseline boards and S1 task count');
    assert.ok(!descEntry.includes('T1_Simple') && !/\bD[0-9][a-z]?\b/.test(descEntry), 'difficulty description must not leak internal tier or cohort codenames');
    assert.equal(vm.runInContext('s1TierData()', ui) !== null, true);
    assert.equal(ui.__warnings.length, 0);
  }
  // Difficulty rows: D2 only + pending S1, per-tier numbers, no D4/D4b pilots.
  {
    const ui = setup();
    const rows = vm.runInContext('s1BuildRows("entry")', ui);
    assert.ok(rows.every(r => r.cohort === 'D2' || r.cohort === 'S1'), 'difficulty boards only include D2 + S1 rows');
    assert.ok(rows.every(r => r.cohort !== 'D4' && r.cohort !== 'D4b'), 'D4 / D4b pilots have no difficulty split');
    const fr = rows.find(r => r.id === 'freerouting');
    assert.equal(fr.diff, 'entry'); assert.equal(fr.metaTier, 'T1_Simple'); assert.equal(fr.n, 4);
    assert.equal(fr.drc.pass, 2); assert.equal(fr.drc.n, 4); assert.equal(fr.time, 5.153);
    const kct = rows.find(r => r.id === 'kct_negotiated');
    assert.equal(kct.drc.pass, 0); assert.equal(kct.drc.n, 4); assert.equal(kct.time, 18.043);
    const pending = rows.filter(r => r.status === 'pending');
    assert.ok(pending.length >= 2 && pending.every(r => r.cohort === 'S1' && r.n === 3), 'pending S1 entries show the tier task count');
    const mid = vm.runInContext('s1BuildRows("intermediate")', ui).find(r => r.id === 'freerouting');
    assert.equal(mid.drc.n, 3); assert.equal(mid.time, 3.107);
    const hard = vm.runInContext('s1BuildRows("challenge")', ui).find(r => r.id === 'kct_negotiated');
    assert.equal(hard.drc.n, 2); assert.equal(hard.time, 41.077);
    const entryHtml = vm.runInContext('s1BoardHtml("entry")', ui);
    assert.ok(!entryHtml.includes('D4'), 'difficulty view must not render D4 rows');
    assert.ok(!/\bD[0-9][a-z]?\b|T[123]_(?:Simple|Medium|Hard)/.test(entryHtml), 'difficulty view must not leak internal codenames');
  }
  // Metric boards re-rank the same rows (speed board puts a faster but lower-DRC solver first; token board follows tokens).
  {
    const ui = setup(site => {
      const kct = site.leaderboard.tracks.canonical.rows.find(r => r.solver_id === 'kct_negotiated');
      kct.mean_route_time_s = { value: 1, lo: null, hi: null, n: null, unit: 'seconds', placeholder: false };
      const fr = site.leaderboard.tracks.canonical.rows.find(r => r.solver_id === 'freerouting');
      fr.api_tokens = { value: 500, lo: null, hi: null, n: null, unit: 'tokens', placeholder: false };
    });
    const firstOf = view => vm.runInContext(`s1Groups(s1BuildRows(${JSON.stringify(view)}),${JSON.stringify(view)})[0].rows[0].id`, ui);
    assert.equal(firstOf('overall'), 'freerouting');
    assert.equal(firstOf('drc'), 'freerouting');
    assert.equal(firstOf('time'), 'kct_negotiated');
    assert.equal(firstOf('token'), 'kct_negotiated');
    const timeHtml = vm.runInContext('s1BoardHtml("time")', ui);
    assert.ok(timeHtml.indexOf(ui.t('kct_negotiated')) < timeHtml.indexOf(ui.t('freerouting')), 'speed board must list the faster solver first');
    const drcHtml = vm.runInContext('s1BoardHtml("drc")', ui);
    assert.ok(drcHtml.indexOf(ui.t('freerouting')) < drcHtml.indexOf(ui.t('kct_negotiated')), 'DRC board must list the higher pass rate first');
    assert.ok(timeHtml.includes(ui.t('s1CompareShort') + ' #1'), 'comparison rows carry their per-board rank');
  }
  // Fail-closed tier data: missing / malformed / tampered data never fabricates a rate or leaks an invalid count.
  {
    const cell = ui => vm.runInContext('s1TierCell("entry","freerouting")', ui);
    assert.equal(cell(setup(site => { site.s1Tiers = null; })), null);
    assert.equal(cell(setup(site => { site.s1Tiers.schema = 's1-tiers-v0'; })), null);
    assert.equal(cell(setup(site => { site.s1Tiers.difficulties[0].tier = 'T9'; })), null);
    assert.equal(cell(setup(site => { site.s1Tiers.difficulties.pop(); })), null);
    assert.equal(cell(setup(site => { site.s1Tiers.difficulties.push(clone(TIERS.difficulties[0])); })), null);
    assert.equal(cell(setup(site => { site.s1Tiers.rows = []; })), null);
    assert.equal(cell(setup(site => { site.s1Tiers.rows.freerouting.entry.pass = 5; })), null);
    assert.equal(cell(setup(site => { site.s1Tiers.rows.freerouting.entry.n = 3; })), null);
    assert.equal(cell(setup(site => { site.s1Tiers.rows.freerouting.entry.mean_route_time_s = -1; })), null);
    assert.equal(cell(setup(site => { site.s1Tiers.rows.freerouting.entry.tokens = -5; })), null);
    assert.equal(cell(setup(site => { delete site.s1Tiers.rows.freerouting; })), null);
    const ui = setup(site => { site.s1Tiers.rows.freerouting.entry.pass = 5; });
    const fr = vm.runInContext('s1BuildRows("entry")', ui).find(r => r.id === 'freerouting');
    assert.equal(fr.drc, null); assert.equal(fr.time, null); assert.equal(fr.tokens, null);
    const html = vm.runInContext('s1BoardHtml("entry")', ui);
    assert.ok(!html.includes('5/4'), 'invalid pass count must never render as a fraction');
    assert.ok(ui.leaderboard().length > 0);
    assert.equal(ui.__warnings.length, 0);
  }
});

// 16. Task shelf (PCB render, categories, search), glossary, solvers diagram removal, reproduce platforms, KiCad display.
test('Task shelf, glossary, solvers cleanup, reproduce platforms, KiCad >= 9.0 display', () => {
  const ui = loadRenderRuntime('zh', 'challenges');
  const site = ui.adaptFromDataJson(clone(RAW_DATA));
  site.routingTasks = clone(RAW_RT.tasks);
  ui.__setD(site);
  const bank = ui.routingBank(clone(RAW_RT.tasks));
  for (const task of RAW_RT.tasks) {
    assert.ok(bank.includes(`assets/img/tasks/${task.id}.webp`), `card ${task.id} must render its PCB render`);
  }
  assert.ok(bank.includes('class="rt-shelf"'), 'shelf toolbar must render');
  assert.ok(bank.includes('data-rt-cat="lvl:entry"') && bank.includes('data-rt-cat="lvl:challenge"'), 'difficulty categories must render');
  assert.ok(bank.includes('data-rt-cat="fab:economy"') && bank.includes('data-rt-cat="fab:fine"'), 'fab-tier categories must render');
  assert.ok(bank.includes('data-rt-search="'), 'cards must carry search text');
  const noId = ui.routingBank([{ ...clone(RAW_RT.tasks[0]), id: null }]);
  assert.ok(!noId.includes('assets/img/tasks/'), 'invalid id must not emit an image path');
  assert.ok(!noId.includes('rt-thumb'), 'invalid id must not emit a thumbnail wrapper');
  assert.ok(!noId.includes('undefined') && !noId.includes('null'), 'missing fields must render —, never undefined/null');
  const gl = ui.glossary();
  assert.ok(gl.includes('id="glossary"'), 'glossary anchor must exist');
  for (const k of ['glL1', 'glL2', 'glL3', 'glL4', 'glOracle', 'glNaive', 'glS1']) {
    assert.ok(gl.includes(ui.t(k)), `glossary must define ${k}`);
  }
  const ch = ui.challenges();
  assert.ok(!ch.includes('id="glossary"'), 'the task bank should focus on the tasks');
  assert.ok(!ch.includes('<table'), 'historical scores no longer render in the task bank');
  assert.equal(vm.runInContext('typeof auctionDiagram', ui), 'undefined', 'multi-agent auction diagram must be removed');
  assert.equal(vm.runInContext('typeof pitstopDiagram', ui), 'undefined', 'RSI pit-stop diagram must be removed');
  const sv = ui.solvers();
  assert.ok(!sv.includes('concept-pair') && !sv.includes('pit-svg') && !sv.includes('diagramCard'), 'solvers page must not render concept diagrams');
  assert.ok(sv.includes(ui.t('paperHoldNote')), 'multi-agent paper note stays as text');
  assert.ok(sv.includes('roster'), 'solver rosters must remain');
  const rp = ui.reproduce();
  assert.ok(rp.includes('data-plat="posix"') && rp.includes('data-plat="win"'), 'platform switch must render');
  assert.ok(rp.includes('.venv/bin/python'), 'POSIX commands are the default');
  assert.ok(rp.includes(ui.t('platNote')));
  assert.ok(rp.includes('id="glossary"') && rp.includes('id="electrical-checks"'));
  assert.ok(rp.includes(ui.t('methodsElectricalD')));
  vm.runInContext('reproPlatform="win"', ui);
  const rw = ui.reproduce();
  assert.ok(rw.includes('.venv\\Scripts\\python.exe'), 'Windows commands must use Scripts\\\\python.exe');
  assert.ok(!rw.includes('.venv/bin/python'), 'Windows view must not mix POSIX commands');
  const shared = { innerHTML: '', setAttribute() {}, focus() {}, hidden: false, querySelector() { return null; } };
  ui.document.querySelector = () => shared;
  ui.head();
  assert.ok(!shared.innerHTML.includes('KiCad'), 'tool versions belong with the methods');
  assert.ok(shared.innerHTML.includes('s2-shadow.html'), 'the electrical trial should be reachable from the footer');
});

// 17. Version updates page: 5 merged entries, two-level versions only, additions-only copy, natural-language codenames, localized badges, repo CHANGELOG.
test('Version updates: 5 entries, two-level versions, additions-only copy, no internal codenames, localized badges, repo CHANGELOG', () => {
  const zh = JSON.parse(ZH_JS.split('=').slice(1).join('=').trim().replace(/;$/, ''));
  const en = JSON.parse(EN_JS.split('=').slice(1).join('=').trim().replace(/;$/, ''));

  // Page naming, homepage title and localized badges.
  assert.equal(zh.changelog, '版本更新', 'changelog page must be named 版本更新');
  assert.ok(zh.indexTitle.includes('S1') && zh.indexTitle.includes('S2'), 'zh homepage title must cover S1 and S2');
  assert.ok(en.indexTitle.includes('S1') && en.indexTitle.includes('S2'), 'en homepage title must cover S1 and S2');
  assert.ok(!/[A-Za-z]{3,}/.test(zh.badge), 'zh badge must be localized (no English words)');
  assert.ok(!/DESIGN|BENCHMARK|PREVIEW/i.test(zh.caption), 'zh caption must be localized (no English tagline)');
  assert.ok(zh.formerly.includes('OpenPCB'), 'former project name stays disclosed in zh');
  const idxHtml = readDoc('docs/index.html');
  assert.ok(idxHtml.includes('<title>DRC 能过，电气够好吗 · NutPCB · 板栗</title>'));
  const clHtml = readDoc('docs/changelog.html');
  assert.ok(clHtml.includes('<title>历史 · NutPCB · 板栗</title>'));

  // Merged release data: five entries in order, major.minor versions only.
  const ui = loadRenderRuntime('zh', 'changelog');
  const site = ui.adaptFromDataJson(clone(RAW_DATA));
  ui.__setD(site);
  const items = vm.runInContext('D.changelog', ui);
  assert.equal(items.length, 5, 'changelog must merge the 20 entries into 5');
  assert.equal(items.map(i => ui.t(i.ver)).join('|'), 'S1|品牌|题库|v0.3|v0.1–v0.2');
  for (const it of items) {
    assert.ok(it.titleKey && it.key && /^\d{4}-\d{2}-\d{2}$/.test(it.date), 'each entry needs title, key and date');
    assert.match(it.commit, /^[0-9a-f]{7,12}$/, `commit ${it.commit} must be a short hash`);
    let exists = true;
    try {
      exists = execFileSync('git', ['-C', ROOT, 'cat-file', '-t', it.commit], { encoding: 'utf8' }).trim() === 'commit';
    } catch (e) {
      if (e.code !== 'ENOENT') exists = false;
    }
    assert.ok(exists, `changelog commit ${it.commit} must resolve to a real commit`);
  }

  // Rendered page: 5 cards, no patch-level versions, no internal rectification wording, links to repo CHANGELOG.
  const html = ui.releaseNotes();
  assert.equal((html.match(/class="panel cl-card"/g) || []).length, 5, 'updates page must render 5 release cards');
  const updates = html.split('id="changelog"')[1];
  assert.ok(!/\d+\.\d+\.\d+/.test(updates), 'release cards keep their major.minor labels');
  assert.ok(!/\bD[0-9][a-z]?\b|KCT_OK|T[123]_(?:Simple|Medium|Hard)/.test(updates), 'release cards use public names');
  const fixWords = /修正|修复|去掉|删除|不再|回退|整改|下线|废弃/;
  for (const it of items) {
    for (const k of [it.ver, it.titleKey, it.key]) {
      assert.ok(!fixWords.test(zh[k]), `zh.${k} must describe new capabilities only`);
      assert.ok(!/\b(?:fix|fixes|fixed|remove|removed|revert|reverted|internal)\b/i.test(en[k]), `en.${k} must describe new capabilities only`);
    }
    assert.ok(html.includes(`/commit/${it.commit}`), `card must link to commit ${it.commit}`);
  }
  assert.ok(!fixWords.test(zh.clChangelogNote), 'zh changelog note must stay additions-only');
  assert.ok(!/\b(?:fix|fixes|fixed|internal)\b/i.test(en.clChangelogNote), 'en changelog note must stay additions-only');
  // Bank facts come from routing-tasks.json: all 2-layer, 32–388 pads; copy must state the historical vs current boundary.
  const pads = RAW_RT.tasks.map(t => t.pads).sort((a, b) => a - b);
  assert.ok(RAW_RT.tasks.every(t => t.layers === 2), 'all current routing tasks must be 2-layer boards');
  assert.equal(pads[0], 32); assert.equal(pads[pads.length - 1], 388);
  for (const [lang, txt, layerWord] of [['zh', zh.cl_bank, '2 层'], ['en', en.cl_bank, '2-layer']]) {
    assert.ok(txt.includes(layerWord), `${lang}.cl_bank must say every task is 2-layer`);
    assert.ok(txt.includes('32–388'), `${lang}.cl_bank must state the 32–388 pad range`);
    assert.ok(!/2[–\-~]4/.test(txt), `${lang}.cl_bank must not claim 2–4 layers`);
    assert.ok(/历史|historical/i.test(txt), `${lang}.cl_bank must mark the historical boundary`);
  }
  assert.ok(/当前/.test(zh.clChangelogNote) && /历史/.test(zh.clChangelogNote), 'zh changelog note must state the current vs historical boundary');
  assert.ok(/current/i.test(en.clChangelogNote) && /historical/i.test(en.clChangelogNote), 'en changelog note must state the current vs historical boundary');
  assert.ok(html.includes(ui.t('clChangelogLink')) && html.includes('/blob/main/CHANGELOG.md'), 'updates page must link to repository CHANGELOG');

  // Solver page: RSI labels localized, KCT_OK removed, no internal codenames; reproduce/audit pages stay natural-language.
  const site2 = ui.adaptFromDataJson(clone(RAW_DATA));
  ui.enrichLeaderboardFromBoards(site2, clone(RAW_BOARDS));
  site2.routingTasks = clone(RAW_RT.tasks);
  ui.__setD(site2);
  const sv = ui.solvers();
  assert.ok(!/KCT_OK|FR_OK|DRC_ERR_\d|UNCONN_\d/.test(sv), 'solver page must not show raw RSI status codes');
  assert.ok(sv.includes(ui.t('rsiFrOk')) || sv.includes(ui.t('rsiStageL1')), 'solver page must render localized audit labels');
  assert.ok(!/\bD[0-9][a-z]?\b|T[123]_(?:Simple|Medium|Hard)/.test(sv.replace(/data-i18n="[^"]*"/g, '')), 'solver page visible text must use natural language');
  const au = ui.audit();
  assert.ok(!/\bD[0-9][a-z]?\b/.test(au.replace(/data-i18n="[^"]*"/g, '')), 'audit page visible text must use natural language');
  assert.ok(au.includes(ui.t('canonical')) && au.includes(ui.t('clean')), 'audit page must name baselines in natural language');

  // Repository CHANGELOG carries the judging criteria and full version history; README links it.
  const cl = readDoc('CHANGELOG.md');
  for (const token of ['electrical-judge-v0.3.3', 'v0.3.3', 'v0.3.2', 'v0.3.1', 'v0.3.0', 'v0.2.2', 'v0.2.1', 'v0.1.0', 'L2_FAB_TRACK_ANGLE', 'L1_DUPLICATE_REFDES', 'L1_PIN_INTEGRITY', 'docs/changelog.html']) {
    assert.ok(cl.includes(token), `CHANGELOG.md must record ${token}`);
  }
  assert.ok(readDoc('README.md').includes('(CHANGELOG.md)'), 'README must link CHANGELOG.md');
});

test('Public navigation, single score table, matrix and archive placement', () => {
  for (const lang of ['zh', 'en']) {
    const ui = loadRenderRuntime(lang, 'leaderboard');
    const site = ui.adaptFromDataJson(clone(RAW_DATA));
    site.routingTasks = clone(RAW_RT.tasks);
    site.drcMatrix = ui.sanitizeDrcMatrix(JSON.parse(readDoc('docs/data/benchmark-drc.json')));
    site.routingExperiments = ui.sanitizeRoutingExperiments(JSON.parse(readDoc('docs/data/routing-experiments.json')), site.routingTasks);
    ui.__setD(site);
    assert.equal(vm.runInContext('navKeys.join("/")', ui), 'challenges/leaderboard/reproduce');
    assert.doesNotMatch(vm.runInContext('nav()', ui), /efdp|s2-shadow/);
    const page = ui.leaderboard();
    assert.equal((page.match(/<table\b/g)||[]).length, 1);
    assert.match(page, /Step-5[\s\S]*CodeBuddy[\s\S]*7\/9[\s\S]*301[\s\S]*1,596/);
    assert.doesNotMatch(page, /deepseek-flash|data-run="deepseek"|runLegacy/);
    assert.equal((page.match(/data-public-sort="/g)||[]).length, 8, 'only columns with a score can be sorted');
    assert.match(page, /class="public-score-pending"[\s\S]*<details>/);
    assert.doesNotMatch(page, /efdp|s2-shadow|electrical-judge|id="ranked"/i);
    vm.runInContext('publicView="matrix"', ui);
    const matrix = ui.leaderboard();
    assert.equal((matrix.match(/<table\b/g)||[]).length, 1);
    assert.match(matrix, /16[\s\S]*29/);
    const history = ui.changelogPage();
    assert.match(history, /id="past-results"[\s\S]*id="ranked"/);
    assert.match(history, /id="electrical-history"/);
    assert.match(history, /id="run-step5"[\s\S]*WorkBuddy[\s\S]*0\.254 mm[\s\S]*0\.5 mm/);
    assert.match(history, /id="run-deepseek"[\s\S]*deepseek-flash[\s\S]*1\/5[\s\S]*3\/5/, 'early DeepSeek smoke run belongs to history as an experiment');
    assert.doesNotMatch(history, /id="changelog"/);
    const guide = ui.reproduce();
    assert.match(guide, /guide-query/);
    assert.match(guide, /data-guide-target="changelog"/);
    assert.match(guide, /id="changelog"/);
    assert.match(guide, /EFDP/);
    assert.match(guide, /id="metric-formulas"/, 'guide must document every metric formula');
    assert.match(guide, /276d5014ba77ff65d8853e5796d52cbee360c252\/openpcb\/kicad_runner\.py#L90/);
    for (const line of [2552, 2674, 2334, 2342, 2300, 2309, 1365, 2690]) {
      assert.match(guide, new RegExp(`openpcb/judge\\.py#L${line}`), `guide must link judge.py line ${line}`);
    }
    assert.equal(ui.__warnings.length, 0);
  }
});

test('Routing experiments retain actual figures and fail closed on partial evidence', () => {
  const ui = loadRenderRuntime('en', 'leaderboard');
  const evidence = JSON.parse(readDoc('docs/data/routing-experiments.json'));
  const sanitize = input => ui.sanitizeRoutingExperiments(input, RAW_RT.tasks);
  const [step, router] = sanitize(evidence);
  assert.deepEqual([step.pass, step.tasks.length, step.errors, step.opens, step.vias, step.seconds, step.tokens],
    [7, 9, 301, 0, 128, 1596, null]);
  assert.equal(step.length.toFixed(3), '10669.745');
  assert.equal(step.craft.toFixed(1), '72.9');
  assert.match(evidence.runs[0].tasks[0].candidate_sha256, /^[a-f0-9]{64}$/);
  assert.deepEqual([router.pass, router.errors, router.opens, router.vias], [6, 302, 0, 128]);
  const baseline = JSON.parse(readDoc('results/v0.4/freerouting_rerun.json'));
  for (const row of evidence.runs[1].tasks) {
    const actual = baseline.tasks.find(task=>task.id===row.task_id);
    assert.deepEqual([row.passed,row.drc_errors,row.unconnected,row.length_mm,row.vias,row.craft,row.seconds,row.candidate_sha256],
      [actual.hard,actual.drc_errors,actual.opens,actual.length_mm,actual.vias,actual.track_angle_craft.score_100,actual.route_seconds,actual.routed_sha256]);
  }
  const missing = clone(evidence);
  delete missing.runs[0].tasks[0].drc_errors;
  delete missing.runs[0].tasks[1].passed;
  const [incomplete] = sanitize(missing);
  assert.equal(incomplete.tasks.length, 9);
  assert.equal(incomplete.pass, null);
  assert.equal(incomplete.errors, null);
  assert.equal(incomplete.seconds, 1596);
  missing.runs[0].tasks.pop();
  assert.equal(sanitize(missing).some(run=>run.id==='step5'), false);
});

// 17. Public leaderboard per-column sorting (eight populated columns) and stable toggling.
test('Public leaderboard sorts populated columns ascending/descending', () => {
  for (const lang of ['zh', 'en']) {
    const ui = loadRenderRuntime(lang, 'leaderboard');
    const site = ui.adaptFromDataJson(clone(RAW_DATA));
    site.routingTasks = clone(RAW_RT.tasks);
    site.routingExperiments = ui.sanitizeRoutingExperiments(JSON.parse(readDoc('docs/data/routing-experiments.json')), site.routingTasks);
    ui.__setD(site);
    assert.doesNotMatch(ui.leaderboard(), /data-public-sort="8"/);
    for (let i = 0; i < 8; i++) {
      vm.runInContext(`publicSortIndex=${i};publicSortDir=1`, ui);
      const asc = ui.leaderboard();
      assert.match(asc, new RegExp(`<th scope="col" aria-sort="ascending"><button type="button" class="sort-btn" data-public-sort="${i}"`), `column ${i} ascending state`);
      assert.equal((asc.match(/<tr data-run="step5"/g) || []).length, 1);
      assert.equal((asc.match(/<tr data-run="freerouting"/g) || []).length, 1);
      vm.runInContext(`publicSortDir=-1`, ui);
      const desc = ui.leaderboard();
      assert.match(desc, new RegExp(`<th scope="col" aria-sort="descending"><button type="button" class="sort-btn" data-public-sort="${i}"`), `column ${i} descending state`);
    }
    // Numeric ordering: errors ascending keeps Step-5 (301) first, descending puts Freerouting (302) first.
    vm.runInContext('publicSortIndex=2;publicSortDir=1', ui);
    const ascErr = ui.leaderboard();
    assert.ok(ascErr.indexOf('data-run="step5"') < ascErr.indexOf('data-run="freerouting"'));
    vm.runInContext('publicSortDir=-1', ui);
    const descErr = ui.leaderboard();
    assert.ok(descErr.indexOf('data-run="freerouting"') < descErr.indexOf('data-run="step5"'));
    // Pass-rate ordering: ascending puts 6/9 before 7/9, descending reverses.
    vm.runInContext('publicSortIndex=1;publicSortDir=1', ui);
    const ascPass = ui.leaderboard();
    assert.ok(ascPass.indexOf('data-run="freerouting"') < ascPass.indexOf('data-run="step5"'));
    vm.runInContext('publicSortDir=-1', ui);
    const descPass = ui.leaderboard();
    assert.ok(descPass.indexOf('data-run="step5"') < descPass.indexOf('data-run="freerouting"'));
  }
});

console.log(`\nALL ${passed} DOCS FAIL-CLOSED, 594-CASE MATRIX & HYGIENE TESTS PASSED!`);
