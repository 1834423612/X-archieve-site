from unittest import TestCase
from unittest.mock import patch

from worker import jobs
from worker.database import connect
from worker.ingest import exclude, queue
from worker.sources import SourceError


class AnchorExclusions(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.db.execute(
            "INSERT INTO targets(handle,source,state) VALUES ('folio','fxembed','syncing')"
        )
        queue(
            self.db,
            "timeline",
            "seed",
            {"handle": "folio", "source": "fxembed", "scope": "seed", "anchorPostId": "21"},
        )
        self.job = jobs.claim(self.db, lane="source")
        self.http = self.enterContext(patch("worker.sources.request_json"))
        self.response = {
            "status": {"id": "21", "text": "seed", "author": {"id": "9", "screen_name": "folio"}}
        }

    def test_previously_excluded_anchor_is_never_requested(self):
        exclude(self.db, "21")
        self.http.return_value = self.response
        with self.assertRaises(SourceError) as caught:
            jobs.process(self.db, self.job)
        self.http.assert_not_called()
        self.assertEqual(caught.exception.code, "anchor_mismatch")

    def test_exclusion_during_request_prevents_profile_checkpoint_and_timeline_request(self):
        def resolve(*args, **kwargs):
            exclude(self.db, "21")
            return self.response

        self.http.side_effect = resolve
        with (
            patch.object(self.db, "commit") as commit,
            patch("worker.jobs.anchored_page", return_value=([], None, "media")) as timeline,
            self.assertRaises(SourceError) as caught,
        ):
            jobs.process(self.db, self.job, early_profile=True)
        self.assertEqual(caught.exception.code, "anchor_mismatch")
        self.http.assert_called_once()
        timeline.assert_not_called()
        commit.assert_not_called()
        self.assertIsNone(
            self.db.execute("SELECT user_id FROM targets WHERE handle='folio'").fetchone()[
                "user_id"
            ]
        )
        self.assertIsNone(self.db.execute("SELECT 1 FROM posts WHERE post_id='21'").fetchone())
