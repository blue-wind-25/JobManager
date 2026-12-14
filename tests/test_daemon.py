#
# Copyright (C) Aloysius Indrayanto
#               https://github.com/blue-wind-25/JobManager
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# With a running daemon (poll = 0.2s): admission by cpu / ram / tokens / disk, backfill and the drain guard,
# dependencies, the job life cycle (stop, restart, requeue, cancel, retries, timeout, hooks), daemon and
# wrapper crashes (adoption, on_boot), PID reuse, groups and dynamic children, secrets at run time.

import os
import subprocess
import time
import unittest

from jmtest import JmTestCase, jm, sim, q, PY, JM, IS_WIN, hard_kill


def spec(cmd, **keys):
    return "".join("%s = %s\n" % (k, v) for k, v in keys.items()) + "start = %s\n" % cmd


class TestAdmission(JmTestCase):
    config = ("poll=0.2s", "cpus=2", "ram=1000", "ram_reserve=200", "tokens=gpu:1")

    def test_cpu(self):
        a = self.submit(spec(sim(1.5), cpu=2))
        b = self.submit(spec(sim(0.2), cpu=1))
        self.wait_state(a, "running")
        self.wait_state(b, "waiting")
        self.assertIn("cpu 1 > free 0", self.reason(b))
        self.assertEqual(self.wait_ended(b), "done")
        self.assertGreaterEqual(self.runs(b)[0][1], self.runs(a)[0][2])

    def test_ram(self):
        a = self.submit(spec(sim(1.5), ram=600, cpu=0.5))
        b = self.submit(spec(sim(0.2), ram=300, cpu=0.5))
        self.wait_state(a, "running")
        self.wait_state(b, "waiting")
        self.assertIn("ram 300 > free 200", self.reason(b))
        self.assertEqual(self.wait_ended(b), "done")

    def test_tokens(self):
        a = self.submit(spec(sim(1.5), tokens="gpu", cpu=0.5))
        b = self.submit(spec(sim(0.2), tokens="gpu", cpu=0.5))
        self.wait_state(a, "running")
        self.wait_state(b, "waiting")
        self.assertIn("token gpu:1 > free 0", self.reason(b))
        self.assertIn("tokens gpu:0/1", self.jm_ok("free"))
        self.assertEqual(self.wait_ended(b), "done")

    def test_disk(self):
        self.stop_daemon()
        big = os.path.join(self.work, "big")
        os.makedirs(big)
        self.start_daemon({"JM_TEST_DISK_FREE": "%s=100" % big})
        a = self.submit(spec(sim(0.2), disk="200 @ %s" % big, cpu=0.5))
        b = self.submit(spec(sim(0.2), disk="50 @ %s" % big, cpu=0.5))
        self.assertEqual(self.wait_ended(b), "done")
        self.wait_state(a, "waiting")
        self.assertIn("disk 200 > free 100", self.reason(a))

    def test_backfill(self):
        # The blocker runs until the test cancels it: no race with slow process start-up (Windows).
        r = self.submit(spec(sim(60), cpu=1))
        self.wait_state(r, "running")
        h = self.submit(spec(sim(0.2), cpu=2, name="head"))
        b = self.submit(spec(sim(0.2), cpu=1, name="small"))
        self.assertEqual(self.wait_ended(b), "done")  # backfilled while the head waits
        self.assertEqual(self.state(h), "waiting")
        self.jm_ok("cancel", r)
        self.assertEqual(self.wait_ended(h), "done")
        self.assertLessEqual(self.runs(b)[0][2], self.runs(h)[0][1])

    def test_drain_yes(self):
        r = self.submit(spec(sim(1.5), cpu=1))
        self.wait_state(r, "running")
        h = self.submit(spec(sim(0.2), cpu=2, drain="yes"))
        b = self.submit(spec(sim(0.2), cpu=1))
        self.wait_state(b, "waiting")
        time.sleep(0.6)
        self.assertEqual(self.state(b), "waiting")
        self.assertIn("drain", self.reason(b))
        self.assertEqual(self.wait_ended(h), "done")
        self.assertEqual(self.wait_ended(b), "done")
        self.assertLessEqual(self.runs(h)[0][1], self.runs(b)[0][1])

    def test_drain_after(self):
        self.jm_ok("config", "drain_after=0.5s")
        r = self.submit(spec(sim(2.5), cpu=1))
        self.wait_state(r, "running")
        h = self.submit(spec(sim(0.2), cpu=2))
        time.sleep(1.0)  # the head has now waited longer than drain_after
        b = self.submit(spec(sim(0.2), cpu=1))
        self.wait_state(b, "waiting")
        time.sleep(0.5)
        self.assertEqual(self.state(b), "waiting")
        self.assertIn("drain (head waited", self.reason(h))
        self.assertEqual(self.wait_ended(b), "done")
        self.assertLessEqual(self.runs(h)[0][1], self.runs(b)[0][1])

    # RDD_026: EASY backfill. The running blocker has an estimate, so the head's start time is known; every later
    # job is judged against it. The blockers run until the test cancels them (no race with slow start-up).
    def test_easy_backfill_protects_head(self):
        r = self.submit(spec(sim(60), cpu=1, estimate="30s"))
        self.wait_state(r, "running")
        h = self.submit(spec(sim(0.2), cpu=2, name="head"))
        long_ = self.submit(spec(sim(0.2), cpu=1, estimate="10m", name="long"))
        short = self.submit(spec(sim(0.2), cpu=1, estimate="1s", name="short"))
        self.assertEqual(self.wait_ended(short), "done")  # ends before the head could start: backfilled
        self.assertEqual(self.state(long_), "waiting")
        # While `short` ran the long job did not fit at all ("cpu 1 > free 0"); the next pass gives the real reason.
        want = "backfill would delay head %s" % h
        self.until(lambda: want in self.reason(long_), "%s: %s (is: %s)" % (long_, want, self.reason(long_)))
        self.assertEqual(self.state(long_), "waiting")
        self.assertIn("expected to start", self.reason(h))
        self.jm_ok("cancel", r)
        self.assertEqual(self.wait_ended(h), "done")
        self.assertEqual(self.wait_ended(long_), "done")
        self.assertLessEqual(self.runs(h)[0][1], self.runs(long_)[0][1])

    def test_easy_backfill_spare(self):
        # The head needs the gpu, not the second cpu: a long job may take that cpu, the head still fits beside it.
        r = self.submit(spec(sim(60), cpu=1, tokens="gpu:1", estimate="30s"))
        self.wait_state(r, "running")
        h = self.submit(spec(sim(0.2), cpu=1, tokens="gpu:1", name="head"))
        long_ = self.submit(spec(sim(0.2), cpu=1, estimate="10m", name="long"))
        self.assertEqual(self.wait_ended(long_), "done")
        self.assertEqual(self.state(h), "waiting")
        self.jm_ok("cancel", r)
        self.assertEqual(self.wait_ended(h), "done")

    def test_easy_backfill_off(self):
        self.jm_ok("config", "backfill_estimates=no")
        r = self.submit(spec(sim(60), cpu=1, estimate="30s"))
        self.wait_state(r, "running")
        h = self.submit(spec(sim(0.2), cpu=2, name="head"))
        long_ = self.submit(spec(sim(0.2), cpu=1, estimate="10m", name="long"))
        self.assertEqual(self.wait_ended(long_), "done")  # the v1 rule: anything that fits, until drain_after
        self.assertNotIn("expected to start", self.reason(h))
        self.jm_ok("cancel", r)
        self.assertEqual(self.wait_ended(h), "done")

    def test_easy_backfill_unknown_estimate(self):
        r = self.submit(spec(sim(60), cpu=1))  # no estimate, no class: the head's start time is unknown
        self.wait_state(r, "running")
        h = self.submit(spec(sim(0.2), cpu=2, name="head"))
        long_ = self.submit(spec(sim(0.2), cpu=1, estimate="10m", name="long"))
        self.assertEqual(self.wait_ended(long_), "done")
        self.assertNotIn("expected to start", self.reason(h))
        self.jm_ok("cancel", r)
        self.assertEqual(self.wait_ended(h), "done")

    def test_fifo(self):
        self.jm_ok("config", "backfill=no")
        r = self.submit(spec(sim(1.5), cpu=1))
        self.wait_state(r, "running")
        h = self.submit(spec(sim(0.2), cpu=2))
        b = self.submit(spec(sim(0.2), cpu=1))
        self.wait_state(b, "waiting")
        self.assertIn("fifo", self.reason(b))
        self.assertEqual(self.wait_ended(b), "done")
        self.assertLessEqual(self.runs(h)[0][1], self.runs(b)[0][1])

    def test_never_fits_does_not_block(self):
        self.jm_ok("config", "cpus=8")
        big = self.submit(spec(sim(0.2), cpu=8), "--hold")
        self.jm_ok("config", "cpus=2")
        self.jm_ok("release", big)
        small = self.submit(spec(sim(0.2), cpu=1))
        self.assertEqual(self.wait_ended(small), "done")
        self.assertIn("never fits", self.reason(big))


class TestLifeCycle(JmTestCase):
    def test_after(self):
        a = self.submit(spec(sim(0.5, exit=1)))
        b = self.submit(spec(sim(0.1), after=a))
        c = self.submit(spec(sim(0.1), after=a, after_ok="no"))
        self.assertEqual(self.wait_ended(a), "failed")
        self.assertEqual(self.wait_ended(c), "done")
        self.wait_state(b, "waiting")
        self.until(lambda: "failed (after_ok = yes)" in self.reason(b), "b reason")
        d = self.submit(spec(sim(0.1)))
        e = self.submit(spec(sim(0.1), after=d))
        self.assertEqual(self.wait_ended(e), "done")
        self.assertGreaterEqual(self.runs(e)[0][1], self.runs(d)[0][2])

    def test_skip_and_hold_stopped(self):
        # RDD_018: a skipped job counts as done for `after`; a stopped job held and released resumes.
        a = self.submit(spec(sim(20)))
        b = self.submit(spec(sim(0.1), after=a))
        self.wait_state(a, "running")
        self.jm_ok("stop", a)
        self.assertEqual(self.wait_ended(a), "stopped")
        self.jm_ok("hold", a)
        self.jm_ok("release", a)
        self.wait_state(a, "running")
        self.assertEqual(self.runs(a)[-1][-1] if self.runs(a) else "", "start")
        self.until(lambda: "(resume)" in self.reason(a), "a runs as resume")
        self.assertEqual(self.jm("skip", a)[0], 4)
        self.jm_ok("stop", a)
        self.wait_ended(a)
        self.jm_ok("skip", a)
        self.assertEqual(self.wait_ended(b), "done")

    @unittest.skipIf(IS_WIN, "progress command uses tail")
    def test_history_and_running_eta(self):
        # RDD_019: a job with a class that ends with exit 0 lands in STATE/history; a running job's eta comes from
        # its progress samples (token jm:progress=N/T printed by the sim, sampled every progress_every).
        self.jm_ok("config", "progress_every=0.3s")
        prog = 'tail -n 1 "$JM_HOME/jobs/$JM_ID/log"'
        a = self.submit(spec(sim(1.0), **{"class": "sim"}))
        self.assertEqual(self.wait_ended(a), "done")
        path = os.path.join(self.home, "history")
        self.until(lambda: jm.read_text(path).strip(), "the history line (written just after the state)")
        hist = jm.read_text(path).split()
        self.assertEqual((hist[0], hist[2]), ("sim", a))
        b = self.submit(spec(sim(12, progress=True), progress=prog))
        self.wait_state(b, "running")
        self.until(lambda: "per step" in self.jm_ok("status", b), "a rate from two progress samples", timeout=20)
        st = self.jm_ok("status", b)
        self.assertIn("eta: ~", st)
        self.assertIn("/120", st)
        c = self.submit(spec(sim(0.1), after=b, **{"class": "sim"}))
        row = [r for r in self.jm_ok("list", "--eta", "--tabs").splitlines() if r.startswith(c + "\t")][0]
        self.assertTrue(row.split("\t")[-1].startswith("~"), row)
        self.jm_ok("cancel", b)

    def test_hold_release(self):
        a = self.submit(spec(sim(0.1)), "--hold")
        time.sleep(0.6)
        self.assertEqual(self.state(a), "held")
        self.jm_ok("release", a)
        self.assertEqual(self.wait_ended(a), "done")

    def test_stop_never_resumed(self):
        a = self.submit(spec(sim(20)))
        self.wait_state(a, "running")
        self.jm_ok("stop", a)
        self.assertEqual(self.wait_ended(a), "stopped")
        self.stop_daemon()
        self.start_daemon()
        time.sleep(0.8)
        self.assertEqual(self.state(a), "stopped")
        self.assertEqual(len(self.runs(a)), 1)
        self.jm_ok("requeue", a, "--fresh")
        self.wait_state(a, "running")
        self.jm_ok("cancel", a)
        self.assertEqual(self.wait_ended(a), "cancelled")
        # `queue` is rewritten at the end of the daemon's transaction, just after `state`: wait for it.
        self.until(lambda: a not in self.queue(), "cancelled job leaves the queue")

    def test_stop_grace_kill(self):
        a = self.submit(spec(sim(30, trap=True), stop_grace="0.5"))
        self.wait_state(a, "running")
        self.until(lambda: "sim:" in self.jobfile(a, "log") or os.path.exists(
            os.path.join(self.home, "jobs", a, "child")), "child started")
        time.sleep(0.5)
        t0 = time.time()
        self.jm_ok("stop", a)
        self.assertEqual(self.wait_ended(a), "stopped")
        self.assertLess(time.time() - t0, 10)
        if not IS_WIN:
            self.assertIn("killing", self.jobfile(a, "log"))

    def test_stop_command(self):
        marker = os.path.join(self.work, "stopped.txt")
        a = self.submit(spec(sim(30), stop="%s %s _sim --secs 0 --print-env JM_PID --out %s" % (
            q(PY), q(JM), q(marker)), stop_grace="2"))
        self.wait_state(a, "running")
        time.sleep(0.5)
        self.jm_ok("stop", a)
        self.assertEqual(self.wait_ended(a), "stopped")
        self.until(lambda: os.path.exists(marker), "stop command ran")
        self.assertIn("env JM_PID=", jm.read_text(marker))

    def test_restart(self):
        out = os.path.join(self.work, "how.txt")
        a = self.submit(spec(sim(20, print_env=["JM_HOW", "JM_RUN"], out=out)))
        self.wait_state(a, "running")
        self.until(lambda: os.path.exists(out), "first run printed")
        self.jm_ok("restart", a)
        self.until(lambda: len(self.runs(a)) == 1 and self.state(a) == "running", "restarted")
        self.until(lambda: "JM_HOW=restart" in jm.read_text(out), "second run printed")
        self.assertIn("JM_RUN=2", jm.read_text(out))
        self.jm_ok("cancel", a)
        self.wait_ended(a)

    def test_requeue_done(self):
        out = os.path.join(self.work, "how.txt")
        a = self.submit(spec(sim(0.1, print_env=["JM_HOW"], out=out)))
        self.assertEqual(self.wait_ended(a), "done")
        self.jm_ok("requeue", a, "--fresh")
        self.until(lambda: len(self.runs(a)) == 2 and self.state(a) == "done", "second run")
        self.jm_ok("requeue", a)
        self.until(lambda: len(self.runs(a)) == 3 and self.state(a) == "done", "third run")
        self.assertEqual(jm.read_text(out).split(), ["env", "JM_HOW=start"] * 2 + ["env", "JM_HOW=resume"])

    def test_retries(self):
        a = self.submit(spec(sim(0.1, exit=3), retries=2))
        self.assertEqual(self.wait_ended(a), "failed")
        self.until(lambda: len(self.runs(a)) == 3, "3 runs")
        self.assertEqual([r[3] for r in self.runs(a)], ["3", "3", "3"])
        self.assertEqual([r[4] for r in self.runs(a)], ["start", "resume", "resume"])
        rc, _, err = self.jm("wait", a)
        self.assertEqual(rc, 3)

    def test_retry_then_success(self):
        # Fails the first time (creates `flag`), succeeds on the retry.
        cmd = q(PY) + " -c " + q("import os,sys; e=os.path.exists('flag'); open('flag','w').close(); "
                                 "sys.exit(0 if e else 1)")
        b = self.submit(spec(cmd, retries=1))
        self.assertEqual(self.wait_ended(b), "done")
        self.assertEqual([r[3] for r in self.runs(b)], ["1", "0"])

    def test_timeout(self):
        a = self.submit(spec(sim(30), timeout="0.6s"))
        self.assertEqual(self.wait_ended(a), "failed")
        self.assertIn("timeout", self.reason(a))

    def test_done_check_pre_post_notify(self):
        mark = os.path.join(self.work, "m.txt")
        dc = "%s %s _sim --secs 0 --exit 0" % (q(PY), q(JM))
        a = self.submit(spec(sim(5, print_env=["X"], out=mark), done_check=dc))
        self.assertEqual(self.wait_ended(a), "done")
        self.assertEqual(self.reason(a), "done_check passed")
        self.assertFalse(os.path.exists(mark))
        pre = "%s %s _sim --secs 0 --exit 7" % (q(PY), q(JM))
        b = self.submit(spec(sim(5), pre=pre))
        self.assertEqual(self.wait_ended(b), "failed")
        self.assertIn("pre failed (exit 7)", self.reason(b))
        post_out = os.path.join(self.work, "post.txt")
        notes = os.path.join(self.work, "notify.txt")
        c = self.submit(spec(sim(0.1, exit=4),
                             post="%s %s _sim --secs 0 --print-env JM_EXIT --out %s" % (q(PY), q(JM), q(post_out)),
                             notify="%s %s _sim --secs 0 --print-env JM_STATE --out %s" % (q(PY), q(JM), q(notes))))
        self.assertEqual(self.wait_ended(c), "failed")
        self.until(lambda: "JM_EXIT=4" in jm.read_text(post_out), "post ran")
        self.until(lambda: "JM_STATE=failed" in jm.read_text(notes), "notify ran")
        self.assertIn("JM_STATE=running", jm.read_text(notes))

    def test_wait_and_log(self):
        a = self.submit(spec(sim(0.6, progress=True)))
        rc, out, _ = self.jm("log", a, "-f", timeout=30)
        self.assertEqual(rc, 0)
        self.assertIn("jm:progress=6/6", out)
        self.assertIn("sim: finished", out)
        self.assertEqual(self.jm("wait", a)[0], 0)
        self.assertEqual(self.jm_ok("log", a, "-n", "1").count("\n"), 1)
        b = self.submit(spec(sim(20)))
        rc, _, err = self.jm("wait", b, "--timeout", "0.5s")
        self.assertEqual(rc, 1)
        self.assertIn("timeout", err)

    def test_progress_and_status(self):
        self.jm_ok("config", "progress_every=0.2s")
        a = self.submit(spec(sim(3, progress=True, ram=30), progress="%s %s _sim --secs 0 --exit 0" % (q(PY), q(JM)),
                             name="busy"))
        self.wait_state(a, "running")
        self.until(lambda: "sim: finished" in self.jobfile(a, "progress"), "progress sampled")
        row = [r for r in self.jm_ok("list").splitlines() if r.startswith(a)][0].split("\t")
        self.assertEqual(row[1], "running")
        self.assertEqual(row[4], "sim: finished, exit 0")
        st = self.jm_ok("status", a)
        self.assertIn("state: running", st)
        self.assertIn("progress: sim: finished", st)
        if not IS_WIN:
            self.until(lambda: "live: rss" in self.jm_ok("status", a), "live usage")
        self.assertIn("daemon: running", self.jm_ok("status"))
        self.jm_ok("cancel", a)
        self.wait_ended(a)

    @unittest.skipIf(IS_WIN, "pause / cont are Unix only")
    def test_pause_cont(self):
        a = self.submit(spec(sim(1.0, resumable=os.path.join(self.work, "c"))))
        self.wait_state(a, "running")
        time.sleep(0.3)
        self.jm_ok("pause", a)
        self.assertIn("paused", self.reason(a))
        c1 = jm.read_text(os.path.join(self.work, "c"))
        time.sleep(0.6)
        self.assertEqual(jm.read_text(os.path.join(self.work, "c")), c1)
        self.jm_ok("cont", a)
        self.assertEqual(self.wait_ended(a), "done")

    @unittest.skipIf(IS_WIN, "pause / cont are Unix only")
    def test_pause_not_in_timeout(self):
        # RDD_025: a pause longer than the timeout does not fail the run (before: "timeout after 4s" mid-pause).
        # Margins of seconds: off Linux the stamps are whole-second wall-clock text (macos-15-intel failed with 2s).
        a = self.submit(spec(sim(1.0), timeout="4s"))
        self.wait_state(a, "running")
        time.sleep(0.3)
        self.jm_ok("pause", a)
        time.sleep(5.0)
        self.assertEqual(self.state(a), "running")
        self.jm_ok("cont", a)
        self.assertEqual(self.wait_ended(a), "done")

    def test_clean(self):
        a = self.submit(spec(sim(0.1)))
        self.wait_ended(a)
        self.assertEqual(self.jm_ok("clean"), "")
        self.assertIn("removed %s" % a, self.jm_ok("clean", "--older", "0"))
        self.assertEqual(self.jm("status", a)[0], 3)

    def test_cwd_expands_config_env(self):
        data = os.path.join(self.work, "data")
        os.makedirs(os.path.join(data, "proj"))
        self.jm_ok("config", "env=DATA=" + data)
        a = self.submit(spec(sim(0.1, print_env=["DATA"], out="here.txt"), cwd="$DATA/proj"))
        self.assertEqual(self.wait_ended(a), "done")
        self.assertIn("DATA=" + data, jm.read_text(os.path.join(data, "proj", "here.txt")))

    def test_artifacts(self):
        path = self.write("out.bin", "x" * 10)
        a = self.submit(spec(sim(0.1), env="OUT=out.bin", artifacts="$OUT"))
        self.jm_ok("artifacts", a)
        lines = self.jm_ok("artifacts", a).split("\t")
        self.assertEqual(lines[0], path)
        self.assertEqual(lines[1], "10")


class TestHooks(JmTestCase):
    """on_first_start / on_idle: run outside the state lock, once per busy period, with JM_HOOK set."""

    def hook(self, out, secs=0, exit=0):
        return "%s %s _sim --secs %s --exit %d --print-env JM_HOOK --print-env JM_HOME --out %s" % (
            q(PY), q(JM), secs, exit, q(out))

    def test_once_per_busy_period(self):
        first = os.path.join(self.work, "first.txt")
        idle = os.path.join(self.work, "idle.txt")
        self.jm_ok("config", "on_first_start=" + self.hook(first), "on_idle=" + self.hook(idle), "idle_after=1.5s")
        a = self.submit(spec(sim(0.5)))
        b = self.submit(spec(sim(0.5), after=a))  # starts right after a: within idle_after, no flip in between
        self.wait_ended(a)
        self.wait_ended(b)
        self.until(lambda: os.path.exists(idle), "on_idle ran")
        self.assertEqual(jm.read_text(first).count("JM_HOOK=on_first_start"), 1)
        self.assertEqual(jm.read_text(idle).count("JM_HOOK=on_idle"), 1)
        self.until(lambda: jm.read_text(os.path.join(self.home, "machine")).startswith("idle "), "machine idle")
        self.assertIn("machine: idle since", self.jm_ok("status"))

    def test_cli_not_blocked_by_hook(self):
        first = os.path.join(self.work, "first.txt")
        self.jm_ok("config", "on_first_start=" + self.hook(first, secs=3), "idle_after=0")
        a = self.submit(spec(sim(0.2)))
        self.until(lambda: "on_first_start" in self.reason(a), "waits for the hook")
        t0 = time.time()
        self.jm_ok("list")
        self.jm_ok("hold", a)
        self.jm_ok("release", a)
        self.assertLess(time.time() - t0, 2.5)  # the hook holds no lock
        self.assertEqual(self.wait_ended(a), "done")
        self.assertIn("JM_HOOK=on_first_start", jm.read_text(first))

    def test_failing_first_start_is_retried(self):
        first = os.path.join(self.work, "first.txt")
        self.jm_ok("config", "on_first_start=" + self.hook(first, exit=3), "idle_after=0")
        a = self.submit(spec(sim(0.2)))
        self.until(lambda: "on_first_start failed (exit 3" in self.reason(a), "failure shown")
        self.assertEqual(self.state(a), "waiting")
        self.jm_ok("config", "on_first_start=" + self.hook(first))
        self.assertEqual(self.wait_ended(a), "done")


CHMOD_TREE = """import os, stat, sys
home, mode = sys.argv[1], sys.argv[2]
work = os.path.join(home, "work")
for root, dirs, files in os.walk(home):
    dirs[:] = [d for d in dirs if os.path.join(root, d) != work]
    for n in [root] + [os.path.join(root, f) for f in files]:
        m = os.stat(n).st_mode
        os.chmod(n, (m | stat.S_IWUSR) if mode == "rw" else (m & ~0o222))
"""


@unittest.skipIf(IS_WIN or os.geteuid() == 0, "needs Unix permissions (root writes read-only files)")
class TestReadOnlyHome(JmTestCase):
    """RDD_014: an on_idle hook may make JM_HOME read-only (chmod here stands in for a remount); readers work,
    writers run home_rw first, and the daemon survives and holds no writable file on its home."""

    def setUp(self):
        JmTestCase.setUp(self)
        script = self.write("chmod_tree.py", CHMOD_TREE)
        self.ro = "%s %s %s ro" % (q(PY), q(script), q(self.home))
        self.rw = "%s %s %s rw" % (q(PY), q(script), q(self.home))

    def make_rw(self):
        subprocess.check_call([PY, os.path.join(self.work, "chmod_tree.py"), self.home, "rw"])

    def test_idle_read_only_then_submit(self):
        self.jm_ok("config", "on_idle=" + self.ro, "home_rw=" + self.rw, "idle_after=0.5s")
        pid = jm.read_text(os.path.join(self.home, "daemon.pid")).split()[0]
        a = self.submit(spec(sim(0.2)))
        self.assertEqual(self.wait_ended(a), "done")
        self.until(lambda: not os.access(self.home, os.W_OK), "on_idle made the home read-only")
        time.sleep(1)  # a few daemon passes on the read-only home
        self.assertIn(a, self.jm_ok("list", "--all"))
        self.assertIn("done", self.jm_ok("status", a))
        self.jm_ok("daemon", "status")
        b = self.submit(spec(sim(0.2)))  # runs home_rw first
        self.assertTrue(os.access(self.home, os.W_OK))
        self.assertEqual(self.wait_ended(b), "done")
        self.assertEqual(jm.read_text(os.path.join(self.home, "daemon.pid")).split()[0], pid)
        self.assertIn("home_rw: ", jm.read_text(os.path.join(self.home, "daemon.log")))

    def log_count(self, text):
        return jm.read_text(os.path.join(self.home, "daemon.log")).count(text)

    def test_daemon_start_without_jobs_goes_read_only_again(self):
        # RDD_027: a boot with an empty queue. home_rw ran, no job ever starts: on_idle must still follow.
        self.jm_ok("config", "on_idle=" + self.ro, "home_rw=" + self.rw, "idle_after=0.5s")
        self.stop_daemon()
        subprocess.check_call([PY, os.path.join(self.work, "chmod_tree.py"), self.home, "ro"])
        self.jm_ok("daemon", "start")
        self.assertEqual(self.log_count("home_rw: "), 1)
        self.until(lambda: not os.access(self.home, os.W_OK), "on_idle made the home read-only")
        self.assertFalse(os.path.exists(os.path.join(self.home, "home_rw")))

    def test_change_while_idle_goes_read_only_again(self):
        # RDD_027: a command that writes but starts no job; on_first_start still runs for the next job.
        first = os.path.join(self.work, "first.txt")
        self.jm_ok("config", "on_idle=" + self.ro, "home_rw=" + self.rw, "idle_after=0.5s",
                   "on_first_start=%s %s _sim --secs 0 --print-env JM_HOOK --out %s" % (q(PY), q(JM), q(first)))
        a = self.submit(spec(sim(0.2)))
        self.assertEqual(self.wait_ended(a), "done")
        self.until(lambda: not os.access(self.home, os.W_OK), "read-only after the job")
        self.jm_ok("config", "poll=0.3s")
        self.assertTrue(os.access(self.home, os.W_OK))
        self.until(lambda: not os.access(self.home, os.W_OK), "read-only after the config change")
        b = self.submit(spec(sim(0.2)))
        self.assertEqual(self.wait_ended(b), "done")
        self.assertEqual(jm.read_text(first).count("JM_HOOK=on_first_start"), 2)

    def test_home_made_writable_by_hand_is_left_alone(self):
        # Only jm's own home_rw makes on_idle due (RDD_027).
        self.jm_ok("config", "on_idle=" + self.ro, "home_rw=" + self.rw, "idle_after=0.5s")
        a = self.submit(spec(sim(0.2)))
        self.assertEqual(self.wait_ended(a), "done")
        self.until(lambda: not os.access(self.home, os.W_OK), "read-only after the job")
        self.make_rw()
        time.sleep(3.5)
        self.assertTrue(os.access(self.home, os.W_OK))

    def test_read_only_without_home_rw(self):
        self.stop_daemon()
        subprocess.check_call([PY, os.path.join(self.work, "chmod_tree.py"), self.home, "ro"])
        try:
            rc, out, err = self.jm("submit", "--name", "x", "--", "true")
            self.assertNotEqual(rc, 0)
            self.assertIn("read-only; set home_rw", err)
            self.jm_ok("list")
            rc, out, err = self.jm("daemon", "start")
            self.assertNotEqual(rc, 0)
        finally:
            self.make_rw()

    @unittest.skipUnless(os.path.isdir("/proc/self/fdinfo"), "Linux /proc")
    def test_daemon_holds_no_writer_on_home(self):
        # A remount read-only fails (EBUSY) while a file on the mount is open for writing.
        a = self.submit(spec(sim(0.2)))
        self.assertEqual(self.wait_ended(a), "done")
        pid = jm.read_text(os.path.join(self.home, "daemon.pid")).split()[0]

        def writers():
            found = set()
            for fd in os.listdir("/proc/%s/fd" % pid):
                try:
                    target = os.readlink("/proc/%s/fd/%s" % (pid, fd))
                    info = jm.read_text("/proc/%s/fdinfo/%s" % (pid, fd))
                except OSError:
                    continue
                flags = [ln.split()[1] for ln in info.splitlines() if ln.startswith("flags:")]
                if target.startswith(self.home) and flags and int(flags[0], 8) & 3:
                    found.add(target)
            return found
        held = writers()
        for _ in range(10):  # held open across passes, not a pass's own short write (write_atomic's temp file)
            time.sleep(0.1)
            held &= writers()
        self.assertEqual(sorted(held), [])


class TestCrashes(JmTestCase):
    def test_daemon_killed_job_finishes_meanwhile(self):
        a = self.submit(spec(sim(1.0)))
        self.wait_state(a, "running")
        self.kill_daemon()
        self.until(lambda: os.path.exists(os.path.join(self.home, "jobs", a, "exit")), "job ended alone")
        self.assertEqual(self.state(a), "running")  # nobody recorded it yet
        self.start_daemon()
        self.assertEqual(self.wait_ended(a), "done")
        self.assertEqual(len(self.runs(a)), 1)

    def test_daemon_killed_job_adopted(self):
        a = self.submit(spec(sim(2.0)))
        self.wait_state(a, "running")
        self.kill_daemon()
        self.start_daemon()
        time.sleep(0.6)
        self.assertEqual(self.state(a), "running")  # adopted, not restarted
        self.assertEqual(self.wait_ended(a), "done")
        self.assertEqual(len(self.runs(a)), 1)
        self.assertNotIn("cut off", self.jobfile(a, "events"))

    def kill_wrapper(self, jid):
        f = self.jobfile(jid, "pid").split()
        self.until(lambda: os.path.exists(os.path.join(self.home, "jobs", jid, "child")), "child started")
        self.stop_daemon()  # so the cut-off is found when the daemon starts, as after a reboot
        hard_kill(f[0])
        self.until(lambda: not jm.proc_alive(f[0], f[1]), "wrapper dead")

    def test_on_boot_resume(self):
        counter = os.path.join(self.work, "count")
        a = self.submit(spec(sim(1.5, resumable=counter)))
        self.wait_state(a, "running")
        time.sleep(0.5)
        self.kill_wrapper(a)
        self.start_daemon()
        self.assertEqual(self.wait_ended(a), "done")
        runs = self.runs(a)
        self.assertEqual([r[3] for r in runs], ["cut", "0"])
        self.assertEqual(runs[1][4], "resume")
        self.assertIn("sim: resumed at", self.jobfile(a, "log"))
        self.assertIn("cut off", self.jobfile(a, "events"))

    @unittest.skipIf(IS_WIN, "pause / cont are Unix only")
    def test_paused_at_cut_off_is_held(self):
        # RDD_025: paused, then a reboot (wrapper killed, daemon down): held, not resumed; release resumes it.
        counter = os.path.join(self.work, "count")
        a = self.submit(spec(sim(1.5, resumable=counter)))
        self.wait_state(a, "running")
        time.sleep(0.4)
        self.jm_ok("pause", a)
        self.kill_wrapper(a)
        self.start_daemon()
        self.assertEqual(self.wait_state(a, "held"), "held")
        self.assertIn("paused", self.reason(a))
        self.jm_ok("release", a)
        self.assertEqual(self.wait_ended(a), "done")
        runs = self.runs(a)
        self.assertEqual([r[3] for r in runs], ["cut", "0"])
        self.assertEqual(runs[1][4], "resume")

    def test_on_boot_hold_and_fail(self):
        a = self.submit(spec(sim(20), on_boot="hold"))
        b = self.submit(spec(sim(20), on_boot="fail"))
        self.wait_state(a, "running")
        self.wait_state(b, "running")
        fb = self.jobfile(b, "pid").split()
        self.until(lambda: os.path.exists(os.path.join(self.home, "jobs", b, "child")), "child b")
        self.kill_wrapper(a)
        hard_kill(fb[0])
        self.until(lambda: not jm.proc_alive(fb[0], fb[1]), "wrapper b dead")
        self.start_daemon()
        self.assertEqual(self.wait_state(a, "held"), "held")
        self.assertEqual(self.wait_state(b, "failed"), "failed")
        self.assertIn("cut off", self.reason(b))
        for jid in (a, b):  # the orphaned job processes were killed
            ch = self.jobfile(jid, "runs")
            self.assertIn("cut", ch)

    def test_pid_reuse(self):
        self.stop_daemon()
        a = self.submit(spec(sim(0.1), on_boot="fail"))
        d = os.path.join(self.home, "jobs", a)
        # A pid file pointing at a live, unrelated process (this test) with its real start time.
        me = os.getpid()
        with open(os.path.join(d, "pid"), "w") as f:
            f.write("%d %s %s\n" % (me, jm.proc_start_time(me), "0123456789abcdef"))
        with open(os.path.join(d, "state"), "w") as f:
            f.write("running\n")
        self.start_daemon()
        self.assertEqual(self.wait_ended(a), "failed")
        self.assertIn("cut off", self.reason(a))


class TestGroups(JmTestCase):
    def test_static_group(self):
        self.write("c1.jm", "name = c1\nstart = %s\n" % sim(0.4))
        self.write("c2.jm", "name = c2\nstart = %s\n" % sim(0.4))
        path = self.write("g.jm", "name = group\nchildren = c1.jm\nchildren = c2.jm\nparallel = 1\n")
        other = self.submit(spec(sim(0.1)), "--hold")
        ids = self.jm_ok("submit", path).split()
        self.assertEqual(len(ids), 3)
        p, c1, c2 = ids
        self.assertEqual(self.queue(), [other, p, c1, c2])
        self.assertEqual(self.wait_ended(p), "done")
        self.assertEqual([self.state(c1), self.state(c2)], ["done", "done"])
        self.assertGreaterEqual(self.runs(c2)[0][1], self.runs(c1)[0][2])  # parallel = 1
        tree = self.jm_ok("list", "--tree").splitlines()
        self.assertTrue([r for r in tree if r.startswith("  " + c1 + "\t")], tree)

    def test_group_child_fails(self):
        self.write("ok.jm", "start = %s\n" % sim(0.1))
        self.write("bad.jm", "start = %s\n" % sim(0.1, exit=2))
        self.write("later.jm", "start = %s\n" % sim(0.1))
        path = self.write("g.jm", "children = bad.jm\nchildren = later.jm\nparallel = 1\n")
        p, bad, later = self.jm_ok("submit", path).split()
        self.assertEqual(self.wait_ended(p), "failed")
        self.assertEqual(self.state(bad), "failed")
        self.assertEqual(self.state(later), "cancelled")
        path2 = self.write("g2.jm", "children = bad.jm\nchildren = ok.jm\nparallel = 1\ncontinue_on_fail = yes\n")
        p2, bad2, ok2 = self.jm_ok("submit", path2).split()
        self.assertEqual(self.wait_ended(p2), "failed")
        self.assertEqual(self.state(ok2), "done")
        self.assertIn(bad2, self.reason(p2))

    def test_continue_on_fail_flag(self):
        # The submit flag sets continue_on_fail: the queued sibling still runs after the first child fails.
        self.write("bad.jm", "start = %s\n" % sim(0.1, exit=2))
        self.write("ok.jm", "start = %s\n" % sim(0.1))
        path = self.write("g.jm", "children = bad.jm\nchildren = ok.jm\nparallel = 1\n")
        p, bad, ok = self.jm_ok("submit", path, "--continue-on-fail").split()
        self.assertTrue(jm.parse_spec(self.jobfile(p, "spec"))["continue_on_fail"])
        self.assertEqual(self.wait_ended(p), "failed")
        self.assertEqual(self.state(bad), "failed")
        self.assertEqual(self.state(ok), "done")

    def test_dynamic_children(self):
        jmcmd = "%JM_JM%" if IS_WIN else "$JM_JM"
        jid = "%JM_ID%" if IS_WIN else '"$JM_ID"'
        cmd = "%s submit --parent %s --name kid -- %s %s _sim --secs 0.8" % (jmcmd, jid, q(PY), q(JM))
        p = self.submit(spec(cmd))
        self.until(lambda: self.jobfile(p, "children").strip(), "child submitted")
        kid = self.jobfile(p, "children").split()[0]
        self.until(lambda: os.path.exists(os.path.join(self.home, "jobs", p, "exit")), "parent command done")
        self.assertEqual(self.wait_state(p, "running", "done"), "running")  # waits for its child
        self.assertEqual(self.wait_ended(kid), "done")
        self.assertEqual(self.wait_ended(p), "done")
        self.assertEqual(jm.Job(jm.Store(self.home), kid).parent, p)

    def test_cancel_parent_asks(self):
        self.write("c.jm", "start = %s\n" % sim(20))
        path = self.write("g.jm", "children = c.jm\n")
        p, c = self.jm_ok("submit", path).split()
        self.wait_state(c, "running")
        rc, _, err = self.jm("cancel", p)
        self.assertEqual(rc, 4)
        self.assertIn("--children", err)
        self.jm_ok("cancel", p, "--children")
        self.assertEqual(self.wait_ended(c), "cancelled")
        self.assertEqual(self.wait_ended(p), "cancelled")


class TestLogs(JmTestCase):
    """`jm log --children / --stdout / --stderr` (split_stderr) and `jm applog` (RDD_011)."""

    def test_split_stderr_and_children(self):
        self.write("c1.jm", "split_stderr = yes\nstart = %s\n" % sim(0.1, stderr="err-one"))
        self.write("c2.jm", "start = %s\n" % sim(0.1, stderr="err-two"))
        path = self.write("g.jm", "children = c1.jm\nchildren = c2.jm\nparallel = 1\n")
        p, c1, c2 = self.jm_ok("submit", path).split()
        rc, out, _ = self.jm("log", p, "--children", "-f", timeout=30)
        self.assertEqual(rc, 0)
        self.assertEqual(self.state(p), "done")  # -f returns once the group and its children have ended
        heads = ["==> %s <==" % c1, "==> %s <==" % c2]
        self.assertEqual([x for x in out.splitlines() if x.startswith("==> ")], heads)  # the group has no output
        self.assertIn("err-one", self.jobfile(c1, "stderr"))
        self.assertNotIn("err-one", self.jobfile(c1, "log"))
        self.assertIn("err-two", self.jobfile(c2, "log"))
        out = self.jm_ok("log", p, "--children")
        self.assertEqual([x for x in out.splitlines() if x.startswith("==> ")], heads)
        self.assertEqual(out.count("sim: finished"), 2)
        rc, out, err = self.jm("log", p, "--children", "--stderr")
        self.assertEqual(rc, 0)
        self.assertIn("err-one", out)
        self.assertNotIn("sim: finished", out)
        self.assertIn("%s: split_stderr = no" % c2, err)
        out = self.jm_ok("log", c1, "--stdout")
        self.assertIn("sim: finished", out)
        self.assertNotIn("err-one", out)
        rc, _, err = self.jm("log", c2, "--stderr")
        self.assertEqual(rc, 1)
        self.assertIn("split_stderr = yes", err)
        self.assertIn("stderr (last 3 lines)", self.jm_ok("status", c1))


    @unittest.skipIf(IS_WIN, "logs are trimmed between runs only on Windows")
    def test_log_max_during_run(self):
        # ~60 KB over 3 s with log_max = 5 KB: the wrapper trims the log while the job writes it.
        code = "import time; [print('%05d ' % i + 'x' * 2000, flush=True) or time.sleep(0.1) for i in range(30)]"
        a = self.submit(spec("%s -c %s" % (q(PY), q(code)), log_max="0.005"))
        self.assertEqual(self.wait_ended(a), "done")
        log = self.jobfile(a, "log")
        self.assertIn("over log_max 0.005 MB", log)
        self.assertLess(len(log), 30000)
        self.assertIn("00029 ", self.jobfile(a, "log.1") + log)  # the last line: in the copy or after the cut


class TestApplog(JmTestCase):
    daemon = False

    def test_applog(self):
        self.start_daemon({"MY_API_TOKEN": "s3cr3t-value"})
        show = "%s %s _sim --secs 0 --print-env JM_ID --print-env JM_LINES --print-env MY_API_TOKEN" % (q(PY), q(JM))
        self.write("c.jm", "applog = %s\nstart = %s\n" % (show, sim(0.1)))
        self.write("plain.jm", "start = %s\n" % sim(0.1))
        path = self.write("g.jm", "applog = %s\nenv_pass = MY_API_TOKEN\nchildren = c.jm\nchildren = plain.jm\n" % show)
        p, c, plain = self.jm_ok("submit", path).split()
        self.assertEqual(self.wait_ended(p), "done")
        out = self.jm_ok("applog", p)
        self.assertIn("env JM_ID=%s" % p, out)
        self.assertIn("env MY_API_TOKEN=<unset>", out)  # env_pass is for the job, never for its applog
        self.assertNotIn("==> ", out)
        out = self.jm_ok("applog", p, "--children", "-n", "2")
        self.assertEqual(out.splitlines(), ["==> %s <==" % p, "env MY_API_TOKEN=<unset>", "sim: finished, exit 0",
                                            "==> %s <==" % c, "env MY_API_TOKEN=<unset>", "sim: finished, exit 0"])
        self.assertIn("env JM_LINES=5", self.jm_ok("applog", c, "-n", "5"))
        # -f on an ended job: a command that is slow to print still gets to, before jm ends it.
        slow = self.submit(spec(sim(0.1), applog="%s %s _sim --secs 0.5" % (q(PY), q(JM))))
        self.wait_ended(slow)
        self.assertIn("sim: finished", self.jm_ok("applog", slow, "-f"))
        rc, _, err = self.jm("applog", plain)
        self.assertEqual(rc, 1)
        self.assertIn("no `applog`", err)
        bad = self.submit(spec(sim(0.1), applog="%s %s _sim --secs 0 --exit 3" % (q(PY), q(JM))))
        self.wait_ended(bad)
        rc, _, err = self.jm("applog", bad)
        self.assertEqual(rc, 1)
        self.assertIn("exited 3", err)

    def test_follow_ends_with_the_job(self):
        # An applog that never ends by itself (think `tail -f`): `-f` ends it once the job has ended.
        self.start_daemon()
        a = self.submit(spec(sim(0.5), applog="%s %s _sim --secs 120" % (q(PY), q(JM))))
        self.wait_state(a, "running")
        t0 = time.time()
        rc, _, err = self.jm("applog", a, "-f", timeout=60)
        self.assertEqual(rc, 0, err)
        self.assertLess(time.time() - t0, 30)
        self.assertEqual(self.state(a), "done")


class TestReport(JmTestCase):
    """RDD_015: `jm report [ID] [-n N]` runs the spec's `report` command, for one job or every queued one."""
    daemon = False

    def test_report(self):
        self.env["MY_API_TOKEN"] = "s3cr3t-value"
        show = "%s %s _sim --secs 0 --print-env JM_ID --print-env JM_LINES --print-env MY_API_TOKEN" % (q(PY), q(JM))
        a = self.submit(spec(sim(0.1), report=show, env_pass="MY_API_TOKEN"), "--hold")
        plain = self.submit(spec(sim(0.1)), "--hold")
        b = self.submit(spec(sim(0.1), report=show), "--hold")
        out = self.jm_ok("report", a, "-n", "7")
        self.assertIn("env JM_ID=%s" % a, out)
        self.assertIn("env JM_LINES=7", out)
        self.assertIn("env MY_API_TOKEN=<unset>", out)  # like applog: never a secret
        self.assertNotIn("==> ", out)
        self.assertIn("report: ", self.jm_ok("status", a))
        out = self.jm_ok("report")  # every queued job with a report, in queue order
        self.assertEqual([x for x in out.splitlines() if x.startswith("==> ")], ["==> %s <==" % a, "==> %s <==" % b])
        self.assertNotIn(plain, out)
        rc, _, err = self.jm("report", plain)
        self.assertEqual(rc, 1)
        self.assertIn("no `report`", err)
        bad = self.submit(spec(sim(0.1), report="%s %s _sim --secs 0 --exit 3" % (q(PY), q(JM))), "--hold")
        rc, _, err = self.jm("report", bad)
        self.assertEqual(rc, 1)
        self.assertIn("report of %s exited 3" % bad, err)


class TestSecretsRun(JmTestCase):
    daemon = False

    def test_env_pass_and_filtering(self):
        self.start_daemon({"MY_API_TOKEN": "s3cr3t-value", "OTHER_SECRET": "hidden", "PLAIN": "visible"})
        out = os.path.join(self.work, "env.txt")
        a = self.submit(spec(sim(0.1, print_env=["MY_API_TOKEN", "OTHER_SECRET", "PLAIN"], out=out),
                             env_pass="MY_API_TOKEN"))
        self.assertEqual(self.wait_ended(a), "done")
        text = jm.read_text(out)
        self.assertIn("MY_API_TOKEN=s3cr3t-value", text)
        self.assertIn("OTHER_SECRET=<unset>", text)
        self.assertIn("PLAIN=visible", text)
        st = self.jm_ok("status", a)
        self.assertIn("env_pass MY_API_TOKEN", st)
        self.assertNotIn("s3cr3t", st)
        b = self.submit(spec(sim(0.1), env_pass="NOT_SET_ANYWHERE_TOKEN"))
        self.assertEqual(self.wait_ended(b), "failed")
        self.assertIn("env_pass NOT_SET_ANYWHERE_TOKEN", self.reason(b))

    @unittest.skipIf(IS_WIN, "file modes are not checked on Windows")
    def test_env_file(self):
        self.start_daemon()
        path = self.write("s.env", "# comment\nexport DB_PASSWORD='pw 1'\n", 0o600)
        out = os.path.join(self.work, "env.txt")
        a = self.submit(spec(sim(0.1, print_env=["DB_PASSWORD"], out=out), env_file=path))
        self.assertEqual(self.wait_ended(a), "done")
        self.assertIn("DB_PASSWORD=pw 1", jm.read_text(out))
        os.chmod(path, 0o644)
        self.jm_ok("requeue", a)
        self.until(lambda: len(self.runs(a)) == 2 and self.state(a) == "failed", "second run refused")
        self.assertIn("chmod 600", self.reason(a))

    def test_log_masking(self):
        self.start_daemon()
        tok = "github_pat_11ABCDEFG0123456789_abcdefghijklmnop"
        cmd = "%s -c %s" % (q(PY), q("print('pushing with ' + 'github_pat_' + '%s')" % tok[len("github_pat_"):]))
        a = self.submit(spec(cmd))
        self.assertEqual(self.wait_ended(a), "done")
        self.assertIn(tok, self.jobfile(a, "log"))  # the file on disk is as the job wrote it
        shown = self.jm_ok("log", a)
        self.assertIn("pushing with github_pat_***", shown)
        self.assertNotIn(tok, shown)
        self.assertNotIn(tok, self.jm_ok("status", a))


class TestMonitor(JmTestCase):
    """`monitor` (RDD_023): commands beside a job's start / resume, stopped when it ends."""
    daemon = False

    def mon(self, name, secs=30, exit=0):
        out = os.path.join(self.work, name)
        cmd = "%s %s _sim --secs %s --exit %d --print-env JM_ID --print-env JM_MONITOR --out %s" % (
            q(PY), q(JM), secs, exit, q(out))
        return cmd, out

    def test_config_and_spec_monitors(self):
        cfg_cmd, cfg_out = self.mon("cfg.txt")
        own_cmd, own_out = self.mon("own.txt")
        self.jm_ok("config", "monitor=" + cfg_cmd)
        self.start_daemon()
        a = self.submit(spec(sim(1), monitor=own_cmd))
        t0 = time.time()
        self.assertEqual(self.wait_ended(a), "done")
        self.assertLess(time.time() - t0, 20)  # the 30 s monitors did not hold the job up
        self.assertIn("env JM_ID=%s" % a, jm.read_text(cfg_out))
        self.assertIn("env JM_MONITOR=1", jm.read_text(cfg_out))
        self.assertIn("env JM_MONITOR=2", jm.read_text(own_out))
        log = self.jobfile(a, "log")
        self.assertIn("monitor 1 stopped", log)
        self.assertIn("monitor 2 stopped", log)
        self.assertEqual(log.count("sim: finished"), 1)  # only the job's own sim ran to its end
        status = self.jm_ok("status", a)
        self.assertIn("monitor: " + cfg_cmd, status)
        self.assertIn("monitor: " + own_cmd, status)

    def test_opt_out_and_not_for_skipped_runs(self):
        cfg_cmd, cfg_out = self.mon("cfg.txt")
        self.jm_ok("config", "monitor=" + cfg_cmd)
        self.start_daemon()
        a = self.submit(spec(sim(0.5), config_monitor="no"))
        self.assertEqual(self.wait_ended(a), "done")
        self.assertNotIn("monitor", self.jobfile(a, "log"))
        self.assertNotIn("monitor:", self.jm_ok("status", a))
        dc = "%s %s _sim --secs 0 --exit 0" % (q(PY), q(JM))
        b = self.submit(spec(sim(5), done_check=dc))
        self.assertEqual(self.wait_ended(b), "done")
        c = self.submit(spec(sim(5), pre="%s %s _sim --secs 0 --exit 7" % (q(PY), q(JM))))
        self.assertEqual(self.wait_ended(c), "failed")
        self.assertFalse(os.path.exists(cfg_out))  # neither a done_check pass nor a failed pre starts one

    def test_monitor_ending_by_itself(self):
        cmd, _ = self.mon("m.txt", secs=0.1, exit=3)
        self.start_daemon()
        a = self.submit(spec(sim(2), monitor=cmd))
        self.assertEqual(self.wait_ended(a), "done")  # a monitor's exit does not change the job's
        self.assertIn("monitor 1 had ended by itself, exit 3", self.jobfile(a, "log"))

    @unittest.skipIf(IS_WIN, "the monitor command uses sh variables")
    def test_monitor_stops_the_job_and_runs_again_on_requeue(self):
        mark = os.path.join(self.work, "runs.txt")
        cmd = "echo run >> %s; sleep 1; %s %s stop $JM_ID; sleep 30" % (q(mark), q(PY), q(JM))
        self.start_daemon()
        a = self.submit(spec(sim(30), monitor=cmd))
        self.assertEqual(self.wait_ended(a), "stopped")
        self.assertIn("monitor 1 stopped", self.jobfile(a, "log"))
        self.jm_ok("requeue", a)
        self.until(lambda: jm.read_text(mark).count("run") == 2, "monitor started again with the new run")
        self.assertEqual(self.wait_ended(a), "stopped")

    def test_secret_in_monitor_refused(self):
        self.start_daemon()
        tok = "github_pat_" + "11ABCDEFG0123456789_abcdefghijklmnop"
        path = self.write("s.jm", spec(sim(0.1), monitor="curl -H 'x: %s' example.org" % tok))
        rc, _, err = self.jm("submit", path)
        self.assertNotEqual(rc, 0)
        self.assertIn("monitor holds a secret-looking value", err)


if __name__ == "__main__":
    unittest.main()
