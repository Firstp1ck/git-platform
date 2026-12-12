from django.http import JsonResponse


class Problem(Exception):
    def __init__(self, status, code, detail):
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail

    def response(self):
        return JsonResponse({"code": self.code, "detail": self.detail}, status=self.status)


class Limit(Problem):
    def __init__(self):
        super().__init__(
            413, "limit_exceeded", "The request or result exceeds the local size limit."
        )


class Unavailable(Problem):
    def __init__(self, operation):
        super().__init__(503, "service_unavailable", f"{operation} failed. Try again.")


def invalid(detail="Check the request fields."):
    return Problem(400, "invalid_input", detail)


def missing():
    return Problem(404, "not_found", "Resource not found.")


def missing_path():
    return Problem(404, "path_not_found", "Path not found.")


LIST_LIMIT = 1000
FILE_LIMIT = 500
JSON_LIMIT = 1024**2
PREVIEW_LIMIT = 512 * 1024
GIT_LIMIT = 64 * 1024**2


def bounded(items, limit=LIST_LIMIT):
    if len(items) > limit:
        raise Limit()
    return items
