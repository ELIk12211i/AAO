# -*- coding: utf-8 -*-
"""
server/app/services/license_service.py
--------------------------------------
Business logic for /license/* endpoints.

Each public function returns a dict ready to serialise as JSON, matching
the unified ``LicenseResponse`` contract (see ``schemas.py``). The
routes layer simply hands that dict back to FastAPI.

Event-logging hooks write to the ``events`` and ``activations`` tables
via :mod:`app.services.events_service`. Every hook is wrapped in a
try/except so that a logging failure can never break the licensing flow.
"""

from __future__ import annotations

import datetime as _dt
import random
import secrets
import string
from typing import Any, Dict, Optional

from ..database import get_connection
from . import events_service as _evt


# ---------------------------------------------------------------------------
# Constants (must match the client-side enums in licensing/models.py)
# ---------------------------------------------------------------------------
LICENSE_TYPE_TRIAL    = "trial_14_days"
LICENSE_TYPE_YEARLY   = "yearly"
LICENSE_TYPE_LIFETIME = "lifetime"

TRIAL_DAYS  = 14
YEARLY_DAYS = 365

# ---------------------------------------------------------------------------
# Periodic-validation windows (additive — never shortens existing behaviour).
#
# After every successful /license/validate the server writes
# ``next_validation_due_at = now + VALIDATION_RECHECK_DAYS`` on the row.
# The desktop client additionally tracks an ``offline_grace_until`` locally
# (see licensing/license_manager.py) so that short internet outages do not
# switch the app to Demo prematurely.
# ---------------------------------------------------------------------------
VALIDATION_RECHECK_DAYS = 3
VALIDATION_OFFLINE_GRACE_DAYS = 7


# ---------------------------------------------------------------------------
# Canonical status enum for the unified response.
# ---------------------------------------------------------------------------
STATUS_ACTIVE           = "active"
STATUS_UNUSED           = "unused"
STATUS_DISABLED         = "disabled"
STATUS_EXPIRED          = "expired"
STATUS_NOT_FOUND        = "not_found"
STATUS_MACHINE_MISMATCH = "machine_mismatch"
STATUS_TRIAL_USED       = "trial_used"
STATUS_RESET            = "reset"


# ---------------------------------------------------------------------------
# Custom exception — the routes layer turns these into HTTP 400 responses.
# ---------------------------------------------------------------------------
class LicenseError(Exception):
    """Domain error raised for any invalid license operation."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0)


def _iso(dt: _dt.datetime | None) -> str | None:
    return None if dt is None else dt.isoformat()


def _parse(iso_str: str | None) -> _dt.datetime | None:
    if not iso_str:
        return None
    try:
        s = str(iso_str)
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        d = _dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=_dt.timezone.utc)
        return d
    except Exception:
        return None


def _row_to_dict(row) -> Dict[str, Any]:
    if row is None:
        return {}
    return {k: row[k] for k in row.keys()}


def _normalise_license_type(lt: str) -> str:
    v = (lt or "").strip().lower()
    if v == "trial":
        return LICENSE_TYPE_TRIAL
    return v


def _response(
    row: Dict[str, Any],
    message: str = "",
    success: bool = True,
    status: Optional[str] = None,
    is_demo: Optional[bool] = None,
) -> Dict[str, Any]:
    """Build a unified response dict."""
    final_status = (status or row.get("status") or "").strip()
    if is_demo is None:
        is_demo = final_status in (
            STATUS_DISABLED, STATUS_EXPIRED, STATUS_NOT_FOUND,
            STATUS_MACHINE_MISMATCH, STATUS_TRIAL_USED,
        )

    key = row.get("serial_key")
    return {
        "success":        bool(success),
        "status":         final_status or STATUS_UNUSED,
        "license_type":   row.get("license_type"),
        "license_key":    key,
        "serial_key":     key,
        "machine_id":     row.get("machine_id"),
        "activated_at":   row.get("activated_at"),
        "expires_at":     row.get("expires_at"),
        "customer_name":  row.get("customer_name") or "",
        "customer_email": row.get("customer_email") or "",
        "is_demo":        bool(is_demo),
        "message":        message or "",
        "notes":          row.get("notes") or "",
        "created_at":     row.get("created_at"),
        # --- Periodic-validation bookkeeping (additive fields) ---------
        "last_validation_at":      row.get("last_validation_at"),
        "next_validation_due_at":  row.get("next_validation_due_at"),
        "validation_status":       row.get("validation_status") or "",
        "validation_message":      row.get("validation_message") or "",
        "recheck_days":            VALIDATION_RECHECK_DAYS,
        "offline_grace_days":      VALIDATION_OFFLINE_GRACE_DAYS,
    }


def _error_response(
    status_enum: str,
    message: str,
    serial_key: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "success":        True,
        "status":         status_enum,
        "license_type":   None,
        "license_key":    serial_key,
        "serial_key":     serial_key,
        "machine_id":     None,
        "activated_at":   None,
        "expires_at":     None,
        "customer_name":  "",
        "customer_email": "",
        "is_demo":        True,
        "message":        message,
        "notes":          "",
        "created_at":     None,
        # --- Periodic-validation bookkeeping (additive fields) ---------
        "last_validation_at":     None,
        "next_validation_due_at": None,
        "validation_status":      status_enum or "failed",
        "validation_message":     message or "",
        "recheck_days":           VALIDATION_RECHECK_DAYS,
        "offline_grace_days":     VALIDATION_OFFLINE_GRACE_DAYS,
    }


def _compute_expiry(license_type: str, started: _dt.datetime,
                    days: Optional[int] = None) -> str | None:
    if license_type == LICENSE_TYPE_LIFETIME:
        return None
    if license_type == LICENSE_TYPE_YEARLY:
        n = int(days) if days else YEARLY_DAYS
        return _iso(started + _dt.timedelta(days=n))
    if license_type == LICENSE_TYPE_TRIAL:
        return _iso(started + _dt.timedelta(days=TRIAL_DAYS))
    return None


def _is_expired(iso_str: str | None) -> bool:
    dt = _parse(iso_str)
    if dt is None:
        return False
    return dt <= _now()


def _safe(fn, *args, **kwargs) -> None:
    try:
        fn(*args, **kwargs)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Public service functions
# ---------------------------------------------------------------------------

def activate(serial: str, mid: str, ip: str = "", user_agent: str = "") -> Dict[str, Any]:
    serial = (serial or "").strip()
    mid = (mid or "").strip()
    if not serial or not mid:
        raise LicenseError("יש לספק מפתח רישיון ומזהה מחשב.")

    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM licenses WHERE serial_key = ?", (serial,)
        ).fetchone()
        if row is None:
            _safe(_evt.log_event, None, mid,
                  _evt.EVENT_ACTIVATION_FAILED,
                  message=f"serial not found: {serial}", ip=ip, actor="client")
            raise LicenseError("מפתח הרישיון לא נמצא במערכת.")

        data = _row_to_dict(row)

        if data.get("status") == STATUS_DISABLED:
            _safe(_evt.log_event, serial, mid,
                  _evt.EVENT_ACTIVATION_FAILED,
                  message="license disabled", ip=ip, actor="client")
            return _response(
                data,
                message="הרישיון בוטל — יש לפנות לתמיכה",
                status=STATUS_DISABLED,
                is_demo=True,
            )

        bound_mid = data.get("machine_id") or ""
        if bound_mid and bound_mid != mid:
            _safe(_evt.log_event, serial, mid,
                  _evt.EVENT_ACTIVATION_MACHINE_MISMATCH,
                  message=f"bound to {bound_mid}", ip=ip, actor="client")
            _safe(_evt.record_activation, serial, mid, ip, "rejected",
                  "machine mismatch", user_agent)
            raise LicenseError(
                "הרישיון הופעל כבר על מחשב אחר. "
                "ניתן לאפס דרך התמיכה."
            )

        if bound_mid == mid and data.get("status") == "active":
            if _is_expired(data.get("expires_at")):
                conn.execute(
                    "UPDATE licenses SET status = 'expired' WHERE serial_key = ?",
                    (serial,),
                )
                data["status"] = "expired"
                _safe(_evt.log_event, serial, mid,
                      _evt.EVENT_YEARLY_EXPIRED if data.get("license_type") ==
                      LICENSE_TYPE_YEARLY else _evt.EVENT_VALIDATION_EXPIRED,
                      ip=ip, actor="client")
                raise LicenseError("תוקף הרישיון פג.")
            _safe(_evt.log_event, serial, mid,
                  _evt.EVENT_ACTIVATION_ALREADY_USED, ip=ip, actor="client")
            _safe(_evt.record_activation, serial, mid, ip, "active",
                  "already active on same machine", user_agent)
            return _response(data, "הרישיון כבר פעיל במחשב זה.",
                             status=STATUS_ACTIVE, is_demo=False)

        now = _now()
        activated_at = _iso(now)
        expires_at   = _compute_expiry(str(data.get("license_type")), now)

        conn.execute(
            """
            UPDATE licenses
               SET machine_id   = ?,
                   status       = 'active',
                   activated_at = COALESCE(activated_at, ?),
                   expires_at   = COALESCE(expires_at, ?)
             WHERE serial_key = ?
            """,
            (mid, activated_at, expires_at, serial),
        )
        fresh = conn.execute(
            "SELECT * FROM licenses WHERE serial_key = ?", (serial,)
        ).fetchone()

    _safe(_evt.log_event, serial, mid, _evt.EVENT_ACTIVATION_SUCCESS,
          ip=ip, actor="client")
    _safe(_evt.record_activation, serial, mid, ip, "active", "", user_agent)
    return _response(_row_to_dict(fresh), "הרישיון הופעל בהצלחה.",
                     status=STATUS_ACTIVE, is_demo=False)


def validate(serial: str, mid: str, ip: str = "", user_agent: str = "") -> Dict[str, Any]:
    serial = (serial or "").strip()
    mid = (mid or "").strip()
    if not serial or not mid:
        raise LicenseError("יש לספק מפתח רישיון ומזהה מחשב.")

    now = _now()
    now_iso = _iso(now)
    next_due_iso = _iso(now + _dt.timedelta(days=VALIDATION_RECHECK_DAYS))

    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM licenses WHERE serial_key = ?", (serial,)
        ).fetchone()
        if row is None:
            _safe(_evt.log_event, None, mid,
                  _evt.EVENT_VALIDATION_FAILED,
                  message="serial not found", ip=ip, actor="client")
            _safe(_evt.log_event, None, mid,
                  _evt.EVENT_LICENSE_VALIDATED_FAILED,
                  message="serial not found", ip=ip, actor="client")
            return _error_response(
                STATUS_NOT_FOUND, "מפתח הרישיון לא נמצא.", serial,
            )

        data = _row_to_dict(row)
        prev_validation_status = str(data.get("validation_status") or "").strip()

        # --------- failure branches: record validation_status + emit events
        if data.get("status") == STATUS_DISABLED:
            _safe(_evt.log_event, serial, mid,
                  _evt.EVENT_VALIDATION_FAILED,
                  message="license disabled", ip=ip, actor="client")
            _safe(_evt.log_event, serial, mid,
                  _evt.EVENT_LICENSE_VALIDATED_FAILED,
                  message="license disabled", ip=ip, actor="client")
            _safe(_evt.log_event, serial, mid,
                  _evt.EVENT_LICENSE_SWITCHED_TO_DEMO_INVALID,
                  message="disabled", ip=ip, actor="client")
            conn.execute(
                """UPDATE licenses
                      SET last_validation_at = ?,
                          next_validation_due_at = NULL,
                          validation_status = ?,
                          validation_message = ?
                    WHERE serial_key = ?""",
                (now_iso, STATUS_DISABLED,
                 "הרישיון בוטל — התוכנה עוברת למצב Demo", serial),
            )
            data["last_validation_at"]     = now_iso
            data["next_validation_due_at"] = None
            data["validation_status"]      = STATUS_DISABLED
            data["validation_message"]     = "הרישיון בוטל — התוכנה עוברת למצב Demo"
            return _response(
                data,
                message="הרישיון בוטל — התוכנה עוברת למצב Demo",
                status=STATUS_DISABLED,
                is_demo=True,
            )

        if data.get("machine_id") and data.get("machine_id") != mid:
            _safe(_evt.log_event, serial, mid,
                  _evt.EVENT_VALIDATION_FAILED,
                  message="wrong machine", ip=ip, actor="client")
            _safe(_evt.log_event, serial, mid,
                  _evt.EVENT_LICENSE_VALIDATED_FAILED,
                  message="wrong machine", ip=ip, actor="client")
            _safe(_evt.log_event, serial, mid,
                  _evt.EVENT_LICENSE_SWITCHED_TO_DEMO_INVALID,
                  message="machine_mismatch", ip=ip, actor="client")
            conn.execute(
                """UPDATE licenses
                      SET last_validation_at = ?,
                          validation_status = ?,
                          validation_message = ?
                    WHERE serial_key = ?""",
                (now_iso, STATUS_MACHINE_MISMATCH,
                 "הרישיון שייך למחשב אחר.", serial),
            )
            data["last_validation_at"] = now_iso
            data["validation_status"]  = STATUS_MACHINE_MISMATCH
            data["validation_message"] = "הרישיון שייך למחשב אחר."
            return _response(
                data,
                message="הרישיון שייך למחשב אחר.",
                status=STATUS_MACHINE_MISMATCH,
                is_demo=True,
            )

        if _is_expired(data.get("expires_at")):
            conn.execute(
                """UPDATE licenses
                      SET status = 'expired',
                          last_validation_at = ?,
                          next_validation_due_at = NULL,
                          validation_status = ?,
                          validation_message = ?
                    WHERE serial_key = ?""",
                (now_iso, STATUS_EXPIRED, "תוקף הרישיון פג.", serial),
            )
            data["status"] = "expired"
            data["last_validation_at"]     = now_iso
            data["next_validation_due_at"] = None
            data["validation_status"]      = STATUS_EXPIRED
            data["validation_message"]     = "תוקף הרישיון פג."
            _safe(_evt.log_event, serial, mid,
                  _evt.EVENT_VALIDATION_EXPIRED, ip=ip, actor="client")
            _safe(_evt.log_event, serial, mid,
                  _evt.EVENT_LICENSE_VALIDATED_FAILED,
                  message="expired", ip=ip, actor="client")
            _safe(_evt.log_event, serial, mid,
                  _evt.EVENT_LICENSE_SWITCHED_TO_DEMO_INVALID,
                  message="expired", ip=ip, actor="client")
            return _response(
                data,
                message="תוקף הרישיון פג.",
                status=STATUS_EXPIRED,
                is_demo=True,
            )

        if data.get("status") != "active":
            conn.execute(
                """UPDATE licenses
                      SET last_validation_at = ?,
                          validation_status = ?,
                          validation_message = ?
                    WHERE serial_key = ?""",
                (now_iso, str(data.get("status") or STATUS_UNUSED),
                 "הרישיון אינו פעיל.", serial),
            )
            data["last_validation_at"] = now_iso
            data["validation_status"]  = str(data.get("status") or STATUS_UNUSED)
            data["validation_message"] = "הרישיון אינו פעיל."
            _safe(_evt.log_event, serial, mid,
                  _evt.EVENT_VALIDATION_FAILED,
                  message=f"status={data.get('status')}", ip=ip, actor="client")
            _safe(_evt.log_event, serial, mid,
                  _evt.EVENT_LICENSE_VALIDATED_FAILED,
                  message=f"status={data.get('status')}",
                  ip=ip, actor="client")
            return _response(
                data,
                message="הרישיון אינו פעיל.",
                status=str(data.get("status") or STATUS_UNUSED),
                is_demo=True,
            )

        # -------- happy path ------------------------------------------------
        conn.execute(
            """UPDATE licenses
                  SET last_validation_at = ?,
                      next_validation_due_at = ?,
                      validation_status = 'success',
                      validation_message = ?
                WHERE serial_key = ?""",
            (now_iso, next_due_iso, "הרישיון תקף.", serial),
        )
        data["last_validation_at"]     = now_iso
        data["next_validation_due_at"] = next_due_iso
        data["validation_status"]      = "success"
        data["validation_message"]     = "הרישיון תקף."

    _safe(_evt.log_event, serial, mid, _evt.EVENT_VALIDATION_SUCCESS,
          ip=ip, actor="client")
    _safe(_evt.log_event, serial, mid, _evt.EVENT_LICENSE_VALIDATED_SUCCESS,
          ip=ip, actor="client")
    # If the previous validation had failed, explicitly log a recovery event
    # so the admin dashboard can distinguish "came back online" from
    # routine periodic checks.
    if prev_validation_status and prev_validation_status not in ("", "success"):
        _safe(_evt.log_event, serial, mid,
              _evt.EVENT_LICENSE_VALIDATION_RECOVERED,
              message=f"previous={prev_validation_status}",
              ip=ip, actor="client")
    _safe(_evt.touch_activation_seen, serial, mid)
    return _response(data, "הרישיון תקף.",
                     status=STATUS_ACTIVE, is_demo=False)


def start_trial(mid: str, ip: str = "", user_agent: str = "") -> Dict[str, Any]:
    mid = (mid or "").strip()
    if not mid:
        raise LicenseError("יש לספק מזהה מחשב.")

    with get_connection() as conn:
        existing = conn.execute(
            "SELECT * FROM trials WHERE machine_id = ?", (mid,)
        ).fetchone()
        if existing is not None:
            _safe(_evt.log_event, None, mid,
                  _evt.EVENT_TRIAL_ALREADY_USED, ip=ip, actor="client")
            raise LicenseError("כבר הופעל ניסיון 14 יום במחשב זה.")

        now = _now()
        expires_at = _iso(now + _dt.timedelta(days=TRIAL_DAYS))
        started_at = _iso(now)
        serial_key = "TRIAL-" + secrets.token_hex(6).upper()

        conn.execute(
            """
            INSERT INTO trials (machine_id, started_at, expires_at, serial_key)
            VALUES (?, ?, ?, ?)
            """,
            (mid, started_at, expires_at, serial_key),
        )
        conn.execute(
            """
            INSERT INTO licenses (serial_key, license_type, machine_id,
                                  status, activated_at, expires_at,
                                  created_at, notes, customer_name)
            VALUES (?, ?, ?, 'active', ?, ?, ?, ?, '')
            """,
            (
                serial_key,
                LICENSE_TYPE_TRIAL,
                mid,
                started_at,
                expires_at,
                started_at,
                "auto-created by start_trial",
            ),
        )
        row = conn.execute(
            "SELECT * FROM licenses WHERE serial_key = ?", (serial_key,)
        ).fetchone()

    _safe(_evt.log_event, serial_key, mid, _evt.EVENT_TRIAL_STARTED,
          ip=ip, actor="client")
    _safe(_evt.record_activation, serial_key, mid, ip, "active",
          "trial", user_agent)
    return _response(_row_to_dict(row), "הניסיון הופעל — 14 ימים.",
                     status=STATUS_ACTIVE, is_demo=False)


def reset(serial: str, ip: str = "", actor: str = "") -> Dict[str, Any]:
    serial = (serial or "").strip()
    if not serial:
        raise LicenseError("יש לספק מפתח רישיון.")

    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM licenses WHERE serial_key = ?", (serial,)
        ).fetchone()
        if row is None:
            raise LicenseError("מפתח הרישיון לא נמצא.")

        conn.execute(
            "UPDATE activations SET status = 'reset' WHERE serial_key = ?",
            (serial,),
        )
        conn.execute(
            "UPDATE licenses SET machine_id = NULL, status = 'unused' "
            "WHERE serial_key = ?",
            (serial,),
        )
        fresh = conn.execute(
            "SELECT * FROM licenses WHERE serial_key = ?", (serial,)
        ).fetchone()

    _safe(_evt.log_event, serial, None, _evt.EVENT_RESET_MACHINE,
          message=f"actor={actor}", ip=ip, actor=actor or "")
    _safe(_evt.log_event, serial, None, _evt.EVENT_LICENSE_RESET,
          message=f"actor={actor}", ip=ip, actor=actor or "")
    return _response(_row_to_dict(fresh), "הרישיון אופס ושוחרר.",
                     status=STATUS_UNUSED, is_demo=True)


def get_info(serial: str) -> Dict[str, Any]:
    serial = (serial or "").strip()
    if not serial:
        raise LicenseError("יש לספק מפתח רישיון.")
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM licenses WHERE serial_key = ?", (serial,)
        ).fetchone()
        if row is None:
            return _error_response(
                STATUS_NOT_FOUND, "מפתח הרישיון לא נמצא.", serial,
            )
        data = _row_to_dict(row)

        status_enum = str(data.get("status") or STATUS_UNUSED)
        is_demo = status_enum in (
            STATUS_DISABLED, STATUS_EXPIRED, STATUS_NOT_FOUND,
        )
        return _response(data, "", status=status_enum, is_demo=is_demo)


# ---------------------------------------------------------------------------
# License creation / admin helpers
# ---------------------------------------------------------------------------

_KEY_ALPHABET = string.ascii_uppercase + string.digits


def _generate_serial_key() -> str:
    """Produce a fresh ``MFP-YYYY-XXXX-XXXX`` key using cryptographic RNG."""
    year = _dt.datetime.now().year
    rng = random.SystemRandom()
    g1 = "".join(rng.choices(_KEY_ALPHABET, k=4))
    g2 = "".join(rng.choices(_KEY_ALPHABET, k=4))
    return f"MFP-{year}-{g1}-{g2}"


def create_license(
    license_type: str,
    customer_name: str = "",
    customer_email: str = "",
    notes: str = "",
    expires_at: Optional[str] = None,
    days: Optional[int] = None,
    actor: str = "",
) -> Dict[str, Any]:
    """Insert a new unused license key and return the raw row dict."""
    license_type = _normalise_license_type(license_type)
    if license_type not in (
        LICENSE_TYPE_YEARLY, LICENSE_TYPE_LIFETIME, LICENSE_TYPE_TRIAL
    ):
        raise LicenseError(f"Unknown license_type: {license_type}")

    now = _now()
    created_at = _iso(now)

    if expires_at is None and days:
        if license_type == LICENSE_TYPE_LIFETIME:
            expires_at = None
        else:
            expires_at = _iso(now + _dt.timedelta(days=int(days)))

    last_err: Optional[Exception] = None
    for _ in range(8):
        key = _generate_serial_key()
        try:
            with get_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO licenses (serial_key, license_type, machine_id,
                                          status, activated_at, expires_at,
                                          created_at, notes, customer_name,
                                          customer_email)
                    VALUES (?, ?, NULL, 'unused', NULL, ?, ?, ?, ?, ?)
                    """,
                    (key, license_type, expires_at, created_at,
                     notes or "", customer_name or "",
                     customer_email or ""),
                )
                row = conn.execute(
                    "SELECT * FROM licenses WHERE serial_key = ?", (key,)
                ).fetchone()
            _safe(_evt.log_event, key, None, _evt.EVENT_LICENSE_CREATED,
                  message=f"type={license_type} customer={customer_name}",
                  actor=actor or "")
            return _row_to_dict(row)
        except Exception as e:
            last_err = e
            continue

    raise LicenseError(
        f"Failed to generate a unique license key: {last_err}", status=500
    )


def generate(
    license_type: str,
    days: Optional[int] = None,
    customer_name: str = "",
    customer_email: str = "",
    notes: str = "",
    actor: str = "",
) -> Dict[str, Any]:
    """Public wrapper around :func:`create_license` returning the unified shape."""
    row = create_license(
        license_type=license_type,
        customer_name=(customer_name or "").strip(),
        customer_email=(customer_email or "").strip(),
        notes=(notes or "").strip(),
        days=days,
        actor=actor,
    )
    return _response(row, "הרישיון נוצר בהצלחה.",
                     status=STATUS_UNUSED, is_demo=False)


def disable_license(
    serial: str,
    reason: str = "",
    actor: str = "",
    ip: str = "",
) -> Dict[str, Any]:
    serial = (serial or "").strip()
    if not serial:
        raise LicenseError("יש לספק מפתח רישיון.")

    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM licenses WHERE serial_key = ?", (serial,)
        ).fetchone()
        if row is None:
            raise LicenseError("מפתח הרישיון לא נמצא.", status=404)
        conn.execute(
            """
            UPDATE licenses
               SET status = 'disabled',
                   disabled_at = ?,
                   disabled_reason = ?,
                   disabled_by = ?
             WHERE serial_key = ?
            """,
            (_iso(_now()), reason or "", actor or "", serial),
        )
        fresh = conn.execute(
            "SELECT * FROM licenses WHERE serial_key = ?", (serial,)
        ).fetchone()

    msg = f"actor={actor or ''}; reason={reason or ''}"
    _safe(_evt.log_event, serial, None, _evt.EVENT_DISABLED_LICENSE,
          message=msg, ip=ip, actor=actor or "")
    _safe(_evt.log_event, serial, None, _evt.EVENT_LICENSE_DISABLED,
          message=msg, ip=ip, actor=actor or "")
    return _response(_row_to_dict(fresh), "הרישיון בוטל.",
                     status=STATUS_DISABLED, is_demo=True)


def enable_license(
    serial: str,
    actor: str = "",
    ip: str = "",
) -> Dict[str, Any]:
    serial = (serial or "").strip()
    if not serial:
        raise LicenseError("יש לספק מפתח רישיון.")

    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM licenses WHERE serial_key = ?", (serial,)
        ).fetchone()
        if row is None:
            raise LicenseError("מפתח הרישיון לא נמצא.", status=404)

        data = _row_to_dict(row)
        new_status = STATUS_ACTIVE if (data.get("machine_id") or "") else STATUS_UNUSED
        conn.execute(
            """
            UPDATE licenses
               SET status = ?,
                   disabled_at = NULL,
                   disabled_reason = '',
                   disabled_by = ''
             WHERE serial_key = ?
            """,
            (new_status, serial),
        )
        fresh = conn.execute(
            "SELECT * FROM licenses WHERE serial_key = ?", (serial,)
        ).fetchone()

    msg = f"actor={actor or ''}"
    _safe(_evt.log_event, serial, None, _evt.EVENT_LICENSE_ENABLED,
          message=msg, ip=ip, actor=actor or "")

    fresh_dict = _row_to_dict(fresh)
    is_demo = new_status != STATUS_ACTIVE
    return _response(fresh_dict, "הרישיון הופעל מחדש.",
                     status=new_status, is_demo=is_demo)


def delete_license(
    serial: str,
    actor: str = "",
    ip: str = "",
) -> Dict[str, Any]:
    """Permanently remove a license and all its activation history.

    Returns a minimal dict ``{"success": True, "serial_key": serial}`` on
    success. Raises :class:`LicenseError` if the serial is missing from
    the DB. The associated activations rows are removed as well so the
    dashboard counts stay consistent. The *events* table is intentionally
    preserved so the audit log still reflects what happened historically.
    """
    serial = (serial or "").strip()
    if not serial:
        raise LicenseError("יש לספק מפתח רישיון.")

    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM licenses WHERE serial_key = ?", (serial,)
        ).fetchone()
        if row is None:
            raise LicenseError("מפתח הרישיון לא נמצא.", status=404)

        conn.execute(
            "DELETE FROM activations WHERE serial_key = ?", (serial,),
        )
        conn.execute(
            "DELETE FROM trials WHERE serial_key = ?", (serial,),
        )
        conn.execute(
            "DELETE FROM licenses WHERE serial_key = ?", (serial,),
        )

    _safe(_evt.log_event, serial, None, _evt.EVENT_LICENSE_DELETED,
          message=f"actor={actor or ''}", ip=ip, actor=actor or "")
    return {"success": True, "serial_key": serial}


def extend_license(
    serial: str,
    days: int,
    actor: str = "",
    ip: str = "",
) -> Dict[str, Any]:
    """Add *days* to the license's expiry date. Activates expired licenses."""
    serial = (serial or "").strip()
    if not serial:
        raise LicenseError("יש לספק מפתח רישיון.")
    if not isinstance(days, int) or days <= 0:
        raise LicenseError("מספר הימים חייב להיות חיובי.")

    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM licenses WHERE serial_key = ?", (serial,)
        ).fetchone()
        if row is None:
            raise LicenseError("מפתח הרישיון לא נמצא.", status=404)

        data = _row_to_dict(row)
        if data.get("license_type") == LICENSE_TYPE_LIFETIME:
            raise LicenseError("לא ניתן להאריך רישיון לכל החיים.")

        base_dt = _parse(data.get("expires_at"))
        # If already expired or never set, base extension on now.
        if base_dt is None or base_dt <= _now():
            base_dt = _now()
        new_expires = base_dt + _dt.timedelta(days=int(days))

        # If the license was 'expired', move it back to its natural state:
        # active if bound to a machine, unused otherwise.
        prev_status = str(data.get("status") or "")
        new_status = prev_status
        if prev_status == STATUS_EXPIRED:
            new_status = STATUS_ACTIVE if (data.get("machine_id") or "") \
                else STATUS_UNUSED

        conn.execute(
            "UPDATE licenses SET expires_at = ?, status = ? WHERE serial_key = ?",
            (_iso(new_expires), new_status, serial),
        )
        fresh = conn.execute(
            "SELECT * FROM licenses WHERE serial_key = ?", (serial,)
        ).fetchone()

    _safe(_evt.log_event, serial, None, _evt.EVENT_LICENSE_EXTENDED,
          message=f"actor={actor}; days={days}; new_expires={_iso(new_expires)}",
          ip=ip, actor=actor or "")
    return _response(_row_to_dict(fresh), f"תוקף הרישיון הוארך ב-{days} ימים.",
                     status=new_status, is_demo=(new_status != STATUS_ACTIVE))
