"""Спільні частини білдерів флоу: одне місце замість копій у кожному build_*.py.

  * Flow: список вузлів і зв'язків (node, link) та типові вузли агента (розклад, читання аудиту, оновлення заявки, запис в аудит);
  * SALUTE_JS / HELPERS_JS: звертання до автора заявки і ввічлива публічна відповідь (JS для Code-вузлів);
  * mark_params: вузли «Mark Done / Mark Failed»;
  * stable_ids: стабільні id вузлів (повторна збірка не змінює JSON без причини).
Зміна тут змінює всі флоу одразу: після правки зібрати все (python tools/flows.py build) і звірити з живими (python tools/flows.py diff).
"""
import uuid

RM = "n8n-nodes-redmine.redmine"
AUDIT_COLS = [("ticket_id", "number"), ("kind", "string"), ("logins", "string"), ("outcome", "string"), ("dry_run", "boolean"),
              ("details", "string"), ("at", "string"), ("payload", "string")]
ISSUE_TYPE_FIELD = "92"  # кастомне поле Redmine «Issue type», ставиться при закритті заявки
_NS = uuid.UUID("5b0f5a54-3c0e-4f0a-9c55-0d3f6e1a7c21")

# saluteOf(t): як звертається автор заявки, якою мовою пише і як його звати
SALUTE_JS = r"""
const saluteOf = t => {  // як звертається автор заявки, якою мовою пише і як його звати
  const desc = String(t.description || '');
  const strip = x => String(x || '').replace(/https?:\/\/\S+|\S+@\S+|\b[\w-]+(?:[._][\w-]+)+\b/g, ' ');
  const txt = strip(desc).length >= 15 ? strip(desc) : strip(String(t.subject || '') + ' ' + desc);
  const cyr = (txt.match(/[\u0400-\u04FF]/g) || []).length, lat = (txt.match(/[A-Za-z]/g) || []).length;
  const lang = lat >= 8 && cyr * 10 < lat ? 'en' : 'uk';  // англійська, якщо кирилиці майже немає
  const s = (desc || String(t.subject || '')).toLowerCase().replace(/^[^\p{L}\p{N}]+/u, '').slice(0, 80);
  let hi;
  if (lang === 'en') hi = /^good\s+morning/.test(s) ? 'Good morning' : /^good\s+afternoon/.test(s) ? 'Good afternoon' : /^good\s+evening/.test(s) ? 'Good evening' : /^hi\b/.test(s) ? 'Hi' : 'Hello';
  else if (/^(доброго\s+ранку|добрий\s+ранок|доброе\s+утро)/.test(s)) hi = 'Доброго ранку';
  else if (/^(добрий\s+день|доброго\s+дня|добрый\s+день)/.test(s)) hi = 'Добрий день';
  else if (/^(добрий\s+вечір|доброго\s+вечора|добрый\s+вечер)/.test(s)) hi = 'Добрий вечір';
  else if (/^(вітаю|здрастуйте|здравствуйте)/.test(s)) hi = 'Вітаю';
  else hi = 'Привіт';
  const nm = String((t.author && t.author.name) || '').trim().split(/\s+/);
  const name = nm.length === 2 && /^[\p{L}'’-]+$/u.test(nm[1]) ? nm[1] : '';  // у Redmine ім'я у форматі «Прізвище Ім'я»; інші формати без імені
  return { lang, hi, name };
};
"""

# saluteOf + polite(uk, en, ticket_id): публічна відповідь мовою заявки з привітанням і побажанням
HELPERS_JS = SALUTE_JS + r"""const _kh = Number(new Intl.DateTimeFormat('en-GB', { timeZone: 'Europe/Kyiv', hour: 'numeric', hourCycle: 'h23' }).format(new Date()));
// звертання, мова й ім'я автора: з Code: Parse Tickets (флоу-інструменти) або з тексту заявки (флоу Apply)
const _salOf = id => {
  try { const p = $('Code: Parse Tickets').all().find(x => String(x.json.ticket_id) === String(id)); if (p && p.json.salute) return p.json.salute; } catch (e) {}
  try { for (const { json: h } of $('[Redmine] Get Ticket History').all()) { const i = h.issue || h; if (String(i.id) === String(id)) return saluteOf(i); } } catch (e) {}
  return { lang: 'uk', hi: 'Привіт', name: '' };
};
// лише для публічних відповідей людям (укр. або англ. за мовою заявки); приватні нотатки для адміністраторів без привітань
const polite = (uk, en, id) => {
  const s = _salOf(id), nm = s.name ? ', ' + s.name : '';
  return s.lang === 'en'
    ? `${s.hi}${nm}! Thank you for your request.\n\n${en || uk}\n\n${_kh < 18 ? 'Have a nice day!' : 'Have a nice evening!'}`
    : `${s.hi}${nm}! Дякуємо за звернення.\n\n${uk}\n\n${_kh < 18 ? 'Гарного дня!' : 'Гарного вечора!'}`;
};
"""


def schema(cols):
    return [{"id": c, "displayName": c, "required": False, "defaultMatch": False, "display": True, "type": t, "canBeUsedToMatch": True} for c, t in cols]


def mark_params(source, done, detailed=False):
    """Параметри Set-вузла «Mark Done» (done='yes') / «Mark Failed» (done='no'): рішення з вузла source + результат дії."""
    err = "String($json.error && ($json.error.message || $json.error) || 'невідома помилка')" if detailed else "String($json.error || 'невідома помилка')"
    return {"mode": "raw", "jsonOutput": "={{ JSON.stringify({ ...$('%s').item.json, done: '%s', error: %s }) }}" % (source, done, err if done == "no" else "''"),
            "options": {}}


def stable_ids(wf):
    """id вузла = uuid5(назва флоу / назва вузла): однаковий при кожній збірці."""
    for n in wf["nodes"]:
        n["id"] = str(uuid.uuid5(_NS, wf["name"] + "/" + n["name"]))
    return wf


class Flow:
    def __init__(self):
        self.nodes, self.conn = [], {}

    def node(self, name, type_, params, x, y, ver=1, credentials=None, **extra):
        n = {"parameters": params, "type": type_, "typeVersion": ver, "position": [x, y], "id": str(uuid.uuid4()), "name": name}
        if credentials:
            n["credentials"] = credentials
        n.update(extra)
        self.nodes.append(n)

    def link(self, a, b, out=0, inp=0, kind="main"):
        m = self.conn.setdefault(a, {}).setdefault(kind, [])
        while len(m) <= out:
            m.append([])
        m[out].append({"node": b, "type": kind, "index": inp})

    def every_5_min(self):
        self.node("Every 5 Min", "n8n-nodes-base.scheduleTrigger", {"rule": {"interval": [{"field": "minutes", "minutesInterval": 5}]}}, 0, 0, ver=1.2)

    def table_get(self, name, table, x, y=0):
        """Усі рядки таблиці аудиту (вузол віддає дані, навіть коли таблиця порожня)."""
        self.node(name, "n8n-nodes-base.dataTable", {"resource": "row", "operation": "get", "dataTableId": table,
                  "returnAll": True, "matchType": "anyCondition", "filters": {}}, x, y, ver=1.1, alwaysOutputData=True)

    def update_ticket(self, cred, x, y=0, issue_type=None, approver=False):
        """Коментар у заявку. issue_type: значення поля «Issue type» при закритті (None = флоу заявку не закриває).
        approver=True: виконавцем стає той, хто написав «Погоджую» (approver_id), якщо заявку не передано групі."""
        assign = "={{ $json.assign ? $('Config').first().json.admins_group_id : %s }}" % ("($json.approver_id || undefined)" if approver else "undefined")
        fields = {"assigned_to_id": assign}
        if issue_type is not None:
            fields = {"customFields": {"field": [{"id": ISSUE_TYPE_FIELD, "value": "={{ $json.close ? '%s' : '' }}" % issue_type}]},
                      "status_id": "={{ $json.close ? $('Config').first().json.resolved_status_id : undefined }}",
                      "assigned_to_id": assign}
        self.node("[Redmine] Update Ticket", RM, {"operation": "update", "issueId": "={{ $json.ticket_id }}", "notes": "={{ $json.note }}",
                  "private_notes": "={{ $json.private }}", "additionalFields": fields, "options": {}}, x, y, credentials=cred, onError="continueRegularOutput")

    def log_result(self, table, x, y=0):
        """Рядок аудиту з вузла «Code: Build Report»."""
        self.node("[Data Table] Log Result", "n8n-nodes-base.dataTable", {"resource": "row", "operation": "insert", "dataTableId": table, "columns": {
            "mappingMode": "defineBelow", "matchingColumns": [],
            "value": {c: "={{ $('Code: Build Report').item.json.%s }}" % c for c, _ in AUDIT_COLS},
            "schema": schema(AUDIT_COLS)}, "options": {}}, x, y, ver=1.1)
