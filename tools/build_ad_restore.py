"""Збирає два флоу «Автоматизатор: AD Restore» (інструмент диспетчера) і «Автоматизатор: AD Restore Apply».

Заявки «відновіть/увімкніть доступ людям зі списку» (тип ad_restore визначає диспетчер за ЗМІСТОМ заявки, а не за темою):
  * AD Restore: знаходить кожну людину в AD (за логіном, поштою або ім'ям і прізвищем), відкидає OU «Уволенные»,
    перевіряє OU і привілейовані групи, пише приватну нотатку з планом і чекає «Погоджую» (аудит: kind ad_restore, awaiting_approval);
  * AD Restore Apply: після «Погоджую» від IT Адміна (не автора) знову звіряє AD і вмикає облікові записи
    (userAccountControl без ACCOUNTDISABLE, lockoutTime=0); виконавцем задачі стає той, хто погодив.
Паролів флоу не бачить і не надсилає.

Збірка і викладка: python tools/flows.py (build | diff | push).
"""
import json
from common import Flow, HELPERS_JS as HELPERS, mark_params

PORTAL = "https://reset-password.example.com/"
SCOPE = "OU=AllUsers,OU=ORG,DC=example,DC=com"
EXCLUDED = "OU=Уволенные"  # через «;», порівняння без урахування регістру

PARSE_JS = r"""
const cfg = $('Config').first().json;
const dry = cfg.dry_run === true || cfg.dry_run === 'true';
const allowed = String(cfg.allowed_author_ids).split(',').map(s => s.trim()).filter(Boolean);
const everyone = allowed.includes('*');
const seen = new Set($('[Data Table] Get Processed').all()
  .filter(i => i.json.kind !== 'dispatch' && (dry || i.json.dry_run === false)).map(i => String(i.json.ticket_id)));
const san = x => String(x).replace(/[*()\\\u0000]/g, '').trim();
const LOGIN = /^[a-z0-9][a-z0-9._-]*[a-z0-9]$/;
const out = [];
for (const t of ($input.first().json.issues || [])) {
  if ((t.assigned_to && String(t.assigned_to.id) !== String(cfg.admins_group_id)) || seen.has(String(t.id))) continue;
  const base = { ticket_id: t.id, reason: '' };
  const esc = reason => out.push({ ...base, kind: 'escalate', reason });
  if (!(everyone || allowed.includes(String(t.author && t.author.id)))) { esc('автор задачі не входить до списку координаторів'); continue; }
  const people = (t.ai && Array.isArray(t.ai.people)) ? t.ai.people : [];
  if (!people.length) { esc('не знайшов у заявці, кому саме відновити доступ'); continue; }
  if (people.length > Number(cfg.max_users)) { esc(`забагато людей у заявці (${people.length}), максимум ${cfg.max_users}`); continue; }
  for (const p of people) {
    const name = String(p.name || '').replace(/[^\p{L}\s'’-]/gu, ' ').trim();
    const nparts = name.toLowerCase().split(/\s+/).filter(Boolean);
    const mail = String(p.email || '').toLowerCase().match(/^([^@\s]+)@(?:example|example)\./);
    const raw = [String(p.login || '').toLowerCase().trim(), mail ? mail[1] : ''].filter(x => LOGIN.test(x));
    const cands = new Set(raw);
    let lp = null;
    for (const c of raw) {  // логін із заявки часто скопійований з іншої системи (mdy_x_y): готуємо варіанти
      const rest = c.replace(/^(mdy|ms)[._]/, ''), ps = rest.split(/[._]/).filter(Boolean);
      cands.add(rest); cands.add(ps.join('.')); cands.add('ms.' + ps.join('.'));
      if (ps.length === 2 && !lp) lp = ps;
    }
    const pair = nparts.length === 2 ? nparts : lp;
    out.push({ ...base, kind: 'person', who: name || raw[0] || '(без імені)', cands: [...cands].filter(c => LOGIN.test(c)), pair });
  }
}
// Слоти для пошуку в AD (нода LDAP не приймає фільтр цілком із виразу): до 16 логінів і 12 пар ім'я/прізвище (в обох порядках)
const SL = [...new Set(out.flatMap(x => x.cands || []).map(san).filter(Boolean))].slice(0, 16);
const PG = [], PS = [];
for (const x of out) if (x.pair) for (const [a, b] of [[x.pair[0], x.pair[1]], [x.pair[1], x.pair[0]]]) if (PG.length < 12) { PG.push(san(a)); PS.push(san(b)); }
while (SL.length < 16) SL.push('__none__');
while (PG.length < 12) { PG.push('__none__'); PS.push('__none__'); }
if (out.length) { out[0].slots = SL; out[0].pg = PG; out[0].ps = PS; }
return out.map(json => ({ json }));
"""

FILTER = ("=(&(objectClass=user)(|"
          + "".join("(sAMAccountName={{ $('Code: Parse Tickets').first().json.slots[%d] }})" % i for i in range(16))
          + "".join("(&(givenName={{ $('Code: Parse Tickets').first().json.pg[%d] }})(sn={{ $('Code: Parse Tickets').first().json.ps[%d] }}))" % (i, i) for i in range(12))
          + "))")

DECIDE_JS = r"""
const cfg = $('Config').first().json;
const dry = cfg.dry_run === true || cfg.dry_run === 'true';
const scope = ',' + String(cfg.scope_dn).toLowerCase();
const protectedGroups = String(cfg.protected_groups).toLowerCase().split(',').map(s => s.trim()).filter(Boolean);
const excluded = String(cfg.excluded_ou).toLowerCase().split(';').map(s => s.trim()).filter(Boolean);
const one = v => Array.isArray(v) ? v[0] : v;
const low = v => String(one(v) || '').toLowerCase();
const inExcluded = dn => excluded.some(x => (',' + String(dn).toLowerCase()).includes(',' + x + ','));
const ad = $input.all().map(i => i.json).filter(j => j.sAMAccountName);
return $('Code: Parse Tickets').all().map(({ json: t }) => {
  const r = { ...t, dry_run: dry, action: 'escalate' };
  if (t.kind === 'escalate') return { json: r };
  const find = list => {
    let hits = list.filter(j => (t.cands || []).includes(low(j.sAMAccountName))), via = 'логіном';
    if (!hits.length && t.pair) {
      const [g, s] = t.pair;
      hits = list.filter(j => (low(j.givenName) === g && low(j.sn) === s) || (low(j.givenName) === s && low(j.sn) === g)); via = 'іменем';
    }
    return { hits, via };
  };
  const alive = ad.filter(j => (',' + String(j.dn).toLowerCase()).endsWith(scope) && !inExcluded(j.dn));  // дублікати поза AllUsers і в «Уволенные» не враховуємо
  const { hits, via } = find(alive);
  const tried = (t.cands || []).concat(t.pair ? ['ім\'я ' + t.pair.join(' ')] : []).join(', ') || 'немає даних для пошуку';
  const lbl = () => (r.login && r.login !== t.who ? `${t.who} (${r.login})` : t.who);
  const skip = reason => ({ json: { ...r, action: 'problem', reason: `${lbl()}: ${reason}` } });
  if (hits.length > 1) return skip(`кілька збігів в AD (${hits.map(h => low(h.sAMAccountName)).join(', ')})`);
  if (!hits.length) return skip(find(ad).hits.length ? 'знайдено лише в OU «Уволенные» або поза AllUsers, не чіпаю' : `не знайдено в AD (шукав: ${tried})`);
  const u = hits[0], dn = String(u.dn), login = low(u.sAMAccountName);
  Object.assign(r, { login, dn, via, name: `${one(u.givenName) || ''} ${one(u.sn) || ''}`.trim() });
  if (!(',' + dn.toLowerCase()).endsWith(scope)) return skip(`обліковий запис поза дозволеним OU (${dn})`);
  const groups = [].concat(u.memberOf || []).map(g => String(g).toLowerCase());
  if (groups.some(g => protectedGroups.some(p => g.startsWith('cn=' + p + ',')))) return skip('привілейована група, змінює тільки людина');
  const uac = parseInt(one(u.userAccountControl), 10) || 0;
  const locked = (Number(one(u.lockoutTime)) || 0) > 0;
  if (!(uac & 2) && !locked) return { json: { ...r, action: 'already', reason: `${lbl()}: уже активний` } };
  return { json: { ...r, action: 'plan', uac: String(uac), new_uac: String(uac & ~2) } };
});
"""

REPORT_JS = r"""
const cfg = $('Config').first().json;
const g = {};
for (const { json: j } of $input.all()) {
  const t = g[j.ticket_id] = g[j.ticket_id] || { id: j.ticket_id, dry: j.dry_run, plan: [], problems: [], already: [] };
  if (j.action === 'plan') { if (!t.plan.some(p => p.dn === j.dn)) t.plan.push({ who: j.who, login: j.login, dn: j.dn, name: j.name, via: j.via }); }
  else if (j.action === 'already') t.already.push(j.reason);
  else t.problems.push(j.reason || 'невідома причина');
}
return Object.values(g).map(t => {
  const lines = t.plan.map(p => `${p.who} -> ${p.login} (знайдено за ${p.via})`);
  const rest = t.problems.concat(t.already);
  let note, outcome, payload = '', details;
  if (t.plan.length) {
    outcome = 'awaiting_approval';
    payload = JSON.stringify({ users: t.plan.map(p => ({ login: p.login, dn: p.dn, name: p.name, who: p.who })) });
    details = lines.join('; ') + (rest.length ? ` | не буде змінено: ${rest.join('; ')}` : '');
    note = `Агент підготував відновлення доступу (увімкнення облікових записів AD):\n* ` + lines.join('\n* ')
      + (rest.length ? `\n\nНе буде змінено, потрібна перевірка людиною:\n* ` + rest.join('\n* ') : '')
      + `\n\nДублікати в OU «Уволенные» не чіпаю. Щоб виконати, учасник «IT Адміни» (не автор заявки) пише в задачі коментар «Погоджую»; виконавцем стане той, хто погодив. Через ${cfg.pending_days} днів без підтвердження дію скасовано.`;
  } else {
    outcome = 'escalate';
    details = rest.join('; ') || 'невідома причина';
    note = `Агент: автоматично не обробляю. Причина: ${details}. Передано адміністраторам.`;
  }
  if (t.dry) note = `DRY RUN (змін не внесено). ` + (t.plan.length ? `Агент підготував би відновлення доступу і чекав би «Погоджую»:\n* ${lines.join('\n* ')}` + (rest.length ? `\nНе буде змінено: ${rest.join('; ')}` : '') : `Агент передав би задачу адміністраторам. Причина: ${details}.`);
  return { json: { ticket_id: t.id, kind: 'ad_restore', note, private: true, assign: !t.dry, logins: t.plan.map(p => p.login).join(','),
                   outcome, details, payload, dry_run: t.dry, at: new Date().toISOString() } };
});
"""

MATCH_JS = r"""
const cfg = $('Config').first().json;
const dry = cfg.dry_run === true || cfg.dry_run === 'true';
// у DRY RUN дивимось на найновіший запис (і сухий, і бойовий), у бойовому режимі лише бойові
const last = {}, newest = {};
for (const { json: r } of $input.all()) {
  if (!r.ticket_id) continue;
  if (!newest[r.ticket_id] || String(r.at) > String(newest[r.ticket_id].at)) newest[r.ticket_id] = r;
  if (r.dry_run === true) continue;
  if (!last[r.ticket_id] || String(r.at) > String(last[r.ticket_id].at)) last[r.ticket_id] = r;
}
const out = [], SL = [];
for (const r of Object.values(dry ? newest : last)) {
  if (r.kind !== 'ad_restore' || r.outcome !== 'awaiting_approval') continue;
  let p;
  try { p = JSON.parse(r.payload); } catch (e) { continue; }
  const logins = (p.users || []).map(u => String(u.login).replace(/[*()\\\u0000]/g, '')).filter(Boolean);
  if (!logins.length || SL.length + logins.length > 16) continue;  // не вміщається в один пошук: наступний запуск
  SL.push(...logins);
  out.push({ json: { ticket_id: r.ticket_id, plan: p, prepared_at: r.at, dry_run: dry } });
}
while (SL.length < 16) SL.push('__none__');
if (out.length) out[0].json.slots = SL;
return out;
"""

APPLY_FILTER = "=(&(objectClass=user)(|" + "".join("(sAMAccountName={{ $('Code: Match Pending').first().json.slots[%d] }})" % i for i in range(16)) + "))"

APPLY_DECIDE_JS = r"""
const cfg = $('Config').first().json;
const scope = ',' + String(cfg.scope_dn).toLowerCase();
const protectedGroups = String(cfg.protected_groups).toLowerCase().split(',').map(s => s.trim()).filter(Boolean);
const excluded = String(cfg.excluded_ou).toLowerCase().split(';').map(s => s.trim()).filter(Boolean);
const words = String(cfg.approve_words).toLowerCase().split(',').map(s => s.trim()).filter(Boolean);
const maxAge = Number(cfg.pending_days) * 86400000;
const admins = new Set((($('[Redmine] Get IT Admins').first().json.users) || []).map(u => String(u.id)));
const one = v => Array.isArray(v) ? v[0] : v;
const ad = $input.all().map(i => i.json).filter(j => j.sAMAccountName);
const pend = $('Code: Match Pending').all();
const hist = $('[Redmine] Get Ticket History').all();
const out = [];
pend.forEach(({ json: t }, i) => {
  const r = { ticket_id: t.ticket_id, plan: t.plan, prepared_at: t.prepared_at, dry_run: t.dry_run, action: 'escalate', reason: '' };
  const h = hist[i] && hist[i].json || {};
  const issue = h.issue || h;
  if (!issue.id) { out.push({ json: { ...r, reason: 'не вдалося прочитати заявку' } }); return; }
  const author = String(issue.author && issue.author.id);
  if ((issue.status && issue.status.is_closed) || ['17', '21'].includes(String(issue.status && issue.status.id))) {
    out.push({ json: { ...r, action: 'cancel', reason: 'задачу закрито без підтвердження' } }); return;
  }
  const isWord = n => words.includes(String(n || '').trim().toLowerCase().replace(/[.!\s]+$/, ''));
  const notes = (issue.journals || []).filter(x => String(x.created_on) > String(t.prepared_at) && isWord(x.notes));
  const ok = notes.filter(x => admins.has(String(x.user && x.user.id)) && String(x.user.id) !== author);
  if (!ok.length) {
    if (notes.length) { out.push({ json: { ...r, reason: `підтвердження написав ${notes[0].user.name}, але він не з «IT Адміни» або є автором заявки` } }); return; }
    if (Date.now() - Date.parse(t.prepared_at) > maxAge) { out.push({ json: { ...r, action: 'cancel', reason: `немає підтвердження понад ${cfg.pending_days} днів` } }); return; }
    return;  // ще чекаємо
  }
  const base = { ...r, approved_by: ok[0].user.name, approver_id: ok[0].user.id };
  // перед увімкненням ще раз звіряємо кожен обліковий запис з планом
  for (const u of (t.plan.users || [])) {
    const row = { ...base, login: u.login, dn: u.dn, name: u.name };
    const hits = ad.filter(a => String(one(a.sAMAccountName)).toLowerCase() === u.login);
    const bad = reason => out.push({ json: { ...row, action: 'skip', reason: `${u.login}: ${reason}` } });
    if (hits.length !== 1) { bad('не знайдено в AD'); continue; }
    const a = hits[0], dn = String(a.dn);
    if (dn !== u.dn) { bad('в AD змінився DN після підготовки'); continue; }
    if (!(',' + dn.toLowerCase()).endsWith(scope)) { bad('поза дозволеним OU'); continue; }
    if (excluded.some(x => (',' + dn.toLowerCase()).includes(',' + x + ','))) { bad('обліковий запис в OU «Уволенные»'); continue; }
    const groups = [].concat(a.memberOf || []).map(g => String(g).toLowerCase());
    if (groups.some(g => protectedGroups.some(p => g.startsWith('cn=' + p + ',')))) { bad('привілейована група'); continue; }
    const uac = parseInt(one(a.userAccountControl), 10) || 0;
    const locked = (Number(one(a.lockoutTime)) || 0) > 0;
    if (!(uac & 2) && !locked) { out.push({ json: { ...row, action: 'already', reason: `${u.login}: уже активний` } }); continue; }
    out.push({ json: { ...row, action: 'enable', new_uac: String(uac & ~2) } });
  }
});
return out;
"""

APPLY_REPORT_JS = HELPERS + r"""
const cfg = $('Config').first().json;
const g = {};
for (const { json: j } of $input.all()) {
  const t = g[j.ticket_id] = g[j.ticket_id] || { id: j.ticket_id, dry: j.dry_run, plan: j.plan, approved_by: j.approved_by, approver_id: j.approver_id, ok: [], bad: [], top: null };
  if (j.action === 'cancel' || (j.action === 'escalate' && !j.login)) t.top = j;
  else if (j.action === 'enable' && j.done === 'yes') t.ok.push(j.login);
  else if (j.action === 'enable' && j.done === 'no') t.bad.push(`${j.login}: помилка AD (${j.error})`);
  else if (j.action === 'enable') t.ok.push(j.login + ' (сухий запуск)');
  else if (j.action === 'already') t.ok.push(j.login + ' (уже був активний)');
  else t.bad.push(j.reason);
}
return Object.values(g).map(t => {
  const all = (t.plan.users || []).map(u => u.login).join(',');
  let note, outcome, close = false, assign = false, pub = false, details;
  if (t.top && t.top.action === 'cancel') {
    outcome = t.dry ? 'dry_cancelled' : 'cancelled'; details = t.top.reason;
    note = `Агент: відновлення доступу скасовано (${details}). Якщо воно ще потрібне, створіть нову заявку.`;
  } else if (t.top) {
    outcome = t.dry ? 'dry_escalate' : 'escalate'; assign = !t.dry; details = t.top.reason;
    note = `Агент: відновлення доступу не виконано. Причина: ${details}. Потрібна перевірка людиною.`;
  } else if (t.dry) {
    outcome = 'dry_applied'; details = t.ok.join(', ') + (t.bad.length ? ` | пропустив би: ${t.bad.join('; ')}` : '');
    note = `DRY RUN (змін не внесено). Агент увімкнув би облікові записи: ${t.ok.join(', ') || '(жодного)'}${t.bad.length ? '. Пропустив би: ' + t.bad.join('; ') : ''}.`;
  } else if (!t.bad.length) {
    outcome = 'applied'; close = true; pub = true; details = `увімкнено: ${t.ok.join(', ')}, підтвердив ${t.approved_by}`;
    note = polite(`Облікові записи увімкнено: ${t.ok.join(', ')}. Якщо потрібно змінити пароль, скористайтеся порталом ${cfg.portal_url}`,
      `The accounts have been enabled: ${t.ok.join(', ')}. If you need to change the password, use the portal ${cfg.portal_url}`, t.id);
  } else {
    outcome = 'escalate'; assign = true; details = `не вдалося: ${t.bad.join('; ')}` + (t.ok.length ? `; виконано: ${t.ok.join(', ')}` : '');
    note = `Агент: відновлення доступу виконано не повністю. ${details}. Потрібна перевірка людиною.`;
  }
  return { json: { ticket_id: t.id, kind: 'ad_restore', note, private: !pub, close, assign, approver_id: close ? t.approver_id : undefined,
                   logins: all, outcome, details, payload: JSON.stringify(t.plan), dry_run: t.dry, at: new Date().toISOString() } };
});
"""


def _start(rm_id, rm_name, ldap_id, ldap_name, table_id):
    f = Flow()
    return f, {"redmineApi": {"id": rm_id, "name": rm_name}}, {"ldap": {"id": ldap_id, "name": ldap_name}}, {"__rl": True, "mode": "id", "value": table_id}


def build_restore(rm_id, rm_name, ldap_id, ldap_name, table_id):
    f, rmc, ldc, table = _start(rm_id, rm_name, ldap_id, ldap_name, table_id)
    node, link, nodes, conn = f.node, f.link, f.nodes, f.conn
    RM = "n8n-nodes-redmine.redmine"
    cfgv = lambda k: "={{ $('Config').first().json.%s }}" % k
    node("Sticky Note", "n8n-nodes-base.stickyNote", {"content": (
        "## Автоматизатор: AD Restore\n"
        "Інструмент диспетчера: заявки «відновіть/увімкніть доступ людям зі списку» (тип ad_restore визначає ІІ за змістом заявки).\n"
        "Знаходить кожну людину в AD (логін, пошта, ім'я+прізвище), відкидає OU «Уволенные», перевіряє OU і привілейовані групи,\n"
        "пише приватну нотатку з планом. Вмикає облікові записи флоу AD Restore Apply після «Погоджую» від IT Адміна.\n\n"
        "**DRY_RUN** (Config): true = нічого не змінює."), "height": 220, "width": 640}, -200, -300)
    f.every_5_min()
    node("Config", "n8n-nodes-base.set", {"assignments": {"assignments": [
        {"id": "a1", "name": "dry_run", "value": True, "type": "boolean"},
        {"id": "a2", "name": "project_id", "value": "<PROJECT_ID>", "type": "string"},
        {"id": "a3", "name": "tracker_id", "value": "<TRACKER_ID>", "type": "string"},
        {"id": "a4", "name": "allowed_author_ids", "value": "<COORDINATOR_IDS>", "type": "string"},
        {"id": "a5", "name": "scope_dn", "value": SCOPE, "type": "string"},
        {"id": "a6", "name": "excluded_ou", "value": EXCLUDED, "type": "string"},
        {"id": "a7", "name": "protected_groups", "value": "Domain Admins,Enterprise Admins,Administrators,Schema Admins", "type": "string"},
        {"id": "a8", "name": "max_users", "value": 10, "type": "number"},
        {"id": "a9", "name": "pending_days", "value": 7, "type": "number"},
        {"id": "a10", "name": "admins_group_id", "value": "35", "type": "string"}]}, "options": {}}, 220, 0, ver=3.4)
    f.table_get("[Data Table] Get Processed", table, 440)
    node("[Redmine] Get New Tickets", RM, {"operation": "getAll", "returnAll": True, "filters": {
         "project_id": cfgv("project_id"), "tracker_id": cfgv("tracker_id"), "status_id": "1"}, "options": {}}, 660, 0, credentials=rmc)
    node("Code: Parse Tickets", "n8n-nodes-base.code", {"jsCode": PARSE_JS.strip()}, 880, 0, ver=2)
    node("[AD] Search Users", "n8n-nodes-base.ldap", {"baseDN": "DC=example,DC=com", "searchFor": "custom", "customFilter": FILTER,
         "returnAll": True, "options": {"scope": "sub", "attributes": ["sAMAccountName", "givenName", "sn", "userAccountControl", "memberOf", "lockoutTime"]}},
         1100, 0, credentials=ldc, executeOnce=True, alwaysOutputData=True)
    node("Code: Decide AD Action", "n8n-nodes-base.code", {"jsCode": DECIDE_JS.strip()}, 1320, 0, ver=2)
    node("Code: Build Report", "n8n-nodes-base.code", {"jsCode": REPORT_JS.strip()}, 1540, 0, ver=2)
    f.update_ticket(rmc, 1760, issue_type="", approver=True)
    f.log_result(table, 1980)
    link("[Redmine] Update Ticket", "[Data Table] Log Result")
    for a, b in [("Every 5 Min", "Config"), ("Config", "[Data Table] Get Processed"), ("[Data Table] Get Processed", "[Redmine] Get New Tickets"),
                 ("[Redmine] Get New Tickets", "Code: Parse Tickets"), ("Code: Parse Tickets", "[AD] Search Users"),
                 ("[AD] Search Users", "Code: Decide AD Action"), ("Code: Decide AD Action", "Code: Build Report"),
                 ("Code: Build Report", "[Redmine] Update Ticket")]:
        link(a, b)
    return {"name": "Автоматизатор: AD Restore", "nodes": nodes, "connections": conn, "settings": {"executionOrder": "v1"}}


def build_apply(rm_id, rm_name, ldap_id, ldap_name, table_id):
    f, rmc, ldc, table = _start(rm_id, rm_name, ldap_id, ldap_name, table_id)
    node, link, nodes, conn = f.node, f.link, f.nodes, f.conn
    RM = "n8n-nodes-redmine.redmine"
    mark = lambda done: mark_params("Code: Decide Apply", done)
    node("Sticky Note", "n8n-nodes-base.stickyNote", {"content": (
        "## Автоматизатор: AD Restore Apply\n"
        "Кожні 5 хв перевіряє заявки, для яких AD Restore підготував відновлення доступу (аудит: ad_restore / awaiting_approval).\n"
        "Після «Погоджую» від учасника «IT Адміни» (не автора) знову звіряє кожен обліковий запис в AD і вмикає його\n"
        "(userAccountControl без ACCOUNTDISABLE, lockoutTime=0). Виконавцем задачі стає той, хто погодив.\n"
        "Закрита задача або 7 днів без підтвердження = скасовано.\n\n"
        "**DRY_RUN** (Config): true = нічого не змінює."), "height": 230, "width": 640}, -200, -300)
    f.every_5_min()
    node("Config", "n8n-nodes-base.set", {"assignments": {"assignments": [
        {"id": "a1", "name": "dry_run", "value": True, "type": "boolean"},
        {"id": "a2", "name": "approve_words", "value": "погоджую,підтверджую", "type": "string"},
        {"id": "a3", "name": "pending_days", "value": 7, "type": "number"},
        {"id": "a4", "name": "resolved_status_id", "value": "17", "type": "string"},
        {"id": "a5", "name": "admins_group_id", "value": "35", "type": "string"},
        {"id": "a6", "name": "scope_dn", "value": SCOPE, "type": "string"},
        {"id": "a7", "name": "excluded_ou", "value": EXCLUDED, "type": "string"},
        {"id": "a8", "name": "protected_groups", "value": "Domain Admins,Enterprise Admins,Administrators,Schema Admins", "type": "string"},
        {"id": "a9", "name": "portal_url", "value": PORTAL, "type": "string"}]}, "options": {}}, 220, 0, ver=3.4)
    f.table_get("[Data Table] Get Log", table, 440)
    node("Code: Match Pending", "n8n-nodes-base.code", {"jsCode": MATCH_JS.strip()}, 660, 0, ver=2)
    node("[Redmine] Get Ticket History", RM, {"operation": "get", "issueId": "={{ $json.ticket_id }}", "include": ["journals"], "options": {}},
         880, 0, credentials=rmc)
    node("[Redmine] Get IT Admins", RM, {"resource": "user", "operation": "getAll", "returnAll": True,
         "filters": {"group_id": "={{ $('Config').first().json.admins_group_id }}", "status": "1"}, "options": {}}, 1100, 0,
         credentials=rmc, executeOnce=True, alwaysOutputData=True)
    node("[AD] Search Users", "n8n-nodes-base.ldap", {"baseDN": "DC=example,DC=com", "searchFor": "custom", "customFilter": APPLY_FILTER,
         "returnAll": True, "options": {"scope": "sub", "attributes": ["sAMAccountName", "userAccountControl", "memberOf", "lockoutTime"]}},
         1320, 0, credentials=ldc, executeOnce=True, alwaysOutputData=True)
    node("Code: Decide Apply", "n8n-nodes-base.code", {"jsCode": APPLY_DECIDE_JS.strip()}, 1540, 0, ver=2)
    node("Apply Now?", "n8n-nodes-base.if", {"conditions": {"options": {"caseSensitive": True, "leftValue": "", "typeValidation": "strict", "version": 2},
         "conditions": [{"id": "c1", "leftValue": "={{ $json.action === 'enable' && !$json.dry_run }}", "rightValue": "",
                         "operator": {"type": "boolean", "operation": "true", "singleValue": True}}], "combinator": "and"}, "options": {}},
         1760, 0, ver=2.2)
    node("[AD] Enable Account", "n8n-nodes-base.ldap", {"operation": "update", "dn": "={{ $json.dn }}",
         "attributes": {"replace": [{"id": "userAccountControl", "value": "={{ $json.new_uac }}"}, {"id": "lockoutTime", "value": "0"}]}},
         1980, -160, credentials=ldc, onError="continueErrorOutput")
    node("Mark Done", "n8n-nodes-base.set", mark("yes"), 2200, -240, ver=3.4)
    node("Mark Failed", "n8n-nodes-base.set", mark("no"), 2200, -80, ver=3.4)
    node("Merge Results", "n8n-nodes-base.merge", {"numberInputs": 3}, 2420, 0, ver=3.2)
    node("Code: Build Report", "n8n-nodes-base.code", {"jsCode": APPLY_REPORT_JS.strip()}, 2640, 0, ver=2)
    f.update_ticket(rmc, 2860, issue_type="Восстановление доступа", approver=True)
    f.log_result(table, 3080)
    link("[Redmine] Update Ticket", "[Data Table] Log Result")
    for a, b in [("Every 5 Min", "Config"), ("Config", "[Data Table] Get Log"), ("[Data Table] Get Log", "Code: Match Pending"),
                 ("Code: Match Pending", "[Redmine] Get Ticket History"), ("[Redmine] Get Ticket History", "[Redmine] Get IT Admins"),
                 ("[Redmine] Get IT Admins", "[AD] Search Users"), ("[AD] Search Users", "Code: Decide Apply"), ("Code: Decide Apply", "Apply Now?"),
                 ("Merge Results", "Code: Build Report"), ("Code: Build Report", "[Redmine] Update Ticket")]:
        link(a, b)
    link("Apply Now?", "[AD] Enable Account", 0)
    link("Apply Now?", "Merge Results", 1, 2)
    link("[AD] Enable Account", "Mark Done", 0)
    link("[AD] Enable Account", "Mark Failed", 1)
    link("Mark Done", "Merge Results", 0, 0)
    link("Mark Failed", "Merge Results", 0, 1)
    for n in nodes:  # повторюємо лише читання; запис в AD і коментар не повторюємо
        if n["name"] in ("[Redmine] Get Ticket History", "[Redmine] Get IT Admins"):
            n.update({"retryOnFail": True, "maxTries": 3, "waitBetweenTries": 5000})
    return {"name": "Автоматизатор: AD Restore Apply", "nodes": nodes, "connections": conn, "settings": {"executionOrder": "v1"}}
