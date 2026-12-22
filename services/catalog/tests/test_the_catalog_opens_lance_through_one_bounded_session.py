"""The catalog's Lance opens share one session whose caches fit the pod.

An open without it gets Lance's default ceilings, 1 GiB of metadata and 6 GiB of index, and loses its cache with the handle.
"""

from pathlib import Path

import lance
import pytest


@pytest.fixture
def catalog_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The environment `Settings` needs, with the settings an earlier test cached cleared."""
    from catalog.core import config

    monkeypatch.setenv("LANCE_S3_ACCESS_KEY_ID", "k")
    monkeypatch.setenv("LANCE_S3_SECRET_ACCESS_KEY", "s")
    config.get_settings.cache_clear()


@pytest.fixture
def empty_shared_session(catalog_env: None) -> lance.Session:
    """The process's shared session, built anew.

    Other tests in the process can fill its cache to the cap, where a read evicts as much as it adds and `size_bytes()`
    does not grow.
    """
    from catalog.core.config import shared_lance_session
    from lakehouse.lancekit.lance_session import lance_session

    lance_session.cache_clear()
    return shared_lance_session()


def test_a_warehouse_rooted_namespace_caches_in_the_shared_session(empty_shared_session: lance.Session, tmp_path: Path) -> None:
    """A namespace built on a session of its own would leave the shared one's size as it was."""
    from lance_namespace import CreateNamespaceRequest, ListNamespacesRequest

    from catalog.core.config import get_settings
    from catalog.core.namespace import build_namespace_for_root

    session = empty_shared_session
    before = session.size_bytes()

    namespace = build_namespace_for_root(get_settings(), str(tmp_path / "warehouse"))
    namespace.create_namespace(CreateNamespaceRequest(id=["a"]))
    namespace.list_namespaces(ListNamespacesRequest(id=[]))

    assert session.size_bytes() > before
