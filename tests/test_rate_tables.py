"""The rate tables under ``data/rates`` load, and every malformed file is rejected."""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from taxcode_mcp.catalog import (
    DATA_DIR,
    RATE_TABLE_MODELS,
    UNSOURCED_YEARS,
    CatalogError,
    dump_json,
    load_catalog,
    load_rate_tables,
    manifest_errors,
)
from taxcode_mcp.errors import SafetyViolationError
from taxcode_mcp.tools import compliance


@pytest.fixture
def rates_root(tmp_path: Path) -> Path:
    shutil.copytree(DATA_DIR / "rates", tmp_path / "rates")
    return tmp_path


def _edit(root: Path, code: str, change: Callable[[dict[str, Any]], Any]) -> None:
    path = root / "rates" / f"{code.lower()}.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    replaced = change(doc)
    path.write_text(dump_json(doc if replaced is None else replaced), encoding="utf-8")


def test_every_state_has_a_valid_table_in_canonical_form() -> None:
    tables = load_rate_tables()
    assert list(tables) == list(RATE_TABLE_MODELS)
    assert {p.stem for p in (DATA_DIR / "rates").iterdir()} == {c.lower() for c in tables}
    for code in tables:
        path = DATA_DIR / "rates" / f"{code.lower()}.json"
        text = path.read_text(encoding="utf-8")
        assert text == dump_json(json.loads(text)), code


def test_compliance_reads_the_loaded_tables() -> None:
    assert compliance.RATE_TABLES == load_rate_tables()
    assert set(compliance.STATE_REGISTRY) == {
        c for c, m in RATE_TABLE_MODELS.items() if m == "registry"
    }
    assert len(compliance.SUPPORTED_STATE_JURISDICTIONS) == 51


def _set(path: str, value: Any) -> Callable[[dict[str, Any]], None]:
    """Set a dotted path (list indexes as numbers) in the document."""

    def change(doc: dict[str, Any]) -> None:
        *head, last = path.split(".")
        node: Any = doc
        for key in head:
            node = node[int(key)] if isinstance(node, list) else node[key]
        if isinstance(node, list):
            node[int(last)] = value
        else:
            node[last] = value

    return change


def _drop(path: str) -> Callable[[dict[str, Any]], None]:
    def change(doc: dict[str, Any]) -> None:
        *head, last = path.split(".")
        node: Any = doc
        for key in head:
            node = node[int(key)] if isinstance(node, list) else node[key]
        del node[last]

    return change


def _both(*changes: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any]], None]:
    def change(doc: dict[str, Any]) -> None:
        for one in changes:
            one(doc)

    return change


def _strip_formula(doc: dict[str, Any]) -> None:
    """Drop the top/zero/middle formula keys so a table can carry ``brackets`` instead."""
    for key in [k for k in doc["params"] if k.startswith(("top_", "zero_", "middle_"))]:
        del doc["params"][key]


_STEPS = [{"over": 1000.0, "rate": 0.05}, {"over": None, "rate": 0.02}]
_BRACKETS = {"single": _STEPS, "mfj": _STEPS}
_BRACKETS_WITH_BASE = {"single": [{**_STEPS[0], "base": 20.0}, _STEPS[1]], "mfj": _STEPS}
_BRACKETS_UNORDERED = {"single": _STEPS[::-1], "mfj": _STEPS}
_BRACKETS_BAD_RATE = {"single": _STEPS, "mfj": [{"over": 1000.0, "rate": 5.0}, _STEPS[1]]}


def _ks_exclusion_out_of_order(doc: dict[str, Any]) -> None:
    params = doc["params"]
    late = params.pop("low_income_exclusion_2024")
    early = params.pop("low_income_exclusion_2018")
    rebuilt: dict[str, Any] = {}
    for key, value in params.items():
        if key == "brackets":
            rebuilt["low_income_exclusion_2024"] = late
            rebuilt["low_income_exclusion_2018"] = early
        rebuilt[key] = value
    doc["params"] = rebuilt


def _rename_first(new: str) -> Callable[[dict[str, Any]], None]:
    def change(doc: dict[str, Any]) -> None:
        params = doc["params"]
        first = next(iter(params))
        doc["params"] = {(new if k == first else k): v for k, v in params.items()}

    return change


CASES: list[tuple[str, Callable[[dict[str, Any]], Any], str]] = [
    # document
    ("NY", lambda d: [d], "top level must be an object"),
    ("NY", _drop("source_url"), "fields must be exactly"),
    ("NY", _set("schema", 2), "schema must be 1"),
    ("NY", _set("jurisdiction", "CA"), "jurisdiction must be 'NY'"),
    ("NY", _set("model", "flat"), "model must be 'brackets_marginal'"),
    ("NY", _set("source_url", ""), "source_url must be a non-empty string"),
    ("NY", _set("params", []), "params must be an object"),
    # allowance and by-status amounts
    ("NY", _rename_first("credit"), "first key must be one of"),
    ("NY", _drop("params.brackets"), "fields must be exactly"),
    ("NY", _set("params.deduction", 1.0), "deduction: must be an object"),
    ("NY", _drop("params.deduction.mfj"), "deduction: fields must be exactly"),
    ("NY", _set("params.deduction.single", 8000), "must be a non-negative float"),
    ("NY", _set("params.deduction.single", -1.0), "must be a non-negative float"),
    # brackets
    ("NY", _set("params.brackets", []), "brackets: must be an object"),
    ("NY", _drop("params.brackets.mfj"), "brackets: fields must be exactly"),
    ("NY", _set("params.brackets.single", []), "must be a non-empty list"),
    ("NY", _set("params.brackets.single.0", 1.0), "single[0]: must be an object"),
    ("NY", _set("params.brackets.single.0", {"rate": 0.1}), "single[0]: fields must be exactly"),
    ("NY", _set("params.brackets.single.8.over", 1.0), "last step's over must be null"),
    ("NY", _set("params.brackets.single.1.over", None), "single[1]: steps out of order"),
    ("NY", lambda d: d["params"]["brackets"]["single"].reverse(), "single[0]: steps out of order"),
    ("NY", _set("params.brackets.single.1.over", 9e9), "sort by over from highest to lowest"),
    ("GA", _set("params.rates.1.from_year", 2099), "sort by from_year from highest to lowest"),
    ("NY", _set("params.brackets.single.2.over", "80650"), "single[2].over: must be a non-neg"),
    ("NY", _set("params.brackets.single.8.over", "80650"), "single[8].over: must be a non-neg"),
    ("GA", _set("params.rates.1.from_year", "2020"), "rates[1].from_year: must be an integer"),
    ("NY", _set("params.brackets.single.0.over", "5000000"), "over: must be a non-negative"),
    ("NY", _set("params.brackets.single.0.rate", 1.5), "rate: must be a float rate"),
    ("NY", _set("params.brackets.single.0.rate", 1), "rate: must be a float rate"),
    ("VA", _set("params.brackets.mfj.0.base", "720"), "base: must be a non-negative"),
    # per-year steps
    ("GA", _set("params.rates.0.from_year", "2026"), "from_year: must be an integer"),
    ("GA", _set("params.rates.0.rate", -0.1), "rate: must be a float rate"),
    ("NC", _set("params.rates.0.rate_desc", ""), "rate_desc: must be a non-empty string"),
    ("GA", _set("params.rates.0.law", ""), "rates[0].law: must be a non-empty string"),
    ("GA", _drop("params.rates.1.law"), "rates[1]: fields must be exactly"),
    ("CO", _drop("params.rates.0.rate_desc"), "rates[0]: fields must be exactly"),
    ("GA", _set("params.rates.2.from_year", 2024), "last step's from_year must be null"),
    # georgia retirement exclusion
    ("GA", _set("params.retirement_exclusion", {}), "must be a non-empty list"),
    ("GA", _set("params.retirement_exclusion.0", 65), "retirement_exclusion[0]: must be an obj"),
    ("GA", _drop("params.retirement_exclusion.0.amount"), "fields must be exactly"),
    ("GA", _set("params.retirement_exclusion.0.min_age", 65.0), "min_age: must be an integer"),
    ("GA", _set("params.retirement_exclusion.0.amount", 1), "amount: must be a non-negative"),
    ("GA", _set("params.retirement_exclusion.0.min_age", 60), "min_age must decrease"),
    ("GA", _set("params.standard_deduction.mfj", None), "must be a non-negative float"),
    # georgia per-year keys (HB 463 of 2026)
    ("GA", _set("params.standard_deduction_2026.mfj", None), "must be a non-negative float"),
    ("GA", _set("params.retirement_exclusion_2027.0.min_age", 60), "min_age must decrease"),
    ("GA", _set("params.rates_2027", []), "unknown key 'rates_2027'"),
    (
        "GA",
        _set("params.standard_deduction_2025", {"single": 1.0, "mfj": 1.0}),
        "standard_deduction_2025 out of order; years ascend",
    ),
    # maryland deduction
    ("MD", _set("params.standard_deduction", 1.0), "standard_deduction: must be an object"),
    (
        "MD",
        _set("params.capital_gains_surtax_2025.through_year", 2024),
        "capital_gains_surtax_2025.through_year: must be >= 2025",
    ),
    ("MD", _drop("params.standard_deduction.minimum"), "fields must be exactly"),
    ("MD", _set("params.standard_deduction.percent_of_agi", 15.0), "must be a float rate"),
    ("MD", _set("params.standard_deduction.minimum.single", 1), "must be a non-negative"),
    ("MD", _set("params.standard_deduction.maximum.mfj", 1), "must be a non-negative"),
    # flat, surtax, capital gains
    ("IL", _set("params.rate", 4.95), "rate: must be a float rate"),
    ("PA", _set("params.rate", None), "rate: must be a float rate"),
    ("MA", _set("params.surtax", 0.04), "surtax: must be an object"),
    ("MA", _drop("params.surtax.rate"), "surtax: fields must be exactly"),
    ("MA", _set("params.surtax.over", 1000000), "surtax.over: must be a non-negative"),
    ("MA", _set("params.surtax.rate", 4.0), "surtax.rate: must be a float rate"),
    ("WA", _set("params.capital_gains_deduction", 262000), "must be a non-negative float"),
    ("WA", _set("params.capital_gains_deduction", float("inf")), "must be a non-negative"),
    # registry
    ("AL", _set("params.surprise", 1.0), "unknown keys ['surprise']"),
    ("AL", _drop("params.regime"), "missing keys ['regime']"),
    ("ND", _set("params.top_rate", 5), "top_rate: must be float"),
    ("ND", _set("params.top_rate", 5.0), "top_rate: must be a float rate"),
    ("AL", _set("params.deduction_single", -3000.0), "deduction_single: must be a non-negative"),
    ("AL", _set("params.regime", "progressive"), "regime: must be one of"),
    ("IA", _set("params.regime_2025", "linear"), "regime_2025: must be one of"),
    # A year-only rate without ``rate`` is allowed only while the regime is graduated.
    ("KY", _drop("params.rate"), "rate_2018 needs rate first"),
    ("AL", _set("params.day_threshold", 0), "must be a day count from 1 to 366"),
    ("AL", _set("params.day_threshold", 400), "must be a day count from 1 to 366"),
    ("AL", _set("params.requires_abode", 1), "requires_abode: must be bool"),
    ("AL", _set("params.rate_desc", 2.0), "rate_desc: must be str"),
    # registry: how a graduated table taxes income below its top bracket
    ("AR", _set("params.middle_rate_estimate", True), "unknown keys ['middle_rate_estimate']"),
    ("AR", _drop("params.brackets"), "a graduated table needs exactly one of"),
    ("ND", _set("params.brackets", _BRACKETS), "a graduated table needs exactly one of"),
    ("IN", _set("params.middle_rate", 0.02), "['middle_rate'] apply only to a graduated table"),
    ("AR", _set("params.brackets", []), "brackets: must be dict"),
    ("UT", _drop("params.credit_phaseout_rate"), "a credit needs all of"),
    # registry: later-year brackets, prose and credit amounts
    # 2019-2023 are allowed so a pre-2024 schedule can be stored on its own.
    # 2018 is still outside the registry year list.
    # 2018 is a real bracket year (Mississippi). 2017 is not.
    ("ID", _set("params.brackets_2017", _BRACKETS), "unknown keys ['brackets_2017']"),
    ("ID", _set("params.rate_desc_2031", "x"), "unknown keys ['rate_desc_2031']"),
    ("MS", _set("params.brackets_2031", _BRACKETS), "unknown keys ['brackets_2031']"),
    ("MS", _set("params.rate_desc_2028", None), "rate_desc_2028: must be str"),
    ("UT", _set("params.rate_2026", "x"), "rate_2026: must be float"),
    (
        "NE",
        _set("params.brackets_2027", {"single": []}),
        "brackets_2027: fields must be exactly ['single', 'mfj'], got ['single']",
    ),
    (
        "MS",
        lambda d: d["params"].update(brackets_2028=d["params"].pop("brackets_2028")),
        "brackets_YYYY keys must follow brackets, years ascending",
    ),
    ("UT", _set("params.credit_rate_2025", 0.06), "unknown keys ['credit_rate_2025']"),
    ("ID", _set("params.brackets_2025", []), "brackets_2025: must be dict"),
    ("ID", _set("params.rate_desc_2025", 5.3), "rate_desc_2025: must be str"),
    ("UT", _set("params.credit_base_mfj_2025", 31500), "credit_base_mfj_2025: must be float"),
    ("UT", _set("params.credit_phaseout_single_2025", -1.0), "must be a non-negative"),
    (
        "ID",
        _set("params.brackets_2025.single.0.rate", 5.3),
        "brackets_2025.single[0].rate: must be a float rate",
    ),
    (
        "ID",
        _set("params.brackets_2025.mfj", _STEPS[::-1]),
        "brackets_2025.mfj[0]: steps out of order",
    ),
    ("ID", _drop("params.brackets"), "a graduated table needs exactly one of"),
    ("UT", _set("params.brackets_2025", _BRACKETS), "brackets_2025 needs brackets first"),
    ("AL", _set("params.credit_base_single_2025", 1.0), "needs credit_base_single first"),
    (
        "ID",
        lambda d: d.update(params={"rate_desc_2025": "x", **d["params"]}),
        "rate_desc_YYYY keys must follow rate_desc, years ascending",
    ),
    (
        "NE",
        lambda d: d["params"].update(brackets_2024=d["params"].pop("brackets_2024")),
        "brackets_YYYY keys must follow brackets, years ascending",
    ),
    # later-year values of the non-registry models
    ("WA", _set("params.rate_2024", 0.07), "unknown key 'rate_2024'"),
    ("WA", _set("params.capital_gains_deduction_2024", -1.0), "must be a non-negative"),
    ("MA", _set("params.surtax_2024", {"over": 1.0}), "surtax_2024: fields must be exactly"),
    (
        "MA",
        _set("params.surtax_2022", {"over": 1.0, "rate": 0.04}),
        "surtax_2022 out of order; years ascend",
    ),
    ("CO", _set("params.rates_2024", []), "fields must be exactly"),
    ("CO", _set("params.deduction", "federal"), "deduction: must be an object"),
    (
        "CO",
        _set("params.deduction", "federal_standard_deduction_typo"),
        "deduction: must be an object",
    ),
    ("AZ", _set("params.deduction", "federal"), "deduction: must be an object"),
    ("DC", _set("params.deduction_single", "federal"), "deduction_single: must be float"),
    ("WA", _set("params.tier", {"over": 1.0, "rate": 0.029}), "unknown key 'tier'"),
    ("WA", _set("params.tier_2025", 0.029), "tier_2025: must be an object"),
    ("WA", _drop("params.tier_2025.over"), "tier_2025: fields must be exactly"),
    ("WA", _set("params.tier_2025.rate", 2.9), "tier_2025.rate: must be a float rate"),
    ("WA", _set("params.tier_2025.over", 1000000), "tier_2025.over: must be a non-negative"),
    (
        "WA",
        _set("params.tier_2024", {"over": 1.0, "rate": 0.029}),
        "tier_2024 out of order; years ascend",
    ),
    (
        "WA",
        _set("params.capital_gains_deduction_2021", 1.0),
        "capital_gains_deduction_2021 out of order; years ascend",
    ),
    ("OH", _set("params.brackets_2024", _BRACKETS_WITH_BASE), "brackets_2024 out of order"),
    ("OH", _set("params.exemption_2025", {}), "exemption_2025: fields must be exactly"),
    ("OH", _set("params.brackets_2026.single.0.base", 332), "base: must be a non-negative"),
    ("OH", _drop("params.brackets_2025.mfj.0.base"), "brackets_2025.mfj[0]: fields must be"),
    ("VA", _set("params.brackets_2025", _BRACKETS), "single[0]: fields must be exactly"),
    # 2018-2026 deduction years are valid (Kansas). 2017 is not.
    ("NE", _set("params.deduction_single_2017", 1.0), "unknown keys ['deduction_single_2017']"),
    ("KS", _ks_exclusion_out_of_order, "low_income_exclusion_YYYY keys must be years ascending"),
    ("KS", _set("params.low_income_exclusion_2018", []), "must be an object or null"),
    ("KS", _set("params.low_income_exclusion_2018", None), "must state the threshold"),
    ("KS", _set("params.low_income_exclusion_2018.single", 1), "must be a non-negative float"),
    (
        "KS",
        lambda d: d["params"].__setitem__(
            "low_income_exclusion_2017",
            d["params"]["low_income_exclusion_2018"],
        ),
        "unknown keys ['low_income_exclusion_2017']",
    ),
    ("UT", _set("params.credit_rate", 6.0), "credit_rate: must be a float rate"),
    ("UT", _set("params.credit_base_mfj", -1.0), "credit_base_mfj: must be a non-negative"),
    (
        "AR",
        _set("params.brackets", {"single": []}),
        "brackets: fields must be exactly",
    ),
    (
        "AR",
        _set("params.top_rate", 0.039),
        "['top_rate'] are unused next to brackets",
    ),
    (
        "AR",
        _set("params.brackets", _BRACKETS_WITH_BASE),
        "brackets.single[0]: fields must be exactly",
    ),
    (
        "AR",
        _set("params.brackets", _BRACKETS_UNORDERED),
        "brackets.single[0]: steps out of order",
    ),
    (
        "AR",
        _set("params.brackets", _BRACKETS_BAD_RATE),
        "brackets.mfj[0].rate: must be a float rate",
    ),
]


@pytest.mark.parametrize(("code", "change", "message"), CASES)
def test_malformed_table_is_rejected(
    rates_root: Path, code: str, change: Callable[[dict[str, Any]], Any], message: str
) -> None:
    _edit(rates_root, code, change)
    with pytest.raises(CatalogError, match=re.escape(message)):
        load_rate_tables(rates_root)


def test_missing_table_is_rejected(rates_root: Path) -> None:
    (rates_root / "rates" / "oh.json").unlink()
    with pytest.raises(CatalogError, match=r"rates/oh\.json: missing"):
        load_rate_tables(rates_root)


def test_stray_table_is_rejected(rates_root: Path) -> None:
    shutil.copy(rates_root / "rates" / "oh.json", rates_root / "rates" / "fl.json")
    with pytest.raises(CatalogError, match=r"files for no rate table: \['rates/fl\.json'\]"):
        load_rate_tables(rates_root)


def test_invalid_json_is_rejected(rates_root: Path) -> None:
    (rates_root / "rates" / "ga.json").write_text("{", encoding="utf-8")
    with pytest.raises(CatalogError, match=r"ga\.json: invalid JSON"):
        load_rate_tables(rates_root)


def test_a_registry_table_with_brackets_is_valid(rates_root: Path) -> None:
    _edit(rates_root, "AR", _set("params.brackets", _BRACKETS))
    assert load_rate_tables(rates_root)["AR"]["brackets"] == _BRACKETS


def test_marginal_tax_taxes_each_slice_at_its_rate() -> None:
    steps = [
        {"over": 10000.0, "rate": 0.06},
        {"over": 2000.0, "rate": 0.04},
        {"over": None, "rate": 0.02},
    ]
    assert compliance._marginal_tax(steps, 0.0) == 0.0
    assert compliance._marginal_tax(steps, 1500.0) == 30.0
    assert compliance._marginal_tax(steps, 2000.0) == 40.0
    assert compliance._marginal_tax(steps, 12000.0) == 40.0 + 320.0 + 120.0


def _registry_answer(code: str, tax_year: int = 2024) -> dict[str, Any]:
    result: dict[str, Any] = compliance.evaluate_state_residency(
        jurisdiction=code,
        days_in_state=250,
        maintains_permanent_abode=True,
        federal_agi=120000.0,
        filing_status="single",
        tax_year=tax_year,
    )
    return result


def test_no_table_uses_the_retired_middle_rate_estimate() -> None:
    estimated = [
        code for code, table in compliance.RATE_TABLES.items() if table.get("middle_rate_estimate")
    ]
    assert estimated == []
    for code in ("AR", "ND", "IN", "AK"):
        tax = _registry_answer(code)["tax_computation"]
        assert tax["middle_rate_is_estimate"] is False, code
    for code in ("ND", "IN", "AK"):
        tax = _registry_answer(code)["tax_computation"]
        assert "ESTIMATE" not in tax["rate_description"], code


# The tax at a bracket's lower edge as the state's own 2024 schedule prints it. Schedules that
# print whole dollars round or truncate, so those compare within a dollar.
OFFICIAL_2024_BASES = [
    ("DC", "single", 250000.0, 19650.0, 0.0),
    ("DC", "mfj", 1000000.0, 91525.0, 0.0),
    ("DE", "single", 25000.0, 1001.0, 0.0),
    ("DE", "mfj", 60000.0, 2943.5, 0.0),
    ("HI", "single", 200000.0, 16379.0, 1.0),
    ("HI", "mfj", 96000.0, 6427.0, 1.0),
    ("IA", "single", 31050.0, 1470.53, 0.0),
    ("IA", "mfj", 12420.0, 546.48, 0.0),
    ("KS", "single", 23000.0, 1196.0, 0.0),
    ("KS", "mfj", 46000.0, 2392.0, 0.0),
    ("ME", "single", 61600.0, 3911.0, 1.0),
    ("ME", "mfj", 52100.0, 3022.0, 1.0),
    ("MO", "single", 8911.0, 248.0, 1.0),
    ("MO", "mfj", 5092.0, 95.0, 1.0),
    ("NE", "single", 37670.0, 1495.77, 0.0),
    ("NE", "mfj", 75340.0, 2991.34, 0.0),
    ("NM", "single", 210000.0, 10010.5, 0.0),
    ("NM", "mfj", 315000.0, 15027.0, 0.0),
    ("OK", "single", 7200.0, 153.5, 0.0),
    ("OK", "mfj", 14400.0, 307.0, 0.0),
    ("OR", "single", 10750.0, 639.0, 1.0),
    ("OR", "mfj", 250000.0, 21274.0, 1.0),
    ("RI", "single", 176050.0, 7587.88, 0.0),
    ("RI", "mfj", 77450.0, 2904.38, 0.0),
    ("VT", "single", 242000.0, 15675.0, 1.0),
    ("VT", "mfj", 193300.0, 10159.0, 1.0),
    ("WI", "single", 28640.0, 1131.0, 1.0),
    ("WI", "mfj", 420420.0, 21767.0, 1.0),
    ("WV", "single", 40000.0, 1239.5, 0.0),
    ("WV", "mfj", 60000.0, 2183.5, 0.0),
    ("CA", "mfj", 125000.0, 4920.48, 0.0),
    ("CA", "single", 50000.0, 1577.56, 0.0),
    ("NJ", "single", 30000.0, 455.0, 0.0),
    ("NJ", "single", 100000.0, 4243.75, 0.0),
    ("NJ", "mfj", 100000.0, 2750.0, 0.0),
    ("NY", "single", 50000.0, 2585.0, 1.0),
    ("NY", "mfj", 100000.0, 5167.5, 1.0),
]


@pytest.mark.parametrize(("code", "status", "income", "printed", "slack"), OFFICIAL_2024_BASES)
def test_brackets_reproduce_the_printed_2024_schedule(
    code: str, status: str, income: float, printed: float, slack: float
) -> None:
    # NE holds the 2024 schedule as brackets_2024 (its unsuffixed brackets are 2023's).
    brackets = compliance._for_year(compliance.RATE_TABLES[code], "brackets", 2024)[status]
    assert abs(compliance._marginal_tax(brackets, income) - printed) <= slack + 0.005


def test_south_carolina_brackets_match_the_published_shortcut() -> None:
    # SC1040TT / SC4972 (2024): 3% of income less $104 in the middle band, 6.2% less $659 above.
    brackets = compliance.RATE_TABLES["SC"]["brackets"]["single"]
    for income, shortcut in (
        (10000.0, 0.03 * 10000.0 - 104.0),
        (100000.0, 0.062 * 100000.0 - 659.0),
    ):
        assert abs(compliance._marginal_tax(brackets, income) - shortcut) <= 1.0
    # S.C. Code Ann. § 12-6-510(C), tax years beginning after 2025: 1.99% up to
    # $30,000 and 5.21% of the amount minus $966 above it.
    brackets_2026 = compliance.RATE_TABLES["SC"]["brackets_2026"]["single"]
    assert compliance._marginal_tax(brackets_2026, 40000.0) == round(0.0521 * 40000.0 - 966.0, 2)


def test_idaho_brackets_match_the_2024_worksheet() -> None:
    # Form 40 instructions (2024): subtract $4,673 ($9,346 joint), multiply by 5.695%.
    for status, exempt in (("single", 4673.0), ("mfj", 9346.0)):
        brackets = compliance.RATE_TABLES["ID"]["brackets"][status]
        assert compliance._marginal_tax(brackets, exempt) == 0.0
        assert compliance._marginal_tax(brackets, 50000.0) == round((50000.0 - exempt) * 0.05695, 2)


def test_ohio_bases_match_the_2024_schedule() -> None:
    # IT 1040 instructions and R.C. 5747.02(A)(3)(a), 2024: $360.69 plus 2.75% over $26,050;
    # $2,394.32 plus 3.50% over $100,000.
    for status in ("single", "mfj"):
        brackets = compliance.RATE_TABLES["OH"]["brackets"][status]
        assert compliance._cumulative_tax(brackets, 26050.0) == 0.0
        assert compliance._cumulative_tax(brackets, 26050.01) == 360.69
        assert compliance._cumulative_tax(brackets, 100000.01) == 2394.32


# Flat rates and allowances as each state's 2024 return instructions print them.
OFFICIAL_2024_FIGURES = [
    ("UT", ("rate",), 0.0455),
    ("UT", ("credit_rate",), 0.06),
    ("UT", ("credit_base_single",), "federal_standard_deduction"),
    ("UT", ("credit_base_mfj",), "federal_standard_deduction"),
    ("UT", ("credit_phaseout_single",), 17652.0),
    ("UT", ("credit_phaseout_mfj",), 35304.0),
    ("UT", ("credit_phaseout_rate",), 0.013),
    ("MA", ("surtax_2024", "over"), 1053750.0),
    ("WA", ("capital_gains_deduction_2024",), 270000.0),
    ("KY", ("deduction_single_2024",), 3160.0),
    ("KY", ("deduction_mfj_2024",), 3160.0),
    ("KS", ("deduction_single_2024",), 3605.0),
    ("KS", ("deduction_mfj_2024",), 8240.0),
    ("KS", ("exemption_single_2024",), 9160.0),
    ("KS", ("exemption_mfj_2024",), 18320.0),
    ("NE", ("deduction_single_2024",), 8350.0),
    ("NE", ("deduction_mfj_2024",), 16700.0),
    ("RI", ("deduction_single",), 10550.0),
    ("RI", ("deduction_mfj",), 21150.0),
]


@pytest.mark.parametrize(("code", "path", "printed"), OFFICIAL_2024_FIGURES)
def test_tables_hold_the_printed_2024_figures(
    code: str, path: tuple[str, ...], printed: float | str
) -> None:
    node: Any = compliance.RATE_TABLES[code]
    for key in path:
        node = node[key]
    assert node == printed


def test_georgia_rates_follow_hb_1015_and_hb_111() -> None:
    # HB 1015 (2024): 5.39% for 2024. HB 111 (2025): 5.19% for 2025.
    ga = compliance.RATE_TABLES["GA"]
    rates = ga["rates"]
    assert compliance._year_step(rates, 2024, ga)["rate"] == 0.0539
    assert compliance._year_step(rates, 2025, ga)["rate"] == 0.0519


def _resident_tax(code: str, tax_year: int, agi: float, status: str = "single") -> dict[str, Any]:
    result: dict[str, Any] = compliance.evaluate_state_residency(
        jurisdiction=code,
        days_in_state=300,
        is_domiciled=True,
        maintains_permanent_abode=True,
        federal_agi=agi,
        filing_status=status,
        tax_year=tax_year,
    )
    tax: dict[str, Any] = result["tax_computation"]
    return tax


def test_colorado_rate_follows_the_tax_year() -> None:
    # DOR income tax guide: 4.5% (2019), 4.55% (2020), 4.5% (2021), 4.4% (2022, 2023), 4.25%
    # (2024, SB 24-228), 4.4% (2025). The deduction is that year's federal standard deduction.
    co = compliance.RATE_TABLES["CO"]
    rates = co["rates"]
    for tax_year, rate in (
        (2019, 0.045),
        (2020, 0.0455),
        (2021, 0.045),
        (2022, 0.044),
        (2023, 0.044),
        (2024, 0.0425),
        (2025, 0.044),
    ):
        assert compliance._year_step(rates, tax_year, co)["rate"] == rate, tax_year
    assert compliance.RATE_TABLES["CO"]["deduction"] == "federal_standard_deduction"
    # 100,000 - 14,600 = 85,400 taxable (2024); 100,000 - 13,850 = 86,150 (2023);
    # 100,000 - 15,750 = 84,250 (2025).
    assert _resident_tax("CO", 2024, 100000.0)["estimated_state_tax"] == 3629.50
    for tax_year, tax in ((2023, 3790.60), (2025, 3707.00)):
        answer = _resident_tax("CO", tax_year, 100000.0)
        assert answer["estimated_state_tax"] == tax, tax_year
        assert answer["rate_description"] == "Flat 4.40% rate (Proposition 121)", tax_year
    assert _resident_tax("CO", 2024, 1.0)["rate_description"] == (
        "Flat 4.25% rate (2024 TABOR reduction, SB 24-228)"
    )


def _georgia_answers(tax_year: int) -> tuple[str, str]:
    """GA's rate prose from both tools: the state tool's description and the GA authority."""
    state = _resident_tax("GA", tax_year, 100000.0)["rate_description"]
    ga = compliance.evaluate_georgia_residency(
        days_present_ga=300, federal_agi=100000.0, tax_year=tax_year
    )
    return state, ga["tax_computation"]["statutory_rate_authority"]


def test_georgia_prose_cites_the_law_that_set_the_years_rate() -> None:
    # HB 1015 (2024) sets 5.39% for 2024, HB 111 (2025) 5.19% for 2025, HB 463 (2026) 4.99%
    # from 2026, each as signed (gov.georgia.gov).
    state_note = compliance.DEPENDENT_EXEMPTION_NOTE
    ga_note = compliance.GA_TOOL_DEPENDENT_NOTE
    for tax_year, rate, law in (
        (2024, "5.39%", "HB 1015 of 2024"),
        (2025, "5.19%", "HB 111 of 2025"),
        (2026, "4.99%", "HB 463 of 2026"),
    ):
        state, authority = _georgia_answers(tax_year)
        assert state == f"Flat {rate} rate ({law}){state_note}", tax_year
        assert authority == f"O.C.G.A. § 48-7-20 (flat tax, {law}){ga_note}", tax_year
    # From 2027 the deduction and rate depend on HB 463's revenue tests, so both are labeled.
    rev = compliance._ga_revenue_conditional_note(compliance.RATE_TABLES["GA"])
    for tax_year in (2027, 2028, 2030):
        state, authority = _georgia_answers(tax_year)
        assert state == f"Flat 4.99% rate (HB 463 of 2026){rev}{state_note}", tax_year
        assert authority == f"O.C.G.A. § 48-7-20 (flat tax, HB 463 of 2026){rev}{ga_note}", tax_year


def test_georgia_years_before_the_flat_rate_are_labeled_estimates() -> None:
    # Years before 2018 still reuse the 2024 flat rate labeled as an estimate.
    for tax_year in (2017,):
        state, authority = _georgia_answers(tax_year)
        assert "[ESTIMATE: " in state and "[ESTIMATE: " in authority, tax_year
        assert compliance.GA_PRE_FLAT_ESTIMATE_NOTE in state, tax_year
        assert authority.endswith(
            compliance.GA_PRE_FLAT_ESTIMATE_NOTE + compliance.GA_TOOL_DEPENDENT_NOTE
        ), tax_year
        assert state.endswith(
            compliance.GA_PRE_FLAT_ESTIMATE_NOTE + compliance.DEPENDENT_EXEMPTION_NOTE
        ), tax_year
    # 2018 to 2023 use the graduated schedule; the estimate note is gone.
    for tax_year in (2018, 2019, 2020, 2021, 2022, 2023):
        state, authority = _georgia_answers(tax_year)
        assert compliance.GA_PRE_FLAT_ESTIMATE_NOTE not in state, tax_year
        assert compliance.GA_PRE_FLAT_ESTIMATE_NOTE not in authority, tax_year
        assert "Graduated brackets:" in state, tax_year
        assert compliance.DEPENDENT_EXEMPTION_NOTE in state, tax_year
        assert compliance.GA_TOOL_DEPENDENT_NOTE in authority, tax_year
    for tax_year in (2024, 2025, 2026):
        texts = _georgia_answers(tax_year)
        assert not any("[ESTIMATE:" in text for text in texts), tax_year
    note = compliance._ga_revenue_conditional_note(compliance.RATE_TABLES["GA"])
    for tax_year in (2027, 2028, 2030):
        for text in _georgia_answers(tax_year):
            assert note in text, tax_year
            assert compliance.GA_PRE_FLAT_ESTIMATE_NOTE not in text, tax_year


# HB 463 of 2026 (signed act, gov.georgia.gov): O.C.G.A. § 48-7-27(a)(1)(B) is $15,000
# single and $30,000 joint for taxable years beginning on or after January 1, 2026 (§ 5-1),
# and the new (a)(5)(A)(xiv) raises the 65-and-older retirement exclusion to $70,000 from
# 2027, with $35,000 kept for ages 62 to 64. 2024 and 2025 are the IT-511 figures.
# Each pin is (deduction or exclusion, taxable income, tax) for 2024, 2025, 2026, 2027,
# 2028 and 2030.
GA_YEARS = (2024, 2025, 2026, 2027, 2028, 2030)
GA_PINS: list[tuple[str, dict[str, Any], str, tuple[tuple[float, float, float], ...]]] = [
    (
        "single, age 40, AGI 62,000",
        {"federal_agi": 62000.0},
        "standard_deduction",
        (
            (12000.0, 50000.0, 2695.00),
            (12000.0, 50000.0, 2595.00),
            (15000.0, 47000.0, 2345.30),
            (15000.0, 47000.0, 2345.30),
            (15000.0, 47000.0, 2345.30),
            (15000.0, 47000.0, 2345.30),
        ),
    ),
    (
        "mfj, age 40, AGI 124,000",
        {"federal_agi": 124000.0, "filing_status": "mfj"},
        "standard_deduction",
        (
            (24000.0, 100000.0, 5390.00),
            (24000.0, 100000.0, 5190.00),
            (30000.0, 94000.0, 4690.60),
            (30000.0, 94000.0, 4690.60),
            (30000.0, 94000.0, 4690.60),
            (30000.0, 94000.0, 4690.60),
        ),
    ),
    (
        "single, age 66, AGI 100,000, retirement 80,000",
        {"federal_agi": 100000.0, "age": 66, "retirement_income": 80000.0},
        "retirement_exclusion_applied",
        (
            (65000.0, 23000.0, 1239.70),
            (65000.0, 23000.0, 1193.70),
            (65000.0, 20000.0, 998.00),
            (70000.0, 15000.0, 748.50),
            (70000.0, 15000.0, 748.50),
            (70000.0, 15000.0, 748.50),
        ),
    ),
    (
        "mfj, age 63, AGI 100,000, retirement 50,000",
        {"federal_agi": 100000.0, "filing_status": "mfj", "age": 63, "retirement_income": 50000.0},
        "retirement_exclusion_applied",
        (
            (35000.0, 41000.0, 2209.90),
            (35000.0, 41000.0, 2127.90),
            (35000.0, 35000.0, 1746.50),
            (35000.0, 35000.0, 1746.50),
            (35000.0, 35000.0, 1746.50),
            (35000.0, 35000.0, 1746.50),
        ),
    ),
]


def _georgia_tax(tool: str, tax_year: int, **args: Any) -> dict[str, Any]:
    """A Georgia resident's tax computation from either tool, under common key names."""
    if tool == "georgia":
        out = compliance.evaluate_georgia_residency(
            days_present_ga=300, is_domiciled_in_ga=True, tax_year=tax_year, **args
        )["tax_computation"]
        return {
            "standard_deduction": out["standard_deduction"],
            "retirement_exclusion_applied": out["retirement_exclusion_applied"],
            "taxable": out["georgia_taxable_net_income"],
            "tax": out["estimated_georgia_tax"],
            "rate": out["applicable_rate"],
            "prose": out["statutory_rate_authority"],
        }
    out = compliance.evaluate_state_residency(
        jurisdiction="GA", days_in_state=300, is_domiciled=True, tax_year=tax_year, **args
    )["tax_computation"]
    return {
        "taxable": out["taxable_net_income"],
        "tax": out["estimated_state_tax"],
        "prose": out["rate_description"],
    }


@pytest.mark.parametrize("tool", ["georgia", "state"])
@pytest.mark.parametrize(("case", "args", "field", "pins"), GA_PINS, ids=[p[0] for p in GA_PINS])
def test_georgia_deduction_and_exclusion_follow_hb_463(
    tool: str,
    case: str,
    args: dict[str, Any],
    field: str,
    pins: tuple[tuple[float, float, float], ...],
) -> None:
    for tax_year, (amount, taxable, tax) in zip(GA_YEARS, pins, strict=True):
        answer = _georgia_tax(tool, tax_year, **args)
        if tool == "georgia":
            assert answer[field] == amount, (case, tax_year)
        assert answer["taxable"] == taxable, (case, tax_year)
        assert answer["tax"] == tax, (case, tax_year)
        assert ("[ESTIMATE: " in answer["prose"]) is (tax_year >= 2027), (case, tax_year)


@pytest.mark.parametrize("tool", ["georgia", "state"])
def test_georgia_deduction_steps_at_the_2026_edge(tool: str) -> None:
    assert _georgia_tax(tool, 2026, federal_agi=15000.0)["taxable"] == 0.0
    assert _georgia_tax(tool, 2026, federal_agi=15000.0)["tax"] == 0.0
    # 15,000 - 12,000 = 3,000 taxable at 5.19% in 2025.
    assert _georgia_tax(tool, 2025, federal_agi=15000.0)["taxable"] == 3000.0
    assert _georgia_tax(tool, 2025, federal_agi=15000.0)["tax"] == 155.70


@pytest.mark.parametrize("tool", ["georgia", "state"])
def test_georgia_rate_stays_4_99_percent_from_2026(tool: str) -> None:
    # HB 463's 0.125-percent annual cuts from 2027 depend on its revenue tests, so no later
    # year is held; 4.99% is carried, as before this change.
    # The state tool reports no rate field, so its rate is read from the prose and the tax.
    for tax_year in range(2026, 2036):
        answer = _georgia_tax(tool, tax_year, federal_agi=62000.0)
        if tool == "georgia":
            assert answer["rate"] == 0.0499, tax_year
        else:
            assert answer["prose"].startswith("Flat 4.99% rate (HB 463 of 2026)"), tax_year
        assert answer["tax"] == round(answer["taxable"] * 0.0499, 2) == 2345.30, tax_year


def test_georgia_revenue_conditional_note_text() -> None:
    note = compliance._ga_revenue_conditional_note(compliance.RATE_TABLES["GA"])
    assert note == (
        " [ESTIMATE: from tax year 2027, HB 463 of 2026 raises Georgia's standard deduction "
        "and lowers its rate only in years its revenue tests are met (O.C.G.A. §§ 48-7-20(a.1), "
        "48-7-27(a)(1.1)), so the 2026 figures ($15,000 single, $30,000 joint, 4.99%) are used]"
    )
    # § 48-7-20(a.1) has no paragraphs since HB 463, and the act is "HB 463 of 2026".
    assert "(a.1)(" not in note
    assert "HB 463 (2026)" not in note
    assert compliance._ga_estimate_note(2027) == note
    assert compliance._ga_estimate_note(2026) == ""


def test_georgia_last_fixed_year_matches_the_table() -> None:
    # A later fixed deduction key or rate step must move GA_LAST_FIXED_YEAR with it.
    ga = compliance.RATE_TABLES["GA"]
    deduction_years = [int(k[-4:]) for k in ga if k.startswith("standard_deduction_")]
    assert compliance.GA_LAST_FIXED_YEAR == max(deduction_years) == 2026
    rate_years = [s["from_year"] for s in ga["rates"] if s["from_year"] is not None]
    assert compliance.GA_LAST_FIXED_YEAR == max(rate_years)


def test_mississippi_taxes_only_income_over_the_10000_band() -> None:
    # Form 80-100 instructions (2024): "taxable income in excess of $10,000" at 4.7% for 2024.
    # A joint return puts all income in Column A of the Tax Computation Schedule, so it has one
    # $10,000 band (Filing Status for Married Persons, item 1; Line 17). A combined return with
    # both spouses' columns positive applies the schedule to each column when spouse_agi is
    # passed (combined path). Personal exemption $6,000 / $12,000 is
    # subtracted after the standard deduction.
    for status, deduction, exemption in (
        ("single", 2300.0, 6000.0),
        ("married_joint", 4600.0, 12000.0),
    ):
        floor = deduction + exemption + 10000.0
        assert _resident_tax("MS", 2024, floor, status)["estimated_state_tax"] == 0.0
        tax = _resident_tax("MS", 2024, floor + 40000.0, status)
        assert tax["estimated_state_tax"] == round(40000.0 * 0.047, 2), status
        assert tax["middle_rate_is_estimate"] is False
        assert (
            "Dependent exemptions are included when dependents is passed" in tax["rate_description"]
        )
        assert "combined returns" in tax["rate_description"]


def test_utah_takes_the_taxpayer_tax_credit_off_the_tax() -> None:
    # TC-40 instructions (2024), lines 9-22: 4.55% of Utah taxable income, less the taxpayer
    # tax credit of 6% of the federal standard deduction (lines 15-16), reduced by 1.3% of
    # income over $17,652 single / $35,304 joint (lines 17-20), never below zero.
    def tax(agi: float, status: str) -> float:
        return _resident_tax("UT", 2024, agi, status)["estimated_state_tax"]

    assert tax(10000.0, "single") == 0.0
    assert tax(17652.0, "single") == 0.0  # 803.17 tax, 876 credit
    assert tax(30000.0, "single") == round(1365.0 - (876.0 - 0.013 * 12348.0), 2)
    assert tax(60000.0, "married_joint") == round(2730.0 - (1752.0 - 0.013 * 24696.0), 2)
    # The credit is gone once the phase-out passes it: 876 / 0.013 = 67,385 over the base.
    assert tax(200000.0, "single") == 9100.0
    table = compliance.RATE_TABLES["UT"]
    assert "deduction_single" not in table and "deduction_mfj" not in table


def test_kentucky_allows_one_standard_deduction_per_joint_return() -> None:
    # Form 740 packet: $2,530 (2018), $2,590 (2019), $2,650 (2020), $2,690 (2021),
    # $2,770 (2022), $2,980 (2023). 2024 e-file handbook: increased from $2,980 to $3,160.
    # $3,270 for 2025; $3,360 for 2026.
    # The rate is 5% for 2018-2022, 4.5% for 2023, 4% for 2024-2025, and 3.5% for 2026.
    for year, deduction, tax_on_10000 in (
        (2018, 2530.0, 500.0),
        (2019, 2590.0, 500.0),
        (2020, 2650.0, 500.0),
        (2021, 2690.0, 500.0),
        (2022, 2770.0, 500.0),
        (2023, 2980.0, 450.0),
        (2024, 3160.0, 400.0),
        (2025, 3270.0, 400.0),
        (2026, 3360.0, 350.0),
    ):
        for status in ("single", "married_joint"):
            assert _resident_tax("KY", year, deduction, status)["estimated_state_tax"] == 0.0
            tax = _resident_tax("KY", year, deduction + 10000.0, status)["estimated_state_tax"]
            assert tax == tax_on_10000, (year, status)
    # KRS 141.020: 5% for 2018-2022, 4.5% for 2023, 4% for 2024-2025, 3.5% from 2026.
    # Years before 2018 still use the 2024 deduction. 2019-2021 have their own amounts.
    assert "Flat 5.0% rate" in _resident_tax("KY", 2018, 1.0)["rate_description"]
    assert "4.5% rate" in _resident_tax("KY", 2023, 1.0)["rate_description"]
    assert "[ESTIMATE:" not in _resident_tax("KY", 2018, 1.0)["rate_description"]
    assert "[ESTIMATE:" not in _resident_tax("KY", 2024, 1.0)["rate_description"]
    assert "2024 flat rate is used" in _resident_tax("KY", 2017, 1.0)["rate_description"]
    assert "the 2024 amount is used" in _resident_tax("KY", 2017, 1.0)["rate_description"]
    for year in (2019, 2020, 2021):
        desc = _resident_tax("KY", year, 1.0)["rate_description"]
        assert "the 2018 amount" not in desc, year
        assert "[ESTIMATE:" not in desc, year
        assert "the 2024 amount is used" not in desc, year
    for year in (2022, 2023):
        assert "the 2024 amount is used" not in _resident_tax("KY", year, 1.0)["rate_description"]


def test_arkansas_standard_deduction_by_year() -> None:
    # What's New: 2023 deduction $2,340 / $4,680. 2024 AR1000F instructions: $2,410 / $4,820.
    # 2025 AR1000F instructions: $2,470 / $4,940. 2026 AR1000ES estimated-tax worksheet:
    # $2,470 per taxpayer ($4,940 joint), not the final instructions. 2027 uses that amount.
    # 2023 brackets are partial in the DFA file, so that tax call refuses.
    # 2026 withholding formula prints 0/2/3/3.4/3.70% on the $5,599/$11,199/$15,999/$26,399
    # edges. 2027 carries that schedule; there is no 2027 source.
    ar = compliance.RATE_TABLES["AR"]
    assert compliance._for_year(ar, "deduction_single", 2023) == 2340.0
    assert compliance._for_year(ar, "deduction_mfj", 2023) == 4680.0
    assert compliance._for_year(ar, "deduction_single", 2026) == 2470.0
    with pytest.raises(SafetyViolationError, match="tax year 2023"):
        _resident_tax("AR", 2023, 1.0)
    assert compliance._for_year(ar, "brackets", 2026)["single"][0]["rate"] == 0.037
    assert compliance._for_year(ar, "brackets", 2026)["single"][0]["over"] == 26399.0
    assert compliance._for_year(ar, "brackets", 2027)["single"][0]["rate"] == 0.037
    assert _resident_tax("AR", 2026, 2470.0)["estimated_state_tax"] == 0.0
    for year, single, joint in (
        (2024, 2410.0, 4820.0),
        (2025, 2470.0, 4940.0),
        (2027, 2470.0, 4940.0),
    ):
        assert _resident_tax("AR", year, single, "single")["estimated_state_tax"] == 0.0
        assert _resident_tax("AR", year, joint, "married_joint")["estimated_state_tax"] == 0.0
        assert _resident_tax("AR", year, single + 1000.0, "single")["taxable_net_income"] == 1000.0
        assert (
            _resident_tax("AR", year, joint + 1000.0, "married_joint")["taxable_net_income"]
            == 1000.0
        )
    # 2025 brackets: 0% through $5,599, then 2%. Income $1,000 above that band is taxed.
    for year in (2025, 2027):
        tax = _resident_tax("AR", year, 2470.0 + 5599.0 + 1000.0, "single")
        assert tax["estimated_state_tax"] == 20.0, year
        assert "the 2024 amount is used" not in tax["rate_description"]
    desc_2027 = _resident_tax("AR", 2027, 1.0)["rate_description"]
    assert "AR1000ES" in desc_2027
    assert "estimated-tax worksheet" in desc_2027
    assert "not the final instructions" in desc_2027
    assert "2027 and later use the 2026 amount" in desc_2027
    for year in (2024, 2025):
        assert "the 2024 amount is used" not in _resident_tax("AR", year, 1.0)["rate_description"]


def test_rhode_island_2025_standard_deduction() -> None:
    # 2025 Tax Rate and Worksheets, Standard Deduction Worksheet: $10,900 single, $21,800 joint.
    # The 2024 figures (10,550 / 21,150) stay for 2024 and earlier.
    for status, deduction in (("single", 10900.0), ("married_joint", 21800.0)):
        assert _resident_tax("RI", 2025, deduction, status)["estimated_state_tax"] == 0.0
        assert _resident_tax("RI", 2025, deduction + 1000.0, status)["estimated_state_tax"] == 37.5
    assert _resident_tax("RI", 2024, 10550.0 + 1000.0, "single")["estimated_state_tax"] == 37.5


def test_2023_keeps_the_2023_figures() -> None:
    # NE: 2023 Tax Calculation Schedule and the DOR rate chronology, 7,900 / 15,800 for 2023
    # (8,350 / 16,700 for 2024). WA: DOR "Do you owe capital gains tax", $262,000 for 2023
    # ($270,000 for 2024). MA: DOR 4% surtax page, $1,000,000 for 2023 ($1,053,750 for 2024).
    for year, single, joint in ((2023, 7900.0, 15800.0), (2024, 8350.0, 16700.0)):
        assert _resident_tax("NE", year, single, "single")["estimated_state_tax"] == 0.0
        assert _resident_tax("NE", year, single + 1000.0, "single")["estimated_state_tax"] == 24.6
        assert _resident_tax("NE", year, joint, "married_joint")["estimated_state_tax"] == 0.0
    for year, deduction in ((2023, 262000.0), (2024, 270000.0)):
        result = compliance.evaluate_state_residency(
            jurisdiction="WA",
            days_in_state=300,
            is_domiciled=True,
            capital_gains=deduction + 10000.0,
            tax_year=year,
        )["tax_computation"]
        assert result["estimated_state_tax"] == 700.0, year
        assert f"${deduction:,.0f}" in result["rate_description"], year
    for year, threshold in ((2023, 1000000.0), (2024, 1053750.0)):
        agi = 4400.0 + threshold + 10000.0
        tax = _resident_tax("MA", year, agi)
        assert tax["estimated_state_tax"] == round((threshold + 10000.0) * 0.05 + 400.0, 2)
        assert f"${threshold:,.0f}" in tax["rate_description"], year
    # NE 2023 Tax Calculation Schedule: 2.46% to $3,700, 3.51% to $22,170, 5.01% to $35,730,
    # 6.64% above (joint 7,390 / 44,350 / 71,460). The 2024 schedule is brackets_2024.
    ne = compliance.RATE_TABLES["NE"]
    assert ne["brackets"]["single"] == [
        {"over": 35730.0, "rate": 0.0664},
        {"over": 22170.0, "rate": 0.0501},
        {"over": 3700.0, "rate": 0.0351},
        {"over": None, "rate": 0.0246},
    ]
    assert [step["over"] for step in ne["brackets"]["mfj"]] == [71460.0, 44350.0, 7390.0, None]
    assert _resident_tax("NE", 2023, 7900.0 + 50000.0)["estimated_state_tax"] == 2366.20
    joint = _resident_tax("NE", 2023, 15800.0 + 100000.0, "married_joint")
    assert joint["estimated_state_tax"] == 4732.36
    assert joint["rate_description"] == "Graduated top rate 6.64% (Convenience Rule State)"


def test_colorado_years_off_the_held_figures_are_labeled_estimates() -> None:
    # The table holds Colorado's rate for 2019-2025 and the federal standard deduction for
    # 2019-2026. A later year's rate isn't published (it may be cut under C.R.S. 39-22-627),
    # and a year outside the federal table uses its nearest year, so those are labeled.
    def label(tax_year: int) -> str:
        return str(_resident_tax("CO", tax_year, 100000.0)["rate_description"])

    prop_121 = "Flat 4.40% rate (Proposition 121)"
    deduction = "tax year {}'s federal figure is not in this table, so the {} figure is used"
    early = (
        "this table holds Colorado's rate from tax year 2019; an earlier year's rate is not "
        "in it, so the 4.40% rate is used"
    )
    late = (
        "Colorado's tax year {} rate is not published; it may be reduced under C.R.S. "
        "39-22-627 (TABOR), so the 4.40% rate is used"
    )
    for tax_year in (2015, 2018):
        expected = f"{prop_121} [ESTIMATE: {deduction.format(tax_year, 2019)}; {early}]"
        assert label(tax_year) == expected, tax_year
    assert label(2019) == "Flat 4.50% rate (tax year 2019)"
    assert label(2020) == "Flat 4.55% rate (tax year 2020)"
    assert label(2021) == "Flat 4.50% rate (tax year 2021)"
    for tax_year in (2022, 2023, 2025):
        assert label(tax_year) == prop_121, tax_year
    assert label(2024) == "Flat 4.25% rate (2024 TABOR reduction, SB 24-228)"
    assert label(2026) == f"{prop_121} [ESTIMATE: {late.format(2026)}]"
    # 2027 is in the federal table (Rev. Proc. 2026-35). 2030 still clamps, now to 2027,
    # and the federal-figure sentence is the one every federal-figure state uses.
    assert label(2027) == f"{prop_121} [ESTIMATE: {late.format(2027)}]"
    assert label(2030) == (
        f"{prop_121} [ESTIMATE: {late.format(2030)}] [ESTIMATE: {deduction.format(2030, 2027)}]"
    )
    assert compliance._co_estimate_note(2024, 0.0425) == ""


# Year pins. Every expected value is a literal worked from the official figure, never read
# from the tables, so a figure put under the wrong year fails here.


def _tax(code: str, tax_year: int, agi: float, status: str = "single") -> float:
    return float(_resident_tax(code, tax_year, agi, status)["estimated_state_tax"])


def _gains_tax(tax_year: int, gains: float) -> dict[str, Any]:
    result: dict[str, Any] = compliance.evaluate_state_residency(
        jurisdiction="WA",
        days_in_state=300,
        is_domiciled=True,
        maintains_permanent_abode=True,
        capital_gains=gains,
        tax_year=tax_year,
    )["tax_computation"]
    return result


def test_massachusetts_surtax_threshold_by_year() -> None:
    # DOR 4% surtax page: $1,000,000 (2023), $1,053,750 (2024), $1,083,150 (2025; also the
    # 2025 Form 1 instructions), $1,107,750 (2026). Taxable $1,500,000 after the $4,400.
    for tax_year, tax, threshold in (
        (2023, 95000.00, "$1,000,000"),
        (2024, 92850.00, "$1,053,750"),
        (2025, 91674.00, "$1,083,150"),
        (2026, 90690.00, "$1,107,750"),
        (2027, 90690.00, "$1,107,750"),
    ):
        answer = _resident_tax("MA", tax_year, 1504400.0)
        assert answer["estimated_state_tax"] == tax, tax_year
        assert answer["rate_description"].endswith(f"income over {threshold}"), tax_year
    # At the 2025 threshold: no surtax in 2025, $1,176.00 of surtax over the 2024 one.
    assert _tax("MA", 2024, 4400.0 + 1083150.0) == 55333.50
    assert _tax("MA", 2025, 4400.0 + 1083150.0) == 54157.50
    assert _tax("MA", 2025, 4400.0 + 1084150.0) == 54247.50


def test_washington_deduction_and_tier_by_year() -> None:
    # DOR "Do you owe": deduction $262,000 (2023), $270,000 (2024), $278,000 (2025). RCW
    # 82.87.040(1)(b): from 2025, an additional 2.9% on Washington capital gains over
    # $1,000,000 (gains after the deduction, RCW 82.87.020).
    for tax_year, on_500k, on_1_5m in (
        (2023, 16660.00, 86660.00),
        (2024, 16100.00, 86100.00),
        (2025, 15540.00, 91978.00),
        # 2026 deduction is $290,000. 500,000 - 290,000 = 210,000 * 7% = 14,700.
        # 1,500,000 - 290,000 = 1,210,000 * 7% + 210,000 * 2.9% = 90,790.
        (2026, 14700.00, 90790.00),
    ):
        assert _gains_tax(tax_year, 500000.0)["estimated_state_tax"] == on_500k, tax_year
        assert _gains_tax(tax_year, 1500000.0)["estimated_state_tax"] == on_1_5m, tax_year
    assert _gains_tax(2024, 1500000.0)["rate_description"] == (
        "No ordinary income tax; 7.00% excise tax on capital gains over the $270,000 deduction"
    )
    assert _gains_tax(2025, 1500000.0)["rate_description"] == (
        "No ordinary income tax; 7.00% excise tax on capital gains over the $278,000 "
        "deduction, plus 2.90% on Washington capital gains over $1,000,000"
    )
    # At the deduction plus $1,000,000, and $1,000 over it.
    assert _gains_tax(2024, 1270000.0)["estimated_state_tax"] == 70000.00
    assert _gains_tax(2024, 1271000.0)["estimated_state_tax"] == 70070.00
    assert _gains_tax(2025, 1278000.0)["estimated_state_tax"] == 70000.00
    assert _gains_tax(2025, 1279000.0)["estimated_state_tax"] == 70099.00


def test_utah_rate_and_credit_by_year() -> None:
    # TC-40: 4.55% (2024), 4.5% (2025); credit 6% of the federal standard deduction,
    # less 1.3% of income over the phase-out. From 2026 the credit base follows the
    # shared federal table ($16,100 / $32,200); phase-out amounts stay at 2025.
    ut_notes = (
        ". The credit base is the federal standard deduction, or federal itemized deductions"
        " when itemized_deductions is passed (pass them excluding state income tax, which"
        " Utah adds back; that add-back is not computed). The per-dependent exemption is"
        " added to that base when dependents is passed ($565 for 2018, $579 for 2019, $590"
        " for 2020, $1,750 for 2021, $1,802 for 2022, $1,941 for 2023, $2,046 for 2024,"
        " $2,111 for 2025; later years raise when dependents > 0 until sourced)."
    )
    for tax_year, pins in (
        (2024, (649.52, 2404.52, 1299.05, 4550.00)),
        (2025, (558.23, 2298.23, 1116.46, 4500.00)),
        (2026, (522.23, 2247.23, 1044.46, 4450.00)),
        # 2027+ credit base is Rev. Proc. 2026-35 ($16,600 / $33,200). The $500 / $1,000
        # increase lowers tax by 6% of that increase where the credit is not phased out.
        *((year, (492.23, 2217.23, 984.46, 4450.00)) for year in range(2027, 2036)),
    ):
        got = (
            _tax("UT", tax_year, 30000.0),
            _tax("UT", tax_year, 60000.0),
            _tax("UT", tax_year, 60000.0, "married_joint"),
            _tax("UT", tax_year, 100000.0),
        )
        assert got == pins, tax_year
    assert _resident_tax("UT", 2024, 1.0)["rate_description"] == (
        "Flat 4.55% rate (SB 69) less the taxpayer tax credit: 6% of that tax year's federal "
        "standard deduction, reduced by 1.3% of income over the 2024 phase-out of $17,652 "
        "($35,304 joint), used as an estimate for earlier years" + ut_notes
    )
    assert _resident_tax("UT", 2025, 1.0)["rate_description"] == (
        "Flat 4.50% rate (HB 106 of 2025) less the taxpayer tax credit: 6% of the $15,750 "
        "($31,500 joint) federal standard deduction, reduced by 1.3% of income over $18,213 "
        "($36,426 joint)" + ut_notes
    )
    assert _tax("UT", 2024, 40000.0) == 1234.52
    assert _tax("UT", 2025, 40000.0) == 1138.23
    assert _tax("UT", 2026, 40000.0) == 1097.23
    ut_2026 = (
        "Flat 4.45% rate (SB 60 of 2026) less the taxpayer tax credit: 6% of the $16,100 "
        "($32,200 joint) federal standard deduction, reduced by 1.3% of income over $18,213 "
        "($36,426 joint)" + ut_notes
    )
    for tax_year in (2026, 2027, 2030, 2035):
        assert _resident_tax("UT", tax_year, 1.0)["rate_description"] == (
            ut_2026 + _ut_note(tax_year) + compliance._federal_past_table_note(tax_year)
        ), tax_year


def test_utah_credit_base_is_the_federal_standard_deduction() -> None:
    # TC-40 line 12 takes the federal standard deduction from the federal return.
    ut = compliance.RATE_TABLES["UT"]
    federal = compliance.FEDERAL_STANDARD_DEDUCTION
    assert ut["credit_base_single"] == "federal_standard_deduction"
    assert ut["credit_base_mfj"] == "federal_standard_deduction"
    assert federal[2024]["single"] == 14600.0 and federal[2024]["mfj"] == 29200.0
    assert federal[2024]["hoh"] == 21900.0 and federal[2024]["mfs"] == 14600.0
    assert federal[2025]["single"] == 15750.0 and federal[2025]["mfj"] == 31500.0
    assert federal[2025]["hoh"] == 23625.0
    assert federal[2026]["single"] == 16100.0 and federal[2026]["mfj"] == 32200.0
    assert federal[2026]["hoh"] == 24150.0
    assert federal[2027]["single"] == 16600.0 and federal[2027]["mfj"] == 33200.0
    assert federal[2027]["hoh"] == 24925.0 and federal[2027]["mfs"] == 16600.0
    assert "credit_base_single_2025" not in ut


def test_surviving_spouse_federal_allowance_is_the_joint_amount() -> None:
    """IRC § 63(c)(2)(A) and Rev. Proc. 2026-35 § 3.15(1): the joint column.

    ``_filing_key`` stays single. A table that is not the federal allowance does too.
    """
    federal = {"deduction": "federal_standard_deduction"}
    own = {"deduction": {"single": 1.0, "mfj": 2.0}}
    aliases = (
        "qualifying widow",
        "qualifying surviving spouse",
        "surviving spouse",
        "qualifying_surviving_spouse",
    )
    assert compliance._filing_key("qualifying surviving spouse") == "single"
    for year in range(2019, 2028):
        joint = compliance.FEDERAL_STANDARD_DEDUCTION[year]["mfj"]
        single = compliance.FEDERAL_STANDARD_DEDUCTION[year]["single"]
        for alias in aliases:
            assert compliance._allowance(federal, False, year, alias) == joint, (year, alias)
        assert compliance._allowance(federal, False, year, "single") == single, year
        assert compliance._allowance(own, False, year, "qualifying surviving spouse") == 1.0
    assert compliance.FEDERAL_STANDARD_DEDUCTION[2027]["mfj"] == 33200.0
    assert compliance.FEDERAL_STANDARD_DEDUCTION[2026]["mfj"] == 32200.0
    assert compliance.FEDERAL_STANDARD_DEDUCTION[2027]["single"] == 16600.0
    # Colorado's only filing-status amount is that allowance, so the tax matches joint.
    assert _tax("CO", 2027, 100000.0, "qualifying surviving spouse") == _tax(
        "CO", 2027, 100000.0, "married filing jointly"
    )
    assert _tax("CO", 2027, 100000.0, "qualifying surviving spouse") != _tax("CO", 2027, 100000.0)


def test_utah_surviving_spouse_uses_the_joint_federal_credit_base() -> None:
    """Utah reads the federal allowance as its credit base. Rev. Proc. 2026-35 § 3.15(1).

    The allowance is the joint $33,200. Utah's own phase-out stays on the single key,
    because ``_filing_key`` is unchanged, so the tax is not the joint tax. The rate
    description is the table's label, not a rewritten filing status.
    """
    allowance = compliance._federal_or_amount(
        "federal_standard_deduction", False, 2027, "qualifying surviving spouse"
    )
    assert allowance == 33200.0
    single = _resident_tax("UT", 2027, 60000.0, "single")
    joint = _resident_tax("UT", 2027, 60000.0, "married filing jointly")
    widow = _resident_tax("UT", 2027, 60000.0, "qualifying surviving spouse")
    # 6% of the $16,600 gap between the single and joint federal allowances.
    assert round(single["estimated_state_tax"] - widow["estimated_state_tax"], 2) == 996.00
    assert widow["estimated_state_tax"] != joint["estimated_state_tax"]
    assert widow["rate_description"] == single["rate_description"] == joint["rate_description"]
    assert compliance._filing_key("qualifying surviving spouse") == "single"
    direct = compliance.evaluate_state_residency(
        jurisdiction="UT",
        days_in_state=300,
        is_domiciled=True,
        maintains_permanent_abode=True,
        federal_agi=60000.0,
        filing_status="qualifying surviving spouse",
        tax_year=2027,
    )
    assert direct["tax_computation"]["estimated_state_tax"] == widow["estimated_state_tax"]


def test_idaho_schedule_and_deduction_by_year() -> None:
    # 2024: 5.695% over $4,673 ($9,346 joint), deduction 14,600 / 29,200. 2025 (HB 40; Form
    # 40 instructions; HB 559 conformity): 5.3% over $4,811 ($9,622), deduction 15,750 / 31,500.
    # 2026 uses the shared federal standard deduction ($16,100 / $32,200).
    for tax_year, single, joint in (
        (2024, 4597.40, 3499.81),
        (2025, 4210.27, 3120.53),
        (2026, 4191.72, 3083.43),
    ):
        assert _tax("ID", tax_year, 100000.0) == single, tax_year
        assert _tax("ID", tax_year, 100000.0, "married_joint") == joint, tax_year
    # AGI 15,750 + 4,811: 2024 taxes 1,288 at 5.695%; 2025 taxes nothing, then 5.3%.
    assert _tax("ID", 2024, 20561.0) == 73.35
    assert _tax("ID", 2025, 20561.0) == 0.0
    assert _tax("ID", 2025, 21561.0) == 53.00
    assert _resident_tax("ID", 2024, 1.0)["rate_description"] == (
        "5.695% on taxable income over $4,673 ($9,346 joint)"
    )
    assert _resident_tax("ID", 2025, 1.0)["rate_description"] == (
        "5.3% on taxable income over $4,811 ($9,622 joint)"
    )


def test_idaho_brackets_match_the_2025_worksheet() -> None:
    # Form 40 instructions (2025): subtract $4,811 ($9,622 joint), multiply by 5.3%.
    for status, exempt in (("single", 4811.0), ("mfj", 9622.0)):
        brackets = compliance._for_year(compliance.RATE_TABLES["ID"], "brackets", 2025)[status]
        assert compliance._marginal_tax(brackets, exempt) == 0.0
        assert compliance._marginal_tax(brackets, 50000.0) == round((50000.0 - exempt) * 0.053, 2)


def test_mississippi_rate_by_year() -> None:
    # DOR: over $10,000 at 4.7% (2024) through 3% (2030). Exemption $6,000 / $12,000.
    for tax_year, single, joint, rate in (
        (2024, 3839.90, 3449.80, "4.70%"),
        (2025, 3594.80, 3229.60, "4.40%"),
        (2026, 3268.00, 2936.00, "4.00%"),
        (2027, 3063.75, 2752.50, "3.75%"),
        (2028, 2859.50, 2569.00, "3.50%"),
        (2029, 2655.25, 2385.50, "3.25%"),
        *((year, 2451.00, 2202.00, "3.00%") for year in range(2030, 2036)),
    ):
        answer = _resident_tax("MS", tax_year, 100000.0)
        assert answer["estimated_state_tax"] == single, tax_year
        assert _tax("MS", tax_year, 100000.0, "married_joint") == joint, tax_year
        assert f", {rate} above" in answer["rate_description"], tax_year
        assert "phasing" not in answer["rate_description"]
        assert ("[ESTIMATE:" in answer["rate_description"]) == (tax_year >= 2031), tax_year
        assert (
            "Dependent exemptions are included when dependents is passed"
            in answer["rate_description"]
        )
        assert "combined returns" in answer["rate_description"]
    for tax_year, over_band in (
        (2025, 44.00),
        (2026, 40.00),
        (2027, 37.50),
        (2028, 35.00),
        (2029, 32.50),
        (2030, 30.00),
        (2031, 30.00),
        (2035, 30.00),
    ):
        floor = 2300.0 + 6000.0 + 10000.0
        assert _tax("MS", tax_year, floor) == 0.0, tax_year
        assert _tax("MS", tax_year, floor + 1000.0) == over_band, tax_year


def test_ohio_schedule_by_year() -> None:
    # R.C. 5747.02(A)(3) brackets; personal exemption is MAGI-tiered per the 2024 IT 1040
    # booklet ($2,400 / $2,150 / $1,900). AGI arguments land in the matching tier.
    oh_notes = compliance.OH_MAGI_NOTE + compliance.DEPENDENT_EXEMPTION_NOTE
    # 2024 exemptions are the IT 1040 booklet's $2,400 / $2,150 / $1,900. The 2025
    # booklet states the same three amounts and $0 at MAGI of $750,000 or more. AGI is the
    # bracket edge plus that year's exemption.
    for tax_year, low, mid, high, pins in (
        (2024, 2400.0, 2150.0, 1900.0, (0.0, 1460.69, 4006.07)),
        # 2025 IT 1040 booklet: $2,400 / $2,150 / $1,900, and $0 at MAGI of $750,000 or more.
        # 2026+ carries that exemption; the 2026 IT 1040 booklet is not published.
        (2025, 2400.0, 2150.0, 1900.0, (0.0, 1442.00, 3833.38)),
        (2026, 2400.0, 2150.0, 1900.0, (0.0, 1432.00, 3632.00)),
        *((year, 2400.0, 2150.0, 1900.0, (0.0, 1432.00, 3632.00)) for year in range(2027, 2036)),
    ):
        got = (
            _tax("OH", tax_year, 26050.0 + low),
            _tax("OH", tax_year, 66050.0 + mid),
            _tax("OH", tax_year, 146050.0 + high),
        )
        assert got == pins, tax_year
    assert _resident_tax("OH", 2025, 1.0)["rate_description"] == (
        "Graduated brackets: 0.00% up to $26,050, 2.75% to $100,000, 3.125% over $100,000"
        + oh_notes
    )
    assert _resident_tax("OH", 2026, 1.0)["rate_description"] == (
        "Graduated brackets: 0.00% up to $26,050, 2.75% over $26,050" + oh_notes
    )
    for tax_year in (2027, 2028, 2030, 2035):
        assert _resident_tax("OH", tax_year, 1.0)["rate_description"] == (
            "Graduated brackets: 0.00% up to $26,050, 2.75% over $26,050"
            + _oh_note(tax_year)
            + oh_notes
        ), tax_year


def test_ohio_bases_match_the_2025_and_2026_schedules() -> None:
    oh = compliance.RATE_TABLES["OH"]
    for status in ("single", "mfj"):
        brackets = compliance._for_year(oh, "brackets", 2025)[status]
        assert compliance._cumulative_tax(brackets, 26050.0) == 0.0
        assert compliance._cumulative_tax(brackets, 26050.01) == 342.00
        assert compliance._cumulative_tax(brackets, 100000.01) == 2394.32
        brackets = compliance._for_year(oh, "brackets", 2026)[status]
        assert compliance._cumulative_tax(brackets, 26050.01) == 332.00
        assert compliance._cumulative_tax(brackets, 66050.0) == 1432.00


def test_rhode_island_brackets_and_deduction_by_year() -> None:
    # 2024: 77,450 / 176,050, deduction 10,550. 2025 worksheet: 79,900 / 181,650, deduction
    # 10,900. ADV 2025-22 (2026): 82,050 / 186,450, deduction 11,200 / 22,400.
    for tax_year, deduction, at_100k, at_200k in (
        (2024, 10550.0, 3975.50, 9022.48),
        (2025, 10900.0, 3951.00, 8928.54),
        (2026, 11200.0, 3929.50, 8847.52),
    ):
        assert _tax("RI", tax_year, deduction + 100000.0) == at_100k, tax_year
        assert _tax("RI", tax_year, deduction + 200000.0) == at_200k, tax_year
    for status, deduction in (("single", 11200.0), ("married_joint", 22400.0)):
        assert _tax("RI", 2026, deduction, status) == 0.0
        assert _tax("RI", 2026, deduction + 1000.0, status) == 37.50
    assert _tax("RI", 2025, 11200.0) == 11.25


def test_nebraska_brackets_and_deduction_by_year() -> None:
    # Tax Calculation Schedules 2023, 2024 and 2025; DOR rate chronology (Rev. 2-2026) for
    # 2026. Taxable 50,000 single and 100,000 joint after that year's deduction.
    for tax_year, deduction, joint_deduction, single, joint, top in (
        (2023, 7900.0, 15800.0, 2366.20, 4732.36, "6.64%"),
        (2024, 8350.0, 16700.0, 2215.84, 4431.48, "5.84%"),
        (2025, 8600.0, 17200.0, 2122.03, 4244.14, "5.20%"),
        (2026, 8850.0, 17700.0, 1974.13, 3948.26, "4.55%"),
        # § 77-2715.03(2)(b)-(c): rates three and four 3.99% from 2027; the indexed 2026
        # brackets and deduction are carried, labeled.
        *((year, 8850.0, 17700.0, 1832.79, 3665.63, "3.99%") for year in range(2027, 2036)),
    ):
        answer = _resident_tax("NE", tax_year, deduction + 50000.0)
        assert answer["estimated_state_tax"] == single, tax_year
        assert _tax("NE", tax_year, joint_deduction + 100000.0, "married_joint") == joint
        note = _ne_note(tax_year) if tax_year >= 2027 else ""
        assert answer["rate_description"] == (
            f"Graduated top rate {top} (Convenience Rule State){note}"
        ), tax_year
    # Taxable 191,150 single (AGI 200,000 less 8,850).
    assert _tax("NE", 2026, 200000.0) == 8396.46
    for tax_year in (2027, 2028, 2035):
        assert _tax("NE", tax_year, 200000.0) == 7464.67, tax_year
    # 2019 and 2022 bracket edges are not in the booklets, so those years refuse.
    # The standard deductions from the chronology are stored.
    ne = compliance.RATE_TABLES["NE"]
    assert compliance._for_year(ne, "deduction_single", 2019) == 6900.0
    assert compliance._for_year(ne, "deduction_single", 2022) == 7350.0
    for tax_year in (2019, 2022):
        with pytest.raises(SafetyViolationError, match=f"tax year {tax_year}"):
            _resident_tax("NE", tax_year, 1.0)


def test_colorado_deduction_follows_the_federal_figure() -> None:
    # Federal standard deduction (Rev. Procs. 2018-57 to 2025-32; P.L. 119-21 § 70102 for
    # 2025) times that year's Colorado rate, on AGI 100,000.
    for tax_year, single, joint in (
        (2019, 3951.00, 3402.00),
        (2020, 3985.80, 3421.60),
        (2021, 3935.25, 3370.50),
        (2022, 3830.20, 3260.40),
        (2023, 3790.60, 3181.20),
        (2024, 3629.50, 3009.00),
        (2025, 3707.00, 3014.00),
        (2026, 3691.60, 2983.20),
        # Rev. Proc. 2026-35: (100,000 - 16,600) * 4.40% = 3,669.60; joint 2,939.20.
        (2027, 3669.60, 2939.20),
    ):
        assert _tax("CO", tax_year, 100000.0) == single, tax_year
        assert _tax("CO", tax_year, 100000.0, "married_joint") == joint, tax_year
    # Before 2019, the 2019 deduction (12,200) and the 4.40% stand-in rate.
    assert _tax("CO", 2018, 12200.0) == 0.0
    assert _tax("CO", 2018, 13000.0) == 35.20


def _ms_note(tax_year: int) -> str:
    if tax_year <= 2030:
        return ""
    return (
        " [ESTIMATE: from tax year 2031 Mississippi's rate on taxable income over $10,000 "
        '"shall be reduced by" 0.2%, 0.25% or 0.3% in a year the Working Cash-Stabilization '
        "Reserve Fund is fully funded and revenue exceeds appropriations by the margins in "
        f"HB 1 of 2025, Section 2; no reduction has been determined for tax year {tax_year}, "
        "so the 3.00% rate is used]"
    )


def _ut_note(tax_year: int) -> str:
    return (
        f" [ESTIMATE: Utah's tax year {tax_year} taxpayer tax credit phase-out "
        "amounts are not in this table (Utah Code § 59-10-1018; the credit base is "
        "that year's federal standard deduction); the 2025 phase-out amounts are used]"
    )


def _ne_note(tax_year: int) -> str:
    return (
        f" [ESTIMATE: Nebraska's tax year {tax_year} brackets and standard deduction are "
        "indexed for inflation (Neb. Rev. Stat. §§ 77-2715.03(3), 77-2716.01(3)(b)) and not "
        "yet published; the 2026 amounts are used with the enacted 3.99% rate]"
    )


def _oh_note(tax_year: int) -> str:
    return (
        " [ESTIMATE: Ohio resumes indexing its income amounts and personal exemptions for tax "
        "year 2027 (R.C. 5747.02(A)(5), 5747.025(B)-(C); H.B. 96 of the 136th General "
        "Assembly, Section 757.120(A), suspended it for 2025 and 2026); the tax year "
        f"{tax_year} amounts are not published, so the 2026 amounts are used]"
    )


def test_outyear_estimate_notes_are_literal() -> None:
    # One label per state, from the year after its last enacted or published figures.
    for code, first, note in (
        ("MS", 2031, _ms_note),
        ("UT", 2026, _ut_note),
        ("NE", 2027, _ne_note),
        ("OH", 2027, _oh_note),
    ):
        got = compliance._outyear_estimate_note(code, first, compliance.RATE_TABLES[code])
        assert got == note(first), code
        desc = _resident_tax(code, first, 1.0)["rate_description"]
        # OH appends MAGI-tier and dependent-exemption notes after the out-year estimate.
        suffix = note(first) + (
            compliance.OH_MAGI_NOTE + compliance.DEPENDENT_EXEMPTION_NOTE if code == "OH" else ""
        )
        assert desc.endswith(suffix), code
        before = _resident_tax(code, first - 1, 1.0)["rate_description"]
        assert "[ESTIMATE:" not in before, code
    for tax_year in (2024, 2027, 2028, 2029, 2030):
        assert "[ESTIMATE:" not in _resident_tax("MS", tax_year, 1.0)["rate_description"]
    for tax_year in (2024, 2025, 2026):
        assert "[ESTIMATE:" not in _resident_tax("NE", tax_year, 1.0)["rate_description"]
        assert "[ESTIMATE:" not in _resident_tax("OH", tax_year, 1.0)["rate_description"]
    for tax_year in (2024, 2025):
        assert "[ESTIMATE:" not in _resident_tax("WI", tax_year, 1.0)["rate_description"]
    # 2023 brackets are not_recorded (the booklet does not print the full schedule).
    # A year before 2018 still uses the 2024 schedule and says so.
    with pytest.raises(SafetyViolationError, match="tax year 2023"):
        _resident_tax("OH", 2023, 1.0)
    assert "2024 amounts are used" in _resident_tax("OH", 2017, 1.0)["rate_description"]
    assert "the 2025 amounts are used" in _resident_tax("WI", 2026, 1.0)["rate_description"]
    wi = compliance.RATE_TABLES["WI"]
    assert wi["brackets_2025"]["single"][0] == {"over": 323290.0, "rate": 0.0765}
    assert wi["brackets_2025"]["mfj"][2] == {"over": 19580.0, "rate": 0.044}
    # 2025 Form 1 instructions, Standard Deduction Table: the maximum is $13,560
    # single and $25,110 joint. The table phases that amount down as income rises.
    assert wi["deduction_single_2025"] == 13560.0
    assert wi["deduction_mfj_2025"] == 25110.0
    assert compliance._for_year(wi, "deduction_single", 2024) == 13230.0
    assert compliance._for_year(wi, "deduction_single", 2025) == 13560.0
    ms, ut = _ms_note(2031), _ut_note(2026)
    ne, oh = _ne_note(2027), _oh_note(2027)
    assert "HB 1 of 2025, Section 2" in ms and "3.00%" in ms
    assert "percentage points" not in ms
    assert "27-7-5." not in ms
    assert "§ 59-10-1018" in ut
    assert "3.99%" in ne and "§§ 77-2715.03(3), 77-2716.01(3)(b)" in ne
    assert "Section 757.120(A)" in oh and "2025 and 2026" in oh
    assert "R.C. 5747.02(A)(5), 5747.025(B)-(C)" in oh
    # The label never reaches another registry state's prose.
    for code in ("ID", "AL", "LA", "WA"):
        assert compliance._outyear_estimate_note(code, 2035, compliance.RATE_TABLES[code]) == ""


def test_outyear_constants_match_the_tables() -> None:
    tables = compliance.RATE_TABLES

    def years(code: str, base: str) -> list[int]:
        return [
            int(k[len(base) + 1 :])
            for k in tables[code]
            if k.startswith(f"{base}_") and k[len(base) + 1 :].isdigit()
        ]

    assert compliance.MS_LAST_ENACTED_RATE_YEAR == max(years("MS", "brackets")) == 2030
    assert (
        compliance.UT_LAST_CREDIT_AMOUNT_YEAR == max(years("UT", "credit_phaseout_single")) == 2025
    )
    last_ne = compliance.NE_LAST_PUBLISHED_SCHEDULE_YEAR
    assert last_ne == max(years("NE", "deduction_single")) == 2026
    ne = tables["NE"]
    for status in ("single", "mfj"):
        held, carried = ne[f"brackets_{last_ne}"][status], ne[f"brackets_{last_ne + 1}"][status]
        assert [s["over"] for s in carried] == [s["over"] for s in held]
        assert [s["rate"] for s in carried[:2]] == [0.0399, 0.0399]
        assert [s["rate"] for s in carried[2:]] == [s["rate"] for s in held[2:]]
    assert compliance.OH_LAST_FIXED_SCHEDULE_YEAR == max(years("OH", "brackets")) == 2026


def test_batch4_nm_brackets_pin_hb6_and_hb252() -> None:
    # Unsuffixed brackets are the 2008–2020 schedule. brackets_2021 is HB 6.
    # brackets_2025 are HB 252 (2024 Regular Session).
    nm = compliance.RATE_TABLES["NM"]
    assert nm["brackets"]["single"][0]["rate"] == 0.049
    assert nm["brackets"]["single"][-1]["rate"] == 0.017
    assert nm["brackets_2021"]["single"][0]["rate"] == 0.059
    assert compliance._for_year(nm, "brackets", 2024) is nm["brackets_2021"]
    assert compliance._for_year(nm, "brackets", 2025)["single"][-1]["rate"] == 0.015
    assert compliance._marginal_tax(nm["brackets_2025"]["single"], 16500.0) == 434.50
    assert compliance._marginal_tax(nm["brackets"]["single"], 210000.0) == 10010.5


def test_batch4_georgia_2019_and_2022_schedules() -> None:
    # IT-511: graduated rates; std ded $4,600/$6,000 (2019-2021) then $5,400/$7,100 (2022-2023).
    ga = compliance.RATE_TABLES["GA"]
    ded_2019 = compliance._for_year(ga, "standard_deduction", 2019)
    ded_2022 = compliance._for_year(ga, "standard_deduction", 2022)
    ded_2023 = compliance._for_year(ga, "standard_deduction", 2023)
    assert ded_2019["single"] == 4600.0 and ded_2019["mfj"] == 6000.0
    assert ded_2022["single"] == 5400.0 and ded_2022["mfj"] == 7100.0
    assert ded_2023["single"] == 5400.0 and ded_2023["mfj"] == 7100.0
    assert ga["exemption"]["single"] == 2700.0 and ga["exemption"]["mfj"] == 7400.0
    tax_2019 = _resident_tax("GA", 2019, 20000.0)["estimated_state_tax"]
    assert tax_2019 == compliance._marginal_tax(
        compliance._for_year(ga, "brackets", 2019)["single"], 20000.0 - 4600.0 - 2700.0
    )
    tax_2018 = _resident_tax("GA", 2018, 20000.0)["estimated_state_tax"]
    assert tax_2018 == compliance._marginal_tax(ga["brackets"]["single"], 20000.0 - 4600.0 - 2700.0)
    assert ga["brackets"]["single"][0]["rate"] == 0.06
    assert compliance._for_year(ga, "brackets", 2019)["single"][0]["rate"] == 0.0575
    tax_2022 = _resident_tax("GA", 2022, 20000.0)["estimated_state_tax"]
    assert tax_2022 == compliance._marginal_tax(
        compliance._for_year(ga, "brackets", 2022)["single"], 20000.0 - 5400.0 - 2700.0
    )
    assert (
        compliance.GA_PRE_FLAT_ESTIMATE_NOTE
        not in _resident_tax("GA", 2019, 1.0)["rate_description"]
    )
    assert (
        compliance.GA_PRE_FLAT_ESTIMATE_NOTE
        not in _resident_tax("GA", 2023, 1.0)["rate_description"]
    )
    assert _resident_tax("GA", 2024, 62000.0)["estimated_state_tax"] == 2695.00


def test_batch4_ks_ms_oh_exemptions_from_cited_sources() -> None:
    # K-40 instructions: 2018 standard deduction $3,000 / $7,500 and a $2,250
    # exemption ($2,250 single, $4,500 joint). 2024 is $3,605 / $8,240 and
    # $9,160 / $18,320. A year before 2018 has no sourced allowance.
    # K.S.A. 79-32,110(e), for 2018 through 2023: taxable income of $2,500 or
    # less ($5,000 joint) has no tax. Above that, the brackets apply to all of it.
    assert _tax("KS", 2018, 3000.0 + 2250.0) == 0.0
    assert _tax("KS", 2018, 3000.0 + 2250.0 + 1000.0) == 0.0
    assert _tax("KS", 2018, 3000.0 + 2250.0 + 2500.0) == 0.0
    assert _tax("KS", 2018, 3000.0 + 2250.0 + 2501.0) == round(2501.0 * 0.031, 2)
    assert _tax("KS", 2018, 7500.0 + 4500.0 + 1000.0, "married_joint") == 0.0
    # 2023 is still inside 79-32,110(e); the allowance that year is $3,500 / $2,250.
    assert _tax("KS", 2023, 3500.0 + 2250.0 + 2500.0) == 0.0
    assert _tax("KS", 2023, 3500.0 + 2250.0 + 2501.0) == round(2501.0 * 0.031, 2)
    assert _tax("KS", 2024, 3605.0 + 9160.0) == 0.0
    assert _tax("KS", 2024, 3605.0 + 9160.0 + 1000.0) == round(1000.0 * 0.052, 2)
    assert _tax("KS", 2024, 3605.0 + 9160.0 + 2500.0) == round(2500.0 * 0.052, 2)
    with pytest.raises(SafetyViolationError, match="tax year 2017"):
        _resident_tax("KS", 2017, 10000.0)
    assert _tax("MS", 2024, 2300.0 + 6000.0 + 10000.0) == 0.0
    oh = compliance.RATE_TABLES["OH"]
    assert compliance._oh_personal_exemption(oh, False, 40000.0) == 2400.0
    assert compliance._oh_personal_exemption(oh, False, 40000.01) == 2150.0
    assert compliance._oh_personal_exemption(oh, False, 80000.01) == 1900.0
    assert compliance._oh_personal_exemption(oh, True, 50000.0) == 4300.0
    assert compliance._oh_personal_exemption(oh, False, 40000.0, 2025) == 2400.0
    assert compliance._oh_personal_exemption(oh, False, 40000.01, 2025) == 2150.0
    assert compliance._oh_personal_exemption(oh, False, 80000.01, 2026) == 1900.0
    assert compliance._oh_personal_exemption(oh, False, 749999.99, 2025) == 1900.0
    assert compliance._oh_personal_exemption(oh, False, 750000.00, 2025) == 0.0
    assert compliance._oh_personal_exemption(oh, False, 750000.01, 2025) == 0.0
    assert compliance._oh_personal_exemption(oh, True, 749999.99, 2025) == 3800.0
    assert compliance._oh_personal_exemption(oh, True, 750000.00, 2025) == 0.0


# Printed Vermont base tax at the top rate threshold, from the official IN-111,
# rate schedule, or IN-114 page for that year. The marginal formula rounds to the
# nearest cent and stays within a dollar of the printed base tax. Standard
# deductions are the chart on the IN-111 instructions (MFS is the printed figure).
# Pages: 2019-2021 deductions p.6, schedules p.1 (2021 schedule is booklet p.42);
# 2022-2023 deductions p.7, schedules booklet p.45; 2024 deductions p.7 and
# RateSched p.1 (booklet p.45); 2025 deductions p.7 and schedules p.13; 2026
# schedules IN-114 p.2. 2026 has no printed standard deduction.
_VT_HOH_MFS = (
    # year, status, deduction, top threshold, printed base tax
    (2019, "hoh", 9200.0, 221950.0, 13772.0),
    (2019, "mfs", 6150.0, 121875.0, 7388.0),
    (2020, "hoh", 9400.0, 226200.0, 14036.0),
    (2020, "mfs", 6250.0, 124175.0, 7526.0),
    (2021, "hoh", 9500.0, 229450.0, 14239.0),
    (2021, "mfs", 6350.0, 125975.0, 7636.0),
    (2022, "hoh", 9800.0, 236350.0, 14667.0),
    (2022, "mfs", 6500.0, 129750.0, 7865.0),
    (2023, "hoh", 10550.0, 254500.0, 15793.0),
    (2023, "mfs", 7000.0, 139725.0, 8470.0),
    (2024, "hoh", 11100.0, 268300.0, 16647.0),
    (2024, "mfs", 7400.0, 147300.0, 8929.0),
    (2025, "hoh", 11450.0, 276850.0, 17179.0),
    (2025, "mfs", 7650.0, 152000.0, 9214.0),
    (2026, "hoh", None, 284150.0, 17630.0),
    (2026, "mfs", None, 156025.0, 9458.0),
)


def _vt_status_brackets(year: int, status: str) -> list[dict[str, Any]]:
    table = compliance.RATE_TABLES["VT"]
    exact = table.get(f"brackets_{status}_{year}")
    if isinstance(exact, list):
        return exact
    shared = compliance._for_year(table, "brackets", year)
    rows = shared[status]
    assert isinstance(rows, list)
    return rows


@pytest.mark.parametrize(("year", "status", "deduction", "top", "printed"), _VT_HOH_MFS)
def test_vt_hoh_mfs_matches_the_printed_schedule(
    year: int, status: str, deduction: float | None, top: float, printed: float
) -> None:
    rows = _vt_status_brackets(year, status)
    assert abs(compliance._marginal_tax(rows, top) - printed) <= 1.005
    if deduction is None:
        return
    alias = "head_of_household" if status == "hoh" else "married_separate"
    short = "hoh" if status == "hoh" else "mfs"
    agi = top + deduction
    tax = _tax("VT", year, agi, alias)
    assert tax == compliance._marginal_tax(rows, agi - deduction)
    assert tax == _tax("VT", year, agi, short)
    if year <= 2023:
        with pytest.raises(SafetyViolationError, match="No sourced brackets value"):
            _tax("VT", year, agi, "single")
    else:
        assert tax != _tax("VT", year, agi, "single")


def test_vt_hoh_side_schedule_is_readable_when_shared_brackets_are_marked() -> None:
    """2019 single and joint brackets stay refused; the HoH list is its own series."""
    table = compliance.RATE_TABLES["VT"]
    with pytest.raises(SafetyViolationError, match="tax year 2019"):
        compliance._for_year(table, "brackets", 2019)
    assert compliance._for_year(table, "brackets_hoh", 2019)[0]["over"] == 221950.0
    assert compliance._marker_series("brackets_hoh") == "brackets_hoh"
    assert compliance._marker_series("deduction_mfs") == "deduction"


def test_unrecorded_hoh_and_mfs_refuse_without_using_single() -> None:
    recorded = [
        marker["reason"]
        for marker in compliance.RATE_TABLES["VT"]["not_recorded"]
        if marker["tax_year"] == 2018
    ]
    assert recorded == [
        (
            "not_recorded: The 2018 IN-111 instructions and the rate schedule "
            "are not on tax.vermont.gov (404)."
        ),
        (
            "not_recorded: The 2018 IN-111 instructions and the rate schedule "
            "are not on tax.vermont.gov (404)."
        ),
    ]
    expected = f"No sourced deduction value exists for tax year 2018. {recorded[0]}"
    with pytest.raises(SafetyViolationError, match="not_recorded") as single_raised:
        _resident_tax("VT", 2018, 50000.0)
    assert str(single_raised.value) == expected
    for status in ("head_of_household", "married_separate"):
        with pytest.raises(SafetyViolationError, match="not_recorded") as raised:
            _resident_tax("VT", 2018, 50000.0, status)
        assert str(raised.value) == expected
    # 2024 IT-201-I prints a head-of-household deduction of $11,200, not the single $8,000.
    assert _tax("NY", 2024, 80000.0, "head of household") != _tax("NY", 2024, 80000.0, "single")
    with pytest.raises(SafetyViolationError, match="not_recorded"):
        compliance._extra_brackets(compliance.RATE_TABLES["VT"], "hoh", 2017, "VT")
    assert (
        compliance._extra_deduction(
            {"deduction_hoh": "federal_standard_deduction"}, "hoh", 2024, "AL"
        )
        == 21900.0
    )
    absent = compliance.evaluate_state_residency(
        jurisdiction="VT",
        days_in_state=0,
        is_domiciled=False,
        maintains_permanent_abode=False,
        federal_agi=100000.0,
        filing_status="hoh",
        tax_year=2025,
    )
    assert absent["is_resident"] is False
    assert absent["tax_computation"]["estimated_state_tax"] == 0.0
    same = _resident_tax("VT", 2025, 100000.0, "qualifying_widow")
    assert same["estimated_state_tax"] == _tax("VT", 2025, 100000.0, "single")
    assert compliance._extra_filing_status("  MFJ ") is None
    assert compliance._extra_filing_status("married_joint") is None


def test_extra_status_residency_rules_follow_the_rate_table() -> None:
    """A table can require an inclusive day count and no permanent abode."""
    brackets = [{"over": None, "rate": 0.01}]
    compliance.STATE_REGISTRY["ZZ"] = {
        "statutory_basis": "Test § 1",
        "rate_authority": "Test § 2",
        "rate_desc": "Graduated 1%",
        "regime": "graduated",
        "deduction_hoh": 1000.0,
        "exemption_hoh": 500.0,
        "brackets": {"single": brackets, "mfj": brackets, "hoh": brackets},
        "day_threshold": 10,
        "inclusive_threshold": True,
        "requires_abode": False,
    }
    try:
        result = compliance._evaluate_extra_filing_status(
            state="ZZ",
            status="hoh",
            days_in_state=10,
            is_domiciled=False,
            maintains_permanent_abode=False,
            federal_agi=11500.0,
            tax_year=2024,
            audit_flags=["flag"],
        )
    finally:
        del compliance.STATE_REGISTRY["ZZ"]
    assert result["is_resident"] is True
    assert result["tax_computation"]["taxable_net_income"] == 10000.0
    assert result["tax_computation"]["estimated_state_tax"] == 100.0
    assert result["domicile_audit_risk"]["risk_level"] == "high"


def test_non_vt_head_of_household_matches_main() -> None:
    """Florida 2026 head of household stays main's residency answer, tax $0."""
    import json

    from tests.golden_compliance import read_lines

    stored = None
    for text in read_lines("compliance_evaluate_state_residency"):
        record = json.loads(text)
        args = record["args"]
        if (
            args.get("jurisdiction") == "FL"
            and args.get("filing_status") == "head_of_household"
            and args.get("tax_year") == 2026
        ):
            stored = record
            break
    assert stored is not None
    assert stored["result"]["is_error"] is False
    assert stored["result"]["structured"]["tax_computation"]["estimated_state_tax"] == 0.0
    live = compliance.evaluate_state_residency(**stored["args"])
    single = compliance.evaluate_state_residency(**{**stored["args"], "filing_status": "single"})
    assert live["status"] == "success"
    assert live["is_resident"] is True
    assert live["tax_computation"]["estimated_state_tax"] == 0.0
    assert live["tax_computation"]["taxable_net_income"] == 0.0
    assert live["is_resident"] == single["is_resident"]
    assert live["tax_computation"] == single["tax_computation"]


def test_pdf_schedules_match_the_hashed_files() -> None:
    """Edges read from the inventory hashes, confirmed in the PDFs themselves."""
    vt = compliance.RATE_TABLES["VT"]
    assert [row["over"] for row in compliance._for_year(vt, "brackets", 2025)["single"]] == [
        249700.0,
        119700.0,
        49400.0,
        None,
    ]
    assert [row["over"] for row in compliance._for_year(vt, "brackets", 2025)["mfj"]] == [
        304000.0,
        199450.0,
        82500.0,
        None,
    ]
    assert [row["over"] for row in compliance._for_year(vt, "brackets", 2026)["single"]] == [
        256300.0,
        122850.0,
        50750.0,
        None,
    ]
    assert [row["over"] for row in compliance._for_year(vt, "brackets", 2026)["mfj"]] == [
        312050.0,
        204750.0,
        84700.0,
        None,
    ]
    ca = compliance._for_year(compliance.RATE_TABLES["CA"], "brackets", 2026)
    assert ca["single"][0] == {"over": 1000000.0, "rate": 0.133}
    assert ca["single"][1] == {"over": 768213.0, "rate": 0.123}
    assert ca["single"][-1] == {"over": None, "rate": 0.01}
    assert ca["mfj"][0] == {"over": 1536426.0, "rate": 0.133}
    assert ca["mfj"][1] == {"over": 1000000.0, "rate": 0.123}
    assert len(ca["single"]) == 10 and len(ca["mfj"]) == 10
    ia = compliance._for_year(compliance.RATE_TABLES["IA"], "brackets", 2021)
    assert ia["single"][0] == {"over": 75420.0, "rate": 0.0853}
    assert ia["single"][-1] == {"over": None, "rate": 0.0033}
    assert ia["single"] == ia["mfj"]
    assert len(ia["single"]) == 9
    assert _resident_tax("IA", 2021, 100000.0)["estimated_state_tax"] > 0


def test_ms_2018_brackets_and_az_rate_markers() -> None:
    """Mississippi 2018 needs ``brackets_2018``; Arizona's flat year keys and markers do too.

    ``REGISTRY_BRACKET_YEARS`` starts at 2018 so the Mississippi schedule loads.
    ``YEARLY_PARAMS["flat"]`` is what lets Arizona store ``deduction_2018`` and
    ``rate_2023``. The Arizona path reads ``rate`` through ``_for_year``, so a
    ``not_recorded`` marker for 2018-2022 refuses those years instead of serving 2.5%.
    """
    ms = compliance.RATE_TABLES["MS"]
    assert compliance._for_year(ms, "brackets", 2018)["single"][0]["rate"] == 0.05
    assert _resident_tax("MS", 2018, 100000.0)["estimated_state_tax"] > 0
    az = compliance.RATE_TABLES["AZ"]
    assert compliance._for_year(az, "rate", 2023) == 0.025
    assert compliance._for_year(az, "rate", 2026) == 0.025
    assert compliance._for_year(az, "deduction", 2018) == {"single": 5312.0, "mfj": 10613.0}
    with pytest.raises(SafetyViolationError, match="tax year 2018"):
        compliance._for_year(az, "rate", 2018)
    with pytest.raises(SafetyViolationError, match="tax year 2022"):
        _resident_tax("AZ", 2022, 100000.0)


def test_batch4_federal_standard_deduction_readers() -> None:
    for code in ("AZ", "DC", "IA", "ID", "ME", "MO", "MT", "ND", "NM", "SC"):
        table = compliance.RATE_TABLES[code]
        if code == "AZ":
            assert table["deduction"] == "federal_standard_deduction"
        else:
            assert table["deduction_single"] == "federal_standard_deduction"
            assert table["deduction_mfj"] == "federal_standard_deduction"
    ut = compliance.RATE_TABLES["UT"]
    assert ut["credit_base_single"] == "federal_standard_deduction"
    assert ut["credit_base_mfj"] == "federal_standard_deduction"
    assert _resident_tax("AZ", 2024, 14600.0)["estimated_state_tax"] == 0.0
    assert _resident_tax("AZ", 2025, 15750.0)["estimated_state_tax"] == 0.0
    assert _resident_tax("AZ", 2026, 16100.0)["estimated_state_tax"] == 0.0
    assert _resident_tax("AZ", 2027, 16600.0)["estimated_state_tax"] == 0.0
    assert _tax("NM", 2024, 14600.0) == 0.0
    assert _tax("NM", 2025, 15750.0) == 0.0


def _marker(param: str, year: int, reason: str) -> dict[str, Any]:
    return {"param": param, "tax_year": year, "reason": reason}


@pytest.fixture
def marked() -> Any:
    touched: list[tuple[dict[str, Any], Any]] = []

    def apply(code: str, markers: list[dict[str, Any]]) -> None:
        table = compliance.RATE_TABLES[code]
        touched.append((table, table.get(UNSOURCED_YEARS)))
        table[UNSOURCED_YEARS] = markers

    yield apply
    for table, previous in touched:
        if previous is None:
            table.pop(UNSOURCED_YEARS, None)
        else:
            table[UNSOURCED_YEARS] = previous


def test_a_marked_year_stops_and_a_later_unmarked_year_carries(marked: Any) -> None:
    reason = "No DFA standard-deduction figure is published for tax year 2027."
    marked("AR", [_marker("deduction", 2027, reason)])
    with pytest.raises(
        SafetyViolationError, match="No sourced deduction value exists for tax year 2027"
    ):
        _resident_tax("AR", 2027, 10000.0)
    carried = compliance._for_year(compliance.RATE_TABLES["AR"], "deduction_single", 2028)
    assert carried == compliance._for_year(compliance.RATE_TABLES["AR"], "deduction_single", 2026)
    assert (
        _resident_tax("AR", 2026, 10000.0)["estimated_state_tax"]
        == _resident_tax("AR", 2028, 10000.0)["estimated_state_tax"]
    )


def test_for_year_strips_a_status_suffix_before_the_marker() -> None:
    params = {
        "credit_base_single_2025": 10.0,
        UNSOURCED_YEARS: [_marker("credit_base", 2026, "No credit base is published for 2026.")],
    }
    with pytest.raises(
        SafetyViolationError, match="No sourced credit base value exists for tax year 2026"
    ):
        compliance._for_year(params, "credit_base_single", 2026)
    assert compliance._for_year(params, "credit_base_single", 2027) == 10.0
    plain = {"credit_base_single_2025": 10.0}
    assert compliance._for_year(plain, "credit_base_single", 2026) == 10.0


def test_a_marked_rate_step_stops_only_that_year(marked: Any) -> None:
    marked("NC", [_marker("rates", 2027, "No rate is published for tax year 2027.")])
    with pytest.raises(
        SafetyViolationError, match="No sourced rates value exists for tax year 2027"
    ):
        _resident_tax("NC", 2027, 50000.0)
    assert _resident_tax("NC", 2026, 50000.0)["estimated_state_tax"] > 0


def test_a_regime_marker_uses_the_requested_year(marked: Any) -> None:
    marked("IA", [_marker("regime", 2026, "No regime is published for tax year 2026.")])
    with pytest.raises(
        SafetyViolationError, match="No sourced regime value exists for tax year 2026"
    ):
        _resident_tax("IA", 2026, 50000.0)
    assert _resident_tax("IA", 2025, 50000.0)["estimated_state_tax"] > 0
    compliance.RATE_TABLES["IA"].pop(UNSOURCED_YEARS)
    marked("IA", [_marker("regime", 2025, "No regime is published for tax year 2025.")])
    with pytest.raises(
        SafetyViolationError, match="No sourced regime value exists for tax year 2025"
    ):
        _resident_tax("IA", 2025, 50000.0)
    assert _resident_tax("IA", 2026, 50000.0)["estimated_state_tax"] > 0


def test_a_formula_marker_stops_the_requested_year(marked: Any) -> None:
    marked("ND", [_marker("top_bracket", 2026, "No top bracket is published for tax year 2026.")])
    with pytest.raises(
        SafetyViolationError, match="No sourced top bracket value exists for tax year 2026"
    ):
        _resident_tax("ND", 2026, 100000.0)
    assert "estimated_state_tax" in _resident_tax("ND", 2025, 100000.0)


def test_a_dependent_exemption_marker_is_read_only_when_dependents_are_passed(marked: Any) -> None:
    reason = "No dependent exemption is published for tax year 2026."
    marked("UT", [_marker("dependent_exemption", 2026, reason)])
    with pytest.raises(
        SafetyViolationError, match="No sourced dependent exemption value exists for tax year 2026"
    ):
        compliance.evaluate_state_residency(
            jurisdiction="UT",
            days_in_state=300,
            is_domiciled=True,
            federal_agi=50000.0,
            tax_year=2026,
            dependents=1,
        )
    assert _resident_tax("UT", 2026, 50000.0)["estimated_state_tax"] >= 0


def test_unsourced_dependent_exemption_names_the_missing_source() -> None:
    with pytest.raises(SafetyViolationError) as raised:
        compliance.evaluate_state_residency(
            jurisdiction="UT",
            days_in_state=300,
            is_domiciled=True,
            federal_agi=30000.0,
            tax_year=2026,
            dependents=1,
        )
    assert str(raised.value) == "No sourced per-dependent exemption value exists for tax year 2026."


async def test_marked_year_reaches_the_client_as_a_tool_error(marked: Any) -> None:
    from fastmcp import Client

    from taxcode_mcp.server import create_server

    reason = "No DFA standard-deduction figure is published for tax year 2027."
    marked("AR", [_marker("deduction", 2027, reason)])
    async with Client(create_server()) as client:
        result = await client.call_tool(
            "compliance_evaluate_state_residency",
            {"jurisdiction": "AR", "days_in_state": 0, "tax_year": 2027},
            raise_on_error=False,
        )
    assert result.is_error
    assert result.structured_content is None
    text = result.content[0].text
    assert isinstance(text, str)
    assert "No sourced deduction value exists for tax year 2027." in text
    assert reason in text


def _illinois_exemption(tax_year: int, status: str, agi: float = 100000.0) -> tuple[float, float]:
    """The exemption and tax the compliance tool applies to an Illinois resident's AGI."""
    answer = _resident_tax("IL", tax_year, agi, status)
    return agi - answer["taxable_net_income"], answer["estimated_state_tax"]


@pytest.mark.parametrize(
    ("tax_year", "single", "joint"),
    [
        (2024, 2775.0, 5550.0),
        (2025, 2850.0, 5700.0),
        (2026, 2925.0, 5850.0),
        (2027, 3025.0, 6050.0),
    ],
)
def test_illinois_exemption_follows_the_tax_year(
    tax_year: int, single: float, joint: float
) -> None:
    # 2025 IL-1040 instructions: $2,850 single, $5,700 joint. 2026 IL-700-T: $2,925 per
    # exemption, so $5,850 for two. 2027 IL-700-T: $3,025 per exemption, so $6,050 for two.
    # Years before 2024 refuse.
    for status, exemption in (("single", single), ("married_joint", joint)):
        assert _illinois_exemption(tax_year, status) == (
            exemption,
            round((100000.0 - exemption) * 0.0495, 2),
        ), (tax_year, status)
    assert _illinois_exemption(tax_year, "single")[1] > _illinois_exemption(tax_year, "mfj")[1]


def test_illinois_tax_by_year_at_100000_agi() -> None:
    assert [
        (year, _illinois_exemption(year, "single")[1], _illinois_exemption(year, "mfj")[1])
        for year in (2024, 2025, 2026, 2027)
    ] == [
        (2024, 4812.64, 4675.28),
        (2025, 4808.93, 4667.85),
        (2026, 4805.21, 4660.43),
        (2027, 4800.26, 4650.53),
    ]


def test_illinois_head_of_household_and_separate_follow_single_where_sourced() -> None:
    for year in (2024, 2025):
        for status in ("head_of_household", "married_separate"):
            assert _illinois_exemption(year, status) == _illinois_exemption(year, "single")
    assert _illinois_exemption(2025, "hoh")[0] == 2850.0
    assert _illinois_exemption(2025, "mfs")[0] == 2850.0
    # The 2026 and 2027 IL-700-T booklets state no head-of-household or separate column,
    # so those refuse.
    for year in (2026, 2027):
        for status in ("head_of_household", "married_separate"):
            with pytest.raises(SafetyViolationError, match=r"tax year 202[67]"):
                _resident_tax("IL", year, 100000.0, status)


@pytest.mark.asyncio
async def test_illinois_exemption_reaches_the_client_through_the_tool() -> None:
    from fastmcp import Client

    from taxcode_mcp.server import create_server

    async with Client(create_server()) as client:
        for year, status, tax in (
            (2025, "single", 4808.93),
            (2025, "married_joint", 4667.85),
            (2026, "single", 4805.21),
            (2026, "married_joint", 4660.43),
            (2027, "single", 4800.26),
            (2027, "married_joint", 4650.53),
        ):
            result = await client.call_tool(
                "compliance_evaluate_state_residency",
                {
                    "jurisdiction": "IL",
                    "days_in_state": 300,
                    "is_domiciled": True,
                    "maintains_permanent_abode": True,
                    "federal_agi": 100000.0,
                    "filing_status": status,
                    "tax_year": year,
                },
            )
            computation = result.structured_content["tax_computation"]
            assert computation["estimated_state_tax"] == tax, (year, status)


def test_illinois_rate_table_and_manifest_pin_the_2025_and_2026_exemptions() -> None:
    il = compliance.RATE_TABLES["IL"]
    assert il["exemption"] == {"single": 2775.0, "mfj": 5550.0}
    assert il["exemption_2024"]["single"] == 2775.0
    assert il["exemption_2025"]["single"] == 2850.0
    assert il["exemption_2025"]["mfj"] == 5700.0
    assert il["exemption_2026"] == {"single": 2925.0, "mfj": 5850.0}
    assert il["exemption_2027"] == {"single": 3025.0, "mfj": 6050.0}
    catalog = load_catalog(with_manifest=True)
    assert manifest_errors(catalog) == []
    entry = next(e for e in catalog.manifest if e["id"] == "il-rates")
    pinned = {
        (s["tax_year"], name): (value, s["url"].rsplit("/", 1)[-1])
        for s in entry["year_sources"]
        for name, value in s["values"].items()
        if name.startswith(("exemption_2025.", "exemption_2026.", "exemption_2027."))
        and name.endswith((".single", ".mfj"))
    }
    assert pinned == {
        (2025, "exemption_2025.single"): (2850.0, "il-1040-instr.pdf"),
        (2025, "exemption_2025.mfj"): (5700.0, "il-1040-instr.pdf"),
        (2026, "exemption_2026.single"): (2925.0, "il-700-t.pdf"),
        (2027, "exemption_2027.single"): (3025.0, "il-700-t.pdf"),
        (2027, "exemption_2027.mfj"): (6050.0, "il-700-t.pdf"),
    }
    urls = {s["tax_year"]: s["url"] for s in entry["year_sources"] if s["tax_year"] in (2026, 2027)}
    assert urls[2026].endswith("/2026/il-700-t.pdf")
    assert urls[2027].endswith("/2027/il-700-t.pdf")


def test_illinois_2025_exemption_matches_the_statute_summary_and_its_doc() -> None:
    figure = f"${compliance.RATE_TABLES['IL']['exemption_2025']['single']:,.0f}"
    assert figure == "$2,850"
    row = next(s for s in load_catalog().statutes if s["id"] == "il-stat-35-ilcs-5-204")
    assert figure in row["text_en"]
    doc = Path(__file__).parent.parent / "docs" / "il" / "ilcs_5_204.md"
    assert figure in doc.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "tax_year",
    [0, 1999, 2014, 2015, 2018, 2023],
)
@pytest.mark.parametrize(
    "status",
    ["single", "married_joint", "head_of_household", "married_separate"],
)
def test_illinois_exemption_before_2024_refuses(tax_year: int, status: str) -> None:
    # No year before the first exemption on file borrows the 2024 figure.
    with pytest.raises(
        SafetyViolationError,
        match=f"No Illinois exemption figure is on file for tax year {tax_year}",
    ):
        _resident_tax("IL", tax_year, 100000.0, status)
    with pytest.raises(
        SafetyViolationError,
        match=f"No Illinois exemption figure is on file for tax year {tax_year}",
    ):
        compliance.evaluate_state_residency(
            jurisdiction="IL",
            days_in_state=0,
            is_domiciled=False,
            federal_agi=100000.0,
            filing_status=status,
            tax_year=tax_year,
        )


def test_illinois_exemption_floor_is_the_lowest_year_key() -> None:
    il = compliance.RATE_TABLES["IL"]
    years = [
        int(key[len("exemption_") :])
        for key in il
        if key.startswith("exemption_") and key[len("exemption_") :].isdigit()
    ]
    assert compliance._illinois_first_exemption_year(il) == min(years) == 2024


def test_illinois_2024_still_answers_single_and_joint() -> None:
    assert _illinois_exemption(2024, "single") == (2775.0, 4812.64)
    assert _illinois_exemption(2024, "mfj") == (5550.0, 4675.28)


@pytest.mark.parametrize(
    ("tax_year", "rate", "rate_desc"),
    [
        (2026, 0.0399, "Flat 3.99% rate (2026 statutory rate)"),
        (2027, 0.0349, "Flat 3.49% rate (2027-2029 statutory rate)"),
        (2028, 0.0349, "Flat 3.49% rate (2027-2029 statutory rate)"),
        (2030, 0.0324, "Flat 3.24% rate (2030-2032 statutory rate)"),
        (2033, 0.0299, "Flat 2.99% rate (after 2032; FY 2033-34+ revenue triggers)"),
    ],
)
def test_north_carolina_rate_follows_the_tax_year(
    tax_year: int, rate: float, rate_desc: str
) -> None:
    # G.S. 105-153.7 as amended by S.L. 2026-41 §44.1(a): 3.99% in 2026, 3.49% in
    # 2027-2029, 3.24% in 2030-2032, and 2.99% after 2032, subject to revenue triggers.
    nc = compliance.RATE_TABLES["NC"]
    step = compliance._year_step(nc["rates"], tax_year, nc)
    assert step["rate"] == rate
    answer = _resident_tax("NC", tax_year, 100000.0)
    assert answer["estimated_state_tax"] == round((100000.0 - 12750.0) * rate, 2)
    assert answer["rate_description"] == rate_desc


def test_north_carolina_2027_head_of_household_keeps_the_sourced_deduction() -> None:
    answer = _resident_tax("NC", 2027, 100000.0, "head_of_household")
    assert answer["estimated_state_tax"] == round((100000.0 - 19125.0) * 0.0349, 2)
    separate = _resident_tax("NC", 2027, 100000.0, "married_separate")
    assert separate["estimated_state_tax"] == round((100000.0 - 12750.0) * 0.0349, 2)
