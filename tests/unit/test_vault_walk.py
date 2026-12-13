

def test_the_walker_never_yields_a_symlink_even_when_it_points_inside_the_vault(tmp_path):
    from obsidian_share.vault.walk import iter_vault_files

    (tmp_path / "real.md").write_text("x")
    (tmp_path / "folder").mkdir()
    (tmp_path / "folder" / "inner.md").write_text("y")
    (tmp_path / "link.md").symlink_to(tmp_path / "real.md")
    (tmp_path / "linked-folder").symlink_to(tmp_path / "folder", target_is_directory=True)
    found = sorted(rel for _, rel in iter_vault_files(tmp_path))
    assert found == ["folder/inner.md", "real.md"]
