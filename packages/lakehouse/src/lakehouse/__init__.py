"""The library the lakehouse's own services share, and no client imports.

A client uses the published doors and events (`docs/*-openapi.json`, `docs/COMMIT-EVENTS.md`). Import each name from the
submodule that defines it; the package root exports nothing.
"""
