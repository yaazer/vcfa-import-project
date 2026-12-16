#!/usr/bin/env python3
"""Stress the web console's UI in a real browser (headless Chrome or Edge).

    python tools/ui_stress.py                 # every scenario, 200 VMs
    python tools/ui_stress.py --only execute  # one scenario
    python tools/ui_stress.py --scale         # add the 1800-VM rendering run

The console runs in-process against tools/fake_vcenter.py and
tools/fake_kubectl.py, seeded with a realistic campaign: committed, failed and
pending VMs across waves, plus VMs whose names and messages are hostile HTML.
A harness script is injected (test-only, by patching the static loader) that
drives the real UI -- clicks, typing, drag and drop, modals -- and asserts on
the result through the API. Each scenario reports its checks, any uncaught
browser error, and render timings.

Needs PyYAML (the fake kubectl) and Chrome or Edge.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

# Never let this demo console read or write the real OS secret store / last-used
# account (secrets_store.py) -- it would otherwise pre-fill Discover's form with
# whoever's real credential is saved on this machine.
os.environ["VCFA_CONFIG_DIR"] = tempfile.mkdtemp(prefix="vcfa-config-")

import fake_vcenter  # noqa: E402
from vcfaimport.config import Config  # noqa: E402
from vcfaimport.web import server as web_server  # noqa: E402
from vcfaimport.web.api import WebApp  # noqa: E402

TOKEN = "ui-stress-token"

HOSTILE = [
    ('vm-9001', '<img src=x onerror="window.__pwned=1">'),
    ('vm-9002', '<b data-evil=1>bold</b>'),
    ('vm-9003', "O'Brien \"quoted\" `tick` & amp"),
    ('vm-9004', '</script><script>window.__pwned=2</script>'),
    ('vm-9005', 'ünïcödé-名前-✓-\u202eevil'),
    ('vm-9006', 'x' * 180),
]
HOSTILE_MESSAGE = '<img src=x onerror="window.__pwned=3"> operator said <b data-evil=1>no</b>'

CHROME_CANDIDATES = [
    os.environ.get("CHROME", ""),
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    "/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]


def find_chrome():
    for c in CHROME_CANDIDATES:
        if c and Path(c).is_file():
            return c
    for name in ("google-chrome", "chromium", "chrome", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    return None


# ---------------------------------------------------------------- harness JS
HARNESS_JS = r"""
'use strict';
const H = { scenario: null, errors: [], checks: [], timings: {}, notes: [], done: false };
window.addEventListener('error', (e) => H.errors.push('error: ' + e.message + ' @' + (e.filename || '') + ':' + (e.lineno || '')));
window.addEventListener('unhandledrejection', (e) => H.errors.push('rejection: ' + ((e.reason && e.reason.message) || e.reason)));
const HP = new URLSearchParams(location.search);
H.scenario = HP.get('s');
store.set('vcfa-token', HP.get('bad') ? 'wrong-token' : HP.get('t'));
// The first-visit welcome would cover every page; only the help scenario wants it.
store.set('vcfa-welcome', 'done');
// Headless Chrome runs without a GPU, so Auto rendering resolves to Lite; &quality=full forces the glass.
if (HP.get('quality') && window.FX) FX.prefs.quality = HP.get('quality');
if (HP.get('fxtheme') && window.FX) FX.prefs.theme = HP.get('fxtheme');
if (HP.get('theme')) store.set('vcfa-theme', HP.get('theme'));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
function flush() {
  let el = document.getElementById('h-result');
  if (!el) { el = document.createElement('pre'); el.id = 'h-result'; el.hidden = true; document.body.appendChild(el); }
  el.textContent = JSON.stringify(H);
}
function check(name, cond, detail) {
  H.checks.push({ name, ok: !!cond, detail: detail === undefined ? '' : String(detail).slice(0, 400) });
  flush();
}
async function waitFor(fn, ms, step) {
  ms = ms || 15000; step = step || 100;
  const t0 = performance.now();
  while (performance.now() - t0 < ms) {
    try { const v = await fn(); if (v) return v; } catch (e) { /* not yet */ }
    await sleep(step);
  }
  return null;
}
// Real elapsed time comes from the server: the page's own clock is virtual
// in headless mode and does not count the time spent rendering.
async function realNow() { return (await GET('/api/h_now')).t; }
async function open(id, query) {
  const t0 = await realNow();
  location.hash = '#/' + id + (query ? '?' + query : '');
  // Same route, new parameters (activity -> activity?tab=jobs) must wait for the router too.
  const want = JSON.stringify(Object.fromEntries(new URLSearchParams(query || '')));
  const ok = await waitFor(() => S.route === id && JSON.stringify(S.params) === want && S.view && S.view.loaded && !document.querySelector('#view .boot'), 30000, 5);
  H.timings['open ' + id + (query ? '?' + query : '')] = Math.round((await realNow()) - t0);
  return ok;
}
const brokeView = () => { const h = document.querySelector('#view .callout.bad h3'); return h && h.textContent === 'Something went wrong' ? document.querySelector('#view .callout.bad p').textContent : ''; };
function overflowers() {
  // the outermost elements poking past the viewport, outside any scroll container
  const out = [];
  for (const el of document.querySelectorAll('#view *, #topbar *')) {
    const r = el.getBoundingClientRect();
    if (r.right <= innerWidth + 2 || !r.width) continue;
    let p = el.parentElement, clipped = false;
    while (p && p !== document.body) {
      const ox = getComputedStyle(p).overflowX;
      if (ox === 'auto' || ox === 'scroll' || ox === 'hidden') { clipped = true; break; }
      p = p.parentElement;
    }
    if (clipped) continue;
    const parentOver = el.parentElement && el.parentElement.getBoundingClientRect().right > innerWidth + 2;
    if (!parentOver || el.parentElement.id === 'view') out.push(el.tagName.toLowerCase() + '.' + [...el.classList].join('.') + ' ' + Math.round(r.right));
  }
  return out.slice(0, 6).join(' | ');
}
// An element's own text, without the "?" help marks inside it.
const ownText = (el) => [...el.childNodes].filter((n) => !(n.classList && n.classList.contains('tipq'))).map((n) => n.textContent).join('').trim();
const noInjection = () => !window.__pwned && !document.querySelector('[data-evil]') && !document.querySelector('img[src="x"]');
function click(sel, root) {
  const el = typeof sel === 'string' ? (root || document).querySelector(sel) : sel;
  if (!el) { H.notes.push('missing ' + sel); flush(); return false; }
  el.click();
  return true;
}
function type(el, value) {
  if (typeof el === 'string') el = document.querySelector(el);
  el.focus(); el.value = value;
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
}
// Jobs are told apart by id, not time: headless Chrome's virtual clock runs
// ahead of the server's real one.
async function jobIds() { return new Set((await GET('/api/jobs')).jobs.map((j) => j.id)); }
async function waitJob(kind, known) {
  return waitFor(async () => {
    const jobs = (await GET('/api/jobs')).jobs.filter((j) => j.kind === kind && !known.has(j.id));
    return jobs.length && jobs[0].status !== 'running' ? jobs[0] : null;
  }, 180000, 400);
}
const counts = async () => (await GET('/api/overview')).counts;

const SCENARIOS = {
  async pages() {
    for (const id of ['overview', 'discover', 'select', 'stage', 'waves', 'execute', 'validate', 'queue', 'batches', 'triage', 'schedule', 'settings', 'help']) {
      const ok = await open(id);
      check('renders ' + id, ok);
      check('no error box on ' + id, !brokeView(), brokeView());
      check('no markup injected on ' + id, noInjection());
      if (HP.get('narrow')) check('no page-level horizontal scroll on ' + id, document.documentElement.scrollWidth <= innerWidth + 2, document.documentElement.scrollWidth + ' > ' + innerWidth + ': ' + overflowers());
    }
    // The Activity pane: a column of the page, not a floating window.
    await open('overview');
    if (!document.querySelector('#pane.collapsed')) click('#pane [data-act="togglePane"]');
    check('the pane collapses to a rail', await waitFor(() => document.querySelector('#pane.collapsed .rail'), 3000));
    check('a collapsed pane takes little room', HP.get('narrow') ? document.querySelector('#pane').getBoundingClientRect().height < 80 : document.querySelector('#pane').getBoundingClientRect().width < 80);
    click('#pane .rail');
    check('the rail opens the pane', await waitFor(() => document.querySelector('#pane:not(.collapsed) .pane-h'), 3000));
    const pr = document.querySelector('#pane').getBoundingClientRect(), vr = document.querySelector('#view').getBoundingClientRect();
    check('the pane is in the layout, beside the page', getComputedStyle(document.querySelector('#pane')).position !== 'fixed'
      && (HP.get('narrow') || vr.right <= pr.left + 1), JSON.stringify([pr.left, vr.right]));
    click('#pane [data-act="paneTab"][data-k="timeline"]');
    check('the timeline leads with a verdict', await waitFor(() => document.querySelector('#pane #act-now h2'), 5000));
    check('the timeline and the exports are in the pane', document.querySelector('#pane #act-tl') && document.querySelectorAll('#pane .act-exports a[download]').length === 4);
    for (const k of ['problems', 'job', 'change', 'event', 'all']) {
      click('#pane [data-act="paneKind"][data-k="' + k + '"]');
      check('timeline filter ' + k + ' renders', await waitFor(() => document.querySelector('#pane [data-act="paneKind"].on[data-k="' + k + '"]'), 3000) && !brokeView());
    }
    click('#pane [data-act="paneScope"][data-k="all"]');
    check('the whole history renders', await waitFor(() => document.querySelector('#pane [data-act="paneScope"].on[data-k="all"]'), 5000) && !brokeView());
    click('#pane [data-act="paneTab"][data-k="log"]');
    check('the log tab shows', await waitFor(() => document.querySelector('#pane-body[data-tab="log"]'), 3000));
    check('no floating dock is left', !document.querySelector('#dock'));
    for (const f of document.querySelectorAll('.flow-next')) check('the next-stage bar is not floating', getComputedStyle(f).position === 'static');
    check('the old Activity link still opens the pane and keeps the page', await (async () => {
      await open('overview'); location.hash = '#/activity';
      return waitFor(() => S.route === 'overview' && document.querySelector('#pane[data-mode="open"] #pane-body[data-tab="timeline"]'), 5000);
    })());
    await open('queue');
    const first = document.querySelector('#view').firstChild;
    S.view.render();
    renderNav();
    check('re-rendering unchanged data leaves the page alone (no repaint)', document.querySelector('#view').firstChild === first);
    for (const q of ['doc=lab', 'doc=readme', 'tab=glossary']) {
      await open('help', q);
      check('help ' + q + ' renders', !brokeView() && noInjection());
      if (HP.get('narrow')) check('no page-level horizontal scroll on help ' + q, document.documentElement.scrollWidth <= innerWidth + 2, document.documentElement.scrollWidth + ' > ' + innerWidth + ': ' + overflowers());
    }
  },

  async hostile() {
    await open('select');
    type('#sel-q', 'bold');
    await sleep(400);
    const cell = await waitFor(() => [...document.querySelectorAll('#view .vm-name')].find((n) => n.textContent.includes('<b data-evil=1>bold</b>')));
    check('a name made of HTML is shown as text in Select', cell);
    check('and not rendered as markup', noInjection());
    await open('queue');
    type('#q-q', 'onerror');
    await sleep(400);
    const row = document.querySelector('#view tbody tr[data-act="vm"]');
    check('hostile VM is in the queue', row);
    if (row) {
      row.click();
      const h2 = await waitFor(() => document.querySelector('.drawer h2'));
      check('drawer title is the literal name', h2 && h2.textContent.includes('onerror='), h2 && h2.textContent);
      check('hostile operator message is shown as text', [...document.querySelectorAll('.drawer .msgbox')].some((m) => m.textContent.includes('<b data-evil=1>no</b>')));
      check('nothing injected by the drawer', noInjection());
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
      check('Escape closes the drawer', await waitFor(() => !document.querySelector('.drawer')));
    }
    await open('triage');
    check('triage shows the hostile message as text', document.querySelector('#view .msgbox') && document.querySelector('#view').textContent.includes('<b data-evil=1>no</b>'));
    await open('waves');
    click('[data-act="expand"][data-on="1"]');
    await sleep(300);
    check('waves board escapes names', noInjection());
    await open('stage');
    check('stage preview escapes names', noInjection());
  },

  // A legacy vCenter as a second source, driven through the stages: Discover (connect, pin, read), Select (the
  // legacy side), Map & Stage (landing spot + portgroups, then Stage), Execute (move), then the queue and Validate.
  async migrate() {
    const setSel = (el, label) => { const o = [...el.options].find((x) => x.textContent.startsWith(label));
      if (!o) { H.notes.push('no option ' + label); return false; } el.value = o.value; el.dispatchEvent(new Event('change', { bubbles: true })); return true; };
    await open('discover');
    check('Discover offers a legacy vCenter', document.querySelector('#sec-legacy [data-act="xConnect"]'));
    check('its address comes from the environment', document.querySelector('[data-k="source_server"]').value === HP.get('src'));
    let known = await jobIds();
    type('[data-k="thumbprint"]', HP.get('thumb'));
    click('[data-act="xConnect"]');
    check('connect job succeeds', ((await waitJob('migrate_connect', known)) || {}).status === 'succeeded');
    check('Discover shows it connected', await waitFor(() => document.querySelector('[data-act="xInventory"]'), 15000));
    known = await jobIds();
    click('[data-act="xInventory"]');
    check('the legacy VMs are read', ((await waitJob('migrate_inventory', known)) || {}).status === 'succeeded');
    await open('select');
    check('Select offers both sources', await waitFor(() => document.querySelector('[data-act="xSrc"][data-k="legacy"]'), 10000));
    click('[data-act="xSrc"][data-k="legacy"]');
    check('the legacy VMs are listed', await waitFor(() => document.querySelectorAll('[data-change="xSel"]').length === 6, 10000));
    check('no markup injected', noInjection());
    const all = document.querySelector('[data-change="xSelMany"]');
    all.checked = true; all.dispatchEvent(new Event('change', { bubbles: true }));
    check('six legacy VMs selected', await waitFor(async () => (await GET('/api/migrate')).inventory.selected === 6, 10000));
    check('the tile, the header and the Next bar all say so', await waitFor(() =>
      /6\s*selected of 6/.test(document.querySelector('.srcpick button.on').textContent.replace(/\s+/g, ' '))
      && /6 of 6 selected/.test(document.querySelector('#view').textContent)
      && document.querySelector('.flow-next [data-to="stage"]'), 5000));
    check('the sidebar counts the legacy selection', await waitFor(() =>
      /6 to move/.test(document.querySelector('#nav .flow-step[href="#/select"]').textContent), 8000),
      document.querySelector('#nav .flow-step[href="#/select"]').textContent);
    // untick one row: every count follows at once
    const one = document.querySelector('[data-change="xSel"]');
    one.checked = false; one.dispatchEvent(new Event('change', { bubbles: true }));
    check('unticking one VM updates every count', await waitFor(() => /5 of 6 selected/.test(document.querySelector('#view').textContent)
      && /5\s*selected of 6/.test(document.querySelector('.srcpick button.on').textContent.replace(/\s+/g, ' ')), 5000));
    const back = document.querySelector('[data-change="xSel"]');
    back.checked = true; back.dispatchEvent(new Event('change', { bubbles: true }));
    await waitFor(async () => (await GET('/api/migrate')).inventory.selected === 6, 8000);
    await open('stage');
    check('Map & Stage shows the landing map', await waitFor(() => document.querySelector('#sec-landing'), 15000));
    check('every selected legacy folder is listed, none typed by hand', document.querySelectorAll('#sec-landing [data-act="xlOwn"]').length === 3
      && !document.querySelector('#sec-landing input[data-k="source_folder"]'));
    // the default landing spot (first block); every folder inherits it. Each change re-renders: query fresh.
    check('until a namespace is chosen, nothing else can be', document.querySelector('#sec-landing select[data-f="/"][data-k="cluster"]').disabled);
    check('the preview says a namespace is missing', await waitFor(() => /without a destination namespace/.test(document.querySelector('#stage-preview').textContent), 5000));
    for (const [k, lbl] of [['namespace', 'prod-web-ns1'], ['cluster', 'PROD-CL01'], ['vm_folder', 'Production/Web'], ['datastore', 'vsanDatastore'], ['policy', 'Gold']]) {
      setSel(document.querySelector('#sec-landing select[data-f="/"][data-k="' + k + '"]'), lbl); await sleep(40);
    }
    check('the default names its namespace', /Imported into prod-web-ns1/.test(document.querySelector('#sec-landing').textContent));
    click('#sec-landing [data-act="xlMode"][data-f="/"][data-k="clone"]');
    check('clone mode can be chosen, and the preview says so', await waitFor(() => /clone/.test(document.querySelector('#stage-preview').textContent), 5000));
    click('#sec-landing [data-act="xlMode"][data-f="/"][data-k="move"]');
    await waitFor(() => !/\bclone\b/.test((document.querySelector('#stage-preview .tag.info') || {}).textContent || ''), 5000);
    await open('select');
    check('Select leads with the two sources as tiles', document.querySelectorAll('.srcpick button').length === 2
      && document.querySelector('.srcpick button svg .mv') && document.querySelector('.srcpick button svg .led'));
    await open('stage');
    await waitFor(() => document.querySelector('#sec-landing'), 10000);
    check('a datastore the cluster\'s hosts do not mount is not offered',
      ![...document.querySelector('#sec-landing select[data-f="/"][data-k="datastore"]').options].some((o) => o.textContent.startsWith('DMZ-DS')));
    click('#sec-landing [data-act="xlOwn"]');
    check('a folder can get a spot of its own, starting from the default', await waitFor(() => document.querySelectorAll('#sec-landing select[data-k="cluster"]').length === 2, 3000));
    click('#sec-landing [data-act="xlDel"]');
    check('and go back to the default', await waitFor(() => document.querySelectorAll('#sec-landing select[data-k="cluster"]').length === 1, 3000));
    const want = { 'Old-VLAN197': 'VLAN197-Prod', 'Old-VLAN200': 'VLAN200-DB' };
    for (let i = 0; i < document.querySelectorAll('#sec-xpg input[data-k="source_portgroup"]').length; i++) {
      // every change re-renders the page: query each row fresh
      const inp = document.querySelectorAll('#sec-xpg input[data-k="source_portgroup"]')[i];
      if (want[inp.value]) { setSel(document.querySelectorAll('#sec-xpg select[data-k="target_portgroup"]')[i], want[inp.value]); await sleep(40); }
    }
    await sleep(200);
    check('both portgroups are mapped', await waitFor(() => S.view.xpg.filter((r) => r.target_portgroup).length === 2, 5000));
    check('the legacy preview names a namespace for every VM', await waitFor(() => {
      const l = (S.view.preview || {}).legacy; return l && l.records.length === 6 && l.records.every((r) => r.namespace === 'prod-web-ns1' && !r.problem);
    }, 10000), JSON.stringify(((S.view.preview || {}).legacy || {}).problems));
    click('[data-act="stage"]');
    check('staging asks first', await waitFor(() => document.querySelector('#modal-root [data-m="yes"]'), 5000));
    click('#modal-root [data-m="yes"]');
    check('the result says the legacy VMs were staged', await waitFor(() => /Staged 6 legacy VMs to move/.test((document.querySelector('#modal-root h2') || {}).textContent || ''), 10000),
      (document.querySelector('#modal-root') || {}).textContent);
    check('and counts them, not the empty queue', /To move/.test(document.querySelector('#modal-root').textContent)
      && !/Added/.test(document.querySelector('#modal-root').textContent));
    check('the result leads on to Execute', /Go to Execute/.test((document.querySelector('#modal-root [data-m="yes"]') || {}).textContent || ''));
    click('#modal-root [data-m="no"]');
    check('six legacy VMs are staged with a landing spot', await waitFor(async () => {
      const r = (await GET('/api/migrate')).records; return r.length === 6 && r.every((x) => x.placement.cluster === 'PROD-CL01' && x.wave >= 1);
    }, 10000));
    await open('waves');
    check('Waves shows the VMs still to move', await waitFor(() => document.querySelector('[data-act="xMoveWave"]'), 10000));
    await open('execute');
    check('Execute has a move step', await waitFor(() => document.querySelector('#sec-move [data-act="xMove"]'), 15000));
    known = await jobIds();
    click('[data-act="xMove"]');
    check('a move asks first', await waitFor(() => document.querySelector('#modal-root [data-m="yes"]'), 5000));
    click('#modal-root [data-m="yes"]');
    check('the move job finishes', !!(await waitJob('migrate_run', known)));
    check('every VM moved and joined the import queue', await waitFor(async () => (await GET('/api/migrate')).records.every((r) => r.state === 'mig_verified' && r.handed_off_at), 20000));
    check('they are pending in the queue', await waitFor(async () => (await GET('/api/vms')).vms.filter((x) => x.state === 'pending' && /^vm-91/.test(x.moref)).length === 6, 10000));
    await open('validate');
    check('Validate lists the post-move checks', await waitFor(() => document.querySelectorAll('#view .tag.ok').length >= 6, 10000));
    check('no view broke', !brokeView());
  },
  async discoverProfile() {
    await open('discover');
    // Each render rebuilds this section's markup, so every element is re-queried
    // fresh right before use -- a captured reference from before a render can end
    // up detached, and a change event on a detached node never reaches the page's
    // document-level delegation (see wireEvents in core.js).
    const profileSel = () => document.querySelector('select[data-change="profile"]');
    const tagsBox = () => document.querySelector('[data-k="no_tags"]');
    const spBox = () => document.querySelector('[data-k="no_storage_compliance"]');
    const placementBox = () => document.querySelector('[data-k="no_placement"]');
    const setProfile = (v) => { const el = profileSel(); el.value = v; el.dispatchEvent(new Event('change', { bubbles: true })); };

    check('discovery profile selector renders', profileSel());
    if (!profileSel()) return;
    check('defaults to full', profileSel().value !== 'refresh');
    check('no phase ticked by default', !tagsBox().checked && !spBox().checked);
    setProfile('refresh');
    await sleep(50);
    check('"refresh" ticks skip-tags', tagsBox().checked);
    check('"refresh" ticks skip-storage-compliance', spBox().checked);
    check('"refresh" leaves placement untouched', !placementBox().checked);
    click(placementBox());
    await sleep(50);
    check('an explicit box still ticks on top of a profile', placementBox().checked);
    setProfile('full');
    await sleep(50);
    check('switching back to "full" un-ticks the profile-bundled boxes',
      !tagsBox().checked && !spBox().checked);
    check('discover view never broke', !brokeView());
    check('no markup injected', noInjection());
  },

  async select() {
    await open('select');
    const sel = async () => (await GET('/api/discovered')).vms.filter((v) => v.selected).length;
    const before = await sel();
    const dmz = document.querySelector('input[data-act="treeSel"][data-path="DMZ"]');
    check('folder tree has DMZ', dmz);
    const dmzCount = +document.querySelector('.tnode[data-path="DMZ"] .cnt').textContent.split('/').pop().replace(/\D/g, '');
    dmz.click();
    check('ticking a folder selects its whole subtree', await waitFor(async () => (await sel()) === before + dmzCount), (await sel()) + ' vs ' + (before + dmzCount));
    document.querySelector('input[data-act="treeSel"][data-path="DMZ"]').click();
    check('unticking deselects it again', await waitFor(async () => (await sel()) === before));

    document.querySelector('.tnode[data-path="DMZ"]').click();
    await sleep(150);
    const boxes = () => [...document.querySelectorAll('#view tbody input[data-act="sel"]')];
    check('clicking a folder filters the table', boxes().length === dmzCount, boxes().length);
    boxes()[0].click();
    await sleep(150);
    boxes()[4].dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, shiftKey: true }));
    check('shift-click selects the whole range', await waitFor(async () => (await sel()) === before + 5), (await sel()) - before);
    const t0 = performance.now();
    type('#sel-q', 'zzz-no-such-vm');
    await waitFor(() => boxes().length === 0, 3000, 20);
    H.timings['search to empty'] = Math.round(performance.now() - t0);
    check('search narrows to nothing', boxes().length === 0);
    type('#sel-q', '');
    click('.tnode[data-all]');
    await sleep(200);
    check('pager present when there are many VMs', document.querySelector('.pager'));
    const next = document.querySelector('.pager [data-act="page"][data-page="1"]');
    if (next) { next.click(); await sleep(150); check('page 2 renders rows', boxes().length > 0); }
    // tidy up: deselect the DMZ VMs we picked
    await POST('/api/select', { morefs: (await GET('/api/discovered')).vms.filter((v) => v.folder === 'DMZ').map((v) => v.moref), selected: false });
    check('select page never broke', !brokeView());
  },

  async storage() {
    // Select shows every VM's storage policy against its namespace: a column, a summary, a filter, and the
    // disk-by-disk reason one click away -- not only a line in the discover log.
    await open('select');
    const d = (await GET('/api/discovered')).vms;
    const by = (n) => d.find((v) => v.name === n);
    check('every VM carries a storage breakdown', d.every((v) => v.storage && v.storage.parts && v.storage.parts.length));
    check('some VMs pass', d.some((v) => v.storage_verdict === 'pass'));
    const nc = by('app-004'), wrong = by('db-002');
    check('a VM vCenter calls non compliant fails, whatever the namespace', nc && nc.storage_verdict === 'fail', nc && nc.storage_verdict);
    check('a VM on a policy its namespace does not offer fails', wrong && wrong.storage_verdict === 'fail', wrong && wrong.storage_verdict);
    check('the column and the summary bar are on the page', document.querySelector('#view th') && /Storage/.test(document.querySelector('#view thead').textContent) && document.querySelector('#view .storagebar'));
    check('the summary counts failures', /fail/.test(document.querySelector('#view .storagebar').textContent));
    const filt = document.querySelector('select[data-k="storage"]');
    check('there is a storage filter', filt);
    filt.value = 'fail'; filt.dispatchEvent(new Event('change', { bubbles: true }));
    await waitFor(() => [...document.querySelectorAll('#view tbody .stag')].every((b) => /fail/.test(b.textContent)));
    const tags = [...document.querySelectorAll('#view tbody .stag')];
    check('the filter lists only failing VMs', tags.length >= 3 && tags.every((b) => /fail/.test(b.textContent)), tags.length);
    type('#sel-q', 'app-004');
    const rowTag = (name) => { const tr = [...document.querySelectorAll('#view tbody tr:not(.subrow)')].find((r) => r.querySelector('.vm-name') && r.querySelector('.vm-name').childNodes[0].textContent.trim() === name); return tr && tr.querySelector('.stag'); };
    const tag = await waitFor(() => rowTag('app-004'), 4000);
    check('a failing VM shows its first reason under the tag', tag && tag.closest('td').querySelector('.stag-why') && tag.closest('td').querySelector('.stag-why').textContent.length > 5);
    tag.click();
    const sub = await waitFor(() => document.querySelector('#view tr.subrow'), 3000);
    check('clicking the tag opens the disk-by-disk detail', sub && /Hard disk 1/.test(sub.textContent) && /VM home/.test(sub.textContent));
    check('the detail shows the vCenter cause for the failing disk', sub && /Space Efficiency/.test(sub.textContent), sub && sub.textContent.slice(0, 300));
    check('the detail names the datastore', sub && /vsanDatastore|DS2-Thick/.test(sub.textContent));
    check('the detail says where the target namespace came from, or that there is none yet', sub && /Target namespace:\s*(\S+ from (maps|queue|set in Select)|none yet)/.test(sub.textContent), sub && sub.textContent.slice(0, 200));
    type('#sel-q', 'db-002');
    const t2 = await waitFor(() => rowTag('db-002'), 4000);
    t2 && t2.click();
    const sub2 = await waitFor(() => [...document.querySelectorAll('#view tr.subrow')].find((r) => /Bronze/.test(r.textContent)), 3000);
    check('a queued VM names its target namespace and what it offers', sub2 && /Target namespace:/.test(sub2.textContent) && /offers:/.test(sub2.textContent) && /Gold/.test(sub2.textContent), sub2 && sub2.textContent.slice(0, 250));
    check('a wrong-policy disk says the policy and that the namespace does not offer it', sub2 && /Bronze/.test(sub2.textContent) && /not offered/.test(sub2.textContent), sub2 && sub2.textContent.slice(0, 300));
    check('the policies each namespace offers are listed, with limits', /Storage policies each namespace offers/.test(document.querySelector('#view').textContent) && /Gold/.test(document.querySelector('#view').textContent) && /GiB/.test(document.querySelector('#view').textContent));
    check('nothing is injected by the storage column', noInjection());
    // Readiness knows the disk and device oddities too -- advisory, so none of them is a block.
    const finds = (n) => (by(n) || {}).findings || [];
    check('a snapshot delta disk is flagged', finds('app-008').includes('The VM has a snapshot'), JSON.stringify(finds('app-008')));
    check('a serial port is flagged', finds('web-009').includes('Serial port, parallel port or floppy attached'));
    check('a floppy is flagged', finds('db-010').includes('Serial port, parallel port or floppy attached'));
    check('a huge disk is flagged as large', finds('svc-015').includes('A large VM'));
    check('and none of them grades the VM "likely to fail"', ['app-008', 'web-009', 'db-010', 'svc-015'].every((n) => by(n).readiness !== 'block'), ['app-008', 'web-009', 'db-010', 'svc-015'].map((n) => by(n).readiness).join(','));
    check('the Execute plan can render a storage-quota warning', String(quotaNote({ quota: [{ namespace: 'prod-web-ns1', policy_name: 'Gold', vms: 3, need_gib: 300, reserved_gib: 0, limit_gib: 250, over_by_gib: 50 }] })).length > 20);
    type('#sel-q', '');
    filt.value = ''; filt.dispatchEvent(new Event('change', { bubbles: true }));

    // The "Show them" shortcut used to leave no way back once a folder was picked: the bar's own
    // bad-count could read zero for that folder while the global filter stayed on, hiding VMs that
    // actually pass. A filter-chips row (and a bar-local exit) must make this recoverable.
    const dmzTotal = d.filter((v) => v.folder === 'DMZ' || (v.folder || '').startsWith('DMZ/')).length;
    document.querySelector('.storagebar [data-act="storageSet"][data-k="problem"]').click();
    await waitFor(() => document.querySelector('.filterchips'));
    check('picking "Show them" raises a filter chip', /fail or unknown/.test(document.querySelector('.filterchips').textContent));
    check('every visible row is fail or unknown', [...document.querySelectorAll('#view tbody .stag')].every((b) => /fail|unknown/.test(b.textContent)));
    document.querySelector('.tnode[data-path="DMZ"]').click();
    await sleep(150);
    check('the storage chip survives picking a folder (no silent reset)', /fail or unknown/.test(document.querySelector('.filterchips').textContent));
    check('a folder chip appears alongside it', /Folder: DMZ/.test(document.querySelector('.filterchips').textContent));
    const intersected = S.view.rows.length;
    check('the two filters intersect: at most the folder\'s own VMs', intersected <= dmzTotal, intersected + ' vs ' + dmzTotal);
    const storageChipX = [...document.querySelectorAll('.filterchips .chip.fchip')].find((c) => /fail or unknown/.test(c.textContent)).querySelector('.x');
    storageChipX.click();
    await sleep(150);
    check('clicking the chip\'s × drops only the storage filter', !/fail or unknown/.test(document.querySelector('.filterchips').textContent) && /Folder: DMZ/.test(document.querySelector('.filterchips').textContent));
    check('the folder\'s passing VMs reappear', S.view.rows.length === dmzTotal, S.view.rows.length + ' vs ' + dmzTotal);

    // The bar's own exit (next to where the filter was turned on) must work even when its
    // bad-count for the current context is zero.
    document.querySelector('.storagebar [data-act="storageSet"][data-k="problem"]').click();
    await sleep(150);
    const showAll = document.querySelector('.storagebar [data-act="storageSet"][data-k=""]');
    check('the storage bar offers its own way out while the filter is on', showAll);
    showAll.click();
    await sleep(150);
    check('and it clears the filter', !document.querySelector('.filterchips') || !/fail or unknown/.test(document.querySelector('.filterchips').textContent));

    // Clear filters wipes every narrowing filter at once, back to the page's own defaults.
    // (mount() replaces the whole markup on a change, so re-query the select instead of
    // reusing the earlier `filt` reference -- it may be a detached node by now.)
    document.querySelector('.tnode[data-path="DMZ"]').click();
    const filtNow = document.querySelector('select[data-k="storage"]');
    filtNow.value = 'fail'; filtNow.dispatchEvent(new Event('change', { bubbles: true }));
    await sleep(150);
    const clearAll = document.querySelector('.filterchips [data-act="clearFilters"]');
    check('two active filters offer a single "Clear filters"', clearAll);
    clearAll.click();
    await sleep(150);
    check('Clear filters removes the chip row entirely', !document.querySelector('.filterchips'));
    check('and the full inventory is back', S.view.rows.length === d.length, S.view.rows.length + ' vs ' + d.length);
  },

  async stage() {
    await open('stage');
    const recs = () => S.view.preview.records;
    const n0 = recs().length;
    check('preview lists the selected VMs', n0 > 0, n0);
    // The queue already holds waves here, so new VMs default to the next one.
    const sel = await waitFor(() => document.querySelector('#stage-wave-mode'));
    const wc = S.view.preview.wave_choice;
    check('a wave choice for new VMs is offered', sel && wc, JSON.stringify(wc));
    if (sel && wc) {
      check('it defaults to the next wave', sel.value === 'next' && /Next wave \(\d+\)/.test(sel.selectedOptions[0].textContent), sel.value);
      // Where new VMs land is said plainly, and a map wave that will not be used is not shown.
      const covTxt = () => document.querySelector('#cov-folders').textContent;
      const waveInputs = () => document.querySelectorAll('.maptable input[data-col="wave"]').length;
      check('folder rows show where new VMs land', new RegExp('→ Wave ' + wc.next_wave + '\\b').test(covTxt()) && document.querySelector('#cov-folders .wave-dest'), covTxt().slice(0, 300));
      const fresh = recs().filter((r) => !r.queue_state).length, bar = document.querySelector('#stage-count').textContent;
      check('so does the Stage bar, for the VMs new to the queue',
        fresh ? new RegExp(fresh + ' new VMs? ready to stage → Wave ' + wc.next_wave + '\\b').test(bar) : /all already queued/.test(bar), bar);
      check('the maps\' wave columns are hidden while they do not decide', waveInputs() === 0, waveInputs());
      const chips = [...document.querySelectorAll('#stage-preview .chip')].map((x) => x.textContent.replace(/\s+/g, ' ').trim());
      check('the by-wave chips say what they count', chips.some((t) => /^Wave \d+.* · \d+ (new )?VMs?/.test(t)), chips.slice(0, 4).join(' | '));
      check('and the folder map is titled without a wave', !/& wave/.test(document.querySelector('#sec-folders h3').textContent));
      sel.value = 'maps'; sel.dispatchEvent(new Event('change', { bubbles: true }));
      check('as the maps say, the wave columns come back', await waitFor(() => waveInputs() > 0, 5000));
      check('and the rows show the map\'s own wave', /→ Wave \d/.test(covTxt()), covTxt().slice(0, 300));
      const s1 = document.querySelector('#stage-wave-mode');   // re-rendered on every change
      s1.value = 'wave'; s1.dispatchEvent(new Event('change', { bubbles: true }));
      const num = await waitFor(() => document.querySelector('#def-wave'));
      check('Wave… asks for a number, starting at the next wave', num && +num.value === wc.next_wave, num && num.value);
      const s2 = document.querySelector('#stage-wave-mode');
      s2.value = 'maps'; s2.dispatchEvent(new Event('change', { bubbles: true }));   // the map edits below include a wave
      await waitFor(() => waveInputs() > 0, 5000);
    }
    const rowsBefore = S.view.fr.length;
    click('[data-act="addRow"][data-m="f"]:not([data-key])');
    const i = rowsBefore;
    // the page also loads the legacy vCenter's state: wait for the row rather than a fixed time
    check('a new map row appears', await waitFor(() => document.querySelector('#f-' + i + '-folder'), 5000));
    type('#f-' + i + '-folder', 'Production');
    type('#f-' + i + '-namespace', 'zz-stress-ns');
    check('a new map row re-previews live', await waitFor(() => recs().some((r) => r.namespace === 'zz-stress-ns'), 8000), recs().map((r) => r.namespace).slice(0, 3));
    check('coverage reflects the unsaved row', await waitFor(() => document.querySelector('#cov-folders').textContent.includes('zz-stress-ns')));
    check('unsaved-edits warning shows', document.querySelector('#stage-dirty').textContent.includes('unsaved'));
    type('#f-' + i + '-wave', 'soon');
    check('a bad wave is reported, not crashed', await waitFor(() => document.querySelector('#stage-preview .note.bad'), 8000));
    click('[data-act="delRow"][data-m="f"][data-i="' + i + '"]');
    check('removing the row restores the preview', await waitFor(() => !recs().some((r) => r.namespace === 'zz-stress-ns') && !document.querySelector('#stage-preview .note.bad'), 8000));
    const mapsBefore = (await GET('/api/maps')).folder.rows.length;
    click('[data-act="saveMaps"]');
    await sleep(600);
    check('saving unchanged maps keeps them intact', (await GET('/api/maps')).folder.rows.length === mapsBefore);

    // namespaces from the Supervisor, suggested while mapping: a folded reference, counts in its summary
    const tgt = () => document.querySelector('.nsbar details.tgt');
    const tgtSum = () => (tgt() ? tgt().querySelector('summary').textContent.replace(/\s+/g, ' ') : '');
    check('what you can map to starts folded away', tgt() && !tgt().open);
    check('its summary counts what is there', await waitFor(() => /\d+ namespaces?/.test(tgtSum()) && /\d+ subnets?/.test(tgtSum()) && /\d+ portgroups?/.test(tgtSum()), 10000), tgtSum());
    tgt().querySelector('summary').click();
    check('one click unfolds it', await waitFor(() => tgt() && tgt().open, 3000));
    const chip = await waitFor(() => document.querySelector('.nsbar .nschip'), 10000);
    check('the Supervisor\'s namespaces are listed while mapping', chip && /prod-web-ns1/.test(document.querySelector('.nsbar').textContent),
      document.querySelector('.nsbar') && document.querySelector('.nsbar').textContent.slice(0, 160));
    check('system namespaces are left out', !/kube-system|vmware-system|svc-/.test(document.querySelector('.nsbar').textContent));
    const nsOpts = [...document.querySelectorAll('#ns-options option, #ns-list option, #pg-options option, #subnet-options option')];
    check('every namespace field suggests them', nsOpts.some((o) => o.value === 'prod-db-ns2'));
    // Some browsers show an option's label in place of its value: the name itself must be what shows.
    check('the suggestions show the namespace names themselves', nsOpts.length && nsOpts.every((o) => !o.hasAttribute('label') && (!o.textContent || o.textContent === o.value)),
      nsOpts.slice(0, 3).map((o) => o.value + '/' + o.label).join(' '));
    click('[data-act="addRow"][data-m="f"]:not([data-key])');
    const k = await waitFor(() => { const i = S.view.fr.length - 1; return document.getElementById('f-' + i + '-namespace') ? i + 1 : 0; }) - 1;
    document.getElementById('f-' + k + '-namespace').focus();
    const pick = [...document.querySelectorAll('.nsbar .nschip')].find((x) => x.dataset.ns === 'dmz-ns3');
    pick.click();
    check('clicking a namespace fills the field you were in', await waitFor(() => S.view.fr[k].namespace === 'dmz-ns3', 3000), S.view.fr[k].namespace);
    type('#f-' + k + '-namespace', 'prod-web-nsl');
    check('a namespace not on the Supervisor is flagged as you type', document.getElementById('f-' + k + '-namespace').classList.contains('unknown'));
    check('with a reason', /Supervisor|kubeconfig/.test(document.getElementById('f-' + k + '-namespace').title));
    check('and listed above the maps', await waitFor(() => { S.view.render(); return /prod-web-nsl/.test((document.querySelector('.nsbar .note.warn') || {}).textContent || ''); }, 4000));
    tgt().querySelector('summary').click();
    await waitFor(() => !tgt().open, 3000);
    const w = document.querySelector('.nsbar .note.warn');
    check('a misspelt name is still reported with the list folded', w && w.offsetParent && /prod-web-nsl/.test(w.textContent));
    tgt().querySelector('summary').click();
    await waitFor(() => tgt().open, 3000);
    click('[data-act="delRow"][data-m="f"][data-i="' + k + '"]');
    await waitFor(() => S.view.fr.length === k, 3000);

    // portgroups from the last discovery, subnets from the Supervisor
    const pgChip = await waitFor(() => [...document.querySelectorAll('.nsbar .pgchip')].find((x) => x.dataset.name === 'VLAN300-Spare'), 10000);
    check('every vCenter portgroup is listed, even one no VM uses', pgChip);
    const sbChip = await waitFor(() => [...document.querySelectorAll('.nsbar .sbchip')].find((x) => x.dataset.name === 'subnet-vlan197'), 10000);
    check('the Supervisor\'s subnets are listed with their namespace', sbChip && /^(prod-web-ns1|prod-db-ns2|dmz-ns3)$/.test((sbChip.querySelector('small') || {}).textContent || ''), sbChip && sbChip.textContent);
    check('portgroup and subnet fields suggest them', document.querySelector('#pg-options option[value="VLAN300-Spare"]') && document.querySelector('#subnet-options option[value="subnet-vlan200"]'));
    check('the portgroup and subnet columns are wired to them', document.getElementById('n-0-portgroup').getAttribute('list') === 'pg-options' && document.getElementById('n-0-subnet').getAttribute('list') === 'subnet-options');
    document.getElementById('stage-wave-mode').focus();   // no portgroup field in focus: the click adds a row
    const nBefore = S.view.nr.length;
    pgChip.click();
    check('clicking an unmapped portgroup adds it to the portgroup map', await waitFor(() => S.view.nr.length === nBefore + 1 && S.view.nr[nBefore].portgroup === 'VLAN300-Spare', 3000));
    check('and puts you in its subnet field', await waitFor(() => document.activeElement && document.activeElement.id === 'n-' + nBefore + '-subnet', 3000), document.activeElement && document.activeElement.id);
    [...document.querySelectorAll('.nsbar .sbchip')].find((x) => x.dataset.name === 'subnet-dmz').click();
    check('clicking a subnet fills the subnet field you are in', await waitFor(() => S.view.nr[nBefore].subnet === 'subnet-dmz', 3000), S.view.nr[nBefore].subnet);
    type('#n-' + nBefore + '-subnet', 'subnet-dmx');
    check('a subnet not on the Supervisor is flagged', document.getElementById('n-' + nBefore + '-subnet').classList.contains('unknown'));
    type('#n-' + nBefore + '-portgroup', 'VLAN9*');
    check('a portgroup pattern that matches nothing is flagged', document.getElementById('n-' + nBefore + '-portgroup').classList.contains('unknown'));
    type('#n-' + nBefore + '-portgroup', 'vlan3*');
    check('a pattern matches portgroups case-insensitively, as staging does', !document.getElementById('n-' + nBefore + '-portgroup').classList.contains('unknown'));
    document.getElementById('stage-wave-mode').focus();
    [...document.querySelectorAll('.nsbar .sbchip')][0].click();
    check('a subnet click with no subnet field in focus explains what to do', await waitFor(() => [...document.querySelectorAll('.toast')].some((x) => /Subnet field first/.test(x.textContent)), 3000));
    click('[data-act="delRow"][data-m="n"][data-i="' + nBefore + '"]');
    await waitFor(() => S.view.nr.length === nBefore, 3000);

    // hundreds of names: the filter narrows every row, and keeps the field you were in
    const sub0 = S.view.nr[0].subnet;
    document.getElementById('n-0-subnet').focus();
    const tq = document.getElementById('tgt-q');
    tq.focus();
    tq.value = 'vlan210';
    tq.dispatchEvent(new Event('input', { bubbles: true }));
    const narrowed = await waitFor(() => {
      const sb = [...document.querySelectorAll('.nsbar .sbchip')];
      return sb.length && sb.every((x) => /vlan210/.test(x.dataset.name)) && !document.querySelector('.nsbar [data-act="pickNs"]') ? sb : null;
    }, 3000);
    check('the filter narrows the lists as you type', narrowed, [...document.querySelectorAll('.nsbar .sbchip')].map((x) => x.dataset.name).join(','));
    check('a row with no match says so', /no match/.test(document.querySelector('.nsbar').textContent));
    check('typing in the filter keeps your place', document.activeElement && document.activeElement.id === 'tgt-q', (document.activeElement || {}).id);
    if (narrowed) narrowed[0].click();
    check('a filtered name still fills the field you were in', await waitFor(() => S.view.nr[0].subnet === 'subnet-vlan210', 3000), S.view.nr[0].subnet);
    type('#n-0-subnet', sub0);
    const tq2 = document.getElementById('tgt-q');
    tq2.value = '';
    tq2.dispatchEvent(new Event('input', { bubbles: true }));
    await waitFor(() => document.querySelector('.nsbar .nschip'), 3000);

    // two maps disagree about a VM's namespace
    const ni = S.view.nr.findIndex((r) => r.portgroup === 'DMZ-Uplink');   // the Databases VMs' network in the fake vCenter
    if (ni >= 0) {
      type('#n-' + ni + '-namespace', 'prod-web-ns1');
      const conflict = await waitFor(() => [...document.querySelectorAll('#stage-preview details.note.warn')].find((d) => /conflicting namespace/.test(d.textContent)), 8000);
      check('a portgroup entry that disagrees with the folder map is reported', conflict, S.view.preview.ns_conflicts && S.view.preview.ns_conflicts.length);
      check('the folder map still wins', S.view.preview.records.filter((r) => r.folder === 'Databases').every((r) => r.namespace === 'prod-db-ns2'));
      check('each conflict names both sources', conflict && /folder map/.test(conflict.textContent) && /portgroup map \(DMZ-Uplink\)/.test(conflict.textContent));
      type('#n-' + ni + '-namespace', '');
      check('clearing it clears the warning', await waitFor(() => !(S.view.preview.ns_conflicts || []).length, 8000));
    }

    // a folder renamed in vCenter leaves its entry behind (lab, 2026-10-07): flagged, and removable
    const live = S.view.fr.length;
    check('the saved folder entries match discovered folders', !document.querySelector('#stale-note-f') &&
      ![...document.querySelectorAll('.maptable input[data-col="folder"]')].some((x) => x.classList.contains('unknown')));
    click('[data-act="addRow"][data-m="f"]:not([data-key])');
    await waitFor(() => document.getElementById('f-' + live + '-folder'), 3000);
    type('#f-' + live + '-folder', 'migration-wave3');
    type('#f-' + live + '-namespace', 'prod-web-ns1');
    const staleIn = () => document.getElementById('f-' + live + '-folder');
    check('an entry matching no discovered folder is flagged', await waitFor(() => staleIn() && staleIn().classList.contains('unknown'), 8000));
    check('with a reason', staleIn() && /renamed or moved/.test(staleIn().title), staleIn() && staleIn().title);
    const note = await waitFor(() => document.querySelector('#stale-note-f'), 3000);
    check('and named in a note above the map', note && /1 entry matches no folder/.test(note.textContent) && /migration-wave3/.test(note.textContent), note && note.textContent.slice(0, 200));
    check('the folders section asks for attention', await waitFor(() => document.querySelector('#sec-folders').classList.contains('warn'), 3000), document.querySelector('#sec-folders').className);
    click('#stale-note-f [data-act="dropStale"]');
    check('Remove takes out that entry only', await waitFor(() => S.view.fr.length === live && !S.view.fr.some((r) => r.folder === 'migration-wave3'), 3000), S.view.fr.map((r) => r.folder).join(','));
    check('and the note goes', await waitFor(() => !document.querySelector('#stale-note-f'), 8000));

    // Re-discovering refreshes the vCenter-sourced namespace/subnet suggestions
    // instead of serving what this page session cached before the pass -- the
    // interaction this feature was asked to cover. startJob (not a
    // bare POST) is what a real Discover click does: it also starts following
    // the job so jobFinished fires even for a pass this quick. The view is on
    // this page throughout, so its own onJobDone/refreshView immediately asks
    // again -- a transient null is not reliably observable, so this checks
    // the outcome instead: a genuinely new promise, not the one from before.
    await waitFor(() => CNS.data, 5000);
    const promiseBefore = CNS.p, subnetPromiseBefore = CSN.p;
    check('the namespace/subnet suggestion memos are set before a re-discovery', promiseBefore && subnetPromiseBefore);
    const job = await startJob('discover', {}, true);
    check('a re-discovery starts from here (no server/user/password needed again)', job && job.id, JSON.stringify(job));
    if (job) {
      await waitFor(async () => (await GET('/api/jobs/' + job.id)).status !== 'running', 30000);
      check('its completion replaces the cached suggestion promises with fresh ones',
        await waitFor(() => CNS.p && CNS.p !== promiseBefore && CSN.p && CSN.p !== subnetPromiseBefore, 8000),
        'same CNS.p? ' + (CNS.p === promiseBefore) + ' same CSN.p? ' + (CSN.p === subnetPromiseBefore));
    }
    check('stage view never broke', !brokeView());
  },

  async waves() {
    await open('waves');
    // Name wave 1 with the pencil; the name shows on the column and wherever wave 1 is listed.
    click('[data-act="editWave"][data-w="1"]');
    const nameIn = await waitFor(() => document.querySelector('.modal [data-field="name"]'));
    check('the pencil opens the wave description', nameIn);
    if (nameIn) {
      type(nameIn, 'Tenant <b>Acme</b>');
      type(document.querySelector('.modal [data-field="notes"]'), 'CAB-1234\nowner: j.smith');
      click('.modal [data-m="yes"]');
      check('the wave shows its name', await waitFor(() => [...document.querySelectorAll('.wave-name')].some((x) => x.textContent === 'Tenant <b>Acme</b>'), 5000));
      check('a wave name is text, never markup', noInjection() && !document.querySelector('.wave-name b'));
      check('the notes show under it', /CAB-1234/.test(document.querySelector('.wcol .wave-notes').textContent));
      await open('overview');
      check('the overview labels the wave by name', await waitFor(() => /Wave 1 · Tenant <b>Acme<\/b>/.test(document.querySelector('#view').textContent), 5000));
      await open('waves');
    }
    click('[data-act="expand"][data-on="1"]');
    await sleep(200);
    const src = document.querySelector('.vmrow[draggable="true"]');
    check('there is a movable VM', src);
    if (!src) return;
    const moref = src.dataset.moref;
    const target = +document.querySelector('.wcol.new').dataset.dropwave;
    const dt = new DataTransfer();
    src.dispatchEvent(new DragEvent('dragstart', { bubbles: true, dataTransfer: dt }));
    const col = document.querySelector('.wcol.new');
    col.dispatchEvent(new DragEvent('dragover', { bubbles: true, cancelable: true, dataTransfer: dt }));
    check('drop target highlights', col.classList.contains('drop'));
    col.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt }));
    const vmWave = async () => (await GET('/api/vms/' + encodeURIComponent(moref))).vm.wave;
    check('dragging a VM to "New wave" moves it', await waitFor(async () => (await vmWave()) === target, 8000), await vmWave());
    check('a new column appears for it', await waitFor(() => document.querySelector('.wcol[data-dropwave="' + target + '"] .wave-no')));
    // drag a whole folder group back into wave 1
    click('[data-act="expand"][data-on="1"]');
    await sleep(200);
    const grp = document.querySelector('.wcol[data-dropwave="' + target + '"] .fgroup-h[data-drag="group"]');
    const dt2 = new DataTransfer();
    grp.dispatchEvent(new DragEvent('dragstart', { bubbles: true, dataTransfer: dt2 }));
    const w1 = document.querySelector('.wcol[data-dropwave="1"]');
    w1.dispatchEvent(new DragEvent('dragover', { bubbles: true, cancelable: true, dataTransfer: dt2 }));
    w1.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt2 }));
    check('dragging a folder group moves it back', await waitFor(async () => (await vmWave()) === 1, 8000));
    // swapping a wave that has committed VMs must be refused with an explanation
    const lockedCol = [...document.querySelectorAll('.wcol[data-dropwave]')].find((c) => /locked/.test(c.textContent));
    if (lockedCol) {
      const btn = lockedCol.querySelector('[data-act="swap"]:not([disabled])');
      if (btn) {
        btn.click();
        const t = await waitFor(() => [...document.querySelectorAll('.toast.bad')].find((x) => /cannot be swapped/.test(x.textContent)), 8000);
        check('swapping a wave with locked VMs is refused, explained', t);
      }
    }
    // selection + "Move to wave" via the modal
    const pick = document.querySelector('.vmrow input[data-act="pick"]:not([disabled])');
    pick.click();
    await sleep(100);
    click('[data-act="moveSel"]');
    const input = await waitFor(() => document.querySelector('.modal input[data-field="wave"]'));
    check('move-to-wave asks for a wave', input);
    type(input, '0');
    click('.modal [data-m="yes"]');
    check('wave 0 is rejected with a warning', await waitFor(() => [...document.querySelectorAll('.toast.warn')].some((x) => /1 or higher/.test(x.textContent)), 5000));
    check('waves view never broke', !brokeView() && noInjection());
  },

  async execute() {
    await open('execute');
    let since = await jobIds();
    click('[data-act="preflight"]');
    const pf = await waitJob('preflight', since);
    check('preflight ran from the button', pf && pf.status === 'succeeded', pf && pf.status);
    check('its checklist renders', await waitFor(() => document.querySelectorAll('.checks .checkrow.ok').length >= 3, 15000));

    await open('execute', 'stage=precheck&waves=2');
    const before = await counts();
    check('the plan shows batches for wave 2', await waitFor(() => document.querySelector('#ex-plan table'), 8000));
    check('the plan names the VMs in the run', /VMs in this run:/.test(document.querySelector('#ex-plan').textContent));
    // Held-back VMs are explained where they would have run: a cause, why, the fix and the VMs.
    const held = await waitFor(() => document.querySelector('#ex-held .held-g[data-code="sp_not_offered"]'), 5000);
    check('held-back VMs are explained on Execute, with a cause and a fix', held && /does not offer/.test(held.textContent) && held.querySelector('.held-fix') && /db-002/.test(held.textContent), held && held.textContent.slice(0, 200));
    check('the explanation names the policy and what the namespace offers', held && /'?Bronze'?|pol-bronze/.test(held.textContent) && /offers/.test(held.textContent));
    // The catalog read: namespaces, subnets and policies from vCenter without reading VMs; the wrong-policy VMs stay held.
    const catKnown = await jobIds();
    click('#ex-held [data-act="readCatalog"]');
    const catJob = await waitJob('catalog', catKnown);
    check('"Re-read namespaces & policies" runs as a job and succeeds', catJob && catJob.status === 'succeeded', catJob && (catJob.error || catJob.status));
    check('and the VMs on the wrong policy are still explained afterwards', await waitFor(() => document.querySelector('#ex-held .held-g[data-code="sp_not_offered"]'), 8000));
    if (!document.querySelector('#pane.collapsed')) click('#pane [data-act="togglePane"]');
    click('[data-act="start"]');
    const yes = await waitFor(() => document.querySelector('.modal [data-m="yes"]'));
    check('precheck asks for confirmation', yes);
    since = await jobIds();
    yes.click();
    check('a new job leaves a collapsed pane collapsed, with the rail showing it', await waitFor(() => document.querySelector('#pane.collapsed.live .rail .spinner'), 5000));
    check('the sidebar toggle is not a second active page', document.querySelectorAll('#nav .nav-item.active').length <= 1 && !document.querySelector('#nav [data-act="togglePane"].active'));
    click('#pane .rail');
    check('opening the pane shows the running job, with Stop', await waitFor(() => document.querySelector('#pane #pane-log .ln') && document.querySelector('#pane [data-act="stopJob"]'), 8000));
    const job = await waitJob('execute', since);
    check('precheck job finished', job && ['succeeded', 'warning'].includes(job.status), job && job.status);
    const after = await counts();
    check('VMs moved out of pending', (after.pending || 0) < (before.pending || 0), JSON.stringify(after));
    check('the pane shows the finished job', await waitFor(() => { const pn = document.querySelector('#pane'); if (pn.classList.contains('collapsed')) click('#pane .rail'); return /finished|warnings/.test(pn.textContent); }, 8000));
    // A precheck every VM passed flips the page to Import for the same waves; anything less stays put.
    const r = (job && job.result) || {};
    const allPassed = job && job.status === 'succeeded' && r.applied > 0 && !r.failed && r.succeeded === r.applied;
    const flipped = await waitFor(() => document.querySelector('#ex-flipped'), allPassed ? 8000 : 3000);
    const stageOn = () => (document.querySelector('[data-act="stage"].on') || {}).dataset;
    if (allPassed) {
      check('a precheck every VM passed flips the page to Import', flipped && stageOn().k === 'import', JSON.stringify(r));
      check('the flip keeps the precheck\'s waves', [...document.querySelectorAll('[data-act="wave"].on')].map((c) => c.dataset.w).join() === '2');
      check('the flip starts nothing', !(await GET('/api/pulse')).job);
      check('the import plan lists the prechecked VMs', await waitFor(() => document.querySelector('#ex-plan table'), 8000));
    } else {
      check('a precheck with failures stays on Precheck', !flipped && stageOn().k === 'precheck', JSON.stringify(r));
    }

    await open('execute', 'stage=import&waves=2');
    await waitFor(() => document.querySelector('[data-act="start"]:not([disabled])'), 8000);
    click('[data-act="start"]');
    const typed = await waitFor(() => document.querySelector('#modal-type'));
    check('import demands a typed confirmation', typed);
    check('the confirmation names every VM it will import', /VMs in this run:/.test(document.querySelector('.modal').textContent));
    const go = document.querySelector('.modal [data-m="yes"]');
    check('confirm starts disabled', go.disabled);
    type(typed, 'import');
    check('lower-case does not count', go.disabled);
    type(typed, 'IMPORT');
    check('exact word enables it', !go.disabled);
    since = await jobIds();
    go.click();
    const imp = await waitJob('execute', since);
    check('import job finished', imp && ['succeeded', 'warning'].includes(imp.status), imp && imp.status);
    // Step 6: one row per wave, finished or not; only a finished wave offers Clean up.
    await open('execute');
    const sec = await waitFor(() => document.querySelector('#sec-cleanup'), 8000);
    check('Execute ends with a clean-up step', sec && /Clean up finished waves/.test(sec.textContent));
    if (sec) {
      const rows = [...sec.querySelectorAll('tbody tr')];
      const wc = (await GET('/api/overview')).wave_cleanup;
      check('it lists every wave', rows.length === wc.length, rows.length + ' vs ' + wc.length);
      check('only finished waves offer Clean up', wc.every((w, i) => !!rows[i].querySelector('[data-act="cleanWave"]') === (w.finished && w.cleanable > 0)), JSON.stringify(wc));
    }
    check('execute view never broke', !brokeView());

    // Activity pane: a batch's VMs read as one timeline entry; a job's row follows that job in the Log tab.
    await open('execute');
    if (document.querySelector('#pane.collapsed')) click('#pane .rail');
    click('#pane [data-act="paneTab"][data-k="timeline"]');
    check('the timeline groups a batch\'s state changes', await waitFor(() => [...document.querySelectorAll('#pane #act-tl .tl-row')].some((r) => /\d+ VMs/.test(r.textContent)), 8000));
    const jobRow = document.querySelector('#pane #act-tl .tl-job');
    check('jobs appear in the timeline', jobRow);
    if (jobRow) {
      jobRow.click();
      check('picking a job switches to its log', await waitFor(() => document.querySelector('#pane-body[data-tab="log"]'), 5000));
      check('and shows its log', await waitFor(() => document.querySelectorAll('#pane-log .ln').length > 0, 5000));
    }
  },

  async drawers() {
    await open('queue');
    check('the queue offers a Held back filter', await waitFor(() => document.querySelector('#view [data-act="heldOnly"]'), 5000));
    click('[data-act="heldOnly"]');
    check('the held-back filter shows only those VMs', await waitFor(() => {
      const rows = [...document.querySelectorAll('#view tbody tr[data-act="vm"]')];
      return rows.length >= 2 && rows.every((r) => r.querySelector('.held-tag'));
    }, 4000));
    click('[data-act="heldOnly"]');
    click('#view tbody tr[data-act="vm"]');
    check('VM drawer shows history', await waitFor(() => document.querySelectorAll('.drawer .timeline .tl').length > 0));
    const b = document.querySelector('.drawer [data-act="batch"]');
    if (b) { b.click(); check('batch drawer opens from the VM drawer', await waitFor(() => document.querySelector('.drawer h2.mono'))); }
    click('.drawer [data-act="closeDrawer"]');
    check('close button closes', await waitFor(() => !document.querySelector('.drawer')));
    await open('batches');
    click('#view tbody tr[data-act="batch"]');
    check('batch drawer shows the manifest', await waitFor(() => [...document.querySelectorAll('.drawer pre')].some((p) => p.textContent.includes('ImportOperationBatch'))));
    click('.overlay');
    check('clicking outside closes', await waitFor(() => !document.querySelector('.drawer')));
    const showDel = document.querySelector('#b-showdel');
    if (showDel) {
      const before = document.querySelectorAll('#view tbody tr[data-act="batch"]').length;
      showDel.click();
      check('cleaned-up batches are hidden until asked for', await waitFor(() => document.querySelectorAll('#view tbody tr[data-act="batch"]').length > before, 5000));
    }
    await open('triage');
    const retry = document.querySelector('[data-act="gRetry"]');
    if (retry) {
      retry.click();
      check('retry asks first', await waitFor(() => document.querySelector('.modal')));
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
      check('Escape cancels the modal', await waitFor(() => !document.querySelector('.modal')));
    }

    // 2026-11-16 safeguards: Abandon must be refused (client-side, matching the
    // server's own abandon_targets) for rolling_back and rollback_failed, and
    // rollback_failed alone offers Release stuck rollback.
    window.vmDrawer('vm-9010');
    await waitFor(() => document.querySelector('.drawer h2'));
    check('Abandon is disabled for rolling_back', await waitFor(() =>
      document.querySelector('.drawer [data-act="d_abandon"]')?.disabled));
    check('no Release button for a VM still plainly rolling_back',
      !document.querySelector('.drawer [data-act="d_release_rollback"]'));
    click('.drawer [data-act="closeDrawer"]');
    await waitFor(() => !document.querySelector('.drawer'));

    window.vmDrawer('vm-9011');
    await waitFor(() => document.querySelector('.drawer h2'));
    check('Abandon is disabled for rollback_failed', await waitFor(() =>
      document.querySelector('.drawer [data-act="d_abandon"]')?.disabled));
    check('Release stuck rollback is offered for rollback_failed', await waitFor(() =>
      document.querySelector('.drawer [data-act="d_release_rollback"]')));
    click('.drawer [data-act="closeDrawer"]');
    await waitFor(() => !document.querySelector('.drawer'));

    // Same two checks on the batch drawer, which has its own Abandon/Release
    // wiring separate from the VM drawer's.
    window.batchDrawer('prod-web-ns1', 'fake-batch-ui');
    await waitFor(() => document.querySelector('.drawer h2'));
    check('batch drawer: Abandon is disabled while a member is still live', await waitFor(() =>
      document.querySelector('.drawer [data-act="b_abandon"]')?.disabled));
    check('batch drawer: Release stuck rollback is offered (one member is rollback_failed)',
      await waitFor(() => document.querySelector('.drawer [data-act="b_release_rollback"]')));
    click('.drawer [data-act="closeDrawer"]');
    await waitFor(() => !document.querySelector('.drawer'));
  },

  async resilience() {
    const real = window.fetch.bind(window);
    let mode = 'down';
    window.fetch = (u, o) => {
      const url = String(u);
      if (mode === 'down' && url.includes('/api/')) return Promise.reject(new TypeError('Failed to fetch'));
      if (mode === '500' && url.includes('/api/triage')) return Promise.resolve(new Response('{"error":"boom from the server"}', { status: 500, headers: { 'Content-Type': 'application/json' } }));
      if (mode === '502' && url.includes('/api/batches')) return Promise.resolve(new Response('<html>Bad Gateway</html>', { status: 502, statusText: 'Bad Gateway' }));
      return real(u, o);
    };
    location.hash = '#/queue';
    check('an unreachable console shows a clear message', await waitFor(() => /not reachable/.test(document.querySelector('#view').textContent), 10000));
    check('a connection-lost banner appears', await waitFor(() => !document.querySelector('#offline').hidden, 15000));
    await sleep(5000);
    mode = 'up';
    const seen = S.pulse;
    check('the pulse recovers once the server is back', await waitFor(() => S.pulse !== seen, 15000));
    check('the banner clears on reconnect', await waitFor(() => document.querySelector('#offline').hidden, 15000));
    check('pages load again', await open('queue'));
    mode = '500';
    location.hash = '#/triage';
    check('a server error is shown, not thrown', await waitFor(() => /boom from the server/.test(document.querySelector('#view').textContent), 10000));
    mode = '502';
    location.hash = '#/batches';
    check('a proxy error page (non-JSON) is handled', await waitFor(() => /502/.test(document.querySelector('#view').textContent), 10000));
    mode = 'up';
    check('and everything works afterwards', await open('overview'));
  },

  async terms() {
    check('the terms of use come first, in front of everything', await waitFor(() => document.querySelector('#terms-gate .tg-card'), 15000));
    check('the console behind is hidden and inert', document.body.classList.contains('terms-gated') && document.getElementById('app').hasAttribute('inert'));
    check('nothing else was loaded', !S.info);
    if (HP.get('narrow')) {
      const r = document.querySelector('.tg-card').getBoundingClientRect();
      check('the terms fit a phone screen', r.left >= -1 && r.right <= innerWidth + 2, Math.round(r.left) + '..' + Math.round(r.right) + ' in ' + innerWidth);
    }
    const refused = await fetch('/api/pulse', { headers: { 'X-VCFA-Token': HP.get('t') } });
    check('the server refuses every other call (451)', refused.status === 451, refused.status);
    check('the short version is listed', document.querySelectorAll('#terms-gate .tg-short li').length >= 4);
    check('Accept starts disabled', document.querySelector('#tg-accept').disabled);
    check('the statements wait until the terms are read', document.querySelector('[data-tg-c]').disabled);
    click('[data-tg-decline]');
    check('Decline leaves the console unusable', await waitFor(() => /Terms not accepted/.test(document.querySelector('#terms-gate').textContent), 5000) && !S.info);
    click('[data-tg-again]');
    check('and the terms can be read again', await waitFor(() => document.querySelector('#tg-scroll'), 5000));
    click('[data-tg-tab="license"]');
    check('the licence can be read in the gate', await waitFor(() => /Apache License/.test(document.querySelector('#tg-scroll').textContent), 10000));
    click('[data-tg-tab="thirdparty"]');
    check('so can the third-party notices', await waitFor(() => /PyInstaller/.test(document.querySelector('#tg-scroll').textContent), 10000));
    click('[data-tg-tab="terms"]');
    await waitFor(() => /Limitation of liability/.test(document.querySelector('#tg-scroll').textContent), 5000);
    const sc = document.querySelector('#tg-scroll');
    sc.scrollTop = sc.scrollHeight;
    sc.dispatchEvent(new Event('scroll'));
    check('reading to the end unlocks the statements', await waitFor(() => !document.querySelector('[data-tg-c]').disabled, 5000));
    document.querySelectorAll('[data-tg-c]').forEach((x) => { x.checked = true; x.dispatchEvent(new Event('change', { bubbles: true })); });
    type('#tg-name', 'Harness Person');
    type('#tg-phrase', 'i accept');
    check('the phrase must be typed exactly', document.querySelector('#tg-accept').disabled);
    type('#tg-phrase', 'I ACCEPT');
    check('everything filled in: Accept is enabled', !document.querySelector('#tg-accept').disabled);
    click('#tg-accept');
    check('accepting opens the console', await waitFor(() => S.info && S.view && S.view.loaded && !document.querySelector('#terms-gate'), 20000));
    check('the console is usable again', !document.body.classList.contains('terms-gated') && !document.getElementById('app').hasAttribute('inert'));
    const st = await GET('/api/legal');
    check('the acceptance is recorded with the name', st.accepted && st.record.name === 'Harness Person', JSON.stringify(st.record));
    await open('help');
    check('Help shows who accepted the terms', /Harness Person/.test(document.querySelector('#view').textContent));
    await open('help', 'doc=license');
    check('the licence is in Help', /Apache License/.test(document.querySelector('#view').textContent));
  },

  async token() {
    check('a wrong token shows the gate', await waitFor(() => document.querySelector('#token-in'), 10000));
    type('#token-in', 'http://127.0.0.1:1/#t=' + HP.get('t'));
    click('[data-act="setToken"]');
    check('pasting the whole link works', await waitFor(() => S.info && S.view && S.view.loaded, 15000));
    check('the gate is gone', !document.querySelector('#token-in'));
  },

  async signin() {
    await open('overview');
    const made = await POST('/api/users', { name: 'sam', role: 'operator', password: 'sam has a password' });
    check('a person with a password gets no link', made.token === '');
    click('[data-act="signOut"]');
    check('signing out shows the gate', await waitFor(() => document.querySelector('#login-name'), 10000));
    check('the stored token is forgotten', !localStorage.getItem('vcfa-token'));
    type('#login-name', 'sam');
    type('#login-pw', 'not the password');
    click('[data-act="signIn"]');
    check('a wrong password is explained on the gate', await waitFor(() => /wrong name or password/.test(document.querySelector('#login-err').textContent), 10000));
    check('the password box is cleared', document.querySelector('#login-pw').value === '');
    type('#login-pw', 'sam has a password');
    click('[data-act="signIn"]');
    check('the right password signs in (the terms come first for a new person)',
      await waitFor(() => document.querySelector('#terms-gate') && S.token && S.token !== HP.get('t'), 15000));
    check('the session is not the start-up token', S.token !== HP.get('t'));
  },

  async theme() {
    await open('overview');
    check('the sidebar carries the app icon', document.querySelector('.brand .logo svg.appicon .ai-vm'));
    const fav = document.querySelector('link[rel="icon"]');
    check('the favicon is the app icon', fav && fav.getAttribute('href') === '/static/favicon.svg');
    const favRes = await fetch('/static/favicon.svg');
    check('and it is served as SVG', favRes.ok && /svg/.test(favRes.headers.get('content-type') || ''));
    const bg = () => getComputedStyle(document.body).backgroundColor;
    const accent = () => getComputedStyle(document.documentElement).getPropertyValue('--accent').trim();
    const before = bg();
    click('[data-act="theme"]');
    check('the palette button opens the Theme Studio', await waitFor(() => document.querySelector('#fx-studio .swatch')));
    check('every theme is offered', document.querySelectorAll('#fx-studio .swatch').length === FX.THEMES.length);
    click('#fx-studio .swatch[data-id="glacier"]');
    check('a light theme switches the whole palette', await waitFor(() => bg() !== before) && document.documentElement.style.colorScheme === 'light');
    const a0 = accent();
    const hue = document.querySelector('#fx-studio input[data-fx-in="shift"]');
    hue.value = '90'; hue.dispatchEvent(new Event('input', { bubbles: true }));
    check('the hue slider re-tints live', accent() !== a0, a0 + ' -> ' + accent());
    check('status colours keep their meaning under a hue shift', /152/.test(getComputedStyle(document.documentElement).getPropertyValue('--s-committed')));
    const aurora = document.getElementById('fx-aurora');
    const cardBlur = () => getComputedStyle(document.querySelector('#view .card, #view .kpi')).backdropFilter;
    check('the aurora carries no full-screen CSS blur', getComputedStyle(aurora).filter === 'none', getComputedStyle(aurora).filter);
    check('without GPU acceleration, Auto picks Lite rendering', FX.rendering().soft && document.body.dataset.fx === 'lite', JSON.stringify(FX.rendering()));
    check('Lite drops the glass and the aurora', cardBlur() === 'none' && getComputedStyle(aurora).display === 'none', cardBlur());
    check('the Studio says why Auto chose Lite', /Lite/.test(document.querySelector('#fx-studio').textContent));
    click('#fx-studio [data-fx="quality"][data-k="full"]');
    check('Full brings the glass back', document.body.dataset.fx === 'full' && cardBlur() !== 'none' && getComputedStyle(aurora).display !== 'none', cardBlur());
    click('#fx-studio [data-fx="quality"][data-k="auto"]');
    check('and Auto goes back to Lite here', document.body.dataset.fx === 'lite');
    click('#fx-studio [data-fx="motion"][data-k="off"]');
    check('motion Off is applied to the page', document.body.dataset.motion === 'off');
    check('and remembered', JSON.parse(store.get('vcfa-fx')).motion === 'off');
    // design-language skins: their own chrome, fonts and icons, no aurora
    const root = document.documentElement;
    click('#fx-studio .swatch[data-id="vmware-modern"]');
    check('VMware Modern turns on the Clarity skin', await waitFor(() => root.dataset.skin === 'clarity') && root.style.colorScheme === 'dark');
    check('the Clarity skin draws its own nav icons', await waitFor(() => document.querySelector('#nav .nav-item svg.skin-ic')));
    check('Clarity buttons are uppercase', getComputedStyle(document.querySelector('#view .btn, #topbar .btn') || document.body).textTransform === 'uppercase');
    check('a skin has no aurora, even with Full rendering', getComputedStyle(document.getElementById('fx-aurora')).display === 'none');
    check('hue shift does not apply to a skin', document.querySelector('#fx-studio input[data-fx-in="shift"]').disabled);
    check('a skin keeps its exact accent', accent() === '#49afd9', accent());
    check('and its fonts', /Clarity City/.test(getComputedStyle(document.body).fontFamily), getComputedStyle(document.body).fontFamily);
    click('#fx-studio .swatch[data-id="vcenter-classic"]');
    check('vCenter Classic turns on the classic skin', await waitFor(() => root.dataset.skin === 'classic') && root.style.colorScheme === 'light');
    check('with its blue gradient title bar', /gradient/.test(getComputedStyle(document.querySelector('.topbar')).backgroundImage));
    check('and its colour icons in the navigation', await waitFor(() => document.querySelector('#nav .nav-item svg.skin-ic')));
    check('but not inside tinted callout boxes', !document.querySelector('#view .callout .ic svg.skin-ic'));
    check('status colours keep their meaning in a skin', /#3a9a3a/i.test(getComputedStyle(root).getPropertyValue('--s-committed')));
    const tile = () => getComputedStyle(document.querySelector('.brand .logo .ai-tile')).fill;
    check('the classic header carries the light colourway of the app icon', tile() === 'rgb(255, 255, 255)', tile());
    click('#fx-studio [data-fx="resetFx"]');
    check('reset drops the skin', await waitFor(() => !root.dataset.skin) && !document.querySelector('#nav svg.skin-ic'));
    check('the app icon is navy again', await waitFor(() => tile() === 'rgb(14, 47, 78)', 3000), tile());
    check('with a light edge on a dark theme', getComputedStyle(document.querySelector('.brand .logo .ai-tile')).stroke !== 'none'
      && getComputedStyle(document.querySelector('.brand .logo .ai-tile')).stroke !== 'rgba(0, 0, 0, 0)', getComputedStyle(document.querySelector('.brand .logo .ai-tile')).stroke);
    check('reset restores Aurora', await waitFor(() => bg() === before) && FX.prefs.theme === 'aurora' && FX.prefs.shift === 0);
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    check('Escape closes the studio', await waitFor(() => !document.querySelector('#fx-studio')));
  },

  async flow() {
    // ---- the sidebar: six stages as a stepper, then two collapsible groups
    await open('discover');
    Object.keys(NAVG).forEach((k) => { delete NAVG[k]; });   // landing on Overview opened Monitor
    renderNav();
    const steps = [...document.querySelectorAll('#nav .flow-nav .flow-step')];
    check('the sidebar leads with the six stages, in order', steps.map((a) => a.getAttribute('href')).join(' ') === '#/discover #/select #/stage #/waves #/execute #/validate',
      steps.map((a) => a.getAttribute('href')).join(' '));
    check('each stage says where it stands', /VMs? found/.test(steps[0].textContent) && /selected/.test(steps[1].textContent) && /in the queue/.test(steps[2].textContent)
      && /waves?/.test(steps[3].querySelector('small').textContent), steps.map((a) => a.textContent.replace(/\s+/g, ' ').trim()).join(' | '));
    check('stages that are done carry a tick', document.querySelectorAll('#nav .flow-nav li.done').length >= 3);
    check('the header says which step you are on', /step 1 of 6/.test(document.querySelector('#nav .flow-h').textContent));
    const grp = (g) => document.querySelector('#nav .nav-grp[data-g="' + g + '"]');
    const shown = (sel) => { const el = document.querySelector(sel); return !!(el && el.offsetParent); };
    check('Monitor and Admin start closed', !grp('monitor').classList.contains('open') && !grp('admin').classList.contains('open'));
    check('their pages are out of the way', !shown('#nav .nav-item[href="#/queue"]') && !shown('#nav .nav-item[href="#/settings"]'));
    check('a closed group still shows a failure count', /\d/.test((grp('monitor').querySelector('.grp-b .nav-badge.bad') || {}).textContent || ''));
    click('#nav .nav-grp[data-g="admin"] .nav-grp-h');
    check('clicking a group opens it', await waitFor(() => grp('admin').classList.contains('open') && shown('#nav .nav-item[href="#/settings"]'), 3000));
    check('and it is remembered', JSON.parse(store.get('vcfa-nav') || '{}').admin === true);
    click('#nav .nav-grp[data-g="admin"] .nav-grp-h');
    check('clicking again closes it', await waitFor(() => !grp('admin').classList.contains('open'), 3000));
    await open('triage');
    check('landing on a page opens its group', grp('monitor').classList.contains('open') && shown('#nav .nav-item.active[href="#/triage"]'));
    check('an open group shows its badges on the items, not the header', !grp('monitor').querySelector('.grp-b'));

    // ---- each stage page is one column of numbered sections, ending in the way on
    const next = { discover: 'select', select: 'stage', waves: 'execute' };
    for (const id of ['discover', 'select', 'stage', 'waves', 'execute']) {
      await open(id);
      check(id + ': nothing side by side', !document.querySelector('#view .grid.two, #view .grid.side, #view .steps'));
      if (id !== 'waves') {
        const secs = [...document.querySelectorAll('#view .flow > .flow-sec')];
        check(id + ': numbered sections, top to bottom', secs.length >= 2 && secs.every((x, i) => i === 0 || x.getBoundingClientRect().top >= secs[i - 1].getBoundingClientRect().bottom - 1),
          secs.length + ' sections');
      }
      if (next[id]) check(id + ': ends with the way to the next stage', document.querySelector('#view .flow-next [data-act="go"][data-to="' + next[id] + '"]'));
    }
    await open('waves');
    const cols = [...document.querySelectorAll('#view .board .wcol')];
    check('waves stack top to bottom', cols.length >= 2 && cols[1].getBoundingClientRect().top >= cols[0].getBoundingClientRect().bottom - 1
      && Math.abs(cols[0].getBoundingClientRect().width - cols[1].getBoundingClientRect().width) < 2);
    await open('stage');
    check('Map & Stage marks a fully mapped section done', document.querySelector('#sec-folders.done, #sec-networks.done'));
    await open('select');
    check('the optional bulk edits start folded away', document.querySelector('#view details.bulkmore') && !document.querySelector('#view details.bulkmore').open);
    await open('discover');
    click('#view .flow-next [data-to="select"]');
    check('Next goes to the next stage', await waitFor(() => S.route === 'select', 3000));
  },

  async palette() {
    await open('overview');
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'k', ctrlKey: true, bubbles: true }));
    const q = await waitFor(() => document.getElementById('cmdk-q'));
    check('Ctrl+K opens the command palette', q);
    type(q, 'triag');
    await sleep(50);
    check('it finds pages as you type', /Triage/.test(document.querySelector('.cmdk-item.on').textContent));
    q.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    check('Enter runs the highlighted item', await waitFor(() => S.route === 'triage' && !document.getElementById('cmdk-q')));
    document.dispatchEvent(new KeyboardEvent('keydown', { key: '/', bubbles: true }));
    const q2 = await waitFor(() => document.getElementById('cmdk-q'));
    check('/ opens it too', q2);
    type(q2, 'web-0');
    const vm = await waitFor(() => [...document.querySelectorAll('.cmdk-item')].find((i) => /web-0/.test(i.textContent)), 8000);
    check('it finds VMs by name', vm);
    const secs = [...document.querySelectorAll('.cmdk-sec')].map((x) => x.textContent);
    check('sections are never repeated', new Set(secs).size === secs.length, secs.join(','));
    if (vm) { vm.click(); check('picking a VM opens its drawer', await waitFor(() => document.querySelector('.drawer h2'))); }
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    type(q2.isConnected ? q2 : document.createElement('input'), '');
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'k', ctrlKey: true, bubbles: true }));
    const q3 = await waitFor(() => document.getElementById('cmdk-q'));
    type(q3, 'zzqqxx');
    check('no match says so', await waitFor(() => document.querySelector('.cmdk-empty')));
    q3.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    check('Escape closes it', await waitFor(() => !document.getElementById('cmdk-q')));
  },

  async stream() {
    const pixels = () => {
      const cv = document.querySelector('#fx-stream canvas');
      if (!cv || !cv.width) return 0;
      const d = cv.getContext('2d').getImageData(0, 0, cv.width, cv.height).data;
      let lit = 0;
      for (let i = 3; i < d.length; i += 16) if (d[i] > 200) lit++;
      return lit;
    };
    for (const m of ['off', 'full']) {
      FX.set({ motion: m });
      await open(m === 'off' ? 'queue' : 'batches');
      await open('overview');
      check('[' + m + '] the stream canvas mounts', await waitFor(() => document.querySelector('#fx-stream canvas')));
      check('[' + m + '] a particle per VM (or per unit at scale)', FX.stats.dots > 0, FX.stats.dots);
      // Headless Chrome's virtual clock barely runs requestAnimationFrame, so
      // frames are driven by hand; the animation itself is time-based.
      check('[' + m + '] particles are drawn solid, not faded out', await waitFor(() => { FX.drawNow(); return pixels() > 50; }, 8000), pixels());
    }
    const lanes = [...document.querySelectorAll('.lane-h .ln-n')].map((x) => +x.dataset.count);
    const c = (await GET('/api/overview')).counts;
    check('lane totals add up to the estate', lanes[4] === (c.committed || 0), lanes.join(',') + ' vs committed ' + c.committed);
    await open('execute');
    check('the same stream follows you to Execute', await waitFor(() => { FX.drawNow(); return document.querySelector('#fx-stream canvas') && pixels() > 50; }, 8000));
    check('Execute uses the compact form (no ring)', !document.querySelector('#view .hero-ring'));
    check('a frame costs little', FX.stats.drawMs < 8, FX.stats.drawMs.toFixed(2) + 'ms');
    FX.set({ motion: 'full' });
  },

  async reset() {
    // Its workspace imported wave 1 under commitAction Wait: held at the commit gate, the
    // reset must say why it cannot run yet.
    check('wave 1 waits at the commit gate', ((await counts()).awaiting_commit || 0) > 0, JSON.stringify(await counts()));
    await open('settings');
    let card = await waitFor(() => document.querySelector('#reset-card'), 8000);
    check('settings show the reset card to an admin', !!card);
    check('it says what is cleared, kept and archived', card && ['Cleared:', 'Kept:', 'Archived'].every((w) => card.textContent.includes(w)), card && card.textContent.slice(0, 200));
    check('held at the commit gate: refused, with the reason', card && /awaiting commit: commit or roll them back first/.test(card.textContent)
      && card.querySelector('[data-act="resetCampaign"]').disabled, card && card.querySelector('.note') ? card.querySelector('.note').textContent : 'no note');
    const known = await jobIds();
    await POST('/api/run/commit', { confirm: true });
    check('commit finishes', (await waitJob('commit', known) || {}).status === 'succeeded');
    await open('settings');
    card = await waitFor(() => { const c = document.querySelector('#reset-card'); return c && !c.querySelector('[data-act="resetCampaign"]').disabled && c; }, 15000);
    check('committed: the reset is offered', !!card);
    check('it warns that committed VMs stay in VCFA', card && /committed VMs? stay in their namespaces/.test(card.textContent));
    click('[data-act="resetCampaign"]');
    const typed = await waitFor(() => document.querySelector('#modal-type'), 5000);
    const yes = document.querySelector('.modal [data-m="yes"]');
    check('the dialog waits for RESET', typed && yes && yes.disabled);
    check('it offers to keep the discovered inventory', !!document.querySelector('.modal [data-field="keep_discovered"]'));
    type(typed, 'reset');
    check('the wrong word keeps it disabled', yes.disabled);
    type(typed, 'RESET');
    check('RESET enables it', !yes.disabled);
    document.querySelector('.modal [data-field="keep_discovered"]').click();
    yes.click();
    check('the fresh campaign opens on Overview', await waitFor(() => S.route === 'overview' && S.view && S.view.loaded, 90000));
    const p = await GET('/api/pulse');
    check('the queue is empty', p.total === 0, String(p.total));
    check('the discovered inventory was kept, unselected', p.discovered.total > 0 && p.discovered.selected === 0, JSON.stringify(p.discovered));
    check('only the reset job is left', (await GET('/api/jobs')).jobs.map((j) => j.kind).join() === 'reset');
    check('view never broke', !brokeView());
  },
  async govern() {
    const setting = async (k) => (await GET('/api/settings')).settings.find((x) => x.key === k).value;
    const toastWith = (cls, re) => waitFor(() => [...document.querySelectorAll('.toast' + cls)].find((x) => re.test(x.textContent)), 30000);

    // ---- settings: guardrails, a save bar, refusals explained
    await open('settings');
    const groups = [...document.querySelectorAll('#view .card-h h3')].map(ownText);
    check('settings show every group', ['Pacing', 'Safety', 'Governance', 'Applications', 'Verification'].every((g) => groups.includes(g)), groups.join(','));
    click('[data-act="toggle"][data-k="app_together"]');
    check('a change raises the save bar', await waitFor(() => document.querySelector('.stickybar [data-act="save"]')));
    type('#set-app_category', 'Application');
    check('typing keeps focus through the re-render', document.activeElement && document.activeElement.id === 'set-app_category');
    document.querySelector('input[data-k="require_approval"][data-stage="import"]').click();
    await sleep(100);
    click('.stickybar [data-act="save"]');
    check('saved settings take effect', await waitFor(async () => (await setting('app_together')) === true && (await setting('app_category')) === 'Application' && (await setting('require_approval')).includes('import'), 10000));
    check('the file value stays visible, the override is marked', await waitFor(() => document.querySelector('.setting.over [data-act="reset"][data-k="app_category"]')));
    type('#set-batch_size', '0');
    await sleep(50);
    click('.stickybar [data-act="save"]');
    check('an out-of-range value is refused with the reason', await toastWith('.bad', /between/));
    click('.stickybar [data-act="discard"]');
    check('discard drops unsaved edits', await waitFor(() => !document.querySelector('.stickybar')));

    // ---- notifications: an unreachable channel reports the failure
    const typeSel = document.querySelector('select[data-k="type"][data-change="chField"]');
    typeSel.value = 'webhook'; typeSel.dispatchEvent(new Event('change', { bubbles: true }));
    await sleep(100);
    type('#ch-name', 'dead-end');
    type('#ch-url', 'http://127.0.0.1:9/hook');
    await sleep(100);
    click('[data-act="chEvent"][data-ev="job_failed"]');
    click('[data-act="chAdd"]');
    check('the new channel is listed', await waitFor(() => /dead-end/.test(document.querySelector('#view').textContent)));
    click('.stickybar [data-act="save"]');
    check('channels are saved', await waitFor(async () => (await GET('/api/settings')).notify.length === 1, 8000));
    click('[data-act="chTest"][data-i="0"]');
    check('a failed test says which channel failed', await toastWith('.bad', /dead-end/));

    // ---- people: a personal link, shown once
    type('#u-name', 'vic');
    document.querySelector('#u-role').value = 'viewer';
    click('[data-act="userAdd"]');
    const link = await waitFor(() => document.querySelector('#u-link'));
    check('creating a user shows their personal link', link && /#t=/.test(link.value), link && link.value);
    click('.modal [data-m="no"]');
    check('the user is listed', await waitFor(() => [...document.querySelectorAll('#view td b')].some((b) => b.textContent === 'vic')));
    const vicToken = link ? decodeURIComponent(link.value.split('#t=')[1]) : '';
    const asVic = await fetch('/api/select', { method: 'POST', headers: { 'X-VCFA-Token': vicToken, 'Content-Type': 'application/json' }, body: '{"morefs":[],"selected":true}' });
    check('the viewer link cannot change anything', asVic.status === 403, asVic.status);

    // ---- apps come from tags once staged; the stream regroups
    await POST('/api/stage', {});
    await open('overview');
    click('.stream-by [data-k="wave"]');
    check('the stream regroups by wave', await waitFor(() => [...document.querySelectorAll('.lane-h .ln-l')].every((x) => /^Wave /.test(x.textContent))));
    check('a grouped lane shows its progress', document.querySelector('.lane-h .ln-d'));
    const appBtn = await waitFor(() => document.querySelector('.stream-by [data-k="app"]'));
    check('an App grouping is offered once VMs have apps', appBtn);
    if (appBtn) {
      appBtn.click();
      check('lanes by application', await waitFor(() => [...document.querySelectorAll('.lane-h .ln-l')].some((x) => /Payroll|CRM|Portal|Billing/.test(x.textContent))));
      check('particles survive a regroup', FX.stats.dots > 0, FX.stats.dots);
    }
    check('the Applications card lists apps', /Applications/.test(document.querySelector('#view').textContent));
    click('.stream-by [data-k="stage"]');
    check('and back to the flow by stage', await waitFor(() => document.querySelectorAll('.lane-h').length === 5));

    // ---- density
    FX.set({ density: 'compact' });
    await open('queue');
    const td = document.querySelector('#view table.t td');
    check('compact density tightens tables', document.body.dataset.density === 'compact' && td && getComputedStyle(td).paddingTop === '5px', td && getComputedStyle(td).paddingTop);
    FX.set({ density: 'comfortable' });

    // ---- select: readiness filter, saved views
    await open('select');
    const ready = document.querySelector('select[data-k="ready"]');
    ready.value = 'block'; ready.dispatchEvent(new Event('change', { bubbles: true }));
    check('the readiness filter narrows to likely failures', await waitFor(() => S.view.rows.length > 0 && S.view.rows.every((x) => x.readiness === 'block')), S.view.rows.length);
    click('[data-act="svSave"]');
    const nm = await waitFor(() => document.querySelector('.modal input[data-field="name"]'));
    type(nm, 'likely failures');
    click('.modal [data-m="yes"]');
    check('a saved view appears', await waitFor(() => document.querySelector('.chip.sv[data-name="likely failures"]')));
    const r2 = document.querySelector('select[data-k="ready"]');
    r2.value = ''; r2.dispatchEvent(new Event('change', { bubbles: true }));
    await sleep(100);
    click('.chip.sv[data-name="likely failures"]');
    check('applying it restores the filters', await waitFor(() => S.view.f.ready === 'block' && S.view.rows.every((x) => x.readiness === 'block')));
    click('.chip.sv[data-name="likely failures"] .x');
    check('and it can be deleted', await waitFor(() => !document.querySelector('.chip.sv')));
    check('tags are shown per VM', document.querySelector('#view .tag.vtag, #view .tag.app'));

    // ---- stage: the tag map
    await open('stage');
    check('tags of the selection are listed', await waitFor(() => document.querySelectorAll('#cov-tags .covrow').length > 0));
    const mapBtn = document.querySelector('#cov-tags [data-act="addRow"]');
    if (mapBtn) {
      const tag = mapBtn.dataset.key;
      mapBtn.click();
      const nsIn = await waitFor(() => document.activeElement && /^t-\d+-namespace$/.test(document.activeElement.id) && document.activeElement);
      check('mapping a tag focuses its namespace', nsIn);
      if (nsIn) type(nsIn, 'zz-tag-ns');
      check('the tag map re-previews live', await waitFor(() => S.view.preview.records.some((r) => r.namespace === 'zz-tag-ns'), 8000), tag);
      click('[data-act="delRow"][data-m="t"]');
      check('removing it restores the preview', await waitFor(() => !S.view.preview.records.some((r) => r.namespace === 'zz-tag-ns'), 8000));
    }

    // ---- the two-person rule: request, cannot self-approve, a colleague approves
    let since = await jobIds();
    const pre = await POST('/api/run/execute', { stage: 'precheck', waves: [2], confirm: true });
    await waitJob('execute', since);
    await open('execute', 'stage=import&waves=2');
    const go = await waitFor(() => { const b = document.querySelector('[data-act="start"]:not([disabled])'); return b && /Request approval/.test(b.textContent) && b; }, 10000);
    check('Execute offers "Request approval" when the rule is on', go);
    check('the plan shows an ETA', /≈/.test(document.querySelector('#ex-plan').textContent));
    if (go) {
      go.click();
      const yes = await waitFor(() => document.querySelector('.modal [data-m="yes"]'));
      check('no typed word is needed to ask', yes && !yes.disabled && !document.querySelector('#modal-type'));
      yes.click();
      check('the request is acknowledged', await toastWith('.warn', /Approval #\d+ requested/));
    }
    const pending = (await GET('/api/approvals')).approvals.filter((a) => a.state === 'pending');
    check('one request is pending', pending.length === 1, pending.length);
    await open('schedule');
    check('the requester sees it without an Approve button', await waitFor(() => document.querySelector('.approval')) && !document.querySelector('.approval [data-act="approve"]'));
    check('the nav badges the waiting request', await waitFor(() => document.querySelector('.nav-item[href="#/schedule"] .nav-badge')));
    const otto = (await POST('/api/users', { name: 'otto', role: 'operator' })).token;
    const ottoHdr = { 'X-VCFA-Token': otto, 'Content-Type': 'application/json' };
    check('a new colleague cannot act before accepting the terms of use',
      (await fetch('/api/approvals', { headers: ottoHdr })).status === 451);
    const legal = await (await fetch('/api/legal', { headers: ottoHdr })).json();
    const acc = await fetch('/api/legal/accept', { method: 'POST', headers: ottoHdr, body: JSON.stringify({
      name: 'Otto Operator', phrase: legal.phrase, confirmations: legal.confirmations.map(() => true), sha256: legal.sha256 }) });
    check('the colleague accepts the terms for themselves', acc.status === 200, acc.status);
    since = await jobIds();
    const dec = await fetch('/api/approvals/' + pending[0].id + '/decide', { method: 'POST', headers: { 'X-VCFA-Token': otto, 'Content-Type': 'application/json' }, body: '{"approve":true,"note":"CAB ok"}' });
    check('a colleague approves it', dec.status === 200, dec.status);
    const imp = await waitJob('execute', since);
    check('the approved import runs on behalf of both', imp && /otto/.test(imp.user || ''), imp && imp.user);
    check('the approval is used up', (await GET('/api/approvals')).approvals[0].state === 'executed');

    // ---- change windows
    await open('schedule');
    click('[data-act="fStage"][data-k="precheck"]');
    await sleep(200);
    const t0 = Date.now() + 2 * 3600e3;
    const loc = (ms) => { const d = new Date(ms); return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16); };
    type('#w-start', loc(t0));
    type('#w-end', loc(t0 + 2 * 3600e3));
    check('the window shows whether the work fits', await waitFor(() => document.querySelector('#w-fit .fit, #w-fit .note'), 8000));
    click('[data-act="createWindow"]');
    check('the window is planned', await waitFor(async () => (await GET('/api/schedules')).schedules.some((x) => x.state === 'scheduled'), 8000));
    const planned = (await GET('/api/schedules')).schedules[0];
    check('it opens and closes when typed (no field lost)', Math.abs(parseTs(planned.start_at) - t0) < 90e3 && Math.abs(parseTs(planned.end_at) - t0 - 2 * 3600e3) < 90e3, planned.start_at + ' -> ' + planned.end_at);
    check('it appears on the timeline', await waitFor(() => document.querySelector('.tline .win')));
    click('[data-act="cancelWindow"]');
    const c1 = await waitFor(() => document.querySelector('.modal [data-m="yes"]'));
    if (c1) c1.click();
    check('and can be cancelled', await waitFor(async () => (await GET('/api/schedules')).schedules.every((x) => x.state === 'cancelled'), 8000));

    // ---- queue: verification
    await open('queue', 'state=committed');
    check('the queue has a Verified column', [...document.querySelectorAll('#view th')].some((x) => ownText(x) === 'Verified'));
    click('#view tbody input[data-act="chk"]');
    await sleep(100);
    since = await jobIds();
    click('[data-act="bVerify"]');
    const vj = await waitJob('verify', since);
    check('verification runs from the queue', vj && ['succeeded', 'warning'].includes(vj.status), vj && vj.status);
    check('its verdict shows in the queue', await waitFor(async () => { await S.view.refresh(); return document.querySelector('#view td .tag.ok, #view td .tag.bad'); }, 15000));
    click('#view tbody tr[data-act="vm"]');
    check('the drawer lists the checks', await waitFor(() => document.querySelector('.drawer .checks .checkrow')));
    check('governance pages never broke', !brokeView() && noInjection());
  },

  async help() {
    const count = () => { const c = document.querySelector('.tour-card .tour-count'); return c ? parseInt(c.textContent, 10) : 0; };
    const key = (k) => document.dispatchEvent(new KeyboardEvent('keydown', { key: k, bubbles: true }));

    // ---- first visit: the welcome, then the whole tour
    store.set('vcfa-welcome', null);
    HELP.maybeWelcome();
    const welcome = await waitFor(() => document.querySelector('.tour-card.center'), 5000);
    check('a first visit opens the welcome', welcome && /Welcome/.test(welcome.textContent));
    check('the welcome says the tour changes nothing', welcome && /changes nothing/.test(welcome.textContent));
    check('it offers the lab guide straight away', document.querySelector('.tour-card [data-tour="lab"]'));
    check('the welcome shows the app icon', document.querySelector('.tour-card .brand-hero svg.appicon'));
    click('[data-tour="next"]');
    const n = HELP.TOUR_STEPS.length;
    let seen = 0, spotted = 0;
    const off = [], wrong = [];
    for (let k = 1; k < n; k++) {
      if (!(await waitFor(() => count() === k, 8000))) { H.notes.push('tour stuck before step ' + k); break; }
      seen++;
      if (document.querySelector('.tour-spot')) spotted++;
      const want = HELP.TOUR_STEPS[k].route;
      if (want && S.route !== want) wrong.push(k + ':' + S.route);
      const r = document.querySelector('.tour-card').getBoundingClientRect();
      if (r.left < 0 || r.top < 0 || r.right > innerWidth + 1 || r.bottom > innerHeight + 1) off.push(k);
      if (k === 2) {
        key('ArrowLeft');
        check('the Left arrow goes back a step', await waitFor(() => count() === 1, 5000));
        key('ArrowRight');
        check('and Right goes forward', await waitFor(() => count() === 2, 5000));
      }
      if (k < n - 1) click('[data-tour="next"]');
    }
    check('every tour step renders', seen === n - 1, seen + ' of ' + (n - 1));
    check('the steps spotlight what they talk about', spotted >= seen - 1, spotted + ' of ' + seen);
    check('every tour card stays on screen', !off.length, off.join(','));
    check('the tour opens each page it talks about', !wrong.length, wrong.join(','));
    click('[data-tour="next"]');
    check('Finish closes the tour', await waitFor(() => !document.querySelector('#tour-root')));
    check('and the welcome does not come back', store.get('vcfa-welcome') === 'done');
    HELP.startTour(3);
    await waitFor(() => document.querySelector('.tour-card'));
    key('Escape');
    check('Escape ends the tour', await waitFor(() => !document.querySelector('#tour-root')));

    // ---- tooltips
    await open('execute');
    const tipBox = () => { const t = document.getElementById('tip'); return t && !t.hidden ? t : null; };
    const pf = document.querySelector('#view .flow-sec .tipq[data-tip="preflight"]');
    pf.dispatchEvent(new PointerEvent('pointerover', { bubbles: true }));
    const t1 = await waitFor(tipBox, 3000);
    check('hovering a ? explains it', t1 && /Preflight/.test(t1.textContent) && /read-only/.test(t1.textContent), t1 && t1.textContent);
    const tr = t1 && t1.getBoundingClientRect();
    check('the tooltip stays on screen', tr && tr.left >= 0 && tr.right <= innerWidth && tr.top >= 0 && tr.bottom <= innerHeight);
    pf.dispatchEvent(new PointerEvent('pointerout', { bubbles: true, relatedTarget: document.body }));
    check('and leaving hides it', await waitFor(() => !tipBox(), 3000));
    const chip = document.querySelector('.ctxchip[data-tip="commit_action"]');
    chip.dispatchEvent(new PointerEvent('pointerover', { bubbles: true }));
    const t2 = await waitFor(tipBox, 3000);
    check('the commit chip explains commitAction for this workspace', t2 && /commitAction: (Auto|Wait)/.test(t2.textContent));
    check('Auto is flagged as irreversible', !/Auto/.test(t2.textContent) || (t2.classList.contains('bad') && /never be handed back/.test(t2.textContent)));
    key('Escape');
    await waitFor(() => !tipBox(), 2000);
    click(pf);
    check('clicking a ? pins it', await waitFor(() => tipBox() && tipBox().classList.contains('pinned'), 3000));
    pf.dispatchEvent(new PointerEvent('pointerout', { bubbles: true, relatedTarget: document.body }));
    await sleep(400);
    check('a pinned tooltip stays when the pointer leaves', tipBox());
    const link = tipBox() && tipBox().querySelector('a.tip-l');
    check('it links into the lab guide', link && /doc=lab/.test(link.getAttribute('href')));
    if (link) {
      link.click();
      const hd = await waitFor(() => S.route === 'help' && S.view.loaded && document.getElementById('h-5-preflight-and-validate--nothing-applied-yet'), 8000);
      check('the link lands on the right section of the guide', hd && hd.getBoundingClientRect().top < innerHeight / 2 && hd.getBoundingClientRect().top > -5, hd && hd.getBoundingClientRect().top);
      check('and the tooltip closes', !tipBox());
    }
    await open('discover');
    const tls = document.querySelector('input[data-k="insecure"]');
    const before = tls.checked;
    click('.tipq[data-tip="insecure"]');
    await sleep(150);
    check('a ? inside a checkbox label does not tick the box', tls.checked === before && tipBox() && /TLS/.test(tipBox().textContent));
    key('Escape');
    await open('select');
    const sortKey = S.view.sort.key;
    const thq = document.querySelector('th .tipq[data-tip="readiness"]');
    if (thq) {
      click(thq);
      await sleep(150);
      check('a ? in a column header does not sort the table', S.view.sort.key === sortKey && tipBox());
      key('Escape');
    }
    await open('queue');
    const pillEl = document.querySelector('#view .pill[data-tip]');
    pillEl.dispatchEvent(new PointerEvent('pointerover', { bubbles: true }));
    check('status pills explain themselves', await waitFor(() => tipBox() && tipBox().textContent.length > 20, 3000), pillEl.textContent);
    pillEl.dispatchEvent(new PointerEvent('pointerout', { bubbles: true, relatedTarget: document.body }));
    await waitFor(() => !tipBox(), 2000);

    // ---- every ? on every page has an explanation
    const missing = new Set();
    let marks = 0;
    for (const id of ['overview', 'discover', 'select', 'stage', 'waves', 'execute', 'queue', 'triage', 'schedule', 'settings', 'help']) {
      await open(id);
      document.querySelectorAll('[data-tip]').forEach((el) => { marks++; if (!HELP.glossary(el.dataset.tip)) missing.add(id + ':' + el.dataset.tip); });
    }
    check('every ? has an explanation', !missing.size && marks > 30, [...missing].join(', ') + ' / ' + marks + ' marks');

    // ---- every link into the guides lands on a heading
    const ids = {}, htmls = {};
    for (const d of ['lab', 'readme']) {
      htmls[d] = HELP.mdBlocks((await GET('/api/docs/' + d)).markdown, d).html;
      ids[d] = new Set([...htmls[d].matchAll(/ id="h-([^"]+)"/g)].map((m) => m[1]));
    }
    const refs = Object.values(HELP.GLOSSARY).map((g) => g.doc).concat(HELP.TOUR_STEPS.map((x) => x.doc)).filter(Boolean);
    const broken = refs.filter(([d, h]) => !ids[d].has(h)).map((r) => r.join('#'));
    check('every tooltip and tour link lands on a heading', !broken.length && refs.length > 20, broken.join(', '));
    const inDoc = [];
    for (const d of ['lab', 'readme']) {
      for (const m of htmls[d].matchAll(/href="#\/help\?doc=(\w+)&amp;h=([^"]+)"/g)) if (!ids[m[1]].has(decodeURIComponent(m[2]))) inDoc.push(d + '->' + m[1] + '#' + m[2]);
    }
    check('links inside the guides resolve', !inDoc.length, inDoc.join(', '));

    // ---- the guides render, safely
    await open('help', 'doc=lab');
    check('the lab guide renders with a table of contents', document.querySelectorAll('.toc a').length > 10, document.querySelectorAll('.toc a').length);
    check('angle brackets in the guide are shown as text', document.querySelector('.doc').textContent.includes('<target-namespace>') && noInjection());
    check('code blocks render', document.querySelectorAll('.doc pre.code').length > 5);
    const ext = document.querySelector('.doc a[target="_blank"]');
    check('outside links open in a new tab without opener', ext && /noopener/.test(ext.rel));
    await open('help', 'doc=readme&h=the-two-person-rule');
    const h2 = await waitFor(() => document.getElementById('h-the-two-person-rule'));
    check('a deep link scrolls to its heading', h2 && h2.getBoundingClientRect().top > -5 && h2.getBoundingClientRect().top < innerHeight / 2, h2 && h2.getBoundingClientRect().top);
    check('README tables render', document.querySelectorAll('.doc table').length > 3);
    await open('help', 'tab=glossary');
    const all = document.querySelectorAll('.gloss').length;
    type('#gloss-q', 'irreversible');
    check('the glossary searches', await waitFor(() => { const k = document.querySelectorAll('.gloss').length; return k > 0 && k < all; }, 3000), all);

    // ---- hints can be hidden
    HELP.setHints(false);
    await open('execute');
    check('hiding hints hides every ?', [...document.querySelectorAll('.tipq:not(.static)')].every((x) => getComputedStyle(x).display === 'none'));
    HELP.setHints(true);
    await open('execute');
    check('and showing brings them back', [...document.querySelectorAll('.tipq')].some((x) => getComputedStyle(x).display !== 'none'));

    // ---- the palette and the topbar lead here too
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'k', ctrlKey: true, bubbles: true }));
    const pq = await waitFor(() => document.getElementById('cmdk-q'));
    type(pq, 'tour');
    check('the palette offers the tour', await waitFor(() => [...document.querySelectorAll('.cmdk-item')].some((i) => /Take the tour/.test(i.textContent))));
    document.getElementById('cmdk-q').dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    click('[data-act="help"]');
    check('the ? button in the topbar opens Help', await waitFor(() => S.route === 'help'));
    check('help never broke', !brokeView() && noInjection());
  },

  async shot() {   // tools only: open one page and let it settle, for a screenshot
    if (HP.get('by')) FX.set({ streamBy: HP.get('by') });
    await open(HP.get('page') || 'overview', HP.get('q') || '');
    if (S.view) S.view.render();
    await sleep(800);
    if (window.FX) FX.drawNow();
    if (HP.get('tour')) { HELP.startTour(+HP.get('tour')); await waitFor(() => document.querySelector('.tour-card'), 8000); await sleep(700); }
    if (HP.get('tip')) { const q = document.querySelector('.tipq[data-tip="' + HP.get('tip') + '"]'); if (q) q.click(); await sleep(300); }
  },

  async scale() {
    for (const id of ['overview', 'select', 'queue', 'waves', 'batches', 'triage', 'stage', 'execute']) {
      check('renders ' + id + ' at scale', await open(id));
      check('no error box on ' + id, !brokeView(), brokeView());
    }
    const timeIt = async (name, fn) => { const t0 = await realNow(); await fn(); H.timings[name] = Math.round((await realNow()) - t0); };
    check('the queue really holds 1800 VMs', (await GET('/api/vms')).vms.length >= 1800);
    await open('select');
    await timeIt('select: select-all 1800 + render', async () => { click('[data-act="selMatching"][data-on="0"]'); await sleep(0); });
    await timeIt('select: filter + render', async () => { S.view.f.q = 'db-'; S.view.page = 0; S.view.render(); });
    await timeIt('select: clear filter + render', async () => { S.view.f.q = ''; S.view.render(); });
    await timeIt('select: shift-click 100 rows', async () => {
      const boxes = [...document.querySelectorAll('#view tbody input[data-act="sel"]')];
      boxes[0].click(); await sleep(0);
      boxes[99].dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, shiftKey: true }));
      await waitFor(() => document.querySelectorAll('#view tbody tr.on').length >= 100, 10000, 5);
    });
    await open('waves');
    await timeIt('waves: expand all + render', async () => { click('[data-act="expand"][data-on="1"]'); });
    check('the expanded board renders every VM', document.querySelectorAll('.vmrow').length >= 1800, document.querySelectorAll('.vmrow').length);
    await timeIt('waves: search + render', async () => { S.view.q = 'svc-01'; S.view.render(); });
    await timeIt('waves: re-render expanded', async () => { S.view.q = ''; S.view.render(); });
    await open('queue');
    await timeIt('queue: sort by state + render', async () => { click('#view th[data-key="state"]'); });
    await timeIt('queue: filter chips + render', async () => { click('#view .chip[data-s="pending"]'); });
    await open('overview');
    check('1800 VMs stay within the particle budget', FX.stats.dots > 0 && FX.stats.dots <= 1600, FX.stats.dots);
    await sleep(1500);
    check('a stream frame at 1800 VMs costs under 8ms', FX.stats.drawMs < 8, FX.stats.drawMs.toFixed(2) + 'ms');
    for (const [k, v] of Object.entries(H.timings)) check('under 4s: ' + k, v < 4000, v + 'ms');
  },
};

document.addEventListener('DOMContentLoaded', () => {
  setTimeout(async () => {
    try {
      if (!HP.get('bad')) await waitFor(() => S.info && S.view && S.view.loaded, 20000);
      const fn = SCENARIOS[H.scenario];
      if (!fn) throw new Error('no scenario ' + H.scenario);
      await fn();
    } catch (e) {
      H.errors.push('harness: ' + (e && e.stack || e));
    }
    H.done = true;
    flush();
  }, 300);
});
"""


# ------------------------------------------------------------------ plumbing
def install_harness(harness_dir):
    index = web_server._static("index.html").decode("utf-8")
    # Last in <head>: the harness runs after every console script.
    index = index.replace('</head>', '<script src="/static/h_harness.js" defer></script>\n</head>', 1)
    assert "h_harness.js" in index

    (harness_dir / "h_index.html").write_text(index, encoding="utf-8")
    (harness_dir / "h_harness.js").write_text(HARNESS_JS, encoding="utf-8")
    original = web_server._static

    def patched(name):
        if name.startswith("h_"):
            p = harness_dir / name
            return p.read_bytes() if p.is_file() else None
        return original(name)
    web_server._static = patched
    # A test-only clock endpoint (see realNow() in the harness).
    WebApp.h_now = _h_now
    import vcfaimport.web.api as web_api
    web_api.ROUTES.insert(0, ("GET", re.compile(r"^/api/h_now$"), "h_now"))

    # Headless Chrome's virtual clock races ahead while the page is idle; a
    # little real time per poll of a running job keeps it honest.
    original_job = WebApp.job

    def slow_job(self, q, body, job_id):
        out = original_job(self, q, body, job_id)
        if out.get("status") == "running":
            time.sleep(0.25)
        return out
    WebApp.job = slow_job
    original_jobs = WebApp.jobs_list

    def slow_jobs(self, q, body):
        out = original_jobs(self, q, body)
        if out.get("active"):
            time.sleep(0.25)
        return out
    WebApp.jobs_list = slow_jobs


def wait_job(app, job, timeout=600):
    deadline = time.time() + timeout
    while time.time() < deadline and job.status == "running":
        time.sleep(0.2)
    return job


def run_execute(app, params):
    """Start an execute job and wait for it. A job reads as finished a moment before it lets go of the
    workspace lock, so a job started straight after another can meet WorkspaceBusy: retry briefly."""
    from vcfaimport.service import WorkspaceBusy
    for attempt in range(25):
        try:
            return wait_job(app, app._job_execute(params))
        except WorkspaceBusy:
            time.sleep(0.2)
    return wait_job(app, app._job_execute(params))


# What a real discover records for a VM on a compliant policy the target namespaces offer (the hand-built VMs below).
HELD_VMS = "db-002,db-010"
POLICY_OK = {"storage_compliance": {"overall": "COMPLIANT"},
             "storage_policies": {"vm_home": "pol-gold-0001", "disks": {}}, "disk_ids": []}


def build(tmp, vms, seed=True, hostile=True, scenario="import-flaky", commit_action=None, accept=True, legacy=0):
    import demo
    # Two real VMs on a storage policy their namespace does not offer: held back from precheck with a reason
    # (the fake reads the same wrong policy on every discover, so another scenario's discover keeps them held).
    os.environ["FAKE_VC_WRONG_POLICY_VMS"] = HELD_VMS
    # One DMZ VM (never queued by the seed) that vCenter calls non compliant on its disk, with a cause.
    os.environ["FAKE_VC_NONCOMPLIANT_VMS"] = "app-004"
    # A snapshot, a serial port, a floppy and a huge disk: advisory readiness findings, none of which may hold a VM.
    os.environ["FAKE_VC_ODD_VMS"] = "app-008:snapshot,web-009:serial,db-010:floppy,svc-015:big"
    world = None
    if legacy:
        import fake_vim
        world = fake_vim.World()
    vc_server, vc_port = fake_vcenter.serve(count=vms, world=world)
    env = demo.setup(tmp, vc_port, scenario, batch_size=8 if vms < 1000 else 25)
    os.environ.update(env)
    if legacy:
        # a legacy vSphere 8 vCenter linked to the VCF fake; the migrate page reads its address and password from here
        _lsrv, lport = fake_vcenter.serve(count=legacy, profile="legacy", world=world)
        os.environ.update(VCFA_XVC_SOURCE="http://127.0.0.1:{}".format(lport), VCFA_XVC_SOURCE_USER=fake_vcenter.LEGACY_USER,
                          VCFA_XVC_SOURCE_PASSWORD=fake_vcenter.LEGACY_PASSWORD, FAKE_VC_XVC_FAIL="", FAKE_VC_XVC_ODD="")
    cfg_path = tmp / "cfg.toml"
    cwd = os.getcwd()
    os.chdir(str(tmp))
    try:
        cfg = Config.load("cfg.toml")
        cfg.workdir = str(tmp / "run")
        cfg.max_parallel_batches = 8 if vms >= 1000 else cfg.max_parallel_batches
        cfg.commit_action = commit_action or cfg.commit_action
        app = WebApp(cfg, config_path=str(cfg_path))
    finally:
        os.chdir(cwd)
    if accept:
        # every scenario but `terms` is about something else: the owner has accepted already
        from vcfaimport import legal
        t = legal.terms()
        app.store.conn.execute(
            "INSERT INTO acceptances(identity, name, version, sha256, accepted_at, via) VALUES(?,?,?,?,?,?)",
            ("owner", "ui_stress harness", t["version"], t["sha256"], "2026-01-01T00:00:00Z", "harness"))
        app.store.conn.commit()
    if seed:
        wait_job(app, app._job_discover({}))
        rows = app.store.query_discovered()
        chosen = [r["moref"] for r in rows if vms >= 1000 or
                  (r["folder"] or "").startswith(("Production", "Databases"))]
        app.store.set_selected(chosen, True)
        app.stage_commit({}, {"default_namespace": "prod-web-ns1"} if vms >= 1000 else {})
        # The storage-policy gate fails closed on a namespace whose policies the last discover did not
        # read, and discover reads the ones the queue targets: so discover once more now that it targets some.
        wait_job(app, app._job_discover({}))
        if vms < 1000:
            run_execute(app, {"stage": "precheck", "waves": [1], "confirm": True})
            run_execute(app, {"stage": "import", "waves": [1], "confirm": True})
        if hostile:
            # A real discover would have recorded a compliance verdict (the
            # gate is on by default, including at precheck since 2026-11-16);
            # without one these never reach precheck_passed, which among
            # other things starves the govern scenario's wave-2 import plan
            # down to 0 VMs instead of ~5, through app_together's unrelated
            # (and unchanged) blocking of the Payroll/Portal members.
            app.store.upsert_discovered([{"moref": m, "name": n, "folder": "Evil/" + n[:12],
                                          "datacenter": "LabDC", "cluster": "PROD-CL01",
                                          "networks": "VLAN197-Prod", "power_state": "POWERED_ON",
                                          "nics": [{"device_key": 4000, "network_name": "VLAN197-Prod"}],
                                          "facts": POLICY_OK}
                                         for m, n in HOSTILE])
            app.store.set_selected([m for m, _ in HOSTILE], True, namespace="prod-web-ns1", wave=2)
            app.stage_commit({}, {})
            from vcfaimport import state as st
            app.store.set_vm_state(HOSTILE[0][0], st.S_FAILED, stage="import",
                                   message=HOSTILE_MESSAGE)
            # UI fixtures (2026-11-16 safeguards): a VM mid-revert and one whose
            # revert step failed. Abandon must be disabled for both; the second
            # must also offer Release stuck rollback. No real batch/kubectl
            # interaction needed -- this is a pure button-state rendering check.
            app.store.upsert_discovered([
                {"moref": "vm-9010", "name": "rolling-back-vm", "folder": "Evil/rolling-back-vm",
                 "datacenter": "LabDC", "cluster": "PROD-CL01", "power_state": "POWERED_ON", "nics": [],
                 "facts": POLICY_OK},
                {"moref": "vm-9011", "name": "rollback-failed-vm", "folder": "Evil/rollback-failed-vm",
                 "datacenter": "LabDC", "cluster": "PROD-CL01", "power_state": "POWERED_ON", "nics": [],
                 "facts": POLICY_OK},
            ])
            app.store.set_selected(["vm-9010", "vm-9011"], True, namespace="prod-web-ns1", wave=2)
            app.stage_commit({}, {})
            # A real manifest file: a batch drawer with no manifest renders no
            # <pre> at all, and the "batches" page's own existing check clicks
            # whichever batch row comes first, not necessarily a real one.
            fake_manifest = tmp / "run" / "manifests" / "fake-batch-ui.yaml"
            fake_manifest.parent.mkdir(parents=True, exist_ok=True)
            fake_manifest.write_text("apiVersion: mobility-operator.vmware.com/v1alpha3\n"
                                     "kind: ImportOperationBatch\n"
                                     "metadata:\n  name: fake-batch-ui\n", encoding="utf-8")
            app.store.create_batch("fake-batch-ui", "prod-web-ns1", "ui-stress", 2, "import", 2,
                                   manifest_path=str(fake_manifest))
            app.store.set_vm_state("vm-9010", st.S_ROLLING_BACK, stage="rollback",
                                   batch_name="fake-batch-ui")
            app.store.set_vm_state("vm-9011", st.S_ROLLBACK_FAILED, stage="rollback",
                                   batch_name="fake-batch-ui",
                                   message="ROLLBACK FAILED: ObjectDeletionFailure")
    return app, vc_server


def _h_now(self, q, body):
    return {"t": time.perf_counter() * 1000.0}


def serve(app):
    srv = web_server.make_server(app, "127.0.0.1", 0, token=TOKEN)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:{}".format(srv.server_address[1])


def run_chrome(chrome, url, profile, size, budget):
    cmd = [chrome, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
           "--user-data-dir=" + str(profile), "--window-size={},{}".format(*size),
           "--virtual-time-budget={}".format(budget), "--dump-dom", url]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=900)
    m = re.search(r'<pre id="h-result"[^>]*>(.*?)</pre>', proc.stdout, re.S)
    if not m:
        return {"done": False, "errors": ["no harness result (page did not load?)"], "checks": [],
                "timings": {}, "notes": [proc.stderr[-500:]]}
    return json.loads(html.unescape(m.group(1)))


SCENARIOS = ["pages", "hostile", "discoverProfile", "select", "storage", "stage", "waves", "drawers", "execute",
             "resilience", "token", "signin", "theme", "palette", "stream", "govern", "help", "flow", "reset", "terms",
             "migrate"]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--vms", type=int, default=200)
    ap.add_argument("--only", action="append", help="scenario name; repeatable")
    ap.add_argument("--scale", action="store_true", help="also run the 1800-VM rendering scenario")
    ap.add_argument("--chrome", help="path to chrome/msedge (default: auto-detect)")
    ap.add_argument("--keep", help="keep the workspace in this directory")
    args = ap.parse_args()

    chrome = args.chrome or find_chrome()
    if not chrome:
        print("no Chrome or Edge found; set CHROME=/path/to/chrome")
        return 2
    try:
        import yaml  # noqa: F401
    except ImportError:
        print("the fake kubectl needs PyYAML: pip install pyyaml")
        return 2

    base_tmp = Path(args.keep).resolve() if args.keep else Path(tempfile.mkdtemp(prefix="vcfa-ui-"))
    base_tmp.mkdir(parents=True, exist_ok=True)
    harness_dir = base_tmp / "harness"
    harness_dir.mkdir(exist_ok=True)
    install_harness(harness_dir)
    saved_env = dict(os.environ)

    plan = []   # (label, workspace kind, scenario, extra query, window size)
    wanted = args.only or SCENARIOS
    for s in wanted:
        if s in SCENARIOS:
            # govern turns on the two-person rule and reset wipes its campaign: each gets its
            # own workspace, so no other scenario sees it
            plan.append((s, s if s in ("govern", "reset", "terms", "migrate") else "main", s, "", (1440, 900)))
    if not args.only or "narrow" in (args.only or []):
        plan.append(("pages @ 390px", "main", "pages", "&narrow=1", (390, 844)))
    if not args.only or "terms" in (args.only or []):
        plan.append(("terms @ 390px", "terms-narrow", "terms", "&narrow=1", (390, 844)))
    if not args.only or "empty" in (args.only or []):
        plan.append(("pages on an empty workspace", "empty", "pages", "", (1440, 900)))
    if not args.only or "full" in (args.only or []):
        plan.append(("pages with Full rendering (glass)", "main", "pages", "&quality=full", (1440, 900)))
    if not args.only or "light" in (args.only or []):
        plan.append(("pages in light theme", "main", "pages", "&theme=light", (1440, 900)))
    if not args.only or "skins" in (args.only or []):
        plan.append(("pages in VMware Modern", "main", "pages", "&fxtheme=vmware-modern&quality=full", (1440, 900)))
        plan.append(("pages in vCenter Classic", "main", "pages", "&fxtheme=vcenter-classic&quality=full", (1440, 900)))
        plan.append(("pages in vCenter Classic @ 390px", "main", "pages", "&fxtheme=vcenter-classic&narrow=1", (390, 844)))
    if args.scale or "scale" in (args.only or []):
        plan.append(("scale: 1800 VMs", "scale", "scale", "", (1440, 900)))

    workspaces = {}
    failures = 0
    started = time.time()
    try:
        for label, kind, scenario, extra, size in plan:
            if kind not in workspaces:
                ws = base_tmp / kind
                if ws.exists():
                    shutil.rmtree(ws)
                ws.mkdir()
                print("building the '{}' workspace...".format(kind), flush=True)
                os.environ.clear()
                os.environ.update(saved_env)
                if kind == "empty":
                    app, vc = build(ws, 10, seed=False, hostile=False)
                elif kind in ("terms", "terms-narrow"):
                    app, vc = build(ws, 10, seed=False, hostile=False, accept=False)
                elif kind == "reset":
                    app, vc = build(ws, args.vms, hostile=False, scenario="wait", commit_action="Wait")
                elif kind == "migrate":
                    app, vc = build(ws, 20, seed=False, hostile=False, legacy=6)
                elif kind == "scale":
                    app, vc = build(ws, 1800, hostile=False, scenario="happy")
                else:
                    app, vc = build(ws, args.vms)
                srv, base = serve(app)
                workspaces[kind] = (app, vc, srv, base)
            app, vc, srv, base = workspaces[kind]
            profile = base_tmp / "profiles" / re.sub(r"\W+", "-", label)
            if profile.exists():
                shutil.rmtree(profile, ignore_errors=True)
            if kind == "migrate":
                extra += "&src={}&thumb={}".format(os.environ.get("VCFA_XVC_SOURCE", ""), fake_vcenter.THUMBPRINT["vcf"])
            query = "?s={}&t={}{}{}".format(scenario, TOKEN, extra, "&bad=1" if scenario == "token" else "")
            url = base + "/static/h_index.html" + query + "#/overview"
            t0 = time.time()
            res = run_chrome(chrome, url, profile, size, 240000)
            took = time.time() - t0
            bad = [c for c in res["checks"] if not c["ok"]]
            ok = res.get("done") and not bad and not res["errors"] and res["checks"]
            failures += 0 if ok else 1
            print("\n[{}] {}  ({} checks, {:.0f}s)".format("PASS" if ok else "FAIL", label,
                                                          len(res["checks"]), took))
            for c in bad:
                print("    x {}  {}".format(c["name"], c["detail"]))
            for e in res["errors"]:
                print("    ! {}".format(e[:600]))
            if not res.get("done"):
                print("    ! the scenario did not finish in the time budget")
            for n in res.get("notes", [])[:5]:
                if n:
                    print("    . {}".format(n[:200]))
            for k, v in sorted(res.get("timings", {}).items()):
                print("      {:<34} {:>6} ms".format(k, v))
    finally:
        for app, vc, srv, _ in workspaces.values():
            srv.shutdown()
            srv.server_close()
            app.close()
            vc.shutdown()
        os.environ.clear()
        os.environ.update(saved_env)
        if not args.keep:
            # each run leaves 150-450 MB of workspaces and Chrome profiles; /tmp is often a small tmpfs
            shutil.rmtree(base_tmp, ignore_errors=True)
    print("\n{} scenario(s), {} failed, {:.0f}s".format(len(plan), failures, time.time() - started))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
