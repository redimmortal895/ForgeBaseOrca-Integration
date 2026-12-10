# ForgeBase OrcaSlicer Plugin

OrcaSlicer-Plugin zur Anbindung an **ForgeBase** mit getrenntem Konfigurations-/Login-Fenster, Live-FDM-Monitor und Aufträge-Ansicht.

## Features (v0.8.0)

- **Kombinierter Export (G-Code + Projekt-`.3mf`) mit einem Klick:** Sendet über `POST /api/orders/{orderId}/manufacturing-bundle` sowohl die geslicete Datei (`.gcode` / `.gcode.3mf` → Tab **Fertigungsdaten**) als auch eine temporäre Kopie der vorbereiteten Orca Projekt-`.3mf` (→ Tab **Modell / CAD Daten**) inkl. Profil-Steckbrief, optionalem Ziel-Ordner (`folder_id` / `new_folder_name`) und optionalem Ersetzen (`replace_file_id`, `Rev. +1`). Der offene Projektpfad in OrcaSlicer bleibt dabei unverändert und alle Temp-Dateien werden im `finally`-Block aufgeräumt.
- **Ein einziger, aufgeräumter `ForgeBase`-Tab mit Untertab-Menü (`Monitor` · `Aufträge` · `Konfiguration`):**
  - **`Monitor`:** Gruppiert nach **AKTIV & ONLINE** (große Live-Karten mit Druckfortschritt, Auftragsnummer-Badge, Temperaturen, geladenen Filamenten & WebUI-Link) und **OFFLINE** (kompaktes 2-Spalten-Grid) mit `Alle / Aktiv / Offline`-Filter & `Nur Monitor`-Schalter.
  - **`Aufträge`:** Direkte Übersicht aller offenen & aktiven 3D-Druck-Aufträge inkl. Suche, Filter, **G-Code zuordnen**-Button und optionalem **Popup ↗**.
  - **`Konfiguration`:** Direkte Anmeldung & Verbindungsverwaltung im selben Tab *(Passwort wird nicht gespeichert)*.
- **G-Code beim Slicen/Hochladen direkt einem Auftrag zuordnen:** Erfasst die geslicte G-Code-Datei automatisch mit dem echten Orca-Dateinamen und öffnet das Zuordnungs-Popup für Auftrag & Position (landet in ForgeBase unter **Fertigungsdaten**).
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
