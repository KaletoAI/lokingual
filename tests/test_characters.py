"""Characters: speakers of the dialogue, gender suggestions, the speaker line of a batch."""
from lokingual.core import characters as ch
from lokingual.core import glossary as g
from lokingual.core.translator import SPEAKER_HEAD, batch_payload, make_batches, unit_speakers
from lokingual.core.units import TextUnit


def U(src, speaker=None, nw=None, key=None):
    extra = {}
    if speaker:
        extra["speaker"] = speaker
    if nw:
        extra["name_window"] = {"name": nw}
    return TextUnit("dialogue", "say", key or src, src, extra=extra)


UNITS = [U("I am tired.", "Mia"), U("Me too.", "Kai"), U("Mia, she is my sister.", "Kai"),
         U("Hello.", "Mia", key="h1"), U("Hello.", "Kai", key="h2"), U("Look!", nw="Ann"),
         U("Narration without speaker.")]


def test_speaker_counts_and_unit_speakers():
    assert ch.speaker_counts(UNITS) == [("Kai", 3), ("Mia", 2), ("Ann", 1)]
    sp = unit_speakers(UNITS)
    assert sp["I am tired."] == "Mia" and sp["Look!"] == "Ann"
    assert "Hello." not in sp                         # said by two characters: no single speaker


def test_evidence():
    ev = ch.evidence(["Mia", "Kai"], UNITS)
    assert "says: I am tired." in ev["Mia"] and "about: Mia, she is my sister." in ev["Mia"]
    assert all(not line.startswith("about: Mia") for line in ev["Kai"])
    assert len(ev["Mia"]) <= ch.EVIDENCE_LINES


def test_parse_and_suggest():
    assert ch.parse_answer("Mia\tf\tcalled sister\nKai | m | he\nAnn\t?\tunclear\nBob\tm\tx", ["Mia", "Kai", "Ann"]) \
        == {"Mia": ("f", "called sister"), "Kai": ("m", "he")}
    asked = []

    def chat(system, user):
        asked.append(user)
        return "mia\tF\tsister"
    got = ch.suggest(chat, ["Mia"], UNITS)
    assert got == {"Mia": ("f", "sister")} and asked[0].startswith("## Mia")


def test_speaker_line_only_for_characters_with_gender():
    gl = g.Glossary([g.Term("Mia", gender="f"), g.Term("Kai", "Kay")])
    b = make_batches(["I am tired.", "Me too.", "Narration without speaker."], 4000)[0]
    p = batch_payload(b, None, None, glossary=gl, speakers=unit_speakers(UNITS))
    line = next(x for x in p.splitlines() if x.startswith(SPEAKER_HEAD))
    i = next(i for i, s, _, _ in b.items if s == "I am tired.")
    assert line == f"{SPEAKER_HEAD}ID {i}: Mia (female)"
    assert batch_payload(b, None, None, glossary=gl).count(SPEAKER_HEAD) == 0
    assert gl.character("mia") is not None and gl.character("Kai") is None


def test_line_also_said_without_known_speaker_has_none():
    units = [U("Yes.", "Mia", key="a"), U("Yes.", key="b"), U("Sure.", "Mia")]
    assert unit_speakers(units) == {"Sure.": "Mia"}


def test_speaker_codes_and_strict_gender_words():
    assert ch.speaker_of(U("x", r"\C[2]Mia\C[0]")) == "Mia" and ch.speaker_of(U("x", r"\N[1]")) == ""
    assert ch.parse_answer("Mia\tN/A\nKai\tnone\nAnn\tfemale", ["Mia", "Kai", "Ann"]) == {"Ann": ("f", "")}
