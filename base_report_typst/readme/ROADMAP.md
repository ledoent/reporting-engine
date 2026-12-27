- Images and stylesheets on other servers are left out, with a warning in the log. The
  service opens no addresses, and the module only fetches from Odoo itself.
- A print without a user's request, such as one from a scheduled action, gets a placeholder
  for images that need a login.
- Background images are not drawn, for example those of survey certificates and event
  badges. Neither are rotated boxes and form fields.
- Scripts in a report do not run. Page numbers are filled in.
- The PDF has no bookmarks for its headings, and no title.
- Images of a report (`_run_image_engine`) still need wkhtmltoimage.
