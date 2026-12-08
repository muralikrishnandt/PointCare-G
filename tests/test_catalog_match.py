"""Dropdown catalog matching (sex / household)."""

from __future__ import annotations

from app.catalog_match import match_catalog_option
from app.form_options import CONTACT_METHODS, HOUSEHOLD_ROLES, SEX_OPTIONS


def test_sex_male_variants():
    for spoken in ("male", "Male", "mail", "man", "boy", "I am male", "male."):
        assert match_catalog_option(spoken, SEX_OPTIONS) == "Male", spoken


def test_sex_female_not_confused_with_male():
    assert match_catalog_option("female", SEX_OPTIONS) == "Female"
    assert match_catalog_option("woman", SEX_OPTIONS) == "Female"
    # Substring trap: "male" is inside "female" — must still be Female.
    assert match_catalog_option("she is female", SEX_OPTIONS) == "Female"
    # ASR often splits female as "fee male" / "fee mail".
    assert match_catalog_option("fee male", SEX_OPTIONS) == "Female"
    assert match_catalog_option("fee mail", SEX_OPTIONS) == "Female"
    assert match_catalog_option("females", SEX_OPTIONS) == "Female"
    assert match_catalog_option("sex is female", SEX_OPTIONS) == "Female"


def test_sex_other():
    assert match_catalog_option("other", SEX_OPTIONS) == "Other"


def test_household_child_variants():
    for spoken in (
        "child",
        "Child",
        "child.",
        "a child",
        "they are a child",
        "children",
        "kid",
        "kids",
        "son",
        "daughter",
        "um child",
    ):
        assert match_catalog_option(spoken, HOUSEHOLD_ROLES) == "Child", spoken


def test_household_head_of_household_variants():
    for spoken in (
        "head of household",
        "Head of Household",
        "head of the household",
        "he's head of household",
        "they are the head of household",
        "household head",
        "head household",
        "HOH",
        "hoh",
        "head of house",
        "head of house hold",
    ):
        assert (
            match_catalog_option(spoken, HOUSEHOLD_ROLES) == "Head of Household"
        ), spoken


def test_household_other_roles():
    assert match_catalog_option("spouse", HOUSEHOLD_ROLES) == "Spouse"
    assert match_catalog_option("wife", HOUSEHOLD_ROLES) == "Spouse"
    assert match_catalog_option("domestic partner", HOUSEHOLD_ROLES) == "Domestic Partner"
    assert match_catalog_option("partner", HOUSEHOLD_ROLES) == "Domestic Partner"
    assert match_catalog_option("non-dependent", HOUSEHOLD_ROLES) == "Non-Dependent"
    assert match_catalog_option("non dependent", HOUSEHOLD_ROLES) == "Non-Dependent"
    assert match_catalog_option("other dependent", HOUSEHOLD_ROLES) == "Other Dependent"


def test_household_role_beats_nearby_skip_words():
    # Clear role words must win even if skip-ish filler appears nearby.
    assert (
        match_catalog_option("child I guess", HOUSEHOLD_ROLES) == "Child"
    )
    assert (
        match_catalog_option("head of household please", HOUSEHOLD_ROLES)
        == "Head of Household"
    )


def test_preferred_contact_method_variants():
    cases = {
        "Email": ("email", "e-mail", "Email please"),
        "SMS": ("sms", "text", "text message", "texting"),
        "Cell Phone": (
            "cell",
            "cell phone",
            "mobile",
            "mobile phone",
            "cellphone",
            "sell phone",
            "self phone",
            "cellular",
            "cellular phone",
            "my cell phone",
        ),
        "Home Phone": ("home phone", "home"),
        "Mail Delivery": ("mail delivery", "mail", "postal"),
        "Not Available": ("not available", "unavailable", "none"),
    }
    for expected, spokens in cases.items():
        for spoken in spokens:
            assert (
                match_catalog_option(spoken, CONTACT_METHODS) == expected
            ), spoken


def test_sex_mail_still_male_not_mail_delivery():
    assert match_catalog_option("mail", SEX_OPTIONS) == "Male"
    assert match_catalog_option("mail", CONTACT_METHODS) == "Mail Delivery"
