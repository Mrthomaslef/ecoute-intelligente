"""Pont vers l'Agenda RI Cochin (Google Sheet, onglet « Consultations »).

- Lit les consultations du jour (patient, horaire, médecin).
- Retrouve le patient de la consultation enregistrée : nom entendu dans la transcription
  brute (comparaison locale), sinon créneau horaire le plus proche.
- Dépose le CR rédigé dans « Remarques de suivi » (colonne K) et dans le champ
  « Suivi clinique & recommandations CS » de la fiche patient de l'app.

Les noms ne quittent jamais le Mac vers Claude : seule l'identité locale est réinsérée
dans le CR après rédaction, puis envoyée à l'agenda (qui la contient déjà).
"""
from __future__ import annotations

import json
import time
import os
import re
import subprocess
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

WEBHOOK_DEFAUT = "https://script.google.com/macros/s/AKfycbxLGqUevVWi36mNQ7WNoY2uhRsYLdsG_gQcscMPkP1GcQEt0LgdhGIuzYL2SM-uTcPq/exec"
ENV_AGENDA = Path.home() / "Documents" / "Agendainterventionnel" / ".env"
TROUSSEAU = "ecoute-agenda-cochin"
MEDECIN = "lefevre"
FENETRE_MIN = 120  # écart maximal entre l'enregistrement et le créneau prévu
LIMITE_CHAMP = 4900  # le champ de l'agenda est limité à 5000 caractères


@dataclass
class Consultation:
    row: int
    date: str  # JJ/MM/AAAA
    horaire: str
    patient: str
    medecin: str
    titre: str
    remarques: str = ""

    @property
    def iso(self) -> str:
        j, m, a = self.date.split("/")
        return f"{a}-{m}-{j}"

    def minutes(self) -> int | None:
        m = re.match(r"\s*(\d{1,2})\s*[h:]\s*(\d{2})?", self.horaire)
        return int(m.group(1)) * 60 + int(m.group(2) or 0) if m else None


def norm(s: str) -> str:
    s = unicodedata.normalize("NFD", str(s or "").lower())
    return "".join(c for c in s if unicodedata.category(c) != "Mn")


def norm_nom(s: str) -> str:
    """Équivalent de normName() de l'app (clé de la fiche patient)."""
    s = re.sub(r"\b(?:mr|mme|mlle|madame|monsieur|dr|pr)\.?(?=\s|$)|\bm\.(?=\s|$)", "", norm(s))
    return re.sub(r"[^a-z0-9]", "", s)


def mots_du_nom(patient: str) -> list[str]:
    """Mots du nom (sans civilité ni parenthèses), utilisables pour la recherche et le masquage."""
    s = re.sub(r"\(.*?\)", " ", patient)
    mots = re.findall(r"[A-Za-zÀ-ÿ'’-]{3,}", s)
    return [m for m in mots if norm(m) not in {"mme", "mlle", "madame", "monsieur", "dr", "pr", "epouse", "nee"}]


# ------------------------------------------------------------------ accès
def _identifiants() -> tuple[str, str]:
    url, code = os.environ.get("ECOUTE_AGENDA_URL", ""), os.environ.get("ECOUTE_AGENDA_CODE", "")
    if ENV_AGENDA.exists():
        for ligne in ENV_AGENDA.read_text(encoding="utf-8").splitlines():
            k, _, v = ligne.partition("=")
            if k.strip() == "SHEETS_WEBHOOK_URL" and not url:
                url = v.strip()
            elif k.strip() == "APP_ACCESS_CODE" and not code:
                code = v.strip()
    if not code:
        r = subprocess.run(["security", "find-generic-password", "-s", TROUSSEAU, "-w"],
                           capture_output=True, text=True)
        code = r.stdout.strip()
    if not code:
        code = demander_code()
    return url or WEBHOOK_DEFAUT, code


def demander_code() -> str:
    """Demande une seule fois le code d'accès de l'agenda et le range dans le Trousseau."""
    script = ('text returned of (display dialog "Code d\'accès de votre Agenda RI Cochin '
              '(demandé une seule fois, gardé dans le Trousseau de ce Mac) :" default answer "" '
              'with hidden answer with title "Écoute intelligente")')
    r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    code = r.stdout.strip()
    if not code:
        raise RuntimeError("code d'accès de l'agenda non saisi")
    subprocess.run(["security", "add-generic-password", "-U", "-s", TROUSSEAU,
                    "-a", "agenda", "-w", code], check=False)
    return code


class ApiSecurisee(Exception):
    """Le script de l'agenda refuse le code dynamique : on passe par ses actions dédiées."""


def poster(charge: dict) -> dict:
    url, jeton = _identifiants()
    corps = json.dumps({**charge, "token": jeton}, ensure_ascii=False)
    rep = None
    for essai in range(6):  # serveur Google occupé (verrou) : page d'erreur HTML au lieu de JSON → on réessaie
        r = subprocess.run(
            ["curl", "-4", "-sL", "--retry", "2", "--max-time", "90",
             "-H", "Content-Type: text/plain;charset=utf-8", "-d", "@-", url],
            input=corps.encode("utf-8"), capture_output=True, check=True,
        )
        try:
            rep = json.loads(r.stdout.decode("utf-8"))
            break
        except ValueError:
            time.sleep(10 + 10 * essai)
    if rep is None:
        raise RuntimeError("agenda occupé (verrou Google) après plusieurs essais")
    if rep.get("status") == "unauthorized":
        subprocess.run(["security", "delete-generic-password", "-s", TROUSSEAU], capture_output=True)
        raise RuntimeError("code d'accès de l'agenda refusé (il sera redemandé)")
    return rep


def executer(code_js: str) -> object:
    rep = poster({"eval_code": code_js})
    if rep.get("status") == "forbidden":
        raise ApiSecurisee()
    if "evalResult" not in rep:
        raise RuntimeError(f"réponse inattendue de l'agenda : {str(rep)[:200]}")
    return rep["evalResult"]


# ------------------------------------------------------------ lecture
def lire_tout() -> dict:
    """Action « read_all » du script sécurisé (mêmes données que l'app web)."""
    rep = poster({"action": "read_all"})
    donnees = rep.get("evalResult")
    if rep.get("status") != "ok" or not isinstance(donnees, dict):
        raise RuntimeError(f"lecture de l'agenda impossible : {str(rep)[:200]}")
    return donnees


def consultations_du(jour: datetime) -> list[Consultation]:
    date = f"{jour:%d/%m/%Y}"
    try:
        return _consultations_eval(date)
    except ApiSecurisee:
        return [
            Consultation(int(r.get("_row", 0)), date, str(r.get("Horaire", "")).strip(),
                         str(r.get("Identité Patient", "")).strip(),
                         str(r.get("Médecin en charge", "")).strip(),
                         str(r.get("Type d'acte / Consultation", "")).strip(),
                         str(r.get("Instructions & Remarques", "")).strip())
            for r in lire_tout().get("Consultations", [])
            if str(r.get("Date", "")).strip() == date and str(r.get("Identité Patient", "")).strip()
        ]


def _consultations_eval(date: str) -> list[Consultation]:
    lignes = executer(f"""
      var v = ss.getSheetByName('Consultations').getDataRange().getDisplayValues();
      var out = [];
      for (var i = 8; i < v.length; i++) {{
        if (String(v[i][1]).trim() === {json.dumps(date)} && String(v[i][3]).trim())
          out.push([i + 1, v[i][1], v[i][2], v[i][3], v[i][5], v[i][6], v[i][8]]);
      }}
      return out;
    """)
    return [Consultation(int(r[0]), *(str(x).strip() for x in r[1:])) for r in lignes]


# ------------------------------------------------------------ appariement
_MOTS_VIDES = {"consultation", "teleconsultation", "specialisee", "suivi", "pour", "avec", "sous", "dans", "voir",
               "mail", "post", "apporter", "date", "prevue", "prevu", "visio", "distance", "radio", "patient",
               "patiente", "douleur", "douleurs", "droit", "droite", "gauche", "jour", "mois", "fait", "faire",
               "traitement", "risque", "risques", "expliquer", "explique", "evaluer", "evaluation", "reevaluation",
               "intervention", "interventionnelle", "consultations", "programme", "programmee"}


_ABREVIATIONS = {"ect": "electrochimiotherapie", "rf": "radiofrequence", "oo": "osteome osteoide",
                 "tcg": "tumeur cellules geantes", "koa": "kyste osseux anevrismal", "ttcg": "tumeur tenosynoviale",
                 "cryo": "cryotherapie", "cimento": "cimentoplastie", "iap": "infiltration articulaire posterieure"}


def _racines(texte: str) -> set[str]:
    t = re.sub(r"[a-z]+", lambda m: _ABREVIATIONS.get(m.group(0), m.group(0)), norm(texte))
    return {m[:6] for m in re.findall(r"[a-z]{4,}", t) if m not in _MOTS_VIDES}


_MOIS = ["janvier", "fevrier", "mars", "avril", "mai", "juin", "juillet", "aout", "septembre", "octobre",
         "novembre", "decembre"]


def _dates_dites(texte: str) -> set[str]:
    """« le 5 janvier », « 15 décembre » → {"05/01", "15/12"}."""
    t = norm(texte)
    return {f"{int(j):02d}/{_MOIS.index(m) + 1:02d}"
            for j, m in re.findall(r"\b(\d{1,2})(?:er)?\s+(" + "|".join(_MOIS) + r")\b", t) if 1 <= int(j) <= 31}


def score_contenu(c: Consultation, texte_brut: str) -> int:
    """Mots du motif / des remarques de l'agenda retrouvés dans la transcription (zona, intercostal…),
    + 3 par date de RDV de la fiche citée à voix haute (« le 5 janvier » ↔ 05/01/2027)."""
    motif = _racines(f"{c.titre} {c.remarques}") - _racines(c.patient)
    dates = {d[:5] for d in re.findall(r"\b\d{2}/\d{2}", f"{c.titre} {c.remarques}")}
    return len(motif & _racines(texte_brut)) + 3 * len(dates & _dates_dites(texte_brut))


def choisir(consultations: list[Consultation], debut: datetime, texte_brut: str,
            deja_faits: set[str] | frozenset[str] = frozenset()) -> Consultation | None:
    """deja_faits : patients (norm_nom) dont la consultation du jour a déjà son CR — écartés si le nom n'est pas cité."""
    if not consultations:
        return None
    miennes = [c for c in consultations if MEDECIN in norm(c.medecin)] or consultations
    # 1. Nom du patient prononcé pendant la consultation (comparaison locale)
    # lettres doublées ignorées : Whisper écrit « Laffont » pour LAFONT, « Rebecquet » pour REBEQUET…
    simple = lambda x: re.sub(r"(.)\1+", r"\1", x.replace("cq", "q").replace("ck", "k"))
    texte = " " + simple(re.sub(r"[^a-z]+", " ", norm(texte_brut))) + " "
    cites = [c for c in consultations
             if any(f" {simple(norm(m))} " in texte for m in mots_du_nom(c.patient) if len(m) >= 4)]
    if len(cites) == 1:
        return cites[0]
    # 2. Contenu : motif / dates de RDV retrouvés dans la transcription (patient en avance/retard, fin d'un
    #    enregistrement coupé) — y compris les patients déjà faits : un enregistrement peut être en plusieurs morceaux.
    pool = cites or miennes
    scores = sorted(((score_contenu(c, texte_brut), i) for i, c in enumerate(pool)), reverse=True)
    if scores and scores[0][0] >= 2 and (len(scores) == 1 or scores[0][0] > scores[1][0]):
        # Même pathologie chez le patient du créneau (± 20 min) : le créneau l'emporte, sauf écart net de contenu
        # (30/11 : Mme Tibloux, Morton, 08h30, rangée chez Mme Bozzi, Morton aussi, 09h30).
        t = debut.hour * 60 + debut.minute
        proches = [(abs(c.minutes() - t), i) for i, c in enumerate(pool)
                   if c.minutes() is not None and abs(c.minutes() - t) <= 20
                   and norm_nom(c.patient) not in deja_faits]
        if proches:
            i_proche = min(proches)[1]
            s_proche = score_contenu(pool[i_proche], texte_brut)
            dates = lambda c: len({d[:5] for d in re.findall(r"\b\d{2}/\d{2}", f"{c.titre} {c.remarques}")}
                                  & _dates_dites(texte_brut))  # noqa: E731
            if s_proche >= 2 and dates(pool[scores[0][1]]) <= dates(pool[i_proche]):
                return pool[i_proche]
        return pool[scores[0][1]]
    candidats = cites or ([c for c in miennes if norm_nom(c.patient) not in deja_faits] or miennes)
    # 3. Créneau horaire le plus proche du début de l'enregistrement
    t = debut.hour * 60 + debut.minute
    proches = sorted(
        ((abs(c.minutes() - t), c) for c in candidats if c.minutes() is not None),
        key=lambda x: x[0],  # égalité de créneaux : ne jamais comparer deux Consultation entre elles
    )
    if proches and proches[0][0] <= FENETRE_MIN:
        return proches[0][1]
    return candidats[0] if len(candidats) == 1 else None


# ------------------------------------------------------------- écriture
def deposer(c: Consultation, cr: str, essai: bool = False, remplacer: bool = False) -> str:
    """Ajoute le CR à la fiche (sans effacer les notes saisies). remplacer=True : le nouveau CR
    remplace le(s) CR dicté(s) déjà déposé(s) (ex. note dictée arrivée après coup). Renvoie la clé."""
    entete = f"— CR de consultation dicté le {datetime.now():%d/%m/%Y à %Hh%M} —"
    cle = f"{c.iso}_{norm_nom(c.patient)}_cs"
    try:
        return _deposer_eval(c, cle, entete, cr, essai, remplacer)
    except ApiSecurisee:
        return _deposer_api(c, cle, entete, cr, essai, remplacer)


def _deposer_api(c: Consultation, cle: str, entete: str, cr: str, essai: bool, remplacer: bool = False) -> str:
    """Via l'action « save_suivi » : on reprend les champs existants du patient, car
    cette action réécrit aussi matériel / remarques / anapath de ses lignes Biopsies et actes."""
    d = lire_tout()
    pat = norm_nom(c.patient)
    ligne = next((r for r in d.get("Consultations", []) if int(r.get("_row", 0)) == c.row), None)
    if not ligne or norm_nom(ligne.get("Identité Patient", "")) != pat:
        raise RuntimeError("dépôt refusé : la ligne du patient a changé dans l'agenda")
    ent = dict((d.get("suivi_bloc") or {}).get(cle) or {})
    for onglet in ("Biopsies", "actes"):
        for r in d.get(onglet, []):
            if norm_nom(r.get("Identité Patient", "")) == pat:
                ent.setdefault("materiel", r.get("Matériel utilisé", ""))
                ent.setdefault("remarques", r.get("Remarques (Bloc)") or r.get("Remarques & Suivi", ""))
                ent.setdefault("anapath", r.get("Anatomopathologie", ""))
    avant = ent.get("suivi_cs") or ligne.get("Remarques de suivi", "")
    if remplacer:
        avant = avant.split("— CR de consultation dicté")[0].strip()
    texte = (avant + "\n\n" if avant else "") + entete + "\n" + cr.strip()
    if len(texte) > 5000:
        texte = (entete + "\n" + cr.strip())[:5000]
    if essai:
        return json.dumps({"ok": True, "essai": True, "api": "securisee", "longueur": len(texte), "avant": len(avant)})
    ent.update(suivi_key=cle, row=c.row, patient_name=c.patient, iso_date=c.iso, category="cs",
               title=c.titre, suivi_cs=texte, updated_at=datetime.now().astimezone().isoformat())
    for k in ("materiel", "remarques", "anapath", "ipp"):
        ent.setdefault(k, "")
    rep = poster({"action": "save_suivi", "entry": ent})
    if rep.get("status") != "ok" or "Consultations" not in str(rep.get("result")):
        raise RuntimeError(f"dépôt refusé par l'agenda : {str(rep)[:200]}")
    return cle


def _deposer_eval(c: Consultation, cle: str, entete: str, cr: str, essai: bool, remplacer: bool = False) -> str:
    resultat = executer(f"""
      var row = {c.row}, pat = {json.dumps(c.patient)}, cle = {json.dumps(cle)};
      var bloc = {json.dumps(entete + chr(10) + cr.strip())};
      var sh = ss.getSheetByName('Consultations');
      function n(s) {{ return String(s || '').toLowerCase().replace(/[^a-z0-9]/g, ''); }}
      if (n(sh.getRange(row, 4).getDisplayValue()) !== n(pat)) return {{ ok: false, raison: 'ligne déplacée' }};
      var props = PropertiesService.getScriptProperties();
      var cur = JSON.parse(props.getProperty('cochin_suivi_bloc_v1') || '{{}}');
      var ent = cur[cle] || {{ suivi_key: cle, row: row, patient_name: pat, ipp: '', iso_date: {json.dumps(c.iso)},
                              category: 'cs', title: {json.dumps(c.titre)}, materiel: '', remarques: '', anapath: '' }};
      var avant = ent.suivi_cs || sh.getRange(row, 11).getDisplayValue() || '';
      if ({'true' if remplacer else 'false'}) avant = avant.split('— CR de consultation dicté')[0].trim();
      var texte = (avant ? avant + '\\n\\n' : '') + bloc;
      if (texte.length > 5000) texte = bloc.slice(0, 5000);
      if ({'true' if essai else 'false'}) return {{ ok: true, essai: true, longueur: texte.length, avant: avant.length }};
      ent.suivi_cs = texte; ent.row = row; ent.updated_at = new Date().toISOString();
      cur[cle] = ent;
      props.setProperty('cochin_suivi_bloc_v1', JSON.stringify(cur));
      sh.getRange(row, 11).setValue(texte);
      return {{ ok: true }};
    """)
    if essai:
        return json.dumps(resultat)
    if not (isinstance(resultat, dict) and resultat.get("ok")):
        raise RuntimeError(f"dépôt refusé par l'agenda : {resultat}")
    return cle


def nom_civil(patient: str, fem: bool | None = None) -> str:
    """« Mme SUPA KANZI Julienne » → « Madame Julienne SUPA KANZI » (prénom puis NOM, civilité en toutes lettres)."""
    mots = re.sub(r"\(.*?\)", " ", patient).split()
    civ = None
    if mots and norm(mots[0]).rstrip(".") in {"mme", "mlle", "madame"}:
        civ, mots = "Madame", mots[1:]
    elif mots and norm(mots[0]).rstrip(".") in {"m", "mr", "monsieur"}:
        civ, mots = "Monsieur", mots[1:]
    if civ is None and fem is not None:
        civ = "Madame" if fem else "Monsieur"
    nom = [m for m in mots if m.isupper() or "-" in m and m.replace("-", "").isupper()]
    prenom = [m for m in mots if m not in nom]
    texte = " ".join(prenom + nom) if prenom and nom else " ".join(mots)
    return f"{civ} {texte}" if civ else texte


def infos_patient(c: Consultation) -> tuple[str | None, bool | None]:
    """(date de naissance, féminin ?) d'après l'onglet Data de l'agenda ; (None, None) si introuvable."""
    try:
        cible = norm_nom(c.patient)
        for r in lire_tout().get("Data", []):
            n = norm_nom(str(r.get("Identité Patient", "")))
            if n and (n in cible or cible in n):
                coord = str(r.get("Coordonnées / DDN", ""))
                m = re.search(r"\bN[ée]e?\s+le\s+(\d{2}/\d{2}/\d{4})", coord)
                fem = True if re.search(r"\bNée\b", coord) or norm(str(r.get("Identité Patient", ""))).startswith("mme") \
                    else (False if m else None)
                return (m.group(1) if m else None), fem
    except Exception:  # noqa: BLE001 — l'agenda est un bonus
        pass
    return None, None


def reidentifier(cr: str, c: Consultation, tronquer: bool = True, ddn: str | None = None,
                 fem: bool | None = None) -> str:
    """Remet localement l'identité du patient : civilité + Prénom NOM, et date de naissance si connue."""
    cr = cr.replace("[PATIENT]", nom_civil(c.patient, fem))
    if ddn:
        cr = re.sub(r"(n[ée]e? le )\[DATE\]", lambda m: m.group(1) + ddn, cr, count=1)
    cr = re.sub(r"\s*\(n[ée]e? le \[DATE\]\)", "", cr)  # date de naissance inconnue : on n'écrit pas la balise
    cr = re.sub(r"\s+(?:le|du|en date du)\s+\[DATE\]", "", cr)  # toute autre date masquée : retirée plutôt que laissée
    cr = re.sub(r"(?i)\n+\s*Dr\.?\s+T(?:homas|\.)?\s+Lef[eè]vre[^\n]*\s*$", "", cr.strip())
    return cr if not tronquer or len(cr) <= LIMITE_CHAMP else cr[:LIMITE_CHAMP].rsplit("\n", 1)[0] + "\n[…] (CR complet dans 4_CR_Prets)"
