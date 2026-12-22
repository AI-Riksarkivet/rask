"""Delete a development registry's old images. `registry-gc.sh` runs it.

Deleting an image the estate runs goes unnoticed until a pod restarts, because k3s keeps its own copy. A registry deletes
by digest, which takes every tag that names it, so a digest a kept tag names is kept, and a tag whose digest cannot be
read stops the run. Tags are git shas, so their order says nothing of age.
"""

import argparse
import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final

import httpx
from pydantic import BaseModel


#: A `<name>: "<tag>"` line in `deploy/values-live-pins.yaml`.
_PIN_RE = re.compile(r'\s*([A-Za-z0-9._-]+):\s*"([^"]+)"\s*$')

#: Every type an image is stored as. Asked for a type this list lacks, registry 2.8 answers an OCI manifest with a 404.
_MANIFEST_TYPES: Final = (
    "application/vnd.oci.image.index.v1+json, "
    "application/vnd.oci.image.manifest.v1+json, "
    "application/vnd.docker.distribution.manifest.list.v2+json, "
    "application/vnd.docker.distribution.manifest.v2+json"
)


class Image(BaseModel):
    """What a tag names: the manifest's digest, and when the image was built, empty where nothing says."""

    digest: str
    created: str = ""


class Reclaim(BaseModel):
    """One manifest to delete, and the tags that go with it."""

    repository: str
    digest: str
    tags: list[str]


def protected_refs(cluster_images: Iterable[str], pins_text: str) -> set[tuple[str, str]]:
    """The `(repository, tag)` and `(repository, digest)` pairs that must stay: what runs, and what is pinned to run next.

    The registry's host is dropped, because k3s pulls from `localhost:5000` what Dagger pushes to `172.17.0.1:5000`.
    """
    out: set[tuple[str, str]] = set()
    for raw in cluster_images:
        name, _, digest = raw.strip().partition("@")
        path, _, tag = name.rpartition(":")
        # The colon in `host:5000/repo` is the port's.
        tagged = bool(path and tag and "/" not in tag)
        repository = (path if tagged else name).split("/")[-1]
        if digest:
            out.add((repository, digest))
        elif tagged:
            out.add((repository, tag))
    for line in pins_text.splitlines():
        match = _PIN_RE.match(line)
        if match:
            out.add((match.group(1), match.group(2)))
    return out


def tags_to_drop(repo: str, created_by_tag: Mapping[str, str], protected: set[tuple[str, str]], *, keep: int) -> list[str]:
    """The tags of one repository to delete, oldest first, keeping the newest `keep` beside the protected ones.

    Age is the image's build time, since a registry exposes no push time. An image without one goes first.
    """
    candidates = [(created_by_tag.get(tag) or "", tag) for tag in created_by_tag if (repo, tag) not in protected]
    candidates.sort()
    return [tag for _, tag in candidates[: max(0, len(candidates) - keep)]]


def plan(repos: Mapping[str, Mapping[str, Image]], protected: set[tuple[str, str]], keep: int) -> list[Reclaim]:
    """Every manifest to delete: those no kept tag names."""
    out: list[Reclaim] = []
    for repo, images in repos.items():
        dropped = tags_to_drop(repo, {tag: image.created for tag, image in images.items()}, protected, keep=keep)
        kept = {image.digest for tag, image in images.items() if tag not in dropped}
        tags_by_digest: dict[str, list[str]] = {}
        for tag in dropped:
            digest = images[tag].digest
            if digest not in kept and (repo, digest) not in protected:
                tags_by_digest.setdefault(digest, []).append(tag)
        out += [Reclaim(repository=repo, digest=digest, tags=tags) for digest, tags in tags_by_digest.items()]
    return out


def parse_cluster_images(blobs: Sequence[str]) -> list[str]:
    """The image references in the cluster query's whitespace-separated output."""
    return [ref for blob in blobs for ref in blob.split()]


class RegistryClient:
    """The registry's HTTP API at `address`."""

    def __init__(self, address: str) -> None:
        self._http = httpx.Client(base_url=f"http://{address}/v2", headers={"Accept": _MANIFEST_TYPES}, timeout=30, follow_redirects=True)

    def images(self) -> dict[str, dict[str, Image]]:
        """Every repository's tags and what each names. Raises `LookupError` naming a tag whose digest cannot be read."""
        repositories = self._get("/_catalog?n=1000").json().get("repositories") or []
        return {repo: {tag: self._image(repo, tag) for tag in self._tags(repo)} for repo in repositories}

    def delete(self, repo: str, digest: str) -> None:
        self._http.delete(f"/{repo}/manifests/{digest}").raise_for_status()

    def _get(self, path: str) -> httpx.Response:
        return self._http.get(path).raise_for_status()

    def _tags(self, repo: str) -> list[str]:
        return self._get(f"/{repo}/tags/list").json().get("tags") or []

    def _image(self, repo: str, tag: str) -> Image:
        try:
            manifest = self._get(f"/{repo}/manifests/{tag}")
            digest = manifest.headers["Docker-Content-Digest"]
        except (httpx.HTTPStatusError, KeyError) as error:
            raise LookupError(f"the registry does not answer the digest of {repo}:{tag} ({error})") from error
        try:
            return Image(digest=digest, created=self._created(repo, manifest.json()))
        except httpx.HTTPStatusError:
            return Image(digest=digest)

    def _created(self, repo: str, manifest: dict[str, Any]) -> str:
        """When the image was built, off its config; an index is as old as the first image it lists."""
        if manifest.get("manifests"):
            manifest = self._get(f"/{repo}/manifests/{manifest['manifests'][0]['digest']}").json()
        if "config" not in manifest:
            return ""
        return self._get(f"/{repo}/blobs/{manifest['config']['digest']}").json().get("created") or ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Delete the old images of a dev registry; the images in use are read from standard input.")
    parser.add_argument("--registry", required=True, help="host:port")
    parser.add_argument("--keep", type=int, required=True, help="unprotected tags to keep per repository, newest first")
    parser.add_argument("--pins", type=Path, required=True, help="the values file naming the pinned tags")
    parser.add_argument("--dry-run", action="store_true", help="print the plan and delete nothing")
    args = parser.parse_args()

    registry = RegistryClient(args.registry)
    try:
        repos = registry.images()
    except (LookupError, httpx.HTTPError) as error:
        print(f"!! nothing is reclaimed from {args.registry}: {error}", file=sys.stderr)
        return 1
    protected = protected_refs(parse_cluster_images([sys.stdin.read()]), args.pins.read_text() if args.pins.exists() else "")
    for repo in repos:
        live = sorted(ref for name, ref in protected if name == repo)
        if live:
            print(f"# {repo}: protecting {len(live)} in-use image(s): {' '.join(live)}", file=sys.stderr)

    refused = 0
    for item in plan(repos, protected, args.keep):
        print(f"{'would delete' if args.dry_run else 'deleting'} {item.repository} {item.digest} ({' '.join(item.tags)})")
        if args.dry_run:
            continue
        try:
            registry.delete(item.repository, item.digest)
        except httpx.HTTPError as error:
            print(f"!! the registry refused to delete {item.repository} {item.digest}: {error}", file=sys.stderr)
            refused += 1
    return 1 if refused else 0


if __name__ == "__main__":
    sys.exit(main())
