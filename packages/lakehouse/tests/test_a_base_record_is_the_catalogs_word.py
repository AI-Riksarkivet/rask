"""A base a table declares is honoured only when it is the table's own, configured by the operator, or in the catalog's record.

A wrong answer lets a table read a neighbour's rows, so the cases follow how pylance opens a path. It percent-decodes once,
resolves dot segments and strips control characters, so `<own>/%2e%2e/<victim>` opens the victim, while `%252e%252e`
is a plain name. A `\\` divides a `file://` path as a `/` does, and escapes that are not UTF-8 are refused. A base is
read from the store its own scheme names: on an S3 table, `file://` and a bare `/path` read the local disk.
"""

import pytest

from lakehouse.lancekit.features import BasePathRef
from lakehouse.records import base_registry


_TABLE = "s3://lance-catalog/aa11bb22_ns$t"
#: Tables named `räksmörgås` and `growth%`, at the locations the catalog's create door gives them.
_SWEDISH = "s3://lance-catalog/0e387b68_ns$r%C3%A4ksm%C3%B6rg%C3%A5s"
_PERCENT = "s3://lance-catalog/27e373bc_ns$growth%25"
#: A table on a local root, where a `\\` divides a path as a `/` does.
_LOCAL = "file:///roots/own"
_CONFIGURED = ["s3://lance-catalog/models/"]
_RECORD = base_registry.BaseRecord(
    location=_TABLE,
    entries=[base_registry.RecordedBase(path="s3://second-store/data", role=base_registry.BaseRole.DATA, origin=base_registry.BaseOrigin.CREATE)],
)

_OWN = base_registry.BaseStanding.OWN
_CONFIGURED_STANDING = base_registry.BaseStanding.CONFIGURED
_RECORDED = base_registry.BaseStanding.RECORDED
_UNRECORDED = base_registry.BaseStanding.UNRECORDED


@pytest.mark.parametrize(
    ("table", "path", "is_dataset_root", "standing"),
    [
        pytest.param(_TABLE, "S3://lance-catalog/aa11bb22_ns$t/tree/work", True, _OWN, id="own-scheme-in-another-case"),
        pytest.param(_TABLE, "file:///lance-catalog/aa11bb22_ns$t/tree/work", True, _UNRECORDED, id="own-path-in-another-store"),
        pytest.param(_TABLE, "/lance-catalog/aa11bb22_ns$t/tree/work", True, _UNRECORDED, id="own-path-with-no-scheme"),
        pytest.param(_TABLE, f"{_TABLE}-evil", True, _UNRECORDED, id="own-name-extended"),
        pytest.param(_TABLE, f"{_TABLE}/../bb33cc44_ns$victim", True, _UNRECORDED, id="dotdot"),
        pytest.param(_TABLE, f"{_TABLE}/%2e%2e/bb33cc44_ns$victim", True, _UNRECORDED, id="own-encoded-dotdot"),
        pytest.param(_TABLE, f"{_TABLE}/.\t./bb33cc44_ns$victim", True, _UNRECORDED, id="own-control-char-dotdot"),
        pytest.param(_TABLE, "s3://lance-catalog/models/some-model", False, _CONFIGURED_STANDING, id="configured"),
        pytest.param(_TABLE, "s3://lance-catalog/models/some-model", True, _UNRECORDED, id="configured-as-dataset-root"),
        pytest.param(_TABLE, "gs://lance-catalog/models/some-model", False, _UNRECORDED, id="configured-path-in-another-store"),
        pytest.param(_TABLE, "s3://second-store/data", False, _RECORDED, id="recorded"),
        pytest.param(_TABLE, "s3://second-store/data", True, _UNRECORDED, id="recorded-other-root-ness"),
        pytest.param(_TABLE, "https://second-store/data", False, _UNRECORDED, id="recorded-path-in-another-store"),
        pytest.param(_TABLE, "s3://lance-catalog", False, _UNRECORDED, id="unrecorded-bucket-root"),
        pytest.param(_SWEDISH, _SWEDISH, True, _OWN, id="own-root-named-non-ascii"),
        pytest.param(_PERCENT, _PERCENT, True, _OWN, id="own-root-named-with-a-percent"),
        pytest.param(_TABLE, f"{_TABLE}/%252e%252e/bb33cc44_ns$victim", True, _OWN, id="own-double-encoded-dots-decoded-once"),
        pytest.param(_TABLE, f"{_TABLE}/a%2Fb", True, _UNRECORDED, id="own-encoded-slash"),
        pytest.param(_TABLE, f"{_TABLE}/a%5Cb", True, _UNRECORDED, id="own-encoded-backslash"),
        pytest.param(_TABLE, f"{_TABLE}/t%FF", True, _UNRECORDED, id="own-escapes-not-utf8"),
        pytest.param(_LOCAL, f"{_LOCAL}/x\\..\\..\\victim", True, _UNRECORDED, id="own-backslash-dotdot-on-a-local-root"),
    ],
)
def test_a_declared_base_has_the_standing_its_location_earns(table: str, path: str, is_dataset_root: bool, standing: base_registry.BaseStanding) -> None:
    judged = base_registry.judge_base(table, BasePathRef(path=path, is_dataset_root=is_dataset_root), configured=_CONFIGURED, record=_RECORD)

    assert judged.standing is standing
