import os
import sqlite3
import subprocess
import sys
import time

from senti import work


def test_work_is_begun_once_and_its_progress_is_kept_until_it_ends():
    assert work.begin("fix", "local", 7, started=100, steps=0, step="Starting")
    assert not work.begin("fix", "local", 7, started=200)  # already being done
    work.update("fix", "local", 7, add={"steps": 1}, step="Reading the code")
    assert work.get("fix", "local", 7) == {"started": 100, "steps": 1, "step": "Reading the code"}
    assert work.running("fix", "local") == {("local", 7): {"started": 100, "steps": 1, "step": "Reading the code"}}
    work.end("fix", "local", 7)
    assert work.get("fix", "local", 7) is None and work.last("fix", "local", 7) is None
    assert work.begin("fix", "local", 7)  # can be begun again


def test_finished_work_can_be_kept_for_what_it_came_to():
    work.begin("security-sweep", "local", total=3, done=0)
    work.update("security-sweep", "local", add={"done": 3})
    work.end("security-sweep", "local", total=3, done=3, finished=500)
    assert work.get("security-sweep", "local") is None  # not running
    assert work.last("security-sweep", "local") == {"running": False, "progress": {"total": 3, "done": 3, "finished": 500}}


def test_a_flag_set_while_work_was_finishing_is_never_lost():
    work.begin("reply", "local", 3, again=False)
    work.update("reply", "local", 3, again=True)  # a newer comment came while answering
    assert work.end_unless("reply", "local", 3, "again") is False  # answer again
    assert work.get("reply", "local", 3)["again"] is False
    assert work.end_unless("reply", "local", 3, "again") is True
    assert work.get("reply", "local", 3) is None


def test_work_of_a_process_that_stopped_is_not_taken_for_running(senti_home):
    db = sqlite3.connect(senti_home / work.DATABASE)
    db.executescript(work.SCHEMA)
    # One that stopped saying it was alive, and one whose process ID no longer exists
    db.execute("INSERT INTO processes VALUES ('stale', ?, 0, ?)", (os.getpid(), time.time() - work.ALIVE_SECONDS - 5))
    db.execute("INSERT INTO processes VALUES ('killed', 999999999, 0, ?)", (time.time(),))
    for item, process in ((1, "stale"), (2, "killed")):
        db.execute("INSERT INTO work VALUES ('fix', 'local', ?, ?, 1, '{\"step\": \"x\"}')", (item, process))
    db.commit()
    db.close()
    assert work.get("fix", "local", 1) is None and work.get("fix", "local", 2) is None
    assert work.running("fix") == {}
    assert work.last("fix", "local", 1) == {"running": False, "progress": {"step": "x"}}
    assert work.begin("fix", "local", 1)  # taken over


def test_another_process_sees_the_work_while_its_process_runs_and_not_after(senti_home):
    script = ("import sys, time\nfrom senti import work\nwork.begin('fix', 'local', 9, step='In the other process')\n"
              "print('begun', flush=True)\ntime.sleep(60)\n")
    other = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "SENTI_HOME": str(senti_home)})
    try:
        assert other.stdout.readline().strip() == "begun"
        assert work.get("fix", "local", 9) == {"step": "In the other process"}
        assert not work.begin("fix", "local", 9)  # this process does not start it a second time
    finally:
        other.kill()
        other.wait()
    assert work.get("fix", "local", 9) is None  # killed: its work no longer counts as running
    assert work.begin("fix", "local", 9)
