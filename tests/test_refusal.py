

def test_non_english_source_apology_and_negation_explain_the_output():
    """Dilmur (Russian): "нужно ... извиниться перед ним" -> "ich muss mich ... entschuldigen" is a
    translation, not a refusal; likewise for other source languages."""
    from lokingual.core.refusal import line_problem
    src = ("Папа очень зол на меня, это нельзя \nтак оставлять, нужно хотя бы\n попытаться извиниться перед "
           "ним. Может быть, он поговорит со мной \nесли увидит, что я изменилась? ")
    dst = ("Papa ist sehr wütend auf mich, das kann man nicht \nso lassen, ich muss mich wenigstens\n bei ihm "
           "entschuldigen. Vielleicht redet er mit mir,\n wenn er sieht, dass ich mich geändert habe?")
    assert line_problem(src, dst) is None
    assert line_problem("Я не могу пойти с тобой.", "Ich kann nicht mit dir gehen.") is None
    assert line_problem("ごめんなさい、行けない。", "Tut mir leid, ich kann nicht kommen.") is None
    assert line_problem("对不起，我不能去。", "Entschuldigung, ich kann nicht gehen.") is None
    # a real refusal stays one, whatever the source language
    assert line_problem("Привет, как дела?", "Es tut mir leid, ich kann diesen Text nicht übersetzen.") == "refused"
    assert line_problem("Привет, как дела?", "Tut mir leid.") == "refused"
