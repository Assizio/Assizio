"""Regression tests for review G6: front-end JavaScript.

A pytest run has no browser, so — exactly as tests/test_help_and_js.py and
tests/test_review_pass5.py already do — these read the JS source and assert on the
structure each fix introduced. Every slice is taken between two markers so an
assertion cannot be satisfied by unrelated code elsewhere in the file.

The behaviour itself is checked in a browser (the 1.1.2 review, G6.4).
"""

from __future__ import annotations

from pathlib import Path

JS = Path(__file__).resolve().parent.parent / "app" / "static" / "js"


def _js(name: str) -> str:
    return (JS / name).read_text(encoding="utf-8")


def _between(src: str, start: str, end: str) -> str:
    """One region of a JS file, from the first `start` marker up to the next `end` marker."""
    start_index = src.index(start)
    return src[start_index : src.index(end, start_index + len(start))]


# ------------------------------------------------ G6.1 quick-add.js: no double POST
def test_quick_add_disables_save_while_the_post_is_in_flight():
    """Pins: nothing was disabled during the fetch, so a double-clicked Save POSTed twice."""
    body = _between(_js("quick-add.js"), "async function handleSubmit", "function attachVendorSuggestions")
    assert 'button[type="submit"]' in body, "the Save button is never looked up"
    request = body.index("await fetch(")
    assert body.index('button[type="submit"]') < request, "Save must be disabled before the POST starts"
    assert "submitButton.disabled = true" in body[:request]
    assert body.count("disabled = true") == 1


def test_quick_add_re_enables_save_on_every_outcome():
    """Pins: there was no re-enable at all; now the only one sits in a finally, so the saved,
    the 422, the unexpected-status and the network-error paths all leave Save usable again."""
    body = _between(_js("quick-add.js"), "async function handleSubmit", "function attachVendorSuggestions")
    assert body.count("finally {") == 1, "expected exactly one finally in handleSubmit"
    assert body.count("disabled = false") == 1, "one shared re-enable, not one per branch"
    assert body.index("finally {") > body.index("catch (error)")
    assert body.index("finally {") > body.index("response.status === 422")
    assert "submitButton.disabled = false" in body[body.index("finally {") :]
    # every path returns from inside the try, so nothing may follow the try/catch/finally chain
    assert body[body.rindex("disabled = false") :].count("return;") == 0


# ------------------------------------------------ G6.1 quick-add.js: stale catalogue key
def test_editing_the_name_after_a_vendor_suggestion_clears_the_catalogue_key():
    """Pins: after picking a suggestion, retyping the name left catalogue_key (and the "filled
    from the vendor list" note) pointing at an entry the supplier no longer matches."""
    block = _between(_js("quick-add.js"), "function attachVendorSuggestions", 'document.querySelectorAll("[data-quick-add]")')
    helper = _between(block, "function clearChoice", "function choose(")
    assert 'input[name="catalogue_key"]' in helper
    assert 'catalogueKey.value = ""' in helper
    assert "note.hidden = true" in helper
    listener = _between(block, 'nameInput.addEventListener("input"', "// Close the list only")
    assert "clearChoice();" in listener, "typing in the name box must drop the chosen entry"
    assert listener.index("clearChoice();") < listener.index("setTimeout(search"), "clear before the search is scheduled"
    # choosing is still what sets them, and it is done by assignment (which fires no input event)
    chooser = _between(block, "function choose(", "let latest = 0")
    assert 'catalogueKey.value = entry.key || ""' in chooser
    assert "note.hidden = false" in chooser
    assert 'nameInput.value = entry.name' in chooser


# ------------------------------------------------ G6.1 quick-add.js: opening a dialog
def test_opening_a_quick_add_dialog_clears_the_previous_errors():
    """Pins: the dialog is reused, so a failed save's messages (and their role="alert") greeted
    the next "+ New" click until a new submit cleared them."""
    opening = _between(_js("quick-add.js"), 'document.querySelectorAll("[data-quick-add]")', 'document.querySelectorAll("dialog.sheet form")')
    assert 'dialog.querySelector("ul.errors")' in opening
    assert "clearError(errorList)" in opening
    assert opening.index("clearError(") < opening.index("dialog.showModal()"), "clear them before the dialog is shown"


def test_opening_a_quick_add_dialog_focuses_the_first_visible_field():
    """Pins: focus went to input[name="name"], which the person dialog has no field called —
    so "+ New" next to a person select opened the dialog with focus nowhere."""
    src = _js("quick-add.js")
    opening = _between(src, 'document.querySelectorAll("[data-quick-add]")', 'document.querySelectorAll("dialog.sheet form")')
    assert 'input[name="name"]' not in opening
    assert "firstVisibleField(dialog)" in opening
    assert "first.focus()" in opening
    helper = _between(src, "function firstVisibleField", "async function handleSubmit")
    skip_list = _between(src, "UNFOCUSABLE_TYPES = [", "];")
    for control_type in ("hidden", "submit", "button", "checkbox", "file"):
        assert f'"{control_type}"' in skip_list
    assert "UNFOCUSABLE_TYPES.indexOf(field.type)" in helper
    assert 'closest(".field-hidden")' in helper, "a field the asset form hides must be skipped"
    assert 'closest("[hidden]")' in helper
    assert "field.disabled" in helper


# ------------------------------------------------ G6.2 asset-form.js: hidden fields
def test_asset_form_disables_the_controls_in_a_hidden_field():
    """Pins: hiding a standard field was a CSS class only. Its value was still submitted, and a
    required or invalid value in it blocked the submit with an error the user could not see."""
    src = _js("asset-form.js")
    loop = _between(src, 'document.querySelectorAll("[data-field]")', "Fieldsets whose data-field children")
    assert 'wrapper.classList.toggle("field-hidden", isHidden)' in loop, "the class must still be toggled"
    assert "setWrapperControlsDisabled(wrapper, isHidden)" in loop
    assert loop.index('classList.toggle("field-hidden", isHidden)') < loop.index("setWrapperControlsDisabled(")
    # the detail-group rule that already existed (and that the fix must not have moved) stays
    assert "input.disabled = !active" in src


def test_shown_asset_fields_are_re_enabled_and_the_page_s_own_state_is_kept():
    """Pins: with nothing disabled there was nothing to restore. Now only the controls this
    script switched off are switched back on, so a control the page disabled itself stays off."""
    src = _js("asset-form.js")
    helper = _between(src, "function setWrapperControlsDisabled", "function sync(")
    assert '"input, select, textarea"' in helper, "textareas must be covered too, not just inputs and selects"
    assert "control.disabled = true" in helper
    assert "control.disabled = false" in helper
    assert "if (control.disabled) return;" in helper
    assert "disabledByUs.add(control)" in helper
    assert "disabledByUs.has(control)" in helper
    assert "disabledByUs.delete(control)" in helper
    assert helper.index("control.disabled = true") < helper.index("control.disabled = false")
    assert "new WeakSet()" in src[: src.index("function sync(")], "the memory must not leak per category switch"


# ------------------------------------------------ G6.2 asset-form.js: selector built safely
def test_asset_form_detail_group_selector_escapes_the_category():
    """Pins: the category was pasted into the attribute selector by string concatenation."""
    src = _js("asset-form.js")
    assert "CSS.escape(category)" in src
    assert "' + category + '" not in src, "raw concatenation still builds the selector"
    assert '[data-detail-category="' in src, "the details fieldset lookup must still happen"


# ------------------------------------------------ G6.3 the CSP rules are unchanged
def test_g6_scripts_stay_inside_the_content_security_policy():
    """Guard for G6.3 (this one also passes on the old code — it is here so any further edit to
    these files is caught by this file too): the same bans tests/test_template_hygiene.py applies
    to every script, plus no inline styles, since the templates may not use style attributes."""
    for name in ("quick-add.js", "asset-form.js"):
        text = _js(name)
        for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "new Function", "document.write"):
            assert banned not in text, f"{name}: {banned}"
        assert 'setAttribute("style"' not in text, f"{name}: inline style from script"
        assert "javascript:" not in text, f"{name}: javascript: URL"
