"""A file an fs/mark rule marks stays marked when it is renamed out of the rule's glob."""

from tests.test_vm_marks_calls import make_ops, read, tree  # noqa: F401


def test_a_renamed_file_keeps_its_rule_mark(tree, tmp_path) -> None:  # noqa: F811
    ops, marks = make_ops(tree, tmp_path, lambda rel: True)
    ops.rename("/customers/list.csv", "/notes.txt")
    read(ops, "/notes.txt")
    assert marks.run_marked


def test_a_renamed_folder_keeps_its_files_rule_marks(tree, tmp_path) -> None:  # noqa: F811
    ops, marks = make_ops(tree, tmp_path, lambda rel: True)
    ops.rename("/customers", "/c2")
    read(ops, "/c2/list.csv")
    assert marks.run_marked
