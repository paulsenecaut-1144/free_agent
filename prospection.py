"""Prospection directe : trouve des entreprises cibles dans l'annuaire officiel des entreprises,
étudie chacune avec Claude (site web, besoins probables) et prépare un e-mail et un message LinkedIn.

Source : API Recherche d'entreprises (recherche-entreprises.api.gouv.fr), gratuite et sans clé.
Rien n'est envoyé : chaque message arrive dans le récapitulatif, prêt à être relu et envoyé.
"""

import html
import random
from concurrent.futures import ThreadPoolExecutor
from typing import List
from urllib.parse import quote

import requests
from pydantic import BaseModel

from agent import ROOT, ErreurClaude, alerte, claude, compter

ANNUAIRE_URL = "https://recherche-entreprises.api.gouv.fr/search"


class Prospect(BaseModel):
    entreprise: str
    ville: str
    secteur: str
    contact_nom: str  # dirigeant ou responsable identifié, ou ""
    site_web: str  # "" si introuvable
    email_contact: str  # e-mail professionnel public trouvé sur une page, ou ""
    linkedin_url: str  # page LinkedIn de l'entreprise ou du dirigeant, ou ""
    offre: str  # nom de l'offre packagée proposée
    idee: str  # l'opportunité repérée, en 2 ou 3 phrases
    score: int  # 0-10 : potentiel de décrocher une visio
    objet_email: str
    email: str
    message_linkedin: str


def chercher_entreprises(cible: dict, cfg: dict, deja_vus: set) -> List[dict]:
    """Tire au hasard des entreprises actives de la cible, en privilégiant la zone prioritaire."""
    pc = cfg["prospection"]
    params = {"etat_administratif": "A", "per_page": 25}
    if cible.get("naf"):
        params["activite_principale"] = ",".join(cible["naf"])
    if cible.get("section"):
        params["section_activite_principale"] = cible["section"]
    if cible.get("effectifs"):
        params["tranche_effectif_salarie"] = ",".join(cible["effectifs"])
    local = random.random() < pc["part_zone_prioritaire"]
    if local:
        params["departement"] = ",".join(pc["departements_prioritaires"])
    trouvees = []
    for _ in range(3):  # quelques pages au hasard pour varier les prospects d'un jour à l'autre
        params["page"] = random.randint(1, 20 if local else 100)
        r = requests.get(ANNUAIRE_URL, params=params, timeout=30)
        if r.status_code == 429:
            break
        r.raise_for_status()
        for e in r.json().get("results", []):
            if f"siren:{e['siren']}" in deja_vus or any(t["siren"] == e["siren"] for t in trouvees):
                continue
            trouvees.append(e)
        if len(trouvees) >= cible["par_jour"]:
            break
    random.shuffle(trouvees)
    return trouvees[:cible["par_jour"]]


def fiche_annuaire(e: dict) -> str:
    siege = e.get("siege") or {}
    dirigeants = ", ".join(
        f"{d.get('prenoms', '')} {d.get('nom', '')} ({d.get('qualite', '')})".strip()
        for d in (e.get("dirigeants") or [])[:3] if d.get("type_dirigeant") == "personne physique")
    return (f"Nom : {e.get('nom_complet')}\nSIREN : {e['siren']}\n"
            f"Adresse : {siege.get('adresse', '')}\nActivité (NAF) : {e.get('activite_principale')}\n"
            f"Tranche d'effectif INSEE : {e.get('tranche_effectif_salarie') or 'inconnue'} · "
            f"Catégorie : {e.get('categorie_entreprise') or 'inconnue'}\n"
            f"Créée le : {e.get('date_creation', '')}\nDirigeants : {dirigeants or 'non publiés'}")


SYSTEM_PROSPECT = """Tu es l'assistant de prospection de Paul Senecaut. Il réalise des missions ponctuelles,
le soir et le week-end, avec un livrable à la fin, en parallèle de son CDI chez Decathlon.

Son profil :
{profil}

Ses offres packagées :
{offres}

On te donne la fiche officielle d'une entreprise française. Ta mission :
1. Retrouve-la sur le web (WebSearch, puis WebFetch sur son site et ses pages publiques) : site web, activité
   réelle, taille, outils visibles (formulaire de devis, catalogue PDF, réservation, réseaux sociaux…).
2. Trouve un moyen de la contacter : un e-mail professionnel publié sur son site ou dans un annuaire public
   (contact@, accueil@, ou celui du dirigeant s'il est publié). N'invente ni ne devine jamais une adresse.
   Trouve aussi la page LinkedIn de l'entreprise ou le profil du dirigeant, si elle existe.
3. Repère une opportunité concrète et crédible pour elle, en lien avec une des offres packagées, en
   t'appuyant sur ce que tu as vu (ex. « votre formulaire de devis arrive par e-mail : il pourrait générer le
   devis automatiquement »). Choisis l'offre la plus adaptée.
4. Note de 0 à 10 le potentiel d'obtenir un échange en visio. Mets 0 seulement si l'entreprise semble
   fermée ou sans activité réelle, ou si aucune offre n'a de sens pour elle ; dans ce cas, explique
   pourquoi en une phrase dans « idee ». Une petite structure sans site web peut quand même avoir un
   besoin : note-la normalement et prépare le message LinkedIn.
5. Rédige un e-mail de prospection (objet court et concret, 90 à 140 mots) et un message LinkedIn
   (moins de 300 caractères, pour une invitation) :
   - vouvoiement, ton simple et chaleureux, zéro jargon ; s'adresse au dirigeant par son nom s'il est connu ;
   - montre en une phrase que tu as regardé leur activité (« en parcourant votre site, j'ai vu que… »),
     sans jamais prétendre les connaître personnellement ; puis l'idée concrète et le bénéfice
     (temps gagné, estimation prudente présentée comme telle) ;
   - une référence vraie du profil, si elle est pertinente (le dashboard livré au club de football pour un
     club sportif, le projet LOSC pour la data) ; n'invente jamais de références ;
   - présente Paul en une phrase : Business / Data Analyst chez Decathlon et, en parallèle, sa
     micro-entreprise Senecautomatization, qui réalise des projets ponctuels pour les entreprises ;
   - précise que ce message a été préparé par son agent IA puis relu par lui : un exemple de ce qu'il peut
     mettre en place ;
   - termine par une proposition simple : 15 minutes en visio ;
   - pas de prix dans le message ;
   - termine l'e-mail par cette signature, puis la ligne de désinscription :
{signature}
     Si vous ne souhaitez plus recevoir de message de ma part, répondez simplement STOP.
Laisse vide (« ») tout champ que tu n'as pas pu vérifier."""


def etudier(e: dict, profil: str, offres: str, cfg: dict) -> Prospect:
    system = SYSTEM_PROSPECT.format(profil=profil, offres=offres, signature=cfg["prospection"]["signature"])
    return claude(fiche_annuaire(e), Prospect, system=system, outils="WebSearch,WebFetch",
                  modele=cfg.get("modele"))


ECARTES: List[str] = []  # entreprises étudiées mais écartées, avec la raison, listées en fin de récapitulatif


def prospecter(cfg: dict, profil: str, deja_vus: set) -> List[Prospect]:
    offres = (ROOT / "offres.md").read_text()
    entreprises = []
    for cible in cfg["prospection"]["cibles"]:
        try:
            trouvees = chercher_entreprises(cible, cfg, deja_vus)
        except (requests.RequestException, ValueError) as err:
            alerte(f"Annuaire des entreprises inaccessible pour « {cible['nom']} » : {err}")
            continue
        compter(f"prospects {cible['nom']}", len(trouvees))
        entreprises += trouvees

    prospects = []
    with ThreadPoolExecutor(4) as pool:
        futurs = [(e, pool.submit(etudier, e, profil, offres, cfg)) for e in entreprises]
        for e, futur in futurs:
            try:
                p = futur.result()
            except ErreurClaude as err:
                alerte(f"Étude impossible pour {e.get('nom_complet')} : {err}")
                continue
            deja_vus.add(f"siren:{e['siren']}")
            if p.score > 0:
                prospects.append(p)
            else:
                compter("entreprises étudiées puis écartées")
                ECARTES.append(f"{e.get('nom_complet')} ({p.ville or 'ville inconnue'}) : {p.idee}")
    prospects.sort(key=lambda p: p.score, reverse=True)
    return prospects


def carte_prospect(p: Prospect) -> str:
    e = html.escape
    liens = []
    if p.email_contact:
        mailto = f"mailto:{p.email_contact}?subject={quote(p.objet_email)}&body={quote(p.email)}"
        liens.append(f'<a href="{e(mailto)}">✉️ Envoyer l\'e-mail</a>')
    linkedin = p.linkedin_url or \
        f"https://www.linkedin.com/search/results/all/?keywords={quote(p.entreprise + ' ' + p.ville)}"
    liens.append(f'<a href="{e(linkedin)}">💼 LinkedIn</a>')
    if p.site_web:
        liens.append(f'<a href="{e(p.site_web)}">🌐 Site</a>')
    bloc = 'white-space:pre-wrap;background:#f6f6f6;padding:12px;border-radius:8px;font-family:inherit'
    return f"""
<div style="border:1px solid #ddd;border-radius:10px;padding:16px;margin:16px 0">
  <div style="font-size:13px;color:#666">{e(p.secteur)} · {e(p.ville)} · {e(p.offre)} · <b>{p.score}/10</b></div>
  <h3 style="margin:6px 0">{e(p.entreprise)}{' — ' + e(p.contact_nom) if p.contact_nom else ''}</h3>
  <p style="margin:4px 0"><b>Idée :</b> {e(p.idee)}</p>
  <p>{' · '.join(liens)}</p>
  <p style="margin:4px 0"><b>E-mail</b> {('à ' + e(p.email_contact)) if p.email_contact else '(aucune adresse publique trouvée)'} — <b>Objet :</b> {e(p.objet_email)}</p>
  <pre style="{bloc}">{e(p.email)}</pre>
  <p style="margin:4px 0"><b>Message LinkedIn</b></p>
  <pre style="{bloc}">{e(p.message_linkedin)}</pre>
</div>"""
