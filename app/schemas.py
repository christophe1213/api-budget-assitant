"""Contrat de l'API : ce que l'application envoie (question + digest) et reçoit."""
import re
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, Field, computed_field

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


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    historique: list[Message] = Field(default_factory=list, max_length=10)
    contexte: ContexteFinancier
    # "texte" pour customTkinter (pas de rendu Markdown), "markdown" pour le web.
    format: Literal["texte", "markdown"] = "texte"


class ChatResponse(BaseModel):
    reponse: str
    suggestions: list[str] = Field(default_factory=list)
    modele: str
    en_cache: bool = False
