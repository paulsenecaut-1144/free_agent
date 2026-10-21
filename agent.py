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
import smtplib
import subprocess
import sys
from datetime import date, datetime, timedelta
from email.header import decode_header, make_header
from email.mime.text import MIMEText
from pathlib import Path
from typing import List, Literal, Optional

import feedparser
import yaml
from pydantic import BaseModel

ROOT = Path(__file__).parent
SEEN_FILE = ROOT / "data" / "deja_vus.json"
OUT_DIR = ROOT / "data" / "recaps"


class ErreurClaude(Exception):
    pass


ALERTES: List[str] = []  # problèmes rencontrés, affichés dans le récapitulatif


def alerte(msg: str) -> None:
    print(msg, file=sys.stderr)
    ALERTES.append(msg)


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
    plateforme: str
    url: str
    resume_besoin: str
    score: int  # 0-10
    raison_score: str
    type_contact: Literal["candidature", "message_linkedin", "commentaire_post", "proposition_malt", "email", "autre"]
    message: str


class Analyse(BaseModel):
    opportunites: List[Opportunite]


class Trouvaille(BaseModel):
    titre: str
    url: str
    plateforme: str
    extrait: str
    date_publication: Optional[str]


class ResultatRecherche(BaseModel):
    resultats: List[Trouvaille]


# ---------- Collecte ----------

def recherche_web(cfg: dict) -> List[dict]:
    """Claude cherche sur le web les annonces et posts récents (sans scraping de LinkedIn)."""
    rw = cfg["recherche_web"]
    prompt = (
        f"Nous sommes le {date.today().isoformat()}. Trouve les annonces de mission, offres freelance "
        "et posts publics publiés ces 7 derniers jours où une entreprise ou une personne cherche "
        "quelqu'un pour de l'automatisation de processus ou l'intégration d'agents IA "
        f"(mots-clés : {', '.join(cfg['mots_cles'])}). "
        f"Cherche en priorité sur : {', '.join(rw['sites'])}. "
        "Priorité à la France et aux entreprises francophones (TPE/PME) : fais d'abord des recherches en "
        "français (posts LinkedIn, Malt, Codeur, Free-Work, ComeUp), puis complète en anglais "
        "seulement s'il reste de la place. Ne garde que les besoins réels et récents "
        "(pas d'articles, pas de formations, pas de profils de freelances qui se présentent). "
        "Donne l'URL exacte de chaque annonce ou post. Fais au maximum 15 recherches."
    )
    try:
        resultat = claude(prompt, ResultatRecherche, outils="WebSearch", modele=cfg.get("modele"))
    except ErreurClaude as err:
        alerte(f"Recherche web impossible : {err}")
        return []
    return [
        {"source": f"web/{t.plateforme}", "url": t.url,
         "texte": f"{t.titre}\nPublié : {t.date_publication or '?'}\n{t.extrait}"}
        for t in resultat.resultats
    ]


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
1. Identifie chaque opportunité distincte. Ignore ce qui n'est pas un besoin réel (publicités, newsletters,
   CDI si le profil les exclut, freelances qui se présentent eux-mêmes).
2. Donne une note de 0 à 10 : adéquation avec le profil, clarté du besoin, chance de décrocher la mission.
3. Rédige le message que le freelance enverra, en français sauf si l'annonce est dans une autre langue :
   - commence par le besoin précis de l'entreprise (montre que l'annonce a été lue) ;
   - propose 2 ou 3 idées concrètes d'automatisation adaptées à leur cas ;
   - si possible, chiffre le gain en heures gagnées (en estimation prudente, présentée comme telle) ;
   - cite une expérience pertinente du profil si elle existe (n'invente jamais de références) ;
   - précise de façon naturelle que ce message a été repéré et préparé par son agent IA puis relu par lui,
     comme démonstration de ce qu'il peut mettre en place chez eux ;
   - termine par une proposition simple (échange de 15 minutes) ;
   - ton direct et chaleureux, sans formules creuses, 120 à 180 mots
     (moins de 280 caractères si type_contact = commentaire_post).
Si l'URL de l'opportunité n'apparaît pas dans le contenu, mets l'URL de la source fournie."""


def analyser(item: dict, profil: str, modele: Optional[str] = None) -> List[Opportunite]:
    contenu = f"Source : {item['source']}\nURL : {item['url']}\n\n{item['texte']}"
    return claude(contenu, Analyse, system=SYSTEM.format(profil=profil), modele=modele).opportunites


# ---------- Récapitulatif ----------

def generer_html(opps: List[Opportunite]) -> str:
    cartes = []
    for o in opps:
        e = html.escape
        cartes.append(f"""
<div style="border:1px solid #ddd;border-radius:10px;padding:16px;margin:16px 0">
  <div style="font-size:13px;color:#666">{e(o.plateforme)} · {e(o.type_contact)} · <b>{o.score}/10</b></div>
  <h3 style="margin:6px 0">{e(o.titre)} — {e(o.entreprise)}</h3>
  <p style="margin:4px 0"><b>Besoin :</b> {e(o.resume_besoin)}</p>
  <p style="margin:4px 0;color:#555"><i>{e(o.raison_score)}</i></p>
  <p><a href="{e(o.url)}">👉 Ouvrir l'annonce</a></p>
  <pre style="white-space:pre-wrap;background:#f6f6f6;padding:12px;border-radius:8px;font-family:inherit">{e(o.message)}</pre>
</div>""")
    vide = "<p>Aucune nouvelle opportunité pertinente aujourd'hui.</p>"
    alertes = ""
    if ALERTES:
        alertes = ('<div style="background:#fff3cd;padding:12px;border-radius:8px"><b>⚠️ Problèmes rencontrés :</b><ul>'
                 + "".join(f"<li>{html.escape(a)}</li>" for a in ALERTES) + "</ul></div>")
    return f"""<html><body style="font-family:-apple-system,Segoe UI,sans-serif;max-width:720px;margin:auto">
<h2>🤖 {len(opps)} opportunité(s) à valider — {date.today().strftime('%d/%m/%Y')}</h2>
<p>Relis, ajuste si besoin, puis copie le message et envoie-le depuis la plateforme.</p>
{alertes}{''.join(cartes) or vide}</body></html>"""


def envoyer_recap(contenu: str, nb: int) -> None:
    user, pwd = os.environ.get("EMAIL_ADRESSE"), os.environ.get("EMAIL_MOT_DE_PASSE_APP")
    dest = os.environ.get("EMAIL_DESTINATAIRE", user)
    if not (user and pwd):
        print("Récapitulatif non envoyé par e-mail (identifiants absents)", file=sys.stderr)
        return
    msg = MIMEText(contenu, "html", "utf-8")
    msg["Subject"] = f"🤖 Prospection : {nb} opportunité(s) à valider"
    msg["From"], msg["To"] = user, dest
    with smtplib.SMTP_SSL(os.environ.get("SMTP_SERVEUR", "smtp.gmail.com"), 465) as s:
        s.login(user, pwd)
        s.send_message(msg)


# ---------- Programme principal ----------

def cle(url: str, texte: str) -> str:
    return hashlib.sha256((url or texte[:200]).strip().lower().encode()).hexdigest()[:16]


def nettoyer_secrets() -> None:
    """Retire espaces et retours à la ligne glissés lors d'un copier-coller (fréquent sur iPad)."""
    for nom in ("CLAUDE_CODE_OAUTH_TOKEN", "EMAIL_ADRESSE", "EMAIL_MOT_DE_PASSE_APP"):
        if os.environ.get(nom):
            os.environ[nom] = "".join(os.environ[nom].split())


def main() -> None:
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
    if cfg["emails"]["actif"]:
        try:
            mails = lire_emails(cfg)
            print(f"E-mails : {len(mails)} trouvé(s)")
            items += mails
        except (imaplib.IMAP4.error, OSError) as err:
            alerte(f"Lecture des e-mails impossible (vérifie l'adresse et le mot de passe d'application) : {err}")
    items += lire_rss(cfg)

    nouveaux = [i for i in items if cle(i["url"], i["texte"]) not in deja_vus]
    print(f"{len(items)} contenus collectés, {len(nouveaux)} nouveaux")

    opps: List[Opportunite] = []
    urls_vues = set()
    for item in nouveaux:
        try:
            for o in analyser(item, profil, cfg.get("modele")):
                if o.score >= cfg["score_minimum"] and o.url not in urls_vues:
                    urls_vues.add(o.url)
                    opps.append(o)
        except ErreurClaude as err:
            alerte(f"Analyse impossible pour {item['url']} : {err}")
            continue
        deja_vus.add(cle(item["url"], item["texte"]))

    opps.sort(key=lambda o: o.score, reverse=True)
    contenu = generer_html(opps)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / f"{datetime.now():%Y-%m-%d}.html").write_text(contenu)
    SEEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    SEEN_FILE.write_text(json.dumps(sorted(deja_vus)))
    try:
        envoyer_recap(contenu, len(opps))
    except (smtplib.SMTPException, OSError) as err:
        alerte(f"Envoi du récapitulatif par e-mail impossible : {err}")
    print(f"{len(opps)} opportunité(s) retenue(s)")
    if ALERTES:
        sys.exit("Terminé avec des problèmes : " + " | ".join(ALERTES))


if __name__ == "__main__":
    main()
