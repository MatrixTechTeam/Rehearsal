"""Rehearsal gateway: rehearse a delete on a fork, then apply it only after approval.

Thin entry point so `uvicorn gateway:app` keeps working; implementation lives in
the gateway_app package (config / vxclient / audit / actions / main).
"""
from gateway_app.main import app

__all__ = ["app"]
