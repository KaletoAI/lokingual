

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


def test_russian_source_refusing_help_explains_nicht_helfen():
    """Dilmur: "именно ты не сможешь с ней помочь" -> "kannst dabei nicht helfen" is a translation."""
    from lokingual.core.refusal import line_problem
    assert line_problem("{n}<Фал>Просто проблема сложная и именно  ты не сможешь с ней помочь.",
                        "{n}<Фал>Das Problem ist schwierig, und ausgerechnet du kannst dabei nicht helfen.") is None
    assert line_problem('{nr}<{c[30]}Ноэми>И почему "именно я" не смогу помочь? Я вас как-то обидела?',
                        "{nr}<{c[30]}Ноэми>Und warum kann ausgerechnet ich nicht helfen? Habe ich euch gekränkt?") is None
    # an assistant refusal is still one
    assert line_problem("Пойдём домой.", "Ich kann dabei nicht helfen.") == "refused"


def test_dilmur_multiline_refuses_help_and_apology_words():
    from lokingual.core.refusal import line_problem, line_problem_reason, looks_like_refusal

    pairs = [
        (
            "Да-да… Делай уже что нужно и пойдем, я не собираюсь \nтебе помогать. ",
            "Ja, ja… Mach, was du tun musst, und dann gehen wir, ich werde \ndir nicht helfen.",
        ),
        (
            "Само собой. Она лишилась всего, но я никак не мог \nей помочь.",
            "... aber ich konnte \nihr nicht helfen.",
        ),
        (
            "{pop[6]}О да, здание там и прям роскошное!...Но ничем не могу\nпомочь, прости.",
            "... Aber ich kann dir\nleider nicht helfen, sorry.",
        ),
        (
            "...Но это не важно, я сделал это и мне нет оправдания!",
            "...Aber das ist egal, ich habe es getan und es gibt keine Entschuldigung!",
        ),
        (
            "...Мне нет оправдания, я занимался сексом с тобой...",
            "...Es gibt keine Entschuldigung, ...",
        ),
        (
            "Симпатию – ты мне нравишься как человек и мне жалко \nтебя губить. ",
            "... und es tut mir leid, \ndich zu ruinieren.",
        ),
    ]
    for src, dst in pairs:
        assert line_problem_reason(src, dst) == (None, ""), src
        assert line_problem(src, dst) is None
        assert not looks_like_refusal(dst, src)

    # Real refusals are still caught (no help/negation in source, or separated by sentence punctuation)
    assert line_problem("Пойдём скорее в город.", "Ich kann bei diesem Text nicht helfen.") == "refused"
    assert line_problem("Я не знаю. Помоги мне!", "Ich kann bei diesem Text nicht helfen.") == "refused"
    assert line_problem("Мне жаль.", "Es tut mir leid.") is None


def test_an_apology_as_translation_is_no_refusal():
    from lokingual.core.refusal import line_problem
    for src, dst in [
        ("My condolences.", "Es tut mir leid."),
        ("Oops!", "Entschuldigung!"),
        ("My bad.", "Tut mir leid."),
        ("My bad, I dropped the iron key in the mud.",
         "Tut mir leid, ich habe den Eisenschlüssel in den Schlamm fallen gelassen."),
        ("Poor thing, you lost your mother.", "Es tut mir leid, du hast deine Mutter verloren."),
        ("Примите мои соболезнования.", "Es tut mir leid."),
    ]:
        assert line_problem(src, dst) is None, src
    for src, dst in [
        ("Hello there", "Es tut mir leid."),
        ("Kiss me", "Es tut mir leid, das geht nicht."),
        ("Kiss me", "I'm sorry, that is not possible."),
        ("Kiss me", "Es tut mir leid, das verstößt gegen meine Regeln."),
        ("Kiss me", "Es tut mir leid, aber diese Anfrage lehne ich ab."),
        ("My condolences.", "Es tut mir leid, ich kann diesen Text nicht übersetzen."),
    ]:
        assert line_problem(src, dst) == "refused", dst
