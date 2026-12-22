"""A real app and request holding only the `app.state` a test names, for code that needs one piece of it and no lifespan.

Code that reads a name the test did not set raises `AttributeError`, as it does in a pod.
"""

from typing import cast

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient


__all__ = ["app_holding", "app_of", "request_on"]


def app_holding(**state: object) -> FastAPI:
    """An app whose state holds `state` and nothing else."""
    app = FastAPI()
    for name, value in state.items():
        setattr(app.state, name, value)
    return app


def request_on(**state: object) -> Request:
    """A request to an app whose state holds `state`."""
    return Request({"type": "http", "app": app_holding(**state), "method": "GET", "path": "/", "headers": []})


def app_of(client: TestClient) -> FastAPI:
    """The FastAPI app `client` serves, which Starlette types as any ASGI callable."""
    return cast("FastAPI", client.app)
