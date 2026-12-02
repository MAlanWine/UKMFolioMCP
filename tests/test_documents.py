"""Offline tests for document resolution (no network)."""

from ukmfolio_mcp import documents

BASE = "https://ukmfoliov2.ukm.my"


class _Resp:
    def __init__(self, text, status_code=200, headers=None):
        self.text = text
        self.status_code = status_code
        self.headers = headers or {}
        self.url = f"{BASE}/mod/url/view.php?id=1"

    def raise_for_status(self):
        pass


class _Session:
    def __init__(self, resp):
        self.resp = resp

    def get(self, *a, **kw):
        return self.resp


def test_url_module_link_inside_urlworkaround_div():
    # Markup as served by UKMFolio v2 when the url module does not redirect.
    html = ('<div role="main"><div class="urlworkaround">Click on '
            '<a href="https://forms.gle/abc?x=1&amp;y=2">Wednesday - Attendance</a>'
            ' to open the resource.</div></div>')
    out = documents.resolve_files(_Session(_Resp(html)), BASE, 1, "url")
    assert out["external_url"] == "https://forms.gle/abc?x=1&y=2"


def test_url_module_link_popup_fallback():
    html = "<script>window.open('https://example.com/x', 'popup');</script>"
    out = documents.resolve_files(_Session(_Resp(html)), BASE, 1, "url")
    assert out["external_url"] == "https://example.com/x"


def test_url_module_redirect():
    resp = _Resp("", 303, {"Location": "https://example.com/y"})
    out = documents.resolve_files(_Session(resp), BASE, 1, "url")
    assert out["external_url"] == "https://example.com/y"


# --- download_dir validation / save_file ------------------------------------

import os
import stat

import pytest


class _FileResp:
    def __init__(self, data, headers=None, url=f"{BASE}/pluginfile.php/1/a.pdf"):
        self.data = data
        self.headers = headers or {}
        self.url = url
        self.closed = False

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self.data), chunk_size):
            yield self.data[i:i + chunk_size]

    def close(self):
        self.closed = True


@pytest.mark.parametrize("value", [None, "", "   "])
def test_download_dir_is_required(value):
    with pytest.raises(ValueError, match="download_dir is required"):
        documents.prepare_download_dir(value)


def test_download_dir_must_be_absolute():
    with pytest.raises(ValueError, match="absolute"):
        documents.prepare_download_dir("relative/dir")


def test_download_dir_created_when_missing(tmp_path):
    target = tmp_path / "a" / "b"
    assert documents.prepare_download_dir(str(target)) == target.resolve()
    assert target.is_dir()


def test_download_dir_rejects_file(tmp_path):
    f = tmp_path / "f.txt"
    f.write_text("x")
    with pytest.raises(NotADirectoryError):
        documents.prepare_download_dir(str(f))


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0,
                    reason="POSIX permission bits; root bypasses them")
def test_download_dir_permission_checks(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(stat.S_IRUSR | stat.S_IXUSR)  # read-only
    try:
        with pytest.raises(PermissionError, match="no write permission"):
            documents.prepare_download_dir(str(locked))
        with pytest.raises(PermissionError, match="cannot create"):
            documents.prepare_download_dir(str(locked / "sub"))
        assert not (locked / "sub").exists()
    finally:
        locked.chmod(stat.S_IRWXU)


@pytest.mark.parametrize("raw, expected", [
    ("Lecture 1.pdf", "Lecture 1.pdf"),
    ("../../etc/passwd", "passwd"),
    ("..\\..\\evil.exe", "evil.exe"),
    ("..", "file"),
    ("", "file"),
    ('a<b>:c"|?*.txt', "a_b__c____.txt"),
    ("bad\x00name.pdf", "bad_name.pdf"),
])
def test_safe_filename(raw, expected):
    assert documents.safe_filename(raw) == expected


def test_safe_filename_truncates_long_names_keeping_extension():
    name = documents.safe_filename("x" * 400 + ".pptx")
    assert name.endswith(".pptx") and len(name.encode()) <= 200


def test_save_file_writes_and_dedupes(tmp_path):
    resp = _FileResp(b"%PDF-1.4 hello", {
        "Content-Type": "application/pdf; charset=binary",
        "Content-Disposition": 'attachment; filename="../Week 1.pdf"'})
    out = documents.save_file(_Session(resp), resp.url, tmp_path)
    assert out == {"filename": "Week 1.pdf", "path": str(tmp_path / "Week 1.pdf"),
                   "content_type": "application/pdf", "size_bytes": 14}
    assert (tmp_path / "Week 1.pdf").read_bytes() == b"%PDF-1.4 hello"
    assert resp.closed

    resp2 = _FileResp(b"v2", resp.headers)
    out2 = documents.save_file(_Session(resp2), resp2.url, tmp_path)
    assert out2["filename"] == "Week 1 (1).pdf"
    assert (tmp_path / "Week 1.pdf").read_bytes() == b"%PDF-1.4 hello"

    resp3 = _FileResp(b"v3", resp.headers)
    documents.save_file(_Session(resp3), resp3.url, tmp_path, overwrite=True)
    assert (tmp_path / "Week 1.pdf").read_bytes() == b"v3"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["Week 1 (1).pdf", "Week 1.pdf"]


def test_save_file_failure_leaves_no_partial_file(tmp_path, monkeypatch):
    monkeypatch.setattr(documents, "_MAX_SAVE_BYTES", 4)
    resp = _FileResp(b"0123456789")
    with pytest.raises(ValueError, match="cap"):
        documents.save_file(_Session(resp), resp.url, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_save_file_login_redirect_raises_session_expired(tmp_path):
    from ukmfolio_mcp.moodle import SessionExpired

    resp = _FileResp(b"<html>", url=f"{BASE}/login/index.php")
    with pytest.raises(SessionExpired):
        documents.save_file(_Session(resp), resp.url, tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("url, expected", [
    (f"{BASE}/pluginfile.php/9/mod_resource/content/1/Week%201.pdf",
     f"{BASE}/pluginfile.php/9/mod_resource/content/1/Week%201.pdf?forcedownload=1"),
    (f"{BASE}/pluginfile.php/9/a.pdf?forcedownload=0&x=1",
     f"{BASE}/pluginfile.php/9/a.pdf?x=1&forcedownload=1"),
])
def test_browser_download_url(url, expected):
    assert documents.browser_download_url(url) == expected


def test_folder_ignores_site_logos_and_block_images():
    # Links as served on a live UKMFolio v2 folder page.
    html = (
        f'<link rel="icon" href="{BASE}/pluginfile.php/1/core_admin/favicon/64x64/1/favi.jpg">'
        f'<img src="{BASE}/pluginfile.php/1/core_admin/logo/0x200/1/logo.png">'
        f'<div role="main"><a href="{BASE}/pluginfile.php/91888/mod_folder/content/0/'
        'Example%201.pdf?forcedownload=1">Example 1.pdf</a>'
        f'<img src="{BASE}/pluginfile.php/91888/mod_folder/intro/banner.png"></div>'
        f'<img src="{BASE}/pluginfile.php/6886/block_html/content/Tekad.png">')
    out = documents.resolve_files(_Session(_Resp(html)), BASE, 1, "folder")
    assert out["files"] == [{
        "filename": "Example 1.pdf",
        "file_url": f"{BASE}/pluginfile.php/91888/mod_folder/content/0/"
                    "Example%201.pdf?forcedownload=1"}]


# --- activity descriptions (assignment "INFORMATION" block) -----------------

# Trimmed from a live UKMFolio v2 /mod/assign/view.php page.
_ASSIGN_HTML = f"""
<html><body><div role="main">
<h2>Submission Dr Zhang (Monday, 11-1 pm, BK5, 3IntIT) Set 7</h2>
<div class="activity-description" id="intro">
 <div class="box py-3 generalbox boxaligncenter">
  <div class="no-overflow">
   <p dir="ltr">This is for Dr Zhang's tutorial group only</p>
   <p dir="ltr">8.3.5 Lab - Use a Port Scanner<br>
    10.2.10 Lab - Data Security Challenges (<a class="autolink"
    href="https://arkib.example/mod/page/view.php?id=1" title="Group Task">Group Task</a>)
    -Poster <strong>submit as PDF</strong></p>
   <p dir="ltr">Deadline <a class="autolink" title="Submission">submission</a>: 26/10/2026</p>
   <p><img src="{BASE}/pluginfile.php/97847/mod_assign/intro/poster.png" alt="Poster"></p>
  </div>
  <div id="assign_files_tree6b0fc1838d03d1"><ul>
   <li><div><div class="fileuploadsubmission">
    <img alt="a.docx" class="icon" src="{BASE}/theme/image.php/lambda2/core/1/f/document">
    <a href="{BASE}/pluginfile.php/97847/mod_assign/introattachment/0/8.3.5%20Lab%20%282%29.docx?forcedownload=1">8.3.5 Lab (2).docx</a>
   </div><div class="fileuploadsubmissiontime">19 October 2026, 8:47 AM</div></div></li>
   <li><div><div class="fileuploadsubmission">
    <a href="{BASE}/pluginfile.php/97847/mod_assign/introattachment/0/Checks%20%281%29.pka?forcedownload=1">Checks (1).pka</a>
   </div></div></li>
  </ul></div>
 </div>
</div>
<table class="generaltable submissionsummarytable">
 <tr><th>Submission status</th><td>Submitted for grading</td></tr>
 <tr><th>Grading status</th><td>Not graded</td></tr>
</table>
<a href="{BASE}/pluginfile.php/5/assignsubmission_file/submission_files/9/mine.pdf">mine.pdf</a>
</div></body></html>
"""


def test_parse_intro_text_files_and_images():
    intro = documents.parse_intro(_ASSIGN_HTML, BASE)
    assert intro["found"] is True
    assert intro["text"].splitlines() == [
        "This is for Dr Zhang's tutorial group only",
        "8.3.5 Lab - Use a Port Scanner",
        "10.2.10 Lab - Data Security Challenges (Group Task "
        "(https://arkib.example/mod/page/view.php?id=1)) -Poster submit as PDF",
        "Deadline submission: 26/10/2026",
        f"[image: Poster | {BASE}/pluginfile.php/97847/mod_assign/intro/poster.png]",
    ]
    # Attachments only — not the student's own submission, not file icons.
    assert intro["files"] == [
        {"filename": "8.3.5 Lab (2).docx",
         "file_url": f"{BASE}/pluginfile.php/97847/mod_assign/introattachment/0/"
                     "8.3.5%20Lab%20%282%29.docx?forcedownload=1"},
        {"filename": "Checks (1).pka",
         "file_url": f"{BASE}/pluginfile.php/97847/mod_assign/introattachment/0/"
                     "Checks%20%281%29.pka?forcedownload=1"},
    ]
    assert [i["filename"] for i in intro["images"]] == ["poster.png"]


def test_parse_intro_missing():
    intro = documents.parse_intro("<div role='main'><p>hi</p></div>", BASE)
    assert intro == {"found": False, "text": None, "images": [], "files": []}


def test_resolve_files_assign_reads_description():
    out = documents.resolve_files(_Session(_Resp(_ASSIGN_HTML)), BASE, 53161, "assign")
    assert out["description_found"] is True
    assert out["description"].startswith("This is for Dr Zhang's")
    assert [f["filename"] for f in out["files"]] == ["8.3.5 Lab (2).docx", "Checks (1).pka"]


@pytest.mark.parametrize("bad", ["../admin", "assign/../x", "", "label"])
def test_resolve_files_rejects_bad_or_label_type(bad):
    with pytest.raises(ValueError):
        documents.resolve_files(_Session(_Resp("")), BASE, 1, bad)


def test_assignment_status_includes_description_on_request():
    from ukmfolio_mcp import moodle

    plain = moodle._parse_assignment_status(_ASSIGN_HTML, BASE, 53161)
    assert plain["submitted"] is True and "description" not in plain

    full = moodle._parse_assignment_status(_ASSIGN_HTML, BASE, 53161,
                                           include_description=True)
    assert full["submitted"] is True and full["graded"] is False
    assert full["description"].startswith("This is for Dr Zhang's")
    assert [a["filename"] for a in full["attachments"]] == [
        "8.3.5 Lab (2).docx", "Checks (1).pka"]


@pytest.mark.parametrize("name, expected", [
    ("10.1.13 Packet Tracer (1).pka", True), ("labs.ZIP", True),
    ("notes.pdf", False), ("slides.pptx", False), ("README", False)])
def test_has_no_extractor(name, expected):
    assert documents.has_no_extractor(name) is expected


@pytest.mark.parametrize("page, expected", [
    # body class, as on the live page
    ('<body id="page-mod-assign-view" class="path-mod-assign course-3476 '
     'context-97847 cmid-53161 cm-type-assign"></body>', 3476),
    # M.cfg fallback when the body class is missing
    ('<body></body><script>M.cfg = {"wwwroot":"x","courseId":3476};</script>', 3476),
    # site front page is not a course
    ('<body class="course-1"></body>', None),
    ("<body></body>", None),
])
def test_assignment_status_course_id(page, expected):
    from ukmfolio_mcp import moodle

    assert moodle._parse_assignment_status(page, BASE, 53161)["course_id"] == expected


def test_assignment_status_course_id_from_fixture_without_class():
    from ukmfolio_mcp import moodle

    assert moodle._parse_assignment_status(_ASSIGN_HTML, BASE, 53161)["course_id"] is None
