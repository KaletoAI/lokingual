"""A batch of texts sharing their placeholders ({0}, {NAME}) where a few answers fail for their
own reasons (a stray "{" at the start, a dropped {1}) must not be taken for a shifted batch: the good lines
stay translated (real Nudity Matters More batch, 2026-12-04)."""
from lokingual.core.memory import FAILED, TRANSLATED, TranslationMemory
from lokingual.core.translator import REASON_SHIFTED, apply_response, check_line, make_batches

PAIRS = [
    ('Saw {NAME} covering {OTHER_objective}self while asleep.',
     '{Sah {NAME} dabei, {OTHER_objective} im Schlaf zu bedecken.'),
    ('Saw {NAME} trying to cover {OTHER_objective}self but unable to do so properly.',
     '{Sah {NAME} versuchen, {OTHER_objective} zu bedecken, aber erfolglos.'),
    ('Saw {NAME} covering {OTHER_objective}self while not allowed to do so.',
     '{Sah {NAME} dabei, {OTHER_objective} zu bedecken, obwohl nicht erlaubt.'),
    ('Saw {NAME} covering {OTHER_objective}self while unconscious.',
     '{Sah {NAME} dabei, {OTHER_objective} bewusstlos zu bedecken.'),
    ("Saw {NAME}'s breasts while {OTHER_pronoun} was getting medical treatment.",
     '{Sah {NAME}s Brüste, während {OTHER_pronoun} medizinisch behandelt wurde.'),
    ("Saw {NAME}'s genitals while {OTHER_pronoun} was getting medical treatment.",
     '{Sah {NAME}s Genitalien, während {OTHER_pronoun} medizinisch behandelt wurde.'),
    ("Saw {NAME}'s breasts while giving {OTHER_objective} medical treatment.",
     '{Sah {NAME}s Brüste während einer medizinischen Behandlung von {OTHER_objective}.'),
    ('Saw {NAME} naked while giving {OTHER_objective} medical treatment.',
     '{Sah {NAME} nackt während einer medizinischen Behandlung von {OTHER_objective}.'),
    ("Saw {NAME}'s genitals while giving {OTHER_objective} medical treatment.",
     '{Sah {NAME}s Genitalien während einer medizinischen Behandlung von {OTHER_objective}.'),
    ('Saw {NAME} naked while {OTHER_pronoun} was getting surgery.',
     '{Sah {NAME} nackt, während {OTHER_pronoun} operiert wurde.'),
    ('Saw {NAME} naked while {OTHER_pronoun} was in a biosculpter pod.',
     '{Sah {NAME} nackt, während {OTHER_pronoun} in einer Biokultivierungskapsel war.'),
    ('Saw {NAME} naked while {OTHER_pronoun} was getting medical treatment.',
     '{Sah {NAME} nackt, während {OTHER_pronoun} medizinisch behandelt wurde.'),
    ('Saw {NAME} raping {PARTNER}.',
     '{Sah {NAME}, wie {PARTNER} vergewaltigt wurde.'),
    ('{0} suddenly took off all {1} clothes.',
     '{0} zog plötzlich alle {1} Kleidung aus.'),
    ("{0} saw a woman's genitals for the first time.",
     '{0} sah zum ersten Mal die Genitalien einer Frau.'),
    ('{0}, slurring {1} words, decided to go topless.',
     '{0} beschloss, lallend, oben ohne zu gehen.'),
    ('{0} felt the vibes and took off {1} top.',
     '{0} spürte die Stimmung und zog {1} Oberteil aus.'),
    ('{0} saw {1} cover {2} nudity for the first time.',
     '{0} sah {1} zum ersten Mal {2} Nacktheit bedecken.'),
    ('{0} was seen naked for the first time.',
     '{0} wurde zum ersten Mal nackt gesehen.'),
    ('{0} is suddenly embarrassed to be naked.',
     '{0} ist plötzlich peinlich berührt, nackt zu sein.'),
    ('{0} suddenly took off all {1} shirt.',
     '{0} zog plötzlich {1} ganzes Hemd aus.'),
    ('{0} saw someone cover {1} nudity for the first time.',
     '{0} sah jemanden zum ersten Mal {1} Nacktheit bedecken.'),
    ('{0} stopped caring about being {1} naked.',
     '{0} hörte auf, sich darum zu kümmern, nackt zu sein.'),
    ('{0} saw {1} cover {2} nudity again.',
     '{0} sah {1} erneut {2} Nacktheit bedecken.'),
    ('{0} was noticed covering {1} nudity for the first time.',
     '{0} wurde zum ersten Mal beim Bedecken von {1} Nacktheit bemerkt.'),
    ('{0} just realized {1} is still naked.',
     '{0} bemerkte gerade, dass {1} noch nackt ist.'),
    ('{0}, heavily intoxicated, decided to undress.',
     '{0} beschloss, stark betrunken, sich auszuziehen.'),
    ("{0}'s breasts were seen for the first time.",
     '{0}s Brüste wurden zum ersten Mal gesehen.'),
    ('Cumpilation coverage: {0}',
     'Cumpilation-Abdeckung: {0}'),
    ('{0} got too messed up and took off all {1} clothes.',
     '{0} war zu betrunken und zog alle {1} Kleidung aus.'),
    ('{0} just realized {1} does not want to be naked.',
     '{0} bemerkte gerade, dass {1} nicht nackt sein will.'),
    ("{0}'s genitals were seen for the first time.",
     '{0}s Genitalien wurden zum ersten Mal gesehen.'),
    ('{0} saw breasts for the first time.',
     '{0} sah zum ersten Mal Brüste.'),
    ('I truly appreciate the openness that {PAWN_nameShort} displays with {PAWN_possessive} small breasts, and I want to share my own nakedness with the world, without fear or shame.',
     'Ich schätze die Offenheit sehr, die {PAWN_nameShort} mit {PAWN_possessive} kleinen Brüsten zeigt, und ich möchte meine eigene Nacktheit mit der Welt teilen, ohne Angst oder Scham.'),
    ('The openness of {PAWN_nameShort} with {PAWN_possessive} small breasts is making me ache, a longing to experience their softness against my own body, intimately.',
     'Die Offenheit von {PAWN_nameShort} mit {PAWN_possessive} kleinen Brüsten lässt mich schmachten, eine Sehnsucht, ihre Weichheit an meinem eigenen Körper zu spüren, intim.'),
    ('I feel a powerful sexual pull towards {PAWN_nameShort} seeing {PAWN_possessive} tiny exposed breasts, an irresistible force that compels me closer.',
     'Ich fühle eine starke sexuelle Anziehung zu {PAWN_nameShort}, wenn ich {PAWN_possessive} winzige entblößte Brüste sehe, eine unwiderstehliche Kraft, die mich näher zieht.'),
    ("I'm burning with desire from {PAWN_nameShortPossessive} willingness to reveal {PAWN_possessive} tiny, beautiful breasts, their unblemished skin radiating raw sensuality.",
     'Ich brenne vor Verlangen wegen {PAWN_nameShortPossessive} Bereitschaft, {PAWN_namePossessive} winzige, schöne Brüste zu zeigen, deren makellose Haut pure Sinnlichkeit ausstrahlt.'),
    ('The way {PAWN_nameShort} lets {PAWN_possessive} tiny breasts be seen is making me incredibly horny, their subtle movements intoxicating my senses.',
     'Die Art, wie {PAWN_nameShort} {PAWN_possessive} winzige Brüste sehen lässt, macht mich unglaublich geil, ihre zarten Bewegungen berauschen meine Sinne.'),
    ('I truly appreciate the raw sensuality {PAWN_nameShort} displays with {PAWN_possessive} small breasts, their unadorned beauty pushing me to my limit.',
     'Ich schätze die pure Sinnlichkeit sehr, die {PAWN_nameShort} mit {PAWN_possessive} kleinen Brüsten zeigt, ihre schmucklose Schönheit treibt mich an meine Grenze.'),
    ('The openness of {PAWN_nameShort} with {PAWN_possessive} small breasts is making me want to cum right here, right now, unable to hold back, erupting with pleasure.',
     'Die Offenheit von {PAWN_nameShort} mit {PAWN_possessive} kleinen Brüsten lässt mich genau hier, genau jetzt kommen wollen, unfähig mich zu halten, vor Lust explodierend.'),
    ('I feel a powerful sexual pull towards {PAWN_nameShort} seeing {PAWN_possessive} tiny exposed breasts, my cock is twitching, demanding attention and release.',
     'Ich fühle eine starke sexuelle Anziehung zu {PAWN_nameShort}, wenn ich {PAWN_possessive} winzige entblößte Brüste sehe, mein Schwanz zuckt, verlangt Aufmerksamkeit und Erlösung.'),
    ("I'm burning with desire from {PAWN_nameShortPossessive} willingness to reveal {PAWN_possessive} tiny, beautiful breasts; I can feel myself getting wet with anticipation, almost exploding.",
     'Ich brenne vor Verlangen wegen {PAWN_nameShortPossessive} Bereitschaft, {PAWN_namePossessive} winzige, schöne Brüste zu zeigen; ich spüre, wie ich feucht werde vor Erwartung, fast explodierend.'),
    ('The way {PAWN_nameShort} lets {PAWN_possessive} tiny breasts be seen is making me incredibly horny, I might just cum, unable to control myself, overflowing with desire.',
     'Die Art, wie {PAWN_nameShort} {PAWN_possessive} winzige Brüste sehen lässt, macht mich unglaublich geil, ich könnte einfach kommen, unfähig mich zu beherrschen, überfließend vor Verlangen.'),
    ("I truly appreciate the raw sensuality {PAWN_nameShort} displays with {PAWN_possessive} small breasts; it's pushing me to my limit, to the edge of ecstasy.",
     'Ich schätze die pure Sinnlichkeit sehr, die {PAWN_nameShort} mit {PAWN_possessive} kleinen Brüsten zeigt; sie treibt mich an meine Grenze, an den Rand der Ekstase.'),
    ('using a hot tub',
     'nutzt einen Whirlpool'),
    ('in a sexual activity',
     'bei einer sexuellen Handlung'),
    ('masturbating',
     'masturbiert'),
    ('Nudity Matters More',
     'Nacktheit zählt mehr'),
    ('Pawn tab',
     'Sklaven-Tab'),
    ('Style: Vanilla (NMM + Opinions)',
     'Stil: Vanilla (NMM + Meinungen)'),
    ('{0} — naturally covered ({1})',
     '{0} — von Natur aus bedeckt ({1})'),
    ("This pawn's body is naturally covered ({0}), so it doesn't count as naked",
     'Der Körper dieses Sklaven ist von Natur aus bedeckt ({0}), zählt also nicht als nackt'),
    ('naturally covered ({0})',
     'von Natur aus bedeckt ({0})'),
    ('Style: Enhanced (in development)',
     'Stil: Erweitert (in Entwicklung)'),
    ('using a sauna',
     'nutzt eine Sauna'),
]


def test_shared_placeholders_not_shifted(tmp_path):
    srcs = [s for s, _ in PAIRS]
    out = dict(PAIRS)
    batch = make_batches(srcs, 100000)[0]
    answer = "\n".join(f"{i}\t{out[s]}" for i, s, _, _ in batch.items)
    mem = TranslationMemory(str(tmp_path / "m.json"), "de")
    ok, ref, bad = apply_response(batch, answer, mem, "m")
    good = [s for s in srcs if check_line(s, out[s]) is None]
    assert len(good) >= 35 and ok == len(good) and bad == len(srcs) - len(good)
    for s in srcs:
        e = mem.get(s)
        assert e["status"] == (TRANSLATED if s in good else FAILED)
        assert e.get("fail_reason") != REASON_SHIFTED


def test_stray_brace_fails():
    from lokingual.core.translator import check_line_reason
    src = "Saw {NAME} covering {OTHER_objective}self while asleep."
    assert check_line_reason(src, "{Sah {NAME} dabei, {OTHER_objective} im Schlaf zu bedecken.") == \
        ("failed", "unpaired { in the translation")
    assert check_line_reason("[PAWN_nameDef] ate.", "[PAWN_nameDef] aß.]")[1] == "unpaired ] in the translation"
    assert check_line_reason(src, "Sah {NAME} dabei, {OTHER_objective} im Schlaf zu bedecken.") == (None, "")
    assert check_line_reason("Smile :-{ here", "Lächeln :-{ hier") == (None, "")   # source itself unpaired
