"""The stage-on-demand PULL QUEUE: many titles queued, one transfer at a time.

Before this, POST /api/stage/start refused outright whenever the wire was
busy, so staging four titles meant sitting on the page waiting for each one.
Now a click enqueues and a single pump dispatches. The queue is in memory
only -- a restart drops it and the rows offer "stage" again.

What these tests pin, all of it about the pump rather than the click, because
the pump is where the dangerous decisions live:

  * a busy wire QUEUES, it does not refuse. That is the whole feature.
  * FIFO. The order clicked is the order pulled.
  * every gate is re-run at DISPATCH, not at click time. A check made when
    the button was pressed can be hours stale by the time the wire frees up.
  * a transient refusal (no room yet, NAS unreachable, replenisher running)
    HOLDS the head and says why. It must never silently drop queued work --
    the drive frees up as encodes sync.
  * a permanent refusal drops exactly ONE title and the queue continues, so a
    single dead title cannot wedge everything behind it.
  * the running pull cannot be cancelled. There is no abort path for a
    transfer, and pretending otherwise would strand a hidden folder.
"""

import os
import pathlib
import sys
import tempfile
import unicodedata
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import core
from dashboard import probe, server, stage


GIB = 1024**3


def row(title, **kw):
    r = {
        "title": title,
        "bytes": 50 * GIB,
        "mbps": 95.0,
        "skipped": False,
        "staged": False,
        "arriving_bytes": None,
    }
    r.update(kw)
    return r


class Fixture(unittest.TestCase):
    """A staging drive with room, no other pullers, and a clean queue."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._x9 = core.X9
        core.X9 = self._tmp.name
        stage.QUEUE[:] = []
        stage.ACTIVE["title"] = None
        stage.WAIT["why"] = None
        # The banner is module state and a "bad" note deliberately resists
        # being overwritten by an "ok" one for 15 minutes; a leftover from a
        # neighbouring test would mask the kind under assertion here.
        server._encode_note.update({"msg": None, "kind": None, "at": 0.0})
        self.started = []
        # The pump and the enqueue read the queue rows through the server's
        # hook; here the test owns them.
        self.rows = []
        self._host = dict(stage._host)
        stage.bind(
            rows=lambda: self.rows,
            note=server._set_note,
            drop_cache=server._drop_state_cache,
        )
        # Never spawn a real .ssh-xfer.sh. The pump's contract is "decide,
        # then call this"; what it calls is covered by the stage-control
        # code it shares with the replenisher.
        self.begin = mock.patch.object(
            stage,
            "_begin_pull_locked",
            side_effect=lambda r, s, z: self.started.append(r["title"]) or None,
        )
        self.begin.start()
        # No real dispatcher thread either: it would run its first pass at
        # once, concurrently with the test, and pop the queue under assertion.
        # The tests drive the pump by hand through `pump()`.
        self.ensure_pump = mock.patch.object(stage, "_ensure_pump_locked")
        self.ensure_pump.start()
        self.pgrep = mock.patch.object(probe, "pgrep", return_value=False)
        self.pgrep.start()
        # ...and no command lines either. `_pgrep_cmds` shells out to `ps`,
        # so without this the suite reads the DEVELOPER'S machine: a real
        # pull running beside the tests made five of them fail with the live
        # title in the assertion message.
        self.pgrep_cmds = mock.patch.object(probe, "pgrep_cmds", return_value=[])
        self.pgrep_cmds.start()
        self.index = mock.patch.object(core, "load_index", return_value=[])
        self.index.start()
        # A staging drive with ROOM -- 500 GiB free, fixed. Without this the
        # free-space gate reads the real filesystem under the tmpdir, so every
        # dispatch test silently depended on how full the host happened to be:
        # green on a dev Mac, red on a CI runner with under 20 GiB spare, and
        # the failure looks like a queue bug rather than a disk reading.
        # 500 GiB is chosen to sit between the two sizes the space tests use --
        # a 10 GiB pull still fits, a 900 GiB one still does not -- so those
        # keep testing the gate and not the host.
        self.statvfs = mock.patch.object(
            server.os, "statvfs", return_value=mock.Mock(f_bavail=500 * GIB, f_frsize=1)
        )
        self.statvfs.start()

    def tearDown(self):
        mock.patch.stopall()
        stage._host.update(self._host)
        core.X9 = self._x9
        stage.QUEUE[:] = []
        stage.ACTIVE["title"] = None
        stage.WAIT["why"] = None
        self._tmp.cleanup()

    def index_of(self, *titles):
        """Point the bitrate index at one source file per title."""
        self.index.stop()
        recs = [
            {"path": os.path.join("/lib", t[0].upper(), t, t + ".mkv")} for t in titles
        ]
        for r in recs:
            os.makedirs(
                os.path.dirname(r["path"].replace("/lib", self._tmp.name)),
                exist_ok=True,
            )
        self.index = mock.patch.object(core, "load_index", return_value=recs)
        self.index.start()
        return recs

    def pump(self, rows):
        with stage.LOCK:
            if stage.QUEUE and stage.ACTIVE["title"] is None:
                stage._pump_once_locked(rows)


class Enqueue(Fixture):
    def test_busy_wire_queues_rather_than_refusing(self):
        """The bug this feature exists to fix."""
        stage.ACTIVE["title"] = "Croods, The (2013)"
        rows = [row("Cinderella (1950)")]
        with mock.patch.object(
            stage,
            "_stage_candidate",
            return_value=(rows[0], "/lib/x.mkv", 50 * GIB, None, False),
        ):
            self.rows = rows
            err = stage.enqueue({"title": rows[0]["title"]})
        self.assertIsNone(err, "a busy wire must queue, not 409")
        self.assertEqual(stage.QUEUE, ["Cinderella (1950)"])

    def test_second_click_on_a_queued_title_reports_its_position(self):
        stage.QUEUE[:] = ["A (1990)", "B (1991)"]
        self.rows = []
        err = stage.enqueue({"title": "b (1991)"})
        self.assertIn("position 2", err)

    def test_the_title_being_pulled_now_is_refused(self):
        stage.ACTIVE["title"] = "A (1990)"
        self.rows = []
        err = stage.enqueue({"title": "a (1990)"})
        self.assertIn("right now", err)

    def test_non_string_title_is_rejected(self):
        self.rows = []
        self.assertIn("expected", stage.enqueue({"title": 3}))


class Dispatch(Fixture):
    def test_fifo(self):
        titles = ["A (1990)", "B (1991)", "C (1992)"]
        stage.QUEUE[:] = list(titles)
        rows = [row(t) for t in titles]
        cand = mock.patch.object(
            stage,
            "_stage_candidate",
            side_effect=lambda t, rs: (row(t), "/lib/x.mkv", GIB, None, False),
        )
        cand.start()
        for expected in titles:
            self.pump(rows)
            self.assertEqual(self.started[-1], expected)
            # _begin_pull_locked is stubbed, so clear the wire by hand.
            stage.ACTIVE["title"] = None
        self.assertEqual(self.started, titles)

    def test_a_pull_in_flight_holds_the_queue(self):
        stage.QUEUE[:] = ["A (1990)"]
        stage.ACTIVE["title"] = "Z (1999)"
        self.pump([row("A (1990)")])
        self.assertEqual(self.started, [])
        self.assertEqual(stage.QUEUE, ["A (1990)"])

    def test_a_foreign_puller_holds_the_queue(self):
        """A pull orphaned by a restart owns the wire; pgrep is what sees it.

        Command lines, not pids, since 2026-09-07: the hold reason names the
        title the transfer is moving.
        """
        stage.QUEUE[:] = ["A (1990)"]
        with mock.patch.object(probe, "pgrep_cmds", return_value=["ssh-xfer.sh pull x"]):
            self.pump([row("A (1990)")])
        self.assertEqual(self.started, [])
        self.assertEqual(stage.QUEUE, ["A (1990)"])
        self.assertIn("wire", stage.WAIT["why"])

    def test_a_foreign_pull_is_named_by_the_title_it_is_moving(self):
        """"Another pull owns the wire" names nothing a person can check.

        On 2026-09-07 the Queue tab said a pull was blocking it while the
        only pull on the machine was a REPLENISH pull of a hand-skipped
        title -- so its row (and its arrival bar) had lifted to the Errors
        tab, and the Queue tab showed a blocking transfer that appeared
        nowhere on screen. The operator read that as the UI inventing a
        transfer. The wire is genuinely busy; the reason string just has to
        say by what.

        The title is the staging DESTINATION -- the last `Name (YYYY)` in
        the command line -- which is exactly what the Processes tab already
        reads, through the SAME `procs._title_of`. A title is stable for
        the length of the transfer, so it is shape, not a live number, and
        putting it in the reason cannot thrash the repaint key the way a
        free-space figure would.
        """
        cmd = (
            "/bin/bash /Volumes/Crucial X9/4K Movies/.ssh-xfer.sh pull "
            "/Volumes/Vhagar/Media/4K Movies/G/Goosebumps (2015)/"
            "Goosebumps (2015) WEBDL-2160p.mkv "
            "/Volumes/Crucial X9/4K Movies/queue/Goosebumps (2015)"
        )
        stage.QUEUE[:] = ["A (1990)"]
        with mock.patch.object(probe, "pgrep_cmds", return_value=[cmd]):
            self.pump([row("A (1990)")])
        self.assertEqual(self.started, [])
        self.assertIn("Goosebumps (2015)", stage.WAIT["why"])

    def test_an_unreadable_command_line_still_holds(self):
        """If the title cannot be read the wire is still busy -- fall back to
        the anonymous wording rather than dropping the hold."""
        stage.QUEUE[:] = ["A (1990)"]
        with mock.patch.object(probe, "pgrep_cmds", return_value=["ssh-xfer.sh pull"]):
            self.pump([row("A (1990)")])
        self.assertEqual(self.started, [])
        self.assertIn("wire", stage.WAIT["why"])

    def test_the_replenisher_hold_names_its_title_too(self):
        """Same gap: "the replenisher is staging" named nothing either."""
        cmd = (
            "/bin/bash /Volumes/Crucial X9/4K Movies/.ssh-xfer.sh pull "
            "/Volumes/Vhagar/Media/4K Movies/H/Hocus Pocus (1993)/x.mkv "
            "/Volumes/Crucial X9/4K Movies/queue/Hocus Pocus (1993)"
        )
        os.mkdir(os.path.join(core.X9, ".replenish.lock"))
        stage.QUEUE[:] = ["A (1990)"]
        with mock.patch.object(probe, "pgrep_cmds", return_value=[cmd]):
            self.pump([row("A (1990)")])
        self.assertIn("Hocus Pocus (1993)", stage.WAIT["why"])

    def test_an_unreadable_process_list_is_busy_not_idle(self):
        """A hold we cannot PHRASE is still a hold.

        `_pgrep_cmds` returning [] must not read as an idle wire: answering
        idle there starts a SECOND transfer on a wire that already has one.
        This is not hypothetical -- BSD `pgrep -a` is not GNU's, so the first
        cut of this code returned [] on a machine with a live pull.
        """
        stage.QUEUE[:] = ["A (1990)"]
        with mock.patch.object(probe, "pgrep_cmds", return_value=[]):
            with mock.patch.object(probe, "pgrep", return_value=[123]):
                self.pump([row("A (1990)")])
        self.assertEqual(self.started, [])
        self.assertIn("wire", stage.WAIT["why"])

    def test_the_command_lines_come_from_ps_not_pgrep_dash_a(self):
        """`pgrep -a` means "print the command line" on GNU and something
        else on BSD, silently. `ps -axo pid=,command=` means one thing
        everywhere, and is what dashboard/procs.py already runs."""
        src = pathlib.Path(probe.__file__).read_text()
        body = src.split("def pgrep_cmds", 1)[1].split("\ndef ", 1)[0]
        self.assertIn('"ps", "-axo", "pid=,command="', body)
        self.assertNotIn('"-af"', body)

    def test_a_stale_replenish_lock_is_named_as_stale(self):
        os.mkdir(os.path.join(core.X9, ".replenish.lock"))
        stage.QUEUE[:] = ["A (1990)"]
        self.pump([row("A (1990)")])  # _pgrep is False: no replenisher alive
        self.assertEqual(self.started, [])
        self.assertIn("STALE", stage.WAIT["why"])


class HoldsRatherThanDrops(Fixture):
    """The queue must never quietly throw away work it was asked to do."""

    def test_a_full_drive_holds_the_head(self):
        stage.QUEUE[:] = ["A (1990)", "B (1991)"]
        rows = [row("A (1990)"), row("B (1991)")]
        with mock.patch.object(
            stage,
            "_stage_candidate",
            return_value=(rows[0], "/lib/a.mkv", 900 * GIB, None, False),
        ):
            self.pump(rows)
        self.assertEqual(self.started, [], "must not start what will not fit")
        self.assertEqual(
            stage.QUEUE,
            ["A (1990)", "B (1991)"],
            "a full drive must not drop queued work",
        )
        self.assertIn("room", stage.WAIT["why"])

    def test_the_wait_reason_carries_no_volatile_number(self):
        """Free space moves every second as the encode writes.

        A reason string that changed every frame would put the row's shape
        back in paint()'s repaint key and rebuild the table twice a second --
        the exact bug the in-place progress rewrite removed. The measured
        figure goes to the banner note instead, once per transition.
        """
        with mock.patch.object(server.os, "statvfs") as sv:
            sv.return_value = mock.Mock(f_bavail=1, f_frsize=GIB)
            why, avail = stage._space_hold(50 * GIB, [])
        self.assertIn("needs 60 GiB free", why)
        self.assertNotIn("available", why)
        self.assertEqual(avail, GIB)

    def test_an_unreachable_library_holds(self):
        """A remount must find the queue intact, not emptied by a blip."""
        recs = [{"path": "/nowhere/A (1990)/A (1990).mkv"}]
        with mock.patch.object(core, "load_index", return_value=recs):
            r, src, size, err, held = stage._stage_candidate(
                "A (1990)", [row("A (1990)")]
            )
        self.assertTrue(held, "an unmounted NAS is 'not yet', not 'never'")
        self.assertIn("unreachable", err)

    def test_a_decomposed_index_name_matches_and_is_sent_precomposed(self):
        """TÁR (2022): the SMB scan stores NFD, the NAS matches NFC bytes."""
        nfd = unicodedata.normalize("NFD", "/nowhere/TÁR (2022)/TÁR (2022).mkv")
        title = unicodedata.normalize("NFC", "TÁR (2022)")
        with mock.patch.object(core, "load_index", return_value=[{"path": nfd}]):
            r, src, size, err, held = stage._stage_candidate(title, [row(title)])
        self.assertNotIn("not in the bitrate index", err or "")
        self.assertIn("unreachable", err, "matched, then held on the missing file")
        with mock.patch.object(core, "load_index", return_value=[{"path": nfd}]), \
             mock.patch.object(stage.os.path, "isfile", return_value=True), \
             mock.patch.object(stage.os.path, "getsize", return_value=GIB):
            r, src, size, err, held = stage._stage_candidate(title, [row(title)])
        self.assertIsNone(err)
        self.assertEqual(src, unicodedata.normalize("NFC", nfd))


class DropsExactlyOne(Fixture):
    def test_a_title_staged_meanwhile_is_dropped_and_the_queue_continues(self):
        """The replenisher got there first. That is success, not failure."""
        stage.QUEUE[:] = ["A (1990)", "B (1991)"]
        rows = [row("A (1990)", staged=True), row("B (1991)")]
        self.pump(rows)
        self.assertEqual(stage.QUEUE, ["B (1991)"])
        self.assertEqual(self.started, [], "nothing to pull; it is already there")
        self.assertEqual(
            server._encode_note["kind"], "ok", "already-staged is not an error"
        )
        # ...and the next one is not wedged behind it.
        with mock.patch.object(
            stage,
            "_stage_candidate",
            return_value=(rows[1], "/lib/b.mkv", 10 * GIB, None, False),
        ):
            self.pump(rows)
        self.assertEqual(self.started, ["B (1991)"])

    def test_a_title_skipped_while_pending_is_dropped(self):
        stage.QUEUE[:] = ["A (1990)"]
        self.pump([row("A (1990)", skipped=True)])
        self.assertEqual(stage.QUEUE, [])
        self.assertEqual(self.started, [])

    def test_a_title_that_left_the_queue_is_dropped(self):
        stage.QUEUE[:] = ["A (1990)"]
        self.pump([row("B (1991)")])
        self.assertEqual(stage.QUEUE, [])

    def test_duplicate_folder_names_refuse_to_act_on_either(self):
        r, src, size, err, held = stage._stage_candidate(
            "A (1990)", [row("A (1990)"), row("A (1990)")]
        )
        self.assertIn("two queue rows", err)
        self.assertFalse(held)

    def test_a_title_missing_from_the_bitrate_index_is_dropped(self):
        r, src, size, err, held = stage._stage_candidate("A (1990)", [row("A (1990)")])
        self.assertIn("bitrate index", err)
        self.assertFalse(held)


class Cancel(Fixture):
    def test_removes_a_pending_title(self):
        stage.QUEUE[:] = ["A (1990)", "B (1991)"]
        err = stage.cancel({"title": "a (1990)"})
        self.assertIsNone(err)
        self.assertEqual(stage.QUEUE, ["B (1991)"])

    def test_refuses_the_pull_that_is_already_running(self):
        stage.ACTIVE["title"] = "A (1990)"
        err = stage.cancel({"title": "A (1990)"})
        self.assertIn("already running", err)

    def test_refuses_a_title_that_is_not_queued(self):
        err = stage.cancel({"title": "Z (1999)"})
        self.assertIn("not in the pull queue", err)

    def test_emptying_the_queue_clears_the_wait_reason(self):
        """A stale 'waiting for room' under an empty queue reads as a fault."""
        stage.QUEUE[:] = ["A (1990)"]
        stage.WAIT["why"] = "waiting for room — needs 60 GiB free"
        stage.cancel({"title": "A (1990)"})
        self.assertIsNone(stage.WAIT["why"])


class OrphanPulls(Fixture):
    """A server restart must FINISH an orphaned pull, not strand it.

    The pull child is start_new_session'd, so it survives a server restart --
    but the _stage_worker thread that waits on it and does the commit rename
    dies with the old process. On 2026-08-31 that left a complete, verified
    61 GB pull sitting hidden in .pull-<title> rendering as a stalled arrival
    until a human renamed it. _sweep_orphans_once() is the recovery: called
    at startup (and re-ticked while an orphan transfer is still running), it
    applies the same commit-or-cleanup the worker would have.

    The commit evidence is the folder's contents, not a return code: the
    .ssh-xfer.sh script renames "<name>.partial" to its final name only on a
    byte-count match, so a final .mkv with no .partial beside it IS the
    completed, verified pull.
    """

    def orphan(self, title, *files):
        d = os.path.join(core.X9, ".pull-" + title)
        os.makedirs(d)
        for f in files:
            with open(os.path.join(d, f), "wb") as fh:
                fh.write(b"x" * 8)
        return d

    def test_a_completed_orphan_is_renamed_into_place(self):
        hidden = self.orphan("A (1990)", "A (1990) Bluray-2160p.mkv")
        done = stage._sweep_orphans_once()
        self.assertTrue(done)
        self.assertFalse(os.path.exists(hidden))
        # A legacy root orphan lands in queue/, where every pull lands since
        # the 2026-09-07 layout -- never back at the root.
        dest = os.path.join(core.stage_dir(), "A (1990)")
        self.assertTrue(os.path.isfile(os.path.join(dest, "A (1990) Bluray-2160p.mkv")))
        self.assertEqual(server._encode_note["kind"], "ok")

    def test_a_half_finished_orphan_is_deleted(self):
        hidden = self.orphan("B (1991)", "B (1991) Bluray-2160p.mkv.partial")
        done = stage._sweep_orphans_once()
        self.assertTrue(done)
        self.assertFalse(os.path.exists(hidden))
        self.assertFalse(os.path.exists(os.path.join(core.X9, "B (1991)")))
        self.assertEqual(server._encode_note["kind"], "bad")

    def test_an_empty_orphan_folder_is_deleted(self):
        hidden = self.orphan("C (1992)")
        self.assertTrue(stage._sweep_orphans_once())
        self.assertFalse(os.path.exists(hidden))

    def test_appledouble_junk_is_not_mistaken_for_the_film(self):
        """._foo.mkv is 4 KiB of Finder metadata, not a completed pull."""
        hidden = self.orphan("D (1993)", "._D (1993) Bluray-2160p.mkv")
        self.assertTrue(stage._sweep_orphans_once())
        self.assertFalse(os.path.exists(hidden))
        self.assertFalse(os.path.exists(os.path.join(core.X9, "D (1993)")))

    def test_a_live_transfer_is_left_alone(self):
        """pgrep says a puller is alive: not an orphan yet, come back later."""
        hidden = self.orphan("E (1994)", "E (1994).mkv.partial")
        with mock.patch.object(probe, "pgrep", return_value=True):
            done = stage._sweep_orphans_once()
        self.assertFalse(done)
        self.assertTrue(os.path.isdir(hidden))

    def test_an_active_worker_defers_the_sweep(self):
        """_stage_active covers the pre-spawn window pgrep cannot see."""
        hidden = self.orphan("F (1995)", "F (1995).mkv.partial")
        stage.ACTIVE["title"] = "F (1995)"
        done = stage._sweep_orphans_once()
        self.assertFalse(done)
        self.assertTrue(os.path.isdir(hidden))

    def test_a_dest_that_already_exists_keeps_the_pull_and_says_so(self):
        """Never delete a completed pull over a rename problem."""
        hidden = self.orphan("G (1996)", "G (1996) Bluray-2160p.mkv")
        os.makedirs(os.path.join(core.X9, "G (1996)"))
        done = stage._sweep_orphans_once()
        self.assertTrue(done)
        self.assertTrue(
            os.path.isfile(os.path.join(hidden, "G (1996) Bluray-2160p.mkv"))
        )
        self.assertEqual(server._encode_note["kind"], "bad")
        self.assertIn("by hand", server._encode_note["msg"])

    def test_nothing_to_do_is_done(self):
        self.assertTrue(stage._sweep_orphans_once())

    def test_an_unreadable_staging_drive_is_done_not_a_spin(self):
        core.X9 = os.path.join(self._tmp.name, "gone")
        self.assertTrue(stage._sweep_orphans_once())

    def test_adopt_spawns_a_watcher_only_when_an_orphan_exists(self):
        with mock.patch.object(server.threading, "Thread") as t:
            stage.adopt_orphan_pulls()
            t.assert_not_called()
            self.orphan("H (1997)", "H (1997).mkv.partial")
            stage.adopt_orphan_pulls()
            t.assert_called_once()

    def test_main_wires_the_adoption_in(self):
        import inspect

        self.assertIn("stage_mod.adopt_orphan_pulls()", inspect.getsource(server.main))


if __name__ == "__main__":
    unittest.main(verbosity=2)
