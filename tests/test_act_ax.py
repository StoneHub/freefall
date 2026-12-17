from types import SimpleNamespace

from freefall.act.ax import AXElement, _describe


def _fake_as(attrs: dict[str, object]):
    seen: list[str] = []

    def copy_attr(_elem, name, _unused):
        seen.append(name)
        if name in attrs:
            return 0, attrs[name]
        return -25212, None

    return SimpleNamespace(AXUIElementCopyAttributeValue=copy_attr), seen


def test_describe_skips_axvalue_for_secure_subrole():
    marker = "fixture-entry-9182"
    fake, seen = _fake_as(
        {
            "AXRole": "AXTextField",
            "AXSubrole": "AXSecureTextField",
            "AXValue": marker,
        }
    )
    el = _describe(fake, object())
    assert el.is_secure
    assert "AXValue" not in seen
    assert el.value == ""
    assert marker not in el.label()


def test_describe_skips_axvalue_for_secure_role():
    marker = "fixture-entry-9183"
    fake, seen = _fake_as(
        {
            "AXRole": "AXSecureTextField",
            "AXValue": marker,
        }
    )
    el = _describe(fake, object())
    assert el.is_secure
    assert "AXValue" not in seen
    assert el.value == ""
    assert marker not in el.label()


def test_label_omits_value_when_secure_element_constructed_directly():
    marker = "fixture-entry-9184"
    el = AXElement(role="AXTextField", value=marker, subrole="AXSecureTextField")
    assert marker not in el.label()
    assert el.label() == "TextField ''"


def test_describe_reads_axvalue_for_plain_text_field():
    fake, seen = _fake_as({"AXRole": "AXTextField", "AXValue": "search query"})
    el = _describe(fake, object())
    assert not el.is_secure
    assert "AXValue" in seen
    assert el.value == "search query"
