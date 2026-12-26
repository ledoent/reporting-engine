# Copyright 2026 Ledo Enterprises
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl).
import base64
import io
import itertools
import logging
import os
import re
from contextlib import ExitStack
from urllib.parse import urljoin, urlsplit

import lxml.html
import requests

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.http import request
from odoo.http.session import session_store, update_session_token
from odoo.tools.pdf import (
    ArrayObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    PdfFileReader,
    PdfFileWriter,
    create_string_object,
)

from ..local_fetch import fetch

_logger = logging.getLogger(__name__)

ENGINE = "typst"
DEFAULT_URL = "http://127.0.0.1:7777"
HEALTH_TIMEOUT = 3
RENDER_TIMEOUT = 300

# Values a report template can set on its <html> tag, and what they replace. Lengths are
# in millimetres unless they say otherwise, as they are for wkhtmltopdf.
PAPERFORMAT_OVERRIDES = {
    "data-report-margin-top": "margin_top",
    "data-report-margin-bottom": "margin_bottom",
    "data-report-header-spacing": "header_spacing",
    "data-report-dpi": "dpi",
}
NUMBER = re.compile(r"(\d+\.?\d*|\.\d+)\s*(mm|cm|in|pt|)", re.IGNORECASE)
MILLIMETRES = {"": 1, "mm": 1, "cm": 10, "in": 25.4, "pt": 25.4 / 72}
PAPERFORMAT_FIELDS = (
    "format",
    "orientation",
    "page_width",
    "page_height",
    "margin_top",
    "margin_bottom",
    "margin_left",
    "margin_right",
    "header_spacing",
    "header_line",
    "dpi",
    "disable_shrinking",
)
# What wkhtmltopdf does when it is given no paper format.
NO_PAPERFORMAT = {
    "format": "A4",
    "margin_top": 10,
    "margin_bottom": 10,
    "margin_left": 10,
    "margin_right": 10,
    "header_spacing": 0,
    "dpi": 96,
}


class IrActionsReport(models.Model):
    _inherit = "ir.actions.report"

    report_type = fields.Selection(
        selection_add=[("qweb-pdf-typst", "PDF (Typst)")],
        ondelete={"qweb-pdf-typst": "set qweb-pdf"},
    )

    def _get_typst_url(self):
        return (
            self.env["ir.config_parameter"].sudo().get_str("report.typst_url")
            or os.getenv("ODOO_TYPST_URL")
            or DEFAULT_URL
        ).rstrip("/")

    @api.model
    def get_pdf_engine_state(self, engine_name):
        if engine_name != ENGINE:
            return super().get_pdf_engine_state(engine_name)
        try:
            response = requests.get(
                f"{self._get_typst_url()}/health", timeout=HEALTH_TIMEOUT
            )
            response.raise_for_status()
            known = response.json().get("status") == "ok"
        except (requests.RequestException, ValueError, AttributeError) as error:
            _logger.warning("The odoo-typst service does not answer: %s", error)
            return "broken"
        if not known:
            _logger.warning("Something else answers at the address of odoo-typst")
        return "ok" if known else "broken"

    def _run_pdf_engine(
        self, engine_name, html, report_ref=False, landscape=False, **kwargs
    ):
        if engine_name != ENGINE:
            return super()._run_pdf_engine(
                engine_name, html, report_ref, landscape, **kwargs
            )
        report = self._get_report(report_ref).with_context(debug=False)
        bodies, res_ids, header, footer, overrides = report._prepare_html(
            html, report_model=report.model
        )
        content, pages = self._typst_render(
            bodies,
            header,
            footer,
            self._typst_paperformat(report.get_paperformat(), landscape, overrides),
        )
        return self._typst_add_outlines(content, pages, res_ids), res_ids

    def _run_pdf_engine_without_processing(
        self,
        engine_name,
        bodies,
        report_ref=False,
        *,
        header=None,
        footer=None,
        landscape=False,
        specific_paperformat_args=None,
        **kwargs,
    ):
        if engine_name != ENGINE:
            return super()._run_pdf_engine_without_processing(
                engine_name,
                bodies,
                report_ref,
                header=header,
                footer=footer,
                landscape=landscape,
                specific_paperformat_args=specific_paperformat_args,
                **kwargs,
            )
        report = self._get_report(report_ref) if report_ref else self
        paperformat = report.get_paperformat()
        return self._typst_render(
            bodies,
            header,
            footer,
            self._typst_paperformat(paperformat, landscape, specific_paperformat_args),
        )[0]

    def _typst_paperformat(self, paperformat, landscape=False, overrides=None):
        overrides = overrides or {}
        values = (
            {name: paperformat[name] for name in PAPERFORMAT_FIELDS}
            if paperformat
            else dict(NO_PAPERFORMAT)
        )
        if values["format"] == "custom" and not (
            values["page_width"] and values["page_height"]
        ):
            values["format"] = "A4"  # as wkhtmltopdf has it
        for attribute, field in PAPERFORMAT_OVERRIDES.items():
            value = str(overrides.get(attribute, "")).strip()
            if not value:
                continue
            number = NUMBER.fullmatch(value)
            if not number:
                raise UserError(
                    self.env._(
                        "The report has a value for %(attribute)s that is not a "
                        "number: %(value)s",
                        attribute=attribute,
                        value=value,
                    )
                )
            values[field] = float(number[1]) * MILLIMETRES[number[2].lower()]
        if landscape or (landscape is None and overrides.get("data-report-landscape")):
            values["orientation"] = "Landscape"
        # Unset selections are False here, and the service expects text or nothing.
        return {name: value for name, value in values.items() if value is not False}

    def _typst_render(self, bodies, header, footer, paperformat):
        """Send the pages to the service.

        :returns: the PDF, and how many pages each body takes
        """
        bodies = list(bodies)
        headers = self._typst_split(
            header, "minimal_layout_report_headers", len(bodies)
        )
        footers = self._typst_split(
            footer, "minimal_layout_report_footers", len(bodies)
        )
        with ExitStack() as stack:
            asked_by = self._typst_headers(stack)
            stylesheets, images = {}, {}

            def prepare(page):
                if not page or not page.strip():
                    return page
                return self._typst_inline(page, stylesheets, images, asked_by)

            payload = {
                "documents": [
                    {"body": prepare(b), "header": prepare(h), "footer": prepare(f)}
                    for b, h, f in zip(bodies, headers, footers, strict=True)
                ],
                "stylesheets": {k: v for k, v in stylesheets.items() if v is not None},
                "paperformat": paperformat,
            }
        try:
            response = requests.post(
                f"{self._get_typst_url()}/render", json=payload, timeout=RENDER_TIMEOUT
            )
        except requests.ReadTimeout as error:
            _logger.error("The odoo-typst service takes too long: %s", error)
            raise UserError(
                self.env._(
                    "The PDF could not be created. The Typst service did not finish in "
                    "%s seconds.",
                    RENDER_TIMEOUT,
                )
            ) from error
        except requests.RequestException as error:
            _logger.error("The odoo-typst service failed: %s", error)
            raise UserError(
                self.env._(
                    "The PDF could not be created. The Typst service does not answer."
                )
            ) from error
        pages = response.headers.get("X-Document-Pages")
        if response.status_code == 200 and pages:
            return response.content, [int(n) for n in pages.split(",")]
        text = response.text[:1000]
        _logger.error("odoo-typst answered %s: %s", response.status_code, text)
        if response.status_code == 422:  # it says what is wrong with the report
            raise UserError(
                self.env._(
                    "The PDF could not be created. The Typst service reports: %s", text
                )
            )
        raise UserError(
            self.env._(
                "The PDF could not be created. The Typst service gave an unexpected "
                "answer (%s).",
                response.status_code,
            )
        )

    def _typst_split(self, page, box_id, count):
        """Give every record its own header or footer page.

        ``_prepare_html`` puts those of all records in one page, where a script picks
        the right one while wkhtmltopdf prints. A page without that box is the same
        for every record.
        """
        if not page:
            return [None] * count
        root = lxml.html.document_fromstring(page)
        boxes = root.xpath("//*[@id=$box_id]", box_id=box_id)
        if not boxes:
            return [page] * count
        box, children, pages = boxes[0], list(boxes[0]), []
        box.text = None
        for child in children:
            child.tail = None
        for index in range(count):
            box[:] = children[index : index + 1]
            has_own = index < len(children)
            pages.append(
                lxml.html.tostring(root, encoding="unicode") if has_own else None
            )
        return pages

    def _typst_headers(self, stack):
        """Who asks for the images: this user, in a session for this print only."""
        # A `dbfilter` can choose the database by the host.
        host = urlsplit(self._get_report_url()).netloc or "localhost"
        if not (request and request.db):
            return {"Host": host, "X-Odoo-Database": self.env.cr.dbname}
        session = session_store().new()
        session.update({**request.session, "_trace_disable": True})
        if session.uid:
            update_session_token(session, self.env)
        session_store().save(session)
        stack.callback(session_store().delete, session)
        return {"Host": host, "Cookie": f"session_id={session.sid}"}

    def _typst_inline(self, page, stylesheets, images, headers):
        """Fetch a page's stylesheets, and put its images in.

        The service opens no URLs. ``stylesheets`` and ``images`` hold what was
        already fetched, by address. Links stay in the page: body, header and footer
        have different styles.
        """
        root = lxml.html.document_fromstring(page)
        base = next(iter(root.xpath("//base/@href")), self._get_report_url())
        for link in root.xpath("//link[@rel='stylesheet'][@href]"):
            target = self._typst_local_target(base, link.get("href"))
            if target and target not in stylesheets:
                stylesheets[target] = self._typst_stylesheet(target, headers)
            if target and stylesheets[target] is not None:
                link.set("href", target)
            else:
                _logger.warning("Stylesheet left out of a report: %s", link.get("href"))
                link.drop_tree()
        for script in root.xpath("//script"):
            script.drop_tree()
        for img in root.xpath("//img[@src]"):
            src = img.get("src").strip()
            if not src or src.startswith("data:"):
                continue
            if src not in images:
                images[src] = self._typst_image(base, src, headers)
            img.set("src", images[src])
        return lxml.html.tostring(root, encoding="unicode")

    def _typst_local_target(self, base, url):
        """Path and query of ``url`` if it is on this server, else ``None``.

        ``base`` is ``report.url``, which can be an internal address. Pages can also
        hold the public one.
        """
        public = self.env["ir.config_parameter"].sudo().get_str("web.base.url")
        parts = urlsplit(urljoin(base, url))
        if parts.netloc not in {urlsplit(base).netloc, urlsplit(public).netloc}:
            return None
        path = "/" + parts.path.lstrip("/")
        return path + (f"?{parts.query}" if parts.query else "")

    def _typst_stylesheet(self, target, headers):
        """The text of a stylesheet, or nothing if there is none."""
        status, _content_type, body = fetch(target, headers)
        if status == 200:
            return body.decode(errors="replace")
        if target.startswith("/web/assets/"):
            # Without Odoo's own styles a report is unreadable, so do not print it.
            raise UserError(
                self.env._(
                    "The PDF could not be created: %(address)s answered %(status)s.",
                    address=target,
                    status=status,
                )
            )
        return None

    def _typst_image(self, base, src, headers):
        """The image as a ``data:`` address, or nothing if it cannot be read."""
        target = self._typst_local_target(base, src)
        if not target:
            _logger.warning(
                "Image left out of a report, it is on another server: %s", src
            )
            return ""
        status, content_type, body = fetch(target, headers)
        if status != 200:
            _logger.warning("Image left out of a report: %s answered %s", src, status)
            return ""
        return f"data:{content_type};base64,{base64.b64encode(body).decode()}"

    def _typst_add_outlines(self, content, pages, res_ids):
        """Mark where each record starts.

        Core cuts the PDF of several records into one file each by reading the outline
        that wkhtmltopdf makes from the headings, in wkhtmltopdf's own format: named
        destinations that hold a page index.
        """
        if not res_ids:  # the template has no "article", so no page belongs to a record
            return content
        starts, first_page = [], 0
        for index, (res_id, count) in enumerate(zip(res_ids, pages, strict=True)):
            if not index or res_id != res_ids[index - 1]:
                starts.append(first_page)
            first_page += count
        # With one page for each record, core needs no outline.
        if len(starts) in (1, first_page):
            return content
        reader, writer = PdfFileReader(io.BytesIO(content)), PdfFileWriter()
        writer.clone_reader_document_root(reader)
        root = writer._root_object
        outlines = DictionaryObject({NameObject("/Type"): NameObject("/Outlines")})
        outlines_ref = writer._add_object(outlines)
        destinations, items = DictionaryObject(), []
        for number, page in enumerate(starts, 1):
            name = NameObject(f"/record{number}")
            destinations[name] = ArrayObject([NumberObject(page), NameObject("/Fit")])
            item = DictionaryObject(
                {
                    NameObject("/Title"): create_string_object(str(number)),
                    NameObject("/Parent"): outlines_ref,
                    NameObject("/Dest"): name,
                }
            )
            items.append((item, writer._add_object(item)))
        for (item, ref), (following, following_ref) in itertools.pairwise(items):
            item[NameObject("/Next")] = following_ref
            following[NameObject("/Prev")] = ref
        outlines[NameObject("/First")] = items[0][1]
        outlines[NameObject("/Last")] = items[-1][1]
        outlines[NameObject("/Count")] = NumberObject(len(items))
        root[NameObject("/Outlines")] = outlines_ref
        root[NameObject("/Dests")] = writer._add_object(destinations)
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()
