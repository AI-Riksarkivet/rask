"""Cleaning the development registry must not delete an image that the cluster runs.

Nothing would fail at once, because k3s has a copy of the image. The pod would fail to start after its next restart.
"""

import hashlib
import json
import os
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Final

import pytest

from tests.script_module import SCRIPTS, script


@pytest.fixture
def planner(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """`scripts/registry_gc_plan.py`, which decides what to delete."""
    return script("registry_gc_plan", monkeypatch)


DOCKER: Final = "application/vnd.docker.distribution.manifest.v2+json"
OCI: Final = "application/vnd.oci.image.manifest.v1+json"
INDEX: Final = "application/vnd.oci.image.index.v1+json"


class Registry(ThreadingHTTPServer):
    """A registry with one repository, `gateway`, that answers as registry 2.8.3 does.

    An OCI manifest is a 404 to a request that accepts only Docker's type. Deleting a digest deletes every tag on it.
    """

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Distribution)
        self.blobs: dict[str, bytes] = {}
        self.manifests: dict[str, tuple[str, bytes]] = {}
        self.tags: dict[str, str] = {}

    def push(self, tag: str, created: str, media_type: str = OCI) -> None:
        config = json.dumps({"created": created}).encode()
        self.blobs[_digest(config)] = config
        image = self._put(DOCKER if media_type == DOCKER else OCI, {"config": {"digest": _digest(config)}})
        self.tags[tag] = self._put(INDEX, {"manifests": [{"digest": image}]}) if media_type == INDEX else image

    def _put(self, media_type: str, manifest: dict[str, object]) -> str:
        body = json.dumps({"mediaType": media_type, **manifest}).encode()
        self.manifests[_digest(body)] = (media_type, body)
        return _digest(body)


def _digest(body: bytes) -> str:
    return "sha256:" + hashlib.sha256(body).hexdigest()


class _Distribution(BaseHTTPRequestHandler):
    @property
    def _registry(self) -> Registry:
        assert isinstance(self.server, Registry)
        return self.server

    def _answer(self, status: int, body: bytes = b"{}", **headers: str) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self) -> None:
        path = self.path.partition("?")[0]
        name = path.rpartition("/")[2]
        if path == "/v2/":
            self._answer(200)
        elif path == "/v2/_catalog":
            self._answer(200, json.dumps({"repositories": ["gateway"]}).encode())
        elif path == "/v2/gateway/tags/list":
            self._answer(200, json.dumps({"tags": sorted(self._registry.tags)}).encode())
        elif path.startswith("/v2/gateway/blobs/") and name in self._registry.blobs:
            self._answer(200, self._registry.blobs[name])
        else:
            self._manifest(self._registry.tags.get(name, name))

    do_HEAD = do_GET

    def _manifest(self, digest: str) -> None:
        media_type, body = self._registry.manifests.get(digest, ("", b""))
        if not media_type or (media_type != DOCKER and media_type not in self.headers.get("Accept", "")):
            self._answer(404)
        else:
            self._answer(200, body, Docker_Content_Digest=digest, Content_Type=media_type)

    def do_DELETE(self) -> None:
        digest = self.path.rpartition("/")[2]
        known = self._registry.manifests.pop(digest, None)
        self._registry.tags = {tag: named for tag, named in self._registry.tags.items() if named != digest}
        self._answer(202 if known else 404)

    def log_message(self, format: str, *args: object) -> None:
        """Log nothing."""


@pytest.fixture
def registry() -> Iterator[Registry]:
    with Registry() as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        yield server
        server.shutdown()
        thread.join()


def reclaim(registry: Registry, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    """Run `scripts/registry-gc.sh` while the cluster runs `gateway:running`. It may keep one other tag."""
    kubectl = tmp_path / "bin" / "kubectl"
    kubectl.parent.mkdir()
    kubectl.write_text('#!/bin/sh\ncase "$*" in *current-context*) echo default ;; *"get pods"*) echo localhost:5000/gateway:running ;; esac\n')
    kubectl.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{kubectl.parent}:{os.environ['PATH']}",
        "KUBECONFIG": os.devnull,
        "RASK_EXPECT_CONTEXT": "default",
        "RASK_REGISTRY": f"127.0.0.1:{registry.server_port}",
        "RASK_REGISTRY_KEEP": "1",
        "RASK_REGISTRY_PINS": os.devnull,
    }
    return subprocess.run(["bash", str(SCRIPTS / "registry-gc.sh")], cwd=SCRIPTS.parent, env=env, capture_output=True, text=True, timeout=60, check=False)


class TestTheReclaimAgainstARegistry:
    def test_it_deletes_the_old_images_of_every_manifest_type_and_no_digest_a_kept_tag_names(self, registry: Registry, tmp_path: Path) -> None:
        registry.push("old-docker", "2026-01-01T00:00:00Z", DOCKER)
        registry.push("old-oci", "2026-01-02T00:00:00Z")
        registry.push("old-index", "2026-01-03T00:00:00Z", INDEX)
        registry.push("running", "2026-01-04T00:00:00Z")
        registry.push("same-image-as-running", "2026-01-04T00:00:00Z")
        registry.push("newest", "2026-06-01T00:00:00Z", INDEX)

        done = reclaim(registry, tmp_path)

        assert (done.returncode, sorted(registry.tags)) == (0, ["newest", "running", "same-image-as-running"]), done.stderr

    def test_a_tag_whose_digest_cannot_be_read_fails_the_reclaim(self, registry: Registry, tmp_path: Path) -> None:
        registry.push("old", "2026-01-01T00:00:00Z")
        registry.push("newest", "2026-06-01T00:00:00Z")
        registry.tags["unreadable"] = _digest(b"a manifest the registry lost")

        done = reclaim(registry, tmp_path)

        assert (done.returncode, sorted(registry.tags)) == (1, ["newest", "old", "unreadable"]), done.stderr
        assert "gateway:unreadable" in done.stderr


LIVE_PINS = """
  tags:
    ray-lance: "h14-ce91f68b"
    web-lakehouse: "main-90b8d0ed"
    nats: "2.14.2-alpine"
"""


class TestATagTheEstateIsRunningIsNeverACandidate:
    def test_protection_holds_even_when_the_live_tag_is_the_oldest(self, planner: ModuleType) -> None:
        repos = {"gateway": {f"main-{i}": planner.Image(digest=f"sha256:{i}", created=f"2026-0{i}-01T00:00:00Z") for i in range(1, 9)}}
        protected = planner.protected_refs(planner.parse_cluster_images(["localhost:5000/gateway:main-1"]), "")

        dropped = [tag for item in planner.plan(repos, protected, keep=1) for tag in item.tags]

        assert "main-1" not in dropped
        assert len(dropped) == 6, "one protected, one kept by recency, the rest droppable"

    def test_the_registry_host_is_not_part_of_the_match(self, planner: ModuleType) -> None:
        """k3s pulls from `localhost:5000` and Dagger pushes to `172.17.0.1:5000`, which are the same registry."""
        for ref in ("localhost:5000/gateway:main-a", "172.17.0.1:5000/gateway:main-a", "gateway:main-a"):
            assert ("gateway", "main-a") in planner.protected_refs(planner.parse_cluster_images([ref]), ""), ref

    def test_a_pinned_but_not_yet_rolled_out_tag_is_protected_too(self, planner: ModuleType) -> None:
        """The pin file names the tags that the next `make k3s-up` will pull."""
        protected = planner.protected_refs([], LIVE_PINS)

        assert ("web-lakehouse", "main-90b8d0ed") in protected
        assert ("ray-lance", "h14-ce91f68b") in protected
        assert ("nats", "2.14.2-alpine") in protected

    def test_an_image_run_by_digest_is_kept_whatever_tag_names_it(self, planner: ModuleType) -> None:
        """A pod may name its image as `repo@sha256:...`. Deleting any tag on that digest deletes the image."""
        repos = {"gateway": {"old": planner.Image(digest="sha256:a"), "new": planner.Image(digest="sha256:b")}}
        protected = planner.protected_refs(["localhost:5000/gateway@sha256:a"], "")

        assert [item.digest for item in planner.plan(repos, protected, keep=0)] == ["sha256:b"]

    def test_a_host_port_with_no_tag_is_not_read_as_a_tag(self, planner: ModuleType) -> None:
        """`localhost:5000/gateway` has a colon and no tag."""
        assert planner.protected_refs(planner.parse_cluster_images(["localhost:5000/gateway"]), "") == set()


class TestWhatIsLeftIsRankedByTheImagesOwnAge:
    def test_the_oldest_go_first_regardless_of_how_the_tag_spells(self, planner: ModuleType) -> None:
        """Tags end in a git sha, so their alphabetical order says nothing about their age."""
        created = {"aaa-old": "2025-01-01T00:00:00Z", "zzz-new": "2026-09-09T00:00:00Z", "mmm-mid": "2026-01-01T00:00:00Z"}

        assert planner.tags_to_drop("repo", created, protected=set(), keep=1) == ["aaa-old", "mmm-mid"]

    def test_an_undateable_tag_is_a_candidate_before_every_dated_one(self, planner: ModuleType) -> None:
        """That is safe because the images in use are taken out first."""
        created = {"nodate": "", "old": "2025-01-01T00:00:00Z", "new": "2026-09-09T00:00:00Z"}

        assert planner.tags_to_drop("repo", created, protected=set(), keep=1) == ["nodate", "old"]

    def test_a_repository_at_or_below_keep_loses_nothing(self, planner: ModuleType) -> None:
        assert planner.tags_to_drop("repo", {"a": "2025-01-01T00:00:00Z"}, protected=set(), keep=2) == []
