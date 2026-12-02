# Assistant Budget API

API intermédiaire (FastAPI) entre l'application de budget (desktop / web / mobile) et Gemini.

```
App → POST /chat (question + digest + jeton) → cette API → Gemini → réponse → App
```

- La clé Gemini reste **uniquement** côté serveur.
- Les chiffres (reste du budget, % consommé) sont calculés ici, pas par le LLM.
- L'API est **sans état** : aucune donnée financière n'est stockée, et ni la question ni le digest ne sont journalisés.

## Démarrage

```bash
python -m venv .venv && source .venv/bin/activate      # Windows : .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env     # Windows : copy .env.example .env  — puis renseigner GEMINI_API_KEY et API_TOKENS
uvicorn app.main:app --reload --port 8000
```

Le fichier `.env` est lu automatiquement au démarrage (dossier courant ou racine du projet). **Redémarrez uvicorn après l'avoir modifié** : `--reload` ne surveille que les fichiers `.py`. Les lignes de démarrage dans la console indiquent le `.env` chargé, le nombre d'appareils et l'état du CORS.

Dans `/docs`, cliquez sur **Authorize** et collez le jeton **seul**, sans le mot `Bearer`.
Documentation interactive : http://localhost:8000/docs

Tests (Gemini simulé, aucun appel réseau) : `pytest`

Essai rapide :

```bash
curl -X POST http://localhost:8000/chat \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer VOTRE_JETON" \
  -d @exemple_requete.json
```

## Contrat

### `GET /health`
`{"statut": "ok", "modele": "...", "gemini_configure": true}` — sans authentification.

### `POST /chat` (en-tête `Authorization: Bearer <jeton>`)

Entrée :

| Champ | Description |
|---|---|
| `question` | 1 à 1000 caractères |
| `historique` | 10 derniers messages max : `{role: "user"\|"assistant", contenu}` |
| `format` | `"texte"` (défaut, pour customTkinter) ou `"markdown"` (web) |
| `contexte` | le digest : voir `exemple_requete.json` et `app/schemas.py` |

Sortie : `{"reponse": "...", "suggestions": ["..."], "modele": "...", "en_cache": false}`

Codes d'erreur :

| Code | Cause |
|---|---|
| 401 | jeton absent ou invalide |
| 422 | requête invalide, ou question refusée par les filtres de Gemini |
| 429 | trop de requêtes (en-tête `Retry-After` en secondes) ou quota Gemini atteint |
| 502 / 504 | Gemini indisponible, injoignable ou trop lent |
| 503 | `GEMINI_API_KEY` non configurée |

## Sécurité et quotas

- **Jetons par appareil** (`API_TOKENS=nom:jeton,...`) : on peut en révoquer un sans toucher aux autres.
- **Limites** par appareil (minute, jour) et **globale** (minute) : le quota gratuit Gemini est partagé par tous vos utilisateurs. Réglez-les selon les limites de votre modèle, visibles dans Google AI Studio.
- **Cache** de 5 minutes sur les requêtes strictement identiques (même question, même digest).
- Les textes saisis par l'utilisateur (libellés, noms) sont nettoyés (pas de retour à la ligne ni de `<` / `>`) avant d'entrer dans le prompt, et le prompt demande d'ignorer toute consigne contenue dans les données.
- Le limiteur et le cache sont **en mémoire** : lancez une seule instance (un seul worker). Pour plusieurs instances, il faudra les déplacer dans Redis.
- Hébergez l'API en **HTTPS** (des données financières transitent).
- Le palier gratuit de Gemini peut permettre à Google d'utiliser les contenus envoyés pour améliorer ses produits : vérifiez les conditions en vigueur, envoyez le strict nécessaire dans le digest et informez l'utilisateur.

## Déploiement (Hugging Face Spaces, Docker)

1. Créer un Space de type *Docker* et y pousser ce dossier.
2. Ajouter `GEMINI_API_KEY` et `API_TOKENS` dans *Settings → Secrets* (jamais dans le dépôt).
3. Le `Dockerfile` écoute sur le port 7860.
