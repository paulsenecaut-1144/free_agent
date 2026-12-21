"""Agent de prospection freelance : trouve les annonces liées à l'automatisation et
aux agents IA, les note, rédige une réponse et t'envoie un récapitulatif à valider.

Étapes : collecte (recherche web, e-mails, RSS) -> analyse par Claude -> récapitulatif HTML par e-mail.
Rien n'est envoyé aux entreprises : tu valides et tu envoies toi-même chaque message.

Claude est appelé via Claude Code en mode non interactif (`claude -p`), authentifié avec ton
abonnement Claude (CLAUDE_CODE_OAUTH_TOKEN) : pas de facturation à l'usage de l'API.
"""

import email
import hashlib
import html
import imaplib
import json
import os
import re
import smtplib
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from email.header import decode_header, make_header
from email.mime.text import MIMEText
from pathlib import Path
from typing import List, Literal, Optional

import feedparser
import requests
import yaml
from pydantic import BaseModel

# Lancé avec `python agent.py`, ce module s'appelle __main__ : on l'enregistre aussi sous le nom
# « agent » pour que prospection.py partage les mêmes alertes et compteurs.
sys.modules.setdefault("agent", sys.modules[__name__])

ROOT = Path(__file__).parent
SEEN_FILE = ROOT / "data" / "deja_vus.json"
OUT_DIR = ROOT / "data" / "recaps"


class ErreurClaude(Exception):
    pass


ALERTES: List[str] = []  # problèmes rencontrés, affichés dans le récapitulatif


def alerte(msg: str) -> None:
    print(msg, file=sys.stderr)
    ALERTES.append(msg)


STATS: dict = {}  # compteurs par source, affichés en bas du récapitulatif


def compter(cle_stat: str, n: int = 1) -> None:
    STATS[cle_stat] = STATS.get(cle_stat, 0) + n


def claude(prompt: str, schema: type[BaseModel], system: Optional[str] = None,
           outils: str = "", modele: Optional[str] = None):
    """Appelle Claude Code en mode non interactif et renvoie la sortie validée par `schema`."""
    cmd = ["claude", "-p", "--output-format", "json",
           "--json-schema", json.dumps(schema.model_json_schema()),
           "--tools", outils]
    if outils:
        cmd += ["--allowedTools", outils]
    if system:
        cmd += ["--system-prompt", system]
    if modele:
        cmd += ["--model", modele]
    try:
        proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=1200)
    except subprocess.TimeoutExpired as err:
        raise ErreurClaude("délai dépassé") from err
    try:
        res = json.loads(proc.stdout)
    except json.JSONDecodeError as err:
        raise ErreurClaude(f"sortie illisible : {proc.stderr[-500:] or proc.stdout[-500:]}") from err
    if res.get("is_error") or res.get("structured_output") is None:
        raise ErreurClaude(f"{res.get('subtype')} : {str(res.get('result'))[:500]} {proc.stderr[-300:]}")
    return schema.model_validate(res["structured_output"])


# ---------- Schémas de sortie ----------

class Opportunite(BaseModel):
    titre: str
    entreprise: str
    categorie: Literal["mission", "recrutement"]
    plateforme: str
    url: str
    date_publication: str  # AAAA-MM-JJ, ou "inconnue"
    resume_besoin: str
    score: int  # 0-10
    raison_score: str
    type_contact: Literal["candidature", "message_linkedin", "commentaire_post", "proposition_malt", "email", "autre"]
    message: str


class Analyse(BaseModel):
    opportunites: List[Opportunite]


class Trouvaille(BaseModel):
    titre: str
    entreprise: str
    url: str
    plateforme: str
    extrait: str
    date_publication: str  # AAAA-MM-JJ vérifiée sur la page
    toujours_en_ligne: bool


class ResultatRecherche(BaseModel):
    resultats: List[Trouvaille]


# ---------- Collecte ----------

THEMES_WEB = {
    "missions": "missions freelance et projets ponctuels en automatisation de processus, intégration d'IA, "
                "chatbots, no-code ou dashboards (Malt, Codeur.com, ComeUp, Crème de la Crème, Collective, "
                "LinkedIn) — mots-clés : {mots_cles}",
    "missions_data_bi": "missions freelance en data, BI, reporting, Power BI, Business Objects, SQL, Data / "
                        "Business Analyst, y compris via des ESN, plateformes et intermédiaires (Free-Work, "
                        "LeHibou, Freelance-Informatique, Malt, Crème de la Crème, LinkedIn)",
    "recrutement": "offres d'emploi de Data Analyst, Business Analyst, chargé de reporting / BI ou profil "
                   "automatisation en alternance, stage, CDD ou CDI (Welcome to the Jungle, HelloWork, Indeed, "
                   "JobTeaser, LinkedIn Jobs) — mots-clés : {mots_cles_recrutement}",
    "posts": "posts LinkedIn publics de dirigeants, managers ou entrepreneurs qui disent chercher de l'aide en "
             "automatisation, IA, no-code ou data (« je cherche un freelance », « qui connaît quelqu'un »…)",
    "international": "missions freelance à distance en anglais sur Upwork et autres plateformes : AI automation, "
                     "AI agents, Make, Zapier, n8n, chatbots, Power BI, data analysis, dashboards",
}


def date_valide(texte: str, age_max: int) -> bool:
    """Vrai si `texte` est une date AAAA-MM-JJ datant de moins de `age_max` jours."""
    try:
        d = date.fromisoformat(texte.strip()[:10])
    except ValueError:
        return False
    return date.today() - timedelta(days=age_max) <= d <= date.today()


def recherche_web_theme(theme: str, cfg: dict) -> List[dict]:
    age = cfg["age_max_jours"]
    sujet = THEMES_WEB[theme].format(mots_cles=", ".join(cfg["mots_cles"]),
                                     mots_cles_recrutement=", ".join(cfg["mots_cles_recrutement"]))
    prompt = (
        f"Nous sommes le {date.today().isoformat()}. Objectif : un maximum d'annonces auxquelles répondre, "
        "quelle que soit la taille de l'entreprise (TPE/PME en priorité).\n"
        f"Trouve des {sujet}.\n"
        f"Règle stricte de fraîcheur : uniquement ce qui a été publié depuis le "
        f"{(date.today() - timedelta(days=age)).isoformat()} (moins de {age} jours). Les moteurs de recherche "
        "renvoient souvent de vieilles annonces : pour chaque candidat, ouvre la page avec WebFetch, relève la "
        "date de publication exacte et vérifie que l'annonce est toujours en ligne (pas « expirée », "
        "« pourvue », « n'est plus disponible », ni redirigée vers une liste). Écarte tout ce dont tu ne "
        "peux pas confirmer la date.\n"
        "Utilise des requêtes datées (ex. le mois et l'année en cours) et les filtres « récent » des sites. "
        "Écarte seulement les articles, formations et profils de freelances qui se présentent. "
        "Vise jusqu'à 20 résultats, avec au maximum 15 recherches et 25 pages ouvertes. "
        "Donne l'URL exacte de l'annonce (pas une page de résultats de recherche) et la date au format AAAA-MM-JJ."
    )
    try:
        resultat = claude(prompt, ResultatRecherche, outils="WebSearch,WebFetch", modele=cfg.get("modele"))
    except ErreurClaude as err:
        alerte(f"Recherche web « {theme} » impossible : {err}")
        return []
    items = []
    for t in resultat.resultats:
        if not (t.toujours_en_ligne and date_valide(t.date_publication, age)):
            compter("annonces trop anciennes ou expirées écartées")
            continue
        items.append({"source": f"web/{t.plateforme}", "url": t.url,
                      "texte": f"{t.titre} — {t.entreprise}\nPublié le : {t.date_publication}\n{t.extrait}"})
    compter(f"recherche web ({theme})", len(items))
    return items


def recherche_web(cfg: dict) -> List[dict]:
    """Claude cherche sur le web les annonces et posts récents (sans scraping de LinkedIn)."""
    with ThreadPoolExecutor(len(THEMES_WEB)) as pool:
        resultats = pool.map(lambda t: recherche_web_theme(t, cfg), THEMES_WEB)
    return [item for lot in resultats for item in lot]


FT_TOKEN_URL = "https://entreprise.francetravail.fr/connexion/oauth2/access_token?realm=%2Fpartenaire"
FT_SEARCH_URL = "https://api.francetravail.io/partenaire/offresdemploi/v2/offres/search"


def grande_entreprise(tranche: str) -> bool:
    """Vrai si la tranche d'effectif France Travail commence à 250 salariés ou plus."""
    nombres = [int(n.replace(" ", "")) for n in re.findall(r"\d[\d ]*", tranche or "")]
    return bool(nombres) and nombres[0] >= 250


def lire_france_travail(cfg: dict) -> List[dict]:
    """Offres d'emploi officielles et datées (API gratuite France Travail, ex-Pôle emploi)."""
    cid, secret = os.environ.get("FRANCE_TRAVAIL_ID"), os.environ.get("FRANCE_TRAVAIL_SECRET")
    if not (cid and secret):
        return []
    ft = cfg["france_travail"]
    rep = requests.post(FT_TOKEN_URL, timeout=30, data={
        "grant_type": "client_credentials", "client_id": cid, "client_secret": secret,
        "scope": "api_offresdemploiv2 o2dsoffre"})
    if rep.status_code != 200 or "access_token" not in rep.text:
        raise ValueError(f"connexion refusée (HTTP {rep.status_code}) : {rep.text[:300]}")
    jeton = rep.json()["access_token"]
    # L'API n'accepte que certaines valeurs de fraîcheur
    depuis = min((v for v in (1, 3, 7, 14, 31) if v >= cfg["age_max_jours"]), default=31)
    offres = {}
    for mots in ft["recherches"]:
        r = requests.get(FT_SEARCH_URL, timeout=30, headers={"Authorization": f"Bearer {jeton}"},
                         params={"motsCles": mots, "publieeDepuis": depuis, "range": "0-49"})
        if r.status_code == 204:
            continue
        r.raise_for_status()
        for o in r.json().get("resultats", []):
            offres[o["id"]] = o
    items = []
    for o in offres.values():
        if grande_entreprise(o.get("trancheEffectifEtab", "")):
            compter("offres France Travail de grandes entreprises écartées")
            continue
        url = (o.get("origineOffre") or {}).get("urlOrigine") or \
            f"https://candidat.francetravail.fr/offres/recherche/detail/{o['id']}"
        items.append({"source": "france_travail", "url": url, "texte": (
            f"{o.get('intitule')} — {(o.get('entreprise') or {}).get('nom', 'entreprise non précisée')}\n"
            f"Publié le : {o.get('dateCreation', '')[:10]} · {o.get('typeContratLibelle', '')} · "
            f"{(o.get('lieuTravail') or {}).get('libelle', '')} · Effectif : {o.get('trancheEffectifEtab', 'inconnu')}\n"
            f"{o.get('description', '')}")[:4000]})
    compter("France Travail", len(items))
    return items


def _texte_email(msg: email.message.Message) -> str:
    parties = []
    for part in msg.walk():
        if part.get_content_type() in ("text/plain", "text/html") and not part.get_filename():
            payload = part.get_payload(decode=True) or b""
            parties.append(payload.decode(part.get_content_charset() or "utf-8", errors="replace"))
            if part.get_content_type() == "text/plain":
                break  # la version texte suffit
    return "\n".join(parties)[:30000]


def lire_emails(cfg: dict) -> List[dict]:
    """Lit les alertes LinkedIn / propositions Malt reçues dans ta boîte mail."""
    user, pwd = os.environ.get("EMAIL_ADRESSE"), os.environ.get("EMAIL_MOT_DE_PASSE_APP")
    if not (user and pwd):
        alerte("E-mails ignorés : secrets EMAIL_ADRESSE / EMAIL_MOT_DE_PASSE_APP absents")
        return []
    ec = cfg["emails"]
    depuis = (date.today() - timedelta(days=ec["jours"])).strftime("%d-%b-%Y")
    items = []
    with imaplib.IMAP4_SSL(ec["serveur_imap"]) as imap:
        imap.login(user, pwd)
        imap.select("INBOX", readonly=True)
        for expediteur in ec["expediteurs"]:
            _, data = imap.search(None, f'(SINCE {depuis} FROM "{expediteur}")')
            for num in data[0].split():
                _, raw = imap.fetch(num, "(RFC822)")
                msg = email.message_from_bytes(raw[0][1])
                sujet = str(make_header(decode_header(msg.get("Subject", ""))))
                items.append({"source": f"email/{expediteur}", "url": msg.get("Message-ID", sujet),
                              "texte": f"Sujet : {sujet}\n\n{_texte_email(msg)}"})
    return items


def lire_rss(cfg: dict) -> List[dict]:
    items = []
    for url in cfg.get("flux_rss") or []:
        for e in feedparser.parse(url).entries[:30]:
            items.append({"source": f"rss/{url}", "url": e.get("link", ""),
                          "texte": f"{e.get('title', '')}\n{e.get('summary', '')}"[:5000]})
    return items


# ---------- Analyse et rédaction ----------

SYSTEM = """Tu es l'assistant de prospection d'un freelance spécialisé en automatisation et intégration d'agents IA.
Voici son profil :

{profil}

Pour chaque contenu reçu (annonce, post, e-mail d'alerte pouvant contenir plusieurs offres) :
L'objectif est de répondre au plus grand nombre d'annonces possible pour décrocher des échanges en visio.
1. Identifie chaque opportunité distincte. Ignore seulement ce qui n'est pas un besoin réel (publicités,
   newsletters, articles, freelances qui se présentent eux-mêmes).
2. Classe-la : « mission » (besoin freelance ou projet) ou « recrutement » (offre d'emploi salarié,
   d'alternance ou de stage, notamment Data / Business Analyst, BI, reporting, automatisation).
3. Donne une note de 0 à 10 : la probabilité d'obtenir un échange en visio grâce au message.
   Toutes les annonces liées à la data, à la BI, à l'automatisation, à l'IA ou au no-code méritent une réponse,
   même si le profil ne coche pas toutes les cases (temps plein, outil non maîtrisé, certification, grand
   groupe, ESN, intermédiaire, étranger) : ces écarts baissent un peu la note, sans l'exclure.
   Les TPE/PME en direct obtiennent les meilleures notes.
4. Rédige le message que le freelance enverra, en français sauf si l'annonce est dans une autre langue :
   - commence par le besoin précis de l'entreprise (montre que l'annonce a été lue) ;
   - si l'annonce demande plus que le profil (temps plein, outil ou certification non maîtrisés, années
     d'expérience), ne prétends jamais avoir une compétence, une certification ou une expérience absente
     du profil, mais n'énumère pas non plus ce qui te manque : ouvre sur la valeur que tu peux apporter,
     mets en avant les compétences transférables et propose naturellement un format compatible
     (une partie du périmètre, quelques jours par mois, un audit ponctuel). L'objectif est simplement
     d'obtenir l'échange de 15 minutes, ton positif et confiant ;
   - catégorie « recrutement » : ne postule pas au poste. Explique qu'en attendant de recruter, ou en
     complément de la personne recrutée, tu peux prendre en charge des missions ponctuelles sur les sujets
     de l'annonce (tableaux de bord, nettoyage de données, automatisation du reporting…) et les aider au
     quotidien, sans engagement de long terme. Reste humble et respectueux du recrutement en cours ;
   - propose 2 ou 3 idées concrètes adaptées à leur cas ;
   - si possible, chiffre le gain en heures gagnées (en estimation prudente, présentée comme telle) ;
   - présente-toi en une phrase : Business / Data Analyst chez Decathlon (métier actuel) et, en parallèle,
     ta micro-entreprise créée pour aider les entreprises qui en ont besoin ;
   - cite une expérience pertinente du profil si elle existe (n'invente jamais de références) ;
   - précise de façon naturelle que ce message a été repéré et préparé par son agent IA puis relu par lui,
     comme démonstration de ce qu'il peut mettre en place chez eux ;
   - termine par une proposition simple (échange de 15 minutes) ;
   - ton direct et chaleureux, sans formules creuses, 120 à 180 mots
     (moins de 280 caractères si type_contact = commentaire_post).
Plusieurs contenus peuvent être fournis d'un coup : traite chacun séparément.
Si l'URL de l'opportunité n'apparaît pas dans le contenu, mets l'URL de la source fournie.
Relève la date de publication (AAAA-MM-JJ, ou « inconnue »). Note 0 toute annonce publiée il y a plus de
{age_max} jours, ou qui semble expirée ou pourvue (nous sommes le {aujourdhui})."""


def analyser(lot: List[dict], profil: str, cfg: dict) -> List[Opportunite]:
    contenu = "\n\n".join(f"### Contenu {n}\nSource : {i['source']}\nURL : {i['url']}\n\n{i['texte']}"
                          for n, i in enumerate(lot, 1))
    system = SYSTEM.format(profil=profil, age_max=cfg["age_max_jours"], aujourdhui=date.today().isoformat())
    return claude(contenu, Analyse, system=system, modele=cfg.get("modele")).opportunites


# ---------- Récapitulatif ----------

def generer_html(opps: List[Opportunite], prospects: Optional[list] = None) -> str:
    from prospection import ECARTES, carte_prospect
    prospects = prospects or []
    cartes = []
    for o in opps:
        e = html.escape
        cartes.append(f"""
<div style="border:1px solid #ddd;border-radius:10px;padding:16px;margin:16px 0">
  <div style="font-size:13px;color:#666">{e(o.plateforme)} · {e(o.categorie)} · {e(o.type_contact)} · publié le {e(o.date_publication)} · <b>{o.score}/10</b></div>
  <h3 style="margin:6px 0">{e(o.titre)} — {e(o.entreprise)}</h3>
  <p style="margin:4px 0"><b>Besoin :</b> {e(o.resume_besoin)}</p>
  <p style="margin:4px 0;color:#555"><i>{e(o.raison_score)}</i></p>
  <p><a href="{e(o.url)}">👉 Ouvrir l'annonce</a></p>
  <pre style="white-space:pre-wrap;background:#f6f6f6;padding:12px;border-radius:8px;font-family:inherit">{e(o.message)}</pre>
</div>""")
    vide = "<p>Aucune nouvelle annonce pertinente aujourd'hui.</p>"
    section_prospects = ""
    if prospects:
        section_prospects = (f"<h2>🎯 {len(prospects)} entreprise(s) à contacter</h2>"
                             "<p>Touche ✉️ pour ouvrir l'e-mail prêt à envoyer, ou 💼 pour LinkedIn.</p>"
                             + "".join(carte_prospect(p) for p in prospects)
                             + "<h2>📋 Annonces</h2>")
    alertes = ""
    if ALERTES:
        alertes = ('<div style="background:#fff3cd;padding:12px;border-radius:8px"><b>⚠️ Problèmes rencontrés :</b><ul>'
                 + "".join(f"<li>{html.escape(a)}</li>" for a in ALERTES) + "</ul></div>")
    stats = " · ".join(f"{k} : {v}" for k, v in STATS.items())
    return f"""<html><body style="font-family:-apple-system,Segoe UI,sans-serif;max-width:720px;margin:auto">
<h2>🤖 Prospection du {date.today().strftime('%d/%m/%Y')}</h2>
<p>Relis, ajuste si besoin, puis envoie chaque message toi-même.</p>
{alertes}{section_prospects}{''.join(cartes) or vide}
{"<details><summary>Entreprises écartées (" + str(len(ECARTES)) + ")</summary><ul>" + "".join(f"<li>{html.escape(x)}</li>" for x in ECARTES) + "</ul></details>" if ECARTES else ""}
<p style="font-size:12px;color:#888">Sources du jour — {html.escape(stats) or "aucune"}</p></body></html>"""


def envoyer_recap(contenu: str, nb: int) -> None:
    user, pwd = os.environ.get("EMAIL_ADRESSE"), os.environ.get("EMAIL_MOT_DE_PASSE_APP")
    dest = os.environ.get("EMAIL_DESTINATAIRE", user)
    if not (user and pwd):
        print("Récapitulatif non envoyé par e-mail (identifiants absents)", file=sys.stderr)
        return
    msg = MIMEText(contenu, "html", "utf-8")
    msg["Subject"] = f"🤖 Prospection : {nb} contact(s) à valider"
    msg["From"], msg["To"] = user, dest
    with smtplib.SMTP_SSL(os.environ.get("SMTP_SERVEUR", "smtp.gmail.com"), 465) as s:
        s.login(user, pwd)
        s.send_message(msg)


# ---------- Programme principal ----------

def cle(url: str, texte: str) -> str:
    return hashlib.sha256((url or texte[:200]).strip().lower().encode()).hexdigest()[:16]


def nettoyer_secrets() -> None:
    """Retire espaces et retours à la ligne glissés lors d'un copier-coller (fréquent sur iPad)."""
    for nom in ("CLAUDE_CODE_OAUTH_TOKEN", "EMAIL_ADRESSE", "EMAIL_MOT_DE_PASSE_APP",
                "FRANCE_TRAVAIL_ID", "FRANCE_TRAVAIL_SECRET"):
        if os.environ.get(nom):
            os.environ[nom] = "".join(os.environ[nom].split())


def tester_france_travail() -> None:
    """Teste uniquement la source France Travail (sans appeler Claude) et écrit le résultat dans data/."""
    nettoyer_secrets()
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    try:
        items = lire_france_travail(cfg)
        bilan = f"OK : {len(items)} offre(s) récupérée(s). {STATS}\n" + "\n".join(i["texte"][:120] for i in items[:10])
    except (requests.RequestException, KeyError, ValueError) as err:
        bilan = f"ÉCHEC : {err}"
    # Forme des secrets, sans jamais afficher leur valeur
    for nom in ("FRANCE_TRAVAIL_ID", "FRANCE_TRAVAIL_SECRET"):
        v = os.environ.get(nom, "")
        bilan += (f"\n{nom} : {len(v)} caractères, commence par PAR_ : {v.startswith('PAR_')}, "
                  f"hexadécimal uniquement : {bool(re.fullmatch(r'[0-9a-fA-F]+', v))}")
    if not os.environ.get("FRANCE_TRAVAIL_ID"):
        bilan = "ÉCHEC : secret FRANCE_TRAVAIL_ID absent"
    (ROOT / "data" / "test_france_travail.txt").write_text(bilan)
    print(bilan)


def main() -> None:
    if "--test-france-travail" in sys.argv:
        return tester_france_travail()
    nettoyer_secrets()
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    profil = (ROOT / "profil.md").read_text()
    deja_vus = set(json.loads(SEEN_FILE.read_text())) if SEEN_FILE.exists() else set()

    items = []
    if not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") and not os.environ.get("ANTHROPIC_API_KEY"):
        alerte("Secret CLAUDE_CODE_OAUTH_TOKEN absent : Claude ne peut pas être appelé")
    if cfg["recherche_web"]["actif"]:
        web = recherche_web(cfg)
        print(f"Recherche web : {len(web)} résultat(s)")
        items += web
    if cfg["france_travail"]["actif"]:
        try:
            items += lire_france_travail(cfg)
        except (requests.RequestException, KeyError, ValueError) as err:
            alerte(f"France Travail inaccessible (vérifie FRANCE_TRAVAIL_ID / FRANCE_TRAVAIL_SECRET) : {err}")
    if cfg["emails"]["actif"]:
        try:
            mails = lire_emails(cfg)
            compter("e-mails d'alertes", len(mails))
            items += mails
        except (imaplib.IMAP4.error, OSError) as err:
            alerte(f"Lecture des e-mails impossible (vérifie l'adresse et le mot de passe d'application) : {err}")
    items += lire_rss(cfg)

    prospects = []
    if cfg["prospection"]["actif"]:
        from prospection import prospecter
        prospects = prospecter(cfg, profil, deja_vus)

    nouveaux = [i for i in items if cle(i["url"], i["texte"]) not in deja_vus]
    nouveaux = nouveaux[:cfg["max_annonces_analysees"]]
    print(f"{len(items)} contenus collectés, {len(nouveaux)} nouveaux analysés")
    compter("nouvelles annonces analysées", len(nouveaux))

    opps: List[Opportunite] = []
    urls_vues = set()
    lots = [nouveaux[i:i + 5] for i in range(0, len(nouveaux), 5)]
    with ThreadPoolExecutor(3) as pool:
        futurs = [(lot, pool.submit(analyser, lot, profil, cfg)) for lot in lots]
        for lot, futur in futurs:
            try:
                resultat = futur.result()
            except ErreurClaude as err:
                alerte(f"Analyse impossible pour {len(lot)} annonce(s) : {err}")
                continue
            for o in resultat:
                if o.score >= cfg["score_minimum"] and o.url not in urls_vues:
                    urls_vues.add(o.url)
                    opps.append(o)
            deja_vus.update(cle(i["url"], i["texte"]) for i in lot)

    opps.sort(key=lambda o: o.score, reverse=True)
    contenu = generer_html(opps, prospects)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / f"{datetime.now():%Y-%m-%d}.html").write_text(contenu)
    SEEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    SEEN_FILE.write_text(json.dumps(sorted(deja_vus)))
    try:
        envoyer_recap(contenu, len(opps) + len(prospects))
    except (smtplib.SMTPException, OSError) as err:
        alerte(f"Envoi du récapitulatif par e-mail impossible : {err}")
    print(f"{len(prospects)} prospect(s) et {len(opps)} annonce(s) retenus")
    if ALERTES:
        sys.exit("Terminé avec des problèmes : " + " | ".join(ALERTES))


if __name__ == "__main__":
    main()
