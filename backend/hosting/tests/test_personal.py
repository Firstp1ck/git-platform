from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction

from hosting.models import (
    Estimate,
    Fork,
    Issue,
    LanguageCount,
    LatestChange,
    PendingReceive,
    Pin,
    PinVersion,
    Repository,
    Star,
    Team,
    TeamMember,
)

from .test_discovery import API, DiscoveryCase
from .test_reviews import key

LIBRARY = API + "/library"
STARS = LIBRARY + "/stars"
RECENT = API + "/recent"
FEED = API + "/feed"
PINS = API + "/account/pins"
ALEX = API + "/people/alex"


def ids(page):
    return [item["repo"]["id"] for item in page["items"]]


class LibraryTests(DiscoveryCase):
    def setUp(self):
        super().setUp()
        self.first = Repository.objects.get()
        self.lab = self.first.owner
        self.alex = User.objects.get(username="alex")

    def test_queries_and_authority(self):
        for route in (LIBRARY, STARS, RECENT, FEED, PINS):
            self.error(self.client.get(route), 401, "auth_required")
            self.error(self.owner.get(route + "?unexpected=1"), 400, "invalid_input")
        for route in (PINS, FEED):
            self.error(self.scoped().get(route), 403, "forbidden")
        self.error(self.post(self.scoped(), PINS), 403, "forbidden")
        for query in (
            "q=",
            "q=%20",
            "q=%FF",
            "q=b&q=a",
            "page=0",
            "page=0001",
            "page=1000000000",
            "sort=starred",
            "min_stars=00",
            "min_stars=-1",
            "min_stars=1000000000000000000",
            "days=1",
            "language=Python",
            "visibility=hidden",
            "owner=Lab",
            "role=guest",
            "kind=",
            "ownership=us",
            "before=1",
            "sort=asc",
            "=1",
        ):
            with self.subTest(query=query):
                self.error(self.owner.get(LIBRARY + "?" + query), 400, "invalid_input")
        for path in (RECENT + "?sort=name", RECENT + "?q=", FEED + "?q=a"):
            self.error(self.owner.get(path), 400, "invalid_input")

    def test_star_paging_membership_and_search(self):
        more = Repository.objects.bulk_create(
            [
                Repository(name=f"book-{i:02}", owner=self.lab, ready=True, visibility="public")
                for i in range(26)
            ]
        )
        for repo in [*more[1:], more[0], self.first]:
            Star.objects.create(user=self.alex, repo=repo)
        with patch("hosting.git.subprocess.Popen", side_effect=AssertionError):
            first = self.member.get(STARS).json()
            self.assertEqual((first["total"], first["unknown"], first["next"]), (27, 26, 2))
            self.assertEqual(ids(first)[:2], [1, 2])
            self.assertEqual(ids(self.member.get(STARS + "?page=2").json()), [4, 3])
            self.assertEqual(
                self.member.get(STARS + "?page=999999999").json(),
                {
                    "items": [],
                    "page": 999999999,
                    "next": None,
                    "total": 27,
                    "unknown": 26,
                },
            )
            self.assertEqual(
                ids(self.member.get(STARS + "?role=visitor&q=LAB/book-01").json()), [3]
            )
            self.assertEqual(ids(self.member.get(RECENT).json()), list(range(27, 12, -1)))
            self.assertTrue(self.member.get(RECENT).json()["more"])
            self.assertEqual(ids(self.member.get(RECENT + "?q=RELAY").json()), [1])
            for q in ("_", "%"):
                self.assertEqual(self.member.get(STARS, {"q": q}).json()["total"], 0)
        scoped = self.scoped()
        self.assertEqual(ids(scoped.get(STARS).json()), [1])
        call_command("revoke", "lab/relay", "alex")
        for path in (LIBRARY, STARS, RECENT):
            self.assertEqual(ids(scoped.get(path).json()), [])
            self.assertEqual(ids(self.member.get(path + "?q=relay").json()), [])
        self.assertEqual(self.member.get(STARS).json()["total"], 26)

    def test_roles_grants_teams_and_ownership_are_independent(self):
        self.publish()
        self.assertEqual(ids(self.owner.get(LIBRARY + "?role=owner").json()), [1])
        for scope, role in (("read", "reader"), ("write", "writer")):
            client = self.scoped("lab", scope)
            page = client.get(LIBRARY + f"?role={role}&ownership=mine").json()
            self.assertEqual(ids(page), [1])
            self.assertEqual(page["items"][0]["repo"]["role"], role)
            self.assertEqual(client.get(LIBRARY + "?role=owner").json()["total"], 0)
            self.assertEqual(client.get(LIBRARY + "?role=visitor").json()["total"], 0)
        query = LIBRARY + "?owner=lab&ownership=others&visibility=public&role="
        self.assertEqual(ids(self.member.get(query + "reader").json()), [1])
        call_command("revoke", "lab/relay", "alex")
        team = Team.objects.create(repo=self.first, name="group", role="reader")
        TeamMember.objects.create(team=team, user=self.alex)
        self.assertEqual(ids(self.member.get(query + "reader").json()), [1])
        Team.objects.update(role="writer")
        self.assertEqual(ids(self.member.get(query + "reader").json()), [])
        self.assertEqual(ids(self.member.get(query + "writer").json()), [1])
        self.assertEqual(
            self.member.get(LIBRARY + "?role=writer&ownership=mine").json()["total"], 0
        )

    def test_days_precision_ties_unknowns_and_fork_provenance(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.publish()
        second = Repository.objects.create(owner=self.lab, name="a")
        third = Repository.objects.create(owner=self.lab, name="b", ready=True)
        parent = Repository.objects.create(owner=self.alex, name="hidden", ready=True)
        Fork.objects.create(
            target=second, source=parent, owner=self.lab, request_id=uuid4(), staging_id=uuid4()
        )
        second.ready = True
        second.save(update_fields=["ready"])
        Star.objects.create(repo=second, user=self.lab)
        Star.objects.create(repo=second, user=self.alex)
        now = datetime(2026, 12, 12, 21, 0, 0, 123456, tzinfo=UTC)
        cutoff = now - timedelta(days=7)
        for repo, when in ((self.first, cutoff), (second, cutoff - timedelta(microseconds=1))):
            LatestChange.objects.create(repo=repo, at=when, kind="push")
        with patch("hosting.library.timezone.now", return_value=now):
            page = self.owner.get(LIBRARY).json()
            self.assertEqual(ids(page), [1, 2, 3])
            self.assertEqual(
                page["items"][0]["change"], {"kind": "push", "at": "2026-12-05T21:00:00.123Z"}
            )
            self.assertEqual(page["items"][1]["change"], page["items"][0]["change"])
            self.assertEqual(ids(self.owner.get(LIBRARY + "?days=7").json()), [1])
            self.assertEqual(ids(self.owner.get(LIBRARY + "?days=30&sort=stars").json()), [2, 1])
            self.assertEqual(ids(self.owner.get(LIBRARY + "?sort=name").json()), [2, 3, 1])
            self.assertEqual(
                ids(self.owner.get(LIBRARY + "?min_stars=2&kind=original").json()), [2]
            )
            self.assertEqual(ids(self.owner.get(LIBRARY + "?kind=fork").json()), [])
            Repository.objects.filter(pk=parent.pk).update(visibility="public")
            self.assertEqual(ids(self.owner.get(LIBRARY + "?kind=fork").json()), [2])
            self.assertEqual(
                self.owner.get(LIBRARY + "?language=python&days=90").json()["unknown"], 1
            )
            self.assertIsNone(page["items"][2]["change"])
            self.assertEqual(third.pk, 3)

    def test_all_star_filters_and_missing_estimates_share_access_rules(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.publish()
        call_command("revoke", "lab/relay", "alex")
        LanguageCount.objects.create(estimate_id=1, language="python", files=1)
        for name, visibility in (("relay-unknown", "public"), ("relay-hidden", "private")):
            Repository.objects.create(owner=self.lab, name=name, ready=True, visibility=visibility)
        for repo in Repository.objects.all():
            Star.objects.create(user=self.alex, repo=repo)
            Issue.objects.create(repo=repo, author=self.lab, title="test", number=1)
        page = self.member.get(
            STARS,
            dict(
                q="relay",
                owner="lab",
                ownership="others",
                role="visitor",
                visibility="public",
                min_stars="1",
                days="7",
                language="python",
                kind="original",
                sort="changed",
            ),
        ).json()
        self.assertEqual((ids(page), page["unknown"], page["total"]), ([1], 1, 1))
        self.assertEqual(
            page["items"], self.member.get(RECENT + "?q=lab/relay").json()["items"][1:]
        )
        self.assertEqual(self.member.get(STARS + "?language=python").json()["unknown"], 1)

    def test_feed_distinct_overlap_ranking_and_coverage(self):
        def indexed(owner, *keys, visibility="public"):
            repo = Repository.objects.create(
                owner=owner, name=key(), ready=True, visibility=visibility
            )
            estimate = Estimate.objects.create(repo=repo, visibility_version=0, tip="a" * 40)
            for language in keys:
                LanguageCount.objects.create(
                    estimate=estimate, language=language, files=9 if language == "go" else 1
                )
            return repo

        indexed(self.lab, "rust", visibility="private")
        indexed(self.alex, "rust")
        source = indexed(self.lab, "go", "c")
        indexed(self.lab, "go")
        best = indexed(self.alex, "go", "c")
        single = indexed(self.alex, "go")
        older = indexed(self.alex, "c")
        newer = indexed(self.alex, "c")
        Star.objects.create(user=self.lab, repo=indexed(self.alex, "go", "c"))
        Star.objects.create(user=self.alex, repo=best)
        LatestChange.objects.create(repo=single, at=datetime.now(UTC), kind="release")
        for owner in (self.lab, self.alex):
            Repository.objects.create(owner=owner, name="unknown", ready=True, visibility="public")
            Repository.objects.create(owner=owner, name="unfinished", visibility="public")
        with patch("hosting.git.subprocess.Popen", side_effect=AssertionError):
            feed = self.owner.get(FEED).json()
            self.assertEqual(feed["signals"], ["c", "go"])
            self.assertEqual((feed["unknown_sources"], feed["unknown_candidates"]), (1, 1))
            self.assertEqual(ids(feed), [best.pk, single.pk, newer.pk, older.pk])
            self.assertEqual(feed["items"][0]["overlap"], ["c", "go"])
            self.assertEqual(feed["items"][0]["stars"], 1)
            PendingReceive.objects.create(repo=source, baseline=None)
            PendingReceive.objects.create(repo=best, baseline=None)
            feed = self.owner.get(FEED).json()
            self.assertEqual(feed["signals"], ["go"])
            self.assertEqual((feed["unknown_sources"], feed["unknown_candidates"]), (2, 2))
            self.assertEqual(ids(feed), [single.pk])
            self.assertEqual(self.owner.get(LIBRARY + "?language=c").json()["total"], 0)
            Repository.objects.filter(owner=self.lab).update(visibility="private")
            self.assertEqual(self.owner.get(FEED).json()["items"], [])


class PinTests(DiscoveryCase):
    def setUp(self):
        super().setUp()
        self.publish()
        self.first = Repository.objects.get()
        self.alex = User.objects.get(username="alex")
        self.second = Repository.objects.create(
            owner=self.first.owner, name="second", ready=True, visibility="public"
        )
        self.write(self.member, API + "/account/profile", bio="Collector")

    def save(self, **data):
        return self.write(
            self.member, PINS, **{"version": "0", "ids": "1", "confirm": "public", **data}
        )

    def test_eligibility_consent_noop_and_exact_replay(self):
        for value in ("0", "1,1", "01", "1, 2", "１", "2,", "1" * 19, "," * 12, "1," * 12 + "1"):
            self.error(self.save(ids=value), 400, "invalid_input")
        for version in ("00", "-1", "1" * 19, " 0", 0):
            self.error(self.save(version=version), 400, "invalid_input")
        self.error(self.save(ids=",".join(map(str, range(1, 14)))), 413, "limit_exceeded")
        self.error(self.save(confirm=""), 400, "invalid_input")
        self.error(self.save(confirm="yes"), 400, "invalid_input")
        self.error(self.save(), 409, "pin_unavailable")
        self.error(self.save(ids="99"), 409, "pin_unavailable")
        self.change("/star", self.member, state="starred")
        self.publish("private")
        self.error(self.save(), 409, "pin_unavailable")
        self.publish()
        self.assertEqual(self.save(ids="").json(), {"ok": True})
        self.assertEqual(self.member.get(PINS).json(), {"version": 0, "items": []})
        request_id = key()
        self.assertEqual(self.save(request_id=request_id).json(), {"ok": True})
        self.error(self.save(request_id=request_id, ids=""), 409, "request_id_conflict")
        self.assertEqual(self.save(version="1", confirm="").json(), {"ok": True})
        self.assertEqual(self.member.get(PINS).json()["version"], 1)
        self.change("/star", self.member, state="unstarred")
        self.error(self.save(version="1", confirm=""), 409, "pins_changed")
        self.assertEqual(self.save(request_id=request_id).json(), {"ok": True})
        self.change("/star", self.member, state="starred")
        self.assertEqual(self.member.get(PINS).json(), {"version": 2, "items": []})

    def test_order_scoped_reads_and_profile_loss(self):
        for repo in (self.first, self.second):
            Star.objects.create(user=self.alex, repo=repo)
        self.assertEqual(self.save(ids="2,1").json(), {"ok": True})
        for client in (self.client, self.member):
            self.assertEqual(
                client.get(ALEX).json(),
                {"user": "alex", "bio": "Collector", "repositories": 0, "contributions": 0},
            )
            public = client.get(ALEX + "/pins").json()
            self.assertEqual(list(public), ["items"])
            self.assertEqual([row["id"] for row in public["items"]], [2, 1])
        scoped = self.scoped()
        self.assertEqual([row["id"] for row in scoped.get(ALEX + "/pins").json()["items"]], [1])
        self.save(version="1", ids="1,2")
        self.publish("private")
        self.publish()
        for suffix in ("", "/pins", "/repos", "/activity"):
            self.error(scoped.get(ALEX + suffix), 404, "not_found")
        state = self.member.get(PINS).json()
        self.assertEqual(state["version"], 3)
        self.assertEqual([row["id"] for row in state["items"]], [2])
        Repository.objects.filter(pk=2).update(ready=False)
        Repository.objects.filter(pk=2).update(ready=True)
        self.assertEqual(self.member.get(PINS).json(), {"version": 4, "items": []})
        for suffix in ("", "/pins", "/repos", "/activity"):
            self.error(self.client.get(ALEX + suffix), 404, "not_found")

    def test_version_required_for_eligible_pin_mutations(self):
        for repo in (self.first, self.second):
            Star.objects.create(user=self.alex, repo=repo)
        self.assertEqual(self.save().json(), {"ok": True})
        with connection.cursor() as cursor:
            with self.assertRaises(IntegrityError), transaction.atomic():
                cursor.execute("UPDATE hosting_pinversion SET replacement='[2]' WHERE user_id=2")
            with self.assertRaises(IntegrityError), transaction.atomic():
                cursor.execute(
                    "UPDATE hosting_pinversion SET version=2,replacement='[1,1]' WHERE user_id=2"
                )
            self.assertEqual(Pin.objects.get().repo_id, 1)
            self.assertEqual(PinVersion.objects.get().version, 1)
            with self.assertRaises(IntegrityError), transaction.atomic():
                cursor.execute("INSERT INTO hosting_pin(editor_id,repo_id,slot) VALUES(2,2,2)")
            cursor.execute("DELETE FROM hosting_pin WHERE editor_id=2")
        self.assertEqual(self.member.get(PINS).json(), {"version": 2, "items": []})
        self.error(self.save(version="1", ids="2"), 409, "pins_changed")
        self.assertEqual(self.save(version="2", ids="1,2").json(), {"ok": True})
        self.assertEqual(self.save(version="3", ids="2,1").json(), {"ok": True})
        self.assertEqual(self.member.get(PINS).json()["version"], 4)

    def test_sql_guards_and_atomic_removals(self):
        star = Star.objects.create(user=self.alex, repo=self.first)
        self.save()
        self.write(self.owner, PINS, ids="1", confirm="public", version="0")
        owner = self.first.owner
        Star.objects.create(user=owner, repo=self.first).delete()
        self.assertEqual(self.owner.get(PINS).json()["version"], 1)
        with connection.cursor() as cursor:
            for sql in (
                f"INSERT OR REPLACE INTO hosting_star(id,user_id,repo_id) VALUES({star.pk},1,2)",
                "INSERT OR REPLACE INTO hosting_star(user_id,repo_id) VALUES(2,1)",
                "UPDATE hosting_star SET user_id=1",
                "UPDATE hosting_star SET repo_id=2",
                "UPDATE hosting_star SET id=77",
                "UPDATE hosting_pin SET repo_id=2",
                "UPDATE hosting_pinversion SET version=0",
                "DELETE FROM hosting_pinversion",
                "INSERT OR REPLACE INTO hosting_pinversion(user_id,version) VALUES(2,0)",
                "INSERT OR REPLACE INTO hosting_pin(editor_id,repo_id,slot) VALUES(1,2,1)",
                "INSERT OR REPLACE INTO hosting_pin(editor_id,repo_id,slot) VALUES(1,1,2)",
                "INSERT OR REPLACE INTO hosting_pin(id,editor_id,repo_id,slot) VALUES(1,1,2,2)",
                "INSERT INTO hosting_pin(editor_id,repo_id,slot) VALUES(2,2,2)",
                "INSERT INTO hosting_pin(editor_id,repo_id,slot) VALUES(1,2,13)",
            ):
                with self.subTest(sql=sql), self.assertRaises(IntegrityError), transaction.atomic():
                    cursor.execute(sql)
            with transaction.atomic():
                cursor.execute("DELETE FROM hosting_star")
                self.assertEqual(Pin.objects.count(), 1)
                transaction.set_rollback(True)
            self.assertEqual(Pin.objects.count(), 2)
            cursor.execute("UPDATE hosting_repository SET ready=0 WHERE id=1")
            self.assertFalse(Pin.objects.exists())
            self.assertEqual(list(PinVersion.objects.values_list("version", flat=True)), [2, 2])
            self.assertFalse(Estimate.objects.exists())
