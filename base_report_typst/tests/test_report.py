# Copyright 2026 Ledo Enterprises
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl).
import base64
import io
import json
import os
import re
import unittest
from contextlib import contextmanager
from unittest.mock import patch

import requests

from odoo.exceptions import UserError
from odoo.http.session import session_store
from odoo.tests import HttpCase, TransactionCase, tagged
from odoo.tests.common import TEST_CURSOR_COOKIE_NAME, release_test_lock
from odoo.tools import config, mute_logger
from odoo.tools.pdf import PdfFileReader, PdfFileWriter

from .. import uninstall_hook
from ..local_fetch import fetch
from ..models import ir_actions_report as module

# A PNG image of one pixel.
PIXEL = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAA"
    "AABJRU5ErkJggg=="
)

TEMPLATE = """
<t t-name="base_report_typst.test_report">
    <t t-call="web.html_container">
        <t t-foreach="docs" t-as="o">
            <div class="header"><span t-out="'Head ' + o.name"/></div>
            <div class="article" t-att-data-oe-model="o._name" t-att-data-oe-id="o.id">
                <p>Name: <t t-out="o.name"/></p>
                <img t-attf-src="/report/barcode/QR/{{o.id}}?width=80&amp;height=80"/>
                <div t-if="o.comment" style="page-break-before: always">
                    Second page
                </div>
            </div>
            <div class="footer">
                Page <span class="page"/> of <span class="topage"/>
            </div>
        </t>
    </t>
</t>
"""


class Answer:
    """What `requests` returns, for the tests that need no service."""

    def __init__(self, pages="1", status_code=200, text="", health='{"status": "ok"}'):
        self.status_code, self.text, self.content = status_code, text, b"%PDF-"
        self.headers = {"X-Document-Pages": pages} if pages else {}
        self.health = health

    def raise_for_status(self):
        if self.status_code != 200:
            raise requests.HTTPError(self.status_code)

    def json(self):
        return json.loads(self.health)


class Common:
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["ir.ui.view"].create(
            {
                "type": "qweb",
                "name": "base_report_typst.test_report",
                "key": "base_report_typst.test_report",
                "arch": TEMPLATE,
            }
        )
        cls.report = cls.env["ir.actions.report"].create(
            {
                "name": "Typst test",
                "model": "res.partner",
                "report_name": "base_report_typst.test_report",
                "report_type": "qweb-pdf-typst",
                "paperformat_id": cls.env.ref("base.paperformat_euro").id,
                # Core only splits a PDF by record for reports it stores.
                "attachment": "'%s.pdf' % object.name",
            }
        )
        cls.partners = cls.env["res.partner"].create(
            [
                {"name": "Typst One", "comment": "x"},
                {"name": "Typst Two"},
                {"name": "Typst `Three` #panic()"},
            ]
        )
        cls.Report = cls.env["ir.actions.report"].with_context(
            force_report_rendering=True
        )


@tagged("post_install", "-at_install")
class TestTypstRequest(Common, TransactionCase):
    """What is sent to the service, and what happens when it fails."""

    def setUp(self):
        super().setUp()
        self.parameters = self.env["ir.config_parameter"].sudo()
        self.fetched, self.headers = [], []

    def _fetch(self, target, headers):
        """Stands in for this Odoo."""
        self.fetched.append(target)
        self.headers.append(headers)
        if "missing" in target:
            return 404, "text/html", b"Not here"
        if target.startswith("/web/assets/") or target.endswith(".css"):
            return 200, "text/css", b".x{color:red}/*\xff*/"
        return 200, "image/png", b"PNG"

    @contextmanager
    def _service(self, answer=None, health=None):
        """Stands in for the service."""
        with (
            patch.object(module.requests, "get", side_effect=[health or Answer()] * 9),
            patch.object(
                module.requests, "post", side_effect=[answer or Answer()]
            ) as p,
            patch.object(module, "fetch", side_effect=self._fetch),
        ):
            yield p

    def _payload(self, partners, landscape=None, pages=None):
        with self._service(Answer(pages or ",".join("1" * len(partners)))) as post:
            html = self.Report._render_qweb_html(self.report, partners.ids)[0]
            engine = self.Report.with_context(debug="assets")
            engine._run_pdf_engine("typst", html, self.report.report_name, landscape)
        return post.call_args.kwargs["json"]

    def _inline(self, page, stylesheets=None):
        base = '<base href="http://odoo.test/"/>'
        stylesheets = {} if stylesheets is None else stylesheets
        with patch.object(module, "fetch", side_effect=self._fetch):
            return self.Report._typst_inline(base + page, stylesheets, {}, {})

    def test_each_record_has_its_own_header(self):
        documents = self._payload(self.partners)["documents"]
        self.assertEqual(len(documents), 3)
        for document, partner in zip(documents, self.partners, strict=True):
            self.assertEqual(document["header"].count("Head Typst"), 1)
            self.assertIn(partner.name, document["header"])
            self.assertIn(partner.name, document["body"])
            self.assertIn("topage", document["footer"])

    def test_headers_and_records_do_not_match(self):
        split = self.Report._typst_split
        box = '<html><body><p>Same</p><div id="box">%s</div></body></html>'
        own = split(box % "loose<p>One</p>loose<p>Two</p>loose", "box", 3)
        self.assertEqual(["One" in p for p in own[:2]], [True, False])
        self.assertEqual(["Two" in p for p in own[:2]], [False, True])
        self.assertTrue(all("Same" in p and "loose" not in p for p in own[:2]))
        self.assertIsNone(own[2])
        self.assertEqual(split("<p>Same</p>", "box", 2), ["<p>Same</p>"] * 2)
        self.assertEqual(split(None, "box", 2), [None, None])

    def test_nothing_is_left_to_open(self):
        payload = self._payload(self.partners[:2])
        self.assertTrue(payload["stylesheets"])
        for document in payload["documents"]:
            for page in document.values():
                self.assertNotIn("<script", page)
                links = re.findall(r'<link[^>]*href="([^"]*)"', page)
                self.assertTrue(links)
                self.assertLessEqual(set(links), set(payload["stylesheets"]))
                sources = re.findall(r'src="([^"]*)"', page)
                self.assertTrue(all(s.startswith("data:") for s in sources))
        # A stylesheet is fetched once, not once per page, and as a whole.
        assets = [t for t in self.fetched if t.startswith("/web/assets/")]
        self.assertEqual(len(assets), len(set(assets)))
        self.assertFalse([t for t in assets if "debug" in t])

    def test_stylesheets(self):
        link = '<link rel="stylesheet" href="%s"/>'
        stylesheets = {}
        page = self._inline(
            link % "/a.css" + link % "http://odoo.test/a.css", stylesheets
        )
        self.assertEqual(page.count('href="/a.css"'), 2)
        self.assertEqual(list(stylesheets), ["/a.css"])
        self.assertIn("color:red", stylesheets["/a.css"])
        for href in ("/missing.css", "https://fonts.test/a.css"):
            with (
                self.subTest(href=href),
                self.assertLogs(module._logger, "WARNING"),
            ):
                self.assertNotIn("<link", self._inline(link % href))
        # Without Odoo's own styles the report would be unreadable.
        with self.assertRaisesRegex(UserError, "answered 404"):
            self._inline(link % "/web/assets/missing/web.report_assets_common.min.css")

    def test_images(self):
        """`report.url` can be internal while a page holds the public address."""
        self.parameters.set_str("web.base.url", "https://public.test")
        for src, target in {
            "/a.png?x=1&amp;y=2": "/a.png?x=1&y=2",
            "http://odoo.test/b.png": "/b.png",
            "https://public.test/c.png": "/c.png",
            "//odoo.test//d.png": "/d.png",
            "/web/image/ä ö.png": "/web/image/ä ö.png",
        }.items():
            with self.subTest(src=src):
                self.assertIn(
                    'src="data:image/png;base64,UE5H"',
                    self._inline(f'<img src="{src}"/>'),
                )
                self.assertEqual(self.fetched[-1], target)
        self.fetched.clear()
        self.assertIn("data:mine", self._inline('<img src="data:mine"/><img src=""/>'))
        self.assertFalse(self.fetched)

    def test_images_that_are_left_out(self):
        for src in ("http://169.254.169.254/x", "file:///etc/passwd", "/missing.png"):
            with (
                self.subTest(src=src),
                self.assertLogs(module._logger, "WARNING"),
            ):
                self.assertIn('<img src=""', self._inline(f'<img src="{src}"/>'))
        self.assertEqual(self.fetched, ["/missing.png"])

    def test_the_database_is_named(self):
        """A `dbfilter` finds it by the host. Without one, the header does."""
        self.parameters.set_str("report.url", "http://odoo.test")
        self._payload(self.partners[:1])
        self.assertTrue(self.headers)
        for headers in self.headers:
            self.assertEqual(
                headers, {"Host": "odoo.test", "X-Odoo-Database": self.env.cr.dbname}
            )

    def test_a_report_without_articles(self):
        """Core prints it as one body that belongs to no record."""
        view = self.env["ir.ui.view"].search(
            [("key", "=", "base_report_typst.test_report")]
        )
        view.arch = view.arch.replace('class="article"', 'class="page"')
        [document] = self._payload(self.partners, pages="1")["documents"]
        for partner in self.partners:
            self.assertIn(partner.name, document["body"])

    def test_where_each_record_starts(self):
        """Core cuts the PDF there, when there are as many marks as records."""
        for pages, res_ids, starts in (
            ([2, 1], [7, 8], [0, 2]),
            ([1, 1, 1], [7, 7, 8], [0, 2]),
            ([1, 2, 1], [7, None, 8], [0, 1, 3]),
            ([1, 1], [7, 8], None),  # one page each
            ([3], [7], None),
            ([3], [], None),
        ):
            with self.subTest(pages=pages, res_ids=res_ids):
                writer, pdf = PdfFileWriter(), io.BytesIO()
                for _page in range(sum(pages)):
                    writer.add_blank_page(100, 100)
                writer.write(pdf)
                marked = self.Report._typst_add_outlines(pdf.getvalue(), pages, res_ids)
                root = PdfFileReader(io.BytesIO(marked)).trailer["/Root"]
                if starts is None:
                    self.assertNotIn("/Outlines", root)
                    continue
                self.assertEqual(root["/Outlines"]["/Count"], len(starts))
                self.assertEqual([d[0] for d in root["/Dests"].values()], starts)

    def test_paper_format(self):
        paper = self.report.paperformat_id
        sent = self._payload(self.partners[:1])["paperformat"]
        for name in ("format", "margin_top", "orientation"):
            self.assertEqual(sent[name], paper[name])
        sent = self._payload(self.partners[:1], landscape=True)["paperformat"]
        self.assertEqual(sent["orientation"], "Landscape")
        paperformat = self.Report._typst_paperformat
        self.assertEqual(paperformat(self.env["report.paperformat"])["format"], "A4")
        custom = paper.copy({"format": "custom", "page_width": 0, "page_height": 0})
        self.assertEqual(paperformat(custom)["format"], "A4")
        custom.write({"page_width": 80, "page_height": 200})
        self.assertEqual(paperformat(custom)["format"], "custom")
        self.assertEqual(paperformat(custom)["page_width"], 80)

    def test_paper_format_of_the_template(self):
        paper, paperformat = self.report.paperformat_id, self.Report._typst_paperformat
        for value, millimetres in {
            5: 5,
            "5.5": 5.5,
            " 0 ": 0,
            ".5cm": 5,
            "10 mm": 10,
            "1IN": 25.4,
            "72pt": 25.4,
            "": paper.margin_top,
        }.items():
            with self.subTest(value=value):
                sent = paperformat(paper, None, {"data-report-margin-top": value})
                self.assertAlmostEqual(sent["margin_top"], millimetres)
        for value in ("wide", "-5", "5px", "1e3"):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(UserError, "data-report-dpi"),
            ):
                paperformat(paper, None, {"data-report-dpi": value})
        # The template decides only if the caller does not.
        for landscape, orientation in {
            None: "Landscape",
            True: "Landscape",
            False: paper.orientation,
        }.items():
            sent = paperformat(paper, landscape, {"data-report-landscape": "True"})
            self.assertEqual(sent["orientation"], orientation)

    def test_without_a_report(self):
        """How core prints labels and other pages that it made itself."""
        with self._service(Answer("1,1")) as post:
            self.Report._run_pdf_engine_without_processing(
                "typst",
                iter(["<p>One</p>", "<p>Two</p>"]),
                header="<p>Head</p>",
                landscape=True,
                specific_paperformat_args={"data-report-margin-top": 7},
            )
        payload = post.call_args.kwargs["json"]
        self.assertEqual(len(payload["documents"]), 2)
        for document in payload["documents"]:
            self.assertIn("Head", document["header"])
            self.assertIsNone(document["footer"])
        self.assertEqual(payload["paperformat"]["orientation"], "Landscape")
        self.assertEqual(payload["paperformat"]["margin_top"], 7)

    def test_where_the_service_is(self):
        self.parameters.set_str("report.typst_url", False)
        with patch.dict(os.environ):
            os.environ.pop("ODOO_TYPST_URL", None)
            self.assertEqual(self.Report._get_typst_url(), module.DEFAULT_URL)
            os.environ["ODOO_TYPST_URL"] = "http://environment:1/"
            self.assertEqual(self.Report._get_typst_url(), "http://environment:1")
            self.parameters.set_str("report.typst_url", "http://parameter:1")
            self.assertEqual(self.Report._get_typst_url(), "http://parameter:1")

    def test_state(self):
        with self._service():
            self.assertEqual(self.Report.get_pdf_engine_state("typst"), "ok")
        for health in (
            requests.ConnectionError("refused"),
            Answer(status_code=503),
            Answer(health="<p>Some other server</p>"),
            Answer(health="[]"),
            Answer(health='{"status": "pass"}'),
        ):
            with (
                self.subTest(health=health),
                self._service(health=health) as post,
                self.assertLogs(module._logger, "WARNING"),
            ):
                self.assertEqual(self.Report.get_pdf_engine_state("typst"), "broken")
                with self.assertRaises(UserError):
                    self.Report._render_qweb_pdf(self.report, self.partners[:1].ids)
                post.assert_not_called()

    def test_failures(self):
        """What went wrong is told, but not where the service is."""
        self.parameters.set_str("report.typst_url", "http://me:secret@inside:1")
        for answer, message in (
            (requests.ReadTimeout("slow"), "did not finish in 300 seconds"),
            (requests.ConnectTimeout("slow"), "does not answer"),
            (requests.ConnectionError("gone"), "does not answer"),
            (Answer(status_code=422, text="unknown paper format"), "unknown paper"),
            (Answer(status_code=500, text="secret details"), r"answer \(500\)"),
            (Answer(pages=None), r"answer \(200\)"),
        ):
            with (
                self.subTest(message=message),
                self._service(answer),
                self.assertLogs(module._logger, "ERROR") as logs,
                self.assertRaisesRegex(UserError, message) as caught,
            ):
                self.Report._render_qweb_pdf(self.report, self.partners[:1].ids)
            self.assertNotIn("secret", str(caught.exception))
            self.assertNotIn("me:secret", "".join(logs.output))

    def test_other_engines_are_untouched(self):
        with patch.object(module.requests, "get", side_effect=AssertionError):
            self.Report.get_pdf_engine_state("wkhtmltopdf")
            self.assertEqual(
                self.Report.get_pdf_engine_state("no-such-engine"), "install"
            )
            for method in ("_run_pdf_engine", "_run_pdf_engine_without_processing"):
                with self.assertRaises(NotImplementedError):
                    getattr(self.Report, method)("no-such-engine", "<p/>")

    def test_default_engine(self):
        self.report.report_type = "qweb-pdf"
        self.parameters.set_str("report.pdf_engine_default", "typst")
        with self._service() as post:
            self.Report._render_qweb_pdf(self.report, self.partners[1:2].ids)
        post.assert_called_once()
        uninstall_hook(self.env)
        self.assertEqual(self.Report._get_pdf_engine(self.report), "wkhtmltopdf")
        self.parameters.set_str("report.pdf_engine_default", "other")
        uninstall_hook(self.env)
        self.assertEqual(self.Report._get_pdf_engine(self.report), "other")


class HttpCommon(Common):
    """Lets the engine fetch real pages of this Odoo."""

    # Printing is a read-only request, but its stylesheets can still have to be stored.
    # Test cursors cannot do the one inside the other.
    _registry_readonly_enabled = False

    def setUp(self):
        super().setUp()
        # The pages the engine fetches from this process must see the test's records.
        # Core's Paper Muncher tests do the same.
        self.startPatcher(patch.object(module, "fetch", self._fetch))

    def _fetch(self, target, headers=None):
        headers = {"Host": "localhost", **(headers or {})}
        cookies = [headers.get("Cookie"), f"{TEST_CURSOR_COOKIE_NAME}=typst"]
        headers["Cookie"] = "; ".join(filter(None, cookies))
        with (
            patch.object(self, "http_request_key", "typst"),
            release_test_lock(),
            patch("odoo.tests.common._disable_flushing_cursor", True),
        ):
            return fetch(target, headers)


@tagged("post_install", "-at_install")
class TestTypstFetch(HttpCommon, HttpCase):
    """Real answers of this Odoo."""

    def _attachment(self, **values):
        return self.env["ir.attachment"].create({"name": "a.png", **values})

    def test_fetch(self):
        database = {"X-Odoo-Database": self.env.cr.dbname}
        image = {"raw": base64.b64decode(PIXEL), "mimetype": "image/png"}
        public = self._attachment(**image, public=True)
        for by_nginx in (False, True):
            options = {**config.options, "x_sendfile": by_nginx}
            with (
                self.subTest(by_nginx=by_nginx),
                patch.object(config, "options", options),
            ):
                target = f"/web/image/{public.id}/ä.png?unique=1"
                answer = self._fetch(target, database)
                self.assertEqual(answer, (200, "image/png", public.raw.content))
        # Someone who is not logged in gets the placeholder instead.
        private = self._attachment(**image)
        status, _type, body = self._fetch(f"/web/image/{private.id}", database)
        self.assertEqual(status, 200)
        self.assertNotEqual(body, private.raw.content)
        # Odoo sends a bundle's old address on to its new one.
        status, content_type, body = self._fetch(
            "/web/assets/0000000/web.report_assets_common.min.css", database
        )
        self.assertEqual((status, content_type[:8]), (200, "text/css"))
        self.assertTrue(body)
        self.assertEqual(self._fetch("/no/such/page", database)[0], 404)
        elsewhere = self._attachment(
            type="url", url="https://elsewhere.test/a.png", public=True
        )
        target = f"/web/content/{elsewhere.id}"
        self.assertEqual(self._fetch(target, database), (302, "", b""))

    def test_print_over_http(self):
        """The user's own rights apply to the images."""
        image = self._attachment(raw=base64.b64decode(PIXEL), mimetype="image/png")
        view = self.env["ir.ui.view"].search(
            [("key", "=", "base_report_typst.test_report")]
        )
        view.arch = re.sub(
            r"<img .*?/>", f'<img src="/web/image/{image.id}"/>', view.arch
        )
        self.authenticate("admin", "admin")
        self.update_session(debug="assets")
        with (
            patch.object(module.requests, "get", return_value=Answer()),
            patch.object(module.requests, "post", return_value=Answer()) as post,
            patch.object(
                session_store(), "delete", wraps=session_store().delete
            ) as end,
        ):
            answer = self.url_open(
                f"/report/pdf/{self.report.report_name}/{self.partners[1].id}"
                '?context={"force_report_rendering": true}'
            )
        self.assertEqual((answer.status_code, answer.content), (200, b"%PDF-"))
        payload = post.call_args.kwargs["json"]
        self.assertIn(PIXEL, payload["documents"][0]["body"])
        self.assertTrue(payload["stylesheets"])
        self.assertFalse([s for s in payload["stylesheets"] if "debug" in s])
        # The session it printed with is gone, and it was not the user's.
        [[session]] = [call.args for call in end.call_args_list]
        self.assertNotEqual(session.sid, self.session.sid)


@tagged("post_install", "-at_install")
class TestTypstService(HttpCommon, HttpCase):
    """Real PDFs. Needs the service, and is skipped without it."""

    def setUp(self):
        super().setUp()
        with mute_logger(module._logger.name):
            state = self.Report.get_pdf_engine_state("typst")
        if state != "ok":
            if os.getenv("ODOO_TYPST_REQUIRED"):
                self.fail("the odoo-typst service does not answer")
            raise unittest.SkipTest("the odoo-typst service does not answer")

    def _text(self, pdf):
        """The text of each page, without its spaces: older versions of the PDF
        library also put one where two letters are set closer together."""
        reader = PdfFileReader(io.BytesIO(pdf))
        return ["".join(page.extract_text().split()) for page in reader.pages]

    def assertPrinted(self, text, page):
        self.assertIn("".join(text.split()), page)

    def test_one_record(self):
        pdf = self.Report._render_qweb_pdf(self.report, self.partners[2].ids)[0]
        [page] = self._text(pdf)
        self.assertPrinted("Name: Typst `Three` #panic()", page)
        self.assertPrinted("Head Typst", page)
        self.assertPrinted("Page 1 of 1", page)

    def test_records_are_split_into_their_own_files(self):
        streams = self.Report._render_qweb_pdf_prepare_streams(
            self.report, {}, self.partners.ids
        )
        self.assertEqual(list(streams), self.partners.ids)
        pages = [self._text(s["stream"].getvalue()) for s in streams.values()]
        self.assertEqual([len(p) for p in pages], [2, 1, 1])
        self.assertPrinted("Page 2 of 2", pages[0][1])
        for text, partner in zip(pages, self.partners, strict=True):
            self.assertPrinted(partner.name, text[0])

    def test_a_pdf_without_a_report(self):
        pdf = self.Report._run_pdf_engine_without_processing(
            "typst", ["<p>One</p>", "<p>Two</p>"], header="<div>Same</div>"
        )
        pages = self._text(pdf)
        self.assertEqual(len(pages), 2)
        self.assertTrue(all("Same" in page for page in pages))
