"""Configuration lue depuis les variables d'environnement (voir .env.example)."""
import logging
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger("assistant_budget")

LONGUEUR_MIN_JETON = 16


def charger_env(chemin: Path | None = None) -> Path | None:
    """Charge un fichier .env (lignes CLE=VALEUR) sans écraser les variables déjà définies.

    Sans argument, cherche d'abord dans le dossier courant puis à la racine du projet.
    Pas de commentaire en fin de ligne (un jeton peut contenir « # »). Renvoie le fichier lu.
    """
    if chemin is None and os.environ.get("SKIP_DOTENV") == "1":
        return None  # utilisé par les tests pour rester hermétiques
    candidats = [chemin] if chemin else [
        Path.cwd() / ".env",
        Path(__file__).resolve().parent.parent / ".env",
    ]
    for candidat in candidats:
        if not candidat.is_file():
            continue
        for ligne in candidat.read_text(encoding="utf-8-sig").splitlines():
            ligne = ligne.strip()
            if not ligne or ligne.startswith("#") or "=" not in ligne:
                continue
            cle, _, valeur = ligne.partition("=")
            cle = cle.strip().removeprefix("export ").strip()
            valeur = valeur.strip()
            if len(valeur) >= 2 and valeur[0] == valeur[-1] and valeur[0] in "\"'":
                valeur = valeur[1:-1]
            if cle:
                os.environ.setdefault(cle, valeur)
        return candidat
    return None


def _entier(nom: str, defaut: int) -> int:
    brut = os.environ.get(nom, "").strip()
    return int(brut) if brut else defaut


def _decimal(nom: str, defaut: float) -> float:
    brut = os.environ.get(nom, "").strip()
    return float(brut) if brut else defaut


def _liste(nom: str) -> list[str]:
    return [p.strip() for p in os.environ.get(nom, "").split(",") if p.strip()]


def _jetons() -> dict[str, str]:
    """API_TOKENS="portable:abc...,mobile:def..." -> {jeton: nom_appareil}."""
    resultat: dict[str, str] = {}
    for element in _liste("API_TOKENS"):
        nom, separateur, jeton = element.partition(":")
        if not separateur:
            nom, jeton = f"appareil-{len(resultat) + 1}", element
        if len(jeton) < LONGUEUR_MIN_JETON:
            logger.warning("Jeton ignoré pour '%s' : moins de %d caractères.", nom, LONGUEUR_MIN_JETON)
            continue
        resultat[jeton] = nom
    return resultat


@dataclass(frozen=True)
class Settings:
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.8-flash"
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    gemini_timeout: float = 30.0
    max_output_tokens: int = 1024
    api_tokens: dict = None  # type: ignore[assignment]  # {jeton: nom_appareil}
    # Protection du quota gratuit (partagé entre tous les appareils)
    limite_par_minute: int = 6      # par appareil
    limite_par_jour: int = 100      # par appareil (fenêtre glissante de 24 h)
    limite_globale_par_minute: int = 10  # tous appareils confondus
    cache_ttl: int = 300            # secondes ; 0 = cache désactivé
    max_etapes_outils: int = 3      # tours d'outils par question ; à la dernière étape Gemini doit répondre
    cors_origins: tuple = ()

    def __post_init__(self):
        if self.api_tokens is None:
            object.__setattr__(self, "api_tokens", {})


@lru_cache
def get_settings() -> Settings:
    fichier = charger_env()
    logger.info("Fichier .env chargé : %s", fichier if fichier else "aucun (variables d'environnement seulement)")
    return Settings(
        gemini_api_key=os.environ.get("GEMINI_API_KEY", "").strip(),
        gemini_model=os.environ.get("GEMINI_MODEL", "").strip(),
        gemini_base_url=os.environ.get(
            "GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta"
        ).rstrip("/"),
        gemini_timeout=_decimal("GEMINI_TIMEOUT_SECONDS", 30.0),
        max_output_tokens=_entier("MAX_OUTPUT_TOKENS", 1024),
        api_tokens=_jetons(),
        limite_par_minute=_entier("RATE_LIMIT_PER_MINUTE", 6),
        limite_par_jour=_entier("RATE_LIMIT_PER_DAY", 100),
        limite_globale_par_minute=_entier("RATE_LIMIT_GLOBAL_PER_MINUTE", 10),
        cache_ttl=_entier("CACHE_TTL_SECONDS", 300),
        max_etapes_outils=min(max(_entier("MAX_TOOL_STEPS", 3), 1), 5),
        cors_origins="*",
    )
