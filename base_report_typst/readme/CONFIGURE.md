Nothing changes until a report uses the engine:

- for one report, set its type to *PDF (Typst)*;
- for every report of type *PDF*, set the system parameter `report.pdf_engine_default` to
  `typst`. Removing the module takes that back.

The address of the service is the system parameter `report.typst_url`, or the environment
variable `ODOO_TYPST_URL`, or `http://127.0.0.1:7777`.

There is no silent change to wkhtmltopdf. When the service does not answer, the web client
says so and opens the report as a web page, as it does for any engine that is broken. It
remembers that until the page is reloaded. A print from elsewhere, such as an email, fails
with an error.
