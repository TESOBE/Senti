import subprocess

from senti import code_lines
from test_history import git


def test_the_places_a_finding_names_are_read_from_its_files_and_evidence():
    assert code_lines.places(["obp-api/src/A.scala:12", "SonarCloud: - obp-api/src/B.scala:3-5 on the main branch",
                              "obp-api/src/A.scala:12", "no place here: 12:30", "/abs/C.scala:1"]) == [
        ("obp-api/src/A.scala", 12, 12), ("obp-api/src/B.scala", 3, 5)]


def test_the_lines_around_each_place_are_read_at_the_commit_the_evidence_names(tmp_path):
    source = tmp_path / "repo"
    (source / "src").mkdir(parents=True)
    git(source, "init", "-q")
    (source / "src/A.scala").write_text("".join(f"line {n}\n" for n in range(1, 21)))
    git(source, "add", "-A")
    git(source, "commit", "-qm", "first")
    first = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    (source / "src/A.scala").write_text("changed\n")
    git(source, "commit", "-qam", "second")
    shown = code_lines.lines_of(str(source), {"evidence": f"Read at {first[:9]}: src/A.scala:10", "files": ["src/A.scala:10"]})
    assert shown["commit"] == first[:12]
    [place] = shown["places"]
    assert (place["path"], place["line"], place["start"]) == ("src/A.scala", 10, 6)
    assert [n for n, _ in place["lines"]] == list(range(6, 15)) and place["lines"][4] == [10, "line 10"]
    # No commit in the evidence: the checkout's HEAD, where line 10 is gone
    assert code_lines.lines_of(str(source), {"evidence": "", "files": ["src/A.scala:10"]})["places"] == []
