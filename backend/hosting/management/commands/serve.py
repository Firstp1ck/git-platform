import gc
import signal

from django.core.management.base import BaseCommand, CommandError
from django.core.wsgi import get_wsgi_application
from django.db import connections
from waitress import serve

from hosting.errors import GIT_LIMIT
from hosting.git import drain


def stop(signum, frame):
    # Waitress catches SystemExit to stop its request loop and drain workers.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    raise SystemExit(0)


class Command(BaseCommand):
    help = "Run the local server on 127.0.0.1."
    requires_migrations_checks = True

    def add_arguments(self, parser):
        parser.add_argument("--port", type=int, default=8000)

    def handle(self, port, **options):
        if not 1 <= port <= 65535:
            raise CommandError("Invalid port.")
        previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            # Waitress counts chunk framing. Django enforces the decoded limit.
            serve(
                get_wsgi_application(),
                host="127.0.0.1",
                port=port,
                max_request_body_size=GIT_LIMIT + 1024**2 + 1,
            )
        finally:
            try:
                drain()
            finally:
                gc.collect()
                connections.close_all()
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
