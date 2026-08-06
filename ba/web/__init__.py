"""The web surface: a thin caller into `ba.service.Service`."""

from .app import create_app, current_service

__all__ = ["create_app", "current_service"]
