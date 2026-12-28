"""Small, database-independent examples for the rendered HTML queries."""
import pytest

from tests.html_query import assert_section_purposes, asset_tags, filter_group, legend_texts, linked_cells


def test_legends_keep_order_duplicates_and_exact_decoded_text():
    page = """<fieldset><legend>Reset password</legend></fieldset>
              <fieldset><legend id="invite"> Invitation </legend></fieldset>
              <fieldset><legend>Invitation</legend></fieldset>
              <fieldset><legend><b>Mail</b> &amp; SMS</legend></fieldset>"""
    assert legend_texts(page) == ["Reset password", "Invitation", "Invitation", "Mail & SMS"]
    assert "Software" not in legend_texts("<p>Software</p><fieldset><legend>Software tools</legend></fieldset>")


@pytest.mark.parametrize("content", [
    "<label>Invitation</label>", "<div><legend>Invitation</legend></div>",
    "<legend></legend>", "<input><legend>Invitation</legend>",
    "<legend>Invitation</legend><legend>Other</legend>",
])
def test_bad_group_labels_cannot_pass(content):
    page = f'<fieldset>{content}<p class="form-purpose">Send a link</p></fieldset>'
    with pytest.raises(AssertionError):
        assert_section_purposes(page)


def test_each_purpose_belongs_immediately_after_its_own_legend():
    first = '<fieldset><legend>One</legend><p class="help form-purpose">First</p></fieldset>'
    second = '<fieldset><legend>Two</legend>\n<p class="form-purpose">Second</p></fieldset>'
    assert_section_purposes(first + second)
    for broken in (second.replace("<p", "<input><p"), second.replace("form-purpose", "help"),
                   second.replace("<legend>Two</legend>", ""), second.replace("Second", "")):
        with pytest.raises(AssertionError):
            assert_section_purposes(first + broken)


def test_only_the_nested_tag_picker_is_exempt_from_a_section_purpose():
    page = """<fieldset><legend>Notes</legend><p class="form-purpose">Notes and tags</p>
              <fieldset id="tags"><legend id="tags-legend">Tags</legend></fieldset></fieldset>"""
    assert_section_purposes(page)
    with pytest.raises(AssertionError):
        assert_section_purposes(page.replace('id="tags"', 'id="other"'))


def test_filter_group_requires_a_matching_label_in_the_values_form():
    page = """<form data-builder-values class="fb-values" action="/assets" method="get">
              <fieldset><legend class="visually-hidden">Rack is</legend>
              <label for="v"><input name="cf_rack" id="v" type="checkbox" value="A2" checked>A2</label>
              </fieldset></form>"""
    assert filter_group(page, "Rack is").xpath(".//input[@checked]/@value") == ["A2"]
    for broken in (page.replace('for="v"', 'for="wrong"'), page.replace("Rack is", "Rack is not"),
                   page.replace("data-builder-values", "data-other")):
        with pytest.raises(AssertionError):
            filter_group(broken, "Rack is")


def test_asset_tags_preserve_duplicates_order_and_cell_context():
    row = '<tr><td class="c-tag"><b class="tag"> HW-000002 </b></td><td>HW-000003</td></tr>'
    page = '<table class="list list--assets"><tbody>' + row + row.replace("002", "001") + row + "</tbody></table>"
    assert asset_tags(page) == ["HW-000002", "HW-000001", "HW-000002"]
    assert asset_tags("<p>No assets match these filters</p>") == []
    for broken in (page.replace("HW-000002", "HW-2"), page.replace("c-tag", "c-tags"),
                   page.replace('class="tag"', 'class="other"'), page.replace("</b>", "</b> extra")):
        with pytest.raises(AssertionError):
            asset_tags(broken)


def test_device_count_follows_its_column_and_exact_link():
    page = """<table class="software">
      <thead><tr><th scope="col">Software</th><th scope="col">Installed on</th></tr></thead>
      <tbody>
        <tr><td><a href="/assets/10">Other</a></td><td>3 devices</td></tr>
        <tr><td><a href="/assets/1">Denied</a></td><td><strong>1</strong>   device</td></tr>
      </tbody></table>"""

    def count(html):
        return linked_cells(html, "software", "/assets/1")["Installed on"]

    assert count(page) == "1 device"
    swapped = page.replace("3 devices", "1 device").replace("<strong>1</strong>   device", "3 devices")
    assert count(swapped) == "3 devices"
    for broken in (page.replace("/assets/10", "/assets/1"), page.replace("/assets/1", "/assets/2"),
                   page.replace('scope="col"', 'scope="row"'), page.replace("Installed on", "Software")):
        with pytest.raises(AssertionError):
            count(broken)
