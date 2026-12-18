# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "ForgeBase Integration"
# description = "Integrierter ForgeBase Aufträge-Tab mit Projekt-Header & Direktversand, Multi-Plate-Erfassung (Batch & Einzelslicen) inkl. 1:N project_file_id-Verknüpfung, FDM-Überwachungsmonitor sowie kombinierter Export (G-Code + Projekt-.3mf)."
# author = "redimmortal895"
# version = "0.11.4"
# ///

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import io
import json
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
import orca


DEFAULT_CONFIG = {
    "server_url": "",
    "username": "",
    "access_token": "",
    "monitor_only": True,
    "auto_refresh_sec": 10,
    "handoff_mode": "notify_only",
}

_FDM_CATEGORY_TOKENS = {"3d drucker", "3d druck", "3d printer", "fdm drucker", "fdm"}
_NON_FDM_TECH_KEYWORDS = ("sla", "msla", "dlp", "lcd", "resin", "harz", "sls", "mjf")

ORDER_STATUS_LABELS = {
    "inquiry": "Anfrage",
    "open": "Offen",
    "awaiting_confirmation": "Warten auf Bestätigung",
    "production": "Fertigung",
    "active": "Fertigung",
    "shipping": "Versand",
    "completed": "Abgeschlossen",
    "rejected": "Abgelehnt",
    "cancelled": "Storniert",
}

ORDER_PRIORITY_LABELS = {
    "urgent": "Dringend",
    "high": "Hoch",
    "normal": "Normal",
    "low": "Niedrig",
}


class ForgeBaseApiError(Exception):
    """Raised when a ForgeBase HTTP call returns an API or transport error."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def normalize_server_url(raw_url: str) -> str:
    """Validate and normalize a user-supplied ForgeBase server URL."""
    cleaned = str(raw_url or "").strip()
    if not cleaned:
        raise ForgeBaseApiError("Bitte eine ForgeBase-Serveradresse eingeben.")

    if "://" not in cleaned:
        cleaned = f"http://{cleaned}"

    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ForgeBaseApiError("Ungültige Server-URL (erwartet z. B. http://192.168.178.10:8000).")

    path = parsed.path.rstrip("/")
    if path.lower().endswith("/api"):
        path = path[:-4]

    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def http_json_request(
    url: str,
    method: str = "GET",
    token: str = "",
    payload: dict | None = None,
    timeout: float = 6.0,
):
    """Perform a JSON HTTP request against ForgeBase and decode the response."""
    headers = {
        "Accept": "application/json",
        "Cache-Control": "no-cache",
    }
    body_bytes = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body_bytes = json.dumps(payload).encode("utf-8")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            err_body = json.loads(exc.read().decode("utf-8", "replace"))
            if isinstance(err_body, dict):
                detail = str(err_body.get("detail") or err_body.get("message") or "")
        except Exception:
            detail = ""
        msg = detail or f"HTTP {exc.code}"
        if exc.code == 401:
            msg = detail or "Sitzung abgelaufen oder Zugangsdaten ungültig."
        raise ForgeBaseApiError(msg, status_code=exc.code) from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise ForgeBaseApiError(f"Server nicht erreichbar ({reason}).") from exc
    except TimeoutError as exc:
        raise ForgeBaseApiError("Zeitüberschreitung beim Verbinden mit ForgeBase.") from exc
    except Exception as exc:
        raise ForgeBaseApiError(f"Verbindungsfehler: {exc}") from exc


def http_multipart_upload(
    url: str,
    token: str,
    file_bytes: bytes,
    filename: str,
    fields: dict | None = None,
    timeout: float = 60.0,
):
    """Upload a file via multipart/form-data to ForgeBase using only Python stdlib."""
    boundary = f"----ForgeBaseOrcaPlugin{uuid.uuid4().hex}"
    parts: list[bytes] = []

    for key, val in (fields or {}).items():
        if val is None or val == "":
            continue
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )

    safe_name = str(filename or "druckjob.gcode").replace('"', "_")
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
    )
    parts.append(file_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    headers = {
        "Accept": "application/json",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(len(body)),
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            err_body = json.loads(exc.read().decode("utf-8", "replace"))
            if isinstance(err_body, dict):
                detail = str(err_body.get("detail") or err_body.get("message") or "")
        except Exception:
            detail = ""
        raise ForgeBaseApiError(detail or f"HTTP {exc.code}", status_code=exc.code) from exc
    except Exception as exc:
        raise ForgeBaseApiError(f"Upload-Fehler: {exc}") from exc


MAX_BUNDLE_FILE_BYTES = 250 * 1024 * 1024  # 250 MB pro Datei


def http_multipart_bundle_upload(
    url: str,
    token: str,
    files: list[tuple[str, str, bytes]],
    fields: dict | None = None,
    timeout: float = 180.0,
):
    """Upload one or more files (e.g. sliced_file + project_file) via multipart/form-data."""
    boundary = f"----ForgeBaseOrcaBundle{uuid.uuid4().hex}"
    parts: list[bytes] = []

    for key, val in (fields or {}).items():
        if val is None or val == "":
            continue
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )

    for field_name, filename, raw_bytes in files:
        if not raw_bytes:
            continue
        if len(raw_bytes) > MAX_BUNDLE_FILE_BYTES:
            raise ForgeBaseApiError(
                f"„{filename}“: Datei zu groß – maximal 250 MB erlaubt.",
                status_code=413,
            )
        safe_name = str(filename or "upload.bin").replace('"', "_")
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_name}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
        )
        parts.append(raw_bytes)
        parts.append(b"\r\n")

    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    headers = {
        "Accept": "application/json",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(len(body)),
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        if exc.code == 413:
            raise ForgeBaseApiError(
                "Datei zu groß – maximal 250 MB erlaubt.",
                status_code=413,
            ) from exc
        detail = ""
        try:
            err_body = json.loads(exc.read().decode("utf-8", "replace"))
            if isinstance(err_body, dict):
                raw_det = err_body.get("detail") or err_body.get("message") or ""
                if isinstance(raw_det, list):
                    detail = "; ".join(
                        str(item.get("msg") or item) if isinstance(item, dict) else str(item)
                        for item in raw_det
                    )
                else:
                    detail = str(raw_det)
        except Exception:
            detail = ""
        msg = detail or f"HTTP {exc.code}"
        if exc.code == 401:
            msg = detail or "Sitzung abgelaufen oder Zugangsdaten ungültig."
        raise ForgeBaseApiError(msg, status_code=exc.code) from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise ForgeBaseApiError(f"Server nicht erreichbar ({reason}).") from exc
    except TimeoutError as exc:
        raise ForgeBaseApiError("Zeitüberschreitung beim Hochladen an ForgeBase.") from exc
    except Exception as exc:
        raise ForgeBaseApiError(f"Upload-Fehler: {exc}") from exc


def parse_duration_text_to_seconds(raw_text: str) -> int:
    """Parse OrcaSlicer duration strings like '1d 2h 30m 15s' or '5h 29m 17s' into total seconds."""
    s = str(raw_text or "").strip().lower()
    if not s:
        return 0
    total = 0
    found = False
    for num_s, unit in re.findall(r"(\d+(?:[.,]\d+)?)\s*([dhms])", s):
        found = True
        val = float(num_s.replace(",", "."))
        if unit == "d":
            total += int(round(val * 86400))
        elif unit == "h":
            total += int(round(val * 3600))
        elif unit == "m":
            total += int(round(val * 60))
        elif unit == "s":
            total += int(round(val))
    if found:
        return total
    m_hms = re.search(r"(\d+):(\d{1,2})(?::(\d{1,2}))?", s)
    if m_hms:
        h = int(m_hms.group(1))
        m = int(m_hms.group(2))
        sec = int(m_hms.group(3) or 0)
        return h * 3600 + m * 60 + sec
    return 0


def format_seconds_to_print_time(total_sec: int, include_seconds: bool = False) -> str:
    """Format seconds into clean Orca-style print time labels like '8h 15m' or '5h 29m 17s'."""
    try:
        secs = int(total_sec)
    except (TypeError, ValueError):
        return ""
    if secs <= 0:
        return ""
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins, rem_s = divmod(rem, 60)
    parts = []
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0 or days > 0:
        parts.append(f"{hours}h")
    if mins > 0 or hours > 0 or days > 0:
        parts.append(f"{mins}m")
    if include_seconds and rem_s > 0 and days == 0:
        parts.append(f"{rem_s}s")
    elif not parts:
        parts.append(f"{rem_s}s")
    return " ".join(parts)


def _extract_gcode_meta_text(raw_bytes: bytes, window_bytes: int = 524288) -> str:
    """Read generous head + tail slices (up to 512 KB each) so thumbnails/config blocks never hide metadata."""
    if not raw_bytes:
        return ""
    if len(raw_bytes) <= window_bytes * 2:
        return raw_bytes.decode("utf-8", errors="ignore")
    return (raw_bytes[:window_bytes] + b"\n" + raw_bytes[-window_bytes:]).decode("utf-8", errors="ignore")


def parse_gcode_quick_meta(raw_bytes: bytes) -> dict:
    """Extract accurate print time, total filament weight (incl. tower/flush), printer model, layer height & plate info."""
    meta = {
        "print_time": "",
        "print_time_sec": 0,
        "weight_g": "",
        "weight_g_float": 0.0,
        "per_filament_g": [],
        "printer_model": "",
        "layer_height": "",
        "plate_index": None,
        "plate_name": "",
    }
    if not raw_bytes:
        return meta

    text = _extract_gcode_meta_text(raw_bytes, window_bytes=524288)

    # 1. Print time: prefer Orca header 'total estimated time:' (includes heatup/leveling/toolchanges),
    # then normal-mode footer estimate, then generic fallback.
    time_candidates = (
        r";\s*total estimated time\s*[:=]\s*([^\r\n;]+)",
        r";\s*estimated printing time\s*\(\s*normal mode\s*\)\s*[:=]\s*([^\r\n]+)",
        r";\s*estimated printing time(?:\s*\([^)]*\))?\s*[:=]\s*([^\r\n]+)",
        r";\s*model printing time\s*[:=]\s*([^\r\n;]+)",
    )
    for pat in time_candidates:
        m_time = re.search(pat, text, re.IGNORECASE)
        if m_time:
            raw_t = m_time.group(1).strip()[:60]
            sec = parse_duration_text_to_seconds(raw_t)
            if sec > 0 or raw_t:
                meta["print_time"] = raw_t
                meta["print_time_sec"] = sec
                break

    # 2. Filament weight: check header 'total filament weight [g]', footer 'total filament used [g]'
    # and per-extruder 'filament used [g]'. Orca header 'total filament weight [g]' includes model+support+tower+flush.
    header_w = 0.0
    m_hw = re.search(r";\s*total filament weight\s*\[g\]\s*[:=]\s*([^\r\n]+)", text, re.IGNORECASE)
    if m_hw:
        vals = re.findall(r"[0-9]+(?:[.,][0-9]+)?", m_hw.group(1))
        if vals:
            try:
                header_w = sum(float(v.replace(",", ".")) for v in vals)
            except ValueError:
                header_w = 0.0

    footer_w = 0.0
    m_fw = re.search(
        r";\s*total filament used\s*\[g\]\s*[:=]\s*([0-9]+(?:[.,][0-9]+)?)",
        text,
        re.IGNORECASE,
    )
    if m_fw:
        try:
            footer_w = float(m_fw.group(1).replace(",", "."))
        except ValueError:
            footer_w = 0.0

    list_w = 0.0
    per_fil: list[float] = []
    m_wl = re.search(r";\s*filament used\s*\[g\]\s*[:=]\s*([^\r\n]+)", text, re.IGNORECASE)
    if m_wl:
        vals = re.findall(r"[0-9]+(?:[.,][0-9]+)?", m_wl.group(1))
        if vals:
            try:
                per_fil = [round(float(v.replace(",", ".")), 2) for v in vals]
                list_w = sum(per_fil)
            except ValueError:
                per_fil = []
                list_w = 0.0

    best_w = header_w if header_w > 0 else max(footer_w, list_w)
    if best_w > 0:
        meta["weight_g_float"] = round(best_w, 2)
        meta["weight_g"] = f"{best_w:.2f}"
    if per_fil:
        meta["per_filament_g"] = per_fil

    # 3. Printer model & layer height
    m_p = re.search(r";\s*printer_model\s*[:=]\s*([^\r\n]+)", text, re.IGNORECASE)
    if m_p:
        meta["printer_model"] = m_p.group(1).strip()[:100]

    m_l = re.search(r";\s*layer_height\s*[:=]\s*([0-9]+(?:[.,][0-9]+)?)", text, re.IGNORECASE)
    if m_l:
        meta["layer_height"] = m_l.group(1).replace(",", ".")

    # 4. Optional plate metadata inside G-code
    m_pname = re.search(r";\s*plate_name\s*[:=]\s*([^\r\n]+)", text, re.IGNORECASE)
    if m_pname:
        pn = m_pname.group(1).strip().strip('"').strip()
        if pn:
            meta["plate_name"] = pn[:60]

    m_pid = re.search(
        r";\s*(?:plate_(?:id|index|num|number)|plate)\s*[:=]\s*(\d+)",
        text,
        re.IGNORECASE,
    )
    if m_pid:
        try:
            idx_val = int(m_pid.group(1))
            if idx_val >= 1:
                meta["plate_index"] = idx_val
        except ValueError:
            pass

    return meta


_CAPTURED_GCODE_LOCK = threading.Lock()
_CAPTURED_GCODE: dict | None = None
_CAPTURED_PLATES: list[dict] = []
_CAPTURE_SEQ = 0
_ACTIVE_PLATE_STATE: dict = {
    "index": None,
    "name": "",
    "updated_mono": 0.0,
}
_ACTIVE_PROJECT_STATE: dict = {
    "path": "",
    "manual_bytes": None,
    "manual_filename": "",
    "last_event": "",
}
_ACTIVE_TEMP_STATE: dict = {
    "dir": "",
    "anchor_path": "",
    "pid": "",
}
_GCODE_DIAG = {
    "slicing_cap_registered": False,
    "last_step_seen": "",
    "last_lifecycle_event": "",
    "last_ctx_info": "",
    "last_capture_error": "",
    "last_project_export_info": "",
    "last_handoff_action": "",
}

_ORCA_PROJECT_PROFILE_KEYS = (
    "printer_settings_id",
    "printer_model",
    "print_settings_id",
    "nozzle_diameter",
    "layer_height",
    "initial_layer_print_height",
    "filament_settings_id",
    "different_settings_to_system",
    "wall_loops",
    "top_shell_layers",
    "bottom_shell_layers",
    "top_shell_thickness",
    "bottom_shell_thickness",
    "wall_generator",
    "detect_thin_wall",
    "only_one_wall_top",
    "only_one_wall_first_layer",
    "sparse_infill_density",
    "sparse_infill_pattern",
    "top_surface_pattern",
    "bottom_surface_pattern",
    "infill_wall_overlap",
    "infill_combination",
    "enable_support",
    "support_type",
    "support_style",
    "support_on_build_plate_only",
    "support_threshold_angle",
    "support_top_z_distance",
    "support_bottom_z_distance",
    "support_interface_top_layers",
    "support_interface_bottom_layers",
    "tree_support_branch_angle",
    "tree_support_wall_count",
    "brim_type",
    "brim_width",
    "brim_object_gap",
    "skirt_loops",
    "raft_layers",
    "seam_position",
    "fuzzy_skin",
    "fuzzy_skin_thickness",
    "fuzzy_skin_point_distance",
    "ironing_type",
    "ironing_flow",
    "ironing_speed",
    "ironing_spacing",
    "outer_wall_speed",
    "inner_wall_speed",
    "sparse_infill_speed",
    "top_surface_speed",
    "initial_layer_speed",
    "travel_speed",
    "bridge_speed",
    "support_speed",
    "default_acceleration",
    "outer_wall_acceleration",
    "nozzle_temperature",
    "nozzle_temperature_initial_layer",
    "hot_plate_temp",
    "hot_plate_temp_initial_layer",
    "textured_plate_temp",
    "textured_plate_temp_initial_layer",
    "cool_plate_temp",
    "cool_plate_temp_initial_layer",
    "bed_temperature",
    "chamber_temperature",
)


def _inspect_3mf_zip_bytes(data: bytes) -> tuple[bool, bool]:
    """Check whether raw bytes are a valid 3MF ZIP containing (has_geometry, has_project_settings)."""
    if not data or len(data) < 22:
        return False, False
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            names = {n.lstrip("/").replace("\\", "/").lower() for n in zf.namelist()}
    except Exception:
        return False, False
    has_geom = any(
        n == "3d/3dmodel.model" or (n.startswith("3d/objects/") and n.endswith(".model"))
        for n in names
    )
    has_settings = "metadata/project_settings.config" in names
    return has_geom, has_settings


def _get_orca_plater_project_path() -> str:
    """Return the active project .3mf path from orca.host.plater() if exposed (UI-thread safe)."""
    try:
        host = getattr(orca, "host", None)
        if host is None:
            return ""
        plater_fn = getattr(host, "plater", None)
        plater = plater_fn() if callable(plater_fn) else plater_fn
        if plater is not None:
            for attr in ("get_project_filename", "project_filename", "project_path", "get_project_path"):
                v = getattr(plater, attr, None)
                if callable(v):
                    try:
                        v = v()
                    except Exception:
                        v = None
                if v and str(v).strip():
                    s = str(v).strip()
                    if s.lower().endswith(".3mf") and os.path.isfile(s):
                        return s
    except Exception:
        pass
    with _CAPTURED_GCODE_LOCK:
        tracked = str(_ACTIVE_PROJECT_STATE.get("path") or "").strip()
    if tracked and tracked.lower().endswith(".3mf") and os.path.isfile(tracked):
        return tracked
    return ""


def _is_orca_project_dirty() -> bool | None:
    """Query plater.is_project_dirty() on UI thread (returns None if unavailable)."""
    try:
        host = getattr(orca, "host", None)
        if host is None:
            return None
        plater_fn = getattr(host, "plater", None)
        plater = plater_fn() if callable(plater_fn) else plater_fn
        if plater is None:
            return None
        dirty_fn = getattr(plater, "is_project_dirty", None)
        if callable(dirty_fn):
            return bool(dirty_fn())
    except Exception:
        pass
    return None


def _has_orca_model_objects() -> bool:
    """Check whether OrcaSlicer currently has at least one 3D object loaded on the build plate."""
    try:
        host = getattr(orca, "host", None)
        if host is None:
            return False
        model_fn = getattr(host, "model", None)
        mdl = model_fn() if callable(model_fn) else model_fn
        if mdl is None:
            return False
        objs = getattr(mdl, "objects", None)
        if callable(objs):
            objs = objs()
        return bool(objs and len(objs) > 0)
    except Exception:
        return False


def _extract_live_project_settings_dict() -> dict:
    """Read current printer, process and filament settings from orca.host.preset_bundle() (UI thread)."""
    cfg: dict = {}
    try:
        host = getattr(orca, "host", None)
        if host is None:
            return cfg
        bundle_fn = getattr(host, "preset_bundle", None)
        bundle = bundle_fn() if callable(bundle_fn) else bundle_fn
        if bundle is None:
            return cfg

        def _call_opt(obj, *names):
            for nm in names:
                attr = getattr(obj, nm, None)
                if attr is None:
                    continue
                if callable(attr):
                    try:
                        return attr()
                    except Exception:
                        continue
                return attr
            return None

        def _preset_name(preset_obj) -> str:
            if preset_obj is None:
                return ""
            val = _call_opt(preset_obj, "name", "get_name")
            return str(val or "").strip()

        def _read_key(obj, key: str):
            for fn_name in ("full_config_value", "config_value", "get_value", "option_value"):
                fn = getattr(obj, fn_name, None)
                if callable(fn):
                    try:
                        v = fn(key)
                        if v is not None and v != "":
                            return v
                    except Exception:
                        continue
            return None

        printer_preset = _call_opt(bundle, "current_printer_preset", "printer_preset")
        process_preset = _call_opt(bundle, "current_process_preset", "current_print_preset", "print_preset")
        filament_presets = _call_opt(bundle, "current_filament_presets", "filament_presets")

        p_name = _preset_name(printer_preset)
        if p_name:
            cfg["printer_settings_id"] = p_name
        pr_name = _preset_name(process_preset)
        if pr_name:
            cfg["print_settings_id"] = pr_name
        if filament_presets:
            fil_names = [_preset_name(fp) for fp in filament_presets if _preset_name(fp)]
            if fil_names:
                cfg["filament_settings_id"] = fil_names

        # Schlüssel über Bundle / Prozess / Drucker / Filament auslesen
        sources = [bundle]
        if process_preset is not None:
            sources.append(process_preset)
        if printer_preset is not None:
            sources.append(printer_preset)
        if filament_presets:
            try:
                sources.extend(list(filament_presets)[:1])
            except Exception:
                pass

        for key in _ORCA_PROJECT_PROFILE_KEYS:
            if key in cfg and cfg[key] not in (None, "", []):
                continue
            for src in sources:
                val = _read_key(src, key)
                if val is not None and val != "":
                    if isinstance(val, (str, int, float, bool, list)):
                        cfg[key] = val
                    else:
                        cfg[key] = str(val)
                    break

        # Geänderte Schlüssel im Prozess-Preset erkennen, falls different_settings_to_system fehlt
        if not cfg.get("different_settings_to_system") and process_preset is not None:
            diff_fn = getattr(process_preset, "dirty_options", None) or getattr(process_preset, "modified_keys", None)
            if callable(diff_fn):
                try:
                    dirty_keys = [str(k).strip() for k in (diff_fn() or []) if str(k).strip()]
                    if dirty_keys:
                        cfg["different_settings_to_system"] = [";".join(dirty_keys), "", ""]
                except Exception:
                    pass
    except Exception:
        pass
    return cfg


def _try_export_native_project_3mf_copy(target_path: str) -> tuple[bool, str]:
    """
    Attempt to export a copy of the active OrcaSlicer project (.3mf) to `target_path`
    via native host APIs without modifying the user's open project path.
    """
    try:
        host = getattr(orca, "host", None)
        if host is None:
            return False, "orca.host nicht verfügbar"
        plater_fn = getattr(host, "plater", None)
        plater = plater_fn() if callable(plater_fn) else plater_fn
        if plater is None:
            return False, "Plater nicht verfügbar"

        # Offenen Projektpfad merken, um sicherzustellen, dass er niemals überschrieben wird
        orig_proj_path = ""
        get_proj = getattr(plater, "get_project_filename", None)
        if callable(get_proj):
            try:
                orig_proj_path = str(get_proj() or "")
            except Exception:
                orig_proj_path = ""

        # Nur explizite Export-/Copy-Methoden aufrufen (niemals ein pfadloses save_project())
        candidate_methods = (
            "export_project_3mf",
            "save_project_copy",
            "export_3mf_copy",
            "export_3mf",
        )
        for m_name in candidate_methods:
            fn = getattr(plater, m_name, None)
            if not callable(fn):
                continue
            try:
                fn(target_path)
            except TypeError:
                try:
                    fn(target_path, True)
                except Exception:
                    continue
            except Exception:
                continue

            # Sicherheitscheck: Offenen Projektpfad ggf. unverändert halten
            if orig_proj_path and callable(get_proj):
                try:
                    now_path = str(get_proj() or "")
                    if now_path != orig_proj_path:
                        set_proj = getattr(plater, "set_project_filename", None)
                        if callable(set_proj):
                            set_proj(orig_proj_path)
                except Exception:
                    pass

            if os.path.isfile(target_path) and os.path.getsize(target_path) > 128:
                with open(target_path, "rb") as fh:
                    raw = fh.read()
                has_geom, has_cfg = _inspect_3mf_zip_bytes(raw)
                if has_geom and has_cfg:
                    return True, f"native:{m_name}"
                try:
                    os.remove(target_path)
                except Exception:
                    pass
        return False, "Keine native Projekt-Kopie-Export-Methode in dieser Orca-Version"
    except Exception as exc:
        return False, f"Native-Export fehlgeschlagen: {exc}"


def _patch_project_3mf_copy_settings(src_path: str, dst_path: str, live_cfg: dict | None = None) -> bool:
    """
    Copy an existing Orca project .3mf into `dst_path` (never touching `src_path`).
    If `live_cfg` is provided and the project has unsaved preset edits, merge updated
    keys into Metadata/project_settings.config inside the temp copy only.
    """
    if not src_path or not os.path.isfile(src_path):
        return False
    try:
        if not live_cfg:
            shutil.copy2(src_path, dst_path)
            return os.path.isfile(dst_path)

        with zipfile.ZipFile(src_path, "r") as zin:
            names = zin.namelist()
            cfg_member = next(
                (n for n in names if n.lstrip("/").replace("\\", "/").lower() == "metadata/project_settings.config"),
                None,
            )
            merged_cfg = None
            if cfg_member:
                try:
                    existing_cfg = json.loads(zin.read(cfg_member).decode("utf-8", errors="ignore"))
                    if isinstance(existing_cfg, dict):
                        merged_cfg = dict(existing_cfg)
                        for k, v in live_cfg.items():
                            if v not in (None, "", []):
                                merged_cfg[k] = v
                except Exception:
                    merged_cfg = None
            elif live_cfg:
                merged_cfg = dict(live_cfg)

            with zipfile.ZipFile(dst_path, "w", zipfile.ZIP_DEFLATED) as zout:
                for info in zin.infolist():
                    if cfg_member and info.filename == cfg_member and merged_cfg is not None:
                        zout.writestr(info.filename, json.dumps(merged_cfg, ensure_ascii=False, indent=2))
                    else:
                        zout.writestr(info, zin.read(info.filename))
                if not cfg_member and merged_cfg is not None:
                    zout.writestr(
                        "Metadata/project_settings.config",
                        json.dumps(merged_cfg, ensure_ascii=False, indent=2),
                    )
        return os.path.isfile(dst_path)
    except Exception:
        try:
            shutil.copy2(src_path, dst_path)
            return os.path.isfile(dst_path)
        except Exception:
            return False


def _derive_project_3mf_from_sliced_3mf(sliced_bytes: bytes, dst_path: str) -> bool:
    """If the sliced file itself is a .gcode.3mf with geometry + project_settings, derive a clean project .3mf copy."""
    has_geom, has_cfg = _inspect_3mf_zip_bytes(sliced_bytes)
    if not (has_geom and has_cfg):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(sliced_bytes), "r") as zin:
            with zipfile.ZipFile(dst_path, "w", zipfile.ZIP_DEFLATED) as zout:
                for info in zin.infolist():
                    low = info.filename.lstrip("/").replace("\\", "/").lower()
                    if low.startswith("metadata/plate_") and (low.endswith(".gcode") or low.endswith(".gcode.md5")):
                        continue
                    if low == "metadata/slice_info.config":
                        continue
                    zout.writestr(info, zin.read(info.filename))
        return os.path.isfile(dst_path)
    except Exception:
        return False


def _build_project_3mf_from_orca_host(dst_path: str) -> tuple[bool, str]:
    """
    Build a valid Orca-compatible project .3mf in `dst_path` from read-only `orca.host.model()`
    and `orca.host.preset_bundle()` when no saved .3mf project exists yet (e.g. raw STL loaded).
    """
    try:
        host = getattr(orca, "host", None)
        if host is None:
            return False, "orca.host nicht verfügbar"
        model_fn = getattr(host, "model", None)
        mdl = model_fn() if callable(model_fn) else model_fn
        if mdl is None:
            return False, "Kein aktives 3D-Modell in Orca"

        objs = getattr(mdl, "objects", None)
        if callable(objs):
            objs = objs()
        if not objs:
            return False, "Keine Objekte auf der Druckplatte"

        ns = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
        ET.register_namespace("", ns)
        model_el = ET.Element(f"{{{ns}}}model", {"unit": "millimeter", "xml:lang": "en-US"})
        resources_el = ET.SubElement(model_el, f"{{{ns}}}resources")
        build_el = ET.SubElement(model_el, f"{{{ns}}}build")
        settings_root = ET.Element("config")

        next_obj_id = 1
        exported_meshes = 0

        for obj_idx, obj in enumerate(objs, start=1):
            obj_name = str(getattr(obj, "name", None) or f"Objekt_{obj_idx}").strip()
            vols = getattr(obj, "volumes", None)
            if callable(vols):
                vols = vols()
            if not vols:
                continue

            obj_xml = ET.SubElement(settings_root, "object", {"id": str(next_obj_id)})
            ET.SubElement(obj_xml, "metadata", {"key": "name", "value": obj_name})

            part_ids: list[int] = []
            for v_idx, vol in enumerate(vols, start=1):
                mesh_attr = getattr(vol, "mesh", None)
                mesh = mesh_attr() if callable(mesh_attr) else mesh_attr
                if mesh is None:
                    continue
                verts_attr = getattr(mesh, "vertices", None)
                verts = verts_attr() if callable(verts_attr) else verts_attr
                faces_attr = getattr(mesh, "faces", None) or getattr(mesh, "triangles", None) or getattr(mesh, "indices", None)
                faces = faces_attr() if callable(faces_attr) else faces_attr
                if verts is None or faces is None:
                    continue
                try:
                    vert_list = list(verts)
                    face_list = list(faces)
                except Exception:
                    continue
                if not vert_list or not face_list:
                    continue

                part_id = next_obj_id
                next_obj_id += 1
                obj_el = ET.SubElement(resources_el, f"{{{ns}}}object", {"id": str(part_id), "type": "model"})
                mesh_el = ET.SubElement(obj_el, f"{{{ns}}}mesh")
                verts_el = ET.SubElement(mesh_el, f"{{{ns}}}vertices")
                for v in vert_list:
                    ET.SubElement(
                        verts_el,
                        f"{{{ns}}}vertex",
                        {"x": f"{float(v[0]):.5f}", "y": f"{float(v[1]):.5f}", "z": f"{float(v[2]):.5f}"},
                    )
                tris_el = ET.SubElement(mesh_el, f"{{{ns}}}triangles")
                for f in face_list:
                    ET.SubElement(
                        tris_el,
                        f"{{{ns}}}triangle",
                        {"v1": str(int(f[0])), "v2": str(int(f[1])), "v3": str(int(f[2]))},
                    )
                part_ids.append(part_id)
                exported_meshes += 1

                part_xml = ET.SubElement(obj_xml, "part", {"id": str(part_id), "subtype": "normal_part"})
                vol_name = str(getattr(vol, "name", None) or f"{obj_name}_{v_idx}").strip()
                ET.SubElement(part_xml, "metadata", {"key": "name", "value": vol_name})
                ext_val = getattr(vol, "extruder", None)
                if callable(ext_val):
                    try:
                        ext_val = ext_val()
                    except Exception:
                        ext_val = None
                if ext_val is not None:
                    ET.SubElement(part_xml, "metadata", {"key": "extruder", "value": str(ext_val)})

            if not part_ids:
                continue

            insts = getattr(obj, "instances", None)
            if callable(insts):
                insts = insts()
            inst_list = list(insts) if insts else [None]
            for inst in inst_list:
                transform_str = ""
                if inst is not None:
                    off = getattr(inst, "offset", None)
                    if callable(off):
                        try:
                            off = off()
                        except Exception:
                            off = None
                    if off is not None and len(off) >= 3:
                        transform_str = f"1 0 0 0 1 0 0 0 1 {float(off[0]):.5f} {float(off[1]):.5f} {float(off[2]):.5f}"
                for pid in part_ids:
                    attrs = {"objectid": str(pid)}
                    if transform_str:
                        attrs["transform"] = transform_str
                    ET.SubElement(build_el, f"{{{ns}}}item", attrs)

        if exported_meshes == 0:
            return False, "Keine exportierbaren Mesh-Daten über orca.host.model() erhalten"

        live_cfg = _extract_live_project_settings_dict()
        content_types_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
            ' <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
            ' <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>\n'
            ' <Default Extension="config" ContentType="text/plain"/>\n'
            '</Types>\n'
        )
        rels_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
            ' <Relationship Target="/3D/3dmodel.model" Id="rel-1" '
            'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n'
            '</Relationships>\n'
        )
        model_bytes = ET.tostring(model_el, encoding="utf-8", xml_declaration=True)
        model_settings_bytes = ET.tostring(settings_root, encoding="utf-8", xml_declaration=True)

        with zipfile.ZipFile(dst_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", content_types_xml)
            zf.writestr("_rels/.rels", rels_xml)
            zf.writestr("3D/3dmodel.model", model_bytes)
            zf.writestr("Metadata/model_settings.config", model_settings_bytes)
            if live_cfg:
                zf.writestr(
                    "Metadata/project_settings.config",
                    json.dumps(live_cfg, ensure_ascii=False, indent=2),
                )
        return os.path.isfile(dst_path), "host_mesh+presets"
    except Exception as exc:
        return False, f"3MF-Erzeugung aus orca.host fehlgeschlagen: {exc}"


def _extract_orca_project_base_name() -> str:
    """Read ONLY the active saved project filename stem from orca.host.plater() (empty if unsaved)."""
    try:
        host = getattr(orca, "host", None)
        if host is None:
            return ""
        plater_fn = getattr(host, "plater", None)
        plater = plater_fn() if callable(plater_fn) else plater_fn
        if plater is not None:
            for attr in ("get_project_filename", "project_filename", "project_name", "get_project_name"):
                v = getattr(plater, attr, None)
                if callable(v):
                    try:
                        v = v()
                    except Exception:
                        v = None
                if v and str(v).strip():
                    stem = os.path.splitext(os.path.basename(str(v).strip().replace("\\", "/")))[0]
                    if stem and stem.lower() not in ("untitled", "unbenannt"):
                        return stem
    except Exception:
        pass
    return ""


def _extract_orca_input_base_name() -> str:
    """Read the active project or first object name from orca.host (call on UI thread when possible)."""
    proj_stem = _extract_orca_project_base_name()
    if proj_stem:
        return proj_stem
    try:
        host = getattr(orca, "host", None)
        if host is None:
            return ""
        # Fallback: Active 3D model first object name
        model_fn = getattr(host, "model", None)
        mdl = model_fn() if callable(model_fn) else model_fn
        if mdl is not None:
            objs = getattr(mdl, "objects", None)
            if callable(objs):
                try:
                    objs = objs()
                except Exception:
                    objs = None
            if objs:
                for obj in objs:
                    for attr in ("name", "input_file"):
                        ov = getattr(obj, attr, None)
                        if ov and str(ov).strip():
                            stem = os.path.splitext(os.path.basename(str(ov).strip()))[0]
                            if stem:
                                return stem
    except Exception:
        pass
    return ""


def _extract_gcode_own_base_name(raw_bytes: bytes) -> str:
    """Extract the object/model name embedded inside a plate's own G-code."""
    if not raw_bytes:
        return ""
    text = _extract_gcode_meta_text(raw_bytes, window_bytes=524288)
    for pat in (
        r";\s*filename\s*=\s*([^\r\n]+)",
        r";\s*output_filename\s*=\s*([^\r\n]+)",
        r";\s*object_name\s*=\s*([^\r\n]+)",
        r"EXCLUDE_OBJECT_DEFINE[^\r\n]*\bNAME=([^\s\r\n]+)",
        r";\s*printing object\s+([^\r\n]+)",
    ):
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            raw_cand = m.group(1).strip().strip('"').strip("'")
            raw_cand = re.sub(
                r"(?:[_\s]+id[:_]\d+(?:[_\s]+copy[:_\s]\d+)?)$",
                "",
                raw_cand,
                flags=re.IGNORECASE,
            ).strip()
            cand = os.path.splitext(os.path.basename(raw_cand))[0].strip()
            if (
                cand
                and not cand.startswith(".")
                and not cand.startswith("OrcaSlicer")
                and not re.match(r"^\d+(?:\.\d+)*$", cand)
            ):
                return cand
    return ""


def _parse_orca_temp_slot(raw_name: str) -> tuple[str, int | None]:
    """Parse Orca temp filename like '.45392.0.gcode' -> ('45392', 0) or '.45392.1.gcode' -> ('45392', 1)."""
    base = os.path.basename(str(raw_name or "").strip())
    if not base:
        return "", None
    m_tmp = re.match(r"^\.?(\d+)\.(\d+)\.(?:gcode|gco|bgcode)$", base, re.IGNORECASE)
    if m_tmp:
        return m_tmp.group(1), int(m_tmp.group(2))
    return "", None


def _detect_plate_index_from_name(raw_name: str) -> int | None:
    """Detect 1-based plate number from Orca temp names (e.g. '.45392.0.gcode' -> 1, '.45392.1.gcode' -> 2) or 'plate_2.gcode'."""
    _, slot = _parse_orca_temp_slot(raw_name)
    if slot is not None:
        return slot + 1
    base = os.path.basename(str(raw_name or "").strip())
    if not base:
        return None
    m_pl = re.search(r"(?:plate|platte)[_\s-]*(\d+)", base, re.IGNORECASE)
    if m_pl:
        val = int(m_pl.group(1))
        if val >= 1:
            return val
    return None


def _get_orca_selected_plate_index() -> int | None:
    """Query OrcaSlicer's host plater for the currently selected 1-based plate index if exposed."""
    try:
        host = getattr(orca, "host", None)
        if host is None:
            return None
        plater_fn = getattr(host, "plater", None)
        plater = plater_fn() if callable(plater_fn) else plater_fn
        if plater is None:
            return None
        for attr in (
            "get_selected_plate_index",
            "selected_plate_index",
            "get_current_plate_index",
            "current_plate_index",
            "get_cur_plate_index",
        ):
            val = getattr(plater, attr, None)
            if callable(val):
                try:
                    val = val()
                except Exception:
                    val = None
            if isinstance(val, int) and val >= 0:
                return val + 1
    except Exception:
        pass
    return None


def _compute_gcode_fingerprint(raw_bytes: bytes) -> tuple:
    """Build a strong content fingerprint (size + head/mid/tail slices) to prevent duplicate plate entries."""
    n = len(raw_bytes)
    mid = n // 2
    return (
        n,
        raw_bytes[:4096],
        raw_bytes[max(0, mid - 2048):min(n, mid + 2048)],
        raw_bytes[-4096:] if n > 4096 else b"",
    )


def _extract_gcode_plate_objects(raw_bytes: bytes) -> tuple[str, ...]:
    """Extract sorted real object names from G-code to distinguish plates reliably.

    Deliberately avoids volatile slicing metrics (like layer count or max_z_height)
    so modifying settings or scaling an object on the SAME plate never spawns a duplicate plate.
    """
    if not raw_bytes:
        return ()
    text = _extract_gcode_meta_text(raw_bytes, window_bytes=524288)
    objs: list[str] = []
    for m in re.finditer(r"EXCLUDE_OBJECT_DEFINE[^\r\n]*\bNAME=([^\s\r\n]+)", text, re.IGNORECASE):
        nm = m.group(1).strip().strip('"').strip("'")
        if nm:
            objs.append(nm)
    if not objs:
        for m in re.finditer(r";\s*printing object\s+([^\r\n]+)", text, re.IGNORECASE):
            nm = m.group(1).strip().strip('"').strip("'")
            if nm:
                objs.append(nm)
    if objs:
        return tuple(sorted(set(objs)))
    return ()


def _clean_detected_object_name(raw_name: str) -> str:
    """Normalize an OrcaSlicer object/instance name to a clean model label (stripping copy/id/file suffixes)."""
    s = os.path.basename(str(raw_name or "").strip().strip('"').strip("'"))
    if not s:
        return ""
    s = re.sub(r"\.(?:stl|3mf|obj|step|stp|amf)$", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(
        r"(?:[_\s-]+id[:_]\d+(?:[_\s-]+copy[:_\s]\d+)?|[_\s-]+copy[:_\s]\d+|#\d+)$",
        "",
        s,
        flags=re.IGNORECASE,
    ).strip(" _-.")
    s = re.sub(r"\.(?:stl|3mf|obj|step|stp|amf)$", "", s, flags=re.IGNORECASE).strip()
    return s[:120]


def _extract_gcode_object_instances(raw_bytes: bytes) -> list[dict]:
    """Extract detected models and their instance counts on a plate from G-code comments."""
    if not raw_bytes:
        return []
    text = _extract_gcode_meta_text(raw_bytes, window_bytes=524288)
    raw_instances: list[str] = []
    seen_raw: set[str] = set()

    for m in re.finditer(r"EXCLUDE_OBJECT_DEFINE[^\r\n]*\bNAME=([^\s\r\n]+)", text, re.IGNORECASE):
        nm = m.group(1).strip().strip('"').strip("'")
        if nm and nm not in seen_raw:
            seen_raw.add(nm)
            raw_instances.append(nm)

    if not raw_instances:
        for m in re.finditer(r";\s*printing object\s+([^\r\n]+)", text, re.IGNORECASE):
            nm = m.group(1).strip().strip('"').strip("'")
            if nm and nm not in seen_raw:
                seen_raw.add(nm)
                raw_instances.append(nm)

    if not raw_instances:
        return []

    counts: dict[str, dict] = {}
    order_keys: list[str] = []
    for raw_nm in raw_instances:
        cleaned = _clean_detected_object_name(raw_nm)
        if not cleaned or cleaned.lower() in ("wipe_tower", "prime_tower", "purge_tower"):
            continue
        key = cleaned.lower()
        if key not in counts:
            counts[key] = {"name": cleaned, "count": 0}
            order_keys.append(key)
        counts[key]["count"] += 1

    return [counts[k] for k in order_keys if counts[k]["count"] > 0]


_PROJECT_3MF_PLATES_CACHE: dict = {
    "key": None,
    "info": {"plate_count": None, "plates": {}},
}


def _parse_3mf_plates_info(raw_bytes: bytes) -> dict:
    """Inspect a project .3mf ZIP to extract plate count and per-plate object names + instance counts."""
    result: dict = {"plate_count": None, "plates": {}}
    if not raw_bytes:
        return result
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            names = zf.namelist()
            plate_indices: set[int] = set()
            plates_map: dict[int, dict] = {}

            # 1. Metadata/plate_<N>.json (OrcaSlicer / BambuStudio)
            for zname in names:
                m_pj = re.match(r"^Metadata/plate_(\d+)\.json$", zname, re.IGNORECASE)
                if not m_pj:
                    continue
                p_idx = int(m_pj.group(1))
                if p_idx < 1:
                    continue
                plate_indices.add(p_idx)
                try:
                    pdata = json.loads(zf.read(zname).decode("utf-8", errors="replace"))
                except Exception:
                    continue
                if not isinstance(pdata, dict):
                    continue
                p_name = str(pdata.get("plate_name") or pdata.get("name") or "").strip()
                bbox_objs = pdata.get("bbox_objects")
                obj_counts: dict[str, dict] = {}
                obj_order: list[str] = []
                if isinstance(bbox_objs, list):
                    for bo in bbox_objs:
                        if not isinstance(bo, dict):
                            continue
                        raw_oname = str(bo.get("name") or bo.get("object_name") or "").strip()
                        cleaned = _clean_detected_object_name(raw_oname)
                        if not cleaned or cleaned.lower() in ("wipe_tower", "prime_tower", "purge_tower"):
                            continue
                        k = cleaned.lower()
                        if k not in obj_counts:
                            obj_counts[k] = {"name": cleaned, "count": 0}
                            obj_order.append(k)
                        obj_counts[k]["count"] += 1
                plates_map[p_idx] = {
                    "name": p_name,
                    "objects": [obj_counts[k] for k in obj_order],
                }

            # 2. Metadata/model_settings.config (authoritative plate + model_instance structure)
            ms_entry = next((n for n in names if n.lower() == "metadata/model_settings.config"), None)
            if ms_entry:
                try:
                    ms_root = ET.fromstring(zf.read(ms_entry))
                    obj_name_by_id: dict[str, str] = {}
                    for obj_el in ms_root.findall("object"):
                        oid = str(obj_el.attrib.get("id") or "").strip()
                        if not oid:
                            continue
                        oname = ""
                        for md in obj_el.findall("metadata"):
                            if str(md.attrib.get("key") or "").lower() == "name":
                                oname = str(md.attrib.get("value") or "").strip()
                                break
                        if not oname:
                            first_part = obj_el.find("part")
                            if first_part is not None:
                                for md in first_part.findall("metadata"):
                                    if str(md.attrib.get("key") or "").lower() == "name":
                                        oname = str(md.attrib.get("value") or "").strip()
                                        break
                        if oname:
                            obj_name_by_id[oid] = _clean_detected_object_name(oname) or oname

                    plate_els = ms_root.findall("plate")
                    for seq_i, pl_el in enumerate(plate_els, start=1):
                        p_idx = seq_i
                        p_name = ""
                        for md in pl_el.findall("metadata"):
                            k = str(md.attrib.get("key") or "").lower()
                            v = str(md.attrib.get("value") or "").strip()
                            if k == "plater_id" and v.isdigit() and int(v) >= 1:
                                p_idx = int(v)
                            elif k == "plater_name" and v:
                                p_name = v
                        plate_indices.add(p_idx)
                        inst_counts: dict[str, dict] = {}
                        inst_order: list[str] = []
                        for inst_el in pl_el.findall("model_instance"):
                            oid = ""
                            for md in inst_el.findall("metadata"):
                                if str(md.attrib.get("key") or "").lower() == "object_id":
                                    oid = str(md.attrib.get("value") or "").strip()
                                    break
                            nm = obj_name_by_id.get(oid, "")
                            if not nm or nm.lower() in ("wipe_tower", "prime_tower", "purge_tower"):
                                continue
                            k = nm.lower()
                            if k not in inst_counts:
                                inst_counts[k] = {"name": nm, "count": 0}
                                inst_order.append(k)
                            inst_counts[k]["count"] += 1

                        prev_entry = plates_map.get(p_idx) or {"name": "", "objects": []}
                        objs_from_ms = [inst_counts[k] for k in inst_order]
                        plates_map[p_idx] = {
                            "name": p_name or prev_entry.get("name") or "",
                            "objects": objs_from_ms if objs_from_ms else list(prev_entry.get("objects") or []),
                        }
                except Exception:
                    pass

            if plate_indices:
                result["plate_count"] = max(len(plate_indices), max(plate_indices))
                result["plates"] = plates_map
    except Exception:
        pass
    return result


def _get_orca_host_plate_count() -> int | None:
    """Query OrcaSlicer host plater for the current number of plates if exposed."""
    try:
        host = getattr(orca, "host", None)
        if host is None:
            return None
        plater_fn = getattr(host, "plater", None)
        plater = plater_fn() if callable(plater_fn) else plater_fn
        if plater is None:
            return None
        for attr in ("get_plate_count", "plate_count", "get_partplate_count", "partplate_count"):
            val = getattr(plater, attr, None)
            if callable(val):
                try:
                    val = val()
                except Exception:
                    val = None
            if isinstance(val, int) and val >= 1:
                return val
        for attr in ("get_partplate_list", "partplate_list", "plates"):
            val = getattr(plater, attr, None)
            if callable(val):
                try:
                    val = val()
                except Exception:
                    val = None
            if isinstance(val, (list, tuple)) and len(val) >= 1:
                return len(val)
    except Exception:
        pass
    return None


def _get_active_project_plates_info() -> dict:
    """Return cached plate count and per-plate detected objects from the active/manual .3mf or Orca host."""
    manual_bytes = None
    active_path = ""
    with _CAPTURED_GCODE_LOCK:
        manual_bytes = _ACTIVE_PROJECT_STATE.get("manual_bytes")
        active_path = str(_ACTIVE_PROJECT_STATE.get("path") or "").strip()

    if manual_bytes:
        cache_key = ("manual", len(manual_bytes), hash(manual_bytes[:1024]))
        if _PROJECT_3MF_PLATES_CACHE.get("key") == cache_key:
            return _PROJECT_3MF_PLATES_CACHE["info"]
        info = _parse_3mf_plates_info(manual_bytes)
        _PROJECT_3MF_PLATES_CACHE["key"] = cache_key
        _PROJECT_3MF_PLATES_CACHE["info"] = info
        return info

    if not active_path or not os.path.isfile(active_path):
        active_path = _get_orca_plater_project_path()

    if active_path and os.path.isfile(active_path):
        try:
            st = os.stat(active_path)
            cache_key = ("file", active_path, int(st.st_mtime_ns), int(st.st_size))
            if _PROJECT_3MF_PLATES_CACHE.get("key") == cache_key:
                return _PROJECT_3MF_PLATES_CACHE["info"]
            with open(active_path, "rb") as fh:
                raw_3mf = fh.read()
            info = _parse_3mf_plates_info(raw_3mf)
            if info.get("plate_count") is None:
                host_cnt = _get_orca_host_plate_count()
                if host_cnt is not None:
                    info["plate_count"] = host_cnt
            _PROJECT_3MF_PLATES_CACHE["key"] = cache_key
            _PROJECT_3MF_PLATES_CACHE["info"] = info
            return info
        except Exception:
            pass

    host_cnt = _get_orca_host_plate_count()
    return {"plate_count": host_cnt, "plates": {}}


def _reconcile_auto_plates_locked(order_scope: str, project_plate_count: int | None) -> None:
    """Ensure auto-captured plates never exceed the active project's plate count (manual files remain untouched)."""
    global _CAPTURED_GCODE
    if project_plate_count is None or project_plate_count < 1:
        return
    before_len = len(_CAPTURED_PLATES)
    _CAPTURED_PLATES[:] = [
        p for p in _CAPTURED_PLATES
        if (
            str(p.get("order_scope") or "") != order_scope
            or bool(p.get("is_manual"))
            or int(p.get("plate_index") or 1) <= project_plate_count
        )
    ]
    if len(_CAPTURED_PLATES) != before_len:
        _CAPTURED_GCODE = _CAPTURED_PLATES[-1] if _CAPTURED_PLATES else None


def _normalize_plate_base_name(raw_name: str) -> str:
    """Normalize a G-code filename by stripping extensions and dynamic weight/time/layer suffixes."""
    base = os.path.basename(str(raw_name or "").strip())
    if not base:
        return ""
    low = base.lower()
    for ext in (".gcode.3mf", ".gcode", ".gco", ".bgcode", ".3mf"):
        if low.endswith(ext):
            base = base[:-len(ext)]
            break
    # Strip trailing dynamic tokens like _111.09g, _5h8m, _1d2h3m, _45m12s, _0.2mm, _0.20mm
    prev = None
    cleaned = base.strip()
    while cleaned != prev:
        prev = cleaned
        cleaned = re.sub(
            r"[\s_-]+(?:"
            r"\d+(?:[.,]\d+)?\s*g"
            r"|\d+\s*d(?:\s*\d+\s*h)?(?:\s*\d+\s*m)?"
            r"|\d+\s*h(?:\s*\d+\s*m)?(?:\s*\d+\s*s)?"
            r"|\d+\s*m(?:\s*\d+\s*s)?"
            r"|\d+\s*s"
            r"|\d+(?:[.,]\d+)?\s*mm"
            r")$",
            "",
            cleaned,
            flags=re.IGNORECASE,
        ).strip(" _-.")
    return cleaned.lower()


def _build_orca_formatted_filename(
    base_name: str,
    raw_bytes: bytes,
    plate_index: int | None = None,
    plate_name: str = "",
) -> str:
    """Build OrcaSlicer's output filename using filename_format + G-code header/footer metadata."""
    if not raw_bytes:
        return f"{base_name}.gcode" if base_name else f"OrcaSlicer_{datetime.now().strftime('%Y%m%d_%H%M%S')}.gcode"

    text = _extract_gcode_meta_text(raw_bytes, window_bytes=524288)
    meta = parse_gcode_quick_meta(raw_bytes)
    if not plate_name:
        plate_name = str(meta.get("plate_name") or "").strip()
    if plate_index is None:
        plate_index = meta.get("plate_index")

    m_fmt = re.search(r";\s*filename_format\s*=\s*([^\r\n]+)", text, re.IGNORECASE)
    fmt = m_fmt.group(1).strip() if m_fmt else ""

    m_fil = re.search(r";\s*filament_type\s*=\s*([^\r\n]+)", text, re.IGNORECASE)
    fil_type = ""
    if m_fil:
        fil_parts = [p.strip().strip('"') for p in re.split(r"[;,]", m_fil.group(1)) if p.strip()]
        if fil_parts:
            fil_type = fil_parts[0]

    m_noz = re.search(r";\s*nozzle_diameter\s*=\s*([0-9]+(?:[.,][0-9]+)?)", text, re.IGNORECASE)
    nozzle = m_noz.group(1).replace(",", ".") if m_noz else ""

    compact_time = ""
    if meta.get("print_time"):
        low_pt = meta["print_time"].lower()
        has_dh = bool(re.search(r"\d+\s*[dh]", low_pt))
        parts_t = re.findall(r"(\d+)\s*([dhm])" if has_dh else r"(\d+)\s*([ms])", low_pt)
        compact_time = "".join(f"{n}{u}" for n, u in parts_t)

    weight_str = ""
    weight_int_str = ""
    if meta.get("weight_g_float"):
        w_val = float(meta["weight_g_float"])
        weight_str = f"{w_val:.1f}".rstrip("0").rstrip(".") if w_val >= 100 else f"{w_val:.1f}"
        weight_int_str = str(int(round(w_val)))
    elif meta.get("weight_g"):
        try:
            w_val = float(meta["weight_g"])
            weight_str = f"{w_val:.1f}".rstrip("0").rstrip(".") if w_val >= 100 else f"{w_val:.1f}"
            weight_int_str = str(int(round(w_val)))
        except ValueError:
            weight_str = str(meta["weight_g"])
            weight_int_str = weight_str

    if not base_name:
        base_name = _extract_gcode_own_base_name(raw_bytes)

    plate_idx_str = str(plate_index) if plate_index else ""
    if fmt and base_name:
        rendered = fmt
        has_plate_token = bool(re.search(r"[\{\[]plate_(?:name|index)[\}\]]", fmt, re.IGNORECASE))
        effective_base = base_name
        if not has_plate_token:
            if plate_name and plate_name.lower() not in base_name.lower():
                effective_base = f"{base_name}_{plate_name}"
            elif (
                plate_index
                and plate_index > 1
                and f"platte{plate_index}" not in base_name.lower()
                and f"plate{plate_index}" not in base_name.lower()
            ):
                effective_base = f"{base_name}_Platte{plate_index}"
        repls = {
            "{input_filename_base}": effective_base,
            "[input_filename_base]": effective_base,
            "{filament_type[0]}": fil_type,
            "{filament_type[initial_tool]}": fil_type,
            "[filament_type[0]]": fil_type,
            "{total_weight}": weight_str,
            "[total_weight]": weight_str,
            "{weight}": weight_str,
            "[weight]": weight_str,
            "{filament_weight}": weight_str,
            "{used_filament_g}": weight_str,
            "{total_filament_used_g}": weight_str,
            "{int(total_weight)}": weight_int_str,
            "{round(total_weight)}": weight_int_str,
            "{print_time}": compact_time,
            "[print_time]": compact_time,
            "{layer_height}": str(meta.get("layer_height") or ""),
            "{nozzle_diameter[0]}": nozzle,
            "{plate_name}": plate_name,
            "[plate_name]": plate_name,
            "{plate_index}": plate_idx_str,
            "[plate_index]": plate_idx_str,
        }
        for k, v in repls.items():
            rendered = rendered.replace(k, v)
        if weight_str:
            rendered = re.sub(r"\{[^}]*weight[^}]*\}", weight_str, rendered, flags=re.IGNORECASE)
        if compact_time:
            rendered = re.sub(r"\{[^}]*print_time[^}]*\}", compact_time, rendered, flags=re.IGNORECASE)
        rendered = re.sub(r"\{[^}]*\}|\[[^\]]*\]", "", rendered)
        rendered = re.sub(r"(?:^|[_-])g(?=[_-]|\.)", "", rendered)
        rendered = re.sub(r"[_-]{2,}", "_", rendered).strip(" _-.")
        if rendered:
            if not rendered.lower().endswith((".gcode", ".gco", ".bgcode", ".3mf")):
                rendered += ".gcode"
            return rendered

    if base_name:
        parts = [base_name]
        if plate_name:
            parts.append(plate_name)
        elif plate_index and plate_index > 1:
            parts.append(f"Platte{plate_index}")
        if fil_type:
            parts.append(fil_type)
        if weight_str:
            parts.append(f"{weight_str}g")
        if compact_time:
            parts.append(compact_time)
        return "_".join(parts) + ".gcode"

    return f"OrcaSlicer_{datetime.now().strftime('%Y%m%d_%H%M%S')}.gcode"


def _resolve_clean_gcode_filename(
    raw_name: str,
    raw_bytes: bytes,
    plate_index: int | None = None,
    plate_name: str = "",
) -> str:
    """Turn Orca temp names like '.45392.0.gcode' or '.OrcaSlicer.upload....' into the real output filename."""
    base = os.path.basename(str(raw_name or "").strip())
    is_temp = (
        not base
        or base.startswith(".")
        or base.startswith("OrcaSlicer.")
        or ".upload." in base
        or bool(re.match(r"^\.?\d+(?:\.\d+)*\.(?:gcode|gco|bgcode)$", base, re.IGNORECASE))
    )
    if not is_temp:
        if not base.lower().endswith((".gcode", ".gco", ".bgcode", ".3mf")):
            base += ".gcode"
        return base

    # Saved project name takes priority; for unsaved projects, prefer THIS plate's own object name from G-code
    # before falling back to Orca's first model object (prevents Plate 2 from inheriting Plate 1's object name).
    proj_base = _extract_orca_project_base_name()
    own_base = _extract_gcode_own_base_name(raw_bytes)
    if proj_base:
        input_base = proj_base
        effective_plate_index = plate_index
    elif own_base:
        input_base = own_base
        first_host_obj = (_extract_orca_input_base_name() or "").lower()
        effective_plate_index = plate_index if (plate_index and plate_index > 1 and own_base.lower() == first_host_obj) else None
    else:
        input_base = _extract_orca_input_base_name()
        effective_plate_index = plate_index

    return _build_orca_formatted_filename(
        input_base,
        raw_bytes,
        plate_index=effective_plate_index,
        plate_name=plate_name,
    )


def clear_captured_plates():
    """Clear all captured plates (e.g. on project switch or manual reset)."""
    global _CAPTURED_GCODE
    with _CAPTURED_GCODE_LOCK:
        _CAPTURED_PLATES.clear()
        _CAPTURED_GCODE = None
        _ACTIVE_TEMP_STATE["dir"] = ""
        _ACTIVE_TEMP_STATE["anchor_path"] = ""
        _ACTIVE_TEMP_STATE["pid"] = ""


def _is_batch_temp_slot_zero(raw_source_path: str, temp_pid: str, temp_slot: int | None) -> bool:
    """Return True if a '.PID.0.gcode' file has any sibling '.PID.1+.gcode' in the active Orca temp folder."""
    if not raw_source_path or not temp_pid or temp_slot != 0:
        return False
    try:
        parent = os.path.dirname(raw_source_path)
        if not parent or not os.path.isdir(parent):
            return False
        for fname in os.listdir(parent):
            pid2, slot2 = _parse_orca_temp_slot(fname)
            if pid2 == temp_pid and slot2 is not None and slot2 >= 1:
                fpath = os.path.join(parent, fname)
                if os.path.isfile(fpath):
                    return True
    except OSError:
        pass
    return False


def store_captured_gcode_bytes(
    raw_bytes: bytes,
    filename: str,
    raw_source_path: str = "",
    plate_index: int | None = None,
    plate_name: str = "",
    manual: bool = False,
    target_order_id: int | str | None = None,
) -> bool:
    """Store G-code bytes into the multi-plate buffer with strict (order_scope, plate_index) identity.

    Guarantees:
    - Plate index is extracted FIRST from explicit caller args, G-code header metadata, or Orca temp/plate paths.
    - Deduplication key is strictly (order_scope, f"plate_{plate_index}") whenever plate_index is known,
      so Plate 1 and Plate 2 NEVER overwrite each other even when both share the same project base filename
      (e.g. 'Orca_Head_131.9g_5h30m.gcode' vs 'Orca_Head_141.1g_5h48m.gcode').
    - If plate_index is missing completely, falls back to the full filename (or content hash) instead of
      stripping weight/time suffixes, preventing accidental collisions between different plates.
    - Re-slicing a modified plate with the same plate_index updates ONLY that plate in place.
    """
    global _CAPTURED_GCODE, _CAPTURE_SEQ
    if not raw_bytes:
        return False

    meta = parse_gcode_quick_meta(raw_bytes)
    obj_sig = _extract_gcode_plate_objects(raw_bytes)
    gcode_detected_objs = _extract_gcode_object_instances(raw_bytes)
    proj_plates_info = _get_active_project_plates_info()
    proj_plate_count = proj_plates_info.get("plate_count")
    proj_plates_map = proj_plates_info.get("plates") if isinstance(proj_plates_info.get("plates"), dict) else {}
    temp_pid, temp_slot = _parse_orca_temp_slot(raw_source_path)
    if temp_slot is None:
        temp_pid, temp_slot = _parse_orca_temp_slot(filename)

    # Explicit plate index from non-temp filename (e.g. "plate_2.gcode", "Projekt_Platte2.gcode" -> 2)
    explicit_name_idx = None
    if temp_slot is None:
        explicit_name_idx = _detect_plate_index_from_name(raw_source_path) or _detect_plate_index_from_name(filename)

    gcode_idx = meta.get("plate_index")
    fp = _compute_gcode_fingerprint(raw_bytes)
    now_mono = time.monotonic()
    host_plate_idx = _get_orca_selected_plate_index()
    order_scope = str(target_order_id).strip() if target_order_id not in (None, "") else ""
    is_batch_slot0 = _is_batch_temp_slot_zero(raw_source_path, temp_pid, temp_slot)

    with _CAPTURED_GCODE_LOCK:
        scoped_plates = [p for p in _CAPTURED_PLATES if str(p.get("order_scope") or "") == order_scope]
        scoped_auto_plates = [p for p in scoped_plates if not bool(p.get("is_manual"))]

        # 1. Identical G-code bytes already captured in same scope -> NEVER duplicate!
        if not manual:
            for existing in scoped_plates:
                if existing.get("fingerprint") == fp:
                    existing["captured_mono"] = now_mono
                    _CAPTURED_GCODE = existing
                    _GCODE_DIAG["last_capture_error"] = ""
                    return True

        active_idx = _ACTIVE_PLATE_STATE.get("index") or host_plate_idx
        active_name = str(_ACTIVE_PLATE_STATE.get("name") or "").strip()

        resolved_idx: int
        resolved_name = str(plate_name or meta.get("plate_name") or "").strip()

        # Full filename (lowercased, NOT stripped of weight/time!) as safe fallback when plate_index is unknown
        raw_full_name = os.path.basename(str(filename or raw_source_path or "").strip()).lower()
        norm_input_base = _normalize_plate_base_name(raw_full_name)
        is_temp_raw_name = (
            not raw_full_name
            or raw_full_name.startswith(".")
            or raw_full_name.startswith("orcaslicer.")
            or ".upload." in raw_full_name
            or temp_slot is not None
        )

        # Resolve authoritative plate_index & plate_key
        if manual:
            if explicit_name_idx is not None and int(explicit_name_idx) >= 1:
                resolved_idx = int(explicit_name_idx)
                plate_key = f"manual_plate_{resolved_idx}_{_CAPTURE_SEQ + 1}"
            elif raw_full_name and not is_temp_raw_name:
                existing_same_file = next(
                    (
                        p for p in scoped_plates
                        if bool(p.get("is_manual")) and str(p.get("plate_key") or "") == f"file::{raw_full_name}"
                    ),
                    None,
                )
                if existing_same_file is not None:
                    resolved_idx = int(existing_same_file.get("plate_index") or 1)
                    plate_key = str(existing_same_file.get("plate_key"))
                else:
                    resolved_idx = max((int(p.get("plate_index") or 0) for p in scoped_plates), default=0) + 1
                    plate_key = f"file::{raw_full_name}"
            else:
                resolved_idx = max((int(p.get("plate_index") or 0) for p in scoped_plates), default=0) + 1
                plate_key = f"manual_{_CAPTURE_SEQ + 1}"
        elif temp_slot is not None and temp_slot >= 1:
            # Multi-plate batch slice (e.g. '.45392.1.gcode' -> Plate 2):
            # Update ONLY plate_{temp_slot + 1} in place; NEVER delete or overwrite plate_1!
            resolved_idx = temp_slot + 1
            plate_key = f"plate_{resolved_idx}"
        elif plate_index is not None and int(plate_index) >= 1:
            resolved_idx = int(plate_index)
            plate_key = f"plate_{resolved_idx}"
        elif gcode_idx is not None and int(gcode_idx) >= 1:
            resolved_idx = int(gcode_idx)
            plate_key = f"plate_{resolved_idx}"
        elif explicit_name_idx is not None and int(explicit_name_idx) >= 1:
            resolved_idx = int(explicit_name_idx)
            plate_key = f"plate_{resolved_idx}"
        elif is_batch_slot0:
            # Batch slice slot 0 ('.PID.0.gcode' with sibling '.PID.1.gcode') is always Plate 1
            resolved_idx = 1
            plate_key = "plate_1"
        elif temp_slot == 0:
            # Single-plate Orca temp file ('.PID.0.gcode') without sibling slot 1:
            # Always update the active plate (or plate_1) IN-PLACE — NEVER spawn _Platte2 / _Platte3!
            resolved_idx = int(active_idx) if active_idx is not None else 1
            if proj_plate_count == 1:
                resolved_idx = 1
            plate_key = f"plate_{resolved_idx}"
            if not resolved_name and active_name:
                resolved_name = active_name
        elif active_idx is not None:
            # Single-plate slice with known active plate in Orca -> always updates that plate in place
            resolved_idx = int(active_idx)
            if proj_plate_count == 1:
                resolved_idx = 1
            plate_key = f"plate_{resolved_idx}"
            if not resolved_name and active_name:
                resolved_name = active_name
        elif proj_plate_count == 1:
            # Active project .3mf has exactly 1 plate -> ALWAYS update plate_1 in place!
            resolved_idx = 1
            plate_key = "plate_1"
        else:
            # Fallback when plate_index is completely unavailable:
            # 1) Match by explicit non-empty plate_name
            # 2) Match by exact filename or normalized project/object base name (ignoring volatile time/weight!)
            # 3) Match by exact real object-name signature
            # 4) If only 1 auto plate exists and project does not declare multiple plates, update plate_1 in place!
            matched_existing = None
            if resolved_name:
                rn_low = resolved_name.lower()
                matched_existing = next(
                    (p for p in scoped_auto_plates if str(p.get("plate_name") or "").strip().lower() == rn_low),
                    None,
                )
            if matched_existing is None and raw_full_name and not is_temp_raw_name:
                matched_existing = next(
                    (
                        p for p in scoped_auto_plates
                        if str(p.get("plate_key") or "") == f"file::{raw_full_name}"
                        or str(p.get("filename") or "").strip().lower() == raw_full_name
                    ),
                    None,
                )
            if matched_existing is None and obj_sig:
                matched_existing = next(
                    (p for p in scoped_auto_plates if p.get("obj_sig") and p.get("obj_sig") == obj_sig),
                    None,
                )
            if matched_existing is None and norm_input_base and not is_temp_raw_name:
                same_base_candidates = [
                    p for p in scoped_auto_plates
                    if str(p.get("norm_base") or "") == norm_input_base
                ]
                if len(same_base_candidates) == 1:
                    matched_existing = same_base_candidates[0]

            if matched_existing is not None:
                resolved_idx = int(matched_existing.get("plate_index") or 1)
                plate_key = f"plate_{resolved_idx}"
            elif (proj_plate_count is None or proj_plate_count <= 1) and len(scoped_auto_plates) <= 1:
                resolved_idx = 1
                plate_key = "plate_1"
            else:
                resolved_idx = max((int(p.get("plate_index") or 0) for p in scoped_auto_plates), default=0) + 1
                if proj_plate_count is not None and resolved_idx > proj_plate_count:
                    resolved_idx = proj_plate_count
                plate_key = f"plate_{resolved_idx}"

        proj_plate_meta = proj_plates_map.get(resolved_idx) if isinstance(proj_plates_map, dict) else None
        if not resolved_name and isinstance(proj_plate_meta, dict) and proj_plate_meta.get("name"):
            resolved_name = str(proj_plate_meta.get("name") or "").strip()

        detected_objs = (
            list(proj_plate_meta.get("objects") or [])
            if isinstance(proj_plate_meta, dict) and proj_plate_meta.get("objects")
            else gcode_detected_objs
        )

        clean_name = _resolve_clean_gcode_filename(
            filename,
            raw_bytes,
            plate_index=resolved_idx,
            plate_name=resolved_name,
        )
        norm_base = _normalize_plate_base_name(clean_name)

        _CAPTURE_SEQ += 1
        plate_label = resolved_name or f"Platte {resolved_idx}"
        entry = {
            "capture_id": _CAPTURE_SEQ,
            "order_scope": order_scope,
            "is_manual": bool(manual),
            "plate_key": plate_key,
            "plate_index": resolved_idx,
            "plate_name": resolved_name,
            "plate_label": plate_label,
            "norm_base": norm_base,
            "obj_sig": obj_sig,
            "detected_objects": detected_objs,
            "temp_pid": temp_pid,
            "temp_slot": temp_slot,
            "fingerprint": fp,
            "captured_mono": now_mono,
            "bytes": raw_bytes,
            "filename": clean_name,
            "size": len(raw_bytes),
            "meta": meta,
            "captured_at": datetime.now().strftime("%H:%M:%S"),
            "prompted": False,
            "notified": False,
            "sent_to": "",
        }

        replaced = False
        for i, existing in enumerate(_CAPTURED_PLATES):
            if (
                str(existing.get("order_scope") or "") == order_scope
                and existing.get("plate_key") == plate_key
            ):
                _CAPTURED_PLATES[i] = entry
                replaced = True
                break
        if not replaced:
            _CAPTURED_PLATES.append(entry)

        # Strict anti-duplicate guard: when plate_key is an authoritative 'plate_N',
        # remove any stale non-manual entry in the same scope with the same plate_index
        # so 'Platte 1 (ALT)' and 'Platte 1 (NEU)' can NEVER coexist!
        if not manual and plate_key == f"plate_{resolved_idx}":
            _CAPTURED_PLATES[:] = [
                p for p in _CAPTURED_PLATES
                if (
                    p is entry
                    or bool(p.get("is_manual"))
                    or str(p.get("order_scope") or "") != order_scope
                    or int(p.get("plate_index") or -1) != resolved_idx
                )
            ]

        if not manual:
            _reconcile_auto_plates_locked(order_scope, proj_plate_count)

        _CAPTURED_PLATES.sort(key=lambda p: (bool(p.get("is_manual")), int(p.get("plate_index") or 999), int(p.get("capture_id") or 0)))

        _CAPTURED_GCODE = entry

    _GCODE_DIAG["last_capture_error"] = ""
    return True


def store_captured_gcode(
    gcode_path: str,
    output_name: str = "",
    plate_index: int | None = None,
    plate_name: str = "",
) -> bool:
    """Read freshly sliced G-code from Orca's gcode_dir or temp dir into memory."""
    if not gcode_path or not os.path.isfile(gcode_path):
        _GCODE_DIAG["last_capture_error"] = f"Pfad nicht gefunden: {gcode_path}"
        return False
    try:
        with open(gcode_path, "rb") as fh:
            raw_bytes = fh.read()
        if not raw_bytes:
            _GCODE_DIAG["last_capture_error"] = "G-Code-Datei ist leer."
            return False
        return store_captured_gcode_bytes(
            raw_bytes,
            output_name or gcode_path,
            raw_source_path=gcode_path,
            plate_index=plate_index,
            plate_name=plate_name,
        )
    except Exception as exc:
        _GCODE_DIAG["last_capture_error"] = str(exc)
        return False


def _remember_orca_temp_path(gcode_path: str) -> None:
    """Remember the active Orca temp directory so unchanged plates (plate_1.gcode, .PID.0.gcode, ...) stay synced."""
    if not gcode_path:
        return
    parent = os.path.dirname(gcode_path)
    if not parent or not os.path.isdir(parent):
        return
    base = os.path.basename(gcode_path)
    pid, slot = _parse_orca_temp_slot(base)
    is_plate_file = bool(re.match(r"^.*?(?:plate|platte)[_\s-]*\d+\.(?:gcode|gco|bgcode)$", base, re.IGNORECASE))
    if (pid and slot is not None) or is_plate_file:
        with _CAPTURED_GCODE_LOCK:
            _ACTIVE_TEMP_STATE["dir"] = parent
            _ACTIVE_TEMP_STATE["anchor_path"] = gcode_path
            if pid:
                _ACTIVE_TEMP_STATE["pid"] = pid


def _collect_batch_sibling_gcodes(anchor_path: str) -> list[tuple[str, int | None]]:
    """Collect ALL plate G-code files in the active Orca temp directory (including older cached unchanged plates).

    Deliberately does NOT drop older cached plates by mtime: when only Plate 2 is modified and re-sliced,
    Orca keeps the cached Plate 1 temp file untouched on disk while rewriting only Plate 2.
    """
    if not anchor_path or not os.path.isfile(anchor_path):
        return []
    parent = os.path.dirname(anchor_path)
    if not parent or not os.path.isdir(parent):
        return [(anchor_path, None)]
    base = os.path.basename(anchor_path)
    pid, slot = _parse_orca_temp_slot(base)

    siblings: list[tuple[int, str, int | None]] = []
    if pid and slot is not None:
        try:
            for fname in os.listdir(parent):
                p2, s2 = _parse_orca_temp_slot(fname)
                if p2 == pid and s2 is not None:
                    fpath = os.path.join(parent, fname)
                    if os.path.isfile(fpath):
                        siblings.append((s2, fpath, s2 + 1))
        except OSError:
            pass
        if len(siblings) > 1:
            siblings.sort(key=lambda x: x[0])
            return [(fp, p_idx) for _, fp, p_idx in siblings]
        return [(anchor_path, slot + 1 if slot >= 1 else None)]

    m_pl = re.match(r"^(.*?(?:plate|platte)[_\s-]*)(\d+)(\.(?:gcode|gco|bgcode))$", base, re.IGNORECASE)
    if m_pl:
        prefix, _, ext = m_pl.group(1).lower(), m_pl.group(2), m_pl.group(3).lower()
        try:
            for fname in os.listdir(parent):
                m2 = re.match(r"^(.*?(?:plate|platte)[_\s-]*)(\d+)(\.(?:gcode|gco|bgcode))$", fname, re.IGNORECASE)
                if m2 and m2.group(1).lower() == prefix and m2.group(3).lower() == ext:
                    fpath = os.path.join(parent, fname)
                    if os.path.isfile(fpath):
                        idx2 = int(m2.group(2))
                        siblings.append((idx2, fpath, idx2 if idx2 >= 1 else None))
        except OSError:
            pass
        if len(siblings) >= 1:
            siblings.sort(key=lambda x: x[0])
            return [(fp, p_idx) for _, fp, p_idx in siblings]

    return [(anchor_path, None)]


def sync_captured_plates_from_temp_dir(
    anchor_path: str = "",
    output_name: str = "",
    plate_index: int | None = None,
    plate_name: str = "",
) -> bool:
    """Sync ALL plate_*.gcode / .PID.*.gcode files from the active Orca temp directory into the buffer.

    Ensures unchanged cached plates (e.g. Plate 1) stay in the list whenever only Plate 2 is modified
    and re-sliced, or when the user refreshes the ForgeBase tab.
    """
    effective_anchor = str(anchor_path or "").strip()
    if effective_anchor and os.path.isfile(effective_anchor):
        _remember_orca_temp_path(effective_anchor)
    else:
        with _CAPTURED_GCODE_LOCK:
            saved_anchor = str(_ACTIVE_TEMP_STATE.get("anchor_path") or "").strip()
            saved_dir = str(_ACTIVE_TEMP_STATE.get("dir") or "").strip()
            saved_pid = str(_ACTIVE_TEMP_STATE.get("pid") or "").strip()
        if saved_anchor and os.path.isfile(saved_anchor):
            effective_anchor = saved_anchor
        elif saved_dir and os.path.isdir(saved_dir):
            # Pick any existing plate_*.gcode or .PID.*.gcode in saved_dir as anchor
            try:
                for fname in sorted(os.listdir(saved_dir)):
                    fpath = os.path.join(saved_dir, fname)
                    if not os.path.isfile(fpath):
                        continue
                    p2, s2 = _parse_orca_temp_slot(fname)
                    if saved_pid and p2 == saved_pid and s2 is not None:
                        effective_anchor = fpath
                        break
                    if re.match(r"^.*?(?:plate|platte)[_\s-]*\d+\.(?:gcode|gco|bgcode)$", fname, re.IGNORECASE):
                        effective_anchor = fpath
                        break
            except OSError:
                pass

    if not effective_anchor or not os.path.isfile(effective_anchor):
        return False

    batch_files = _collect_batch_sibling_gcodes(effective_anchor)
    is_multi = len(batch_files) > 1
    anchor_norm = os.path.normcase(os.path.abspath(effective_anchor))
    captured_any = False
    for fpath, sibling_idx in batch_files:
        is_anchor = os.path.normcase(os.path.abspath(fpath)) == anchor_norm
        use_idx = sibling_idx if (is_multi or sibling_idx is not None) else (plate_index if is_anchor else None)
        use_name = (output_name if (is_anchor and not is_multi) else "") or fpath
        use_pname = plate_name if (is_anchor and not is_multi) else ""
        if store_captured_gcode(
            fpath,
            output_name=use_name,
            plate_index=use_idx,
            plate_name=use_pname,
        ):
            captured_any = True
    return captured_any


def _try_capture_gcode_from_lifecycle_ctx(ctx) -> bool:
    """Inspect LifecycleEventContext for one or more G-code paths (including batch 'Slice all plates' files)."""
    if ctx is None:
        return False
    temp_dir = tempfile.gettempdir()
    info_parts = []
    preferred_name = ""
    for n_attr in ("output_name", "display_name", "remote_name", "job_name"):
        nv = getattr(ctx, n_attr, None)
        if nv and str(nv).strip():
            preferred_name = str(nv).strip()
            break

    ctx_plate_idx = None
    for idx_attr in ("plate_index", "plate_id", "partplate_index", "index"):
        val = getattr(ctx, idx_attr, None)
        if isinstance(val, int) and val >= 0:
            ctx_plate_idx = val + 1 if idx_attr in ("plate_index", "partplate_index", "index") else (val if val >= 1 else 1)
            break
    ctx_plate_name = str(getattr(ctx, "plate_name", "") or "").strip()

    # Collect multi-path attributes if Orca passes a list/tuple of sliced plate paths
    raw_items: list[str] = []
    for list_attr in ("paths", "gcode_paths", "files", "output_paths"):
        lval = getattr(ctx, list_attr, None)
        if isinstance(lval, (list, tuple)):
            for item in lval:
                if item and str(item).strip():
                    raw_items.append(str(item).strip())

    for attr in ("path", "gcode_path", "file_path", "output_path", "name", "msg"):
        val = getattr(ctx, attr, None)
        if not val:
            continue
        sval = str(val).strip()
        if not sval:
            continue
        info_parts.append(f"{attr}={sval[:80]}")
        raw_items.append(sval)

    captured_any = False
    seen_files: set[str] = set()
    for sval in raw_items:
        candidates = [sval]
        if not os.path.isabs(sval):
            candidates.append(os.path.join(temp_dir, sval))
        for cand in candidates:
            if not os.path.isfile(cand):
                continue
            _remember_orca_temp_path(cand)
            batch_files = _collect_batch_sibling_gcodes(cand)
            is_multi_batch = len(batch_files) > 1
            for fpath, sibling_idx in batch_files:
                norm_p = os.path.normcase(os.path.abspath(fpath))
                if norm_p in seen_files:
                    continue
                seen_files.add(norm_p)
                use_idx = sibling_idx if (is_multi_batch or sibling_idx is not None) else ctx_plate_idx
                use_name = "" if is_multi_batch else (preferred_name or fpath)
                if store_captured_gcode(
                    fpath,
                    output_name=use_name or fpath,
                    plate_index=use_idx,
                    plate_name="" if is_multi_batch else ctx_plate_name,
                ):
                    captured_any = True

    if info_parts:
        _GCODE_DIAG["last_ctx_info"] = "; ".join(info_parts)
    return captured_any


def format_duration(seconds) -> str:
    """Format seconds into compact German duration labels like '1h 24m' or '12 Min.'."""
    try:
        secs = int(float(seconds))
    except (TypeError, ValueError):
        return ""
    if secs <= 0:
        return ""
    hours, rem = divmod(secs, 3600)
    mins = rem // 60
    if hours > 0:
        return f"{hours}h {mins}m"
    if mins > 0:
        return f"{mins} Min."
    return f"{secs}s"


def is_fdm_printer(device: dict) -> bool:
    """Return True only for FDM 3D printers (excluding SLA/SLS, lasers, CNC, dryers, etc.)."""
    cat_norm = re.sub(r"[-_\s]+", " ", str(device.get("category") or "").strip().lower())
    tech_norm = re.sub(r"[-_\s]+", " ", str(device.get("technology") or "").strip().lower())

    if "fdm" in tech_norm or "fff" in tech_norm or "fdm" in cat_norm:
        return True
    if cat_norm not in _FDM_CATEGORY_TOKENS:
        return False
    if not tech_norm:
        return True
    return not any(tok in tech_norm for tok in _NON_FDM_TECH_KEYWORDS)


def is_stale_klipper_post_print(telemetry: dict | None) -> bool:
    """Match ForgeBase monitor behavior: hide stale Klipper post_print once already reviewed."""
    if not isinstance(telemetry, dict) or not telemetry.get("online"):
        return False
    if telemetry.get("profile") != "klipper":
        return False
    active_job = telemetry.get("print_job")
    if not isinstance(active_job, dict):
        return False
    klippy_state = str((telemetry.get("system") or {}).get("klippy_state") or "ready").strip().lower()
    job_state = str(active_job.get("state") or "").strip().lower()
    if klippy_state != "ready" or job_state not in ("post_print", "wait_cleanup"):
        return False

    job_uuid = active_job.get("uuid")
    if not job_uuid:
        return True
    usage_history = telemetry.get("usage_history") or {}
    recent_jobs = usage_history.get("recent_jobs") or []
    last_completed = usage_history.get("last_completed_job")
    has_unreviewed = any(
        isinstance(j, dict) and j.get("uuid") == job_uuid and j.get("reviewed") is False
        for j in recent_jobs
    ) or (
        isinstance(last_completed, dict)
        and last_completed.get("uuid") == job_uuid
        and last_completed.get("reviewed") is False
    )
    return not has_unreviewed


def resolve_status_meta(device: dict, telemetry: dict | None) -> tuple[str, str]:
    """Derive canonical badge state ('printing'|'paused'|'finished'|'ready'|'error'|'offline') and label."""
    is_online = bool(device.get("is_online"))
    if telemetry is not None:
        is_online = bool(telemetry.get("online", is_online))
    if not is_online:
        return "offline", "Offline"

    raw_mode = str(device.get("live_status") or "").strip().lower()
    raw_label = str(device.get("live_status_label") or "").strip()

    if isinstance(telemetry, dict):
        active_job = telemetry.get("print_job") if telemetry.get("online") and isinstance(telemetry.get("print_job"), dict) else None
        stale = is_stale_klipper_post_print(telemetry)
        usage_history = telemetry.get("usage_history") or {}
        last_completed = usage_history.get("last_completed_job")

        raw_status = str(telemetry.get("status_raw") or "").strip().lower()
        job_state = str((active_job or {}).get("state") or "").strip().lower()
        job_result = str((active_job or {}).get("result") or "").strip().lower()
        klippy_ready = str((telemetry.get("system") or {}).get("klippy_state") or "ready").strip().lower() == "ready"

        if (
            (not klippy_ready and raw_status == "error")
            or (not stale and (raw_status == "error" or job_state in ("error", "failed") or job_result in ("aborted", "failed")))
            or (not active_job and isinstance(last_completed, dict) and last_completed.get("status") == "failed" and last_completed.get("reviewed") is False)
        ):
            return "error", raw_label or "Fehler"

        if raw_status in ("paused", "pausing", "wait_user_action") or job_state in ("paused", "pausing", "wait_user_action"):
            return "paused", raw_label or "Pausiert"

        if raw_status in ("printing", "pre_print", "resuming") or (
            job_state in ("printing", "running", "building", "preheating", "preparing", "pre_print", "resuming")
            and job_state not in ("wait_cleanup", "post_print")
        ):
            return "printing", raw_label or "Druckt"

        if (not stale and (raw_status in ("wait_cleanup", "post_print") or job_state in ("wait_cleanup", "post_print"))) or (
            not active_job and isinstance(last_completed, dict) and last_completed.get("status") == "success" and last_completed.get("reviewed") is False
        ):
            return "finished", raw_label or "Fertig"

        return "ready", raw_label or "Bereit"

    if raw_mode in ("printing", "paused", "error", "finished", "ready", "idle"):
        mapped_key = "ready" if raw_mode == "idle" else raw_mode
        default_labels = {
            "printing": "Druckt",
            "paused": "Pausiert",
            "error": "Fehler",
            "finished": "Fertig",
            "ready": "Bereit",
        }
        return mapped_key, raw_label or default_labels[mapped_key]

    return "ready", raw_label or "Bereit"


def build_device_card_view(
    device: dict,
    telemetry: dict | None,
    material_map: dict[int, dict],
) -> dict:
    """Normalize a ForgeBase device and its optional telemetry into UI card fields."""
    status_key, status_label = resolve_status_meta(device, telemetry)

    raw_print_job = telemetry.get("print_job") if isinstance(telemetry, dict) else None
    print_job = (
        raw_print_job
        if isinstance(raw_print_job, dict) and not is_stale_klipper_post_print(telemetry)
        else None
    )

    job_name = ""
    progress_pct = None
    elapsed_label = ""
    remaining_label = ""
    total_label = ""

    if print_job and status_key != "offline":
        job_name = str(print_job.get("name") or "").strip()
        raw_prog = print_job.get("progress_percent")
        if raw_prog is None:
            raw_prog = print_job.get("progress")
        if raw_prog is not None:
            try:
                progress_pct = round(max(0.0, min(100.0, float(raw_prog))), 1)
            except (TypeError, ValueError):
                progress_pct = None
        elapsed_label = format_duration(print_job.get("time_elapsed_seconds"))
        remaining_label = format_duration(print_job.get("time_remaining_seconds"))
        total_label = format_duration(print_job.get("time_total_seconds"))
    elif status_key != "offline":
        job_name = str(device.get("current_job_name") or "").strip()
        if device.get("current_job_progress") is not None:
            try:
                progress_pct = round(max(0.0, min(100.0, float(device["current_job_progress"]))), 1)
            except (TypeError, ValueError):
                progress_pct = None

    extruders = []
    if status_key != "offline" and isinstance(telemetry, dict):
        for ext in telemetry.get("extruders") or []:
            if not isinstance(ext, dict):
                continue
            label = str(ext.get("core") or f"E{ext.get('index', 0)}").strip()
            cur = ext.get("current")
            tgt = ext.get("target")
            cur_s = "--" if cur is None else str(cur)
            tgt_s = "--" if tgt is None else str(tgt)
            extruders.append(
                {
                    "label": label,
                    "active": bool(ext.get("active")),
                    "text": f"{cur_s} / {tgt_s} °C",
                }
            )

    bed_text = "-- / -- °C"
    if status_key != "offline" and isinstance(telemetry, dict) and isinstance(telemetry.get("bed"), dict):
        bed = telemetry["bed"]
        cur_b = "--" if bed.get("current") is None else str(bed.get("current"))
        tgt_b = "--" if bed.get("target") is None else str(bed.get("target"))
        bed_text = f"{cur_b} / {tgt_b} °C"

    materials = []
    for slot in device.get("loaded_materials") or []:
        if not isinstance(slot, dict):
            continue
        head_idx = int(slot.get("head_index", 0) or 0) + 1
        if slot.get("is_unmanaged") and slot.get("material_id") is None:
            materials.append(
                {
                    "head": head_idx,
                    "label": str(slot.get("custom_name") or "Nicht gepflegtes Material").strip(),
                    "color_hex": str(slot.get("custom_color_hex") or "#64748b").strip(),
                }
            )
            continue
        mat_id = slot.get("material_id")
        mat_info = material_map.get(mat_id, {}) if mat_id is not None else {}
        mat_name = str(mat_info.get("name") or f"Material #{mat_id}").strip()
        brand = str(mat_info.get("brand") or "").strip()
        label = f"{brand} {mat_name}".strip() if brand and brand.lower() not in mat_name.lower() else mat_name
        materials.append(
            {
                "head": head_idx,
                "label": label,
                "color_hex": str(mat_info.get("color_hex") or "").strip(),
            }
        )

    matched_order = None
    if status_key != "offline":
        raw_mo = (
            (print_job or {}).get("matched_order")
            or (telemetry or {}).get("matched_order")
            or device.get("current_job_order")
        )
        if isinstance(raw_mo, dict) and raw_mo.get("order_number"):
            matched_order = {
                "order_id": raw_mo.get("order_id"),
                "order_number": str(raw_mo.get("order_number") or ""),
                "order_title": str(raw_mo.get("order_title") or ""),
                "position_index": raw_mo.get("position_index"),
                "position_title": str(raw_mo.get("position_title") or ""),
            }

    subtitle_parts = [p for p in (device.get("manufacturer"), device.get("model")) if p]
    return {
        "id": device.get("id"),
        "name": str(device.get("name") or f"Gerät #{device.get('id')}").strip(),
        "subtitle": " ".join(str(p).strip() for p in subtitle_parts),
        "category": str(device.get("category") or "").strip(),
        "technology": str(device.get("technology") or "").strip(),
        "ip_address": str(device.get("ip_address") or "").strip(),
        "api_system": str(device.get("api_system") or "").strip(),
        "show_on_monitor": bool(device.get("show_on_monitor")),
        "status_key": status_key,
        "status_label": status_label,
        "job_name": job_name,
        "matched_order": matched_order,
        "progress_pct": progress_pct,
        "elapsed_label": elapsed_label,
        "remaining_label": remaining_label,
        "total_label": total_label,
        "extruders": extruders,
        "bed_text": bed_text,
        "toolheads_count": int(device.get("toolheads_count") or 1),
        "loaded_heads_count": int(device.get("loaded_heads_count") or len(materials)),
        "materials": materials,
        "telemetry_error": (
            str(telemetry.get("error")).strip()
            if isinstance(telemetry, dict) and not telemetry.get("online") and telemetry.get("error")
            else ""
        ),
    }


def is_3d_print_order(order: dict, device_by_id: dict[int, dict]) -> bool:
    """Include orders assigned to an FDM printer or not yet assigned to any non-FDM device."""
    raw_did = order.get("device_id")
    if raw_did is None:
        return True
    try:
        did = int(raw_did)
    except (TypeError, ValueError):
        return True
    dev = device_by_id.get(did)
    if dev is None:
        return True
    return is_fdm_printer(dev)


def _resolve_device_name(raw_name, raw_id, device_by_id: dict[int, dict] | None = None) -> str:
    name = str(raw_name or "").strip()
    if name:
        return name
    if raw_id is not None and device_by_id:
        try:
            dev = device_by_id.get(int(raw_id))
            if isinstance(dev, dict):
                return str(dev.get("name") or "").strip()
        except (TypeError, ValueError):
            pass
    return ""


def extract_order_planned_printers(order: dict, device_by_id: dict[int, dict] | None = None) -> list[str]:
    """Return unique planned printer names from order level and all order positions."""
    printers: list[str] = []
    seen: set[str] = set()

    def _add(val: str):
        clean = str(val or "").strip()
        if not clean:
            return
        key = clean.lower()
        if key not in seen:
            seen.add(key)
            printers.append(clean)

    _add(_resolve_device_name(order.get("device_name"), order.get("device_id"), device_by_id))
    for pos in (order.get("positions") or []):
        if isinstance(pos, dict):
            _add(_resolve_device_name(pos.get("device_name"), pos.get("device_id"), device_by_id))
    return printers


def build_order_card_view(order: dict, device_by_id: dict[int, dict] | None = None) -> dict:
    """Normalize a ForgeBase order record into compact display fields."""
    status = str(order.get("status") or "open").strip().lower()
    priority = str(order.get("priority") or "normal").strip().lower()

    allocations = order.get("material_allocations") or []
    mat_name = str(order.get("material_name") or "").strip()
    mat_color = str(order.get("material_color") or "").strip()
    if mat_name and mat_color:
        material_label = f"{mat_name} ({mat_color})"
    elif mat_name:
        material_label = mat_name
    elif isinstance(allocations, list) and len(allocations) > 1:
        material_label = f"{len(allocations)} Köpfe zugewiesen"
    elif isinstance(allocations, list) and len(allocations) == 1:
        material_label = "1 Kopf zugewiesen"
    else:
        material_label = ""

    due_raw = str(order.get("due_date") or "").strip()
    due_label = ""
    if due_raw:
        parts = due_raw[:10].split("-")
        due_label = f"{parts[2]}.{parts[1]}.{parts[0]}" if len(parts) == 3 else due_raw[:10]

    hours_val = float(order.get("estimated_print_hours") or 0.0)
    grams_val = float(order.get("estimated_material_grams") or 0.0)
    planned_printers = extract_order_planned_printers(order, device_by_id)
    positions_raw = order.get("positions") if isinstance(order.get("positions"), list) else []

    enriched_positions = []
    for p in positions_raw:
        if not isinstance(p, dict):
            continue
        p_dev = _resolve_device_name(p.get("device_name"), p.get("device_id"), device_by_id)
        enriched_positions.append(
            {
                "id": p.get("id"),
                "title": str(p.get("title") or "Position").strip(),
                "type": str(p.get("type") or "production").strip().lower(),
                "quantity": max(1, int(p.get("quantity") or 1)),
                "produced_quantity": max(0, int(p.get("produced_quantity") or 0)),
                "status": str(p.get("status") or "open").strip().lower(),
                "device_name": p_dev,
            }
        )

    raw_folders = order.get("model_folders")
    model_folders = [
        {
            "id": f.get("id"),
            "name": str(f.get("name") or f"Ordner #{f.get('id')}").strip(),
            "position_id": f.get("position_id") or "",
        }
        for f in (raw_folders if isinstance(raw_folders, list) else [])
        if isinstance(f, dict) and f.get("id") is not None
    ]

    raw_files = order.get("model_files")
    manufacturing_files = [
        {
            "id": str(mf.get("id") or ""),
            "original_name": str(mf.get("original_name") or mf.get("filename") or "Projektdatei"),
            "revision": int(mf.get("revision") or 1),
            "position_id": str(mf.get("position_id") or ""),
            "file_role": str(mf.get("file_role") or "manufacturing"),
        }
        for mf in (raw_files if isinstance(raw_files, list) else [])
        if isinstance(mf, dict)
        and mf.get("id")
        and mf.get("file_role") != "production_plate"
        and (
            mf.get("file_role") == "manufacturing"
            or (
                mf.get("file_role") == "model"
                and str(mf.get("ext") or "").lower() == "3mf"
                and str(mf.get("file_category") or "").strip().lower() != "raw_model"
            )
        )
    ]
    production_plate_files = [
        {
            "id": str(mf.get("id") or ""),
            "original_name": str(mf.get("original_name") or mf.get("filename") or "Fertigungsplatte"),
            "revision": int(mf.get("revision") or 1),
            "file_role": "production_plate",
        }
        for mf in (raw_files if isinstance(raw_files, list) else [])
        if isinstance(mf, dict)
        and mf.get("id")
        and mf.get("file_role") == "production_plate"
    ]

    return {
        "id": order.get("id"),
        "order_number": str(order.get("order_number") or f"#{order.get('id')}").strip(),
        "title": str(order.get("title") or "Ohne Titel").strip(),
        "customer_name": str(order.get("customer_name") or "").strip(),
        "status": status,
        "status_label": ORDER_STATUS_LABELS.get(status, status),
        "priority": priority,
        "priority_label": ORDER_PRIORITY_LABELS.get(priority, priority),
        "due_label": due_label,
        "quantity": int(order.get("quantity") or 1),
        "positions_count": int(order.get("positions_count") or len(enriched_positions)),
        "positions": enriched_positions,
        "model_folders": model_folders,
        "manufacturing_files": manufacturing_files,
        "production_plate_files": production_plate_files,
        "orca_upload_target": (
            "production_plates"
            if str(order.get("orca_upload_target") or "").strip().lower() == "production_plates"
            else "single_slices"
        ),
        "device_name": ", ".join(planned_printers),
        "planned_printers": planned_printers,
        "material_label": material_label,
        "hours_label": f"{hours_val:.1f} h" if hours_val > 0 else "",
        "grams_label": f"{grams_val:.0f} g" if grams_val > 0 else "",
        "notes": str(order.get("notes") or "").strip(),
    }


def fetch_orders_snapshot(
    server_url: str,
    token: str,
    cached_device_by_id: dict[int, dict] | None = None,
) -> tuple[list[dict], dict[int, dict]]:
    """Fetch ForgeBase orders quickly without triggering printer network probes."""
    resp = http_json_request(f"{server_url}/api/orders", token=token, timeout=8.0)
    raw_orders = resp.get("orders") if isinstance(resp, dict) else resp
    if not isinstance(raw_orders, list):
        raise ForgeBaseApiError("Unerwartete Antwort von /api/orders.")

    device_by_id = dict(cached_device_by_id or {})
    if not device_by_id:
        try:
            res_resp = http_json_request(f"{server_url}/api/orders/resources", token=token, timeout=6.0)
            for dev in (res_resp.get("devices") or []) if isinstance(res_resp, dict) else []:
                if isinstance(dev, dict) and dev.get("id") is not None:
                    device_by_id[int(dev["id"])] = dev
        except ForgeBaseApiError as exc:
            if exc.status_code == 401:
                raise
        except Exception:
            pass

    cards = [
        build_order_card_view(order, device_by_id)
        for order in raw_orders
        if isinstance(order, dict) and is_3d_print_order(order, device_by_id)
    ]
    return cards, device_by_id


COMMON_CSS = r"""
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 18px 20px 28px;
      font-family: var(--orca-font, system-ui, -apple-system, sans-serif);
      background: var(--orca-bg, #18181b);
      color: var(--orca-fg, #f4f4f5);
      font-size: 13px;
    }
    .shell {
      max-width: 1320px;
      margin: 0 auto;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }
    .topbar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 11px 14px;
      border-radius: 10px;
      border: 1px solid var(--orca-border, rgba(148, 163, 184, 0.25));
      background: rgba(127, 127, 127, 0.05);
    }
    .brand {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 10px;
    }
    .brand h1 {
      margin: 0;
      font-size: 16px;
      font-weight: 700;
    }
    .conn-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 10px;
      border-radius: 999px;
      font-size: 12px;
      border: 1px solid var(--orca-border, rgba(148, 163, 184, 0.3));
      color: var(--orca-muted, #a1a1aa);
    }
    .conn-pill.connected {
      color: #10b981;
      border-color: rgba(16, 185, 129, 0.45);
      background: rgba(16, 185, 129, 0.1);
    }
    .dot {
      width: 8px;
      height: 8px;
      border-radius: 999px;
      background: currentColor;
      flex-shrink: 0;
    }
    .controls {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }
    button, select, input {
      font: inherit;
      color: var(--orca-fg, #f4f4f5);
      background: var(--orca-bg, #18181b);
      border: 1px solid var(--orca-border, rgba(148, 163, 184, 0.3));
      border-radius: 7px;
      padding: 6px 10px;
    }
    button {
      cursor: pointer;
      font-weight: 600;
      background: rgba(127, 127, 127, 0.12);
    }
    button:hover:not(:disabled) { opacity: 0.9; }
    button:disabled { opacity: 0.5; cursor: default; }
    button.primary, button.active {
      background: var(--orca-accent, #00aeae);
      color: var(--orca-accent-fg, #ffffff);
      border-color: transparent;
    }
    button.danger {
      color: #ef4444;
      border-color: rgba(239, 68, 68, 0.4);
    }
    button.icon-btn {
      padding: 6px 9px;
      line-height: 1.1;
    }
    .check-label {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 5px 9px;
      border-radius: 7px;
      border: 1px solid var(--orca-border, rgba(148, 163, 184, 0.3));
      cursor: pointer;
      user-select: none;
    }
    .hint {
      font-size: 12px;
      color: var(--orca-muted, #a1a1aa);
    }
    .alert {
      padding: 10px 12px;
      border-radius: 8px;
      border: 1px solid rgba(239, 68, 68, 0.45);
      background: rgba(239, 68, 68, 0.1);
      color: #ef4444;
      font-size: 12.5px;
    }
    .alert.ok {
      border-color: rgba(16, 185, 129, 0.45);
      background: rgba(16, 185, 129, 0.1);
      color: #10b981;
    }
    .alert.hidden, .hidden { display: none !important; }
    .summary-bar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      font-size: 12px;
      color: var(--orca-muted, #a1a1aa);
    }
    .summary-chips {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
    }
    .chip {
      padding: 3px 9px;
      border-radius: 999px;
      border: 1px solid var(--orca-border, rgba(148, 163, 184, 0.25));
      font-weight: 600;
    }
    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
      gap: 12px;
    }
    .card {
      padding: 14px;
      border-radius: 10px;
      border: 1px solid var(--orca-border, rgba(148, 163, 184, 0.28));
      background: rgba(127, 127, 127, 0.04);
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .empty {
      padding: 28px;
      text-align: center;
      border-radius: 10px;
      border: 1px dashed var(--orca-border, rgba(148, 163, 184, 0.3));
      color: var(--orca-muted, #a1a1aa);
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 12px;
    }
"""


MONITOR_PAGE_HTML = r"""<!doctype html>
<html lang="de">
<head>
  <meta charset="utf-8" />
  <style>
    :root {
      --bg: #0b111d;
      --sidebar: #0e1523;
      --surface: #121a29;
      --surface-2: #182235;
      --surface-3: #0e1624;
      --border: rgba(148, 163, 184, 0.16);
      --border-strong: rgba(59, 130, 246, 0.5);
      --text: #f1f5f9;
      --muted: #94a3b8;
      --subtle: #64748b;
      --blue: #3b82f6;
      --blue-soft: rgba(59, 130, 246, 0.16);
      --cyan: #2dd4bf;
      --green: #34d399;
      --green-soft: rgba(16, 185, 129, 0.14);
      --amber: #fbbf24;
      --amber-soft: rgba(245, 158, 11, 0.14);
      --red: #fb7185;
      --red-soft: rgba(244, 63, 94, 0.14);
    }
    * { box-sizing: border-box; }
    html, body {
      margin: 0;
      padding: 0;
      height: 100%;
      background: var(--bg);
      color: var(--text);
      font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
      font-size: 13px;
      line-height: 1.45;
      overflow: hidden;
    }

    /* App Shell: Fixed Left Sidebar + Scrollable Main Pane */
    .app-layout {
      display: flex;
      height: 100vh;
      width: 100vw;
      overflow: hidden;
    }

    /* Left Sidebar */
    .sidebar {
      width: 224px;
      flex-shrink: 0;
      background: var(--sidebar);
      border-right: 1px solid var(--border);
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      padding: 16px 12px 14px;
    }
    .sb-top { display: flex; flex-direction: column; gap: 18px; }
    .sb-brand {
      display: flex; align-items: center; gap: 11px;
      padding: 4px 6px 14px;
      border-bottom: 1px solid var(--border);
    }
    .brand-logo {
      width: 34px; height: 34px; border-radius: 10px;
      background: linear-gradient(135deg, #2563eb, #06b6d4);
      display: inline-flex; align-items: center; justify-content: center;
      font-size: 17px; color: #fff; font-weight: 800; flex-shrink: 0;
      box-shadow: 0 4px 12px rgba(37, 99, 235, 0.35);
    }
    .brand-name { font-size: 16px; font-weight: 800; letter-spacing: -0.02em; line-height: 1.15; }
    .brand-sub { font-size: 11px; color: var(--subtle); font-weight: 500; margin-top: 2px; }

    /* Vertical Navigation */
    .sb-nav { display: flex; flex-direction: column; gap: 4px; }
    .nav-item {
      position: relative;
      display: flex; align-items: center; justify-content: space-between; gap: 10px;
      width: 100%; padding: 10px 12px; border-radius: 11px;
      border: 1px solid transparent; background: transparent; color: var(--muted);
      font-size: 13px; font-weight: 600; cursor: pointer; text-align: left;
      transition: all .14s ease;
    }
    .nav-item:hover { background: rgba(148, 163, 184, 0.08); color: var(--text); }
    .nav-item.active {
      background: linear-gradient(90deg, rgba(37, 99, 235, 0.22), rgba(37, 99, 235, 0.08));
      border-color: rgba(59, 130, 246, 0.35);
      color: #93c5fd;
    }
    .nav-item.active::before {
      content: "";
      position: absolute; left: -12px; top: 6px; bottom: 6px; width: 3.5px;
      border-radius: 0 4px 4px 0; background: #3b82f6;
    }
    .nav-left { display: inline-flex; align-items: center; gap: 10px; min-width: 0; }
    .nav-icon { width: 17px; height: 17px; flex-shrink: 0; opacity: 0.85; }
    .nav-item.active .nav-icon { opacity: 1; color: #60a5fa; }
    .nav-badge {
      display: inline-flex; align-items: center; justify-content: center;
      min-width: 22px; height: 20px; padding: 0 6px; border-radius: 999px;
      font-size: 11px; font-weight: 700; font-family: ui-monospace, monospace;
      background: rgba(148, 163, 184, 0.14); color: var(--muted);
    }
    .nav-item.active .nav-badge { background: #2563eb; color: #fff; }

    /* Sidebar Footer Connection Box */
    .sb-conn {
      padding: 11px 12px; border-radius: 12px;
      background: var(--surface); border: 1px solid var(--border);
      display: flex; flex-direction: column; gap: 3px;
    }
    .sb-conn-status {
      display: inline-flex; align-items: center; gap: 7px;
      font-size: 12px; font-weight: 700; color: var(--green);
    }
    .sb-conn.disconnected .sb-conn-status { color: var(--amber); }
    .conn-dot { width: 7px; height: 7px; border-radius: 999px; background: currentColor; flex-shrink: 0; }
    .sb-conn-host {
      font-size: 11px; color: var(--muted); font-family: ui-monospace, monospace;
      overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    }

    /* Main Content Pane */
    .main-pane {
      flex: 1;
      min-width: 0;
      overflow-y: auto;
      padding: 20px 26px 32px;
    }
    .main-inner { max-width: 1100px; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }

    /* Page Header */
    .page-header {
      display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between;
      gap: 12px; padding-bottom: 4px;
    }
    .page-title { margin: 0; font-size: 21px; font-weight: 800; letter-spacing: -0.02em; color: #f8fafc; }

    /* Right Controls */
    .controls-col { display: flex; flex-direction: column; align-items: flex-end; gap: 4px; }
    .controls-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .toggle-pill {
      display: inline-flex; align-items: center; gap: 7px;
      padding: 5px 12px 5px 7px; border-radius: 999px; cursor: pointer; user-select: none;
      border: 1px solid var(--border); background: var(--surface-2); color: var(--muted);
      font-size: 11px; font-weight: 700; transition: all .15s;
    }
    .toggle-pill.on { background: #2563eb; border-color: #3b82f6; color: #fff; }
    .toggle-knob {
      width: 14px; height: 14px; border-radius: 999px; background: #fff;
      box-shadow: 0 1px 3px rgba(0,0,0,0.4);
    }
    .ctrl-select, .ctrl-btn {
      padding: 5px 10px; border-radius: 10px; border: 1px solid var(--border);
      background: var(--surface-2); color: var(--text); font-size: 11px; font-weight: 600;
      cursor: pointer; outline: none;
    }
    .ctrl-btn:hover, .ctrl-select:hover { border-color: rgba(148, 163, 184, 0.45); }
    .ctrl-btn.primary { background: #2563eb; border-color: #3b82f6; color: #fff; }
    .ctrl-btn.primary:hover { background: #1d4ed8; }
    .stand-lbl { font-size: 10px; color: var(--subtle); font-family: ui-monospace, monospace; }

    /* KPI + Filter Bar */
    .kpi-bar {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
    }
    .kpi-group, .filter-group { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
    .kpi-pill {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 5px 12px; border-radius: 999px; font-size: 11px; font-weight: 600;
      background: var(--surface); border: 1px solid var(--border); color: var(--muted);
    }
    .kpi-pill.printing {
      background: var(--blue-soft); border-color: rgba(59, 130, 246, 0.45); color: #93c5fd;
    }
    .filter-pill {
      padding: 5px 12px; border-radius: 999px; font-size: 11px; font-weight: 600;
      background: var(--surface); border: 1px solid var(--border); color: var(--muted);
      cursor: pointer; transition: all .14s;
    }
    .filter-pill:hover { color: var(--text); border-color: rgba(148, 163, 184, 0.35); }
    .filter-pill.active { background: var(--surface-2); border-color: rgba(148, 163, 184, 0.45); color: #fff; }

    /* Section Headings */
    .sec-title {
      font-size: 11px; font-weight: 700; letter-spacing: 0.06em; text-transform: uppercase;
      color: var(--subtle); margin: 4px 0 8px;
    }

    /* Active Printer Cards */
    .active-stack { display: flex; flex-direction: column; gap: 12px; }
    .offline-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); gap: 12px; }

    .p-card {
      background: var(--surface); border: 1px solid var(--border); border-radius: 16px;
      padding: 16px 18px; display: flex; flex-direction: column; gap: 12px;
    }
    .p-card.printing { border-color: var(--border-strong); box-shadow: 0 0 0 1px rgba(59, 130, 246, 0.12); }
    .p-card.paused { border-color: rgba(245, 158, 11, 0.45); }
    .p-card.error { border-color: rgba(244, 63, 94, 0.45); }
    .p-card.offline { opacity: 0.82; padding: 14px 16px; }

    .p-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
    .p-name { font-size: 16px; font-weight: 800; color: #f8fafc; }
    .p-sub { font-size: 12px; color: var(--muted); margin-top: 2px; }
    .p-badges { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .st-pill {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 4px 12px; border-radius: 999px; font-size: 11px; font-weight: 700;
      border: 1px solid var(--border); background: var(--surface-2); color: var(--muted);
    }
    .st-pill.printing { background: #2563eb; border-color: #3b82f6; color: #fff; }
    .st-pill.ready { background: var(--green-soft); border-color: rgba(52, 211, 153, 0.35); color: var(--green); }
    .st-pill.paused { background: var(--amber-soft); border-color: rgba(245, 158, 11, 0.35); color: var(--amber); }
    .st-pill.error { background: var(--red-soft); border-color: rgba(244, 63, 94, 0.35); color: var(--red); }
    .webui-link {
      display: inline-flex; align-items: center; gap: 4px;
      padding: 4px 10px; border-radius: 999px; font-size: 11px; font-weight: 600;
      border: 1px solid var(--border); background: var(--surface-2); color: var(--muted);
      text-decoration: none;
    }
    .webui-link:hover { color: #fff; border-color: rgba(148, 163, 184, 0.45); }

    /* Job Box */
    .job-box {
      padding: 12px 14px; border-radius: 12px;
      background: var(--surface-3); border: 1px solid var(--border);
      display: flex; flex-direction: column; gap: 8px;
    }
    .job-top { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
    .job-title-wrap { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; min-width: 0; }
    .job-name { font-size: 14px; font-weight: 800; color: #f8fafc; font-family: ui-monospace, monospace; word-break: break-all; }
    .job-order-pill {
      display: inline-flex; align-items: center; gap: 4px;
      padding: 2px 9px; border-radius: 999px; font-size: 11px; font-weight: 700;
      background: rgba(37, 99, 235, 0.22); border: 1px solid rgba(59, 130, 246, 0.5); color: #93c5fd;
    }
    .job-pct { font-size: 17px; font-weight: 800; font-family: ui-monospace, monospace; color: var(--cyan); }
    .prog-track { width: 100%; height: 7px; border-radius: 999px; background: rgba(148, 163, 184, 0.16); overflow: hidden; }
    .prog-fill { height: 100%; border-radius: 999px; background: linear-gradient(90deg, #3b82f6, #2dd4bf); transition: width .25s ease; }
    .job-times { font-size: 11px; color: var(--muted); }

    /* Temperatures Row */
    .sub-label { font-size: 11px; font-weight: 600; color: var(--subtle); margin-bottom: 6px; }
    .temp-row { display: flex; flex-wrap: wrap; gap: 8px; }
    .temp-box {
      flex: 1 1 130px; padding: 8px 11px; border-radius: 10px;
      background: var(--surface-3); border: 1px solid var(--border);
      font-size: 12px; font-weight: 600; font-family: ui-monospace, monospace; color: #e2e8f0;
    }
    .temp-box.active { border-color: rgba(59, 130, 246, 0.65); background: rgba(37, 99, 235, 0.12); color: #fff; }
    .temp-box-lbl { display: block; font-size: 10px; color: var(--subtle); font-family: ui-sans-serif, system-ui, sans-serif; margin-bottom: 2px; }

    /* Filaments Row */
    .fil-row { display: flex; flex-wrap: wrap; gap: 7px; }
    .fil-pill {
      display: inline-flex; align-items: center; gap: 6px;
      padding: 4px 10px; border-radius: 999px; font-size: 11px; font-weight: 600;
      background: var(--surface-3); border: 1px solid var(--border); color: #e2e8f0;
    }
    .fil-dot { width: 9px; height: 9px; border-radius: 999px; border: 1px solid rgba(255,255,255,0.28); flex-shrink: 0; }

    /* Card Footer */
    .p-foot {
      display: flex; align-items: center; justify-content: space-between; gap: 8px;
      padding-top: 8px; border-top: 1px solid rgba(148, 163, 184, 0.1);
      font-size: 11px; color: var(--subtle); font-family: ui-monospace, monospace;
    }
    .mon-ok { color: var(--green); font-family: ui-sans-serif, system-ui, sans-serif; font-weight: 600; }

    /* Einheitliches Outline-SVG-Icon-Set (14px-15px) */
    .ico {
      width: 14px; height: 14px; flex-shrink: 0; display: inline-block; vertical-align: -2px;
      stroke: currentColor; stroke-width: 1.85; fill: none; stroke-linecap: round; stroke-linejoin: round;
    }
    .ico-sm { width: 13px; height: 13px; }
    .ico-muted { color: var(--subtle); }
    .lbl-ico { display: inline-flex !important; align-items: center; gap: 6px; }
    .search-wrap { position: relative; flex: 1 1 auto; min-width: 0; }
    .search-wrap .search-ico {
      position: absolute; left: 10px; top: 50%; transform: translateY(-50%);
      color: var(--subtle); pointer-events: none;
    }
    .search-wrap .search-input { width: 100%; padding-left: 31px; }

    /* Orders Sub-Tab: 2-Spalten-Workspace */
    .orders-workspace {
      display: grid;
      grid-template-columns: minmax(320px, 43fr) minmax(440px, 57fr);
      gap: 16px;
      align-items: start;
    }
    @media (max-width: 920px) {
      .orders-workspace { grid-template-columns: 1fr; }
    }
    .orders-col-left {
      display: flex;
      flex-direction: column;
      gap: 12px;
      min-width: 0;
    }
    .orders-list-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 15px;
      padding: 12px 13px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .orders-toolbar { display: flex; flex-wrap: nowrap; align-items: center; justify-content: space-between; gap: 8px; }
    .search-input {
      flex: 1 1 auto; min-width: 0; padding: 7px 11px; border-radius: 10px;
      border: 1px solid var(--border); background: var(--surface-3); color: var(--text); font-size: 12px; outline: none;
    }
    .search-input:focus { border-color: var(--blue); }
    .orders-grid {
      display: flex;
      flex-direction: column;
      gap: 8px;
      max-height: 440px;
      overflow-y: auto;
      padding-right: 2px;
    }
    .o-card {
      background: var(--surface-3); border: 1px solid var(--border); border-radius: 12px;
      padding: 10px 12px; display: flex; flex-direction: column; gap: 6px;
      cursor: pointer; transition: border-color .14s ease, background .14s ease, box-shadow .14s ease;
    }
    .o-card:hover { border-color: rgba(148, 163, 184, 0.45); background: rgba(24, 34, 53, 0.9); }
    .o-card.active { border-color: rgba(59, 130, 246, 0.35); }
    .o-card.selected {
      border-color: #3b82f6;
      background: linear-gradient(180deg, rgba(37, 99, 235, 0.22), rgba(18, 26, 41, 0.96));
      box-shadow: 0 0 0 1px rgba(59, 130, 246, 0.45), 0 4px 16px rgba(37, 99, 235, 0.16);
    }
    .o-sel-badge {
      display: inline-flex; align-items: center; gap: 4px;
      padding: 2px 7px; border-radius: 999px; font-size: 10px; font-weight: 800;
      background: #2563eb; color: #fff;
    }
    .o-printer.match {
      border-color: rgba(52, 211, 153, 0.5); background: rgba(16, 185, 129, 0.16); color: #34d399;
    }

    /* Integrated Slicer / Project Header in Aufträge (linke Spalte oben) */
    .proj-hdr-card {
      background: var(--surface); border: 1px solid var(--border); border-radius: 15px;
      padding: 12px 13px; display: flex; flex-direction: column; gap: 9px;
    }
    .proj-hdr-top {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px;
    }
    .proj-hdr-title {
      font-size: 12.5px; font-weight: 800; color: #f8fafc; letter-spacing: 0.01em;
      display: inline-flex; align-items: center; gap: 7px;
    }
    .proj-hdr-actions { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
    .file-pick-btn {
      display: inline-flex; align-items: center; gap: 4px; padding: 4px 9px; border-radius: 8px;
      border: 1px solid var(--border); background: var(--surface-2); color: #cbd5e1;
      font-size: 11px; font-weight: 600; cursor: pointer;
    }
    .file-pick-btn:hover { border-color: #60a5fa; color: #fff; }
    .hdr-plates-list {
      display: flex; flex-direction: column; gap: 5px;
    }
    .hdr-plate-row {
      display: flex; align-items: center; justify-content: space-between; gap: 8px;
      padding: 7px 9px; border-radius: 9px; background: var(--surface-3); border: 1px solid var(--border);
    }
    .hdr-plate-left {
      display: flex; align-items: flex-start; gap: 8px; min-width: 0; flex: 1; cursor: pointer;
    }
    .hdr-plate-left input[type="checkbox"] { accent-color: #2563eb; cursor: pointer; margin: 2px 0 0 0; flex-shrink: 0; }
    .hdr-plate-info { display: flex; flex-direction: column; gap: 2px; min-width: 0; flex: 1; }
    .hdr-plate-fname {
      font-family: ui-monospace, Consolas, monospace; font-size: 11.5px; font-weight: 700; color: #f1f5f9;
      overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    }
    .hdr-plate-sub {
      font-size: 10.5px; color: var(--muted); font-family: ui-monospace, Consolas, monospace;
      overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    }
    .hdr-plate-rm {
      background: transparent; border: none; color: var(--subtle); cursor: pointer; font-size: 15px; line-height: 1; padding: 2px 5px; flex-shrink: 0;
    }
    .hdr-plate-rm:hover { color: var(--red); }
    .hdr-plates-empty {
      padding: 10px 12px; border-radius: 9px; background: rgba(245, 158, 11, 0.08); border: 1px solid rgba(251, 191, 36, 0.32);
      font-size: 11.5px; color: #fbbf24; display: flex; align-items: center; gap: 8px;
    }
    .hdr-proj-row {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px;
      padding-top: 7px; border-top: 1px solid rgba(148, 163, 184, 0.12); font-size: 11px;
    }
    .hdr-proj-chk {
      display: inline-flex; align-items: center; gap: 7px; cursor: pointer; color: #e2e8f0; font-weight: 600;
    }
    .hdr-proj-chk input[type="checkbox"] { accent-color: #2563eb; cursor: pointer; margin: 0; }
    .hdr-link-btn {
      background: transparent; border: none; color: #93c5fd; font-size: 11px; font-weight: 600;
      cursor: pointer; text-decoration: underline; padding: 0 3px;
    }

    /* Rechte Spalte: Konfiguration & Senden */
    .send-dock-card {
      background: var(--surface); border: 1px solid rgba(59, 130, 246, 0.35);
      border-radius: 15px; padding: 18px 20px; display: flex; flex-direction: column; gap: 18px;
      min-height: 550px;
    }
    .send-order-head {
      padding-bottom: 12px; border-bottom: 1px solid rgba(148, 163, 184, 0.14);
      display: flex; flex-direction: column; gap: 5px;
    }
    .send-order-title {
      font-size: 14px; font-weight: 800; color: #f8fafc;
      display: flex; align-items: center; gap: 8px;
    }
    .send-order-sub {
      font-size: 11.5px; color: var(--muted);
      display: flex; flex-wrap: wrap; align-items: center; gap: 10px;
    }
    .send-order-sub-item { display: inline-flex; align-items: center; gap: 4px; }
    .seg-control {
      display: grid; grid-template-columns: 1fr 1fr; gap: 5px;
      padding: 4px; border-radius: 11px; background: var(--surface-3); border: 1px solid var(--border);
    }
    .seg-btn {
      padding: 9px 12px; border-radius: 8px; border: 1px solid transparent;
      background: transparent; color: var(--muted); font-size: 12px; font-weight: 700;
      cursor: pointer; transition: all .14s ease; text-align: center;
      display: inline-flex; align-items: center; justify-content: center; gap: 7px;
    }
    .seg-btn:hover { color: #f1f5f9; }
    .seg-btn.active {
      background: #2563eb; color: #ffffff; border-color: rgba(147, 197, 253, 0.35);
      box-shadow: 0 2px 10px rgba(37, 99, 235, 0.32);
    }
    .plate-pos-list {
      display: flex; flex-direction: column; gap: 10px; margin-top: 6px;
      max-height: 224px; overflow-y: auto; overflow-x: hidden; padding: 12px;
      border-radius: 12px; background: rgba(15, 23, 42, 0.45);
      border: 1px solid rgba(71, 85, 105, 0.65);
    }
    .plate-alloc-group {
      display: flex; flex-direction: column; gap: 8px;
      min-width: 0;
    }
    .plate-alloc-group + .plate-alloc-group {
      padding-top: 10px; border-top: 1px solid rgba(148, 163, 184, 0.14);
    }
    .plate-alloc-head {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px;
    }
    .plate-alloc-title {
      font-size: 11px; font-weight: 800; color: #f1f5f9; font-family: ui-monospace, Consolas, monospace;
      overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 100%;
    }
    .plate-detected-bar {
      display: flex; flex-wrap: wrap; align-items: center; gap: 6px;
      font-size: 11px; color: #94a3b8;
    }
    .plate-detected-chip {
      display: inline-flex; align-items: center;
      padding: 2px 8px; border-radius: 6px; font-weight: 600; font-size: 11px;
      background: rgba(59, 130, 246, 0.16); color: #93c5fd;
    }
    .plate-match-chip {
      display: inline-flex; align-items: center; gap: 3px;
      padding: 1px 7px; border-radius: 999px; font-size: 10.5px; font-weight: 700;
      background: rgba(16, 185, 129, 0.16); border: 1px solid rgba(52, 211, 153, 0.35);
      color: #6ee7b7; flex-shrink: 0;
    }
    .plate-pos-row {
      display: flex; align-items: center; justify-content: space-between; gap: 12px;
      padding: 10px 12px; border-radius: 9px;
      background: rgba(30, 41, 59, 0.45);
      border: 1px solid rgba(71, 85, 105, 0.55);
      transition: border-color .14s ease, background .14s ease;
      min-width: 0;
    }
    .plate-pos-row.active {
      border-color: rgba(59, 130, 246, 0.65); background: rgba(37, 99, 235, 0.12);
    }
    .plate-pos-toggle {
      display: flex; align-items: center; gap: 10px; min-width: 0; flex: 1; cursor: pointer;
    }
    .plate-pos-chk,
    .send-field input[type="checkbox"].plate-pos-chk {
      width: 16px !important; min-width: 16px !important; max-width: 16px !important;
      height: 16px !important; min-height: 16px !important;
      padding: 0 !important; margin: 0 !important;
      flex: 0 0 16px !important;
      accent-color: #2563eb; cursor: pointer;
    }
    .plate-pos-info {
      display: flex; flex-direction: column; gap: 3px; min-width: 0; flex: 1;
    }
    .plate-pos-text {
      font-size: 13px; font-weight: 600; color: #f1f5f9; line-height: 1.25;
      overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    }
    .plate-pos-subrow {
      display: flex; flex-wrap: wrap; align-items: center; gap: 6px;
      min-width: 0;
    }
    .plate-pos-meta { font-size: 11px; color: #94a3b8; font-weight: 500; }
    .single-slice-hint {
      margin-top: 6px; font-size: 11px; color: #94a3b8;
      display: flex; align-items: center; gap: 6px; flex-wrap: wrap;
    }
    .single-slice-hint strong { color: #cbd5e1; font-weight: 600; }
    .single-slice-desc {
      font-size: 11px; color: #94a3b8; margin-bottom: 6px;
    }
    .qty-stepper {
      display: inline-flex; align-items: center; gap: 6px; flex-shrink: 0;
    }
    .qty-step-btn {
      width: 28px; height: 28px; border-radius: 7px; border: 1px solid var(--border);
      background: var(--surface-2); color: #e2e8f0; font-size: 14px; font-weight: 700;
      cursor: pointer; display: inline-flex; align-items: center; justify-content: center;
      padding: 0; flex-shrink: 0;
    }
    .qty-step-btn:hover { border-color: #60a5fa; color: #fff; }
    .qty-step-inp,
    .send-field input.qty-step-inp {
      width: 44px !important; min-width: 44px !important; max-width: 44px !important;
      height: 28px !important; padding: 2px 4px !important; text-align: center;
      font-weight: 700; font-size: 13px; font-family: ui-monospace, Consolas, monospace;
      border-radius: 7px; border: 1px solid var(--border);
      background: var(--surface-2); color: var(--text); outline: none;
    }
    .qty-step-inp:focus { border-color: var(--blue); }
    .adv-toggle-btn {
      display: flex; align-items: center; justify-content: space-between; width: 100%;
      padding: 9px 13px; border-radius: 10px; border: 1px solid var(--border);
      background: var(--surface-3); color: #cbd5e1; font-size: 12px; font-weight: 700;
      cursor: pointer; transition: border-color .14s ease, color .14s ease;
    }
    .adv-toggle-btn:hover { border-color: rgba(148, 163, 184, 0.45); color: #fff; }
    .adv-toggle-left { display: inline-flex; align-items: center; gap: 7px; }
    .adv-dot {
      display: inline-flex; align-items: center; gap: 5px; font-size: 10.5px; font-weight: 700; color: #60a5fa;
    }
    .adv-dot-bullet { width: 7px; height: 7px; border-radius: 999px; background: #3b82f6; }
    .adv-panel {
      display: flex; flex-direction: column; gap: 18px; padding: 18px 20px;
      border-radius: 12px; background: var(--surface-3); border: 1px solid var(--border);
    }
    .send-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); column-gap: 20px; row-gap: 16px; }
    @media (max-width: 640px) {
      .send-grid { grid-template-columns: 1fr; }
    }
    .send-field { min-width: 0; }
    .send-field label {
      display: inline-flex; align-items: center; gap: 6px;
      font-size: 11.5px; font-weight: 600; color: #cbd5e1; margin-bottom: 7px;
    }
    .send-field input:not([type="checkbox"]):not(.qty-step-inp), .send-field select {
      width: 100%; min-width: 0; height: 38px; padding: 8px 12px; border-radius: 9px;
      border: 1px solid var(--border); background: var(--surface-2); color: var(--text); font-size: 12px; outline: none;
    }
    .send-field input:not([type="checkbox"]):not(.qty-step-inp):focus, .send-field select:focus { border-color: var(--blue); }
    .send-field input:disabled { opacity: 0.55; }
    .send-bottom-dock {
      margin-top: auto; display: flex; flex-direction: column; gap: 10px; padding-top: 14px;
      border-top: 1px solid rgba(148, 163, 184, 0.14);
    }
    .send-footer {
      display: flex; flex-wrap: nowrap; align-items: center; justify-content: space-between; gap: 12px;
      min-width: 0;
    }
    .send-target-info {
      font-size: 12px; color: var(--muted);
      display: flex; align-items: flex-start; gap: 6px;
      min-width: 0; flex: 1;
    }
    .send-target-lines {
      display: flex; flex-direction: column; gap: 1px; min-width: 0; flex: 1;
    }
    .send-target-main {
      overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
      font-size: 12px; color: var(--muted);
    }
    .send-target-main strong { color: #f8fafc; font-weight: 600; }
    .send-target-sub {
      font-size: 11px; color: #94a3b8;
      overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    }
    .send-primary-btn {
      padding: 9px 18px; border-radius: 10px; border: 1px solid #3b82f6;
      background: #2563eb; color: #fff; font-size: 12.5px; font-weight: 700; cursor: pointer;
      display: inline-flex; align-items: center; gap: 6px; transition: background .14s;
      flex-shrink: 0; white-space: nowrap;
    }
    .send-primary-btn:hover:not(:disabled) { background: #1d4ed8; }
    .send-primary-btn:disabled { opacity: 0.45; cursor: not-allowed; }
    .o-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; }
    .o-num { font-family: ui-monospace, monospace; font-size: 11px; font-weight: 700; color: #93c5fd; }
    .o-title { font-size: 14px; font-weight: 700; color: #f8fafc; margin-top: 2px; }
    .o-meta { font-size: 11px; color: var(--muted); display: flex; flex-wrap: wrap; gap: 8px; }
    .o-printer {
      display: inline-flex; align-items: center; gap: 5px; width: fit-content;
      padding: 3px 9px; border-radius: 999px; font-size: 11px; font-weight: 700;
      border: 1px solid rgba(59, 130, 246, 0.35); background: rgba(59, 130, 246, 0.14); color: #93c5fd;
    }
    .o-printer.unassigned {
      border-color: var(--border); background: var(--surface-3); color: var(--muted); font-weight: 600;
    }

    /* Config Sub-Tab */
    .cfg-card {
      max-width: 560px; background: var(--surface); border: 1px solid var(--border);
      border-radius: 16px; padding: 18px 20px; display: flex; flex-direction: column; gap: 12px;
    }
    .cfg-head {
      display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
    }
    .cfg-pill {
      display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px; border-radius: 999px;
      font-size: 11px; font-weight: 700; border: 1px solid var(--border);
      background: var(--surface-3); color: var(--muted);
    }
    .cfg-pill.connected {
      background: var(--green-soft); border-color: rgba(52, 211, 153, 0.4); color: var(--green);
    }
    .cfg-field label { display: block; font-size: 11px; font-weight: 600; color: #cbd5e1; margin-bottom: 5px; }
    .cfg-field input, .cfg-field select {
      width: 100%; padding: 8px 11px; border-radius: 10px;
      border: 1px solid var(--border); background: var(--surface-3); color: var(--text); font-size: 12px; outline: none;
    }
    .cfg-field input:focus { border-color: var(--blue); }
    .cfg-actions { display: flex; flex-wrap: wrap; gap: 8px; padding-top: 4px; }
    .cfg-check-row {
      display: flex; align-items: flex-start; gap: 9px; padding: 8px 10px; border-radius: 10px;
      border: 1px solid var(--border); background: var(--surface-3); cursor: pointer;
    }
    .cfg-check-row:hover { border-color: rgba(148, 163, 184, 0.35); }
    .cfg-check-row input[type="checkbox"] { margin: 2px 0 0; accent-color: #2563eb; cursor: pointer; }
    .cfg-check-title { font-size: 12px; font-weight: 700; color: #e2e8f0; }
    .cfg-check-desc { font-size: 11px; color: var(--muted); margin-top: 2px; }
    .ctrl-btn:disabled { opacity: 0.55; cursor: not-allowed; }
    .ctrl-btn.danger {
      background: var(--red-soft); border-color: rgba(244, 63, 94, 0.45); color: var(--red);
    }
    .ctrl-btn.danger:hover:not(:disabled) { background: rgba(244, 63, 94, 0.24); }

    .banner {
      padding: 10px 14px; border-radius: 12px; font-size: 12px; font-weight: 600;
      border: 1px solid var(--border); background: var(--surface-2);
    }
    .banner.err { background: var(--red-soft); border-color: rgba(244, 63, 94, 0.4); color: var(--red); }
    .banner.ok { background: var(--green-soft); border-color: rgba(52, 211, 153, 0.4); color: var(--green); }
    .empty-box {
      padding: 36px 20px; text-align: center; border-radius: 16px;
      background: var(--surface); border: 1px dashed var(--border); color: var(--muted);
    }
    .hidden { display: none !important; }
  </style>
</head>
<body>
  <div class="app-layout">
    <!-- Fixed Left Sidebar -->
    <aside class="sidebar">
      <div class="sb-top">
        <div class="sb-brand">
          <div class="brand-logo">⚡</div>
          <div>
            <div class="brand-name">ForgeBase</div>
            <div class="brand-sub">OrcaSlicer Plugin</div>
          </div>
        </div>

        <nav class="sb-nav" role="tablist" aria-label="ForgeBase Bereiche">
          <button id="tabBtnOrders" type="button" class="nav-item active" data-tab="orders">
            <span class="nav-left">
              <svg class="nav-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="8" y="2" width="8" height="4" rx="1"/><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/><path d="M9 12h6M9 16h6"/></svg>
              <span>Aufträge</span>
            </span>
            <span id="badgeOrders" class="nav-badge">0</span>
          </button>

          <button id="tabBtnMonitor" type="button" class="nav-item" data-tab="monitor">
            <span class="nav-left">
              <svg class="nav-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="20" height="14" rx="2"/><path d="M8 21h8M12 17v4"/><path d="M6 11h3l2-3 2 5 2-2h3"/></svg>
              <span>Monitor</span>
            </span>
            <span id="badgeMonitor" class="nav-badge">0</span>
          </button>

          <button id="tabBtnConfig" type="button" class="nav-item" data-tab="config">
            <span class="nav-left">
              <svg class="nav-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>
              <span>Konfiguration</span>
            </span>
          </button>
        </nav>
      </div>

      <!-- Bottom Connection Card -->
      <div id="connCard" class="sb-conn disconnected">
        <div class="sb-conn-status">
          <span class="conn-dot"></span>
          <span id="connStatusText">Nicht verbunden</span>
        </div>
        <div id="connHostText" class="sb-conn-host">—</div>
      </div>
    </aside>

    <!-- Scrollable Main Content -->
    <main class="main-pane">
      <div class="main-inner">
        <div class="page-header">
          <h1 id="pageTitle" class="page-title">Aufträge</h1>

          <div class="controls-col">
            <div class="controls-row">
              <button id="monitorOnlyBtn" type="button" class="toggle-pill on hidden" title="Nur Drucker mit aktivem Überwachungsmonitor zeigen">
                <span class="toggle-knob"></span>
                <span>Nur Monitor</span>
              </button>
              <select id="autoRefreshSel" class="ctrl-select" title="Automatisches Aktualisieren">
                <option value="5">Auto: 5s</option>
                <option value="10" selected>Auto: 10s</option>
                <option value="30">Auto: 30s</option>
                <option value="0">Auto: Aus</option>
              </select>
              <button id="refreshBtn" type="button" class="ctrl-btn" title="Jetzt aktualisieren">↻</button>
            </div>
            <span id="standLbl" class="stand-lbl">Stand: --:--:--</span>
          </div>
        </div>

        <div id="globalError" class="banner err hidden"></div>

        <!-- SUB-TAB 1: AUFTRÄGE (2-SPALTEN-LAYOUT: LINKS QUELLE & AUFTRAG · RECHTS ZIEL, TEILE & SENDEN) -->
        <section id="panelOrders">
          <div class="orders-workspace">
            <!-- LINKE SPALTE: Erfasste Druckplatte(n) + Auftragsliste -->
            <div class="orders-col-left">
              <div class="proj-hdr-card">
                <div class="proj-hdr-top">
                  <span class="proj-hdr-title">
                    <svg class="ico ico-muted" viewBox="0 0 24 24"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>
                    <span id="hdrPlatesTitle">Erfasste Druckplatte(n)</span>
                  </span>
                  <div class="proj-hdr-actions">
                    <label class="file-pick-btn" title="G-Code oder .gcode.3mf manuell hinzufügen">
                      + G-Code wählen
                      <input id="hdrManualGcodeInput" type="file" accept=".gcode,.gco,.bgcode,.3mf" style="display:none;" />
                    </label>
                    <label class="file-pick-btn" title="Orca Projekt-.3mf manuell wählen">
                      Projekt-.3mf
                      <input id="hdrManualProjInput" type="file" accept=".3mf" style="display:none;" />
                    </label>
                    <button id="hdrClearPlatesBtn" type="button" class="hdr-link-btn hidden">Alle verwerfen</button>
                  </div>
                </div>

                <div id="hdrPlatesBox" class="hdr-plates-list">
                  <div id="hdrPlatesRows"></div>
                </div>

                <div class="hdr-proj-row">
                  <label class="hdr-proj-chk">
                    <input id="hdrIncludeProjChk" type="checkbox" checked />
                    <svg class="ico ico-muted" viewBox="0 0 24 24"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><polyline points="3.27 6.96 12 12.01 20.73 6.96"/><line x1="12" y1="22.08" x2="12" y2="12"/></svg>
                    <span>Projekt-.3mf mitsenden (Modell/CAD + Profil-Steckbrief)</span>
                  </label>
                  <div style="display:flex;align-items:center;gap:6px;">
                    <span id="hdrProjStatus" style="font-size:10.5px;color:var(--muted);">Prüfe Projekt-.3mf…</span>
                    <button id="hdrClearManualProjBtn" type="button" class="hdr-link-btn hidden">Zurücksetzen</button>
                  </div>
                </div>
              </div>

              <div class="orders-list-card">
                <div class="orders-toolbar">
                  <div class="search-wrap">
                    <svg class="ico search-ico" viewBox="0 0 24 24"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
                    <input id="orderSearch" type="text" class="search-input" placeholder="Auftrag suchen…" />
                  </div>
                  <div class="filter-group">
                    <button type="button" class="filter-pill active lbl-ico" data-ofilter="all" id="ofAll">
                      <svg class="ico ico-sm" viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="2"/><line x1="7" y1="9" x2="17" y2="9"/><line x1="7" y1="13" x2="17" y2="13"/><line x1="7" y1="17" x2="13" y2="17"/></svg>
                      <span>Alle</span>
                    </button>
                    <button type="button" class="filter-pill lbl-ico" data-ofilter="active" id="ofActive">
                      <svg class="ico ico-sm" viewBox="0 0 24 24"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>
                      <span>Aktiv</span>
                    </button>
                    <button type="button" class="filter-pill lbl-ico" data-ofilter="open" id="ofOpen">
                      <svg class="ico ico-sm" viewBox="0 0 24 24"><path d="M5 22h14"/><path d="M5 2h14"/><path d="M17 22v-4.172a2 2 0 0 0-.586-1.414L12 12l-4.414 4.414A2 2 0 0 0 7 17.828V22"/><path d="M7 2v4.172a2 2 0 0 0 .586 1.414L12 12l4.414-4.414A2 2 0 0 0 17 6.172V2"/></svg>
                      <span>Offen</span>
                    </button>
                  </div>
                </div>
                <div id="ordersContent"></div>
              </div>
            </div>

            <!-- RECHTE SPALTE: Ziel, Teile-Zuordnung, Erweiterte Optionen & Senden -->
            <div id="sendDockCard" class="send-dock-card">
              <div class="send-order-head">
                <div class="send-order-title">
                  <svg class="ico ico-muted" viewBox="0 0 24 24"><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/><rect x="8" y="2" width="8" height="4" rx="1" ry="1"/></svg>
                  <span id="inlineOrderHeaderTitle">Bitte links einen Auftrag auswählen</span>
                </div>
                <div id="inlineOrderHeaderSub" class="send-order-sub">Wähle einen Auftrag aus der Liste, um Ziel &amp; Teile-Zuordnung zu konfigurieren.</div>
              </div>

              <!-- Ziel-Umschalter (Segmented Control) -->
              <div class="send-field">
                <label>Ziel in ForgeBase</label>
                <input id="inlineUploadTargetSelect" type="hidden" value="single_slices" />
                <div class="seg-control" role="group" aria-label="Ziel in ForgeBase">
                  <button id="segTargetSingle" type="button" class="seg-btn active" data-upload-target="single_slices">
                    <svg class="ico" viewBox="0 0 24 24"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/></svg>
                    <span>Einzel-Slices (Kalkulation)</span>
                  </button>
                  <button id="segTargetPlates" type="button" class="seg-btn" data-upload-target="production_plates">
                    <svg class="ico" viewBox="0 0 24 24"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></svg>
                    <span>Fertigungsplatten (Druck)</span>
                  </button>
                </div>
              </div>

              <div id="inlineTargetOverrideHint" class="banner hidden"></div>

              <!-- Ziel: Einzel-Slices -> sauberes Dropdown (1-Einheit-Kalkulation) -->
              <div id="inlinePosFieldWrap" class="send-field">
                <label for="inlinePosSelect">
                  <svg class="ico ico-muted" viewBox="0 0 24 24"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/></svg>
                  <span>Position im Auftrag</span>
                </label>
                <div class="single-slice-desc">Einzel-Slices erfassen immer exakt 1 Einheit für die Kalkulation.</div>
                <select id="inlinePosSelect"></select>
                <div id="inlineSingleSliceDetectedHint" class="single-slice-hint hidden"></div>
              </div>

              <!-- Ziel: Fertigungsplatten -> Mehrfach-Auswahl & Mengen-Stepper -->
              <div id="inlinePlatePosWrap" class="send-field hidden">
                <label>
                  <svg class="ico ico-muted" viewBox="0 0 24 24"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></svg>
                  <span id="inlinePlatePosHeading">Positionen &amp; Stückzahl auf dieser Platte</span>
                </label>
                <div class="single-slice-desc">Wähle alle Positionen und die jeweilige Stückzahl auf dieser Druckplatte.</div>
                <div id="inlinePlatePosRows" class="plate-pos-list"></div>
              </div>

              <!-- Ausklappbare Erweiterte Optionen (standardmäßig zugeklappt) -->
              <div>
                <button id="inlineAdvToggleBtn" type="button" class="adv-toggle-btn" aria-expanded="false">
                  <span class="adv-toggle-left">
                    <span id="inlineAdvChevron">▸</span>
                    <svg class="ico ico-muted" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>
                    <span>Erweiterte Optionen (Dateiname, Ordner, Notizen, Revision)</span>
                  </span>
                  <span id="inlineAdvActiveDot" class="adv-dot hidden">
                    <span class="adv-dot-bullet"></span>
                    <span id="inlineAdvActiveText">Aktiv</span>
                  </span>
                </button>
                <div id="inlineAdvPanel" class="adv-panel hidden" style="margin-top:10px;">
                  <div id="inlineSingleRow" class="send-grid">
                    <div class="send-field">
                      <label for="inlineFilenameInput">
                        <svg class="ico ico-sm ico-muted" viewBox="0 0 24 24"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/></svg>
                        <span>Dateiname</span>
                      </label>
                      <input id="inlineFilenameInput" type="text" placeholder="druckjob.gcode" />
                    </div>
                    <div id="inlineReplaceWrap" class="send-field">
                      <label for="inlineReplaceSelect">
                        <svg class="ico ico-sm ico-muted" viewBox="0 0 24 24"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
                        <span>Bestehende Datei ersetzen (optional · Rev. +1)</span>
                      </label>
                      <select id="inlineReplaceSelect"></select>
                    </div>
                  </div>
                  <div class="send-grid">
                    <div class="send-field">
                      <label for="inlineFolderSelect">
                        <svg class="ico ico-sm ico-muted" viewBox="0 0 24 24"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>
                        <span>Ziel-Ordner (Modell / CAD Daten)</span>
                      </label>
                      <select id="inlineFolderSelect"></select>
                    </div>
                    <div class="send-field">
                      <label for="inlineNoteInput">
                        <svg class="ico ico-sm ico-muted" viewBox="0 0 24 24"><path d="M17 3a2.828 2.828 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5L17 3z"/></svg>
                        <span>Notiz / Revision (optional)</span>
                      </label>
                      <input id="inlineNoteInput" type="text" placeholder="z. B. Platte 1, 0.2mm PLA…" />
                    </div>
                  </div>
                  <div id="inlineNewFolderWrap" class="send-field hidden">
                    <label for="inlineNewFolderInput">
                      <svg class="ico ico-sm ico-muted" viewBox="0 0 24 24"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/><line x1="12" y1="11" x2="12" y2="17"/><line x1="9" y1="14" x2="15" y2="14"/></svg>
                      <span>Neuer Modell-Ordner (wird direkt angelegt)</span>
                    </label>
                    <input id="inlineNewFolderInput" type="text" placeholder="z. B. Raumschiff, Elinea, Baugruppe A…" />
                  </div>
                </div>
              </div>

              <!-- Fixierter Footer am unteren Rand der rechten Spalte -->
              <div class="send-bottom-dock">
                <div id="inlineSendBanner" class="banner hidden"></div>
                <div class="send-footer">
                  <div id="inlineTargetInfo" class="send-target-info">Klicke links einen Auftrag an, um ihn auszuwählen.</div>
                  <button id="inlineSendBtn" type="button" class="send-primary-btn" disabled>
                    <svg class="ico" viewBox="0 0 24 24"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>
                    <span id="inlineSendBtnLabel">An diesen Auftrag senden</span>
                  </button>
                </div>
              </div>
            </div>
          </div>
        </section>

        <!-- SUB-TAB 2: MONITOR -->
        <section id="panelMonitor" class="hidden">
          <div class="kpi-bar" style="margin-bottom: 12px;">
            <div class="kpi-group">
              <span id="kpiTotal" class="kpi-pill">FDM-Drucker: 0 / 0</span>
              <span id="kpiOnline" class="kpi-pill">Online: 0</span>
              <span id="kpiPrinting" class="kpi-pill">● Druckt: 0</span>
            </div>
            <div class="filter-group">
              <button type="button" class="filter-pill active" data-mfilter="all" id="mfAll">Alle (0)</button>
              <button type="button" class="filter-pill" data-mfilter="active" id="mfActive">Aktiv (0)</button>
              <button type="button" class="filter-pill" data-mfilter="offline" id="mfOffline">Offline (0)</button>
            </div>
          </div>

          <div id="monitorContent"></div>
        </section>

        <!-- SUB-TAB 3: KONFIGURATION -->
        <section id="panelConfig" class="hidden">
          <form id="cfgForm" class="cfg-card">
            <div class="cfg-head">
              <div style="font-size:15px;font-weight:800;">ForgeBase Verbindung &amp; Login</div>
              <span id="cfgStatusPill" class="cfg-pill">Nicht verbunden</span>
            </div>
            <div style="font-size:12px;color:var(--muted);">
              Das Passwort wird nur einmalig zum Abrufen eines sicheren Login-Tokens verwendet und nicht gespeichert.
              Zum Wechseln der Installation oder des Benutzers einfach URL/Benutzername anpassen, Passwort eingeben und verbinden.
            </div>
            <div id="cfgNotice" class="banner ok hidden"></div>
            <div id="cfgError" class="banner err hidden"></div>
            <div class="cfg-field">
              <label for="cfgUrl">ForgeBase Server-URL</label>
              <input id="cfgUrl" type="text" placeholder="http://192.168.178.5:90" autocomplete="off" />
            </div>
            <div class="cfg-field">
              <label for="cfgUser">Benutzername</label>
              <input id="cfgUser" type="text" placeholder="admin" autocomplete="username" />
            </div>
            <div class="cfg-field">
              <label id="cfgPassLabel" for="cfgPass">Passwort (bei bestehendem Login optional)</label>
              <input id="cfgPass" type="password" placeholder="••••••••" autocomplete="current-password" />
            </div>
            <div class="cfg-actions">
              <button id="cfgSaveBtn" type="submit" class="ctrl-btn primary">Anmelden &amp; Speichern</button>
              <button id="cfgLogoutBtn" type="button" class="ctrl-btn danger hidden">Abmelden</button>
            </div>
          </form>

          <div class="cfg-card" style="margin-top: 14px;">
            <div class="cfg-head">
              <div style="font-size:15px;font-weight:800;">Nach dem Slicen (Auftragsübergabe)</div>
            </div>
            <div style="font-size:12px;color:var(--muted);">
              Geslicete Platten landen automatisch oben im Header unter <strong>Aufträge</strong> – dort einfach einen Auftrag anklicken und unten auf <strong>„An diesen Auftrag senden“</strong> klicken.
            </div>
            <div class="cfg-field">
              <label for="cfgHandoffMode">Zusätzlicher Hinweis nach dem Slicen</label>
              <select id="cfgHandoffMode">
                <option value="notify_only">Dezenter 3D-Hinweis unten rechts (Empfohlen)</option>
                <option value="off">Aus (komplett still · direkt über den ForgeBase-Tab senden)</option>
                <option value="auto_popup">Separates Übergabefenster automatisch öffnen (alt)</option>
              </select>
            </div>
          </div>
        </section>
      </div>
    </main>
  </div>

  <script>
    const PAGE_TITLES = {
      monitor: "FDM-Monitor",
      orders: "Aufträge",
      config: "Konfiguration"
    };
    let activeTab = "orders";
    let monitorFilter = "all";
    let orderFilter = "all";
    let selectedOrderId = null;
    let inlineUploadBusy = false;
    let capturedPlates = [];
    let selectedPlateKeys = new Set();
    let knownPlateKeys = new Set();
    let lastSelectedOrderRendered = null;
    let inlinePlateAllocState = {}; // { [orderId]: { [plateKey]: { [posId]: qty } } }
    let inlineUserEditedAllocs = new Set(); // `${orderId}::${plateKey}`
    let state = {
      logged_in: false,
      config: { server_url: "", username: "", monitor_only: true, auto_refresh_sec: 10, handoff_mode: "notify_only" },
      devices: [],
      orders: [],
      captured: null,
      captured_file: null,
      captured_plates: [],
      project_summary: null,
      updated_at: "",
      error: "",
      busy: false
    };
    let autoTimer = null;
    let lastAutoKey = "";
    let settingsBusy = false;
    let cfgDirty = false;
    let cfgInitialized = false;

    const $ = (id) => document.getElementById(id);
    const el = (tag, cls, text) => {
      const n = document.createElement(tag);
      if (cls) n.className = cls;
      if (text !== undefined && text !== null) n.textContent = String(text);
      return n;
    };

    function shortHost(rawUrl) {
      try { return new URL(rawUrl).host; } catch { return String(rawUrl || "").replace(/^https?:\/\//i, ""); }
    }

    function normalizeUrlLoose(raw) {
      let s = String(raw || "").trim();
      if (!s) return "";
      if (!/^https?:\/\//i.test(s)) s = "http://" + s;
      return s.replace(/\/+$/, "").replace(/\/api$/i, "").toLowerCase();
    }

    function isConfigSwitching() {
      if (!state.logged_in) return false;
      const curUrl = normalizeUrlLoose(state.config.server_url || "");
      const typedUrl = normalizeUrlLoose($("cfgUrl").value || "");
      const curUser = String(state.config.username || "").trim().toLowerCase();
      const typedUser = String($("cfgUser").value || "").trim().toLowerCase();
      return (typedUrl && typedUrl !== curUrl) || (typedUser && typedUser !== curUser);
    }

    function syncConfigUi(opts) {
      const forceInputs = Boolean(opts && opts.forceInputs);
      const urlEl = $("cfgUrl");
      const userEl = $("cfgUser");
      if (forceInputs || (!cfgDirty && !cfgInitialized)) {
        if (!urlEl.matches(":focus")) urlEl.value = state.config.server_url || "";
        if (!userEl.matches(":focus")) userEl.value = state.config.username || "";
        if (state.config.server_url || state.config.username || forceInputs) cfgInitialized = true;
      } else if (!cfgDirty) {
        if (!urlEl.matches(":focus")) urlEl.value = state.config.server_url || "";
        if (!userEl.matches(":focus")) userEl.value = state.config.username || "";
      }

      const pill = $("cfgStatusPill");
      pill.classList.toggle("connected", state.logged_in);
      pill.textContent = state.logged_in
        ? `Verbunden: ${state.config.username || "Benutzer"} @ ${shortHost(state.config.server_url)}`
        : "Nicht verbunden";

      const switching = isConfigSwitching();
      $("cfgPassLabel").textContent = !state.logged_in
        ? "Passwort"
        : (switching
            ? "Passwort (für Installations-/Benutzerwechsel erforderlich)"
            : "Passwort (bei bestehendem Login optional)");

      const saveBtn = $("cfgSaveBtn");
      saveBtn.disabled = settingsBusy;
      saveBtn.textContent = settingsBusy
        ? "Verbinde…"
        : (switching ? "Wechseln & Anmelden" : "Anmelden & Speichern");

      const logoutBtn = $("cfgLogoutBtn");
      logoutBtn.classList.toggle("hidden", !state.logged_in);

      if ($("cfgHandoffMode")) $("cfgHandoffMode").value = state.config.handoff_mode || "notify_only";
    }

    function switchTab(next) {
      activeTab = next;
      $("pageTitle").textContent = PAGE_TITLES[next] || "ForgeBase";
      $("monitorOnlyBtn").classList.toggle("hidden", next !== "monitor");
      ["monitor", "orders", "config"].forEach((t) => {
        const cap = t[0].toUpperCase() + t.slice(1);
        $("panel" + cap).classList.toggle("hidden", t !== next);
        $("tabBtn" + cap).classList.toggle("active", t === next);
      });
      if (next === "orders" && state.logged_in && window.orca) {
        orca.postMessage({ type: "refresh_orders" });
      }
      if (next === "config") {
        syncConfigUi({ forceInputs: !cfgDirty });
      }
    }

    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    document.querySelectorAll("[data-mfilter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        monitorFilter = btn.dataset.mfilter;
        document.querySelectorAll("[data-mfilter]").forEach((b) => b.classList.toggle("active", b === btn));
        renderMonitor();
      });
    });

    document.querySelectorAll("[data-ofilter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        orderFilter = btn.dataset.ofilter;
        document.querySelectorAll("[data-ofilter]").forEach((b) => b.classList.toggle("active", b === btn));
        renderOrders();
      });
    });

    $("orderSearch").addEventListener("input", renderOrders);

    $("monitorOnlyBtn").addEventListener("click", () => {
      const next = !state.config.monitor_only;
      state.config.monitor_only = next;
      $("monitorOnlyBtn").classList.toggle("on", next);
      if (window.orca) {
        orca.postMessage({ type: "save_prefs", monitor_only: next, auto_refresh_sec: Number($("autoRefreshSel").value || 0) });
      }
      renderMonitor();
    });

    $("autoRefreshSel").addEventListener("change", () => {
      const sec = Number($("autoRefreshSel").value || 0);
      state.config.auto_refresh_sec = sec;
      if (window.orca) {
        orca.postMessage({ type: "save_prefs", monitor_only: Boolean(state.config.monitor_only), auto_refresh_sec: sec });
      }
      scheduleAutoRefresh();
    });

    $("refreshBtn").addEventListener("click", () => {
      if (!window.orca) return;
      orca.postMessage({ type: activeTab === "orders" ? "refresh_orders" : "refresh" });
    });

    function fmtBytes(bytes) {
      const b = Number(bytes || 0);
      if (b < 1024) return b + " B";
      if (b < 1024 * 1024) return (b / 1024).toFixed(1) + " KB";
      return (b / (1024 * 1024)).toFixed(2) + " MB";
    }

    function getSelectedPlatesInline() {
      if (!Array.isArray(capturedPlates) || capturedPlates.length === 0) return [];
      return capturedPlates.filter((p) => selectedPlateKeys.has(p.plate_key));
    }

    function getCurrentPrinterModel() {
      if (state.captured && state.captured.printer_model) return String(state.captured.printer_model).trim();
      if (state.captured_file && state.captured_file.meta && state.captured_file.meta.printer_model) {
        return String(state.captured_file.meta.printer_model).trim();
      }
      return "";
    }

    function matchesSlicedPrinterInline(printers) {
      const model = getCurrentPrinterModel().toLowerCase();
      if (!model || !Array.isArray(printers) || printers.length === 0) return false;
      return printers.some((p) => {
        const pn = String(p || "").trim().toLowerCase();
        return pn && (pn === model || pn.includes(model) || model.includes(pn));
      });
    }

    function syncInlineFolderUi() {
      const wantProj = Boolean($("hdrIncludeProjChk") && $("hdrIncludeProjChk").checked);
      const isNew = $("inlineFolderSelect") && $("inlineFolderSelect").value === "__new__";
      if ($("inlineFolderSelect")) $("inlineFolderSelect").disabled = !wantProj;
      if ($("inlineNewFolderWrap")) $("inlineNewFolderWrap").classList.toggle("hidden", !wantProj || !isNew);
    }

    const SVG_PATHS = {
      warn: '<path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/>',
      user: '<path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>',
      pin: '<path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"/><circle cx="12" cy="10" r="3"/>',
      printer: '<polyline points="6 9 6 2 18 2 18 9"/><path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"/><rect x="6" y="14" width="12" height="8"/>',
      clock: '<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>',
      scale: '<path d="M12 3v18"/><path d="M5 7h14"/><path d="M5 7l-2 6h4l-2-6z"/><path d="M19 7l-2 6h4l-2-6z"/>',
      calendar: '<rect x="3" y="4" width="18" height="18" rx="2" ry="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/>',
      layers: '<polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/>',
      hourglass: '<path d="M5 22h14"/><path d="M5 2h14"/><path d="M17 22v-4.172a2 2 0 0 0-.586-1.414L12 12l-4.414 4.414A2 2 0 0 0 7 17.828V22"/><path d="M7 2v4.172a2 2 0 0 0 .586 1.414L12 12l4.414-4.414A2 2 0 0 0 17 6.172V2"/>',
      wrench: '<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/>',
      check: '<polyline points="20 6 9 17 4 12"/>',
      checkCircle: '<path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/>',
      pkg: '<path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><polyline points="3.27 6.96 12 12.01 20.73 6.96"/><line x1="12" y1="22.08" x2="12" y2="12"/>'
    };
    function svgIco(name, cls) {
      return `<svg class="ico ${cls || ""}" viewBox="0 0 24 24">${SVG_PATHS[name] || ""}</svg>`;
    }

    function syncInlineAdvIndicator() {
      const dot = $("inlineAdvActiveDot");
      const txt = $("inlineAdvActiveText");
      if (!dot) return;
      const repVal = $("inlineReplaceSelect") ? ($("inlineReplaceSelect").value || "") : "";
      const fldVal = $("inlineFolderSelect") ? ($("inlineFolderSelect").value || "") : "";
      const noteVal = $("inlineNoteInput") ? ($("inlineNoteInput").value || "").trim() : "";
      const activeParts = [];
      if (repVal) activeParts.push("Ersetzen");
      if (fldVal) activeParts.push("Ordner");
      if (noteVal) activeParts.push("Notiz");
      if (activeParts.length > 0) {
        if (txt) txt.textContent = activeParts.join(" · ");
        dot.classList.remove("hidden");
      } else {
        dot.classList.add("hidden");
      }
    }

    function populateInlineReplaceSelect(order, targetMode) {
      const repSel = $("inlineReplaceSelect");
      if (!repSel) return;
      const isPlates = targetMode === "production_plates";
      repSel.innerHTML = "";
      const optNewFile = document.createElement("option");
      optNewFile.value = "";
      optNewFile.textContent = isPlates
        ? "— Als neue Fertigungsplatte anlegen (Rev. 1) —"
        : "— Als neuen Einzel-Slice anlegen (Rev. 1) —";
      repSel.appendChild(optNewFile);

      const list = order
        ? (isPlates
            ? (Array.isArray(order.production_plate_files) ? order.production_plate_files : [])
            : (Array.isArray(order.manufacturing_files) ? order.manufacturing_files : []))
        : [];
      list.forEach((mf) => {
        const opt = document.createElement("option");
        opt.value = String(mf.id);
        const rev = Number(mf.revision || 1);
        opt.textContent = `↻ ${mf.original_name} (Rev. ${rev} → ${rev + 1})`;
        repSel.appendChild(opt);
      });
      repSel.value = "";
      syncInlineAdvIndicator();
    }

    function setInlineUploadTarget(nextTarget, orderOverride) {
      const normalized = nextTarget === "production_plates" ? "production_plates" : "single_slices";
      if ($("inlineUploadTargetSelect")) $("inlineUploadTargetSelect").value = normalized;
      if ($("segTargetSingle")) $("segTargetSingle").classList.toggle("active", normalized === "single_slices");
      if ($("segTargetPlates")) $("segTargetPlates").classList.toggle("active", normalized === "production_plates");
      const order = orderOverride !== undefined
        ? orderOverride
        : ((state.orders || []).find((o) => o.id === selectedOrderId) || null);
      populateInlineReplaceSelect(order, normalized);
      syncInlineTargetHint();
      syncInlineSendBar();
    }

    function syncInlineSendBar() {
      const chosen = getSelectedPlatesInline();
      const multi = chosen.length > 1;
      const single = chosen.length === 1 ? chosen[0] : null;
      const order = (state.orders || []).find((o) => o.id === selectedOrderId) || null;
      const targetVal = $("inlineUploadTargetSelect") ? ($("inlineUploadTargetSelect").value || "single_slices") : "single_slices";

      // Header der rechten Spalte
      const hdrTitle = $("inlineOrderHeaderTitle");
      const hdrSub = $("inlineOrderHeaderSub");
      if (hdrTitle && hdrSub) {
        if (!order) {
          hdrTitle.textContent = "Bitte links einen Auftrag auswählen";
          hdrSub.textContent = "Wähle einen Auftrag aus der Liste, um Ziel & Teile-Zuordnung zu konfigurieren.";
        } else {
          hdrTitle.textContent = `Gewählter Auftrag: ${order.order_number} — ${order.title}`;
          const subHtml = [];
          if (order.customer_name) subHtml.push(`<span class="send-order-sub-item">${svgIco("user", "ico-sm ico-muted")}Kunde: ${order.customer_name}</span>`);
          if (order.positions_count) subHtml.push(`<span class="send-order-sub-item">${svgIco("pin", "ico-sm ico-muted")}${order.positions_count} Pos.</span>`);
          subHtml.push(`<span class="send-order-sub-item">${svgIco("printer", "ico-sm ico-muted")}Drucker: ${order.device_name || "Nicht geplant"}</span>`);
          hdrSub.innerHTML = subHtml.join("");
        }
      }

      if ($("inlineFilenameInput")) {
        $("inlineFilenameInput").disabled = multi;
        if (single && !$("inlineFilenameInput").matches(":focus") && !$("inlineFilenameInput").value) {
          $("inlineFilenameInput").value = single.filename || "";
        } else if (!single) {
          $("inlineFilenameInput").value = "";
        }
      }
      if ($("inlineReplaceWrap")) {
        $("inlineReplaceWrap").classList.toggle("hidden", multi);
      }

      const targetInfo = $("inlineTargetInfo");
      if (targetInfo) {
        if (!state.logged_in) {
          targetInfo.innerHTML = `${svgIco("warn", "ico-sm")}<div class="send-target-lines"><div class="send-target-main">Bitte zuerst unter Konfiguration bei ForgeBase anmelden.</div></div>`;
        } else if (!order) {
          targetInfo.innerHTML = `${svgIco("warn", "ico-sm")}<div class="send-target-lines"><div class="send-target-main">Klicke links einen Auftrag an, um ihn auszuwählen.</div></div>`;
        } else if (chosen.length === 0) {
          targetInfo.innerHTML = `${svgIco("warn", "ico-sm")}<div class="send-target-lines"><div class="send-target-main">Bitte zuerst in Orca slicen oder links + G-Code wählen.</div></div>`;
        } else {
          const plateTxt = chosen.length > 1 ? `${chosen.length} Platten` : (single.filename || "1 Platte");
          const fn = $("inlineFilenameInput") ? String($("inlineFilenameInput").value || "").trim().toLowerCase() : "";
          const isPlatesMode = targetVal === "production_plates" || fn.startsWith("platte_") || fn.startsWith("end_");
          let subLine = "";
          if (isPlatesMode) {
            const allocMap = collectInlinePlateAllocationsMap();
            let totalParts = 0;
            const posIdSet = new Set();
            Object.values(allocMap).forEach((arr) => {
              (arr || []).forEach((a) => {
                totalParts += Math.max(0, Number(a.quantity) || 0);
                if (a.position_id) posIdSet.add(String(a.position_id));
              });
            });
            if (totalParts > 0) {
              const posTxt = posIdSet.size > 0
                ? ` (${posIdSet.size} ${posIdSet.size === 1 ? "Position" : "Positionen"})`
                : "";
              subLine = `${totalParts} ${totalParts === 1 ? "Teil" : "Teile"}${posTxt} zugeordnet`;
            }
          } else {
            const posSelEl = $("inlinePosSelect");
            if (posSelEl && posSelEl.value) {
              subLine = "1 Einheit · Position ausgewählt";
            }
          }
          targetInfo.innerHTML = `${svgIco("checkCircle", "ico-sm")}<div class="send-target-lines"><div class="send-target-main">Bereit: <strong>${plateTxt}</strong></div>${subLine ? `<div class="send-target-sub">${subLine}</div>` : ""}</div>`;
        }
      }

      const sendBtn = $("inlineSendBtn");
      const sendBtnLbl = $("inlineSendBtnLabel");
      if (sendBtn) {
        if (inlineUploadBusy) {
          sendBtn.disabled = true;
          if (sendBtnLbl) sendBtnLbl.textContent = "Exportiere & sende…";
        } else {
          sendBtn.disabled = !state.logged_in || !order || chosen.length === 0;
          if (sendBtnLbl) {
            sendBtnLbl.textContent = chosen.length > 1
              ? `${chosen.length} Platten an diesen Auftrag senden`
              : "An diesen Auftrag senden";
          }
        }
      }
      syncInlineFolderUi();
      syncInlineAdvIndicator();
    }

    function populateInlineOrderOptions(order, forceReset) {
      const orderKey = order ? String(order.id) : "";
      if (!forceReset && orderKey === lastSelectedOrderRendered) {
        syncInlineSendBar();
        return;
      }
      lastSelectedOrderRendered = orderKey;

      const posSel = $("inlinePosSelect");
      if (posSel) {
        posSel.innerHTML = "";
        const optNone = document.createElement("option");
        optNone.value = "";
        optNone.textContent = "— Ohne bestimmte Position —";
        posSel.appendChild(optNone);
        if (order && Array.isArray(order.positions)) {
          order.positions.forEach((p, idx) => {
            const opt = document.createElement("option");
            opt.value = String(p.id || "");
            const num = "Pos. " + String(idx + 1).padStart(2, "0");
            const posTitle = String((p && p.title) || "").trim() || "3D-Druck";
            opt.textContent = `${num} · ${posTitle}`;
            posSel.appendChild(opt);
          });
        }
        posSel.value = "";
      }
      syncInlineSingleSliceDetectedHint(order, true);

      const fldSel = $("inlineFolderSelect");
      if (fldSel) {
        fldSel.innerHTML = "";
        const optRoot = document.createElement("option");
        optRoot.value = "";
        optRoot.textContent = "— Allgemein / Unzugeordnet —";
        fldSel.appendChild(optRoot);
        const folders = (order && Array.isArray(order.model_folders)) ? order.model_folders : [];
        folders.forEach((fld) => {
          const opt = document.createElement("option");
          opt.value = String(fld.id);
          opt.textContent = `📁 ${fld.name || ("Ordner #" + fld.id)}`;
          fldSel.appendChild(opt);
        });
        const optNew = document.createElement("option");
        optNew.value = "__new__";
        optNew.textContent = "+ Neuen Modell-Ordner anlegen…";
        fldSel.appendChild(optNew);
        fldSel.value = "";
      }

      const defaultTarget =
        order && order.orca_upload_target === "production_plates"
          ? "production_plates"
          : "single_slices";
      renderInlinePlatePositions(order);
      setInlineUploadTarget(defaultTarget, order);
    }

    function normalizeMatchStr(raw) {
      return String(raw || "")
        .toLowerCase()
        .replace(/\.(stl|3mf|obj|gcode|gco|bgcode|step|stp)$/gi, "")
        .replace(/[^a-z0-9äöüß]+/gi, " ")
        .trim();
    }

    function computeAutoDetectedPlateAllocs(order, plate) {
      const allPos = (order && Array.isArray(order.positions)) ? order.positions : [];
      const detected = (plate && Array.isArray(plate.detected_objects)) ? plate.detected_objects : [];
      const qtyByPos = {};
      const matchHintByPos = {};
      if (allPos.length === 0 || detected.length === 0) {
        return { qtyByPos, matchHintByPos };
      }
      const prodPositions = allPos.filter((p) => {
        const t = String(p && p.type || "").toLowerCase();
        const ck = String(p && p.category_key || "").toLowerCase();
        return t === "production" || ck === "print_3d" || (!t && !ck);
      });
      const candidatePositions = prodPositions.length > 0 ? prodPositions : allPos;

      detected.forEach((obj) => {
        const objName = String(obj && obj.name || "").trim();
        const objCount = Math.max(1, Math.round(Number(obj && obj.count) || 1));
        const objNorm = normalizeMatchStr(objName);
        if (!objNorm) return;
        const objTokens = objNorm.split(" ").filter((t) => t.length >= 2);

        let bestPos = null;
        let bestScore = 0;
        candidatePositions.forEach((pos) => {
          const posNorm = normalizeMatchStr(pos && pos.title || "");
          if (!posNorm) return;
          let score = 0;
          if (posNorm === objNorm) score = 100;
          else if (posNorm.includes(objNorm) || objNorm.includes(posNorm)) score = 70;
          else if (objTokens.length > 0) {
            const posTokens = posNorm.split(" ").filter((t) => t.length >= 2);
            const overlap = objTokens.filter((t) => posTokens.some((pt) => pt.includes(t) || t.includes(pt))).length;
            if (overlap > 0) score = Math.round((overlap / Math.max(objTokens.length, posTokens.length)) * 55);
          }
          if (score > bestScore) {
            bestScore = score;
            bestPos = pos;
          }
        });

        // Fallback: Wenn nur 1 Fertigungsposition im Auftrag existiert, erkannte Objekte direkt vorselektieren
        if (!bestPos && candidatePositions.length === 1) {
          bestPos = candidatePositions[0];
        }

        if (bestPos && bestPos.id) {
          const pid = String(bestPos.id);
          qtyByPos[pid] = (qtyByPos[pid] || 0) + objCount;
          matchHintByPos[pid] = matchHintByPos[pid]
            ? `${matchHintByPos[pid]}, ${objCount}× ${objName}`
            : `${objCount}× ${objName}`;
        }
      });

      return { qtyByPos, matchHintByPos };
    }

    function ensureInlinePlateAllocBucket(order, plate) {
      if (!order || !plate) return { qtyByPos: {}, matchHintByPos: {} };
      const oid = String(order.id);
      const pkey = String(plate.plate_key || "plate_1");
      const editKey = `${oid}::${pkey}`;
      if (!inlinePlateAllocState[oid]) inlinePlateAllocState[oid] = {};
      const autoRes = computeAutoDetectedPlateAllocs(order, plate);
      if (!inlineUserEditedAllocs.has(editKey)) {
        inlinePlateAllocState[oid][pkey] = Object.assign({}, autoRes.qtyByPos);
      } else if (!inlinePlateAllocState[oid][pkey]) {
        inlinePlateAllocState[oid][pkey] = {};
      }
      return {
        qtyByPos: inlinePlateAllocState[oid][pkey],
        matchHintByPos: autoRes.matchHintByPos
      };
    }

    function syncInlineSingleSliceDetectedHint(order, allowAutoSelect) {
      const hintEl = $("inlineSingleSliceDetectedHint");
      const posSel = $("inlinePosSelect");
      const chosen = getSelectedPlatesInline();
      const firstPlate = chosen.length > 0 ? chosen[0] : null;
      const detected = (firstPlate && Array.isArray(firstPlate.detected_objects)) ? firstPlate.detected_objects : [];
      const firstObjName = detected.length > 0 ? String(detected[0].name || "").trim() : "";

      if (hintEl) {
        if (firstObjName) {
          hintEl.innerHTML = "";
          const lbl = document.createElement("span");
          lbl.textContent = `Erkannt im Slicer: `;
          const strong = document.createElement("strong");
          strong.textContent = firstObjName;
          hintEl.appendChild(lbl);
          hintEl.appendChild(strong);
          hintEl.classList.remove("hidden");
        } else {
          hintEl.textContent = "";
          hintEl.classList.add("hidden");
        }
      }

      if (allowAutoSelect && posSel && order && !posSel.value && firstPlate && detected.length > 0) {
        const autoRes = computeAutoDetectedPlateAllocs(order, firstPlate);
        const matchedIds = Object.keys(autoRes.qtyByPos || {});
        if (matchedIds.length > 0) {
          const hasOpt = Array.from(posSel.options).some((o) => o.value === matchedIds[0]);
          if (hasOpt) posSel.value = matchedIds[0];
        }
      }
    }

    function renderInlinePlatePositions(order) {
      const wrap = $("inlinePlatePosRows");
      if (!wrap) return;
      wrap.innerHTML = "";
      if (!order) {
        const empty = document.createElement("div");
        empty.style.fontSize = "11px";
        empty.style.color = "var(--muted)";
        empty.textContent = "Bitte links zuerst einen Auftrag auswählen.";
        wrap.appendChild(empty);
        return;
      }
      const allPos = (order && Array.isArray(order.positions)) ? order.positions : [];
      if (allPos.length === 0) {
        const empty = document.createElement("div");
        empty.style.fontSize = "11px";
        empty.style.color = "var(--muted)";
        empty.textContent = "Keine Auftragspositionen vorhanden.";
        wrap.appendChild(empty);
        return;
      }

      const chosen = getSelectedPlatesInline();
      const platesToRender = chosen.length > 0
        ? chosen
        : [{ plate_key: "__default__", plate_label: "Aktuelle Platte", filename: "", detected_objects: [] }];
      const oid = String(order.id);

      platesToRender.forEach((plate) => {
        const pkey = String(plate.plate_key || "__default__");
        const editKey = `${oid}::${pkey}`;
        const { qtyByPos, matchHintByPos } = ensureInlinePlateAllocBucket(order, plate);
        const autoRes = computeAutoDetectedPlateAllocs(order, plate);
        const detected = Array.isArray(plate.detected_objects) ? plate.detected_objects : [];

        const container = document.createElement("div");
        container.className = "plate-alloc-group";

        if (platesToRender.length > 1) {
          const head = document.createElement("div");
          head.className = "plate-alloc-head";
          const ttl = document.createElement("div");
          ttl.className = "plate-alloc-title";
          ttl.textContent = `${plate.plate_label || "Platte"} · ${plate.filename || ""}`.replace(/\s*·\s*$/, "");
          head.appendChild(ttl);
          container.appendChild(head);
        }

        if (detected.length > 0) {
          const detBar = document.createElement("div");
          detBar.className = "plate-detected-bar";
          const lblSpan = document.createElement("span");
          lblSpan.textContent = "Erkannt im Slicer:";
          detBar.appendChild(lblSpan);
          detected.forEach((obj) => {
            const chip = document.createElement("span");
            chip.className = "plate-detected-chip";
            chip.textContent = `${Math.max(1, Number(obj.count) || 1)}× ${obj.name}`;
            detBar.appendChild(chip);
          });
          container.appendChild(detBar);
        }

        allPos.forEach((p, idx) => {
          const pid = String(p.id || "");
          const initialQty = Math.max(0, Math.round(Number(qtyByPos[pid]) || 0));
          const detectedQty = Math.max(0, Math.round(Number(autoRes.qtyByPos[pid]) || 0));

          const row = document.createElement("div");
          row.className = "plate-pos-row" + (initialQty > 0 ? " active" : "");

          const toggleArea = document.createElement("div");
          toggleArea.className = "plate-pos-toggle";

          const chk = document.createElement("input");
          chk.type = "checkbox";
          chk.className = "plate-pos-chk";
          chk.checked = initialQty > 0;

          const info = document.createElement("div");
          info.className = "plate-pos-info";

          const num = "Pos. " + String(idx + 1).padStart(2, "0");
          const posTitle = String((p && p.title) || "").trim() || "3D-Druck";
          const soll = Math.max(1, Number(p && p.quantity) || 1);

          const txt = document.createElement("div");
          txt.className = "plate-pos-text";
          txt.textContent = `${num} · ${posTitle}`;
          txt.title = `${num} · ${posTitle}`;

          const subRow = document.createElement("div");
          subRow.className = "plate-pos-subrow";

          const metaSpan = document.createElement("span");
          metaSpan.className = "plate-pos-meta";
          metaSpan.textContent = `Bestellt: ${soll} Stk.`;
          subRow.appendChild(metaSpan);

          if (matchHintByPos[pid] && detectedQty > 0) {
            const mChip = document.createElement("span");
            mChip.className = "plate-match-chip";
            mChip.textContent = `✓ ${detectedQty}× erkannt`;
            mChip.title = `Automatisch erkannt aus Slicer-Objekt: ${matchHintByPos[pid]}`;
            subRow.appendChild(mChip);
          }

          info.appendChild(txt);
          info.appendChild(subRow);

          toggleArea.appendChild(chk);
          toggleArea.appendChild(info);

          const stepper = document.createElement("div");
          stepper.className = "qty-stepper";

          const minusBtn = document.createElement("button");
          minusBtn.type = "button";
          minusBtn.className = "qty-step-btn";
          minusBtn.textContent = "−";

          const inp = document.createElement("input");
          inp.type = "number";
          inp.min = "0";
          inp.step = "1";
          inp.value = String(initialQty);
          inp.dataset.posId = pid;
          inp.dataset.plateKey = pkey;
          inp.className = "inline-plate-pos-qty qty-step-inp";

          const plusBtn = document.createElement("button");
          plusBtn.type = "button";
          plusBtn.className = "qty-step-btn";
          plusBtn.textContent = "+";

          const applyQty = (nextVal) => {
            const clean = Math.max(0, Math.round(Number(nextVal) || 0));
            inp.value = String(clean);
            chk.checked = clean > 0;
            row.classList.toggle("active", clean > 0);
            inlineUserEditedAllocs.add(editKey);
            if (!inlinePlateAllocState[oid]) inlinePlateAllocState[oid] = {};
            if (!inlinePlateAllocState[oid][pkey]) inlinePlateAllocState[oid][pkey] = {};
            if (clean > 0) inlinePlateAllocState[oid][pkey][pid] = clean;
            else delete inlinePlateAllocState[oid][pkey][pid];
            syncInlineSendBar();
          };

          chk.addEventListener("change", () => {
            if (chk.checked) {
              const cur = Math.max(0, Math.round(Number(inp.value) || 0));
              applyQty(cur > 0 ? cur : (detectedQty > 0 ? detectedQty : 1));
            } else {
              applyQty(0);
            }
          });
          toggleArea.addEventListener("click", (ev) => {
            if (ev.target === chk) return;
            chk.checked = !chk.checked;
            if (chk.checked) {
              const cur = Math.max(0, Math.round(Number(inp.value) || 0));
              applyQty(cur > 0 ? cur : (detectedQty > 0 ? detectedQty : 1));
            } else {
              applyQty(0);
            }
          });
          minusBtn.addEventListener("click", (ev) => {
            ev.stopPropagation();
            const cur = Math.max(0, Math.round(Number(inp.value) || 0));
            applyQty(Math.max(0, cur - 1));
          });
          plusBtn.addEventListener("click", (ev) => {
            ev.stopPropagation();
            const cur = Math.max(0, Math.round(Number(inp.value) || 0));
            applyQty(cur + 1);
          });
          inp.addEventListener("input", () => applyQty(inp.value));

          stepper.appendChild(minusBtn);
          stepper.appendChild(inp);
          stepper.appendChild(plusBtn);

          row.appendChild(toggleArea);
          row.appendChild(stepper);
          container.appendChild(row);
        });

        wrap.appendChild(container);
      });
    }

    function collectInlinePlateAllocationsMap() {
      const inputs = document.querySelectorAll("#inlinePlatePosRows .inline-plate-pos-qty");
      const map = {};
      inputs.forEach((inp) => {
        const pkey = String(inp.dataset.plateKey || "__default__").trim();
        const pid = String(inp.dataset.posId || "").trim();
        const qty = Math.max(0, Math.round(Number(inp.value) || 0));
        if (pid && qty > 0) {
          if (!map[pkey]) map[pkey] = [];
          map[pkey].push({ position_id: pid, quantity: qty });
        }
      });
      return map;
    }

    function collectInlinePlatePositionAllocations() {
      const map = collectInlinePlateAllocationsMap();
      const chosen = getSelectedPlatesInline();
      if (chosen.length === 1 && map[chosen[0].plate_key]) {
        return map[chosen[0].plate_key];
      }
      const firstKey = Object.keys(map)[0];
      return firstKey ? map[firstKey] : [];
    }

    function collectInlineTotalAllocatedParts() {
      const map = collectInlinePlateAllocationsMap();
      let total = 0;
      Object.values(map).forEach((arr) => {
        (arr || []).forEach((a) => {
          total += Math.max(0, Number(a.quantity) || 0);
        });
      });
      return total;
    }

    function syncInlineTargetHint() {
      const hint = $("inlineTargetOverrideHint");
      const targetVal = $("inlineUploadTargetSelect") ? ($("inlineUploadTargetSelect").value || "single_slices") : "single_slices";
      const fn = $("inlineFilenameInput") ? String($("inlineFilenameInput").value || "").trim().toLowerCase() : "";
      const isPrefixOverride = fn.startsWith("platte_") || fn.startsWith("end_");
      const isPlatesMode = targetVal === "production_plates" || isPrefixOverride;

      const posWrap = $("inlinePosFieldWrap");
      const platePosWrap = $("inlinePlatePosWrap");
      if (posWrap) posWrap.classList.toggle("hidden", isPlatesMode);
      if (platePosWrap) platePosWrap.classList.toggle("hidden", !isPlatesMode);
      const curOrder = (state.orders || []).find((o) => o.id === selectedOrderId) || null;
      if (!isPlatesMode) {
        syncInlineSingleSliceDetectedHint(curOrder, false);
      }

      if (!hint) return;
      if (isPrefixOverride) {
        hint.textContent = "Hinweis: Dateiname beginnt mit PLATTE_ oder END_ → landet automatisch im Tab „Fertigungsplatten“.";
        hint.className = "banner ok";
      } else {
        hint.textContent = "";
        hint.className = "banner hidden";
      }
    }

    function renderProjectHeader() {
      const incoming = Array.isArray(state.captured_plates) ? state.captured_plates : [];
      capturedPlates = incoming;
      const curKeys = new Set(capturedPlates.map((p) => p.plate_key));
      for (const k of Array.from(selectedPlateKeys)) {
        if (!curKeys.has(k)) selectedPlateKeys.delete(k);
      }
      for (const p of capturedPlates) {
        if (!knownPlateKeys.has(p.plate_key)) {
          knownPlateKeys.add(p.plate_key);
          selectedPlateKeys.add(p.plate_key);
        }
      }

      const clearBtn = $("hdrClearPlatesBtn");
      if (clearBtn) clearBtn.classList.toggle("hidden", capturedPlates.length === 0);

      const platesRows = $("hdrPlatesRows");
      if (platesRows) {
        const chosenCount = getSelectedPlatesInline().length;
        if ($("hdrPlatesTitle")) {
          $("hdrPlatesTitle").textContent = capturedPlates.length > 1
            ? `Erfasste Druckplatten (${chosenCount}/${capturedPlates.length})`
            : "Erfasste Druckplatte(n)";
        }
        platesRows.innerHTML = "";
        if (capturedPlates.length === 0) {
          const emptyDiv = document.createElement("div");
          emptyDiv.className = "hdr-plates-empty";
          emptyDiv.innerHTML = `${svgIco("warn", "ico-sm")}<span>Noch keine Platte geslicet – in OrcaSlicer slicen oder oben „+ G-Code wählen“.</span>`;
          platesRows.appendChild(emptyDiv);
        } else {
          capturedPlates.forEach((p) => {
            const row = el("div", "hdr-plate-row");
            const lbl = el("label", "hdr-plate-left");
            const chk = document.createElement("input");
            chk.type = "checkbox";
            chk.checked = selectedPlateKeys.has(p.plate_key);
            chk.addEventListener("change", () => {
              if (chk.checked) selectedPlateKeys.add(p.plate_key);
              else selectedPlateKeys.delete(p.plate_key);
              renderProjectHeader();
            });
            lbl.appendChild(chk);

            const info = el("div", "hdr-plate-info");
            const fn = el("div", "hdr-plate-fname", p.filename || p.plate_label || "druckjob.gcode");
            fn.title = p.filename || "";
            info.appendChild(fn);

            const metaBits = [];
            if (p.meta && p.meta.printer_model) metaBits.push(String(p.meta.printer_model));
            if (p.meta && p.meta.print_time) metaBits.push(String(p.meta.print_time));
            if (p.meta && p.meta.weight_g) metaBits.push(`${p.meta.weight_g} g`);
            if (p.size) metaBits.push(fmtBytes(p.size));
            if (p.sent_to) metaBits.push(`✓ ${p.sent_to}`);
            if (metaBits.length > 0) {
              const sub = el("div", "hdr-plate-sub", metaBits.join(" · "));
              sub.title = metaBits.join(" · ");
              info.appendChild(sub);
            }
            lbl.appendChild(info);
            row.appendChild(lbl);

            const rm = el("button", "hdr-plate-rm", "×");
            rm.type = "button";
            rm.title = "Platte entfernen";
            rm.addEventListener("click", () => {
              selectedPlateKeys.delete(p.plate_key);
              if (window.orca) orca.postMessage({ type: "remove_plate", plate_key: p.plate_key });
            });
            row.appendChild(rm);
            platesRows.appendChild(row);
          });
        }
      }

      const proj = state.project_summary;
      if ($("hdrProjStatus") && proj) {
        $("hdrProjStatus").textContent = proj.label || "";
        $("hdrProjStatus").style.color = !proj.available ? "var(--muted)" : (proj.dirty ? "var(--amber)" : "var(--green)");
        if ($("hdrClearManualProjBtn")) {
          $("hdrClearManualProjBtn").classList.toggle("hidden", proj.mode !== "manual");
        }
      }
      const curOrder = (state.orders || []).find((o) => o.id === selectedOrderId) || null;
      renderInlinePlatePositions(curOrder);
      syncInlineSingleSliceDetectedHint(curOrder, true);
      syncInlineSendBar();
    }

    if ($("hdrManualGcodeInput")) {
      $("hdrManualGcodeInput").addEventListener("change", (ev) => {
        const f = ev.target.files && ev.target.files[0];
        if (!f) return;
        const reader = new FileReader();
        reader.onload = () => {
          const res = String(reader.result || "");
          const b64 = res.includes(",") ? res.split(",", 2)[1] : "";
          if (b64 && window.orca) {
            orca.postMessage({ type: "set_manual_gcode", filename: f.name, content_b64: b64 });
          }
        };
        reader.readAsDataURL(f);
        ev.target.value = "";
      });
    }

    if ($("hdrManualProjInput")) {
      $("hdrManualProjInput").addEventListener("change", (ev) => {
        const f = ev.target.files && ev.target.files[0];
        if (!f) return;
        const reader = new FileReader();
        reader.onload = () => {
          const res = String(reader.result || "");
          const b64 = res.includes(",") ? res.split(",", 2)[1] : "";
          if (b64 && window.orca) {
            if ($("hdrIncludeProjChk")) $("hdrIncludeProjChk").checked = true;
            orca.postMessage({ type: "set_manual_project_3mf", filename: f.name, content_b64: b64 });
          }
        };
        reader.readAsDataURL(f);
        ev.target.value = "";
      });
    }

    if ($("hdrClearManualProjBtn")) {
      $("hdrClearManualProjBtn").addEventListener("click", () => {
        if (window.orca) orca.postMessage({ type: "clear_manual_project_3mf" });
      });
    }

    if ($("hdrClearPlatesBtn")) {
      $("hdrClearPlatesBtn").addEventListener("click", () => {
        selectedPlateKeys.clear();
        knownPlateKeys.clear();
        if (window.orca) orca.postMessage({ type: "clear_plates" });
      });
    }

    if ($("inlinePosSelect")) $("inlinePosSelect").addEventListener("change", syncInlineSendBar);
    if ($("inlineFolderSelect")) $("inlineFolderSelect").addEventListener("change", () => { syncInlineFolderUi(); syncInlineAdvIndicator(); });
    if ($("inlineReplaceSelect")) $("inlineReplaceSelect").addEventListener("change", syncInlineAdvIndicator);
    if ($("inlineNoteInput")) $("inlineNoteInput").addEventListener("input", syncInlineAdvIndicator);
    if ($("hdrIncludeProjChk")) $("hdrIncludeProjChk").addEventListener("change", syncInlineFolderUi);
    if ($("inlineFilenameInput")) $("inlineFilenameInput").addEventListener("input", () => { syncInlineTargetHint(); syncInlineSendBar(); });
    document.querySelectorAll("[data-upload-target]").forEach((btn) => {
      btn.addEventListener("click", () => {
        setInlineUploadTarget(btn.dataset.uploadTarget);
      });
    });
    if ($("inlineAdvToggleBtn")) {
      $("inlineAdvToggleBtn").addEventListener("click", () => {
        const panel = $("inlineAdvPanel");
        const chev = $("inlineAdvChevron");
        if (!panel) return;
        const willOpen = panel.classList.contains("hidden");
        panel.classList.toggle("hidden", !willOpen);
        $("inlineAdvToggleBtn").setAttribute("aria-expanded", willOpen ? "true" : "false");
        if (chev) chev.textContent = willOpen ? "▾" : "▸";
      });
    }

    if ($("inlineSendBtn")) {
      $("inlineSendBtn").addEventListener("click", () => {
        if (inlineUploadBusy || !selectedOrderId || !window.orca) return;
        const chosen = getSelectedPlatesInline();
        const banner = $("inlineSendBanner");
        const profBox = $("inlineProfileBox");
        if (profBox) profBox.classList.add("hidden");
        if (chosen.length === 0) {
          if (banner) {
            banner.textContent = "Bitte zuerst mindestens eine Platte slicen oder auswählen.";
            banner.className = "banner err";
          }
          return;
        }
        const wantProj = Boolean($("hdrIncludeProjChk") && $("hdrIncludeProjChk").checked);
        const rawFolder = wantProj && $("inlineFolderSelect") ? ($("inlineFolderSelect").value || "") : "";
        const newFolderName = (wantProj && rawFolder === "__new__" && $("inlineNewFolderInput"))
          ? ($("inlineNewFolderInput").value || "").trim()
          : "";
        if (wantProj && rawFolder === "__new__" && !newFolderName) {
          if (banner) {
            banner.textContent = "Bitte einen Namen für den neuen Modell-Ordner eingeben.";
            banner.className = "banner err";
          }
          if ($("inlineNewFolderInput")) $("inlineNewFolderInput").focus();
          return;
        }
        const folderId = (wantProj && rawFolder && rawFolder !== "__new__") ? rawFolder : "";
        const replaceFileId = (chosen.length === 1 && $("inlineReplaceSelect")) ? ($("inlineReplaceSelect").value || "") : "";

        inlineUploadBusy = true;
        const chosenUploadTarget = $("inlineUploadTargetSelect")
          ? ($("inlineUploadTargetSelect").value || "single_slices")
          : "single_slices";
        const singleFnLower = (chosen.length === 1 && $("inlineFilenameInput") ? ($("inlineFilenameInput").value || "") : "").trim().toLowerCase();
        const isProdPlateSend =
          chosenUploadTarget === "production_plates" ||
          singleFnLower.startsWith("platte_") ||
          singleFnLower.startsWith("end_");
        const effectiveWantProj = isProdPlateSend ? false : wantProj;
        if (banner) {
          banner.textContent = isProdPlateSend
            ? "Lade Fertigungsplatte an ForgeBase hoch…"
            : effectiveWantProj
            ? "Erzeuge Projekt-.3mf & lade Einzel-Slice + Projekt-.3mf an ForgeBase hoch…"
            : "Lade Einzel-Slice an ForgeBase hoch…";
          banner.className = "banner";
        }
        syncInlineSendBar();

        const inlineAllocMap = isProdPlateSend ? collectInlinePlateAllocationsMap() : {};
        const inlineAllocs = isProdPlateSend ? collectInlinePlatePositionAllocations() : [];
        const singlePosVal = $("inlinePosSelect") ? ($("inlinePosSelect").value || "") : "";
        const derivedSinglePosId = isProdPlateSend
          ? (inlineAllocs.length > 0 ? String(inlineAllocs[0].position_id || "") : "")
          : singlePosVal;

        orca.postMessage({
          type: "upload_bundle",
          order_id: selectedOrderId,
          upload_target: chosenUploadTarget,
          position_id: derivedSinglePosId,
          position_allocations: inlineAllocs,
          plate_allocations_map: inlineAllocMap,
          folder_id: isProdPlateSend ? "" : folderId,
          new_folder_name: isProdPlateSend ? "" : newFolderName,
          replace_file_id: replaceFileId,
          include_project: effectiveWantProj,
          plate_keys: chosen.map((p) => p.plate_key),
          filename: chosen.length === 1 && $("inlineFilenameInput") ? ($("inlineFilenameInput").value || "").trim() : "",
          note: $("inlineNoteInput") ? ($("inlineNoteInput").value || "").trim() : ""
        });
      });
    }

    if ($("cfgHandoffMode")) {
      $("cfgHandoffMode").addEventListener("change", () => {
        const mode = $("cfgHandoffMode").value || "notify_only";
        state.config.handoff_mode = mode;
        if (window.orca) {
          orca.postMessage({
            type: "save_prefs",
            monitor_only: Boolean(state.config.monitor_only),
            auto_refresh_sec: Number($("autoRefreshSel").value || 0),
            handoff_mode: mode
          });
        }
      });
    }

    ["cfgUrl", "cfgUser"].forEach((id) => {
      $(id).addEventListener("input", () => {
        cfgDirty = true;
        syncConfigUi();
      });
    });

    $("cfgForm").addEventListener("submit", (e) => {
      e.preventDefault();
      if (settingsBusy || !window.orca) return;
      $("cfgError").classList.add("hidden");
      $("cfgNotice").classList.add("hidden");
      settingsBusy = true;
      syncConfigUi();
      orca.postMessage({
        type: "save_settings",
        server_url: $("cfgUrl").value.trim(),
        username: $("cfgUser").value.trim(),
        password: $("cfgPass").value,
        monitor_only: Boolean(state.config.monitor_only),
        auto_refresh_sec: Number($("autoRefreshSel").value || 0)
      });
      $("cfgPass").value = "";
    });

    $("cfgLogoutBtn").addEventListener("click", () => {
      if (!window.orca) return;
      $("cfgError").classList.add("hidden");
      $("cfgNotice").classList.add("hidden");
      $("cfgPass").value = "";
      settingsBusy = false;
      orca.postMessage({ type: "logout" });
    });

    function scheduleAutoRefresh() {
      const sec = Number(state.config.auto_refresh_sec || 0);
      const nextKey = `${state.logged_in ? 1 : 0}:${sec}`;
      if (nextKey === lastAutoKey) return;
      lastAutoKey = nextKey;
      if (autoTimer) { clearInterval(autoTimer); autoTimer = null; }
      if (sec > 0 && state.logged_in && window.orca) {
        autoTimer = setInterval(() => {
          orca.postMessage({ type: activeTab === "orders" ? "refresh_orders" : "refresh" });
        }, sec * 1000);
      }
    }

    function renderActiveCard(d) {
      const card = el("div", `p-card ${d.status_key || "ready"}`);
      const head = el("div", "p-head");
      const titleBox = el("div");
      titleBox.appendChild(el("div", "p-name", d.name));
      const subParts = [d.subtitle, d.technology, d.api_system].filter(Boolean).join(" · ");
      if (subParts) titleBox.appendChild(el("div", "p-sub", subParts));
      head.appendChild(titleBox);

      const badges = el("div", "p-badges");
      const stPill = el("span", `st-pill ${d.status_key || "ready"}`);
      stPill.appendChild(el("span", "conn-dot"));
      stPill.appendChild(document.createTextNode(d.status_label || "Bereit"));
      badges.appendChild(stPill);
      if (d.ip_address) {
        const webHref = d.ip_address.startsWith("http") ? d.ip_address : `http://${d.ip_address}`;
        const a = el("a", "webui-link", "WebUI ↗");
        a.href = webHref;
        a.target = "_blank";
        badges.appendChild(a);
      }
      head.appendChild(badges);
      card.appendChild(head);

      if (d.job_name || d.progress_pct !== null) {
        const jb = el("div", "job-box");
        const jt = el("div", "job-top");
        const jtw = el("div", "job-title-wrap");
        jtw.appendChild(el("span", "job-name", d.job_name || "Aktiver Druckjob"));
        if (d.matched_order && d.matched_order.order_number) {
          const posTxt = d.matched_order.position_index
            ? ` · Pos. ${String(d.matched_order.position_index).padStart(2, "0")}`
            : "";
          jtw.appendChild(el("span", "job-order-pill", `Auftrag ${d.matched_order.order_number}${posTxt}`));
        }
        jt.appendChild(jtw);
        if (d.progress_pct !== null) jt.appendChild(el("span", "job-pct", `${d.progress_pct}%`));
        jb.appendChild(jt);
        if (d.progress_pct !== null) {
          const tr = el("div", "prog-track");
          const fl = el("div", "prog-fill");
          fl.style.width = `${Math.min(100, Math.max(0, d.progress_pct))}%`;
          tr.appendChild(fl);
          jb.appendChild(tr);
        }
        const times = [
          d.elapsed_label ? `Gedruckt: ${d.elapsed_label}` : "",
          d.remaining_label ? `Rest: ${d.remaining_label}` : "",
          d.total_label ? `Gesamt: ${d.total_label}` : ""
        ].filter(Boolean).join(" · ");
        if (times) jb.appendChild(el("div", "job-times", times));
        card.appendChild(jb);
      }

      const tempWrap = el("div");
      tempWrap.appendChild(el("div", "sub-label", "Temperaturen"));
      const tRow = el("div", "temp-row");
      const exts = Array.isArray(d.extruders) && d.extruders.length > 0
        ? d.extruders
        : [{ label: "Düse", active: false, text: "-- / -- °C" }];
      exts.forEach((ext) => {
        const tb = el("div", `temp-box${ext.active ? " active" : ""}`);
        const prefix = ext.active ? `${ext.label} ★` : ext.label;
        tb.textContent = `${prefix}: ${ext.text}`;
        tRow.appendChild(tb);
      });
      const bedBox = el("div", "temp-box");
      bedBox.textContent = `Druckbett: ${d.bed_text || "-- / -- °C"}`;
      tRow.appendChild(bedBox);
      tempWrap.appendChild(tRow);
      card.appendChild(tempWrap);

      if (Array.isArray(d.materials) && d.materials.length > 0) {
        const filWrap = el("div");
        filWrap.appendChild(el("div", "sub-label", "Geladene Filamente"));
        const fRow = el("div", "fil-row");
        d.materials.forEach((m) => {
          const fp = el("span", "fil-pill");
          const dot = el("span", "fil-dot");
          dot.style.background = m.color_hex || "#64748b";
          fp.appendChild(dot);
          fp.appendChild(document.createTextNode(`K${m.head}: ${m.label}`));
          fRow.appendChild(fp);
        });
        filWrap.appendChild(fRow);
        card.appendChild(filWrap);
      }

      const foot = el("div", "p-foot");
      foot.appendChild(el("span", "", d.ip_address || "—"));
      foot.appendChild(el("span", d.show_on_monitor ? "mon-ok" : "", d.show_on_monitor ? "● Monitor aktiv" : "Monitor aus"));
      card.appendChild(foot);
      return card;
    }

    function renderOfflineCard(d) {
      const card = el("div", "p-card offline");
      const head = el("div", "p-head");
      const tb = el("div");
      tb.appendChild(el("div", "p-name", d.name));
      const subParts = [d.subtitle, d.technology].filter(Boolean).join(" · ");
      if (subParts) tb.appendChild(el("div", "p-sub", subParts));
      head.appendChild(tb);
      head.appendChild(el("span", "st-pill", "Offline"));
      card.appendChild(head);

      const tRow = el("div", "temp-row");
      const b1 = el("div", "temp-box");
      b1.appendChild(el("span", "temp-box-lbl", "Düse"));
      b1.appendChild(document.createTextNode("-- °C"));
      const b2 = el("div", "temp-box");
      b2.appendChild(el("span", "temp-box-lbl", "Druckbett"));
      b2.appendChild(document.createTextNode("-- °C"));
      tRow.appendChild(b1);
      tRow.appendChild(b2);
      card.appendChild(tRow);

      const foot = el("div", "p-foot");
      foot.appendChild(el("span", "", [d.ip_address, d.api_system].filter(Boolean).join(" · ") || "—"));
      foot.appendChild(el("span", "", d.show_on_monitor ? "Monitor aktiv" : ""));
      card.appendChild(foot);
      return card;
    }

    function renderMonitor() {
      const allDevs = Array.isArray(state.devices) ? state.devices : [];
      const visibleDevs = state.config.monitor_only ? allDevs.filter((d) => d.show_on_monitor) : allDevs;
      const onlineDevs = visibleDevs.filter((d) => d.status_key !== "offline");
      const offlineDevs = visibleDevs.filter((d) => d.status_key === "offline");
      const printingCount = onlineDevs.filter((d) => d.status_key === "printing").length;

      $("badgeMonitor").textContent = String(visibleDevs.length);
      $("kpiTotal").textContent = `FDM-Drucker: ${visibleDevs.length} / ${allDevs.length}`;
      $("kpiOnline").textContent = `Online: ${onlineDevs.length}`;
      $("kpiPrinting").textContent = `● Druckt: ${printingCount}`;
      $("kpiPrinting").classList.toggle("printing", printingCount > 0);
      $("mfAll").textContent = `Alle (${visibleDevs.length})`;
      $("mfActive").textContent = `Aktiv (${onlineDevs.length})`;
      $("mfOffline").textContent = `Offline (${offlineDevs.length})`;

      const wrap = $("monitorContent");
      wrap.innerHTML = "";
      if (!state.logged_in) {
        const eb = el("div", "empty-box");
        eb.innerHTML = "Noch nicht mit ForgeBase verbunden. Öffne links <strong>Konfiguration</strong>, um dich anzumelden.";
        wrap.appendChild(eb);
        return;
      }
      if (visibleDevs.length === 0) {
        wrap.appendChild(el("div", "empty-box", "Keine FDM-Drucker für den aktuellen Filter gefunden."));
        return;
      }

      if (monitorFilter !== "offline" && onlineDevs.length > 0) {
        wrap.appendChild(el("div", "sec-title", `AKTIV & ONLINE (${onlineDevs.length})`));
        const st = el("div", "active-stack");
        onlineDevs.forEach((d) => st.appendChild(renderActiveCard(d)));
        wrap.appendChild(st);
      }
      if (monitorFilter !== "active" && offlineDevs.length > 0) {
        const title = el("div", "sec-title", `OFFLINE (${offlineDevs.length})`);
        title.style.marginTop = "16px";
        wrap.appendChild(title);
        const grid = el("div", "offline-grid");
        offlineDevs.forEach((d) => grid.appendChild(renderOfflineCard(d)));
        wrap.appendChild(grid);
      }
    }

    const ORDER_STATUS_DE = {
      inquiry: "Anfrage",
      open: "Offen",
      awaiting_confirmation: "Warten auf Bestätigung",
      production: "Fertigung",
      active: "Fertigung",
      shipping: "Versand",
      completed: "Abgeschlossen",
      rejected: "Abgelehnt",
      cancelled: "Storniert"
    };

    function renderOrders() {
      const list = Array.isArray(state.orders) ? state.orders : [];
      $("badgeOrders").textContent = String(list.length);
      const q = ($("orderSearch").value || "").trim().toLowerCase();
      const filtered = list.filter((o) => {
        const st = String(o.status || "open").toLowerCase();
        if (orderFilter === "active" && st !== "active" && st !== "production") return false;
        if (orderFilter === "open" && st !== "open" && st !== "inquiry" && st !== "awaiting_confirmation") return false;
        if (!q) return true;
        const hay = `${o.order_number || ""} ${o.title || ""} ${o.customer_name || ""} ${o.device_name || ""} ${o.material_label || ""}`.toLowerCase();
        return hay.includes(q);
      });

      const wrap = $("ordersContent");
      wrap.innerHTML = "";
      if (!state.logged_in) {
        wrap.appendChild(el("div", "empty-box", "Bitte zuerst unter Konfiguration bei ForgeBase anmelden."));
        selectedOrderId = null;
        populateInlineOrderOptions(null, false);
        return;
      }
      if (filtered.length === 0) {
        wrap.appendChild(el("div", "empty-box", "Keine passenden offenen/aktiven 3D-Druck-Aufträge gefunden."));
        selectedOrderId = null;
        populateInlineOrderOptions(null, false);
        return;
      }
      if (selectedOrderId !== null && !filtered.some((o) => o.id === selectedOrderId)) {
        selectedOrderId = null;
      }
      const grid = el("div", "orders-grid");
      filtered.forEach((o) => {
        const isSel = o.id === selectedOrderId;
        const stLow = String(o.status || "open").toLowerCase();
        const isProdStatus = stLow === "active" || stLow === "production";
        const statusDe = ORDER_STATUS_DE[stLow] || o.status_label || o.status;
        const card = el("div", `o-card${isProdStatus ? " active" : ""}${isSel ? " selected" : ""}`);
        card.addEventListener("click", () => {
          selectedOrderId = o.id;
          if ($("inlineSendBanner")) $("inlineSendBanner").classList.add("hidden");
          renderOrders();
        });
        const head = el("div", "o-head");
        const left = el("div");
        left.appendChild(el("div", "o-num", o.order_number || `#${o.id}`));
        left.appendChild(el("div", "o-title", o.title || "Ohne Titel"));
        head.appendChild(left);
        const rightBadges = el("div", "p-badges");
        if (isSel) {
          const selBadge = document.createElement("span");
          selBadge.className = "o-sel-badge";
          selBadge.innerHTML = `${svgIco("check", "ico-sm")}<span>Ausgewählt</span>`;
          rightBadges.appendChild(selBadge);
        }
        const statusIcoName =
          isProdStatus ? "wrench"
          : stLow === "awaiting_confirmation" ? "hourglass"
          : stLow === "shipping" ? "pkg"
          : stLow === "completed" ? "checkCircle"
          : "pin";
        const stPillEl = document.createElement("span");
        stPillEl.className = `st-pill ${isProdStatus ? "printing" : (stLow === "awaiting_confirmation" ? "paused" : "ready")}`;
        stPillEl.innerHTML = `${svgIco(statusIcoName, "ico-sm")}<span>${statusDe}</span>`;
        rightBadges.appendChild(stPillEl);
        head.appendChild(rightBadges);
        card.appendChild(head);

        const isMatch = matchesSlicedPrinterInline(o.planned_printers || []);
        const printerDiv = document.createElement("div");
        printerDiv.className = `o-printer${!o.device_name ? " unassigned" : (isMatch ? " match" : "")}`;
        printerDiv.innerHTML = `${svgIco(isMatch ? "check" : "printer", "ico-sm")}<span>Geplanter Drucker: ${o.device_name || "Nicht geplant"}</span>`;
        card.appendChild(printerDiv);

        const meta = el("div", "o-meta");
        const addMeta = (icoName, text) => {
          const sp = document.createElement("span");
          sp.className = "lbl-ico";
          sp.innerHTML = `${svgIco(icoName, "ico-sm ico-muted")}<span>${text}</span>`;
          meta.appendChild(sp);
        };
        if (o.customer_name) addMeta("user", `Kunde: ${o.customer_name}`);
        if (o.positions_count) addMeta("pin", `${o.positions_count} Pos.`);
        if (o.material_label) addMeta("layers", o.material_label);
        if (o.due_label) addMeta("calendar", o.due_label);
        if (o.hours_label) addMeta("clock", o.hours_label);
        if (o.grams_label) addMeta("scale", o.grams_label);
        card.appendChild(meta);
        grid.appendChild(card);
      });
      wrap.appendChild(grid);

      const curOrder = filtered.find((o) => o.id === selectedOrderId) || null;
      populateInlineOrderOptions(curOrder, false);
    }

    function applyState(msg) {
      if (!msg || typeof msg !== "object") return;
      if (msg.type === "settings_state") {
        if (msg.config) state.config = { ...state.config, ...msg.config };
        state.logged_in = Boolean(msg.logged_in);
        settingsBusy = Boolean(msg.busy);
        if (!state.logged_in) {
          state.devices = [];
          state.orders = [];
          state.updated_at = "";
          state.error = "";
          renderMonitor();
          renderOrders();
        }
        if (msg.error) { $("cfgError").textContent = msg.error; $("cfgError").classList.remove("hidden"); }
        else $("cfgError").classList.add("hidden");
        if (msg.notice) {
          $("cfgNotice").textContent = msg.notice;
          $("cfgNotice").classList.remove("hidden");
          cfgDirty = false;
        } else {
          $("cfgNotice").classList.add("hidden");
        }
        syncConfigUi({ forceInputs: Boolean(msg.notice) });
        updateChrome();
        scheduleAutoRefresh();
        return;
      }
      if (msg.type === "gcode_state") {
        inlineUploadBusy = Boolean(msg.busy);
        if (msg.file !== undefined) state.captured_file = msg.file;
        if (Array.isArray(msg.plates)) state.captured_plates = msg.plates;
        if (msg.totals !== undefined) state.captured = msg.totals;
        if (msg.project !== undefined) state.project_summary = msg.project;
        renderProjectHeader();
        const banner = $("inlineSendBanner");
        if (msg.error && banner) {
          banner.textContent = msg.error;
          banner.className = "banner err";
        } else if (msg.notice && banner) {
          const combinedNotice =
            msg.profile_label && !String(msg.notice).includes(msg.profile_label)
              ? `${msg.notice} · Profil: ${msg.profile_label}`
              : msg.notice;
          banner.textContent = combinedNotice;
          banner.className = "banner ok";
          if (msg.done && window.orca) {
            orca.postMessage({ type: "refresh_orders" });
          }
        }
        syncInlineSendBar();
        return;
      }
      if (msg.type === "orders_state") {
        if (msg.logged_in !== undefined && !msg.logged_in) state.orders = [];
        else if (Array.isArray(msg.orders)) state.orders = msg.orders;
        renderOrders();
        return;
      }
      if (msg.type !== "state") return;
      state.logged_in = Boolean(msg.logged_in);
      if (msg.config) state.config = { ...state.config, ...msg.config };
      if (!state.logged_in) {
        state.devices = [];
        state.orders = [];
        state.updated_at = "";
      } else {
        if (Array.isArray(msg.devices)) state.devices = msg.devices;
        if (Array.isArray(msg.orders)) state.orders = msg.orders;
        if (msg.updated_at !== undefined) state.updated_at = msg.updated_at;
      }
      state.error = msg.error || "";
      state.busy = Boolean(msg.busy);
      state.captured = msg.captured || null;
      state.captured_file = msg.captured_file || null;
      state.captured_plates = Array.isArray(msg.captured_plates) ? msg.captured_plates : [];
      state.project_summary = msg.project_summary || null;
      updateChrome();
      syncConfigUi();
      renderProjectHeader();
      renderMonitor();
      renderOrders();
      scheduleAutoRefresh();
    }

    function updateChrome() {
      const card = $("connCard");
      card.classList.toggle("disconnected", !state.logged_in);
      $("connStatusText").textContent = state.logged_in ? "Verbunden" : "Nicht verbunden";
      $("connHostText").textContent = state.logged_in
        ? `${shortHost(state.config.server_url)}${state.config.username ? ` (${state.config.username})` : ""}`
        : "Bitte anmelden";
      $("monitorOnlyBtn").classList.toggle("on", Boolean(state.config.monitor_only));
      $("autoRefreshSel").value = String(state.config.auto_refresh_sec ?? 10);
      $("standLbl").textContent = state.updated_at ? `Stand: ${state.updated_at}` : "Stand: --:--:--";
      if (state.error) {
        $("globalError").textContent = state.error;
        $("globalError").classList.remove("hidden");
      } else {
        $("globalError").classList.add("hidden");
      }
    }

    if (window.orca && typeof orca.onMessage === "function") {
      orca.onMessage(applyState);
      setInterval(() => orca.postMessage({ type: "poll" }), 350);
      orca.postMessage({ type: "ready" });
    }
  </script>
</body>
</html>
"""


ORDERS_VIEW_TEMPLATE = r"""<!doctype html>
<html lang="de">
<head>
  <meta charset="utf-8" />
  <style>
__COMMON_CSS__
    .tabs { display: flex; flex-wrap: wrap; gap: 6px; }
    #order-search { min-width: 210px; }
    .order-num { font-family: ui-monospace, Consolas, monospace; font-size: 11.5px; color: var(--orca-muted, #a1a1aa); }
    .order-title { font-size: 14.5px; font-weight: 700; margin-top: 2px; }
    .card-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; }
    .badges { display: flex; gap: 5px; flex-wrap: wrap; justify-content: flex-end; }
    .badge {
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
      border: 1px solid transparent;
      white-space: nowrap;
    }
    .st-open { background: rgba(59, 130, 246, 0.15); color: #3b82f6; border-color: rgba(59, 130, 246, 0.35); }
    .st-active { background: rgba(245, 158, 11, 0.15); color: #d97706; border-color: rgba(245, 158, 11, 0.35); }
    .st-completed { background: rgba(16, 185, 129, 0.15); color: #10b981; border-color: rgba(16, 185, 129, 0.35); }
    .st-cancelled { background: rgba(148, 163, 184, 0.14); color: var(--orca-muted, #a1a1aa); border-color: rgba(148, 163, 184, 0.25); }
    .pr-urgent { background: rgba(239, 68, 68, 0.16); color: #ef4444; border-color: rgba(239, 68, 68, 0.35); }
    .pr-high { background: rgba(245, 158, 11, 0.16); color: #d97706; border-color: rgba(245, 158, 11, 0.35); }
    .meta-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 6px 10px; font-size: 12px; }
    .meta-label { font-size: 11px; color: var(--orca-muted, #a1a1aa); }
    .notes {
      font-size: 12px;
      color: var(--orca-muted, #a1a1aa);
      border-top: 1px solid var(--orca-border, rgba(148, 163, 184, 0.2));
      padding-top: 7px;
      white-space: pre-wrap;
    }
  </style>
</head>
<body>
  <div class="shell">
    <header class="topbar">
      <div class="brand">
        <h1>ForgeBase 3D-Druck-Aufträge</h1>
        <span id="conn-pill" class="conn-pill"><span class="dot"></span><span id="conn-text">Nicht verbunden</span></span>
      </div>
      <div class="controls">
        __POPUP_BTN__
        <button id="orders-refresh-btn" type="button">↻ Aktualisieren</button>
        __SETTINGS_BTN__
      </div>
    </header>

    <div class="topbar">
      <div id="status-tabs" class="tabs">
        <button type="button" data-filter="open" class="active">Offen</button>
        <button type="button" data-filter="active">In Arbeit</button>
        <button type="button" data-filter="open_active">Offen + Aktiv</button>
        <button type="button" data-filter="all">Alle</button>
      </div>
      <div class="controls">
        <input id="order-search" type="search" placeholder="Suche (Nr., Titel, Kunde, Drucker...)" />
      </div>
    </div>

    <div id="orders-error" class="alert hidden"></div>

    <div class="summary-bar">
      <div id="orders-chips" class="summary-chips"></div>
      <div id="orders-updated">Bereit</div>
    </div>

    <div id="orders-list"></div>
  </div>

  <script>
    const IS_POPUP = __IS_POPUP__;
    const connPill = document.getElementById("conn-pill");
    const connText = document.getElementById("conn-text");
    const tabsEl = document.getElementById("status-tabs");
    const searchEl = document.getElementById("order-search");
    const refreshBtn = document.getElementById("orders-refresh-btn");
    const popupBtn = document.getElementById("orders-popup-btn");
    const settingsBtn = document.getElementById("orders-settings-btn");
    const errorEl = document.getElementById("orders-error");
    const chipsEl = document.getElementById("orders-chips");
    const updatedEl = document.getElementById("orders-updated");
    const listEl = document.getElementById("orders-list");

    let activeFilter = "open";
    let allOrders = [];
    let isLoggedIn = false;
    let isBusy = false;
    let pollTimer = null;
    let lastUpdated = "";

    function el(tag, className, text) {
      const node = document.createElement(tag);
      if (className) node.className = className;
      if (text !== undefined && text !== null) node.textContent = String(text);
      return node;
    }

    function startPoll() {
      if (pollTimer !== null || !window.orca) return;
      pollTimer = setInterval(() => {
        orca.postMessage({ type: "poll" });
      }, 120);
    }

    function stopPoll() {
      if (pollTimer !== null) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
    }

    function setBusy(busy) {
      isBusy = busy;
      refreshBtn.disabled = busy || !isLoggedIn;
      refreshBtn.textContent = busy ? "Lädt..." : "↻ Aktualisieren";
      if (busy) startPoll();
      else stopPoll();
    }

    function filterOrders() {
      const q = searchEl.value.trim().toLowerCase();
      return allOrders.filter((o) => {
        if (activeFilter === "open" && o.status !== "open") return false;
        if (activeFilter === "active" && o.status !== "active") return false;
        if (activeFilter === "open_active" && o.status !== "open" && o.status !== "active") return false;
        if (!q) return true;
        const hay = [o.order_number, o.title, o.customer_name, o.device_name, o.material_label, o.notes]
          .filter(Boolean)
          .join(" ")
          .toLowerCase();
        return hay.includes(q);
      });
    }

    function render() {
      const openCount = allOrders.filter((o) => o.status === "open").length;
      const activeCount = allOrders.filter((o) => o.status === "active").length;
      const shown = filterOrders();

      chipsEl.replaceChildren(
        el("span", "chip", `Offen: ${openCount}`),
        el("span", "chip", `In Arbeit: ${activeCount}`),
        el("span", "chip", `Angezeigt: ${shown.length}`)
      );
      updatedEl.textContent = lastUpdated ? `Stand: ${lastUpdated}` : (isLoggedIn ? "Verbunden" : "Nicht angemeldet");

      if (!isLoggedIn) {
        const empty = el("div", "empty");
        empty.appendChild(el("div", "", "Noch kein ForgeBase-Server verbunden."));
        if (!IS_POPUP) {
          const setupBtn = el("button", "primary", "⚙ ForgeBase konfigurieren & anmelden");
          setupBtn.type = "button";
          setupBtn.addEventListener("click", () => {
            if (window.orca) orca.postMessage({ type: "open_settings" });
          });
          empty.appendChild(setupBtn);
        }
        listEl.replaceChildren(empty);
        return;
      }

      if (shown.length === 0) {
        listEl.replaceChildren(el("div", "empty", "Keine passenden 3D-Druck-Aufträge in dieser Ansicht gefunden."));
        return;
      }

      const grid = el("div", "grid");
      for (const o of shown) {
        const card = el("article", "card");
        const top = el("div", "card-top");
        const left = el("div");
        left.appendChild(el("div", "order-num", `${o.order_number} · ${o.quantity}×`));
        left.appendChild(el("div", "order-title", o.title));
        top.appendChild(left);

        const badges = el("div", "badges");
        if (o.priority === "urgent" || o.priority === "high") {
          badges.appendChild(el("span", `badge pr-${o.priority}`, o.priority_label));
        }
        badges.appendChild(el("span", `badge st-${o.status}`, o.status_label));
        top.appendChild(badges);
        card.appendChild(top);

        const meta = el("div", "meta-grid");
        const addMeta = (label, value) => {
          const box = el("div");
          box.appendChild(el("div", "meta-label", label));
          box.appendChild(el("div", "", value || "–"));
          meta.appendChild(box);
        };
        addMeta("Kunde", o.customer_name);
        addMeta("Fällig am", o.due_label);
        addMeta("Drucker", o.device_name || "Noch offen");
        addMeta("Material", o.material_label);
        if (o.hours_label || o.grams_label) {
          addMeta("Druckzeit (geschätzt)", o.hours_label);
          addMeta("Filament (geschätzt)", o.grams_label);
        }
        card.appendChild(meta);

        if (o.notes) {
          card.appendChild(el("div", "notes", o.notes));
        }
        grid.appendChild(card);
      }
      listEl.replaceChildren(grid);
    }

    if (window.orca) {
      orca.onMessage((msg) => {
        if (!msg || msg.type !== "orders_state") return;
        isLoggedIn = Boolean(msg.logged_in);
        connPill.classList.toggle("connected", isLoggedIn);
        connText.textContent = isLoggedIn
          ? `Verbunden · ${msg.server_url || ""} (${msg.username || "Benutzer"})`
          : "Nicht verbunden";
        if (Array.isArray(msg.orders)) allOrders = msg.orders;
        lastUpdated = msg.updated_at || "";
        if (msg.error) {
          errorEl.textContent = msg.error;
          errorEl.classList.remove("hidden");
        } else {
          errorEl.textContent = "";
          errorEl.classList.add("hidden");
        }
        setBusy(Boolean(msg.busy));
        render();
      });

      tabsEl.addEventListener("click", (e) => {
        const btn = e.target.closest("button[data-filter]");
        if (!btn) return;
        activeFilter = btn.dataset.filter;
        for (const b of tabsEl.querySelectorAll("button[data-filter]")) {
          b.classList.toggle("active", b === btn);
        }
        render();
      });

      searchEl.addEventListener("input", () => render());
      refreshBtn.addEventListener("click", () => {
        if (isBusy) return;
        setBusy(true);
        orca.postMessage({ type: "refresh" });
      });

      if (popupBtn) {
        popupBtn.addEventListener("click", () => {
          orca.postMessage({ type: "open_orders_popup" });
        });
      }
      if (settingsBtn) {
        settingsBtn.addEventListener("click", () => {
          orca.postMessage({ type: "open_settings" });
        });
      }

      orca.postMessage({ type: "ready" });
    }
  </script>
</body>
</html>
""".replace("__COMMON_CSS__", COMMON_CSS)


def build_orders_html(is_popup: bool) -> str:
    """Render Orders UI for either the main 'Aufträge' tab or the detached popup window."""
    popup_btn = "" if is_popup else '<button id="orders-popup-btn" class="primary" type="button">Aufträge-Popup öffnen</button>'
    settings_btn = "" if is_popup else '<button id="orders-settings-btn" class="icon-btn" type="button" title="ForgeBase konfigurieren & Login">⚙ Konfigurieren</button>'
    return (
        ORDERS_VIEW_TEMPLATE.replace("__IS_POPUP__", "true" if is_popup else "false")
        .replace("__POPUP_BTN__", popup_btn)
        .replace("__SETTINGS_BTN__", settings_btn)
    )


SETTINGS_WINDOW_HTML = r"""<!doctype html>
<html lang="de">
<head>
  <meta charset="utf-8" />
  <style>
__COMMON_CSS__
    body { padding: 16px 18px 20px; }
    .form-box { display: flex; flex-direction: column; gap: 12px; }
    .field { display: flex; flex-direction: column; gap: 4px; }
    .field label {
      font-size: 11px;
      font-weight: 600;
      color: var(--orca-muted, #a1a1aa);
      text-transform: uppercase;
      letter-spacing: 0.04em;
    }
    .row-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
    .actions { display: flex; flex-wrap: wrap; gap: 8px; justify-content: flex-end; margin-top: 4px; }
  </style>
</head>
<body>
  <div class="shell">
    <div class="topbar">
      <div class="brand">
        <h1>ForgeBase Einstellungen &amp; Login</h1>
        <span id="cfg-pill" class="conn-pill"><span class="dot"></span><span id="cfg-status">Nicht verbunden</span></span>
      </div>
    </div>

    <div id="cfg-msg" class="alert hidden"></div>

    <form id="cfg-form" class="card form-box">
      <div class="field">
        <label for="cfg-url">ForgeBase Server-URL</label>
        <input id="cfg-url" type="text" placeholder="z. B. http://localhost:8000 oder http://192.168.178.10:8000" required />
      </div>

      <div class="row-2">
        <div class="field">
          <label for="cfg-user">Benutzername</label>
          <input id="cfg-user" type="text" placeholder="Benutzername" required />
        </div>
        <div class="field">
          <label for="cfg-pass">Passwort <span id="pass-opt" class="hint"></span></label>
          <input id="cfg-pass" type="password" placeholder="Passwort für Login" />
        </div>
      </div>

      <div class="row-2">
        <label class="check-label">
          <input id="cfg-monitor-only" type="checkbox" checked />
          <span>Nur Monitor-Geräte anzeigen</span>
        </label>
        <label class="check-label">
          <span>Auto-Refresh:</span>
          <select id="cfg-auto">
            <option value="0">Aus</option>
            <option value="5">5s</option>
            <option value="10">10s</option>
            <option value="30">30s</option>
          </select>
        </label>
      </div>

      <div class="hint">
        Server-URL und Session-Token werden lokal in Orcas Plugin-Konfiguration gespeichert (Passwort wird nicht gespeichert).
      </div>

      <div class="actions">
        <button id="cfg-logout" class="danger hidden" type="button">Abmelden</button>
        <button id="cfg-close" type="button">Schließen</button>
        <button id="cfg-save" class="primary" type="submit">Speichern &amp; Verbinden</button>
      </div>
    </form>
  </div>

  <script>
    const pillEl = document.getElementById("cfg-pill");
    const statusEl = document.getElementById("cfg-status");
    const msgEl = document.getElementById("cfg-msg");
    const formEl = document.getElementById("cfg-form");
    const urlEl = document.getElementById("cfg-url");
    const userEl = document.getElementById("cfg-user");
    const passEl = document.getElementById("cfg-pass");
    const passOptEl = document.getElementById("pass-opt");
    const monEl = document.getElementById("cfg-monitor-only");
    const autoEl = document.getElementById("cfg-auto");
    const logoutBtn = document.getElementById("cfg-logout");
    const closeBtn = document.getElementById("cfg-close");
    const saveBtn = document.getElementById("cfg-save");

    let pollTimer = null;
    let isBusy = false;

    function startPoll() {
      if (pollTimer !== null || !window.orca) return;
      pollTimer = setInterval(() => {
        orca.postMessage({ type: "poll" });
      }, 120);
    }

    function stopPoll() {
      if (pollTimer !== null) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
    }

    function setBusy(busy) {
      isBusy = busy;
      saveBtn.disabled = busy;
      saveBtn.textContent = busy ? "Prüfe..." : "Speichern & Verbinden";
      if (busy) startPoll();
      else stopPoll();
    }

    function showNotice(text, isOk) {
      if (!text) {
        msgEl.classList.add("hidden");
        msgEl.textContent = "";
        return;
      }
      msgEl.textContent = text;
      msgEl.className = isOk ? "alert ok" : "alert";
    }

    if (window.orca) {
      orca.onMessage((data) => {
        if (!data || data.type !== "settings_state") return;
        const cfg = data.config || {};
        if (!urlEl.matches(":focus")) urlEl.value = cfg.server_url || "";
        if (!userEl.matches(":focus")) userEl.value = cfg.username || "";
        monEl.checked = Boolean(cfg.monitor_only);
        autoEl.value = String(cfg.auto_refresh_sec ?? 10);

        const loggedIn = Boolean(data.logged_in);
        pillEl.classList.toggle("connected", loggedIn);
        statusEl.textContent = loggedIn ? `Verbunden (${cfg.username || "Benutzer"})` : "Nicht verbunden";
        logoutBtn.classList.toggle("hidden", !loggedIn);
        passOptEl.textContent = loggedIn ? "(optional)" : "";

        if (data.error) showNotice(data.error, false);
        else if (data.notice) showNotice(data.notice, true);
        else showNotice("", false);

        setBusy(Boolean(data.busy));
      });

      formEl.addEventListener("submit", (e) => {
        e.preventDefault();
        if (isBusy) return;
        showNotice("", false);
        setBusy(true);
        orca.postMessage({
          type: "save_settings",
          server_url: urlEl.value,
          username: userEl.value,
          password: passEl.value,
          monitor_only: monEl.checked,
          auto_refresh_sec: Number(autoEl.value) || 0,
        });
        passEl.value = "";
      });

      logoutBtn.addEventListener("click", () => {
        orca.postMessage({ type: "logout" });
      });

      closeBtn.addEventListener("click", () => {
        orca.close();
      });

      orca.postMessage({ type: "ready" });
    }
  </script>
</body>
</html>
""".replace("__COMMON_CSS__", COMMON_CSS)


CONFIG_UI_HTML = r"""<!doctype html>
<html lang="de">
<head>
  <meta charset="utf-8" />
  <style>
__COMMON_CSS__
    body { padding: 14px; }
    .form-box { display: flex; flex-direction: column; gap: 10px; }
    .field { display: flex; flex-direction: column; gap: 4px; }
    .field label { font-size: 11px; font-weight: 600; color: var(--orca-muted, #a1a1aa); text-transform: uppercase; }
    .row-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
    .actions { display: flex; gap: 8px; justify-content: flex-end; }
  </style>
</head>
<body>
  <div class="shell">
    <div id="cui-msg" class="alert ok hidden"></div>
    <form id="cui-form" class="card form-box">
      <div class="field">
        <label for="cui-url">ForgeBase Server-URL</label>
        <input id="cui-url" type="text" placeholder="http://localhost:8000" />
      </div>
      <div class="field">
        <label for="cui-user">Benutzername</label>
        <input id="cui-user" type="text" placeholder="Benutzername" />
      </div>
      <div class="row-2">
        <label class="check-label">
          <input id="cui-mon" type="checkbox" />
          <span>Nur Monitor-Geräte</span>
        </label>
        <label class="check-label">
          <span>Auto-Refresh:</span>
          <select id="cui-auto">
            <option value="0">Aus</option>
            <option value="5">5s</option>
            <option value="10">10s</option>
            <option value="30">30s</option>
          </select>
        </label>
      </div>
      <div class="hint">Zum Anmelden mit Passwort im Tab „ForgeBase“ oder „Aufträge“ auf ⚙ Konfigurieren klicken (bzw. unter Plugins → „ForgeBase Einstellungen“ → Run).</div>
      <div class="actions">
        <button id="cui-reset-token" class="danger" type="button">Session zurücksetzen</button>
        <button class="primary" type="submit">Speichern</button>
      </div>
    </form>
  </div>
  <script>
    let baseCfg = {};
    try {
      const raw = window.orca.getConfig();
      baseCfg = typeof raw === "string" ? JSON.parse(raw || "{}") : (raw || {});
    } catch (e) {
      baseCfg = {};
    }
    const urlEl = document.getElementById("cui-url");
    const userEl = document.getElementById("cui-user");
    const monEl = document.getElementById("cui-mon");
    const autoEl = document.getElementById("cui-auto");
    const msgEl = document.getElementById("cui-msg");

    urlEl.value = baseCfg.server_url || "";
    userEl.value = baseCfg.username || "";
    monEl.checked = baseCfg.monitor_only !== false;
    autoEl.value = String(baseCfg.auto_refresh_sec ?? 10);

    function showOk(txt) {
      msgEl.textContent = txt;
      msgEl.className = "alert ok";
    }

    document.getElementById("cui-form").addEventListener("submit", (e) => {
      e.preventDefault();
      const nextUrl = urlEl.value.trim();
      const nextUser = userEl.value.trim();
      const changedAuth = nextUrl !== (baseCfg.server_url || "") || nextUser !== (baseCfg.username || "");
      const updated = Object.assign({}, baseCfg, {
        server_url: nextUrl,
        username: nextUser,
        access_token: changedAuth ? "" : (baseCfg.access_token || ""),
        monitor_only: monEl.checked,
        auto_refresh_sec: Number(autoEl.value) || 0,
      });
      baseCfg = updated;
      window.orca.saveConfig(updated);
      showOk("Einstellungen gespeichert.");
    });

    document.getElementById("cui-reset-token").addEventListener("click", () => {
      baseCfg = Object.assign({}, baseCfg, { access_token: "" });
      window.orca.saveConfig(baseCfg);
      showOk("Session-Token gelöscht.");
    });
  </script>
</body>
</html>
""".replace("__COMMON_CSS__", COMMON_CSS)


_SHARED_STATUS = {
    "logged_in": False,
    "server_url": "",
    "username": "",
    "total": 0,
    "online": 0,
    "printing": 0,
    "open_orders": None,
}
_PAGE_INSTANCE = None
_ORDERS_PAGE_INSTANCE = None


GCODE_ASSIGN_WINDOW_HTML = """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>ForgeBase – Fertigungspaket an Auftrag senden</title>
<style>
  :root {
    --bg: #0f172a;
    --card: #1e293b;
    --border: rgba(148, 163, 184, 0.25);
    --text: #f8fafc;
    --muted: #94a3b8;
    --accent: #2563eb;
    --accent-hover: #1d4ed8;
    --ok: #34d399;
    --warn: #fbbf24;
    --err: #fb7185;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    display: flex;
    flex-direction: column;
    height: 100vh;
    overflow: hidden;
  }
  header {
    padding: 12px 16px;
    background: var(--card);
    border-bottom: 1px solid var(--border);
  }
  h1 { margin: 0; font-size: 14px; font-weight: 700; display: flex; align-items: center; gap: 8px; }
  .header-actions { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  .file-pick-lbl {
    margin: 0; padding: 4px 9px; border-radius: 8px;
    border: 1px solid rgba(148,163,184,0.3); background: #0f172a;
    color: #cbd5e1; font-size: 11px; font-weight: 600; cursor: pointer;
    display: inline-flex; align-items: center; gap: 4px;
  }
  .file-pick-lbl:hover { border-color: #60a5fa; color: #f8fafc; }
  .meta { margin-top: 6px; font-size: 11px; color: var(--muted); display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
  .pill {
    display: inline-flex; align-items: center; gap: 4px;
    padding: 2px 8px; border-radius: 999px;
    background: rgba(59, 130, 246, 0.14); border: 1px solid rgba(59, 130, 246, 0.35);
    color: #93c5fd; font-family: ui-monospace, monospace; font-size: 10px; font-weight: 700;
  }
  .pill.ok {
    background: rgba(16, 185, 129, 0.14); border-color: rgba(52, 211, 153, 0.4); color: #34d399;
  }
  .pill.warn {
    background: rgba(251, 191, 36, 0.14); border-color: rgba(251, 191, 36, 0.4); color: #fbbf24;
  }
  .proj-bar {
    margin-top: 7px; padding: 6px 10px; border-radius: 9px;
    background: rgba(15, 23, 42, 0.7); border: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
    font-size: 11px;
  }
  .proj-check {
    display: inline-flex; align-items: center; gap: 6px; margin: 0; cursor: pointer;
    color: #e2e8f0; font-size: 11px; font-weight: 600;
  }
  .proj-check input[type="checkbox"] { width: auto; margin: 0; padding: 0; accent-color: #2563eb; }
  .proj-status { font-size: 11px; color: var(--muted); }
  .proj-status.ok { color: #34d399; }
  .proj-status.warn { color: #fbbf24; }
  main {
    flex: 1; overflow-y: auto; display: flex; flex-direction: column;
    padding: 10px 16px; gap: 8px;
  }
  input, select {
    width: 100%; padding: 7px 10px; border-radius: 9px;
    border: 1px solid var(--border); background: var(--card); color: var(--text);
    font-size: 12px; outline: none;
  }
  input:focus, select:focus { border-color: #3b82f6; }
  label { display: block; font-size: 11px; font-weight: 600; color: #cbd5e1; margin-bottom: 3px; }
  .orders-list {
    flex: 1; min-height: 115px; max-height: 210px; overflow-y: auto;
    border: 1px solid var(--border); border-radius: 11px; background: var(--card);
    padding: 6px; display: flex; flex-direction: column; gap: 5px;
  }
  .order-item {
    padding: 7px 10px; border-radius: 8px; border: 1px solid transparent;
    cursor: pointer; transition: background .12s, border-color .12s;
  }
  .order-item:hover { background: rgba(148, 163, 184, 0.12); }
  .order-item.selected { background: rgba(37, 99, 235, 0.22); border-color: rgba(59, 130, 246, 0.65); }
  .order-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: 12px; font-weight: 700; }
  .order-sub { font-size: 11px; color: var(--muted); margin-top: 3px; display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
  .printer-tag {
    display: inline-flex; align-items: center; gap: 4px;
    padding: 1px 7px; border-radius: 999px; font-size: 10px; font-weight: 700;
    background: rgba(59, 130, 246, 0.16); border: 1px solid rgba(59, 130, 246, 0.38); color: #93c5fd;
  }
  .printer-tag.match {
    background: rgba(16, 185, 129, 0.18); border-color: rgba(52, 211, 153, 0.5); color: #34d399;
  }
  .printer-tag.none {
    background: rgba(148, 163, 184, 0.12); border-color: rgba(148, 163, 184, 0.25); color: #94a3b8; font-weight: 600;
  }
  .st-active { color: #60a5fa; font-size: 10px; font-weight: 700; }
  .st-open { color: #94a3b8; font-size: 10px; font-weight: 700; }
  .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
  .hidden { display: none !important; }
  .status-msg { font-size: 11px; min-height: 16px; color: var(--muted); line-height: 1.35; }
  .status-msg.ok { color: var(--ok); font-weight: 600; }
  .status-msg.err { color: var(--err); font-weight: 600; }
  .profile-confirm {
    padding: 7px 10px; border-radius: 9px;
    background: rgba(16, 185, 129, 0.14); border: 1px solid rgba(52, 211, 153, 0.45);
    color: #a7f3d0; font-size: 11px; font-weight: 600;
  }
  footer {
    padding: 11px 16px; background: var(--card); border-top: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
  }
  .footer-right { display: flex; align-items: center; gap: 8px; }
  button {
    padding: 8px 14px; border-radius: 10px; border: 1px solid var(--border);
    font-size: 12px; font-weight: 600; cursor: pointer;
  }
  .btn-skip { background: #334155; color: #f8fafc; }
  .btn-skip:hover { background: #475569; }
  .btn-slice { background: rgba(245, 158, 11, 0.18); border-color: rgba(251, 191, 36, 0.45); color: #fde68a; }
  .btn-slice:hover { background: rgba(245, 158, 11, 0.28); }
  .btn-send { background: var(--accent); border-color: var(--accent); color: #fff; }
  .btn-send:hover { background: var(--accent-hover); }
  .btn-send:disabled { opacity: 0.45; cursor: not-allowed; }
  .link-btn {
    background: transparent; border: none; padding: 0 4px; color: #93c5fd;
    font-size: 11px; font-weight: 600; cursor: pointer; text-decoration: underline;
  }
  .plates-box {
    margin-top: 7px; padding: 6px 8px; border-radius: 9px;
    background: rgba(15, 23, 42, 0.72); border: 1px solid var(--border);
    display: flex; flex-direction: column; gap: 4px; max-height: 108px; overflow-y: auto;
  }
  .plates-head {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    font-size: 10.5px; color: var(--muted); font-weight: 600;
  }
  .plate-row {
    display: flex; align-items: center; justify-content: space-between; gap: 6px;
    padding: 3px 6px; border-radius: 6px; background: rgba(30, 41, 59, 0.75);
    font-size: 11px;
  }
  .plate-left {
    display: inline-flex; align-items: center; gap: 6px; min-width: 0; cursor: pointer; margin: 0;
    color: #e2e8f0; font-weight: 600;
  }
  .plate-left input[type="checkbox"] { width: auto; margin: 0; padding: 0; accent-color: #2563eb; }
  .plate-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 240px; font-family: ui-monospace, monospace; font-size: 10.5px; }
  .plate-right { display: inline-flex; align-items: center; gap: 5px; flex-shrink: 0; font-size: 10px; color: var(--muted); font-family: ui-monospace, monospace; }
  .plate-rm {
    background: transparent; border: none; color: #94a3b8; cursor: pointer; padding: 0 4px; font-size: 12px; line-height: 1;
  }
  .plate-rm:hover { color: #fb7185; }
</style>
</head>
<body>
  <header>
    <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
      <h1>⚡ ForgeBase · Fertigungspaket an Auftrag senden</h1>
      <div class="header-actions">
        <label class="file-pick-lbl" title="Geslicete G-Code oder .gcode.3mf manuell wählen">
          📄 G-Code wählen
          <input id="manualFileInput" type="file" accept=".gcode,.gco,.bgcode,.3mf" style="display:none;" />
        </label>
        <label class="file-pick-lbl" title="Vorbereitete Orca Projekt-.3mf manuell wählen">
          📦 Projekt-.3mf wählen
          <input id="manualProjectInput" type="file" accept=".3mf" style="display:none;" />
        </label>
      </div>
    </div>
    <div id="fileMeta" class="meta">Lade Slicer-Infos…</div>
    <div id="platesBox" class="plates-box hidden">
      <div class="plates-head">
        <span id="platesTitle">Erfasste Druckplatten</span>
        <button id="clearPlatesBtn" type="button" class="link-btn">Alle verwerfen</button>
      </div>
      <div id="platesRows"></div>
    </div>
    <div class="proj-bar">
      <label class="proj-check">
        <input id="includeProjectChk" type="checkbox" checked />
        <span>Projekt-.3mf mitsenden (Modell / CAD Daten + Profil-Steckbrief)</span>
      </label>
      <div style="display:flex;align-items:center;gap:6px;">
        <span id="projectStatusText" class="proj-status">Prüfe Projekt-.3mf…</span>
        <button id="clearManualProjBtn" type="button" class="link-btn hidden">Zurücksetzen</button>
      </div>
    </div>
  </header>
  <main>
    <div>
      <input id="searchInput" type="text" placeholder="Auftrag suchen (Nummer, Titel, Kunde, Drucker)…" />
    </div>
    <div id="ordersList" class="orders-list"></div>

    <div>
      <label for="uploadTargetSelect">Ziel in ForgeBase (OrcaSlicer-Weiche)</label>
      <select id="uploadTargetSelect">
        <option value="single_slices">Einzel-Slices (1-Stück-Kalkulation)</option>
        <option value="production_plates">Fertigungsplatten (finale Druckplatte)</option>
      </select>
      <div id="targetOverrideHint" class="profile-confirm hidden" style="margin-top:6px;"></div>
    </div>

    <div id="popupPlatePosWrap">
      <label id="popupPlatePosHeading">Position(en) &amp; Stückzahl auf dieser Platte</label>
      <div id="popupPlatePosRows" style="display:flex;flex-direction:column;gap:6px;margin-top:4px;max-height:210px;overflow-y:auto;padding:8px;border-radius:10px;background:#0f172a;border:1px solid #334155;"></div>
    </div>

    <div class="grid-2">
      <div id="popupPosFieldWrap" class="hidden">
        <label for="posSelect">Position im Auftrag</label>
        <select id="posSelect"></select>
      </div>
      <div>
        <label for="folderSelect">Ziel-Ordner (Modell / CAD Daten)</label>
        <select id="folderSelect"></select>
      </div>
    </div>

    <div id="newFolderWrap" class="hidden">
      <label for="newFolderInput">Neuer Modell-Ordner (wird direkt angelegt)</label>
      <input id="newFolderInput" type="text" placeholder="z. B. Raumschiff, MiniKatze, Baugruppe A…" />
    </div>

    <div id="replaceWrap" class="hidden">
      <label for="replaceSelect">Bestehende Datei ersetzen (optional · Rev. +1)</label>
      <select id="replaceSelect"></select>
    </div>

    <div class="grid-2">
      <div>
        <label for="filenameInput">Dateiname (Einzel-Slice / Fertigungsplatte)</label>
        <input id="filenameInput" type="text" placeholder="druckjob.gcode" />
      </div>
      <div>
        <label for="noteInput">Notiz / Revision (optional)</label>
        <input id="noteInput" type="text" placeholder="z. B. Platte 1, 0.2mm PLA Schwarz…" />
      </div>
    </div>

    <div id="profileConfirmBox" class="profile-confirm hidden"></div>
    <div id="statusMsg" class="status-msg">Lade Aufträge aus ForgeBase…</div>
  </main>
  <footer>
    <button id="skipBtn" type="button" class="btn-skip">Kein Auftrag (Überspringen)</button>
    <div class="footer-right">
      <button id="sliceBtn" type="button" class="btn-slice hidden">Platte slicen</button>
      <button id="sendBtn" type="button" class="btn-send" disabled>An ForgeBase senden</button>
    </div>
  </footer>

<script>
  let allOrders = [];
  let selectedOrderId = null;
  let busy = false;
  let currentPrinterModel = "";
  let hasCapturedFile = false;
  let capturedPlates = [];
  let selectedPlateKeys = new Set();
  let knownPlateKeys = new Set();

  const fileMetaEl = document.getElementById("fileMeta");
  const platesBox = document.getElementById("platesBox");
  const platesTitle = document.getElementById("platesTitle");
  const platesRows = document.getElementById("platesRows");
  const clearPlatesBtn = document.getElementById("clearPlatesBtn");
  const projectStatusText = document.getElementById("projectStatusText");
  const includeProjectChk = document.getElementById("includeProjectChk");
  const clearManualProjBtn = document.getElementById("clearManualProjBtn");
  const searchInput = document.getElementById("searchInput");
  const ordersListEl = document.getElementById("ordersList");
  const posSelect = document.getElementById("posSelect");
  const uploadTargetSelect = document.getElementById("uploadTargetSelect");
  const targetOverrideHint = document.getElementById("targetOverrideHint");
  const folderSelect = document.getElementById("folderSelect");
  const newFolderWrap = document.getElementById("newFolderWrap");
  const newFolderInput = document.getElementById("newFolderInput");
  const replaceWrap = document.getElementById("replaceWrap");
  const replaceSelect = document.getElementById("replaceSelect");
  const filenameInput = document.getElementById("filenameInput");
  const noteInput = document.getElementById("noteInput");
  const profileConfirmBox = document.getElementById("profileConfirmBox");
  const statusMsg = document.getElementById("statusMsg");
  const skipBtn = document.getElementById("skipBtn");
  const sliceBtn = document.getElementById("sliceBtn");
  const sendBtn = document.getElementById("sendBtn");
  const manualFileInput = document.getElementById("manualFileInput");
  const manualProjectInput = document.getElementById("manualProjectInput");

  if (manualFileInput) {
    manualFileInput.addEventListener("change", (ev) => {
      const f = ev.target.files && ev.target.files[0];
      if (!f) return;
      const reader = new FileReader();
      reader.onload = () => {
        const res = String(reader.result || "");
        const b64 = res.includes(",") ? res.split(",", 2)[1] : "";
        if (b64 && window.orca) {
          orca.postMessage({ type: "set_manual_gcode", filename: f.name, content_b64: b64 });
        }
      };
      reader.readAsDataURL(f);
      ev.target.value = "";
    });
  }

  if (manualProjectInput) {
    manualProjectInput.addEventListener("change", (ev) => {
      const f = ev.target.files && ev.target.files[0];
      if (!f) return;
      const reader = new FileReader();
      reader.onload = () => {
        const res = String(reader.result || "");
        const b64 = res.includes(",") ? res.split(",", 2)[1] : "";
        if (b64 && window.orca) {
          includeProjectChk.checked = true;
          orca.postMessage({ type: "set_manual_project_3mf", filename: f.name, content_b64: b64 });
        }
      };
      reader.readAsDataURL(f);
      ev.target.value = "";
    });
  }

  if (clearManualProjBtn) {
    clearManualProjBtn.addEventListener("click", () => {
      if (window.orca) orca.postMessage({ type: "clear_manual_project_3mf" });
    });
  }

  if (clearPlatesBtn) {
    clearPlatesBtn.addEventListener("click", () => {
      selectedPlateKeys.clear();
      knownPlateKeys.clear();
      if (window.orca) orca.postMessage({ type: "clear_plates" });
    });
  }

  function getSelectedPlates() {
    if (!Array.isArray(capturedPlates) || capturedPlates.length === 0) return [];
    return capturedPlates.filter((p) => selectedPlateKeys.has(p.plate_key));
  }

  function syncMultiPlateUi() {
    const chosen = getSelectedPlates();
    const multi = chosen.length > 1;
    if (filenameInput) {
      filenameInput.disabled = multi;
      if (multi) {
        filenameInput.value = "";
        filenameInput.placeholder = `Dateinamen der ${chosen.length} gewählten Platten werden verwendet`;
      } else {
        filenameInput.placeholder = "druckjob.gcode";
        if (chosen.length === 1 && !filenameInput.value) {
          filenameInput.value = chosen[0].filename || "";
        }
      }
    }
    if (replaceWrap && multi) {
      replaceWrap.classList.add("hidden");
      if (replaceSelect) replaceSelect.value = "";
    }
    if (!busy) {
      sendBtn.textContent = multi
        ? `${chosen.length} Platten an ForgeBase senden`
        : "An ForgeBase senden";
      sendBtn.disabled = !selectedOrderId || chosen.length === 0;
    }
  }

  function renderPlatesList() {
    if (!platesBox || !platesRows) return;
    if (!Array.isArray(capturedPlates) || capturedPlates.length <= 1) {
      platesBox.classList.add("hidden");
      syncMultiPlateUi();
      return;
    }
    platesBox.classList.remove("hidden");
    const chosenCount = getSelectedPlates().length;
    platesTitle.textContent = `Erfasste Druckplatten (${chosenCount}/${capturedPlates.length} ausgewählt)`;
    platesRows.innerHTML = "";
    capturedPlates.forEach((p) => {
      const row = document.createElement("div");
      row.className = "plate-row";
      const lbl = document.createElement("label");
      lbl.className = "plate-left";
      const chk = document.createElement("input");
      chk.type = "checkbox";
      chk.checked = selectedPlateKeys.has(p.plate_key);
      chk.addEventListener("change", () => {
        if (chk.checked) selectedPlateKeys.add(p.plate_key);
        else selectedPlateKeys.delete(p.plate_key);
        renderPlatesList();
      });
      lbl.appendChild(chk);
      const tag = document.createElement("span");
      tag.textContent = p.plate_label || `Platte ${p.plate_index || "?"}`;
      lbl.appendChild(tag);
      const fn = document.createElement("span");
      fn.className = "plate-name";
      fn.title = p.filename || "";
      fn.textContent = p.filename || "";
      lbl.appendChild(fn);
      row.appendChild(lbl);

      const right = document.createElement("span");
      right.className = "plate-right";
      const bits = [];
      if (p.meta && p.meta.weight_g) bits.push(`${p.meta.weight_g} g`);
      if (p.meta && p.meta.print_time) bits.push(p.meta.print_time);
      if (p.sent_to) bits.push(`✓ ${p.sent_to}`);
      right.appendChild(document.createTextNode(bits.join(" · ")));

      const rm = document.createElement("button");
      rm.type = "button";
      rm.className = "plate-rm";
      rm.title = "Platte aus Liste entfernen";
      rm.textContent = "×";
      rm.addEventListener("click", () => {
        selectedPlateKeys.delete(p.plate_key);
        if (window.orca) orca.postMessage({ type: "remove_plate", plate_key: p.plate_key });
      });
      right.appendChild(rm);
      row.appendChild(right);
      platesRows.appendChild(row);
    });
    const curPopupOrder = allOrders.find((o) => o.id === selectedOrderId) || null;
    if (curPopupOrder) renderPopupPlatePositions(curPopupOrder);
    syncMultiPlateUi();
  }

  if (sliceBtn) {
    sliceBtn.addEventListener("click", () => {
      if (window.orca) orca.postMessage({ type: "trigger_slice" });
    });
  }

  function syncFolderUI() {
    const isNew = folderSelect.value === "__new__";
    newFolderWrap.classList.toggle("hidden", !isNew || !includeProjectChk.checked);
    folderSelect.disabled = !includeProjectChk.checked;
  }

  folderSelect.addEventListener("change", syncFolderUI);
  includeProjectChk.addEventListener("change", syncFolderUI);

  function fmtSize(bytes) {
    const b = Number(bytes || 0);
    if (b < 1024) return b + " B";
    if (b < 1024 * 1024) return (b / 1024).toFixed(1) + " KB";
    return (b / (1024 * 1024)).toFixed(2) + " MB";
  }

  function getOrderPrinters(order) {
    if (!order || typeof order !== "object") return [];
    if (Array.isArray(order.planned_printers) && order.planned_printers.length > 0) {
      return order.planned_printers.filter(Boolean);
    }
    const out = [];
    const seen = new Set();
    const add = (val) => {
      const s = String(val || "").trim();
      if (!s) return;
      const k = s.toLowerCase();
      if (!seen.has(k)) { seen.add(k); out.push(s); }
    };
    add(order.device_name);
    if (Array.isArray(order.positions)) {
      order.positions.forEach((p) => add(p && p.device_name));
    }
    return out;
  }

  function matchesSlicedPrinter(printers) {
    const model = String(currentPrinterModel || "").trim().toLowerCase();
    if (!model || !Array.isArray(printers) || printers.length === 0) return false;
    return printers.some((p) => {
      const pn = String(p || "").trim().toLowerCase();
      return pn && (pn === model || pn.includes(model) || model.includes(pn));
    });
  }

  function renderOrderDetails(order) {
    // 1. Positionen
    posSelect.innerHTML = "";
    const orderPrinters = getOrderPrinters(order);
    const optNone = document.createElement("option");
    optNone.value = "";
    optNone.textContent = orderPrinters.length > 0
      ? `— Ohne bestimmte Position (Geplant: ${orderPrinters.join(", ")}) —`
      : "— Ohne bestimmte Position (Kein Drucker geplant) —";
    posSelect.appendChild(optNone);
    if (order && Array.isArray(order.positions)) {
      order.positions.forEach((p, idx) => {
        const opt = document.createElement("option");
        opt.value = String(p.id || "");
        const num = "Pos. " + String(idx + 1).padStart(2, "0");
        const plannedDev = String((p && p.device_name) || (order && order.device_name) || "").trim();
        const devLabel = plannedDev ? ` · Drucker: ${plannedDev}` : "";
        opt.textContent = `${num} · ${p.title || "Position"}${devLabel}`;
        posSelect.appendChild(opt);
      });
      posSelect.value = "";
    }

    // 2. Ziel-Ordner (Modell / CAD Daten)
    const prevFolderVal = folderSelect.value;
    folderSelect.innerHTML = "";
    const optRoot = document.createElement("option");
    optRoot.value = "";
    optRoot.textContent = "— Allgemein / Unzugeordnet —";
    folderSelect.appendChild(optRoot);

    const folders = (order && Array.isArray(order.model_folders)) ? order.model_folders : [];
    folders.forEach((fld) => {
      const opt = document.createElement("option");
      opt.value = String(fld.id);
      opt.textContent = `📁 ${fld.name || ("Ordner #" + fld.id)}`;
      folderSelect.appendChild(opt);
    });

    const optNew = document.createElement("option");
    optNew.value = "__new__";
    optNew.textContent = "+ Neuen Modell-Ordner anlegen…";
    folderSelect.appendChild(optNew);

    if (prevFolderVal && Array.from(folderSelect.options).some((o) => o.value === prevFolderVal)) {
      folderSelect.value = prevFolderVal;
    } else {
      folderSelect.value = "";
    }
    syncFolderUI();

    // 3. Bestehende Fertigungsdateien zum optionalen Ersetzen (Rev. +1)
    const mfgFiles = (order && Array.isArray(order.manufacturing_files)) ? order.manufacturing_files : [];
    replaceSelect.innerHTML = "";
    const optNewFile = document.createElement("option");
    optNewFile.value = "";
    optNewFile.textContent = "— Als neue Fertigungsdatei anlegen (Rev. 1) —";
    replaceSelect.appendChild(optNewFile);
    if (mfgFiles.length > 0) {
      mfgFiles.forEach((mf) => {
        const opt = document.createElement("option");
        opt.value = String(mf.id);
        const rev = Number(mf.revision || 1);
        opt.textContent = `↻ ${mf.original_name} (aktuell Rev. ${rev} → Rev. ${rev + 1})`;
        replaceSelect.appendChild(opt);
      });
      replaceWrap.classList.remove("hidden");
    } else {
      replaceWrap.classList.add("hidden");
    }

    // 4. OrcaSlicer-Weiche (Auftrags-Standard übernehmen)
    if (uploadTargetSelect) {
      uploadTargetSelect.value =
        order && order.orca_upload_target === "production_plates"
          ? "production_plates"
          : "single_slices";
    }
    renderPopupPlatePositions(order);
    syncPopupTargetHint();
  }

  function popupNormStr(raw) {
    return String(raw || "")
      .toLowerCase()
      .replace(/\\.(stl|3mf|obj|gcode|gco|bgcode|step|stp)$/gi, "")
      .replace(/[^a-z0-9äöüß]+/gi, " ")
      .trim();
  }

  function computePopupAutoAllocs(order, plate) {
    const allPos = (order && Array.isArray(order.positions)) ? order.positions : [];
    const detected = (plate && Array.isArray(plate.detected_objects)) ? plate.detected_objects : [];
    const qtyByPos = {};
    if (allPos.length === 0 || detected.length === 0) return qtyByPos;
    const prodPositions = allPos.filter((p) => {
      const t = String(p && p.type || "").toLowerCase();
      const ck = String(p && p.category_key || "").toLowerCase();
      return t === "production" || ck === "print_3d" || (!t && !ck);
    });
    const candidates = prodPositions.length > 0 ? prodPositions : allPos;
    detected.forEach((obj) => {
      const objNorm = popupNormStr(obj && obj.name);
      const cnt = Math.max(1, Math.round(Number(obj && obj.count) || 1));
      if (!objNorm) return;
      let best = null;
      let bestScore = 0;
      candidates.forEach((pos) => {
        const posNorm = popupNormStr(pos && pos.title);
        if (!posNorm) return;
        let sc = 0;
        if (posNorm === objNorm) sc = 100;
        else if (posNorm.includes(objNorm) || objNorm.includes(posNorm)) sc = 70;
        if (sc > bestScore) { bestScore = sc; best = pos; }
      });
      if (!best && candidates.length === 1) best = candidates[0];
      if (best && best.id) {
        const pid = String(best.id);
        qtyByPos[pid] = (qtyByPos[pid] || 0) + cnt;
      }
    });
    return qtyByPos;
  }

  function renderPopupPlatePositions(order) {
    const wrap = document.getElementById("popupPlatePosRows");
    if (!wrap) return;
    wrap.innerHTML = "";
    const allPos = (order && Array.isArray(order.positions)) ? order.positions : [];
    if (allPos.length === 0) {
      const empty = document.createElement("div");
      empty.style.fontSize = "11px";
      empty.style.color = "#94a3b8";
      empty.textContent = "Keine Auftragspositionen vorhanden.";
      wrap.appendChild(empty);
      return;
    }
    const chosen = capturedPlates.length > 0 ? getSelectedPlates() : [];
    const platesToRender = chosen.length > 0
      ? chosen
      : [{ plate_key: "__default__", plate_label: "Aktuelle Platte", filename: "", detected_objects: [] }];

    platesToRender.forEach((plate) => {
      const pkey = String(plate.plate_key || "__default__");
      const autoQty = computePopupAutoAllocs(order, plate);
      const detected = Array.isArray(plate.detected_objects) ? plate.detected_objects : [];

      if (platesToRender.length > 1) {
        const hdr = document.createElement("div");
        hdr.style.fontSize = "11px";
        hdr.style.fontWeight = "800";
        hdr.style.color = "#cbd5e1";
        hdr.style.marginTop = "4px";
        hdr.textContent = `${plate.plate_label || "Platte"} · ${plate.filename || ""}`.replace(/\\s*·\\s*$/, "");
        wrap.appendChild(hdr);
      }
      if (detected.length > 0) {
        const det = document.createElement("div");
        det.style.fontSize = "10.5px";
        det.style.color = "#93c5fd";
        det.style.padding = "3px 6px";
        det.style.borderRadius = "6px";
        det.style.background = "rgba(37,99,235,0.14)";
        det.textContent = "Erkannt: " + detected.map((d) => `${Math.max(1, Number(d.count) || 1)}× ${d.name}`).join(" · ");
        wrap.appendChild(det);
      }

      allPos.forEach((p, idx) => {
        const pid = String(p.id || "");
        const initQty = Math.max(0, Math.round(Number(autoQty[pid]) || 0));

        const row = document.createElement("div");
        row.style.display = "flex";
        row.style.alignItems = "center";
        row.style.justifyContent = "space-between";
        row.style.gap = "8px";
        row.style.padding = "4px 6px";
        row.style.borderRadius = "8px";
        row.style.background = initQty > 0 ? "rgba(37,99,235,0.18)" : "#1e293b";

        const left = document.createElement("div");
        left.style.display = "flex";
        left.style.alignItems = "center";
        left.style.gap = "6px";
        left.style.minWidth = "0";
        left.style.flex = "1";

        const chk = document.createElement("input");
        chk.type = "checkbox";
        chk.checked = initQty > 0;

        const lbl = document.createElement("span");
        lbl.style.fontSize = "12px";
        lbl.style.color = "#e2e8f0";
        lbl.style.overflow = "hidden";
        lbl.style.textOverflow = "ellipsis";
        lbl.style.whiteSpace = "nowrap";
        const num = "Pos. " + String(idx + 1).padStart(2, "0");
        const qtyHint = p && p.quantity ? ` (Soll: ${Number(p.quantity)})` : "";
        lbl.textContent = `${num} · ${p.title || "Position"}${qtyHint}`;
        lbl.title = lbl.textContent;

        left.appendChild(chk);
        left.appendChild(lbl);

        const right = document.createElement("div");
        right.style.display = "flex";
        right.style.alignItems = "center";
        right.style.gap = "4px";
        right.style.flexShrink = "0";

        const inp = document.createElement("input");
        inp.type = "number";
        inp.min = "0";
        inp.step = "1";
        inp.value = String(initQty);
        inp.dataset.posId = pid;
        inp.dataset.plateKey = pkey;
        inp.className = "popup-plate-pos-qty";
        inp.style.width = "56px";
        inp.style.padding = "3px 5px";
        inp.style.textAlign = "center";
        inp.style.fontWeight = "700";

        const syncRow = () => {
          const v = Math.max(0, Math.round(Number(inp.value) || 0));
          inp.value = String(v);
          chk.checked = v > 0;
          row.style.background = v > 0 ? "rgba(37,99,235,0.18)" : "#1e293b";
        };
        chk.addEventListener("change", () => {
          inp.value = chk.checked ? String(Math.max(1, Number(inp.value) || 1)) : "0";
          syncRow();
        });
        inp.addEventListener("input", syncRow);

        right.appendChild(inp);
        row.appendChild(left);
        row.appendChild(right);
        wrap.appendChild(row);
      });
    });
  }

  function collectPopupPlateAllocationsMap() {
    const inputs = document.querySelectorAll("#popupPlatePosRows .popup-plate-pos-qty");
    const map = {};
    inputs.forEach((inp) => {
      const pkey = String(inp.dataset.plateKey || "__default__").trim();
      const pid = String(inp.dataset.posId || "").trim();
      const qty = Math.max(0, Math.round(Number(inp.value) || 0));
      if (pid && qty > 0) {
        if (!map[pkey]) map[pkey] = [];
        map[pkey].push({ position_id: pid, quantity: qty });
      }
    });
    return map;
  }

  function collectPopupPlatePositionAllocations() {
    const map = collectPopupPlateAllocationsMap();
    const firstKey = Object.keys(map)[0];
    return firstKey ? map[firstKey] : [];
  }

  function syncPopupTargetHint() {
    const targetVal = uploadTargetSelect ? (uploadTargetSelect.value || "single_slices") : "single_slices";
    const fn = filenameInput ? String(filenameInput.value || "").trim().toLowerCase() : "";
    const isPrefixOverride = fn.startsWith("platte_") || fn.startsWith("end_");
    const isPlatesMode = targetVal === "production_plates" || isPrefixOverride;

    const posWrap = document.getElementById("popupPosFieldWrap");
    const platePosWrap = document.getElementById("popupPlatePosWrap");
    if (posWrap) posWrap.classList.toggle("hidden", isPlatesMode);
    if (platePosWrap) platePosWrap.classList.toggle("hidden", !isPlatesMode);
    const heading = document.getElementById("popupPlatePosHeading");
    if (heading) {
      heading.textContent = "Positionen & Stückzahl auf dieser Platte";
    }

    if (!targetOverrideHint) return;
    if (isPrefixOverride) {
      targetOverrideHint.textContent = "Hinweis: Dateiname beginnt mit PLATTE_ oder END_ → landet automatisch im Tab „Fertigungsplatten“.";
      targetOverrideHint.classList.remove("hidden");
    } else {
      targetOverrideHint.textContent = "";
      targetOverrideHint.classList.add("hidden");
    }
  }
  if (filenameInput) filenameInput.addEventListener("input", syncPopupTargetHint);
  if (uploadTargetSelect) uploadTargetSelect.addEventListener("change", syncPopupTargetHint);

  function renderOrders() {
    const q = (searchInput.value || "").trim().toLowerCase();
    ordersListEl.innerHTML = "";
    const filtered = allOrders.filter((o) => {
      if (!q) return true;
      const printersTxt = getOrderPrinters(o).join(" ");
      const hay = `${o.order_number || ""} ${o.title || ""} ${o.customer_name || ""} ${printersTxt}`.toLowerCase();
      return hay.includes(q);
    });
    if (filtered.length === 0) {
      const empty = document.createElement("div");
      empty.style.padding = "14px";
      empty.style.textAlign = "center";
      empty.style.fontSize = "12px";
      empty.style.color = "#94a3b8";
      empty.textContent = allOrders.length === 0 ? "Keine aktiven/offenen Aufträge gefunden." : "Keine Treffer.";
      ordersListEl.appendChild(empty);
      selectedOrderId = null;
      renderOrderDetails(null);
      sendBtn.disabled = true;
      return;
    }
    if (!filtered.some((o) => o.id === selectedOrderId)) {
      selectedOrderId = filtered[0].id;
    }
    filtered.forEach((o) => {
      const div = document.createElement("div");
      div.className = "order-item" + (o.id === selectedOrderId ? " selected" : "");
      div.onclick = () => {
        selectedOrderId = o.id;
        renderOrders();
      };
      const top = document.createElement("div");
      top.className = "order-top";
      const left = document.createElement("span");
      left.textContent = `${o.order_number || "#" + o.id} — ${o.title || "Ohne Titel"}`;
      const st = document.createElement("span");
      st.className = o.status === "active" ? "st-active" : "st-open";
      st.textContent = o.status === "active" ? "● AKTIV" : "○ OFFEN";
      top.appendChild(left);
      top.appendChild(st);
      div.appendChild(top);
      const sub = document.createElement("div");
      sub.className = "order-sub";
      const printers = getOrderPrinters(o);
      const isMatch = matchesSlicedPrinter(printers);
      const printerTag = document.createElement("span");
      printerTag.className = "printer-tag" + (printers.length === 0 ? " none" : (isMatch ? " match" : ""));
      printerTag.textContent = printers.length > 0
        ? `${isMatch ? "✓ " : "🖨 "}Geplant: ${printers.join(", ")}`
        : "🖨 Geplant: Nicht festgelegt";
      sub.appendChild(printerTag);
      const posCount = Array.isArray(o.positions) ? o.positions.length : 0;
      const fldCount = Array.isArray(o.model_folders) ? o.model_folders.length : 0;
      const infoTxt = [
        o.customer_name,
        `${posCount} Pos.`,
        fldCount > 0 ? `${fldCount} Ordner` : ""
      ].filter(Boolean).join(" · ");
      if (infoTxt) {
        const infoSpan = document.createElement("span");
        infoSpan.textContent = infoTxt;
        sub.appendChild(infoSpan);
      }
      div.appendChild(sub);
      ordersListEl.appendChild(div);
    });
    const current = filtered.find((o) => o.id === selectedOrderId) || null;
    renderOrderDetails(current);
    const chosenCount = capturedPlates.length > 0 ? getSelectedPlates().length : (hasCapturedFile ? 1 : 0);
    sendBtn.disabled = busy || !current || chosenCount === 0;
    syncMultiPlateUi();
  }

  searchInput.addEventListener("input", renderOrders);
  skipBtn.addEventListener("click", () => {
    if (window.orca && typeof orca.close === "function") orca.close();
  });

  sendBtn.addEventListener("click", () => {
    if (busy || !selectedOrderId) return;
    if (!hasCapturedFile) {
      statusMsg.className = "status-msg err";
      statusMsg.textContent = "Bitte zuerst die Platte in OrcaSlicer slicen (oder oben eine G-Code-Datei wählen).";
      return;
    }
    const wantProject = Boolean(includeProjectChk.checked);
    const rawFolder = wantProject ? (folderSelect.value || "") : "";
    const newFolderName = (wantProject && rawFolder === "__new__") ? (newFolderInput.value || "").trim() : "";
    if (wantProject && rawFolder === "__new__" && !newFolderName) {
      statusMsg.className = "status-msg err";
      statusMsg.textContent = "Bitte einen Namen für den neuen Modell-Ordner eingeben.";
      newFolderInput.focus();
      return;
    }
    const folderId = (wantProject && rawFolder && rawFolder !== "__new__") ? rawFolder : "";
    const replaceFileId = replaceSelect ? (replaceSelect.value || "") : "";

    busy = true;
    sendBtn.disabled = true;
    sendBtn.textContent = "Exportiere & sende…";
    profileConfirmBox.classList.add("hidden");
    statusMsg.className = "status-msg";
    const chosenUploadTarget = uploadTargetSelect ? (uploadTargetSelect.value || "single_slices") : "single_slices";
    const popupFnLower = (filenameInput && filenameInput.value ? filenameInput.value : "").trim().toLowerCase();
    const isPopupProdPlateSend =
      chosenUploadTarget === "production_plates" ||
      popupFnLower.startsWith("platte_") ||
      popupFnLower.startsWith("end_");
    const effectivePopupWantProject = isPopupProdPlateSend ? false : wantProject;
    statusMsg.textContent = isPopupProdPlateSend
      ? "Lade Fertigungsplatte an ForgeBase hoch…"
      : effectivePopupWantProject
      ? "Erzeuge temporäre Projekt-.3mf & lade Einzel-Slice + Projekt-.3mf an ForgeBase hoch…"
      : "Lade Einzel-Slice an ForgeBase hoch…";

    const chosenPlates = getSelectedPlates();
    if (capturedPlates.length > 0 && chosenPlates.length === 0) {
      busy = false;
      statusMsg.className = "status-msg err";
      statusMsg.textContent = "Bitte mindestens eine Druckplatte auswählen.";
      syncMultiPlateUi();
      return;
    }
    const popupAllocMap = collectPopupPlateAllocationsMap();
    const popupAllocs = collectPopupPlatePositionAllocations();
    const derivedPopupPosId = popupAllocs.length > 0 ? String(popupAllocs[0].position_id || "") : "";

    orca.postMessage({
      type: "upload_bundle",
      order_id: selectedOrderId,
      upload_target: chosenUploadTarget,
      position_id: derivedPopupPosId,
      position_allocations: popupAllocs,
      plate_allocations_map: popupAllocMap,
      folder_id: isPopupProdPlateSend ? "" : folderId,
      new_folder_name: isPopupProdPlateSend ? "" : newFolderName,
      replace_file_id: isPopupProdPlateSend || chosenPlates.length > 1 ? "" : replaceFileId,
      include_project: effectivePopupWantProject,
      plate_keys: chosenPlates.map((p) => p.plate_key),
      filename: chosenPlates.length > 1 ? "" : (filenameInput && filenameInput.value ? filenameInput.value : "").trim(),
      note: (noteInput.value || "").trim()
    });
  });

  if (window.orca && typeof orca.onMessage === "function") {
    orca.onMessage((msg) => {
      if (!msg || typeof msg !== "object") return;
      if (msg.type === "gcode_state") {
        busy = Boolean(msg.busy);
        const f = msg.file || null;
        const incomingPlates = Array.isArray(msg.plates) ? msg.plates : (f ? [Object.assign({ plate_key: "plate_1", plate_index: 1, plate_label: "Platte 1" }, f)] : []);
        const totals = msg.totals || null;
        capturedPlates = incomingPlates;
        const currentKeys = new Set(capturedPlates.map((p) => p.plate_key));
        for (const k of Array.from(selectedPlateKeys)) {
          if (!currentKeys.has(k)) selectedPlateKeys.delete(k);
        }
        for (const p of capturedPlates) {
          if (!knownPlateKeys.has(p.plate_key)) {
            knownPlateKeys.add(p.plate_key);
            selectedPlateKeys.add(p.plate_key);
          }
        }
        hasCapturedFile = capturedPlates.length > 0;
        fileMetaEl.innerHTML = "";
        if (hasCapturedFile) {
          const addPill = (txt, cls) => {
            const s = document.createElement("span");
            s.className = "pill" + (cls ? (" " + cls) : "");
            s.textContent = txt;
            fileMetaEl.appendChild(s);
          };
          if (capturedPlates.length > 1 && totals) {
            currentPrinterModel = String(totals.printer_model || (f && f.meta && f.meta.printer_model) || "").trim();
            addPill(`${totals.plate_count} Platten (Gesamt)`, "ok");
            if (totals.total_size) addPill(fmtSize(totals.total_size));
            if (totals.total_print_time) addPill("⏱ " + totals.total_print_time);
            if (totals.total_weight_g) addPill("⚖ " + totals.total_weight_g + " g");
            if (currentPrinterModel) addPill(currentPrinterModel);
          } else {
            const single = capturedPlates[0] || f;
            currentPrinterModel = String((single.meta && single.meta.printer_model) || "").trim();
            addPill(single.filename || "druckjob.gcode");
            if (filenameInput && !filenameInput.value && single.filename) {
              filenameInput.value = single.filename;
            }
            addPill(fmtSize(single.size));
            if (single.meta && single.meta.print_time) addPill("⏱ " + single.meta.print_time);
            if (single.meta && single.meta.weight_g) addPill("⚖ " + single.meta.weight_g + " g");
            if (single.meta && single.meta.printer_model) addPill(single.meta.printer_model);
          }
        } else {
          currentPrinterModel = "";
          const s = document.createElement("span");
          s.className = "pill warn";
          s.textContent = "Platte noch nicht geslicet";
          fileMetaEl.appendChild(s);
          const hint = document.createElement("span");
          hint.textContent = "Bitte zuerst in OrcaSlicer slicen oder oben rechts G-Code wählen.";
          fileMetaEl.appendChild(hint);
        }
        renderPlatesList();

        if (sliceBtn) {
          sliceBtn.classList.toggle("hidden", hasCapturedFile || !msg.can_slice);
        }

        const proj = msg.project || null;
        if (proj) {
          projectStatusText.textContent = proj.label || "";
          projectStatusText.className = "proj-status" + (
            !proj.available ? "" : (proj.dirty ? " warn" : " ok")
          );
          clearManualProjBtn.classList.toggle("hidden", proj.mode !== "manual");
        }

        if (Array.isArray(msg.orders)) {
          allOrders = msg.orders;
          renderOrders();
        }

        if (msg.error) {
          statusMsg.className = "status-msg err";
          statusMsg.textContent = msg.error;
          syncMultiPlateUi();
        } else if (msg.notice) {
          statusMsg.className = "status-msg ok";
          statusMsg.textContent = msg.notice;
          if (msg.profile_label) {
            profileConfirmBox.textContent = "🏷 Profil-Steckbrief: " + msg.profile_label;
            profileConfirmBox.classList.remove("hidden");
          }
          if (msg.done && window.orca && typeof orca.close === "function") {
            setTimeout(() => orca.close(), 2200);
          }
        } else if (!busy) {
          statusMsg.className = "status-msg";
          statusMsg.textContent = !hasCapturedFile
            ? "Voraussetzung: Platte slicen (oder G-Code wählen), danach Auftrag auswählen."
            : (allOrders.length > 0
                ? "Auftrag, Position & optional Ziel-Ordner wählen und an ForgeBase senden."
                : "Keine offenen/aktiven Aufträge gefunden.");
          syncMultiPlateUi();
        }
      }
    });
    setInterval(() => orca.postMessage({ type: "poll" }), 350);
    orca.postMessage({ type: "ready" });
  }
</script>
</body>
</html>
"""



class ForgeBasePage(orca.pages.PagesPluginCapabilityBase):
    """Main-window 'ForgeBase' tab hosting the FDM monitor plus detached settings/orders windows."""

    def get_name(self):
        return "ForgeBase"

    def get_default_config(self):
        return dict(DEFAULT_CONFIG)

    def has_config_ui(self):
        return True

    def get_config_ui(self):
        return CONFIG_UI_HTML

    def get_ui(self):
        return MONITOR_PAGE_HTML

    def _ensure_state(self):
        global _PAGE_INSTANCE
        _PAGE_INSTANCE = self
        if not hasattr(self, "_state_lock"):
            self._state_lock = threading.Lock()
            self._session_epoch = 0
            self._pending = []
            self._worker_busy = False
            self._worker_epoch = -1
            self._cached_devices = []
            self._cached_updated_at = ""
            self._cached_error = ""
            self._orders_win = None
            self._orders_lock = threading.Lock()
            self._orders_pending = []
            self._orders_busy = False
            self._orders_epoch = -1
            self._cached_orders = []
            self._cached_orders_at = ""
            self._cached_device_meta = {}
            self._settings_win = None
            self._settings_lock = threading.Lock()
            self._settings_pending = []
            self._settings_busy = False
            self._settings_epoch = -1
            self._gcode_win = None
            self._gcode_lock = threading.Lock()
            self._gcode_pending = []
            self._gcode_busy = False
            self._handoff_gen = 0

    def _clear_session_caches(self, bump_epoch: bool = True, reset_settings_worker: bool = False):
        """Clear all cached ForgeBase data and invalidate any in-flight background workers."""
        if bump_epoch:
            self._session_epoch += 1
        self._cached_devices = []
        self._cached_device_meta = {}
        self._cached_updated_at = ""
        self._cached_error = ""
        self._cached_orders = []
        self._cached_orders_at = ""
        _SHARED_STATUS["open_orders"] = None
        with self._state_lock:
            self._pending.clear()
            self._worker_busy = False
        with self._orders_lock:
            self._orders_pending.clear()
            self._orders_busy = False
        if reset_settings_worker:
            with self._settings_lock:
                self._settings_pending.clear()
                self._settings_busy = False

    def on_load(self):
        self._ensure_state()
        self._sync_shared_summary(self._read_cfg())

    def on_unload(self):
        global _PAGE_INSTANCE
        if _PAGE_INSTANCE is self:
            _PAGE_INSTANCE = None
        if hasattr(self, "_orders_win"):
            self._orders_win = None
        if hasattr(self, "_settings_win"):
            self._settings_win = None
        if hasattr(self, "_gcode_win"):
            self._gcode_win = None

    def _resolve_captured_filename_on_ui_thread(self):
        """Resolve real Orca project/object filenames on the UI thread for all captured plates."""
        input_base = None
        with _CAPTURED_GCODE_LOCK:
            targets = list(_CAPTURED_PLATES) if _CAPTURED_PLATES else ([_CAPTURED_GCODE] if _CAPTURED_GCODE else [])
            for item in targets:
                if item and str(item.get("filename") or "").startswith("OrcaSlicer_"):
                    if input_base is None:
                        input_base = _extract_orca_input_base_name()
                    if input_base:
                        item["filename"] = _build_orca_formatted_filename(
                            input_base,
                            item.get("bytes") or b"",
                            plate_index=item.get("plate_index"),
                            plate_name=str(item.get("plate_name") or ""),
                        )

    def _push_slice_notification(self) -> bool:
        """Show a non-blocking 3D-view notification with a clickable 'An ForgeBase Aufträge senden' link."""
        ui = getattr(getattr(orca, "host", None), "ui", None)
        push_fn = getattr(ui, "push_notification", None) if ui is not None else None
        lvl_enum = getattr(ui, "NotificationLevel", None) if ui is not None else None
        if not callable(push_fn) or lvl_enum is None:
            return False

        level = (
            getattr(lvl_enum, "RegularNotificationLevel", None)
            or getattr(lvl_enum, "InfoNotificationLevel", None)
        )
        if level is None:
            return False

        totals = self._get_captured_totals_summary()
        f = self._get_captured_file_summary()
        if totals and totals.get("plate_count", 0) > 1:
            details = []
            if totals.get("total_weight_g"):
                details.append(f"{totals['total_weight_g']} g")
            if totals.get("total_print_time"):
                details.append(str(totals["total_print_time"]))
            suffix = f" ({' · '.join(details)})" if details else ""
            text = f"ForgeBase: {totals['plate_count']} Platten geslicet{suffix}"
        elif f:
            meta = f.get("meta") or {}
            details = []
            if meta.get("weight_g"):
                details.append(f"{meta['weight_g']} g")
            if meta.get("print_time"):
                details.append(str(meta["print_time"]))
            fname = str(f.get("filename") or "Druckjob")
            if len(fname) > 48:
                fname = fname[:45] + "…"
            suffix = f" ({' · '.join(details)})" if details else ""
            text = f"ForgeBase: {fname}{suffix}"
        else:
            text = "ForgeBase: Platte geslicet."

        def _on_click():
            try:
                self.open_gcode_assign_window()
            except Exception:
                pass
            return True

        try:
            push_fn(
                level,
                text,
                hyper_text="An ForgeBase senden",
                on_click=_on_click,
            )
            return True
        except TypeError:
            try:
                push_fn(level, text, "An ForgeBase senden", _on_click)
                return True
            except Exception as exc:
                _GCODE_DIAG["last_handoff_action"] = f"notify_err:{exc}"
                return False
        except Exception as exc:
            _GCODE_DIAG["last_handoff_action"] = f"notify_err:{exc}"
            return False

    def _resolve_handoff_mode(self, cfg: dict) -> str:
        mode = str(cfg.get("handoff_mode") or "").strip().lower()
        if mode in ("notify_only", "auto_popup", "off"):
            return mode
        return "notify_only"

    def _schedule_slice_handoff(self, delay_sec: float = 0.0):
        """Debounced trigger for slice handoff so multi-plate slicing batches into a single notification."""
        self._ensure_state()
        with _CAPTURED_GCODE_LOCK:
            self._handoff_gen = int(getattr(self, "_handoff_gen", 0)) + 1
            my_gen = self._handoff_gen

        def _invoke():
            with _CAPTURED_GCODE_LOCK:
                if my_gen != getattr(self, "_handoff_gen", 0):
                    return
            call_after = getattr(getattr(orca, "host", None), "ui", None)
            call_after_fn = getattr(call_after, "call_after", None) if call_after is not None else None
            if callable(call_after_fn):
                try:
                    call_after_fn(self._handle_pending_slice_handoff)
                    return
                except Exception:
                    pass
            try:
                self._handle_pending_slice_handoff()
            except Exception as exc:
                _GCODE_DIAG["last_handoff_action"] = f"handoff_err:{exc}"

        if delay_sec > 0:
            def _delayed():
                time.sleep(delay_sec)
                _invoke()
            try:
                threading.Thread(target=_delayed, daemon=True).start()
                return
            except Exception:
                pass
        _invoke()

    def _handle_pending_slice_handoff(self) -> bool:
        """Offer the freshly sliced plate(s) cleanly via 3D notification and/or floating mini-tile."""
        with _CAPTURED_GCODE_LOCK:
            pending_plates = [p for p in _CAPTURED_PLATES if not p.get("notified")]
            if not pending_plates:
                if not _CAPTURED_GCODE or _CAPTURED_GCODE.get("notified"):
                    return False
                _CAPTURED_GCODE["notified"] = True
                _CAPTURED_GCODE["prompted"] = True
            else:
                for p in pending_plates:
                    p["notified"] = True
                    p["prompted"] = True

        self._resolve_captured_filename_on_ui_thread()
        cfg = self._read_cfg()
        logged_in = bool(cfg.get("server_url") and cfg.get("access_token"))
        if not logged_in:
            _GCODE_DIAG["last_handoff_action"] = "skipped_logged_out"
            return False

        mode = self._resolve_handoff_mode(cfg)
        actions = []
        if mode == "auto_popup":
            try:
                if self.open_gcode_assign_window():
                    actions.append("auto_popup")
            except Exception:
                pass
        elif mode == "notify_only":
            if self._push_slice_notification():
                actions.append("notification")

        _GCODE_DIAG["last_handoff_action"] = ",".join(actions) or f"silent:{mode}"
        return bool(actions)

    def _try_open_pending_gcode_popup(self) -> bool:
        """Backward-compatible entry point delegating to the non-intrusive slice handoff."""
        return self._handle_pending_slice_handoff()

    def _track_project_lifecycle_event(self, event, ctx=None):
        """Track the active OrcaSlicer project .3mf path and currently selected plate from lifecycle events."""
        evt_enum = getattr(orca, "LifecycleEvent", None)
        if evt_enum is None:
            return
        new_proj = getattr(evt_enum, "NewProject", None)
        closed_proj = getattr(evt_enum, "ProjectClosed", None)
        opened_proj = getattr(evt_enum, "ProjectOpened", None)
        after_save = getattr(evt_enum, "ProjectAfterSave", None)
        before_save = getattr(evt_enum, "ProjectBeforeSave", None)
        plate_selected = getattr(evt_enum, "PlateSelected", None)
        plate_created = getattr(evt_enum, "PlateCreated", None)
        plate_renamed = getattr(evt_enum, "PlateRenamed", None)
        plate_deleted = getattr(evt_enum, "PlateDeleted", None)

        if event in (plate_selected, plate_created) and event is not None and ctx is not None:
            raw_idx = None
            for idx_attr in ("index", "plate_index", "partplate_index", "plate_id", "id"):
                cand = getattr(ctx, idx_attr, None)
                if isinstance(cand, int) and cand >= 0:
                    raw_idx = cand if idx_attr in ("index", "plate_index", "partplate_index") else (cand - 1 if cand >= 1 else 0)
                    break
            raw_name = str(getattr(ctx, "name", "") or getattr(ctx, "plate_name", "") or "").strip()
            if raw_idx is not None:
                with _CAPTURED_GCODE_LOCK:
                    _ACTIVE_PLATE_STATE["index"] = raw_idx + 1
                    _ACTIVE_PLATE_STATE["name"] = raw_name
                    _ACTIVE_PLATE_STATE["updated_mono"] = time.monotonic()
            return

        if event == plate_renamed and event is not None and ctx is not None:
            raw_idx = getattr(ctx, "index", None)
            raw_name = str(getattr(ctx, "name", "") or "").strip()
            if isinstance(raw_idx, int) and raw_idx >= 0:
                target_idx = raw_idx + 1
                with _CAPTURED_GCODE_LOCK:
                    if _ACTIVE_PLATE_STATE.get("index") == target_idx:
                        _ACTIVE_PLATE_STATE["name"] = raw_name
                    for p in _CAPTURED_PLATES:
                        if int(p.get("plate_index") or 0) == target_idx:
                            p["plate_name"] = raw_name
                            p["plate_label"] = raw_name or f"Platte {target_idx}"
            return

        if event == plate_deleted and event is not None and ctx is not None:
            raw_idx = getattr(ctx, "index", None)
            if isinstance(raw_idx, int) and raw_idx >= 0:
                del_idx = raw_idx + 1
                global _CAPTURED_GCODE
                with _CAPTURED_GCODE_LOCK:
                    _CAPTURED_PLATES[:] = [p for p in _CAPTURED_PLATES if int(p.get("plate_index") or 0) != del_idx]
                    _CAPTURED_GCODE = _CAPTURED_PLATES[-1] if _CAPTURED_PLATES else None
                    if _ACTIVE_PLATE_STATE.get("index") == del_idx:
                        _ACTIVE_PLATE_STATE["index"] = None
                        _ACTIVE_PLATE_STATE["name"] = ""
            return

        if event in (new_proj, closed_proj) and event is not None:
            with _CAPTURED_GCODE_LOCK:
                _ACTIVE_PROJECT_STATE["path"] = ""
                _ACTIVE_PROJECT_STATE["manual_bytes"] = None
                _ACTIVE_PROJECT_STATE["manual_filename"] = ""
                _ACTIVE_PROJECT_STATE["last_event"] = str(event)
                _ACTIVE_PLATE_STATE["index"] = None
                _ACTIVE_PLATE_STATE["name"] = ""
                _ACTIVE_PLATE_STATE["updated_mono"] = 0.0
            clear_captured_plates()
            return

        if event in (opened_proj, after_save, before_save) and event is not None:
            found_path = ""
            if ctx is not None:
                for attr in ("path", "file_path", "project_path", "output_path", "name"):
                    val = getattr(ctx, attr, None)
                    if not val:
                        continue
                    sval = str(val).strip()
                    if sval.lower().endswith(".3mf") and os.path.isfile(sval):
                        found_path = sval
                        break
            if not found_path:
                found_path = _get_orca_plater_project_path()
            old_path = ""
            with _CAPTURED_GCODE_LOCK:
                old_path = str(_ACTIVE_PROJECT_STATE.get("path") or "")
                if found_path:
                    _ACTIVE_PROJECT_STATE["path"] = found_path
                _ACTIVE_PROJECT_STATE["last_event"] = str(event)
            if event == opened_proj and (not old_path or (found_path and found_path != old_path)):
                with _CAPTURED_GCODE_LOCK:
                    _ACTIVE_PLATE_STATE["index"] = None
                    _ACTIVE_PLATE_STATE["name"] = ""
                    _ACTIVE_PLATE_STATE["updated_mono"] = 0.0
                clear_captured_plates()

    def on_lifecycle_event(self, event, ctx=None):
        """Trigger non-intrusive ForgeBase slice handoff once per slice/export."""
        self._ensure_state()
        _GCODE_DIAG["last_lifecycle_event"] = str(event)
        self._track_project_lifecycle_event(event, ctx)
        evt_enum = getattr(orca, "LifecycleEvent", None)
        if evt_enum is None:
            return
        finish_events = tuple(
            ev
            for ev in (
                getattr(evt_enum, "GCodeExportFinished", None),
                getattr(evt_enum, "SlicingJobComplete", None),
                getattr(evt_enum, "UploadFinished", None),
            )
            if ev is not None
        )
        if event not in finish_events:
            return
        _try_capture_gcode_from_lifecycle_ctx(ctx)
        self._schedule_slice_handoff(delay_sec=0.0)

    def _read_cfg(self) -> dict:
        cfg = dict(DEFAULT_CONFIG)
        try:
            raw = self.get_config()
            if raw:
                loaded = json.loads(raw)
                if isinstance(loaded, dict):
                    cfg.update(loaded)
        except Exception:
            pass
        return cfg

    def _write_cfg(self, updates: dict) -> dict:
        cfg = self._read_cfg()
        cfg.update(updates)
        try:
            self.save_config(json.dumps(cfg))
        except Exception:
            pass
        return cfg

    def _public_cfg(self, cfg: dict) -> dict:
        return {
            "server_url": str(cfg.get("server_url") or ""),
            "username": str(cfg.get("username") or ""),
            "monitor_only": bool(cfg.get("monitor_only", True)),
            "auto_refresh_sec": int(cfg.get("auto_refresh_sec") or 0),
            "handoff_mode": self._resolve_handoff_mode(cfg),
        }

    def _sync_shared_summary(self, cfg: dict, devices: list | None = None):
        logged_in = bool(cfg.get("server_url") and cfg.get("access_token"))
        devs = [] if not logged_in else (self._cached_devices if devices is None else devices)
        _SHARED_STATUS.update(
            {
                "logged_in": logged_in,
                "server_url": str(cfg.get("server_url") or ""),
                "username": str(cfg.get("username") or ""),
                "total": len(devs),
                "online": sum(1 for d in devs if d.get("status_key") != "offline"),
                "printing": sum(1 for d in devs if d.get("status_key") == "printing"),
            }
        )

    def _build_state_payload(
        self,
        cfg: dict,
        devices: list | None = None,
        updated_at: str | None = None,
        error: str = "",
        busy: bool = False,
    ) -> dict:
        self._sync_shared_summary(cfg, devices)
        logged_in = bool(cfg.get("server_url") and cfg.get("access_token"))
        return {
            "type": "state",
            "logged_in": logged_in,
            "config": self._public_cfg(cfg),
            "devices": [] if not logged_in else (self._cached_devices if devices is None else devices),
            "orders": [] if not logged_in else list(self._cached_orders or []),
            "updated_at": "" if not logged_in else (self._cached_updated_at if updated_at is None else updated_at),
            "error": error,
            "busy": busy if logged_in else False,
            "captured": self._get_captured_totals_summary(),
            "captured_file": self._get_captured_file_summary(),
            "captured_plates": self._get_captured_plates_summary(),
            "project_summary": self._get_project_3mf_summary(),
        }

    def _push_monitor_state_safe(self, payload: dict | None = None):
        cfg = self._read_cfg()
        msg = payload if payload is not None else self._build_state_payload(cfg, busy=self._worker_busy)
        try:
            self.post_message(msg)
        except Exception:
            pass

    def _fetch_monitor_snapshot(self, server_url: str, token: str) -> tuple[list[dict], dict[int, dict]]:
        """Fetch FDM 3D printers, optional material names, and per-printer live telemetry."""
        raw_devices = http_json_request(f"{server_url}/api/devices", token=token, timeout=8.0)
        if not isinstance(raw_devices, list):
            raise ForgeBaseApiError("Unerwartete Antwort von /api/devices.")

        device_meta = {
            int(dev["id"]): dev
            for dev in raw_devices
            if isinstance(dev, dict) and dev.get("id") is not None
        }
        fdm_devices = [
            dev for dev in raw_devices if isinstance(dev, dict) and is_fdm_printer(dev)
        ]

        material_map: dict[int, dict] = {}
        if any(dev.get("loaded_materials") for dev in fdm_devices):
            try:
                mats_resp = http_json_request(f"{server_url}/api/materials/items", token=token, timeout=5.0)
                for item in (mats_resp.get("items") or []) if isinstance(mats_resp, dict) else []:
                    if isinstance(item, dict) and item.get("id") is not None:
                        material_map[int(item["id"])] = item
            except Exception:
                pass

        online_targets = [
            dev
            for dev in fdm_devices
            if dev.get("id") is not None
            and dev.get("is_online")
            and str(dev.get("ip_address") or "").strip()
        ]

        telemetry_by_id: dict[int, dict] = {}
        if online_targets:
            def _load_one(dev: dict):
                did = int(dev["id"])
                try:
                    t = http_json_request(f"{server_url}/api/devices/{did}/telemetry", token=token, timeout=6.0)
                    return did, t if isinstance(t, dict) else None
                except ForgeBaseApiError as exc:
                    if exc.status_code == 401:
                        raise
                    return did, {"online": False, "error": str(exc)}
                except Exception as exc:
                    return did, {"online": False, "error": str(exc)}

            with ThreadPoolExecutor(max_workers=min(4, len(online_targets))) as pool:
                for did, tdata in pool.map(_load_one, online_targets):
                    if tdata is not None:
                        telemetry_by_id[did] = tdata

        cards = []
        for dev in fdm_devices:
            did = dev.get("id")
            tdata = telemetry_by_id.get(int(did)) if did is not None else None
            cards.append(build_device_card_view(dev, tdata, material_map))
        return cards, device_meta

    def _spawn_bg_worker(
        self,
        lock,
        pending_list: list,
        busy_attr: str,
        task_fn,
        on_perm_error,
        epoch_attr: str | None = None,
        run_epoch: int | None = None,
    ):
        """Run an HTTP task in a daemon thread and store its outcome for UI-thread polling."""
        with lock:
            same_epoch = epoch_attr is None or getattr(self, epoch_attr, -1) == run_epoch
            if getattr(self, busy_attr) and same_epoch:
                return False
            setattr(self, busy_attr, True)
            if epoch_attr is not None:
                setattr(self, epoch_attr, run_epoch)

        def _runner():
            try:
                outcome = task_fn()
            except Exception as exc:
                outcome = {"kind": "error", "error": f"Unerwarteter Fehler: {exc}", "status_code": None}
            if run_epoch is not None and isinstance(outcome, dict):
                outcome["epoch"] = run_epoch
            with lock:
                is_current = epoch_attr is None or getattr(self, epoch_attr, -1) == run_epoch
                if is_current:
                    pending_list.append(outcome)
                    setattr(self, busy_attr, False)

        try:
            thread = threading.Thread(target=_runner, daemon=True)
            thread.start()
            return True
        except PermissionError:
            with lock:
                if epoch_attr is None or getattr(self, epoch_attr, -1) == run_epoch:
                    setattr(self, busy_attr, False)
            on_perm_error()
            return False

    def _start_worker(self, task_fn, cfg_for_error: dict):
        self._ensure_state()
        run_epoch = self._session_epoch
        return self._spawn_bg_worker(
            self._state_lock,
            self._pending,
            "_worker_busy",
            task_fn,
            lambda: self._push_monitor_state_safe(
                self._build_state_payload(
                    cfg_for_error,
                    error="Hintergrund-Thread wurde vom OrcaSlicer-Audit blockiert. Bitte Plugin unter Plugins deaktivieren/aktivieren und Berechtigung zulassen.",
                    busy=False,
                )
            ),
            epoch_attr="_worker_epoch",
            run_epoch=run_epoch,
        )

    def _worker_refresh(self, raw_url: str, token: str) -> dict:
        try:
            server_url = normalize_server_url(raw_url)
            cards, device_meta = self._fetch_monitor_snapshot(server_url, token)
            return {
                "kind": "refresh_ok",
                "cards": cards,
                "device_meta": device_meta,
                "updated_at": datetime.now().strftime("%H:%M:%S"),
            }
        except ForgeBaseApiError as exc:
            return {
                "kind": "refresh_err",
                "error": str(exc),
                "status_code": exc.status_code,
            }

    def _apply_worker_outcome(self, outcome: dict) -> dict | None:
        if outcome.get("epoch") is not None and outcome.get("epoch") != self._session_epoch:
            return None

        kind = outcome.get("kind")

        if kind == "refresh_ok":
            cfg = self._read_cfg()
            if not (cfg.get("server_url") and cfg.get("access_token")):
                return None
            self._cached_devices = outcome["cards"]
            self._cached_device_meta = dict(outcome.get("device_meta") or {})
            self._cached_updated_at = outcome["updated_at"]
            self._cached_error = ""
            return self._build_state_payload(
                cfg,
                devices=self._cached_devices,
                updated_at=self._cached_updated_at,
                error="",
                busy=False,
            )

        if kind == "refresh_err" and outcome.get("status_code") == 401:
            cfg = self._write_cfg({"access_token": ""})
            self._clear_session_caches(bump_epoch=True)
            self._push_orders_state(self._build_orders_payload(cfg, busy=False))
            self._push_settings_state(
                self._build_settings_payload(
                    cfg,
                    error="Session abgelaufen – bitte neu anmelden.",
                    busy=False,
                )
            )
            return self._build_state_payload(
                cfg,
                devices=[],
                updated_at="",
                error="Session abgelaufen – bitte unter Konfiguration neu anmelden.",
                busy=False,
            )

        cfg = self._read_cfg()
        err_msg = str(outcome.get("error") or "Abruf fehlgeschlagen.")
        self._cached_error = err_msg
        return self._build_state_payload(cfg, error=err_msg, busy=False)

    # ---------- Orders (tab + popup window) ----------

    def _build_orders_payload(self, cfg: dict, error: str = "", busy: bool = False) -> dict:
        logged_in = bool(cfg.get("server_url") and cfg.get("access_token"))
        return {
            "type": "orders_state",
            "logged_in": logged_in,
            "server_url": str(cfg.get("server_url") or ""),
            "username": str(cfg.get("username") or ""),
            "orders": self._cached_orders if logged_in else [],
            "updated_at": self._cached_orders_at if logged_in else "",
            "error": error,
            "busy": busy if logged_in else False,
        }

    def _push_orders_state(self, payload: dict):
        win = getattr(self, "_orders_win", None)
        if win is not None:
            try:
                if win.is_open():
                    win.post(payload)
            except Exception:
                pass
        orders_tab = _ORDERS_PAGE_INSTANCE
        if orders_tab is not None:
            try:
                orders_tab.post_message(payload)
            except Exception:
                pass
        self._push_monitor_state_safe(payload)

    def _worker_orders(self, raw_url: str, token: str, cached_meta: dict) -> dict:
        try:
            server_url = normalize_server_url(raw_url)
            orders, device_meta = fetch_orders_snapshot(server_url, token, cached_meta)
            return {
                "kind": "orders_ok",
                "orders": orders,
                "device_meta": device_meta,
                "updated_at": datetime.now().strftime("%H:%M:%S"),
            }
        except ForgeBaseApiError as exc:
            return {
                "kind": "orders_err",
                "error": str(exc),
                "status_code": exc.status_code,
            }

    def _start_orders_worker(self, cfg: dict):
        token = str(cfg.get("access_token") or "").strip()
        raw_url = str(cfg.get("server_url") or "").strip()
        if not token or not raw_url:
            self._push_orders_state(self._build_orders_payload(cfg, busy=False))
            return False
        cached_meta = dict(self._cached_device_meta)
        run_epoch = self._session_epoch
        return self._spawn_bg_worker(
            self._orders_lock,
            self._orders_pending,
            "_orders_busy",
            lambda: self._worker_orders(raw_url, token, cached_meta),
            lambda: self._push_orders_state(
                self._build_orders_payload(
                    cfg,
                    error="Hintergrund-Thread wurde vom OrcaSlicer-Audit blockiert.",
                    busy=False,
                )
            ),
            epoch_attr="_orders_epoch",
            run_epoch=run_epoch,
        )

    def _apply_orders_outcome(self, outcome: dict) -> dict | None:
        if outcome.get("epoch") is not None and outcome.get("epoch") != self._session_epoch:
            return None

        kind = outcome.get("kind")
        if kind == "orders_ok":
            cfg = self._read_cfg()
            if not (cfg.get("server_url") and cfg.get("access_token")):
                return None
            self._cached_orders = outcome["orders"]
            if outcome.get("device_meta"):
                self._cached_device_meta = dict(outcome["device_meta"])
            self._cached_orders_at = outcome["updated_at"]
            _SHARED_STATUS["open_orders"] = sum(
                1 for o in self._cached_orders if o.get("status") == "open"
            )
            return self._build_orders_payload(cfg, error="", busy=False)

        if outcome.get("status_code") == 401:
            cfg = self._write_cfg({"access_token": ""})
            self._clear_session_caches(bump_epoch=True)
            self._push_monitor_state_safe(
                self._build_state_payload(
                    cfg,
                    devices=[],
                    updated_at="",
                    error="Session abgelaufen – bitte unter Konfiguration neu anmelden.",
                    busy=False,
                )
            )
            self._push_settings_state(
                self._build_settings_payload(
                    cfg,
                    error="Session abgelaufen – bitte neu anmelden.",
                    busy=False,
                )
            )
            return self._build_orders_payload(
                cfg,
                error="Session abgelaufen – bitte unter Konfiguration neu anmelden.",
                busy=False,
            )

        cfg = self._read_cfg()
        return self._build_orders_payload(
            cfg,
            error=str(outcome.get("error") or "Aufträge konnten nicht geladen werden."),
            busy=False,
        )

    def _on_orders_close(self, target_win):
        if getattr(self, "_orders_win", None) is target_win:
            self._orders_win = None

    def handle_orders_message(self, data):
        """Handle ready/refresh/poll messages from either the Orders tab or Orders popup."""
        self._ensure_state()
        if not isinstance(data, dict):
            return
        msg_type = data.get("type")

        if msg_type == "open_orders_popup":
            self.open_orders_window()
            return

        if msg_type == "open_settings":
            self.open_settings_window()
            return

        if msg_type == "poll":
            self._try_open_pending_gcode_popup()
            drained = None
            still_busy = False
            with self._orders_lock:
                if self._orders_pending:
                    drained = self._orders_pending.pop(-1)
                    self._orders_pending.clear()
                still_busy = self._orders_busy
            if drained is not None:
                orders_payload = self._apply_orders_outcome(drained)
                if orders_payload is not None:
                    self._push_orders_state(orders_payload)
            elif not still_busy:
                self._push_orders_state(self._build_orders_payload(self._read_cfg(), busy=False))
            return

        if msg_type in ("ready", "refresh"):
            cfg = self._read_cfg()
            has_session = bool(cfg.get("server_url") and cfg.get("access_token"))
            if not has_session:
                self._push_orders_state(self._build_orders_payload(cfg, busy=False))
                return
            if msg_type == "ready" and self._cached_orders and not self._orders_busy:
                self._push_orders_state(self._build_orders_payload(cfg, busy=False))
                return
            self._push_orders_state(self._build_orders_payload(cfg, busy=True))
            self._start_orders_worker(cfg)

    def open_orders_window(self):
        """Open (or bring to front) the interactive ForgeBase open 3D-print orders popup window."""
        self._ensure_state()
        old = getattr(self, "_orders_win", None)
        if old is not None:
            try:
                if old.is_open():
                    old.close()
            except Exception:
                pass
            self._orders_win = None

        create_win = getattr(orca.host.ui, "create_window", None)
        if not callable(create_win):
            orca.host.ui.message(
                "create_window wird von dieser OrcaSlicer-Version nicht unterstützt.",
                title="ForgeBase Aufträge",
                buttons="ok",
                icon="warning",
            )
            return False

        handle_box = [None]
        handle_box[0] = create_win(
            html=build_orders_html(is_popup=True),
            title="ForgeBase – Offene 3D-Druck-Aufträge",
            on_message=self.handle_orders_message,
            on_close=lambda: self._on_orders_close(handle_box[0]),
        )
        self._orders_win = handle_box[0]
        return True

    # ---------- Detached Settings & Login window ----------

    def _build_settings_payload(
        self,
        cfg: dict,
        error: str = "",
        notice: str = "",
        busy: bool = False,
    ) -> dict:
        logged_in = bool(cfg.get("server_url") and cfg.get("access_token"))
        return {
            "type": "settings_state",
            "logged_in": logged_in,
            "config": self._public_cfg(cfg),
            "error": error,
            "notice": notice,
            "busy": busy,
        }

    def _push_settings_state(self, payload: dict, include_main_tab: bool = True):
        win = getattr(self, "_settings_win", None)
        if win is not None:
            try:
                if win.is_open():
                    win.post(payload)
            except Exception:
                pass
        if include_main_tab:
            self._push_monitor_state_safe(payload)

    def _worker_save_settings(
        self,
        raw_url: str,
        username: str,
        password: str,
        monitor_only: bool,
        auto_refresh_sec: int,
        existing_cfg: dict,
    ) -> dict:
        switching = False
        try:
            server_url = normalize_server_url(raw_url)
            clean_user = str(username or "").strip()
            if not clean_user:
                raise ForgeBaseApiError("Bitte einen Benutzernamen eingeben.")

            existing_url_raw = str(existing_cfg.get("server_url") or "").strip()
            try:
                existing_url = normalize_server_url(existing_url_raw) if existing_url_raw else ""
            except ForgeBaseApiError:
                existing_url = existing_url_raw
            existing_user = str(existing_cfg.get("username") or "").strip()
            existing_token = str(existing_cfg.get("access_token") or "").strip()

            url_changed = bool(existing_url) and server_url.lower() != existing_url.lower()
            user_changed = bool(existing_user) and clean_user.lower() != existing_user.lower()
            switching = url_changed or user_changed

            need_login = bool(password) or not existing_token or server_url.lower() != existing_url.lower() or clean_user.lower() != existing_user.lower()
            if need_login:
                if not password:
                    if url_changed and user_changed:
                        raise ForgeBaseApiError("Für den Wechsel von Installation und Benutzer bitte das Passwort eingeben.")
                    if url_changed:
                        raise ForgeBaseApiError("Für den Wechsel der ForgeBase-Installation bitte das Passwort eingeben.")
                    if user_changed:
                        raise ForgeBaseApiError("Für den Benutzerwechsel bitte das Passwort eingeben.")
                    raise ForgeBaseApiError("Bitte Passwort für die Anmeldung eingeben.")
                auth_resp = http_json_request(
                    f"{server_url}/api/auth/login",
                    method="POST",
                    payload={"username": clean_user, "password": password},
                    timeout=8.0,
                )
                token = str((auth_resp or {}).get("access_token") or "").strip()
                if not token:
                    raise ForgeBaseApiError("Login erfolgreich, aber kein Access-Token erhalten.")
                user_obj = auth_resp.get("user") if isinstance(auth_resp, dict) else {}
                resolved_user = str((user_obj or {}).get("username") or clean_user)
            else:
                token = existing_token
                resolved_user = existing_user

            cards, device_meta = self._fetch_monitor_snapshot(server_url, token)
            return {
                "kind": "settings_ok",
                "server_url": server_url,
                "username": resolved_user,
                "access_token": token,
                "monitor_only": bool(monitor_only),
                "auto_refresh_sec": int(auto_refresh_sec or 0),
                "cards": cards,
                "device_meta": device_meta,
                "updated_at": datetime.now().strftime("%H:%M:%S"),
                "did_login": need_login,
                "switching": switching,
                "url_changed": url_changed,
                "user_changed": user_changed,
            }
        except ForgeBaseApiError as exc:
            return {
                "kind": "settings_err",
                "error": str(exc),
                "status_code": exc.status_code,
                "switching": switching,
            }

    def _apply_settings_outcome(self, outcome: dict) -> dict | None:
        if outcome.get("epoch") is not None and outcome.get("epoch") != self._session_epoch:
            return None

        if outcome.get("kind") == "settings_ok":
            did_login = bool(outcome.get("did_login"))
            switching = bool(outcome.get("switching"))
            if did_login or switching:
                self._clear_session_caches(bump_epoch=True)

            cfg = self._write_cfg(
                {
                    "server_url": outcome["server_url"],
                    "username": outcome["username"],
                    "access_token": outcome["access_token"],
                    "monitor_only": outcome["monitor_only"],
                    "auto_refresh_sec": outcome["auto_refresh_sec"],
                }
            )
            self._cached_devices = outcome["cards"]
            self._cached_device_meta = dict(outcome.get("device_meta") or {})
            self._cached_updated_at = outcome["updated_at"]
            self._cached_error = ""
            self._push_monitor_state_safe(
                self._build_state_payload(
                    cfg,
                    devices=self._cached_devices,
                    updated_at=self._cached_updated_at,
                    error="",
                    busy=False,
                )
            )
            if did_login or switching:
                self._push_orders_state(self._build_orders_payload(cfg, busy=True))
                self._start_orders_worker(cfg)
            else:
                self._push_orders_state(self._build_orders_payload(cfg, busy=self._orders_busy))

            if outcome.get("url_changed"):
                notice = f"Installation gewechselt: Verbunden mit {outcome['server_url']} ({outcome['username']})."
            elif outcome.get("user_changed"):
                notice = f"Benutzer gewechselt: Angemeldet als {outcome['username']}."
            elif did_login:
                notice = f"Erfolgreich als {outcome['username']} mit ForgeBase verbunden und gespeichert!"
            else:
                notice = "Einstellungen gespeichert."
            return self._build_settings_payload(cfg, notice=notice, busy=False)

        if outcome.get("status_code") == 401:
            if outcome.get("switching"):
                cfg = self._read_cfg()
                return self._build_settings_payload(
                    cfg,
                    error=str(outcome.get("error") or "Anmeldung beim Wechsel fehlgeschlagen."),
                    busy=False,
                )
            cfg = self._write_cfg({"access_token": ""})
            self._clear_session_caches(bump_epoch=True)
            self._push_monitor_state_safe(
                self._build_state_payload(cfg, devices=[], updated_at="", error="", busy=False)
            )
            self._push_orders_state(self._build_orders_payload(cfg, busy=False))
            return self._build_settings_payload(
                cfg,
                error=str(outcome.get("error") or "Anmeldung fehlgeschlagen."),
                busy=False,
            )

        cfg = self._read_cfg()
        return self._build_settings_payload(
            cfg,
            error=str(outcome.get("error") or "Speichern fehlgeschlagen."),
            busy=False,
        )

    def _on_settings_close(self, target_win):
        if getattr(self, "_settings_win", None) is target_win:
            self._settings_win = None

    def _on_settings_message(self, data):
        self._ensure_state()
        if not isinstance(data, dict):
            return
        msg_type = data.get("type")

        if msg_type == "poll":
            self._try_open_pending_gcode_popup()
            drained = None
            still_busy = False
            with self._settings_lock:
                if self._settings_pending:
                    drained = self._settings_pending.pop(-1)
                    self._settings_pending.clear()
                still_busy = self._settings_busy
            if drained is not None:
                settings_payload = self._apply_settings_outcome(drained)
                if settings_payload is not None:
                    self._push_settings_state(settings_payload)
            elif not still_busy:
                self._push_settings_state(
                    self._build_settings_payload(self._read_cfg(), busy=False),
                    include_main_tab=False,
                )
            return

        if msg_type == "ready":
            self._push_settings_state(
                self._build_settings_payload(self._read_cfg(), busy=self._settings_busy),
                include_main_tab=False,
            )
            return

        if msg_type == "logout":
            cfg = self._write_cfg({"access_token": ""})
            self._clear_session_caches(bump_epoch=True, reset_settings_worker=True)
            self._push_monitor_state_safe(
                self._build_state_payload(cfg, devices=[], updated_at="", error="", busy=False)
            )
            self._push_orders_state(self._build_orders_payload(cfg, busy=False))
            self._push_settings_state(
                self._build_settings_payload(cfg, notice="Erfolgreich abgemeldet.", busy=False)
            )
            return

        if msg_type == "save_settings":
            cfg = self._read_cfg()
            raw_url = str(data.get("server_url") or "")
            username = str(data.get("username") or "")
            password = str(data.get("password") or "")
            mon_only = bool(data.get("monitor_only", True))
            auto_sec = int(data.get("auto_refresh_sec") or 0)
            run_epoch = self._session_epoch
            self._push_settings_state(self._build_settings_payload(cfg, busy=True))
            self._spawn_bg_worker(
                self._settings_lock,
                self._settings_pending,
                "_settings_busy",
                lambda: self._worker_save_settings(raw_url, username, password, mon_only, auto_sec, cfg),
                lambda: self._push_settings_state(
                    self._build_settings_payload(
                        cfg,
                        error="Hintergrund-Thread wurde vom OrcaSlicer-Audit blockiert.",
                        busy=False,
                    )
                ),
                epoch_attr="_settings_epoch",
                run_epoch=run_epoch,
            )

    def open_settings_window(self):
        """Open (or bring to front) the detached ForgeBase Settings & Login window."""
        self._ensure_state()
        old = getattr(self, "_settings_win", None)
        if old is not None:
            try:
                if old.is_open():
                    old.close()
            except Exception:
                pass
            self._settings_win = None

        create_win = getattr(orca.host.ui, "create_window", None)
        if not callable(create_win):
            orca.host.ui.message(
                "create_window wird von dieser OrcaSlicer-Version nicht unterstützt. Öffne stattdessen File → Plugins → Config.",
                title="ForgeBase Einstellungen",
                buttons="ok",
                icon="warning",
            )
            return False

        handle_box = [None]
        handle_box[0] = create_win(
            html=SETTINGS_WINDOW_HTML,
            title="ForgeBase – Einstellungen & Login",
            on_message=self._on_settings_message,
            on_close=lambda: self._on_settings_close(handle_box[0]),
        )
        self._settings_win = handle_box[0]
        return True

    # ---------- Main 'ForgeBase' tab message handler ----------

    def on_message(self, data):
        self._ensure_state()
        if not isinstance(data, dict):
            return

        msg_type = data.get("type")

        if msg_type == "poll":
            self._try_open_pending_gcode_popup()
            drained = None
            still_busy = False
            with self._state_lock:
                if self._pending:
                    drained = self._pending.pop(-1)
                    self._pending.clear()
                still_busy = self._worker_busy
            drained_orders = None
            with self._orders_lock:
                if self._orders_pending:
                    drained_orders = self._orders_pending.pop(-1)
                    self._orders_pending.clear()
            drained_settings = None
            with self._settings_lock:
                if self._settings_pending:
                    drained_settings = self._settings_pending.pop(-1)
                    self._settings_pending.clear()
            drained_gcode = []
            with self._gcode_lock:
                if self._gcode_pending:
                    drained_gcode = list(self._gcode_pending)
                    self._gcode_pending.clear()
            for gp in drained_gcode:
                self._push_gcode_state(gp)
            if drained_settings is not None:
                settings_payload = self._apply_settings_outcome(drained_settings)
                if settings_payload is not None:
                    self._push_settings_state(settings_payload)
            if drained_orders is not None:
                orders_payload = self._apply_orders_outcome(drained_orders)
                if orders_payload is not None:
                    self._push_orders_state(orders_payload)
            if drained is not None:
                monitor_payload = self._apply_worker_outcome(drained)
                if monitor_payload is not None:
                    self.post_message(monitor_payload)
            elif drained_orders is None and drained_settings is None and not drained_gcode and not still_busy:
                self._resolve_captured_filename_on_ui_thread()
                self.post_message(self._build_state_payload(self._read_cfg(), busy=False))
            return

        if msg_type == "ready":
            cfg = self._read_cfg()
            has_session = bool(cfg.get("server_url") and cfg.get("access_token"))
            if has_session and not self._cached_devices:
                self.post_message(self._build_state_payload(cfg, busy=True))
                self._start_worker(
                    lambda: self._worker_refresh(cfg["server_url"], cfg["access_token"]),
                    cfg,
                )
            else:
                self.post_message(self._build_state_payload(cfg, busy=self._worker_busy))
            if has_session and not self._cached_orders and not self._orders_busy:
                self._start_orders_worker(cfg)
            return

        if msg_type == "refresh_orders":
            cfg = self._read_cfg()
            if cfg.get("server_url") and cfg.get("access_token"):
                self._start_orders_worker(cfg)
            return

        if msg_type == "open_gcode_assign":
            self.open_gcode_assign_window()
            return

        if msg_type in (
            "upload_bundle",
            "upload_gcode",
            "set_manual_gcode",
            "set_manual_project_3mf",
            "clear_manual_project_3mf",
            "remove_plate",
            "clear_plates",
            "trigger_slice",
        ):
            self.handle_gcode_assign_message(data)
            return

        if msg_type in ("save_settings", "logout"):
            self._on_settings_message(data)
            return

        if msg_type == "open_orders_popup":
            self.open_orders_window()
            return

        if msg_type == "open_settings":
            self.open_settings_window()
            return

        if msg_type == "refresh":
            sync_captured_plates_from_temp_dir()
            cfg = self._read_cfg()
            token = str(cfg.get("access_token") or "").strip()
            raw_url = str(cfg.get("server_url") or "").strip()
            if not token or not raw_url:
                self.post_message(self._build_state_payload(cfg, busy=False))
                return
            self._start_worker(lambda: self._worker_refresh(raw_url, token), cfg)
            return

        if msg_type == "save_prefs":
            updates = {
                "monitor_only": bool(data.get("monitor_only", True)),
                "auto_refresh_sec": int(data.get("auto_refresh_sec") or 0),
            }
            if "handoff_mode" in data:
                mode = str(data.get("handoff_mode") or "notify_only").strip().lower()
                if mode in ("notify_only", "auto_popup", "off"):
                    updates["handoff_mode"] = mode
            self._write_cfg(updates)


    def open_gcode_assign_window(self):
        """Open the native Orca popup to assign the freshly sliced G-Code to a ForgeBase order."""
        self._ensure_state()
        sync_captured_plates_from_temp_dir()
        # Auf dem UI-Thread den echten Projekt-/Modellnamen aus orca.host nachauflösen,
        # falls im Worker-Thread nur der Fallback-Name (OrcaSlicer_...) erzeugt werden konnte.
        self._resolve_captured_filename_on_ui_thread()
        old = getattr(self, "_gcode_win", None)
        if old is not None:
            try:
                if old.is_open():
                    old.close()
            except Exception:
                pass
            self._gcode_win = None

        create_win = getattr(orca.host.ui, "create_window", None)
        if not callable(create_win):
            return False

        handle_box = [None]
        handle_box[0] = create_win(
            html=GCODE_ASSIGN_WINDOW_HTML,
            title="ForgeBase – Fertigungspaket an Auftrag senden",
            on_message=self.handle_gcode_assign_message,
            on_close=lambda: self._on_gcode_close(handle_box[0]),
        )
        self._gcode_win = handle_box[0]
        return True

    def _on_gcode_close(self, handle):
        if getattr(self, "_gcode_win", None) is handle:
            self._gcode_win = None

    def _push_gcode_state(self, payload: dict):
        win = getattr(self, "_gcode_win", None)
        if win is not None:
            try:
                if win.is_open():
                    win.post(payload)
            except Exception:
                pass
        try:
            self.post_message(payload)
        except Exception:
            pass

    def _serialize_plate_summary(self, item: dict) -> dict:
        p_idx = int(item.get("plate_index") or 1)
        detected_objs = list(item.get("detected_objects") or [])
        if not detected_objs:
            proj_info = _get_active_project_plates_info()
            proj_plates = proj_info.get("plates") if isinstance(proj_info.get("plates"), dict) else {}
            pm = proj_plates.get(p_idx)
            if isinstance(pm, dict) and pm.get("objects"):
                detected_objs = list(pm.get("objects") or [])
            elif item.get("bytes"):
                detected_objs = _extract_gcode_object_instances(item["bytes"])
        return {
            "plate_key": str(item.get("plate_key") or "plate_1"),
            "plate_index": p_idx,
            "plate_name": str(item.get("plate_name") or ""),
            "plate_label": str(item.get("plate_label") or f"Platte {p_idx}"),
            "is_manual": bool(item.get("is_manual")),
            "filename": str(item.get("filename") or "druckjob.gcode"),
            "size": int(item.get("size") or 0),
            "meta": dict(item.get("meta") or {}),
            "detected_objects": detected_objs,
            "captured_at": str(item.get("captured_at") or ""),
            "sent_to": str(item.get("sent_to") or ""),
        }

    def _get_captured_file_summary(self) -> dict | None:
        with _CAPTURED_GCODE_LOCK:
            target = _CAPTURED_GCODE or (_CAPTURED_PLATES[-1] if _CAPTURED_PLATES else None)
            if not target:
                return None
            return self._serialize_plate_summary(target)

    def _get_captured_plates_summary(self) -> list[dict]:
        proj_info = _get_active_project_plates_info()
        proj_plate_count = proj_info.get("plate_count")
        with _CAPTURED_GCODE_LOCK:
            if proj_plate_count is not None and proj_plate_count >= 1:
                _reconcile_auto_plates_locked("", proj_plate_count)
            if _CAPTURED_PLATES:
                return [self._serialize_plate_summary(p) for p in _CAPTURED_PLATES]
            if _CAPTURED_GCODE:
                return [self._serialize_plate_summary(_CAPTURED_GCODE)]
            return []

    def _get_captured_totals_summary(self) -> dict | None:
        plates = self._get_captured_plates_summary()
        if not plates:
            return None
        total_size = sum(int(p.get("size") or 0) for p in plates)
        total_weight = 0.0
        total_sec = 0
        printer_model = ""
        for p in plates:
            meta = p.get("meta") or {}
            w = float(meta.get("weight_g_float") or 0.0)
            if w <= 0 and meta.get("weight_g"):
                try:
                    w = float(str(meta["weight_g"]).replace(",", "."))
                except ValueError:
                    w = 0.0
            total_weight += w
            sec = int(meta.get("print_time_sec") or 0)
            if sec <= 0 and meta.get("print_time"):
                sec = parse_duration_text_to_seconds(str(meta["print_time"]))
            total_sec += sec
            if not printer_model and meta.get("printer_model"):
                printer_model = str(meta["printer_model"])
        return {
            "plate_count": len(plates),
            "total_size": total_size,
            "total_weight_g": f"{total_weight:.2f}" if total_weight > 0 else "",
            "total_weight_g_float": round(total_weight, 2),
            "total_print_time_sec": total_sec,
            "total_print_time": format_seconds_to_print_time(total_sec, include_seconds=(len(plates) == 1)),
            "printer_model": printer_model,
        }

    def _get_project_3mf_summary(self) -> dict:
        """Inspect available Projekt-.3mf source (call on UI thread when possible)."""
        with _CAPTURED_GCODE_LOCK:
            manual_bytes = _ACTIVE_PROJECT_STATE.get("manual_bytes")
            manual_name = str(_ACTIVE_PROJECT_STATE.get("manual_filename") or "").strip()
            cap_bytes = (_CAPTURED_GCODE or {}).get("bytes")
            cap_name = str((_CAPTURED_GCODE or {}).get("filename") or "").strip()

        if manual_bytes:
            return {
                "available": True,
                "mode": "manual",
                "filename": manual_name or "projekt.3mf",
                "size": len(manual_bytes),
                "dirty": False,
                "label": f"Manuell gewählt: {manual_name or 'projekt.3mf'}",
            }

        active_path = _get_orca_plater_project_path()
        dirty = _is_orca_project_dirty()
        if active_path:
            base_name = os.path.basename(active_path)
            try:
                sz = os.path.getsize(active_path)
            except Exception:
                sz = 0
            return {
                "available": True,
                "mode": "saved_project",
                "filename": base_name,
                "size": sz,
                "dirty": bool(dirty),
                "label": (
                    f"Aktives Projekt: {base_name} (ungespeicherte Änderungen – Strg+S empfohlen)"
                    if dirty
                    else f"Aktives Projekt: {base_name}"
                ),
            }

        if cap_bytes and cap_name.lower().endswith(".gcode.3mf"):
            has_geom, has_cfg = _inspect_3mf_zip_bytes(cap_bytes)
            if has_geom and has_cfg:
                stem = cap_name[:-10] or "projekt"
                return {
                    "available": True,
                    "mode": "from_gcode_3mf",
                    "filename": f"{stem}.3mf",
                    "size": len(cap_bytes),
                    "dirty": False,
                    "label": f"Auto-Kopie aus {cap_name}",
                }

        if _has_orca_model_objects():
            base_stem = _extract_orca_input_base_name() or "orca_projekt"
            return {
                "available": True,
                "mode": "host_export",
                "filename": f"{base_stem}.3mf",
                "size": 0,
                "dirty": bool(dirty),
                "label": f"Auto-Export aus aktuellem Orca-Stand ({base_stem}.3mf)",
            }

        return {
            "available": False,
            "mode": "none",
            "filename": "",
            "size": 0,
            "dirty": False,
            "label": "Keine Projekt-.3mf erkannt (optional oben rechts wählen)",
        }

    def _can_trigger_orca_slice(self) -> bool:
        """Check whether OrcaSlicer's host exposes a callable slicing trigger."""
        try:
            host = getattr(orca, "host", None)
            if host is None:
                return False
            plater_fn = getattr(host, "plater", None)
            plater = plater_fn() if callable(plater_fn) else plater_fn
            if plater is None:
                return False
            return any(
                callable(getattr(plater, m, None))
                for m in ("slice_all", "slice_current_plate", "slice", "do_slice")
            )
        except Exception:
            return False

    def _try_trigger_orca_slice(self) -> tuple[bool, str]:
        """Attempt to trigger slicing on the UI thread if supported by the current Orca host."""
        try:
            host = getattr(orca, "host", None)
            if host is None:
                return False, "orca.host nicht verfügbar."
            plater_fn = getattr(host, "plater", None)
            plater = plater_fn() if callable(plater_fn) else plater_fn
            if plater is None:
                return False, "Plater nicht verfügbar."
            for m_name in ("slice_current_plate", "slice_all", "slice", "do_slice"):
                fn = getattr(plater, m_name, None)
                if callable(fn):
                    fn()
                    return True, "Slicen wurde angestoßen – bitte warten, bis der G-Code erfasst ist."
            return False, "Bitte in OrcaSlicer direkt auf „Platte slicen“ klicken."
        except Exception as exc:
            return False, f"Slicen konnte nicht automatisch angestoßen werden: {exc}"

    def _prepare_bundle_temp_files_on_ui_thread(
        self,
        custom_sliced_filename: str = "",
        include_project_3mf: bool = True,
        plate_keys: list[str] | None = None,
    ) -> dict:
        """
        Validate that sliced output exists and stage one or more selected `sliced_files` plus (optionally)
        a copy of the prepared `project_file` (.3mf) inside a fresh temporary directory.
        Must run on the UI thread; never overwrites the user's open project path.
        """
        with _CAPTURED_GCODE_LOCK:
            if _CAPTURED_PLATES:
                if plate_keys:
                    wanted = set(str(k) for k in plate_keys)
                    selected_caps = [dict(p) for p in _CAPTURED_PLATES if str(p.get("plate_key")) in wanted]
                else:
                    selected_caps = [dict(p) for p in _CAPTURED_PLATES]
            elif _CAPTURED_GCODE:
                selected_caps = [dict(_CAPTURED_GCODE)]
            else:
                selected_caps = []
            manual_proj_bytes = _ACTIVE_PROJECT_STATE.get("manual_bytes")
            manual_proj_name = str(_ACTIVE_PROJECT_STATE.get("manual_filename") or "").strip()

        selected_caps = [c for c in selected_caps if c and c.get("bytes")]
        if not selected_caps:
            raise ForgeBaseApiError(
                "Die aktuelle Platte ist noch nicht geslicet. Bitte zuerst in OrcaSlicer auf „Platte slicen“ klicken (oder oben eine .gcode / .gcode.3mf wählen)."
            )

        tmp_dir = tempfile.mkdtemp(prefix="forgebase_bundle_")
        staged_plates: list[dict] = []
        used_names: set[str] = set()
        project_path = ""
        project_name = ""
        project_source = "none"

        try:
            for idx, cap in enumerate(selected_caps, start=1):
                sliced_bytes: bytes = cap["bytes"]
                if len(sliced_bytes) > MAX_BUNDLE_FILE_BYTES:
                    raise ForgeBaseApiError("Eine geslicete Datei überschreitet das Limit von 250 MB.")

                raw_name = (
                    custom_sliced_filename
                    if (len(selected_caps) == 1 and custom_sliced_filename)
                    else str(cap.get("filename") or f"druckjob_Platte{idx}.gcode")
                ).strip()
                sliced_name = os.path.basename(raw_name) or f"druckjob_Platte{idx}.gcode"
                if not sliced_name.lower().endswith((".gcode", ".gco", ".bgcode", ".gcode.3mf")):
                    if sliced_name.lower().endswith(".3mf"):
                        sliced_name = sliced_name[:-4] + ".gcode.3mf"
                    else:
                        sliced_name += ".gcode"

                if sliced_name.lower() in used_names:
                    stem, ext = (
                        (sliced_name[:-10], ".gcode.3mf")
                        if sliced_name.lower().endswith(".gcode.3mf")
                        else os.path.splitext(sliced_name)
                    )
                    p_idx = int(cap.get("plate_index") or idx)
                    sliced_name = f"{stem}_Platte{p_idx}{ext}"
                used_names.add(sliced_name.lower())

                safe_sliced_disk = re.sub(r"[^A-Za-z0-9._-]+", "_", sliced_name)[:115] or f"druckjob_{idx}.gcode"
                disk_path = os.path.join(tmp_dir, f"{idx:02d}_{safe_sliced_disk}")
                with open(disk_path, "wb") as fh:
                    fh.write(sliced_bytes)

                staged_plates.append(
                    {
                        "plate_key": str(cap.get("plate_key") or f"plate_{idx}"),
                        "plate_index": int(cap.get("plate_index") or idx),
                        "plate_name": str(cap.get("plate_name") or ""),
                        "plate_label": str(cap.get("plate_label") or f"Platte {idx}"),
                        "sliced_path": disk_path,
                        "sliced_name": sliced_name,
                    }
                )

            first_name = staged_plates[0]["sliced_name"]
            first_bytes = selected_caps[0]["bytes"]

            if include_project_3mf:
                base_stem = (
                    first_name[:-10]
                    if first_name.lower().endswith(".gcode.3mf")
                    else os.path.splitext(first_name)[0]
                )
                orca_base = _extract_orca_input_base_name()
                default_proj_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", (orca_base or base_stem or "projekt"))[:80] or "projekt"
                candidate_proj_path = os.path.join(tmp_dir, f"{default_proj_stem}.3mf")

                if manual_proj_bytes:
                    proj_disk_name = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(manual_proj_name or f"{default_proj_stem}.3mf"))[:120]
                    if not proj_disk_name.lower().endswith(".3mf"):
                        proj_disk_name += ".3mf"
                    candidate_proj_path = os.path.join(tmp_dir, proj_disk_name)
                    with open(candidate_proj_path, "wb") as fh:
                        fh.write(manual_proj_bytes)
                    project_path = candidate_proj_path
                    project_name = os.path.basename(manual_proj_name or proj_disk_name)
                    project_source = "manual"
                else:
                    ok_native, native_info = _try_export_native_project_3mf_copy(candidate_proj_path)
                    _GCODE_DIAG["last_project_export_info"] = native_info
                    if ok_native:
                        project_path = candidate_proj_path
                        project_name = f"{orca_base or base_stem or 'projekt'}.3mf"
                        project_source = native_info
                    else:
                        active_proj_path = _get_orca_plater_project_path()
                        if active_proj_path and os.path.isfile(active_proj_path):
                            dirty = _is_orca_project_dirty()
                            live_cfg = _extract_live_project_settings_dict() if dirty else None
                            if _patch_project_3mf_copy_settings(active_proj_path, candidate_proj_path, live_cfg=live_cfg):
                                with open(candidate_proj_path, "rb") as fh:
                                    has_geom, _ = _inspect_3mf_zip_bytes(fh.read())
                                if has_geom:
                                    project_path = candidate_proj_path
                                    project_name = os.path.basename(active_proj_path)
                                    project_source = "saved_project_copy+live_cfg" if live_cfg else "saved_project_copy"

                        if not project_path and first_name.lower().endswith(".gcode.3mf"):
                            if _derive_project_3mf_from_sliced_3mf(first_bytes, candidate_proj_path):
                                project_path = candidate_proj_path
                                project_name = f"{orca_base or base_stem or 'projekt'}.3mf"
                                project_source = "derived_from_gcode_3mf"

                        if not project_path:
                            ok_host, host_info = _build_project_3mf_from_orca_host(candidate_proj_path)
                            _GCODE_DIAG["last_project_export_info"] = host_info
                            if ok_host:
                                project_path = candidate_proj_path
                                project_name = f"{orca_base or base_stem or 'projekt'}.3mf"
                                project_source = host_info

                if project_path and os.path.isfile(project_path):
                    if os.path.getsize(project_path) > MAX_BUNDLE_FILE_BYTES:
                        raise ForgeBaseApiError("Die Projekt-.3mf überschreitet das Limit von 250 MB.")

            return {
                "tmp_dir": tmp_dir,
                "plates": staged_plates,
                "sliced_path": staged_plates[0]["sliced_path"],
                "sliced_name": staged_plates[0]["sliced_name"],
                "project_path": project_path,
                "project_name": project_name,
                "project_source": project_source,
            }
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

    def _worker_load_gcode_orders(self, cfg: dict):
        try:
            base = normalize_server_url(cfg.get("server_url") or "")
            token = str(cfg.get("access_token") or "")
            data = http_json_request(f"{base}/api/orders", token=token, timeout=8.0)
            raw_orders = data.get("orders") if isinstance(data, dict) else (data if isinstance(data, list) else [])

            device_by_id = dict(getattr(self, "_cached_device_meta", None) or {})
            if not device_by_id:
                try:
                    res_resp = http_json_request(f"{base}/api/orders/resources", token=token, timeout=5.0)
                    for dev in (res_resp.get("devices") or []) if isinstance(res_resp, dict) else []:
                        if isinstance(dev, dict) and dev.get("id") is not None:
                            device_by_id[int(dev["id"])] = dev
                except Exception:
                    pass

            filtered = []
            for raw_o in (raw_orders or []):
                if not isinstance(raw_o, dict):
                    continue
                if str(raw_o.get("status") or "open").lower() not in ("active", "open"):
                    continue
                o = dict(raw_o)
                resolved_order_dev = _resolve_device_name(o.get("device_name"), o.get("device_id"), device_by_id)
                if resolved_order_dev:
                    o["device_name"] = resolved_order_dev
                raw_pos = o.get("positions")
                if isinstance(raw_pos, list):
                    enriched_pos = []
                    for p in raw_pos:
                        if isinstance(p, dict):
                            p_copy = dict(p)
                            p_dev = _resolve_device_name(p_copy.get("device_name"), p_copy.get("device_id"), device_by_id)
                            if p_dev:
                                p_copy["device_name"] = p_dev
                            enriched_pos.append(p_copy)
                    o["positions"] = enriched_pos

                # Modell-Ordner (für folder_id-Auswahl im Dialog)
                raw_folders = o.get("model_folders")
                o["model_folders"] = [
                    {
                        "id": f.get("id"),
                        "name": str(f.get("name") or f"Ordner #{f.get('id')}").strip(),
                        "position_id": f.get("position_id") or "",
                    }
                    for f in (raw_folders if isinstance(raw_folders, list) else [])
                    if isinstance(f, dict) and f.get("id") is not None
                ]

                # Bestehende Fertigungs- und Projekt-.3mf-Dateien (für optionales replace_file_id)
                raw_files = o.get("model_files")
                o["manufacturing_files"] = [
                    {
                        "id": str(mf.get("id") or ""),
                        "original_name": str(mf.get("original_name") or mf.get("filename") or "Projektdatei"),
                        "revision": int(mf.get("revision") or 1),
                        "position_id": str(mf.get("position_id") or ""),
                    }
                    for mf in (raw_files if isinstance(raw_files, list) else [])
                    if isinstance(mf, dict)
                    and mf.get("id")
                    and (
                        mf.get("file_role") == "manufacturing"
                        or (
                            mf.get("file_role") == "model"
                            and str(mf.get("ext") or "").lower() == "3mf"
                        )
                    )
                ]

                o["orca_upload_target"] = (
                    "production_plates"
                    if str(o.get("orca_upload_target") or "").strip().lower() == "production_plates"
                    else "single_slices"
                )
                o["planned_printers"] = extract_order_planned_printers(o, device_by_id)
                filtered.append(o)

            filtered.sort(key=lambda o: (0 if str(o.get("status") or "").lower() == "active" else 1, -(int(o.get("id") or 0))))
            payload = {
                "type": "gcode_state",
                "file": self._get_captured_file_summary(),
                "plates": self._get_captured_plates_summary(),
                "totals": self._get_captured_totals_summary(),
                "project": getattr(self, "_cached_project_summary", None),
                "can_slice": bool(getattr(self, "_cached_can_slice", False)),
                "diag": dict(_GCODE_DIAG),
                "orders": filtered,
                "busy": False,
                "error": "",
            }
        except Exception as exc:
            payload = {
                "type": "gcode_state",
                "file": self._get_captured_file_summary(),
                "plates": self._get_captured_plates_summary(),
                "totals": self._get_captured_totals_summary(),
                "project": getattr(self, "_cached_project_summary", None),
                "can_slice": bool(getattr(self, "_cached_can_slice", False)),
                "diag": dict(_GCODE_DIAG),
                "orders": [],
                "busy": False,
                "error": str(exc),
            }
        with self._gcode_lock:
            self._gcode_pending.append(payload)
            self._gcode_busy = False

    def _worker_upload_bundle(
        self,
        cfg: dict,
        order_id: int,
        staged: dict,
        position_id: str = "",
        folder_id: str = "",
        new_folder_name: str = "",
        replace_file_id: str = "",
        note: str = "",
        upload_target: str = "",
        position_allocations: list | None = None,
        plate_allocations_map: dict | None = None,
    ):
        tmp_dir = str(staged.get("tmp_dir") or "")
        staged_plates = list(staged.get("plates") or [])
        if not staged_plates and staged.get("sliced_path"):
            staged_plates = [{
                "plate_key": "plate_1",
                "plate_label": "Platte 1",
                "sliced_path": str(staged.get("sliced_path") or ""),
                "sliced_name": str(staged.get("sliced_name") or "druckjob.gcode"),
            }]
        project_path = str(staged.get("project_path") or "")
        project_name = str(staged.get("project_name") or "")
        cleanup_paths = [project_path] + [str(sp.get("sliced_path") or "") for sp in staged_plates]
        try:
            if not staged_plates:
                raise ForgeBaseApiError("Keine temporäre geslicete Datei gefunden.")

            proj_bytes = b""
            if project_path and os.path.isfile(project_path):
                with open(project_path, "rb") as fh:
                    proj_bytes = fh.read()

            base = normalize_server_url(cfg.get("server_url") or "")
            token = str(cfg.get("access_token") or "")

            sent_project = False
            linked_1_to_n = False
            last_rev = 1
            order_num = f"#{order_id}"
            profile_label = ""
            resolved_upload_target = upload_target or ""
            resolved_folder_id = folder_id
            resolved_project_file_id = ""
            sent_plate_keys: list[str] = []

            for idx, sp in enumerate(staged_plates):
                s_path = str(sp.get("sliced_path") or "")
                s_name = str(sp.get("sliced_name") or f"druckjob_{idx + 1}.gcode")
                if not s_path or not os.path.isfile(s_path):
                    raise ForgeBaseApiError(f"Temporäre Datei für {sp.get('plate_label') or s_name} nicht gefunden.")

                with open(s_path, "rb") as fh:
                    sliced_bytes = fh.read()

                upload_files: list[tuple[str, str, bytes]] = [
                    ("sliced_file", s_name, sliced_bytes)
                ]
                if idx == 0 and proj_bytes:
                    upload_files.append(("project_file", project_name or "projekt.3mf", proj_bytes))
                    sent_project = True

                sp_key = str(sp.get("plate_key") or "").strip()
                sp_allocs = None
                if isinstance(plate_allocations_map, dict) and sp_key and sp_key in plate_allocations_map:
                    sp_allocs = plate_allocations_map.get(sp_key)
                elif isinstance(plate_allocations_map, dict) and "__default__" in plate_allocations_map and len(staged_plates) == 1:
                    sp_allocs = plate_allocations_map.get("__default__")
                elif position_allocations:
                    sp_allocs = position_allocations

                effective_sp_pos_id = (
                    str(sp_allocs[0].get("position_id") or "").strip()
                    if isinstance(sp_allocs, list) and sp_allocs and isinstance(sp_allocs[0], dict)
                    else position_id
                )

                fields = {}
                if effective_sp_pos_id:
                    fields["position_id"] = effective_sp_pos_id
                if idx == 0 and new_folder_name:
                    fields["new_folder_name"] = new_folder_name
                elif resolved_folder_id:
                    fields["folder_id"] = resolved_folder_id
                # 1:N Multi-Plate-Verknüpfung: ab Platte 2 die von Platte 1 erhaltene project_file_id mitsenden
                if idx > 0 and resolved_project_file_id:
                    fields["project_file_id"] = resolved_project_file_id
                    linked_1_to_n = True
                if sp.get("plate_index"):
                    fields["plate_index"] = str(int(sp["plate_index"]))
                p_name_val = str(sp.get("plate_name") or sp.get("plate_label") or "").strip()
                if p_name_val:
                    fields["plate_name"] = p_name_val
                if len(staged_plates) == 1 and replace_file_id:
                    fields["replace_file_id"] = replace_file_id
                if upload_target:
                    fields["upload_target"] = upload_target
                if sp_allocs:
                    fields["position_allocations"] = json.dumps(sp_allocs, ensure_ascii=False)
                if note:
                    fields["note"] = (
                        f"{sp.get('plate_label')}: {note}"
                        if len(staged_plates) > 1 and sp.get("plate_label")
                        else note
                    )

                res = http_multipart_bundle_upload(
                    f"{base}/api/orders/{int(order_id)}/manufacturing-bundle",
                    token=token,
                    files=upload_files,
                    fields=fields,
                    timeout=180.0,
                )

                if isinstance(res, dict):
                    last_rev = int(res.get("revision") or last_rev)
                    order_num = str(res.get("order_number") or order_num)
                    if res.get("upload_target"):
                        resolved_upload_target = str(res.get("upload_target")).strip()
                    if res.get("folder_id") and not resolved_folder_id:
                        resolved_folder_id = str(res.get("folder_id"))
                    if not resolved_project_file_id:
                        pf_id = res.get("project_file_id")
                        if not pf_id and isinstance(res.get("project_file"), dict):
                            pf_id = res["project_file"].get("id")
                        if pf_id:
                            resolved_project_file_id = str(pf_id).strip()
                    p_lbl = str(res.get("profile_label") or "").strip()
                    if not p_lbl and isinstance(res.get("profile_signature"), dict):
                        p_lbl = str(res["profile_signature"].get("display_label") or "").strip()
                    if p_lbl:
                        profile_label = p_lbl

                sent_plate_keys.append(str(sp.get("plate_key") or ""))

            with _CAPTURED_GCODE_LOCK:
                sent_set = set(sent_plate_keys)
                for p in _CAPTURED_PLATES:
                    if str(p.get("plate_key") or "") in sent_set:
                        p["sent_to"] = order_num
                if _CAPTURED_GCODE and (not sent_set or str(_CAPTURED_GCODE.get("plate_key") or "") in sent_set):
                    _CAPTURED_GCODE["sent_to"] = order_num

            target_label = (
                "Fertigungsplatten"
                if resolved_upload_target == "production_plates"
                else "Einzel-Slices"
            )
            if len(staged_plates) > 1:
                parts = [f"✓ {len(staged_plates)} Platten an {order_num} gesendet ({target_label})"]
            else:
                parts = [f"✓ An {order_num} gesendet ({target_label} · Rev. {last_rev})"]
            if sent_project:
                parts.append("inkl. Projekt-.3mf (1:N)" if linked_1_to_n else "inkl. Projekt-.3mf")
            if profile_label:
                parts.append(f"Profil: {profile_label}")

            payload = {
                "type": "gcode_state",
                "file": self._get_captured_file_summary(),
                "plates": self._get_captured_plates_summary(),
                "totals": self._get_captured_totals_summary(),
                "project": getattr(self, "_cached_project_summary", None),
                "can_slice": bool(getattr(self, "_cached_can_slice", False)),
                "busy": False,
                "done": True,
                "profile_label": profile_label,
                "notice": " · ".join(parts),
                "error": "",
            }
        except Exception as exc:
            payload = {
                "type": "gcode_state",
                "file": self._get_captured_file_summary(),
                "plates": self._get_captured_plates_summary(),
                "totals": self._get_captured_totals_summary(),
                "project": getattr(self, "_cached_project_summary", None),
                "can_slice": bool(getattr(self, "_cached_can_slice", False)),
                "busy": False,
                "done": False,
                "error": str(exc),
            }
        finally:
            for p in cleanup_paths:
                if p and os.path.exists(p):
                    try:
                        os.remove(p)
                    except Exception:
                        pass
            if tmp_dir and os.path.isdir(tmp_dir):
                try:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                except Exception:
                    pass
            with self._gcode_lock:
                self._gcode_pending.append(payload)
                self._gcode_busy = False

    def handle_gcode_assign_message(self, data):
        self._ensure_state()
        if not isinstance(data, dict):
            return
        msg_type = str(data.get("type") or "")
        if msg_type == "poll":
            with self._gcode_lock:
                queued = list(self._gcode_pending)
                self._gcode_pending.clear()
            for p in queued:
                self._push_gcode_state(p)
            return

        cfg = self._read_cfg()
        if msg_type == "ready":
            self._cached_project_summary = self._get_project_3mf_summary()
            self._cached_can_slice = self._can_trigger_orca_slice()
            if not (cfg.get("server_url") and cfg.get("access_token")):
                self._push_gcode_state(
                    {
                        "type": "gcode_state",
                        "file": self._get_captured_file_summary(),
                        "plates": self._get_captured_plates_summary(),
                        "totals": self._get_captured_totals_summary(),
                        "project": self._cached_project_summary,
                        "can_slice": self._cached_can_slice,
                        "orders": [],
                        "busy": False,
                        "error": "Bitte zuerst in ForgeBase einloggen (⚙ Konfigurieren).",
                    }
                )
                return
            with self._gcode_lock:
                if self._gcode_busy:
                    return
                self._gcode_busy = True
            self._push_gcode_state(
                {
                    "type": "gcode_state",
                    "file": self._get_captured_file_summary(),
                    "plates": self._get_captured_plates_summary(),
                    "totals": self._get_captured_totals_summary(),
                    "project": self._cached_project_summary,
                    "can_slice": self._cached_can_slice,
                    "orders": [],
                    "busy": True,
                    "error": "",
                }
            )
            threading.Thread(
                target=self._worker_load_gcode_orders,
                args=(cfg,),
                daemon=True,
            ).start()
            return

        if msg_type == "trigger_slice":
            ok, msg = self._try_trigger_orca_slice()
            self._cached_project_summary = self._get_project_3mf_summary()
            self._push_gcode_state(
                {
                    "type": "gcode_state",
                    "file": self._get_captured_file_summary(),
                    "project": self._cached_project_summary,
                    "can_slice": self._can_trigger_orca_slice(),
                    "diag": dict(_GCODE_DIAG),
                    "busy": False,
                    "notice": msg if ok else "",
                    "error": "" if ok else msg,
                }
            )
            return

        if msg_type == "remove_plate":
            target_key = str(data.get("plate_key") or "").strip()
            if target_key:
                global _CAPTURED_GCODE
                with _CAPTURED_GCODE_LOCK:
                    _CAPTURED_PLATES[:] = [p for p in _CAPTURED_PLATES if str(p.get("plate_key") or "") != target_key]
                    _CAPTURED_GCODE = _CAPTURED_PLATES[-1] if _CAPTURED_PLATES else None
                self._push_gcode_state(
                    {
                        "type": "gcode_state",
                        "file": self._get_captured_file_summary(),
                        "plates": self._get_captured_plates_summary(),
                        "totals": self._get_captured_totals_summary(),
                        "project": self._get_project_3mf_summary(),
                        "can_slice": self._can_trigger_orca_slice(),
                        "diag": dict(_GCODE_DIAG),
                        "busy": False,
                        "error": "",
                    }
                )
            return

        if msg_type == "clear_plates":
            clear_captured_plates()
            self._push_gcode_state(
                {
                    "type": "gcode_state",
                    "file": None,
                    "plates": [],
                    "totals": None,
                    "project": self._get_project_3mf_summary(),
                    "can_slice": self._can_trigger_orca_slice(),
                    "diag": dict(_GCODE_DIAG),
                    "busy": False,
                    "error": "",
                }
            )
            return

        if msg_type == "set_manual_gcode":
            b64 = str(data.get("content_b64") or "")
            fname = str(data.get("filename") or "druckjob.gcode")
            try:
                raw_bytes = base64.b64decode(b64)
                if store_captured_gcode_bytes(raw_bytes, fname, manual=True):
                    with _CAPTURED_GCODE_LOCK:
                        if _CAPTURED_GCODE:
                            _CAPTURED_GCODE["prompted"] = True
                            _CAPTURED_GCODE["notified"] = True
                    self._cached_project_summary = self._get_project_3mf_summary()
                    self._push_gcode_state(
                        {
                            "type": "gcode_state",
                            "file": self._get_captured_file_summary(),
                            "plates": self._get_captured_plates_summary(),
                            "totals": self._get_captured_totals_summary(),
                            "project": self._cached_project_summary,
                            "can_slice": self._can_trigger_orca_slice(),
                            "diag": dict(_GCODE_DIAG),
                            "busy": False,
                            "error": "",
                        }
                    )
            except Exception as exc:
                self._push_gcode_state(
                    {
                        "type": "gcode_state",
                        "file": self._get_captured_file_summary(),
                        "project": self._get_project_3mf_summary(),
                        "can_slice": self._can_trigger_orca_slice(),
                        "diag": dict(_GCODE_DIAG),
                        "busy": False,
                        "error": f"Datei konnte nicht gelesen werden: {exc}",
                    }
                )
            return

        if msg_type == "set_manual_project_3mf":
            b64 = str(data.get("content_b64") or "")
            fname = str(data.get("filename") or "projekt.3mf")
            try:
                raw_bytes = base64.b64decode(b64)
                has_geom, _ = _inspect_3mf_zip_bytes(raw_bytes)
                if not has_geom:
                    raise ForgeBaseApiError("Die gewählte .3mf enthält keine gültige 3D-Geometrie.")
                with _CAPTURED_GCODE_LOCK:
                    _ACTIVE_PROJECT_STATE["manual_bytes"] = raw_bytes
                    _ACTIVE_PROJECT_STATE["manual_filename"] = os.path.basename(fname) or "projekt.3mf"
                self._cached_project_summary = self._get_project_3mf_summary()
                self._push_gcode_state(
                    {
                        "type": "gcode_state",
                        "file": self._get_captured_file_summary(),
                        "project": self._cached_project_summary,
                        "can_slice": self._can_trigger_orca_slice(),
                        "diag": dict(_GCODE_DIAG),
                        "busy": False,
                        "error": "",
                    }
                )
            except Exception as exc:
                self._push_gcode_state(
                    {
                        "type": "gcode_state",
                        "file": self._get_captured_file_summary(),
                        "project": self._get_project_3mf_summary(),
                        "can_slice": self._can_trigger_orca_slice(),
                        "diag": dict(_GCODE_DIAG),
                        "busy": False,
                        "error": f"Projekt-.3mf ungültig: {exc}",
                    }
                )
            return

        if msg_type == "clear_manual_project_3mf":
            with _CAPTURED_GCODE_LOCK:
                _ACTIVE_PROJECT_STATE["manual_bytes"] = None
                _ACTIVE_PROJECT_STATE["manual_filename"] = ""
            self._cached_project_summary = self._get_project_3mf_summary()
            self._push_gcode_state(
                {
                    "type": "gcode_state",
                    "file": self._get_captured_file_summary(),
                    "project": self._cached_project_summary,
                    "can_slice": self._can_trigger_orca_slice(),
                    "diag": dict(_GCODE_DIAG),
                    "busy": False,
                    "error": "",
                }
            )
            return

        if msg_type in ("upload_gcode", "upload_bundle"):
            order_id = data.get("order_id")
            position_id = str(data.get("position_id") or "").strip()
            folder_id = str(data.get("folder_id") or "").strip()
            new_folder_name = str(data.get("new_folder_name") or "").strip()
            replace_file_id = str(data.get("replace_file_id") or "").strip()
            upload_target = str(data.get("upload_target") or "").strip()
            raw_pos_allocs = data.get("position_allocations")
            position_allocations = [
                {
                    "position_id": str(a.get("position_id") or "").strip(),
                    "quantity": max(0, int(a.get("quantity") or 0)),
                }
                for a in (raw_pos_allocs if isinstance(raw_pos_allocs, list) else [])
                if isinstance(a, dict)
                and str(a.get("position_id") or "").strip()
                and int(a.get("quantity") or 0) > 0
            ]
            raw_alloc_map = data.get("plate_allocations_map")
            plate_allocations_map: dict[str, list[dict]] = {}
            if isinstance(raw_alloc_map, dict):
                for pk, arr in raw_alloc_map.items():
                    clean_pk = str(pk or "").strip()
                    if not clean_pk or not isinstance(arr, list):
                        continue
                    cleaned_arr = [
                        {
                            "position_id": str(a.get("position_id") or "").strip(),
                            "quantity": max(0, int(a.get("quantity") or 0)),
                        }
                        for a in arr
                        if isinstance(a, dict)
                        and str(a.get("position_id") or "").strip()
                        and int(a.get("quantity") or 0) > 0
                    ]
                    if cleaned_arr:
                        plate_allocations_map[clean_pk] = cleaned_arr
            custom_filename = str(data.get("filename") or "").strip()
            note = str(data.get("note") or data.get("notes") or "").strip()
            include_project = bool(data.get("include_project", True))
            raw_pkeys = data.get("plate_keys")
            plate_keys = [str(k) for k in raw_pkeys if str(k).strip()] if isinstance(raw_pkeys, list) else None
            if not order_id:
                return
            with self._gcode_lock:
                if self._gcode_busy:
                    return
                self._gcode_busy = True

            # Auf dem UI-Thread prüfen & alle gewählten Dateien sicher temporär erzeugen (ohne Projektpfad zu ändern!)
            try:
                self._cached_project_summary = self._get_project_3mf_summary()
                staged = self._prepare_bundle_temp_files_on_ui_thread(
                    custom_sliced_filename=custom_filename,
                    include_project_3mf=include_project,
                    plate_keys=plate_keys,
                )
            except Exception as exc:
                with self._gcode_lock:
                    self._gcode_busy = False
                self._push_gcode_state(
                    {
                        "type": "gcode_state",
                        "file": self._get_captured_file_summary(),
                        "project": self._cached_project_summary,
                        "can_slice": self._can_trigger_orca_slice(),
                        "diag": dict(_GCODE_DIAG),
                        "busy": False,
                        "done": False,
                        "error": str(exc),
                    }
                )
                return

            threading.Thread(
                target=self._worker_upload_bundle,
                args=(
                    cfg,
                    int(order_id),
                    staged,
                    position_id,
                    folder_id,
                    new_folder_name,
                    replace_file_id,
                    note,
                    upload_target,
                    position_allocations,
                    plate_allocations_map,
                ),
                daemon=True,
            ).start()


class ForgeBaseOrdersPage(orca.pages.PagesPluginCapabilityBase):
    """Main-window 'Aufträge' tab with 'Aufträge-Popup öffnen' button and live open 3D orders."""

    def get_name(self):
        return "Aufträge"

    def get_ui(self):
        return build_orders_html(is_popup=False)

    def on_load(self):
        global _ORDERS_PAGE_INSTANCE
        _ORDERS_PAGE_INSTANCE = self

    def on_unload(self):
        global _ORDERS_PAGE_INSTANCE
        if _ORDERS_PAGE_INSTANCE is self:
            _ORDERS_PAGE_INSTANCE = None

    def on_message(self, data):
        global _ORDERS_PAGE_INSTANCE
        _ORDERS_PAGE_INSTANCE = self
        if _PAGE_INSTANCE is not None:
            _PAGE_INSTANCE.handle_orders_message(data)


class ForgeBaseOrdersScript(orca.script.ScriptPluginCapabilityBase):
    """Open the interactive ForgeBase open 3D-print orders popup window from Plugins dialog."""

    def get_name(self):
        return "ForgeBase Offene Aufträge"

    def execute(self):
        if _PAGE_INSTANCE is None:
            return orca.ExecutionResult.success("Bitte Plugin unter Plugins einmal neu laden.")
        _PAGE_INSTANCE.open_orders_window()
        return orca.ExecutionResult.success("Auftrags-Popup geöffnet.")


class ForgeBaseSettingsScript(orca.script.ScriptPluginCapabilityBase):
    """Open the detached ForgeBase Settings & Login window from Plugins dialog."""

    def get_name(self):
        return "ForgeBase Einstellungen"

    def execute(self):
        if _PAGE_INSTANCE is None:
            return orca.ExecutionResult.success("Bitte Plugin unter Plugins einmal neu laden.")
        _PAGE_INSTANCE.open_settings_window()
        return orca.ExecutionResult.success("Einstellungsfenster geöffnet.")


class ForgeBaseStatusScript(orca.script.ScriptPluginCapabilityBase):
    """Non-blocking status check runnable from the Plugins dialog."""

    def get_name(self):
        return "ForgeBase Verbindungsstatus"

    def execute(self):
        if _SHARED_STATUS["logged_in"]:
            return orca.ExecutionResult.success(
                f"Verbunden mit {_SHARED_STATUS['server_url']} ({_SHARED_STATUS['username'] or 'Benutzer'}): "
                f"{_SHARED_STATUS['online']}/{_SHARED_STATUS['total']} online, {_SHARED_STATUS['printing']} druckt."
            )
        return orca.ExecutionResult.success(
            "Noch nicht verbunden. Starte „ForgeBase Einstellungen“ oder klicke in den Tabs oben rechts auf ⚙ Konfigurieren."
        )


class ForgeBaseSendGCodeScript(orca.script.ScriptPluginCapabilityBase):
    """Open the ForgeBase assignment window (accessible via Orca Speed Dial / Alt+1 shortcut)."""

    def get_name(self):
        return "An ForgeBase senden"

    def execute(self):
        if _PAGE_INSTANCE is None:
            return orca.ExecutionResult.success("Bitte Plugin unter Plugins einmal neu laden.")
        _PAGE_INSTANCE.open_gcode_assign_window()
        return orca.ExecutionResult.success("ForgeBase-Übergabefenster geöffnet.")


if hasattr(orca, "slicing") and hasattr(orca.slicing, "SlicingPipelineCapabilityBase"):
    class ForgeBaseGCodeAssignCapability(orca.slicing.SlicingPipelineCapabilityBase):
        """Capture freshly sliced G-code during psGCodePostProcess so it can be sent to a ForgeBase order."""

        def get_name(self):
            return "ForgeBase G-Code Erfassung"

        def execute(self, ctx):
            step_val = getattr(ctx, "step", None)
            _GCODE_DIAG["last_step_seen"] = str(step_val)
            step_enum = getattr(orca.slicing, "Step", None)
            target_step = getattr(step_enum, "psGCodePostProcess", None) if step_enum is not None else None
            if target_step is not None and step_val != target_step:
                return orca.ExecutionResult.success()
            gcode_path = getattr(ctx, "gcode_path", None) or getattr(ctx, "gcom_path", None)
            output_name = str(getattr(ctx, "output_name", "") or "")
            p_idx = None
            for attr in ("plate_index", "plate_id", "partplate_index", "index"):
                val = getattr(ctx, attr, None)
                if isinstance(val, int) and val >= 0:
                    p_idx = val + 1 if attr in ("plate_index", "partplate_index", "index") else (val if val >= 1 else 1)
                    break
            p_name = str(getattr(ctx, "plate_name", "") or "").strip()
            if gcode_path:
                if sync_captured_plates_from_temp_dir(
                    anchor_path=str(gcode_path),
                    output_name=output_name,
                    plate_index=p_idx,
                    plate_name=p_name,
                ):
                    page_inst = _PAGE_INSTANCE
                    if page_inst is not None:
                        page_inst._schedule_slice_handoff(delay_sec=1.1)
            return orca.ExecutionResult.success()
else:
    ForgeBaseGCodeAssignCapability = None


@orca.plugin
class ForgeBasePlugin(orca.base):
    def register_capabilities(self):
        if hasattr(orca, "request_permissions"):
            try:
                orca.request_permissions(threading=True, filesystem=True)
            except TypeError:
                try:
                    orca.request_permissions(threading=True, filesystem=["gcode_dir"])
                except TypeError:
                    orca.request_permissions(threading=True)
        orca.register_capability(ForgeBasePage)
        orca.register_capability(ForgeBaseOrdersScript)
        orca.register_capability(ForgeBaseSettingsScript)
        orca.register_capability(ForgeBaseStatusScript)
        orca.register_capability(ForgeBaseSendGCodeScript)
        if ForgeBaseGCodeAssignCapability is not None:
            _GCODE_DIAG["slicing_cap_registered"] = True
            orca.register_capability(ForgeBaseGCodeAssignCapability)
