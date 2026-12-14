"""Tax compliance, residency evaluation, and capital gains sourcing tools."""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any, cast

from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from taxcode_mcp.catalog import (
    COUNTRY_RATE_TABLES,
    EXTRA_FILING_STATUSES,
    FEDERAL_ALLOWANCE,
    GA_FIRST_GRADUATED_YEAR,
    GA_FLAT_RATE_FIRST_YEAR,
    GA_LAST_FIXED_YEAR,
    RATE_TABLE_MODELS,
    UNSOURCED_YEARS,
    is_status_alias,
    load_federal_standard_deduction,
    load_rate_tables,
    series_param,
)
from taxcode_mcp.disclaimers import BILINGUAL_DISCLAIMER, CONTENT_NOTICE, ESTIMATE_NOTE
from taxcode_mcp.errors import SafetyViolationError, tool_error
from taxcode_mcp.tools.canada import EmigrationProperty, evaluate_canada, is_canada

logger = logging.getLogger(__name__)

ANNOTATION_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)

compliance_server = FastMCP(
    "taxcode-compliance",
    instructions="Deterministic cross-border tax calculations and residency determinations.",
)


@compliance_server.tool(
    name="evaluate_pr_bona_fide_residency",
    description=(
        "Evaluate statutory criteria for PR bona fide residency under "
        "IRC § 937 and 26 CFR § 1.937-1. Its reporting_requirements say when IRS "
        "Form 8898 must be filed: in the tax year you became or stopped being a bona fide "
        "PR resident, if your worldwide gross income is more than $75,000 "
        "(IRS Instructions for Form 8898)."
    ),
    annotations=ANNOTATION_READ_ONLY,
    tags={"compliance", "residency", "read_only"},
)
def evaluate_pr_bona_fide_residency(
    days_present_pr: int,
    days_present_us: int,
    prior_year_1_pr_days: int = 0,
    prior_year_2_pr_days: int = 0,
    has_us_tax_home: bool = False,
    closer_connection_jurisdiction: str = "PR",
    tax_year: int | None = None,
) -> dict[str, Any]:
    """Evaluate IRC § 937 presence, tax home, and closer connection tests."""
    if days_present_pr < 0 or days_present_us < 0:
        raise SafetyViolationError("Day counts cannot be negative.")

    # 1. Presence Test alternatives under 26 CFR § 1.937-1(c)
    pass_183_days = days_present_pr >= 183
    three_year_sum = days_present_pr + prior_year_1_pr_days + prior_year_2_pr_days
    pass_549_days = (
        three_year_sum >= 549
        and days_present_pr >= 60
        and prior_year_1_pr_days >= 60
        and prior_year_2_pr_days >= 60
    )
    pass_90_day_us = days_present_us <= 90
    presence_satisfied = pass_183_days or pass_549_days or pass_90_day_us

    # 2. Tax Home Test (cannot maintain a US tax home during the year)
    tax_home_satisfied = not has_us_tax_home

    # 3. Closer Connection Test (must have closer economic/social ties to PR than US)
    closer_connection_satisfied = closer_connection_jurisdiction.strip().upper() == "PR"

    # Overall statutory bona fide residency determination
    is_bona_fide = presence_satisfied and tax_home_satisfied and closer_connection_satisfied

    # Regulatory guidance and reporting triggers. Form 8898 threshold (worldwide
    # gross income more than $75,000 in the year residence begins or ends):
    # https://www.irs.gov/forms-pubs/about-form-8898 (Instructions, Who Must File).
    reporting_triggers = [
        "Conditional: IRS Form 8898 (Beginning/Ending Bona Fide Residence) is required only "
        "if you became or stopped being a bona fide PR resident in this tax year and your "
        "worldwide gross income > $75k",
        "PR Form 480.20 (Individual Income Tax Return / Planilla) required for PR income",
    ]
    if not is_bona_fide:
        reporting_triggers.append(
            "Caution: Worldwide income remains subject to full US taxation "
            "under IRC § 1 without § 933 exclusion"
        )

    return {
        "status": "success",
        "tax_year": tax_year,
        "is_bona_fide_resident": is_bona_fide,
        "presence_test": {
            "satisfied": presence_satisfied,
            "rule_183_days_satisfied": pass_183_days,
            "rule_549_days_3_year_satisfied": pass_549_days,
            "rule_90_days_us_limit_satisfied": pass_90_day_us,
            "days_present_pr": days_present_pr,
            "days_present_us": days_present_us,
            "three_year_cumulative_pr_days": three_year_sum,
        },
        "tax_home_test": {
            "satisfied": tax_home_satisfied,
            "has_us_tax_home": has_us_tax_home,
            "statutory_basis": "26 U.S.C. § 937(a)(2); 26 CFR § 1.937-1(d)",
        },
        "closer_connection_test": {
            "satisfied": closer_connection_satisfied,
            "jurisdiction": closer_connection_jurisdiction.strip().upper(),
            "statutory_basis": "26 U.S.C. § 937(a)(2); 26 CFR § 1.937-1(e)",
        },
        "authoritative_basis": "26 U.S.C. § 937; 26 CFR § 1.937-1",
        "reporting_requirements": reporting_triggers,
        "disclaimer": BILINGUAL_DISCLAIMER,
        "content_notice": CONTENT_NOTICE,
    }


@compliance_server.tool(
    name="calculate_built_in_gain_sourcing",
    description=(
        "Calculate US vs PR capital gain sourcing under Treas. Reg. § 1.937-2(f) (10-year rule)."
    ),
    annotations=ANNOTATION_READ_ONLY,
    tags={"compliance", "sourcing", "read_only"},
)
def calculate_built_in_gain_sourcing(
    is_marketable: bool,
    total_gain: float,
    fmv_on_residency_date: float | None = None,
    adjusted_basis: float | None = None,
    days_held_as_resident: int | None = None,
    total_days_held: int | None = None,
    years_since_residency: float = 0.0,
) -> dict[str, Any]:
    """Calculate pre-move built-in gain vs post-move appreciation allocations."""
    try:
        if total_gain < 0:
            raise SafetyViolationError("Total gain cannot be negative.")

        # If resident for >= 10 continuous years, the built-in gain lookback rule expires
        if years_since_residency >= 10.0:
            return {
                "status": "success",
                "lookback_expired": True,
                "years_since_residency": years_since_residency,
                "us_source_gain": 0.0,
                "pr_source_gain": total_gain,
                "allocation_method": "10-year lookback expired under 26 CFR § 1.937-2(f)",
                "applicable_federal_treatment": (
                    "100% PR-source; excluded from gross income under IRC § 933"
                ),
                "applicable_pr_treatment": (
                    "Net long-term capital gain attributable to pre-residency appreciation and "
                    "recognized after 10 years of residency is taxed at 5% (Section 2022.02) "
                    "if recognized before Jan 1, 2036 (applications filed through 2026) or "
                    "before Jan 1, 2056 (applications filed from 2027)"
                ),
                "applicable_pr_treatment_es": (
                    "La ganancia neta de capital a largo plazo atribuible a apreciación previa a "
                    "la residencia y reconocida luego de 10 años de residencia tributa al 5% "
                    "(Sección 2022.02) si se reconoce antes del 1 de enero de 2036 (solicitudes "
                    "radicadas hasta 2026) o antes del 1 de enero de 2056 (solicitudes radicadas "
                    "desde 2027)"
                ),
                "disclaimer": BILINGUAL_DISCLAIMER,
                "content_notice": CONTENT_NOTICE,
            }

        if is_marketable:
            # Marketable securities rule under 26 CFR § 1.937-2(f)(1)(vi)
            if fmv_on_residency_date is None or adjusted_basis is None:
                raise SafetyViolationError(
                    "Marketable securities allocation requires "
                    "fmv_on_residency_date and adjusted_basis."
                )
            if fmv_on_residency_date < adjusted_basis:
                us_gain = 0.0
            else:
                us_gain = min(total_gain, round(fmv_on_residency_date - adjusted_basis, 2))
            pr_gain = round(max(0.0, total_gain - us_gain), 2)
            method = "Marketable securities election: FMV on residency date allocation"
        else:
            # Non-marketable property linear apportionment rule
            if days_held_as_resident is None or total_days_held is None or total_days_held <= 0:
                raise SafetyViolationError(
                    "Non-marketable property allocation requires positive "
                    "days_held_as_resident and total_days_held."
                )
            ratio = min(1.0, max(0.0, days_held_as_resident / total_days_held))
            pr_gain = round(total_gain * ratio, 2)
            us_gain = round(max(0.0, total_gain - pr_gain), 2)
            method = "Non-marketable property: linear holding period time apportionment"

        return {
            "status": "success",
            "lookback_expired": False,
            "years_since_residency": years_since_residency,
            "total_gain": total_gain,
            "us_source_gain": us_gain,
            "pr_source_gain": pr_gain,
            "allocation_method": method,
            "federal_tax_treatment": (
                f"US-source gain (${us_gain:,.2f}) taxed at federal rates (up to 20% + 3.8% NIIT). "
                f"PR-source gain (${pr_gain:,.2f}) excluded under IRC § 933."
            ),
            "puerto_rico_tax_treatment": (
                f"PR-source gain (${pr_gain:,.2f}) eligible for Act 60 preferential rate "
                "(0% grandfathered, or 4% for post-2026 decrees)."
            ),
            "statutory_basis": "26 CFR § 1.937-2(f); 26 U.S.C. § 865; 26 U.S.C. § 933",
            "disclaimer": BILINGUAL_DISCLAIMER,
            "content_notice": CONTENT_NOTICE,
        }
    except Exception as exc:
        failure = tool_error(exc)
    raise failure from None


# Georgia's flat rate applies from tax year 2024 (O.C.G.A. § 48-7-20(a.1), as amended by
# HB 1015 (2024): "for taxable years beginning on or after January 1, 2024"). Tax years
# 2019 to 2023 use the graduated brackets, standard deduction and personal exemption
# held in the rate table. An earlier year than 2019 gets the table's oldest flat step,
# labeled as an estimate. GA_FLAT_RATE_FIRST_YEAR and GA_FIRST_GRADUATED_YEAR are defined
# in catalog.py, which rejects a standard_deduction marker for a year before 2018.
GA_PRE_FLAT_ESTIMATE_NOTE = (
    " [ESTIMATE: Georgia's flat rate starts with tax year 2024; earlier years were taxed on "
    "graduated brackets this table does not hold, so the 2024 rate is used]"
)


# Colorado's table holds the rate for tax years 2019 to 2025 (DOR income tax guide: 4.5% for
# 2019, 4.55% for 2020, 4.5% for 2021, 4.4% for 2022 and 2023, 4.25% for 2024, 4.4% for
# 2025). An earlier year gets the oldest step, labeled. A later year's rate isn't published:
# under C.R.S. 39-22-627 the rate may be cut for a tax year when a TABOR excess is
# certified, so a later year is labeled too.
CO_FIRST_SOURCED_YEAR = 2019
CO_LAST_PUBLISHED_RATE_YEAR = 2025


def _co_estimate_note(tax_year: int, rate: float) -> str:
    """The estimate label for a Colorado tax year the table's figures don't cover; else empty.

    Colorado starts from federal taxable income, so its deduction is that year's federal
    standard deduction. A year before the federal table uses the oldest figure and is
    labeled here. A later year uses :func:`_federal_past_table_note`, the same sentence
    every state that reads the federal figure uses.
    """
    reasons = []
    held = _federal_year(tax_year)
    if held != tax_year and tax_year < held:
        reasons.append(
            f"tax year {tax_year}'s federal figure is not in this table, so the {held} "
            "figure is used"
        )
    if tax_year < CO_FIRST_SOURCED_YEAR:
        reasons.append(
            f"this table holds Colorado's rate from tax year {CO_FIRST_SOURCED_YEAR}; "
            f"an earlier year's rate is not in it, so the {_pct(rate)} rate is used"
        )
    elif tax_year > CO_LAST_PUBLISHED_RATE_YEAR:
        reasons.append(
            f"Colorado's tax year {tax_year} rate is not published; it may be reduced under "
            f"C.R.S. 39-22-627 (TABOR), so the {_pct(rate)} rate is used"
        )
    return f" [ESTIMATE: {'; '.join(reasons)}]" if reasons else ""


# The last tax year whose Georgia standard deduction and rate HB 463 of 2026 fixes without a
# revenue test. From 2027 the deduction rises by $375 / $750 a year and the rate falls by
# 0.125 percent a year, each only in years the tests in O.C.G.A. § 48-7-27(a)(1.1) are met
# (§ 48-7-20(a.1) delays the rate cut with the deduction increase), so a later year carries
# this year's figures, labeled. Tests tie it to the table's last deduction key and rate step.
# GA_LAST_FIXED_YEAR is defined in catalog.py and listed in MARKER_ANCHORS.


def _ga_revenue_conditional_note(ga: dict[str, Any]) -> str:
    """The estimate label for a Georgia tax year after ``GA_LAST_FIXED_YEAR``."""
    deduction = _for_year(ga, "standard_deduction", GA_LAST_FIXED_YEAR)
    rate = _year_step(ga["rates"], GA_LAST_FIXED_YEAR, ga)["rate"]
    return (
        f" [ESTIMATE: from tax year {GA_LAST_FIXED_YEAR + 1}, HB 463 of 2026 raises Georgia's "
        "standard deduction and lowers its rate only in years its revenue tests are met "
        "(O.C.G.A. §§ 48-7-20(a.1), 48-7-27(a)(1.1)), so the "
        f"{GA_LAST_FIXED_YEAR} figures ({_money(deduction['single'])} single, "
        f"{_money(deduction['mfj'])} joint, {_pct(rate)}) are used]"
    )


def _ga_estimate_note(tax_year: int) -> str:
    """The estimate label for a Georgia tax year; empty for 2019 to ``GA_LAST_FIXED_YEAR``.

    Before ``GA_FIRST_GRADUATED_YEAR`` the graduated schedule is not held; after
    ``GA_LAST_FIXED_YEAR`` the deduction and rate depend on Georgia's revenue tests.
    """
    if tax_year < GA_FIRST_GRADUATED_YEAR:
        return GA_PRE_FLAT_ESTIMATE_NOTE
    if tax_year > GA_LAST_FIXED_YEAR:
        return _ga_revenue_conditional_note(RATE_TABLES["GA"])
    return ""


# Out-year labels for registry and Ohio tables that carry their last figures forward. Each
# constant is the last tax year whose figures the table holds from enacted law; tests tie it
# to the table. A later year is labeled an estimate in the rate prose.
# Mississippi: HB 1 of 2025 sets the rate through 2030 (3%); from 2031 Section 2 may cut it
# in years the Working Cash-Stabilization Reserve Fund is fully funded and revenue clears
# set margins, and no cut is modeled.
MS_LAST_ENACTED_RATE_YEAR = 2030
# Utah: the taxpayer tax credit's phase-out amounts (Utah Code § 59-10-1018) are held
# through 2025; the credit base is that year's federal standard deduction from the
# shared table. The rate is not labeled.
UT_LAST_CREDIT_AMOUNT_YEAR = 2025
# Nebraska: the indexed brackets (§ 77-2715.03(3)) and standard deduction (§ 77-2716.01(3)(b))
# are published through 2026; 2027 on keeps them with the enacted 3.99% rate.
NE_LAST_PUBLISHED_SCHEDULE_YEAR = 2026
# Ohio: H.B. 96 of the 136th General Assembly, Section 757.120(A), suspended indexing for 2025
# and 2026 (R.C. 5747.02(A)(5), 5747.025(B)-(C)); it resumes for tax year 2027.
OH_LAST_FIXED_SCHEDULE_YEAR = 2026


def _top_rate(table: dict[str, Any], tax_year: int) -> float:
    """The highest single-filer bracket rate a table applies in a tax year."""
    return max(float(s["rate"]) for s in _for_year(table, "brackets", tax_year)["single"])


# Official schedule coverage per state. CA holds 2024 (unsuffixed), 2025, and the
# 2026 rate schedules. NJ/NY/CT figures cover 2024-2025 identically; MD holds 2024
# and the 2025 resident booklet. A year outside the published window uses the nearest
# held year and gets an estimate label naming that year.
PUBLISHED_SCHEDULE_YEARS: dict[str, tuple[str, int, int]] = {
    "CA": ("California", 2024, 2026),
    "NJ": ("New Jersey", 2024, 2025),
    "NY": ("New York", 2024, 2025),
    "CT": ("Connecticut", 2024, 2025),
    "MD": ("Maryland", 2024, 2025),
}
# Back-compat aliases used by tests that still import the old names.
MARGINAL_SCHEDULE_YEAR = 2025
MARGINAL_SCHEDULE_STATES = {code: name for code, (name, _, _) in PUBLISHED_SCHEDULE_YEARS.items()}


def _schedule_year_used(state: str, tax_year: int) -> int:
    """The published schedule year applied for ``tax_year`` (clamped to the held window)."""
    _, first, last = PUBLISHED_SCHEDULE_YEARS[state]
    return min(max(tax_year, first), last)


def _outyear_estimate_note(state: str, tax_year: int, info: dict[str, Any]) -> str:
    """The estimate label for a tax year a table's enacted or published figures don't cover."""
    if state in PUBLISHED_SCHEDULE_YEARS:
        name, first, last = PUBLISHED_SCHEDULE_YEARS[state]
        if first <= tax_year <= last:
            return ""
        # Maryland 2019-2023 standard deductions are sourced year by year. 2018 is
        # not_recorded and the lookup refuses it before this note would be shown.
        # 2026 has its own single deduction (withholding guide) and the 2025 brackets.
        if state == "MD" and (2019 <= tax_year <= 2023 or tax_year == 2026):
            return ""
        # California 2027 and later: brackets carry the 2026 schedules. The standard
        # deduction has no 2026 key, so it stays the 2025 amount.
        if state == "CA" and tax_year > 2026:
            return (
                f" [ESTIMATE: {name}'s tax year {tax_year} brackets are the 2026 schedule. "
                "The standard deduction is the 2025 amount]"
            )
        if state == "MD" and tax_year > last:
            carried = [
                int(key.rsplit("_", 1)[1])
                for key in info
                if key.startswith("standard_deduction_")
                and key.rsplit("_", 1)[1].isdigit()
                and int(key.rsplit("_", 1)[1]) <= tax_year
            ]
            if carried and max(carried) > last:
                ded_year = max(carried)
                return (
                    f" [ESTIMATE: {name}'s tax year {tax_year} brackets are not in this "
                    f"table; the {last} brackets are used. The standard deduction is the "
                    f"{ded_year} amount]"
                )
        used = _schedule_year_used(state, tax_year)
        note = (
            f" [ESTIMATE: {name}'s tax year {tax_year} brackets and deduction are not in this "
            f"table; the {used} amounts are used]"
        )
        return note
    if state == "KY" and tax_year < 2024:
        # Years before 2018 still use the unsuffixed deduction, which is the 2024 amount.
        # From 2018 on, the rate description names that year's sourced deduction, or the
        # 2018 amount when the year itself has no source. It does not claim the 2024 amount.
        if tax_year < 2018:
            return (
                " [ESTIMATE: Kentucky's graduated rates before 2018 (KRS 141.020) are "
                "not in this table, so the 2024 flat rate is used. Kentucky's standard "
                "deduction for this tax year is not in this table; the 2024 amount is used]"
            )
        return ""
    if state == "SC" and tax_year > 2026:
        return (
            f" [ESTIMATE: South Carolina's tax year {tax_year} top rate may be reduced under "
            "S.C. Code Ann. § 12-6-510(C) and has not been determined; the 2026 rates are used]"
        )
    if state == "WI" and (tax_year < 2024 or tax_year > 2025):
        used = 2024 if tax_year < 2024 else 2025
        return (
            f" [ESTIMATE: Wisconsin's tax year {tax_year} indexed brackets are not in "
            f"this table (Wis. Stat. § 71.06); the {used} amounts are used]"
        )
    if state == "MS" and tax_year > MS_LAST_ENACTED_RATE_YEAR:
        return (
            f" [ESTIMATE: from tax year {MS_LAST_ENACTED_RATE_YEAR + 1} Mississippi's rate on "
            'taxable income over $10,000 "shall be reduced by" 0.2%, 0.25% or 0.3% in a year '
            "the Working Cash-Stabilization Reserve Fund is fully funded and revenue exceeds "
            "appropriations by the margins in HB 1 of 2025, Section 2; no reduction has been "
            f"determined for tax year {tax_year}, so the {_pct(_top_rate(info, tax_year))} "
            "rate is used]"
        )
    if state == "UT" and tax_year > UT_LAST_CREDIT_AMOUNT_YEAR:
        return (
            f" [ESTIMATE: Utah's tax year {tax_year} taxpayer tax credit phase-out "
            "amounts are not in this table (Utah Code § 59-10-1018; the credit base is "
            "that year's federal standard deduction); the "
            f"{UT_LAST_CREDIT_AMOUNT_YEAR} phase-out amounts are used]"
        )
    if state == "NE" and tax_year < 2023:
        return (
            f" [ESTIMATE: Nebraska's tax year {tax_year} indexed brackets are not in this "
            "table (Neb. Rev. Stat. § 77-2715.03); the 2023 schedule is used]"
        )
    if state == "NE" and tax_year > NE_LAST_PUBLISHED_SCHEDULE_YEAR:
        return (
            f" [ESTIMATE: Nebraska's tax year {tax_year} brackets and standard deduction are "
            "indexed for inflation (Neb. Rev. Stat. §§ 77-2715.03(3), 77-2716.01(3)(b)) and "
            f"not yet published; the {NE_LAST_PUBLISHED_SCHEDULE_YEAR} amounts are used with "
            f"the enacted {_pct(_top_rate(info, tax_year))} rate]"
        )
    if state == "OH" and tax_year < 2024:
        return (
            f" [ESTIMATE: Ohio's tax year {tax_year} brackets are not in this table "
            "(R.C. 5747.02 states the 2024, 2025, and 2026 schedules); the 2024 amounts "
            "are used]"
        )
    if state == "OH" and tax_year > OH_LAST_FIXED_SCHEDULE_YEAR:
        return (
            " [ESTIMATE: Ohio resumes indexing its income amounts and personal exemptions for "
            f"tax year {OH_LAST_FIXED_SCHEDULE_YEAR + 1} (R.C. 5747.02(A)(5), 5747.025(B)-(C); "
            "H.B. 96 of the 136th General Assembly, Section 757.120(A), suspended it for 2025 "
            f"and 2026); the tax year {tax_year} amounts are not published, so the "
            f"{OH_LAST_FIXED_SCHEDULE_YEAR} amounts are used]"
        )
    return ""


def _ga_retirement_cap(ga: dict[str, Any], age: int, tax_year: int) -> float:
    """Georgia's retirement income exclusion cap for an age and tax year.

    0.0 below every listed age. ``retirement_exclusion_<YYYY>`` holds the caps from that
    tax year on.
    """
    caps = _for_year(ga, "retirement_exclusion", tax_year)
    return float(next((s["amount"] for s in caps if age >= s["min_age"]), 0.0))


@compliance_server.tool(
    name="evaluate_georgia_residency",
    description=(
        "Evaluate Georgia statutory residency criteria under O.C.G.A. § 48-7-1(10) "
        "and Ga. Comp. R. & Regs. r. 560-7-3-.01, and compute state income tax."
    ),
    annotations=ANNOTATION_READ_ONLY,
    tags={"compliance", "georgia", "residency", "read_only"},
)
def evaluate_georgia_residency(
    days_present_ga: int,
    is_domiciled_in_ga: bool = False,
    maintains_permanent_abode_ga: bool = False,
    federal_agi: float = 0.0,
    filing_status: str = "single",
    age: int = 40,
    retirement_income: float = 0.0,
    tax_year: int = 2024,
    ga_homestead_exemption_claimed: bool = False,
    ga_driver_license_active: bool = False,
    ga_voter_registration_active: bool = False,
) -> dict[str, Any]:
    """Evaluate Georgia domicile, 183-day presence, and state income tax liability."""
    status = _filing_key(filing_status)
    if days_present_ga < 0 or days_present_ga > 366:
        raise SafetyViolationError("Day count must be between 0 and 366.")
    if federal_agi < 0:
        raise SafetyViolationError("Federal AGI cannot be negative.")
    if retirement_income < 0:
        raise SafetyViolationError("Retirement income cannot be negative.")

    # 1. Statutory Residency Tests under O.C.G.A. § 48-7-1(10)
    domicile_test = is_domiciled_in_ga
    presence_test = days_present_ga >= 183
    abode_test = maintains_permanent_abode_ga and days_present_ga > 0

    is_georgia_resident = domicile_test or presence_test or abode_test

    # 2. Domicile Abandonment Audit Risk Analysis (Ga. Comp. R. & Regs. r. 560-7-3-.01)
    audit_flags: list[str] = []
    if ga_homestead_exemption_claimed:
        audit_flags.append(
            "CRITICAL: Active Georgia homestead exemption under O.C.G.A. § 48-5-40 "
            "legally presumes Georgia domicile."
        )
    if ga_driver_license_active:
        audit_flags.append("Active Georgia driver's license indicates continuing residency ties.")
    if ga_voter_registration_active:
        audit_flags.append(
            "Active Georgia voter registration is probative evidence of continuing domicile."
        )

    # 3. Tax Calculation (O.C.G.A. § 48-7-20 & § 48-7-27), citing the law that set the year's rate
    ga = RATE_TABLES["GA"]
    standard_deduction = _ga_standard_deduction(ga, status, tax_year)

    # Retirement Income Exclusion (O.C.G.A. § 48-7-27)
    max_exclusion = _ga_retirement_cap(ga, age, tax_year)
    retirement_exclusion_applied = min(retirement_income, max_exclusion)

    if GA_FIRST_GRADUATED_YEAR <= tax_year < GA_FLAT_RATE_FIRST_YEAR:
        personal_ex = (
            _extra_amount(ga, "exemption", status, tax_year, "GA")
            if _is_extra(status)
            else float(ga["exemption"][status])
        )
        taxable_income = max(
            0.0,
            federal_agi - standard_deduction - personal_ex - retirement_exclusion_applied,
        )
        brackets = _extra_rows(ga, "brackets", status, tax_year, "GA")
        tax_rate = max(float(b["rate"]) for b in brackets)
        estimated_tax = _marginal_tax(brackets, taxable_income) if is_georgia_resident else 0.0
        rate_authority = (
            f"O.C.G.A. § 48-7-20 ({_steps_desc(brackets)})"
            f"{_ga_estimate_note(tax_year)}{GA_TOOL_DEPENDENT_NOTE}"
        )
    else:
        ga_step = _year_step(ga["rates"], tax_year, ga)
        tax_rate = float(ga_step["rate"])
        taxable_income = max(0.0, federal_agi - standard_deduction - retirement_exclusion_applied)
        estimated_tax = round(taxable_income * tax_rate, 2) if is_georgia_resident else 0.0
        rate_authority = (
            f"O.C.G.A. § 48-7-20 (flat tax, {ga_step['law']})"
            f"{_ga_estimate_note(tax_year)}{GA_TOOL_DEPENDENT_NOTE}"
        )

    return {
        "status": "success",
        "tax_year": tax_year,
        "is_georgia_resident": is_georgia_resident,
        "residency_tests": {
            "domicile_test_satisfied": domicile_test,
            "183_day_presence_test_satisfied": presence_test,
            "permanent_abode_test_satisfied": abode_test,
            "days_present_ga": days_present_ga,
            "statutory_basis": "O.C.G.A. § 48-7-1(10); Ga. Comp. R. & Regs. r. 560-7-3-.01",
        },
        "domicile_audit_risk": {
            "risk_level": "high" if audit_flags else "standard",
            "flags": audit_flags,
            "abandonment_burden_of_proof": (
                "Under Ga. Comp. R. & Regs. r. 560-7-3-.01, a Georgia domicile continues "
                "until the taxpayer establishes permanent abandonment and relocation elsewhere."
            ),
        },
        "tax_computation": {
            "applicable_rate": tax_rate,
            "standard_deduction": standard_deduction,
            "retirement_exclusion_applied": retirement_exclusion_applied,
            "georgia_taxable_net_income": taxable_income,
            "estimated_georgia_tax": estimated_tax,
            "is_estimate": True,
            "estimate_note": ESTIMATE_NOTE,
            "statutory_rate_authority": rate_authority,
        },
        "disclaimer": BILINGUAL_DISCLAIMER,
        "content_notice": CONTENT_NOTICE,
    }


# Rate tables (deductions, brackets, rates, per-year values) live in
# ``taxcode_mcp/data/rates/<code>.json`` and are validated on load; see
# ``taxcode_mcp.catalog.load_rate_tables``. The formulas below read every number from them.
RATE_TABLES: dict[str, dict[str, Any]] = load_rate_tables()
# The federal standard deduction by tax year (``data/federal/standard_deduction.json``), for
# a table whose allowance is ``"federal_standard_deduction"``.
FEDERAL_STANDARD_DEDUCTION: dict[int, dict[str, float]] = load_federal_standard_deduction()
# Graduated/flat/none states computed by the shared registry formula, in table order.
STATE_REGISTRY: dict[str, dict[str, Any]] = {
    code: params for code, params in RATE_TABLES.items() if RATE_TABLE_MODELS[code] == "registry"
}
# FL and TX levy no personal income tax, so they have no rate table. Canada (CAN) has one but
# is not a state: evaluate_state_residency answers it with taxcode_mcp.tools.canada.
SUPPORTED_STATE_JURISDICTIONS = frozenset({"FL", "TX", *RATE_TABLE_MODELS}) - COUNTRY_RATE_TABLES


def _status(is_mfj: bool) -> str:
    return "mfj" if is_mfj else "single"


# Joint aliases match the stripped lowercase string exactly, including internal spaces.
# Head of household and married filing separately also fold underscores and hyphens.
_MFJ_FILING_STATUSES = frozenset({"married_joint", "mfj", "married filing jointly"})
_HOH_FILING_STATUSES = frozenset({"hoh", "head of household"})
_MFS_FILING_STATUSES = frozenset({"mfs", "married separate", "married filing separately"})
_ACCEPTED_FILING_STATUSES = (
    "single",
    "mfj",
    "married_joint",
    "married filing jointly",
    "hoh",
    "head of household",
    "mfs",
    "married separate",
    "married filing separately",
    "qualifying widow",
    "qualifying surviving spouse",
    "surviving spouse",
)


def _filing_key(filing_status: str) -> str:
    """``single``, ``mfj``, ``hoh`` or ``mfs``.

    Joint aliases stay joint. Head of household and married filing separately are
    their own keys. A qualifying surviving spouse stays on the single path; Oregon
    Chart J and the South Carolina SCIAD still read the original string. A blank
    status stays single. Any other non-empty string is refused.
    """
    raw = filing_status.strip().lower()
    if raw == "":
        return "single"
    if raw in _MFJ_FILING_STATUSES:
        return "mfj"
    compact = " ".join(raw.replace("_", " ").replace("-", " ").split())
    if compact in _HOH_FILING_STATUSES:
        return "hoh"
    if compact in _MFS_FILING_STATUSES:
        return "mfs"
    if compact == "single" or compact in _SURVIVING_SPOUSE:
        return "single"
    accepted = ", ".join(_ACCEPTED_FILING_STATUSES)
    raise SafetyViolationError(
        f"Unknown filing status {filing_status!r}. Accepted values: {accepted}."
    )


def _is_extra(status: str) -> bool:
    return status in EXTRA_FILING_STATUSES


def _federal_year(tax_year: int) -> int:
    """The tax year itself if the federal table holds it; else the nearest year it holds."""
    return min(max(tax_year, min(FEDERAL_STANDARD_DEDUCTION)), max(FEDERAL_STANDARD_DEDUCTION))


# States whose allowance is the federal standard deduction. A year after the table's
# newest row is an estimate, and the sentence is the same for all of them.
FEDERAL_FIGURE_STATES = frozenset(
    {"AZ", "CO", "DC", "IA", "ID", "ME", "MO", "MT", "ND", "NM", "SC", "UT"}
)


def _federal_past_table_note(tax_year: int) -> str:
    """The estimate label for a year after the newest federal standard deduction.

    A year the table holds, and a year before its oldest row, is not labeled here.
    """
    held = _federal_year(tax_year)
    if tax_year <= held:
        return ""
    return (
        f" [ESTIMATE: tax year {tax_year}'s federal figure is not in this table, so the "
        f"{held} figure is used]"
    )


def _federal_column(filing_status: str, is_mfj: bool) -> str:
    """The federal standard-deduction column for a filing status.

    A qualifying surviving spouse takes the joint amount (IRC § 63(c)(2)(A);
    Rev. Proc. 2026-35 § 3.15(1)). ``_filing_key`` still returns ``single`` for
    that status: state brackets, Oregon Chart J and the South Carolina SCIAD
    read the original string.
    """
    if _compact_status(filing_status) in _SURVIVING_SPOUSE:
        return "mfj"
    return _status(is_mfj)


def _allowance(
    params: dict[str, Any], is_mfj: bool, tax_year: int = 0, filing_status: str = ""
) -> float:
    """The filing-status deduction or exemption of a rate table.

    An allowance of ``"federal_standard_deduction"`` is the tax year's federal figure (the
    nearest year the federal table holds when it doesn't hold that year). A qualifying
    surviving spouse reads the joint column of that figure and no other column.
    """
    by_status = params["deduction"] if "deduction" in params else params["exemption"]
    if by_status == FEDERAL_ALLOWANCE:
        column = _federal_column(filing_status, is_mfj)
        return FEDERAL_STANDARD_DEDUCTION[_federal_year(tax_year)][column]
    return float(by_status[_status(is_mfj)])


def _refuse_if_marked(params: Mapping[str, Any], param: str, tax_year: int) -> None:
    """Raise when ``param`` is explicitly unsourced for the year this read was given.

    The year is the argument of the read, including a year another call borrows.
    The catalog rejects a marker on those borrowed years, so this check does not
    skip them.
    """
    markers = params.get(UNSOURCED_YEARS)
    if not isinstance(markers, list):
        return
    for marker in markers:
        if marker["param"] == param and marker["tax_year"] == tax_year:
            label = param.replace("_", " ")
            raise SafetyViolationError(
                f"No sourced {label} value exists for tax year {tax_year}. {marker['reason']}"
            )


def _marker_series(name: str) -> str:
    """The ``not_recorded`` param a ``_for_year`` read checks.

    ``deduction_hoh`` checks ``deduction``. ``brackets_hoh`` does not check
    ``brackets``: that marker covers the shared single and joint schedule, and a
    head-of-household list stored as ``brackets_hoh_YYYY`` stays readable.
    """
    if name in {f"brackets_{status}" for status in EXTRA_FILING_STATUSES}:
        return name
    return series_param(name)


def _for_year(params: Mapping[str, Any], name: str, tax_year: int) -> Any:
    """``params[name]``, or its latest ``<name>_<YYYY>`` value whose year the tax year reached.

    A ``_YYYY`` key holds the value from that tax year on; the unsuffixed key covers the
    years before. ``None`` when neither applies. A ``not_recorded`` marker for
    :func:`_marker_series` of ``name`` and this year raises instead of carrying.
    """
    _refuse_if_marked(params, _marker_series(name), tax_year)
    key, latest = name, -1
    for candidate in params:
        year = candidate[len(name) + 1 :]
        if candidate.startswith(f"{name}_") and year.isdigit() and latest < int(year) <= tax_year:
            key, latest = candidate, int(year)
    return params.get(key)


def _year_step(
    steps: list[dict[str, Any]], tax_year: int, params: Mapping[str, Any]
) -> dict[str, Any]:
    """The first step whose ``from_year`` is reached; the last step (``null``) otherwise.

    ``params`` is the rate table. A ``rates`` marker for ``tax_year`` raises.
    """
    _refuse_if_marked(params, "rates", tax_year)
    return next(s for s in steps if s["from_year"] is None or tax_year >= s["from_year"])


def _bracket(brackets: list[dict[str, Any]], taxable_income: float) -> dict[str, Any]:
    """The first bracket whose ``over`` the income exceeds; the last (``null``) otherwise."""
    return next(b for b in brackets if b["over"] is None or taxable_income > b["over"])


def _cumulative_tax(brackets: list[dict[str, Any]], taxable_income: float) -> float:
    """The bracket's ``base`` plus its rate on the income over its threshold."""
    b = _bracket(brackets, taxable_income)
    over = 0.0 if b["over"] is None else b["over"]
    return float(round(b["base"] + b["rate"] * (taxable_income - over), 2))


def _under_zero_liability(
    info: dict[str, Any],
    is_mfj: bool,
    taxable_income: float,
    tax_year: int,
    status: str | None = None,
    state: str = "",
) -> bool:
    """Whether ``taxable_income`` is at or below a sourced zero-tax ceiling.

    Above the ceiling the ordinary brackets apply to all of the taxable income.
    ``None`` (no key for the year, or a later null that ends the exclusion) is not under it.
    """
    exclusion = _for_year(info, "low_income_exclusion", tax_year)
    if not isinstance(exclusion, dict):
        return False
    chosen = _status(is_mfj) if status is None else status
    if _is_extra(chosen) and chosen not in exclusion:
        raise _missing_schedule(state, chosen, tax_year)
    cell = exclusion[chosen]
    if is_status_alias(cell):
        cell = exclusion[cell["same_as"]]
    return taxable_income <= float(cell)


def _marginal_tax(brackets: list[dict[str, Any]], taxable_income: float) -> float:
    """Each bracket's rate on the slice of income between its ``over`` and the next one up."""
    tax = 0.0
    ceiling = taxable_income
    for b in brackets:
        floor = 0.0 if b["over"] is None else float(b["over"])
        if ceiling > floor:
            tax += b["rate"] * (ceiling - floor)
            ceiling = floor
    return float(round(tax, 2))


def _chart_or_marginal_tax(brackets: list[dict[str, Any]], taxable_income: float) -> float:
    """A chart line's base plus its rate on the excess, or the marginal schedule below it.

    Rows are highest threshold first. The first row that states a ``base`` and whose
    ``over`` the income is strictly over is that line (the chart's "Over"). Income
    exactly at the threshold stays on the lower line. Income under every such row,
    and a schedule with no base, uses the marginal rates.
    """
    for row in brackets:
        if "base" not in row:
            continue
        over = float(row["over"])
        if taxable_income > over:
            excess = taxable_income - over
            return float(round(float(row["base"]) + float(row["rate"]) * excess, 2))
    return _marginal_tax(brackets, taxable_income)


def _registry_credit(
    info: dict[str, Any],
    is_mfj: bool,
    taxable_income: float,
    tax_year: int,
    *,
    credit_base_override: float | None = None,
    dependent_exemption_total: float = 0.0,
    status: str | None = None,
    state: str = "UT",
    filing_status: str = "",
) -> float:
    """A registry table's nonrefundable credit: rate x base, less the phase-out, not below 0.

    The base may name the federal standard deduction; phase-out amounts use ``_YYYY`` keys.
    ``credit_base_override`` replaces that base (Utah itemized path). Dependent exemptions
    are added to the credit base when supplied (Utah TC-40 line 11).
    """
    chosen = _status(is_mfj) if status is None else status
    if credit_base_override is None:
        if _is_extra(chosen):
            base = _extra_scalar(info, "credit_base", chosen, tax_year, state)
        else:
            base = _federal_or_amount(
                _for_year(info, f"credit_base_{chosen}", tax_year),
                is_mfj,
                tax_year,
                filing_status,
            )
    else:
        base = float(credit_base_override)
    base = base + float(dependent_exemption_total)
    initial = float(info["credit_rate"]) * base
    if _is_extra(chosen):
        phaseout = _extra_scalar(info, "credit_phaseout", chosen, tax_year, state)
    else:
        phaseout = float(_for_year(info, f"credit_phaseout_{chosen}", tax_year))
    over = max(0.0, taxable_income - phaseout)
    return max(0.0, initial - float(info["credit_phaseout_rate"]) * over)


def _pct(rate: float) -> str:
    """A rate as prose: ``0.0575`` -> ``5.75%``."""
    return f"{rate * 100:.2f}%"


def _money(amount: float) -> str:
    """A whole-dollar amount as prose: ``1000000.0`` -> ``$1,000,000``."""
    return f"${amount:,.0f}"


def _range_desc(table: dict[str, Any], lead: str = "Graduated brackets") -> str:
    """The lowest and highest bracket rate across both filing statuses."""
    rates = [b["rate"] for status in ("single", "mfj") for b in table["brackets"][status]]
    return f"{lead} from {_pct(min(rates))} to {_pct(max(rates))}"


def _exact_pct(rate: float) -> str:
    """A rate as prose with every digit it has: ``0.0275`` -> ``2.75%``; ``0.03125`` -> ``3.125%``.

    At least two decimals, as :func:`_pct`; more only when the rate has them.
    """
    two = f"{rate * 100:.2f}"
    exact = round(rate * 100, 6)
    return f"{two}%" if float(two) == exact else f"{exact:g}%"


def _steps_desc(brackets: list[dict[str, Any]]) -> str:
    """Every bracket of one schedule, lowest first: ``0.00% up to $X, R to $Y, R over $Y``."""
    steps = brackets[::-1]
    parts = [f"{_exact_pct(steps[0]['rate'])} up to {_money(steps[1]['over'])}"]
    for step, above in zip(steps[1:-1], steps[2:], strict=True):
        parts.append(f"{_exact_pct(step['rate'])} to {_money(above['over'])}")
    parts.append(f"{_exact_pct(steps[-1]['rate'])} over {_money(steps[-1]['over'])}")
    return "Graduated brackets: " + ", ".join(parts)


def _ct_exemption(spec: dict[str, Any], agi: float) -> float:
    """Table A personal exemption: full amount through ``full_until``, then step downs."""
    if agi <= spec["full_until"]:
        return float(spec["full"])
    steps = math.ceil((agi - spec["full_until"]) / spec["step_agi"])
    return float(max(0.0, spec["full"] - steps * spec["step_amount"]))


def _ct_phase_out_addback(spec: dict[str, Any], agi: float) -> float:
    """Table C 2% tax rate phase-out add-back from Connecticut AGI."""
    if agi <= spec["start"]:
        return 0.0
    steps = math.ceil((agi - spec["start"]) / spec["step_agi"])
    return float(min(spec["maximum"], steps * spec["step_amount"]))


def _ct_tax_recapture(rows: list[dict[str, Any]], agi: float) -> float:
    """Table D tax recapture amount from Connecticut AGI."""
    return float(next(r["amount"] for r in rows if r["over"] is None or agi > r["over"]))


def _phase_rows(phase: Mapping[str, Any], status: str) -> list[dict[str, Any]]:
    """One status's phase-out rows, following a same-as alias."""
    rows = phase[status]
    if is_status_alias(rows):
        rows = phase[rows["same_as"]]
    return cast(list[dict[str, Any]], rows)


def _md_personal_exemption(
    info: dict[str, Any], is_mfj: bool, federal_agi: float, status: str | None = None
) -> float:
    """Maryland personal exemptions: count by filing status times the FAGI-phased amount."""
    chosen = _status(is_mfj) if status is None else status
    each = float(
        next(
            s["amount"]
            for s in _phase_rows(info["personal_exemption"]["phaseout"], chosen)
            if s["over"] is None or federal_agi > s["over"]
        )
    )
    count = 2.0 if chosen == "mfj" else 1.0
    return each * count


def _oh_tier_reached(federal_agi: float, step: Mapping[str, Any]) -> bool:
    """Whether ``federal_agi`` falls in this Ohio exemption tier.

    A ``$0`` tier is inclusive (the 2025 booklet: ``$0`` at MAGI of ``$750,000`` or
    more). Every other tier keeps the exclusive ``over`` test, and no other state's
    threshold uses this helper.
    """
    # The caller treats a null ``over`` as the base tier and does not call this.
    threshold = float(step["over"])
    if step["amount"] == 0:
        return federal_agi >= threshold
    return federal_agi > threshold


def _oh_personal_exemption(
    info: dict[str, Any],
    is_mfj: bool,
    federal_agi: float,
    tax_year: int = 2024,
    dependents: int = 0,
    status: str | None = None,
) -> float:
    """Ohio personal and dependent exemptions: count times the MAGI-tier amount.

    The tier is picked from the tool's AGI (a stand-in for Ohio MAGI). Each dependent
    claimed on the federal return uses the same MAGI-tier amount as the taxpayer (and
    spouse on a joint return), per the IT 1040 instructions.
    ``exemption_<YYYY>`` holds the amounts from that tax year on.
    """
    chosen = _status(is_mfj) if status is None else status
    exemption = (
        _extra_table(info, "exemption", chosen, tax_year, "OH")
        if _is_extra(chosen)
        else _for_year(info, "exemption", tax_year)
    )
    each = float(
        next(
            s["amount"]
            for s in _phase_rows(exemption["phaseout"], chosen)
            if s["over"] is None or _oh_tier_reached(federal_agi, s)
        )
    )
    count = (2.0 if chosen == "mfj" else 1.0) + float(dependents)
    return each * count


def _federal_or_amount(raw: Any, is_mfj: bool, tax_year: int, filing_status: str = "") -> float:
    """A rate-table amount, or that tax year's federal standard deduction when named.

    A qualifying surviving spouse reads the joint column, the same rule as
    :func:`_allowance`. Any other allowance is unchanged.
    """
    if raw == FEDERAL_ALLOWANCE:
        column = _federal_column(filing_status, is_mfj)
        return FEDERAL_STANDARD_DEDUCTION[_federal_year(tax_year)][column]
    return float(raw or 0.0)


def _mfs_allowance_key(info: Mapping[str, Any], base: str, tax_year: int) -> str:
    """The exact-year or unsuffixed ``base_mfs`` key, or ``""`` when that year has none."""
    plain = f"{base}_mfs"
    key = f"{plain}_{tax_year}"
    if key in info:
        return key
    yearly = any(
        candidate.startswith(f"{plain}_") and candidate[len(plain) + 1 :].isdigit()
        for candidate in info
    )
    if not yearly and plain in info:
        return plain
    return ""


def _mfs_cell_is_federal_standard(info: Mapping[str, Any], base: str, tax_year: int) -> bool:
    """Whether the married-filing-separately allowance is the federal standard deduction.

    A same-as alias is federal when the named status's amount is the federal token, or
    when the table's own allowance is that token (Colorado and Arizona store it once).
    A stored dollar amount is not the token.
    """
    key = _mfs_allowance_key(info, base, tax_year)
    if not key:
        return False
    cell = info[key]
    if cell == FEDERAL_ALLOWANCE:
        return True
    if not is_status_alias(cell):
        return False
    named = _for_year(info, f"{base}_{cell['same_as']}", tax_year)
    if named == FEDERAL_ALLOWANCE:
        return True
    return bool(_for_year(info, base, tax_year) == FEDERAL_ALLOWANCE)


def _reject_spouse_inputs_outside_mfs(
    status: str,
    *,
    spouse_itemizes: bool,
    spouse_has_no_gross_income: bool,
    spouse_wa_capital_gains_deduction: float,
    jurisdiction: str,
) -> None:
    """Married-filing-separately spouse inputs are refused on every other status.

    ``spouse_wa_capital_gains_deduction`` is also refused outside Washington.
    """
    if spouse_wa_capital_gains_deduction < 0:
        raise SafetyViolationError("Spouse Washington capital-gains deduction cannot be negative.")
    if status != "mfs":
        if spouse_itemizes:
            raise SafetyViolationError("spouse_itemizes applies only to married filing separately.")
        if spouse_has_no_gross_income:
            raise SafetyViolationError(
                "spouse_has_no_gross_income applies only to married filing separately."
            )
        if spouse_wa_capital_gains_deduction > 0:
            raise SafetyViolationError(
                "spouse_wa_capital_gains_deduction applies only to married filing separately."
            )
        return
    if spouse_wa_capital_gains_deduction > 0 and jurisdiction.strip().upper() != "WA":
        raise SafetyViolationError("spouse_wa_capital_gains_deduction applies only to Washington.")


_SURVIVING_SPOUSE = frozenset(
    {"qualifying widow", "qualifying surviving spouse", "surviving spouse"}
)


def _compact_status(filing_status: str) -> str:
    raw = filing_status.strip().lower().replace("_", " ").replace("-", " ")
    return " ".join(raw.split())


def _sciad_column(filing_status: str, status: str) -> str:
    """The SCIAD column: surviving spouse uses the joint amounts; MFS uses single."""
    if _compact_status(filing_status) in _SURVIVING_SPOUSE:
        return "mfj"
    if status == "mfs":
        return "single"
    return status


def _round_down_ten(amount: Decimal) -> Decimal:
    """Next lowest multiple of $10, leaving an exact multiple unchanged."""
    ten = Decimal(10)
    if amount % ten == 0:
        return amount
    return (amount // ten) * ten


def _phase_sciad(base: float, threshold: float, denominator: float, agi: float) -> float:
    """S.C. Code § 12-6-1140(15): base reduced by AGI over the threshold.

    fraction = max(0, AGI − threshold) / denominator. At or above 1 the deduction is
    zero. Otherwise the reduction is base × fraction, rounded down to a multiple of
    $10 when it is not already one. The inputs are not indexed.
    """
    base_d = Decimal(str(base))
    excess = Decimal(str(agi)) - Decimal(str(threshold))
    if excess <= 0:
        return float(base_d)
    fraction = excess / Decimal(str(denominator))
    if fraction >= 1:
        return 0.0
    reduction = _round_down_ten(base_d * fraction)
    return float(base_d - reduction)


def _south_carolina_sciad(
    info: Mapping[str, Any], column: str, tax_year: int, federal_agi: float
) -> float:
    """The South Carolina Income Adjusted Deduction for ``column`` and ``tax_year``."""
    base = _for_year(info, f"sciad_base_{column}", tax_year)
    threshold = _for_year(info, f"sciad_threshold_{column}", tax_year)
    denominator = _for_year(info, f"sciad_denominator_{column}", tax_year)
    return _phase_sciad(float(base), float(threshold), float(denominator), federal_agi)


def _la_exemption_credit_tax(
    brackets: list[dict[str, Any]], taxable_income: float, exemption: float
) -> float:
    """Tax on income with no exemption subtracted, minus exemption times the lowest rate.

    The credit is nonrefundable. Louisiana's 2022-2024 tax tables are built this way:
    the printed tax is this amount rounded to the nearest dollar.
    """
    lowest = Decimal(str(next(b["rate"] for b in brackets if b["over"] is None)))
    tax = Decimal(0)
    ceiling = Decimal(str(taxable_income))
    for bracket in brackets:
        floor = Decimal(0) if bracket["over"] is None else Decimal(str(bracket["over"]))
        if ceiling > floor:
            tax += Decimal(str(bracket["rate"])) * (ceiling - floor)
            ceiling = floor
    net = tax - Decimal(str(exemption)) * lowest
    if net < 0:
        net = Decimal(0)
    return float(net.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _note_spouse_itemizes(reported: dict[str, Any], deduction: float) -> None:
    """Record that IRC 63(c)(6)(A) zeroed the federal standard deduction."""
    reported["standard_deduction"] = deduction
    reported["spouse_itemizes"] = True


def _sourced_registry_amount(
    info: dict[str, Any],
    name: str,
    is_mfj: bool,
    tax_year: int,
    filing_status: str = "",
) -> float:
    """A registry deduction or exemption for ``tax_year``.

    When the table holds ``_YYYY`` values and has no unsuffixed amount, a year before
    the first of those values has no sourced figure. That year fails instead of using
    a later year's amount or zero.
    """
    value = _for_year(info, name, tax_year)
    yearly = [
        int(key[len(name) + 1 :])
        for key in info
        if key.startswith(f"{name}_") and key[len(name) + 1 :].isdigit()
    ]
    if value is None and yearly:
        label = name.replace("_", " ")
        raise SafetyViolationError(
            f"No sourced {label} value exists for tax year {tax_year}; "
            f"this table holds it from tax year {min(yearly)}."
        )
    return _federal_or_amount(value, is_mfj, tax_year, filing_status)


def _dependent_exemption_each(info: dict[str, Any], tax_year: int) -> float | None:
    """Per-dependent exemption for ``tax_year``, or ``None`` when none is sourced.

    Yearly ``dependent_exemption_YYYY`` keys do not carry past the latest sourced year, so a
    later year without its own figure stays unsourced (Utah after 2025). An unsuffixed
    ``dependent_exemption`` covers every year that has no later yearly key. A marker for
    this year raises before that rule.
    """
    _refuse_if_marked(info, "dependent_exemption", tax_year)
    yearly = sorted(
        int(key[len("dependent_exemption") + 1 :])
        for key in info
        if key.startswith("dependent_exemption_")
        and key[len("dependent_exemption") + 1 :].isdigit()
    )
    if yearly and tax_year > max(yearly):
        return None
    value = _for_year(info, "dependent_exemption", tax_year)
    if value is None:
        return None
    return float(value)


def _require_dependent_exemption(info: dict[str, Any], tax_year: int, dependents: int) -> float:
    """``dependents`` times the sourced per-dependent amount; 0 when ``dependents`` is 0."""
    if dependents == 0:
        return 0.0
    each = _dependent_exemption_each(info, tax_year)
    if each is None:
        raise SafetyViolationError(
            f"No sourced per-dependent exemption value exists for tax year {tax_year}."
        )
    return each * float(dependents)


DEPENDENT_EXEMPTION_NOTE = " Dependent exemptions are included when dependents is passed."
GA_TOOL_DEPENDENT_NOTE = " Dependent exemptions are not included."
OH_MAGI_NOTE = (
    " The personal-exemption tier is picked from the tool's AGI, which leaves out"
    " Ohio's business-income deduction add-back, so near $40,000 and $80,000 the"
    " tier may differ."
)
GA_DEPENDENT_NOTE = DEPENDENT_EXEMPTION_NOTE


def _ga_standard_deduction(ga: dict[str, Any], status: str, tax_year: int) -> float:
    """Georgia's standard deduction for a filing status and tax year.

    Pre-2018 estimate years use the 2024 flat-rate deduction, matching the rate step
    those years borrow; graduated-era floor amounts must not leak into that path.
    """
    year = tax_year if tax_year >= GA_FIRST_GRADUATED_YEAR else GA_FLAT_RATE_FIRST_YEAR
    if _is_extra(status):
        return _extra_amount(ga, "standard_deduction", status, year, "GA")
    return float(_for_year(ga, "standard_deduction", year)[status])


def _ct_personal_credit(rows: list[dict[str, Any]], agi: float) -> float:
    """Table E personal tax credit decimal from Connecticut AGI."""
    return float(next(r["decimal"] for r in rows if r["over"] is None or agi > r["over"]))


_FLAT_BY_CONSTITUTION = "(the state constitution requires a flat rate)"

NY_RECAPTURE_NOTE = " [NYAGI-based tax computation worksheets (recapture) are not modeled]"


_EXTRA_STATUS_LABELS = {
    "hoh": "head of household",
    "mfs": "married filing separately",
}


def _extra_filing_status(filing_status: str) -> str | None:
    """``hoh`` or ``mfs`` when the caller named that status; ``None`` for single or joint.

    An unknown status is refused by :func:`_filing_key` before this returns.
    """
    status = _filing_key(filing_status)
    return status if _is_extra(status) else None


def _missing_schedule(state: str, status: str, tax_year: int) -> SafetyViolationError:
    label = _EXTRA_STATUS_LABELS[status]
    return SafetyViolationError(
        f"not_recorded: No sourced {label} schedule exists for {state} tax year {tax_year}."
    )


def _selected_key(params: Mapping[str, Any], name: str, tax_year: int) -> str:
    """The key :func:`_for_year` would read, without applying a ``not_recorded`` marker."""
    key, latest = name, -1
    prefix = f"{name}_"
    for candidate in params:
        if not candidate.startswith(prefix):
            continue
        year = candidate[len(prefix) :]
        if year.isdigit() and latest < int(year) <= tax_year:
            key, latest = candidate, int(year)
    return key


def _alias_cell(table: Mapping[str, Any], status: str) -> Any:
    """The cell for ``status``, following one same-as alias to its target cell."""
    cell = table[status]
    if is_status_alias(cell):
        cell = table[cell["same_as"]]
    return cell


def _as_amount(cell: Any, status: str, tax_year: int) -> float:
    """A stored amount, or that status's federal standard deduction when the cell names it."""
    if cell == FEDERAL_ALLOWANCE:
        return FEDERAL_STANDARD_DEDUCTION[_federal_year(tax_year)][status]
    return float(cell)


def _extra_scalar(
    info: Mapping[str, Any], base: str, status: str, tax_year: int, state: str
) -> float:
    """Exact-year ``base_status`` amount. A later year does not reuse an earlier one.

    An unsuffixed key applies only when the table has no ``_YYYY`` key for that
    status. A same-as alias reads the single or joint amount for the year. A
    ``deduction`` or ``exemption`` marker raises the same refusal single uses.
    """
    _refuse_if_marked(info, base, tax_year)
    plain = f"{base}_{status}"
    key = f"{plain}_{tax_year}"
    if key not in info:
        yearly = any(
            candidate.startswith(f"{plain}_") and candidate[len(plain) + 1 :].isdigit()
            for candidate in info
        )
        key = plain if not yearly and plain in info else ""
    if not key:
        raise _missing_schedule(state, status, tax_year)
    cell = info[key]
    if is_status_alias(cell):
        target = cell["same_as"]
        if any(candidate.startswith(f"{base}_{target}") for candidate in info):
            return _sourced_registry_amount(
                cast(dict[str, Any], info), f"{base}_{target}", target == "mfj", tax_year
            )
        table = _for_year(info, base, tax_year)
        if table == FEDERAL_ALLOWANCE:
            return _as_amount(table, target, tax_year)
        if isinstance(table, dict) and target in table:
            return _as_amount(_alias_cell(table, target), target, tax_year)
        raise _missing_schedule(state, status, tax_year)
    if cell == FEDERAL_ALLOWANCE or type(cell) is float:
        return _as_amount(cell, status, tax_year)
    raise _missing_schedule(state, status, tax_year)


def _extra_table(
    params: Mapping[str, Any], base: str, status: str, tax_year: int, state: str
) -> Mapping[str, Any]:
    """The status map for one year. Extra statuses do not inherit another year's number."""
    _refuse_if_marked(params, base, tax_year)
    year_key = f"{base}_{tax_year}"
    year_table = params.get(year_key)
    if isinstance(year_table, dict) and _table_has_status(year_table, status):
        return year_table
    selected_name = _selected_key(params, base, tax_year)
    selected = params.get(selected_name)
    # A same-as alias carries forward with its table. A number does not,
    # except on the unsuffixed table, which is the schedule for the years before
    # the first _YYYY key.
    if isinstance(selected, dict) and (
        _cell_is_alias(selected, status)
        or (selected_name == base and _table_has_status(selected, status))
    ):
        return selected
    raise _missing_schedule(state, status, tax_year)


def _cell_is_alias(table: Any, status: str) -> bool:
    """True when ``status`` on this table, or on a nested band, is a same-as alias."""
    if not isinstance(table, dict):
        return False
    if status in table and is_status_alias(table[status]):
        return True
    for nested in ("minimum", "maximum", "phaseout"):
        inner = table.get(nested)
        if isinstance(inner, dict) and status in inner and is_status_alias(inner[status]):
            return True
    return False


def _table_has_status(table: Any, status: str) -> bool:
    """True when ``status`` is a column, or a column of minimum, maximum or phaseout."""
    if not isinstance(table, dict):
        return False
    if status in table:
        return True
    for nested in ("minimum", "maximum", "phaseout"):
        inner = table.get(nested)
        if isinstance(inner, dict) and status in inner:
            return True
    return False


def _illinois_first_exemption_year(params: Mapping[str, Any]) -> int:
    """Earliest tax year the Illinois table holds an exemption for: the lowest exemption_YYYY."""
    return min(
        int(key[len("exemption_") :])
        for key in params
        if key.startswith("exemption_") and len(key) == len("exemption_") + 4 and key[-4:].isdigit()
    )


def _extra_amount(
    params: Mapping[str, Any], base: str, status: str, tax_year: int, state: str
) -> float:
    """Filing-status amount from a status map, or from a registry ``base_status`` key."""
    if not _is_extra(status):
        table = _for_year(params, base, tax_year)
        return _as_amount(table[status], status, tax_year)
    if any(key == f"{base}_{status}" or key.startswith(f"{base}_{status}_") for key in params):
        return _extra_scalar(params, base, status, tax_year, state)
    table = _extra_table(params, base, status, tax_year, state)
    cell = _alias_cell(table, status)
    if is_status_alias(table[status]):
        return _as_amount(cell, table[status]["same_as"], tax_year)
    return _as_amount(cell, status, tax_year)


def _extra_rows(
    params: Mapping[str, Any], base: str, status: str, tax_year: int, state: str
) -> list[dict[str, Any]]:
    """Rate schedule for ``status``. Single and joint keep the carried table."""
    if not _is_extra(status):
        table = _for_year(params, base, tax_year)
        return cast(list[dict[str, Any]], table[status])
    table = _extra_table(params, base, status, tax_year, state)
    cell = _alias_cell(table, status)
    if not isinstance(cell, list):
        raise _missing_schedule(state, status, tax_year)
    return cell


def _extra_deduction(info: Mapping[str, Any], status: str, tax_year: int, state: str) -> float:
    """The stored standard deduction for ``status``.

    A ``deduction`` marker raises the same refusal single and joint use. A missing
    amount refuses. The federal-standard-deduction token is that status's federal
    figure. A same-as alias reads the named status's amount.
    """
    return _extra_scalar(info, "deduction", status, tax_year, state)


def _extra_brackets(
    info: Mapping[str, Any], status: str, tax_year: int, state: str
) -> list[dict[str, Any]]:
    """The stored rate schedule for ``status``.

    ``brackets_{status}_YYYY`` is that year's list (used when the shared
    ``brackets`` series is marked for the year). Otherwise the status key inside
    that year's schedule, not a schedule carried from another year. A missing
    list refuses instead of reading single or joint.
    """
    exact = info.get(f"brackets_{status}_{tax_year}")
    if isinstance(exact, list):
        return exact
    if isinstance(exact, dict) and is_status_alias(exact):
        target = exact["same_as"]
        shared = info.get(f"brackets_{tax_year}")
        if not isinstance(shared, dict):
            shared = (
                info.get("brackets")
                if _selected_key(info, "brackets", tax_year) == "brackets"
                else None
            )
        rows = shared.get(target) if isinstance(shared, dict) else None
        if isinstance(rows, list):
            return rows
    return _extra_rows(info, "brackets", status, tax_year, state)


def _evaluate_extra_filing_status(
    *,
    state: str,
    status: str,
    days_in_state: int,
    is_domiciled: bool,
    maintains_permanent_abode: bool,
    federal_agi: float,
    tax_year: int,
    audit_flags: list[str],
) -> dict[str, Any]:
    """Vermont residency and tax for head of household or married filing separately.

    The tax comes only from that status's stored deduction and rate schedule.
    A Vermont year with no such schedule refuses. Other states keep the
    historical single or joint path and do not call this.
    """
    info = STATE_REGISTRY[state]
    deduction = _extra_deduction(info, status, tax_year, state)
    brackets = _extra_brackets(info, status, tax_year, state)
    statutory_basis = str(info["statutory_basis"])
    rate_authority = str(info["rate_authority"])
    rate_desc = str(_for_year(info, "rate_desc", tax_year)) + _outyear_estimate_note(
        state, tax_year, info
    )
    day_threshold = int(info.get("day_threshold", 183))
    requires_abode = bool(info.get("requires_abode", True))
    inclusive_threshold = bool(info.get("inclusive_threshold", False))
    presence_met = (
        days_in_state >= day_threshold if inclusive_threshold else days_in_state > day_threshold
    )
    if requires_abode:
        is_resident = is_domiciled or (presence_met and maintains_permanent_abode)
    else:
        is_resident = is_domiciled or presence_met
    exemption_value = _for_year(info, f"exemption_{status}", tax_year)
    exemption = float(exemption_value) if type(exemption_value) is float else 0.0
    taxable_income = max(0.0, federal_agi - deduction - exemption)
    estimated_tax = _marginal_tax(brackets, taxable_income) if is_resident else 0.0
    return {
        "status": "success",
        "jurisdiction": state,
        "tax_year": tax_year,
        "is_resident": is_resident,
        "residency_tests": {
            "domicile_satisfied": is_domiciled,
            "days_in_state": days_in_state,
            "maintains_permanent_abode": maintains_permanent_abode,
            "statutory_basis": statutory_basis,
        },
        "domicile_audit_risk": {
            "risk_level": "high" if audit_flags else "standard",
            "flags": audit_flags,
        },
        "tax_computation": {
            "taxable_net_income": taxable_income,
            "estimated_state_tax": estimated_tax,
            "is_estimate": True,
            "estimate_note": ESTIMATE_NOTE,
            "rate_description": rate_desc,
            "statutory_rate_authority": rate_authority,
            "middle_rate_is_estimate": False,
        },
        "disclaimer": BILINGUAL_DISCLAIMER,
        "content_notice": CONTENT_NOTICE,
    }


@compliance_server.tool(
    name="evaluate_state_residency",
    description=(
        "Evaluate individual statutory residency, domicile nexus, and state tax liability "
        "across all 50 US states and District of Columbia. jurisdiction 'CAN' or 'Canada' "
        "('CA' is California) evaluates Canada federal residency instead (factual, deemed "
        "sojourner at 183 days, part-year emigrant or non-resident) and estimates federal Part I "
        "tax in CAD (federal_agi is taxable income, days_in_state days in Canada, tax years "
        "2019-2026); event='emigration' adds the departure tax estimate (ITA s. 128.1)."
    ),
    annotations=ANNOTATION_READ_ONLY,
    tags={"compliance", "states", "residency", "read_only"},
)
def evaluate_state_residency(
    jurisdiction: str,
    days_in_state: int,
    is_domiciled: bool = False,
    maintains_permanent_abode: bool = False,
    federal_agi: float = 0.0,
    filing_status: str = "single",
    age: int = 40,
    retirement_income: float = 0.0,
    capital_gains: Annotated[
        float,
        Field(
            description=(
                "Net capital gain. Maryland applies a 2% surtax on this amount when federal AGI "
                "exceeds $350,000 in tax years 2025-2028 (Act exclusions not modeled). "
                "Washington uses this amount for its capital gains excise tax (after the "
                "year's deduction, and from 2025 the additional tier on gains over "
                "$1,000,000). Ignored for other states."
            )
        ),
    ] = 0.0,
    tax_year: int = 2024,
    has_active_homestead_exemption: bool = False,
    has_active_driver_license: bool = False,
    has_active_voter_registration: bool = False,
    telecommuting_days_out_of_state: int = 0,
    dependents: Annotated[
        int,
        Field(
            description=(
                "Number of dependents claimed. Applies per-dependent exemptions for KS, MS, "
                "OH, GA and UT where a sourced amount exists. Years without one raise when "
                "greater than 0."
            )
        ),
    ] = 0,
    spouse_agi: Annotated[
        float,
        Field(
            description=(
                "The spouse's part of federal_agi on a married-filing-jointly return. Used "
                "only for Mississippi combined returns, where the filing-status exemption "
                "and standard deduction are split evenly between the spouses. Ignored for "
                "other states."
            )
        ),
    ] = 0.0,
    spouse_itemizes: Annotated[
        bool,
        Field(
            description=(
                "Married filing separately only. True when the spouse itemizes on their "
                "separate return. Oregon's standard deduction is then zero (ORS "
                "316.695(1)(c)(F)(i)). A state whose married-filing-separately deduction "
                "is the federal standard deduction is also zero (IRC 63(c)(6)(A)), "
                "including Utah's credit base. South Carolina tax years 2026 and later "
                "do not adopt the federal deduction and ignore this input."
            )
        ),
    ] = False,
    spouse_has_no_gross_income: Annotated[
        bool,
        Field(
            description=(
                "Married filing separately only. True when the spouse has no gross income "
                "and is not anyone's dependent. Michigan then allows one additional "
                "personal exemption (MCL 206.30(2)(a))."
            )
        ),
    ] = False,
    spouse_wa_capital_gains_deduction: Annotated[
        float,
        Field(
            description=(
                "Married filing separately, Washington only. The part of that year's "
                "standard deduction the spouse claims on their separate return. This "
                "return's deduction is the year's amount minus this input (RCW "
                "82.87.060(1)). Must be at least 0 and at most that year's amount."
            )
        ),
    ] = 0.0,
    itemized_deductions: Annotated[
        float,
        Field(
            description=(
                "Utah only. Federal itemized deductions excluding state income tax, which "
                "Utah adds back; that add-back is not computed."
            )
        ),
    ] = 0.0,
    event: Annotated[
        str | None,
        Field(
            description=(
                "Canada (CAN) only: 'emigration' for the year an individual leaves Canada. Adds "
                "the deemed disposition on departure (ITA s. 128.1(4)(b)), the estimated "
                "departure tax and the T1161 reporting test (s. 128.1(9))."
            )
        ),
    ] = None,
    emigration_properties: Annotated[
        list[EmigrationProperty] | None,
        Field(
            description=(
                "Canada emigration only: the property owned immediately before leaving, each "
                "with category, fair_market_value and adjusted_cost_base in CAD."
            )
        ),
    ] = None,
    months_resident_in_last_120: Annotated[
        int | None,
        Field(
            description=(
                "Canada emigration only: months resident in Canada in the 120 months before "
                "leaving. 60 or fewer applies the short-term resident exclusion (ITA "
                "s. 128.1(4)(b)(iv)) to property owned on arrival or inherited since."
            )
        ),
    ] = None,
) -> dict[str, Any]:
    """Evaluate state domicile, presence day counts, and statutory state tax liability."""
    status_key = _filing_key(filing_status)
    _reject_spouse_inputs_outside_mfs(
        status_key,
        spouse_itemizes=spouse_itemizes,
        spouse_has_no_gross_income=spouse_has_no_gross_income,
        spouse_wa_capital_gains_deduction=spouse_wa_capital_gains_deduction,
        jurisdiction=jurisdiction,
    )
    if is_canada(jurisdiction):
        return evaluate_canada(
            RATE_TABLES["CAN"],
            days_in_canada=days_in_state,
            is_domiciled=is_domiciled,
            maintains_permanent_abode=maintains_permanent_abode,
            taxable_income=federal_agi,
            capital_gains=capital_gains,
            tax_year=tax_year,
            has_active_driver_license=has_active_driver_license,
            has_active_voter_registration=has_active_voter_registration,
            event=event,
            emigration_properties=emigration_properties,
            months_resident_in_last_120=months_resident_in_last_120,
            other_inputs={
                "filing_status": filing_status,
                "age": age,
                "retirement_income": retirement_income,
                "has_active_homestead_exemption": has_active_homestead_exemption,
                "telecommuting_days_out_of_state": telecommuting_days_out_of_state,
                "dependents": dependents,
                "spouse_agi": spouse_agi,
                "itemized_deductions": itemized_deductions,
            },
        )
    state = jurisdiction.strip().upper()
    if state not in SUPPORTED_STATE_JURISDICTIONS:
        raise SafetyViolationError(
            f"Unsupported jurisdiction '{jurisdiction}'. Supported states: "
            f"{', '.join(sorted(SUPPORTED_STATE_JURISDICTIONS))}."
        )
    if (
        event is not None
        or emigration_properties is not None
        or months_resident_in_last_120 is not None
    ):
        raise SafetyViolationError(
            "event, emigration_properties and months_resident_in_last_120 apply only to "
            "jurisdiction 'CAN' (Canada)."
        )
    if itemized_deductions > 0.0 and state != "UT":
        raise SafetyViolationError("itemized_deductions applies only to Utah.")
    if days_in_state < 0 or days_in_state > 366:
        raise SafetyViolationError("Day count must be between 0 and 366.")
    if federal_agi < 0:
        raise SafetyViolationError("Federal AGI cannot be negative.")
    if retirement_income < 0:
        raise SafetyViolationError("Retirement income cannot be negative.")
    if capital_gains < 0:
        raise SafetyViolationError("Capital gains cannot be negative.")
    if telecommuting_days_out_of_state < 0:
        raise SafetyViolationError("Telecommuting day count cannot be negative.")
    if dependents < 0:
        raise SafetyViolationError("Dependent count cannot be negative.")
    if spouse_agi < 0:
        raise SafetyViolationError("Spouse AGI cannot be negative.")
    if spouse_agi > federal_agi:
        raise SafetyViolationError("Spouse AGI cannot exceed federal AGI.")
    if itemized_deductions < 0:
        raise SafetyViolationError("Itemized deductions cannot be negative.")

    is_mfj = filing_status.strip().lower() in ("married_joint", "mfj", "married filing jointly")
    if spouse_agi > 0.0 and not is_mfj:
        raise SafetyViolationError("spouse_agi applies only to married filing jointly.")
    # Spouse inputs that changed a deduction or exemption are copied onto the result.
    reported: dict[str, Any] = {}

    # Common domicile audit risk factors
    audit_flags: list[str] = []
    if has_active_homestead_exemption:
        audit_flags.append(
            f"CRITICAL: Active homestead exemption in {state} legally presumes local domicile."
        )
    if has_active_driver_license:
        audit_flags.append(f"Active {state} driver's license indicates continuing residency ties.")
    if has_active_voter_registration:
        audit_flags.append(
            f"Active {state} voter registration is probative evidence of continuing domicile."
        )

    # State-specific statutory determination
    is_resident = False
    statutory_basis = ""
    rate_authority = ""
    rate_desc = ""
    taxable_income = 0.0
    estimated_tax = 0.0
    middle_rate_estimated = False

    if state == "GA":
        statutory_basis = "O.C.G.A. § 48-7-1(10); Ga. Comp. R. & Regs. r. 560-7-3-.01"
        is_resident = (
            is_domiciled
            or days_in_state >= 183
            or (maintains_permanent_abode and days_in_state > 0)
        )
        ga = RATE_TABLES["GA"]
        status = status_key
        standard_ded = _ga_standard_deduction(ga, status, tax_year)
        max_ret = _ga_retirement_cap(ga, age, tax_year)
        ret_excl = min(retirement_income, max_ret)
        rate_authority = "O.C.G.A. § 48-7-20"
        dep_ex = _require_dependent_exemption(ga, tax_year, dependents)
        if GA_FIRST_GRADUATED_YEAR <= tax_year < GA_FLAT_RATE_FIRST_YEAR:
            personal_ex = (
                _extra_amount(ga, "exemption", status, tax_year, "GA")
                if _is_extra(status)
                else float(ga["exemption"][status])
            )
            taxable_income = max(0.0, federal_agi - standard_ded - personal_ex - dep_ex - ret_excl)
            brackets = _extra_rows(ga, "brackets", status, tax_year, "GA")
            rate_desc = (
                _steps_desc(brackets) + _ga_estimate_note(tax_year) + DEPENDENT_EXEMPTION_NOTE
            )
            estimated_tax = _marginal_tax(brackets, taxable_income) if is_resident else 0.0
        else:
            ga_step = _year_step(ga["rates"], tax_year, ga)
            rate = float(ga_step["rate"])
            rate_desc = (
                f"Flat {_pct(rate)} rate ({ga_step['law']})"
                f"{_ga_estimate_note(tax_year)}{DEPENDENT_EXEMPTION_NOTE}"
            )
            taxable_income = max(0.0, federal_agi - standard_ded - dep_ex - ret_excl)
            estimated_tax = round(taxable_income * rate, 2) if is_resident else 0.0
    elif state == "NY":
        statutory_basis = "NY Tax Law § 605(b); 20 NYCRR § 105.20"
        statutory_res = maintains_permanent_abode and days_in_state > 183
        is_resident = is_domiciled or statutory_res
        if not is_resident and telecommuting_days_out_of_state > 0:
            audit_flags.append(
                "NY Convenience of the Employer Rule (20 NYCRR § 132.18): Telecommuting days "
                "outside NY for a NY employer are sourced to NY unless for employer necessity."
            )
        rate_authority = "NY Tax Law § 601"
        ny = RATE_TABLES["NY"]
        rate_desc = _range_desc(ny) + NY_RECAPTURE_NOTE + _outyear_estimate_note("NY", tax_year, ny)
        std_ded = _extra_amount(ny, "deduction", status_key, tax_year, "NY")
        taxable_income = max(0.0, federal_agi - std_ded)
        if is_resident:
            brackets = _extra_rows(ny, "brackets", status_key, tax_year, "NY")
            estimated_tax = _marginal_tax(brackets, taxable_income)
    elif state == "CA":
        statutory_basis = "Cal. Rev. & Tax Code § 17014, § 17016; 18 CCR § 17014"
        presumption_9mo = days_in_state > 270
        if presumption_9mo:
            audit_flags.append(
                "CA RTC § 17016: Presence exceeding 9 months establishes statutory presumption "
                "of California residence."
            )
        is_resident = (
            is_domiciled or presumption_9mo or (days_in_state > 183 and maintains_permanent_abode)
        )
        rate_authority = "Cal. Rev. & Tax Code § 17041"
        ca = RATE_TABLES["CA"]
        ca_brackets = _for_year(ca, "brackets", tax_year)
        # MHST/BHST starts at the single table's top row, the $1,000,000 band (not doubled for MFJ).
        ca_range = {"brackets": ca_brackets}
        # 2025 Form 540 booklet, PDF page 5 (What's New): MHST renamed BHST from 2025.
        ca_surtax_name = (
            "Behavioral Health Services Tax"
            if _schedule_year_used("CA", tax_year) >= 2025
            else "Mental Health Services Tax"
        )
        # The 13.3% sentence is the R&TC 17043 fold-in, present when the top row is 13.3%.
        top = ca_brackets["single"][0]
        fold_in = ""
        if top["rate"] == 0.133:
            fold_in = (
                f" (13.3% is 12.3% plus the 1% {ca_surtax_name} on taxable income "
                f"over ${top['over']:,.0f}, applied once)"
            )
        rate_desc = f"{_range_desc(ca_range)}{fold_in}{_outyear_estimate_note('CA', tax_year, ca)}"
        std_ded = _extra_amount(ca, "deduction", status_key, tax_year, "CA")
        taxable_income = max(0.0, federal_agi - std_ded)
        if is_resident:
            estimated_tax = _marginal_tax(
                _extra_rows(ca, "brackets", status_key, tax_year, "CA"), taxable_income
            )
    elif state == "FL":
        statutory_basis = "Fla. Const. Art. VII § 5; Fla. Stat. § 222.17"
        is_resident = is_domiciled or (maintains_permanent_abode and days_in_state >= 183)
        rate_authority = "Fla. Const. Art. VII § 5"
        rate_desc = "No personal income tax (constitutional prohibition)"
        taxable_income = 0.0
        estimated_tax = 0.0

    elif state == "TX":
        statutory_basis = "Tex. Const. art. VIII § 24-a; Tex. Tax Code § 171.001"
        is_resident = is_domiciled or (maintains_permanent_abode and days_in_state >= 183)
        rate_authority = "Tex. Const. art. VIII § 24-a"
        rate_desc = "No personal income tax (constitutional prohibition)"
        taxable_income = 0.0
        estimated_tax = 0.0

    elif state == "WA":
        statutory_basis = "Wash. Const. art. VII § 1; RCW 82.87.040"
        is_resident = is_domiciled or (maintains_permanent_abode and days_in_state >= 183)
        rate_authority = "RCW 82.87.040"
        wa = RATE_TABLES["WA"]
        cap_gain_ded = float(_for_year(wa, "capital_gains_deduction", tax_year))
        # RCW 82.87.060(1): spouses share one standard deduction, joint or separate.
        # This return keeps the year's amount minus the part the spouse claims.
        if status_key == "mfs":
            if spouse_wa_capital_gains_deduction > cap_gain_ded:
                raise SafetyViolationError(
                    "spouse_wa_capital_gains_deduction cannot exceed that year's "
                    "Washington standard deduction."
                )
            cap_gain_ded -= spouse_wa_capital_gains_deduction
            if spouse_wa_capital_gains_deduction > 0:
                reported["standard_deduction"] = cap_gain_ded
                reported["spouse_wa_capital_gains_deduction"] = spouse_wa_capital_gains_deduction
        rate_desc = (
            f"No ordinary income tax; {_pct(wa['rate'])} excise tax on capital gains over "
            f"the {_money(cap_gain_ded)} deduction"
        )
        taxable_income = max(0.0, capital_gains - cap_gain_ded)
        wa_tax = taxable_income * wa["rate"]
        # From 2025, an additional 2.9% on Washington capital gains (after the deduction)
        # over $1,000,000 (RCW 82.87.040(1)(b)).
        tier = _for_year(wa, "tier", tax_year)
        if tier is not None:
            rate_desc = (
                f"{rate_desc}, plus {_pct(tier['rate'])} on Washington capital gains over "
                f"{_money(tier['over'])}"
            )
            wa_tax += max(0.0, taxable_income - tier["over"]) * tier["rate"]
        estimated_tax = round(wa_tax, 2) if is_resident else 0.0

    elif state == "MA":
        statutory_basis = "M.G.L. c. 62 § 1(f), § 4; Mass. Const. amend. art. XLIV"
        is_resident = is_domiciled or (maintains_permanent_abode and days_in_state > 183)
        rate_authority = "M.G.L. c. 62 § 4 & Fair Share Amendment"
        ma = RATE_TABLES["MA"]
        ma_surtax = _for_year(ma, "surtax", tax_year)
        rate_desc = (
            f"Flat {_pct(ma['rate'])} rate plus {_pct(ma_surtax['rate'])} Fair Share surtax "
            f"on income over {_money(ma_surtax['over'])}"
        )
        std_ded = (
            _extra_amount(ma, "deduction", status_key, tax_year, "MA")
            if _is_extra(status_key)
            else _allowance(ma, is_mfj)
        )
        taxable_income = max(0.0, federal_agi - std_ded)
        if is_resident:
            base_tax = taxable_income * ma["rate"]
            surtax = max(0.0, taxable_income - ma_surtax["over"]) * ma_surtax["rate"]
            estimated_tax = round(base_tax + surtax, 2)

    elif state == "NJ":
        statutory_basis = "N.J.S.A. 54A:1-2, 54A:2-1; N.J.A.C. 18:35-5.2"
        is_resident = is_domiciled or (maintains_permanent_abode and days_in_state > 183)
        if not is_resident and telecommuting_days_out_of_state > 0:
            audit_flags.append(
                "NJ Reciprocal Convenience Rule (P.L. 2023 c. 125): Telecommuting days outside "
                "NJ for a NJ employer are sourced to NJ if employee home state applies a "
                "convenience rule."
            )
        rate_authority = "N.J.S.A. 54A:2-1"
        nj = RATE_TABLES["NJ"]
        rate_desc = _range_desc(nj) + _outyear_estimate_note("NJ", tax_year, nj)
        exemption = _extra_amount(nj, "exemption", status_key, tax_year, "NJ")
        taxable_income = max(0.0, federal_agi - exemption)
        if is_resident:
            brackets = _extra_rows(nj, "brackets", status_key, tax_year, "NJ")
            estimated_tax = _marginal_tax(brackets, taxable_income)
    elif state == "IL":
        statutory_basis = "35 ILCS 5/201, 5/1501(a)(20), 5/301"
        is_resident = is_domiciled or (days_in_state >= 183 and maintains_permanent_abode)
        rate_authority = "35 ILCS 5/201"
        rate_desc = f"Flat {_pct(RATE_TABLES['IL']['rate'])} rate {_FLAT_BY_CONSTITUTION}"
        first_year = _illinois_first_exemption_year(RATE_TABLES["IL"])
        if tax_year < first_year:
            raise SafetyViolationError(
                f"No Illinois exemption figure is on file for tax year {tax_year}; "
                f"the table holds it from tax year {first_year}."
            )
        exemption = _extra_amount(RATE_TABLES["IL"], "exemption", status_key, tax_year, "IL")
        taxable_income = max(0.0, federal_agi - exemption)
        estimated_tax = round(taxable_income * RATE_TABLES["IL"]["rate"], 2) if is_resident else 0.0

    elif state == "PA":
        statutory_basis = "72 P.S. § 7301, 72 P.S. § 7302; 61 Pa. Code § 109.8"
        is_resident = is_domiciled or (maintains_permanent_abode and days_in_state > 183)
        if not is_resident and telecommuting_days_out_of_state > 0:
            audit_flags.append(
                "PA Convenience of the Employer Rule (61 Pa. Code § 109.8): Wages earned while "
                "telecommuting for a Pennsylvania employer are sourced to PA unless remote work "
                "is for the employer's necessity."
            )
        rate_authority = "72 P.S. § 7302"
        rate_desc = f"Flat {_pct(RATE_TABLES['PA']['rate'])} rate {_FLAT_BY_CONSTITUTION}"
        taxable_income = max(0.0, federal_agi)
        estimated_tax = round(taxable_income * RATE_TABLES["PA"]["rate"], 2) if is_resident else 0.0

    elif state == "CT":
        statutory_basis = "Conn. Gen. Stat. §§ 12-700, 12-701, 12-711"
        is_resident = is_domiciled or (maintains_permanent_abode and days_in_state > 183)
        if not is_resident and telecommuting_days_out_of_state > 0:
            audit_flags.append(
                "CT Reciprocal Convenience Rule (Conn. Gen. Stat. § 12-711): Nonresident "
                "telecommuting wages are sourced to CT if employee's resident state applies "
                "a convenience rule."
            )
        rate_authority = "Conn. Gen. Stat. § 12-700"
        ct = RATE_TABLES["CT"]
        rate_desc = _range_desc(ct) + _outyear_estimate_note("CT", tax_year, ct)

        def _ct_cell(base: str) -> Any:
            if not _is_extra(status_key):
                return ct[base][status_key]
            return _alias_cell(_extra_table(ct, base, status_key, tax_year, "CT"), status_key)

        exemption = _ct_exemption(_ct_cell("exemption"), federal_agi)
        line3 = max(0.0, federal_agi - exemption)
        taxable_income = line3
        if is_resident:
            initial = _marginal_tax(_ct_cell("brackets"), line3)
            addback = _ct_phase_out_addback(_ct_cell("phase_out_addback"), federal_agi)
            recapture = _ct_tax_recapture(_ct_cell("tax_recapture"), federal_agi)
            line7 = round(initial + addback + recapture, 2)
            decimal = _ct_personal_credit(_ct_cell("personal_tax_credit"), federal_agi)
            credit = round(line7 * decimal, 2)
            estimated_tax = round(line7 - credit, 2)
    elif state == "NC":
        statutory_basis = "N.C. Gen. Stat. §§ 105-153.3, 105-153.7"
        is_resident = is_domiciled or (days_in_state > 183)
        rate_authority = "N.C. Gen. Stat. § 105-153.7"
        nc_step = _year_step(RATE_TABLES["NC"]["rates"], tax_year, RATE_TABLES["NC"])
        nc_rate = float(nc_step["rate"])
        rate_desc = str(nc_step["rate_desc"])
        exemption = (
            _extra_amount(RATE_TABLES["NC"], "exemption", status_key, tax_year, "NC")
            if _is_extra(status_key)
            else _allowance(RATE_TABLES["NC"], is_mfj)
        )
        taxable_income = max(0.0, federal_agi - exemption)
        estimated_tax = round(taxable_income * nc_rate, 2) if is_resident else 0.0

    elif state == "VA":
        statutory_basis = "Va. Code Ann. §§ 58.1-302, 58.1-320, 58.1-342"
        is_resident = is_domiciled or days_in_state > 183
        rate_authority = "Va. Code Ann. § 58.1-320"
        va = RATE_TABLES["VA"]
        rate_desc = _range_desc({"brackets": _for_year(va, "brackets", tax_year)})
        # Va. Code § 58.1-322.03 sets the standard deduction by year; the unsuffixed
        # amount is the pre-2019 figure and each deduction_YYYY applies from that year.
        standard_ded = _extra_amount(va, "deduction", status_key, tax_year, "VA")
        taxable_income = max(0.0, federal_agi - standard_ded)
        if is_resident:
            brackets = _extra_rows(va, "brackets", status_key, tax_year, "VA")
            estimated_tax = _cumulative_tax(brackets, taxable_income)

    elif state == "MD":
        statutory_basis = "Md. Code Ann., Tax-Gen. §§ 10-101, 10-105, 10-106"
        is_resident = is_domiciled or (maintains_permanent_abode and days_in_state >= 183)
        if is_resident:
            audit_flags.append(
                "MD County Piggyback Tax (Tax-Gen. § 10-106): Maryland residents are subject "
                "to an additional mandatory local income tax between 2.25% and 3.20%."
            )
        rate_authority = "Md. Code Ann., Tax-Gen. § 10-105"
        md = RATE_TABLES["MD"]
        md_year = {
            "standard_deduction": _for_year(md, "standard_deduction", tax_year),
            "personal_exemption": _for_year(md, "personal_exemption", tax_year),
            "brackets": _for_year(md, "brackets", tax_year),
        }
        md_surtax = _for_year(md, "capital_gains_surtax", tax_year)
        surtax_note = ""
        if isinstance(md_surtax, dict) and tax_year <= int(md_surtax["through_year"]):
            surtax_note = (
                f"; plus {_pct(md_surtax['rate'])} on net capital gain when federal AGI "
                f"exceeds {_money(md_surtax['fagi_over'])} (tax years through "
                f"{int(md_surtax['through_year'])}; Act exclusions not modeled)"
            )
        rate_desc = (
            f"{_range_desc(md_year, 'Graduated state brackets')} "
            f"plus county piggyback tax (2.25%-3.20%){surtax_note}"
            f"{_outyear_estimate_note('MD', tax_year, md)}"
        )
        md_ded = md_year["standard_deduction"]
        status = status_key
        if _is_extra(status):
            md_ded = _extra_table(md, "standard_deduction", status, tax_year, "MD")
            personal_info = {
                "personal_exemption": _extra_table(md, "personal_exemption", status, tax_year, "MD")
            }
        else:
            personal_info = md_year
        if not _is_extra(status) and (
            status not in md_ded["maximum"] or status not in md_ded["minimum"]
        ):
            raise SafetyViolationError(
                f"No sourced standard deduction value exists for tax year {tax_year} "
                f"({status}). The source states the single amount and does not state "
                "the joint amount."
            )
        if _is_extra(status):
            max_ded = float(_alias_cell(md_ded["maximum"], status))
            min_ded = float(_alias_cell(md_ded["minimum"], status))
        else:
            max_ded = float(md_ded["maximum"][status])
            min_ded = float(md_ded["minimum"][status])
        standard_ded = min(max_ded, max(min_ded, federal_agi * md_ded["percent_of_agi"]))
        personal_ex = _md_personal_exemption(
            personal_info,
            is_mfj,
            federal_agi,
            status=status,
        )
        taxable_income = max(0.0, federal_agi - standard_ded - personal_ex)
        if is_resident:
            brackets = _extra_rows(md, "brackets", status, tax_year, "MD")
            estimated_tax = _marginal_tax(brackets, taxable_income)
            if (
                isinstance(md_surtax, dict)
                and tax_year <= int(md_surtax["through_year"])
                and federal_agi > float(md_surtax["fagi_over"])
                and capital_gains > 0.0
            ):
                estimated_tax = round(
                    estimated_tax + capital_gains * float(md_surtax["rate"]),
                    2,
                )
    elif state == "CO":
        statutory_basis = "Colo. Rev. Stat. §§ 39-22-103, 39-22-104"
        is_resident = is_domiciled or (maintains_permanent_abode and days_in_state > 183)
        rate_authority = "Colo. Rev. Stat. § 39-22-104"
        co_step = _year_step(RATE_TABLES["CO"]["rates"], tax_year, RATE_TABLES["CO"])
        co_rate = float(co_step["rate"])
        rate_desc = f"{co_step['rate_desc']}{_co_estimate_note(tax_year, co_rate)}"
        standard_ded = (
            _extra_amount(RATE_TABLES["CO"], "deduction", status_key, tax_year, "CO")
            if _is_extra(status_key)
            else _allowance(RATE_TABLES["CO"], is_mfj, tax_year, filing_status)
        )
        # IRC 63(c)(6)(A): a separate return's federal standard deduction is zero when
        # either spouse itemizes. Colorado tax is based on federal taxable income.
        if (
            status_key == "mfs"
            and spouse_itemizes
            and _mfs_cell_is_federal_standard(RATE_TABLES["CO"], "deduction", tax_year)
        ):
            standard_ded = 0.0
            _note_spouse_itemizes(reported, standard_ded)
            rate_desc += " IRC 63(c)(6)(A) sets the federal standard deduction to zero."
        taxable_income = max(0.0, federal_agi - standard_ded)
        estimated_tax = round(taxable_income * co_rate, 2) if is_resident else 0.0

    elif state == "AZ":
        statutory_basis = "A.R.S. §§ 43-104, 43-1011"
        is_resident = (
            is_domiciled
            or days_in_state > 270
            or (maintains_permanent_abode and days_in_state > 183)
        )
        if not is_resident and 183 < days_in_state <= 270:
            audit_flags.append(
                "AZ Rebuttable Presumption (A.R.S. § 43-104): Aggregate presence over 9 months "
                "creates a statutory presumption of residency; 183+ days with local ties invites "
                "audit scrutiny."
            )
        rate_authority = "A.R.S. § 43-1011"
        az = RATE_TABLES["AZ"]
        # ``rate_YYYY`` is the flat rate from that year on. A not_recorded marker for an
        # earlier graduated year refuses the call instead of applying the flat rate.
        az_rate = float(_for_year(az, "rate", tax_year))
        rate_desc = f"Flat {_pct(az_rate)} rate (SB 1828)"
        standard_ded = (
            _extra_amount(az, "deduction", status_key, tax_year, "AZ")
            if _is_extra(status_key)
            else _allowance(az, is_mfj, tax_year, filing_status)
        )
        # IRC 63(c)(6)(A), on top of Arizona's federal standard deduction.
        if (
            status_key == "mfs"
            and spouse_itemizes
            and _mfs_cell_is_federal_standard(az, "deduction", tax_year)
        ):
            standard_ded = 0.0
            _note_spouse_itemizes(reported, standard_ded)
            rate_desc += " IRC 63(c)(6)(A) sets the federal standard deduction to zero."
        taxable_income = max(0.0, federal_agi - standard_ded)
        estimated_tax = round(taxable_income * az_rate, 2) if is_resident else 0.0

    elif state == "OH":
        statutory_basis = "Ohio Rev. Code §§ 5747.02, 5747.24"
        is_resident = is_domiciled or days_in_state >= 213
        if not is_domiciled and 183 <= days_in_state <= 212:
            audit_flags.append(
                "OH Bright-Line Contact Period Rule (R.C. § 5747.24): Taxpayer with <= 212 contact "
                "periods must file Form IT-NRS Non-Ohio Domicile Affidavit by October 15 to secure "
                "non-residency presumption."
            )
        rate_authority = "Ohio Rev. Code § 5747.02"
        oh_brackets = _extra_rows(RATE_TABLES["OH"], "brackets", status_key, tax_year, "OH")
        rate_desc = (
            _steps_desc(oh_brackets)
            + _outyear_estimate_note("OH", tax_year, RATE_TABLES["OH"])
            + OH_MAGI_NOTE
            + DEPENDENT_EXEMPTION_NOTE
        )
        personal_exemption = _oh_personal_exemption(
            RATE_TABLES["OH"],
            is_mfj,
            federal_agi,
            tax_year,
            dependents,
            status=status_key,
        )
        taxable_income = max(0.0, federal_agi - personal_exemption)
        if is_resident:
            estimated_tax = _cumulative_tax(oh_brackets, taxable_income)

    else:
        info = STATE_REGISTRY[state]
        statutory_basis = str(info["statutory_basis"])
        rate_authority = str(info["rate_authority"])
        rate_desc = str(_for_year(info, "rate_desc", tax_year)) + _outyear_estimate_note(
            state, tax_year, info
        )
        day_threshold = int(info.get("day_threshold", 183))
        requires_abode = bool(info.get("requires_abode", True))
        inclusive_threshold = bool(info.get("inclusive_threshold", False))

        presence_met = (
            days_in_state >= day_threshold if inclusive_threshold else days_in_state > day_threshold
        )
        if requires_abode:
            is_resident = is_domiciled or (presence_met and maintains_permanent_abode)
        else:
            is_resident = is_domiciled or presence_met

        if state in ("DE", "NE") and telecommuting_days_out_of_state > 0:
            basis_prefix = statutory_basis.split(";")[0]
            audit_flags.append(
                f"{state} Convenience of the Employer Doctrine ({basis_prefix}): "
                f"Wage income allocated to {state} unless remote work is for employer necessity."
            )
        if state == "IN":
            audit_flags.append(
                "IN Local Income Tax (LIT, Ind. Code § 6-3.6): County income taxes range "
                "from 0.5% to 3.0% in addition to state base rate."
            )
        if state == "LA":
            if tax_year == 2026:
                audit_flags.append(
                    "LA Standard Deduction (Act 11 of 2024 / RIB 26-019): Adjusted for CPI-U "
                    "inflation to $12,838 single / $25,676 joint for 2026."
                )
            elif tax_year >= 2027:
                rate_desc = (
                    f"{rate_desc} [PROVISIONAL: 2027+ standard deduction pending statutory CPI-U]"
                )
                audit_flags.append(
                    "LA Standard Deduction (Act 11 of 2024): 2027+ estimates are provisional "
                    "and use the 2026 baseline ($12,838 / $25,676) pending annual CPI-U release."
                )

        # Year-aware regime selection. A marker names the requested year, not the
        # ``regime_2025`` key a later year still reads.
        _refuse_if_marked(info, "regime", tax_year)
        if tax_year >= 2025 and "regime_2025" in info:
            regime = str(info["regime_2025"])
        else:
            regime = str(info["regime"])

        # Year-aware standard deduction and personal exemption. A year before the
        # first sourced ``_YYYY`` value fails instead of borrowing a later year.
        if regime == "none" and _is_extra(status_key):
            # A zero-tax year still refuses when single would refuse (a not_recorded
            # marker). It does not require a head-of-household column.
            _sourced_registry_amount(info, "deduction_single", False, tax_year)
            _sourced_registry_amount(info, "exemption_single", False, tax_year)
            ded = 0.0
            exemption = 0.0
        elif _is_extra(status_key):
            if any(key.startswith("deduction_") for key in info):
                ded = _extra_scalar(info, "deduction", status_key, tax_year, state)
            else:
                ded = 0.0
            if any(key.startswith("exemption_") for key in info):
                exemption = _extra_scalar(info, "exemption", status_key, tax_year, state)
            else:
                exemption = 0.0
        else:
            ded = _sourced_registry_amount(
                info, f"deduction_{_status(is_mfj)}", is_mfj, tax_year, filing_status
            )
            exemption = _sourced_registry_amount(
                info, f"exemption_{_status(is_mfj)}", is_mfj, tax_year
            )
        # South Carolina 2026+ replaces the federal deduction. Act 110 § 2 does not
        # adopt IRC 63(b) through (g), so spouse_itemizes does not zero this amount.
        if state == "SC" and tax_year >= 2026:
            ded = _south_carolina_sciad(
                info, _sciad_column(filing_status, status_key), tax_year, federal_agi
            )
            rate_desc += (
                " The South Carolina Income Adjusted Deduction "
                "(S.C. Code § 12-6-1140(15)) replaces the federal standard deduction."
            )
        elif (
            status_key == "mfs"
            and spouse_itemizes
            and _mfs_cell_is_federal_standard(info, "deduction", tax_year)
        ):
            ded = 0.0
            _note_spouse_itemizes(reported, ded)
            rate_desc += " IRC 63(c)(6)(A) sets the federal standard deduction to zero."
        # 2024 and 2025 OR-40 Chart J covers joint, head of household, and a
        # qualifying surviving spouse. The unsuffixed joint brackets apply from
        # the first pinned year on, the same carry _for_year uses. Earlier years
        # have no pinned Chart J line, so they stay on single.
        or_chart_j = (
            state == "OR"
            and tax_year >= 2024
            and _compact_status(filing_status) in _SURVIVING_SPOUSE
        )
        if or_chart_j:
            ded = _sourced_registry_amount(info, "deduction_mfj", True, tax_year)
        if state == "OR" and status_key == "mfs":
            # ORS 316.695(1)(c)(B)(iii) indexes the separate-return deduction with single.
            # Subparagraph (F)(i) makes it zero when the other spouse itemizes.
            if spouse_itemizes:
                ded = 0.0
            reported["standard_deduction"] = ded
            reported["spouse_itemizes"] = spouse_itemizes
            rate_desc += (
                " ORS 316.695: married filing separately uses the single standard "
                "deduction, or zero when the spouse itemizes."
            )
        if state == "MI" and status_key == "mfs":
            # MCL 206.30(2)(a): one personal exemption, plus the spouse's when the
            # spouse has no gross income and is not another taxpayer's dependent.
            if spouse_has_no_gross_income:
                ded += _sourced_registry_amount(info, "deduction_single", False, tax_year)
            reported["personal_exemption"] = ded
            reported["spouse_has_no_gross_income"] = spouse_has_no_gross_income
            rate_desc += (
                " MCL 206.30(2)(a): one personal exemption, plus the spouse's when "
                "the spouse has no gross income and is not a dependent."
            )
        # 2022-2024 Louisiana tables tax the income and credit the exemption at the
        # lowest rate. 2025+ keeps the standard deduction. Earlier years stay refused.
        la_credit = state == "LA" and 2022 <= tax_year <= 2024
        la_exemption = ded if la_credit else 0.0
        if la_credit:
            ded = 0.0
            rate_desc += (
                " The combined personal exemption and standard deduction is a "
                "nonrefundable credit at the lowest bracket rate."
            )
        dep_ex = 0.0
        if state in ("KS", "MS"):
            dep_ex = _require_dependent_exemption(info, tax_year, dependents)
        col_a: float | None = None
        col_b: float | None = None
        if state == "MS" and spouse_agi > 0.0 and is_mfj:
            # Combined return: each column gets half the filing-status exemption and
            # standard deduction (Form 80-105 allows any split; this is the even split).
            # Dependent exemptions ($1,500 each) go to the taxpayer column.
            taxpayer_agi = federal_agi - spouse_agi
            half_ded = ded / 2.0
            half_ex = exemption / 2.0
            col_a = max(0.0, taxpayer_agi - half_ded - half_ex - dep_ex)
            col_b = max(0.0, spouse_agi - half_ded - half_ex)
            taxable_income = col_a + col_b
        else:
            taxable_income = max(0.0, federal_agi - ded - exemption - dep_ex)

        if regime == "none":
            taxable_income = 0.0
            estimated_tax = 0.0
        elif regime == "graduated" and "brackets" in info:
            bracket_status = "mfj" if or_chart_j else status_key
            brackets = _extra_brackets(info, bracket_status, tax_year, state)
            if (
                state == "MS"
                and spouse_agi > 0.0
                and is_mfj
                and col_a is not None
                and col_b is not None
            ):
                # Each spouse's column gets its own schedule (including the $10,000 zero band).
                estimated_tax = (
                    _marginal_tax(brackets, col_a) + _marginal_tax(brackets, col_b)
                    if is_resident
                    else 0.0
                )
            else:
                if la_credit:
                    estimated_tax = (
                        _la_exemption_credit_tax(brackets, taxable_income, la_exemption)
                        if is_resident
                        else 0.0
                    )
                else:
                    tax_on = _chart_or_marginal_tax if state == "OR" else _marginal_tax
                    estimated_tax = tax_on(brackets, taxable_income) if is_resident else 0.0
                if (
                    is_resident
                    and not la_credit
                    and _under_zero_liability(
                        info, is_mfj, taxable_income, tax_year, status=status_key, state=state
                    )
                ):
                    estimated_tax = 0.0
        elif regime == "flat":
            # ``rate_<YYYY>`` holds the rate from that tax year on; the unsuffixed
            # rate covers the years before the first suffix.
            flat_rate = float(_for_year(info, "rate", tax_year) or 0.0)
            estimated_tax = round(taxable_income * flat_rate, 2) if is_resident else 0.0
        else:  # graduated
            _refuse_if_marked(info, "top_bracket", tax_year)
            _refuse_if_marked(info, "zero_bracket", tax_year)
            if _is_extra(status_key):
                top_bracket = _extra_scalar(info, "top_bracket", status_key, tax_year, state)
                zero_bracket = _extra_scalar(info, "zero_bracket", status_key, tax_year, state)
            else:
                if tax_year >= 2025 and (
                    "top_bracket_mfj_2025" in info if is_mfj else "top_bracket_single_2025" in info
                ):
                    tb_key = "top_bracket_mfj_2025" if is_mfj else "top_bracket_single_2025"
                else:
                    tb_key = "top_bracket_mfj" if is_mfj else "top_bracket_single"
                top_bracket = float(info.get(tb_key, 0.0))
                if tax_year >= 2025 and (
                    "zero_bracket_mfj_2025" in info
                    if is_mfj
                    else "zero_bracket_single_2025" in info
                ):
                    zb_key = "zero_bracket_mfj_2025" if is_mfj else "zero_bracket_single_2025"
                else:
                    zb_key = "zero_bracket_mfj" if is_mfj else "zero_bracket_single"
                zero_bracket = float(info.get(zb_key, 0.0))
            top_rate = float(info.get("top_rate", 0.0))
            mid_rate = float(info["middle_rate"])
            if is_resident:
                if taxable_income <= zero_bracket:
                    estimated_tax = 0.0
                elif taxable_income > top_bracket:
                    base_est = (top_bracket - zero_bracket) * mid_rate
                    estimated_tax = round(base_est + top_rate * (taxable_income - top_bracket), 2)
                else:
                    estimated_tax = round((taxable_income - zero_bracket) * mid_rate, 2)
            else:
                estimated_tax = 0.0

        if "credit_rate" in info and is_resident:
            ut_dep = 0.0
            ut_itemized = None
            if state == "UT":
                ut_dep = _require_dependent_exemption(info, tax_year, dependents)
                if itemized_deductions > 0.0:
                    ut_itemized = itemized_deductions
                elif (
                    status_key == "mfs"
                    and spouse_itemizes
                    and _mfs_cell_is_federal_standard(info, "credit_base", tax_year)
                ):
                    # IRC 63(c)(6)(A): the federal standard deduction credit base is zero.
                    # Itemized deductions, when passed, stay the credit base instead.
                    ut_itemized = 0.0
                    _note_spouse_itemizes(reported, 0.0)
                    rate_desc += " IRC 63(c)(6)(A) sets the federal standard deduction to zero."
            credit = _registry_credit(
                info,
                is_mfj,
                taxable_income,
                tax_year,
                credit_base_override=ut_itemized,
                dependent_exemption_total=ut_dep,
                status=status_key,
                state=state,
                filing_status=filing_status,
            )
            estimated_tax = max(0.0, round(estimated_tax - credit, 2))

    if _is_extra(status_key) and state in {"AL", "WI"}:
        rate_desc += (
            " The standard deduction stored is the maximum; the income phase-down is not modeled."
        )
    if state in FEDERAL_FIGURE_STATES:
        rate_desc += _federal_past_table_note(tax_year)

    tax_computation: dict[str, Any] = {
        "taxable_net_income": taxable_income,
        "estimated_state_tax": estimated_tax,
        "is_estimate": True,
        "estimate_note": ESTIMATE_NOTE,
        "rate_description": rate_desc,
        "statutory_rate_authority": rate_authority,
        "middle_rate_is_estimate": middle_rate_estimated,
    }
    if reported:
        tax_computation.update(reported)
    return {
        "status": "success",
        "jurisdiction": state,
        "tax_year": tax_year,
        "is_resident": is_resident,
        "residency_tests": {
            "domicile_satisfied": is_domiciled,
            "days_in_state": days_in_state,
            "maintains_permanent_abode": maintains_permanent_abode,
            "statutory_basis": statutory_basis,
        },
        "domicile_audit_risk": {
            "risk_level": "high" if audit_flags else "standard",
            "flags": audit_flags,
        },
        "tax_computation": tax_computation,
        "disclaimer": BILINGUAL_DISCLAIMER,
        "content_notice": CONTENT_NOTICE,
    }


@compliance_server.prompt("cross_border_tax_analysis")
def cross_border_tax_analysis(taxpayer_scenario: str) -> str:
    """Generate structured analytical prompt for dual-jurisdiction US and PR tax analysis."""
    return f"""You are a research assistant for cross-border tax law. You help organize
statutory research; you do not give legal or tax advice. Outline the research questions for
the following taxpayer scenario involving US federal tax law and Puerto Rico statutes:

SCENARIO:
{taxpayer_scenario}

ANALYTICAL FRAMEWORK:
1. Determine bona fide residency under 26 U.S.C. § 937 and 26 CFR § 1.937-1.
2. Evaluate applicability of the federal income exclusion under 26 U.S.C. § 933.
3. Sourcing determination: Apply 26 U.S.C. § 937(b) and 26 CFR § 1.937-2 (10-year rule).
4. Local PR tax incentives: Apply Puerto Rico Incentives Code (Ley 60-2019, Chapter 2/3).
5. Federal filing obligations: Assess required IRS reporting (Form 8898, Form 1040, Form 8960).

Cite all operative code sections and regulations precisely. State that the result is
research for reference only, not legal or tax advice, and that a licensed professional
should review it. / Indique que el resultado es investigación de referencia únicamente, no
asesoramiento legal ni contributivo, y que un profesional licenciado debe revisarlo.
"""
