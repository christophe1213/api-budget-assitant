"""Client minimal pour l'API REST Gemini (generateContent), via httpx."""
import asyncio
import json
import logging
import re
from dataclasses import dataclass, field

import httpx
from pydantic import ValidationError

from .config import Settings
from .schemas import MAX_APPELS_PAR_ETAPE, AppelOutil, EtapeOutils, Message, Outil

logger = logging.getLogger("assistant_budget")

SCHEMA_REPONSE = {
    "type": "OBJECT",
    "properties": {
        "reponse": {"type": "STRING"},
        "suggestions": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["reponse"],
}


@dataclass
class ResultatGemini:
    """Ce que Gemini a produit pour une requête avec outils : une réponse, OU des appels d'outils à exécuter."""

    reponse: str = ""
    suggestions: list[str] = field(default_factory=list)
    appels: list[AppelOutil] = field(default_factory=list)


class AppelInvalide(Exception):
    """Gemini a demandé un outil inconnu ou avec de mauvais arguments."""


_TYPES_GEMINI = {"string": "STRING", "integer": "INTEGER", "number": "NUMBER", "boolean": "BOOLEAN"}


class GeminiError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class GeminiQuotaError(GeminiError):
    def __init__(self, retry_after: int = 60):
        super().__init__("Quota Gemini atteint.", 429)
        self.retry_after = retry_after


class GeminiClient:
    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self.settings = settings
        self.http = http

    async def generer(
        self, systeme: str, historique: list[Message], question: str
    ) -> tuple[str, list[str]]:
        corps = {
            "systemInstruction": {"parts": [{"text": systeme}]},
            "contents": self._contenus(historique, question),
            "generationConfig": {
                "temperature": 0.4,
                "maxOutputTokens": self.settings.max_output_tokens,
                "responseMimeType": "application/json",
                "responseSchema": SCHEMA_REPONSE,
            },
        }
        donnees = await self._appeler(corps)
        return self._extraire(donnees)

    async def generer_avec_outils(
        self,
        systeme: str,
        historique: list[Message],
        question: str,
        outils: list[Outil],
        etapes: list[EtapeOutils],
        forcer_reponse: bool = False,
    ) -> ResultatGemini:
        """Comme `generer`, mais Gemini peut demander des outils (function calling).

        `etapes` : les tours déjà faits pour cette question (appels demandés + résultats obtenus par l'application),
        rejoués dans la conversation. `forcer_reponse` : dernière étape autorisée, les outils sont déclarés mais
        Gemini ne peut plus en appeler (mode NONE) : il doit répondre avec ce qu'il a.

        Pas de `responseSchema` ici : Gemini ne l'accepte pas toujours avec des outils. La consigne demande le même
        JSON {reponse, suggestions} en texte, et `_extraire` sait aussi se rabattre sur du texte brut.
        """
        corps = {
            "systemInstruction": {"parts": [{"text": systeme}]},
            "contents": self._contenus(historique, question) + self._contenus_etapes(etapes),
            "tools": [{"functionDeclarations": [self._declaration(o) for o in outils]}],
            "toolConfig": {"functionCallingConfig": {"mode": "NONE" if forcer_reponse else "AUTO"}},
            "generationConfig": {"temperature": 0.4, "maxOutputTokens": self.settings.max_output_tokens},
        }
        for _tentative in range(2):  # un appel mal formé est rare : une seule reprise
            donnees = await self._appeler(corps)
            try:
                return self._analyser(donnees, outils)
            except AppelInvalide as exc:
                logger.warning("Appel d'outil invalide demandé par Gemini : %s", exc)
        raise GeminiError("L'assistant a demandé un outil de façon invalide, réessayez.", 502)

    @staticmethod
    def _declaration(outil: Outil) -> dict:
        declaration: dict = {"name": outil.nom, "description": outil.description}
        if outil.parametres:  # Gemini refuse un objet de paramètres vide : on l'omet pour un outil sans paramètre
            proprietes = {}
            for nom, parametre in outil.parametres.items():
                propriete: dict = {"type": _TYPES_GEMINI[parametre.type]}
                if parametre.description:
                    propriete["description"] = parametre.description
                if parametre.enum:
                    propriete["enum"] = list(parametre.enum)
                proprietes[nom] = propriete
            declaration["parameters"] = {"type": "OBJECT", "properties": proprietes}
            if outil.obligatoires:
                declaration["parameters"]["required"] = list(outil.obligatoires)
        return declaration

    @staticmethod
    def _contenus_etapes(etapes: list[EtapeOutils]) -> list[dict]:
        """Rejoue les tours d'outils : le tour du modèle (ses appels, avec leur signature de pensée si Gemini en a
        donné une : Gemini 3 la réclame) puis le tour de l'utilisateur (les résultats)."""
        contenus: list[dict] = []
        for etape in etapes:
            appels = []
            for appel in etape.appels:
                partie: dict = {"functionCall": {"name": appel.nom, "args": appel.arguments}}
                if appel.id:
                    partie["functionCall"]["id"] = appel.id
                if appel.signature:
                    partie["thoughtSignature"] = appel.signature
                appels.append(partie)
            resultats = []
            for resultat in etape.resultats:
                reponse: dict = {"name": resultat.nom, "response": resultat.contenu}
                if resultat.id:
                    reponse["id"] = resultat.id
                resultats.append({"functionResponse": reponse})
            contenus.append({"role": "model", "parts": appels})
            contenus.append({"role": "user", "parts": resultats})
        return contenus

    def _analyser(self, donnees: dict, outils: list[Outil]) -> ResultatGemini:
        parties = ((donnees.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        appels = [
            (partie["functionCall"], partie.get("thoughtSignature"))
            for partie in parties
            if isinstance(partie, dict) and isinstance(partie.get("functionCall"), dict)
        ]
        if appels:  # des appels d'outils : ils priment sur un éventuel texte qui les accompagne
            return ResultatGemini(appels=self._valider_appels(appels[:MAX_APPELS_PAR_ETAPE], outils))
        reponse, suggestions = self._extraire(donnees)
        return ResultatGemini(reponse=reponse, suggestions=suggestions)

    @classmethod
    def _valider_appels(cls, appels: list[tuple[dict, str | None]], outils: list[Outil]) -> list[AppelOutil]:
        declares = {o.nom: o for o in outils}
        valides = []
        for brut, signature in appels:
            outil = declares.get(brut.get("name"))
            if outil is None:
                raise AppelInvalide(f"outil inconnu « {str(brut.get('name'))[:40]} »")
            arguments = cls._arguments(outil, brut.get("args") or {})
            try:
                valides.append(AppelOutil(
                    id=str(brut["id"]) if brut.get("id") else None, nom=outil.nom, arguments=arguments,
                    signature=signature if isinstance(signature, str) and signature else None))
            except ValidationError as exc:
                raise AppelInvalide(f"appel « {outil.nom} » refusé par le contrat : {exc.error_count()} erreur(s)")
        return valides

    @staticmethod
    def _arguments(outil: Outil, bruts: object) -> dict:
        """Garde les arguments déclarés, avec le bon type (conversions évidentes acceptées : « 5 » -> 5, 2026 -> « 2026 »).
        Les arguments inconnus sont ignorés ; un obligatoire absent ou une valeur hors `enum` est un appel invalide."""
        if not isinstance(bruts, dict):
            raise AppelInvalide(f"arguments illisibles pour « {outil.nom} »")
        arguments: dict = {}
        for nom, parametre in outil.parametres.items():
            if bruts.get(nom) is None:
                if nom in outil.obligatoires:
                    raise AppelInvalide(f"« {outil.nom} » : argument obligatoire absent « {nom} »")
                continue
            valeur = bruts[nom]
            try:
                if parametre.type == "string":
                    if isinstance(valeur, (dict, list)):
                        raise ValueError
                    valeur = str(valeur).strip()
                    if parametre.enum and valeur not in parametre.enum:
                        raise ValueError
                elif parametre.type == "boolean":
                    if isinstance(valeur, str) and valeur.lower() in ("true", "false"):
                        valeur = valeur.lower() == "true"
                    if not isinstance(valeur, bool):
                        raise ValueError
                else:
                    if isinstance(valeur, bool) or isinstance(valeur, (dict, list)):
                        raise ValueError
                    nombre = float(valeur)
                    if parametre.type == "integer":
                        if nombre != int(nombre):
                            raise ValueError
                        valeur = int(nombre)
                    else:
                        valeur = int(nombre) if nombre == int(nombre) else nombre
            except (ValueError, TypeError, OverflowError):
                raise AppelInvalide(f"« {outil.nom} » : valeur invalide pour « {nom} »") from None
            arguments[nom] = valeur
        return arguments

    @staticmethod
    def _contenus(historique: list[Message], question: str) -> list[dict]:
        contenus: list[dict] = []
        for message in historique:
            role = "user" if message.role == "user" else "model"
            if not contenus and role == "model":
                continue  # la conversation doit commencer par l'utilisateur
            contenus.append({"role": role, "parts": [{"text": message.contenu}]})
        contenus.append({"role": "user", "parts": [{"text": question}]})
        return contenus

    async def _appeler(self, corps: dict) -> dict:
        url = f"{self.settings.gemini_base_url}/models/{self.settings.gemini_model}:generateContent"
        entetes = {"x-goog-api-key": self.settings.gemini_api_key, "Content-Type": "application/json"}
        derniere_erreur: GeminiError | None = None

        for tentative in range(2):  # 1 essai + 1 reprise sur erreur réseau / 5xx
            try:
                reponse = await self.http.post(url, headers=entetes, json=corps)
            except httpx.TimeoutException:
                derniere_erreur = GeminiError("Gemini n'a pas répondu à temps.", 504)
            except httpx.HTTPError as exc:
                logger.warning("Erreur réseau vers Gemini : %s", type(exc).__name__)
                derniere_erreur = GeminiError("Gemini est injoignable.", 502)
            else:
                if reponse.status_code == 200:
                    return reponse.json()
                if reponse.status_code == 429:
                    raise GeminiQuotaError(self._delai(reponse))
                if reponse.status_code >= 500:
                    derniere_erreur = GeminiError("Gemini est momentanément indisponible.", 502)
                else:
                    # 400/401/403/404 : clé, modèle ou requête invalide. Détail en log seulement.
                    logger.error("Gemini a refusé la requête (%s) : %s",
                                 reponse.status_code, reponse.text[:300])
                    raise GeminiError("Erreur de configuration de l'assistant côté serveur.", 502)
            if tentative == 0:
                await asyncio.sleep(0.5)
        assert derniere_erreur is not None
        raise derniere_erreur

    @staticmethod
    def _delai(reponse: httpx.Response) -> int:
        try:
            return max(1, int(float(reponse.headers.get("retry-after", "60"))))
        except ValueError:
            return 60

    @staticmethod
    def _extraire(donnees: dict) -> tuple[str, list[str]]:
        candidats = donnees.get("candidates") or []
        if not candidats:
            motif = (donnees.get("promptFeedback") or {}).get("blockReason")
            if motif:
                raise GeminiError("La question a été refusée par les filtres de sécurité.", 422)
            raise GeminiError("Réponse vide de Gemini.", 502)

        parties = (candidats[0].get("content") or {}).get("parts") or []
        texte = "".join(p.get("text", "") for p in parties if not p.get("thought")).strip()
        if not texte:
            raise GeminiError("Réponse vide de Gemini.", 502)

        # Cas normal : JSON {"reponse": ..., "suggestions": [...]}
        brut = re.sub(r"^```(?:json)?\s*|\s*```$", "", texte)
        try:
            objet = json.loads(brut)
        except json.JSONDecodeError:
            return texte, []  # secours : on renvoie le texte tel quel
        if not isinstance(objet, dict) or not isinstance(objet.get("reponse"), str):
            return texte, []
        suggestions = [
            s.strip()[:120] for s in objet.get("suggestions", []) if isinstance(s, str) and s.strip()
        ][:3]
        return objet["reponse"].strip(), suggestions
