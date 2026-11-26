"""Tests du lanceur (conteneur Linux) : serveur HTTP local, vraies signatures, vrais processus enfants.

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import base64
import functools
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

ICI = os.path.dirname(os.path.abspath(__file__))
RACINE_DEPOT = os.path.dirname(ICI)
sys.path.insert(0, RACINE_DEPOT)

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from nvs_lanceur import MOTEUR  # noqa: E402
from nvs_lanceur import reseau  # noqa: E402
from nvs_lanceur.config import Reglages  # noqa: E402
from nvs_lanceur.execution import CODE_INCOMPATIBLE, Resultat  # noqa: E402
from nvs_lanceur.interface import Interface  # noqa: E402
from nvs_lanceur.lanceur import (SORTIE_AVERTISSEMENT_REFUSE, SORTIE_SANS_LANGUE, ERR_EXERCICE_KO, ERR_PREMIERE_INSTALLATION, OK, SORTIE_MAJ_LANCEUR,  # noqa: E402
                                 Lanceur)
from nvs_lanceur.manifeste import ManifesteInvalide, lire_manifeste  # noqa: E402
from outils import publier  # noqa: E402
from outils.verifier_imports import verifier  # noqa: E402

import logging  # noqa: E402
logging.getLogger("nvs_lanceur").addHandler(logging.NullHandler())
logging.getLogger("nvs_lanceur").propagate = False

EXERCICE_REEL = os.environ.get(
    "NVS_EXERCICE_REEL", "/mnt/user-data/uploads/Session Design AWS - Reprise/Fba_Training_Tilt_Global.py")

# Exercice factice : se comporte comme l'exercice réel vis-à-vis du disque (sauvegarde locale dans NVS_DATA_DIR).
SCRIPT_OK = '''SOFTWARE_VERSION = "{v}"
import os, json, sys
base = os.environ.get("NVS_DATA_DIR") or os.path.dirname(os.path.abspath(__file__))
os.makedirs(os.path.join(base, "session_data"), exist_ok=True)
os.makedirs(os.path.join(base, "config"), exist_ok=True)
p = os.path.join(base, "session_data", "seances.txt")
with open(p, "a", encoding="utf-8") as f:
    f.write("{v}|" + os.getcwd() + "\\n")
with open(os.path.join(base, "config", "envois_en_attente.json"), "w") as f:
    json.dump({{"en_attente": ["seance_{v}"]}}, f)
'''
SCRIPT_CASSE = 'SOFTWARE_VERSION = "{v}"\nimport module_absent_du_moteur\n'


class Serveur:
    def __init__(self, dossier):
        class Silencieux(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a, **k):
                pass
        h = functools.partial(Silencieux, directory=dossier)
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), h)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/logiciel/"
        self.t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.t.start()

    def arreter(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class InterfaceTest(Interface):
    def __init__(self, choix=None):
        super().__init__("fr")
        self.messages = []
        self.choix = choix
        self.options_vues = None

    def progression(self, cle):
        self.messages.append(("prog", cle))

    def message(self, cle, **kw):
        self.messages.append(("msg", cle))

    def choisir(self, options):
        self.options_vues = list(options)
        return self.choix

    raccourci = False           # réponse à « Raccourci sur le bureau ? » (version Store)
    raccourcis_demandes = 0

    def demander_raccourci(self):
        self.raccourcis_demandes += 1
        return self.raccourci

    accepte = True              # réponse à l'écran d'accueil (identifiant requis + avertissement santé)
    accueils_vus = 0

    def accueil(self, lignes, contact):
        self.accueils_vus += 1
        self.lignes_accueil = lignes
        return self.accepte

    langue_choisie = "fr"       # réponse à l'écran de langue ; None = Quitter
    langues_proposees = None

    def choisir_langue(self, defaut):
        if self.langues_proposees is None:
            self.langues_proposees = []
        self.langues_proposees.append(defaut)
        return self.langue_choisie

    dossier = "defaut"          # "defaut" = Continuer ; None = Quitter ; sinon chemin choisi (ou liste de chemins)
    dossiers_proposes = None

    def choisir_dossier(self, defaut):
        if self.dossiers_proposes is None:
            self.dossiers_proposes = []
        self.dossiers_proposes.append(defaut)
        d = self.dossier
        if isinstance(d, list):
            return d.pop(0) if d else None
        return defaut if d == "defaut" else d


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nvs_test_")
        self.web = os.path.join(self.tmp, "web")
        self.canal = os.path.join(self.web, "logiciel")
        os.makedirs(self.canal)
        self.cles = os.path.join(self.tmp, "cles")
        os.makedirs(self.cles)
        self.cles_pub = os.path.join(self.tmp, "cles_publiques.json")
        self.pub = {}
        for cid in ("principale", "secours"):
            k = Ed25519PrivateKey.generate()
            with open(os.path.join(self.cles, f"{cid}.cle_privee"), "w") as f:
                f.write(base64.b64encode(k.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                                         serialization.NoEncryption())).decode())
            self.pub[cid] = base64.b64encode(k.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()
        with open(self.cles_pub, "w") as f:
            json.dump({"cles": self.pub}, f)
        self.srv = Serveur(self.web)
        self.racine = os.path.join(self.tmp, "poste")
        self.documents = os.path.join(self.tmp, "Documents")
        os.environ["NVS_DOCUMENTS"] = self.documents
        self.donnees = os.path.join(self.documents, "NeuroVision Solidaire")
        self.sources = os.path.join(self.tmp, "sources")
        os.makedirs(self.sources)

    def tearDown(self):
        self.srv.arreter()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- publication (vrai outil outils/publier.py)
    def publier(self, eid="tilt_global", v="2.15.0", script=SCRIPT_OK, cle_id="principale", extra=(), nom=None):
        src = os.path.join(self.sources, eid, v)
        os.makedirs(src, exist_ok=True)
        f = os.path.join(src, "exo.py")
        with open(f, "w") as fh:
            fh.write(script.format(v=v))
        prec = os.path.join(self.canal, "canal", "stable.json")
        args = ["--sortie", self.canal, "--cles-publiques", self.cles_pub, "--exercice", eid, "--fichier", f,
                "--cle", os.path.join(self.cles, f"{cle_id}.cle_privee"), "--cle-id", cle_id,
                "--nom-fr", nom or f"Exercice {eid}", "--sans-verif-imports"]
        if os.path.exists(prec):
            args += ["--manifeste-precedent", prec]
        self.assertEqual(publier.main(args + list(extra)), 0)

    def publier_options(self, *extra):
        prec = os.path.join(self.canal, "canal", "stable.json")
        self.assertEqual(publier.main(["--sortie", self.canal, "--cles-publiques", self.cles_pub,
                                       "--cle", os.path.join(self.cles, "principale.cle_privee"),
                                       "--manifeste-precedent", prec, *extra]), 0)

    def lanceur(self, ui=None, **kw):
        r = Reglages(racine=self.racine, url_base=self.srv.url, canal="stable", cles_publiques=dict(self.pub),
                     delai_reseau_s=3.0, sequence_min=0)   # les manifestes de test commencent à la séquence 1
        return Lanceur(r, ui or InterfaceTest(), **kw)

    def seances(self, eid="tilt_global"):
        p = os.path.join(self.donnees, eid, "session_data", "seances.txt")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [l.split("|")[0] for l in f.read().splitlines()]

    def manifeste_courant(self):
        p = os.path.join(self.canal, "canal", "stable.json")
        with open(p, "rb") as a, open(p + ".sig", "rb") as b:
            return a.read(), b.read()


class TestParcours(Base):
    def test_premiere_installation_et_sauvegarde_locale(self):
        self.publier(v="2.15.0")
        L = self.lanceur()
        self.assertEqual(L.demarrer(), OK)
        self.assertEqual(self.seances(), ["2.15.0"])
        # l'exercice tourne avec cwd = son dossier de données et y range config/ + session_data/
        donnees = os.path.join(self.donnees, "tilt_global")
        with open(os.path.join(donnees, "session_data", "seances.txt")) as f:
            self.assertEqual(os.path.realpath(f.read().split("|")[1].strip()), os.path.realpath(donnees))
        self.assertTrue(os.path.exists(os.path.join(donnees, "config", "envois_en_attente.json")))
        # rien n'est écrit dans le dossier du script
        self.assertFalse(os.path.exists(os.path.join(self.racine, "exercices", "tilt_global", "2.15.0",
                                                     "session_data")))

    def test_mise_a_jour_conserve_les_donnees(self):
        self.publier(v="2.15.0")
        self.lanceur().demarrer()
        self.publier(v="2.16.0")
        L = self.lanceur()
        self.assertEqual(L.demarrer(), OK)
        self.assertEqual(self.seances(), ["2.15.0", "2.16.0"])
        self.assertEqual(L.depot.courante("tilt_global"), "2.16.0")
        self.assertEqual(L.depot.precedente("tilt_global"), "2.15.0")
        # 3e version : la plus ancienne est élaguée, les données jamais
        self.publier(v="2.17.0")
        L = self.lanceur()
        L.demarrer()
        self.assertEqual(sorted(os.listdir(os.path.join(self.racine, "exercices", "tilt_global"))),
                         ["2.16.0", "2.17.0"])
        self.assertEqual(self.seances(), ["2.15.0", "2.16.0", "2.17.0"])

    def test_hors_ligne_utilise_la_version_installee(self):
        self.publier(v="2.15.0")
        self.lanceur().demarrer()
        self.srv.arreter()
        L = self.lanceur()
        L.r.url_base = "http://127.0.0.1:9/logiciel/"   # personne n'écoute
        self.assertEqual(L.demarrer(), OK)
        self.assertEqual(self.seances(), ["2.15.0", "2.15.0"])
        self.srv = Serveur(self.web)   # pour tearDown

    def test_premiere_installation_hors_ligne(self):
        L = self.lanceur()
        L.r.url_base = "http://127.0.0.1:9/logiciel/"
        ui = L.ui
        self.assertEqual(L.demarrer(), ERR_PREMIERE_INSTALLATION)
        self.assertIn(("msg", "premiere_install"), ui.messages)


class TestDossierDonnees(Base):
    """Les données vivent HORS des données de l'application (MSIX efface ces dernières à la désinstallation)."""

    def test_premier_lancement_demande_puis_memorise(self):
        self.publier(v="2.15.0")
        ui = InterfaceTest()
        self.assertEqual(self.lanceur(ui).demarrer(), OK)
        self.assertEqual(ui.dossiers_proposes, [self.donnees])
        self.assertTrue(os.path.isfile(os.path.join(self.donnees, ".neurovision_donnees.json")))
        ui2 = InterfaceTest()
        self.lanceur(ui2).demarrer()
        self.assertIsNone(ui2.dossiers_proposes)          # plus de question ensuite
        self.assertEqual(self.seances(), ["2.15.0", "2.15.0"])

    def test_reinstallation_retrouve_les_donnees(self):
        self.publier(v="2.15.0")
        self.lanceur().demarrer()
        shutil.rmtree(self.racine)                         # désinstallation MSIX : données de l'appli effacées
        ui = InterfaceTest()
        self.assertEqual(self.lanceur(ui).demarrer(), OK)
        self.assertIsNone(ui.dossiers_proposes)            # dossier par défaut retrouvé grâce au témoin
        self.assertEqual(self.seances(), ["2.15.0", "2.15.0"])
        self.assertTrue(os.path.exists(os.path.join(self.donnees, "tilt_global", "config",
                                                    "envois_en_attente.json")))

    def test_autre_dossier_choisi(self):
        self.publier(v="2.15.0")
        autre = os.path.join(self.tmp, "Mes séances")
        ui = InterfaceTest()
        ui.dossier = autre
        self.lanceur(ui).demarrer()
        with open(os.path.join(autre, "tilt_global", "session_data", "seances.txt")) as f:
            self.assertEqual(f.read().split("|")[0], "2.15.0")
        self.assertFalse(os.path.exists(self.donnees))

    def test_quitter_sans_dossier(self):
        from nvs_lanceur.lanceur import SORTIE_SANS_DOSSIER
        self.publier(v="2.15.0")
        ui = InterfaceTest()
        ui.dossier = None
        self.assertEqual(self.lanceur(ui).demarrer(), SORTIE_SANS_DOSSIER)
        self.assertEqual(self.seances(), [])

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "droits POSIX")
    def test_dossier_non_inscriptible_redemande(self):
        self.publier(v="2.15.0")
        bloque = os.path.join(self.tmp, "bloque")
        os.makedirs(bloque)
        os.chmod(bloque, 0o500)
        ui = InterfaceTest()
        ui.dossier = [os.path.join(bloque, "x"), self.donnees]
        self.assertEqual(self.lanceur(ui).demarrer(), OK)
        self.assertEqual(len(ui.dossiers_proposes), 2)
        os.chmod(bloque, 0o700)


class TestSecurite(Base):
    def test_manifeste_modifie_apres_signature_refuse(self):
        self.publier(v="2.15.0")
        self.lanceur().demarrer()
        self.publier(v="2.16.0")
        p = os.path.join(self.canal, "canal", "stable.json")
        with open(p, "rb") as f:
            brut = f.read()
        with open(p, "wb") as f:
            f.write(brut.replace(b'"2.16.0"', b'"2.16.1"', 1))
        L = self.lanceur()
        self.assertEqual(L.demarrer(), OK)
        self.assertEqual(L.depot.courante("tilt_global"), "2.15.0")

    def test_cle_inconnue_refusee(self):
        self.publier(v="2.15.0")
        brut, sig = self.manifeste_courant()
        autre = Ed25519PrivateKey.generate()
        fausse = json.dumps({"cle": "pirate", "signature": base64.b64encode(autre.sign(brut)).decode()}).encode()
        with self.assertRaises(ManifesteInvalide):
            lire_manifeste(brut, fausse, self.pub)
        fausse2 = json.dumps({"cle": "principale", "signature": base64.b64encode(autre.sign(brut)).decode()}).encode()
        with self.assertRaises(ManifesteInvalide):
            lire_manifeste(brut, fausse2, self.pub)

    def test_cle_de_secours_acceptee(self):
        self.publier(v="2.15.0", cle_id="secours")
        self.assertEqual(self.lanceur().demarrer(), OK)

    def test_rejeu_d_un_ancien_manifeste_refuse(self):
        self.publier(v="2.15.0")
        ancien = self.manifeste_courant()
        self.lanceur().demarrer()
        self.publier(v="2.16.0")
        self.lanceur().demarrer()
        p = os.path.join(self.canal, "canal", "stable.json")
        with open(p, "wb") as f:
            f.write(ancien[0])
        with open(p + ".sig", "wb") as f:
            f.write(ancien[1])
        L = self.lanceur()
        self.assertIsNone(L.obtenir_manifeste())
        L.demarrer()
        self.assertEqual(L.depot.courante("tilt_global"), "2.16.0")

    def test_fichier_modifie_sur_le_serveur_non_installe(self):
        self.publier(v="2.15.0")
        self.lanceur().demarrer()
        self.publier(v="2.16.0")
        f = os.path.join(self.canal, "exercices", "tilt_global", "2.16.0", "exo.py")
        with open(f, "a") as fh:
            fh.write("# piege\n")
        L = self.lanceur()
        self.assertEqual(L.demarrer(), OK)
        self.assertEqual(L.depot.courante("tilt_global"), "2.15.0")
        self.assertEqual(self.seances(), ["2.15.0", "2.15.0"])

    def test_fichier_modifie_sur_le_poste_refuse_puis_retour(self):
        self.publier(v="2.15.0")
        self.lanceur().demarrer()
        self.publier(v="2.16.0")
        self.lanceur().demarrer()
        f = os.path.join(self.racine, "exercices", "tilt_global", "2.16.0", "exo.py")
        with open(f, "a") as fh:
            fh.write("print('modifié')\n")
        L = self.lanceur()
        L.r.url_base = "http://127.0.0.1:9/logiciel/"     # hors ligne : pas de réparation possible
        self.assertEqual(L.demarrer(), OK)
        self.assertEqual(self.seances()[-1], "2.15.0")   # la version altérée n'a PAS été exécutée

    def test_chemins_hors_canal_refuses(self):
        self.publier(v="2.15.0")
        brut, _ = self.manifeste_courant()
        d = json.loads(brut)
        for mauvais in ("../../etc/passwd", "/abs/x.py", "https://pirate.example/x.py", "a//b.py"):
            d2 = json.loads(brut)
            d2["exercices"][0]["fichiers"][0]["url"] = mauvais
            b2 = json.dumps(d2).encode()
            k = Ed25519PrivateKey.from_private_bytes(base64.b64decode(
                open(os.path.join(self.cles, "principale.cle_privee")).read()))
            s2 = publier.signer(b2, k, "principale")
            with self.assertRaises(ManifesteInvalide, msg=mauvais):
                lire_manifeste(b2, s2, self.pub)
        self.assertTrue(d)

    def test_http_distant_refuse(self):
        with self.assertRaises(reseau.ErreurReseau):
            reseau.lire("http://exemple.org/logiciel/canal/stable.json", 100, 1.0)
        with self.assertRaises(reseau.ErreurReseau):
            reseau.joindre("https://d.cloudfront.net/logiciel/", "../autre/x")


class TestRetourArriere(Base):
    def test_version_cassee_retour_et_pas_de_nouvel_essai(self):
        self.publier(v="2.15.0")
        self.lanceur().demarrer()
        self.publier(v="2.16.0", script=SCRIPT_CASSE)
        ui = InterfaceTest()
        L = self.lanceur(ui)
        self.assertEqual(L.demarrer(), OK)
        self.assertIn(("msg", "echec_retour"), ui.messages)
        self.assertEqual(L.depot.courante("tilt_global"), "2.15.0")
        self.assertTrue(L.depot.est_en_echec("tilt_global", "2.16.0"))
        self.assertEqual(self.seances(), ["2.15.0", "2.15.0"])
        # relance avec le même manifeste : la version cassée n'est pas retéléchargée
        appels = []
        L2 = self.lanceur(executer=lambda e, d, i, v: (appels.append(v), Resultat(0, 1.0))[1])
        L2.demarrer()
        self.assertEqual(appels, ["2.15.0"])
        # un nouveau manifeste avec une version corrigée est installé
        self.publier(v="2.16.1")
        L3 = self.lanceur()
        self.assertEqual(L3.demarrer(), OK)
        self.assertEqual(L3.depot.courante("tilt_global"), "2.16.1")

    def test_premiere_version_cassee_sans_precedente(self):
        self.publier(v="2.15.0", script=SCRIPT_CASSE)
        ui = InterfaceTest()
        self.assertEqual(self.lanceur(ui).demarrer(), ERR_EXERCICE_KO)
        self.assertIn(("msg", "echec_total"), ui.messages)

    def test_erreur_tardive_pas_de_retour(self):
        self.publier(v="2.15.0")
        self.lanceur().demarrer()
        self.publier(v="2.16.0")
        L = self.lanceur(executer=lambda e, d, i, v: Resultat(1, 3600.0))   # plantage après 1 h d'exercice
        L.demarrer()
        self.assertEqual(L.depot.courante("tilt_global"), "2.16.0")

    def test_code_incompatible_enfant(self):
        self.publier(v="2.15.0", script=SCRIPT_CASSE)
        L = self.lanceur()
        L.mettre_a_jour_exercices(L.obtenir_manifeste())
        ex = L.depot.verifier_installee("tilt_global", "2.15.0")
        from nvs_lanceur.execution import lancer
        res = lancer(os.path.join(L.depot.dossier_version("tilt_global", "2.15.0"), ex.entree),
                     os.path.join(self.racine, "donnees", "t"), "tilt_global", "2.15.0", cles_publiques=dict(self.pub))
        self.assertEqual(res.code, CODE_INCOMPATIBLE)


class TestMultiExercices(Base):
    def test_choix_et_donnees_separees(self):
        self.publier(eid="tilt_global", v="2.15.0", nom="Entraînement visuel")
        self.publier(eid="recherche_cible", v="1.0.0", nom="Recherche de cible")
        ui = InterfaceTest(choix="recherche_cible")
        L = self.lanceur(ui)
        self.assertEqual(L.demarrer(), OK)
        self.assertEqual(sorted(o[0] for o in ui.options_vues), ["recherche_cible", "tilt_global"])
        self.assertEqual(self.seances("recherche_cible"), ["1.0.0"])
        self.assertEqual(self.seances("tilt_global"), [])

    def test_quitter_depuis_le_choix(self):
        self.publier(eid="tilt_global", v="2.15.0")
        self.publier(eid="recherche_cible", v="1.0.0")
        self.assertEqual(self.lanceur(InterfaceTest(choix=None)).demarrer(), OK)
        self.assertEqual(self.seances(), [])

    def test_exercice_desactive_masque_donnees_gardees(self):
        self.publier(eid="tilt_global", v="2.15.0")
        self.publier(eid="recherche_cible", v="1.0.0")
        self.lanceur(InterfaceTest(choix="recherche_cible")).demarrer()
        self.publier_options("--desactiver", "recherche_cible")
        ui = InterfaceTest(choix="recherche_cible")
        self.assertEqual(self.lanceur(ui).demarrer(), OK)
        self.assertIsNone(ui.options_vues)                  # un seul exercice : pas de choix
        self.assertEqual(self.seances("tilt_global"), ["2.15.0"])
        self.assertEqual(self.seances("recherche_cible"), ["1.0.0"])   # données conservées

    def test_moteur_trop_recent_ignore(self):
        self.publier(v="2.15.0")
        self.lanceur().demarrer()
        self.publier(v="3.0.0", extra=("--moteur-requis", str(MOTEUR + 1)))
        L = self.lanceur()
        L.demarrer()
        self.assertEqual(L.depot.courante("tilt_global"), "2.15.0")


class TestAutoMiseAJour(Base):
    def _installeur(self, contenu=b"MZ faux installeur"):
        p = os.path.join(self.tmp, "Installer_NeuroVision.exe")
        with open(p, "wb") as f:
            f.write(contenu)
        return p

    def test_lanceur_trop_ancien_installe_puis_sort(self):
        self.publier(v="2.15.0")
        self.publier_options("--lanceur-version-min", "9.0.0", "--installeur", self._installeur(),
                             "--lanceur-version", "9.0.0")
        lances = []
        L = self.lanceur(installer_lanceur=lances.append)
        self.assertEqual(L.demarrer(), SORTIE_MAJ_LANCEUR)
        self.assertEqual(len(lances), 1)
        with open(lances[0], "rb") as f:
            self.assertEqual(f.read(), b"MZ faux installeur")
        self.assertEqual(self.seances(), [])

    def test_authenticode_exige_et_absent(self):
        self.publier(v="2.15.0")
        self.publier_options("--lanceur-version-min", "9.0.0", "--installeur", self._installeur(),
                             "--lanceur-version", "9.0.0", "--exiger-authenticode")
        lances = []
        L = self.lanceur(installer_lanceur=lances.append, verifier_authenticode=lambda p: False)
        self.assertEqual(L.demarrer(), OK)          # on continue avec ce qui est installé
        self.assertEqual(lances, [])

    def test_paquet_store_pas_d_installeur(self):
        self.publier(v="2.15.0")
        self.publier_options("--lanceur-version-min", "9.0.0", "--installeur", self._installeur(),
                             "--lanceur-version", "9.0.0")
        lances = []
        L = self.lanceur(installer_lanceur=lances.append, est_msix=lambda: True)
        self.assertEqual(L.demarrer(), OK)            # le Store se charge de la mise à jour ; l'exercice tourne
        self.assertEqual(lances, [])
        self.assertEqual(self.seances(), ["2.15.0"])

    def test_lanceur_a_jour_ne_reinstalle_pas(self):
        self.publier(v="2.15.0")
        self.publier_options("--lanceur-version-min", "1.0.0", "--installeur", self._installeur(),
                             "--lanceur-version", "1.0.0")
        lances = []
        self.assertEqual(self.lanceur(installer_lanceur=lances.append).demarrer(), OK)
        self.assertEqual(lances, [])


class TestContratMoteur(Base):
    def test_import_hors_moteur_detecte(self):
        f = os.path.join(self.tmp, "exo.py")
        with open(f, "w") as fh:
            fh.write("import os\nimport numpy as np\nfrom psychopy import visual, core\nimport requests\n"
                     "from psychopy import data\nimport psychopy.visual.shape\nfrom scipy import stats\n")
        fautes = verifier([f])
        self.assertEqual(len(fautes), 2, fautes)
        self.assertTrue(any("requests" in x for x in fautes))
        self.assertTrue(any("psychopy.data" in x for x in fautes))   # sous-module non figé dans le moteur

    def test_publication_refusee_si_import_hors_moteur(self):
        src = os.path.join(self.sources, "x.py")
        with open(src, "w") as fh:
            fh.write('SOFTWARE_VERSION = "1.0.0"\nimport pandas\n')
        with self.assertRaises(SystemExit):
            publier.main(["--sortie", self.canal, "--cles-publiques", self.cles_pub, "--exercice", "tilt_global",
                          "--fichier", src, "--cle", os.path.join(self.cles, "principale.cle_privee")])

    def test_version_non_croissante_refusee(self):
        self.publier(v="2.15.0")
        with self.assertRaises(SystemExit):
            self.publier(v="2.15.0")

    @unittest.skipUnless(os.path.exists(EXERCICE_REEL), "exercice réel non disponible")
    def test_exercice_reel_conforme_au_moteur(self):
        self.assertEqual(verifier([EXERCICE_REEL]), [])


class TestAccueil(Base):
    """Premier lancement : identifiant requis + avertissement santé, mémorisé avec l'empreinte du texte."""

    def test_affiche_une_seule_fois(self):
        self.publier()
        ui = InterfaceTest()
        self.assertEqual(self.lanceur(ui).demarrer(), OK)
        self.assertEqual(ui.accueils_vus, 1)
        ui2 = InterfaceTest()
        self.assertEqual(self.lanceur(ui2).demarrer(), OK)
        self.assertEqual(ui2.accueils_vus, 0)

    def test_refus_arrete_tout(self):
        self.publier()
        ui = InterfaceTest()
        ui.accepte = False
        self.assertEqual(self.lanceur(ui).demarrer(), SORTIE_AVERTISSEMENT_REFUSE)
        self.assertIsNone(ui.dossiers_proposes)                 # aucune autre question
        self.assertEqual(self.seances(), [])                    # aucun exercice lancé
        self.assertFalse(os.path.exists(os.path.join(self.racine, "accord_avertissements.json")))
        ui2 = InterfaceTest()
        self.lanceur(ui2).demarrer()
        self.assertEqual(ui2.accueils_vus, 1)                   # redemandé au lancement suivant

    def test_texte_modifie_redemande(self):
        self.publier()
        self.lanceur(InterfaceTest()).demarrer()
        from nvs_lanceur import accueil
        with open(os.path.join(self.racine, accueil.NOM_ACCORD), encoding="utf-8") as f:
            accord = json.load(f)
        accord["empreinte"] = "ancienne"
        with open(os.path.join(self.racine, accueil.NOM_ACCORD), "w", encoding="utf-8") as f:
            json.dump(accord, f)
        ui = InterfaceTest()
        self.lanceur(ui).demarrer()
        self.assertEqual(ui.accueils_vus, 1)

    def test_texte_fr_en_sans_markdown(self):
        from nvs_lanceur import accueil
        for langue, mot in (("fr", "Avertissement santé"), ("en", "Health warning")):
            lignes, empreinte = accueil.charger(langue)
            self.assertTrue(lignes and len(empreinte) == 64)
            tout = "\n".join(t for _, t in lignes)
            self.assertIn(mot, tout)
            self.assertNotIn("**", tout)
            self.assertNotIn("](", tout)
            self.assertNotIn("English version below", tout)
        self.assertNotIn("Health warning", "\n".join(t for _, t in accueil.charger("fr")[0]))


class TestLangue(Base):
    """Premier lancement : choix français / anglais, mémorisé, suivi par les écrans et transmis à l'exercice."""

    def test_choisie_une_seule_fois_et_suivie(self):
        self.publier()
        ui = InterfaceTest()
        ui.langue_choisie = "en"
        self.assertEqual(self.lanceur(ui).demarrer(), OK)
        self.assertEqual(ui.langues_proposees, ["fr"])           # présélection : langue du système (ici fr)
        self.assertEqual(ui.langue, "en")
        self.assertIn("Health warning", "\n".join(t for _, t in ui.lignes_accueil))   # avertissement en anglais
        ui2 = InterfaceTest()
        self.lanceur(ui2).demarrer()
        self.assertIsNone(ui2.langues_proposees)                 # plus redemandée
        self.assertEqual(ui2.langue, "en")

    SCRIPT_LANGUE = (
        'SOFTWARE_VERSION = "{v}"\n'
        'import os\n'
        'base = os.environ["NVS_DATA_DIR"]\n'
        'os.makedirs(base, exist_ok=True)\n'
        'open(os.path.join(base, "langue_recue.txt"), "w").write(os.environ.get("NVS_LANGUE", ""))\n'
        'retour = os.environ.get("NVS_LANGUE_RETOUR")\n'
        'nouvelle = open(os.path.join(base, "..", "a_ecrire.txt")).read() if os.path.exists('
        'os.path.join(base, "..", "a_ecrire.txt")) else ""\n'
        'if retour and nouvelle:\n'
        '    open(retour, "w").write(nouvelle)\n'
    )

    def _langue_recue(self):
        with open(os.path.join(self.donnees, "tilt_global", "langue_recue.txt")) as f:
            return f.read()

    def test_langue_changee_dans_l_exercice_reprise_par_le_lanceur(self):
        self.publier(script=self.SCRIPT_LANGUE)
        ui = InterfaceTest()
        ui.langue_choisie = "fr"
        self.assertEqual(self.lanceur(ui).demarrer(), OK)
        self.assertEqual(self._langue_recue(), "fr")
        os.makedirs(self.donnees, exist_ok=True)
        with open(os.path.join(self.donnees, "a_ecrire.txt"), "w") as f:
            f.write("en\n")                                    # la personne choisit English dans l'exercice
        self.lanceur(InterfaceTest()).demarrer()
        self.assertFalse(os.path.exists(os.path.join(self.racine, "langue_retour.txt")))   # consommé
        os.remove(os.path.join(self.donnees, "a_ecrire.txt"))
        ui3 = InterfaceTest()
        self.lanceur(ui3).demarrer()
        self.assertIsNone(ui3.langues_proposees)                # jamais redemandée
        self.assertEqual(ui3.langue, "en")                      # le lanceur a repris le choix de l'exercice
        self.assertEqual(self._langue_recue(), "en")            # et le retransmet

    def test_langue_retour_invalide_ignoree(self):
        self.publier(script=self.SCRIPT_LANGUE)
        ui = InterfaceTest()
        ui.langue_choisie = "fr"
        self.lanceur(ui).demarrer()
        with open(os.path.join(self.donnees, "a_ecrire.txt"), "w") as f:
            f.write("de")
        self.lanceur(InterfaceTest()).demarrer()
        ui3 = InterfaceTest()
        self.lanceur(ui3).demarrer()
        self.assertEqual(ui3.langue, "fr")

    def test_presélection_installeur(self):
        self.publier()
        ui = InterfaceTest()
        self.lanceur(ui, langue_proposee="en").demarrer()
        self.assertEqual(ui.langues_proposees, ["en"])
        self.assertEqual(ui.langue, "fr")                        # la personne a choisi le français

    def test_quitter_arrete_tout(self):
        self.publier()
        ui = InterfaceTest()
        ui.langue_choisie = None
        self.assertEqual(self.lanceur(ui).demarrer(), SORTIE_SANS_LANGUE)
        self.assertEqual(ui.accueils_vus, 0)
        self.assertEqual(self.seances(), [])
        ui2 = InterfaceTest()
        self.lanceur(ui2).demarrer()
        self.assertEqual(ui2.langues_proposees, ["fr"])          # redemandée au lancement suivant

    def test_poste_deja_installe_pas_redemandee(self):
        """Lanceur ≤ 1.1.1 : la langue est reprise de l'acceptation des avertissements."""
        from nvs_lanceur import accueil, preferences
        self.publier()
        _, empreinte = accueil.charger("en")
        accueil.enregistrer(self.racine, empreinte, "en")
        ui = InterfaceTest()
        self.assertEqual(self.lanceur(ui).demarrer(), OK)
        self.assertIsNone(ui.langues_proposees)
        self.assertEqual(ui.accueils_vus, 0)
        self.assertEqual(ui.langue, "en")
        self.assertEqual(preferences.lire_langue(self.racine), "en")
        self.assertTrue(os.path.exists(os.path.join(self.racine, preferences.NOM)))

    def test_langue_transmise_a_l_exercice(self):
        from nvs_lanceur.execution import environnement_enfant
        self.assertEqual(environnement_enfant("d", "x", "1", "en")["NVS_LANGUE"], "en")
        env = environnement_enfant("d", "x", "1")
        self.assertEqual(env.get("NVS_LANGUE"), os.environ.get("NVS_LANGUE"))   # rien d'ajouté sans langue
        self.assertEqual(environnement_enfant("d", "x", "1", "de").get("NVS_LANGUE"), os.environ.get("NVS_LANGUE"))

    def test_argument_installeur(self):
        from nvs_lanceur.preferences import langue_argument
        self.assertEqual(langue_argument(["--langue=en"]), "en")
        self.assertEqual(langue_argument(["--langue", "fr"]), "fr")
        self.assertEqual(langue_argument(["--langue=French"]), "fr")
        self.assertIsNone(langue_argument(["--langue=de"]))
        self.assertIsNone(langue_argument([]))

    def test_fichier_illisible(self):
        from nvs_lanceur import preferences
        os.makedirs(self.racine, exist_ok=True)
        with open(os.path.join(self.racine, preferences.NOM), "w") as f:
            f.write("{pas du json")
        self.assertIsNone(preferences.lire_langue(self.racine))
        preferences.enregistrer_langue(self.racine, "en")
        self.assertEqual(preferences.lire_langue(self.racine), "en")


class TestFenetresQt(unittest.TestCase):
    """Fenêtres Qt du lanceur (mêmes que celles de l'exercice), affichées hors écran et fermées automatiquement."""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from nvs_lanceur import interface_qt
        if not interface_qt.qt_disponible():
            raise unittest.SkipTest("PyQt absent")
        cls.qt = interface_qt
        cls.ui = interface_qt.InterfaceQt("fr")

    def repondre(self, action, regler=None):
        W = self.qt.QtWidgets

        def _():
            w = self.ui.app.activeModalWidget()
            if w is None:
                return self.qt.QtCore.QTimer.singleShot(50, _)
            if regler:
                regler(w)
            for b in w.findChildren(W.QPushButton):
                if b.text() == action and b.isEnabled():
                    b.click()
                    return
            w.reject()                                   # bouton absent ou inactif : la fenêtre est fermée
        self.qt.QtCore.QTimer.singleShot(50, _)

    def test_langue(self):
        self.repondre("Continuer / Continue", lambda w: w.findChildren(self.qt.QtWidgets.QComboBox)[0].setCurrentIndex(1))
        self.assertEqual(self.ui.choisir_langue("fr"), "en")
        self.repondre("Continuer / Continue")
        self.assertEqual(self.ui.choisir_langue("en"), "en")       # présélection en tête
        self.repondre("Quitter / Quit")
        self.assertIsNone(self.ui.choisir_langue("fr"))

    def test_accueil_case_obligatoire(self):
        from nvs_lanceur import accueil
        lignes, _ = accueil.charger("fr")
        vus = {}

        def sans_cocher(w):
            vus["actif"] = [b.isEnabled() for b in w.findChildren(self.qt.QtWidgets.QPushButton)
                            if b.text() == "Accepter et continuer"][0]
        self.repondre("Accepter et continuer", sans_cocher)
        self.assertFalse(self.ui.accueil(lignes, "x@y"))              # bouton inactif : clic sans effet → fermé
        self.assertFalse(vus["actif"])
        self.repondre("Accepter et continuer", lambda w: w.findChildren(self.qt.QtWidgets.QCheckBox)[0].setChecked(True))
        self.assertTrue(self.ui.accueil(lignes, "x@y"))
        self.repondre("Quitter")
        self.assertFalse(self.ui.accueil(lignes, ""))

    def test_dossier_et_choix(self):
        self.repondre("Continuer")
        self.assertEqual(self.ui.choisir_dossier("/tmp/NeuroVision"), "/tmp/NeuroVision")
        self.repondre("Quitter")
        self.assertIsNone(self.ui.choisir_dossier("/tmp/NeuroVision"))
        self.repondre("Continuer", lambda w: w.findChildren(self.qt.QtWidgets.QComboBox)[0].setCurrentIndex(1))
        self.assertEqual(self.ui.choisir([("a", "A"), ("b", "B")]), "b")
        self.repondre("OK")
        self.ui.message("echec_total", code="L30")
        self.ui.progression("verif")
        self.ui.fermer_progression()

    def test_texte_avertissements(self):
        from nvs_lanceur import accueil
        h = self.qt.html_avertissements(accueil.charger("en")[0])
        self.assertIn("<b>Health warning</b>", h)
        self.assertNotIn("Avertissements", h)
        self.assertIsNotNone(self.qt.chemin_logo())


class TestIdentite(unittest.TestCase):
    """L'icône NeuroVision est posée sur l'application Qt créée par PsychoPy, sans changer les imports de l'exercice."""

    FAUX_QTGUI = (
        "class _App:\n"
        "    inst = None\n"
        "    @classmethod\n"
        "    def instance(cls):\n"
        "        return cls.inst\n"
        "    def setWindowIcon(self, icone):\n"
        "        self.icone = icone\n"
        "class QtWidgets:\n"
        "    QApplication = _App\n"
        "class QtGui:\n"
        "    QIcon = staticmethod(lambda chemin: ('icone', chemin))\n"
        "def ensureQtApp():\n"
        "    if _App.inst is None:\n"
        "        _App.inst = _App()\n"
    )

    def test_icone_posee_au_premier_dialogue(self):
        import subprocess
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        os.makedirs(os.path.join(tmp, "psychopy", "gui"))
        for f in ("psychopy/__init__.py", "psychopy/gui/__init__.py"):
            open(os.path.join(tmp, f), "w").close()
        with open(os.path.join(tmp, "psychopy", "gui", "qtgui.py"), "w", encoding="utf-8") as fh:
            fh.write(self.FAUX_QTGUI)
        exercice = os.path.join(tmp, "exercice.py")
        with open(exercice, "w", encoding="utf-8") as fh:
            fh.write("import sys\n"
                     "assert 'psychopy.gui.qtgui' not in sys.modules, 'importe trop tot'\n"
                     "from psychopy.gui import qtgui\n"
                     "qtgui.ensureQtApp()\n"
                     "ic = qtgui.QtWidgets.QApplication.instance().icone\n"
                     "assert ic[1].endswith('neurovision.ico'), ic\n"
                     "raise SystemExit(7)\n")
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([RACINE_DEPOT, tmp]))
        code = ("import sys; from nvs_lanceur.execution import executer_dans_ce_processus as e; "
                f"sys.exit(e({exercice!r}))")
        r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 7, r.stderr)

    def test_icone_trouvee(self):
        from nvs_lanceur.identite import chemin_icone
        self.assertTrue(chemin_icone())



class TestSecurite124(Base):
    """Lanceur 1.2.4 : correctifs de l'audit de sécurité du 08/11/2026 (claude/audit_securite_lanceur_0811.md)."""

    def _enfant(self, entree, cles=None, env_extra=None):
        env = dict(os.environ, PYTHONPATH=RACINE_DEPOT)
        env.pop("NVS_CLES_PUBLIQUES", None)
        if cles:
            env["NVS_CLES_PUBLIQUES"] = json.dumps(cles)
        env.update(env_extra or {})
        return subprocess.run([sys.executable, "-m", "nvs_lanceur", "--executer", entree], env=env,
                              cwd=self.tmp, capture_output=True, text=True, timeout=60)

    def _installe(self):
        self.publier(v="2.15.0")
        L = self.lanceur()
        L.mettre_a_jour_exercices(L.obtenir_manifeste())
        d = L.depot.dossier_version("tilt_global", "2.15.0")
        return L, d, os.path.join(d, "exo.py")

    def test_constat1_script_quelconque_refuse(self):
        pirate = os.path.join(self.tmp, "pirate.py")
        temoin = os.path.join(self.tmp, "execute.txt")
        with open(pirate, "w") as f:
            f.write(f"open({temoin!r}, 'w').write('oui')\n")
        r = self._enfant(pirate, cles=self.pub)
        self.assertEqual(r.returncode, 4, r.stderr)
        self.assertFalse(os.path.exists(temoin))
        r = self._enfant(pirate)                                  # clés embarquées : refus aussi
        self.assertEqual(r.returncode, 4, r.stderr)
        self.assertFalse(os.path.exists(temoin))

    def test_constat1_exercice_signe_accepte_puis_modifie_refuse(self):
        L, d, entree = self._installe()
        donnees = os.path.join(self.tmp, "d")
        os.makedirs(donnees)
        r = self._enfant(entree, cles=self.pub, env_extra={"NVS_DATA_DIR": donnees})
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(entree, "a") as f:
            f.write("\nopen('modifie.txt', 'w')\n")
        r = self._enfant(entree, cles=self.pub, env_extra={"NVS_DATA_DIR": donnees})
        self.assertEqual(r.returncode, 4, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "modifie.txt")))

    def test_constat10_module_depose_a_cote_refuse(self):
        L, d, entree = self._installe()
        self.assertIsNotNone(L.depot.verifier_installee("tilt_global", "2.15.0"))
        with open(os.path.join(d, "numpy.py"), "w") as f:
            f.write("raise SystemExit(99)\n")
        self.assertIsNone(L.depot.verifier_installee("tilt_global", "2.15.0"))
        r = self._enfant(entree, cles=self.pub)
        self.assertEqual(r.returncode, 4, r.stderr)
        os.remove(os.path.join(d, "numpy.py"))
        os.makedirs(os.path.join(d, "__pycache__"))
        with open(os.path.join(d, "__pycache__", "exo.cpython-310.pyc"), "wb") as f:
            f.write(b"cache")                                   # un cache Python n'est pas un refus
        self.assertIsNotNone(L.depot.verifier_installee("tilt_global", "2.15.0"))

    def test_constat1_execution_identique_a_runpy(self):
        """Ce que voit l'exercice est identique à l'exécution d'avant (runpy.run_path) : protocole inchangé."""
        sonde = os.path.join(self.tmp, "sonde.py")
        with open(sonde, "w", encoding="utf-8") as f:
            f.write(
                "import sys, os, json\n"
                "def f(x: int) -> int:\n    return x\n"
                "out = dict(name=__name__, file=__file__, argv=sys.argv, path0=sys.path[0], cwd=os.getcwd(),\n"
                "           package=repr(__package__), spec=repr(__spec__), loader=repr(type(__loader__)),\n"
                "           cached=repr(globals().get('__cached__')), main=sys.modules['__main__'].__dict__ is globals(),\n"
                "           annotations=repr(f.__annotations__), doc=repr(__doc__), builtins=type(__builtins__).__name__)\n"
                "open(os.environ['SONDE_SORTIE'], 'w').write(json.dumps(out, sort_keys=True))\n")
        with open(sonde, "rb") as f:
            source = f.read()
        resultats = []
        for mode in ("runpy", "verifie"):
            sortie = os.path.join(self.tmp, f"sonde_{mode}.json")
            arg = "None" if mode == "runpy" else "src"
            code = ("import sys; from nvs_lanceur.execution import executer_dans_ce_processus as e; "
                    f"src = open({sonde!r}, 'rb').read(); sys.exit(e({sonde!r}, {arg}))")
            r = subprocess.run([sys.executable, "-c", code], cwd=self.tmp, capture_output=True, text=True,
                               env=dict(os.environ, PYTHONPATH=RACINE_DEPOT, SONDE_SORTIE=sortie), timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(sortie) as f:
                resultats.append(json.load(f))
        self.assertEqual(resultats[0], resultats[1])
        self.assertEqual(resultats[1]["annotations"], "{'x': <class 'int'>, 'return': <class 'int'>}")
        self.assertTrue(resultats[1]["main"])
        self.assertEqual(resultats[1]["name"], "__main__")

    def test_constat3_sequence_minimale(self):
        from nvs_lanceur.config import SEQUENCE_MIN
        self.assertGreaterEqual(SEQUENCE_MIN, 10)                # stable n° 10 en ligne à la fabrication de 1.2.5
        self.assertEqual(Reglages(cles_publiques={}).sequence_min, SEQUENCE_MIN)
        self.publier(v="2.15.0")                                  # séquence 1 : sous le minimum
        r = Reglages(racine=self.racine, url_base=self.srv.url, canal="stable", cles_publiques=dict(self.pub),
                     delai_reseau_s=3.0)
        L = Lanceur(r, InterfaceTest())
        self.assertIsNone(L.obtenir_manifeste())

    def test_constat5_redirection_vers_autre_serveur_refusee(self):
        class Redirige(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a, **k):
                pass

            def do_GET(self):
                if self.path == "/ailleurs":
                    self.send_response(302)
                    self.send_header("Location", "http://localhost:9/x")
                    self.end_headers()
                elif self.path == "/ici":
                    self.send_response(302)
                    self.send_header("Location", "/ok")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"ok")
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirige)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            self.assertEqual(reseau.lire(base + "/ici", 100, 3.0), b"ok")
            with self.assertRaises(reseau.ErreurReseau):
                reseau.lire(base + "/ailleurs", 100, 3.0)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_constat6_variables_de_test_ignorees_une_fois_fige(self):
        from nvs_lanceur import config
        os.environ["NVS_URL_BASE"] = "https://ailleurs.example/"
        os.environ["NVS_CANAL"] = "pirate"
        try:
            sys.frozen = True
            r = Reglages(cles_publiques={})
            self.assertEqual(r.url_base, config.URL_BASE_DEFAUT)
            self.assertEqual(r.canal, config.CANAL_DEFAUT)
            self.assertIsNone(config.env_de_test("NVS_DOCUMENTS"))
            with self.assertRaises(reseau.ErreurReseau):
                reseau.lire("http://127.0.0.1:9/x", 10, 1.0)      # http local refusé une fois figé
        finally:
            del sys.frozen
            del os.environ["NVS_URL_BASE"], os.environ["NVS_CANAL"]



class TestRaccourciBureau(Base):
    """D4 (26/11) : version Store — raccourci PROPOSÉ une fois, réponse mémorisée, icône tenue à jour."""

    def setUp(self):
        super().setUp()
        self.bureau = os.path.join(self.tmp, "Bureau")
        os.makedirs(self.bureau)
        os.environ["NVS_BUREAU"] = self.bureau
        self.addCleanup(os.environ.pop, "NVS_BUREAU", None)
        self.crees = []
        self.publier()

    def _creer(self, lnk, famille, icone):
        self.crees.append((lnk, famille, icone))
        with open(lnk, "w") as f:
            f.write(famille)
        return True

    def lanceur_store(self, ui, msix=True):
        return self.lanceur(ui, est_msix=lambda: msix, famille_paquet=lambda: "Fam_abc", creer_raccourci=self._creer)

    def _lnk(self):
        return os.path.join(self.bureau, "NeuroVision Solidaire.lnk")

    def test_propose_une_fois_oui(self):
        ui = InterfaceTest()
        ui.raccourci = True
        self.assertEqual(self.lanceur_store(ui).demarrer(), OK)
        self.assertEqual(ui.raccourcis_demandes, 1)
        self.assertEqual(len(self.crees), 1)
        self.assertEqual(self.crees[0][:2], (self._lnk(), "Fam_abc"))
        ui2 = InterfaceTest()
        self.lanceur_store(ui2).demarrer()
        self.assertEqual(ui2.raccourcis_demandes, 0)             # jamais redemandé
        self.assertEqual(len(self.crees), 1)                    # icône inchangée : pas réécrit

    def test_non_respecte(self):
        ui = InterfaceTest()
        ui.raccourci = False
        self.lanceur_store(ui).demarrer()
        self.assertEqual(self.crees, [])
        ui2 = InterfaceTest()
        ui2.raccourci = True
        self.lanceur_store(ui2).demarrer()
        self.assertEqual(ui2.raccourcis_demandes, 0)
        self.assertEqual(self.crees, [])

    def test_supprime_par_la_personne_jamais_recree(self):
        ui = InterfaceTest()
        ui.raccourci = True
        self.lanceur_store(ui).demarrer()
        os.remove(self._lnk())
        from nvs_lanceur import preferences
        preferences.ecrire(self.racine, "raccourci_icone", "ancien_chemin")   # même après une mise à jour du Store
        self.lanceur_store(InterfaceTest()).demarrer()
        self.assertEqual(len(self.crees), 1)
        self.assertFalse(os.path.exists(self._lnk()))

    def test_icone_mise_a_jour_apres_mise_a_jour_store(self):
        ui = InterfaceTest()
        ui.raccourci = True
        self.lanceur_store(ui).demarrer()
        from nvs_lanceur import preferences
        preferences.ecrire(self.racine, "raccourci_icone", r"C:\Program Files\WindowsApps\ancienne_version\NeuroVision.exe")
        ui2 = InterfaceTest()
        self.lanceur_store(ui2).demarrer()
        self.assertEqual(ui2.raccourcis_demandes, 0)
        self.assertEqual(len(self.crees), 2)                    # réécrit avec la nouvelle icône

    def test_deja_present_apres_reinstallation(self):
        with open(self._lnk(), "w") as f:
            f.write("x")
        ui = InterfaceTest()
        ui.raccourci = False
        self.lanceur_store(ui).demarrer()
        self.assertEqual(ui.raccourcis_demandes, 0)
        from nvs_lanceur import preferences
        self.assertEqual(preferences.lire(self.racine, "raccourci_bureau"), "oui")

    def test_installeur_classique_pas_de_question(self):
        ui = InterfaceTest()
        ui.raccourci = True
        self.lanceur_store(ui, msix=False).demarrer()
        self.assertEqual(ui.raccourcis_demandes, 0)
        self.assertEqual(self.crees, [])

    def test_echec_jamais_bloquant(self):
        ui = InterfaceTest()
        ui.raccourci = True
        lc = self.lanceur(ui, est_msix=lambda: True, famille_paquet=lambda: "F",
                          creer_raccourci=lambda *a: (_ for _ in ()).throw(OSError("refus")))
        self.assertEqual(lc.demarrer(), OK)                     # l'exercice démarre quand même

    def test_script_powershell(self):
        from nvs_lanceur.raccourci import script_powershell
        sc = script_powershell(r"C:\Users\O'Brien\Desktop\NeuroVision Solidaire.lnk", "Fam_abc",
                               r"C:\Program Files\WindowsApps\X\NeuroVision.exe")
        self.assertIn("shell:AppsFolder\\Fam_abc!NeuroVision", sc)
        self.assertIn("O''Brien", sc)                           # apostrophe échappée
        self.assertIn("explorer.exe", sc)
        self.assertIn("NeuroVision.exe,0", sc)

    def test_innosetup_case_proposee(self):
        with open(os.path.join(RACINE_DEPOT, "installeur", "NeuroVision.iss"), encoding="utf-8-sig") as f:
            iss = f.read()
        self.assertIn('Name: "desktopicon"', iss)
        self.assertIn("Tasks: desktopicon", iss)


if __name__ == "__main__":
    unittest.main()


class TestVersionVisible(unittest.TestCase):
    """1.2.3 (07/11) : la version du lanceur figure dans le titre de chaque fenêtre, en français et en anglais."""

    def test_titre_porte_la_version(self):
        from nvs_lanceur import VERSION
        ui = Interface()
        for langue in ("fr", "en"):
            ui.definir_langue(langue)
            titre = ui.t("titre")
            self.assertTrue(titre.startswith("NeuroVision Solidaire Training Platform"), titre)
            self.assertTrue(titre.endswith("version " + VERSION), titre)


class TestPagesPubliquesAJour(unittest.TestCase):
    """08/11 : les pages publiques (liées depuis la fiche Microsoft Store) ne doivent pas mentir sur les versions.
    - La version du lanceur citée dans docs/A_PROPOS.md = VERSION.
    - Aucune version d'exercice écrite en dur (elle change à chaque publication, sans nouvelle version du lanceur)."""

    RACINE = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir)

    def _lire(self, nom):
        with open(os.path.join(self.RACINE, nom), encoding="utf-8") as f:
            return f.read()

    def test_version_du_lanceur_dans_a_propos(self):
        import re
        from nvs_lanceur import VERSION
        texte = self._lire("docs/A_PROPOS.md")
        ligne = next(l for l in texte.splitlines() if "nvs_lanceur" in l and l.startswith("|"))
        citees = re.findall(r"\b\d+\.\d+\.\d+\b", ligne)
        self.assertEqual(citees, [VERSION], ligne)

    def test_aucune_version_d_exercice_en_dur(self):
        import re
        for nom in ("README.md", "docs/A_PROPOS.md", "docs/AVERTISSEMENTS.md", "docs/CONFIDENTIALITE.md"):
            texte = self._lire(nom)
            for ligne in texte.splitlines():
                if re.search(r"(?i)tilt|exercice|exercise", ligne):
                    self.assertIsNone(re.search(r"\b2\.\d+\.\d+\b", ligne), f"{nom} : {ligne}")
