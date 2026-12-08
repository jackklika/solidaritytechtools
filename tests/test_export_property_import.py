import csv
import io
import os
import stat
import sys
from pathlib import Path

import httpx
import pytest

from examples import export_property_import as exporter
from solidaritytechtools import STClient, models


def test_read_links_preserves_ids_and_rejects_conflicting_duplicates() -> None:
    assert exporter.read_links(io.StringIO("user_id,pin\n1,0007\n1,0007\n")) == {
        1: exporter.PropertyIDs("0007")
    }
    with pytest.raises(ValueError, match="Conflicting links"):
        exporter.read_links(io.StringIO("user_id,pin\n1,0007\n1,0008\n"))


def test_match_addresses_with_optional_mai(tmp_path: Path) -> None:
    export = tmp_path / "addresses.csv"
    export.write_text(
        "state,zip_code,street_line1,street_line2,city,pin,network_id\n"
        "WI,53201,1 N EXAMPLE AVE,UNIT 1,TEST CITY,001,01\n"
        "WI,53201,1 N EXAMPLE AVE,UNIT 2,TEST CITY,002,02\n"
        "WI,53201,2 N EXAMPLE AVE,,TEST CITY,003,03\n"
        "WI,53201,3 N EXAMPLE AVE,UNIT 1,TEST CITY,004,\n"
        "WI,53201,3 N EXAMPLE AVE,UNIT 2,TEST CITY,004,\n",
        encoding="utf-8",
    )
    mai = tmp_path / "mai.csv"
    mai.write_text(
        "TAXKEY,HSE_NBR,SFX,DIR,STREET,STTYPE,UNIT_NBR,ZIP_CODE\n"
        "001,1,,N,EXAMPLE,AV,1,53201\n"
        "002,1,,N,EXAMPLE,AV,2,53201\n"
        "999,2,,N,EXAMPLE,AV,,53201\n"
        "004,3,,N,EXAMPLE,AV,1,53201\n"
        "004,3,,N,EXAMPLE,AV,2,53201\n",
        encoding="utf-8",
    )

    def user(user_id: int, address: str) -> models.User:
        return models.User(
            id=user_id,
            address=models.Address(
                address1=address, state="WI", zip_code="53201", city="TEST CITY"
            ),
        )

    users = {
        1: user(1, "1 North Example Avenue Apt 1"),
        2: user(2, "1 North Example Avenue"),
        3: user(3, "2 North Example Avenue"),
        4: user(4, "3 North Example Avenue"),
        5: user(5, "1 North Example Avenue Apt 9"),
    }
    assert exporter.match_addresses(users, export) == {
        1: exporter.PropertyIDs("001", "01"),
        3: exporter.PropertyIDs("003", "03"),
        4: exporter.PropertyIDs("004"),
    }
    assert exporter.match_addresses(users, export, mai) == {
        1: exporter.PropertyIDs("001", "01"),
        4: exporter.PropertyIDs("004"),
    }


def test_import_rows_skip_existing_values_and_hold_conflicts() -> None:
    fields = ("parcel", "network")
    users = {
        1: models.User(id=1, custom_user_properties={"parcel": "001"}),
        2: models.User(id=2, custom_user_properties={"parcel": "not-002"}),
        3: models.User(id=3, custom_user_properties={"parcel": "003"}),
        4: models.User(id=4, custom_user_properties={"network": "preserve"}),
    }
    rows, counts = exporter.import_rows(
        users,
        {
            1: exporter.PropertyIDs("001", "01"),
            2: exporter.PropertyIDs("002", "02"),
            3: exporter.PropertyIDs("003"),
            4: exporter.PropertyIDs("004"),
            5: exporter.PropertyIDs("005"),
        },
        fields,
    )
    assert rows == [(1, "", "01"), (4, "004", "")]
    assert counts == {"already correct": 1, "conflicting current value": 1, "unknown user ID": 1}


def test_cli_from_stdin_uses_read_only_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fields = (exporter.PROPERTY_FIELD, exporter.NETWORK_FIELD)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        path = request.url.path
        if path.endswith("/organizations"):
            return httpx.Response(200, json={"data": [{"id": 1, "name": "Test organization"}]})
        if path.endswith("/custom_user_properties"):
            properties = [
                {
                    "id": idx,
                    "key": field,
                    "name": field,
                    "scope_type": "Organization",
                    "scope_id": 1,
                    "field_type": "input",
                }
                for idx, field in enumerate(fields, 1)
            ]
            return httpx.Response(200, json={"data": properties})
        if path.endswith("/users/1"):
            return httpx.Response(200, json={"data": {"id": 1}})
        return httpx.Response(404)

    def client_factory(*, api_key: str, read_only: bool) -> STClient:
        assert read_only
        return STClient(api_key, transport=httpx.MockTransport(handler), read_only=read_only)

    monkeypatch.setenv("ST_API_KEY", "mock-key")
    monkeypatch.setattr(exporter, "STClient", client_factory)
    monkeypatch.setattr(exporter, "REQUEST_INTERVAL", 0)
    monkeypatch.setattr(sys, "stdin", io.StringIO("user_id,pin,network_id\n1,0001,0002\n2,0003,\n"))
    output = tmp_path / "import.csv"
    exporter.main(["--links", "-", "--output", str(output)])
    with output.open(encoding="utf-8", newline="") as f:
        assert list(csv.reader(f)) == [
            [exporter.USER_ID_COLUMN, *fields],
            ["1", "0001", "0002"],
        ]
    if os.name == "posix":
        assert stat.S_IMODE(output.stat().st_mode) == 0o600
