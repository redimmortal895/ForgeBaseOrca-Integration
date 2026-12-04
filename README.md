# ForgeBase OrcaSlicer Plugin

OrcaSlicer-Plugin zur Anbindung an **ForgeBase** mit getrenntem Konfigurations-/Login-Fenster, Live-FDM-Monitor und Aufträge-Ansicht.

## Features (v0.6.0)

- **G-Code beim Slicen direkt einem Auftrag zuordnen:** Über die Orca-Slicing-Pipeline (`psGCodePostProcess`) wird die frisch geslicte G-Code-Datei erfasst und automatisch ein Auswahl-Popup geöffnet – dort wählst du Auftrag & Position (landet direkt im Tab **Fertigungsdaten** in ForgeBase) oder klickst auf **„Kein Auftrag (Überspringen)“**. Alternativ jederzeit manuell über *Plugins → `ForgeBase G-Code an Auftrag senden`*.
- **Auftragsnummer im Live-Monitor:** Läuft auf einem Drucker ein Druckjob zu einem ForgeBase-Auftrag, erscheint das blaue **Auftrag-Badge** inkl. Positionsnummer direkt auf der Drucker-Kachel.
- **Sauber getrennte Einstellungen:** Kein Login-Block in der Hauptansicht. Server-URL, Benutzername, Login-Token und Optionen lassen sich entweder über **`⚙ Konfigurieren`** oben rechts, über **Plugins → `ForgeBase Einstellungen` → Run** oder im offiziellen Reiter **Plugins → ForgeBase Integration → Config** verwalten *(Passwort wird nicht gespeichert)*.
- **Zwei klare Haupt-Tabs (`ForgeBase` & `Aufträge`):**
  - **`ForgeBase`:** Reiner Live-FDM-Überwachungsmonitor (filtert automatisch auf FDM-3D-Drucker ohne Laser/CNC/SLA/SLS/Trockner, zeigt Status, Fortschritt, Restzeit, Düsen-/Betttemperaturen und geladene Materialien).
  - **`Aufträge`:** Direkter Button **`Aufträge-Popup öffnen`** für ein separates Aufträge-Fenster plus Live-Ansicht und Filter für alle offenen 3D-Druck-Aufträge.
- **Freie 3D-Ansicht:** Keine störenden Leisten oder Overlays auf *Vorbereiten / Vorschau*.

## Installation zum Testen (lokal)

1. In OrcaSlicer (ab Version 2.5+) oben im Menü auf **Plugins** (bzw. **Datei → Plugins**) gehen.
2. Auf den Pfeil neben **Browse plugins** klicken und **Install local plugin** wählen.
3. Die Datei `forgebase_orca_plugin_any.py` auswählen, über den Haken bei **Activate** aktivieren und die angefragte Thread-Berechtigung bestätigen.
4. Oben im Tab **ForgeBase** oder **Aufträge** auf **⚙ Konfigurieren** klicken (oder unter *Plugins → ForgeBase Einstellungen → Run*), Server-URL und Login einmalig eingeben und speichern.

## Hinweise zu Orca Cloud & GitHub Publishing

- Orca Cloud verlangt ein OS-/Architektur-Suffix vor `.py` bzw. `.whl`. Für reine Python-Plugins ohne native Binaries gilt `_any.py` (`forgebase_orca_plugin_any.py`).
- Über `.github/workflows/publish-orcacloud.yml` wird jedes veröffentlichte GitHub-Release (`vX.Y.Z`) per OIDC automatisch an Orca Cloud übertragen (sobald das Repo dort unter **Edit plugin -> GitHub publishing** verknüpft ist).
