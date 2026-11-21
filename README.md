# ForgeBase OrcaSlicer Plugin

OrcaSlicer-Plugin zur Anbindung an **ForgeBase** (Lagerverwaltung, Spulen-/Gerätekompatibilität und Drucküberwachung).

## Installation zum Testen (lokal)

1. In OrcaSlicer (ab Version 2.5+) oben im Menü auf **Plugins** (bzw. **Datei → Plugins**) gehen.
2. Auf den Pfeil neben **Browse plugins** klicken und **Install local plugin** wählen.
3. Die Datei `forgebase_orca_plugin_any.py` auswählen und über den Haken bei **Activate** aktivieren.

## Hinweise zu Orca Cloud & GitHub Publishing

- Orca Cloud verlangt ein OS-/Architektur-Suffix vor `.py` bzw. `.whl`. Für reine Python-Plugins ohne native Binaries gilt `_any.py` (`forgebase_orca_plugin_any.py`).
- Über `.github/workflows/publish-orcacloud.yml` wird jedes veröffentlichte GitHub-Release (`vX.Y.Z`) per OIDC automatisch an Orca Cloud übertragen (sobald das Repo dort unter **Edit plugin -> GitHub publishing** verknüpft ist).
