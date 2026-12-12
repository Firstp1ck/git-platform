from django.urls import path, re_path

from . import api, http, transport
from .access import SLUG

handler400 = http.bad_request
handler404 = http.not_found
handler500 = http.failure

ID = r"[1-9][0-9]{0,17}"
REPO = rf"^api/v1/repos/(?P<pk>{ID})"
PULL = rf"{REPO}/pulls/(?P<number>{ID})"

urlpatterns = [
    re_path(r"^api/v1/(?P<action>session|login|logout)\Z", api.session),
    path("api/v1/repos", api.repos),
    re_path(REPO + r"(?:/(?P<view>branches|tree|blob))?\Z", api.repository),
    re_path(REPO + r"/pulls\Z", api.pulls),
    re_path(PULL + r"(?:/(?P<view>files|patch))?\Z", api.detail),
    re_path(PULL + r"/comments\Z", api.comments),
    re_path(
        rf"^git/(?P<owner>{SLUG})/(?P<name>{SLUG})\.git/(?P<endpoint>info/refs|git-upload-pack|git-receive-pack)\Z",
        transport.remote,
    ),
    path("assets/<path:asset>", http.web),
    re_path(r"^(?!(?:api|assets|git)(?:/|$)).*\Z", http.web),
]
