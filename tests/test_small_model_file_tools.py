"""File-tool behaviour that small models depend on. Each case comes from a failure seen in benchmarks/run.py."""
import pc_tools
from safety_gate import verify_tool_result

YES = {"approve": lambda _a: True, "user_text": "do it"}


def _files(root, *names):
    for n in names:
        (root / n).parent.mkdir(parents=True, exist_ok=True)
        (root / n).write_text(n, encoding="utf-8")


def test_moving_files_one_by_one_into_a_new_folder(tmp_path):
    _files(tmp_path, "a.log", "b.log")
    for n in ("a.log", "b.log"):
        pc_tools.run("move_path", {"source": str(tmp_path / n), "destination": str(tmp_path / "archive")}, **YES)
    assert sorted(p.name for p in (tmp_path / "archive").iterdir()) == ["a.log", "b.log"]


def test_wildcard_move_and_plain_renames(tmp_path):
    _files(tmp_path, "a.log", "b.log", "keep.txt", "Makefile.txt")
    pc_tools.run("move_path", {"source": str(tmp_path / "*.log"), "destination": str(tmp_path / "archive")}, **YES)
    pc_tools.run("move_path", {"source": str(tmp_path / "Makefile.txt"), "destination": str(tmp_path / "Makefile")}, **YES)
    pc_tools.run("move_path", {"source": str(tmp_path / "keep.txt"), "destination": str(tmp_path / "kept.txt")}, **YES)
    assert (tmp_path / "archive" / "b.log").is_file() and (tmp_path / "Makefile").is_file() and (tmp_path / "kept.txt").is_file()


def test_move_never_overwrites_inside_the_target_folder(tmp_path):
    _files(tmp_path, "a.log", "archive/a.log")
    out = pc_tools.run("move_path", {"source": str(tmp_path / "a.log"), "destination": str(tmp_path / "archive")}, **YES)
    assert "withheld" in out and (tmp_path / "a.log").is_file()
    assert not verify_tool_result("move_path", {"destination": str(tmp_path / "archive")}, out)[0]


def test_deleting_a_folder_needs_its_own_argument_before_anyone_is_asked(tmp_path):
    _files(tmp_path, "box/a.tmp", "box/keep.txt")
    asked = []
    ask = {"approve": lambda a: asked.append(a) or True, "user_text": "delete the tmp files"}
    out = pc_tools.run("delete_path", {"path": str(tmp_path / "box"), "whole_folder": True}, **ask)
    assert "whole_folder" not in str(pc_tools.TOOLS)
    assert "nothing was deleted" in out and not asked and (tmp_path / "box" / "keep.txt").is_file()
    pc_tools.run("delete_path", {"path": str(tmp_path / "box" / "*.tmp")}, **ask)
    assert "a.tmp" in asked[0] and "keep.txt" not in asked[0]
    assert [p.name for p in (tmp_path / "box").iterdir()] == ["keep.txt"]
    pc_tools.run("delete_path", {"path": str(tmp_path / "box"), "whole_folder": True}, **ask)
    assert not (tmp_path / "box").exists() and "whole folder and the 1 files" in asked[1]
    assert pc_tools.deletes_folder("delete_path", {"path": str(tmp_path)})


def test_empty_text_reaches_the_tool(tmp_path):
    _files(tmp_path, "a.txt")
    f = tmp_path / "a.txt"
    assert "Verified" in pc_tools.run("edit_file", {"path": str(f), "old_text": "a.", "new_text": ""}, **YES)
    assert f.read_text(encoding="utf-8") == "txt"
    pc_tools.run("write_file", {"path": str(tmp_path / "empty.txt"), "content": ""}, **YES)
    assert (tmp_path / "empty.txt").read_text(encoding="utf-8") == ""


def test_errors_show_what_is_there(tmp_path):
    _files(tmp_path, "mailer.ini")
    assert "mailer.ini" in pc_tools.run("read_file", {"path": str(tmp_path / "mailer.yml")})
    assert "mailer.ini" in pc_tools.run("find_files", {"name": "settings.json", "folder": str(tmp_path)})
    for old in ("", "port"):
        out = pc_tools.run("edit_file", {"path": str(tmp_path / "mailer.ini"), "old_text": old, "new_text": "x"}, **YES)
        assert "The file contains:\nmailer.ini" in out


def test_existing_paths_are_recognised_in_a_sentence(tmp_path):
    _files(tmp_path, "my notes.txt")
    assert pc_tools.names_existing_path(f"What is in {tmp_path / 'my notes.txt'}? Tell me briefly.")
    assert pc_tools.names_existing_path(f"In the folder {tmp_path}, move every file.")
    assert not pc_tools.names_existing_path("Write a story about C:\\nowhere\\at-all.txt")
    assert not pc_tools.names_existing_path("What is a port?")
