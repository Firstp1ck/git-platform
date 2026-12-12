import os
import sys
from contextlib import ExitStack
from tempfile import TemporaryDirectory

from django.core.management import execute_from_command_line

if __name__ == "__main__":
    os.umask(0o077)
    os.environ["DJANGO_SETTINGS_MODULE"] = "hosting.settings"
    with ExitStack() as stack:
        if sys.argv[1:2] == ["test"]:
            os.environ["GIT_PLATFORM_DATA"] = stack.enter_context(TemporaryDirectory())
        execute_from_command_line(sys.argv)
