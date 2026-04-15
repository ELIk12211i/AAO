# -*- coding: utf-8 -*-
"""
server/app/schemas.py
---------------------
Pydantic request/response models for the license API.

All /license/* endpoints return the unified ``LicenseResponse`` shape so
any consumer (desktop client or admin UI) can work against a single
contract regardless of which endpoint was called.
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Public /license/* request models
# ---------------------------------------------------------------------------

class ActivateRequest(BaseModel):
    serial_key: str = Field(..., min_length=1, max_length=64)
    machine_id: str = Field(..., min_length=1, max_length=128)


class ValidateRequest(BaseModel):
    serial_key: str = Field(..., min_length=1, max_length=64)
    machine_id: str = Field(..., min_length=1, max_length=128)


class TrialRequest(BaseModel):
    machine_id: str = Field(..., min_length=1, max_length=128)


class ResetRequest(BaseModel):
    serial_key: str = Field(..., min_length=1, max_length=64)
    actor: Optional[str] = Field("", max_length=128)


class LicenseInfoRequest(BaseModel):
    """Body for ``POST /license/license-info``."""
    serial_key: str = Field(..., min_length=1, max_length=64)


class GenerateRequest(BaseModel):
    """Body for ``POST /license/generate``.

    ``license_type`` accepts ``"trial"`` / ``"yearly"`` / ``"lifetime"``
    (or the internal ``trial_14_days``). ``days`` is only consulted for
    yearly licenses.
    """
    license_type:   str = Field(..., description="trial | yearly | lifetime")
    days:           Optional[int] = Field(None, ge=1, le=3650,
                                          description="Only used for yearly.")
    customer_name:  Optional[str] = Field("", max_length=256)
    customer_email: Optional[str] = Field("", max_length=256)
    notes:          Optional[str] = Field("", max_length=2000)


class DisableRequest(BaseModel):
    serial_key: str = Field(..., min_length=1, max_length=64)
    reason:     Optional[str] = Field("", max_length=2000)
    actor:      Optional[str] = Field("", max_length=128)


class EnableRequest(BaseModel):
    serial_key: str = Field(..., min_length=1, max_length=64)
    actor:      Optional[str] = Field("", max_length=128)


class ExtendRequest(BaseModel):
    """Extend a license's expiry by N days."""
    days:  int = Field(..., ge=1, le=3650)
    actor: Optional[str] = Field("", max_length=128)


# ---------------------------------------------------------------------------
# Unified response model
# ---------------------------------------------------------------------------

class LicenseResponse(BaseModel):
    """Unified response shape returned by every ``/license/*`` endpoint."""
    success:        bool = True
    status:         str
    license_type:   Optional[str] = None
    license_key:    Optional[str] = None
    serial_key:     Optional[str] = None     # legacy alias
    machine_id:     Optional[str] = None
    activated_at:   Optional[str] = None
    expires_at:     Optional[str] = None
    customer_name:  Optional[str] = ""
    customer_email: Optional[str] = ""
    is_demo:        bool = False
    message:        Optional[str] = ""

    class Config:
        extra = "allow"
