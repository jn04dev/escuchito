"""The forms a line and a typed word come in (lane L28, fix round 3, ruling R28-F3).

A line may be stored composed (NFC) or decomposed (NFD), and a word typed either way. The
index holds every line composed and the search reads each word composed, accents the index
folds dropped, so the two meet whatever form each came in. Every text here is synthetic.
"""
import unicodedata

from escuchito_core.library import index, phrases

from tests.test_library_polish_read import TODAY, SearchCase


def nfc(text):
    return unicodedata.normalize("NFC", text)


def nfd(text):
    return unicodedata.normalize("NFD", text)


# (word, a line holding it, a line holding only another word that differs by a mark the
# index does not fold): Russian, Ukrainian, Greek tonos, Japanese voicing, split by 、 and 。
WORDS = [("всё", "всё хорошо", "все пришли"), ("мой", "это мой дом", "это мои книги"),
         ("твой", "твой друг", "твои друзья"), ("її", "її книги", "ці книги іі"),
         ("ή", "ναι ή όχι", "η μητέρα μου"), ("πού", "πού είσαι", "αυτό που θέλω"),
         ("かぎ", "かぎ、ない", "かき、たべた"), ("が", "そう が。", "そう か。"), ("が", "そう が、はい", "そう か、はい")]
# Marks of U+0300 to U+036F that no Latin letter takes and the index does not fold: a sample
# of re-gate 2's 84.
UNFOLDED = "\u0305\u030d\u0310\u0313\u031a\u0334\u0342\u0350\u0363\u036f"


class WordFormCase(SearchCase):
    def lines(self, *texts):
        return [self.recording(f"2026-11-17T{10 + n:02d}:00:00-07:00", text) for n, text in enumerate(texts)]

    def assertFinds(self, typed, wanted, unwanted=()):
        got = set(self.found(self.search(typed)))
        self.assertEqual((set(wanted) - got, set(unwanted) & got), (set(), set()), f"typed {ascii(typed)}")


class AccentFoldingTests(WordFormCase):
    """Re-gate 2, RG2-C: a typed accent the index folds or splits off still finds the plain line."""

    def test_a_mark_no_letter_takes_typed_inside_a_word_finds_the_plain_word(self):
        for mark in UNFOLDED:
            with self.subTest(mark=f"U+{ord(mark):04X}"):
                self.setUp()
                self.assertFinds(f"a{mark}b", self.lines("x ab y"))

    def test_an_accented_latin_word_typed_in_either_form_finds_the_plain_line(self):
        for typed, plain in [("canción", "una cancion"), ("café", "un cafe solo"), ("brą\u0301sta", "brasta"),
                             ('"pequeño café"', "pequeno cafe")]:
            for form in (nfc, nfd):
                with self.subTest(typed=typed, form=form.__name__):
                    self.setUp()
                    self.assertFinds(form(typed), self.lines(plain))


class OtherWordTests(WordFormCase):
    """Re-gate 2, RG2-O: a word finds its own line, in either stored form, and never a line
    holding only another word that differs from it by a mark the index keeps."""

    def check(self, typed_forms):
        for word, own, other in WORDS:
            for typed in typed_forms(word):
                with self.subTest(word=word, typed=ascii(typed)):
                    self.setUp()
                    *found, not_found = self.lines(nfc(own), nfd(own), nfc(other))
                    self.assertFinds(typed, found, [not_found])

    def test_a_word_quoted_in_either_form_or_bare_and_composed(self):
        self.check(lambda word: (nfc(word), f'"{nfc(word)}"', f'"{nfd(word)}"'))

    def test_a_bare_word_typed_decomposed_ending_in_a_mark(self):
        """Deferred row 4: the edge trimming dropped the last mark ("мой" read "мои")."""
        self.check(lambda word: (nfd(word), nfd(word) + ","))


    def test_a_phrase_with_a_kept_mark_stored_and_typed_in_either_form(self):
        """ADV1 kept for Cyrillic "й" and Greek tonos, as fix round 2's test keeps it for kana and Latin."""
        for text in ("мой дом", "ναι ή όχι"):
            for typed in (f'"{nfc(text)}"', f'"{nfd(text)}"', nfc(text), nfd(text)):
                with self.subTest(text=text, typed=ascii(typed)):
                    self.setUp()
                    self.assertFinds(typed, self.lines(f"x {nfc(text)} y", f"x {nfd(text)} y"))


class OwnTextTests(WordFormCase):
    """Ruling R28-F3b, part 5: a word holding a mark still apart after NFC (no letter takes
    it) finds a line holding that text, or a longer word it begins. The index splits a word
    at U+0305 and keeps U+1AB0 inside one; "й" (with a breve) composes, so the two typed
    forms differ."""

    def test_a_word_holding_a_mark_no_letter_takes_finds_its_own_text(self):
        for word in ("a\u0305b", "a\u1ab0b", "\u0439\u0305\u043a", "\u0439\u1ab0\u043a"):
            for form in (nfc, nfd):
                with self.subTest(word=ascii(word), form=form.__name__):
                    self.setUp()
                    self.assertFinds(form(word), self.lines(nfc(f"x {word} y"), nfd(f"x {word}z y")))

    def test_a_double_quote_in_a_word_is_read_as_text(self):
        """``match`` takes any word: one holding '"' is a separator, never query syntax."""
        ident = self.recording("2026-11-17T10:00:00-07:00", "x a b y")
        index.index_some(self.conn, 50)
        for word in ('a"b', 'a\u1ab0"b'):
            with self.subTest(word=ascii(word)):
                self.assertEqual([hit.session_id for hit in index.match(self.conn, [word])], [ident])


class BareTokenTests(WordFormCase):
    def test_a_bare_word_typed_decomposed_keeps_its_place_in_the_typed_text(self):
        """Row 4's fix composes the word, never the chip's span: ``text[start:end]`` is still
        what was typed, so the front end cuts that chip out exactly."""
        for word in ("мой,", "(かぎ)", "ή"):
            with self.subTest(word=word):
                typed = f"x {nfd(word)} y"
                part = phrases.understand(typed, TODAY, []).parts[1]
                self.assertEqual((ascii(typed[part.start:part.end]), ascii(part.text), ascii(part.words)),
                                 (ascii(nfd(word)), ascii(nfd(word)), ascii(nfc(word.strip(",()")))))


class IndexedFormTests(SearchCase):
    def test_the_index_holds_a_line_stored_decomposed_composed(self):
        """Only the form changes: "\u2460" (a circled 1) and half-width kana, which NFKC would
        rewrite, are held as said, so a passage shows them."""
        text = "x がっこう мой ἀγορές canción \u2460 \uff76\uff9e y"
        ident = self.recording("2026-11-17T10:00:00-07:00", nfd(text))
        while index.index_some(self.conn, 50):
            pass
        self.assertEqual([ascii(line.text) for line in index.indexed_lines(self.conn, ident)], [ascii(nfc(text))])


class ReindexTests(WordFormCase):
    def test_a_store_indexed_before_lines_were_held_composed_is_indexed_again(self):
        """A store indexed before part 1 holds each line as written, under keys of the old form
        (``<digest>|<updated_at>``, or ``parts|<part id><status letter>`` while transcribing):
        every recording is indexed again, then found by its text in either typed form."""
        texts = ["x がっこう y", "x мой дом y", "x ἀγορές y"]
        idents = [self.recording(f"2026-11-17T1{n}:00:00-07:00", nfd(t)) for n, t in enumerate(texts[:2])]
        idents.append(self.session("2026-11-17T12:00:00-07:00", status="ended"))
        part = self.segment(idents[2], [(0.0, 4.0, nfd(texts[2]))], duration_s=60.0)
        for ident, text in zip(idents, texts):
            segment_id, sha, updated = self.conn.execute(
                "SELECT g.id, s.transcript_sha256, s.updated_at FROM sessions s JOIN segments g ON g.session_id = s.id "
                "WHERE s.id = ?", (ident,)).fetchone()
            old = f"parts|{part}t" if ident == idents[2] else f"{sha or ''}|{updated}"
            self.conn.execute("INSERT INTO lines_fts(rowid, text, session_id, segment_id, start_s, end_s) "
                              "VALUES (?, ?, ?, ?, 0.0, 4.0)", (index.first_rowid(ident), nfd(text), ident, segment_id))
            self.conn.execute("INSERT INTO meta(key, value) VALUES (?, ?)",
                              (f"{index.KEY_PREFIX}{ident}", f'{{"key": "{old}", "lines": 1}}'))
        self.assertEqual(index.pending(self.conn), 3)
        for ident, text in zip(idents, texts):
            for typed in (nfc(text.split()[1]), nfd(text.split()[1])):
                self.assertFinds(typed, [ident])   # ``search`` indexes first, as the worker does
        self.assertEqual(index.pending(self.conn), 0)
