# Copyright 2026 Ledo Enterprises
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl).
"""Fetch a URL of this Odoo from inside the current process.

A report's stylesheets, barcodes and images are served by Odoo itself. Asking for
them over HTTP needs a second worker while the first one waits, and when every
worker prints at the same time there is none left. Core's Paper Muncher engine
avoids that by calling the WSGI application directly. So does this.
"""

import threading

from werkzeug.test import Client, ClientRedirectError

from odoo.http.router import root
from odoo.http.server_log import reset_thread_info, run_in_isolated_context


def fetch(target, headers):
    """GET ``target`` (path and query), following redirects.

    :param headers: at least the ``Host``
    :returns: ``(status, content type, body)``
    """
    if not hasattr(threading.current_thread(), "query_count"):
        reset_thread_info()  # set by the HTTP server, but not in crons and shells
    return run_in_isolated_context(_fetch, target, headers)


def _fetch(target, headers):
    # With cookies of its own, the client would drop the one in the headers.
    client = Client(root, use_cookies=False)
    base_url = f"http://{headers['Host']}"
    try:
        response = client.get(
            target,
            base_url=base_url,
            headers=headers,
            follow_redirects=True,
            buffered=True,
        )
    except (ClientRedirectError, RuntimeError):
        return 302, "", b""  # to another server, or in circles
    body = response.data
    if sendfile := response.headers.get("X-Sendfile"):
        with open(sendfile, "rb") as file:
            body = file.read()
    return response.status_code, response.headers.get("Content-Type", ""), body
