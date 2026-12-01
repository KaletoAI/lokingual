def test_fixture_workspace(workspace, fake_llm):
    rows = {r.name: r for r in workspace.status()}
    assert set(rows) == {"Alpha Mod", "Beta Mod"} and rows["Alpha Mod"].todo == 4
    st = workspace.translate(["fake-model"], packages=["Alpha Mod"], log=lambda *_: None)
    assert st.ok == 4 and fake_llm == ["fake-model"]
    assert "/tmp" in workspace.dir or "pytest" in workspace.dir
