"""Contrat de l'API : ce que l'application envoie (question + digest) et reçoit."""
import json
import math
import re
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, Field, computed_field, model_validator

_CARACTERES_CONTROLE = re.compile(r"[\x00-\x1f\x7f]")
_BALISES = re.compile(r"[<>]")


def _nettoyer(valeur):
    """Neutralise les textes saisis par l'utilisateur avant de les mettre dans le prompt :
    pas de retours à la ligne ni de chevrons, pour qu'un libellé ne puisse pas
    sortir du bloc <donnees_budget> ni se faire passer pour une consigne."""
    if not isinstance(valeur, str):
        return valeur
    valeur = _CARACTERES_CONTROLE.sub(" ", valeur)
    valeur = _BALISES.sub("", valeur)
    return " ".join(valeur.split())


Court = Annotated[str, BeforeValidator(_nettoyer), Field(max_length=80)]
Libelle = Annotated[str, BeforeValidator(_nettoyer), Field(max_length=120)]


class Portefeuille(BaseModel):
    nom: Court
    type: Court | None = None  # ex. "espece" / "numerique"
    solde: int


class Budget(BaseModel):
    portefeuille: Court | None = None
    categorie: Court
    periode: Court = "mensuelle"
    montant_defini: int = Field(ge=0)
    montant_consomme: int = Field(ge=0)

    # Calculés ici (et non par le LLM) pour que les chiffres soient fiables.
    @computed_field  # type: ignore[prop-decorator]
    @property
    def montant_restant(self) -> int:
        return self.montant_defini - self.montant_consomme

    @computed_field  # type: ignore[prop-decorator]
    @property
    def pourcentage_consomme(self) -> float:
        if self.montant_defini == 0:
            return 0.0
        return round(100 * self.montant_consomme / self.montant_defini, 1)


class DepenseCategorie(BaseModel):
    mois: Annotated[str, Field(pattern=r"^\d{4}-\d{2}$")]  # "2026-11"
    categorie: Court
    montant: int = Field(ge=0)


class Transaction(BaseModel):
    date: date
    type: Court  # "depense", "versement", "transfert"...
    montant: int = Field(ge=0)
    categorie: Court | None = None
    portefeuille: Court | None = None
    libelle: Libelle | None = None


class ContexteFinancier(BaseModel):
    """Le « digest » construit par l'application à partir de sa base locale."""

    date_du_jour: date
    devise: Court = "Ar"
    portefeuille_selectionne: Court | None = None  # None ou "Tous" = vue globale
    periode_analysee: Court | None = None
    portefeuilles: list[Portefeuille] = Field(default_factory=list, max_length=20)
    budgets: list[Budget] = Field(default_factory=list, max_length=60)
    depenses_par_categorie: list[DepenseCategorie] = Field(default_factory=list, max_length=200)
    transactions_recentes: list[Transaction] = Field(default_factory=list, max_length=30)
    frais_transfert_total: int = Field(default=0, ge=0)


class Message(BaseModel):
    role: Literal["user", "assistant"]
    contenu: str = Field(min_length=1, max_length=2000)


# --- Outils : l'application déclare des fonctions de LECTURE que Gemini peut demander ------------------------------
# Boucle (l'API reste sans état) :
#   1. l'app envoie question + digest + `outils`  ->  l'API répond soit `reponse`, soit `appels_outils` ;
#   2. l'app exécute les appels EN LOCAL, puis renvoie la même requête avec `etapes` complété
#      (les appels demandés + leurs résultats)  ->  retour en 1, jusqu'à une `reponse`.
MAX_OUTILS = 12
MAX_APPELS_PAR_ETAPE = 4
MAX_ETAPES_SCHEMA = 5          # plafond du contrat ; la limite effective est MAX_TOOL_STEPS (config)
TAILLE_MAX_RESULTAT = 20_000   # caractères de JSON par résultat d'outil
TAILLE_MAX_ETAPES = 120_000    # caractères de JSON pour l'ensemble des étapes

NomOutil = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")]
NomParametre = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,29}$")]
Description = Annotated[str, BeforeValidator(_nettoyer), Field(min_length=1, max_length=300)]
IdentifiantAppel = Annotated[str, Field(max_length=100, pattern=r"^[A-Za-z0-9._:\-]+$")]
# Signature de pensée de Gemini 3 : opaque, à renvoyer telle quelle avec l'appel qui la portait.
SignaturePensee = Annotated[str, Field(max_length=20_000, pattern=r"^[A-Za-z0-9+/=_\-]+$")]
Argument = Annotated[str, BeforeValidator(_nettoyer), Field(max_length=200)] | bool | int | float | None


def _assainir(valeur, profondeur: int = 0):
    """Résultat d'outil -> JSON sûr : textes nettoyés comme le digest (le contenu vient de la base de l'utilisateur :
    ce sont des DONNÉES, jamais des consignes), profondeur et tailles bornées, pas de NaN."""
    if profondeur > 5:
        raise ValueError("résultat d'outil trop profond (5 niveaux au plus)")
    if valeur is None or isinstance(valeur, (bool, int)):
        return valeur
    if isinstance(valeur, float):
        return valeur if math.isfinite(valeur) else None
    if isinstance(valeur, str):
        return _nettoyer(valeur)[:300]
    if isinstance(valeur, list):
        if len(valeur) > 100:
            raise ValueError("liste trop longue dans un résultat d'outil (100 éléments au plus)")
        return [_assainir(v, profondeur + 1) for v in valeur]
    if isinstance(valeur, dict):
        if len(valeur) > 60:
            raise ValueError("objet trop grand dans un résultat d'outil (60 clés au plus)")
        return {_nettoyer(str(cle))[:60]: _assainir(v, profondeur + 1) for cle, v in valeur.items()}
    raise ValueError("type non pris en charge dans un résultat d'outil")


def _assainir_resultat(valeur):
    if not isinstance(valeur, dict):
        raise ValueError("le contenu d'un résultat d'outil doit être un objet JSON")
    propre = _assainir(valeur)
    if len(json.dumps(propre, ensure_ascii=False)) > TAILLE_MAX_RESULTAT:
        raise ValueError(f"résultat d'outil trop volumineux ({TAILLE_MAX_RESULTAT} caractères au plus)")
    return propre


class ParametreOutil(BaseModel):
    type: Literal["string", "integer", "number", "boolean"] = "string"
    description: Description | None = None
    enum: list[Court] | None = Field(default=None, max_length=30)  # valeurs permises (texte seulement)

    @model_validator(mode="after")
    def _enum_texte(self):
        if self.enum and self.type != "string":
            raise ValueError("enum n'est permis que pour un paramètre de type string")
        return self


class Outil(BaseModel):
    """Une fonction de lecture que l'application sait exécuter. Déclaration volontairement simple (paramètres à plat :
    texte, entier, nombre, booléen) ; l'API la convertit au format de Gemini."""

    nom: NomOutil
    description: Description
    parametres: dict[NomParametre, ParametreOutil] = Field(default_factory=dict, max_length=8)
    obligatoires: list[NomParametre] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def _obligatoires_declares(self):
        inconnus = [n for n in self.obligatoires if n not in self.parametres]
        if inconnus:
            raise ValueError(f"paramètre obligatoire non déclaré : {', '.join(inconnus)}")
        return self


class AppelOutil(BaseModel):
    """Un appel demandé par Gemini (réponse de l'API), à renvoyer tel quel dans `etapes` avec son résultat."""

    id: IdentifiantAppel | None = None
    nom: NomOutil
    arguments: dict[NomParametre, Argument] = Field(default_factory=dict, max_length=8)
    signature: SignaturePensee | None = None


class ResultatOutil(BaseModel):
    """Ce que l'application a obtenu en exécutant l'appel (objet JSON ; {"erreur": "..."} si l'outil a échoué)."""

    id: IdentifiantAppel | None = None
    nom: NomOutil
    contenu: Annotated[dict[str, Any], BeforeValidator(_assainir_resultat)]


class EtapeOutils(BaseModel):
    """Un tour de la boucle : les appels demandés par Gemini et leurs résultats, dans le même ordre."""

    appels: list[AppelOutil] = Field(min_length=1, max_length=MAX_APPELS_PAR_ETAPE)
    resultats: list[ResultatOutil] = Field(min_length=1, max_length=MAX_APPELS_PAR_ETAPE)

    @model_validator(mode="after")
    def _alignes(self):
        if [a.nom for a in self.appels] != [r.nom for r in self.resultats]:
            raise ValueError("chaque appel doit avoir son résultat, dans le même ordre")
        return self


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    historique: list[Message] = Field(default_factory=list, max_length=10)
    contexte: ContexteFinancier
    # "texte" pour customTkinter (pas de rendu Markdown), "markdown" pour le web.
    format: Literal["texte", "markdown"] = "texte"
    # Outils que l'application sait exécuter (facultatif : sans outils, l'API répond comme avant).
    outils: list[Outil] = Field(default_factory=list, max_length=MAX_OUTILS)
    # Étapes déjà faites pour CETTE question (vide au premier appel).
    etapes: list[EtapeOutils] = Field(default_factory=list, max_length=MAX_ETAPES_SCHEMA)

    @model_validator(mode="after")
    def _outils_coherents(self):
        noms = [o.nom for o in self.outils]
        if len(noms) != len(set(noms)):
            raise ValueError("deux outils portent le même nom")
        if self.etapes and not self.outils:
            raise ValueError("des étapes d'outils sont fournies sans déclarer d'outils")
        declares = {o.nom: o for o in self.outils}
        for etape in self.etapes:
            for appel in etape.appels:
                outil = declares.get(appel.nom)
                if outil is None:
                    raise ValueError(f"étape : outil non déclaré « {appel.nom} »")
                inconnus = set(appel.arguments) - set(outil.parametres)
                if inconnus:
                    raise ValueError(f"étape : arguments inconnus pour « {appel.nom} » : {', '.join(sorted(inconnus))}")
        taille = len(json.dumps([e.model_dump(mode="json") for e in self.etapes], ensure_ascii=False))
        if taille > TAILLE_MAX_ETAPES:
            raise ValueError(f"étapes d'outils trop volumineuses ({TAILLE_MAX_ETAPES} caractères au plus)")
        return self


class ChatResponse(BaseModel):
    # Soit une réponse (`reponse` rempli), soit une demande d'outils (`appels_outils` non vide, `reponse` vide) :
    # dans ce cas l'application exécute les appels et renvoie la requête avec une étape de plus.
    reponse: str = ""
    suggestions: list[str] = Field(default_factory=list)
    modele: str
    en_cache: bool = False
    appels_outils: list[AppelOutil] = Field(default_factory=list)
