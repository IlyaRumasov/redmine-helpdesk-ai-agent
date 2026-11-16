"""Реєстр усіх флоу агента: одна точка для збірки, звірки з живим n8n і викладки (замість окремих deploy_*.py і patch_*_live.py).

python tools/flows.py list                 що є: ключ, файл, живий id, стан
python tools/flows.py build [key ...]      зібрати workflows/*.json із заглушками (для репозиторію)
python tools/flows.py diff [key ...]       зібрати з бойовими кредами і порівняти з живим флоу (нічого не змінює)
python tools/flows.py push key [--live]    викласти один флоу: нового немає -> створити ВИМКНЕНИМ (dry_run=true);
                                           неактивний -> оновити; активний -> лише з --live (копія в C:\\Claude\\_backups)
python tools/flows.py push key --copy      те саме, але з копією «[COPY] назва» поруч (репетиція викладки; копію потім видалити)

Під час оновлення живого флоу зберігаються: значення вузла Config, креденшели вузлів, id вузлів, налаштування флоу.
Новий тип заявки = білдер + один рядок у FLOWS. Окремий скрипт викладки чи патч не потрібен.
"""
import copy, difflib, json, sys
from datetime import datetime
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import stable_ids
from subflow import to_subworkflow

ROOT = Path(__file__).resolve().parent.parent
BACKUPS = Path(r"C:\Claude\_backups")
PROJECT, TRACKER = "149", "15"
ADVISOR_TOOLS = {"ticket": "advisor-ticket", "similar": "advisor-similar", "policies": "advisor-policies", "ad": "advisor-ad-user",
                 "google": "advisor-google-guest", "glpi": "advisor-glpi"}


class Ctx:
    """Аргументи білдерів: заглушки (для репозиторію) або бойові значення з local_settings.json і живого n8n."""
    PH = {"rm": ("<REDMINE_CRED>", "Redmine <ENV> account"), "ld": ("<LDAP_CRED>", "LDAP service account"),
          "ht": ("<REDMINE_HTTP_CRED>", "Redmine HTTP header auth"), "gg": ("<GOOGLE_SA_CRED>", "Google service account"),
          "sm": ("<SMTP_CRED>", "IT mailbox SMTP"), "gem": ("<GEMINI_CRED>", "Google Gemini API"), "hz": ("<HETZNER_CRED>", "Hetzner Cloud"),
          "glpi": ("<ID>", "<NAME>", "<GLPI_URL>"), "table": "<AUDIT_TABLE>"}

    def __init__(self, real, live=None):
        self.real, self.live = real, live or {}
        if real:
            from settings import S
            self.S = S
            t = lambda k: tuple(S[k].values())
            self.rm, self.ld, self.ht, self.gg, self.gem = t("prod_redmine_cred"), t("ldap_cred"), t("prod_redmine_http_cred"), t("google_cred"), t("gemini_cred")
            self.sm = tuple(S.get("smtp_cred", {"id": "", "name": ""}).values())
            self.hz = tuple(S.get("hetzner_cred", {"id": "<HETZNER_CRED>", "name": "Hetzner Cloud"}).values())
            self.glpi = (*S["glpi_cred"].values(), S["glpi_url"])
            self.table = S["prod_table"]
        else:
            for k, v in self.PH.items():
                setattr(self, k, v)

    def ph(self, **over):
        """Той самий контекст, але з іншими заглушками (деякі білдери історично мають свої назви заглушок)."""
        if self.real:
            return self
        c = copy.copy(self)
        for k, v in over.items():
            setattr(c, k, v)
        return c

    def flow(self, key, placeholder):
        """id іншого флоу: заглушка або id живого флоу за ключем реєстру."""
        if not self.real:
            return placeholder
        w = self.live.get(live_name(key))
        return w["id"] if w else placeholder

    def val(self, skey, placeholder):
        return self.S.get(skey, placeholder) if self.real else placeholder


def _advisor_tool(name):
    def b(c):
        import build_advisor_tools as BT
        c = c.ph(rm=("<ID>", "<NAME>"), ld=("<ID>", "<NAME>"), gg=("<ID>", "<NAME>"), gem=("<GEMINI_CRED>", "<NAME>"))
        return BT.build_all({"rm": c.rm, "gem": dict(zip(("id", "name"), c.gem)), "ldap": c.ld, "google": c.gg, "glpi": c.glpi})[name]
    return b


def _agent(c):
    import build_advisor_agent as BA
    c = c.ph(rm=("<ID>", "<NAME>"), gem=("<GEMINI_CRED>", "<NAME>"))
    return BA.build(*c.rm, *c.gem, c.table, {k: c.flow(n, f"<TOOL_{k.upper()}_ID>") for k, n in ADVISOR_TOOLS.items()})


def _m(mod, fn="build"):
    return getattr(__import__(mod), fn)


# ключ: (файл у workflows/, збирач(c) -> флоу, tool: викладається як під-воркфлоу диспетчера, cfg: значення Config для НОВОГО флоу)
FLOWS = {
    "dispatcher": ("support-agent-dispatcher.json", lambda c: _m("build_dispatcher")(
        *c.rm, *c.gem, c.table, c.flow("unlock", "<TOOL_UNLOCK_ID>"), c.flow("ad", "<TOOL_AD_ID>"), c.flow("guest", "<TOOL_GUEST_ID>"),
        c.flow("ad_restore", "<TOOL_RESTORE_ID>")), False, {}),
    "unlock": ("support-agent-redmine-unlock.json", lambda c: _m("build_unlock")(*c.rm, c.table), True, {}),
    "ad": ("support-agent-ad-account.json", lambda c: _m("build_ad")(*c.rm, *c.ld, c.table), True, {}),
    "guest": ("support-agent-google-guest.json", lambda c: _m("build_guest")(*c.rm, *c.ld, *c.gg, *c.sm, c.table), True, {}),
    "ad_restore": ("support-agent-ad-restore.json", lambda c: _m("build_ad_restore", "build_restore")(*c.rm, *c.ld, c.table), True, {}),
    "apply": ("support-agent-apply-approved.json", lambda c: _m("build_apply")(*c.rm, *c.ld, c.table), False, {}),
    "guest_apply": ("support-agent-google-guest-apply.json", lambda c: _m("build_guest_apply")(*c.rm, *c.gg, *c.sm, c.table), False, {}),
    "ad_restore_apply": ("support-agent-ad-restore-apply.json", lambda c: _m("build_ad_restore", "build_apply")(*c.rm, *c.ld, c.table), False, {}),
    "group": ("support-agent-redmine-group.json", lambda c: _m("build_group")(*c.rm, *c.ht, c.table), False, {}),
    "group_apply": ("support-agent-redmine-group-apply.json", lambda c: _m("build_group_apply")(*c.rm, *c.ht, c.table), False, {}),
    "cvat": ("support-agent-cvat.json", lambda c: _m("build_cvat")(*c.rm, *c.ht, c.table, *c.hz), False, {}),
    "cvat_apply": ("support-agent-cvat-apply.json", lambda c: _m("build_cvat_apply")(
        *c.rm, *c.ht, c.table, *c.hz, c.val("cvat_deploy_flow_id", "<DEPLOY_FLOW_ID>"), c.val("hetzner_tool_id", "<HETZNER_TOOL_ID>")), False, {}),
    "offboarding_now": ("support-agent-offboarding-now.json", lambda c: _m("build_offboarding_now")(
        *c.ph(ht=("<REDMINE_HTTP_CRED>", "Redmine HTTP")).ht, *c.rm, c.table, c.val("linear_offboarding_id", "<LINEAR_OFFBOARDING_ID>"),
        c.val("admin_offboarding_id", "<ADMIN_OFFBOARDING_ID>"), c.val("equipment_check_id", "<EQUIPMENT_CHECK_ID>")), False, {"project_id": "prod_leaver_project"}),
    **{n: (n + ".json", _advisor_tool(n), False, {}) for n in ADVISOR_TOOLS.values()},
    "advisor_agent": ("advisor-agent.json", _agent, False, {"max_per_run": "1"}),
    "advisor_feedback": ("support-agent-advisor-feedback.json", lambda c: _m("build_advisor_feedback")(
        *c.rm, c.table, c.val("feedback_table", "<FEEDBACK_TABLE>")), False, {}),
    "kb_refresh": ("kb-weekly-refresh.json", lambda c: _m("build_kb_refresh")(
        *c.rm, *c.ph(gem=("<GEMINI_CRED>", "<GEMINI_NAME>")).gem, c.val("names_table", "<NAME_TOKENS_TABLE>")), False, {}),
}
_NAMES = {}


def live_name(key):
    """Назва флоу в n8n: для інструментів диспетчера з хвостом « (інструмент)»."""
    if key not in _NAMES:
        _NAMES[key] = build(key, Ctx(False))["name"]
    return _NAMES[key]


def build(key, c):
    _, fn, tool, _ = FLOWS[key]
    wf = fn(c)
    return stable_ids(to_subworkflow(wf) if tool else wf)


def write_repo(keys):
    for k in keys:
        f = ROOT / "workflows" / FLOWS[k][0]
        wf = stable_ids(FLOWS[k][1](Ctx(False)))      # у репозиторії інструменти лежать у «одиночному» вигляді (з розкладом), як і раніше
        f.write_text(json.dumps(wf, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"{k:22s} {len(wf['nodes']):3d} вузлів -> workflows/{f.name}")


def fetch_live():
    from n8n_tmp import call
    return {w["name"]: w for w in call("GET", "/api/v1/workflows?limit=250")["data"] if not w.get("isArchived")}


def _cfg(n):
    return n["parameters"]["assignments"]["assignments"]


def merge(wf, live):
    """Збірка + те, що належить живому флоу: значення Config, креденшели, id вузлів, налаштування."""
    out = copy.deepcopy(wf)
    L = {n["name"]: n for n in live["nodes"]}
    for n in out["nodes"]:
        o = L.get(n["name"])
        if not o:
            continue
        n["id"] = o["id"]
        for k in ("credentials", "webhookId"):
            if k in o:
                n[k] = copy.deepcopy(o[k])
        if n["name"] == "Config" and "assignments" in n["parameters"]:
            mine, theirs = {a["name"]: a for a in _cfg(n)}, {a["name"]: a for a in _cfg(o)}
            for name, a in mine.items():
                if name in theirs:
                    a.update(value=theirs[name]["value"], type=theirs[name].get("type", a.get("type")))
            _cfg(n).extend(copy.deepcopy(a) for name, a in theirs.items() if name not in mine)   # ключі, додані вручну в живому
    out["name"], out["settings"] = live["name"], live.get("settings", out["settings"])
    return out


def _paths(a, b, p=""):
    """Шляхи, де значення різняться: ('~', шлях) змінено, ('+', шлях) є лише в збірці, ('-', шлях) є лише в живому."""
    if isinstance(a, dict) and isinstance(b, dict):
        r = []
        for k in sorted(set(a) | set(b)):
            q = f"{p}.{k}" if p else k
            if k not in b:
                r.append(("+", q))
            elif k not in a:
                r.append(("-", q))
            else:
                r += _paths(a[k], b[k], q)
        return r
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [x for i, (u, v) in enumerate(zip(a, b)) for x in _paths(u, v, f"{p}.{i}")]
    return [] if a == b else [("~", p)]


def _get(d, path):
    for k in path.split("."):
        d = d[int(k)] if isinstance(d, list) else d[k]
    return d


def diff(new, live, verbose=True):
    """Повертає (суттєвих відмінностей, рядки звіту). Суттєві: вузли, зв'язки, змінені значення; «+ключ» = параметр за замовчуванням, якого n8n не зберіг."""
    N, L = {n["name"]: n for n in new["nodes"]}, {n["name"]: n for n in live["nodes"]}
    hard, lines = 0, []
    for name in sorted(set(N) - set(L)):
        hard += 1; lines.append(f"  + вузол лише в збірці: {name}")
    for name in sorted(set(L) - set(N)):
        hard += 1; lines.append(f"  - вузол лише в живому: {name}")
    strip = lambda n: {k: v for k, v in n.items() if k not in ("id", "position")}
    for name in sorted(set(N) & set(L)):
        ps = _paths(strip(N[name]), strip(L[name]))
        note = N[name]["type"].endswith(".stickyNote")   # текст нотатки на полотні на роботу флоу не впливає
        changed = [q for s, q in ps if s == "~" and not note]
        soft = [s + q.replace("parameters.", "") for s, q in ps if s != "~" or note]
        if changed:
            hard += 1
            lines.append(f"  ~ {name}: " + ", ".join(q.replace("parameters.", "") for q in changed))
            for q in changed if verbose else []:
                a, b = _get(strip(L[name]), q), _get(strip(N[name]), q)
                if isinstance(a, str) and isinstance(b, str) and ("\n" in a or "\n" in b):
                    d = [l for l in difflib.unified_diff(a.splitlines(), b.splitlines(), lineterm="", n=0) if not l.startswith(("---", "+++", "@@"))]
                    lines += [f"      {l[:170]}" for l in d[:14]] + ([f"      ... ще {len(d) - 14} рядків"] if len(d) > 14 else [])
                else:
                    lines.append(f"      живий: {json.dumps(a, ensure_ascii=False)[:150]}"); lines.append(f"      збірка: {json.dumps(b, ensure_ascii=False)[:150]}")
        if soft and verbose:
            lines.append(f"    ({name}: {', '.join(soft)})")
    conn = lambda w: sorted((s, k, i, c["node"], c["index"]) for s, v in w["connections"].items() for k, outs in v.items() for i, b in enumerate(outs) for c in b)
    ca, cb = set(conn(new)), set(conn(live))
    for s, k, i, t, _ in sorted(ca - cb):
        hard += 1; lines.append(f"  + зв'язок лише в збірці: {s} [{i}] -> {t}")
    for s, k, i, t, _ in sorted(cb - ca):
        hard += 1; lines.append(f"  - зв'язок лише в живому: {s} [{i}] -> {t}")
    return hard, lines


def cmd_list(keys, live):
    for k in keys:
        w = live.get(live_name(k))
        print(f"{k:22s} {FLOWS[k][0]:42s} {(w['id'] + (' активний' if w['active'] else ' вимкнений')) if w else 'немає в n8n'}")


def cmd_diff(keys, live, verbose):
    c, bad = Ctx(True, live), 0
    for k in keys:
        w = live.get(live_name(k))
        if not w:
            print(f"{k:22s} немає в n8n"); continue
        hard, lines = diff(merge(build(k, c), w), w, verbose)
        bad += bool(hard)
        print(f"{k:22s} {'збігається' if not hard else 'ВІДРІЗНЯЄТЬСЯ: ' + str(hard)}")
        if hard:
            print("\n".join(lines))
    print("флоу з відмінностями:", bad, "із", len(keys))


def cmd_push(key, live, go_live, as_copy=False):
    from n8n_tmp import call
    c = Ctx(True, live)
    wf = build(key, c)
    if as_copy:
        wf["name"] = "[COPY] " + wf["name"]
    w = live.get(wf["name"])
    if not w:
        new = {"dry_run": True, "project_id": PROJECT, "tracker_id": TRACKER, "redmine_url": c.S["prod_redmine_url"].rstrip("/"),
               "mail_from": c.S.get("mail_from", "<MAIL_FROM>"),
               "allowed_author_ids": (Path(__file__).resolve().parent / "coordinators.txt").read_text().strip()}
        new.update({k: c.S.get(v, v) for k, v in FLOWS[key][3].items()})
        for n in wf["nodes"]:
            if n["name"] == "Config" and "assignments" in n["parameters"]:
                for a in _cfg(n):
                    a["value"] = new.get(a["name"], a["value"])
        if c.S.get("error_workflow_id"):
            wf["settings"] = {**wf["settings"], "errorWorkflow": c.S["error_workflow_id"]}
        r = call("POST", "/api/v1/workflows", {k: wf[k] for k in ("name", "nodes", "connections", "settings")})
        print("створено ВИМКНЕНИМ:", r["id"], wf["name"], "| dry_run=true. Увімкнути: n8n або API /activate після перевірки.")
        return
    body = merge(wf, w)
    hard, lines = diff(body, w)
    if not hard:
        print("збігається з живим, викладати нічого:", w["name"]); return
    print(f"{w['name']} ({w['id']}), відмінностей: {hard}\n" + "\n".join(lines))
    if w["active"] and not go_live:
        print("\nФлоу АКТИВНИЙ. Нічого не змінено. Щоб застосувати: python tools/flows.py push", key, "--live"); return
    bk = BACKUPS / f"deploy-{datetime.now():%Y-%m-%d}"
    bk.mkdir(parents=True, exist_ok=True)
    (bk / f"{w['id']}-{datetime.now():%H%M%S}.json").write_text(json.dumps(w, ensure_ascii=False), encoding="utf-8")
    r = call("PUT", f"/api/v1/workflows/{w['id']}", {k: body[k] for k in ("name", "nodes", "connections", "settings")})
    after = call("GET", f"/api/v1/workflows/{w['id']}")
    left, _ = diff(merge(wf, after), after, False)
    same = after.get("versionId") == after.get("activeVersionId")
    print(f"\nзастосовано. Копія: {bk}. active: {after['active']} (було {w['active']}). Відмінностей після: {left}"
          + ("" if not after["active"] else f". Працює нова версія: {'так' if same else 'НІ, активна версія стара: опублікувати вручну'}"))


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    a = [x for x in sys.argv[1:] if not x.startswith("--")]
    flags = {x for x in sys.argv[1:] if x.startswith("--")}
    cmd, keys = (a[0] if a else "list"), a[1:] or list(FLOWS)
    unknown = [k for k in keys if k not in FLOWS]
    if unknown:
        sys.exit(f"невідомий ключ: {unknown}. Є: {', '.join(FLOWS)}")
    if cmd == "build":
        write_repo(keys)
    elif cmd == "list":
        cmd_list(keys, fetch_live())
    elif cmd == "diff":
        cmd_diff(keys, fetch_live(), "--short" not in flags)
    elif cmd == "push" and len(a) == 2:
        cmd_push(a[1], fetch_live(), "--live" in flags, "--copy" in flags)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
