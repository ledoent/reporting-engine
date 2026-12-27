Prints Odoo's PDF reports with [odoo-typst](https://github.com/ledoent/odoo-typst)
instead of wkhtmltopdf.

odoo-typst is a small service that lays out Odoo's report HTML with
[Typst](https://typst.app). It follows the CSS rules of wkhtmltopdf's old WebKit, so
existing reports keep their look and their page breaks.

This module plugs it into the PDF engine interface that Odoo 20.0 introduced. It sends
the stylesheets and images along with the report. The service never calls Odoo back, so
printing cannot run out of workers.
