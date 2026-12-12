from django.core.management.base import BaseCommand, CommandError
from django.core.wsgi import get_wsgi_application
from waitress import serve

from hosting.errors import GIT_LIMIT


class Command(BaseCommand):
    help = "Run the local server on 127.0.0.1."
    requires_migrations_checks = True

    def add_arguments(self, parser):
        parser.add_argument("--port", type=int, default=8000)

    def handle(self, port, **options):
        if not 1 <= port <= 65535:
            raise CommandError("Invalid port.")
        serve(
            get_wsgi_application(), host="127.0.0.1", port=port, max_request_body_size=GIT_LIMIT + 1
        )
