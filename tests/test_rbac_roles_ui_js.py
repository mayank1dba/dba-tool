"""
RBAC V2 — regression coverage for TWO confirmed defects in
app/templates/admin/roles.html's role-selection rendering
(rbacSelectRole / rbacRenderMetaPanel):

1. Render-ordering defect (first fix): the inactive/admin-lock banners
   were updated AFTER rbacRenderTabs()/rbacRenderMetaPanel() (DOM
   rebuilding, more surface area to fail) — an exception there aborted
   rbacSelectRole() before the banner lines ever ran, leaving a banner
   stuck showing the PREVIOUSLY-selected role's state.

2. CSS specificity defect (the actual root cause of what remained
   visible in the real browser after fix #1): admin-locked-banner,
   inactive-role-banner, editable-controls, and .rbac-perm-row all carry
   Bootstrap's "d-flex" utility class *statically in their HTML*.
   Bootstrap's display utilities (d-flex, d-none, ...) are declared
   `!important` specifically so they win over component styles — so a
   plain `el.style.display = 'none'` can NEVER actually hide an element
   that also has "d-flex": the non-important inline style loses to the
   stylesheet's `!important` rule, no matter what value the JS sets.
   `el.style.display` genuinely held the "correct" string in DevTools,
   while the browser's real computed/rendered display stayed 'flex'
   regardless — a gap between "the JS property is correct" and
   "the element is actually visible/hidden" that the FIRST version of
   this test suite (checking raw `el.style.display`) could not catch,
   because its DOM stub didn't model CSS `!important`/cascade at all.

   Fix: toggle Bootstrap's own "d-none" utility class instead
   (rbacSetVisible()). "d-none" is declared AFTER "d-flex" in
   Bootstrap's stylesheet, so between two equal-specificity `!important`
   rules, the later one wins when both are present on the same element
   — the standard, Bootstrap-documented way to show/hide an element that
   also uses another "d-*" layout utility.

This project has no JS test framework (pure Python/pytest throughout) —
these tests execute the REAL deployed <script> block, extracted fresh
from the template on every run, inside Node with a DOM stub that models
the actual CSS semantics under test (see `computedDisplay` below, and
`_initial_classes_for` which reads each affected element's REAL static
`class` attribute straight out of the template, so the test can't
silently drift from what the HTML actually ships). Skipped if `node`
isn't on PATH, so this is never a hard new CI dependency.
"""

import json
import re
import shutil
import subprocess

import pytest

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed; skipping JS regression test")

TEMPLATE_PATH = "app/templates/admin/roles.html"

# Elements whose REAL static `class` attribute we need, to seed the DOM
# stub honestly (this is exactly what was missing before: a fake element
# with no classes at all can never reproduce a bug that only exists
# because of a class Bootstrap puts `!important` behind).
TRACKED_IDS = ["admin-locked-banner", "inactive-role-banner", "editable-controls"]


def _full_html():
    return open(TEMPLATE_PATH, encoding="utf-8").read()


def _extract_js():
    content = _full_html()
    start = content.index("<script>") + len("<script>")
    end = content.index("</script>")
    return content[start:end]


def _initial_classes_for_id(html, element_id):
    m = re.search(rf'id="{re.escape(element_id)}"[^>]*class="([^"]*)"', html)
    if not m:
        m = re.search(rf'class="([^"]*)"[^>]*id="{re.escape(element_id)}"', html)
    assert m, f"could not find element #{element_id} in {TEMPLATE_PATH} to read its real class list"
    return m.group(1).split()


def _rbac_perm_row_has_d_flex(html):
    m = re.search(r'class="(rbac-perm-row[^"]*)"', html)
    assert m, "could not find a .rbac-perm-row element to read its real class list"
    return "d-flex" in m.group(1).split()


DOM_STUB_TEMPLATE = r"""
class FakeClassList {
  constructor(el) { this.el = el; }
  toggle(cls, force) {
    const has = this.el._classes.has(cls);
    const want = force === undefined ? !has : force;
    if (want) this.el._classes.add(cls); else this.el._classes.delete(cls);
  }
  add(cls) { this.el._classes.add(cls); }
  contains(cls) { return this.el._classes.has(cls); }
}

// Models the ACTUAL CSS cascade for the one pair of utility classes this
// bug is about: both "d-flex" and "d-none" are `!important` in
// Bootstrap's real stylesheet, and "d-none" is declared textually AFTER
// "d-flex" there -- so when both classes are present on one element,
// "d-none" wins (confirmed by fetching the real Bootstrap 5.3.3 CSS
// during investigation: `.d-flex{display:flex!important}` appears
// before `.d-none{display:none!important}`). Falls back to the plain
// inline style for any element that carries neither utility class.
function computedDisplay(el) {
  const classes = el._classes;
  if (classes.has('d-none')) return 'none';
  if (classes.has('d-flex')) return 'flex';
  return el.style.display;
}

function makeElement(id, initialClasses) {
  const el = {
    id,
    _classes: new Set(initialClasses || []),
    style: {},
    dataset: {},
    textContent: '',
    children: [],
    appendChild(child) { this.children.push(child); },
    closest() { return null; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
  let _innerHTML = '';
  Object.defineProperty(el, 'innerHTML', {
    get() { return _innerHTML; },
    set(v) { _innerHTML = v; if (v === '') el.children = []; },
  });
  el.classList = new FakeClassList(el);
  Object.defineProperty(el, 'className', {
    get() { return Array.from(el._classes).join(' '); },
    set(v) { el._classes = new Set(String(v).split(/\s+/).filter(Boolean)); },
  });
  return el;
}

const INITIAL_CLASSES = __INITIAL_CLASSES__;
const elements = {};
const THROW_FOR_IDS = new Set(JSON.parse(process.env.THROW_FOR_IDS || "[]"));

function getElementById(id) {
  if (THROW_FOR_IDS.has(id)) {
    throw new Error("simulated DOM failure for #" + id);
  }
  if (!elements[id]) elements[id] = makeElement(id, INITIAL_CLASSES[id]);
  return elements[id];
}

const ROW_HAS_D_FLEX = __ROW_HAS_D_FLEX__;
function makeRow(dataKey, dataSearch) {
  const el = makeElement('(row:' + dataKey + ')', ROW_HAS_D_FLEX ? ['rbac-perm-row', 'd-flex'] : ['rbac-perm-row']);
  el.dataset = {key: dataKey, search: dataSearch};
  return el;
}

global.document = {
  getElementById,
  createElement: (tag) => makeElement('(created:' + tag + ')'),
  querySelectorAll: () => [],
};
global.bootstrap = { Modal: function () { this.show = () => {}; this.hide = () => {}; } };
global.confirm = () => true;
global.fetch = () => Promise.resolve({ json: () => Promise.resolve({ ok: true }) });
"""


def _dom_stub():
    html = _full_html()
    initial_classes = {eid: _initial_classes_for_id(html, eid) for eid in TRACKED_IDS}
    row_has_d_flex = _rbac_perm_row_has_d_flex(html)
    stub = DOM_STUB_TEMPLATE.replace("__INITIAL_CLASSES__", json.dumps(initial_classes))
    stub = stub.replace("__ROW_HAS_D_FLEX__", json.dumps(row_has_d_flex))
    return stub


def _build_script(roles_payload, total_perms, actions, can_manage=True):
    js_body = _extract_js()
    header_end = js_body.index("// Mutable per-role working set")
    header = f"""
const RBAC_ROLES = {json.dumps(roles_payload)};
const RBAC_TOTAL_PERMISSIONS = {total_perms};
const RBAC_CSRF_TOKEN = "test-token";
const RBAC_CAN_MANAGE = {json.dumps(can_manage)};
"""
    page_js = header + js_body[header_end:]
    page_js = page_js.replace("rbacSelectRole(rbacCurrentRoleId);", "// (auto-run removed by harness)")

    dump_fn = r"""
function dumpState(tag) {
  const banner = document.getElementById("inactive-role-banner");
  const adminBanner = document.getElementById("admin-locked-banner");
  const editable = document.getElementById("editable-controls");
  const actionsEl = document.getElementById("role-meta-actions");
  const labels = actionsEl.children.map(c => c.innerHTML.replace(/<[^>]+>/g, '').trim());
  console.log("RESULT " + tag + " " + JSON.stringify({
    bannerVisible: computedDisplay(banner) !== "none",
    adminBannerVisible: computedDisplay(adminBanner) !== "none",
    editableControlsVisible: computedDisplay(editable) !== "none",
    buttonLabels: labels,
  }));
}
"""
    driver = "\n".join(actions)
    return _dom_stub() + "\n" + page_js + "\n" + dump_fn + "\n" + driver


def _run(script, throw_for_ids=None):
    import os
    env = {**os.environ, "THROW_FOR_IDS": json.dumps(throw_for_ids or [])}
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, env=env, timeout=15)
    assert result.returncode == 0, f"node script failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    results = {}
    for line in result.stdout.splitlines():
        if line.startswith("RESULT "):
            _, tag, payload = line.split(" ", 2)
            results[tag] = json.loads(payload)
    return results


ADMIN_ROLE = {"id": 1, "key": "admin", "display_name": "Admin", "description": "", "is_system": True,
              "is_active": True, "is_admin": True, "granted": [], "assigned_user_count": 1}
ACTIVE_CUSTOM_ROLE = {"id": 20, "key": "active-custom", "display_name": "Active Custom",
                      "description": "", "is_system": False, "is_active": True, "is_admin": False,
                      "granted": ["dashboard.view"], "assigned_user_count": 0}
INACTIVE_CUSTOM_ROLE = {"id": 21, "key": "inactive-custom", "display_name": "Inactive Custom",
                        "description": "", "is_system": False, "is_active": False, "is_admin": False,
                        "granted": ["dashboard.view"], "assigned_user_count": 0}
ROLES_PAYLOAD = [ADMIN_ROLE, ACTIVE_CUSTOM_ROLE, INACTIVE_CUSTOM_ROLE]


def test_active_custom_role_shows_neither_banner_and_editable_controls_visible():
    script = _build_script(ROLES_PAYLOAD, 37, ["rbacSelectRole(20); dumpState('active');"])
    results = _run(script)
    r = results["active"]
    assert r["bannerVisible"] is False, "inactive banner must NOT be visible for an active role"
    assert r["adminBannerVisible"] is False, "admin-lock banner must NOT be visible for a non-admin role"
    assert r["editableControlsVisible"] is True
    assert any("Deactivate" in label for label in r["buttonLabels"])


def test_inactive_custom_role_shows_inactive_banner_only():
    script = _build_script(ROLES_PAYLOAD, 37, ["rbacSelectRole(21); dumpState('inactive');"])
    results = _run(script)
    r = results["inactive"]
    assert r["bannerVisible"] is True, "inactive banner MUST actually be visible for an inactive role"
    assert r["adminBannerVisible"] is False
    assert any(label == "Activate" for label in r["buttonLabels"])


def test_admin_role_shows_admin_banner_only():
    script = _build_script(ROLES_PAYLOAD, 37, ["rbacSelectRole(1); dumpState('admin');"])
    results = _run(script)
    r = results["admin"]
    assert r["adminBannerVisible"] is True
    assert r["bannerVisible"] is False, "inactive banner must NOT also be visible for the Admin role"
    assert r["editableControlsVisible"] is False


def test_switching_active_inactive_active_never_leaves_stale_or_extra_banner():
    actions = [
        "rbacSelectRole(20); dumpState('a1');",
        "rbacSelectRole(21); dumpState('a2');",
        "rbacSelectRole(20); dumpState('a3');",
    ]
    script = _build_script(ROLES_PAYLOAD, 37, actions)
    results = _run(script)
    assert results["a1"]["bannerVisible"] is False
    assert results["a2"]["bannerVisible"] is True
    assert results["a3"]["bannerVisible"] is False
    # Never both banners visible at once, for any selection.
    for tag in ("a1", "a2", "a3"):
        assert not (results[tag]["bannerVisible"] and results[tag]["adminBannerVisible"])


def test_switching_between_admin_and_custom_role_never_shows_both_banners():
    actions = [
        "rbacSelectRole(1); dumpState('b1');",
        "rbacSelectRole(20); dumpState('b2');",
        "rbacSelectRole(1); dumpState('b3');",
    ]
    script = _build_script(ROLES_PAYLOAD, 37, actions)
    results = _run(script)
    assert results["b1"]["adminBannerVisible"] is True and results["b1"]["bannerVisible"] is False
    assert results["b2"]["adminBannerVisible"] is False and results["b2"]["bannerVisible"] is False
    assert results["b3"]["adminBannerVisible"] is True and results["b3"]["bannerVisible"] is False


def test_rbac_can_manage_false_renders_zero_mutation_buttons_for_any_role():
    """
    RBAC V2 UI-consistency fix: RBAC_CAN_MANAGE (the LOGGED-IN viewer's
    own rbac.manage grant, server-derived — see
    app/modules/admin/routes.py::roles()) must gate every mutation
    button (Duplicate/Edit/Activate-Deactivate/Delete), independent of
    the SELECTED role's own is_system/is_admin/is_active fields. Proven
    here for both a custom role and the Admin role.
    """
    actions = [
        "rbacSelectRole(20); dumpState('custom');",
        "rbacSelectRole(1); dumpState('admin');",
    ]
    script = _build_script(ROLES_PAYLOAD, 37, actions, can_manage=False)
    results = _run(script)
    assert results["custom"]["buttonLabels"] == []
    assert results["admin"]["buttonLabels"] == []


def test_banner_survives_a_rendering_failure_in_tabs_or_meta_panel():
    """
    Regression test for the first (render-ordering) defect: simulate a
    DOM failure inside the tab/meta-panel rendering path (an element only
    touched by rbacRenderTabs/rbacRenderMetaPanel, never by the banner
    lines) and confirm the banner is still set correctly for the
    newly-selected role.
    """
    actions = [
        "rbacSelectRole(20); dumpState('before_fault');",
        "rbacSelectRole(21); dumpState('after_fault');",
    ]
    script = _build_script(ROLES_PAYLOAD, 37, actions)
    results = _run(script, throw_for_ids=["role-meta-name"])
    assert results["before_fault"]["bannerVisible"] is False
    assert results["after_fault"]["bannerVisible"] is True


def test_rbac_perm_row_filter_actually_hides_nonmatching_rows():
    """
    Regression test for the second (CSS-specificity) defect's other
    occurrence: rbacFilter() hides non-matching permission rows via the
    same style.display mechanism, and .rbac-perm-row also carries
    Bootstrap's d-flex — so this needed the same rbacSetVisible() fix.
    Exercises the real computedDisplay semantics rather than the row's
    raw style.display value.
    """
    html = _full_html()
    assert _rbac_perm_row_has_d_flex(html), (
        "this test's premise (.rbac-perm-row carries d-flex) no longer holds — "
        "re-verify whether the d-none-based fix is still needed here"
    )

    js_body = _extract_js()
    header_end = js_body.index("// Mutable per-role working set")
    header = f"""
const RBAC_ROLES = {json.dumps(ROLES_PAYLOAD)};
const RBAC_TOTAL_PERMISSIONS = 37;
const RBAC_CSRF_TOKEN = "test-token";
const RBAC_CAN_MANAGE = true;  // these tests cover banner/is_active semantics, not the manage-gating feature itself (see test_rbac_ui_permission_gating.py)
"""
    page_js = header + js_body[header_end:]
    page_js = page_js.replace("rbacSelectRole(rbacCurrentRoleId);", "// (auto-run removed)")

    script = _dom_stub() + "\n" + page_js + r"""
document.getElementById('perm-search').value = 'dashboard';
const matchingRow = makeRow('dashboard.view', 'dashboard view');
const nonMatchingRow = makeRow('health.view', 'health view');
const group = { style: {}, _rows: [matchingRow, nonMatchingRow],
               querySelectorAll: (sel) => sel === '.rbac-perm-row' ? group._rows : [] };
document.querySelectorAll = (sel) => sel === '.rbac-group' ? [group] : [];
rbacFilter();
console.log("RESULT filter " + JSON.stringify({
  matchingVisible: computedDisplay(matchingRow) !== "none",
  nonMatchingVisible: computedDisplay(nonMatchingRow) !== "none",
}));
"""
    results = _run(script)
    r = results["filter"]
    assert r["matchingVisible"] is True
    assert r["nonMatchingVisible"] is False, (
        "a non-matching permission row must actually be hidden by the search "
        "filter, not merely have style.display set to a value Bootstrap's "
        "d-flex !important then overrides"
    )
