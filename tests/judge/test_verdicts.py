from clern.judge.verdicts import Verdict


def test_codes_are_the_member_names() -> None:
    assert [v.value for v in Verdict] == [
        "OK",
        "WA",
        "PE",
        "CE",
        "RE",
        "TL",
        "ML",
        "OL",
        "RV",
        "SAN",
        "IE",
    ]
    assert all(v.name == v.value for v in Verdict)


def test_is_a_string() -> None:
    assert Verdict("SAN") is Verdict.SAN
    assert f"{Verdict.WA}" == "WA"
