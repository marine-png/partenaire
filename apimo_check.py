"""
Contrôle quotidien Apimo ↔ sites partenaires (ajouté le 11/12/2026 après l'audit publicité).

Pourquoi : monitor.py compare le prix partenaire à l'ancien prix partenaire (Supabase), jamais à Apimo,
et ne regarde ni les honoraires ni le DPE. Ici on compare directement ce qui est publié chez nous.

Chaque jour (biens 'En cours' / 'En attente' / 'Sous-compromis' de fiches_produits_apimo.csv) :
  1. prix affiché Apimo ≠ prix partenaire                       → signalé tant que ce n'est pas corrigé
  2. honoraires : partenaire « acquéreur » mais Apimo sans honoraires acheteur (et inverse)
  3. DPE : classe différente, DPE dispo chez le partenaire mais absent/en cours dans Apimo,
           « Non applicable » chez le partenaire mais rien dans Apimo
  4. onglet DPE : ajoute les biens qui passent « en cours » / sans DPE (jamais une ligne déjà vue ni supprimée)
  5. suivi des lignes de l'onglet DPE non cochées « Fait » : DPE modifié chez le partenaire, DPE mis à jour dans Apimo

État (empreintes DPE, biens déjà ajoutés) : state/apimo_check.json, commité par le workflow.
Renvoie un bloc texte (néerlandais, comme le reste du mail) inséré dans le mail Partner Monitor.
"""
from __future__ import annotations

import base64
import collections
import json
import logging
import os
from datetime import date
from pathlib import Path

import requests

import partner_extract as pe

log = logging.getLogger(__name__)

SPREADSHEET_ID = "1D2x7g1plrlHN0sYivNp33g0oKcK_NnheZaWi47sr5D4"
STATE_FILE = Path(__file__).parent / "state" / "apimo_check.json"
SKIP_CODES = {"FSNL", "OBI", "ISB", "HSB", "CPA"}       # ISB en pause (site refait), OBI Cloudflare, HSB/FSNL hors périmètre
SKIP_DOMAINS = {"www.bo-immobilier.eu", "openimmobilier.io", "www.hsbimmobilier.fr", "www.green-acres.fr"}
NO_FEE_MENTION = {"www.chateauxetpatrimoine.com", "www.immobilier-lot-garonne.com"}  # n'affichent jamais la charge
ACTIVE = {"En cours", "En attente", "Sous-compromis"}
TYPES = {1: "Appartement", 2: "Maison", 3: "Terrain", 4: "Commerce", 5: "Parking", 6: "Immeuble", 7: "Bureau"}
NO_DPE_TYPES = {3, 5}                            # terrain, parking : pas de DPE


# ── Sources ──────────────────────────────────────────────────────────────────
def gspread_client():
    import gspread
    sa = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if sa:
        return gspread.service_account_from_dict(json.loads(sa))
    return gspread.service_account(filename=str(Path(__file__).parent.parent / "apimo-integration" / "google_service_account.json"))


def apimo_properties() -> list[dict]:
    prov, tok, ag = (os.environ.get(k) for k in ("APIMO_PROVIDER_ID", "APIMO_TOKEN", "APIMO_AGENCY_ID"))
    if not (prov and tok and ag):
        raise RuntimeError("APIMO_PROVIDER_ID / APIMO_TOKEN / APIMO_AGENCY_ID ontbreken")
    auth = base64.b64encode(f"{prov}:{tok}".encode()).decode()
    out, offset = [], 0
    while True:
        r = requests.get(f"https://api.apimo.pro/agencies/{ag}/properties", params={"limit": 500, "offset": offset},
                         headers={"Authorization": f"Basic {auth}", "Accept": "application/json"}, timeout=90)
        r.raise_for_status()
        d = r.json()
        batch = d if isinstance(d, list) else d.get("properties", [])
        out += batch
        offset += 500
        total = d.get("total_items", len(batch)) if isinstance(d, dict) else len(batch)
        if offset >= total or not batch:
            return out


def apimo_dpe(p: dict) -> dict:
    """Etat DPE dans Apimo : status 'NA' | 'EC' | 'valeurs' | 'aucun' + classes/valeurs."""
    regs = {x["type"]: str(x.get("value")) for x in p.get("regulations") or []}
    dv, gv = regs.get(1), regs.get(2)
    st = "NA" if dv == "-1" else "EC" if dv == "-2" else "valeurs" if (dv or regs.get(166)) else "aucun"
    return {"status": st, "dpe_class": regs.get(166), "dpe_value": dv if st == "valeurs" else None,
            "ges_class": regs.get(167), "ges_value": gv if gv not in ("-1", "-2") else None,
            "ges_status": "NA" if gv == "-1" else "EC" if gv == "-2" else None}


def dpe_txt(d: dict) -> str:
    st = d.get("status")
    if st in ("NA", "EC"):
        return {"NA": "niet van toepassing", "EC": "in behandeling"}[st]
    if st == "en cours":
        return "in behandeling"
    if st in ("valeurs",):
        return f"DPE {d.get('dpe_class') or '?'}{' ' + str(d['dpe_value']) if d.get('dpe_value') else ''} / GES {d.get('ges_class') or '?'}"
    return {"aucun": "geen DPE", "vierge": "DPE vierge (leeg)", "ancienne version": "oud DPE-model",
            "image": "DPE-afbeelding"}.get(st, st or "?")


def eur(n) -> str:
    return f"{int(n):,} €".replace(",", ".") if n else "?"


# ── Contrôle ─────────────────────────────────────────────────────────────────
def run(log_fn=log.info) -> str:
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    state.setdefault("partner_fp", {})
    state.setdefault("apimo_fp", {})
    state.setdefault("dpe_tab_seen", [])
    first_run = not state["dpe_tab_seen"]

    gc = gspread_client()
    ss = gc.open_by_key(SPREADSHEET_ID)
    rows = ss.worksheet("fiches_produits_apimo.csv").get_all_values()
    props = apimo_properties()
    byref = collections.defaultdict(list)
    for p in props:
        byref[(p.get("reference") or "").strip()].append(p)

    items = {}
    for r in rows[1:]:
        r += [""] * (8 - len(r))
        ref, url, status = r[0].strip(), r[5].strip(), r[7].strip()
        if status not in ACTIVE or not url or ref.split(" ")[0] in SKIP_CODES or pe.domain(url) in SKIP_DOMAINS:
            continue
        for p in byref.get(ref, []):
            items[str(p["id"])] = {"ref": ref, "url": url, "p": p, "partner": r[4]}
    log_fn(f"Apimo-controle : {len(items)} biens à comparer ({len(props)} dans Apimo)")

    ws_dpe = ss.worksheet("DPE")
    dpe_rows = ws_dpe.get_all_values()
    in_tab = {r[2]: r for r in dpe_rows[1:] if len(r) > 2 and r[2]}
    watch = {k for k, r in in_tab.items() if (r[9] if len(r) > 9 else "").upper() != "TRUE"}

    res = pe.scan({k: v["url"] for k, v in items.items()}, with_images=False, log=log_fn)
    for k in watch & set(res):                          # étiquettes image : empreinte de l'image pour le suivi
        if (res[k].get("dpe") or {}).get("status") == "image" or res[k].get("domain") in pe.LBI:
            res[k] = pe.read_listing(items[k]["url"], with_images=True)

    price_issues, fee_issues, dpe_issues, changes, added = [], [], [], [], []
    for k, it in items.items():
        r, p = res.get(k) or {}, it["p"]
        if r.get("code") != 200 or r.get("sold"):
            continue                                    # vendus / pages en erreur : c'est le sold-check qui s'en charge
        dom, pr = r["domain"], p.get("price") or {}
        line = f"{it['ref']} — {it['url']}\n    Apimo : https://apimo.pro/estate2/edit/id/{k}/step/1"
        shown, buyer = pr.get("value"), pr.get("commission_customer") or 0

        if r.get("price") and not shown:
            price_issues.append(f"• geen prijs in Apimo → {eur(r['price'])} bij partner — {line}")
        elif r.get("price") and shown and int(shown) != r["price"]:
            price_issues.append(f"• {eur(shown)} bij ons → {eur(r['price'])} bij partner — {line}")
        if r.get("fees") == "acquéreur" and not buyer:
            fee_issues.append(f"• partner: kosten koper ({eur(r.get('price_net'))} netto + {r.get('honoraires_pct') or '?'} %), Apimo: kosten verkoper — {line}")
        elif r.get("fees") == "vendeur" and buyer:
            fee_issues.append(f"• partner: kosten verkoper, Apimo: {eur(buyer)} kosten koper — {line}")

        a, d = apimo_dpe(p), r.get("dpe") or {}
        if p.get("type") not in NO_DPE_TYPES:
            if d.get("status") == "valeurs" and a["status"] in ("aucun", "EC") and d.get("dpe_class"):
                dpe_issues.append(f"• beschikbaar bij partner ({dpe_txt(d)}), Apimo: {dpe_txt(a)} — {line}")
            elif d.get("status") == "valeurs" and a["status"] == "valeurs" and d.get("dpe_class") and a["dpe_class"] and d["dpe_class"] != a["dpe_class"]:
                dpe_issues.append(f"• andere klasse: partner {dpe_txt(d)}, Apimo {dpe_txt(a)} — {line}")
            elif d.get("status") == "NA" and a["status"] == "aucun":
                dpe_issues.append(f"• partner: niet van toepassing, Apimo: niets ingevuld — {line}")

            # onglet DPE : nouveaux biens en cours / sans DPE (une seule fois par bien, jamais ré-ajouté)
            kind = ("⏳ DPE en cours" if a["status"] == "EC" else "❌ DPE manquant" if a["status"] == "aucun"
                    else "⚠️ GES manquant (DPE renseigné)" if a["status"] == "valeurs" and not a["ges_class"] and not a["ges_status"] else None)
            if kind and k not in in_tab and k not in state["dpe_tab_seen"]:
                if first_run:
                    state.setdefault("baseline_not_in_tab", []).append(k)
                else:
                    added.append([kind, it["ref"], k, it["partner"], TYPES.get(p.get("type"), ""), p.get("city", {}).get("name", "") if isinstance(p.get("city"), dict) else "",
                                  f"{int(shown):,}".replace(",", " ") if shown else "", it["url"]])
                state["dpe_tab_seen"].append(k)

        # suivi des lignes de l'onglet DPE
        if k in watch:
            afp = json.dumps(a, sort_keys=True)
            old_p, old_a = state["partner_fp"].get(k), state["apimo_fp"].get(k)
            if old_p and d.get("fp") and old_p["fp"] != d["fp"]:
                changes.append(f"• bij partner gewijzigd: {old_p['txt']} → {dpe_txt(d)} — {line}")
            if old_a and old_a["fp"] != afp:
                changes.append(f"• in Apimo bijgewerkt: {old_a['txt']} → {dpe_txt(a)} — {line}")
            if d.get("fp"):
                state["partner_fp"][k] = {"fp": d["fp"], "txt": dpe_txt(d)}
            state["apimo_fp"][k] = {"fp": afp, "txt": dpe_txt(a)}

    for k in in_tab:
        if k not in state["dpe_tab_seen"]:
            state["dpe_tab_seen"].append(k)
    if added:
        add_dpe_rows(ss, ws_dpe, added)

    STATE_FILE.parent.mkdir(exist_ok=True)
    state["last_run"] = date.today().isoformat()
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1))

    def section(title, L):
        return [f"\n{title} ({len(L)}):"] + L if L else []

    out = ["─" * 50, f"CONTROLE APIMO ↔ PARTNERS — {len(items)} panden vergeleken", "─" * 50]
    out += section("PRIJS ANDERS DAN BIJ PARTNER", price_issues)
    out += section("MAKELAARSKOSTEN (koper/verkoper) ANDERS", fee_issues)
    out += section("DPE ANDERS / NU BESCHIKBAAR", dpe_issues)
    out += section("DPE-LIJST — WIJZIGINGEN", changes)
    out += section("DPE-LIJST — NIEUW TOEGEVOEGD", [f"• {a[0]} — {a[1]} — {a[7]}" for a in added])
    if not (price_issues or fee_issues or dpe_issues or changes or added):
        out.append("\nAlles in orde: prijzen, kosten en DPE komen overeen.")
    log_fn(f"Apimo-controle : {len(price_issues)} prix, {len(fee_issues)} honoraires, {len(dpe_issues)} DPE, "
           f"{len(changes)} changements onglet DPE, {len(added)} ajoutés")
    return "\n".join(out)


def add_dpe_rows(ss, ws, rows: list[list]) -> None:
    new = [r + [f"https://apimo.pro/estate2/edit/id/{r[2]}/step/1", False] for r in rows]
    start = len(ws.get_all_values()) + 1
    if start + len(new) - 1 > ws.row_count:
        ws.add_rows(start + len(new) - 1 - ws.row_count)
    ws.update(values=new, range_name=f"A{start}:J{start + len(new) - 1}", value_input_option="USER_ENTERED")
    ss.batch_update({"requests": [{"setDataValidation": {
        "range": {"sheetId": ws.id, "startRowIndex": start - 1, "endRowIndex": start - 1 + len(new),
                  "startColumnIndex": 9, "endColumnIndex": 10},
        "rule": {"condition": {"type": "BOOLEAN"}, "showCustomUi": True}}}]})


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    print(run())
