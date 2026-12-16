'use strict';
/* VCFA Import Console — the pages. Each is built with view() from core.js:
 * load() fetches, paint() returns markup, act{} handles data-act clicks. */

const PAGE = 100;
const qs = (o) => new URLSearchParams(Object.entries(o).filter(([, v]) => v !== '' && v !== null && v !== undefined)).toString();
const countBy = (rows, key) => rows.reduce((m, r) => { m[r[key]] = (m[r[key]] || 0) + 1; return m; }, {});
const uniq = (xs) => Array.from(new Set(xs.filter((x) => x !== '' && x !== null && x !== undefined)));
const inFolder = (path, folder) => folder === '' || path === folder || (path || '').startsWith(folder + '/');

function kpi(lbl, value, sub, to, color) {
  return html`<div class="kpi ${to ? 'link' : ''}" style="--c:${color || 'transparent'}" ${to ? raw(`data-act="go" data-to="${esc(to.split('?')[0])}" data-q="${esc(to.split('?')[1] || '')}"`) : ''}>
    <div class="v" ${typeof value === 'number' ? raw('data-count="' + value + '" data-key="kpi:' + esc(lbl) + '"') : ''}>${typeof value === 'number' ? n(value) : value}</div><div class="l">${lbl}</div>${sub ? html`<div class="s">${sub}</div>` : ''}</div>`;
}

// The five stages are each one column: numbered sections, worked top to bottom
// (flowSec), ending in a bar that leads to the next stage (flowNext).
// state: done / now / warn / todo (not reachable yet) / opt (optional).
function flowSec(num, body, state, id) {
  return html`<section class="flow-sec ${state || ''}" ${id ? raw('id="' + esc(id) + '"') : ''}><span class="flow-n">${state === 'done' ? icon('check') : num}</span>
    <div class="flow-body">${body}</div></section>`;
}
function flowNext(ic, title, text, actions, ids) {
  ids = ids || {};
  return html`<div class="callout stickybar flow-next" style="background:var(--panel)"><div class="ic">${icon(ic)}</div>
    <div class="grow"><h3 ${ids.title ? raw('id="' + ids.title + '"') : ''}>${title}</h3><p ${ids.text ? raw('id="' + ids.text + '"') : ''}>${text}</p></div>${actions}</div>`;
}
function setSecState(id, state) {
  const el = document.getElementById(id);
  if (!el) return;
  ['done', 'now', 'warn', 'todo', 'opt'].forEach((k) => el.classList.toggle(k, k === state));
  const nEl = el.querySelector(':scope > .flow-n');
  if (nEl && state === 'done' && !nEl.querySelector('svg')) { nEl.dataset.n = nEl.textContent; mount(nEl, icon('check')); }
  if (nEl && state !== 'done' && nEl.dataset.n) { nEl.textContent = nEl.dataset.n; delete nEl.dataset.n; }
}

// ================================================================= OVERVIEW
function nextStep(d, p) {
  const c = d.counts;
  const lowest = (state) => { const w = d.waves.find((x) => x.counts[state]); return w ? w.wave : null; };
  const box = (tone, ic, title, text, btn) => html`<div class="callout ${tone}"><div class="ic">${icon(ic)}</div>
    <div class="grow"><h3>${title}</h3><p>${text}</p></div>${btn || ''}</div>`;
  const link = (lbl, to, q, primary) => html`<button class="btn ${primary === false ? '' : 'primary'}" data-act="go" data-to="${to}" data-q="${q || ''}">${lbl} ${icon('arrow')}</button>`;
  if (p && p.job) return box('', 'terminal', 'Running: ' + p.job.title, 'Progress and the live log are in the panel at the bottom of the screen.', html`<button class="btn" data-act="showJob" data-id="${p.job.id}">Show log</button>`);
  if (d.awaiting_commit) return box('warn', 'commit', plural(d.awaiting_commit, 'import') + ' waiting for commit', 'commitAction is Wait: these VMs are imported but held. Commit them, or roll them back to vCenter.', link('Review', 'execute'));
  if (d.failed) return box('bad', 'triage', plural(d.failed, 'VM') + ' need attention', 'Failures are grouped by cause on the Triage page, with the likely fix for each.', link('Triage', 'triage'));
  if (d.in_flight) return box('', 'refresh', plural(d.in_flight, 'VM') + ' in flight', 'Batches from an earlier session are still on the cluster. Watch them to record the outcome.', link('Execute', 'execute'));
  if (c.precheck_passed) { const w = lowest('precheck_passed'); return box('ok', 'execute', waveLabel(w) + ' is ready to import', plural(c.precheck_passed, 'VM') + ' passed precheck across all waves.', link('Import wave ' + w, 'execute', 'stage=import&waves=' + w)); }
  if (c.pending) { const w = lowest('pending'); return box('', 'shield', 'Precheck wave ' + w, 'Run preflight to verify the cluster, then precheck: the operator validates each VM without moving anything.', link('Go to Execute', 'execute', 'stage=precheck&waves=' + w)); }
  if (d.total && c.committed === d.total) return box('ok', 'check', 'Campaign complete', 'Every queued VM is committed in VCF Automation. Export the tracker from Activity for the change record.', link('Exports', 'activity', '', false));
  if (c.rolled_back) return box('', 'rollback', plural(c.rolled_back, 'VM') + ' handed back to vCenter', 'Their failed imports were rolled back. Once the cause is fixed, retry them from Triage and precheck again.', link('Triage', 'triage'));
  if (d.total) return box('', 'queue', 'Nothing left to run', 'Remaining VMs are skipped or rolled back. Retry or unskip them from the queue.', link('Queue', 'queue'));
  if (d.discovered.selected) return box('', 'stage', plural(d.discovered.selected, 'VM') + ' selected', 'Map their folders and networks to namespaces and subnets, then stage them into the import queue.', link('Map & Stage', 'stage'));
  if (d.discovered.total) return box('', 'select', plural(d.discovered.total, 'VM') + ' discovered', 'Pick the VMs to import. Folders are the unit of collection.', link('Select VMs', 'select'));
  return box('', 'discover', 'Start with discovery', 'Pull the VM inventory, folder tree and networks from vCenter. Read-only; nothing in vCenter changes.', link('Discover', 'discover'));
}

VIEWS.overview = view({
  title: 'Overview', sub: 'Where the campaign stands', live: true,
  async load(v) { v.d = await GET('/api/overview'); S.waves = v.d.waves.map((w) => w.wave); },
  paint(v) {
    const d = v.d, c = d.counts, st = d.stats || {};
    const fail = (w) => (w.counts.failed || 0) + (w.counts.precheck_failed || 0);
    return html`
      ${nextStep(d, S.pulse)}
      ${govCallouts(d, S.pulse)}
      <div class="mt">${FX.streamHtml(d)}</div>
      <div class="kpis mt">
        ${kpi('Discovered', d.discovered.total, n(d.discovered.selected) + ' selected', 'select', 'var(--accent)')}
        ${kpi('In the queue', d.total, plural(d.waves.length, 'wave'), 'queue')}
        ${kpi('Committed', d.committed, pct(d.committed, d.total) + ' of the queue', 'queue?state=committed', 'var(--s-committed)')}
        ${kpi('In flight', d.in_flight, plural(d.live_batches.length, 'live batch', 'live batches'), 'batches', 'var(--s-importing)')}
        ${kpi('Awaiting commit', d.awaiting_commit, 'commitAction ' + S.info.settings.commit_action, 'execute', 'var(--s-awaiting_commit)')}
        ${kpi('Need attention', d.failed, 'failed or precheck failed', 'triage', 'var(--s-failed)')}
        ${d.verify && d.committed ? kpi('Verified', d.verify.ok || 0, (d.verify.fail ? n(d.verify.fail) + ' failed · ' : '') + n(d.verify.none || 0) + ' not checked', 'queue?state=committed', 'var(--ok)') : ''}
      </div>
      ${d.total ? html`<div class="card mt"><div class="card-b">${segbar(c, d.total, true)}${legend(c)}
        ${st.import_seconds ? html`<div class="small faint mt-s">average import ${fmtDur(st.import_seconds.avg)}</div>` : ''}</div></div>` : ''}
      <div class="grid two mt">
        <div class="card"><div class="card-h"><h3>Waves</h3><span class="sub">run in order, lowest first</span>
          <div class="tools"><button class="btn sm" data-act="go" data-to="waves">Arrange ${icon('arrow')}</button></div></div>
          ${d.waves.length ? html`<div class="table-wrap"><table class="t"><thead><tr><th>Wave</th><th style="width:40%">Progress</th><th class="right">VMs</th><th class="right">Done</th><th class="right">Failed</th><th></th></tr></thead><tbody>
            ${d.waves.map((w) => html`<tr><td class="nowrap"><b>${waveLabel(w.wave)}</b>${waveEta(d, w) ? html`<div class="tiny faint" title="estimated time for what is left in this wave">${icon('clock')} ${waveEta(d, w)} left</div>` : ''}</td><td>${segbar(w.counts, w.total)}</td><td class="right num">${n(w.total)}</td>
              <td class="right num">${n(w.counts.committed || 0)}</td><td class="right num ${fail(w) ? 'bad-text' : ''}">${n(fail(w))}</td>
              <td class="right nowrap"><button class="btn xs" data-act="go" data-to="execute" data-q="stage=precheck&waves=${w.wave}" ${attr(!w.counts.pending, 'disabled')}>Precheck</button>
                <button class="btn xs" data-act="go" data-to="execute" data-q="stage=import&waves=${w.wave}" ${attr(!w.counts.precheck_passed, 'disabled')}>Import</button></td></tr>`)}
          </tbody></table></div>` : html`<div class="card-b muted">No waves yet — stage VMs first.</div>`}</div>
        <div class="card"><div class="card-h"><h3>Namespaces</h3><span class="sub">target Supervisor namespaces</span></div>
          ${d.namespaces.length ? html`<div class="table-wrap"><table class="t"><thead><tr><th>Namespace</th><th style="width:40%">Progress</th><th class="right">VMs</th><th class="right">Done</th></tr></thead><tbody>
            ${d.namespaces.map((x) => html`<tr class="click" data-act="go" data-to="queue" data-q="ns=${encodeURIComponent(x.namespace)}"><td class="mono small">${x.namespace}</td><td>${segbar(x.counts, x.total)}</td><td class="right num">${n(x.total)}</td><td class="right num">${n(x.counts.committed || 0)}</td></tr>`)}
          </tbody></table></div>` : html`<div class="card-b muted">No namespaces yet.</div>`}</div>
      </div>
      ${d.apps && d.apps.length ? html`<div class="card mt"><div class="card-h"><h3>Applications</h3><span class="sub">${S.info.features.app_together ? 'kept together: an app imports only when all of it is ready' : 'from the ' + (S.info.features.app_category || 'app') + ' tag or set by hand'}</span></div>
        <div class="table-wrap"><table class="t"><thead><tr><th>Application</th><th style="width:40%">Progress</th><th class="right">VMs</th><th class="right">Done</th><th>Waves</th></tr></thead><tbody>
        ${d.apps.map((a) => { const split = (d.app_splits || []).find((x) => x.app === a.app); return html`<tr class="click" data-act="go" data-to="queue" data-q="app=${encodeURIComponent(a.app)}">
          <td>${appTag(a.app)}</td><td>${segbar(a.counts, a.total)}</td><td class="right num">${n(a.total)}</td><td class="right num">${n(a.counts.committed || 0)}</td>
          <td class="small">${split ? html`<span class="warn-text">split: ${Object.keys(split.waves).join(', ')}</span>` : ''}</td></tr>`; })}</tbody></table></div></div>` : ''}
      <div class="grid two mt">
        <div class="card"><div class="card-h"><h3>Live batches</h3><span class="sub">${plural(d.live_batches.length, 'batch', 'batches')} on the cluster</span></div>
          ${d.live_batches.length ? html`<div class="table-wrap"><table class="t compact"><tbody>${d.live_batches.slice(0, 10).map((b) => html`<tr class="click" data-act="batch" data-ns="${b.namespace}" data-name="${b.name}">
            <td class="mono small">${b.name}</td><td><span class="tag">${b.stage}</span></td><td>${batchTag(b.state)}</td><td class="msg"><div>${b.message || ''}</div></td></tr>`)}</tbody></table></div>`
            : html`<div class="card-b muted small">Nothing in flight.</div>`}</div>
        <div class="card"><div class="card-h"><h3>Recent failures</h3><div class="tools"><button class="btn sm" data-act="go" data-to="triage" ${attr(!d.failed, 'disabled')}>Triage ${icon('arrow')}</button></div></div>
          ${d.recent_failures.length ? html`<div class="table-wrap"><table class="t compact"><tbody>${d.recent_failures.map((x) => html`<tr class="click" data-act="vm" data-moref="${x.moref}">
            <td><span class="vm-name">${x.vm_name}<small>${x.moref}</small></span></td><td>${pill(x.state)}</td><td class="msg"><div>${x.message || ''}</div></td></tr>`)}</tbody></table></div>`
            : html`<div class="card-b muted small">No failures.</div>`}</div>
      </div>
      <p class="small faint mt">run ${d.meta.run_id || '—'} · vCenter ${d.meta.vcenter || '—'} · discovered ${d.meta.discovered_at || 'never'} · ${n(st.transitions)} recorded transitions</p>`;
  },
});

function waveEta(d, w) {
  const e = (d.estimates || {})[w.wave];
  if (!e) return '';
  if (w.counts.pending || w.counts.precheck_failed) return eta(e.precheck.seconds + e.import.seconds);
  return e.import.seconds ? eta(e.import.seconds) : '';
}

// ================================================================= DISCOVER
VIEWS.discover = view({
  title: 'Discover', sub: 'Step 1 · read the VM inventory from vCenter',
  init(v) {
    const vc = S.info.vcenter;
    v.form = v.form || { server: vc.server || '', user: vc.user || '', password: '', insecure: false, powered_on: false, no_tools: false, concurrency: 12, remember: false, no_tags: false, allow_mass_removal: false,
      profile: 'full', no_placement: false, no_namespaces: false, no_subnets: false, no_storage_compliance: false, save_credentials: false };
  },
  async load(v) {
    const [o, d, r] = await Promise.all([GET('/api/overview'), GET('/api/discovered'), GET('/api/readiness'), xLoad(v)]);
    v.o = o;
    v.vms = d.vms;
    v.ready = r;
  },
  paint(v) {
    const f = v.form, o = v.o, vc = S.info.vcenter;
    const running = S.pulse && S.pulse.job && S.pulse.job.kind === 'discover';
    const dcs = uniq(v.vms.map((x) => x.datacenter)), clusters = uniq(v.vms.map((x) => x.cluster));
    const nets = uniq(v.vms.flatMap((x) => (x.networks || '').split(',')));
    const top = {};
    v.vms.forEach((x) => { const t = (x.folder || '').split('/')[0] || '(datacenter root)'; top[t] = (top[t] || 0) + 1; });
    const noTools = v.vms.filter((x) => x.tools_status && !/running/i.test(x.tools_status)).length;
    const found = !!o.discovered.total;
    const g = v.ready && v.ready.grades;
    return html`<div class="flow narrow">
      ${flowSec(1, html`<div class="card"><div class="card-h"><h3>Connect to vCenter</h3><span class="sub">read-only · nothing in vCenter changes</span></div>
        <div class="card-b stack">
          <div class="form-grid">
            <label class="field"><span>vCenter server</span><input class="input" id="f-server" data-input="field" data-k="server" value="${f.server}" placeholder="vcenter.example.local" autocomplete="off"></label>
            <label class="field"><span>User</span><input class="input" id="f-user" data-input="field" data-k="user" value="${f.user}" placeholder="administrator@vsphere.local" autocomplete="username"></label>
            <label class="field"><span>Password ${tip('vc_password')}</span><input class="input" id="f-pass" type="password" data-input="field" data-k="password" value="${f.password}" data-enter="discover"
              placeholder="${vc.password_from_env ? 'from VCFA_VC_PASSWORD' : ''}" autocomplete="current-password">
              <small>Used for this discovery only; never stored.</small></label>
            <label class="field"><span>Parallel detail reads ${tip('concurrency')}</span><input class="input" type="number" min="1" max="32" id="f-conc" data-input="field" data-k="concurrency" value="${f.concurrency}"></label>
          </div>
          <label class="field"><span>Discovery profile ${tip('discover_profile')}</span>
            <select class="input" data-change="profile">
              <option value="full" ${attr(f.profile !== 'refresh', 'selected')}>Full -- everything, every time</option>
              <option value="refresh" ${attr(f.profile === 'refresh', 'selected')}>Refresh -- skip storage policy & tags, for a quick re-sync</option>
            </select></label>
          <details class="opts" ${attr(v.optsOpen || f.powered_on || f.no_tools || f.no_placement || f.insecure || f.no_tags
              || f.no_namespaces || f.no_subnets || f.no_storage_compliance || f.remember || f.allow_mass_removal, 'open')} data-toggle="optsOpen"><summary>Options</summary>
            <div class="stack mt-s" style="gap:10px">
              <label class="check"><input type="checkbox" data-change="field" data-k="powered_on" ${attr(f.powered_on, 'checked')}> Powered-on VMs only ${tip('powered_on')}</label>
              <label class="check"><input type="checkbox" data-change="field" data-k="no_tools" ${attr(f.no_tools, 'checked')}> Skip the VM Tools check ${tip('no_tools')}</label>
              <label class="check"><input type="checkbox" data-change="field" data-k="no_placement" ${attr(f.no_placement, 'checked')}> Skip folder/cluster placement ${tip('no_placement')}</label>
              <label class="check"><input type="checkbox" data-change="field" data-k="no_tags" ${attr(f.no_tags, 'checked')}> Skip vCenter tags ${tip('no_tags')}</label>
              <label class="check"><input type="checkbox" data-change="field" data-k="no_namespaces" ${attr(f.no_namespaces, 'checked')}> Skip the namespace list ${tip('no_namespaces')}</label>
              <label class="check"><input type="checkbox" data-change="field" data-k="no_subnets" ${attr(f.no_subnets, 'checked')}> Skip each namespace's subnets ${tip('no_subnets')}</label>
              <label class="check"><input type="checkbox" data-change="field" data-k="no_storage_compliance" ${attr(f.no_storage_compliance, 'checked')}> Skip storage-policy compliance ${tip('no_storage_compliance')}
                <span class="muted small">(2 fewer vCenter calls per VM -- the biggest single cost on a large inventory)</span></label>
              <label class="check"><input type="checkbox" data-change="field" data-k="insecure" ${attr(f.insecure, 'checked')}> Skip TLS verification ${tip('insecure')}</label>
              <label class="check"><input type="checkbox" data-change="field" data-k="remember" ${attr(f.remember, 'checked')}> Keep these credentials in memory for post-import verification ${tip('remember')}
                <span class="muted small">(never written to disk; gone when the console stops)</span></label>
              ${S.info.me.role === 'admin' && S.info.features.saved_auth_available ? html`
              <label class="check"><input type="checkbox" data-change="field" data-k="save_credentials" ${attr(f.save_credentials, 'checked')}> Save this credential to this machine ${tip('save_credentials')}
                <span class="muted small">(admin only -- OS secret store, not a file; lets discover and the import gate skip the password next time)</span></label>
              ${S.info.features.vcenter_password_saved ? html`<a role="button" class="small" data-act="forgetVcAuth">Forget the saved credential</a>` : ''}` : ''}
              <label class="check"><input type="checkbox" data-change="field" data-k="allow_mass_removal" ${attr(f.allow_mass_removal, 'checked')}> Allow mass removal ${tip('mass_removal')}
                <span class="muted small">(remove VMs gone from vCenter even when that is more than half the inventory)</span></label>
            </div></details>
          ${f.insecure ? html`<div class="note warn">TLS verification is off: fine for a lab with a self-signed certificate, not for production.</div>` : ''}
          <div id="disc-progress">${running ? discProgress(S.pulse.job) : ''}</div>
        </div>
        <div class="card-f"><button class="btn primary" data-act="discover" ${attr(!!(S.pulse && S.pulse.job), 'disabled')}>${icon('discover')} ${found ? 'Re-discover' : 'Discover inventory'}</button>
          <span class="small muted">${found ? html`Re-discovering refreshes VM facts, keeps your selection, and removes VMs no longer in vCenter. ${tip('rediscovery')}` : 'Reads VMs, folders, networks and tags.'}</span></div>
      </div>`, found ? 'done' : 'now')}
      ${flowSec(2, xDiscoverCard(v), xOn(v) ? (v.x.inventory.vms.length ? 'done' : 'now') : 'opt', 'sec-legacy')}
      ${flowSec(3, html`<div class="card"><div class="card-h"><h3>What was found</h3>${found ? html`<span class="sub">${o.meta.vcenter} · ${o.meta.discovered_at}</span>` : ''}</div>
        ${found ? html`<div class="card-b stack">
          ${rediscoveryNote(v.lastPass)}
          <div class="kpis">${kpi('VMs', o.discovered.total, '')}${kpi('Selected', o.discovered.selected, '')}${kpi('Clusters', clusters.length, plural(dcs.length, 'datacenter'))}${kpi('Networks', nets.length, '')}</div>
          <div><div class="section-title" style="margin-top:4px">Top-level folders</div>
            <div class="chips">${Object.entries(top).sort((a, b) => b[1] - a[1]).map(([k, c]) => html`<span class="chip" data-act="go" data-to="select" data-q="folder=${encodeURIComponent(k === '(datacenter root)' ? '' : k)}">${icon('folder')} ${k} <span class="n">${n(c)}</span></span>`)}</div></div>
        </div>` : html`<div class="card-b small muted">The VMs, folders, clusters and networks appear here once discovery has run.</div>`}</div>`, found ? '' : 'todo')}
      ${flowSec(4, html`<div class="card"><div class="card-h"><h3>Readiness ${tip('readiness')}</h3><span class="sub">advisory — the operator's precheck is the authority</span></div>
        <div class="card-b">${found && g ? readinessPanel(v.ready, true) : html`<span class="small muted">Once discovered, each VM is graded ready, check first, or likely to fail.</span>`}</div></div>`,
        !found ? 'todo' : g && g.block ? 'warn' : '')}
      ${found || (xOn(v) && v.x.inventory.vms.length) ? flowNext('select', plural(o.discovered.total + (xOn(v) ? v.x.inventory.vms.length : 0), 'VM') + ' discovered',
        (o.discovered.selected ? n(o.discovered.selected) + ' selected so far. ' : '') + 'Next, choose what to import.',
        html`<button class="btn primary" data-act="go" data-to="select">Next: Select VMs ${icon('arrow')}</button>`) : ''}
    </div>`;
  },
  onPulse(v, p) {
    const el = $('#disc-progress');
    if (el) mount(el, p.job && p.job.kind === 'discover' ? discProgress(p.job) : '');
  },
  onJobDone(v, j) {
    if (String(j.kind).startsWith('migrate_')) { v.refresh(); return; }
    if (j.kind !== 'discover') { v.render(); return; }
    if (j.result) v.lastPass = j.result;
    v.form.allow_mass_removal = false;     // a one-off override, never sticky
    v.refresh();
  },
  act: {
    field(t, e, v) { v.form[t.dataset.k] = t.type === 'checkbox' ? t.checked : t.value; if (t.type === 'checkbox') v.render(); },
    optsOpen(t, e, v) { v.optsOpen = t.open; },
    // Sets the profile's bundled defaults onto the plain checkboxes, which stay the
    // single source of truth sent to /api -- so ticking one back off after picking
    // "Refresh" is still possible, it just stops matching either named profile.
    profile(t, e, v) {
      v.form.profile = t.value;
      const refresh = t.value === 'refresh';
      v.form.no_tags = refresh;
      v.form.no_storage_compliance = refresh;
      v.render();
    },
    async discover(t, e, v) {
      const f = v.form;
      if (!f.server || !f.user) { toast('Server and user are required', '', 'warn'); return; }
      // A saved password only covers the exact account it was saved for -- if the
      // fields still match what /api/info prefilled from it, no need to ask again;
      // the server is the real authority either way and will say clearly if not.
      const savedCovers = S.info.features.vcenter_password_saved
        && f.server === S.info.vcenter.server && f.user === S.info.vcenter.user;
      if (!f.password && !S.info.vcenter.password_from_env && !savedCovers) {
        toast('Enter the vCenter password', '', 'warn'); $('#f-pass').focus(); return;
      }
      if (f.save_credentials && f.password) {
        try {
          await POST('/api/vcenter/auth/save', { server: f.server, user: f.user, password: f.password, insecure: f.insecure });
          toast('Credential saved to this machine', '', 'ok');
        } catch (err) { toast('Not saved', err.message, 'bad'); }
      }
      const job = await startJob('discover', Object.assign({}, f, { concurrency: parseInt(f.concurrency, 10) || 12 }));
      if (job) { f.password = ''; f.save_credentials = false; v.render(); }
    },
    async forgetVcAuth(t, e, v) {
      const ok = await modal({ title: 'Forget the saved vCenter credential?', confirm: 'Forget it', danger: true,
        body: html`<p>Future discoveries and the import gate will ask for a password again.</p>` });
      if (!ok) return;
      try { await POST('/api/vcenter/auth/forget', {}); toast('Saved credential removed', '', 'ok'); S.info = await GET('/api/info'); v.render(); }
      catch (err) { toast('Could not remove it', err.message, 'bad'); }
    },
  },
});
// What the last discovery pass changed besides adding and refreshing: renames, moves,
// VMs gone from vCenter. The full list is in the job log.
function rediscoveryNote(r) {
  if (!r) return '';
  if (r.held) return html`<div class="note warn"><b>Nothing was removed.</b> vCenter reports ${plural(r.held, 'VM')} of the inventory gone, more than half:
    usually the account lost sight of part of it. Check its permissions, or tick <i>Allow mass removal</i> under Options and discover again. ${tip('mass_removal')}</div>`;
  const parts = [];
  if (r.removed) parts.push(html`<b>${plural(r.removed, 'VM')}</b> no longer in vCenter, removed${r.queue_skipped ? html` (${n(r.queue_skipped)} were queued and are now skipped)` : ''}`);
  if (r.renamed) parts.push(html`<b>${n(r.renamed)}</b> renamed`);
  if (r.moved) parts.push(html`<b>${n(r.moved)}</b> moved to another folder`);
  if (r.untouched) parts.push(html`<b>${n(r.untouched)}</b> gone from vCenter but in flight or committed: left as is`);
  if (r.unconfirmed) parts.push(html`<b>${n(r.unconfirmed)}</b> could not be confirmed and were kept`);
  if (!parts.length) return '';
  return html`<div class="note ${r.untouched || r.unconfirmed ? 'warn' : 'info'}" id="disc-changes">Last pass: ${parts.map((p, i) => html`${i ? ' · ' : ''}${p}`)}. The job log lists each one. ${tip('rediscovery')}</div>`;
}
function readinessPanel(r, bare) {
  if (!r || !(r.grades.ready + r.grades.warn + r.grades.block)) return '';
  const g = r.grades;
  return html`<div>${bare ? '' : html`<div class="section-title" style="margin-top:4px">Readiness <span class="tiny faint">advisory — the operator's precheck is the authority</span></div>`}
    <div class="chips">
      <span class="chip" data-act="go" data-to="select" data-q="readiness=ready">${gradeTag('ready')} <span class="n">${n(g.ready)}</span></span>
      <span class="chip" data-act="go" data-to="select" data-q="readiness=warn">${gradeTag('warn')} <span class="n">${n(g.warn)}</span></span>
      <span class="chip" data-act="go" data-to="select" data-q="readiness=block">${gradeTag('block')} <span class="n">${n(g.block)}</span></span></div>
    ${r.findings.length ? html`<ul class="plain small mt-s">${r.findings.filter((f) => f.level !== 'info').slice(0, 5).map((f) => html`<li><b>${n(f.count)}</b> · ${f.title} <span class="muted">— ${f.advice}</span></li>`)}</ul>` : ''}</div>`;
}
function discProgress(job) {
  const p = job.progress;
  return html`<div class="stack" style="gap:6px"><div class="row small"><span class="spinner"></span><b>Discovering…</b>
    <span class="muted">${p ? n(p.done) + ' of ' + n(p.total) + ' VM details read' : 'listing VMs, folders and networks'}</span></div>
    <div class="progress ${p ? '' : 'indet'}"><span style="width:${p ? pct(p.done, p.total) : '30%'}"></span></div></div>`;
}

// =================================================================== SELECT
function buildTree(vms) {
  const dcs = new Map();
  for (const vm of vms) {
    const dc = vm.datacenter || '';
    const parts = (vm.folder || '').split('/').filter(Boolean);
    if (!dcs.has(dc)) dcs.set(dc, new Map());
    const nodes = dcs.get(dc);
    for (let i = 0; i <= parts.length; i++) {
      const path = parts.slice(0, i).join('/');
      let nd = nodes.get(path);
      if (!nd) {
        nd = { path, name: i ? parts[i - 1] : '', depth: i, children: [], subtree: 0, sel: 0 };
        nodes.set(path, nd);
        if (i > 0) nodes.get(parts.slice(0, i - 1).join('/')).children.push(path);
      }
      nd.subtree++;
      if (vm.selected) nd.sel++;
    }
  }
  return dcs;
}

// ---- Storage: every VM measured against the policies its target namespace offers (service.storage_breakdown).
const STORAGE = { pass: ['ok', 'pass'], fail: ['bad', 'fail'], unknown: ['warn', 'unknown'], no_target: ['', 'no target'] };
const CHECK = { pass: ['ok', '✓'], fail: ['bad', '✗'], unknown: ['warn', '?'] };
const gib = (mib) => (mib === null || mib === undefined ? '' : mib >= 1024 ? n(Math.round(mib / 1024)) + ' GiB' : n(mib) + ' MiB');
function storageTag(x) {
  const s = x.storage;
  if (!s) return '';
  const [c, l] = STORAGE[s.verdict] || ['', s.verdict];
  const open = VIEWS.select.sopen && VIEWS.select.sopen.has(x.moref);
  return html`<button class="tag stag ${c}" data-act="storageOpen" data-moref="${x.moref}" aria-expanded="${open ? 'true' : 'false'}"
      title="${(s.issues || []).join('\n') || 'Click for the policy of each disk and what the namespace offers'}">${l} <span class="caret-s">${open ? '▾' : '▸'}</span></button>
    ${s.verdict === 'fail' || s.verdict === 'unknown' ? html`<div class="tiny faint clip stag-why">${(s.issues || [])[0] || ''}</div>` : ''}`;
}
function storageDetail(x, cols) {
  const s = x.storage;
  const offers = s.offers.map((o) => o.name + (o.limit !== null && o.limit !== undefined ? ' (limit ' + gib(o.limit) + ')' : '')).join(', ');
  const target = s.namespace
    ? html`<b class="mono">${s.namespace}</b> <span class="faint">from ${s.ns_source}</span>`
    : html`<b>none yet</b> <span class="faint">— set a namespace above, or map its folder in the next step</span>`;
  const row = (p) => html`<tr class="${p.policy_check === 'fail' || p.compliance === 'fail' ? 'bad-row' : ''}">
    <td><b>${p.label}</b>${p.key !== 'home' ? html`<div class="tiny faint">${p.backing || 'disk ' + p.key}${p.capacity_gb ? ' · ' + p.capacity_gb + ' GB' : ''}</div>` : ''}</td>
    <td>${p.policy ? html`<b>${p.policy_name}</b>` : html`<span class="bad-text">no policy</span>`}</td>
    <td>${p.offered === null ? html`<span class="tag warn">? namespace not read</span>` : html`<span class="tag ${CHECK[p.policy_check][0]}">${CHECK[p.policy_check][1]} ${p.offered ? 'offered' : 'not offered'}</span>`}</td>
    <td><span class="tag ${CHECK[p.compliance][0]}">${CHECK[p.compliance][1]} ${p.status ? p.status.toLowerCase().replace(/_/g, ' ') : 'no answer'}</span>${p.cause ? html`<div class="tiny bad-text">${p.cause}</div>` : ''}</td>
    <td>${p.datastore ? html`<span class="mono">${p.datastore}</span>` : html`<span class="faint">${p.key === 'home' ? '—' : s.disks_read ? 'not reported' : 'Discover again'}</span>`}</td></tr>`;
  return html`<tr class="subrow"><td colspan="${cols}"><div class="sdetail">
    <div class="small"><b>Target namespace:</b> ${target}${s.offers_known ? html` · <b>offers:</b> ${offers || html`<span class="bad-text">no storage policy</span>`}` : (s.namespace ? html` · <span class="warn-text">which policies it offers has not been read — use <i>Read from vCenter</i> below</span>` : '')}</div>
    <table class="t sparts"><thead><tr><th>Part</th><th>Storage policy</th><th>Namespace offers it?</th><th>vCenter's compliance check</th><th>Datastore</th></tr></thead>
      <tbody>${s.parts.map(row)}</tbody></table>
    ${s.issues.length ? html`<ul class="plain small">${s.issues.map((i) => html`<li>${i}</li>`)}</ul>` : ''}
    <div class="tiny faint">Thin or thick provisioning and datastore placement are enforced by the policy: a disk that breaks the rule reads <i>non compliant</i> above, with vCenter's own cause. vCenter's API does not report a per-disk thin/thick flag, so the tool shows the verdict, not the setting. ${tip('storage_check')}</div>
  </div></td></tr>`;
}
// What each namespace offers and how the VMs aimed at it measure up: the reference the column compares against.
function storageCatalog(v) {
  const cat = (v.meta && v.meta.storage_catalog) || { read: false, namespaces: [] };
  const per = new Map();
  for (const x of v.vms) {
    if (!x.selected || !x.storage || !x.storage.namespace) continue;
    const c = per.get(x.storage.namespace) || { pass: 0, fail: 0, unknown: 0, no_target: 0 };
    c[x.storage.verdict] = (c[x.storage.verdict] || 0) + 1;
    per.set(x.storage.namespace, c);
  }
  const listed = new Set(cat.namespaces.map((c) => c.name));
  const extra = [...per.keys()].filter((k) => !listed.has(k)).sort();
  const tally = (c) => (c ? html`${c.pass ? html`<span class="tag ok">${n(c.pass)} pass</span> ` : ''}${c.fail ? html`<span class="tag bad">${n(c.fail)} fail</span> ` : ''}${c.unknown ? html`<span class="tag warn">${n(c.unknown)} unknown</span>` : ''}` : html`<span class="faint">none selected</span>`);
  return html`<div class="card"><div class="card-h"><h3>Storage policies each namespace offers ${tip('storage_check')}</h3>
      <span class="sub">read from vCenter · the VMs you selected are measured against these</span>
      <div class="tools"><button class="btn xs" data-act="readCatalog" title="Ask vCenter again which storage policies each namespace offers (no VMs are read)">${icon('discover')} Read from vCenter</button></div></div>
    ${cat.read ? '' : html`<div class="note warn" style="margin:12px 18px">No namespace's storage policies are on record yet, so every VM reads <b>unknown</b>. Run Discover, or <i>Read from vCenter</i>.</div>`}
    <div class="table-wrap"><table class="t"><thead><tr><th>Namespace</th><th>Storage policies it offers (limit)</th><th>Selected VMs aimed at it</th></tr></thead>
      <tbody>${cat.namespaces.map((c) => html`<tr><td class="mono">${c.name}</td>
        <td>${c.offers.length ? c.offers.map((o) => html`<span class="tag vtag" title="${o.id}">${o.name}${o.limit !== null && o.limit !== undefined ? ' · ' + gib(o.limit) : ''}</span> `) : html`<span class="bad-text">no storage policy assigned</span>`}</td>
        <td>${tally(per.get(c.name))}</td></tr>`)}
        ${extra.map((k) => html`<tr><td class="mono">${k}</td><td><span class="warn-text">not read from vCenter — not a namespace vCenter lists, or this login cannot read it</span></td><td>${tally(per.get(k))}</td></tr>`)}
        ${!cat.namespaces.length && !extra.length ? html`<tr><td colspan="3" class="faint">Nothing read yet.</td></tr>` : ''}</tbody></table></div></div>`;
}

function storageProblems(v) { return v.vms.filter((x) => x.selected && ['fail', 'unknown'].includes(x.storage_verdict)).length; }
// The headline of the storage check: how many of the selected VMs pass, and a way straight to the ones that do not.
function storageBar(v, selCount) {
  const pool = v.vms.filter((x) => x.storage && (selCount ? x.selected : true));
  const c = { pass: 0, fail: 0, unknown: 0, no_target: 0 };
  pool.forEach((x) => { c[x.storage_verdict] = (c[x.storage_verdict] || 0) + 1; });
  const bad = c.fail + c.unknown;
  const chip = (k, label) => html`<button class="chip ${v.f.storage === k ? 'on' : ''}" data-act="storageSet" data-k="${v.f.storage === k ? '' : k}"><span class="tag ${STORAGE[k][0]}">${label}</span> <span class="n">${n(c[k])}</span></button>`;
  // The filter can also be on for a reason this bar's own counts don't show (a different folder, a value set from the Discover page):
  // whenever it's on, the way out stays here too, not just in the filter-chips row above the table.
  const exit = v.f.storage ? html` <button class="btn xs ghost" data-act="storageSet" data-k="">Show all VMs</button>` : '';
  return html`<div class="storagebar ${bad ? 'bad' : ''}"><span><b>Storage policy check</b> of ${selCount ? 'the ' + n(selCount) + ' selected VMs' : 'all ' + n(pool.length) + ' VMs'}:</span>
    <div class="chips">${chip('pass', 'pass')}${chip('fail', 'fail')}${chip('unknown', 'unknown')}${c.no_target ? chip('no_target', 'no target yet') : ''}</div>
    ${bad ? html`<span class="bad-text small"><b>${plural(bad, 'VM')}</b> will be held back from precheck. <button class="btn xs" data-act="storageSet" data-k="problem">Show them</button> Click a tag for the disk-by-disk reason.</span>${exit}` : html`<span class="muted small">Click a tag for each disk's policy, compliance and datastore.</span>${exit}`}</div>`;
}
const POWER_L = { on: 'Powered on', off: 'Powered off' };
const TOOLS_L = { ok: 'Tools running', bad: 'Tools not running' };
const READY_L = { ready: 'Ready', warn: 'Check first', block: 'Likely to fail' };
const SHOW_L = { sel: 'Selected only', unsel: 'Not selected only' };
const STORAGE_L = { problem: 'Storage: fail or unknown', pass: 'Storage: pass', fail: 'Storage: fail', unknown: 'Storage: unknown', no_target: 'Storage: no target yet' };
// The one definition of "no filter active"; init() and "Clear filters" both start from a copy of this,
// so a filter added later can't survive Clear filters by missing from a second, drifted literal.
const SELECT_F0 = { q: '', dc: null, folder: null, cluster: '', network: '', power: '', tools: '', show: 'all', ready: '', tag: '', app: '', storage: '' };
// Every filter in v.f that is narrowing the VM list right now, as a removable chip -- the one
// place to see, and clear, what's hiding a VM. Independent of folder, bad counts or which page
// turned a filter on, so it can't disappear the way the storage filter used to.
function filterChips(v) {
  const f = v.f, items = [];
  if (f.q.trim()) items.push(['q', 'Search "' + f.q.trim() + '"']);
  if (f.folder !== null) items.push(['folder', 'Folder: ' + (f.folder || '(root)')]);
  if (f.cluster) items.push(['cluster', 'Cluster: ' + f.cluster]);
  if (f.network) items.push(['network', 'Network: ' + f.network]);
  if (f.power) items.push(['power', POWER_L[f.power]]);
  if (f.tools) items.push(['tools', TOOLS_L[f.tools]]);
  if (f.show !== 'all') items.push(['show', SHOW_L[f.show]]);
  if (f.ready) items.push(['ready', 'Readiness: ' + READY_L[f.ready]]);
  if (f.storage) items.push(['storage', STORAGE_L[f.storage] || f.storage]);
  if (f.tag) items.push(['tag', 'Tag: ' + f.tag]);
  if (f.app) items.push(['app', 'App: ' + (f.app === '(none)' ? 'none' : f.app)]);
  if (!items.length) return '';
  return html`<div class="toolbar thin filterchips"><span class="small muted">Filtering by</span>
    ${items.map(([k, label]) => html`<span class="chip fchip on">${label}<button class="x" data-act="clearFilter" data-k="${k}" aria-label="Clear ${label}">×</button></span>`)}
    ${items.length > 1 ? html`<button class="btn xs ghost" data-act="clearFilters">Clear filters</button>` : ''}</div>`;
}

VIEWS.select = view({
  title: 'Select VMs', sub: 'Step 2 · choose what to import; folders are the unit of collection',
  init(v, p) {
    v.f = v.f || Object.assign({}, SELECT_F0);
    v.sopen = v.sopen || new Set();
    if (p.storage !== undefined) v.f.storage = p.storage;
    if (p.folder !== undefined) { v.f.folder = p.folder; v.f.dc = null; }
    if (p.readiness !== undefined) v.f.ready = p.readiness;
    v.sort = v.sort || { key: 'name', dir: 1 };
    v.page = 0;
    v.open = v.open || new Set();
  },
  async load(v) {
    const [d] = await Promise.all([GET('/api/discovered'), xLoad(v)]);
    v.vms = d.vms; v.meta = d.meta; v.byMoref = new Map(v.vms.map((x) => [x.moref, x]));
    if (v.params.src === 'legacy') v.src = 'legacy';
    loadClusterNs().then(() => { if (S.view === v && v.loaded) v.render(); });
  },
  filtered(v) {
    const f = v.f, q = f.q.trim().toLowerCase().split(/\s+/).filter(Boolean);
    return v.vms.filter((x) => {
      if (f.folder !== null && !((f.dc === null || x.datacenter === f.dc) && inFolder(x.folder || '', f.folder))) return false;
      if (f.cluster && x.cluster !== f.cluster) return false;
      if (f.network && !(x.networks || '').split(',').includes(f.network)) return false;
      if (f.power === 'on' && x.power_state !== 'POWERED_ON') return false;
      if (f.power === 'off' && x.power_state === 'POWERED_ON') return false;
      if (f.tools === 'ok' && !/running/i.test(x.tools_status || '')) return false;
      if (f.tools === 'bad' && /running/i.test(x.tools_status || '')) return false;
      if (f.show === 'sel' && !x.selected) return false;
      if (f.show === 'unsel' && x.selected) return false;
      if (f.ready && x.readiness !== f.ready) return false;
      if (f.storage === 'problem' ? !['fail', 'unknown'].includes(x.storage_verdict) : f.storage && x.storage_verdict !== f.storage) return false;
      if (f.tag && !(x.tags || []).includes(f.tag)) return false;
      if (f.app && (f.app === '(none)' ? x.app : x.app !== f.app)) return false;
      if (q.length) {
        const hay = [x.name, x.moref, x.cluster, x.folder, x.networks, x.guest_os, x.namespace, x.app, x.ip, (x.tags || []).join(' ')].join(' ').toLowerCase();
        if (!q.every((t) => hay.includes(t))) return false;
      }
      return true;
    });
  },
  paint(v) {
    // Two sources: VMs already on the VCF vCenter (import) and, once one is connected, a legacy vCenter's (move, then import)
    const sw = xSourceSwitch(v);
    if (xOn(v) && v.src === 'legacy') return html`${sw}${xSelectPage(v)}`;
    return html`${sw}${v.paintVcf(v)}`;
  },
  paintVcf(v) {
    if (!v.vms.length) return emptyState('discover', 'Nothing discovered yet', 'Discover the vCenter inventory first.', html`<button class="btn primary" data-act="go" data-to="discover">Discover</button>`);
    const rows = sortRows(VIEWS.select.filtered(v), v.sort.key, v.sort.dir);
    v.rows = rows;
    const maxPage = Math.max(0, Math.ceil(rows.length / PAGE) - 1);
    if (v.page > maxPage) v.page = maxPage;
    const pageRows = rows.slice(v.page * PAGE, (v.page + 1) * PAGE);
    const selCount = v.vms.filter((x) => x.selected).length;
    const inViewSel = rows.filter((x) => x.selected).length;
    const noNs = v.vms.filter((x) => x.selected && !x.namespace).length;
    const clusters = uniq(v.vms.map((x) => x.cluster)).sort();
    const nets = uniq(v.vms.flatMap((x) => (x.networks || '').split(','))).sort();
    const nss = uniq(v.vms.map((x) => x.namespace)).sort();
    const apps = uniq(v.vms.map((x) => x.app)).sort();
    const tags = uniq(v.vms.flatMap((x) => x.tags || [])).sort();
    const f = v.f;
    const allOnPage = pageRows.length && pageRows.every((x) => x.selected);
    const where = f.folder === null ? 'every folder' : (f.folder || '(root)');
    return html`<div class="flow">
      ${flowSec(1, html`<div class="card"><div class="card-h"><h3>Folders ${tip('selection')}</h3><span class="sub">tick a folder to select its whole subtree · click a name to list only its VMs</span></div>
        <div class="tree" data-scroll="tree">
          <div class="tnode ${f.folder === null ? 'on' : ''}" data-act="folder" data-path="" data-all="1"><span class="caret"></span><span class="name">All folders</span><span class="cnt"><b>${n(selCount)}</b> / ${n(v.vms.length)}</span></div>
          ${treeHtml(v)}</div></div>`, selCount ? 'done' : 'now')}
      ${flowSec(2, html`<div class="card">
          <div class="card-h"><h3>VMs</h3><span class="sub">in ${where} · filter, then tick the ones to import</span></div>
          <div class="toolbar">
            <div class="search">${icon('search')}<input class="input" id="sel-q" placeholder="Search name, moref, network, OS…" value="${f.q}" data-input="q"></div>
            <select class="select" data-change="filter" data-k="cluster"><option value="">All clusters</option>${clusters.map((c) => html`<option ${attr(f.cluster === c, 'selected')}>${c}</option>`)}</select>
            <select class="select" data-change="filter" data-k="network"><option value="">All networks</option>${nets.map((c) => html`<option ${attr(f.network === c, 'selected')}>${c}</option>`)}</select>
            <select class="select" data-change="filter" data-k="power"><option value="">Any power</option><option value="on" ${attr(f.power === 'on', 'selected')}>Powered on</option><option value="off" ${attr(f.power === 'off', 'selected')}>Powered off</option></select>
            <select class="select" data-change="filter" data-k="tools"><option value="">Any Tools</option><option value="ok" ${attr(f.tools === 'ok', 'selected')}>Tools running</option><option value="bad" ${attr(f.tools === 'bad', 'selected')}>Tools not running</option></select>
            <select class="select" data-change="filter" data-k="ready"><option value="">Any readiness</option>${[['ready', 'Ready'], ['warn', 'Check first'], ['block', 'Likely to fail']].map(([k, l]) => html`<option value="${k}" ${attr(f.ready === k, 'selected')}>${l}</option>`)}</select>
            <select class="select" data-change="filter" data-k="storage"><option value="">Any storage</option>${Object.entries(STORAGE_L).map(([k, l]) => html`<option value="${k}" ${attr(f.storage === k, 'selected')}>${l}</option>`)}</select>
            ${apps.length ? html`<select class="select" data-change="filter" data-k="app"><option value="">Any app</option><option value="(none)" ${attr(f.app === '(none)', 'selected')}>No app</option>${apps.map((a) => html`<option ${attr(f.app === a, 'selected')}>${a}</option>`)}</select>` : ''}
            ${tags.length ? html`<select class="select" data-change="filter" data-k="tag"><option value="">Any tag</option>${tags.map((t) => html`<option ${attr(f.tag === t, 'selected')}>${t}</option>`)}</select>` : ''}
            <div class="seg">${[['all', 'All'], ['sel', 'Selected'], ['unsel', 'Not selected']].map(([k, l]) => html`<button class="${f.show === k ? 'on' : ''}" data-act="show" data-k="${k}">${l}</button>`)}</div>
          </div>
          ${filterChips(v)}
          <div class="toolbar thin">${savedViews('select')}</div>
          ${storageBar(v, selCount)}
          <div class="bulkbar">
            <span><b>${n(rows.length)}</b> match · <b>${n(inViewSel)}</b> of them selected</span>
            <button class="btn sm" data-act="selMatching" data-on="1" ${attr(!rows.length, 'disabled')}>Select all ${n(rows.length)}</button>
            <button class="btn sm" data-act="selMatching" data-on="0" ${attr(!inViewSel, 'disabled')}>Deselect</button>
          </div>
          <details class="bulkmore" ${attr(v.bulkOpen, 'open')} data-toggle="bulkOpen"><summary>Set a namespace, wave or application on the selected VMs <span class="muted">— optional; the maps in the next step usually decide</span></summary>
            <div class="bulkbar">
              <input class="input sm" id="bulk-ns" list="ns-list" placeholder="namespace" style="width:180px">
              <button class="btn sm" data-act="bulkNs" ${attr(!inViewSel, 'disabled')}>Set namespace</button>${tip('namespace')}
              <input class="input sm" id="bulk-wave" type="number" min="0" placeholder="wave" style="width:74px">
              <button class="btn sm" data-act="bulkWave" ${attr(!inViewSel, 'disabled')}>Set wave</button>${tip('wave')}
              <input class="input sm" id="bulk-app" list="app-list" placeholder="application" style="width:140px">
              <button class="btn sm" data-act="bulkApp" ${attr(!inViewSel, 'disabled')}>Set app</button>
              <datalist id="ns-list">${nsOptions(nss)}</datalist>
              <datalist id="app-list">${apps.map((x) => html`<option value="${x}">`)}</datalist>
            </div></details>
          <div class="table-wrap"><table class="t">
            <thead><tr><th class="chk"><input type="checkbox" data-act="selPage" title="Select this page" ${attr(allOnPage, 'checked')}></th>
              ${th(v, 'name', 'VM')}${th(v, 'folder', 'Folder · cluster')}${th(v, 'networks', 'Networks')}
              ${th(v, 'cpu_count', 'Size')}${th(v, 'power_state', 'Power · Tools')}${th(v, 'readiness', html`Ready ${tip('readiness')}`)}${th(v, 'storage_verdict', html`Storage ${tip('storage_check')}`)}${th(v, 'app', html`App · tags ${tip('app')}`)}${th(v, 'namespace', 'Namespace')}${th(v, 'wave', 'Wave')}<th>Queue</th></tr></thead>
            <tbody>${pageRows.map((x, i) => html`<tr class="${x.selected ? 'on' : ''}">
              <td class="chk"><input type="checkbox" data-act="sel" data-moref="${x.moref}" data-i="${v.page * PAGE + i}" ${attr(x.selected, 'checked')}></td>
              <td><span class="vm-name">${x.name}<small>${x.moref}</small></span></td>
              <td class="small clip" title="${x.folder} · ${x.cluster}">${x.folder || html`<span class="faint">/</span>`}<div class="tiny faint">${x.cluster}</div></td>
              <td class="small clip" title="${x.networks}">${(x.networks || '').split(',').filter(Boolean).join(', ') || html`<span class="warn-text">no NICs</span>`}</td>
              <td class="small nowrap num">${x.cpu_count} vCPU · ${n(Math.round(x.memory_mb / 1024))} GiB</td>
              <td class="nowrap"><span class="tag ${x.power_state === 'POWERED_ON' ? 'ok' : ''}">${(x.power_state || '?').replace('POWERED_', '').toLowerCase()}</span>
                <span class="small ${x.tools_status && !/running/i.test(x.tools_status) ? 'warn-text' : 'muted'}">${(x.tools_status || '—').replace(/^TOOLS_/, '').replace(/_/g, ' ').toLowerCase()}</span></td>
              <td>${gradeTag(x.readiness, (x.findings || []).join('\n'))}</td>
              <td class="stcell">${storageTag(x)}</td>
              <td class="nowrap">${appTag(x.app)} ${tagChips((x.tags || []).filter((t) => !x.app || !t.endsWith(':' + x.app)), 2)}</td>
              <td class="small mono">${x.namespace || html`<span class="faint">from map</span>`}</td>
              <td class="num">${x.wave || html`<span class="faint">—</span>`}</td>
              <td>${x.queue_state ? pill(x.queue_state) : ''}</td></tr>${v.sopen.has(x.moref) && x.storage ? storageDetail(x, 12) : ''}`)}</tbody></table></div>
          ${pager(rows.length, v.page, PAGE)}
        </div>`, selCount ? '' : 'now')}
      ${flowSec(3, storageCatalog(v), storageProblems(v) ? 'warn' : '')}
      ${flowNext('select', plural(selCount, 'VM') + ' selected',
        html`${storageProblems(v) ? plural(storageProblems(v), 'selected VM') + ' fail or cannot be checked against their namespace\'s storage policies and will be held back. ' : ''}${noNs ? plural(noNs, 'selected VM') + ' without a namespace — the folder or portgroup map decides in the next step.' : 'Namespace and wave can come from the maps in the next step.'}${v.meta.discovered_at ? ' · discovered ' + v.meta.discovered_at : ''}`,
        html`<button class="btn danger-ghost sm" data-act="clearAll" ${attr(!selCount, 'disabled')}>Clear selection</button>
          <button class="btn primary" data-act="go" data-to="stage" ${attr(!selCount, 'disabled')}>Next: Map & Stage ${icon('arrow')}</button>`)}
    </div>`;
  },
  after(v) {
    $$('[data-tri]', v.el).forEach((cb) => { cb.indeterminate = cb.dataset.tri === 'some'; });
  },
  onJobDone(v, j) { if (j.kind === 'discover' || String(j.kind).startsWith('migrate_')) v.refresh(); },
  act: {
    q: debounce((t, e, v) => { v.f.q = t.value; v.page = 0; v.render(); }, 180),
    filter(t, e, v) { v.f[t.dataset.k] = t.value; v.page = 0; v.render(); },
    show(t, e, v) { v.f.show = t.dataset.k; v.page = 0; v.render(); },
    bulkOpen(t, e, v) { v.bulkOpen = t.open; },
    storageOpen(t, e, v) { const m = t.dataset.moref; if (v.sopen.has(m)) v.sopen.delete(m); else v.sopen.add(m); v.render(); },
    storageSet(t, e, v) { v.f.storage = t.dataset.k; v.page = 0; v.render(); },
    clearFilter(t, e, v) {
      const k = t.dataset.k;
      if (k === 'folder') { v.f.folder = null; v.f.dc = null; } else v.f[k] = SELECT_F0[k];
      v.page = 0; v.render();
    },
    clearFilters(t, e, v) { v.f = Object.assign({}, SELECT_F0); v.page = 0; v.render(); },
    sort(t, e, v) { const k = t.dataset.key; v.sort = { key: k, dir: v.sort.key === k ? -v.sort.dir : 1 }; v.render(); },
    page(t, e, v) { v.page = +t.dataset.page; v.render(); window.scrollTo(0, 0); },
    folder(t, e, v) {
      if (e.target.closest('.caret') || e.target.closest('input')) return;
      if (t.dataset.all) { v.f.folder = null; v.f.dc = null; } else { v.f.folder = t.dataset.path; v.f.dc = t.dataset.dc; }
      v.page = 0; v.render();
    },
    toggle(t, e, v) { const k = t.dataset.key; if (v.open.has(k)) v.open.delete(k); else v.open.add(k); v.render(); },
    async treeSel(t, e, v) {
      const dc = t.dataset.dc, path = t.dataset.path;
      const members = v.vms.filter((x) => (x.datacenter || '') === dc && inFolder(x.folder || '', path));
      const on = !members.every((x) => x.selected);
      await setSel(v, members, on);
    },
    async sel(t, e, v) {
      const i = +t.dataset.i, on = t.checked;
      let targets = [v.byMoref.get(t.dataset.moref)];
      if (e.shiftKey && v.lastI !== undefined) {
        const [a, b] = [Math.min(v.lastI, i), Math.max(v.lastI, i)];
        targets = v.rows.slice(a, b + 1);
      }
      v.lastI = i;
      await setSel(v, targets, on);
    },
    async selPage(t, e, v) { await setSel(v, v.rows.slice(v.page * PAGE, (v.page + 1) * PAGE), t.checked); },
    async selMatching(t, e, v) {
      const on = t.dataset.on === '1';
      if (on && v.rows.length > 300) {
        const ok = await modal({ title: 'Select ' + plural(v.rows.length, 'VM') + '?', confirm: 'Select', body: html`<p>Everything matching the current filters is selected for import.</p>` });
        if (!ok) return;
      }
      await setSel(v, v.rows, on);
    },
    async clearAll(t, e, v) {
      const ok = await modal({ title: 'Clear the whole selection?', confirm: 'Clear', danger: true, body: html`<p>Deselects every discovered VM. VMs already staged stay in the import queue.</p>` });
      if (!ok) return;
      await POST('/api/select/clear');
      await v.refresh();
    },
    async bulkNs(t, e, v) {
      const ns = $('#bulk-ns').value.trim();
      const targets = v.rows.filter((x) => x.selected);
      const ok = await modal({ title: ns ? 'Set namespace ' + ns : 'Clear the namespace', confirm: 'Apply',
        body: html`<p>For the ${plural(targets.length, 'selected VM')} matching the filters. ${ns ? 'An explicit namespace beats the folder and portgroup maps.' : 'The maps decide again.'}</p>` });
      if (!ok) return;
      await POST('/api/select', { morefs: targets.map((x) => x.moref), namespace: ns });
      targets.forEach((x) => { x.namespace = ns; });
      toast('Namespace ' + (ns ? 'set' : 'cleared') + ' on ' + plural(targets.length, 'VM'), '', 'ok');
      v.render();
    },
    async bulkApp(t, e, v) {
      const app = $('#bulk-app').value.trim();
      const targets = v.rows.filter((x) => x.selected);
      await POST('/api/select', { morefs: targets.map((x) => x.moref), app });
      toast(app ? 'Application ' + app + ' set on ' + plural(targets.length, 'VM') : 'Application cleared on ' + plural(targets.length, 'VM'),
        app ? 'A hand-set application beats the tag. Staging again carries it into the queue.' : 'The tag decides again.', 'ok');
      await v.refresh();
    },
    async bulkWave(t, e, v) {
      const w = parseInt($('#bulk-wave').value, 10);
      if (!(w >= 0)) { toast('Enter a wave number (0 clears it)', '', 'warn'); return; }
      const targets = v.rows.filter((x) => x.selected);
      await POST('/api/select', { morefs: targets.map((x) => x.moref), wave: w });
      targets.forEach((x) => { x.wave = w || null; });
      toast(w ? 'Wave ' + w + ' set on ' + plural(targets.length, 'VM') : 'Wave cleared on ' + plural(targets.length, 'VM'), 'An explicit wave beats the maps.', 'ok');
      v.render();
    },
  },
});
async function setSel(v, targets, on) {
  const change = targets.filter((x) => x && x.selected !== on);
  if (!change.length) { v.render(); return; }
  change.forEach((x) => { x.selected = on; });
  v.render();
  try { await POST('/api/select', { morefs: change.map((x) => x.moref), selected: on }); } catch (e) {
    change.forEach((x) => { x.selected = !on; }); v.render(); throw e;
  }
}
function treeHtml(v) {
  const dcs = buildTree(v.vms), out = [];
  const multi = dcs.size > 1;
  for (const [dc, nodes] of dcs) {
    if (multi) out.push(html`<div class="tdc">${dc || '(unknown datacenter)'}</div>`);
    const walk = (path) => {
      const nd = nodes.get(path);
      const kids = nd.children.slice().sort((a, b) => a.localeCompare(b));
      for (const k of kids) {
        const c = nodes.get(k), key = dc + '|' + k, open = v.open.has(key);
        const on = v.f.folder === k && (v.f.dc === null || v.f.dc === dc);
        const tri = c.sel === 0 ? 'none' : c.sel === c.subtree ? 'all' : 'some';
        out.push(html`<div class="tnode ${on ? 'on' : ''}" style="padding-left:${6 + (c.depth - 1) * 14}px" data-act="folder" data-path="${k}" data-dc="${dc}">
          <span class="caret ${open ? 'open' : ''}" ${c.children.length ? raw(`data-act="toggle" data-key="${esc(key)}"`) : ''}>${c.children.length ? icon('chevron') : ''}</span>
          <input type="checkbox" data-act="treeSel" data-path="${k}" data-dc="${dc}" data-tri="${tri}" ${attr(tri === 'all', 'checked')} title="Select everything in this folder">
          <span class="name" title="${k}">${c.name}</span><span class="cnt">${c.sel ? html`<b>${n(c.sel)}</b> / ` : ''}${n(c.subtree)}</span></div>`);
        if (open) walk(k);
      }
    };
    const root = nodes.get('');
    const direct = v.vms.filter((x) => (x.datacenter || '') === dc && !x.folder);
    if (direct.length) {
      const sel = direct.filter((x) => x.selected).length;
      out.push(html`<div class="tnode ${v.f.folder === '' && v.f.dc === dc ? 'on' : ''}" data-act="folder" data-path="" data-dc="${dc}" title="VMs directly in the datacenter's root VM folder">
        <span class="caret"></span><span class="name faint">(root) — ${plural(direct.length, 'VM')}</span><span class="cnt">${sel ? html`<b>${n(sel)}</b>` : ''}</span></div>`);
    }
    if (root) walk('');
  }
  return out;
}

// ====================================================== NAMESPACES ON THE SUPERVISOR
/* Suggestions for every namespace field: fetched once per page load (the server
 * caches them too), never blocking a page. `complete` means the Supervisor listed
 * them itself; otherwise they are the kubeconfig's contexts for that Supervisor. */
const CNS = { data: null, p: null, target: null };
function loadClusterNs(refresh) {
  if (CNS.p && !refresh) return CNS.p;
  CNS.p = GET('/api/cluster/namespaces' + (refresh ? '?refresh=1' : ''))
    .then((d) => { CNS.data = d; return d; })
    .catch((e) => { CNS.data = { namespaces: [], complete: false, notes: [e.message] }; return CNS.data; });
  return CNS.p;
}
const NS_SEEN = {
  cluster: 'on the Supervisor', both: 'on the Supervisor, kubeconfig', kubeconfig: 'in your kubeconfig',
  vcenter: 'vCenter (Workload Management)', 'cluster+vcenter': 'on the Supervisor, vCenter',
  'kubeconfig+vcenter': 'in your kubeconfig, vCenter', 'both+vcenter': 'on the Supervisor, kubeconfig, vCenter',
};
/** <option>s for a namespace datalist: the known namespaces first, then any other names in use.
 * Value only, no label: Edge and Chrome on Windows show an option's label *instead of* its
 * value, which hid every namespace name behind "on the Supervisor". The strip above the
 * maps says where the names came from. */
function nsOptions(extra) {
  const seen = new Set(), out = [];
  for (const n of (CNS.data ? CNS.data.namespaces : [])) { seen.add(n.name); out.push(html`<option value="${n.name}">`); }
  for (const x of extra || []) if (x && !seen.has(x)) { seen.add(x); out.push(html`<option value="${x}">`); }
  return out;
}
/** false when the name is missing from a known list; null when there is no list to judge by. */
function nsKnown(name) {
  const c = CNS.data;
  name = (name || '').trim();
  if (!c || !c.namespaces.length || !name) return null;
  return c.namespaces.some((n) => n.name === name);
}
// A complete listing never gains a name from vCenter alone (service.cluster_namespaces
// only tags one already there), so a complete listing's "missing" verdict already
// covers vCenter too -- mentioning it there would claim a name IS in vCenter that is
// not, since a complete listing is exactly where that addition is withheld.
const nsHasVcenter = () => !!(CNS.data && !CNS.data.complete && CNS.data.namespaces.some((n) => n.source.indexOf('vcenter') >= 0));
const nsMissingText = () => (CNS.data && CNS.data.complete
  ? 'Not a namespace on the Supervisor — check the spelling'
  : 'Not among the namespaces in your kubeconfig' + (nsHasVcenter() ? ' or vCenter' : '')
    + ' — check the spelling, or log in again with kubectl vsphere login');
const nsInputAttrs = (value) => (nsKnown(value) === false ? raw(' title="' + esc(nsMissingText()) + '"') : '');
const nsInputClass = (value) => (nsKnown(value) === false ? 'unknown' : '');
// The namespace field a click on a suggested namespace fills: the last one focused.
// Portgroups (from the last discovery) and subnets (from the Supervisor), like the namespaces.
const CPG = { data: null };
function loadPortgroups() {   // a cheap read of the local cache: fetched on every page load
  return GET('/api/vcenter/portgroups').then((d) => { CPG.data = d; return d; })
    .catch((e) => { CPG.data = { portgroups: [], complete: false, notes: [e.message] }; return CPG.data; });
}
const CSN = { data: null, p: null };
function loadSubnets(refresh) {
  if (CSN.p && !refresh) return CSN.p;
  CSN.p = GET('/api/cluster/subnets' + (refresh ? '?refresh=1' : ''))
    .then((d) => { CSN.data = d; return d; })
    .catch((e) => { CSN.data = { subnets: [], complete: false, notes: [e.message] }; return CSN.data; });
  return CSN.p;
}
/** fnmatch-style pattern (as the portgroup map uses) to a case-insensitive RegExp. */
function globRe(pattern) {
  const body = pattern.toLowerCase().replace(/[.+^${}()|\\]/g, '\\$&').replace(/\*/g, '.*').replace(/\?/g, '.').replace(/\[!/g, '[^');
  try { return new RegExp('^' + body + '$'); } catch (e) { return null; }
}
/** false when a portgroup-map key matches no portgroup vCenter listed; null without a list. */
function pgKnown(key) {
  key = (key || '').trim();
  const d = CPG.data;
  if (!key || !d || !d.portgroups.length) return null;
  const re = globRe(key);
  return d.portgroups.some((x) => x.name.toLowerCase() === key.toLowerCase() || (re && re.test(x.name.toLowerCase())));
}
/** false when a subnet is not on the Supervisor -- judged only on a complete listing: a partial
 * one (listing not allowed) can miss a VPC's subnets, and would flag correct names. */
function subnetKnown(name) {
  name = (name || '').trim();
  const d = CSN.data;
  if (!name || !d || !d.complete || !d.subnets.length) return null;
  return d.subnets.some((x) => x.name === name);
}
// Folder and tag map entries that match no discovered VM, as the last preview judged them
// (service.stale_map_entries): renamed or moved folders, removed tags.
const STALE = { folders: new Set(), tags: new Set() };
const staleKnown = (kind) => (key) => (STALE[kind].has((key || '').trim()) ? false : null);
const FIELD_CHECK = {
  folder: [staleKnown('folders'), () => 'Matches no folder of any discovered VM (as of the last discovery) — renamed or moved in vCenter? It places nothing'],
  tag: [staleKnown('tags'), () => 'No discovered VM carries this tag (as of the last discovery) — renamed or removed in vCenter? It places nothing'],
  namespace: [nsKnown, nsMissingText],
  portgroup: [pgKnown, () => 'Matches no portgroup in vCenter (as of the last discovery) — check the spelling'],
  subnet: [subnetKnown, () => 'Not a Subnet or SubnetSet on the Supervisor — check the spelling. A VPC’s subnets are named as in the VPC’s own namespace'],
};
const fieldBad = (kind, value) => !!FIELD_CHECK[kind] && FIELD_CHECK[kind][0](value) === false;
const fieldAttrs = (kind, value) => (fieldBad(kind, value) ? raw(' title="' + esc(FIELD_CHECK[kind][1]()) + '"') : '');
function pgOptions(extra) {
  const seen = new Set(), out = [];
  for (const x of (CPG.data ? CPG.data.portgroups : [])) { seen.add(x.name); out.push(html`<option value="${x.name}">`); }
  for (const x of extra || []) if (x && !seen.has(x)) { seen.add(x); out.push(html`<option value="${x}">`); }
  return out;
}
function subnetOptions(extra) {
  const seen = new Set(), out = [];
  for (const x of (CSN.data ? CSN.data.subnets : [])) if (!seen.has(x.name)) { seen.add(x.name); out.push(html`<option value="${x.name}">`); }
  for (const x of extra || []) if (x && !seen.has(x)) { seen.add(x); out.push(html`<option value="${x}">`); }
  return out;
}
// The field a click on a suggestion fills: the last field focused, if it is of the same kind.
// Focusing any other field clears it (a button, like the suggestion itself, does not).
const PICK = { kind: null, id: null };
document.addEventListener('focusin', (e) => {
  const t = e.target;
  if (!t || !t.matches) return;
  const kind = t.matches('input[data-col="namespace"], #def-ns, #bulk-ns') ? 'namespace'
    : t.matches('input[data-col="subnet"]') ? 'subnet' : t.matches('input[data-col="portgroup"]') ? 'portgroup' : null;
  if (kind) { PICK.kind = kind; PICK.id = t.id; if (kind === 'namespace') CNS.target = t.id; }
  else if (t.matches('input, select, textarea') && !t.closest('.nsbar')) { PICK.kind = null; PICK.id = null; }
});
function pickTarget(kind) {
  const el = PICK.kind === kind && PICK.id ? document.getElementById(PICK.id) : null;
  return el && el.isConnected ? el : null;
}
function fillField(el, value) {
  el.value = value;
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.focus();
}
// "What you can map to": a folded reference (a real Supervisor can list hundreds of
// namespaces and subnets). Its summary carries the counts; problems with names used in
// the maps show below it even while it is closed. Opened, a filter narrows every row.
const TGT_SHOW = 60;
function tgtUsed(v) {
  const trimmed = (rows, col) => rows.map((r) => (r[col] || '').trim()).filter(Boolean);
  return {
    ns: new Set(trimmed([].concat(v.fr, v.nr, v.tr), 'namespace').concat(trimmed([v.defaults], 'ns'))),
    subnets: new Set(trimmed(v.nr, 'subnet')),
    pg: new Set(trimmed(v.nr, 'portgroup')),
  };
}
function tgtRows(v) {
  const c = CNS.data, sn = CSN.data, pg = CPG.data, used = tgtUsed(v);
  const q = (v.tgtQ || '').trim().toLowerCase();
  const hit = (...xs) => !q || xs.some((x) => (x || '').toLowerCase().includes(q));
  const looking = html`<span class="small muted"><span class="spinner"></span> looking…</span>`;
  const more = (total, shown) => (total > shown ? html`<span class="small muted">+${n(total - shown)} more — ${q ? 'refine the filter' : 'type in the filter above'} to find them</span>` : '');
  const none = (what) => html`<span class="small muted">${q ? 'no match' : what}</span>`;
  const nsList = c ? c.namespaces.filter((x) => hit(x.name)) : [];
  const snList = sn ? sn.subnets.filter((x) => hit(x.name, x.namespace, x.display)) : [];
  const pgList = pg ? pg.portgroups.filter((x) => hit(x.name)).sort((a, b) => (b.selected - a.selected) || (b.vms - a.vms) || a.name.localeCompare(b.name)) : [];
  const nsRow = !c ? looking : html`${nsList.slice(0, TGT_SHOW).map((x) => html`<button type="button" class="chip nschip ${used.ns.has(x.name) ? 'on' : ''}" data-act="pickNs" data-ns="${x.name}"
      title="${NS_SEEN[x.source] || ''} · ${(c.policies || {})[x.name] ? 'offers storage policies: ' + c.policies[x.name].join(', ') : 'storage policies not read yet'} · click to put it in the namespace field you last clicked">${x.name}</button>`)}
    ${more(nsList.length, TGT_SHOW)}${nsList.length ? '' : none('none found')}`;
  const snRow = !sn ? looking : html`${snList.slice(0, TGT_SHOW).map((x) => html`<button type="button" class="chip nschip sbchip ${used.subnets.has(x.name) ? 'on' : ''}" data-act="pickSubnet"
      data-name="${x.name}" data-kind="${x.kind}" title="${x.kind} in namespace ${x.namespace}${x.display ? ' · shown in VCF Automation as ' + x.display : ''} · click to put it in the subnet field you last clicked">${x.name}<small>${x.namespace}</small></button>`)}
    ${more(snList.length, TGT_SHOW)}${snList.length ? '' : none('none visible to you')}`;
  const pgRow = !pg ? looking : html`${pgList.slice(0, TGT_SHOW).map((x) => html`<button type="button" class="chip nschip pgchip ${used.pg.has(x.name) ? 'on' : ''}" data-act="pickPg" data-name="${x.name}"
      title="${(x.type || 'network').replace(/_/g, ' ').toLowerCase()} · ${plural(x.vms, 'discovered VM')} (${n(x.selected)} selected) · click to fill the portgroup field you last clicked, or to add it to the portgroup map">${x.name}${x.vms ? html`<small>${n(x.selected || x.vms)}</small>` : ''}</button>`)}
    ${more(pgList.length, TGT_SHOW)}${pgList.length ? '' : none('discover first')}`;
  const row = (label, key, body) => html`<div class="tgt-row"><span class="small muted nsbar-l">${label} ${tip(key)}</span><div class="tgt-chips">${body}</div></div>`;
  const notes = [].concat(c ? c.notes : [], sn ? sn.notes : [], pg ? pg.notes : []);
  return html`${row(c && !c.complete ? 'Namespaces you can use' : 'Namespaces on the Supervisor', 'cluster_namespaces', nsRow)}
    ${row('Subnets on the Supervisor', 'cluster_subnets', snRow)}
    ${row('Portgroups in vCenter', 'vcenter_portgroups', pgRow)}
    ${notes.map((x) => html`<div class="tiny faint">${x}</div>`)}`;
}
function targetsPanel(v) {
  const c = CNS.data, sn = CSN.data, pg = CPG.data, used = tgtUsed(v);
  const missingNs = [...used.ns].filter((x) => nsKnown(x) === false).sort();
  const badSubnets = [...used.subnets].filter((x) => subnetKnown(x) === false).sort();
  const badPg = [...used.pg].filter((x) => pgKnown(x) === false).sort();
  const cnt = (d, len, what) => (d ? plural(len, what) : '… ' + what + 's');
  // Namespaces the maps use whose storage policies were never read: their VMs are held back until they are.
  const noPolicies = c && c.policies ? [...used.ns].filter((x) => !(x in c.policies)).sort() : [];
  const warn = missingNs.length || badSubnets.length || badPg.length || noPolicies.length;
  return html`<div class="card nsbar">
    <details class="tgt" ${attr(v.tgtOpen, 'open')} data-toggle="tgtOpen">
      <summary class="card-h"><h3>${icon('chevron', 'tgt-caret')} What you can map to</h3>
        <span class="sub">${cnt(c, c ? c.namespaces.length : 0, 'namespace')} · ${cnt(sn, sn ? sn.subnets.length : 0, 'subnet')} · ${cnt(pg, pg ? pg.portgroups.length : 0, 'portgroup')}
          ${sn && sn.checked_at ? ' · checked ' + fmtTime(sn.checked_at) : ''} · <span class="when-open">click a name to fill the field you are in</span><span class="when-closed">expand for the list</span></span>
        <div class="tools"><button class="btn xs ghost" data-act="readCatalog" title="Ask vCenter again for its namespaces, their subnets and the storage policies each offers (no VMs are read)">${icon('discover')} Read from vCenter</button>
          <button class="btn xs ghost" data-act="nsRefresh" title="Ask the Supervisor again and re-read the discovery">${icon('refresh')} Refresh</button></div></summary>
      <div class="card-b stack" style="gap:10px">
        <div class="search tgt-q">${icon('search')}<input class="input sm" id="tgt-q" data-input="tgtQ" value="${v.tgtQ || ''}" placeholder="Filter namespaces, subnets and portgroups…" autocomplete="off"></div>
        <div id="tgt-rows" class="stack" style="gap:10px">${tgtRows(v)}</div>
      </div>
    </details>
    ${warn ? html`<div class="card-b stack tgt-warn" style="gap:8px">
      ${missingNs.length ? html`<div class="note warn"><b>${plural(missingNs.length, 'namespace')} in these maps ${(c.complete ? 'not found on the Supervisor' : 'not among your kubeconfig namespaces') + (nsHasVcenter() ? ' or in vCenter' : '')}:</b>
        <span class="mono">${missingNs.join(', ')}</span>. Check the spelling; VMs mapped there would fail preflight.</div>` : ''}
      ${badSubnets.length ? html`<div class="note warn"><b>${plural(badSubnets.length, 'subnet')} in the portgroup map not found on the Supervisor:</b>
        <span class="mono">${badSubnets.join(', ')}</span>. Check the spelling; in a VPC namespace use the name from the VPC’s own namespace.</div>` : ''}
      ${noPolicies.length ? html`<div class="note warn"><b>${plural(noPolicies.length, 'namespace')} in these maps with no storage policies on record:</b>
        <span class="mono">${noPolicies.join(', ')}</span>. VMs mapped there are held back from precheck until vCenter has been asked which policies they offer.
        <button class="btn xs" data-act="readCatalog">${icon('discover')} Read from vCenter</button></div>` : ''}
      ${badPg.length ? html`<div class="note warn"><b>${plural(badPg.length, 'portgroup entry', 'portgroup entries')} match no portgroup in vCenter:</b>
        <span class="mono">${badPg.join(', ')}</span>. Check the spelling (as of the last discovery).</div>` : ''}
    </div>` : ''}</div>`;
}
function nsConflicts(p) {
  const list = p.ns_conflicts || [];
  if (!list.length) return '';
  return html`<details class="note warn" ${attr(list.length <= 5, 'open')}><summary><b>${plural(list.length, 'VM')} with conflicting namespace entries</b> — the first source wins ${tip('ns_conflict')}</summary>
    <ul class="plain small">${list.slice(0, 60).map((c) => html`<li><b>${c.vm_name}</b> → <span class="mono">${c.namespace}</span> from the ${c.source};
      ignored ${c.ignored.map((i) => html`<span class="mono">${i.namespace}</span> (${i.source})`).reduce((a, x, k) => (k ? html`${a}, ${x}` : x), '')}</li>`)}</ul>
    ${list.length > 60 ? html`<div class="small">and ${n(list.length - 60)} more</div>` : ''}
    <div class="small">Fix whichever map is wrong, or clear the namespace in one of them so only one source names it.</div></details>`;
}

// ============================================================ MAP & STAGE
VIEWS.stage = view({
  title: 'Map & Stage', sub: 'Step 3 · decide namespace, wave and subnet, then build the import queue',
  init(v) { v.defaults = v.defaults || { ns: '', wave: '' }; v.recPage = 0; v.adv = v.adv || false; v.result = null; },
  async load(v) {
    const m = await GET('/api/maps');
    v.maps = m;
    v.fr = m.folder.rows.map((r) => Object.assign({}, r));
    v.nr = m.network.rows.map((r) => Object.assign({}, r));
    v.tr = m.tag.rows.map((r) => Object.assign({}, r));
    v.saved = mapsSig(v);
    await xLoad(v);
    v.preview = await POST('/api/stage/preview', stageBody(v));
    setStale(v.preview);
    const redraw = () => { if (S.view === v && v.loaded) v.render(); };
    loadClusterNs().then(redraw);
    loadSubnets().then(redraw);
    loadPortgroups().then(redraw);
  },
  paint(v) {
    const p = v.preview;
    const legacy = xOn(v) && (xSelCount(v) || (v.x.records || []).length);
    if (!p.selected && !legacy) return emptyState('select', 'No VMs selected', 'Select the VMs to import first; this step decides where each one goes.', html`<button class="btn primary" data-act="go" data-to="select">Select VMs</button>`);
    const dirty = mapsSig(v) !== v.saved;
    const inMaps = uniq([].concat(v.fr.map((r) => r.namespace), v.nr.map((r) => r.namespace), v.tr.map((r) => r.namespace), p.records.map((r) => r.namespace))).sort();
    const st = stageStates(v);
    return html`
      <details class="note info how" ${attr(v.howOpen, 'open')} data-toggle="howOpen"><summary><b>How each VM's namespace, wave and subnet are decided</b></summary>
        <p>A VM's <b>namespace</b> comes from, in order: the namespace set on it in Select, the tag map, the folder map (most specific folder wins), the portgroup map, then the default in step 4.
        <b>Wave</b> follows the same order for the first staging of a campaign; after that, VMs new to the queue go to the next wave unless you choose otherwise under <b>Wave for new VMs</b>. VMs already queued keep their wave. <b>Subnets</b> come from the portgroup map. Nothing is guessed: a VM with no namespace is reported and left out.</p>
        <p>Name a VM's namespace in one place — usually the folder map — and use the portgroup map for subnets.</p></details>
      <datalist id="ns-options">${nsOptions(inMaps)}</datalist>
      <datalist id="pg-options">${pgOptions(uniq(v.nr.map((r) => r.portgroup)).sort())}</datalist>
      <datalist id="subnet-options">${subnetOptions(uniq(v.nr.map((r) => r.subnet)).sort())}</datalist>
      <div class="mt">${targetsPanel(v)}</div>
      <div class="flow mt">
      ${flowSec(1, html`<div class="card"><div class="card-h"><h3>Folders → namespace${mapsDecideWaves(p.wave_choice) ? html` &amp; wave` : ''} ${tip('folder_map')}</h3><span class="sub mono tiny" title="${v.maps.folder.path}">${v.maps.folder.path.split(/[\\/]/).pop()}</span></div>
          <div class="card-b"><div class="small muted mb">Folders of the selected VMs</div><div id="cov-folders" class="cov">${covFolders(p.coverage, p.wave_choice)}</div></div>
          <div id="stale-f">${staleNote(v, 'f')}</div>
          <div class="card-b flush" style="border-top:1px solid var(--line)">${mapTable(v, 'f')}</div>
          <div class="card-f"><button class="btn sm" data-act="addRow" data-m="f">${icon('plus')} Add entry</button><span class="small muted">Globs allowed, e.g. <code>Legacy/*</code>. A folder covers its whole subtree.</span>${tip('batch_group')}</div></div>`, st.folders, 'sec-folders')}
      ${flowSec(2, html`<div class="card"><div class="card-h"><h3>Networks → subnet ${tip('portgroup_map')}</h3><span class="sub mono tiny" title="${v.maps.network.path}">${v.maps.network.path.split(/[\\/]/).pop()}</span>
          <div class="tools"><label class="check small"><input type="checkbox" data-change="adv" ${attr(v.adv, 'checked')}> Advanced columns</label>${tip('device_key')}</div></div>
          <div class="card-b"><div class="small muted mb">Portgroups of the selected VMs</div><div id="cov-networks" class="cov">${covNetworks(p.coverage)}</div></div>
          <div class="card-b flush" style="border-top:1px solid var(--line)">${mapTable(v, 'n')}</div>
          <div class="card-f"><button class="btn sm" data-act="addRow" data-m="n">${icon('plus')} Add entry</button><span class="small muted">In a VPC namespace, name the Subnet as it appears in the VPC's own namespace.</span>${tip('subnet')}</div></div>`, st.networks, 'sec-networks')}
      ${flowSec(3, html`<details class="card tagmap" ${attr(v.tr.length || (p.coverage.tags || []).length && v.tagOpen !== false, 'open')} data-toggle="tagOpen">
        <summary class="card-h"><h3>${icon('tag')} vCenter tags → namespace${mapsDecideWaves(p.wave_choice) ? html` &amp; wave` : ''} ${tip('tag_map')}</h3><span class="sub">optional · beats the folder map · <span class="mono tiny">${v.maps.tag.path.split(/[\\/]/).pop()}</span></span></summary>
        <div class="card-b"><div class="small muted mb">Tags on the selected VMs</div><div id="cov-tags" class="cov">${covTags(p.coverage, p.wave_choice)}</div></div>
        <div id="stale-t">${staleNote(v, 't')}</div>
        <div class="card-b flush" style="border-top:1px solid var(--line)">${mapTable(v, 't')}</div>
        <div class="card-f"><button class="btn sm" data-act="addRow" data-m="t">${icon('plus')} Add entry</button><span class="small muted">Tags are <code>Category:Tag</code>; globs allowed, e.g. <code>Application:*</code>. An exact tag beats a glob.</span></div></details>`, 'opt')}
      ${legacy ? flowSec(4, xLandingCard(v), (p.legacy || {}).problems.length || !(p.legacy || {}).records.length ? 'warn' : 'done', 'sec-landing') : ''}
      ${legacy ? flowSec(5, xNetworkCard(v), v.xpg.some((r) => r.source_portgroup && !r.target_portgroup) ? 'warn' : 'done', 'sec-xpg') : ''}
      ${flowSec(legacy ? 6 : 4, html`<div class="card"><div class="card-h"><h3>Review the result</h3><span class="sub">live preview — nothing is staged until you click Stage</span>
        <div class="tools"><label class="field" style="grid-auto-flow:column;align-items:center;gap:8px"><span>Default namespace ${tip('default_namespace')}</span>
          <input class="input sm ${nsInputClass(v.defaults.ns)}" id="def-ns" list="ns-options" data-input="defNs" value="${v.defaults.ns}" placeholder="none — report instead" style="width:200px"${nsInputAttrs(v.defaults.ns)}></label>
          <span id="stage-wave">${waveChoiceControl(v)}</span></div></div>
        <div id="stage-preview">${stagePreview(v)}</div></div>`, st.result, 'sec-result')}
      ${flowNext('stage', stageCountTitle(p),
        html`${dirty ? html`<span class="warn-text">The maps have unsaved edits — staging saves them.</span>` : 'Maps saved.'} Staging again later is safe: VMs already in flight are never changed.`,
        html`<button class="btn" data-act="saveMaps">Save maps</button>
        <button class="btn primary" data-act="stage" ${attr(!p.records.length && !((p.legacy || {}).records || []).length, 'disabled')}>Stage ${icon('arrow')}</button>`, { title: 'stage-count', text: 'stage-dirty' })}
      </div>`;
  },
  act: {
    cell(t, e, v) {
      rowsOf(v, t.dataset.m)[+t.dataset.i][t.dataset.col] = t.value;
      if (FIELD_CHECK[t.dataset.col]) markField(t, t.dataset.col);
      schedulePreview(v);
    },
    pickNs(t, e, v) {
      const el = pickTarget('namespace');
      if (!el) { toast('Click into a Namespace field first', 'Then pick a namespace here — or start typing in the field to search them.', 'info', 4500); return; }
      fillField(el, t.dataset.ns);
    },
    pickSubnet(t, e, v) {
      const el = pickTarget('subnet');
      if (!el) { toast('Click into a Subnet field first', 'Then pick a subnet here — or start typing in the field to search them.', 'info', 4500); return; }
      fillField(el, t.dataset.name);
      const m = /^n-(\d+)-subnet$/.exec(el.id), row = m && v.nr[+m[1]];
      // subnetInfo names the kind too: a SubnetSet needs it on that row unless it is the default.
      if (row && t.dataset.kind === 'SubnetSet' && !row.subnet_kind && S.info.settings.subnet_kind !== 'SubnetSet') {
        row.subnet_kind = 'SubnetSet';
        toast('Kind set to SubnetSet for this portgroup', 'It is a SubnetSet, not a Subnet (see Advanced columns).', 'info', 5000);
        schedulePreview(v);
      }
    },
    pickPg(t, e, v) {
      const name = t.dataset.name, el = pickTarget('portgroup');
      if (el) { fillField(el, name); return; }
      const at = v.nr.findIndex((r) => (r.portgroup || '') === name);
      if (at < 0) {
        v.nr.push({ portgroup: name, namespace: '', subnet: '', wave: '', device_key: '', subnet_kind: '', subnet_api_group: '' });
        v.render();
        schedulePreview(v);
      }
      const f = document.getElementById('n-' + (at < 0 ? v.nr.length - 1 : at) + '-subnet');
      if (f) f.focus();
      if (at >= 0) toast(name + ' is already in the portgroup map', 'Its subnet field is selected.', 'info', 3500);
    },
    tgtOpen(t, e, v) { v.tgtOpen = t.open; },
    tgtQ: debounce((t, e, v) => { v.tgtQ = t.value; mount($('#tgt-rows'), tgtRows(v)); }, 150),
    async nsRefresh(t, e, v) { e.preventDefault(); await Promise.all([loadClusterNs(true), loadSubnets(true), loadPortgroups()]); v.render(); },
    addRow(t, e, v) {
      const m = t.dataset.m;
      const rows = rowsOf(v, m);
      const row = m === 'f' ? { folder: t.dataset.key || '', namespace: '', wave: '', group: '' }
        : m === 't' ? { tag: t.dataset.key || '', namespace: '', wave: '', group: '' }
          : { portgroup: t.dataset.key || '', namespace: '', subnet: '', wave: '', device_key: '', subnet_kind: '', subnet_api_group: '' };
      rows.push(row);
      if (m === 't') v.tagOpen = true;
      v.render();
      const keyCol = { f: 'folder', n: 'portgroup', t: 'tag' }[m], valCol = m === 'n' ? 'subnet' : 'namespace';
      const focus = $('#' + m + '-' + (rows.length - 1) + '-' + (t.dataset.key ? valCol : keyCol));
      if (focus) focus.focus();
      schedulePreview(v);
    },
    delRow(t, e, v) { rowsOf(v, t.dataset.m).splice(+t.dataset.i, 1); v.render(); schedulePreview(v); },
    // Drop every entry the last preview found matching nothing; the file changes on Save maps / Stage.
    dropStale(t, e, v) {
      const m = t.dataset.m, kind = m === 'f' ? 'folders' : 'tags', col = m === 'f' ? 'folder' : 'tag';
      const rows = rowsOf(v, m), keep = rows.filter((r) => !STALE[kind].has((r[col] || '').trim()));
      const gone = rows.length - keep.length;
      rows.splice(0, rows.length, ...keep);
      STALE[kind].clear();
      v.preview.coverage.stale[kind] = [];
      v.render();
      schedulePreview(v);
      toast('Removed ' + plural(gone, 'entry', 'entries'), 'Save maps (or Stage) to write ' + (m === 'f' ? v.maps.folder.path : v.maps.tag.path) + '.', 'ok');
    },
    tagOpen(t, e, v) { v.tagOpen = t.open; },
    howOpen(t, e, v) { v.howOpen = t.open; },
    adv(t, e, v) { v.adv = t.checked; v.render(); },
    defNs(t, e, v) { v.defaults.ns = t.value; markNs(t); schedulePreview(v); },
    async waveMode(t, e, v) {
      v.defaults.waveMode = t.value;
      if (t.value === 'wave' && !v.defaults.wave) v.defaults.wave = (v.preview.wave_choice || {}).next_wave || 1;
      mount($('#stage-wave'), waveChoiceControl(v));
      // The maps' wave columns only exist while the maps decide: redraw once the preview says so.
      await runPreview(v);
      if (S.view === v) v.render();
    },
    defWave(t, e, v) { v.defaults.wave = t.value; schedulePreview(v); },
    moveQueued(t, e, v) { v.defaults.moveQueued = t.checked; schedulePreview(v); },
    page(t, e, v) { v.recPage = +t.dataset.page; mount($('#stage-preview'), stagePreview(v)); },
    async saveMaps(t, e, v) {
      const m = await PUT('/api/maps', { folder_rows: v.fr, network_rows: v.nr, tag_rows: v.tr });
      v.saved = mapsSig(v);
      v.maps = m;
      toast('Maps saved', m.folder.path + ' · ' + m.network.path + (v.tr.length ? ' · ' + m.tag.path : ''), 'ok');
      v.render();
    },
    async stage(t, e, v) {
      await xSaveMaps(v);
      await runPreview(v);
      const p = v.preview;
      const lg = (p.legacy || {}).records || [];
      const already = p.records.filter((r) => r.queue_state).length, locked = p.records.filter((r) => r.locked).length;
      const moving = p.records.filter((r) => r.wave_from != null).length;
      const ok = await modal({
        title: 'Stage ' + plural(p.records.length + lg.length, 'VM') + '?', ic: 'stage', confirm: 'Stage',
        body: html`<p>${n(p.records.length - already)} new · ${n(already - locked)} already queued and updated · ${n(locked)} in flight or done and left untouched.</p>
          ${lg.length ? html`<p><b>${plural(lg.length, 'legacy VM')}</b> get their landing spot, namespace and wave; they are moved on Execute, then join the import queue.</p>` : ''}
          ${moving ? html`<div class="note info">${plural(moving, 'VM')} already queued will change wave, as the Wave column under Result shows (from → to).</div>` : ''}
          ${p.problems.length ? html`<div class="note warn">${plural(p.problems.length, 'VM')} cannot be placed and will be left out (see the list under Result).</div>` : ''}
          ${(p.ns_conflicts || []).length ? html`<div class="note warn mt-s">${plural(p.ns_conflicts.length, 'VM')} have conflicting namespace entries; each goes to the first one (see Result).</div>` : ''}
          <p class="small muted">The maps are saved at the same time. Nothing is sent to the cluster.</p>`,
      });
      if (!ok) return;
      const r = await POST('/api/stage', Object.assign(stageBody(v), { save_maps: true }));
      v.saved = mapsSig(v);
      const lr = ((r.legacy || {}).records || []);
      const ln = lr.filter((x) => !x.locked);
      const lNew = ln.filter((x) => x.state === 'new').length, lHeld = ln.filter((x) => x.problem).length;
      const lClone = ln.filter((x) => x.mode === 'clone').length;
      const lWaves = uniq(ln.map((x) => x.wave)).sort((a, b) => a - b);
      const vcfChanged = r.added + r.updated;
      const title = [r.staged ? plural(r.staged, 'VM') + ' into the import queue' : '', ln.length ? plural(ln.length, 'legacy VM') + ' to move' : ''].filter(Boolean).join(' and ');
      await modal({
        title: 'Staged ' + (title || 'nothing new'), ic: 'check', wide: true,
        confirm: ln.length ? 'Go to Execute' : 'Arrange waves', cancel: 'Stay here',
        body: html`${ln.length ? html`<div class="section-title" style="margin-top:0">${icon('vmotion')} From the legacy vCenter -- moved on Execute, then imported</div>
            <div class="kpis">${kpi('To move', ln.length - lHeld, lClone ? n(lClone) + ' as clones' : 'moved, not cloned', null, 'var(--ok)')}
              ${kpi('New in the plan', lNew, n(ln.length - lNew) + ' updated')}
              ${kpi('Held back', lHeld, lHeld ? 'see below' : 'none', null, lHeld ? 'var(--bad)' : '')}
              ${kpi(lWaves.length === 1 ? 'Wave' : 'Waves', lWaves.join(', ') || '--', '')}</div>
            ${lHeld ? html`<div class="note warn mt-s"><ul class="plain">${ln.filter((x) => x.problem).slice(0, 8).map((x) => html`<li><b>${x.vm_name}</b>: ${x.problem}</li>`)}</ul></div>` : ''}
            ${lr.length > ln.length ? html`<p class="small muted">${plural(lr.length - ln.length, 'legacy VM')} already moving or moved: left as they are.</p>` : ''}` : ''}
          ${r.staged ? html`<div class="section-title" ${ln.length ? '' : raw('style="margin-top:0"')}>${icon('vcenter')} On the VCF vCenter -- in the import queue</div>
            ${vcfChanged || r.locked ? html`<div class="kpis">${kpi('Added', r.added, '')}${kpi('Updated', r.updated, '')}${kpi('Unchanged', r.unchanged, '')}${kpi('Locked', r.locked, 'in flight or done')}${(r.wave_moves || {}).moved ? kpi('Changed wave', r.wave_moves.moved, 'already queued') : ''}</div>`
              : html`<p class="small muted">${plural(r.staged, 'VM')} already in the queue, unchanged.</p>`}` : ''}
          ${((r.wave_moves || {}).refused || []).length ? html`<div class="note warn mt"><ul class="plain">${r.wave_moves.refused.slice(0, 10).map((c) => html`<li>${c}</li>`)}</ul></div>` : ''}
          ${(r.conflicts || []).length ? html`<div class="note warn mt"><ul class="plain">${r.conflicts.slice(0, 10).map((c) => html`<li>${c}</li>`)}</ul></div>` : ''}
          ${(r.app_moves || []).length ? html`<div class="note info mt"><b>Applications kept together:</b><ul class="plain">${r.app_moves.slice(0, 10).map((c) => html`<li>${c}</li>`)}</ul></div>` : ''}
          ${ln.length ? html`<p class="small muted mt">Next: on <b>Execute</b>, <i>Move from the legacy vCenter</i> checks and moves them, wave by wave; once moved and checked they join the import queue for precheck. Arrange them on <b>Waves</b> first if needed.</p>` : ''}`,
      }).then((go2) => { if (go2) go(ln.length ? 'execute' : 'waves'); else v.refresh(); });
    },
  },
});
// Section states on Map & Stage: done when every folder / network of the selection is covered.
function stageStates(v) {
  const p = v.preview, cov = p.coverage;
  const missF = cov.folders.filter((f) => f.pattern === null && f.explicit_namespace < f.vms).length +
    ((cov.stale || {}).folders || []).length;
  const missN = cov.networks.filter((x) => !x.mapped).length;
  return { folders: missF ? 'warn' : 'done', networks: missN ? 'warn' : 'done',
    result: v.previewErr || p.problems.length ? 'warn' : p.records.length ? 'now' : '' };
}
function markField(input, kind) {
  const bad = fieldBad(kind, input.value);
  input.classList.toggle('unknown', bad);
  if (bad) input.title = FIELD_CHECK[kind][1](); else input.removeAttribute('title');
}
const markNs = (input) => markField(input, 'namespace');
function stageBody(v) {
  const done = (r) => r.source_folder && xlDone(r);
  return { folder_rows: v.fr, network_rows: v.nr, tag_rows: v.tr, default_namespace: v.defaults.ns,
    landing_rows: v.xl ? v.xl.filter(done) : undefined,
    pg_rows: v.xpg ? v.xpg.filter((r) => r.source_portgroup && r.target_portgroup) : undefined,
    wave_mode: v.defaults.waveMode || 'auto', wave: v.defaults.waveMode === 'wave' ? parseInt(v.defaults.wave, 10) || null : null,
    move_queued: v.defaults.moveQueued !== false };
}
// Where VMs new to the queue go. Until the user picks, the server decides ("auto"):
// the maps on a campaign's first staging, the next wave after that.
function waveChoiceControl(v) {
  const wc = (v.preview && v.preview.wave_choice) || { mode: 'maps', next_wave: 1 };
  const mode = v.defaults.waveMode || wc.mode;
  return html`<label class="field" style="grid-auto-flow:column;align-items:center;gap:8px"><span>Wave for new VMs ${tip('stage_wave')}</span>
    <select class="select sm" id="stage-wave-mode" data-change="waveMode">
      <option value="next" ${attr(mode === 'next', 'selected')}>Next wave (${wc.next_wave})</option>
      <option value="maps" ${attr(mode === 'maps', 'selected')}>As the maps say</option>
      <option value="wave" ${attr(mode === 'wave', 'selected')}>Wave…</option></select>
    ${mode === 'wave' ? html`<input class="input sm" id="def-wave" type="number" min="1" data-input="defWave" value="${v.defaults.wave}" style="width:64px">` : ''}</label>
    ${mode === 'wave' || mode === 'maps' ? html`<label class="check small" style="margin-left:10px"><input type="checkbox" id="stage-move-queued" data-change="moveQueued" ${attr(v.defaults.moveQueued !== false, 'checked')}> Also move VMs already queued ${tip('stage_move_queued')}</label>` : ''}`;
}
const mapsSig = (v) => JSON.stringify([v.fr, v.nr, v.tr]);
const rowsOf = (v, m) => (m === 'f' ? v.fr : m === 't' ? v.tr : v.nr);
function covTags(cov, wc) {
  const tags = cov.tags || [];
  if (!tags.length) return html`<span class="small muted">The selected VMs carry no vCenter tags${S.info.features ? '' : ''} (or discovery skipped them).</span>`;
  return tags.map((x) => html`<div class="covrow ${x.pattern ? '' : 'dim'}">${icon('tag')}<span class="p mono" title="${x.tag}">${x.tag}</span>
    <span class="small muted">${plural(x.vms, 'VM')}</span><span class="arrow">→</span>
    ${x.pattern ? html`<span class="small"><span class="mono">${x.namespace || html`<span class="faint">no namespace</span>`}</span>${mapWave(x.wave, wc)}
      ${x.pattern !== x.tag ? html`<span class="tag" title="matched by ${x.pattern}">via ${x.pattern}</span>` : ''}</span>`
      : html`<span class="small faint">not mapped</span><button class="btn xs" data-act="addRow" data-m="t" data-key="${x.tag}">${icon('plus')} Map</button>`}</div>`);
}
async function runPreview(v) {
  try {
    v.preview = await POST('/api/stage/preview', stageBody(v));
    v.previewErr = null;
  } catch (e) { v.previewErr = e.message; }
  if (S.view !== v) return;
  setStale(v.preview);
  mount($('#stale-f'), staleNote(v, 'f'));
  mount($('#stale-t'), staleNote(v, 't'));
  $$('.maptable input[data-col="folder"], .maptable input[data-col="tag"]').forEach((el) => markField(el, el.dataset.col));
  mount($('#stage-preview'), stagePreview(v));
  if (!v.previewErr) mount($('#stage-wave'), waveChoiceControl(v));
  mount($('#cov-folders'), covFolders(v.preview.coverage, v.preview.wave_choice));
  mount($('#cov-networks'), covNetworks(v.preview.coverage));
  mount($('#cov-tags'), covTags(v.preview.coverage, v.preview.wave_choice));
  const c = $('#stage-count');
  if (c) mount(c, stageCountTitle(v.preview));
  const st = stageStates(v);
  setSecState('sec-folders', st.folders);
  setSecState('sec-networks', st.networks);
  setSecState('sec-result', st.result);
  const d = $('#stage-dirty');
  if (d) mount(d, mapsSig(v) !== v.saved ? html`<span class="warn-text">The maps have unsaved edits — staging saves them.</span> Staging again later is safe.` : 'Maps saved. Staging again later is safe: VMs already in flight are never changed.');
}
const schedulePreview = debounce((v) => runPreview(v), 400);
function setStale(p) {
  const st = (p && p.coverage && p.coverage.stale) || {};
  STALE.folders = new Set(st.folders || []);
  STALE.tags = new Set(st.tags || []);
}
// Entries that match no discovered VM: a folder renamed or moved, a tag removed. Nothing tells
// them apart from live entries otherwise -- they just place nothing.
function staleNote(v, m) {
  const st = (v.preview && v.preview.coverage && v.preview.coverage.stale) || {};
  const list = (m === 'f' ? st.folders : st.tags) || [];
  if (!list.length) return '';
  const what = m === 'f' ? 'folder' : 'tag', one = list.length === 1;
  return html`<div class="card-b"><div class="note warn" id="stale-note-${m}"><b>${plural(list.length, 'entry', 'entries')} ${one ? 'matches' : 'match'} no ${what} of any discovered VM:</b>
    <span class="mono">${list.join(', ')}</span>. ${m === 'f' ? 'Renamed or moved in vCenter?' : 'Renamed or removed in vCenter?'} ${one ? 'It places' : 'They place'} nothing; map the new ${what} instead. ${tip('stale_map_entry')}
    <button class="btn xs" data-act="dropStale" data-m="${m}">${icon('x')} Remove ${one ? 'it' : 'them'}</button></div></div>`;
}
function mapTable(v, m) {
  const rows = rowsOf(v, m);
  // A map's wave only applies while Wave for new VMs follows the maps; otherwise the column is
  // hidden (its values stay in the file) so nobody reads a wave that will not be used.
  const showWave = mapsDecideWaves(v.preview && v.preview.wave_choice);
  const cols = (m === 'f' ? [['folder', 'Folder', ''], ['namespace', 'Namespace', 'ns-options'], ['wave', 'Wave', ''], ['group', 'Batch group', '']]
    : m === 't' ? [['tag', 'Tag (Category:Tag)', ''], ['namespace', 'Namespace', 'ns-options'], ['wave', 'Wave', ''], ['group', 'Batch group', '']]
    : [['portgroup', 'Portgroup', 'pg-options'], ['subnet', 'Subnet', 'subnet-options'], ['namespace', 'Namespace', 'ns-options'], ['wave', 'Wave', '']]
      .concat(v.adv ? [['device_key', 'Device key', ''], ['subnet_kind', 'Kind', ''], ['subnet_api_group', 'API group', '']] : []))
    .filter((c) => showWave || c[0] !== 'wave');
  if (!rows.length) return html`<div class="card-b small muted">No entries yet. Use <b>+ Map</b> next to a ${m === 'f' ? 'folder' : m === 't' ? 'tag' : 'network'} above, or add one.</div>`;
  return html`<div class="table-wrap" style="max-height:340px" data-scroll="map-${m}"><table class="t maptable"><thead><tr>${cols.map((c) => html`<th>${c[1]}</th>`)}<th></th></tr></thead><tbody>
    ${rows.map((r, i) => html`<tr>${cols.map(([k, , list]) => html`<td style="${k === 'wave' || k === 'device_key' ? 'width:70px' : ''}"><input class="input ${k === 'folder' || k === 'portgroup' || k === 'tag' ? 'mono' : ''} ${fieldBad(k, r[k]) ? 'unknown' : ''}"
      id="${m}-${i}-${k}" data-input="cell" data-m="${m}" data-i="${i}" data-col="${k}" value="${r[k] || ''}" ${list ? raw(`list="${list}"`) : ''} ${k === 'wave' || k === 'device_key' ? raw('inputmode="numeric"') : ''}${fieldAttrs(k, r[k])}></td>`)}
      <td style="width:34px"><button class="btn ghost icon sm" data-act="delRow" data-m="${m}" data-i="${i}" title="Remove">${icon('x')}</button></td></tr>`)}</tbody></table></div>`;
}
// A map's wave only decides when Wave for new VMs follows the maps. Either way each row says,
// plainly and prominently, which wave its new VMs will land in.
function mapsDecideWaves(wc) { return !wc || wc.mode === 'maps'; }
function waveDest(w, title) { return html`<span class="wave-dest" title="${title || ''}">→ ${waveLabel(w)}</span>`; }
function mapWave(wave, wc) {
  if (mapsDecideWaves(wc)) return wave ? html` ${waveDest(wave, 'The wave this map entry gives')}` : '';
  return html` ${waveDest(wc.wave, (wc.mode === 'next' ? 'The next wave' : 'The wave chosen under Wave for new VMs') +
    (wave ? ' (the map says wave ' + wave + '; choose “As the maps say” to use it)' : '') +
    (wc.mode === 'wave' && wc.move_queued ? '. VMs already queued move there too.' : '. VMs already queued keep their wave.'))}`;
}
// "3 new VMs ready to stage → Wave 6", said where the Stage button is. Only VMs new to the queue
// are placed; the ones already queued keep their wave, so they are counted, not sent anywhere.
function stageCountTitle(p) {
  const fresh = p.records.filter((r) => !r.queue_state), queued = p.records.length - fresh.length;
  const moving = p.records.filter((r) => r.wave_from != null).length;
  const moveNote = moving ? html` <span class="small">· ${plural(moving, 'queued VM')} change wave</span>` : '';
  if (!fresh.length) return html`${plural(p.records.length, 'VM')} ready to stage <span class="small muted">· all already queued${moving ? '' : ', nothing new'}</span>${moveNote}`;
  const waves = uniq(fresh.map((r) => r.wave)).sort((a, b) => a - b);
  const where = waves.length === 1 ? waveDest(waves[0]) : html`<span class="wave-dest">→ waves ${waves.join(', ')}</span>`;
  return html`${plural(fresh.length, 'new VM')} ready to stage ${where}${moveNote}${queued - moving ? html` <span class="small muted">· ${n(queued - moving)} already queued keep their wave</span>` : ''}`;
}
function covFolders(cov, wc) {
  if (!cov.folders.length) return html`<span class="small muted">—</span>`;
  return cov.folders.map((f) => {
    const mapped = f.pattern !== null;
    const miss = !mapped && f.explicit_namespace < f.vms;
    return html`<div class="covrow ${miss ? 'miss' : ''}">${icon('folder', 'art')}<span class="p" title="${f.folder}">${f.folder || '(datacenter root)'}</span>
      <span class="small muted">${plural(f.vms, 'VM')}</span><span class="arrow">→</span>
      ${mapped ? html`<span class="small"><span class="mono">${f.namespace || html`<span class="faint">no namespace</span>`}</span>${mapWave(f.wave, wc)}
        ${f.pattern !== f.folder ? html`<span class="tag" title="matched by ${f.pattern}">via ${f.pattern}</span>` : ''}</span>`
        : (f.explicit_namespace ? html`<span class="small muted">${f.explicit_namespace} set in Select</span>` : html`<span class="small bad-text">unmapped</span>`)}
      ${(mapped && f.pattern === f.folder) || !f.folder ? '' : html`<button class="btn xs" data-act="addRow" data-m="f" data-key="${f.folder}">${icon('plus')} Map</button>`}</div>`;
  });
}
function covNetworks(cov) {
  if (!cov.networks.length) return html`<span class="small muted">The selected VMs have no network adapters.</span>`;
  return cov.networks.map((x) => html`<div class="covrow ${x.mapped ? '' : 'miss'}"><span class="p mono">${x.network}</span>
    <span class="small muted">${plural(x.vms, 'VM')}</span><span class="arrow">→</span>
    ${x.mapped ? html`<span class="small mono">${x.subnet || html`<span class="faint">no subnet</span>`}</span>` : html`<span class="small bad-text">unmapped</span>`}
    ${x.mapped ? '' : html`<button class="btn xs" data-act="addRow" data-m="n" data-key="${x.network}">${icon('plus')} Map</button>`}</div>`);
}
// "Wave 6 · 3 new VMs", "Wave 5 · 3 VMs, already queued": what each wave's count is, in words.
function waveChips(p) {
  const by = new Map();
  p.records.forEach((r) => { const e = by.get(r.wave) || { fresh: 0, queued: 0 }; e[r.queue_state ? 'queued' : 'fresh'] += 1; by.set(r.wave, e); });
  return [...by.entries()].sort((a, b) => a[0] - b[0]).map(([w, e]) => {
    const what = !e.queued ? plural(e.fresh, 'new VM') : !e.fresh ? plural(e.queued, 'VM') + ', already queued'
      : plural(e.fresh, 'new VM') + ' + ' + n(e.queued) + ' already queued';
    return html`<span class="chip static ${e.fresh ? 'wave-chip-new' : ''}"><b>${waveLabel(w)}</b> · ${what}</span>`;
  });
}
const sentence = (s) => s.charAt(0).toUpperCase() + s.slice(1);
function stagePreview(v) {
  const p = v.preview;
  if (v.previewErr) return html`<div class="card-b"><div class="note bad">${v.previewErr}</div></div>`;
  const recs = p.records.slice(v.recPage * 50, (v.recPage + 1) * 50);
  return html`<div class="card-b stack">${xStagePreview(p)}
    <div class="kpis">${kpi('Selected', p.selected, '')}${kpi('Stageable', p.records.length, '', null, 'var(--ok)')}
      ${kpi('Cannot place', p.problems.length, 'no namespace', null, p.problems.length ? 'var(--bad)' : '')}
      ${kpi('Unmapped networks', Object.keys(p.unmapped_networks).length, 'VMs keep no subnet for them', null, Object.keys(p.unmapped_networks).length ? 'var(--warn)' : '')}</div>
    ${p.by_wave.length ? html`<div class="row wrap"><span class="small muted">By wave</span>${waveChips(p)}
      <span class="small muted" style="margin-left:14px">By namespace</span>${p.by_namespace.map(([ns, c]) => html`<span class="chip static"><span class="mono">${ns}</span> · ${plural(c, 'VM')}</span>`)}</div>` : ''}
    ${(p.wave_notes || []).length ? html`<div class="note info small">${p.wave_notes.map((x) => html`<div>${sentence(x.trim().replace(/^waves: /, ''))}</div>`)}</div>` : ''}
    ${p.problems.length ? html`<details class="note bad"><summary><b>${plural(p.problems.length, 'VM')} cannot be staged</b> — expand for details</summary><ul class="plain small">${p.problems.slice(0, 60).map((x) => html`<li>${x}</li>`)}</ul></details>` : ''}
    ${nsConflicts(p)}
    ${(p.app_moves || []).length ? html`<details class="note info"><summary><b>${plural(p.app_moves.length, 'application')} aligned to one wave</b> — apps are kept together</summary><ul class="plain small">${p.app_moves.slice(0, 40).map((x) => html`<li>${x}</li>`)}</ul></details>` : ''}
  </div>
  ${p.records.length ? html`<div class="table-wrap" style="border-top:1px solid var(--line)"><table class="t compact"><thead><tr><th>VM</th><th>Folder</th><th>App</th><th>Namespace</th><th>Wave</th><th>Subnets</th><th>Notes</th><th>Queue</th></tr></thead><tbody>
    ${recs.map((r) => html`<tr><td><span class="vm-name">${r.vm_name}<small>${r.moref}</small></span></td><td class="small">${r.folder || '/'}</td><td>${appTag(r.app)}</td><td class="mono small ${nsKnown(r.namespace) === false ? 'warn-text' : ''}"${nsKnown(r.namespace) === false ? raw(' title="' + esc(nsMissingText()) + '"') : ''}>${r.namespace}</td>
      <td class="num">${r.wave_from != null ? html`<span class="faint" title="Moves from wave ${r.wave_from} when you stage">${r.wave_from} →</span> <b>${r.wave}</b>` : r.wave}</td><td class="mono small">${r.subnets.join(', ') || html`<span class="warn-text">none</span>`}</td><td class="small muted">${r.notes}</td>
      <td>${r.queue_state ? html`${pill(r.queue_state)}${r.locked ? html` <span class="tag" title="In flight or done: staging will not change it">locked</span>` : ''}` : html`<span class="tag info">new</span>`}</td></tr>`)}</tbody></table></div>
    ${pager(p.records.length, v.recPage, 50)}` : ''}`;
}

// ==================================================================== WAVES
VIEWS.waves = view({
  title: 'Waves', sub: 'Step 4 · order the queue: wave 1 runs first; drag VMs or whole folders between waves',
  init(v) { v.sel = new Set(); v.open = v.open || new Set(); v.q = ''; if (v.withApp === undefined) v.withApp = !!(S.info.features || {}).app_together; },
  async load(v) {
    const [d, o, wi] = await Promise.all([GET('/api/vms'), GET('/api/overview'), GET('/api/waves'), xLoad(v)]);
    v.vms = d.vms; v.o = o; v.byMoref = new Map(v.vms.map((x) => [x.moref, x]));
    v.info = new Map(wi.waves.map((x) => [x.wave, x]));
    // legacy VMs not yet in the import queue still belong to a wave: they move first, then import there
    v.legacy = (v.x.records || []).filter((r) => !r.handed_off_at && r.state !== 'mig_skipped');
    S.waves = uniq(v.vms.map((x) => x.wave).concat(v.legacy.map((r) => +r.wave || 1))).sort((a, b) => a - b);
  },
  paint(v) {
    if (!v.vms.length && !v.legacy.length) return emptyState('waves', 'The import queue is empty', 'Stage selected VMs first; they land in the waves the maps decide, and you arrange them here.', html`<button class="btn primary" data-act="go" data-to="stage">Map & Stage</button>`);
    const waves = S.waves;
    const q = v.q.trim().toLowerCase();
    const hits = q ? v.vms.filter((x) => (x.vm_name + ' ' + x.moref + ' ' + (x.folder || '')).toLowerCase().includes(q)) : [];
    const hitSet = new Set(hits.map((x) => x.moref));
    const selVms = Array.from(v.sel).map((m) => v.byMoref.get(m)).filter(Boolean);
    const splits = v.o.app_splits || [];
    const hasApps = v.vms.some((x) => x.app);
    return html`
      ${splits.length ? html`<div class="callout warn mb"><div class="ic">${icon('waves')}</div><div class="grow"><h3>${plural(splits.length, 'application')} split across waves</h3>
        <div class="row wrap mt-s" style="gap:8px">${splits.slice(0, 8).map((a) => html`<span class="chip static">${appTag(a.app)} waves ${Object.keys(a.waves).join(', ')}
          <button class="btn xs" data-act="pullApp" data-app="${a.app}">Pull into wave ${Math.min(...Object.keys(a.waves).map(Number))}</button></span>`)}</div></div></div>` : ''}
      <div class="card mb"><div class="toolbar" style="border:0">
        <div class="search">${icon('search')}<input class="input" id="wave-q" placeholder="Find a VM or folder…" value="${v.q}" data-input="q"></div>
        ${q ? html`<span class="small muted">${plural(hits.length, 'match', 'matches')}</span>` : ''}
        <button class="btn sm ghost" data-act="expand" data-on="1">Expand all</button><button class="btn sm ghost" data-act="expand" data-on="0">Collapse all</button>
        ${hasApps ? html`<label class="check small" title="Moving one VM of an application moves all of it"><input type="checkbox" data-change="withApp" ${attr(v.withApp, 'checked')}> Move whole apps</label>${tip('app_together')}` : ''}
        <span class="grow"></span>
        ${v.sel.size ? html`<span class="small"><b>${n(v.sel.size)}</b> selected</span>
          <button class="btn sm primary" data-act="moveSel">${icon('waves')} Move to wave…</button>
          <button class="btn sm" data-act="clearSel">Clear</button>` : html`<span class="small muted">${icon('lock')} locked VMs are already in a batch or committed</span>${tip('locked')}`}
      </div></div>
      <div class="board" data-scroll="board">
        ${waves.map((w, idx) => waveColumn(v, w, idx, waves, hitSet, q))}
        <div class="wcol new" data-dropwave="${(waves[waves.length - 1] || 0) + 1}">
          <div>${icon('plus')}<div><b>New wave ${(waves[waves.length - 1] || 0) + 1}</b></div><div class="small">Drop VMs or folders here</div>
          ${selVms.length ? html`<button class="btn sm mt" data-act="moveNew">Move ${n(selVms.length)} selected here</button>` : ''}</div></div>
      </div>
      ${flowNext('execute', plural(waves.length, 'wave') + ' · ' + plural(v.vms.length, 'VM'),
        'Wave ' + (waves[0] || 1) + ' runs first. Next, check the cluster with preflight, then precheck.',
        html`<button class="btn primary" data-act="go" data-to="execute">Next: Execute ${icon('arrow')}</button>`)}`;
  },
  onJobDone(v) { v.refresh(); },
  act: {
    async xMoveWave(t, e, v) {
      const w = +t.dataset.w;
      const ids = v.legacy.filter((r) => +r.wave === w && ['mig_pending', 'mig_failed'].includes(r.state)).map((r) => r.id);
      const ok = await modal({ title: 'Move ' + plural(ids.length, 'legacy VM') + ' to another wave', ic: 'waves', confirm: 'Move',
        body: html`<label class="field"><span>Wave</span><input class="input" type="number" min="1" data-field="wave" value="${w + 1}"></label>` });
      if (!ok || !ok.wave) return;
      const r = await POST('/api/migrate/wave', { ids, wave: parseInt(ok.wave, 10) });
      toast('Moved ' + plural(r.moved, 'legacy VM') + ' to wave ' + ok.wave, r.refused.join('; '), r.refused.length ? 'warn' : 'ok');
      await v.refresh();
    },
    q: debounce((t, e, v) => { v.q = t.value; v.render(); }, 200),
    expand(t, e, v) {
      if (t.dataset.on === '1') v.vms.forEach((x) => v.open.add(x.wave + '|' + (x.folder || ''))); else v.open.clear();
      v.render();
    },
    toggleGroup(t, e, v) { if (e.target.closest('input')) return; const k = t.dataset.key; if (v.open.has(k)) v.open.delete(k); else v.open.add(k); v.render(); },
    pick(t, e, v) { const m = t.dataset.moref; if (t.checked) v.sel.add(m); else v.sel.delete(m); v.render(); },
    pickGroup(t, e, v) {
      const members = v.vms.filter((x) => x.wave === +t.dataset.wave && (x.folder || '') === t.dataset.folder && !x.locked);
      members.forEach((x) => (t.checked ? v.sel.add(x.moref) : v.sel.delete(x.moref)));
      v.render();
    },
    clearSel(t, e, v) { v.sel.clear(); v.render(); },
    withApp(t, e, v) { v.withApp = t.checked; },
    async pullApp(t, e, v) {
      const app = t.dataset.app;
      const members = v.vms.filter((x) => x.app === app);
      const wave = Math.min(...members.map((x) => x.wave));
      await moveTo(v, members.filter((x) => !x.locked).map((x) => x.moref), wave, true);
    },
    async moveSel(t, e, v) {
      const morefs = Array.from(v.sel);
      if (await doMoveWave(morefs)) { v.sel.clear(); await v.refresh(); }
    },
    async moveNew(t, e, v) { await moveTo(v, Array.from(v.sel), (S.waves[S.waves.length - 1] || 0) + 1); },
    async editWave(t, e, v) {
      const w = +t.dataset.w, i = (v.info && v.info.get(w)) || {};
      if (await doEditWave(w, i, i.suggested_name)) await v.refresh();
    },
    async nameWave(t, e, v) {
      const w = +t.dataset.w;
      try { await POST('/api/waves/info', { wave: w, name: t.dataset.name }); } catch (err) { fail(err); return; }
      if (S.pulse) S.pulse.wave_names = Object.assign({}, S.pulse.wave_names, { [w]: t.dataset.name });
      toast(waveLabel(w) + ' saved', 'Add notes with the edit button.', 'ok');
      await v.refresh();
    },
    async swap(t, e, v) {
      const a = +t.dataset.a, b = +t.dataset.b;
      try { await POST('/api/waves/swap', { a, b }); toast('Wave ' + a + ' and wave ' + b + ' swapped', 'Wave ' + Math.min(a, b) + ' now runs first.', 'ok'); } catch (err) { fail(err); }
      await v.refresh();
    },
  },
  dnd: {
    dragstart(e, v) {
      const el = e.target.closest && e.target.closest('[data-drag]');
      if (!el) return;
      let morefs;
      if (el.dataset.drag === 'vm') {
        const m = el.dataset.moref;
        morefs = v.sel.has(m) ? Array.from(v.sel) : [m];
      } else {
        morefs = v.vms.filter((x) => x.wave === +el.dataset.wave && (x.folder || '') === el.dataset.folder && !x.locked).map((x) => x.moref);
      }
      v.drag = morefs;
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('text/plain', morefs.join(','));
      el.classList.add('dragging');
    },
    dragover(e, v) {
      const col = e.target.closest && e.target.closest('[data-dropwave]');
      if (!col || !v.drag) return;
      e.preventDefault();
      $$('.wcol.drop').forEach((c) => c !== col && c.classList.remove('drop'));
      col.classList.add('drop');
    },
    dragleave(e) {
      const col = e.target.closest && e.target.closest('[data-dropwave]');
      if (col && !col.contains(e.relatedTarget)) col.classList.remove('drop');
    },
    async drop(e, v) {
      const col = e.target.closest && e.target.closest('[data-dropwave]');
      if (!col || !v.drag) return;
      e.preventDefault();
      const morefs = v.drag;
      v.drag = null;
      $$('.wcol.drop').forEach((c) => c.classList.remove('drop'));
      await moveTo(v, morefs, +col.dataset.dropwave);
    },
    dragend(e, v) { v.drag = null; $$('.dragging').forEach((x) => x.classList.remove('dragging')); $$('.wcol.drop').forEach((c) => c.classList.remove('drop')); },
  },
});
async function moveTo(v, morefs, wave, withApp) {
  const moving = morefs.filter((m) => { const x = v.byMoref.get(m); return x && x.wave !== wave; });
  if (!moving.length) return;
  try {
    const r = await POST('/api/vms/wave', { morefs: moving, wave, with_app: withApp === undefined ? !!v.withApp : withApp });
    toast('Moved ' + plural(r.moved, 'VM') + ' to wave ' + wave,
      (r.pulled_with_app ? plural(r.pulled_with_app, 'app member') + ' came along. ' : '') + (r.refused.length ? r.refused.length + ' locked: ' + r.refused.slice(0, 2).join('; ') : ''), r.refused.length ? 'warn' : 'ok');
    v.sel.clear();
  } catch (err) { fail(err); }
  await v.refresh();
}
// What a wave is for: its name (often the tenant) and notes, or the tenant folder it could be named after.
function waveAbout(i, w) {
  if (!i) return '';
  if (!i.name && !i.notes) {
    return i.suggested_name ? html`<div class="wave-about"><span class="tiny muted">All from <b>${i.suggested_name}</b></span>
      <button class="btn xs ghost" data-act="nameWave" data-w="${w}" data-name="${i.suggested_name}">Use as wave name</button></div>` : '';
  }
  const first = (i.notes || '').split('\n').filter(Boolean);
  return html`<div class="wave-about">${i.name ? html`<div class="wave-name" title="${i.name}">${i.name}</div>` : ''}
    ${first.length ? html`<div class="wave-notes small muted" title="${i.notes}">${first.slice(0, 2).join(' · ')}${first.length > 2 ? '…' : ''}</div>` : ''}</div>`;
}
// The legacy VMs of a wave that are still to be moved (or moving): they join the column once they land.
function xWaveLegacy(v, w) {
  const recs = (v.legacy || []).filter((r) => (+r.wave || 1) === w);
  if (!recs.length) return '';
  const movable = recs.filter((r) => ['mig_pending', 'mig_failed'].includes(r.state)).length;
  return html`<div class="note info tiny" style="padding:6px 8px">${icon('right')} <b>${plural(recs.length, 'VM')}</b> to move from the legacy vCenter first
    <span class="muted">(${recs.slice(0, 4).map((r) => r.vm_name).join(', ')}${recs.length > 4 ? '…' : ''})</span>
    <div class="row mt-s"><button class="btn xs" data-act="go" data-to="execute" data-q="waves=${w}">Move</button>
      ${movable ? html`<button class="btn ghost xs" data-act="xMoveWave" data-w="${w}">Change wave</button>` : ''}</div></div>`;
}
function waveColumn(v, w, idx, waves, hitSet, q) {
  const members = v.vms.filter((x) => x.wave === w);
  const counts = countBy(members, 'state');
  const locked = members.filter((x) => x.locked).length;
  const groups = {};
  members.forEach((x) => { (groups[x.folder || ''] = groups[x.folder || ''] || []).push(x); });
  const nss = uniq(members.map((x) => x.namespace));
  const prev = waves[idx - 1], next = waves[idx + 1];
  const e = ((v.o || {}).estimates || {})[w];
  const est = e ? (counts.pending || counts.precheck_failed ? eta(e.precheck.seconds + e.import.seconds) : e.import.seconds ? eta(e.import.seconds) : '') : '';
  return html`<div class="wcol" data-dropwave="${w}">
    <div class="wcol-h">
      <div class="title"><span class="wave-no">${w}</span><h3>Wave ${w}</h3><span class="small muted">${plural(members.length, 'VM')}</span>
        <span class="grow"></span>
        <button class="btn ghost icon xs" data-act="editWave" data-w="${w}" title="Name this wave and keep notes on it">${icon('edit')}</button>
        <button class="btn ghost icon xs" data-act="swap" data-a="${w}" data-b="${prev}" ${attr(prev === undefined, 'disabled')} title="Run earlier (swap with wave ${prev})">${icon('left')}</button>
        <button class="btn ghost icon xs" data-act="swap" data-a="${w}" data-b="${next}" ${attr(next === undefined, 'disabled')} title="Run later (swap with wave ${next})">${icon('right')}</button></div>
      ${waveAbout(v.info && v.info.get(w), w)}
      ${segbar(counts, members.length)}
      <div class="row wrap tiny muted">${STATE_ORDER.filter((s) => counts[s]).map((s) => html`<span>${dot(s)} ${n(counts[s])} ${label(s)}</span>`)}</div>
      <div class="row wrap tiny">${nss.slice(0, 3).map((x) => html`<span class="tag mono">${x}</span>`)}${nss.length > 3 ? html`<span class="tag">+${nss.length - 3}</span>` : ''}
        ${est ? html`<span class="faint eta" title="estimated time for what is left in this wave">${icon('clock')} ${est}</span>` : ''}</div>
      ${xWaveLegacy(v, w)}
      <div class="row"><button class="btn xs" data-act="go" data-to="execute" data-q="stage=precheck&waves=${w}" ${attr(!counts.pending, 'disabled')}>Precheck</button>
        <button class="btn xs" data-act="go" data-to="execute" data-q="stage=import&waves=${w}" ${attr(!counts.precheck_passed, 'disabled')}>Import</button>
        ${locked ? html`<span class="tiny faint">${icon('lock')} ${n(locked)} locked</span>` : ''}</div>
    </div>
    <div class="wcol-b" data-scroll="wave-${w}">${Object.keys(groups).sort().map((folder) => {
      const g = groups[folder], key = w + '|' + folder;
      const gHits = q ? g.filter((x) => hitSet.has(x.moref)).length : 0;
      const open = v.open.has(key) || (q && gHits > 0);
      if (q && !gHits && !folder.toLowerCase().includes(q)) return '';
      const movable = g.filter((x) => !x.locked);
      const selN = movable.filter((x) => v.sel.has(x.moref)).length;
      return html`<div class="fgroup">
        <div class="fgroup-h" data-act="toggleGroup" data-key="${key}" draggable="${movable.length ? 'true' : 'false'}" data-drag="group" data-wave="${w}" data-folder="${folder}" title="${folder || '(datacenter root)'} — drag to move the whole folder">
          <span class="caret ${open ? 'open' : ''}" style="display:grid">${icon('chevron')}</span>
          <input type="checkbox" data-act="pickGroup" data-wave="${w}" data-folder="${folder}" ${attr(selN && selN === movable.length, 'checked')} ${attr(!movable.length, 'disabled')}>
          ${icon('folder', 'art')}<span class="name">${folder || '(root)'}</span><span class="tiny muted">${n(g.length)}</span></div>
        ${open ? html`<div class="fgroup-b">${g.map((x) => html`<div class="vmrow ${x.locked ? 'locked' : ''} ${hitSet.has(x.moref) ? 'hit' : ''}" ${x.locked ? '' : raw(`draggable="true" data-drag="vm" data-moref="${esc(x.moref)}"`)}>
          <input type="checkbox" data-act="pick" data-moref="${x.moref}" ${attr(v.sel.has(x.moref), 'checked')} ${attr(x.locked, 'disabled')}>
          ${dot(x.state)}<span class="name" title="${x.vm_name} · ${x.moref} · ${label(x.state)}${x.app ? ' · app ' + x.app : ''}">${x.vm_name}</span>${x.app ? html`<span class="tag app xs">${x.app}</span>` : ''}
          ${x.locked ? icon('lock', 'lock') : ''}<a class="tiny" data-act="vm" data-moref="${x.moref}">details</a></div>`)}</div>` : ''}
      </div>`;
    })}</div></div>`;
}

// ================================================================== EXECUTE
VIEWS.execute = view({
  title: 'Execute', sub: 'Step 5 · preflight, precheck, import, commit, clean up',
  live: true,
  init(v, p) {
    v.o = null;
    v.opt = {
      stage: p.stage || null, waves: new Set(p.waves ? p.waves.split(',').map(Number) : []), folder: p.folder || '', folder_exact: false,
      include_failed: false, limit: '', batch_size: '', parallel: '', dry_run: false, no_precheck: false, rollback_failed: false,
    };
    v.skipTargets = false;
    v.adv = false;
  },
  async load(v) {
    const [o, jobs, vms] = await Promise.all([GET('/api/overview'), GET('/api/jobs'), v.folders ? null : GET('/api/vms'), xLoad(v)]);
    if (v.xwave === undefined) v.xwave = v.opt.waves.size === 1 ? [...v.opt.waves][0] : null;
    v.xest = xOn(v) ? await GET('/api/migrate/estimate' + (v.xwave ? '?wave=' + v.xwave : '')) : null;
    v.o = o;
    S.waves = o.waves.map((w) => w.wave);
    if (vms) v.folders = uniq(vms.vms.map((x) => x.folder)).sort();
    v.preflight = jobs.jobs.find((j) => j.kind === 'preflight' && j.status !== 'running' && j.result) || null;
    if (!v.opt.stage) v.opt.stage = o.counts.precheck_passed ? 'import' : 'precheck';
    v.plan = await POST('/api/execute/preview', execBody(v));
    if (!v.opt.waves.size && !v.touched) {
      const first = Object.entries(v.plan.eligible_by_wave).find(([, c]) => c > 0);
      if (first) { v.opt.waves.add(+first[0]); v.plan = await POST('/api/execute/preview', execBody(v)); }
    }
  },
  paint(v) {
    const o = v.o, c = o.counts, opt = v.opt, s = S.info.settings, pl = v.plan;
    const job = S.pulse && S.pulse.job;
    const imp = opt.stage === 'import';
    const pf = v.preflight;
    const pfState = !pf ? '' : pf.result.ok ? 'done' : 'warn';
    const pre = (c.precheck_passed || 0) + (c.importing || 0) + (c.awaiting_commit || 0) + (c.committed || 0);
    const steps = [
      [pfState || 'now', 'Preflight', !pf ? 'Not run in this workspace yet' : (pf.result.ok ? 'Passed ' + fmtAgo(pf.finished_at) : plural(pf.result.problems.length, 'problem') + ' · ' + fmtAgo(pf.finished_at))],
      [c.precheck_failed ? 'warn' : (c.pending ? (pre ? 'now' : '') : (o.total ? 'done' : '')), 'Precheck', n(c.precheck_passed || 0) + ' passed · ' + n(c.precheck_failed || 0) + ' failed · ' + n(c.pending || 0) + ' pending'],
      [c.failed ? 'bad' : (o.total && c.committed === o.total ? 'done' : (c.precheck_passed ? 'now' : '')), 'Import', n(c.committed || 0) + ' committed · ' + n(c.precheck_passed || 0) + ' ready · ' + n(c.failed || 0) + ' failed'],
      [c.awaiting_commit ? 'warn' : '', 'Commit', s.commit_action === 'Auto' ? 'Automatic (commitAction Auto)' : n(c.awaiting_commit || 0) + ' held for approval'],
    ];
    let k = 0;
    const num = () => ++k;
    const stat = ([st2, t, d], key) => html`<span class="runstat ${st2}"><b>${t}</b> ${tip(key)} <span class="muted">${d}</span></span>`;
    return html`
      ${job && ['execute', 'rollback', 'watch', 'commit'].includes(job.kind) ? html`<div class="callout mb"><div class="ic"><span class="spinner"></span></div>
        <div class="grow"><h3>${job.title}</h3><p>${job.stop_requested ? 'Stopping: in-flight batches are being polled to completion.' : 'Running for ' + fmtDur(elapsed(job)) + '. Progress updates live below; the full log is in the panel at the bottom.'}</p></div>
        <button class="btn" data-act="showJob" data-id="${job.id}">Log</button>
        ${job.stoppable ? html`<button class="btn danger-ghost" data-act="stopJob" data-id="${job.id}" ${attr(job.stop_requested, 'disabled')}>${icon('stop')} Stop</button>` : ''}</div>` : ''}
      <div class="flow">
      ${flowSec(num(), html`<div class="card"><div class="card-h"><h3>Preflight ${tip('preflight')}</h3><span class="sub">${steps[0][2]} · checks context, CRDs, operator, namespaces, RBAC, subnets</span></div>
        <div class="card-b">${pf ? preflightResult(pf) : html`<p class="muted small" style="margin:0">Checks the cluster before anything is applied. Read-only; run it first.</p>`}</div>
        <div class="card-f"><button class="btn ${pf && pf.result.ok ? '' : 'primary'}" data-act="preflight" ${attr(!!job, 'disabled')}>${icon('shield')} Run preflight</button>
          <label class="check small"><input type="checkbox" data-change="skipTargets" ${attr(v.skipTargets, 'checked')}> skip namespace/subnet checks</label>${tip('skip_targets')}</div></div>`, pfState || 'now')}
      ${xOn(v) && (v.x.records || []).length ? flowSec(num(), xMoveCard(v), (v.x.counts.mig_failed || v.x.counts.mig_post_failed) ? 'warn'
        : (v.x.counts.mig_pending || v.x.counts.mig_migrating) ? 'now' : 'done', 'sec-move') : ''}
      ${flowSec(num(), html`<div class="card"><div class="card-h"><h3>Precheck, then import</h3>
          <div class="tools"><div class="seg"><button class="${!imp ? 'on' : ''}" data-act="stage" data-k="precheck">Precheck</button><button class="${imp ? 'on' : ''}" data-act="stage" data-k="import">Import</button></div></div></div>
          <div class="card-b stack">
            <div class="runstats">${stat(steps[1], 'precheck')}${stat(steps[2], 'import')}</div>
            ${imp && v.flipped ? html`<div class="note ok" id="ex-flipped"><b>Precheck passed for ${plural(v.flipped.vms, 'VM')}${v.flipped.waves.length ? ' in wave ' + v.flipped.waves.join(', ') : ''}</b>, so this switched to Import with the same selection. Nothing has started: review the plan below, then click Import.</div>` : ''}
            <div class="note ${imp ? 'warn' : 'info'}">${imp
              ? html`<b>Import</b> migrates VMs that passed precheck${opt.no_precheck ? html` <b>-- and, with the gate off, pending VMs too</b>` : ''}. ${s.commit_action === 'Auto' ? html`With <b>commitAction Auto</b> a successful import commits at once and <b>cannot be handed back to vCenter</b>.` : html`With <b>commitAction Wait</b> each batch holds at the commit gate for your approval.`}`
              : html`<b>Precheck</b> applies <code>precheckOnly</code> batches: the operator validates each VM against the target without migrating anything. Safe to repeat.`}</div>
            <div><div class="section-title" style="margin-top:0">Waves ${tip('wave')}</div><div class="chips">
              <span class="chip ${opt.waves.size ? '' : 'on'}" data-act="wave" data-w="all">All waves <span class="n">${n(Object.values(pl.eligible_by_wave).reduce((a, b) => a + b, 0))}</span></span>
              ${Object.entries(pl.eligible_by_wave).map(([w, cnt]) => html`<span class="chip ${opt.waves.has(+w) ? 'on' : ''}" data-act="wave" data-w="${w}">${waveLabel(w)} <span class="n">${n(cnt)}</span></span>`)}
            </div><div class="tiny faint mt-s">Counts are VMs eligible for ${opt.stage} in each wave. Waves run one after another, lowest first.</div></div>
            <div class="form-grid">
              <label class="field"><span>Folder scope (optional) ${tip('folder_scope')}</span><input class="input" id="ex-folder" list="ex-folders" data-input="opt" data-k="folder" value="${opt.folder}" placeholder="every folder">
                <datalist id="ex-folders">${(v.folders || []).map((f) => html`<option value="${f}">`)}</datalist></label>
              <label class="check" style="align-self:end;padding-bottom:8px"><input type="checkbox" data-change="opt" data-k="folder_exact" ${attr(opt.folder_exact, 'checked')}> That folder only, not its subfolders</label>
            </div>
            <details ${attr(v.adv, 'open')} data-toggle="adv"><summary class="small" style="cursor:pointer;font-weight:600">Advanced options</summary>
              <div class="form-grid mt-s">
                <label class="field"><span>Batch size ${tip('batch_size')}</span><input class="input" id="ex-bs" type="number" min="1" data-input="opt" data-k="batch_size" value="${opt.batch_size}" placeholder="${s.batch_size}"></label>
                <label class="field"><span>Parallel batches ${tip('parallel')}</span><input class="input" id="ex-par" type="number" min="1" data-input="opt" data-k="parallel" value="${opt.parallel}" placeholder="${s.max_parallel_batches}"></label>
                <label class="field"><span>Max VMs per wave ${tip('limit')}</span><input class="input" id="ex-lim" type="number" min="0" data-input="opt" data-k="limit" value="${opt.limit}" placeholder="no limit"></label>
              </div>
              <div class="stack mt-s" style="gap:8px">
                <label class="check"><input type="checkbox" data-change="opt" data-k="include_failed" ${attr(opt.include_failed, 'checked')}> Also retry VMs that ${imp ? 'failed import' : 'failed precheck'} ${tip('include_failed')}</label>
                <label class="check"><input type="checkbox" data-change="opt" data-k="dry_run" ${attr(opt.dry_run, 'checked')}> Dry run — render manifests, apply nothing ${tip('dry_run')}</label>
                ${imp ? html`<label class="check"><input type="checkbox" data-change="opt" data-k="rollback_failed" ${attr(opt.rollback_failed, 'checked')}> After the run, hand failed imports back to vCenter ${tip('rollback_failed')}</label>
                  <label class="check"><input type="checkbox" data-change="opt" data-k="no_precheck" ${attr(opt.no_precheck, 'checked')}> <span class="warn-text">Import VMs that have not passed precheck</span> ${tip('no_precheck')}</label>` : ''}
              </div></details>
            <div id="ex-plan">${planTable(v)}</div>
          </div>
          <div class="card-f" id="ex-go">${goButton(v)}</div></div>`, c.failed || c.precheck_failed ? 'warn' : (o.total && c.committed === o.total ? 'done' : 'now'))}
      ${c.awaiting_commit || s.commit_action === 'Wait' ? flowSec(num(), html`<div class="card"><div class="card-h"><h3>Commit gate ${tip('commit')}</h3><span class="sub">commitAction ${s.commit_action}</span></div>
            <div class="card-b">${c.awaiting_commit ? html`<p style="margin:0"><b>${plural(c.awaiting_commit, 'VM')}</b> imported and held. Commit to finish, or roll back to hand them to vCenter.</p>`
              : html`<p class="muted small" style="margin:0">Nothing is waiting for approval.</p>`}</div>
            <div class="card-f"><button class="btn primary" data-act="commit" ${attr(!c.awaiting_commit || !!job, 'disabled')}>${icon('commit')} Commit ${n(c.awaiting_commit || 0)}</button>
              <button class="btn danger-ghost" data-act="rollbackHeld" ${attr(!c.awaiting_commit || !!job, 'disabled')}>${icon('rollback')} Roll back instead</button></div></div>`, c.awaiting_commit ? 'warn' : '') : ''}
      ${flowSec(num(), html`${FX.streamHtml(o, { compact: true })}
        <div class="card"><div class="card-h"><h3>Waves</h3><span class="sub">live</span></div>
        ${o.waves.length ? html`<div class="table-wrap"><table class="t"><tbody>${o.waves.map((w) => html`<tr><td class="nowrap"><b>${waveLabel(w.wave)}</b></td><td>${segbar(w.counts, w.total)}</td>
          <td class="small muted nowrap" style="width:40%">${STATE_ORDER.filter((x) => w.counts[x]).map((x) => html`<span style="margin-right:10px">${dot(x)} ${n(w.counts[x])} ${label(x)}</span>`)}</td></tr>`)}</tbody></table></div>`
          : html`<div class="card-b muted">The queue is empty.</div>`}</div>
        <div class="card"><div class="card-h"><h3>On the cluster</h3><span class="sub">${plural(o.live_batches.length, 'live batch', 'live batches')}</span></div>
            ${o.live_batches.length ? html`<div class="table-wrap"><table class="t compact"><tbody>${o.live_batches.slice(0, 8).map((b) => html`<tr class="click" data-act="batch" data-ns="${b.namespace}" data-name="${b.name}">
              <td class="mono small">${b.name}</td><td>${batchTag(b.state)}</td><td class="msg"><div>${b.message || ''}</div></td></tr>`)}</tbody></table></div>`
              : html`<div class="card-b small muted">Nothing in flight.</div>`}
            <div class="card-f"><button class="btn sm" data-act="watch" ${attr(!!job || !o.live_batches.length, 'disabled')}>${icon('refresh')} Watch until done</button>${tip('watch')}
              <button class="btn sm ghost" data-act="refreshCluster" ${attr(!!job, 'disabled')}>Refresh once</button>${tip('refresh')}</div></div>`, o.in_flight ? 'now' : '')}
      ${c.committed ? html`<div class="note info">Post-import verification is on <a href="#/validate">Validate</a>.</div>` : ''}
      ${(o.wave_cleanup || []).length ? flowSec(num(), waveCleanupCard(o.wave_cleanup, job), waveCleanupState(o.wave_cleanup), 'sec-cleanup') : ''}
      </div>`;
  },
  // A precheck that every VM it ran passed flips the page to Import for the same waves and folder:
  // the next step, ready to review. It is never started for you. Partial passes, dry runs and
  // stopped, halted or deadline-cut runs stay on Precheck so the failures get looked at first.
  onJobDone(v, j) {
    if (v.opt.stage === 'precheck' && precheckPassed(j)) {
      const p = j.params || {};
      v.opt.stage = 'import';
      v.opt.waves = new Set(p.waves || []);
      v.opt.folder = (p.folders && p.folders[0]) || '';
      v.opt.include_failed = false;     // in Import it would mean "retry failed imports"
      v.touched = true;                 // keep this selection, even "all waves"
      v.flipped = { vms: j.result.succeeded, waves: (p.waves || []).slice() };
      toast('Precheck passed: switched to Import', plural(j.result.succeeded, 'VM') + ' ready to import. Review the plan, then start the import yourself.', 'ok', 9000);
    }
    v.refresh();
  },
  act: {
    stage(t, e, v) { v.opt.stage = t.dataset.k; v.opt.waves.clear(); v.touched = false; v.flipped = null; v.refresh(); },
    wave(t, e, v) {
      v.touched = true;
      const w = t.dataset.w;
      if (w === 'all') v.opt.waves.clear(); else if (v.opt.waves.has(+w)) v.opt.waves.delete(+w); else v.opt.waves.add(+w);
      replan(v, true);
    },
    opt(t, e, v) {
      v.opt[t.dataset.k] = t.type === 'checkbox' ? t.checked : t.value;
      if (t.type === 'checkbox') replan(v, true); else replanSoon(v);
    },
    adv(t, e, v) { v.adv = t.open; },
    skipTargets(t, e, v) { v.skipTargets = t.checked; },
    preflight: (t, e, v) => startJob('preflight', { skip_targets: v.skipTargets }),
    watch: () => startJob('watch', {}),
    refreshCluster: () => startJob('refresh', {}),
    commit: (t, e, v) => doCommit({}, v.o.counts.awaiting_commit),
    rollbackHeld: () => doRollback({ failed: true }),
    cleanWave: (t) => doCleanupWaves([+t.dataset.w], +t.dataset.n),
    cleanWaves: (t) => doCleanupWaves(t.dataset.w.split(',').map(Number), +t.dataset.n),
    schedule(t, e, v) { go('schedule', qs({ stage: v.opt.stage, waves: Array.from(v.opt.waves).join(',') })); },
    async start(t, e, v) {
      await replan(v, false);
      const pl = v.plan, opt = v.opt, imp = opt.stage === 'import', s = pl.settings;
      if (!pl.total) { toast('Nothing to run', 'No VM in the chosen waves is eligible for ' + opt.stage + '.', 'warn'); return; }
      const risky = imp && !opt.dry_run;
      const ask = pl.needs_approval && !opt.dry_run;
      const ok = await modal({
        title: (ask ? 'Request approval: ' : '') + (opt.dry_run ? 'Dry run: ' : '') + (imp ? 'Import ' : 'Precheck ') + plural(pl.total, 'VM') + '?',
        danger: risky && !ask, ic: ask ? 'shield' : imp ? 'execute' : 'shield', confirm: ask ? 'Request approval' : opt.dry_run ? 'Start dry run' : (imp ? 'Import' : 'Start precheck'),
        typeWord: risky && !ask ? 'IMPORT' : null, wide: true,
        body: html`${ask ? html`<div class="note warn mb"><b>Two-person rule.</b> This sends a request: someone other than you approves it under Change control, and it starts at that moment.</div>` : ''}${planTable(v)}
          <dl class="facts mt"><dt>Context</dt><dd>${s.context || '(kubectl current-context)'}</dd><dt>Batching</dt><dd>${s.batch_size} VMs per batch · ${s.max_parallel_batches} in parallel (${s.max_parallel_batches_per_namespace} per namespace)</dd>
            ${imp ? html`<dt>commitAction</dt><dd>${s.commit_action}</dd>` : ''}${opt.folder ? html`<dt>Scope</dt><dd>${opt.folder}${opt.folder_exact ? ' (no subfolders)' : ' and subfolders'}</dd>` : ''}</dl>
          ${risky && s.commit_action === 'Auto' ? html`<div class="note bad mt"><b>Irreversible.</b> Imported VMs commit automatically and cannot be handed back to vCenter. Failed imports can still be rolled back.</div>` : ''}
          <p class="small muted">You can stop at any time: no new batches are applied, and what is already on the cluster is polled to completion. A circuit breaker halts the run if ${Math.round(S.info.settings.failure_rate_abort * 100)}% of a wave fails.</p>`,
      });
      if (!ok) return;
      await startJob('execute', Object.assign(execBody(v), { confirm: true }));
    },
  },
});
// Step 6: once every VM of a wave is committed (or skipped), its batch objects only clutter the
// namespace. One row per wave says whether it is finished and what is still on the cluster.
function waveCleanupState(rows) {
  if (rows.some((w) => w.finished && w.cleanable)) return 'now';
  return rows.every((w) => w.finished && !w.on_cluster) ? 'done' : '';
}
function waveCleanupCard(rows, job) {
  const ready = rows.filter((w) => w.finished && w.cleanable);
  const total = ready.reduce((a, w) => a + w.cleanable, 0);
  const openText = (w) => STATE_ORDER.filter((s) => w.open[s]).map((s) => n(w.open[s]) + ' ' + label(s)).join(' · ');
  return html`<div class="card"><div class="card-h"><h3>Clean up finished waves ${tip('wave_cleanup')}</h3><span class="sub">batch objects left on the cluster</span></div>
    <div class="table-wrap"><table class="t"><tbody>${rows.map((w) => html`<tr>
      <td class="nowrap"><b>${waveLabel(w.wave)}</b></td>
      <td>${w.finished ? html`<span class="tag ok">finished</span> <span class="small muted">${plural(w.committed, 'VM')} committed</span>`
        : html`<span class="tag">in progress</span> <span class="small muted">${openText(w)}</span>`}</td>
      <td class="small nowrap">${w.on_cluster ? plural(w.on_cluster, 'batch object') + ' on the cluster' : html`<span class="muted">${icon('check')} nothing left on the cluster</span>`}</td>
      <td class="right">${w.finished && w.cleanable ? html`<button class="btn sm" data-act="cleanWave" data-w="${w.wave}" data-n="${w.cleanable}" ${attr(!!job, 'disabled')}>${icon('trash')} Clean up</button>`
        : !w.finished && w.on_cluster ? html`<span class="tiny faint">once every VM is committed</span>` : ''}</td></tr>`)}</tbody></table></div>
    <div class="card-f"><button class="btn primary" data-act="cleanWaves" data-w="${ready.map((w) => w.wave).join(',')}" data-n="${total}" ${attr(!total || !!job, 'disabled')}>${icon('trash')} Clean up ${ready.length > 1 ? 'all ' + ready.length + ' finished waves' : 'finished waves'} (${plural(total, 'batch object')})</button>
      <span class="small muted">Committed VMs are not affected; every result stays in the history and the ledger.</span></div></div>`;
}
async function doCleanupWaves(waves, count) {
  const ok = await modal({
    title: 'Clean up ' + (waves.length === 1 ? waveLabel(waves[0]) : plural(waves.length, 'wave')) + '?', ic: 'trash', confirm: 'Delete ' + plural(count, 'batch object'),
    body: html`<p>Deletes ${plural(count, 'ImportOperationBatch object')} of ${waves.length === 1 ? 'this finished wave' : 'these finished waves'} from the cluster, with their ImportOperation records.</p>
      <ul class="plain small"><li><b>Committed VMs are not affected</b>: they stay in their namespaces.</li>
      <li>Every result stays here: each VM's history, the ledger and the Batches page (shown as cleaned up).</li></ul>`,
  });
  if (!ok) return;
  await startJob('cleanup', { waves, confirm: true });
}
// Every VM the precheck run applied reached "passed": nothing failed, nothing left without a
// verdict (an unknown operator phase keeps a VM running, not passed), and the run went the whole way.
function precheckPassed(j) {
  const p = j.params || {}, r = j.result || {};
  return j.kind === 'execute' && j.status === 'succeeded' && p.stage === 'precheck' && !p.dry_run &&
    r.applied > 0 && !r.failed && r.succeeded === r.applied && !r.halted && !r.hit_deadline;
}
function execBody(v) {
  const o = v.opt;
  return {
    stage: o.stage, waves: Array.from(o.waves).sort((a, b) => a - b), folders: o.folder ? [o.folder] : null, folder_exact: o.folder_exact,
    include_failed: o.include_failed, limit: o.limit || 0, batch_size: o.batch_size || null, parallel: o.parallel || null,
    dry_run: o.dry_run, no_precheck: o.stage === 'import' && o.no_precheck, rollback_failed: o.stage === 'import' && o.rollback_failed,
  };
}
async function replan(v, full) {
  try { v.plan = await POST('/api/execute/preview', execBody(v)); v.planErr = null; } catch (e) { v.planErr = e.message; }
  if (S.view !== v) return;
  if (full) { v.render(); return; }
  mount($('#ex-plan'), planTable(v));
  mount($('#ex-go'), goButton(v));
}
const replanSoon = debounce((v) => replan(v, false), 350);
// Namespaces, their subnets and each one's storage policies, from vCenter, without reading VMs. Needs the
// credentials Discover remembered (or the console's environment); without them it says so and opens Discover.
async function readCatalog() {
  const job = await startJob('catalog', {}, true);
  if (!job) { go('discover'); return; }
  toast('Reading namespaces from vCenter', 'Held-back VMs are re-judged when it finishes.', 'info', 3500);
}
Object.assign(GLOBAL_ACT, { readCatalog });

function heldTag(reasons) {
  if (!reasons || !reasons.length) return '';
  return html`<div class="held-tag" title="${reasons.map((r) => r.title + (r.detail ? ': ' + r.detail : '')).join(' · ')}\"><span class=\"tag bad\">held back</span> <span class="tiny">${reasons[0].title}${reasons.length > 1 ? ' +' + (reasons.length - 1) : ''}</span></div>`;
}
function planTable(v) {
  if (v.planErr) return html`<div class="note bad">${v.planErr}</div>`;
  const pl = v.plan;
  if (!pl.plan.length) {
    const why = v.opt.stage === 'import' && S.info.settings.require_precheck && !v.opt.no_precheck
      ? 'Import only takes VMs that passed precheck. Precheck first, or choose other waves.' : 'No VM in the chosen waves and scope is eligible.';
    return html`<div class="note">${why}${pl.held_vms ? html` <b>${plural(pl.held_vms, 'VM')} ${pl.held_vms === 1 ? 'is' : 'are'} held back, and why is below.</b>` : ''}</div>${heldCard(pl)}`;
  }
  const basis = pl.plan[0] && pl.plan[0].basis === 'measured' ? 'measured batch times from this campaign' : 'a default batch time, until batches have run here';
  return html`<table class="t compact" style="border:1px solid var(--line);border-radius:8px"><thead><tr><th>Wave</th><th class="right">VMs</th><th class="right">Batches</th><th>Namespaces</th><th class="right">Time ${tip('eta')}</th></tr></thead><tbody>
    ${pl.plan.map((p) => html`<tr><td class="nowrap"><b>${waveLabel(p.wave)}</b></td><td class="right num">${n(p.vms)}${p.vms !== p.eligible ? html` <span class="faint">of ${n(p.eligible)}</span>` : ''}</td><td class="right num">${n(p.batches)}</td>
      <td class="small mono">${p.namespaces.join(', ')}</td><td class="right small nowrap">${eta(p.seconds)}</td></tr>`)}
    <tr><td><b>Total</b></td><td class="right num"><b>${n(pl.total)}</b></td><td class="right num"><b>${n(pl.plan.reduce((a, p) => a + p.batches, 0))}</b></td><td></td><td class="right nowrap"><b>${eta(pl.seconds)}</b></td></tr></tbody></table>
    <div class="tiny faint mt-s">Times use ${basis}; waves run one after another.</div>
    ${quotaNote(pl)}
    ${(pl.held || []).length ? heldCard(pl) : (pl.holdbacks || []).length ? html`<div class="note warn mt-s"><b>Held back:</b><ul class="plain">${pl.holdbacks.map((h) => html`<li>${h}</li>`)}</ul></div>` : ''}
    ${(pl.left_over || []).length ? html`<div class="note warn mt-s"><b>${plural(pl.left_over.length, 'VM')} not in your current selection ${tip('leftover')}</b>
      <ul class="plain small">${pl.left_over.slice(0, 10).map((m) => html`<li><b>${m.vm_name}</b> <span class="mono tiny">${m.moref}</span> · wave ${m.wave} · queued ${fmtTime(m.queued_at, true)}</li>`)}</ul>
      ${pl.left_over.length > 10 ? html`<div class="tiny">and ${n(pl.left_over.length - 10)} more</div>` : ''}
      <div class="tiny">Staged in an earlier session. Deselecting does not take a VM out of the queue; skip it in the Import queue to keep it out.</div></div>` : ''}
    ${(pl.members || []).length ? html`<div class="small mt-s"><b>VMs in this run:</b> ${pl.members.slice(0, 40).map((m) => m.vm_name).join(', ')}${pl.members.length > 40 ? html` <span class="faint">and ${n(pl.members.length - 40)} more</span>` : ''}</div>` : ''}`;
}
// Why VMs in scope are not in this run: one block per cause (eligibility.py), each with what it means,
// what to do, where to do it, and the VMs it holds back. Shown whether or not anything else is eligible.
const HELD_SHOWN = 8;
// Advice, not a hold: this import's disks against each namespace's storage limit (service.quota_check).
function quotaNote(pl) {
  const q = pl.quota || [];
  if (!q.length) return '';
  return html`<div class="note warn mt-s"><b>Storage quota: ${plural(q.length, 'namespace policy', 'namespace policies')} may not fit this import.</b>
    Every import reserves its disks' size against the namespace limit until it is committed, rolled back or its batch is deleted.
    <ul class="plain">${q.map((w) => html`<li><span class="mono">${w.namespace}</span> · ${w.policy_name}: needs <b>${w.need_gib} GiB</b> for ${plural(w.vms, 'VM')}${w.reserved_gib ? html` plus ${w.reserved_gib} GiB already reserved by imports in flight` : ''}, limit ${w.limit_gib} GiB — <b>${w.over_by_gib} GiB over</b></li>`)}</ul>
    <span class="small muted">Advice only. Usage by anything else in the namespace is not visible, so a plan under its limit can still be denied. Raise the limit in vCenter, or import fewer VMs per wave.</span></div>`;
}
function heldCard(pl) {
  const groups = pl.held || [];
  if (!groups.length) return '';
  const LABEL = { discover: 'Open Discover', stage: 'Open Map & Stage', select: 'Open Select VMs', queue: 'Open the Import queue' };
  const go = (g) => (g.where === 'catalog'
    ? html`<button class="btn xs primary" data-act="readCatalog">${icon('discover')} Re-read namespaces &amp; policies from vCenter</button>`
    : LABEL[g.where] ? html`<button class="btn xs" data-act="go" data-to="${g.where}">${LABEL[g.where]}</button>` : '');
  return html`<div class="held" id="ex-held">
    <div class="held-h"><span class="held-ic">${icon('triage')}</span>
      <div><b>${plural(pl.held_vms, 'VM')} held back</b> ${tip('held_back')}<div class="small muted">They are left out of this run until the cause is fixed; nothing is guessed.</div></div></div>
    ${groups.map((g) => html`<div class="held-g" data-code="${g.code}">
      <div class="held-t"><b>${g.title}</b> <span class="tag bad">${plural(g.count, 'VM')}</span></div>
      <div class="held-why">${g.why}</div>
      <div class="held-fix"><b>To fix:</b> ${g.fix} ${go(g)}</div>
      <table class="t compact held-vms"><tbody>${g.vms.slice(0, HELD_SHOWN).map((x) => html`<tr class="click" data-act="vm" data-moref="${x.moref}">
        <td class="nowrap"><b>${x.vm_name}</b><div class="tiny faint mono">${x.moref}</div></td>
        <td class="small mono nowrap">${x.namespace || html`<span class="faint">no namespace</span>`}</td>
        <td class="small">${x.detail}</td></tr>`)}</tbody></table>
      ${g.count > HELD_SHOWN ? html`<div class="tiny faint">and ${n(g.count - HELD_SHOWN)} more: filter the Import queue by <b>held back</b>.</div>` : ''}
    </div>`)}</div>`;
}
function goButton(v) {
  const pl = v.plan, imp = v.opt.stage === 'import', busy = !!(S.pulse && S.pulse.job);
  const ask = pl && pl.needs_approval && !v.opt.dry_run;
  const label2 = (ask ? 'Request approval: ' : '') + (v.opt.dry_run ? 'Dry run ' : '') + (imp ? 'Import ' : 'Precheck ') + plural(pl ? pl.total : 0, 'VM');
  return html`<button class="btn ${imp && !v.opt.dry_run && !ask ? 'danger' : 'primary'}" data-act="start" ${attr((busy && !ask) || !pl || !pl.total, 'disabled')}>${icon(ask ? 'shield' : 'execute')} ${label2}</button>
    <button class="btn ghost" data-act="schedule" ${attr(v.opt.dry_run, 'disabled')} title="Run it unattended in a change window">${icon('calendar')} Schedule…</button>
    <span class="small muted">${ask ? 'A second person approves it.' : busy ? 'Another job is running.' : 'You will review and confirm first.'}</span>`;
}
function preflightResult(pf) {
  const r = pf.result;
  return html`<div class="checks">${r.checks.map((c) => html`<div class="checkrow ${c.ok ? 'ok' : 'bad'}"><span class="ic">${icon(c.ok ? 'check' : 'x')}</span>
      <div><div>${c.name}</div><div class="d">${c.detail}</div></div></div>`)}</div>
    ${r.problems.length ? html`<div class="note bad mt-s"><ul class="plain">${r.problems.map((p) => html`<li style="white-space:pre-wrap">${p}</li>`)}</ul></div>` : ''}
    ${r.warnings.length ? html`<div class="note warn mt-s"><ul class="plain">${r.warnings.map((p) => html`<li>${p}</li>`)}</ul></div>` : ''}
    <div class="tiny faint mt-s">context ${r.context} · server ${r.server_version || '?'} · ${fmtTime(pf.finished_at, true)}</div>`;
}

// ==================================================================== QUEUE
VIEWS.queue = view({
  title: 'Import queue', sub: 'Every staged VM and where it stands', live: true,
  init(v, p) {
    v.f = { states: new Set(p.state ? p.state.split(',') : []), q: p.q || '', wave: p.wave || '', ns: p.ns || '', folder: '', app: p.app || '', verify: '', held: !!p.held };
    v.sort = { key: 'wave', dir: 1 };
    v.page = 0;
    v.checked = new Set();
  },
  async load(v) {
    const d = await GET('/api/vms'); v.vms = d.vms; v.byMoref = new Map(v.vms.map((x) => [x.moref, x])); S.waves = uniq(v.vms.map((x) => x.wave)).sort((a, b) => a - b);
    // Why queued VMs are not moving: a failed read never blocks the page.
    try { v.elig = await GET('/api/eligibility'); } catch (e) { v.elig = null; }
  },
  paint(v) {
    if (!v.vms.length) return emptyState('queue', 'The import queue is empty', 'Stage VMs from the Map & Stage step.', html`<button class="btn primary" data-act="go" data-to="stage">Map & Stage</button>`);
    const f = v.f, q = f.q.trim().toLowerCase();
    const base = v.vms.filter((x) => (!f.wave || String(x.wave) === f.wave) && (!f.ns || x.namespace === f.ns) && (!f.folder || inFolder(x.folder || '', f.folder)) &&
      (!f.app || x.app === f.app) && (!f.held || !!(v.elig && v.elig.by_moref[x.moref])) && (!f.verify || (f.verify === 'none' ? x.state === 'committed' && !x.verify_state : x.verify_state === f.verify)) &&
      (!q || [x.vm_name, x.moref, x.message, x.batch_name, x.precheck_batch, x.folder, x.app].join(' ').toLowerCase().includes(q)));
    const apps = uniq(v.vms.map((x) => x.app)).sort();
    const counts = countBy(base, 'state');
    const rows = sortRows(base.filter((x) => !f.states.size || f.states.has(x.state)), v.sort.key, v.sort.dir);
    v.rows = rows;
    const pageRows = rows.slice(v.page * PAGE, (v.page + 1) * PAGE);
    const checked = Array.from(v.checked).map((m) => v.byMoref.get(m)).filter(Boolean);
    const allOn = pageRows.length && pageRows.every((x) => v.checked.has(x.moref));
    return html`<div class="card">
      <div class="toolbar">
        <div class="search">${icon('search')}<input class="input" id="q-q" placeholder="Search VM, moref, batch, message…" value="${f.q}" data-input="q"></div>
        <select class="select" data-change="filter" data-k="wave"><option value="">All waves</option>${S.waves.map((w) => html`<option value="${w}" ${attr(String(w) === f.wave, 'selected')}>${waveLabel(w)}</option>`)}</select>
        <select class="select" data-change="filter" data-k="ns"><option value="">All namespaces</option>${uniq(v.vms.map((x) => x.namespace)).sort().map((x) => html`<option ${attr(x === f.ns, 'selected')}>${x}</option>`)}</select>
        <input class="input" id="q-folder" placeholder="Folder…" value="${f.folder}" data-input="folderF" style="width:160px">
        ${apps.length ? html`<select class="select" data-change="filter" data-k="app"><option value="">All apps</option>${apps.map((a) => html`<option ${attr(a === f.app, 'selected')}>${a}</option>`)}</select>` : ''}
        ${v.vms.some((x) => x.state === 'committed') ? html`<select class="select" data-change="filter" data-k="verify"><option value="">Any verification</option>${[['ok', 'Verified'], ['fail', 'Verify failed'], ['warn', 'Unverifiable'], ['none', 'Not checked']].map(([k, l]) => html`<option value="${k}" ${attr(f.verify === k, 'selected')}>${l}</option>`)}</select>` : ''}
      </div>
      <div class="toolbar thin">${savedViews('queue')}</div>
      <div class="toolbar"><div class="chips">
        <span class="chip ${f.states.size ? '' : 'on'}" data-act="st" data-s="">All <span class="n">${n(base.length)}</span></span>
        ${STATE_ORDER.filter((s) => counts[s]).map((s) => html`<span class="chip ${f.states.has(s) ? 'on' : ''}" data-act="st" data-s="${s}">${dot(s)} ${label(s)} <span class="n">${n(counts[s])}</span></span>`)}
        ${v.elig && v.elig.vms ? html`<span class="chip ${f.held ? 'on' : ''}" data-act="heldOnly" title="${v.elig.headline || ''}">${icon('triage')} Held back <span class="n">${n(v.elig.vms)}</span></span>` : ''}</div></div>
      ${checked.length ? html`<div class="bulkbar"><span><b>${n(checked.length)}</b> checked</span>
        <button class="btn sm" data-act="bRetry">${icon('refresh')} Retry</button>
        <button class="btn sm" data-act="bSkip">${icon('skip')} Skip</button>
        <button class="btn sm" data-act="bUnskip">Unskip</button>
        <button class="btn sm" data-act="bWave">${icon('waves')} Move wave</button>
        <button class="btn sm" data-act="bVerify" ${attr(!checked.some((x) => x.state === 'committed'), 'disabled')}>${icon('check')} Verify</button>
        <button class="btn sm danger-ghost" data-act="bRollback">${icon('rollback')} Roll back</button>
        <button class="btn sm danger-ghost" data-act="bAbandon">${icon('trash')} Abandon batches</button>
        <span class="grow"></span><button class="btn sm ghost" data-act="bClear">Clear</button></div>` : ''}
      <div class="table-wrap"><table class="t"><thead><tr>
        <th class="chk"><input type="checkbox" data-act="chkPage" ${attr(allOn, 'checked')}></th>
        ${th(v, 'vm_name', 'VM')}${th(v, 'state', 'State')}${th(v, 'verify_state', html`Verified ${tip('verification')}`)}${th(v, 'app', 'App')}${th(v, 'wave', 'Wave')}${th(v, 'namespace', 'Namespace')}${th(v, 'folder', 'Folder')}${th(v, 'batch_name', 'Batch')}${th(v, 'attempts', 'Att.')}${th(v, 'message', 'Message')}${th(v, 'updated_at', 'Updated')}</tr></thead>
        <tbody>${pageRows.map((x) => html`<tr class="click ${v.checked.has(x.moref) ? 'on' : ''}" data-act="vm" data-moref="${x.moref}">
          <td class="chk"><input type="checkbox" data-act="chk" data-moref="${x.moref}" ${attr(v.checked.has(x.moref), 'checked')}></td>
          <td><span class="vm-name">${x.vm_name}<small>${x.moref}</small></span></td><td>${pill(x.state)}${heldTag(v.elig && v.elig.by_moref[x.moref])}</td><td>${verifyTag(x.verify_state, x.verified_at)}</td><td>${appTag(x.app)}</td><td class="num">${x.wave}</td>
          <td class="mono small nowrap">${x.namespace}</td><td class="small clip" title="${x.folder}">${x.folder || '/'}</td>
          <td class="mono tiny nowrap">${x.batch_name || x.precheck_batch || ''}</td><td class="num">${x.attempts}</td>
          <td class="msg"><div title="${x.message || ''}">${x.message || ''}</div></td><td class="small muted nowrap">${fmtTime(x.updated_at)}</td></tr>`)}</tbody></table></div>
      ${pager(rows.length, v.page, PAGE)}</div>`;
  },
  act: {
    q: debounce((t, e, v) => { v.f.q = t.value; v.page = 0; v.render(); }, 180),
    folderF: debounce((t, e, v) => { v.f.folder = t.value.trim(); v.page = 0; v.render(); }, 250),
    filter(t, e, v) { v.f[t.dataset.k] = t.value; v.page = 0; v.render(); },
    heldOnly(t, e, v) { v.f.held = !v.f.held; v.page = 0; v.render(); },
    st(t, e, v) { const s = t.dataset.s; if (!s) v.f.states.clear(); else if (v.f.states.has(s)) v.f.states.delete(s); else v.f.states.add(s); v.page = 0; v.render(); },
    sort(t, e, v) { const k = t.dataset.key; v.sort = { key: k, dir: v.sort.key === k ? -v.sort.dir : 1 }; v.render(); },
    page(t, e, v) { v.page = +t.dataset.page; v.render(); window.scrollTo(0, 0); },
    chk(t, e, v) { e.stopPropagation(); if (t.checked) v.checked.add(t.dataset.moref); else v.checked.delete(t.dataset.moref); v.render(); },
    chkPage(t, e, v) { v.rows.slice(v.page * PAGE, (v.page + 1) * PAGE).forEach((x) => (t.checked ? v.checked.add(x.moref) : v.checked.delete(x.moref))); v.render(); },
    bClear(t, e, v) { v.checked.clear(); v.render(); },
    async bRetry(t, e, v) { if (await doRetry(checkedVms(v))) { v.checked.clear(); v.refresh(); } },
    async bSkip(t, e, v) { await doSkip(Array.from(v.checked)); v.refresh(); },
    async bUnskip(t, e, v) { await doSkip(Array.from(v.checked), true); v.refresh(); },
    async bWave(t, e, v) { if (await doMoveWave(Array.from(v.checked))) { v.checked.clear(); v.refresh(); } },
    bRollback: (t, e, v) => doRollback({ morefs: Array.from(v.checked) }),
    bVerify: (t, e, v) => startJob('verify', { morefs: checkedVms(v).filter((x) => x.state === 'committed').map((x) => x.moref) }),
    bAbandon: (t, e, v) => doAbandon({ morefs: Array.from(v.checked) }),
  },
});
const checkedVms = (v) => Array.from(v.checked).map((m) => v.byMoref.get(m)).filter(Boolean);

// =================================================================== TRIAGE
VIEWS.triage = view({
  title: 'Triage', sub: 'Failures grouped by cause, with the likely fix', live: true,
  init(v) { v.open = v.open || new Set(); },
  async load(v) { v.d = await GET('/api/triage'); },
  paint(v) {
    const d = v.d;
    const total = d.groups.reduce((a, g) => a + g.count, 0);
    const nothing = !total && !d.stalled.length && !d.stalled_rollback.length && !d.rolled_back.length && !d.cleanup.length && !d.awaiting_commit.length;
    if (nothing) return emptyState('check', 'Nothing needs attention', 'No failed, stalled or rolled-back VMs. Failures show up here grouped by cause as soon as they happen.');
    return html`
      <div class="kpis">${kpi('Failed VMs', total, plural(d.groups.length, 'distinct cause'), null, 'var(--s-failed)')}
        ${kpi('Stalled', d.stalled.length, 'batch timed out', null, 'var(--warn)')}
        ${kpi('Rolled back', d.rolled_back.length, 'back in vCenter, retryable', null, 'var(--s-rolled_back)')}
        ${kpi('Awaiting commit', d.awaiting_commit.length, '', d.awaiting_commit.length ? 'execute' : null, 'var(--s-awaiting_commit)')}</div>
      <div class="stack mt">
        ${d.groups.map((g, i) => issueCard(v, g, i))}
        ${d.stalled_rollback.length ? html`<div class="card issue warn"><div class="card-h"><h3>Rollback unconfirmed for a while ${tip('rolling_back')}</h3><span class="tag warn">${plural(d.stalled_rollback.length, 'VM')}</span></div>
          <div class="card-b"><p class="muted small" style="margin-top:0">Still reverting past rollback_timeout_minutes with no failed step reported yet. The operator may still resolve it on its own -- refresh to check. If a step then shows FAILED, it moves above with Release stuck rollback offered.</p>${vmChips(d.stalled_rollback, 30)}</div>
          <div class="card-f"><button class="btn" data-act="refreshCluster">${icon('refresh')} Refresh from cluster</button></div></div>` : ''}
        ${d.stalled.length ? html`<div class="card issue warn"><div class="card-h"><h3>Stalled in a timed-out batch ${tip('stalled')}</h3><span class="tag warn">${plural(d.stalled.length, 'VM')}</span></div>
          <div class="card-b"><p class="muted small" style="margin-top:0">The operator never reported a result within batch_timeout_minutes, so nobody is polling these. Refresh to pick up a late result; if they stay stuck, roll the batch back.</p>${vmChips(d.stalled, 30)}</div>
          <div class="card-f"><button class="btn" data-act="refreshCluster">${icon('refresh')} Refresh from cluster</button>
            <button class="btn danger-ghost" data-act="rbList" data-list="stalled">${icon('rollback')} Roll back</button></div></div>` : ''}
        ${d.rolled_back.length ? html`<div class="card issue info"><div class="card-h"><h3>Handed back to vCenter ${tip('rollback')}</h3><span class="tag info">${plural(d.rolled_back.length, 'VM')}</span></div>
          <div class="card-b"><p class="muted small" style="margin-top:0">Ownership is back with vCenter. Once the cause is fixed, requeue them and precheck again.</p>${vmChips(d.rolled_back, 30)}</div>
          <div class="card-f"><button class="btn primary" data-act="retryList" data-list="rolled_back">${icon('refresh')} Retry ${n(d.rolled_back.length)}</button></div></div>` : ''}
        ${d.cleanup.length ? html`<div class="card issue info"><div class="card-h"><h3>Batch objects left on the cluster ${tip('cleanup')}</h3><span class="tag">${plural(d.cleanup.length, 'batch', 'batches')}</span></div>
          <div class="card-b"><p class="muted small" style="margin-top:0">Confirmed rollbacks and finished prechecks, safe to delete. A precheck batch holds a storage reservation for each of its VMs until it is deleted, and can use up the namespace's quota.</p>
            <div class="vmlist">${d.cleanup.map((b) => html`<a data-act="batch" data-ns="${b.namespace}" data-name="${b.name}">${b.name}</a>`)}</div></div>
          <div class="card-f"><button class="btn" data-act="cleanup">${icon('trash')} Delete ${n(d.cleanup.length)}</button></div></div>` : ''}
      </div>`;
  },
  act: {
    expand(t, e, v) { const k = t.dataset.key; if (v.open.has(k)) v.open.delete(k); else v.open.add(k); v.render(); },
    async gRetry(t, e, v) { if (await doRetry(v.d.groups[+t.dataset.i].vms)) v.refresh(); },
    async gSkip(t, e, v) { await doSkip(v.d.groups[+t.dataset.i].vms.map((x) => x.moref)); v.refresh(); },
    gRollback: (t, e, v) => doRollback({ morefs: v.d.groups[+t.dataset.i].vms.map((x) => x.moref) }),
    gAbandon: (t, e, v) => doAbandon({ morefs: v.d.groups[+t.dataset.i].vms.map((x) => x.moref) }),
    gReleaseRollback: (t, e, v) => doReleaseRollback({ morefs: v.d.groups[+t.dataset.i].vms.map((x) => x.moref) }),
    gQueue: (t, e, v) => { const g = v.d.groups[+t.dataset.i]; go('queue', 'state=' + Object.keys(g.stages).map((s) => (s === 'precheck' ? 'precheck_failed' : 'failed')).join(',')); },
    async retryList(t, e, v) { if (await doRetry(v.d[t.dataset.list])) v.refresh(); },
    rbList: (t, e, v) => doRollback({ morefs: v.d[t.dataset.list].map((x) => x.moref) }),
    refreshCluster: () => startJob('refresh', {}),
    cleanup: (t, e, v) => doCleanup(v.d.cleanup),
  },
});
function vmChips(vms, max) {
  return html`<div class="vmlist">${vms.slice(0, max).map((x) => html`<a data-act="vm" data-moref="${x.moref}" title="${x.moref} · wave ${x.wave}">${x.vm_name}</a>`)}
    ${vms.length > max ? html`<span class="small muted">and ${n(vms.length - max)} more</span>` : ''}</div>`;
}
function issueCard(v, g, i) {
  const is = g.issue;
  const open = v.open.has(g.key);
  const acts = new Set(is ? is.actions : ['retry']);
  const hasImport = !!g.stages.import;
  const precheckOnly = !hasImport;
  const isStuckRollback = is && is.id === 'rollback_cns_unregister';
  return html`<div class="card issue ${is && (is.id === 'rollback' || isStuckRollback) ? '' : precheckOnly ? 'warn' : ''}">
    <div class="card-h"><div class="count ${precheckOnly ? 'warn-text' : 'bad-text'}">${n(g.count)}</div>
      <div class="grow"><h3>${is ? is.title : 'Unrecognised failure'}</h3>
        <div class="row wrap tiny">${Object.entries(g.stages).map(([s, c]) => html`<span class="tag ${s === 'import' ? 'bad' : 'warn'}">${c} at ${s}</span>`)}</div></div>
      <button class="btn sm ghost" data-act="expand" data-key="${g.key}">${open ? 'Hide' : 'Show'} VMs</button></div>
    <div class="card-b stack" style="gap:10px">
      <div class="msgbox">${g.message || '(the operator gave no message)'}</div>
      ${is ? html`<div class="small"><b>What to do:</b> ${is.advice}</div>` : html`<div class="small muted">No known pattern matches this message. Open a VM for its full history, and check the batch on the cluster.</div>`}
      ${open ? html`<table class="t compact" style="border:1px solid var(--line);border-radius:8px"><thead><tr><th>VM</th><th>State</th><th>Wave</th><th>Namespace</th><th>Batch</th><th>Att.</th></tr></thead><tbody>
        ${g.vms.map((x) => html`<tr class="click" data-act="vm" data-moref="${x.moref}"><td><span class="vm-name">${x.vm_name}<small>${x.moref}</small></span></td><td>${pill(x.state)}</td>
          <td>${x.wave}</td><td class="mono small">${x.namespace}</td><td class="mono tiny">${x.batch_name || x.precheck_batch || ''}</td><td>${x.attempts}</td></tr>`)}</tbody></table>` : vmChips(g.vms, 14)}
    </div>
    <div class="card-f">
      ${acts.has('retry') || !is ? html`<button class="btn primary sm" data-act="gRetry" data-i="${i}">${icon('refresh')} Retry ${n(g.count)}</button>` : ''}
      ${acts.has('skip') ? html`<button class="btn sm" data-act="gSkip" data-i="${i}">${icon('skip')} Skip</button>` : ''}
      ${acts.has('abandon') ? html`<button class="btn sm" data-act="gAbandon" data-i="${i}">${icon('trash')} Abandon batches</button>` : ''}
      <button class="btn sm ghost" data-act="gQueue" data-i="${i}">Open in queue</button>
      <span class="grow"></span>
      ${acts.has('release_rollback') ? html`<button class="btn sm danger-ghost" data-act="gReleaseRollback" data-i="${i}">${icon('trash')} Release stuck rollback</button>` : ''}
      ${hasImport && !isStuckRollback ? html`<button class="btn sm danger-ghost" data-act="gRollback" data-i="${i}">${icon('rollback')} Roll back to vCenter</button>` : ''}
    </div></div>`;
}

// ================================================================== BATCHES
VIEWS.batches = view({
  title: 'Batches', sub: 'ImportOperationBatch objects this campaign created', live: true,
  init(v) { v.f = { stage: '', states: new Set(), q: '', showDeleted: false }; v.page = 0; v.sort = { key: 'created_at', dir: -1 }; },
  async load(v) { v.d = await GET('/api/batches'); },
  paint(v) {
    const all = v.d.batches;
    if (!all.length) return emptyState('batches', 'No batches yet', 'Batches are created when you precheck or import. Every batch holds VMs from one namespace, wave and folder.');
    const f = v.f, q = f.q.trim().toLowerCase();
    // Cleaned-up batches (finished prechecks, finished waves) are no longer on the cluster: hidden unless asked for.
    const deleted = all.filter((b) => b.state === 'deleted').length;
    const base = all.filter((b) => (f.showDeleted || f.states.has('deleted') || b.state !== 'deleted') &&
      (!f.stage || b.stage === f.stage) && (!q || (b.name + ' ' + b.namespace + ' ' + (b.message || '')).toLowerCase().includes(q)));
    const counts = countBy(base, 'state');
    const rows = sortRows(base.filter((b) => !f.states.size || f.states.has(b.state)), v.sort.key, v.sort.dir);
    const pageRows = rows.slice(v.page * PAGE, (v.page + 1) * PAGE);
    return html`<div class="card">
      <div class="toolbar"><div class="search">${icon('search')}<input class="input" id="b-q" placeholder="Search batch, namespace, message…" value="${f.q}" data-input="q"></div>
        <div class="seg">${[['', 'All'], ['precheck', 'Precheck'], ['import', 'Import']].map(([k, l]) => html`<button class="${f.stage === k ? 'on' : ''}" data-act="stage" data-k="${k}">${l}</button>`)}</div>
        ${deleted ? html`<label class="check small" title="Finished prechecks and finished waves, deleted from the cluster. Their results stay on each VM."><input type="checkbox" id="b-showdel" data-change="showDel" ${attr(f.showDeleted, 'checked')}> Show cleaned up (${n(deleted)})</label>` : ''}
        <div class="chips">${Object.entries(counts).map(([s, c]) => html`<span class="chip ${f.states.has(s) ? 'on' : ''}" data-act="st" data-s="${s}">${s.replace(/_/g, ' ')} <span class="n">${n(c)}</span></span>`)}</div></div>
      <div class="table-wrap"><table class="t"><thead><tr>${th(v, 'name', 'Batch')}${th(v, 'namespace', 'Namespace')}${th(v, 'stage', 'Stage')}${th(v, 'wave', 'Wave')}${th(v, 'state', 'State')}
        <th style="width:150px">Members</th>${th(v, 'applied_at', 'Applied')}${th(v, 'finished_at', 'Finished')}${th(v, 'message', 'Message')}</tr></thead>
        <tbody>${pageRows.map((b) => html`<tr class="click" data-act="batch" data-ns="${b.namespace}" data-name="${b.name}">
          <td class="mono small">${b.name}</td><td class="mono small">${b.namespace}</td><td><span class="tag">${b.stage}</span></td><td class="num">${b.wave}</td><td>${batchTag(b.state)}</td>
          <td>${segbar(b.members, 0)}<div class="tiny muted">${plural(b.vm_count, 'VM')}</div></td>
          <td class="small muted nowrap">${fmtTime(b.applied_at)}</td><td class="small muted nowrap">${fmtTime(b.finished_at)}</td><td class="msg"><div title="${b.message || ''}">${b.message || ''}</div></td></tr>`)}</tbody></table></div>
      ${pager(rows.length, v.page, PAGE)}</div>`;
  },
  act: {
    q: debounce((t, e, v) => { v.f.q = t.value; v.page = 0; v.render(); }, 180),
    stage(t, e, v) { v.f.stage = t.dataset.k; v.page = 0; v.render(); },
    showDel(t, e, v) { v.f.showDeleted = t.checked; v.page = 0; v.render(); },
    st(t, e, v) { const s = t.dataset.s; if (v.f.states.has(s)) v.f.states.delete(s); else v.f.states.add(s); v.page = 0; v.render(); },
    sort(t, e, v) { const k = t.dataset.key; v.sort = { key: k, dir: v.sort.key === k ? -v.sort.dir : 1 }; v.render(); },
    page(t, e, v) { v.page = +t.dataset.page; v.render(); },
  },
});

// ===================================================================== PANE
// The Activity pane: a column of the page, right of the stage you are working on, never a
// floating window. It merges what used to be the log dock and the Activity page:
//   Log       the followed job's live log (job picker, filter, problems only, Stop)
//   Timeline  a verdict with the signals behind it (service.activity_now), everything that led
//             here as one stream -- jobs, events, state changes by batch -- and the exports
// It collapses to a thin rail (state kept per browser); a new job never opens a collapsed pane.
// `#/activity` is kept for old links: it opens the pane and stays on the page you were on.
const TL_KINDS = [['all', 'All'], ['problems', 'Problems'], ['job', 'Jobs'], ['change', 'State changes'], ['event', 'Events']];
const PA = { d: null, err: null, kind: 'all', q: '', open: new Set(), scope: null, jobId: null, loading: false, loadedAt: 0, sig: '' };

VIEWS.activity = { title: 'Activity & logs', act: {}, enter: async () => {} };   // route() intercepts it (parseHash needs it to exist)

async function paneLoad() {
  if (PA.loading) { PA.again = true; return; }   // a request arrived mid-load (a scope click): load once more after
  PA.loading = true;
  try { PA.d = await GET('/api/activity?' + qs({ job: PA.jobId || '', scope: PA.scope || '' })); PA.err = null; PA.loadedAt = Date.now(); }
  catch (e) { PA.err = e; PA.loadedAt = Date.now(); }
  finally { PA.loading = false; }
  if (!D.id && PA.d && PA.d.jobs.length) followJob(PA.d.jobs[0].id, false);   // a fresh page: show the latest job's log
  renderPane(false);
  if (PA.again) { PA.again = false; paneLoad(); }
}
function paneRefresh() { if (PN.open) paneLoad(); }
function paneOnPulse(p) {
  if (!PN.open) return;
  const sig = JSON.stringify([p.counts, p.live_batches, p.job && p.job.id]);
  const age = Date.now() - PA.loadedAt;
  if (PN.tab === 'timeline' && (((sig !== PA.sig || p.job) && age > 2500) || age > 15000)) paneLoad();
  PA.sig = sig;
}
function paneSet(open, tab) {
  PN.open = open;
  if (tab) PN.tab = tab;
  savePane();
  renderNav();
  renderPane(true);
  if (open) paneLoad();
}
function paneToggle() { paneSet(!PN.open); }
function paneShowJob(id) { followJob(id, false); paneSet(true, 'log'); }
function paneOpen(tab, params) {
  params = params || {};
  if (params.scope) PA.scope = params.scope;
  if (params.job) { PA.jobId = params.job; followJob(params.job, false); }
  paneSet(true, tab === 'log' ? 'log' : 'timeline');
}

const LVL_ICON = { ok: 'check', info: 'info', warn: 'triage', bad: 'x' };
const paneVisible = (lines) => D.errOnly ? lines.filter(([, , t]) => ['bad', 'warn'].includes(lineClass(t))) : lines;

function paneHead() {
  const running = D.job && D.job.status === 'running';
  const probs = PA.d ? PA.d.timeline.filter((e) => e.level === 'bad' || e.level === 'warn').length : 0;
  return html`<div class="tabs pane-tabs" role="tablist">
      <button type="button" role="tab" class="${PN.tab === 'log' ? 'on' : ''}" data-act="paneTab" data-k="log" aria-selected="${PN.tab === 'log' ? 'true' : 'false'}">Log${running ? html` <span class="spinner"></span>` : ''}</button>
      <button type="button" role="tab" class="${PN.tab === 'timeline' ? 'on' : ''}" data-act="paneTab" data-k="timeline" aria-selected="${PN.tab === 'timeline' ? 'true' : 'false'}">Timeline${probs ? html` <span class="n bad-text">${n(probs)}</span>` : ''}</button></div>
    <span class="grow"></span>
    <button type="button" class="btn ghost sm" data-act="paneWide" title="${PN.wide ? 'Back to the narrow pane' : 'Make the pane wider'}">${PN.wide ? 'Narrower' : 'Wider'}</button>
    <button type="button" class="btn ghost icon sm" data-act="togglePane" aria-label="Collapse the Activity pane" title="Collapse (it stays on the rail)">${icon('chevron')}</button>`;
}
function paneRail() {
  const j = D.job;
  return html`<button type="button" class="rail" data-act="togglePane" aria-label="Open the Activity pane" title="Open the Activity pane${j ? ' · ' + j.title + ' ' + jobWord(j) : ''}">
      <span class="rail-ic">${icon('left')}</span>
      ${j ? statusIcon(j.status) : html`<span class="status-ic">${icon('activity')}</span>`}
      <span class="rail-t">Activity &amp; logs</span></button>`;
}
function paneJobStrip() {
  const j = D.job;
  const prog = j && j.progress;
  return html`<div class="pj-top">${statusIcon(j ? j.status : 'running')}
      <span class="t" title="${j ? j.title : ''}">${j ? j.title : 'Starting…'}</span>
      ${j && j.stoppable ? html`<button class="btn xs danger-ghost" data-act="stopJob" data-id="${j.id}" ${attr(j.stop_requested, 'disabled')}>${icon('stop')} ${j.stop_requested ? 'Stopping…' : 'Stop'}</button>` : ''}</div>
    <div class="pj-meta">${j ? html`<span>${jobWord(j)} · ${fmtDur(elapsed(j))}</span><span>${n(j.lines)} lines · started ${fmtTime(j.started_at)}</span>` : ''}</div>
    ${j && j.status === 'running'
      ? (prog ? html`<div class="pj-prog"><div class="progress"><span style="width:${pct(prog.done, prog.total)}"></span></div><span class="small muted">${n(prog.done)}/${n(prog.total)} ${prog.label}</span></div>`
        : html`<div class="progress indet"><span></span></div>`) : ''}
    ${j && j.error ? html`<div class="pj-err bad-text small">${j.error}</div>` : ''}`;
}
function paneJobSelect() {
  const jobs = PA.d ? PA.d.jobs.slice() : [];
  if (D.job && !jobs.some((x) => x.id === D.job.id)) jobs.unshift(D.job);
  if (!jobs.length) return '';
  return html`<select class="select sm" id="pane-jobsel" data-change="paneJob" aria-label="Job log to show">${jobs.map((x) => html`<option value="${x.id}" ${attr(x.id === D.id, 'selected')}>${fmtTime(x.started_at)} · ${x.title} · ${jobWord(x)}</option>`)}</select>`;
}
function paneLogTab() {
  if (!D.id) {
    return html`<div class="pane-empty">${emptyState('terminal', 'No job yet', 'Every discovery, preflight, precheck, import and rollback started from the console is logged here, and kept under <workdir>/jobs.')}
      <div class="pane-sel" id="pane-sel">${paneJobSelect()}</div></div>`;
  }
  const lines = paneVisible(D.lines);
  return html`<div class="pj" id="pane-job">${paneJobStrip()}</div>
    <div class="pj-tools"><div class="pane-sel" id="pane-sel">${paneJobSelect()}</div>
      <div class="search grow">${icon('search')}<input class="input sm" id="pane-filter" placeholder="Filter lines" value="${D.filter}" data-input="paneFilter"></div>
      <label class="check small"><input type="checkbox" data-change="paneErrOnly" ${attr(D.errOnly, 'checked')}> Problems only</label>
      <span class="small muted" id="pane-count">${plural(lines.length, 'line')}</span></div>
    <div class="log" id="pane-log">${logLines(lines, D.filter)}</div>`;
}
function paneTimelineTab() {
  const v = PA;
  if (!v.d) return v.err ? errorBox(v.err) : html`<div class="boot">Loading…</div>`;
  const d = v.d;
  return html`${nowPanel(v)}${timelineCard(v)}
    <div class="act-exports"><span class="lbl">Exports</span>
      ${[['tracker.csv', 'One row per VM: source facts, target, batches and timings'], ['transitions.csv', 'Every state change of every VM'],
        ['ledger.jsonl', 'The append-only ledger, for a SIEM or a change record'], ['report.html', 'A standalone progress report']]
        .map(([f, hint]) => html`<a class="btn xs ghost" href="${exportUrl(f)}" download="${f}" title="${hint}">${icon('download')} ${f}</a>`)}
      <span class="tiny faint mono ellipsis" title="${d.ledger_path}">ledger: ${d.ledger_path}</span></div>`;
}

// full: rebuild the structure; otherwise a poll or a data refresh: touch only what changed.
function renderPane(full, fresh) {
  const root = $('#pane');
  if (!root || S.gated) return;
  const running = !!(D.job && D.job.status === 'running');
  root.classList.toggle('collapsed', !PN.open);
  root.classList.toggle('wide', PN.open && PN.wide);
  root.classList.toggle('live', running);
  // Only when the layout state changes (this runs on every log poll, and reading a width forces a layout):
  // the topbar compacts while the pane takes room, and toasts sit left of it rather than over its tabs.
  const lay = (PN.open ? (PN.wide ? 'wide' : 'open') : 'rail') + '|' + window.innerWidth;
  if (renderPane.lay !== lay) {
    renderPane.lay = lay;
    document.body.dataset.pane = lay.split('|')[0];
    document.documentElement.style.setProperty('--pane-w', getComputedStyle(root).position === 'sticky' ? root.offsetWidth + 'px' : '0px');
  }
  if (!PN.open) {
    if (root.dataset.mode !== 'rail' || full) { root.dataset.mode = 'rail'; root.innerHTML = fmt(paneRail()); root.__markup = null; }
    else mount(root, paneRail());
    return;
  }
  if (root.dataset.mode !== 'open') {
    root.dataset.mode = 'open';
    root.innerHTML = '<div class="pane-h" id="pane-head"></div><div class="pane-b" id="pane-body"></div>';
    full = true;
  }
  mount($('#pane-head'), paneHead());
  const body = $('#pane-body');
  if (PN.tab === 'log') {
    const log = $('#pane-log');
    if (full || !log || body.dataset.tab !== 'log') {
      body.dataset.tab = 'log';
      body.innerHTML = fmt(paneLogTab());
      body.__markup = null;
      const l = $('#pane-log');
      if (l) l.scrollTop = l.scrollHeight;
      return;
    }
    mount($('#pane-job'), paneJobStrip());
    mount($('#pane-sel'), paneJobSelect());
    if (fresh && fresh.length) {
      const vis = paneVisible(fresh);
      const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
      if (vis.length) log.insertAdjacentHTML('beforeend', fmt(logLines(vis, D.filter)));
      if (atBottom) log.scrollTop = log.scrollHeight;
      const c = $('#pane-count');
      if (c) c.textContent = plural(paneVisible(D.lines).length, 'line');
    }
    return;
  }
  if (body.dataset.tab !== 'timeline') { body.dataset.tab = 'timeline'; body.innerHTML = ''; body.__markup = null; }
  mount(body, paneTimelineTab());
}

Object.assign(GLOBAL_ACT, {
  paneTab(t) { PN.tab = t.dataset.k === 'timeline' ? 'timeline' : 'log'; savePane(); renderPane(true); if (PN.tab === 'timeline') paneLoad(); },
  paneWide() { PN.wide = !PN.wide; savePane(); renderPane(true); },
  paneJob(t) { if (t.value) followJob(t.value, true); },
  paneFilter: debounce((t) => { D.filter = t.value; const log = $('#pane-log'); if (log) { mount(log, logLines(paneVisible(D.lines), D.filter)); log.scrollTop = log.scrollHeight; } }, 150),
  paneErrOnly(t) { D.errOnly = t.checked; renderPane(true); },
  panePick(t) { PA.jobId = t.dataset.id || null; PA.scope = null; followJob(PA.jobId, true); paneLoad(); },
  paneScope(t) { PA.scope = t.dataset.k; paneLoad(); },
  paneKind(t) { PA.kind = t.dataset.k; renderPane(false); },
  paneQ: debounce((t) => { PA.q = t.value; renderPane(false); }, 150),
  paneRow(t) { const k = t.dataset.k; if (PA.open.has(k)) PA.open.delete(k); else PA.open.add(k); renderPane(false); },
  paneWatch: () => startJob('watch', {}),
});

function nowPanel(v) {
  const now = v.d.now, vd = now.verdict;
  const job = v.d.active ? v.d.jobs.find((j) => j.id === v.d.active) : null;
  return html`<div class="card now-card lvl-${vd.level} mb" id="act-now">
    <div class="now-h"><span class="now-ic">${vd.level === 'busy' ? html`<span class="spinner"></span>` : icon(LVL_ICON[vd.level] || 'info')}</span>
      <div class="grow"><h2>${vd.title}</h2>${vd.detail ? html`<div class="sub">${vd.detail}</div>` : ''}</div>
      ${job ? html`<div class="now-job"><div class="small"><b>${fmtDur(elapsed(job))}</b> running${job.progress ? html` · ${n(job.progress.done)} / ${n(job.progress.total)} ${job.progress.label}` : ''}</div>
        <div class="tiny muted ellipsis">last line ${job.last_log_at ? fmtAgo(job.last_log_at) : '—'}: <span class="mono">${(job.last_line || '').slice(0, 140)}</span></div></div>` : ''}</div>
    ${now.signals.length ? html`<div class="signals">${now.signals.map((s) => html`<div class="signal lvl-${s.level}" data-key="${s.key}">
        <span class="sig-dot"></span><div class="grow"><b>${s.title}</b>${s.detail ? html`<div class="small muted">${s.detail}</div>` : ''}</div>${sigAction(s.action)}</div>`)}</div>` : ''}
    ${now.batches.length ? html`<div class="now-batches"><div class="section-title">On the cluster ${tip('batch_age')}</div>
      <div class="table-wrap"><table class="t compact"><tbody>${now.batches.map((b) => html`<tr class="click" data-act="batch" data-ns="${b.namespace}" data-name="${b.name}">
        <td class="mono small">${b.name}<div class="tiny faint">${b.stage} · wave ${b.wave} · ${plural(b.in_flight, 'VM')} in flight</div></td>
        <td style="width:150px">${ageBar(b)}</td>
        <td class="msg">${b.issue ? html`<span class="tag bad">${b.issue.title}</span> ` : ''}<div>${b.message || html`<span class="faint">no reason reported yet</span>`}</div></td></tr>`)}</tbody></table></div></div>` : ''}
  </div>`;
}
function ageBar(b) {
  if (b.age_s === null || b.age_s === undefined) return html`<span class="tiny faint">age unknown</span>`;
  const pc = Math.min(100, Math.round(100 * b.age_s / b.timeout_s));
  return html`<div class="agebar ${pc >= 100 ? 'bad' : pc >= 50 ? 'warn' : ''}"><span style="width:${pc}%"></span></div><div class="tiny muted">${fmtDur(b.age_s)} of ${fmtDur(b.timeout_s)}</div>`;
}
function sigAction(a) {
  if (!a) return '';
  if (a.go) return html`<button class="btn xs" data-act="go" data-to="${a.go}">${a.label}</button>`;
  if (a.batch) return html`<button class="btn xs" data-act="batch" data-ns="${a.ns}" data-name="${a.batch}">${a.label}</button>`;
  if (a.job) return html`<button class="btn xs" data-act="panePick" data-id="${a.job}">${a.label}</button>`;
  if (a.act) return html`<button class="btn xs primary" data-act="${a.act === 'watch' ? 'paneWatch' : a.act}">${a.label}</button>`;
  return '';
}

function tlMatch(e, kind) { return kind === 'all' || (kind === 'problems' ? e.level === 'bad' || e.level === 'warn' : e.kind === kind); }
function timelineCard(v) {
  const d = v.d, q = v.q.toLowerCase();
  const text = (e) => [e.title, e.message, e.batch, e.moref, e.actor, e.from, e.to, ...(e.vms || []).map((x) => x.name + ' ' + x.moref)].join(' ').toLowerCase();
  const rows = d.timeline.filter((e) => tlMatch(e, v.kind) && (!q || text(e).includes(q)));
  const count = (k) => d.timeline.filter((e) => tlMatch(e, k)).length;
  const picked = d.job ? d.jobs.find((j) => j.id === d.job) : null;
  const scopes = [['job', 'This job', !picked], ['day', 'Last 24 h'], ['all', 'Everything']];
  return html`<div class="card tl-card"><div class="card-h"><h3>Timeline</h3>
      <span class="sub">${d.scope === 'job' && picked ? picked.title : d.scope === 'day' ? 'last 24 hours' : 'everything'} · newest first</span>
      <div class="tools"><div class="seg">${scopes.map(([k, l, off]) => html`<button class="${d.scope === k ? 'on' : ''}" data-act="paneScope" data-k="${k}" ${attr(!!off, 'disabled')}>${l}</button>`)}</div></div></div>
    <div class="toolbar"><div class="chips">${TL_KINDS.map(([k, l]) => html`<span class="chip ${v.kind === k ? 'on' : ''}" data-act="paneKind" data-k="${k}">${l} <span class="n">${n(count(k))}</span></span>`)}</div>
      <div class="search grow">${icon('search')}<input class="input sm" id="tl-q" placeholder="Search VMs, batches, messages" value="${v.q}" data-input="paneQ"></div></div>
    <div class="act-tl" id="act-tl" data-scroll="acttl">${rows.length ? rows.map((e) => tlRow(v, e))
      : html`<div class="card-b small muted">Nothing ${v.kind === 'all' ? '' : 'of this kind '}in this window.${d.scope !== 'all' ? ' Widen it with Everything.' : ''}</div>`}</div>
    ${d.timeline.length >= 300 ? html`<div class="card-f tiny faint">The newest 300 entries. Pick a job to narrow the window.</div>` : ''}</div>`;
}
function tlLinks(parts) { return parts.filter(Boolean).map((x, i) => html`${i ? ' · ' : ''}${x}`); }
function tlRow(v, e) {
  const when = html`<span class="tl-ts" title="${fmtTime(e.ts, true)}">${fmtTime(e.ts)}</span>`;
  if (e.kind === 'change') {
    const first = e.vms[0] || {};
    const k = 'c|' + e.ts + '|' + (e.batch || '') + '|' + e.to + '|' + first.moref;
    const open = v.open.has(k);
    return html`<div class="tl-row lvl-${e.level}">${when}<span class="tl-ic">${icon('arrow')}</span>
      <div class="grow"><div class="tl-t">${e.count === 1 ? html`<a data-act="vm" data-moref="${first.moref}">${first.name || first.moref}</a>`
        : html`<a data-act="paneRow" data-k="${k}">${plural(e.count, 'VM')} ${open ? '▴' : '▾'}</a>`}
        <span class="faint">${e.from ? label(e.from) : 'queued'} →</span> <b>${label(e.to)}</b></div>
        <div class="tl-m">${tlLinks([e.stage, e.batch ? html`<a class="mono" data-act="batch" data-ns="${e.ns || ''}" data-name="${e.batch}">${e.batch}</a>` : '',
          e.actor && e.actor !== 'owner' ? e.actor : ''])}</div>
        ${e.message ? html`<div class="tl-msg">${e.message}${e.mixed ? html` <span class="faint">(differs per VM)</span>` : ''}</div>` : ''}
        ${open ? html`<div class="tl-vms">${e.vms.map((x) => html`<a data-act="vm" data-moref="${x.moref}">${x.name || x.moref}</a>`)}${e.count > e.vms.length ? html`<span class="faint">+${n(e.count - e.vms.length)} more</span>` : ''}</div>` : ''}</div></div>`;
  }
  if (e.kind === 'event') {
    return html`<div class="tl-row lvl-${e.level}">${when}<span class="tl-ic">${icon(LVL_ICON[e.level] || 'info')}</span>
      <div class="grow"><div class="tl-t">${e.title}</div>
        <div class="tl-m">${tlLinks([e.moref ? html`<a data-act="vm" data-moref="${e.moref}">${e.moref}</a>` : '',
          e.batch ? html`<a class="mono" data-act="batch" data-ns="${e.ns || ''}" data-name="${e.batch}">${e.batch}</a>` : '', e.actor && e.actor !== 'owner' ? e.actor : ''])}</div></div></div>`;
  }
  return html`<div class="tl-row tl-job lvl-${e.level} ${v.d.job === e.job ? 'on' : ''}" data-act="panePick" data-id="${e.job}" title="Show this job's log, and only what happened during it">
    ${when}<span class="tl-ic">${icon('terminal')}</span>
    <div class="grow"><div class="tl-t"><b>${e.title}</b></div>${e.detail ? html`<div class="tl-msg bad-text">${e.detail}</div>` : ''}</div><span class="tiny faint">log</span></div>`;
}

// ================================================================== LEGACY vCENTER (cross-vCenter vMotion)
// A legacy vSphere 8.0U1+ vCenter is a second source. Its VMs are discovered (Discover), selected
// (Select), given a landing spot, portgroups, namespace and wave (Map & Stage), moved (Execute, before
// precheck), then join the import queue in their wave; Validate shows the checks after each step.
// Same engine as the CLI's `migrate` (xvc.py). Shared by several stages, so every helper takes the
// view and keeps its state under v.x (data from /api/migrate) and v.xf (the connect form).
const MIG_TONE = { mig_pending: '', mig_migrating: 'info', mig_landed: 'warn', mig_verified: 'ok',
  mig_post_failed: 'bad', mig_failed: 'bad', mig_skipped: '' };
const MIG_LABEL = { mig_pending: 'to move', mig_migrating: 'moving', mig_landed: 'landed, unverified',
  mig_verified: 'moved', mig_post_failed: 'moved, checks failed', mig_failed: 'did not move', mig_skipped: 'skipped' };
const migTag = (r) => html`<span class="tag ${MIG_TONE[r.state] || ''}" data-tip="mig_state">${MIG_LABEL[r.state] || r.state}${r.state === 'mig_verified' && r.handed_off_at ? ' · queued' : ''}</span>`;
const jobBusy = () => !!(S.pulse && S.pulse.job);
const xOn = (v) => !!(v.x && v.x.source && v.x.source.server && v.x.pin && v.x.pin.server);

async function xLoad(v) {
  v.x = await GET('/api/migrate');
  const vc = S.info.vcenter || {}, c = v.x.creds;
  v.xf = v.xf || { source_server: c.source_server || '', source_user: c.source_user || '', source_password: '',
    target_server: (v.x.pin && v.x.pin.server) || vc.server || '', target_user: vc.user || '', target_password: '',
    locator_user: '', locator_password: '', insecure: false, thumbprint: '' };
  if (!v.xpgDirty) v.xpg = xPgRows(v.x);
  if (!v.xlDirty) v.xl = xLandingRows(v.x);
  return v.x;
}
// Passwords typed on Discover that a job may still need (the server keeps them in memory after a connect).
function xCredBody(v) {
  const f = v.xf || {};
  const b = { insecure: !!f.insecure };
  if (f.source_password) Object.assign(b, { source_server: f.source_server, source_user: f.source_user, source_password: f.source_password });
  if (f.target_password) Object.assign(b, { target_server: f.target_server, target_user: f.target_user, target_password: f.target_password });
  return b;
}
// Actions every stage's legacy section uses; merged into each view's own act{}.
const X_ACT = {
  xfield(t, e, v) { v.xf[t.dataset.k] = t.type === 'checkbox' ? t.checked : t.value; if (t.type === 'checkbox') v.render(); },
  xEdit(t, e, v) { v.xedit = !v.xedit; v.render(); },
  async xThumb(t, e, v) {
    if (!v.xf.target_server) { toast('Enter the VCF vCenter first', '', 'warn'); return; }
    v.xthumb = await POST('/api/migrate/thumbprint', { server: v.xf.target_server });
    v.render();
  },
  xAcceptThumb(t, e, v) { v.xf.thumbprint = v.xthumb.sha1; v.render(); },
  async xConnect(t, e, v) {
    const f = v.xf;
    if (!f.source_server || !f.source_user || !f.target_server || !f.target_user) { toast('Both vCenters and users are required', '', 'warn'); return; }
    if (!f.thumbprint) {
      toast('Pin the VCF vCenter certificate first', 'Press "Read the VCF certificate", compare it, then "It matches -- accept" (or paste the thumbprint into the field).', 'warn', 9000);
      const el = document.querySelector('[data-k="thumbprint"]'); if (el) el.focus();
      return;
    }
    const job = await startJob('migrate_connect', Object.assign({}, f, { accept_thumbprint: f.thumbprint }));
    if (job) { f.source_password = ''; f.target_password = ''; f.locator_password = ''; v.xedit = false; v.render(); }
  },
  async xInventory(t, e, v) { await startJob('migrate_inventory', xCredBody(v)); },
  async xTargets(t, e, v) { await startJob('migrate_targets', xCredBody(v)); },
  // Select
  xSrc(t, e, v) { v.src = t.dataset.k; v.render(); },
  xFilter(t, e, v) { v.xq = t.value; v.render(); },
  xFolder(t, e, v) { v.xfolder = t.dataset.f === '*' ? null : t.dataset.f; v.render(); },
  async xSel(t, e, v) {
    const vm = v.x.inventory.vms.find((x) => x.moref === t.dataset.moref);
    if (vm) vm.selected = t.checked ? 1 : 0;
    v.render();
    await POST('/api/migrate/select', { morefs: [t.dataset.moref], selected: t.checked });
    await xLoad(v); v.render(); pulseSoon();
  },
  async xSelMany(t, e, v) {
    const rows = xInvRows(v);
    if (!rows.length) return;
    rows.forEach((x) => { x.selected = t.checked ? 1 : 0; });
    v.render();
    await POST('/api/migrate/select', { morefs: rows.map((x) => x.moref), selected: t.checked });
    await xLoad(v); v.render(); pulseSoon();
  },
  async xSelFolder(t, e, v) {
    await POST('/api/migrate/select', { folders: [t.dataset.f], selected: t.checked });
    await xLoad(v); v.render(); pulseSoon();
  },
  // Map & Stage
  xpgEdit(t, e, v) {
    v.xpg[+t.dataset.i][t.dataset.k] = t.value; v.xpgDirty = true; v.render();
    if (v === VIEWS.stage) runPreview(v);
  },
  xpgAdd(t, e, v) { v.xpg.push({ source_portgroup: '', target_portgroup: '', target_switch: '' }); v.xpgDirty = true; v.render(); },
  xpgDel(t, e, v) { v.xpg.splice(+t.dataset.i, 1); v.xpgDirty = true; v.render(); },
  xlEdit(t, e, v) {
    const r = xlRow(v, t.dataset.f, true);
    r[t.dataset.k] = t.value;
    if (t.dataset.k === 'cluster') { r.pool = ''; r.host = ''; r.datastore = ''; }
    if (t.dataset.k === 'host') r.datastore = '';
    v.xlDirty = true; v.render();
    if (v === VIEWS.stage) runPreview(v);       // the legacy preview follows the landing map as it is edited
  },
  // a folder gets its own landing spot, starting from what it inherits; or goes back to inheriting
  xlMode(t, e, v) {
    xlRow(v, t.dataset.f, true).mode = t.dataset.k;
    v.xlDirty = true; v.render(); if (v === VIEWS.stage) runPreview(v);
  },
  xGoLanding() { const el = document.getElementById('sec-landing'); if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' }); },
  xlOwn(t, e, v) {
    const from = xlFor(v, t.dataset.f);
    v.xl.push(Object.assign({}, from ? from.row : XL_EMPTY, { source_folder: t.dataset.f }));
    v.xlDirty = true; v.render(); if (v === VIEWS.stage) runPreview(v);
  },
  xlDel(t, e, v) {
    v.xl = v.xl.filter((r) => r.source_folder !== t.dataset.f);
    v.xlDirty = true; v.render(); if (v === VIEWS.stage) runPreview(v);
  },
  // Execute / Validate
  async xWave(t, e, v) {
    v.xwave = t.dataset.w === 'all' ? null : +t.dataset.w;
    v.xest = await GET('/api/migrate/estimate' + (v.xwave ? '?wave=' + v.xwave : '')).catch(() => null);
    v.render();
  },
  async xCheck(t, e, v) { await startJob('migrate_check', Object.assign(xCredBody(v), { wave: v.xwave })); },
  async xDry(t, e, v) { await startJob('migrate_run', Object.assign(xCredBody(v), { wave: v.xwave, dry_run: true })); },
  async xMove(t, e, v) {
    const recs = xWaveRecs(v).filter((r) => r.state === 'mig_pending');
    if (!recs.length) { toast('Nothing to move', 'Only VMs still to move are moved; retry failed ones first.', 'warn'); return; }
    const clones = recs.filter((r) => (r.placement || {}).mode === 'clone').length;
    const ok = await modal({ title: 'Move ' + plural(recs.length, 'VM') + (v.xwave ? ' in ' + waveLabel(v.xwave) : '') + ' to the VCF vCenter?', ic: 'execute', confirm: 'Move them', danger: true, wide: true,
      body: html`<p>Each VM is checked again, then live-migrated off <b>${v.x.source.server}</b> onto <b>${v.x.pin.server}</b>: compute, storage and every network adapter change.
        At most <b>${v.x.settings.xvc_parallel}</b> at a time. A VM held back by a check does not move.</p>
        ${clones ? html`<div class="note warn"><b>${plural(clones, 'VM')} will be cloned:</b> each original is shut down (its guest, cleanly), copied with the same MACs,
          and kept powered off on the legacy vCenter. Its downtime lasts the copy. If a copy fails, the original is powered back on.</div>` : ''}
        <p>Moved VMs that pass their checks join the import queue in their wave, ready for precheck.</p>
        <p class="small muted">A move that fails leaves the VM on the legacy vCenter. Stop stops new moves and follows the running ones to the end; a move is never cancelled automatically.</p>` });
    if (ok) await startJob('migrate_run', Object.assign(xCredBody(v), { wave: v.xwave, confirm: true }));
  },
  async xReconcile(t, e, v) {
    const ok = await modal({ title: 'Settle unconfirmed moves?', ic: 'refresh', confirm: 'Reconcile',
      body: html`<p>For each VM shown as moving, the tool looks it up on both vCenters and records where it actually is. Nothing is moved or cancelled.</p>` });
    if (ok) await startJob('migrate_reconcile', Object.assign(xCredBody(v), { confirm: true }));
  },
  async xVerify(t, e, v) { await startJob('migrate_verify', xCredBody(v)); },
  async xRetry(t, e, v) {
    const ids = xWaveRecs(v).filter((r) => r.state === 'mig_failed').map((r) => r.id);
    if (!ids.length) return;
    const r = await POST('/api/migrate/retry', { ids });
    toast('To move again: ' + plural(r.changed, 'VM'), '', 'ok'); await v.refresh();
  },
  async xSkip(t, e, v) {
    const r = await POST('/api/migrate/skip', { ids: [+t.dataset.id] });
    toast(r.changed ? 'Skipped' : 'Not skipped', r.notes.join('; '), r.changed ? 'ok' : 'warn'); await v.refresh();
  },
};

// ---- Discover: the legacy vCenter
function xDiscoverCard(v) {
  const x = v.x, f = v.xf, src = x.source || {}, pin = x.pin || {}, c = x.creds;
  const on = xOn(v);
  if (on && !v.xedit) {
    const inv = Object.assign({}, x.inventory, { selected: xSelCount(v) });
    return html`<div class="card"><div class="card-h"><h3>Legacy vCenter ${tip('xvc_connect')}</h3><span class="sub">VMs here are moved to the VCF vCenter, then imported</span></div>
      <div class="card-b stack">
        <div class="kpis">${kpi('VMs', inv.vms.length, inv.read_at ? 'read ' + inv.read_at : 'not read yet')}${kpi('Selected to move', inv.selected, '')}
          ${kpi('vSphere', src.version || '?', 'API ' + (src.api_version || '?'))}</div>
        <div class="small muted">${src.server} → ${pin.server} · certificate pinned <code>${pin.thumbprint}</code> ${tip('xvc_thumbprint')}</div>
        ${c.source_in_memory || c.source_env ? '' : html`<div class="note warn">The legacy vCenter's password is not in memory (the console was restarted): use <i>Change</i> to enter it again.</div>`}
      </div>
      <div class="card-f"><button class="btn primary" data-act="xInventory" ${attr(jobBusy(), 'disabled')}>${icon('discover')} ${inv.vms.length ? 'Re-read legacy VMs' : 'Read legacy VMs'}</button>
        <button class="btn" data-act="xTargets" ${attr(jobBusy(), 'disabled')}>${icon('refresh')} Re-read VCF clusters &amp; datastores</button>
        <button class="btn ghost" data-act="xEdit">${icon('edit')} Change</button></div></div>`;
  }
  const t = v.xthumb;
  return html`<div class="card"><div class="card-h"><h3>Legacy vCenter <span class="muted small">optional</span> ${tip('xvc_connect')}</h3><span class="sub">only if some VMs still live on a vSphere 8.0 Update 1+ vCenter</span></div>
    <div class="card-b stack">
      <div class="form-grid">
        <label class="field"><span>Legacy server</span><input class="input" data-input="xfield" data-k="source_server" value="${f.source_server}" placeholder="old-vc.example.local" autocomplete="off"></label>
        <label class="field"><span>User</span><input class="input" data-input="xfield" data-k="source_user" value="${f.source_user}" placeholder="administrator@vsphere.local" autocomplete="off"></label>
        <label class="field"><span>Password</span><input class="input" type="password" data-input="xfield" data-k="source_password" value="${f.source_password}" placeholder="${c.source_env ? 'from VCFA_XVC_SOURCE_PASSWORD' : ''}" autocomplete="off"></label>
      </div>
      <div class="form-grid">
        <label class="field"><span>VCF vCenter (VMs land here)</span><input class="input" data-input="xfield" data-k="target_server" value="${f.target_server}" autocomplete="off"></label>
        <label class="field"><span>User</span><input class="input" data-input="xfield" data-k="target_user" value="${f.target_user}" autocomplete="off"></label>
        <label class="field"><span>Password</span><input class="input" type="password" data-input="xfield" data-k="target_password" value="${f.target_password}" placeholder="${c.target_env ? 'from VCFA_VC_PASSWORD' : ''}" autocomplete="off"></label>
      </div>
      <details class="opts" ${attr(f.locator_user || f.insecure, 'open')}><summary>Options</summary><div class="stack mt-s" style="gap:10px">
        <div class="form-grid">
          <label class="field"><span>Hand-over account ${tip('xvc_locator')}</span><input class="input" data-input="xfield" data-k="locator_user" value="${f.locator_user}" placeholder="default: the VCF user above" autocomplete="off"></label>
          <label class="field"><span>Its password</span><input class="input" type="password" data-input="xfield" data-k="locator_password" value="${f.locator_password}" autocomplete="off"></label>
        </div>
        <label class="check"><input type="checkbox" data-change="xfield" data-k="insecure" ${attr(f.insecure, 'checked')}> Skip TLS verification ${tip('insecure')}</label>
      </div></details>
      <div class="row wrap" style="gap:8px"><button class="btn sm" data-act="xThumb">${icon('key')} Read the VCF certificate</button>
        ${t && t.sha1 ? html`<span class="small">SHA-1 <code>${t.sha1}</code>${t.demo ? html` <span class="muted">(simulated vCenter)</span>` : ''}</span>
          <button class="btn sm primary" data-act="xAcceptThumb">It matches -- accept</button>` : ''}
        ${t && t.plain_http && !t.sha1 ? html`<span class="small muted">No certificate (plain HTTP): type the thumbprint to pin.</span>` : ''}</div>
      <label class="field"><span>Thumbprint to pin ${tip('xvc_thumbprint')}</span><input class="input mono" data-input="xfield" data-k="thumbprint" value="${f.thumbprint}" placeholder="AA:BB:..." autocomplete="off">
        <small>Compare it with the one vCenter shows (vSphere Client → Administration → Certificates). Passwords stay in this console's memory, never on disk.</small></label>
    </div>
    <div class="card-f"><button class="btn primary" data-act="xConnect" ${attr(jobBusy(), 'disabled')}>${icon('key')} Connect the legacy vCenter</button>
      ${on ? html`<button class="btn ghost" data-act="xEdit">Cancel</button>` : ''}</div></div>`;
}

// ---- Select: legacy VMs to move
// The selected count is always derived from the VMs themselves: one source of truth for the tile, the header,
// the Next bar and the folder chips (a separate server total went stale while ticking boxes).
const xSelCount = (v) => (v.x && v.x.inventory ? v.x.inventory.vms.filter((x) => x.selected).length : 0);
function xInvRows(v) {
  const q = (v.xq || '').toLowerCase();
  return v.x.inventory.vms.filter((x) => (v.xfolder == null || inFolder(x.folder || '', v.xfolder))
    && (!q || x.name.toLowerCase().includes(q) || (x.folder || '').toLowerCase().includes(q)));
}
function xSourceSwitch(v) {
  if (!v.x) return '';
  const on = xOn(v);
  const inv = on ? Object.assign({}, v.x.inventory, { selected: xSelCount(v) }) : { vms: [], selected: 0 };
  const vcfSel = (v.vms || []).filter((x) => x.selected).length;
  const tile = (k, ic, title, sub, total, sel) => html`<button type="button" class="${(v.src === 'legacy') === (k === 'legacy') ? 'on' : ''}" data-act="xSrc" data-k="${k}"
      aria-pressed="${(v.src === 'legacy') === (k === 'legacy') ? 'true' : 'false'}">
    <span class="srcic">${icon(ic)}</span><span class="srct"><b>${title}</b><small>${sub}</small></span>
    <span class="srcn"><b>${n(sel)}</b>selected of ${n(total)}</span></button>`;
  return html`<div class="srcpick-h"><h2>Where are the VMs you want to bring into VCF Automation?</h2>
    <span>Choose a source -- you can select from both</span></div>
  <div class="srcpick" role="group" aria-label="Which vCenter to select VMs from">
    ${tile('vcf', 'vcenter', 'VCF vCenter', 'Already on VCF: import them straight into a namespace', (v.vms || []).length, vcfSel)}
    ${on ? tile('legacy', 'vmotion', 'Legacy vCenter', 'On vSphere 8: move (or clone) them to VCF with vMotion, then import', inv.vms.length, inv.selected)
      : html`<button type="button" data-act="go" data-to="discover" title="Connect a legacy vCenter on Discover">
        <span class="srcic">${icon('vmotion')}</span><span class="srct"><b>Legacy vCenter</b><small>not connected -- connect one on Discover to move (or clone) its VMs to VCF</small></span>
        <span class="srcn">${icon('arrow')}</span></button>`}
  </div>`;
}
function xSelectPage(v) {
  const inv = Object.assign({}, v.x.inventory, { selected: xSelCount(v) });
  if (!inv.vms.length) return emptyState('discover', 'The legacy VMs have not been read', 'Read them on Discover, under Legacy vCenter.', html`<button class="btn primary" data-act="go" data-to="discover">Discover</button>`);
  const rows = xInvRows(v);
  const folders = {};
  inv.vms.forEach((x) => { const f = x.folder || ''; folders[f] = folders[f] || { n: 0, sel: 0 }; folders[f].n++; if (x.selected) folders[f].sel++; });
  const moved = new Map((v.x.records || []).map((r) => [r.src_moref, r]));
  const allOn = rows.length && rows.every((x) => x.selected);
  return html`<div class="flow">
    ${flowSec(1, html`<div class="card"><div class="card-h"><h3>Legacy folders</h3><span class="sub">tick a folder to select everything in it · click a name to list only its VMs</span></div>
      <div class="card-b"><div class="chips"><span class="chip ${v.xfolder == null ? 'on' : ''}" data-act="xFolder" data-f="*">All folders <span class="n">${n(inv.vms.length)}</span></span>
      ${Object.entries(folders).sort().map(([f, c]) => html`<span class="chip ${v.xfolder === f ? 'on' : ''}"><input type="checkbox" data-change="xSelFolder" data-f="${f}" ${attr(c.sel === c.n, 'checked')} title="Select everything in ${f || '(root)'}">
        <span data-act="xFolder" data-f="${f}">${icon('folder')} ${f || '(root)'}</span> <span class="n">${n(c.sel)}/${n(c.n)}</span></span>`)}</div></div></div>`, inv.selected ? 'done' : 'now')}
    ${flowSec(2, html`<div class="card"><div class="card-h"><h3>Legacy VMs to move ${tip('xvc_connect')}</h3><span class="sub">${n(inv.selected)} of ${n(inv.vms.length)} selected · read ${inv.read_at || '?'}</span></div>
      <div class="card-b stack"><input class="input" placeholder="Filter by name or folder" data-input="xFilter" value="${v.xq || ''}">
      <div class="table-wrap" style="max-height:480px"><table class="t"><thead><tr><th class="chk"><input type="checkbox" data-change="xSelMany" ${attr(allOn, 'checked')} title="Select every VM listed"></th>
        <th>VM</th><th>Folder</th><th>Power</th><th>Networks</th><th class="right">Disks</th><th></th></tr></thead><tbody>
        ${rows.map((x) => { const m = moved.get(x.moref); return html`<tr><td class="chk"><input type="checkbox" data-change="xSel" data-moref="${x.moref}" ${attr(x.selected, 'checked')}></td>
          <td><b>${x.name}</b> <span class="tiny faint">${x.moref}</span></td><td class="small">${x.folder || '(root)'}</td>
          <td class="small">${x.power_state === 'POWERED_ON' ? 'on' : 'off'}</td><td class="small">${x.networks.join(', ')}</td>
          <td class="right small">${x.disks_gb} GB</td><td>${m ? migTag(m) : ''}</td></tr>`; })}
      </tbody></table></div></div></div>`, '')}
    ${inv.selected ? flowNext('stage', plural(inv.selected, 'legacy VM') + ' selected to move',
      'Next, give them a landing spot and their portgroups on Map & Stage; staging puts them in a wave.',
      html`<button class="btn primary" data-act="go" data-to="stage">Next: Map & Stage ${icon('arrow')}</button>`) : ''}
  </div>`;
}

// ---- Map & Stage: landing map, portgroup map, preview
function xPgRows(x) {
  const rows = (x.pg_map.rows || []).map((r) => ({ source_portgroup: r.source_portgroup || '', target_portgroup: r.target_portgroup || '', target_switch: r.target_switch || '' }));
  const have = new Set(rows.map((r) => r.source_portgroup));
  uniq(x.inventory.vms.filter((v) => v.selected).flatMap((v) => v.networks)).filter((pg) => !have.has(pg))
    .forEach((pg) => rows.push({ source_portgroup: pg, target_portgroup: '', target_switch: '' }));
  return rows;
}
function xOpt(items, cur, ph) {
  return html`<option value="">${ph}</option>${items.map(([val, lbl]) => html`<option value="${val}" ${attr(String(cur) === String(val), 'selected')}>${lbl}</option>`)}`;
}
const XL_EMPTY = { source_folder: '', mode: 'clone', namespace: '', cluster: '', pool: '', host: '', vm_folder: '', datastore: '', policy: '' };
// The saved landing map, as rows; folders are only ever chosen from the legacy inventory, never typed.
function xLandingRows(x) {
  return (x.landing_map.rows || []).map((r) => Object.assign({}, XL_EMPTY, r, { mode: r.mode || 'clone',
    source_folder: r.source_folder === '/' ? '/' : (r.source_folder || '').replace(/^\/+|\/+$/g, '') || '/' }));
}
function xlRow(v, folder, create) {
  let r = v.xl.find((x) => x.source_folder === folder);
  if (!r && create) { r = Object.assign({}, XL_EMPTY, { source_folder: folder }); v.xl.push(r); }
  return r;
}
// The entry a legacy folder lands by: its own, else the most specific parent's, else the default ("/").
function xlFor(v, folder) {
  let best = null;
  for (const r of v.xl) {
    const f = r.source_folder;
    if (f === '/' || f === '') { if (!best) best = { row: r, via: '/' }; continue; }
    if (folder === f || (folder || '').startsWith(f + '/')) {
      if (!best || best.via === '/' || f.length > best.via.length) best = { row: r, via: f };
    }
  }
  return best;
}
const xlDone = (r) => !!(r && r.namespace && r.cluster && r.vm_folder && r.datastore && r.policy);
// The namespace a VCF folder imports into, by the folder map on this page (most specific entry wins).
function xNamespaceOf(v, path) {
  let best = null;
  for (const r of v.fr || []) {
    const pat = (r.folder || '').replace(/^\/+|\/+$/g, '');
    if (!pat || !r.namespace) continue;
    const re = new RegExp('^' + pat.split('*').map((x) => x.replace(/[.+?^${}()|[\]\\]/g, '\\$&')).join('.*') + '(/.*)?$');
    if (re.test(path || '') && (!best || pat.length > best.len)) best = { ns: r.namespace, len: pat.length };
  }
  return best ? best.ns : '';
}
function xLandingFields(v, r, f) {
  const cat = v.x.catalog || {};
  // what vCenter listed (with the policies each offers), plus any the folder map names (before a discover)
  const known = v.x.namespaces || [];
  const nsList = known.concat(uniq((v.fr || []).map((x) => x.namespace)).filter((ns) => !known.some((k) => k.name === ns))
    .map((ns) => ({ name: ns, policies: null }))).sort((a, b) => a.name.localeCompare(b.name));
  const nsEntry = nsList.find((x) => x.name === r.namespace);
  const cEntry = Object.entries(cat.clusters || {}).find(([, x]) => x.name === r.cluster), c = cEntry && cEntry[1];
  const hostId = c && r.host ? c.hosts.find((h) => cat.hosts[h].name === r.host) : null;
  const on = hostId ? [hostId] : (c ? c.hosts : []);
  const noNs = !r.namespace;
  const sel = (k, items, ph, off) => html`<select class="input sm" data-change="xlEdit" data-f="${f}" data-k="${k}" ${attr(off, 'disabled')} autocomplete="off">${xOpt(items, r[k], ph)}</select>`;
  const fld = (lbl, body, note) => html`<label class="field"><span>${lbl}</span>${body}${note || ''}</label>`;
  // the policies the chosen namespace offers; all of them only when its offer has not been read
  const pols = nsEntry && nsEntry.policies ? nsEntry.policies : Object.values(cat.policies || {});
  const mapNs = r.vm_folder ? xNamespaceOf(v, r.vm_folder) : '';
  const clone = r.mode === 'clone';
  return html`<div class="stack" style="gap:10px">
    <div class="row wrap" style="gap:10px;align-items:center"><div class="seg" role="group" aria-label="Move or clone">
      <button type="button" class="${clone ? 'on' : ''}" data-act="xlMode" data-f="${f}" data-k="clone">${icon('plus')} Clone, keep the original <span class="muted small">default</span></button>
      <button type="button" class="${clone ? '' : 'on'}" data-act="xlMode" data-f="${f}" data-k="move">${icon('vmotion')} Move</button></div>
      <span class="small muted">${clone ? 'The original is shut down, copied with the same MACs, and kept powered off on the legacy vCenter as a fallback. A cold copy: no live hand-over between switch versions.'
        : html`The VM itself moves: it leaves the legacy vCenter, <b>live if it is running</b> -- across distributed switch versions that is what failed before.`}</span> ${tip('xvc_mode')}</div>
    <div class="form-grid" style="grid-template-columns:minmax(220px,1fr) 2fr;align-items:end">
      ${fld(html`<b>1 · Destination namespace</b> ${tip('namespace')}`, sel('namespace', nsList.map((x) => [x.name, x.name + (x.policies ? ' · offers ' + x.policies.join(', ') : '')]), '-- choose where they are imported --'))}
      <div class="small ${noNs ? 'warn-text' : 'muted'}" style="padding-bottom:8px">${noNs
        ? 'Choose this first: it decides which storage policies the VMs may land on. A VM without one is never moved.'
        : nsEntry && nsEntry.policies ? html`Imported into <b>${r.namespace}</b>, which offers ${nsEntry.policies.join(', ') || 'no storage policy'}.`
        : html`Imported into <b>${r.namespace}</b>. Its storage policies have not been read yet (<i>Read from vCenter</i> above).`}</div>
    </div>
    <div class="form-grid" style="grid-template-columns:repeat(auto-fill,minmax(170px,1fr))">
      ${fld('2 · Cluster', sel('cluster', Object.values(cat.clusters || {}).sort((a, b) => a.name.localeCompare(b.name)).map((x) => [x.name, x.name + (x.drs ? '' : ' (DRS off)')]), noNs ? 'namespace first' : '-- choose --', noNs))}
      ${fld('Resource pool', sel('pool', c ? c.pools.map((p) => [cat.pools[p].name, cat.pools[p].name]) : [], 'Resources', !c))}
      ${fld(c && !c.drs ? 'Host (needed: DRS off)' : 'Host', sel('host', c ? c.hosts.map((h) => [cat.hosts[h].name, cat.hosts[h].name]) : [], c && !c.drs ? '-- choose --' : 'any (DRS places it)', !c))}
      ${fld('VCF folder', sel('vm_folder', Object.values(cat.folders || {}).filter((x) => x.path).map((x) => [x.path, x.path]).sort(), noNs ? 'namespace first' : '-- choose --', noNs),
        mapNs && r.namespace && mapNs !== r.namespace ? html`<small class="warn-text">the folder map sends this folder to ${mapNs}; these VMs still go to ${r.namespace}</small>` : '')}
      ${fld('3 · Datastore', sel('datastore', c ? Object.values(cat.datastores || {}).filter((d) => on.every((h) => d.hosts.includes(h))).map((d) => [d.name, d.name + ' · ' + d.free_gb + ' GB free']).sort() : [], c ? '-- choose --' : 'pick a cluster first', !c),
        html`<small>${c ? 'only ones every host can reach' : ''}</small>`)}
      ${fld('Storage policy', sel('policy', pols.slice().sort().map((p) => [p, p]), noNs ? 'namespace first' : '-- choose --', noNs),
        html`<small>${nsEntry && nsEntry.policies ? 'only ones ' + r.namespace + ' offers' : ''}</small>`)}
    </div></div>`;
}
function xLandingCard(v) {
  const cat = v.x.catalog || {};
  const sel = v.x.inventory.vms.filter((x) => x.selected);
  const folders = {};
  sel.forEach((x) => { const f = x.folder || '/'; folders[f] = (folders[f] || 0) + 1; });
  const fnames = Object.keys(folders).sort();
  const def = xlRow(v, '/') || XL_EMPTY;
  const other = v.xl.filter((r) => r.source_folder !== '/' && !fnames.some((f) => f === r.source_folder || f.startsWith(r.source_folder + '/')));
  const unplaced = fnames.filter((f) => !xlDone((xlFor(v, f) || {}).row)).reduce((a, f) => a + folders[f], 0);
  return html`<div class="card"><div class="card-h"><h3>Where the legacy VMs land ${tip('xvc_place')}</h3><span class="sub">per legacy folder · <span class="mono tiny">${v.x.landing_map.path.split(/[\\/]/).pop()}</span></span></div>
    ${v.x.landing_map.error ? html`<div class="card-b"><div class="note bad">${v.x.landing_map.error}</div></div>` : ''}
    ${Object.keys(cat.clusters || {}).length ? '' : html`<div class="card-b"><div class="note warn">The VCF clusters and datastores have not been read: on Discover, <i>Re-read VCF clusters &amp; datastores</i>.</div></div>`}
    <div class="card-b small muted">For each legacy VM: <b>first the namespace it will be imported into</b>, then where it runs and where its disks go. Set the default once, and give a folder its own landing spot only where it differs.</div>
    <div class="card-b stack">
      <div class="xl-block"><div class="row" style="justify-content:space-between"><div><b>Default</b> <span class="small muted">every legacy folder without a spot of its own</span></div>
        ${xlDone(def) ? html`<span class="tag ok">complete</span>` : html`<span class="tag warn">incomplete</span>`}</div>${xLandingFields(v, def, '/')}</div>
      ${fnames.map((f) => {
        const own = v.xl.find((r) => r.source_folder === f);
        const by = xlFor(v, f);
        const label = html`<b>${icon('folder')} ${f === '/' ? '(root)' : f}</b> <span class="small muted">${plural(folders[f], 'VM')} selected</span>`;
        if (own) return html`<div class="xl-block" style="border-top:1px solid var(--line);padding-top:12px"><div class="row" style="justify-content:space-between"><div>${label}</div>
          <button class="btn ghost xs" data-act="xlDel" data-f="${f}" title="Land like the default (or a parent folder) again">Use ${by && by.via !== f && by.via !== '/' ? by.via : 'the default'} instead</button></div>
          ${xLandingFields(v, own, f)}</div>`;
        const via = by ? (by.via === '/' ? 'the default' : by.via) : 'nothing';
        return html`<div class="row" style="justify-content:space-between;border-top:1px solid var(--line);padding-top:10px;gap:12px"><div>${label}
          <div class="small ${xlDone(by && by.row) ? 'muted' : 'warn-text'}">${xlDone(by && by.row) ? html`${by.row.mode === 'clone' ? 'cloned' : 'lands'} like ${via}: <b>${by.row.namespace}</b> · ${by.row.cluster} · ${by.row.vm_folder} · ${by.row.datastore} (${by.row.policy})`
            : 'no landing spot yet -- complete the default above, or give this folder its own'}</div></div>
          <button class="btn sm" data-act="xlOwn" data-f="${f}" title="Give this folder a landing spot of its own">Own landing spot</button></div>`;
      })}
    </div>
    ${unplaced ? html`<div class="card-b"><div class="note warn">${plural(unplaced, 'selected VM')} without a complete landing spot: they are held back.</div></div>` : ''}
    ${other.length ? html`<details class="card-b"><summary class="small muted">${plural(other.length, 'saved entry', 'saved entries')} for folders with no selected VM</summary>
      <ul class="plain small mt-s">${other.map((r) => html`<li><code>${r.source_folder}</code> → ${r.namespace || '?'} · ${r.cluster || '?'} · ${r.vm_folder || '?'} · ${r.datastore || '?'} (${r.policy || '?'})
        <button class="btn ghost xs" data-act="xlDel" data-f="${r.source_folder}">Remove</button></li>`)}</ul></details>` : ''}
  </div>`;
}
function xNetworkCard(v) {
  const pgs = Object.values((v.x.catalog || {}).portgroups || {}).map((p) => p.name).sort();
  const missing = v.xpg.filter((r) => r.source_portgroup && !r.target_portgroup).length;
  return html`<div class="card"><div class="card-h"><h3>Legacy portgroups → VCF portgroups ${tip('xvc_pgmap')}</h3><span class="sub mono tiny">${v.x.pg_map.path.split(/[\\/]/).pop()}</span></div>
    ${v.x.pg_map.error ? html`<div class="card-b"><div class="note bad">${v.x.pg_map.error}</div></div>` : ''}
    <div class="card-b flush"><div class="table-wrap"><table class="t maptable"><thead><tr><th>Legacy portgroup</th><th>VCF distributed portgroup</th><th></th></tr></thead><tbody>
      ${v.xpg.map((r, i) => html`<tr><td><input class="input sm" data-input="xpgEdit" data-i="${i}" data-k="source_portgroup" value="${r.source_portgroup}" placeholder="name or glob" autocomplete="off"></td>
        <td><select class="input sm" data-change="xpgEdit" data-i="${i}" data-k="target_portgroup">${xOpt(uniq(pgs.concat(r.target_portgroup ? [r.target_portgroup] : [])).map((p) => [p, p]), r.target_portgroup, '-- choose --')}</select></td>
        <td class="right"><button class="btn ghost icon sm" data-act="xpgDel" data-i="${i}" title="Remove">${icon('trash')}</button></td></tr>`)}</tbody></table></div></div>
    ${missing ? html`<div class="card-b"><div class="note warn">${plural(missing, 'portgroup')} not mapped: VMs on them are held back.</div></div>` : ''}
    <div class="card-f"><button class="btn sm" data-act="xpgAdd">${icon('plus')} Add entry</button><span class="small muted">The VCF portgroup also needs a subnet in <i>Networks → subnet</i> above, for the import.</span></div></div>`;
}
function xStagePreview(p) {
  const l = p.legacy || { records: [], problems: [] };
  if (!l.records.length) return '';
  const noNs = l.records.filter((r) => !r.namespace && !r.locked).length;
  const live = l.records.filter((r) => r.warning && !r.locked && !r.problem);
  return html`<div class="section-title">Legacy VMs to move first <span class="tiny faint">${plural(l.records.length, 'VM')}</span></div>
    ${noNs ? html`<div class="note warn"><b>${plural(noNs, 'legacy VM')} without a destination namespace.</b> A VM is moved only once it is known which namespace will import it:
      choose one under <a role="button" data-act="xGoLanding">Where the legacy VMs land</a>.</div>` : ''}
    ${live.length ? html`<div class="note warn"><b>${plural(live.length, 'VM')} would vMotion live between distributed switch versions</b>
      (${live[0].warning.split(':')[0]}). That is what failed in the lab. Set their landing spot to <b>Clone</b> -- a cold copy -- or power them off first. ${tip('xvc_mode')}</div>` : ''}
    <div class="table-wrap" style="max-height:320px"><table class="t compact"><thead><tr><th>VM</th><th>Wave</th><th>Namespace</th><th>Lands on</th><th></th></tr></thead><tbody>
    ${l.records.map((r) => { const pl = r.placement || {}; return html`<tr><td><b>${r.vm_name}</b><div class="tiny faint">${r.folder || '(root)'}</div></td>
      <td>${waveLabel(r.wave)}</td><td>${r.namespace || html`<a role="button" class="warn-text" data-act="xGoLanding" title="Choose one under Where the legacy VMs land">choose one</a>`}</td>
      <td class="small">${pl.mode === 'clone' ? html`<span class="tag info">clone</span> ` : ''}${pl.cluster ? pl.cluster + ' / ' + (pl.folder || '(root)') + ' · ' + pl.datastore + ' (' + pl.policy + ')' : html`<span class="warn-text">no landing spot</span>`}</td>
      <td>${r.locked ? html`<span class="tag info">already ${MIG_LABEL[r.state] || r.state}</span>` : r.problem ? html`<span class="tag warn" title="${r.problem}">held</span>`
        : r.warning ? html`<span class="tag warn" title="${r.warning}">${icon('vmotion')} live, VDS versions differ</span>` : ''}</td></tr>`; })}
    </tbody></table></div>
    ${l.problems.length ? html`<div class="note warn mt-s"><ul class="plain">${l.problems.slice(0, 8).map((x) => html`<li>${x}</li>`)}</ul></div>` : ''}`;
}
async function xSaveMaps(v) {
  if (v.xpgDirty) { await PUT('/api/migrate/pgmap', { rows: v.xpg.filter((r) => r.source_portgroup && r.target_portgroup) }); v.xpgDirty = false; }
  if (v.xlDirty) {
    await PUT('/api/migrate/landing', { rows: v.xl.filter((r) => r.source_folder && xlDone(r)) });
    v.xlDirty = false;
  }
}

// ---- Execute: move legacy VMs, per wave
// What the moves so far measured, and what the VMs left would take at that rate. Settings sets how many at once.
function xEstimate(v) {
  const e = v.xest, st = (v.x || {}).settings || {};
  if (!e) return '';
  const limits = html`<b>${n(st.xvc_parallel || e.parallel_setting)}</b> at once, at most <b>${n(st.xvc_max_per_source_host || 2)}</b> per legacy host and <b>${n(st.xvc_max_per_datastore || 2)}</b> per VCF datastore
    <a role="button" data-act="go" data-to="settings" class="small">change</a> ${tip('xvc_parallel')}`;
  if (!e.measured) return html`<div class="note info small">${limits}. No copy measured yet: the first moves record their GB/min and clone downtime, and the estimate for the rest appears here.</div>`;
  const dur = (m) => (m == null ? '?' : m < 1 ? '<1 min' : m < 90 ? Math.round(m) + ' min' : (m / 60).toFixed(1) + ' h');
  return html`<div class="note info small">${limits}.<br>
    Measured over ${plural(e.measured, 'copy', 'copies')}: <b>${e.gb_per_min} GB/min</b> per copy${e.downtime_min != null ? html`, clone downtime <b>${dur(e.downtime_min)}</b> (median)` : ''}.
    ${e.vms ? html`Left ${v.xwave ? 'in ' + waveLabel(v.xwave) : 'to move'}: ${plural(e.vms, 'VM')}, ${n(e.gb)} GB ≈ <b>${dur(e.minutes)}</b> at ${n(Math.min(e.parallel_setting, e.vms))} at once${e.clone_downtime_min != null ? html`; the largest clone is down ≈ <b>${dur(e.clone_downtime_min)}</b>` : ''}.
      <span class="faint">Copies that share a link slow each other: start low, raise it while the per-copy rate holds.</span>` : 'Nothing left to move here.'}</div>`;
}
function xWaveRecs(v) { return (v.x.records || []).filter((r) => v.xwave == null || +r.wave === v.xwave); }
function xChecks(r) {
  const pc = (r.post_check && r.post_check.checks) || [];
  if (pc.length && r.state !== 'mig_pending') {
    const bad = pc.filter((c) => c.ok === false), open = pc.filter((c) => c.ok === null);
    return bad.length ? html`<span class="tag bad">${bad.map((c) => c.check).join(', ')} failed</span>`
      : open.length ? html`<span class="tag warn" title="${open.map((c) => c.detail).join('; ')}">${open.map((c) => c.check).join(', ')} pending</span>`
      : html`<span class="tag ok">all checks passed</span>`;
  }
  if (r.state === 'mig_failed' || r.state === 'mig_migrating') return html`<span class="small muted">${r.message}</span>`;
  if (!r.holds.length) return r.state === 'mig_pending' ? html`<span class="faint small">not checked yet</span>` : '';
  return html`<ul class="plain small">${r.holds.map((h) => html`<li><span class="tag ${h.level === 'block' ? 'bad' : 'warn'}">${h.level === 'block' ? 'held' : 'note'}</span>
    ${h.title}${h.detail ? html` <span class="muted">(${h.detail})</span>` : ''}</li>`)}</ul>`;
}
function xMoveCard(v) {
  const recs = xWaveRecs(v), all = v.x.records || [];
  const cnt = (st) => recs.filter((r) => r.state === st).length;
  const waves = uniq(all.map((r) => +r.wave)).sort((a, b) => a - b);
  const pending = cnt('mig_pending'), moving = cnt('mig_migrating');
  return html`<div class="card"><div class="card-h"><h3>Move from the legacy vCenter ${tip('xvc_move')}</h3><span class="sub">${v.x.checked_at ? 'last checked ' + v.x.checked_at : 'not checked yet'} · before precheck</span></div>
    <div class="card-b stack">
      <div class="chips"><span class="chip ${v.xwave == null ? 'on' : ''}" data-act="xWave" data-w="all">All waves <span class="n">${n(all.length)}</span></span>
        ${waves.map((w) => html`<span class="chip ${v.xwave === w ? 'on' : ''}" data-act="xWave" data-w="${w}">${waveLabel(w)} <span class="n">${n(all.filter((r) => +r.wave === w).length)}</span></span>`)}</div>
      <div class="runstats"><span class="runstat ${pending ? 'now' : ''}"><b>To move</b> <span class="muted">${n(pending)}</span></span>
        <span class="runstat ${moving ? 'now' : ''}"><b>Moving</b> <span class="muted">${n(moving)}</span></span>
        <span class="runstat ${cnt('mig_verified') ? 'done' : ''}"><b>Moved</b> <span class="muted">${n(cnt('mig_verified'))} · ${n(recs.filter((r) => r.handed_off_at).length)} in the import queue</span></span>
        <span class="runstat ${cnt('mig_failed') + cnt('mig_post_failed') ? 'bad' : ''}"><b>Need attention</b> <span class="muted">${n(cnt('mig_failed') + cnt('mig_post_failed') + cnt('mig_landed'))}</span></span></div>
      ${pending ? html`<div class="small muted">${v.x.checked_at && recs.some((r) => r.holds.length)
        ? html`Checks below are from <b>${v.x.checked_at}</b>. They are cleared whenever a map changes or VMs are staged again; <i>Check moves</i> re-checks now.`
        : v.x.checks_cleared ? html`Earlier check results were cleared (${v.x.checks_cleared}). <i>Check moves</i> checks them against the current maps.`
        : html`<i>Check moves</i> checks each VM and its destination without moving anything. <i>Move</i> checks again anyway.`}</div>` : ''}
      ${xEstimate(v)}
      <div class="table-wrap" style="max-height:360px"><table class="t"><thead><tr><th>VM</th><th>Wave</th><th>State</th><th>Lands on</th><th>Checks</th><th></th></tr></thead><tbody>
        ${recs.map((r) => { const pl = r.placement || {}; return html`<tr><td><b>${r.vm_name}</b><div class="tiny faint">${r.src_moref}${r.target_moref ? ' → ' + r.target_moref : ''}</div></td>
          <td>${waveLabel(r.wave)}</td>
          <td>${migTag(r)}${r.state === 'mig_migrating' ? html`<div class="progress mt-s"><span style="width:${r.progress || 0}%"></span></div>` : ''}</td>
          <td class="small">${pl.mode === 'clone' ? html`<span class="tag info" title="cloned: the original is kept, powered off">clone</span> ` : ''}${pl.cluster ? pl.cluster + ' / ' + (pl.folder || '(root)') + ' · ' + pl.datastore : html`<span class="muted">no landing spot</span>`}</td>
          <td>${xChecks(r)}</td>
          <td>${['mig_pending', 'mig_failed'].includes(r.state) ? html`<button class="btn ghost xs" data-act="xSkip" data-id="${r.id}" title="Leave this VM where it is">${icon('skip')}</button>` : ''}</td></tr>`; })}
      </tbody></table></div>
    </div>
    <div class="card-f"><button class="btn" data-act="xCheck" ${attr(jobBusy() || !pending, 'disabled')}>${icon('shield')} Check moves</button>
      <button class="btn ghost" data-act="xDry" ${attr(jobBusy() || !pending, 'disabled')}>Dry run</button>
      <button class="btn primary" data-act="xMove" ${attr(jobBusy() || !pending, 'disabled')}>${icon('execute')} Move${recs.some((r) => (r.placement || {}).mode === 'clone') ? ' / clone' : ''} ${v.xwave ? waveLabel(v.xwave) : 'all waves'}</button>
      <span class="spacer"></span>
      ${cnt('mig_failed') ? html`<button class="btn ghost" data-act="xRetry" ${attr(jobBusy(), 'disabled')}>${icon('refresh')} Retry ${n(cnt('mig_failed'))} failed</button>` : ''}
      <button class="btn ghost" data-act="xReconcile" ${attr(jobBusy() || !moving, 'disabled')}>Reconcile</button></div></div>`;
}

// The originals clone mode left on the legacy vCenter, powered off: listed for a person to retire. Never deleted here.
function xOriginals(v) {
  const kept = (v.x.records || []).filter((r) => (r.plan || {}).mode === 'clone' && ['mig_landed', 'mig_verified', 'mig_post_failed'].includes(r.state));
  if (!kept.length) return '';
  return html`<div class="card mb"><div class="card-h"><h3>Originals kept on the legacy vCenter ${tip('xvc_mode')}</h3><span class="sub">powered off · retire them yourself once the import is done</span></div>
    <div class="table-wrap"><table class="t"><thead><tr><th>Original</th><th>Clone</th><th>Import</th></tr></thead><tbody>
    ${kept.map((r) => html`<tr><td><b>${r.vm_name}</b> <span class="tiny faint">${r.src_moref} on ${v.x.source.server}</span></td>
      <td class="small">${r.target_moref}</td>
      <td>${r.queued ? html`<span class="tag info">in the import queue</span>` : migTag(r)}</td></tr>`)}</tbody></table></div>
    <div class="card-f small muted">Each carries a note in vCenter saying where its clone went. Do not power one on while its clone runs: same IP, same MACs.</div></div>`;
}

// ================================================================== VALIDATE
VIEWS.validate = view({
  title: 'Validate', sub: 'Step 6 · checks after the move and after the import',
  live: true,
  async load(v) {
    const [o] = await Promise.all([GET('/api/overview'), xLoad(v)]);
    v.o = o;
  },
  paint(v) {
    const o = v.o, c = o.counts, recs = (v.x.records || []).filter((r) => ['mig_landed', 'mig_verified', 'mig_post_failed'].includes(r.state));
    const job = S.pulse && S.pulse.job;
    const bad = recs.filter((r) => r.state === 'mig_post_failed').length, open = recs.filter((r) => r.state === 'mig_landed').length;
    return html`<div class="flow">
      ${flowSec(1, html`<div class="card"><div class="card-h"><h3>After the move ${tip('xvc_move')}</h3><span class="sub">landed datastores, adapters, identity, power, storage policy, compliance</span></div>
        ${recs.length ? html`<div class="table-wrap"><table class="t"><thead><tr><th>VM</th><th>Wave</th><th>Result</th><th>Checks</th></tr></thead><tbody>
          ${recs.map((r) => html`<tr><td><b>${r.vm_name}</b><div class="tiny faint">${r.src_moref} → ${r.target_moref}</div></td><td>${waveLabel(r.wave)}</td><td>${migTag(r)}</td>
            <td><ul class="plain small">${((r.post_check || {}).checks || []).map((ck) => html`<li><span class="tag ${ck.ok === true ? 'ok' : ck.ok === false ? 'bad' : 'warn'}">${ck.check}</span> <span class="muted">${ck.detail}</span></li>`)}</ul></td></tr>`)}
          </tbody></table></div>` : html`<div class="card-b small muted">No VM has been moved from a legacy vCenter.</div>`}
        <div class="card-f"><button class="btn" data-act="xVerify" ${attr(!!job || !(open + bad), 'disabled')}>${icon('check')} Check ${n(open + bad)} again</button>
          <span class="small muted">VMs that pass join the import queue in their wave.</span></div></div>`, !recs.length ? '' : bad ? 'warn' : open ? 'now' : 'done')}
      ${xOriginals(v)}
      ${flowSec(2, html`<div class="card"><div class="card-h"><h3>After the import ${tip('verification')}</h3><span class="sub">power, Tools, IP kept, ping${(o.verify_ports || []).length ? ', ports' : ''}</span></div>
        <div class="card-b">${c.committed ? html`${o.verify ? html`<div class="row wrap" style="gap:14px"><span>${verifyTag('ok')} <b>${n(o.verify.ok || 0)}</b></span><span>${verifyTag('fail')} <b>${n(o.verify.fail || 0)}</b></span>
          <span>${verifyTag('warn')} <b>${n(o.verify.warn || 0)}</b></span><span class="muted">not checked <b>${n(o.verify.none || 0)}</b></span></div>` : ''}
          <p class="small muted mb-0">${S.info.features.verify_after_import ? 'Runs automatically after each import.' : 'Turn on "Verify after import" in Settings to run it after every import.'}</p>`
          : html`<span class="small muted">Nothing is committed yet.</span>`}</div>
        <div class="card-f"><button class="btn" data-act="verify" data-unverified="1" ${attr(!!job || !(o.verify && o.verify.none), 'disabled')}>${icon('check')} Verify ${n((o.verify && o.verify.none) || 0)} unchecked</button>
          <button class="btn ghost" data-act="verify" ${attr(!!job || !c.committed, 'disabled')}>Re-verify all</button>
          <button class="btn ghost" data-act="go" data-to="queue" data-q="">Import queue</button></div></div>`, !c.committed ? '' : o.verify && o.verify.fail ? 'warn' : 'done')}
    </div>`;
  },
  onJobDone(v) { v.refresh(); },
  act: Object.assign({}, X_ACT),
});

// The legacy vCenter's actions work on every stage that shows a legacy section.
for (const id of ['discover', 'select', 'stage', 'waves', 'execute']) Object.assign(VIEWS[id].act, X_ACT);
