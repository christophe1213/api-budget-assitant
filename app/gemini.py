"""Client minimal pour l'API REST Gemini (generateContent), via httpx."""
import asyncio
import json
import logging
import re

import httpx

from .config import Settings
from .schemas import Message

logger = logging.getLogger("assistant_budget")

SCHEMA_REPONSE = {
    "type": "OBJECT",
    "properties": {
        "reponse": {"type": "STRING"},
        "suggestions": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["reponse"],
}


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
