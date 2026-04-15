# -*- coding: utf-8 -*-
"""
server/app/routes/admin_pages.py
--------------------------------
Admin UI — Jinja page handlers mounted at ``/admin/*``.

These handlers:
  1. Check auth (except ``/login``), redirecting to ``/admin/login`` if not
     signed in.
  2. Query data via the service layer.
  3. Render a Jinja template with a context dict.

The templates themselves live under ``server/app/templates/admin/*.html``
and are created/maintained by the frontend agent. See
``server/FRONTEND_CONTRACT.md`` for the full list of templates and the
context variables each receives.

If a template is missing, handlers fall back to a plain-text placeholder
so the routes remain pingable during bootstrapping.
"""

from __future__ import annotations

import datetime as _dt
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .. import auth as _auth
from .. import config as _cfg
from ..database import get_connection
from ..services import events_service as _evt
from ..services import license_service as svc
from ..services import stats_service as _stats


router = APIRouter()


# Shared templates instance — built once per process.
_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
_TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))


# ---------------------------------------------------------------------------
# Jinja filters — convert UTC ISO timestamps to Israel local time for display
# ---------------------------------------------------------------------------

def _israel_dst_window(year: int) -> tuple:
    """Return the (start, end) LOCAL-time boundaries of Israeli DST for *year*.

    Israel's rule (current since 2013):
      * DST starts at 02:00 on the Friday before the last Sunday of March.
      * DST ends   at 02:00 on the last Sunday of October.
    """
    # Start: Friday before the last Sunday of March.
    last = _dt.date(year, 3, 31)
    while last.weekday() != 6:   # 6 = Sunday
        last -= _dt.timedelta(days=1)
    start_friday = last - _dt.timedelta(days=2)
    dst_start = _dt.datetime.combine(start_friday, _dt.time(2, 0))

    # End: last Sunday of October at 02:00.
    last_oct = _dt.date(year, 10, 31)
    while last_oct.weekday() != 6:
        last_oct -= _dt.timedelta(days=1)
    dst_end = _dt.datetime.combine(last_oct, _dt.time(2, 0))
    return dst_start, dst_end


class _IsraelTZ(_dt.tzinfo):
    """DST-aware Asia/Jerusalem fallback (used only when tzdata is missing)."""

    def _is_dst(self, dt_: _dt.datetime) -> bool:
        naive = dt_.replace(tzinfo=None)
        start, end = _israel_dst_window(naive.year)
        return start <= naive < end

    def utcoffset(self, dt_):
        return _dt.timedelta(hours=3) if dt_ and self._is_dst(dt_) \
            else _dt.timedelta(hours=2)

    def dst(self, dt_):
        return _dt.timedelta(hours=1) if dt_ and self._is_dst(dt_) \
            else _dt.timedelta(0)

    def tzname(self, dt_):
        return "IDT" if dt_ and self._is_dst(dt_) else "IST"


try:
    from zoneinfo import ZoneInfo as _ZoneInfo  # Python 3.9+
    _ISRAEL_TZ: Any = _ZoneInfo("Asia/Jerusalem")
except Exception:  # pragma: no cover — tzdata missing
    _ISRAEL_TZ = _IsraelTZ()


def _parse_utc_iso(value: Any) -> Optional[_dt.datetime]:
    """Parse an ISO-8601 timestamp string (optionally with Z or offset).

    Returns a timezone-aware ``datetime`` in UTC, or ``None`` if the input
    is empty/invalid.
    """
    if not value:
        return None
    try:
        s = str(value).strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        d = _dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=_dt.timezone.utc)
        return d.astimezone(_dt.timezone.utc)
    except Exception:
        return None


def _fmt_local_dt(value: Any):
    """Jinja filter returning a ``<time>`` element that JS converts to browser time.

    Emits::

        <time class="js-local-dt" datetime="2026-04-15T21:04:56+00:00">
          2026-04-16 00:04:56
        </time>

    The visible text is the server's best-effort Israel time (so non-JS
    clients still see the right number); a small script in ``base.html``
    replaces the content with the browser's local representation of
    ``datetime`` — that way the admin UI always shows the correct time
    regardless of the server's tz database.
    """
    from markupsafe import Markup
    d = _parse_utc_iso(value)
    if d is None:
        return Markup("—")
    iso = d.strftime("%Y-%m-%dT%H:%M:%S+00:00")
    local = d.astimezone(_ISRAEL_TZ).strftime("%Y-%m-%d %H:%M:%S")
    return Markup(f'<time class="js-local-dt" datetime="{iso}">{local}</time>')


def _fmt_local_date(value: Any):
    """Jinja filter: date-only variant (JS renders browser-local YYYY-MM-DD)."""
    from markupsafe import Markup
    d = _parse_utc_iso(value)
    if d is None:
        return Markup("—")
    iso = d.strftime("%Y-%m-%dT%H:%M:%S+00:00")
    local = d.astimezone(_ISRAEL_TZ).strftime("%Y-%m-%d")
    return Markup(f'<time class="js-local-date" datetime="{iso}">{local}</time>')


# Register filters on both template instances — the router-local one *and*
# the shared app-wide one mounted in ``main.py`` (both share the same env
# type but different Environment objects).
for _tpl in (templates,):
    try:
        _tpl.env.filters["localdt"] = _fmt_local_dt
        _tpl.env.filters["localdate"] = _fmt_local_date
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _client_ip(request: Request) -> str:
    try:
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            return fwd.split(",")[0].strip()
        return request.client.host if request.client else ""
    except Exception:
        return ""


def _ua(request: Request) -> str:
    try:
        return (request.headers.get("user-agent") or "")[:512]
    except Exception:
        return ""


def _require_user_or_redirect(request: Request) -> str:
    """Return the current user, or raise HTTPException(303) to /admin/login."""
    user = _auth.get_current_user(request)
    if not user:
        # 303 See Other so browsers switch POST → GET on redirect.
        raise HTTPException(status_code=303, headers={"Location": "/admin/login"})
    return user


def _render(
    request: Request,
    template: str,
    ctx: Dict[str, Any],
    status_code: int = 200,
):
    """Render a Jinja template, falling back to a plain-text placeholder."""
    ctx = dict(ctx)
    ctx.setdefault("request", request)
    tpl_path = _TEMPLATES_DIR / template
    if not tpl_path.exists():
        body = (
            f"[template missing: {template}] — ctx keys: "
            + ", ".join(sorted(k for k in ctx.keys() if k != 'request'))
        )
        return PlainTextResponse(body, status_code=status_code)
    try:
        return templates.TemplateResponse(
            template, ctx, status_code=status_code
        )
    except Exception as e:
        return PlainTextResponse(
            f"[template render error: {template}]\n{e}",
            status_code=500,
        )


def _set_session_cookie(response, token: str) -> None:
    response.set_cookie(
        key=_cfg.SESSION_COOKIE_NAME,
        value=token,
        max_age=_cfg.SESSION_LIFETIME_DAYS * 24 * 3600,
        httponly=True,
        samesite="lax",
        path="/",
    )


def _clear_session_cookie(response) -> None:
    response.delete_cookie(
        key=_cfg.SESSION_COOKIE_NAME, path="/"
    )


# ---------------------------------------------------------------------------
# Auth pages
# ---------------------------------------------------------------------------

@router.get("/login", response_class=HTMLResponse, include_in_schema=False)
def login_page(request: Request, next: Optional[str] = Query(None)):
    # If already signed in, send them to the dashboard.
    if _auth.get_current_user(request):
        return RedirectResponse("/admin/dashboard", status_code=302)

    ctx = {
        "page_title": "Login",
        "active_nav": "login",
        "user": None,
        "error": None,
        "username": "",
        "next": next or "",
    }
    return _render(request, "admin/login.html", ctx)


@router.post("/login", include_in_schema=False)
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form(""),
):
    username = (username or "").strip()
    if _auth.authenticate(username, password):
        token = _auth.create_session(
            username, ip=_client_ip(request), user_agent=_ua(request),
        )
        try:
            _evt.log_event(None, None, _evt.EVENT_ADMIN_LOGIN,
                           message=f"user={username}",
                           ip=_client_ip(request), actor=username)
        except Exception:
            pass
        target = next.strip() or "/admin/dashboard"
        if not target.startswith("/admin"):
            target = "/admin/dashboard"
        resp = RedirectResponse(target, status_code=302)
        _set_session_cookie(resp, token)
        return resp

    # Failed login — re-render with error.
    try:
        _evt.log_event(None, None, _evt.EVENT_ADMIN_LOGIN_FAILED,
                       message=f"user={username}",
                       ip=_client_ip(request), actor=username)
    except Exception:
        pass
    ctx = {
        "page_title": "Login",
        "active_nav": "login",
        "user": None,
        "error": "Invalid username or password",
        "username": username,
        "next": next or "",
    }
    return _render(request, "admin/login.html", ctx, status_code=401)


@router.post("/logout", include_in_schema=False)
def logout(request: Request):
    token = request.cookies.get(_cfg.SESSION_COOKIE_NAME, "")
    if token:
        _auth.destroy_session(token)
    try:
        _evt.log_event(None, None, _evt.EVENT_ADMIN_LOGOUT,
                       ip=_client_ip(request),
                       actor=_auth.get_current_user(request) or "")
    except Exception:
        pass
    resp = RedirectResponse("/admin/login", status_code=302)
    _clear_session_cookie(resp)
    return resp


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

@router.get("/", response_class=HTMLResponse, include_in_schema=False)
@router.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
def dashboard(request: Request):
    user = _require_user_or_redirect(request)
    ctx = {
        "page_title": "Dashboard",
        "active_nav": "dashboard",
        "user": user,
        "stats": _stats.overview(),
        "recent_licenses": _stats.recent_licenses(n=10),
        "recent_events": _evt.recent_events(n=20),
    }
    return _render(request, "admin/dashboard.html", ctx)


# ---------------------------------------------------------------------------
# License generator
# ---------------------------------------------------------------------------

@router.get("/generator", response_class=HTMLResponse, include_in_schema=False)
def generator_page(request: Request):
    user = _require_user_or_redirect(request)
    ctx = {
        "page_title": "Generate License",
        "active_nav": "generator",
        "user": user,
        "error": None,
        "created": None,   # set after successful POST
        "form": {
            "license_type": "yearly",
            "days": "",
            "customer_name": "",
            "customer_email": "",
            "notes": "",
        },
    }
    return _render(request, "admin/generator.html", ctx)


@router.post("/generator", response_class=HTMLResponse, include_in_schema=False)
def generator_submit(
    request: Request,
    license_type: str = Form(...),
    days: str = Form(""),
    customer_name: str = Form(""),
    customer_email: str = Form(""),
    notes: str = Form(""),
):
    user = _require_user_or_redirect(request)
    form = {
        "license_type": license_type,
        "days": days,
        "customer_name": customer_name,
        "customer_email": customer_email,
        "notes": notes,
    }
    ctx = {
        "page_title": "Generate License",
        "active_nav": "generator",
        "user": user,
        "error": None,
        "created": None,
        "form": form,
    }

    try:
        days_int = int(days) if (days or "").strip() else None
    except ValueError:
        ctx["error"] = "Days must be a whole number."
        return _render(request, "admin/generator.html", ctx, status_code=400)

    try:
        data = svc.generate(
            license_type=license_type,
            days=days_int,
            customer_name=customer_name,
            customer_email=customer_email,
            notes=notes,
            actor=user,
        )
    except svc.LicenseError as e:
        ctx["error"] = str(e)
        return _render(request, "admin/generator.html", ctx, status_code=400)

    ctx["created"] = data
    # Reset form after success so the admin can create another one.
    ctx["form"] = {
        "license_type": license_type,
        "days": days,
        "customer_name": "",
        "customer_email": "",
        "notes": "",
    }
    return _render(request, "admin/generator.html", ctx)


# ---------------------------------------------------------------------------
# Licenses list / detail
# ---------------------------------------------------------------------------

def _row_to_dict(row) -> Dict[str, Any]:
    return {k: row[k] for k in row.keys()} if row is not None else {}


@router.get("/licenses", response_class=HTMLResponse, include_in_schema=False)
def licenses_list(
    request: Request,
    q: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    type: Optional[str] = Query(None, alias="type"),
    page: int = Query(1, ge=1),
    limit: int = Query(25, ge=1, le=200),
):
    user = _require_user_or_redirect(request)

    where = []
    params = []
    if q:
        like = f"%{q.strip()}%"
        where.append(
            "(serial_key LIKE ? OR COALESCE(customer_name, '') LIKE ? "
            "OR COALESCE(customer_email, '') LIKE ? "
            "OR COALESCE(machine_id, '') LIKE ?)"
        )
        params.extend([like, like, like, like])
    if status:
        where.append("status = ?")
        params.append(status)
    if type:
        where.append("license_type = ?")
        params.append(type)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    offset = (page - 1) * limit

    with get_connection() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM licenses{clause}", params
        ).fetchone()["c"]
        rows = conn.execute(
            f"""SELECT * FROM licenses{clause}
                 ORDER BY created_at DESC, serial_key DESC
                 LIMIT ? OFFSET ?""",
            params + [limit, offset],
        ).fetchall()

    items = [_row_to_dict(r) for r in rows]
    pages = max(1, (total + limit - 1) // limit)

    ctx = {
        "page_title": "Licenses",
        "active_nav": "licenses",
        "user": user,
        "filters": {"q": q or "", "status": status or "", "type": type or ""},
        "page": page,
        "limit": limit,
        "total": total,
        "pages": pages,
        "items": items,
    }
    return _render(request, "admin/licenses.html", ctx)


@router.get("/licenses/{serial_key}", response_class=HTMLResponse,
            include_in_schema=False)
def license_detail(request: Request, serial_key: str):
    user = _require_user_or_redirect(request)

    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM licenses WHERE serial_key = ?", (serial_key,)
        ).fetchone()
    if row is None:
        ctx = {
            "page_title": "License Not Found",
            "active_nav": "licenses",
            "user": user,
            "serial_key": serial_key,
        }
        return _render(request, "admin/license_not_found.html", ctx,
                       status_code=404)

    activations = _evt.list_activations_for_serial(serial_key)
    events = _evt.recent_events_for_serial(serial_key, n=50)

    ctx = {
        "page_title": f"License {serial_key}",
        "active_nav": "licenses",
        "user": user,
        "license": _row_to_dict(row),
        "activations": activations,
        "events": events,
    }
    return _render(request, "admin/license_detail.html", ctx)


# ---------------------------------------------------------------------------
# License actions (form POST → redirect back to detail).
# ---------------------------------------------------------------------------

@router.post("/licenses/{serial_key}/disable", include_in_schema=False)
def license_disable(
    request: Request,
    serial_key: str,
    reason: str = Form(""),
):
    user = _require_user_or_redirect(request)
    try:
        svc.disable_license(
            serial_key,
            reason=reason,
            actor=user,
            ip=_client_ip(request),
        )
    except svc.LicenseError:
        pass
    return RedirectResponse(f"/admin/licenses/{serial_key}", status_code=303)


@router.post("/licenses/{serial_key}/enable", include_in_schema=False)
def license_enable(request: Request, serial_key: str):
    user = _require_user_or_redirect(request)
    try:
        svc.enable_license(
            serial_key, actor=user, ip=_client_ip(request),
        )
    except svc.LicenseError:
        pass
    return RedirectResponse(f"/admin/licenses/{serial_key}", status_code=303)


@router.post("/licenses/{serial_key}/reset", include_in_schema=False)
def license_reset(request: Request, serial_key: str):
    user = _require_user_or_redirect(request)
    try:
        svc.reset(serial_key, ip=_client_ip(request), actor=user)
    except svc.LicenseError:
        pass
    return RedirectResponse(f"/admin/licenses/{serial_key}", status_code=303)


@router.post("/licenses/{serial_key}/extend", include_in_schema=False)
def license_extend(
    request: Request,
    serial_key: str,
    days: str = Form(...),
):
    user = _require_user_or_redirect(request)
    try:
        days_int = int(days)
    except (TypeError, ValueError):
        days_int = 0
    if days_int > 0:
        try:
            svc.extend_license(
                serial_key, days=days_int, actor=user,
                ip=_client_ip(request),
            )
        except svc.LicenseError:
            pass
    return RedirectResponse(f"/admin/licenses/{serial_key}", status_code=303)


@router.post("/licenses/{serial_key}/delete", include_in_schema=False)
def license_delete(request: Request, serial_key: str):
    """Permanently delete a license key (and its activation history)."""
    user = _require_user_or_redirect(request)
    try:
        svc.delete_license(
            serial_key, actor=user, ip=_client_ip(request),
        )
    except svc.LicenseError:
        # If missing, just redirect back to the list silently.
        pass
    return RedirectResponse("/admin/licenses", status_code=303)


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

@router.get("/events", response_class=HTMLResponse, include_in_schema=False)
def events_list(
    request: Request,
    serial_key: Optional[str] = Query(None),
    machine_id: Optional[str] = Query(None),
    event_type: Optional[str] = Query(None),
    since: Optional[str] = Query(None),
    until: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=500),
):
    user = _require_user_or_redirect(request)

    result = _evt.list_events(
        filters={
            "serial_key": serial_key,
            "machine_id": machine_id,
            "event_type": event_type,
            "since": since,
            "until": until,
        },
        page=page,
        limit=limit,
    )
    pages = max(1, (result["total"] + result["limit"] - 1) // result["limit"])

    ctx = {
        "page_title": "Events",
        "active_nav": "events",
        "user": user,
        "filters": {
            "serial_key": serial_key or "",
            "machine_id": machine_id or "",
            "event_type": event_type or "",
            "since": since or "",
            "until": until or "",
        },
        "page": result["page"],
        "limit": result["limit"],
        "total": result["total"],
        "pages": pages,
        "items": result["items"],
    }
    return _render(request, "admin/events.html", ctx)
