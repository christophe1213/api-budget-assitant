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
| `outils` | facultatif : fonctions de lecture que l'application sait exécuter (voir « Outils ») |
| `etapes` | facultatif : appels d'outils déjà faits pour cette question, avec leurs résultats |

Sortie : `{"reponse": "...", "suggestions": ["..."], "modele": "...", "en_cache": false, "appels_outils": []}`
(`appels_outils` est vide sauf si Gemini demande des outils : `reponse` est alors vide).

Sans `outils`, l'API répond exactement comme avant.

Codes d'erreur :

| Code | Cause |
|---|---|
| 401 | jeton absent ou invalide |
| 422 | requête invalide, ou question refusée par les filtres de Gemini |
| 429 | trop de requêtes (en-tête `Retry-After` en secondes) ou quota Gemini atteint |
| 502 / 504 | Gemini indisponible, injoignable ou trop lent |
| 503 | `GEMINI_API_KEY` non configurée |

## Outils : consulter l'historique à la demande

Le digest ne contient que l'essentiel et les mois récents : y mettre tout l'historique deviendrait volumineux, lent et
coûteux. À la place, **l'application déclare des outils de lecture** (« résumé d'un mois », « transactions entre deux
dates »…) que Gemini peut demander quand la question le nécessite (« analyse mes dépenses de mai »). Les outils
s'exécutent **dans l'application, sur ses données** : l'API ne reçoit que le petit résultat demandé, jamais la base.

```
App ── question + digest + outils ──────────────────────────────▶ API ──▶ Gemini
App ◀─ appels_outils: [resume_mensuel(mois=2026-05)] ───────────  API ◀── (function call)
App exécute l'outil EN LOCAL
App ── la même requête + etapes: [appels + résultats] ──────────▶ API ──▶ Gemini
App ◀─ reponse: « En mai vous avez dépensé 120 000 Ar… » ───────  API ◀── réponse
```

L'API reste **sans état** : l'application renvoie à chaque tour la même requête avec `etapes` complété. Une question simple
n'utilise qu'un seul appel Gemini (pas de route « devine d'abord » qui doublerait chaque question).

### Déclarer les outils (`outils`)

```json
{"nom": "resume_mensuel",
 "description": "Résumé d'un mois : totaux, dépenses par catégorie, plus grosses dépenses.",
 "parametres": {"mois": {"type": "string", "description": "Mois AAAA-MM"}},
 "obligatoires": ["mois"]}
```

- `nom` : minuscules, chiffres, `_` (40 caractères au plus) ; 12 outils au plus ; `description` : 300 caractères.
- `parametres` : 8 au plus, **à plat**, de type `string` (avec `enum` facultatif), `integer`, `number` ou `boolean`.
  Un outil sans paramètre omet `parametres`.
- Décrivez bien les formats attendus (« AAAA-MM ») : c'est ce qui guide Gemini.
- Un outil `periode_disponible` (première et dernière date) aide Gemini à savoir ce qui existe.

### Le tour de boucle

1. Première requête : `question`, `contexte`, `outils` (et pas d'`etapes`).
2. Si la réponse contient `appels_outils`, par exemple
   `[{"id": "c1", "nom": "resume_mensuel", "arguments": {"mois": "2026-05"}, "signature": "c2lnbm..."}]` :
   exécuter chaque appel localement (valider les arguments, **plafonner la taille du résultat**).
3. Renvoyer la même requête avec une étape de plus. Les `appels` sont **recopiés tels quels** (y compris `id` et
   `signature` : Gemini 3 réclame sa « signature de pensée »), et les `resultats` sont dans le même ordre :

```json
"etapes": [{
  "appels": [{"id": "c1", "nom": "resume_mensuel", "arguments": {"mois": "2026-05"}, "signature": "c2lnbm..."}],
  "resultats": [{"id": "c1", "nom": "resume_mensuel", "contenu": {"total_depenses": 120000, "par_categorie": []}}]
}]
```

4. Répéter jusqu'à ce que `reponse` soit remplie. Si un outil échoue ou ne trouve rien, renvoyer
   `{"erreur": "Aucune donnée pour 2024-01"}` comme `contenu` : Gemini l'expliquera.

### Garde-fous

- **Étapes** : `MAX_TOOL_STEPS` (3 par défaut, 5 au plus). À la dernière étape, Gemini ne peut plus appeler d'outil et doit
  répondre avec ce qu'il a ; au-delà, l'API répond 422.
- **Taille** : 4 appels par étape, 20 000 caractères par résultat, 120 000 pour l'ensemble des étapes (422 sinon).
- **Les résultats sont des données, pas des consignes** : leurs textes sont nettoyés comme le digest (pas de `<` `>`,
  pas de retour à la ligne, 300 caractères au plus par texte), et le prompt rappelle à Gemini de les ignorer s'ils
  contiennent des instructions. Un appel `etapes` vers un outil non déclaré est refusé.
- **Appels invalides** (outil inconnu, argument obligatoire absent, valeur hors `enum`…) : l'API réessaie une fois, puis
  répond 502. Les conversions évidentes sont acceptées (`"5"` pour un entier, `2026` pour un texte).
- **Confidentialité** : les journaux ne contiennent que le nom des outils demandés, jamais les arguments ni les résultats.
- **Quota** : chaque étape est un appel Gemini qui compte dans les limites ci-dessous. Une question avec outils coûte
  2 à 4 appels : relevez `RATE_LIMIT_PER_MINUTE` en conséquence (par ex. 12).
- `GET /health` annonce `outils_supportes` et `max_etapes_outils`.

### Tester sans l'application

`test-assistant.html` contient 12 mois de données de test et trois outils (`periode_disponible`, `resume_mensuel`,
`transactions`) : cochez « Activer les outils » et demandez « Analyse mes dépenses de mai ». La ligne « Données
consultées » montre ce que l'assistant a demandé.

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
