import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from worker import reader, sources
from worker.backup import export_bundle, restore_bundle
from worker.database import connect
from worker.ingest import exclude, ingest_page
from worker.media import publish_file
from worker.portable import export_reader

POLL = {
    "choices": [
        {"label": "A", "count": 38, "percentage": 74.5, "image_url": "https://pbs.twimg.com/media/a.jpg"},
        {"label": "B", "count": 13, "percentage": 25.5},
    ],
    "total_votes": 51, "ends_at": "2025-06-04T12:00:00Z", "time_left_en": "Final results",
}
ROW = {"id": "901", "type": "status", "text": "Test", "author": {"id": "501", "screen_name": "tester"}}


class Polls(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)

    def ingest(self, **fields):
        items = sources.convert(dict(ROW, **fields), False)
        ingest_page(self.db, {"posts": items}, "fxembed", endpoint="fxembed-v2-status")

    def test_result_images_are_guarded_slots_and_do_not_replace_normal_media(self):
        self.ingest(poll=POLL)
        self.ingest(poll=POLL)
        self.ingest(id="902", quote=ROW)
        data = reader.detail(self.db, "901")
        first = data["post"]["poll"]
        self.assertEqual(first["totalVotes"], 51)
        self.assertTrue(first["final"])
        self.assertEqual(first["choices"][0]["votes"], 38)
        self.assertEqual(data["post"]["media"], [])
        self.assertNotIn("twimg", json.dumps(data))
        self.assertIsNone(first["choices"][0].get("image"))
        self.assertEqual(first["choices"][0]["imageMedia"]["status"], "queued")
        self.assertEqual(data["versions"][0]["poll"], first)
        self.assertEqual(reader.feed(self.db, {})["posts"][0]["quote"]["poll"], first)
        slots = self.db.execute("""SELECT mv.variant_id FROM media_variants mv JOIN media_slots s USING(slot_id)
                   JOIN post_versions v ON v.version_id=s.post_version_id WHERE v.post_id='901'""").fetchall()
        self.assertEqual(len(slots), 1)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            img = root / "poll.png"
            Image.new("RGB", (8, 8)).save(img)
            publish_file(self.db, slots[0]["variant_id"], img)
            image = reader.detail(self.db, "902")["quote"]["poll"]["choices"][0]["image"]
            self.assertEqual(image, "/api/media/" + str(slots[0]["variant_id"]))
            export_reader(self.db, root / "reading.zip")
            with zipfile.ZipFile(root / "reading.zip") as z:
                event = next(e for e in map(json.loads, z.read("events.jsonl").splitlines()) if e["id"] == "901")
                self.assertNotIn("/api/", json.dumps(event["poll"]))
                self.assertEqual(z.read(event["poll"]["choices"][0]["image"]), img.read_bytes())
            with patch.dict("os.environ", {"ARCHIVE_JOURNAL_DIR": tmp}):
                export_bundle(self.db, root / "bundle.zip")
                self.db.rollback()
                restore_bundle(self.db, root / "bundle.zip", root)
                self.assertTrue(reader.detail(self.db, "901")["post"]["poll"]["choices"][0]["image"])
        exclude(self.db, "901")
        self.assertIsNone(reader.detail(self.db, "901"))

    def test_final_counts_survive_sparse_repost_and_older_poll_without_duplicate_post(self):
        early = {"choices": [{"label":"A", "count":1}, {"label":"B", "count":1}],
                 "total_votes": 2, "time_left_en": "1 hour"}
        self.ingest(poll=early)
        self.assertFalse(reader.detail(self.db, "901")["post"]["poll"]["final"])
        self.ingest(poll=POLL, reposted_by={"id":"502","screen_name":"user2"})
        self.ingest(poll=early)
        self.ingest()
        data = reader.detail(self.db, "901")
        self.assertEqual(len(data["versions"]), 1)
        self.assertEqual(data["post"]["poll"]["totalVotes"], 51)
        self.assertTrue(data["post"]["poll"]["final"])

    def test_structured_card_keeps_duplicate_labels_and_filters_external_links(self):
        card = {"legacy":{"binding_values":[
            {"key": "choice1_label", "value": {"string_value": "same"}},
            {"key": "choice2_label", "value": {"string_value": "same"}},
            {"key": "choice1_image", "value": {"image_value": {"url": "https://example.org/a.jpg"}}},
            {"key": "choice2_image_original", "value": {"image_value": {"url": "https://pbs.twimg.com/card_img/b.png"}}},
        ]}}
        self.ingest(card=card)
        result = reader.detail(self.db, "901")["post"]["poll"]
        self.assertIsNone(result["totalVotes"])
        self.assertEqual([c["label"] for c in result["choices"]], ["same", "same"])
        self.assertIsNone(result["choices"][0].get("imageMedia"))
        self.assertEqual(result["choices"][1]["imageMedia"]["status"], "queued")

    def test_hidden_or_malformed_counts_are_not_reported_as_zero(self):
        self.ingest(poll=dict(POLL, counts_available=False))
        result = reader.detail(self.db, "901")["post"]["poll"]
        self.assertIsNone(result["totalVotes"])
        self.assertIsNone(result["choices"][1]["votes"])
        self.ingest(id="903", poll={"choices": [{"count":1},None]})
        self.assertIsNone(reader.detail(self.db, "903")["post"].get("poll"))

    def test_old_evidence_can_be_recovered_locally_without_reingestion(self):
        self.ingest(poll=POLL)
        self.db.execute("""UPDATE post_versions SET rich_text=rich_text-'poll' WHERE post_id='901'""")
        from worker.polls import recover
        from worker.recover_polls import candidates
        self.assertIn("901", candidates(self.db))
        self.assertEqual(recover(self.db, ["901"]), 1)
        self.assertNotIn("901", candidates(self.db))
        self.assertEqual(recover(self.db, ["901"]), 0)
        self.assertEqual(reader.detail(self.db, "901")["post"]["poll"]["totalVotes"], 51)

    def test_pending_vote_due_at_deadline_and_refresh_only_updates_poll(self):
        from worker import jobs
        from datetime import datetime, timedelta, timezone
        ends = datetime.now(timezone.utc) + timedelta(minutes=12)
        early = dict(POLL, time_left_en="12 minutes", ends_at=ends.isoformat(), counts_are_final=False)
        for _ in range(2):
            self.ingest(poll=early)
        queued = self.db.execute("SELECT * FROM jobs WHERE job_type='poll_refresh'").fetchall()
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["run_after"], ends)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='poll_refresh'")
        job = jobs.claim(self.db, lane="source")
        new = sources.convert(dict(ROW, poll=POLL, text="Unrelated"), False)
        with patch.object(sources, "single_public_status", return_value=new) as fetch:
            jobs.process(self.db, job)
            fetch.assert_called_once_with("901")
        data = reader.detail(self.db, "901")
        self.assertEqual(data["post"]["text"], "Test")
        self.assertEqual(len(data["versions"]), 1)
        self.assertTrue(data["post"]["poll"]["final"])
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.ingest(poll=early)
        self.assertFalse(self.db.execute("SELECT 1 FROM jobs WHERE job_type='poll_refresh' AND state='ready'").fetchone())

    def test_undated_vote_refresh_has_a_fixed_budget(self):
        from worker import jobs
        self.ingest(poll=dict(POLL, time_left_en="unknown", ends_at=None))
        with patch.object(sources, "single_public_status", return_value=sources.convert(ROW, False)) as fetch:
            for i in range(5):
                self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='poll_refresh'")
                job = jobs.claim(self.db, lane="source")
                self.assertIsNotNone(job)
                jobs.process(self.db, job)
            self.assertEqual(fetch.call_count, 5)
        self.assertFalse(self.db.execute("SELECT 1 FROM jobs WHERE job_type='poll_refresh' AND state='ready'").fetchone())

    def test_protection_blocks_even_a_previously_leased_public_check(self):
        from worker import jobs
        self.ingest(poll=dict(POLL, time_left_en="unknown"))
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='poll_refresh'")
        job = jobs.claim(self.db, lane="source")
        self.assertIsNotNone(job)
        self.db.execute("""UPDATE source_records SET body=jsonb_set(body,'{author,protected}','true')""")
        with patch.object(sources, "single_public_status") as fetch:
            jobs.process(self.db, job)
            fetch.assert_not_called()

    def test_no_automatic_private_or_imported_poll_access(self):
        item = sources.convert(dict(ROW, poll=dict(POLL, time_left_en="unknown")), False)
        ingest_page(self.db, {"posts":item}, "fxembed", endpoint="fxembed-session")
        ingest_page(self.db, {"posts":item}, "import")
        self.assertIsNone(self.db.execute("SELECT 1 FROM jobs WHERE job_type='poll_refresh'").fetchone())

    def test_midpoint_then_deadline_then_delayed_final_and_backup(self):
        from worker import jobs
        from datetime import datetime, timedelta, timezone
        end = datetime.now(timezone.utc) + timedelta(hours=8)
        early = dict(POLL, ends_at=end.isoformat(), counts_are_final=False)
        self.ingest(poll=early)
        def check():
            return self.db.execute("SELECT * FROM jobs WHERE job_type='poll_refresh'").fetchone()
        def run(observation):
            self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='poll_refresh'")
            j = jobs.claim(self.db, lane="source")
            result = sources.convert(dict(ROW, poll=observation), False)
            with patch.object(sources, "single_public_status", return_value=result):
                jobs.process(self.db, j)

        self.assertLess(check()["run_after"], end)
        run(early)
        self.assertEqual(check()["run_after"], end)
        run(dict(early, ends_at=POLL["ends_at"], choices=[{"label":"A","count":39},{"label":"B","count":13}]))
        self.assertEqual(check()["state"], "ready")
        self.assertGreater(check()["run_after"], datetime.now(timezone.utc))
        run(dict(POLL, choices=[{"label":"A","count":40},{"label":"B","count":13}]))
        self.assertEqual(check()["state"], "succeeded")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict("os.environ", {"ARCHIVE_JOURNAL_DIR": tmp}):
                export_bundle(self.db, root / "bundle.zip")
                self.db.rollback()
                restore_bundle(self.db, root / "bundle.zip", root)
            data = reader.detail(self.db, "901")
            self.assertEqual(data["post"]["poll"]["totalVotes"], 53)
            self.assertTrue(data["post"]["poll"]["final"])
            self.assertEqual(len(data["versions"]), 1)
            self.assertIsNone(check())

    def test_unavailable_vote_is_not_polled_again(self):
        from worker import jobs
        self.ingest(poll=dict(POLL, time_left_en="1 minute"))
        job = jobs.claim(self.db, lane="source")
        jobs.handle_failure(self.db, job, jobs.UpstreamError(404))
        self.assertFalse(self.db.execute("SELECT 1 FROM jobs WHERE job_type='poll_refresh' AND state='ready'").fetchone())
        self.assertEqual(reader.detail(self.db, "901")["post"]["poll"]["totalVotes"], 51)

    def test_collapsed_legacy_labels_cannot_suggest_a_unanimous_result(self):
        self.ingest(poll={"choices": [{"label": "A", "count": 7, "percentage": 100}], "total_votes": 7})
        partial = reader.detail(self.db, "901")["post"]["poll"]
        self.assertTrue(partial["incomplete"])
        self.assertIsNone(partial["totalVotes"])
        self.assertIsNone(partial["choices"][0]["percentage"])
        self.ingest(poll=POLL)
        self.assertEqual(reader.detail(self.db, "901")["post"]["poll"]["totalVotes"], 51)
