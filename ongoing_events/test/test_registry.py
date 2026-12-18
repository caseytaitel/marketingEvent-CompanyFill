#!/usr/bin/env python3
"""Unit tests for the registry loader. No API access, no token.

Each test writes a small temporary CSV in the live registry's column layout,
so a header rename in registry.py without a matching sheet change fails here.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from registry import (  # noqa: E402
    EVENT_REGISTRY,
    RegistryError,
    load_event_registry,
)

HEADER = (
    "Category,Sub-category,Event Type,Lead Source,"
    "Lead Source Description / Events Attended Appendage"
)


def _load(text: str, *, bom: bool = False):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "registry.csv"
        path.write_text(text, encoding="utf-8-sig" if bom else "utf-8")
        return load_event_registry(path)


def _raises(text: str, needle: str) -> None:
    try:
        _load(text)
    except RegistryError as exc:
        assert needle in str(exc), str(exc)
        return
    raise AssertionError(f"expected RegistryError containing {needle!r}")


def test_loads_all_three_types_and_skips_separator_rows() -> None:
    loaded = _load(
        HEADER
        + "\nCISO Society,—,General,Marketing - CISO Society,Alpha - 01/01/26"
        + "\n,,,,"
        + "\nChannel Partner Events,Crush,Channel,Channel Partner - Crush,Beta - 02/02/26"
        + "\nRealm Hosted Event,—,Realm Hosted,Marketing - Realm Hosted Event,Gamma - 03/03/26\n"
    )
    assert {name: e.event_type for name, e in loaded.items()} == {
        "Alpha - 01/01/26": "General",
        "Beta - 02/02/26": "Channel",
        "Gamma - 03/03/26": "Realm Hosted",
    }


def test_byte_order_mark_is_tolerated() -> None:
    loaded = _load(HEADER + "\nX,—,General,Marketing - X,Alpha - 01/01/26\n", bom=True)
    assert list(loaded) == ["Alpha - 01/01/26"]


def test_event_name_is_trimmed() -> None:
    loaded = _load(HEADER + "\nX,—,General,Marketing - X,  Alpha - 01/01/26  \n")
    assert list(loaded) == ["Alpha - 01/01/26"]


def test_unknown_event_type_is_rejected() -> None:
    _raises(HEADER + "\nX,—,Partner,Marketing - X,Alpha - 01/01/26\n", "Event Type")


def test_blank_event_type_is_rejected() -> None:
    _raises(HEADER + "\nX,—,,Marketing - X,Alpha - 01/01/26\n", "Event Type")


def test_duplicate_event_name_is_rejected() -> None:
    _raises(
        HEADER
        + "\nX,—,General,Marketing - X,Alpha - 01/01/26"
        + "\nX,—,Channel,Marketing - X,Alpha - 01/01/26\n",
        "duplicate",
    )


def test_old_header_is_rejected() -> None:
    _raises(
        "Category,Event Type,Event Date,Events Attended Appendage"
        "\nX,General,01/01/26,Alpha - 01/01/26\n",
        "missing required columns",
    )


def test_empty_registry_is_rejected() -> None:
    _raises(HEADER + "\n,,,,\n", "no event rows")


def test_live_registry_loads() -> None:
    """The committed registry parses and contains every type in use."""
    types = {entry.event_type for entry in EVENT_REGISTRY.values()}
    assert types <= {"Channel", "General", "Realm Hosted"}, types
    assert len(EVENT_REGISTRY) > 0


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failures = 0
    for test in tests:
        try:
            test()
            print(f"  PASS  {test.__name__}")
        except AssertionError as exc:
            failures += 1
            print(f"  FAIL  {test.__name__}: {exc}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
