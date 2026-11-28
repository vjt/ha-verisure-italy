"""Tests for the diagnostics module — probe (existing) + failure report (new).

Assert schema, redaction, happy-path parsing for run_probe(); plus the
structural / PII-safety guarantees of format_failure_report().
If any sensitive field appears in a redaction assertion, it's a
release-blocking bug.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

import jwt as pyjwt
import pytest
from aiohttp import ClientSession
from aioresponses import aioresponses

from verisure_italy.client import API_URL, VerisureClient
from verisure_italy.diagnostics import (
    _PII_FIELDS,
    PROBE_SCHEMA_VERSION,
    _hash_numinst,
    assert_redacted,
    format_failure_report,
    run_probe,
)
from verisure_italy.exceptions import (
    OperationFailedError,
    UnexpectedStateError,
    UnsupportedCommandError,
)
from verisure_italy.models import (
    AlarmPartition,
    ArmCommand,
    Installation,
    ServiceRequest,
)

INSTALLATION = Installation(
    number="1234567",
    alias="Casa",
    panel="SDVECU",
    type="VERISURE",
    name="Mario",
    surname="Rossi",
    address="Via Test 1",
    city="Roma",
    postcode="00100",
    province="RM",
    email="m@r.it",
    phone="+390000000",
)


def _make_jwt() -> str:
    exp = (datetime.now(tz=UTC) + timedelta(minutes=60)).timestamp()
    return pyjwt.encode(
        {"exp": exp},
        "test-secret-key-long-enough-for-hs256",
        algorithm="HS256",
    )


def _services_body() -> str:
    return json.dumps(
        {
            "data": {
                "xSSrv": {
                    "res": "OK",
                    "msg": "",
                    "installation": {
                        "numinst": INSTALLATION.number,
                        "capabilities": _make_jwt(),
                        "services": [
                            {
                                "idService": 11,
                                "active": True,
                                "visible": True,
                                "request": "EST",
                                "bde": True,
                                "isPremium": False,
                                "codOper": True,
                                "minWrapperVersion": "10.0.0",
                                "description": "Alarm Status",
                                "attributes": {
                                    "attributes": [
                                        {"name": "MODE_ARM", "value": "ARM1", "active": True},
                                        {
                                            "name": "MODE_ARMPERI",
                                            "value": "ARM1PERI1",
                                            "active": True,
                                        },
                                    ],
                                },
                            },
                            {
                                "idService": 506,
                                "active": True,
                                "visible": True,
                                "request": "TIMELINE",
                                "bde": False,
                                "description": "Timeline",
                                "attributes": None,
                            },
                        ],
                        "configRepoUser": {"alarmPartitions": []},
                    },
                }
            }
        }
    )


def _device_list_body() -> str:
    return json.dumps(
        {
            "data": {
                "xSDeviceList": {
                    "res": "OK",
                    "devices": [
                        {
                            "id": "0",
                            "code": "1",
                            "zoneId": None,
                            "name": "Centrale",
                            "type": "CENT",
                            "isActive": None,
                            "serialNumber": "SECRET-SERIAL-001",
                        },
                        {
                            "id": "12",
                            "code": "12",
                            "zoneId": "QR12",
                            "name": "Cucina",
                            "type": "QR",
                            "isActive": True,
                            "serialNumber": "SECRET-SERIAL-002",
                        },
                    ],
                }
            }
        }
    )


def _status_body() -> str:
    return json.dumps(
        {
            "data": {
                "xSStatus": {
                    "status": "0",
                    "timestampUpdate": "2026-04-20T12:00:00",
                    "exceptions": None,
                }
            }
        }
    )


@pytest.fixture
def mock_api():
    with aioresponses() as m:
        yield m


@pytest.fixture
async def http_session():
    async with ClientSession() as session:
        yield session


@pytest.fixture
async def client(http_session):
    c = VerisureClient(
        username="u@e.it",
        password="pw",
        http_session=http_session,
        device_id="dev-id",
        uuid="uuid-x",
        id_device_indigitall="indigi",
        poll_delay=0.0,
        poll_timeout=2.0,
    )
    # pre-auth so _ensure_auth is a no-op
    c._auth_token = "tok"
    c._auth_token_exp = datetime.now(tz=UTC) + timedelta(minutes=30)
    c._capabilities[INSTALLATION.number] = _make_jwt()
    c._capabilities_exp[INSTALLATION.number] = datetime.now(tz=UTC) + timedelta(minutes=30)
    return c


class TestHashNuminst:
    def test_stable(self):
        assert _hash_numinst("1234567") == _hash_numinst("1234567")

    def test_matches_sha256_prefix(self):
        expected = hashlib.sha256(b"1234567").hexdigest()[:8]
        assert _hash_numinst("1234567") == expected

    def test_different_inputs_differ(self):
        assert _hash_numinst("111") != _hash_numinst("222")


class TestRunProbe:
    async def test_schema_version(self, mock_api, client):
        mock_api.post(API_URL, body=_services_body())
        mock_api.post(API_URL, body=_device_list_body())
        mock_api.post(API_URL, body=_status_body())

        probe = await run_probe(client, INSTALLATION)

        assert probe["schema_version"] == PROBE_SCHEMA_VERSION

    async def test_contains_expected_top_level_keys(self, mock_api, client):
        mock_api.post(API_URL, body=_services_body())
        mock_api.post(API_URL, body=_device_list_body())
        mock_api.post(API_URL, body=_status_body())

        probe = await run_probe(client, INSTALLATION)

        assert set(probe.keys()) >= {
            "schema_version",
            "timestamp",
            "client_version",
            "installation",
            "services",
            "devices",
            "alarm_state",
        }

    async def test_installation_hash_replaces_numinst(self, mock_api, client):
        mock_api.post(API_URL, body=_services_body())
        mock_api.post(API_URL, body=_device_list_body())
        mock_api.post(API_URL, body=_status_body())

        probe = await run_probe(client, INSTALLATION)

        assert probe["installation"]["panel"] == "SDVECU"
        assert probe["installation"]["type"] == "VERISURE"
        assert probe["installation"]["numinst_hash"] == _hash_numinst("1234567")
        assert "numinst" not in probe["installation"]
        assert "alias" not in probe["installation"]

    async def test_services_attributes_preserved(self, mock_api, client):
        mock_api.post(API_URL, body=_services_body())
        mock_api.post(API_URL, body=_device_list_body())
        mock_api.post(API_URL, body=_status_body())

        probe = await run_probe(client, INSTALLATION)

        est = next(s for s in probe["services"] if s["request"] == "EST")
        attrs = est["attributes"]
        assert len(attrs) == 2
        assert {"name": "MODE_ARM", "value": "ARM1", "active": True} in attrs

    async def test_services_empty_attributes(self, mock_api, client):
        mock_api.post(API_URL, body=_services_body())
        mock_api.post(API_URL, body=_device_list_body())
        mock_api.post(API_URL, body=_status_body())

        probe = await run_probe(client, INSTALLATION)

        timeline = next(s for s in probe["services"] if s["request"] == "TIMELINE")
        assert timeline["attributes"] == []

    async def test_devices_redacted(self, mock_api, client):
        mock_api.post(API_URL, body=_services_body())
        mock_api.post(API_URL, body=_device_list_body())
        mock_api.post(API_URL, body=_status_body())

        probe = await run_probe(client, INSTALLATION)

        assert len(probe["devices"]) == 2
        for dev in probe["devices"]:
            assert "name" not in dev
            assert "serialNumber" not in dev
            assert "serial_number" not in dev
        types = {d["type"] for d in probe["devices"]}
        assert types == {"CENT", "QR"}

    async def test_redaction_completeness(self, mock_api, client):
        """No PII field present anywhere in the probe output."""
        mock_api.post(API_URL, body=_services_body())
        mock_api.post(API_URL, body=_device_list_body())
        mock_api.post(API_URL, body=_status_body())

        probe = await run_probe(client, INSTALLATION)

        # Should not raise — belt-and-braces check.
        assert_redacted(probe)

    async def test_no_pii_values_in_serialized_output(self, mock_api, client):
        """Serialize probe and ensure sensitive string values don't appear."""
        mock_api.post(API_URL, body=_services_body())
        mock_api.post(API_URL, body=_device_list_body())
        mock_api.post(API_URL, body=_status_body())

        probe = await run_probe(client, INSTALLATION)
        text = json.dumps(probe)

        forbidden_values = [
            INSTALLATION.number,
            "Mario",
            "Rossi",
            "Via Test 1",
            "Roma",
            "m@r.it",
            "+390000000",
            "Casa",
            "SECRET-SERIAL-001",
            "SECRET-SERIAL-002",
            "Centrale",
            "Cucina",
        ]
        for val in forbidden_values:
            assert val not in text, f"PII value leaked: {val!r}"


class TestAssertRedacted:
    def test_accepts_clean_dict(self):
        assert_redacted({"panel": "SDVECU", "services": [{"idService": 11}]})

    def test_raises_on_top_level_pii(self):
        with pytest.raises(ValueError, match="numinst"):
            assert_redacted({"numinst": "1234567"})

    def test_raises_on_nested_pii(self):
        with pytest.raises(ValueError, match="phone"):
            assert_redacted({"installation": {"panel": "X", "phone": "+1"}})

    def test_raises_on_list_item_pii(self):
        with pytest.raises(ValueError, match="serialNumber"):
            assert_redacted({"devices": [{"id": "0", "serialNumber": "X"}]})


class TestPIIFieldsSet:
    def test_covers_core_identifiers(self):
        required = {
            "numinst",
            "phone",
            "email",
            "address",
            "serialNumber",
            "capabilities",
            "referenceId",
        }
        missing = required - _PII_FIELDS
        assert not missing, f"PII set missing: {missing}"


class TestSDVECUReferenceFixture:
    """Regression: committed SDVECU probe parses, matches schema v1, redacted."""

    from pathlib import Path as _Path

    FIXTURE_PATH = _Path(__file__).parent / "fixtures" / "probe_sdvecu_reference.json"

    def _load(self) -> dict[str, object]:
        with self.FIXTURE_PATH.open() as f:
            return json.load(f)  # type: ignore[no-any-return]

    def test_fixture_exists(self):
        assert self.FIXTURE_PATH.exists()

    def test_schema_version(self):
        assert self._load()["schema_version"] == PROBE_SCHEMA_VERSION

    def test_top_level_keys(self):
        keys = set(self._load().keys())
        assert keys >= {
            "schema_version",
            "timestamp",
            "client_version",
            "installation",
            "services",
            "devices",
            "alarm_state",
        }

    def test_panel_is_sdvecu(self):
        inst = self._load()["installation"]
        assert isinstance(inst, dict)
        assert inst["panel"] == "SDVECU"

    def test_numinst_hash_is_placeholder(self):
        """Fixture must not carry a real panel identifier."""
        inst = self._load()["installation"]
        assert isinstance(inst, dict)
        assert inst["numinst_hash"] == "REDACTED"

    def test_arm_service_present(self):
        services = self._load()["services"]
        assert isinstance(services, list)
        arm_services = [s for s in services if isinstance(s, dict) and s.get("request") == "ARM"]
        assert len(arm_services) == 1, "SDVECU has one ARM service"

    def test_redaction(self):
        assert_redacted(self._load())

    def test_no_leaked_jwts(self):
        text = json.dumps(self._load())
        assert "eyJ" not in text, "JWT prefix leaked in fixture"


# -------- format_failure_report tests --------


def _installation(panel: str = "SDVFAST", numinst: str = "1234567") -> Installation:
    return Installation.model_validate(
        {
            "numinst": numinst,
            "alias": "Casa",
            "panel": panel,
            "type": "HOME",
            "name": "Secret",
            "surname": "Person",
            "address": "Via Privata 1",
            "city": "Roma",
            "postcode": "00100",
            "province": "RM",
            "email": "secret@test.it",
            "phone": "+390000000000",
        }
    )


def test_failure_report_has_begin_and_end_markers() -> None:
    report = format_failure_report(
        operation="arm",
        installation=_installation(),
        command=ArmCommand.ARM_TOTAL_PERIMETER,
        active_services=frozenset({ServiceRequest.ARM, ServiceRequest.DARM}),
        current_proto="D",
        alarm_partitions=(),
        error=OperationFailedError(
            "panel rejected",
            error_code="alarm-manager.timeout",
            error_type="BLOCKING",
            response_msg=None,
        ),
    )
    assert "=== VERISURE ARM FAILURE BEGIN ===" in report
    assert "=== VERISURE ARM FAILURE END ===" in report


def test_failure_report_disarm_marker() -> None:
    report = format_failure_report(
        operation="disarm",
        installation=_installation(panel="SDVECU"),
        command=ArmCommand.DISARM_ALL,
        active_services=frozenset({ServiceRequest.DARM, ServiceRequest.PERI}),
        current_proto="A",
        alarm_partitions=(),
        error=OperationFailedError("boom", error_code=None, error_type=None, response_msg=None),
    )
    assert "=== VERISURE DISARM FAILURE BEGIN ===" in report
    assert "=== VERISURE DISARM FAILURE END ===" in report


def test_failure_report_contains_required_fields() -> None:
    report = format_failure_report(
        operation="arm",
        installation=_installation(panel="SDVFAST"),
        command=ArmCommand.ARM_TOTAL,
        active_services=frozenset(
            {
                ServiceRequest.ARM,
                ServiceRequest.DARM,
                ServiceRequest.ARMDAY,
            }
        ),
        current_proto="D",
        alarm_partitions=(),
        error=OperationFailedError(
            "timeout", error_code="AM.42", error_type="BLOCKING", response_msg=None
        ),
    )
    # required keys
    for key in (
        "client_version",
        "timestamp",
        "panel: SDVFAST",
        "family:",
        "numinst_hash:",
        "current_proto: 'D'",
        "command_selected: ARM1",
        "active_services:",
        "error_type: OperationFailedError",
        "error_code:",
        "error_message:",
    ):
        assert key in report, f"Missing {key!r}: {report}"


def test_failure_report_redacts_pii() -> None:
    report = format_failure_report(
        operation="arm",
        installation=_installation(
            panel="SDVFAST",
            numinst="1234567",
        ),
        command=ArmCommand.ARM_TOTAL,
        active_services=frozenset({ServiceRequest.ARM}),
        current_proto="D",
        alarm_partitions=(),
        error=OperationFailedError("boom", error_code=None, error_type=None, response_msg=None),
    )
    # Raw numinst MUST NOT leak
    assert "1234567" not in report
    # None of the installation-level PII fields should appear.
    # Note: the 2-char province code "RM" is intentionally omitted — it
    # would collide with the substring "ARM" in the operation marker
    # ("=== VERISURE ARM FAILURE BEGIN ==="). The province field is
    # never emitted by the formatter anyway; the other leaks below
    # catch the real PII values.
    for leak in (
        "Secret",
        "Person",
        "Via Privata 1",
        "Roma",
        "00100",
        "secret@test.it",
        "+390000000000",
    ):
        assert leak not in report, f"PII leak: {leak!r}"


def test_failure_report_handles_none_command() -> None:
    """If the failure occurs BEFORE the resolver picks a command, command=None is valid."""
    report = format_failure_report(
        operation="arm",
        installation=_installation(),
        command=None,
        active_services=frozenset(),
        current_proto="",
        alarm_partitions=(),
        error=UnexpectedStateError("X"),
    )
    assert "command_selected: N/A" in report
    assert "error_type: UnexpectedStateError" in report


def test_failure_report_handles_unknown_panel_family() -> None:
    """Unknown panel codes should render 'family: UNKNOWN', not crash."""
    report = format_failure_report(
        operation="arm",
        installation=_installation(panel="MYSTERY_PANEL"),
        command=None,
        active_services=frozenset(),
        current_proto="D",
        alarm_partitions=(),
        error=OperationFailedError("nope", error_code=None, error_type=None, response_msg=None),
    )
    assert "family: UNKNOWN" in report


def test_failure_report_active_services_are_sorted() -> None:
    """Sorted list for deterministic output (easier to diff across reports)."""
    report = format_failure_report(
        operation="arm",
        installation=_installation(),
        command=ArmCommand.ARM_TOTAL,
        active_services=frozenset(
            {
                ServiceRequest.PERI,
                ServiceRequest.ARM,
                ServiceRequest.DARM,
            }
        ),
        current_proto="D",
        alarm_partitions=(),
        error=OperationFailedError("x", error_code=None, error_type=None, response_msg=None),
    )
    # Alphabetical: ARM, DARM, PERI
    assert "active_services: [ARM, DARM, PERI]" in report


def _make_partitions(*specs: tuple[str, list[str], list[str]]) -> tuple[AlarmPartition, ...]:
    """Build a tuple of AlarmPartition from (id, enter_states, leave_states) triples."""
    return tuple(
        AlarmPartition.model_validate(
            {
                "id": pid,
                "enterStates": enters,
                "leaveStates": leaves,
            }
        )
        for pid, enters, leaves in specs
    )


def test_failure_report_includes_alarm_partitions_line() -> None:
    """Partition snapshot renders compactly in the failure block."""
    partitions = _make_partitions(
        ("01", ["A", "B"], ["D"]),
        ("02", [], []),
        ("03", ["T"], ["D"]),
    )
    report = format_failure_report(
        operation="arm",
        installation=_installation(),
        command=ArmCommand.ARM_TOTAL,
        active_services=frozenset({ServiceRequest.ARM}),
        current_proto="D",
        alarm_partitions=partitions,
        error=OperationFailedError("boom", error_code=None, error_type=None, response_msg=None),
    )
    assert "alarm_partitions:" in report
    assert "01:E[A,B]/L[D]" in report
    assert "02:E[]/L[]" in report
    assert "03:E[T]/L[D]" in report


def test_failure_report_empty_partitions_renders_cleanly() -> None:
    """Empty tuple renders as an empty partition list, not as a crash."""
    report = format_failure_report(
        operation="disarm",
        installation=_installation(panel="SDVECU"),
        command=ArmCommand.DISARM_ALL,
        active_services=frozenset(),
        current_proto="A",
        alarm_partitions=(),
        error=OperationFailedError("timeout", error_code=None, error_type=None, response_msg=None),
    )
    assert "alarm_partitions: []" in report


def test_failure_report_renders_asymmetric_partition() -> None:
    """Arm-permitted but disarm-denied (or inverse) renders distinctly.

    The arm and disarm direction gates are independent (web bundle's `z`
    function checks enterStates for arm and leaveStates for disarm
    separately). A user permitted to arm perimeter but not disarm it
    must show as `02:E[01]/L[]` — distinguishable from both shapes
    covered by the prior two tests.
    """
    partitions = _make_partitions(("02", ["01"], []))
    report = format_failure_report(
        operation="disarm",
        installation=_installation(panel="SDVECU"),
        command=ArmCommand.DISARM_PERIMETER,
        active_services=frozenset({ServiceRequest.DARM}),
        current_proto="E",
        alarm_partitions=partitions,
        error=OperationFailedError(
            "rejected", error_code=None, error_type=None, response_msg=None
        ),
    )
    assert "02:E[01]/L[]" in report


def test_failure_report_unsupported_command_error_includes_missing_services() -> None:
    """UnsupportedCommandError carries context we want surfaced in the report."""
    err = UnsupportedCommandError(
        command=ArmCommand.ARM_TOTAL_PERIMETER,
        panel="SDVFAST",
        missing_services=frozenset({ServiceRequest.PERI}),
    )
    report = format_failure_report(
        operation="arm",
        installation=_installation(panel="SDVFAST"),
        command=ArmCommand.ARM_TOTAL_PERIMETER,
        active_services=frozenset({ServiceRequest.ARM, ServiceRequest.DARM}),
        current_proto="D",
        alarm_partitions=(),
        error=err,
    )
    assert "error_type: UnsupportedCommandError" in report
    # The exception's own message mentions missing services; should flow through
    assert "PERI" in report
