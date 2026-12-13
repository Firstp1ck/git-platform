from django.core.management import call_command
from django.db import IntegrityError, connection, transaction

from hosting.models import CommunityNotice, Discussion, DiscussionReply

from .test_discovery import API, DiscoveryCase
from .test_reviews import key


class CommunityCase(DiscoveryCase):
    def setUp(self):
        super().setUp()
        self.publish()
        self.settings_url = self.url + "/community"
        self.topics = self.url + "/discussions"
        self.topic = self.topics + "/1"
        self.inbox = API + "/community-inbox"
        self.enable = dict(outside="true", version="0", request_id=key())
        self.change("/community", **self.enable)
        self.draft = dict(
            title="Tests 100%_?",
            category="qna",
            body="Which tests?",
            visibility_version="1",
            request_id=key(),
        )
        self.message = dict(body="Run the unit tests.", visibility_version="1", request_id=key())
        call_command("revoke", "lab/relay", "alex")

    def ok(self, client, path, /, **data):
        response = self.post(client, path, **{"request_id": key(), **data})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def sql_denied(self, sql, params=()):
        with (
            self.subTest(sql=sql),
            self.assertRaises(IntegrityError),
            transaction.atomic(),
            connection.cursor() as c,
        ):
            c.execute(sql, params)


class DiscussionTests(CommunityCase):
    def test_permissions_settings_versions_scope_and_replay(self):
        self.assertEqual(
            self.client.get(self.settings_url).json(),
            dict(
                outside=True,
                version=1,
                visibility="public",
                visibility_version=1,
                can_administer=False,
                can_post=False,
                can_propose=False,
            ),
        )
        self.error(self.write(self.member, self.settings_url, **self.enable), 403, "forbidden")
        self.error(self.write(self.client, self.topics, **self.draft), 401, "auth_required")
        self.assertEqual(self.ok(self.member, self.topics, **self.draft), {"number": 1})
        self.error(
            self.write(self.member, self.topic + "/replies", **self.draft | {"body": "X"}),
            400,
            "invalid_input",
        )
        self.error(
            self.write(self.member, self.topics, **self.draft | {"body": "X"}),
            409,
            "request_id_conflict",
        )
        self.error(
            self.write(self.member, self.url + "/issues", title="No", body=""), 403, "forbidden"
        )
        self.change("/community", outside="true", version="1")
        self.error(
            self.write(self.owner, self.settings_url, outside="true", version="0"),
            409,
            "community_changed",
        )
        self.change("/community", outside="false", version="1")
        self.change("/community", **self.enable)
        self.assertFalse(self.member.get(self.settings_url).json()["can_post"])
        self.error(self.write(self.member, self.topics, **self.draft), 409, "community_closed")
        self.change("/community", outside="true", version="2")
        self.publish("private")
        self.error(self.member.get(self.topics), 404, "repository_not_found")
        self.error(self.client.get(self.topic), 401, "auth_required")
        call_command("grant", "lab/relay", "alex", "reader")
        self.assertEqual(self.ok(self.member, self.topics, **self.draft), {"number": 1})
        self.error(
            self.write(self.member, self.topic + "/replies", **self.message),
            409,
            "visibility_changed",
        )
        reader = self.scoped("lab")
        writer = self.scoped("lab", "write")
        self.assertFalse(reader.get(self.settings_url).json()["can_post"])
        self.error(self.write(reader, self.topics, **self.draft), 403, "forbidden")
        self.assertTrue(writer.get(self.settings_url).json()["can_post"])
        self.error(self.write(writer, self.settings_url, **self.enable), 403, "forbidden")
        self.assertEqual(
            self.ok(writer, self.topic + "/replies", body="yes", visibility_version="2"), {"id": 1}
        )
        self.assertEqual(reader.get(self.inbox).json()["items"][0]["kind"], "discussion")
        self.assertEqual(self.member.get(self.inbox).json()["items"][0]["kind"], "discussion_reply")
        call_command("revoke", "lab/relay", "alex")
        self.assertEqual(self.member.get(self.inbox).json()["items"], [])

    def test_answer_moderation_redaction_and_timeline(self):
        self.ok(self.member, self.topics, **self.draft)
        self.assertEqual(self.ok(self.owner, self.topic + "/replies", **self.message), {"id": 1})
        self.assertEqual(self.ok(self.owner, self.topic + "/replies", **self.message), {"id": 1})
        self.ok(self.owner, self.topic + "/replies", body="More", visibility_version="1")

        def edit(path, version, **data):
            return self.ok(
                self.member if path == "answer" else self.owner,
                self.topic + "/" + path,
                version=str(version),
                **data,
            )

        edit("answer", 2, reply_id="2")
        edit("answer", 3, reply_id="2")
        edit("answer", 3, reply_id="1")
        self.assertEqual(self.client.get(self.topic).json()["answer_id"], 1)
        self.assertEqual(
            [n["kind"] for n in self.owner.get(self.inbox).json()["items"]],
            ["answer", "answer", "discussion"],
        )
        edit("state", 4, state="closed")
        self.error(
            self.write(self.member, self.topic + "/answer", version="4", reply_id="999"),
            409,
            "discussion_changed",
        )
        self.error(
            self.write(self.member, self.topic + "/answer", version="5", reply_id=""),
            409,
            "discussion_unavailable",
        )
        self.error(
            self.write(self.owner, self.topic + "/replies", body="No", visibility_version="1"),
            409,
            "discussion_unavailable",
        )
        edit("moderate", 5, hidden="true", reply_id="1")
        hidden = self.owner.get(self.topic).json()
        self.assertIsNone(hidden["messages"][0]["body"])
        self.assertIsNone(hidden["answer_id"])
        self.assertEqual(len(self.member.get(self.inbox).json()["items"]), 1)
        edit("state", 6, state="open")
        edit("answer", 7, reply_id="2")
        edit("moderate", 8, hidden="true", reply_id="")
        for client in (self.owner, self.client, self.member):
            tombstone = client.get(self.topic).json()
            self.assertEqual(tombstone["messages"], [])
            self.assertEqual(tombstone["replies"], 2)
            for item in ("answer_id", "body", "title"):
                self.assertIsNone(tombstone[item])
            self.assertFalse(tombstone["can_reply"] or tombstone["can_answer"])
            self.assertFalse(client.get(self.topics, {"q": "tests"}).json()["items"])
        for client in (self.owner, self.member):
            self.assertFalse(client.get(self.inbox).json()["items"])
        edit("moderate", 9, hidden="false", reply_id="")
        restored = self.member.get(self.topic).json()
        self.assertIsNone(restored["answer_id"])
        self.assertTrue(restored["messages"][0]["hidden"])
        self.assertTrue(restored["can_answer"])
        self.assertFalse(restored["can_moderate"])
        self.error(
            self.write(self.member, self.topic + "/answer", version="10", reply_id="1"),
            409,
            "discussion_unavailable",
        )
        edit("moderate", 10, hidden="false", reply_id="1")
        self.assertIsNone(self.member.get(self.topic).json()["answer_id"])

    def test_filtered_pages_and_actor_quota(self):
        for index in range(50):
            self.ok(
                self.member,
                self.topics,
                **self.draft
                | dict(request_id=key(), category="ideas" if index % 3 == 0 else "qna"),
            )
        self.error(
            self.write(self.member, self.topic + "/replies", **self.message), 413, "limit_exceeded"
        )
        self.assertEqual(self.ok(self.owner, self.topic + "/replies", **self.message), {"id": 1})
        options = dict(category="qna", state="open", q="  TESTS 100%_ ")
        page = self.client.get(self.topics, options).json()
        self.assertEqual(len(page["items"]), 25)
        self.assertEqual(page["next"], page["items"][-1]["number"])
        rest = self.client.get(self.topics, dict(options, before=page["next"])).json()
        self.assertIsNone(rest["next"])
        self.assertEqual(
            [x["number"] for x in page["items"] + rest["items"]],
            [i for i in range(50, 0, -1) if (i - 1) % 3],
        )
        self.assertEqual(len(self.owner.get(self.inbox).json()["items"]), 25)
        for query in (
            "q=+",
            "q=a&q=b",
            "q=" + "a" * 101,
            "before=01",
            "state=all",
            "category=question",
        ):
            self.error(self.client.get(self.topics + "?" + query), 400, "invalid_input")

    def test_topic_constraints_and_sql_replacement(self):
        for category in ("qna", "general"):
            self.ok(
                self.member, self.topics, **self.draft | dict(category=category, request_id=key())
            )
            self.ok(
                self.owner,
                self.topics + ("/1" if category == "qna" else "/2") + "/replies",
                body="go",
                visibility_version="1",
            )
        self.error(
            self.write(self.member, self.topic + "/answer", version="1", reply_id="2"),
            404,
            "not_found",
        )
        for assignment in (
            "answer_id=2",
            "author_id=1",
            "category='ideas'",
            "version=-1",
            "title=''",
            "number=7",
            "hidden=2",
            "state='locked'",
        ):
            self.sql_denied(
                "UPDATE hosting_discussion SET version=2," + assignment + " WHERE number=1"
            )
        self.sql_denied("UPDATE hosting_discussion SET version=2,answer_id=2 WHERE number=2")
        for table in ("community", "discussion", "discussionreply", "communitynotice"):
            self.sql_denied(f"DELETE FROM hosting_{table}")
            self.sql_denied(f"INSERT OR REPLACE INTO hosting_{table} SELECT * FROM hosting_{table}")
        self.sql_denied("UPDATE hosting_discussionreply SET hidden=1,topic_id=2 WHERE id=1")
        self.assertEqual(Discussion.objects.count(), 2)
        self.assertEqual(DiscussionReply.objects.count(), 2)
        self.assertEqual(CommunityNotice.objects.count(), 4)

    def test_timeline_filters_before_paging_and_scope(self):
        self.ok(self.member, self.topics, **self.draft)
        self.ok(self.owner, self.topic + "/replies", **self.message)
        other = self.post(self.owner, "/api/v1/repos", name="other").json()
        url = API + "/repos/" + str(other["id"])
        self.ok(self.owner, url + "/visibility", confirm="lab/other", visibility="public")
        self.ok(self.owner, url + "/community", outside="true", version="0")
        for _ in range(26):
            self.ok(self.member, url + "/discussions", **self.draft | dict(request_id=key()))
        reader = self.scoped("lab")
        page = reader.get(self.inbox).json()
        self.assertIsNone(page["next"])
        self.assertEqual([n["repo_id"] for n in page["items"]], [1])
        all_rows = self.owner.get(self.inbox).json()
        self.assertEqual(len(all_rows["items"]), 25)
        cursor = all_rows["next"]
        self.assertEqual(cursor, all_rows["items"][-1]["id"])
        page = self.owner.get(self.inbox, {"before": cursor}).json()
        self.assertEqual([n["repo_id"] for n in page["items"]], [2, 1])
        self.error(self.client.get(self.inbox), 401, "auth_required")
        self.error(self.owner.get(self.inbox + "?before=0"), 400, "invalid_input")
