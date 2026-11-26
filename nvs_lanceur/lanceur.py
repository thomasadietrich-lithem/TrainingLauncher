"""Orchestration du démarrage (chap. 16.3 du document directeur).

1. Manifeste signé (sinon : on continue avec ce qui est installé et vérifié).
2. Lanceur trop ancien → installeur silencieux (auto-mise à jour) puis sortie.
3. Mise à jour de chaque exercice publié (compatible avec ce moteur, non marqué en échec).
4. Choix de l'exercice (s'il y en a plusieurs), revérification, exécution, retour arrière si échec au démarrage.
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import subprocess
import sys
import tempfile
from typing import Callable, List, Optional, Tuple

from . import MOTEUR, VERSION
from . import accueil
from .config import CONTACT_EMAIL, TAILLE_MAX_FICHIER, TAILLE_MAX_INSTALLEUR, TAILLE_MAX_MANIFESTE, Reglages
from .depot import Depot
from . import emplacement
from . import preferences
from . import raccourci
from .execution import Resultat, echec_au_demarrage
from . import execution
from .interface import Interface
from .manifeste import Exercice, Manifeste, ManifesteInvalide, lire_manifeste, version_tuple
from . import reseau

log = logging.getLogger("nvs_lanceur")

# Codes de sortie du lanceur (journal / assistance) — aucune donnée patient.
OK = 0
SORTIE_MAJ_LANCEUR = 10
ERR_AUCUN_EXERCICE = 20
ERR_PREMIERE_INSTALLATION = 21
ERR_EXERCICE_KO = 30
SORTIE_SANS_DOSSIER = 40
SORTIE_AVERTISSEMENT_REFUSE = 41
SORTIE_SANS_LANGUE = 42


def configurer_journal(reglages: Reglages) -> None:
    os.makedirs(reglages.racine, exist_ok=True)
    h = logging.handlers.RotatingFileHandler(reglages.fichier_journal, maxBytes=512 * 1024, backupCount=2,
                                             encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.handlers[:] = [h]
    log.setLevel(logging.INFO)


def est_paquet_msix() -> bool:  # pragma: no cover - Windows uniquement
    """Vrai si le lanceur tourne depuis un paquet MSIX (Microsoft Store) : ses mises à jour passent alors par le Store,
    jamais par l'installeur Inno."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        longueur = ctypes.c_uint32(0)
        r = ctypes.windll.kernel32.GetCurrentPackageFullName(ctypes.byref(longueur), None)
        return r == 122   # ERROR_INSUFFICIENT_BUFFER = il y a un paquet ; 15700 = pas de paquet
    except Exception:
        return False


def signature_authenticode_valide(chemin: str) -> bool:  # pragma: no cover - Windows uniquement
    """Vérifie la signature Windows (Authenticode) d'un exécutable. Utilisé seulement si le manifeste l'exige."""
    if os.name != "nt":
        return False
    # 1.2.4 : chemin passé par variable d'environnement (une apostrophe dans le chemin ne casse plus la commande)
    cmd = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
           "(Get-AuthenticodeSignature -LiteralPath $env:NVS_FICHIER_A_VERIFIER).Status"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30,
                             env=dict(os.environ, NVS_FICHIER_A_VERIFIER=chemin),
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return out.stdout.strip() == "Valid"
    except Exception:
        return False


def lancer_installeur(chemin: str) -> None:  # pragma: no cover - Windows uniquement
    """Installeur Inno Setup en mode silencieux ; il relance NeuroVision à la fin (section [Run] de l'installeur)."""
    subprocess.Popen([chemin, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/RELANCER=1"],
                     close_fds=True, creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))


class Lanceur:
    def __init__(self, reglages: Reglages, interface: Interface,
                 executer: Optional[Callable[[str, str, str, str], Resultat]] = None,
                 installer_lanceur: Callable[[str], None] = lancer_installeur,
                 verifier_authenticode: Callable[[str], bool] = signature_authenticode_valide,
                 est_msix: Callable[[], bool] = est_paquet_msix,
                 langue_proposee: Optional[str] = None,
                 famille_paquet: Callable[[], Optional[str]] = raccourci.famille_paquet,
                 creer_raccourci: Callable[[str, str, str], bool] = raccourci.creer):
        self.r = reglages
        self.ui = interface
        self.langue_proposee = langue_proposee          # langue de l'installeur (--langue=…), simple présélection
        self.executer = executer or (lambda entree, donnees, eid, v: execution.lancer(
            entree, donnees, eid, v, journal_enfant=reglages.fichier_journal_enfant, langue=self.ui.langue,
            langue_retour=reglages.fichier_langue_retour, cles_publiques=reglages.cles_publiques))
        self.installer_lanceur = installer_lanceur
        self.verifier_authenticode = verifier_authenticode
        self.est_msix = est_msix
        self.famille_paquet = famille_paquet
        self.creer_raccourci = creer_raccourci
        self.depot = Depot(reglages)

    # ------------------------------------------------------------ manifeste
    def _url(self, relative: str) -> str:
        return reseau.joindre(self.r.url_base, relative)

    def obtenir_manifeste(self) -> Optional[Manifeste]:
        base = f"canal/{self.r.canal}.json"
        try:
            brut = reseau.lire(self._url(base), TAILLE_MAX_MANIFESTE, self.r.delai_reseau_s)
            sig = reseau.lire(self._url(base + ".sig"), 4096, self.r.delai_reseau_s)
            m = lire_manifeste(brut, sig, self.r.cles_publiques, canal_attendu=self.r.canal)
        except reseau.ErreurReseau as exc:
            log.info("manifeste indisponible : %s", exc)
            return None
        except ManifesteInvalide as exc:
            log.warning("manifeste REFUSÉ : %s", exc)
            return None
        plancher = max(self.depot.sequence_vue, self.r.sequence_min)
        if m.sequence < plancher:
            log.warning("manifeste REFUSÉ : sequence %s < %s (déjà vue ou minimum de ce lanceur : retour en arrière)",
                        m.sequence, plancher)
            return None
        if m.sequence > self.depot.sequence_vue:
            self.depot.oublier_echecs_anterieurs(m.sequence)
        self.depot.noter_sequence(m.sequence)
        self.depot.sauver()
        log.info("manifeste sequence %s accepté (%d exercice(s))", m.sequence, len(m.exercices))
        return m

    # ------------------------------------------------------ auto-mise à jour
    def mettre_a_jour_lanceur(self, m: Manifeste) -> bool:
        """True si un installeur a été lancé (le lanceur doit alors se fermer)."""
        try:
            trop_vieux = version_tuple(VERSION) < version_tuple(m.lanceur_version_min)
        except ManifesteInvalide:
            return False
        if not trop_vieux:
            return False
        if self.est_msix():
            log.info("lanceur %s < version_min %s : mise à jour attendue via le Microsoft Store", VERSION,
                     m.lanceur_version_min)
            return False
        if m.installeur is None:
            log.warning("lanceur %s < version_min %s mais aucun installeur publié", VERSION, m.lanceur_version_min)
            return False
        self.ui.progression("maj_lanceur")
        os.makedirs(self.r.dossier_temp, exist_ok=True)
        fd, chemin = tempfile.mkstemp(prefix="Installer_NeuroVision_", suffix=".exe", dir=self.r.dossier_temp)
        os.close(fd)
        try:
            reseau.telecharger(self._url(m.installeur.url), chemin, min(m.installeur.taille, TAILLE_MAX_INSTALLEUR),
                               m.installeur.sha256, self.r.delai_reseau_s * 4)
            if m.exiger_authenticode and not self.verifier_authenticode(chemin):
                raise reseau.ErreurReseau("signature Windows de l'installeur absente ou invalide")
        except reseau.ErreurReseau as exc:
            log.warning("auto-mise à jour impossible : %s", exc)
            self.ui.fermer_progression()
            try:
                os.unlink(chemin)
            except OSError:
                pass
            return False
        log.info("lancement de l'installeur %s (version_min %s)", os.path.basename(chemin), m.lanceur_version_min)
        self.installer_lanceur(chemin)
        return True

    # ---------------------------------------------------- mise à jour exos
    def mettre_a_jour_exercices(self, m: Manifeste) -> None:
        affiche = False
        for ex in m.exercices:
            if not ex.actif:
                continue
            if ex.moteur_requis > MOTEUR:
                log.info("%s %s demande le moteur %s (lanceur : %s) : en attente d'un nouveau lanceur",
                         ex.id, ex.version, ex.moteur_requis, MOTEUR)
                continue
            if self.depot.est_en_echec(ex.id, ex.version):
                log.info("%s %s marquée en échec : ignorée jusqu'au prochain manifeste", ex.id, ex.version)
                continue
            courante = self.depot.courante(ex.id)
            if courante == ex.version and self.depot.verifier_installee(ex.id, courante):
                continue
            if not affiche:
                self.ui.progression("maj_exercice")
                affiche = True
            try:
                self.depot.installer(m, ex, lambda url, dest, taille, sha: reseau.telecharger(
                    self._url(url), dest, min(taille, TAILLE_MAX_FICHIER), sha, self.r.delai_reseau_s * 2))
            except (reseau.ErreurReseau, OSError) as exc:
                log.warning("mise à jour de %s vers %s impossible : %s", ex.id, ex.version, exc)
                continue
            self.depot.basculer(ex.id, ex.version)
            log.info("%s : version %s installée (précédente : %s)", ex.id, ex.version, self.depot.precedente(ex.id))
        if affiche:
            self.ui.fermer_progression()

    # ------------------------------------------------------------ choix
    def exercices_disponibles(self, m: Optional[Manifeste]) -> List[Tuple[str, str]]:
        """[(id, nom)] des exercices installés, intacts, et encore publiés (hors ligne : tous les installés)."""
        options = []
        ids = [e.id for e in m.exercices if e.actif] if m else self.depot.ids_installes()
        for eid in ids:
            ex = self.depot.verifier_installee(eid, self.depot.courante(eid))
            if ex is None and self.depot.precedente(eid):
                ex = self.depot.verifier_installee(eid, self.depot.precedente(eid))
            if ex is not None:
                options.append((eid, ex.nom_affiche(self.ui.langue)))
        return options

    # ---------------------------------------------------------- exécution
    def _executer_version(self, eid: str, version: str) -> Optional[Resultat]:
        ex = self.depot.verifier_installee(eid, version)      # revérification à CHAQUE lancement
        if ex is None:
            log.warning("%s %s : fichiers altérés ou absents, exécution refusée", eid, version)
            return None
        entree = os.path.join(self.depot.dossier_version(eid, version), *ex.entree.split("/"))
        log.info("exécution de %s %s", eid, version)
        try:
            os.remove(self.r.fichier_langue_retour)           # pas de reste d'une exécution précédente
        except OSError:
            pass
        res = self.executer(entree, self.r.donnees_exercice(eid), eid, version)
        log.info("%s %s terminé : code %s en %.0f s", eid, version, res.code, res.duree_s)
        self.reprendre_langue_exercice()
        return res

    def reprendre_langue_exercice(self) -> None:
        """La langue reste choisie à UN seul endroit : si la personne l'a changée dans l'exercice (liste de la
        fenêtre de connexion), l'exercice l'écrit dans NVS_LANGUE_RETOUR et le lanceur la reprend comme sienne."""
        chemin = self.r.fichier_langue_retour
        try:
            with open(chemin, encoding="utf-8") as f:
                langue = f.read(16).strip().lower()
        except OSError:
            return
        try:
            os.remove(chemin)
        except OSError:
            pass
        if langue in preferences.LANGUES and langue != self.ui.langue:
            preferences.enregistrer_langue(self.r.racine, langue)
            self.ui.definir_langue(langue)
            log.info("langue changée dans l'exercice : %s", langue)

    def executer_exercice(self, eid: str) -> int:
        courante = self.depot.courante(eid)
        res = self._executer_version(eid, courante) if courante else None
        if res is not None and not echec_au_demarrage(res, self.r.delai_echec_demarrage_s):
            return OK
        # Échec au démarrage ou version courante altérée → marquer et revenir à la précédente.
        if courante:
            self.depot.marquer_echec(eid, courante, self.depot.sequence_vue)
            self.depot.sauver()
        precedente = self.depot.retour_arriere(eid)
        if precedente and self.depot.verifier_installee(eid, precedente):
            log.warning("%s : retour arrière %s → %s", eid, courante, precedente)
            self.ui.message("echec_retour")
            res2 = self._executer_version(eid, precedente)
            if res2 is not None and not echec_au_demarrage(res2, self.r.delai_echec_demarrage_s):
                return OK
        self.ui.message("echec_total", code=f"L{ERR_EXERCICE_KO}")
        return ERR_EXERCICE_KO

    # ------------------------------------------------------------ entrée
    def choisir_langue(self) -> bool:
        """Premier lancement : français ou anglais (présélection : langue de l'installeur, sinon de Windows).
        Le choix est mémorisé ; les écrans suivants et l'exercice (NVS_LANGUE) le suivent."""
        langue = preferences.lire_langue(self.r.racine)
        if langue is None:
            defaut = self.langue_proposee if self.langue_proposee in preferences.LANGUES else self.ui.langue
            langue = self.ui.choisir_langue(defaut)
            if langue not in preferences.LANGUES:
                return False
            preferences.enregistrer_langue(self.r.racine, langue)
            log.info("langue choisie : %s", langue)
        elif not os.path.exists(os.path.join(self.r.racine, preferences.NOM)):
            preferences.enregistrer_langue(self.r.racine, langue)   # poste installé avant 1.2.0
        self.ui.definir_langue(langue)
        return True

    def accueil_premier_lancement(self) -> bool:
        """Écran « identifiant requis » + avertissement santé, tant que le texte en vigueur n'a pas été accepté."""
        lignes, empreinte = accueil.charger(self.ui.langue)
        if lignes is None:                       # texte absent : défaut de fabrication (contrôlé par l'auto-test)
            log.warning("texte des avertissements introuvable : écran d'accueil non affiché")
            return True
        if accueil.deja_accepte(self.r.racine, empreinte):
            return True
        if not self.ui.accueil(lignes, CONTACT_EMAIL):
            return False
        accueil.enregistrer(self.r.racine, empreinte, self.ui.langue)
        log.info("avertissement santé accepté (empreinte %s)", empreinte[:12])
        return True

    def proposer_raccourci(self) -> None:
        """Version Store seulement (l'installeur classique a sa propre case) : propose UNE fois le raccourci sur le
        bureau, mémorise la réponse, et tient l'icône à jour après une mise à jour du Store. Jamais bloquant."""
        if not self.est_msix():
            return
        try:
            famille = self.famille_paquet()
            if not famille:
                return
            racine = self.r.racine
            lnk = raccourci.chemin_raccourci()
            icone = raccourci.icone_actuelle()
            choix = preferences.lire(racine, "raccourci_bureau")
            if choix is None:
                if os.path.isfile(lnk):                    # déjà là (réinstallation) : on ne redemande pas
                    preferences.ecrire(racine, "raccourci_bureau", "oui")
                    choix = "oui"
                else:
                    oui = self.ui.demander_raccourci()
                    preferences.ecrire(racine, "raccourci_bureau", "oui" if oui else "non")
                    if oui:
                        ok = self.creer_raccourci(lnk, famille, icone)
                        if ok:
                            preferences.ecrire(racine, "raccourci_icone", icone)
                        log.info("raccourci sur le bureau : %s", "créé" if ok else "échec de création")
                    else:
                        log.info("raccourci sur le bureau : refusé")
                    return
            if choix == "oui" and os.path.isfile(lnk) and preferences.lire(racine, "raccourci_icone") != icone:
                if self.creer_raccourci(lnk, famille, icone):   # chemin du paquet changé (mise à jour du Store)
                    preferences.ecrire(racine, "raccourci_icone", icone)
                    log.info("raccourci sur le bureau : icône mise à jour")
        except Exception as exc:
            log.warning("raccourci sur le bureau : %s", exc.__class__.__name__)

    def demarrer(self) -> int:
        log.info("=== lanceur %s (moteur %s) ===", VERSION, MOTEUR)
        if not self.choisir_langue():
            log.info("aucune langue choisie : sortie")
            return SORTIE_SANS_LANGUE
        if not self.accueil_premier_lancement():
            log.info("avertissement santé non accepté : sortie")
            return SORTIE_AVERTISSEMENT_REFUSE
        if not self.r.donnees:
            dossier = emplacement.resoudre(self.r.racine, self.ui.choisir_dossier)
            if dossier is None:
                log.info("aucun dossier de données choisi : sortie")
                return SORTIE_SANS_DOSSIER
            self.r.donnees = dossier
            log.info("dossier de données : choisi (hors données de l'application)")
        self.proposer_raccourci()
        self.ui.progression("verif")
        m = self.obtenir_manifeste()
        self.ui.fermer_progression()
        if m is not None:
            if self.mettre_a_jour_lanceur(m):
                return SORTIE_MAJ_LANCEUR
            self.mettre_a_jour_exercices(m)
        options = self.exercices_disponibles(m)
        if not options:
            if not self.depot.ids_installes() and m is None:
                self.ui.message("premiere_install")
                return ERR_PREMIERE_INSTALLATION
            self.ui.message("aucun")
            return ERR_AUCUN_EXERCICE
        eid = options[0][0] if len(options) == 1 else self.ui.choisir(options)
        if eid is None:
            return OK
        return self.executer_exercice(eid)
