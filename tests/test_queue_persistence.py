"""The job queue survives a restart: queued and rendering jobs are saved to disk."""
import asyncio
import json
from pathlib import Path

import pytest

from queue_worker import Job


def _pdf_job(bot_mod, ws, base="20261105_100000_000001", lang="ru"):
    lang_dir = ws / "1" / base / lang
    lang_dir.mkdir(parents=True)
    (lang_dir / "input.pdf").write_bytes(b"%PDF")
    return Job(job_id=f"{base}_{lang}", user_id=1, chat_id=1, pdf_path=lang_dir / "input.pdf",
               job_dir=lang_dir, lang=lang, progress_fn=None)


def _web_job(bot_mod, ws, base="20261105_110000_000002", lang="ru"):
    job_dir = ws / "1" / base
    (job_dir / "extracted").mkdir(parents=True)
    (job_dir / "extracted" / "text_blocks.json").write_text(json.dumps([{"page": 0, "text": "статья", "images": []}]))
    (job_dir / lang).mkdir()
    return Job(job_id=f"{base}_{lang}", user_id=1, chat_id=1, pdf_path=job_dir / "source_url.txt",
               job_dir=job_dir / lang, lang=lang, progress_fn=None, pre_extracted_blocks=[{"page": 0}])


@pytest.fixture
def queued(bot_mod, monkeypatch):
    jobs = []
    async def enqueue(job):
        jobs.append(job)
    monkeypatch.setattr(bot_mod.job_queue, "enqueue", enqueue)
    return jobs


def test_a_queued_job_is_saved_with_what_it_needs_to_come_back(bot_mod, tmp_path):
    job = _pdf_job(bot_mod, tmp_path)
    base = job.job_dir.parent.name
    bot_mod.job_category[base] = "AI Paper Review"
    bot_mod._track_source(base, {"type": "arxiv", "lang": "ru", "arxiv_id": "2611.00001"})
    bot_mod._remember_job(job, webpage=False)
    saved = json.loads(bot_mod.PENDING_JOBS_FILE.read_text())[job.job_id]
    assert saved["category"] == "AI Paper Review" and saved["source"]["arxiv_id"] == "2611.00001"
    assert saved["lang"] == "ru" and saved["webpage"] is False and saved["starts"] == 0
    bot_mod._job_started(job)
    assert json.loads(bot_mod.PENDING_JOBS_FILE.read_text())[job.job_id]["starts"] == 1
    bot_mod._forget_job(job.job_id)
    assert json.loads(bot_mod.PENDING_JOBS_FILE.read_text()) == {}


def test_jobs_come_back_after_a_restart_with_their_bookkeeping(bot_mod, tmp_path, queued):
    pdf, web = _pdf_job(bot_mod, tmp_path), _web_job(bot_mod, tmp_path)
    bot_mod.job_category[pdf.job_dir.parent.name] = "AI Paper Review"
    bot_mod._track_source(pdf.job_dir.parent.name, {"type": "arxiv", "lang": "ru", "arxiv_id": "2611.00001"})
    bot_mod.job_category[web.job_dir.parent.name] = "Auto Detail"
    bot_mod._track_source(web.job_dir.parent.name, {"type": "ru_auto", "url": "https://zr.ru/a"})
    bot_mod._remember_job(pdf, webpage=False)
    bot_mod._remember_job(web, webpage=True)

    # the process dies: everything in memory is gone, only the file stays
    for d in (bot_mod.pending_jobs, bot_mod.job_category, bot_mod.job_source, bot_mod.job_dedup_pending,
              bot_mod.job_in_flight, bot_mod.job_langs_left):
        d.clear()
    bot_mod.in_flight_items.clear()

    assert asyncio.run(bot_mod._restore_pending_jobs()) == (2, 0)
    back = {j.job_id: j for j in queued}
    assert set(back) == {pdf.job_id, web.job_id}
    assert back[pdf.job_id].pre_extracted_blocks is None and back[pdf.job_id].pdf_path == pdf.pdf_path
    assert back[web.job_id].pre_extracted_blocks == [{"page": 0, "text": "статья", "images": []}]
    assert bot_mod.job_category[web.job_dir.parent.name] == "Auto Detail"
    assert bot_mod.job_langs_left == {pdf.job_dir.parent.name: 1, web.job_dir.parent.name: 1}
    # a checker or a replayed channel post must see these items as already in the queue
    assert {"arxiv:ru:2611.00001", "https://zr.ru/a"} <= bot_mod.in_flight_items
    # and a successful render still commits the dedup
    bot_mod.job_dedup_pending[pdf.job_dir.parent.name]()
    assert "2611.00001" in bot_mod.processed_arxiv_ids["ru"]
    bot_mod.processed_arxiv_ids["ru"].discard("2611.00001")
    assert set(json.loads(bot_mod.PENDING_JOBS_FILE.read_text())) == {pdf.job_id, web.job_id}   # still saved


def test_jobs_without_files_or_that_keep_dying_are_dropped(bot_mod, tmp_path, queued):
    gone, crasher, fine = (_pdf_job(bot_mod, tmp_path, base=f"2026110{n}_000000_000000") for n in (1, 2, 3))
    for job in (gone, crasher, fine):
        bot_mod._remember_job(job, webpage=False)
    gone.pdf_path.unlink()
    for _ in range(bot_mod.MAX_JOB_STARTS):
        bot_mod._job_started(crasher)                      # began twice, never finished
    bot_mod.pending_jobs.clear()
    assert asyncio.run(bot_mod._restore_pending_jobs()) == (1, 2)
    assert [j.job_id for j in queued] == [fine.job_id]
    assert set(json.loads(bot_mod.PENDING_JOBS_FILE.read_text())) == {fine.job_id}


def test_a_job_that_never_started_survives_any_number_of_restarts(bot_mod, tmp_path, queued):
    job = _pdf_job(bot_mod, tmp_path)
    bot_mod._remember_job(job, webpage=False)
    for _ in range(6):                                     # e.g. the service retrying during an outage
        bot_mod.pending_jobs.clear()
        assert asyncio.run(bot_mod._restore_pending_jobs()) == (1, 0)
    assert len(queued) == 6


def test_a_finished_job_is_forgotten_whether_it_worked_or_failed(bot_mod, tmp_path, monkeypatch):
    sent = []
    async def fake_send(*a, **k):
        sent.append(a)
    monkeypatch.setattr(bot_mod.client, "send_message", fake_send)
    job = _pdf_job(bot_mod, tmp_path)
    bot_mod._remember_job(job, webpage=False)
    asyncio.run(bot_mod.on_job_done(job, None, None, "TTS failed"))
    assert bot_mod.pending_jobs == {} and json.loads(bot_mod.PENDING_JOBS_FILE.read_text()) == {}


def test_enqueueing_saves_the_job(bot_mod, tmp_path, queued, monkeypatch):
    async def fake_send(*a, **k):
        pass
    monkeypatch.setattr(bot_mod.client, "send_message", fake_send)
    job_dir = tmp_path / "1" / "20261105_120000_000003"
    job_dir.mkdir(parents=True)
    (job_dir / "input.pdf").write_bytes(b"%PDF")
    bot_mod.job_category[job_dir.name] = "Other"
    asyncio.run(bot_mod._enqueue_langs(1, 1, job_dir / "input.pdf", job_dir, ["ru", "en"]))
    assert set(bot_mod.pending_jobs) == {f"{job_dir.name}_ru", f"{job_dir.name}_en"}
    asyncio.run(bot_mod._enqueue_langs_webpage(1, 1, [{"page": 0, "text": "t", "images": []}], tmp_path / "1" / "w1", ["ru"]))
    assert bot_mod.pending_jobs["w1_ru"]["webpage"] is True


@pytest.mark.parametrize("source,item", [
    ({"type": "coindesk", "url": "https://c/1"}, "https://c/1"),
    ({"type": "quarterly", "url": "https://q/1"}, "https://q/1"),
    ({"type": "arxiv", "lang": "en", "arxiv_id": "2611.1"}, "arxiv:en:2611.1"),
])
def test_a_source_description_gives_back_its_item(bot_mod, source, item):
    assert bot_mod._source_item_and_commit(source)[0] == item


def test_jpmorgan_source_commits_marker_and_hash(bot_mod, monkeypatch):
    monkeypatch.setattr(bot_mod, "_save_processed_jpmorgan", lambda: None)
    monkeypatch.setattr(bot_mod, "processed_jpmorgan_state", {"marker": None, "sha256": None})
    item, commit = bot_mod._source_item_and_commit({"type": "jpmorgan", "marker": "etag-7", "sha256": "abc"})
    commit()
    assert item == bot_mod.JPMORGAN_WEEKLY_BRIEF_URL
    assert bot_mod.processed_jpmorgan_state == {"marker": "etag-7", "sha256": "abc"}
    with pytest.raises(ValueError):
        bot_mod._source_item_and_commit({"type": "nope"})


def test_the_worker_reports_when_a_job_starts(tmp_path):
    from queue_worker import JobQueue
    import queue_worker
    started, done = [], []
    q = JobQueue()
    q.on_start = lambda job: started.append(job.job_id)
    async def fake_pipeline(job):
        return tmp_path / "v.mp4", tmp_path / "t.png"
    async def on_done(job, video, thumb, error):
        done.append((job.job_id, error))
    async def run():
        real = queue_worker.run_pipeline
        queue_worker.run_pipeline = fake_pipeline
        try:
            task = asyncio.create_task(q.run(on_done))
            await q.enqueue(Job("j1", 1, 1, tmp_path / "a.pdf", tmp_path, "ru", None))
            for _ in range(50):
                await asyncio.sleep(0.01)
                if done:
                    break
            task.cancel()
        finally:
            queue_worker.run_pipeline = real
    asyncio.run(run())
    assert started == ["j1"] and done == [("j1", None)] and q.is_idle()


# ── a restart in the middle of publishing ─────────────────────────────────────
def _rendered(bot_mod, tmp_path, monkeypatch, lang="en"):
    monkeypatch.setattr(bot_mod, "WORKSPACE", tmp_path)
    sent = []
    async def fake_send(*a, **k):
        sent.append(a)
    monkeypatch.setattr(bot_mod.client, "send_message", fake_send)
    job = _pdf_job(bot_mod, tmp_path, lang=lang)
    video, thumb = job.job_dir / "output_video.mp4", job.job_dir / "thumbnail.png"
    video.write_bytes(b"v"); thumb.write_bytes(b"t")
    bot_mod._remember_job(job, webpage=False)
    return job, video, thumb


def test_the_video_is_in_the_publish_queue_on_disk_before_any_upload_starts(bot_mod, tmp_path, monkeypatch):
    job, video, thumb = _rendered(bot_mod, tmp_path, monkeypatch)
    base = job.job_dir.parent.name
    seen = {}
    async def dying_publish(*a, **k):
        seen["queued_on_disk"] = [e["base_job_id"] for e in json.loads(bot_mod.DEFERRED_PUBLISH_FILE.read_text())]
        seen["still_a_pending_job"] = job.job_id in json.loads(bot_mod.PENDING_JOBS_FILE.read_text())
        seen["marked_as_publishing"] = (base, "en") in bot_mod.publishing_now
        raise RuntimeError("the process dies here")
    monkeypatch.setattr(bot_mod, "_publish", dying_publish)
    asyncio.run(bot_mod.on_job_done(job, video, thumb, None))
    assert seen == {"queued_on_disk": [base], "still_a_pending_job": False, "marked_as_publishing": True}
    # after the "crash": the video waits in the publish queue, it is not rendered again
    assert [e["base_job_id"] for e in bot_mod.deferred_publishes] == [base] and video.exists()
    assert bot_mod.pending_jobs == {} and (base, "en") not in bot_mod.publishing_now


def test_a_fully_published_video_leaves_both_queues_and_its_files_go(bot_mod, tmp_path, monkeypatch):
    job, video, thumb = _rendered(bot_mod, tmp_path, monkeypatch)
    base = job.job_dir.parent.name
    async def publish(chat_id, user_id, base_job_id, lang, *a, **k):
        bot_mod.last_result[f"{base_job_id}:{lang}"] = {"youtube": {"success": True, "url": "https://y/1"}, "vk": None,
                                                        "category": "Other"}
        return True
    monkeypatch.setattr(bot_mod, "_publish", publish)
    asyncio.run(bot_mod.on_job_done(job, video, thumb, None))
    assert bot_mod.deferred_publishes == [] and json.loads(bot_mod.DEFERRED_PUBLISH_FILE.read_text()) == []
    assert bot_mod.pending_jobs == {} and not job.job_dir.exists()


def test_a_finished_upload_is_written_to_disk_at_once(bot_mod, tmp_path, monkeypatch):
    job, video, thumb = _rendered(bot_mod, tmp_path, monkeypatch, lang="ru")
    base = job.job_dir.parent.name
    bot_mod._register_deferred(1, 1, base, "ru", "Auto Detail", video, thumb, vk_only=False)
    bot_mod.last_result[f"{base}:ru"] = {"youtube": {"success": True, "url": "https://y/1"}, "vk": None}
    bot_mod._persist_publish_progress(base, "ru")                 # called right after the YouTube upload returns
    on_disk = json.loads(bot_mod.DEFERRED_PUBLISH_FILE.read_text())[0]
    assert on_disk["youtube"]["url"] == "https://y/1" and "vk" not in on_disk
    # the process restarts: memory is empty, the queue entry says YouTube is done
    bot_mod.last_result.clear()
    bot_mod._seed_last_result(on_disk)
    assert bot_mod.last_result[f"{base}:ru"]["youtube"]["success"] is True
    bot_mod._persist_publish_progress("unknown", "ru")            # nothing queued for it: no error


def test_the_retry_loop_leaves_a_video_alone_while_it_is_being_published(bot_mod, tmp_path, monkeypatch):
    job, video, thumb = _rendered(bot_mod, tmp_path, monkeypatch)
    base = job.job_dir.parent.name
    bot_mod._register_deferred(1, 1, base, "en", "Other", video, thumb, vk_only=False)
    calls = []
    async def publish(*a, **k):
        calls.append(a)
        return True
    monkeypatch.setattr(bot_mod, "_publish", publish)
    bot_mod.publishing_now.add((base, "en"))
    asyncio.run(bot_mod._flush_one_deferred(bot_mod.deferred_publishes[0]))
    assert calls == []
    bot_mod.publishing_now.clear()
    asyncio.run(bot_mod._flush_one_deferred(bot_mod.deferred_publishes[0]))
    assert len(calls) == 1


# ── end to end through the real queue: enqueue -> render -> crash while publishing -> restart ──
def test_a_crash_while_publishing_costs_neither_the_video_nor_a_second_render(bot_mod, tmp_path, monkeypatch):
    import queue_worker
    monkeypatch.setattr(bot_mod, "WORKSPACE", tmp_path)
    sent = []
    async def fake_send(*a, **k):
        sent.append(a)
    monkeypatch.setattr(bot_mod.client, "send_message", fake_send)
    renders, publishes = [], []

    async def fake_pipeline(job):
        renders.append(job.job_id)
        video, thumb = job.job_dir / "output_video.mp4", job.job_dir / "thumbnail.png"
        video.write_bytes(b"video"); thumb.write_bytes(b"thumb")
        return video, thumb
    monkeypatch.setattr(queue_worker, "run_pipeline", fake_pipeline)

    job_dir = tmp_path / "1" / "20261105_130000_000009"
    job_dir.mkdir(parents=True)
    (job_dir / "input.pdf").write_bytes(b"%PDF")
    bot_mod.job_category[job_dir.name] = "Other"

    # ── first life: the process dies in the middle of the upload ──
    crashed = []
    async def dying_publish(chat_id, user_id, base, lang, category, video, thumb, **k):
        publishes.append("attempt 1")
        crashed.append(True)
        raise asyncio.CancelledError("the process is killed here")
    monkeypatch.setattr(bot_mod, "_publish", dying_publish)

    async def first_life():
        bot_mod.job_queue = queue_worker.JobQueue(1)
        bot_mod.job_queue.on_start = bot_mod._job_started
        runner = asyncio.create_task(bot_mod.job_queue.run(on_done_callback=bot_mod.on_job_done))
        await bot_mod._enqueue_langs(1, 1, job_dir / "input.pdf", job_dir, ["ru"])
        for _ in range(300):
            await asyncio.sleep(0.01)
            if crashed:
                break
        runner.cancel()
    asyncio.run(first_life())
    assert renders == [f"{job_dir.name}_ru"] and crashed

    # what is on disk after the "crash"
    queued = json.loads(bot_mod.DEFERRED_PUBLISH_FILE.read_text())
    assert [e["base_job_id"] for e in queued] == [job_dir.name]                      # the rendered video waits to be published
    assert json.loads(bot_mod.PENDING_JOBS_FILE.read_text()) == {}                    # and it is not a job to render again
    assert (job_dir / "ru" / "output_video.mp4").exists()

    # ── second life: a fresh process ──
    for d in (bot_mod.pending_jobs, bot_mod.job_category, bot_mod.job_source, bot_mod.job_dedup_pending,
              bot_mod.job_in_flight, bot_mod.job_langs_left, bot_mod.last_result):
        d.clear()
    bot_mod.in_flight_items.clear()
    bot_mod.publishing_now.clear()
    bot_mod.deferred_publishes[:] = bot_mod._load_deferred_publishes()

    async def working_publish(chat_id, user_id, base, lang, category, video, thumb, **k):
        publishes.append("attempt 2")
        bot_mod.last_result[f"{base}:{lang}"] = {"youtube": {"success": True, "url": "https://y/1"}, "vk": None,
                                                 "category": category}
        return True
    monkeypatch.setattr(bot_mod, "_publish", working_publish)

    async def second_life():
        bot_mod.job_queue = queue_worker.JobQueue(1)
        restored = await bot_mod._restore_pending_jobs()
        await bot_mod._flush_one_deferred(bot_mod.deferred_publishes[0])             # the 60-second check after start
        return restored
    assert asyncio.run(second_life()) == (0, 0)
    assert publishes == ["attempt 1", "attempt 2"]                                    # published once, after the restart
    assert renders == [f"{job_dir.name}_ru"]                                          # never rendered a second time
    assert bot_mod.deferred_publishes == [] and json.loads(bot_mod.DEFERRED_PUBLISH_FILE.read_text()) == []
    assert not (job_dir / "ru").exists()                                              # working files cleaned after the upload
