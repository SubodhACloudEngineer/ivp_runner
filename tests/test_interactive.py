"""Guided mode end to end: scripted answers, fake Mist API, fake portal. No network."""

import io
import zipfile
from pathlib import Path

import openpyxl
import pytest
from PIL import Image

import ivp_runner.interactive as guided
from ivp_runner.cli import main as cli_main
from ivp_runner.interactive import Ui
from ivp_runner.xlsx_patch import read_cell_texts

from .factories import ap, disconnected
from .test_cli import DESCRIPTIONS, ORG, TOKEN, FakeMist, Resp

ROOT = Path(__file__).resolve().parent.parent
SITE = "00000000-0000-4000-8000-0000000000a1"
HEADERS = {
    5: "Netsec Team IVP",
    33: "Voice service IVP  (System health and Call Test)",
    45: "Verify WAN EDGE SSR's - System validation",
    48: "Verify WAN EDGE SSR's - Routing",
    53: "Verify Switches",
    56: "Verify AP",
}


OTHER_SITES = [
    ("00000000-0000-4000-8000-0000000000b1", "Lab North"),
    ("00000000-0000-4000-8000-0000000000b2", "Lab South"),
]


class SiteWithOrg(FakeMist):
    """Also serves /self (one org) and the org's site list, in the captured shapes."""

    privileges = [{"scope": "org", "org_id": ORG, "name": "Test Org", "role": "read"}]

    def get(self, url, *, headers, params, timeout):
        if self.status == 200 and url.endswith("/api/v1/self"):
            self.calls.append(url)
            return Resp(200, {"name": "Tester", "privileges": self.privileges})
        if self.status == 200 and url.endswith(f"/orgs/{ORG}/sites"):
            self.calls.append(url)
            items = [{"id": SITE, "name": "Main Office"}] + [
                {"id": i, "name": n} for i, n in OTHER_SITES
            ]
            return Resp(200, items, {"X-Page-Total": str(len(items))})
        if url.endswith(f"/sites/{self.site_id}"):
            self.calls.append(url)
            return Resp(200, {**self.site, "org_id": ORG})
        return super().get(url, headers=headers, params=params, timeout=timeout)


class FakeBrowser:
    """Stands in for Portal: same interface, no Chromium."""

    instances: list["FakeBrowser"] = []

    def __init__(self, url, *, ask, say, headless=False):
        self.url, self.ask, self.say, self.blocked = url, ask, say, []
        self.portal_url = url
        self.logged_in = self.closed = False
        FakeBrowser.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True

    def login(self):
        self.logged_in = True

    def capture(self, url, instruction):
        b = io.BytesIO()
        Image.new("RGB", (1280, 800), "navy").save(b, "PNG")
        return b.getvalue(), url or f"https://portal.example/ap/{self.url}"


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    """A working folder with the MOP; catalogue paths stay absolute."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(guided, "CATALOGUE", ROOT / "catalogue" / "ap.yaml")
    monkeypatch.setattr(guided, "MAPPING", ROOT / "catalogue" / "mop_mapping.yaml")
    monkeypatch.setenv("IVP_API_HOST", "api.eu.mist.com")  # requests go to the fake session
    monkeypatch.setenv("MIST_API_TOKEN", TOKEN)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "IVP Test Plan"
    for r, text in HEADERS.items():
        ws[f"A{r}"] = text
    for r, text in DESCRIPTIONS.items():
        ws[f"B{r}"] = text
        ws[f"D{r}"] = "Not Started"
    wb.save(tmp_path / "MOP.xlsx")
    (tmp_path / "sites").mkdir()
    (tmp_path / "sites" / f"{SITE}.yaml").write_text(
        (ROOT / "tests" / "fixtures" / "mist" / "site_profile.yaml")
        .read_text()
        .replace("00000002-1111-4111-8111-000000000002", SITE),
        encoding="utf-8",
    )
    FakeBrowser.instances = []
    return tmp_path


def scripted(answers, secret=None):
    said, asked = [], []
    it = iter(answers)

    def ask(prompt):
        asked.append(prompt)
        return next(it)

    ui = Ui(ask=ask, say=said.append, secret=secret or (lambda p: "x"), color=False)
    return ui, said, asked


def text(said):
    return "\n".join(said)


def test_guided_run_of_verify_ap(workdir):
    items = [ap(1), ap(2, power_constrained=True), disconnected(9)]
    ui, said, _ = scripted(
        [
            "Branch-Office",  # no such site: asked again
            SITE,
            "MOP.xlsx",
            "3",  # Voice: not available
            "6",  # Verify AP
            "y",  # screenshots
            "0",  # exit after the run
        ]
    )
    code = guided.main(
        ui, session=SiteWithOrg(SITE, items), sleep=lambda s: None, portal_factory=FakeBrowser
    )
    out = text(said)

    assert code == 1  # AP 2 is power-constrained
    assert "no site matches 'Branch-Office'" in out
    assert "Organization: Test Org" in out and "Main Office" in out and "Lab South" in out
    # insights
    assert "Site insights" in out and "3 total: 2 connected, 1 not connected (AP-TEST-9)" in out
    # menu: all six sheet sections, five marked
    first_menu = out.split("Running:")[0]
    assert "6) Verify AP" in first_menu and first_menu.count("(not available yet)") == 5
    assert "is not automated yet" in out
    # live results, per check, with the failing AP explained
    assert "AP-02  AP is not power-constrained (full PoE power)" in out
    assert "FAIL AP-TEST-2:" in out
    # screenshots: one per row, browser logged in and closed
    (browser,) = FakeBrowser.instances
    assert browser.url == "https://manage.eu.mist.com"
    assert browser.logged_in and browser.closed
    (book,) = (workdir / "out").glob("*/MOP_*.xlsx")
    with zipfile.ZipFile(book) as z:
        media = [n for n in z.namelist() if n.startswith("xl/media/ivp_runner_")]
    assert len(media) == 5
    assert read_cell_texts(book, "IVP Test Plan", ["D59"]) == {"D59": "Issue Reported"}
    assert len(list((workdir / "out").glob("*/screenshots/row*.png"))) == 5


def test_token_is_asked_hidden_when_not_exported(workdir, monkeypatch):
    monkeypatch.delenv("MIST_API_TOKEN")
    secrets = []

    def secret(prompt):
        secrets.append(prompt)
        return TOKEN

    ui, said, asked = scripted([SITE, "MOP.xlsx", "0"], secret=secret)
    code = guided.main(ui, session=SiteWithOrg(SITE, [ap(1)]), sleep=lambda s: None)
    assert code == 0 and len(secrets) == 1 and "not saved" in secrets[0]
    assert TOKEN not in text(said) + "".join(asked)


def test_bad_token_is_explained(workdir):
    ui, said, _ = scripted([SITE])
    code = guided.main(ui, session=SiteWithOrg(SITE, [], status=401), sleep=lambda s: None)
    assert code == 3 and "Mist rejected the API token" in text(said)


def test_continuing_without_screenshots_leaves_column_h_empty(workdir):
    ui, said, _ = scripted([SITE, "MOP.xlsx", "6", "n", "0"])
    guided.main(
        ui, session=SiteWithOrg(SITE, [ap(1)]), sleep=lambda s: None, portal_factory=FakeBrowser
    )
    (book,) = (workdir / "out").glob("*/MOP_*.xlsx")
    with zipfile.ZipFile(book) as z:
        assert not [n for n in z.namelist() if n.startswith("xl/media/ivp_runner_")]
    assert FakeBrowser.instances == []


def test_ivp_without_arguments_starts_guided_mode(monkeypatch):
    called = []
    monkeypatch.setattr(guided, "main", lambda **kw: called.append(kw) or 0)
    assert cli_main([]) == 0 and called


def test_prompts_live_only_in_the_guided_mode():
    for f in (ROOT / "src").rglob("*.py"):
        if f.name != "interactive.py":
            assert "input(" not in f.read_text(encoding="utf-8"), f


def test_site_can_be_picked_by_number_name_or_part_of_a_name(workdir):
    for answer in ("3", "main office", "Main", SITE):  # list is sorted by name
        ui, said, _ = scripted([answer, "MOP.xlsx", "0"])
        code = guided.main(ui, session=SiteWithOrg(SITE, [ap(1)]), sleep=lambda s: None)
        assert code == 0 and "Site insights" in text(said), answer


def test_ambiguous_name_lists_the_matches_and_asks_again(workdir):
    ui, said, _ = scripted(["lab", SITE, "MOP.xlsx", "0"])
    guided.main(ui, session=SiteWithOrg(SITE, [ap(1)]), sleep=lambda s: None)
    assert "2 sites match 'lab':" in text(said)


def test_several_orgs_are_offered_as_a_menu(workdir, monkeypatch):
    other = "00000000-0000-4000-8000-0000000000f2"
    monkeypatch.setattr(
        SiteWithOrg,
        "privileges",
        [
            {"scope": "org", "org_id": ORG, "name": "Test Org"},
            {"scope": "org", "org_id": other, "name": "Another Org"},
            {"scope": "msp", "msp_id": "m", "name": "An MSP"},  # no org_id: skipped
        ],
    )
    ui, said, _ = scripted(["2", SITE, "MOP.xlsx", "0"])  # "Test Org" sorts second
    assert guided.main(ui, session=SiteWithOrg(SITE, [ap(1)]), sleep=lambda s: None) == 0
    out = text(said)
    assert "Organizations this API token can see:" in out and "An MSP" not in out


def test_without_a_site_list_a_site_id_still_works(workdir, monkeypatch):
    monkeypatch.setattr(SiteWithOrg, "privileges", [])  # e.g. an org token
    ui, said, _ = scripted([ORG, SITE, "MOP.xlsx", "0"])
    assert guided.main(ui, session=SiteWithOrg(SITE, [ap(1)]), sleep=lambda s: None) == 0


def test_picker_fields_are_in_the_inventory():
    from ivp_runner.catalogue import DEFAULT_INVENTORY, inventory_sections

    sections = inventory_sections(DEFAULT_INVENTORY.read_text(encoding="utf-8"))
    assert [f for f in guided.PICKER_FIELDS if f[1] not in sections.get(f[0], set())] == []


def test_match_site():
    sites = [("id-1", "Lab North"), ("id-2", "Lab South"), ("id-3", "HQ")]
    assert guided.match_site("3", sites) == [("id-3", "HQ")]
    assert guided.match_site("ID-2", sites) == [("id-2", "Lab South")]
    assert guided.match_site("hq", sites) == [("id-3", "HQ")]
    assert len(guided.match_site("lab", sites)) == 2
    assert guided.match_site("nowhere", sites) == []
    assert guided.match_site("9", sites) == []


class UntrustedPortal(FakeBrowser):
    def login(self):
        from ivp_runner.portal import NSS_FIX, PortalError

        raise PortalError("the browser does not trust the certificate for manage.example", NSS_FIX)


def test_portal_failure_closes_the_browser_and_can_continue_without_screenshots(workdir):
    ui, said, _ = scripted(
        [SITE, "MOP.xlsx", "6", "y", "y", "0"]
    )  # screenshots? yes; continue? yes
    code = guided.main(
        ui, session=SiteWithOrg(SITE, [ap(1)]), sleep=lambda s: None, portal_factory=UntrustedPortal
    )
    out = text(said)
    assert code != 3 and "does not trust the certificate" in out and "certutil" in out
    assert "Traceback" not in out
    (browser,) = FakeBrowser.instances
    assert browser.closed
    assert list((workdir / "out").glob("*/MOP_*.xlsx"))  # the run still completed
