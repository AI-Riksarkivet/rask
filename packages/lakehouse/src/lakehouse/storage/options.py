"""The storage options a service signs with, and the S3 clients built from them.

Lance, boto3 and pyarrow each fill what the options leave out from the environment, and would sign as the pod's own role or
send a credential to another store. So build a client from `StorageOptions`, which refuses half a credential and pins the
rest.
"""

from collections.abc import Mapping
from typing import Final
from urllib.parse import urlsplit

import pyarrow.fs as pafs
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from lakehouse.storage import client
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.endpoint_scheme import allow_http_for, endpoint_scheme
from lakehouse.storage.errors import MissingStoreCredentialError


#: The two spellings of each credential field. A map from the wire may use either, so both are read.
_CREDENTIAL_ALIASES: tuple[tuple[str, str], ...] = (
    ("aws_access_key_id", "access_key_id"),
    ("aws_secret_access_key", "secret_access_key"),
    ("aws_session_token", "session_token"),
)

#: Every key a credential may be spelled under. None may stand beside the key pair: object_store reads both spellings, and
#: which one signs is not defined.
_CREDENTIAL_KEYS: frozenset[str] = frozenset({*aliases for aliases in _CREDENTIAL_ALIASES})

#: Every spelling object_store reads for the endpoint, the region and the addressing, the one used here first. Lance fills
#: that one from the environment only where the options lack it. Under another spelling both apply, and which wins is
#: decided by hash order (pylance 13.0.0).
_OPTION_ALIASES: Final[tuple[tuple[str, ...], ...]] = (
    ("aws_endpoint", "endpoint", "aws_endpoint_url", "endpoint_url"),
    ("aws_region", "region"),
    ("aws_virtual_hosted_style_request", "virtual_hosted_style_request"),
)
_ALIASED_KEYS: Final = frozenset({*aliases for aliases in _OPTION_ALIASES})
ENDPOINT: Final = _OPTION_ALIASES[0][0]
REGION: Final = _OPTION_ALIASES[1][0]
VIRTUAL_HOSTED: Final = _OPTION_ALIASES[2][0]
#: The S3 service's own endpoint, which outranks `ENDPOINT`. Set both, or an ambient `AWS_ENDPOINT_URL_S3` fills this one and
#: is sent the credential.
S3_ENDPOINT: Final = "aws_endpoint_url_s3"
#: Set off wherever an endpoint is named, because S3 Express takes its endpoint from the bucket's name.
_S3_EXPRESS: Final = "aws_s3_express"
#: Set off wherever a key pair signs, or an ambient `AWS_SKIP_SIGNATURE` sends every request unsigned.
_SKIP_SIGNATURE: Final = "aws_skip_signature"

#: Set to `token` wherever a key pair signs, so Lance refuses a missing pair and never signs as the node's own role. It is
#: derived from the key pair, never read from a map.
_PROVIDER_SCHEME: Final = "aws_provider_scheme"


class StorageOptions(BaseModel):
    """How a service reaches the object store: the key pair it signs with, and every other storage option.

    No repr, dump or error of these options shows a secret. A flat map given where these are expected is parsed as
    `from_flat` parses it.
    """

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    #: `None` for a local root, which nothing signs for.
    key_pair: S3KeyPair | None = None
    #: Every other option, as Lance's object-store guide names them; never a credential's.
    options: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _parse_a_flat_map(cls, data: object) -> object:
        """Parse a flat map, masking a credential that cannot be signed with before it is refused.

        The mask is needed because the outermost model decides whether an error prints its input, and that may be another one.
        """
        if not isinstance(data, Mapping):
            return data
        if data.keys() <= cls.model_fields.keys():
            options = data.get("options")
            return {**data, "options": _masked(options)} if isinstance(options, Mapping) else data
        try:
            key_pair, options = _split(data)
        except ValueError:
            return {"options": _masked(data)}  # refused by `_holds_no_credential`
        return {"key_pair": key_pair, "options": options}

    @field_validator("options")
    @classmethod
    def _holds_no_credential(cls, options: dict[str, str]) -> dict[str, str]:
        if held := sorted(_CREDENTIAL_KEYS & options.keys()):
            raise ValueError(f"{', '.join(held)}: a credential is one whole key pair, and only the key pair holds it")
        return _canonical({key: value for key, value in options.items() if key != _PROVIDER_SCHEME})

    @classmethod
    def from_flat(cls, flat: Mapping[str, str]) -> StorageOptions:
        """The options of a flat `storage_options` map, its credential read into the key pair.

        Raises:
            ValueError: The map names part of a credential, or one setting under two spellings that disagree.
        """
        key_pair, options = _split(flat)
        return cls(key_pair=key_pair, options=options)

    @property
    def endpoint(self) -> str | None:
        """The store's address; `None` for AWS's own."""
        return self.options.get(ENDPOINT) or None

    @property
    def region(self) -> str | None:
        """The region requests are signed for; `None` when the options name none."""
        return self.options.get(REGION) or None

    def with_options(self, extra: Mapping[str, str]) -> StorageOptions:
        """These options with those of `extra` set over them.

        Raises:
            ValueError: `extra` names a credential, or one setting under two spellings that disagree.
        """
        return StorageOptions(key_pair=self.key_pair, options={**self.options, **_canonical(extra)})

    def with_endpoint(self, endpoint: str) -> StorageOptions:
        """These options at `endpoint`, with plain HTTP allowed only when its scheme is `http`."""
        return self.with_options({ENDPOINT: endpoint, "allow_http": allow_http_for(endpoint)})

    def in_clear(self) -> dict[str, str]:
        """The flat map Lance takes, with the secrets in clear; call it only at the call that signs.

        The credential keys carry the `aws_` prefix. Under the bare names object_store mixes them with an ambient
        `AWS_ACCESS_KEY_ID`, signs with halves of two pairs, and the store answers 403 `SignatureDoesNotMatch`.
        """
        options = dict(self.options)
        if endpoint := self.endpoint:
            options |= {S3_ENDPOINT: endpoint, _S3_EXPRESS: "false"}
        if (pair := self.key_pair) is None:
            return options
        credential = {
            "aws_access_key_id": pair.access_key_id,
            "aws_secret_access_key": pair.secret_access_key.get_secret_value(),
            _PROVIDER_SCHEME: "token",
            _SKIP_SIGNATURE: "false",
        }
        # An empty token would be sent as a token, and refused.
        if pair.session_token is not None and (token := pair.session_token.get_secret_value()):
            credential["aws_session_token"] = token
        return {**options, **credential}

    def signing_pair(self) -> S3KeyPair:
        """The whole key pair a client signs with.

        Raises:
            MissingStoreCredentialError: The options carry no key pair, or one without its key id or its secret.
        """
        pair = self.key_pair
        if pair is None:
            raise MissingStoreCredentialError("these storage options carry no key pair, so no store client is built from them")
        if not (pair.access_key_id and pair.secret_access_key.get_secret_value()):
            raise MissingStoreCredentialError("these storage options' key pair lacks its key id or its secret, so no store client is built from them")
        return pair

    def credential_in_clear(self) -> tuple[str, str, str | None]:
        """The access key, the secret and the session token, in clear; the token is `None` when there is none.

        Raises:
            MissingStoreCredentialError: The options carry no whole key pair.
        """
        pair = self.signing_pair()
        session_token = pair.session_token.get_secret_value() if pair.session_token is not None else None
        return pair.access_key_id, pair.secret_access_key.get_secret_value(), session_token or None


def _split(flat: Mapping[str, str]) -> tuple[S3KeyPair | None, dict[str, str]]:
    """The credential in `flat` as a key pair, and every other key.

    Raises:
        ValueError: `flat` names part of a credential, or one field under two spellings that disagree. The message names keys,
            never values.
    """
    access_key, secret_key, session_token = (_one_field(flat, aliases) for aliases in _CREDENTIAL_ALIASES)
    options = {key: value for key, value in flat.items() if key not in _CREDENTIAL_KEYS}
    if access_key is None and secret_key is None and session_token is None:
        return None, options
    if access_key is None or secret_key is None:
        named = ", ".join(sorted(key for key in _CREDENTIAL_KEYS if flat.get(key)))
        raise ValueError(f"{named} name part of a credential: a key id and its secret sign only together")
    token = None if session_token is None else SecretStr(session_token)
    return S3KeyPair(access_key_id=access_key, secret_access_key=SecretStr(secret_key), session_token=token), options


def _one_field(flat: Mapping[str, str], aliases: tuple[str, str]) -> str | None:
    """The value of one credential field under either of its spellings.

    Raises:
        ValueError: The two spellings name different values.
    """
    values = {flat[key] for key in aliases if flat.get(key)}
    if len(values) > 1:
        raise ValueError(f"{' and '.join(aliases)} name different values: two identities, and which one signs is not defined")
    return next(iter(values), None)


def _masked(options: Mapping[str, str]) -> dict[str, str]:
    """`options` with every credential's value masked."""
    return {key: "**********" if key in _CREDENTIAL_KEYS else value for key, value in options.items()}


def _canonical(options: Mapping[str, str]) -> dict[str, str]:
    """`options` with each setting of `_OPTION_ALIASES` under its first spelling.

    Raises:
        ValueError: Two spellings of one setting name different values.
    """
    canonical = {key: value for key, value in options.items() if key not in _ALIASED_KEYS}
    for aliases in _OPTION_ALIASES:
        values = {options[key] for key in aliases if key in options}
        if len(values) > 1:
            raise ValueError(f"{' and '.join(aliases)} name different values: which one Lance applies is decided by hash order")
        if values:
            canonical[aliases[0]] = values.pop()
    return canonical


def on_s3(location: str) -> bool:
    """Whether `location` is on S3, and so reached through `object_client` or `s3_filesystem`."""
    return location.startswith("s3://")


def object_client(storage_options: StorageOptions) -> client.S3Client:
    """The boto3 S3 client for these options, or AWS's own store when they name no endpoint.

    Raises:
        MissingStoreCredentialError: The options carry no whole key pair.
    """
    key_pair = storage_options.signing_pair()
    region = storage_options.region or client.DEFAULT_REGION
    if not storage_options.endpoint:
        # `s3_client` would use the deployment's own endpoint, and send this credential there.
        return client.aws_s3_client(key_pair=key_pair, region=region)
    return client.s3_client(storage_options.endpoint, key_pair=key_pair, region=region)


def s3_filesystem(storage_options: StorageOptions) -> pafs.FileSystem:
    """The pyarrow filesystem for these options, or AWS's own store when they name no endpoint.

    It may neither create nor delete a bucket, so a write under a missing bucket fails.

    Raises:
        MissingStoreCredentialError: The options carry no whole key pair.
        RuntimeError: The installed pyarrow was built without S3.
    """
    if not hasattr(pafs, "S3FileSystem"):
        raise RuntimeError("the installed pyarrow was built without S3")
    endpoint = storage_options.endpoint or ""
    parts = urlsplit(endpoint)
    access_key, secret_key, session_token = storage_options.credential_in_clear()
    return pafs.S3FileSystem(
        access_key=access_key,
        secret_key=secret_key,
        session_token=session_token,  # without it pyarrow may sign as the pod's own, broader role
        endpoint_override=(parts.netloc + parts.path).rstrip("/"),  # the path is part of the address, as for Lance and boto3
        scheme=endpoint_scheme(endpoint),
        region=storage_options.region or client.DEFAULT_REGION,
        allow_bucket_creation=False,
        allow_bucket_deletion=False,
    )


__all__ = [
    "ENDPOINT",
    "REGION",
    "S3_ENDPOINT",
    "VIRTUAL_HOSTED",
    "StorageOptions",
    "object_client",
    "on_s3",
    "s3_filesystem",
]
