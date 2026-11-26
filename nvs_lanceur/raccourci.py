"""Raccourci « NeuroVision Solidaire » sur le bureau pour la version Microsoft Store (décision D4, 08-26/11/2026).

Pourquoi ici et pas dans le paquet : MSIX ne pose pas de raccourci sur le bureau (l'extension `desktop7:Shortcut` le
ferait sans rien demander et impose la dépendance Windows App SDK). Microsoft documente la création au premier
lancement. Décision de Thomas (26/11) : **proposer** le raccourci, comme les installeurs classiques.

- La question est posée UNE fois (au premier lancement, ou au premier lancement après la mise à jour qui l'apporte) ;
  la réponse est mémorisée dans `preferences_lanceur.json` (`raccourci_bureau` = "oui" | "non").
- Le raccourci lance l'application empaquetée par `explorer.exe shell:AppsFolder\\<famille du paquet>!NeuroVision`,
  jamais un chemin dans `WindowsApps` (qui change à chaque mise à jour). Son icône est celle de `NeuroVision.exe` :
  comme ce chemin change à chaque mise à jour du Store, l'icône est réécrite au lancement suivant si besoin.
- Raccourci supprimé par la personne : jamais recréé (son choix est respecté).
- Version de l'installeur classique (Inno) : la case « Créer un raccourci sur le bureau » de l'installeur s'en occupe.
"""

from __future__ import annotations

import base64
import ctypes
import os
import subprocess
import sys
import uuid
from typing import Optional

NOM_RACCOURCI = "NeuroVision Solidaire.lnk"
ID_APPLICATION = "NeuroVision"            # <Application Id="…"> de msix/AppxManifest.modele.xml
FOLDERID_DESKTOP = "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}"


def famille_paquet() -> Optional[str]:  # pragma: no cover - Windows uniquement
    """Nom de famille du paquet MSIX courant (ex. NeuroVisionSolidaire.…_xxxxxxxx), ou None hors paquet."""
    if os.name != "nt":
        return None
    try:
        longueur = ctypes.c_uint32(0)
        k32 = ctypes.windll.kernel32
        if k32.GetCurrentPackageFamilyName(ctypes.byref(longueur), None) != 122:   # ERROR_INSUFFICIENT_BUFFER
            return None
        tampon = ctypes.create_unicode_buffer(longueur.value)
        if k32.GetCurrentPackageFamilyName(ctypes.byref(longueur), tampon) != 0:
            return None
        return tampon.value or None
    except Exception:
        return None


def dossier_bureau() -> str:
    from .config import env_de_test
    env = env_de_test("NVS_BUREAU")
    if env:
        return env
    if os.name == "nt":  # pragma: no cover - Windows
        try:
            class GUID(ctypes.Structure):
                _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16),
                            ("Data4", ctypes.c_ubyte * 8)]

            g = GUID.from_buffer_copy(uuid.UUID(FOLDERID_DESKTOP).bytes_le)
            chemin = ctypes.c_wchar_p()
            if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(chemin)) == 0:
                valeur = chemin.value
                ctypes.windll.ole32.CoTaskMemFree(chemin)
                if valeur:
                    return valeur
        except Exception:
            pass
    return os.path.join(os.path.expanduser("~"), "Desktop")


def chemin_raccourci() -> str:
    return os.path.join(dossier_bureau(), NOM_RACCOURCI)


def _ps(texte: str) -> str:
    return "'" + texte.replace("'", "''") + "'"


def script_powershell(lnk: str, famille: str, icone: str) -> str:
    """Script de création (WScript.Shell). Testé tel quel par les tests unitaires (contenu) ; exécuté sous Windows."""
    windir = os.environ.get("WINDIR", r"C:\Windows")
    return "\n".join([
        "$ErrorActionPreference = 'Stop'",
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut(%s)" % _ps(lnk),
        "$s.TargetPath = %s" % _ps(os.path.join(windir, "explorer.exe")),
        "$s.Arguments = %s" % _ps("shell:AppsFolder\\%s!%s" % (famille, ID_APPLICATION)),
        "$s.IconLocation = %s" % _ps(icone + ",0"),
        "$s.Description = 'NeuroVision Solidaire Training Platform'",
        "$s.Save()",
    ])


def creer(lnk: str, famille: str, icone: str) -> bool:  # pragma: no cover - Windows uniquement
    """Crée (ou réécrit) le raccourci. False en cas d'échec ; jamais d'exception."""
    try:
        code = base64.b64encode(script_powershell(lnk, famille, icone).encode("utf-16-le")).decode("ascii")
        r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-EncodedCommand", code], capture_output=True, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.returncode == 0 and os.path.isfile(lnk)
    except Exception:
        return False


def icone_actuelle() -> str:
    return sys.executable
