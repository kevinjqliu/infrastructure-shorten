# Licensed to the Apache Software Foundation (ASF) under one or more
# contributor license agreements.  See the NOTICE file distributed with
# this work for additional information regarding copyright ownership.
# The ASF licenses this file to You under the Apache License, Version 2.0
# (the "License"); you may not use this file except in compliance with
# the License.  You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import unittest
from http.client import IncompleteRead
from io import BytesIO
from unittest.mock import patch

import asfpy.sqlite
import migrate

db = asfpy.sqlite.db(":memory:")
unittest.addModuleCleanup(db.connector.close)
with patch("asfpy.sqlite.db", return_value=db):
    import shorten


ROSTERS = b"""{"projects": {
    "httpd": {"members": ["alice", "bob"], "owners": ["erin"]},
    "tomcat": {"members": ["carol"]},
    "unavailable": {"members": "carol"}
}}"""


class MigrationTests(unittest.TestCase):
    def test_repeated_upgrade_preserves_links(self):
        legacy = asfpy.sqlite.db(":memory:")
        self.addCleanup(legacy.connector.close)
        legacy.runc("""CREATE TABLE shortlinks (
            id TEXT NOT NULL PRIMARY KEY COLLATE NOCASE, owner TEXT NOT NULL COLLATE NOCASE,
            url TEXT NOT NULL, created INTEGER NOT NULL DEFAULT 0
        )""")
        link = {"id": "docs", "owner": "alice", "url": "https://example.org/docs", "created": 123}
        legacy.insert("shortlinks", link)

        migrate.initialize(legacy)
        self.assertEqual(legacy.fetchone("shortlinks", id="docs"), {**link, "shared_with_project": None})

        shared = {**link, "id": "team", "shared_with_project": "httpd"}
        legacy.insert("shortlinks", shared)
        migrate.initialize(legacy)
        self.assertEqual(legacy.fetchone("shortlinks", id="docs"), {**link, "shared_with_project": None})
        self.assertEqual(legacy.fetchone("shortlinks", id="team"), shared)


@patch.object(shorten, "db", db)
@patch.dict(shorten.config, admins=["root"])
@patch("urllib.request.urlopen", new=lambda url, timeout: BytesIO(ROSTERS))
class ProjectSharingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        db.runc("DROP TABLE IF EXISTS shortlinks")
        migrate.initialize(db)
        shorten.url_cache.clear()
        self.client = shorten.app.test_client()

    async def save_link(self, user, expected_status=200, **fields):
        before = db.fetchone("shortlinks", id="link")
        headers = {"X-Authenticated-User": user} if user else {}
        form = {"uid": "link", "url": f"https://example.org/{user}", **fields}
        response = await self.client.post("/s/new", headers=headers, form=form)
        message = await response.get_data(as_text=True)
        self.assertEqual(response.status_code, expected_status, message)
        redirect = await self.client.get("/link")
        self.assertEqual(redirect.status_code, 302 if before or expected_status == 200 else 404)
        if expected_status == 200:
            self.assertEqual(redirect.headers["Location"], form["url"])
        else:
            self.assertEqual(db.fetchone("shortlinks", id="link"), before)
            self.assertEqual(redirect.headers.get("Location"), before["url"] if before else None)
        return message

    async def test_owner_can_change_project_or_leave_it_unchanged(self):
        await self.save_link("dave", shared_with_project=" HTTPD ")
        self.assertEqual(db.fetchone("shortlinks", id="link")["shared_with_project"], "httpd")
        await self.save_link("dave", override="yes", shared_with_project="tomcat", url="https://example.org/new")
        self.assertEqual(db.fetchone("shortlinks", id="link")["shared_with_project"], "tomcat")
        await self.save_link("dave", override="yes")
        self.assertEqual(db.fetchone("shortlinks", id="link")["shared_with_project"], "tomcat")

    async def test_member_becomes_owner_and_keeps_the_project(self):
        await self.save_link("alice", shared_with_project="httpd")
        await self.save_link(None, 403, override="yes")
        await self.save_link("erin", 403, override="yes")  # Listed only in owners
        await self.save_link("bob", override="yes", shared_with_project="")
        link = db.fetchone("shortlinks", id="link")
        self.assertEqual((link["owner"], link["shared_with_project"]), ("bob", "httpd"))

    async def test_override_uses_current_project_not_requested_project(self):
        await self.save_link("alice", shared_with_project="httpd")
        message = await self.save_link("carol", 403, override="yes", shared_with_project="tomcat")
        self.assertIn("members of httpd", message)
        self.assertNotIn("tomcat", message)
        await self.save_link("bob", override="yes", shared_with_project="tomcat")
        await self.save_link("alice", 403, override="yes")
        await self.save_link("carol", override="yes")

    async def test_only_current_project_needs_members(self):
        await self.save_link("alice", shared_with_project="httpd")
        await self.save_link("bob", override="yes", shared_with_project="unavailable")
        await self.save_link("carol", 400, override="yes", shared_with_project="unknown")
        await self.save_link("carol", 503, override="yes")

    async def test_unknown_project_rejected_on_create_and_update(self):
        await self.save_link("alice", 400, shared_with_project="unknown")
        await self.save_link("alice", shared_with_project="httpd")
        await self.save_link("alice", 400, override="yes", shared_with_project="unknown", url="https://example.org/new")

    async def test_ldap_outage_on_create_and_update(self):
        with patch("urllib.request.urlopen", side_effect=TimeoutError):
            await self.save_link("alice", 503, shared_with_project="httpd")
            await self.save_link("alice")
            await self.save_link("alice", 503, override="yes", shared_with_project="httpd", url="https://example.org/new")
            message = await self.save_link("bob", 403, override="yes")
            self.assertIn("The owner (alice) or Infra", message)

    async def test_only_checked_member_edits_need_the_roster(self):
        await self.save_link("alice", shared_with_project="tomcat")
        with patch("urllib.request.urlopen", side_effect=IncompleteRead(b"{")):
            await self.save_link("carol", 503, override="yes")
            await self.save_link("carol", 403)
            await self.save_link("alice", override="yes", url="https://example.org/new")
            await self.save_link("root", override="yes")

    async def test_unusable_roster_does_not_change_link(self):
        await self.save_link("alice", shared_with_project="httpd")
        for body in (b"not JSON", b"{}", b"[]", b'{"projects":[]}', b'{"projects":{"httpd":{}}}'):
            with self.subTest(body=body), patch("urllib.request.urlopen", return_value=BytesIO(body)):
                await self.save_link("bob", 503, override="yes")
