# 🤖 Agent de prospection freelance

Chaque matin en semaine, l'agent :

1. **cherche** les annonces et posts récents sur l'automatisation et les agents IA (LinkedIn, Malt, Codeur, Free-Work, etc.) via la recherche web de Claude, sans scraper LinkedIn ;
2. **lit** tes alertes LinkedIn et tes propositions Malt reçues par e-mail ;
3. **note** chaque opportunité de 0 à 10 par rapport à ton profil ;
4. **rédige** un message personnalisé qui précise qu'il a été préparé par ton agent IA ;
5. **t'envoie un récapitulatif** par e-mail. Tu relis, tu copies, tu envoies : rien ne part sans toi.

## Installation (environ 15 minutes, une seule fois)

### 1. Compléter ton profil
Ouvre `profil.md` et colle le contenu de ton profil Malt : compétences, projets, résultats chiffrés.
**C'est ce qui fait la qualité des messages.** L'agent n'invente jamais de références.

### 2. Créer un dépôt GitHub privé
Crée un dépôt **privé** sur github.com et dépose-y tous ces fichiers.

### 3. Obtenir les clés
- **Jeton de ton abonnement Claude** (aucun coût supplémentaire) : sur ton ordinateur, installe Claude Code
  (`npm install -g @anthropic-ai/claude-code`) puis lance `claude setup-token`. Connecte-toi et copie le jeton affiché.
- **Mot de passe d'application Gmail** : Compte Google → Sécurité → Validation en 2 étapes → *Mots de passe des applications*. Ne mets pas ton vrai mot de passe.

### 4. Ajouter les secrets dans GitHub
Dépôt → Settings → Secrets and variables → Actions → *New repository secret* :

| Nom | Valeur |
|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | le jeton de `claude setup-token` |
| `EMAIL_ADRESSE` | ton adresse Gmail |
| `EMAIL_MOT_DE_PASSE_APP` | le mot de passe d'application |

### 5. Activer les alertes
- **LinkedIn** : Emplois → recherche « automatisation », « n8n », « agent IA », « freelance » → *Activer l'alerte*.
- **Malt** : vérifie que les notifications de projets par e-mail sont activées.

### 6. Premier lancement
Onglet **Actions** → *Prospection quotidienne* → **Run workflow**. Le récapitulatif arrive par e-mail en quelques minutes.

## Réglages
Tout se règle dans `config.yaml` : note minimale, mots-clés, sites, expéditeurs d'e-mails, flux RSS.
Les récapitulatifs sont aussi archivés dans `data/recaps/`.

## Coût
Gratuit en plus de ton abonnement Claude : l'agent utilise ton quota d'abonnement (une exécution par jour).
Pour l'économiser, mets `modele: "sonnet"` dans `config.yaml`. GitHub Actions est gratuit pour cet usage.

## Lancer en local (facultatif)
```bash
pip install -r requirements.txt
npm install -g @anthropic-ai/claude-code   # puis `claude` une fois pour te connecter
export EMAIL_ADRESSE=... EMAIL_MOT_DE_PASSE_APP=...
python agent.py
```
