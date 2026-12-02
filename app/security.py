"""Authentification par jeton, limitation de débit et cache."""
import hmac
import threading
import time
from collections import deque

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import Settings, get_settings


# auto_error=False : on renvoie nous-mêmes un 401 avec un message en français.
# Ce schéma fait apparaître le bouton « Authorize » dans /docs (coller le jeton SEUL).
schema_bearer = HTTPBearer(
    auto_error=False,
    description="Jeton de l'appareil (une valeur de API_TOKENS), sans le mot Bearer.",
)


def authentifier(
    identifiants: HTTPAuthorizationCredentials | None = Depends(schema_bearer),
    settings: Settings = Depends(get_settings),
) -> str:
    """Vérifie l'en-tête « Authorization: Bearer <jeton> » et renvoie le nom de l'appareil."""
    if identifiants is None:
        raise HTTPException(401, "Jeton manquant.", headers={"WWW-Authenticate": "Bearer"})
    fourni = identifiants.credentials.strip().encode()
    appareil = None
    for attendu, nom in settings.api_tokens.items():
        # Comparaison en temps constant, sur tous les jetons (pas de sortie anticipée).
        if hmac.compare_digest(attendu.encode(), fourni):
            appareil = nom
    if appareil is None:
        raise HTTPException(401, "Jeton invalide.", headers={"WWW-Authenticate": "Bearer"})
    return appareil


class FenetreGlissante:
    """Limiteur à fenêtre glissante, en mémoire (suffisant pour une seule instance)."""

    def __init__(self) -> None:
        self._evenements: dict[str, deque[float]] = {}
        self._verrou = threading.Lock()

    def consommer(self, regles: list[tuple[str, int, float]]) -> float | None:
        """regles = [(clé, limite, durée_fenêtre_en_secondes), ...].

        Renvoie None si la requête est autorisée (elle est alors comptée sur toutes
        les règles), sinon le nombre de secondes à attendre avant de réessayer.
        """
        maintenant = time.monotonic()
        with self._verrou:
            attente_max: float | None = None
            for cle, limite, fenetre in regles:
                file = self._evenements.setdefault(cle, deque())
                while file and file[0] <= maintenant - fenetre:
                    file.popleft()
                if len(file) >= limite:
                    attente = file[0] + fenetre - maintenant
                    attente_max = max(attente_max or 0.0, attente)
            if attente_max is not None:
                return max(attente_max, 1.0)
            for cle, _limite, _fenetre in regles:
                self._evenements[cle].append(maintenant)
            return None


class CacheTTL:
    """Petit cache en mémoire avec expiration (évite de rappeler Gemini pour une même question)."""

    def __init__(self, ttl: int, max_entrees: int = 256) -> None:
        self.ttl = ttl
        self.max_entrees = max_entrees
        self._donnees: dict[str, tuple[float, dict]] = {}
        self._verrou = threading.Lock()

    def get(self, cle: str) -> dict | None:
        if self.ttl <= 0:
            return None
        with self._verrou:
            element = self._donnees.get(cle)
            if element is None:
                return None
            expire_a, valeur = element
            if expire_a <= time.monotonic():
                del self._donnees[cle]
                return None
            return valeur

    def set(self, cle: str, valeur: dict) -> None:
        if self.ttl <= 0:
            return
        with self._verrou:
            if len(self._donnees) >= self.max_entrees:
                self._donnees.pop(next(iter(self._donnees)))  # le plus ancien
            self._donnees[cle] = (time.monotonic() + self.ttl, valeur)
