"""Keep opaque space and plan identifiers out of Django request diagnostics."""

import re

PRIVATE_ROUTE = re.compile(r"^/(?:git/spaces/|api/v1/repos/[0-9]+/space(?:s(?:/|$)|-))")


class RedactPrivatePath:
    def filter(self, record):
        request = getattr(record, "request", None)
        if request and PRIVATE_ROUTE.match(request.path_info):
            record.msg = "Private space request returned HTTP %s."
            record.args = (getattr(record, "status_code", "error"),)
            record.exc_info = record.exc_text = None
        return True
