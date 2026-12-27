The service runs beside Odoo. There is no published image yet, so build it, and give it the
fonts Odoo ships:

```sh
docker build -t odoo-typst https://github.com/ledoent/odoo-typst.git
docker run -d --restart unless-stopped -p 127.0.0.1:7777:7777 \
  -v /path/to/odoo/addons/web/static:/web:ro odoo-typst
```

If Odoo itself runs in Docker, the
[instructions of odoo-typst](https://github.com/ledoent/odoo-typst#run) say how to get the
fonts out of its image.

The service has no authentication. Keep it on localhost or a private network. Update it
together with this module.
