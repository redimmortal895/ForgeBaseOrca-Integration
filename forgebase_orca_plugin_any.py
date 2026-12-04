# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "ForgeBase Integration"
# description = "FDM-Überwachungsmonitor, Aufträge-Tab mit Popup, G-Code-Auftragszuordnung beim Slicen sowie getrenntes Login-/Einstellungsfenster für ForgeBase."
# author = "redimmortal895"
# version = "0.6.1"
# ///

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
import orca


DEFAULT_CONFIG = {
    "server_url": "",
    "username": "",
    "access_token": "",
    "monitor_only": True,
    "auto_refresh_sec": 10,
}

_FDM_CATEGORY_TOKENS = {"3d drucker", "3d druck", "3d printer", "fdm drucker", "fdm"}
_NON_FDM_TECH_KEYWORDS = ("sla", "msla", "dlp", "lcd", "resin", "harz", "sls", "mjf")

ORDER_STATUS_LABELS = {
    "open": "Offen",
    "active": "In Arbeit",
    "completed": "Fertig",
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


def parse_gcode_quick_meta(raw_bytes: bytes) -> dict:
    """Extract print time, filament weight, printer model and layer height from G-code bytes."""
    meta = {"print_time": "", "weight_g": "", "printer_model": "", "layer_height": ""}
    if not raw_bytes:
        return meta
    head = raw_bytes[:65536]
    tail = raw_bytes[-65536:] if len(raw_bytes) > 65536 else b""
    text = (head + b"\n" + tail).decode("utf-8", errors="ignore")

    m_time = re.search(
        r";\s*estimated printing time(?:\s*\([^)]*\))?\s*=\s*([^\r\n]+)",
        text,
        re.IGNORECASE,
    )
    if m_time:
        meta["print_time"] = m_time.group(1).strip()[:60]

    m_w = re.search(
        r";\s*total filament used\s*\[g\]\s*=\s*([0-9]+(?:[.,][0-9]+)?)",
        text,
        re.IGNORECASE,
    )
    if m_w:
        meta["weight_g"] = m_w.group(1).replace(",", ".")
    else:
        m_wl = re.search(r";\s*filament used\s*\[g\]\s*=\s*([^\r\n]+)", text, re.IGNORECASE)
        if m_wl:
            vals = re.findall(r"[0-9]+(?:[.,][0-9]+)?", m_wl.group(1))
            if vals:
                try:
                    meta["weight_g"] = f"{sum(float(v.replace(',', '.')) for v in vals):.1f}"
                except ValueError:
                    pass

    m_p = re.search(r";\s*printer_model\s*=\s*([^\r\n]+)", text, re.IGNORECASE)
    if m_p:
        meta["printer_model"] = m_p.group(1).strip()[:100]

    m_l = re.search(r";\s*layer_height\s*=\s*([0-9]+(?:[.,][0-9]+)?)", text, re.IGNORECASE)
    if m_l:
        meta["layer_height"] = m_l.group(1).replace(",", ".")

    return meta


_CAPTURED_GCODE_LOCK = threading.Lock()
_CAPTURED_GCODE: dict | None = None


def store_captured_gcode(gcode_path: str) -> bool:
    """Read freshly sliced G-code from Orca's gcode_dir into memory for order assignment."""
    global _CAPTURED_GCODE
    if not gcode_path or not os.path.isfile(gcode_path):
        return False
    try:
        with open(gcode_path, "rb") as fh:
            raw_bytes = fh.read()
        if not raw_bytes:
            return False
        filename = os.path.basename(gcode_path) or "druckjob.gcode"
        if not filename.lower().endswith((".gcode", ".gco", ".bgcode", ".3mf")):
            filename += ".gcode"
        meta = parse_gcode_quick_meta(raw_bytes)
        with _CAPTURED_GCODE_LOCK:
            _CAPTURED_GCODE = {
                "bytes": raw_bytes,
                "filename": filename,
                "size": len(raw_bytes),
                "meta": meta,
                "captured_at": datetime.now().strftime("%H:%M:%S"),
                "prompted": False,
            }
        return True
    except Exception:
        return False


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


def build_order_card_view(order: dict) -> dict:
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
        "device_name": str(order.get("device_name") or "").strip(),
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
        build_order_card_view(order)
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
__COMMON_CSS__
    .card.status-printing { border-color: rgba(59, 130, 246, 0.55); }
    .card.status-paused { border-color: rgba(245, 158, 11, 0.55); }
    .card.status-error { border-color: rgba(239, 68, 68, 0.55); }
    .card.status-offline { opacity: 0.78; }
    .card-head {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 10px;
    }
    .card-title { font-size: 15px; font-weight: 700; line-height: 1.25; }
    .card-sub { font-size: 12px; color: var(--orca-muted, #a1a1aa); margin-top: 2px; }
    .badge {
      padding: 3px 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
      white-space: nowrap;
      border: 1px solid transparent;
    }
    .badge.printing { background: rgba(59, 130, 246, 0.16); color: #3b82f6; border-color: rgba(59, 130, 246, 0.4); }
    .badge.paused { background: rgba(245, 158, 11, 0.16); color: #d97706; border-color: rgba(245, 158, 11, 0.4); }
    .badge.finished { background: rgba(16, 185, 129, 0.16); color: #10b981; border-color: rgba(16, 185, 129, 0.4); }
    .badge.ready { background: rgba(16, 185, 129, 0.15); color: #10b981; border-color: rgba(16, 185, 129, 0.35); }
    .badge.error { background: rgba(239, 68, 68, 0.15); color: #ef4444; border-color: rgba(239, 68, 68, 0.35); }
    .badge.offline { background: rgba(148, 163, 184, 0.14); color: var(--orca-muted, #a1a1aa); border-color: rgba(148, 163, 184, 0.25); }
    .job-box {
      padding: 9px 10px;
      border-radius: 8px;
      border: 1px solid var(--orca-border, rgba(148, 163, 184, 0.22));
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .job-row { display: flex; justify-content: space-between; gap: 8px; align-items: center; font-size: 12px; }
    .job-name { font-family: ui-monospace, Consolas, monospace; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .progress-track { width: 100%; height: 6px; border-radius: 999px; background: rgba(148, 163, 184, 0.2); overflow: hidden; }
    .progress-fill { height: 100%; background: var(--orca-accent, #00aeae); border-radius: 999px; }
    .metrics { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
    .metric {
      padding: 8px 10px;
      border-radius: 8px;
      border: 1px solid var(--orca-border, rgba(148, 163, 184, 0.2));
      display: flex;
      flex-direction: column;
      gap: 3px;
    }
    .metric-label { font-size: 11px; color: var(--orca-muted, #a1a1aa); }
    .metric-val { font-family: ui-monospace, Consolas, monospace; font-weight: 600; font-size: 12px; }
    .materials { display: flex; flex-wrap: wrap; gap: 6px; }
    .mat-pill {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 3px 8px;
      border-radius: 999px;
      font-size: 11px;
      border: 1px solid var(--orca-border, rgba(148, 163, 184, 0.25));
    }
    .swatch { width: 9px; height: 9px; border-radius: 999px; border: 1px solid rgba(255, 255, 255, 0.35); flex-shrink: 0; }
    .card-foot {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      font-size: 11.5px;
      color: var(--orca-muted, #a1a1aa);
      border-top: 1px solid var(--orca-border, rgba(148, 163, 184, 0.2));
      padding-top: 8px;
    }
  </style>
</head>
<body>
  <div class="shell">
    <header class="topbar">
      <div class="brand">
        <h1>ForgeBase FDM-Monitor</h1>
        <span id="conn-pill" class="conn-pill"><span class="dot"></span><span id="conn-text">Nicht verbunden</span></span>
      </div>
      <div class="controls">
        <label class="check-label">
          <input id="monitor-only" type="checkbox" checked />
          <span>Nur Monitor</span>
        </label>
        <label class="check-label">
          <span>Auto:</span>
          <select id="auto-refresh">
            <option value="0">Aus</option>
            <option value="5">5s</option>
            <option value="10" selected>10s</option>
            <option value="30">30s</option>
          </select>
        </label>
        <button id="refresh-btn" type="button">↻ Aktualisieren</button>
        <button id="orders-btn" class="primary" type="button">Aufträge</button>
        <button id="settings-btn" class="icon-btn" type="button" title="ForgeBase konfigurieren & Login">⚙ Konfigurieren</button>
      </div>
    </header>

    <div id="error-box" class="alert hidden"></div>

    <div id="summary-bar" class="summary-bar">
      <div id="summary-chips" class="summary-chips"></div>
      <div id="last-updated">Noch nicht abgerufen</div>
    </div>

    <div id="devices-container"></div>
  </div>

  <script>
    const connPill = document.getElementById("conn-pill");
    const connText = document.getElementById("conn-text");
    const monitorOnlyEl = document.getElementById("monitor-only");
    const autoRefreshEl = document.getElementById("auto-refresh");
    const refreshBtn = document.getElementById("refresh-btn");
    const ordersBtn = document.getElementById("orders-btn");
    const settingsBtn = document.getElementById("settings-btn");
    const errorBox = document.getElementById("error-box");
    const summaryChips = document.getElementById("summary-chips");
    const lastUpdatedEl = document.getElementById("last-updated");
    const devicesContainer = document.getElementById("devices-container");

    let pollTimer = null;
    let autoTimer = null;
    let isBusy = false;
    let isLoggedIn = false;
    let lastAllDevices = [];
    let lastUpdatedAt = "";

    function el(tag, className, text) {
      const node = document.createElement(tag);
      if (className) node.className = className;
      if (text !== undefined && text !== null) node.textContent = String(text);
      return node;
    }

    function setBusy(busy) {
      isBusy = busy;
      refreshBtn.disabled = busy || !isLoggedIn;
      refreshBtn.textContent = busy ? "Lädt..." : "↻ Aktualisieren";
    }

    function showError(msg) {
      if (!msg) {
        errorBox.classList.add("hidden");
        errorBox.textContent = "";
      } else {
        errorBox.textContent = msg;
        errorBox.classList.remove("hidden");
      }
    }

    function startPendingPoll() {
      if (pollTimer !== null || !window.orca) return;
      pollTimer = setInterval(() => {
        orca.postMessage({ type: "poll" });
      }, 120);
    }

    function stopPendingPoll() {
      if (pollTimer !== null) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
    }

    function configureAutoRefresh(sec) {
      if (autoTimer !== null) {
        clearInterval(autoTimer);
        autoTimer = null;
      }
      const intervalSec = Number(sec) || 0;
      if (intervalSec > 0 && isLoggedIn && window.orca) {
        autoTimer = setInterval(() => {
          if (document.visibilityState === "visible" && !isBusy) {
            triggerRefresh();
          }
        }, intervalSec * 1000);
      }
    }

    function triggerRefresh() {
      if (!window.orca || !isLoggedIn || isBusy) return;
      setBusy(true);
      startPendingPoll();
      orca.postMessage({ type: "refresh" });
    }

    function renderDevices(devices, updatedAt) {
      const onlyMonitor = monitorOnlyEl.checked;
      const visible = onlyMonitor ? devices.filter((d) => d.show_on_monitor) : devices;

      const onlineCount = visible.filter((d) => d.status_key !== "offline").length;
      const printingCount = visible.filter((d) => d.status_key === "printing").length;

      summaryChips.replaceChildren(
        el("span", "chip", `FDM-Drucker: ${visible.length}${onlyMonitor && devices.length > visible.length ? ` / ${devices.length}` : ""}`),
        el("span", "chip", `Online: ${onlineCount}`),
        el("span", "chip", `Druckt: ${printingCount}`)
      );
      lastUpdatedEl.textContent = updatedAt ? `Stand: ${updatedAt}` : (isLoggedIn ? "Verbunden" : "Nicht verbunden");

      if (!isLoggedIn) {
        const empty = el("div", "empty");
        empty.appendChild(el("div", "", "Noch kein ForgeBase-Server verbunden."));
        const setupBtn = el("button", "primary", "⚙ ForgeBase konfigurieren & anmelden");
        setupBtn.type = "button";
        setupBtn.addEventListener("click", () => {
          if (window.orca) orca.postMessage({ type: "open_settings" });
        });
        empty.appendChild(setupBtn);
        devicesContainer.replaceChildren(empty);
        return;
      }

      if (visible.length === 0) {
        const msg = onlyMonitor && devices.length > 0
          ? "Keine FDM-Drucker mit aktivem Überwachungsmonitor-Haken gefunden. Deaktiviere 'Nur Monitor', um alle FDM-Drucker zu sehen."
          : "Keine FDM-Drucker von ForgeBase erhalten.";
        devicesContainer.replaceChildren(el("div", "empty", msg));
        return;
      }

      const grid = el("div", "grid");
      for (const d of visible) {
        const card = el("article", `card status-${d.status_key}`);

        const head = el("div", "card-head");
        const titleWrap = el("div");
        titleWrap.appendChild(el("div", "card-title", d.name));
        const subText = [d.subtitle, d.technology || d.category].filter(Boolean).join(" · ");
        if (subText) titleWrap.appendChild(el("div", "card-sub", subText));
        head.appendChild(titleWrap);
        head.appendChild(el("span", `badge ${d.status_key}`, d.status_label));
        card.appendChild(head);

        if (d.job_name || d.progress_pct !== null) {
          const jobBox = el("div", "job-box");
          const topRow = el("div", "job-row");
          topRow.appendChild(el("span", "job-name", d.job_name || "Aktiver Druckauftrag"));
          if (d.progress_pct !== null) {
            topRow.appendChild(el("strong", "", `${d.progress_pct}%`));
          }
          jobBox.appendChild(topRow);
          if (d.matched_order && d.matched_order.order_number) {
            const moRow = el("div", "job-row");
            const posTxt = d.matched_order.position_index
              ? ` · Pos. ${String(d.matched_order.position_index).padStart(2, "0")}`
              : "";
            const badge = el("span", "mat-pill", `Auftrag ${d.matched_order.order_number}${posTxt}`);
            badge.style.background = "rgba(37, 99, 235, 0.18)";
            badge.style.borderColor = "rgba(59, 130, 246, 0.45)";
            badge.style.color = "#60a5fa";
            badge.style.fontWeight = "700";
            moRow.appendChild(badge);
            jobBox.appendChild(moRow);
          }
          if (d.progress_pct !== null) {
            const track = el("div", "progress-track");
            const fill = el("div", "progress-fill");
            fill.style.width = `${Math.min(100, Math.max(0, d.progress_pct))}%`;
            track.appendChild(fill);
            jobBox.appendChild(track);
          }
          const times = [
            d.elapsed_label ? `Gedruckt: ${d.elapsed_label}` : "",
            d.remaining_label ? `Rest: ${d.remaining_label}` : "",
            d.total_label ? `Gesamt: ${d.total_label}` : ""
          ].filter(Boolean).join(" · ");
          if (times) {
            const timeRow = el("div", "job-row");
            timeRow.appendChild(el("span", "hint", times));
            jobBox.appendChild(timeRow);
          }
          card.appendChild(jobBox);
        }

        const metrics = el("div", "metrics");
        const extMetric = el("div", "metric");
        extMetric.appendChild(el("div", "metric-label", "Düse / Extruder"));
        if (d.extruders && d.extruders.length > 0) {
          for (const ext of d.extruders) {
            const prefix = ext.active ? `${ext.label} ★` : ext.label;
            extMetric.appendChild(el("div", "metric-val", `${prefix}: ${ext.text}`));
          }
        } else {
          extMetric.appendChild(el("div", "metric-val", "-- / -- °C"));
        }
        metrics.appendChild(extMetric);

        const bedMetric = el("div", "metric");
        bedMetric.appendChild(el("div", "metric-label", "Druckbett"));
        bedMetric.appendChild(el("div", "metric-val", d.bed_text || "-- / -- °C"));
        metrics.appendChild(bedMetric);
        card.appendChild(metrics);

        if (d.materials && d.materials.length > 0) {
          const mats = el("div", "materials");
          for (const m of d.materials) {
            const pill = el("span", "mat-pill");
            if (m.color_hex) {
              const sw = el("span", "swatch");
              sw.style.backgroundColor = m.color_hex;
              pill.appendChild(sw);
            }
            const headTag = d.toolheads_count > 1 ? `K${m.head}: ` : "";
            pill.appendChild(document.createTextNode(`${headTag}${m.label}`));
            mats.appendChild(pill);
          }
          card.appendChild(mats);
        }

        const foot = el("div", "card-foot");
        foot.appendChild(el("span", "", [d.ip_address || "Keine IP", d.api_system].filter(Boolean).join(" · ")));
        foot.appendChild(el("span", "", d.show_on_monitor ? "Monitor aktiv" : "Nur Geräteliste"));
        card.appendChild(foot);

        if (d.telemetry_error) {
          card.appendChild(el("div", "hint", `Hinweis: ${d.telemetry_error}`));
        }

        grid.appendChild(card);
      }
      devicesContainer.replaceChildren(grid);
    }

    function applyState(payload) {
      if (!payload) return;

      if (payload.config) {
        monitorOnlyEl.checked = Boolean(payload.config.monitor_only);
        autoRefreshEl.value = String(payload.config.auto_refresh_sec ?? 10);
      }

      isLoggedIn = Boolean(payload.logged_in);
      connPill.classList.toggle("connected", isLoggedIn);
      connText.textContent = isLoggedIn
        ? `Verbunden · ${payload.config?.server_url || ""} (${payload.config?.username || "Benutzer"})`
        : "Nicht verbunden";

      if (Array.isArray(payload.devices)) {
        lastAllDevices = payload.devices;
      }
      if (payload.updated_at !== undefined) {
        lastUpdatedAt = payload.updated_at || "";
      }

      showError(payload.error || "");
      setBusy(Boolean(payload.busy));
      if (payload.busy) {
        startPendingPoll();
      } else {
        stopPendingPoll();
      }

      renderDevices(lastAllDevices, lastUpdatedAt);
      configureAutoRefresh(autoRefreshEl.value);
    }

    if (window.orca) {
      orca.onMessage((msg) => {
        if (!msg || !msg.type) return;
        if (msg.type === "state") {
          applyState(msg);
        }
      });

      refreshBtn.addEventListener("click", () => {
        triggerRefresh();
      });

      ordersBtn.addEventListener("click", () => {
        orca.postMessage({ type: "open_orders_popup" });
      });

      settingsBtn.addEventListener("click", () => {
        orca.postMessage({ type: "open_settings" });
      });

      monitorOnlyEl.addEventListener("change", () => {
        orca.postMessage({
          type: "save_prefs",
          monitor_only: monitorOnlyEl.checked,
          auto_refresh_sec: Number(autoRefreshEl.value) || 0,
        });
        renderDevices(lastAllDevices, lastUpdatedAt);
      });

      autoRefreshEl.addEventListener("change", () => {
        const sec = Number(autoRefreshEl.value) || 0;
        orca.postMessage({
          type: "save_prefs",
          monitor_only: monitorOnlyEl.checked,
          auto_refresh_sec: sec,
        });
        configureAutoRefresh(sec);
      });

      orca.postMessage({ type: "ready" });
    }
  </script>
</body>
</html>
""".replace("__COMMON_CSS__", COMMON_CSS)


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
<title>ForgeBase – G-Code einem Auftrag zuordnen</title>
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
    padding: 14px 16px;
    background: var(--card);
    border-bottom: 1px solid var(--border);
  }
  h1 { margin: 0; font-size: 14px; font-weight: 700; display: flex; align-items: center; gap: 8px; }
  .meta { margin-top: 6px; font-size: 11px; color: var(--muted); display: flex; flex-wrap: wrap; gap: 6px; }
  .pill {
    display: inline-flex; align-items: center; gap: 4px;
    padding: 2px 8px; border-radius: 999px;
    background: rgba(59, 130, 246, 0.14); border: 1px solid rgba(59, 130, 246, 0.35);
    color: #93c5fd; font-family: ui-monospace, monospace; font-size: 10px; font-weight: 700;
  }
  main {
    flex: 1; overflow: hidden; display: flex; flex-direction: column;
    padding: 12px 16px; gap: 10px;
  }
  input, select {
    width: 100%; padding: 8px 10px; border-radius: 10px;
    border: 1px solid var(--border); background: var(--card); color: var(--text);
    font-size: 12px; outline: none;
  }
  input:focus, select:focus { border-color: #3b82f6; }
  label { display: block; font-size: 11px; font-weight: 600; color: #cbd5e1; margin-bottom: 4px; }
  .orders-list {
    flex: 1; overflow-y: auto; border: 1px solid var(--border);
    border-radius: 12px; background: var(--card); padding: 6px; display: flex; flex-direction: column; gap: 5px;
  }
  .order-item {
    padding: 8px 10px; border-radius: 9px; border: 1px solid transparent;
    cursor: pointer; transition: background .12s, border-color .12s;
  }
  .order-item:hover { background: rgba(148, 163, 184, 0.12); }
  .order-item.selected { background: rgba(37, 99, 235, 0.22); border-color: rgba(59, 130, 246, 0.65); }
  .order-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: 12px; font-weight: 700; }
  .order-sub { font-size: 11px; color: var(--muted); margin-top: 2px; }
  .st-active { color: #60a5fa; font-size: 10px; font-weight: 700; }
  .st-open { color: #94a3b8; font-size: 10px; font-weight: 700; }
  .status-msg { font-size: 11px; min-height: 16px; color: var(--muted); }
  .status-msg.ok { color: var(--ok); font-weight: 600; }
  .status-msg.err { color: var(--err); font-weight: 600; }
  footer {
    padding: 12px 16px; background: var(--card); border-top: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
  }
  button {
    padding: 8px 14px; border-radius: 10px; border: 1px solid var(--border);
    font-size: 12px; font-weight: 600; cursor: pointer;
  }
  .btn-skip { background: #334155; color: #f8fafc; }
  .btn-skip:hover { background: #475569; }
  .btn-send { background: var(--accent); border-color: var(--accent); color: #fff; }
  .btn-send:hover { background: var(--accent-hover); }
  .btn-send:disabled { opacity: 0.45; cursor: not-allowed; }
</style>
</head>
<body>
  <header>
    <h1>⚡ ForgeBase · G-Code einem Auftrag zuordnen</h1>
    <div id="fileMeta" class="meta">Lade G-Code-Infos…</div>
  </header>
  <main>
    <div>
      <input id="searchInput" type="text" placeholder="Auftrag suchen (Nummer, Titel, Kunde)…" />
    </div>
    <div id="ordersList" class="orders-list"></div>
    <div>
      <label for="posSelect">Position im Auftrag</label>
      <select id="posSelect"></select>
    </div>
    <div>
      <label for="noteInput">Notiz (optional)</label>
      <input id="noteInput" type="text" placeholder="z. B. Platte 1, 0.2mm PLA Schwarz…" />
    </div>
    <div id="statusMsg" class="status-msg">Lade Aufträge aus ForgeBase…</div>
  </main>
  <footer>
    <button id="skipBtn" type="button" class="btn-skip">Kein Auftrag (Überspringen)</button>
    <button id="sendBtn" type="button" class="btn-send" disabled>An Auftrag senden</button>
  </footer>

<script>
  let allOrders = [];
  let selectedOrderId = null;
  let busy = false;

  const fileMetaEl = document.getElementById("fileMeta");
  const searchInput = document.getElementById("searchInput");
  const ordersListEl = document.getElementById("ordersList");
  const posSelect = document.getElementById("posSelect");
  const noteInput = document.getElementById("noteInput");
  const statusMsg = document.getElementById("statusMsg");
  const skipBtn = document.getElementById("skipBtn");
  const sendBtn = document.getElementById("sendBtn");

  function fmtSize(bytes) {
    const b = Number(bytes || 0);
    if (b < 1024) return b + " B";
    if (b < 1024 * 1024) return (b / 1024).toFixed(1) + " KB";
    return (b / (1024 * 1024)).toFixed(2) + " MB";
  }

  function renderPositions(order) {
    posSelect.innerHTML = "";
    const optNone = document.createElement("option");
    optNone.value = "";
    optNone.textContent = "— Ohne bestimmte Position —";
    posSelect.appendChild(optNone);
    if (!order || !Array.isArray(order.positions)) return;
    order.positions.forEach((p, idx) => {
      const opt = document.createElement("option");
      opt.value = String(p.id || "");
      const num = "Pos. " + String(idx + 1).padStart(2, "0");
      const dev = p.device_name ? ` (${p.device_name})` : "";
      opt.textContent = `${num} · ${p.title || "Position"}${dev}`;
      posSelect.appendChild(opt);
    });
    if (order.positions.length === 1) {
      posSelect.value = String(order.positions[0].id || "");
    }
  }

  function renderOrders() {
    const q = (searchInput.value || "").trim().toLowerCase();
    ordersListEl.innerHTML = "";
    const filtered = allOrders.filter((o) => {
      if (!q) return true;
      const hay = `${o.order_number || ""} ${o.title || ""} ${o.customer_name || ""}`.toLowerCase();
      return hay.includes(q);
    });
    if (filtered.length === 0) {
      const empty = document.createElement("div");
      empty.style.padding = "16px";
      empty.style.textAlign = "center";
      empty.style.fontSize = "12px";
      empty.style.color = "#94a3b8";
      empty.textContent = allOrders.length === 0 ? "Keine aktiven/offenen Aufträge gefunden." : "Keine Treffer.";
      ordersListEl.appendChild(empty);
      selectedOrderId = null;
      renderPositions(null);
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
      const posCount = Array.isArray(o.positions) ? o.positions.length : 0;
      sub.textContent = [o.customer_name, `${posCount} Pos.`].filter(Boolean).join(" · ");
      div.appendChild(sub);
      ordersListEl.appendChild(div);
    });
    const current = filtered.find((o) => o.id === selectedOrderId) || null;
    renderPositions(current);
    sendBtn.disabled = busy || !current;
  }

  searchInput.addEventListener("input", renderOrders);
  skipBtn.addEventListener("click", () => {
    if (window.orca && typeof orca.close === "function") orca.close();
  });
  sendBtn.addEventListener("click", () => {
    if (busy || !selectedOrderId) return;
    busy = true;
    sendBtn.disabled = true;
    sendBtn.textContent = "Wird hochgeladen…";
    statusMsg.className = "status-msg";
    statusMsg.textContent = "Lade G-Code in ForgeBase hoch…";
    orca.postMessage({
      type: "upload_gcode",
      order_id: selectedOrderId,
      position_id: posSelect.value || "",
      notes: (noteInput.value || "").trim()
    });
  });

  if (window.orca && typeof orca.onMessage === "function") {
    orca.onMessage((msg) => {
      if (!msg || typeof msg !== "object") return;
      if (msg.type === "gcode_state") {
        busy = Boolean(msg.busy);
        const f = msg.file || null;
        fileMetaEl.innerHTML = "";
        if (f) {
          const addPill = (txt) => {
            const s = document.createElement("span");
            s.className = "pill";
            s.textContent = txt;
            fileMetaEl.appendChild(s);
          };
          addPill(f.filename || "druckjob.gcode");
          addPill(fmtSize(f.size));
          if (f.meta && f.meta.print_time) addPill("⏱ " + f.meta.print_time);
          if (f.meta && f.meta.weight_g) addPill("⚖ " + f.meta.weight_g + " g");
          if (f.meta && f.meta.printer_model) addPill(f.meta.printer_model);
        } else {
          fileMetaEl.textContent = "Kein geslicter G-Code im Zwischenspeicher. Bitte zuerst slicen.";
        }
        if (Array.isArray(msg.orders)) {
          allOrders = msg.orders;
          renderOrders();
        }
        if (msg.error) {
          statusMsg.className = "status-msg err";
          statusMsg.textContent = msg.error;
          sendBtn.textContent = "An Auftrag senden";
          sendBtn.disabled = !selectedOrderId || !f;
        } else if (msg.notice) {
          statusMsg.className = "status-msg ok";
          statusMsg.textContent = msg.notice;
          if (msg.done && window.orca && typeof orca.close === "function") {
            setTimeout(() => orca.close(), 900);
          }
        } else if (!busy) {
          statusMsg.className = "status-msg";
          statusMsg.textContent = allOrders.length > 0
            ? "Auftrag & Position wählen oder überspringen."
            : "Keine offenen/aktiven Aufträge gefunden.";
          sendBtn.textContent = "An Auftrag senden";
          sendBtn.disabled = !selectedOrderId || !f;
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
            self._pending = []
            self._worker_busy = False
            self._cached_devices = []
            self._cached_updated_at = ""
            self._cached_error = ""
            self._orders_win = None
            self._orders_lock = threading.Lock()
            self._orders_pending = []
            self._orders_busy = False
            self._cached_orders = []
            self._cached_orders_at = ""
            self._cached_device_meta = {}
            self._settings_win = None
            self._settings_lock = threading.Lock()
            self._settings_pending = []
            self._settings_busy = False
            self._gcode_win = None
            self._gcode_lock = threading.Lock()
            self._gcode_pending = []
            self._gcode_busy = False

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

    def _try_open_pending_gcode_popup(self) -> bool:
        """Open the G-Code assignment popup if a freshly sliced G-Code is waiting (UI-thread safe)."""
        with _CAPTURED_GCODE_LOCK:
            if not _CAPTURED_GCODE or _CAPTURED_GCODE.get("prompted"):
                return False
        cfg = self._read_cfg()
        if not (cfg.get("server_url") and cfg.get("access_token")):
            return False
        try:
            opened = bool(self.open_gcode_assign_window())
        except Exception:
            opened = False
        if opened:
            with _CAPTURED_GCODE_LOCK:
                if _CAPTURED_GCODE:
                    _CAPTURED_GCODE["prompted"] = True
        return opened

    def on_lifecycle_event(self, event, ctx=None):
        """Automatically open the G-Code -> Order assignment popup after slicing/export finishes."""
        self._ensure_state()
        evt_enum = getattr(orca, "LifecycleEvent", None)
        if evt_enum is None:
            return
        finish_events = tuple(
            ev
            for ev in (
                getattr(evt_enum, "GCodeExportFinished", None),
                getattr(evt_enum, "SlicingJobComplete", None),
            )
            if ev is not None
        )
        if event not in finish_events:
            return
        call_after = getattr(getattr(orca, "host", None), "ui", None)
        call_after_fn = getattr(call_after, "call_after", None) if call_after is not None else None
        if callable(call_after_fn):
            try:
                call_after_fn(self._try_open_pending_gcode_popup)
                return
            except Exception:
                pass
        # Fallback: direkt versuchen; falls Worker-Thread blockiert, übernimmt der nächste UI-Poll-Tick
        self._try_open_pending_gcode_popup()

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
        }

    def _sync_shared_summary(self, cfg: dict, devices: list | None = None):
        logged_in = bool(cfg.get("server_url") and cfg.get("access_token"))
        devs = self._cached_devices if devices is None else devices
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
            "devices": self._cached_devices if devices is None else devices,
            "updated_at": self._cached_updated_at if updated_at is None else updated_at,
            "error": error,
            "busy": busy,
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

    def _spawn_bg_worker(self, lock, pending_list: list, busy_attr: str, task_fn, on_perm_error):
        """Run an HTTP task in a daemon thread and store its outcome for UI-thread polling."""
        with lock:
            if getattr(self, busy_attr):
                return False
            setattr(self, busy_attr, True)

        def _runner():
            try:
                outcome = task_fn()
            except Exception as exc:
                outcome = {"kind": "error", "error": f"Unerwarteter Fehler: {exc}", "status_code": None}
            with lock:
                pending_list.append(outcome)
                setattr(self, busy_attr, False)

        try:
            thread = threading.Thread(target=_runner, daemon=True)
            thread.start()
            return True
        except PermissionError:
            with lock:
                setattr(self, busy_attr, False)
            on_perm_error()
            return False

    def _start_worker(self, task_fn, cfg_for_error: dict):
        self._ensure_state()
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

    def _apply_worker_outcome(self, outcome: dict) -> dict:
        kind = outcome.get("kind")

        if kind == "refresh_ok":
            cfg = self._read_cfg()
            self._cached_devices = outcome["cards"]
            self._cached_device_meta = outcome.get("device_meta") or self._cached_device_meta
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
            self._cached_devices = []
            self._cached_updated_at = ""
            return self._build_state_payload(
                cfg,
                devices=[],
                updated_at="",
                error="Session abgelaufen – bitte über ⚙ Konfigurieren neu anmelden.",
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
            "busy": busy,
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
        )

    def _apply_orders_outcome(self, outcome: dict) -> dict:
        kind = outcome.get("kind")
        if kind == "orders_ok":
            cfg = self._read_cfg()
            self._cached_orders = outcome["orders"]
            self._cached_device_meta = outcome.get("device_meta") or self._cached_device_meta
            self._cached_orders_at = outcome["updated_at"]
            _SHARED_STATUS["open_orders"] = sum(
                1 for o in self._cached_orders if o.get("status") == "open"
            )
            return self._build_orders_payload(cfg, error="", busy=False)

        if outcome.get("status_code") == 401:
            cfg = self._write_cfg({"access_token": ""})
            self._cached_orders = []
            self._cached_orders_at = ""
            _SHARED_STATUS["open_orders"] = None
            self._push_monitor_state_safe(
                self._build_state_payload(
                    cfg,
                    devices=[],
                    updated_at="",
                    error="Session abgelaufen – bitte über ⚙ Konfigurieren neu anmelden.",
                    busy=False,
                )
            )
            return self._build_orders_payload(
                cfg,
                error="Session abgelaufen – bitte über ⚙ Konfigurieren neu anmelden.",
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
                self._push_orders_state(self._apply_orders_outcome(drained))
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

    def _push_settings_state(self, payload: dict):
        win = getattr(self, "_settings_win", None)
        if win is not None:
            try:
                if win.is_open():
                    win.post(payload)
            except Exception:
                pass

    def _worker_save_settings(
        self,
        raw_url: str,
        username: str,
        password: str,
        monitor_only: bool,
        auto_refresh_sec: int,
        existing_cfg: dict,
    ) -> dict:
        try:
            server_url = normalize_server_url(raw_url)
            clean_user = str(username or "").strip()
            if not clean_user:
                raise ForgeBaseApiError("Bitte einen Benutzernamen eingeben.")

            existing_url = str(existing_cfg.get("server_url") or "").strip()
            existing_user = str(existing_cfg.get("username") or "").strip()
            existing_token = str(existing_cfg.get("access_token") or "").strip()

            need_login = bool(password) or not existing_token or server_url != existing_url or clean_user != existing_user
            if need_login:
                if not password:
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
            }
        except ForgeBaseApiError as exc:
            return {
                "kind": "settings_err",
                "error": str(exc),
                "status_code": exc.status_code,
            }

    def _apply_settings_outcome(self, outcome: dict) -> dict:
        if outcome.get("kind") == "settings_ok":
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
            self._cached_device_meta = outcome.get("device_meta") or self._cached_device_meta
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
            if outcome.get("did_login"):
                self._cached_orders = []
                self._cached_orders_at = ""
                self._start_orders_worker(cfg)
            else:
                self._push_orders_state(self._build_orders_payload(cfg, busy=self._orders_busy))
            notice = "Erfolgreich mit ForgeBase verbunden und gespeichert!" if outcome.get("did_login") else "Einstellungen gespeichert."
            return self._build_settings_payload(cfg, notice=notice, busy=False)

        if outcome.get("status_code") == 401:
            cfg = self._write_cfg({"access_token": ""})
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
                self._push_settings_state(self._apply_settings_outcome(drained))
            elif not still_busy:
                self._push_settings_state(self._build_settings_payload(self._read_cfg(), busy=False))
            return

        if msg_type == "ready":
            self._push_settings_state(self._build_settings_payload(self._read_cfg(), busy=self._settings_busy))
            return

        if msg_type == "logout":
            cfg = self._write_cfg({"access_token": ""})
            self._cached_devices = []
            self._cached_updated_at = ""
            self._cached_orders = []
            self._cached_orders_at = ""
            _SHARED_STATUS["open_orders"] = None
            self._push_monitor_state_safe(
                self._build_state_payload(cfg, devices=[], updated_at="", error="", busy=False)
            )
            self._push_orders_state(self._build_orders_payload(cfg, busy=False))
            self._push_settings_state(self._build_settings_payload(cfg, notice="Abgemeldet.", busy=False))
            return

        if msg_type == "save_settings":
            cfg = self._read_cfg()
            raw_url = str(data.get("server_url") or "")
            username = str(data.get("username") or "")
            password = str(data.get("password") or "")
            mon_only = bool(data.get("monitor_only", True))
            auto_sec = int(data.get("auto_refresh_sec") or 0)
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
            if drained is not None:
                self.post_message(self._apply_worker_outcome(drained))
            elif not still_busy:
                self.post_message(self._build_state_payload(self._read_cfg(), busy=False))
            else:
                self.post_message({"type": "noop"})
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
            return

        if msg_type == "open_orders_popup":
            self.open_orders_window()
            return

        if msg_type == "open_settings":
            self.open_settings_window()
            return

        if msg_type == "refresh":
            cfg = self._read_cfg()
            token = str(cfg.get("access_token") or "").strip()
            raw_url = str(cfg.get("server_url") or "").strip()
            if not token or not raw_url:
                self.post_message(self._build_state_payload(cfg, busy=False))
                return
            self._start_worker(lambda: self._worker_refresh(raw_url, token), cfg)
            return

        if msg_type == "save_prefs":
            self._write_cfg(
                {
                    "monitor_only": bool(data.get("monitor_only", True)),
                    "auto_refresh_sec": int(data.get("auto_refresh_sec") or 0),
                }
            )


    def open_gcode_assign_window(self):
        """Open the native Orca popup to assign the freshly sliced G-Code to a ForgeBase order."""
        self._ensure_state()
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
            title="ForgeBase – G-Code einem Auftrag zuordnen",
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

    def _get_captured_file_summary(self) -> dict | None:
        with _CAPTURED_GCODE_LOCK:
            if not _CAPTURED_GCODE:
                return None
            return {
                "filename": _CAPTURED_GCODE["filename"],
                "size": _CAPTURED_GCODE["size"],
                "meta": dict(_CAPTURED_GCODE.get("meta") or {}),
                "captured_at": _CAPTURED_GCODE.get("captured_at") or "",
            }

    def _worker_load_gcode_orders(self, cfg: dict):
        try:
            base = normalize_server_url(cfg.get("server_url") or "")
            token = str(cfg.get("access_token") or "")
            data = http_json_request(f"{base}/api/orders", token=token, timeout=8.0)
            raw_orders = data.get("orders") if isinstance(data, dict) else (data if isinstance(data, list) else [])
            filtered = [
                o for o in (raw_orders or [])
                if isinstance(o, dict) and str(o.get("status") or "open").lower() in ("active", "open")
            ]
            filtered.sort(key=lambda o: (0 if str(o.get("status") or "").lower() == "active" else 1, -(int(o.get("id") or 0))))
            payload = {
                "type": "gcode_state",
                "file": self._get_captured_file_summary(),
                "orders": filtered,
                "busy": False,
                "error": "",
            }
        except Exception as exc:
            payload = {
                "type": "gcode_state",
                "file": self._get_captured_file_summary(),
                "orders": [],
                "busy": False,
                "error": str(exc),
            }
        with self._gcode_lock:
            self._gcode_pending.append(payload)
            self._gcode_busy = False

    def _worker_upload_gcode(self, cfg: dict, order_id: int, position_id: str, notes: str):
        try:
            with _CAPTURED_GCODE_LOCK:
                cap = dict(_CAPTURED_GCODE) if _CAPTURED_GCODE else None
            if not cap or not cap.get("bytes"):
                raise ForgeBaseApiError("Kein geslicter G-Code im Zwischenspeicher vorhanden.")
            base = normalize_server_url(cfg.get("server_url") or "")
            token = str(cfg.get("access_token") or "")
            res = http_multipart_upload(
                f"{base}/api/orders/{int(order_id)}/files",
                token=token,
                file_bytes=cap["bytes"],
                filename=cap["filename"],
                fields={"position_id": position_id or "", "notes": notes or ""},
                timeout=90.0,
            )
            order_num = ""
            if isinstance(res, dict) and isinstance(res.get("order"), dict):
                order_num = str(res["order"].get("order_number") or "")
            payload = {
                "type": "gcode_state",
                "file": self._get_captured_file_summary(),
                "busy": False,
                "done": True,
                "notice": f"✓ G-Code erfolgreich in Auftrag {order_num or ('#' + str(order_id))} (Fertigungsdaten) gespeichert!",
                "error": "",
            }
        except Exception as exc:
            payload = {
                "type": "gcode_state",
                "file": self._get_captured_file_summary(),
                "busy": False,
                "done": False,
                "error": str(exc),
            }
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
            if not (cfg.get("server_url") and cfg.get("access_token")):
                self._push_gcode_state(
                    {
                        "type": "gcode_state",
                        "file": self._get_captured_file_summary(),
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

        if msg_type == "upload_gcode":
            order_id = data.get("order_id")
            position_id = str(data.get("position_id") or "").strip()
            notes = str(data.get("notes") or "").strip()
            if not order_id:
                return
            with self._gcode_lock:
                if self._gcode_busy:
                    return
                self._gcode_busy = True
            threading.Thread(
                target=self._worker_upload_gcode,
                args=(cfg, int(order_id), position_id, notes),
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
    """Manually open the G-Code -> ForgeBase Order assignment popup for the last sliced file."""

    def get_name(self):
        return "ForgeBase G-Code an Auftrag senden"

    def execute(self):
        if _PAGE_INSTANCE is None:
            return orca.ExecutionResult.success("Bitte Plugin unter Plugins einmal neu laden.")
        _PAGE_INSTANCE.open_gcode_assign_window()
        return orca.ExecutionResult.success("G-Code-Zuordnungsfenster geöffnet.")


if hasattr(orca, "slicing") and hasattr(orca.slicing, "SlicingPipelineCapabilityBase"):
    class ForgeBaseGCodeAssignCapability(orca.slicing.SlicingPipelineCapabilityBase):
        """Capture freshly sliced G-code during psGCodePostProcess so it can be sent to a ForgeBase order."""

        def get_name(self):
            return "ForgeBase G-Code Erfassung"

        def execute(self, ctx):
            step_enum = getattr(orca.slicing, "Step", None)
            target_step = getattr(step_enum, "psGCodePostProcess", None) if step_enum is not None else None
            if target_step is not None and getattr(ctx, "step", None) != target_step:
                return orca.ExecutionResult.success()
            gcode_path = getattr(ctx, "gcode_path", None) or getattr(ctx, "gcom_path", None)
            if gcode_path:
                store_captured_gcode(str(gcode_path))
            return orca.ExecutionResult.success()
else:
    ForgeBaseGCodeAssignCapability = None


@orca.plugin
class ForgeBasePlugin(orca.base):
    def register_capabilities(self):
        if hasattr(orca, "request_permissions"):
            try:
                orca.request_permissions(threading=True, filesystem=["gcode_dir"])
            except TypeError:
                orca.request_permissions(threading=True)
        orca.register_capability(ForgeBasePage)
        orca.register_capability(ForgeBaseOrdersPage)
        orca.register_capability(ForgeBaseOrdersScript)
        orca.register_capability(ForgeBaseSettingsScript)
        orca.register_capability(ForgeBaseStatusScript)
        orca.register_capability(ForgeBaseSendGCodeScript)
        if ForgeBaseGCodeAssignCapability is not None:
            orca.register_capability(ForgeBaseGCodeAssignCapability)
