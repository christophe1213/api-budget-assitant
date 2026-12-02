"""API externe de l'assistant budget : reçoit une question + un digest, interroge Gemini."""
import hashlib
import json
import logging
import math
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware

from .config import Settings, get_settings
from .gemini import GeminiClient, GeminiError, GeminiQuotaError
from .prompts import construire_instruction_systeme
from .schemas import ChatRequest, ChatResponse
from .security import CacheTTL, FenetreGlissante, authentifier

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("assistant_budget")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    if not settings.gemini_api_key:
        logger.warning("GEMINI_API_KEY est vide : /chat répondra 503.")
    if not settings.api_tokens:
        logger.warning("API_TOKENS est vide : aucun appareil ne pourra s'authentifier.")
    logger.info("Appareils autorisés : %d | modèle : %s", len(settings.api_tokens), settings.gemini_model)
    if settings.cors_origins:
        logger.info("CORS autorisé pour : %s", ", ".join(settings.cors_origins))
    else:
        logger.info("CORS désactivé (CORS_ORIGINS vide) : une page web externe ne pourra pas appeler l'API.")
    app.state.http = httpx.AsyncClient(timeout=settings.gemini_timeout)
    app.state.limiteur = FenetreGlissante()
    app.state.cache = CacheTTL(settings.cache_ttl)
    yield
    await app.state.http.aclose()


app = FastAPI(title="Assistant Budget API", version="1.0.0", lifespan=lifespan)

_origines = get_settings().cors_origins
if _origines:  # utile seulement pour la version web (PWA) ; le desktop n'en a pas besoin
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(_origines),
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type"],
    )


def get_gemini(request: Request, settings: Settings = Depends(get_settings)) -> GeminiClient:
    return GeminiClient(settings, request.app.state.http)


def _cle_cache(modele: str, requete: ChatRequest) -> str:
    print(modele, requete)
    empreinte = json.dumps(
        {
            "m": modele,
            "q": requete.question.strip(),
            "h": [m.model_dump() for m in requete.historique],
            "c": requete.contexte.model_dump(mode="json"),
            "f": requete.format,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(empreinte.encode()).hexdigest()


@app.get("/health")
async def health(settings: Settings = Depends(get_settings)):
    return {
        "statut": "ok",
        "modele": settings.gemini_model,
        "gemini_configure": bool(settings.gemini_api_key),
        "jetons_configures": bool(settings.api_tokens),
        "cors_actif": bool(settings.cors_origins),
    }


@app.post("/chat", response_model=ChatResponse)
async def chat(
    requete: ChatRequest,
    request: Request,
    appareil: str = Depends(authentifier),
    settings: Settings = Depends(get_settings),
    gemini: GeminiClient = Depends(get_gemini),
):
    print("a")
    if not settings.gemini_api_key:
        raise HTTPException(503, "Assistant non configuré côté serveur.")

    # 1. Cache : une question identique sur le même digest ne consomme pas de quota.
    cle = _cle_cache(settings.gemini_model, requete)
    en_cache = request.app.state.cache.get(cle)
    if en_cache is not None:
        logger.info("chat appareil=%s cache=oui", appareil)
        return ChatResponse(**en_cache, en_cache=True)

    # 2. Limitation de débit : par appareil, et globale (le quota Gemini est partagé).
    attente = request.app.state.limiteur.consommer(
        [
            (f"{appareil}:minute", settings.limite_par_minute, 60),
            (f"{appareil}:jour", settings.limite_par_jour, 86400),
            ("global:minute", settings.limite_globale_par_minute, 60),
        ]
    )
    if attente is not None:
        raise HTTPException(
            429,
            "Trop de questions en peu de temps, réessayez dans un instant.",
            headers={"Retry-After": str(math.ceil(attente))},
        )

    # 3. Appel à Gemini.
    systeme = construire_instruction_systeme(requete.contexte, requete.format)
    debut = time.perf_counter()
    print("b")
    try:
        reponse, suggestions = await gemini.generer(systeme, requete.historique, requete.question)
    except GeminiQuotaError as exc:
        logger.warning("chat appareil=%s quota Gemini atteint", appareil)
        raise HTTPException(
            429,
            "L'assistant a atteint son quota, réessayez plus tard.",
            headers={"Retry-After": str(exc.retry_after)},
        )
    except GeminiError as exc:
        logger.warning("chat appareil=%s erreur=%s", appareil, exc.message)
        print("c")
        print(exc.status_code, exc.message)
        raise HTTPException(exc.status_code, exc.message)

    # On ne journalise ni la question ni le digest (données financières).
    logger.info("chat appareil=%s cache=non duree=%.2fs", appareil, time.perf_counter() - debut)
    resultat = {"reponse": reponse, "suggestions": suggestions, "modele": settings.gemini_model}
    request.app.state.cache.set(cle, resultat)
    return ChatResponse(**resultat, en_cache=False)
