"""Palette files are data. Only the web client derives the remaining display colors."""

import json
import os
import re
from pathlib import Path

from .access import unrestricted
from .api import endpoint, fields, unique_fields
from .collaboration import record, submission
from .errors import Problem, invalid
from .models import Appearance
from .operator_config import read_operator_file

MODES = ("light", "dark")
BUILTINS = {
    "builtin:" + name for name in ("stock", "graphite", "midnight", "forest", "paper", "contrast")
}
ROLES = frozenset(
    "canvas accent accentForeground surface surfaceRaised text textMuted border focus "
    "codeBackground codeForeground diffAdded diffRemoved diffAddedBackground diffRemovedBackground".split()
)
PERSONAL = re.compile(r"personal:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
SHARED = re.compile("shared:[a-z][a-z0-9-]{0,47}")
HEX = re.compile(r"#[0-9a-fA-F]{6}")
MAX_THEMES = 16
MAX_PALETTE_BYTES = 16 * 1024
PAIRS = (
    ("text", "canvas"),
    ("text", "surface"),
    ("text", "surfaceRaised"),
    ("textMuted", "canvas"),
    ("textMuted", "surface"),
    ("textMuted", "surfaceRaised"),
    ("accentForeground", "accent"),
    ("codeForeground", "codeBackground"),
    ("diffAdded", "diffAddedBackground"),
    ("diffRemoved", "diffRemovedBackground"),
    ("focus", "canvas"),
    ("focus", "surface"),
    ("focus", "surfaceRaised"),
)


def luminance(color):
    channels = (int(color[i : i + 2], 16) / 255 for i in (1, 3, 5))
    return sum(
        weight * (v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4)
        for v, weight in zip(channels, (0.2126, 0.7152, 0.0722), strict=True)
    )


def colors(values):
    if (
        not isinstance(values, dict)
        or values.keys() - ROLES
        or not all(isinstance(color, str) and HEX.fullmatch(color) for color in values.values())
    ):
        raise invalid("Use six-digit hex colors for the supported theme roles.")
    return values


def check_contrast(values):
    for foreground, background in PAIRS:
        if foreground in values and background in values:
            dark, light = sorted(luminance(values[key]) for key in (foreground, background))
            minimum = 3 if foreground == "focus" else 4.5
            if (light + 0.05) / (dark + 0.05) < minimum:
                raise invalid(f"Increase contrast between {foreground} and {background}.")


def palette_modes(palette):
    required = {"version", "name", "appearance", "canvas", "accent"}
    if not isinstance(palette, dict) or not required <= palette.keys() <= required | {
        "colors",
        "variants",
    }:
        raise invalid()
    mode = palette["appearance"]
    name = palette["name"]
    variants = palette.get("variants", {})
    if (
        type(palette["version"]) is not int
        or palette["version"] != 1
        or mode not in MODES
        or not isinstance(name, str)
        or not 1 <= len(name) <= 64
        or not name.isprintable()
        or not name.strip()
        or not isinstance(variants, dict)
        or variants.keys() - set(MODES)
    ):
        raise invalid("Check the palette version, name and mode.")
    base = colors({key: palette[key] for key in ("canvas", "accent")})
    base.update(colors(palette.get("colors", {})))
    check_contrast(base | colors(variants.get(mode, {})))
    for other in variants.keys() - {mode}:
        check_contrast(colors(variants[other]))
    if len(json.dumps(palette, separators=(",", ":")).encode()) > MAX_PALETTE_BYTES:
        raise invalid("The palette exceeds 16 KiB.")
    return {mode, *variants}


def library(document, pattern):
    if not isinstance(document, dict) or document.keys() != {"light", "dark", "themes"}:
        raise invalid()
    if not all(isinstance(document[mode], str) for mode in MODES):
        raise invalid()
    themes = document["themes"]
    if not isinstance(themes, list) or len(themes) > MAX_THEMES:
        raise invalid("Keep at most 16 themes in each library.")
    available = {}
    for item in themes:
        if not isinstance(item, dict) or item.keys() != {"id", "palette"}:
            raise invalid()
        key = item["id"]
        if not isinstance(key, str) or not pattern.fullmatch(key) or key in available:
            raise invalid()
        available[key] = palette_modes(item["palette"])
    return available


def catalog():
    path = os.environ.get("GIT_PLATFORM_THEMES")
    fallback = dict(light="builtin:stock", dark="builtin:stock", themes=[])
    if path is None:
        return dict(configuration="absent", **fallback), {}
    try:
        document = read_operator_file(Path(path))
        shared = library(document, SHARED)
        for mode in MODES:
            key = document[mode]
            if key not in BUILTINS and mode not in shared.get(key, ()):
                raise invalid()
        return dict(configuration="ready", **document), shared
    except (OSError, ValueError, RecursionError, Problem):
        return dict(configuration="invalid", **fallback), {}


@endpoint("GET", anonymous=True)
def themes(request):
    fields(request)
    return catalog()[0]


def current(user):
    saved = Appearance.objects.filter(user=user).first()
    if saved:
        return saved
    return Appearance(
        user=user, version=0, settings=dict(light="default", dark="default", themes=[])
    )


def replace(user, version, settings):
    if not re.fullmatch("0|[1-9][0-9]{0,17}", version):
        raise invalid()
    row = current(user)
    if row.version != int(version):
        raise Problem(
            409, "appearance_changed", "Reload your saved appearance before saving again."
        )
    try:
        document = json.loads(settings, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        raise invalid() from None
    personal = library(document, PERSONAL)
    shared = None
    for mode in MODES:
        key = document[mode]
        if key == "default" or key in BUILTINS or mode in personal.get(key, ()):
            continue
        if SHARED.fullmatch(key):
            # A removed shared variant must not block edits to the other slot.
            if key == row.settings[mode]:
                continue
            if shared is None:
                _, shared = catalog()
            if mode in shared.get(key, ()):
                continue
        raise invalid(f"Choose an available {mode} theme.")
    row.settings = document
    row.version += 1
    row.save()
    return {"version": row.version}


@endpoint("GET", "POST", atomic_read=True, atomic_post=True)
def preferences(request):
    unrestricted(request.principal)
    if request.method == "POST":
        attempt, data = submission(request, "version", "settings")
        return record(attempt, replace, request.user, **data)
    fields(request)
    row = current(request.user)
    return {"user": request.user.username, "version": row.version, "settings": row.settings}
