"""Create a Solidarity Tech People import CSV without writing to Solidarity Tech."""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

import httpx
from pydantic import ValidationError

from solidaritytechtools import ContactIndex, STClient, models
from solidaritytechtools.client.base_client import STError
from solidaritytechtools.matching.index import MatchStrategy
from solidaritytechtools.matching.keys import ContactKeys
from solidaritytechtools.utils.normalize import normalize_zip

PROPERTY_FIELD = "landlordmapper_matched_property_tax_id"
NETWORK_FIELD = "landlordmapper_principal_landlord_network_id"
USER_ID_COLUMN = "Solidarity Tech User ID"
PAGE_SIZE = 100
REQUEST_INTERVAL = 0.57  # The API permits 60 requests per 30 seconds.
DIRECTIONS = dict(
    zip(
        "NORTH SOUTH EAST WEST NORTHEAST NORTHWEST SOUTHEAST SOUTHWEST".split(),
        "N S E W NE NW SE SW".split(),
        strict=True,
    )
)
SUFFIXES = dict(
    zip(
        "STREET AVENUE ROAD BOULEVARD DRIVE COURT LANE PLACE PARKWAY TERRACE HIGHWAY CIRCLE WAY "
        "SQUARE TRAIL".split(),
        "ST AVE RD BLVD DR CT LN PL PKWY TER HWY CIR WAY SQ TRL".split(),
        strict=True,
    )
)
MAI_SUFFIXES = {**SUFFIXES, "AV": "AVE", "PK": "PKWY", "BL": "BLVD"}
INLINE_UNIT = re.compile(
    r"\s+((?:APT|APARTMENT|UNIT|STE|SUITE|FL|FLOOR|RM|ROOM|BOX)\.?\s+.+|#\s*.+)$", re.I
)
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
PROPERTY_COLUMNS = {"state", "zip_code", "street_line1", "street_line2", "city", "pin"}
MAI_COLUMNS = {"TAXKEY", "HSE_NBR", "SFX", "DIR", "STREET", "STTYPE", "UNIT_NBR", "ZIP_CODE"}

BaseAddress = tuple[str, str, str]
Address = tuple[BaseAddress, str, str]
ImportRow = tuple[int, str, str]


@dataclass(frozen=True)
class PropertyIDs:
    pin: str
    network: str = ""


@dataclass(frozen=True)
class PropertyRow:
    base: BaseAddress
    unit: str
    city: str
    ids: PropertyIDs


@dataclass(frozen=True)
class AddressKeys(ContactKeys):
    address: BaseAddress | None = None

    @property
    def is_empty(self) -> bool:
        return self.address is None


def base_address_key(keys: ContactKeys) -> tuple[BaseAddress, ...]:
    if isinstance(keys, AddressKeys) and keys.address is not None:
        return (keys.address,)
    return ()


ADDRESS_STRATEGY = MatchStrategy("property_address", 1.0, base_address_key)


def clean(value: str | None) -> str:
    return " ".join((value or "").upper().replace(".", "").replace(",", " ").split())


def street(value: str | None) -> str:
    parts = clean(value).split()
    suffix_position = -1
    if len(parts) >= 4 and (parts[-1] in DIRECTIONS or parts[-1] in DIRECTIONS.values()):
        parts[-1] = DIRECTIONS.get(parts[-1], parts[-1])
        suffix_position = -2
    if len(parts) >= 3:
        parts[suffix_position] = SUFFIXES.get(parts[suffix_position], parts[suffix_position])
    if len(parts) >= 4:
        parts[1] = DIRECTIONS.get(parts[1], parts[1])
    return " ".join(parts)


def normalize_unit(value: str | None) -> str:
    value = re.sub(r"^(?:APARTMENT|APT|UNIT|SUITE|STE)\s+", "", clean(value))
    return re.sub(r"^#\s*", "", value)


def user_address(user: models.User) -> Address | None:
    if user.address is None:
        return None
    address = user.address
    line1, line2 = address.address1 or "", address.address2 or ""
    inline = INLINE_UNIT.search(line1)
    if inline:
        if line2 and normalize_unit(line2) != normalize_unit(inline[1]):
            return None
        line2 = line2 or inline[1]
        line1 = line1[: inline.start()]
    base = (clean(address.state), normalize_zip(address.zip_code) or "", street(line1))
    return (base, normalize_unit(line2), clean(address.city)) if all(base) else None


def csv_rows(source: TextIO, required: set[str]) -> Iterator[tuple[int, dict[str, str]]]:
    reader = csv.DictReader(source)
    columns = list(reader.fieldnames or ())
    if columns:
        columns[0] = columns[0].removeprefix("\ufeff")
        reader.fieldnames = columns
    missing = required - set(columns)
    if missing or len(set(columns)) != len(columns):
        names = ", ".join(sorted(required))
        raise ValueError(f"Invalid CSV header; expected unique columns: {names}")
    for row in reader:
        if None in row or any(value is None for value in row.values()):
            raise ValueError(f"CSV row {reader.line_num} does not match the header.")
        yield reader.line_num, row


def read_links(source: TextIO) -> dict[int, PropertyIDs]:
    links: dict[int, PropertyIDs] = {}
    for line, row in csv_rows(source, {"user_id", "pin"}):
        user_id = row["user_id"].strip()
        pin, network = row["pin"].strip(), row.get("network_id", "").strip()
        if not re.fullmatch(r"[0-9]+", user_id) or int(user_id) < 1:
            raise ValueError(f"Invalid Solidarity Tech user ID on row {line}.")
        if not valid_ids(PropertyIDs(pin, network)):
            raise ValueError(f"Invalid property or network identifier on row {line}.")
        ids = PropertyIDs(pin, network)
        if links.setdefault(int(user_id), ids) != ids:
            raise ValueError(f"Conflicting links for the same user on row {line}.")
    return links


def valid_ids(ids: PropertyIDs) -> bool:
    return bool(IDENTIFIER.fullmatch(ids.pin)) and (
        not ids.network or bool(IDENTIFIER.fullmatch(ids.network))
    )


def read_mai(path: Path, wanted: set[BaseAddress]) -> dict[BaseAddress, dict[str, set[str]]]:
    index: dict[BaseAddress, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    with path.open(encoding="utf-8-sig", newline="") as source:
        for _, row in csv_rows(source, MAI_COLUMNS):
            number = clean(row["HSE_NBR"])
            if number.isascii() and number.isdecimal():
                number = str(int(number))
            direction, suffix = clean(row["DIR"]), clean(row["STTYPE"])
            line = " ".join(
                filter(
                    None,
                    (
                        number + clean(row["SFX"]),
                        DIRECTIONS.get(direction, direction),
                        clean(row["STREET"]),
                        MAI_SUFFIXES.get(suffix, suffix),
                    ),
                )
            )
            base = ("WI", normalize_zip(row["ZIP_CODE"]) or "", line)
            if base in wanted:
                index[base][normalize_unit(row["UNIT_NBR"])].add(row["TAXKEY"].strip())
    return index


def match_addresses(
    users: dict[int, models.User], export: Path, mai: Path | None = None
) -> dict[int, PropertyIDs]:
    addresses = {
        user_id: address for user_id, user in users.items() if (address := user_address(user))
    }
    wanted = {base for base, _, _ in addresses.values()}
    rows = []
    with export.open(encoding="utf-8-sig", newline="") as source:
        for _, row in csv_rows(source, PROPERTY_COLUMNS):
            base = (
                clean(row["state"]),
                normalize_zip(row["zip_code"]) or "",
                street(row["street_line1"]),
            )
            if base in wanted:
                rows.append(
                    PropertyRow(
                        base,
                        normalize_unit(row["street_line2"]),
                        clean(row["city"]),
                        PropertyIDs(row["pin"].strip(), row.get("network_id", "").strip()),
                    )
                )
    index = ContactIndex(
        rows, lambda row: AddressKeys(address=row.base), strategies=[ADDRESS_STRATEGY]
    )
    mai_index = read_mai(mai, wanted) if mai is not None else None
    links = {}
    for user_id, (base, unit, city) in addresses.items():
        candidates = [
            match.record
            for match in index.candidates(AddressKeys(address=base))
            if not unit or match.record.unit == unit
        ]
        ids = {row.ids for row in candidates}
        cities = {row.city for row in candidates if row.city}
        if len(ids) != 1 or (city and cities and cities != {city}):
            continue
        match = next(iter(ids))
        if not valid_ids(match):
            continue
        if mai_index is not None:
            units = mai_index.get(base, {})
            pins = units.get(unit, set()) if unit else set().union(*units.values())
            if pins != {match.pin}:
                continue
        links[user_id] = match
    return links


def import_rows(
    users: dict[int, models.User], links: dict[int, PropertyIDs], fields: tuple[str, str]
) -> tuple[list[ImportRow], Counter[str]]:
    rows = []
    counts: Counter[str] = Counter()
    for user_id, ids in sorted(links.items()):
        user = users.get(user_id)
        if user is None:
            counts["unknown user ID"] += 1
            continue
        current_pin, current_network = (user.custom_property(key) for key in fields)
        if current_pin not in (None, "", ids.pin) or (
            ids.network and current_network not in (None, "", ids.network)
        ):
            counts["conflicting current value"] += 1
            continue
        pin = ids.pin if current_pin != ids.pin else ""
        network = ids.network if current_network != ids.network else ""
        if pin or network:
            rows.append((user_id, pin, network))
        else:
            counts["already correct"] += 1
    return rows, counts


def verify_fields(client: STClient, fields: tuple[str, str]) -> None:
    organizations = client.get_organizations(limit=2).data
    if len(organizations) != 1 or organizations[0].id is None:
        raise ValueError("Expected an API key with exactly one visible organization.")
    organization_id = organizations[0].id
    found: Counter[str] = Counter()
    offset = 0
    while True:
        page = client._get(
            "/custom_user_properties", params={"_limit": PAGE_SIZE, "_offset": offset}
        ).json()
        for field in page["data"]:
            if (
                field["key"] in fields
                and field["scope_type"] == "Organization"
                and field["scope_id"] == organization_id
            ):
                if field["field_type"] != "input":
                    raise ValueError(f"Expected a single-line text field: {field['key']}")
                found[field["key"]] += 1
        if len(page["data"]) < PAGE_SIZE:
            break
        offset += len(page["data"])
    for field in fields:
        if found[field] != 1:
            raise ValueError(f"Expected one organization-level single-line text field: {field}")


def all_users(client: STClient, fields: tuple[str, str]) -> dict[int, models.User]:
    users: dict[int, models.User] = {}
    requested = set()
    totals = set()
    cursor = "start"
    while cursor:
        if cursor in requested:
            raise ValueError("Solidarity Tech repeated a pagination cursor; rerun the export.")
        requested.add(cursor)
        page = client._get("/users", params={"_limit": PAGE_SIZE, "_cursor": cursor}).json()
        meta = page["meta"]
        totals.add(meta["total_count"])
        for row in page["data"]:
            user_id = row["id"]
            if user_id in users:
                raise ValueError("Duplicate user ID while paging Solidarity Tech; rerun.")
            properties = row.get("custom_user_properties") or {}
            users[user_id] = models.User(
                id=user_id,
                address=row.get("address"),
                custom_user_properties={
                    key: properties[key] for key in fields if key in properties
                },
            )
        cursor = meta["next_cursor"]
    if totals != {len(users)}:
        raise ValueError("Solidarity Tech user count changed mid-export; rerun the export.")
    return users


def fetch_users(
    client: STClient, fields: tuple[str, str], links: dict[int, PropertyIDs] | None
) -> dict[int, models.User]:
    if links is None or len(links) >= PAGE_SIZE:
        return all_users(client, fields)
    users = {}
    for user_id in links:
        try:
            users[user_id] = client.get_user(user_id)
        except STError as exc:
            if exc.status_code != 404:
                raise
    return users


def write_csv(path: Path, fields: tuple[str, str], rows: list[ImportRow]) -> None:
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as destination:
        writer = csv.writer(destination, quoting=csv.QUOTE_ALL)
        writer.writerow((USER_ID_COLUMN, *fields))
        writer.writerows(rows)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--links", help="CSV with user_id,pin[,network_id], or - for stdin")
    source.add_argument("--address-export", type=Path, help="LandlordMapper Milwaukee address CSV")
    parser.add_argument("--mai", type=Path, help="Confirm PINs in Milwaukee's address index")
    parser.add_argument("--output", required=True, type=Path, help="New .csv file to write")
    parser.add_argument("--property-field", default=PROPERTY_FIELD, help="Property ID field key")
    parser.add_argument("--network-field", default=NETWORK_FIELD, help="Network ID field key")
    parser.add_argument("--limit", type=int, help="Export at most this many eligible rows")
    args = parser.parse_args(argv)
    key = os.environ.get("ST_API_KEY")
    if not key:
        parser.error("set ST_API_KEY before running")
    if args.mai is not None and args.address_export is None:
        parser.error("--mai requires --address-export")
    if args.output.suffix != ".csv" or args.output.exists() or args.output.is_symlink():
        parser.error("--output must be a new .csv file")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    fields = (args.property_field, args.network_field)
    if fields[0] == fields[1] or not all(IDENTIFIER.fullmatch(field) for field in fields):
        parser.error("supply two distinct internal text field keys")

    next_request = 0.0

    def pace(_request: httpx.Request) -> None:
        nonlocal next_request
        time.sleep(max(0.0, next_request - time.monotonic()))
        next_request = time.monotonic() + REQUEST_INTERVAL

    try:
        links = None
        if args.links == "-":
            links = read_links(sys.stdin)
        elif args.links is not None:
            with Path(args.links).open(encoding="utf-8-sig", newline="") as input_file:
                links = read_links(input_file)
        with STClient(api_key=key, read_only=True) as client:
            client.client.event_hooks["request"].append(pace)
            verify_fields(client, fields)
            users = fetch_users(client, fields, links)
        if args.address_export is not None:
            links = match_addresses(users, args.address_export, args.mai)
        if links is None:
            raise ValueError("No property links source supplied.")
        rows, counts = import_rows(users, links, fields)
        print(f"Checked {len(users)} Solidarity Tech contacts; {len(links)} proposed links.")
        print(f"Eligible: {len(rows)}; skipped: {dict(counts)}")
        rows = rows[: args.limit]
        if not rows:
            print("No import needed; no file written.")
            return
        write_csv(args.output, fields, rows)
        print(f"Wrote {len(rows)} rows to {args.output}.")
    except STError as exc:
        raise SystemExit(f"Solidarity Tech returned HTTP {exc.status_code}; stopped.") from None
    except (ValidationError, KeyError, TypeError, httpx.RequestError):
        raise SystemExit("Could not read a complete Solidarity Tech response; stopped.") from None
    except (OSError, csv.Error, ValueError) as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
