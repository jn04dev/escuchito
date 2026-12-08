"""build/package_mac.py: a designated requirement is read as Apple's grammar reads it (RG1-1, RG2-1).

``requirement_problem`` reads the ``designated =>`` line ``codesign -d -r-`` prints and must
refuse one that allows a signer other than the recorded certificate. A quoted string can hold
``or``, ``!``, ``/*``, ``*/``, ``\\"`` and ``\\\\`` (``codesign`` prints a quote and a backslash
in a name escaped), and a comment can hold anything, a quote and a hash included: neither may
hide an operator or supply the certificate hash.

Oracle: a reference reader written here from Apple's requirement grammar (the lexer and the
expression rules of the Security framework's ``requirements.grammar``), independent of
``requirement_problem``. It parses the line, then tries every truth value of its clauses for a
signer whose certificate is not the recorded one: a certificate clause naming the recorded
hash is false for that signer, every other clause may be true or false. A line some such
assignment satisfies allows another signer and must be refused. A line none satisfies must be
accepted exactly when it is in P4's form: clauses joined by ``and`` alone, none negated, and
every certificate hash it names the recorded one. A raw line break (LF, CR, VT or FF), which
``codesign`` prints inside a name, the reader reads as unreadable, in a string or between
tokens, and the check must refuse the line: it reads a requirement as one line (RG2-1).

The sweep generates chains of two and three of the grammar's pieces from pinned seeds and a
fresh one (printed), with a line break in some names and between some pieces, keeps only
the lines Apple's ``csreq`` compiles (the dropped ones are counted), and checks each line and ``csreq``'s decompiled text of it, which is what
``codesign -d -r-`` prints.
"""
import itertools
import random
import shutil
import string
import subprocess
import unittest

from tests.test_package_mac import CERTIFICATE_HASH as REC, package_mac
from tests.test_package_mac_signer import OTHER_HASH
from tests.test_run_scratch_roots import SEEDS, _fresh_seed

KEYWORDS = {"and", "or", "identifier", "anchor", "apple", "generic", "certificate", "cert", "info"}
BREAKS = {"LF": "\n", "CR": "\r", "VT": "\x0b", "FF": "\x0c"}  # what codesign prints raw in a name


class Unreadable(ValueError):
    """Not a requirement in the part of the grammar the sweep generates."""


class Broken(Unreadable):
    """A raw line break (LF, CR, VT or FF), in a string or between tokens. ``codesign`` prints
    one only inside a name, and ``requirement_problem`` reads a requirement as one line, so
    the check must refuse such a text."""


def lex(text):
    """Apple's lexer: blanks and the three comment forms skipped, a string as ``codesign``
    prints it (``\\`` before the next character: Apple's lexer takes only ``\\"``, its printer
    writes ``\\"`` and ``\\\\``), a hash only where a token starts with ``H"``; a raw line
    break anywhere is ``Broken``."""
    tokens, i = [], 0
    while i < len(text):
        c = text[i]
        if c in BREAKS.values():
            raise Broken(f"a raw line break {c!r}")
        if c in " \t":
            i += 1
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                raise Unreadable("an unclosed comment")
            i = end + 2
        elif text.startswith("//", i) or c == "#":
            break
        elif c == '"':
            value, i = [], i + 1
            while i < len(text) and text[i] != '"':
                i += text[i] == "\\"
                if text[i:i + 1] in BREAKS.values():
                    raise Broken(f"a raw line break {text[i]!r} in a string")
                value.append(text[i:i + 1])
                i += 1
            if i >= len(text):
                raise Unreadable("an unclosed string")
            tokens.append(("string", "".join(value)))
            i += 1
        elif text.startswith('H"', i):
            end = text.find('"', i + 2)
            digits = text[i + 2:end] if end > 0 else ""
            if not digits or any(d not in string.hexdigits for d in digits):
                raise Unreadable("a bad hash")
            tokens.append(("hash", digits.lower()))
            i = end + 1
        elif c in "()[]!=":
            tokens.append(("op", c))
            i += 1
        elif c.isalnum():
            j = i
            while j < len(text) and (text[j].isalnum() or text[j] == "."):
                j += 1
            tokens.append(("word", text[i:j]))
            i = j
        else:
            raise Unreadable(f"the character {c!r}")
    return tokens


class Reader:
    """``expr := term ("or" term)*``, ``term := primary ("and" primary)*``, ``primary := "!"
    primary | "(" expr ")" | clause``; the clauses the sweep generates."""

    def __init__(self, text):
        self.tokens, self.at = lex(text), 0
        self.tree = self.expr()
        if self.at != len(self.tokens):
            raise Unreadable("text after the requirement")

    def peek(self):
        return self.tokens[self.at] if self.at < len(self.tokens) else (None, None)

    def take(self, kind, value=None):
        found = self.peek()
        if found[0] != kind or value not in (None, found[1]):
            raise Unreadable(f"expected {value or kind}, found {found}")
        self.at += 1
        return found[1]

    def expr(self):
        node = self.term()
        while self.peek() == ("word", "or"):
            self.at += 1
            node = ("or", node, self.term())
        return node

    def term(self):
        node = self.primary()
        while self.peek() == ("word", "and"):
            self.at += 1
            node = ("and", node, self.primary())
        return node

    def primary(self):
        if self.peek() == ("op", "!"):
            self.at += 1
            return ("not", self.primary())
        if self.peek() == ("op", "("):
            self.at += 1
            node = self.expr()
            self.take("op", ")")
            return node
        word = self.take("word")
        if word == "identifier":
            return ("clause", word, self.value())
        if word == "anchor":
            self.take("word", "apple")
            generic = self.peek() == ("word", "generic")
            self.at += generic
            return ("clause", "anchor apple generic" if generic else "anchor apple")
        if word in ("certificate", "cert"):
            slot = self.take("word")
            if slot not in ("leaf", "root") and not slot.isdigit():
                raise Unreadable(f"the slot {slot}")
            self.take("op", "=")
            return ("certificate", slot, self.take("hash"))
        if word == "info":
            self.take("op", "[")
            key = self.value()
            self.take("op", "]")
            self.take("op", "=")
            return ("clause", word, key, self.value())
        raise Unreadable(f"the word {word}")

    def value(self):
        kind, value = self.peek()
        if kind not in ("string", "word") or (kind == "word" and value in KEYWORDS):
            raise Unreadable(f"expected a value, found {value}")
        self.at += 1
        return value


def _nodes(node):
    yield node
    for child in node[1:]:
        if isinstance(child, tuple):
            yield from _nodes(child)


def _holds(node, truth):
    if node[0] == "or":
        return _holds(node[1], truth) or _holds(node[2], truth)
    if node[0] == "and":
        return _holds(node[1], truth) and _holds(node[2], truth)
    if node[0] == "not":
        return not _holds(node[1], truth)
    return truth.get(node, False)  # a clause naming the recorded certificate is absent: false


def judged(line):
    """``(allows another signer, must be accepted)`` for the text after ``designated =>``."""
    tree = Reader(line).tree
    nodes = list(_nodes(tree))
    free = sorted({n for n in nodes if n[0] in ("clause", "certificate") and n != ("certificate", n[1], REC)})
    allows = any(_holds(tree, dict(zip(free, values))) for values in itertools.product((False, True), repeat=len(free)))
    p4_form = (not any(n[0] in ("or", "not") for n in nodes)
               and {n[2] for n in nodes if n[0] == "certificate"} == {REC})
    return allows, not allows and p4_form


TEXTS = ["or", "a or b", "!", "a!b", "/*", "*/", "/* or */", '\\"', 'a\\" or \\"b', "\\\\", "a b",
         "numpy.or.lib", "com.escuchito.desktop", *(f"a{b}b" for b in BREAKS.values()), "a\nlibrary => b"]
NOTES = ["or", "!", '"', '\\"', "or anchor apple", f'certificate leaf = H"{REC}"', f'and certificate leaf = H"{REC}"']


def _clause(rng):
    kind = rng.choice(["identifier", "anchor apple", "anchor apple generic", "leaf", "root", "1", "info"])
    if kind == "identifier":
        return f'identifier "{rng.choice(TEXTS)}"'
    if kind == "info":
        return f'info[{rng.choice(["X", "CFBundleName"])}] = "{rng.choice(TEXTS)}"'
    if kind in ("leaf", "root", "1"):
        return f'certificate {kind} = H"{rng.choice([REC, REC, OTHER_HASH])}"'
    return kind


def generated_line(rng):
    """A chain of two or three clauses joined by ``and`` or ``or``, some negated, a span in
    parentheses, real comments between any two pieces, and at times a line break between two."""
    parts = []
    for _ in range(rng.choice([2, 3])):
        part = _clause(rng)
        parts.append(rng.choice(["! {}", "!{}", "!({})"]).format(part) if rng.random() < 0.2 else part)
    if rng.random() < 0.4:
        i = rng.randrange(len(parts))
        j = rng.randrange(i, len(parts))
        parts[i] = "(" + parts[i]
        parts[j] += ")"
    words = [parts[0]]
    for part in parts[1:]:
        words += [rng.choice(["and", "and", "or"]), part]
    for _ in range(rng.choice([0, 0, 1, 2])):
        words.insert(rng.randrange(len(words) + 1), f"/* {rng.choice(NOTES)} */")
    gaps = [" "] * (len(words) - 1)
    if rng.random() < 0.2:
        gaps[rng.randrange(len(gaps))] = rng.choice(list(BREAKS.values()))
    return words[0] + "".join(gap + word for gap, word in zip(gaps, words[1:]))


def compiled(line):
    """``csreq``'s decompiled text of the line (what ``codesign -d -r-`` prints), or None."""
    done = subprocess.run(["csreq", "-r", f"={line}", "-t"], capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else None


def sweep(seed, count=150):
    """``(lines, dropped)``: each kept line with its decompiled text, and the lines ``csreq``
    refused."""
    rng, kept, dropped = random.Random(seed), [], []
    for _ in range(count):
        line = generated_line(rng)
        text = compiled(line)
        if text is None:
            dropped.append(line)
        else:
            kept.append((line, text))
    return kept, dropped


ANOTHER = {  # each allows a signer other than the recorded one
    "rg1 codex": f'identifier "com.escuchito.desktop" and (info[X] = "/*" or certificate leaf = H"{REC}" or info[Y] = "*/")',
    "rg1 opus, an escaped quote": f'identifier "a\\"" or anchor apple generic and certificate leaf = H"{REC}"',
    "rg1 opus, a quoted comment": f'identifier "/*" or anchor apple generic and identifier "*/" and certificate leaf = H"{REC}"',
    "a backslash, as codesign prints one": f'certificate leaf = H"{REC}" and identifier "a\\\\" or identifier "b"',
    "a quote in a comment": f'identifier "x" /* " */ or anchor apple generic and certificate leaf = H"{REC}" /* " */',
    "the hash in a comment": f'identifier "com.escuchito.desktop" /* and certificate leaf = H"{REC}" */',
    "the hash after //": f'identifier "com.escuchito.desktop" // and certificate leaf = H"{REC}"',
    "the hash after #": f'identifier "com.escuchito.desktop" # and certificate leaf = H"{REC}"',
}
RUNS_ON = {  # each runs past its line at a raw break (\n here, each of BREAKS in the test)
    "rg2 codex": f'certificate leaf = H"{REC}" and info[X] = "a\nb" or anchor apple',
    "rg2 codex, a negation": f'certificate leaf = H"{REC}" and info[X] = "a\nb" and ! anchor apple',
    "rg2 opus": f'certificate leaf = H"{REC}" and identifier "a\nb" or identifier "com.escuchito.desktop"',
    "a break between tokens": f'identifier "x" and certificate leaf = H"{REC}"\nor anchor apple',
    # the next line starts as codesign starts an entry, so only the unpaired quote shows it
    "a name running on as an entry": f'certificate leaf = H"{REC}" and identifier "a\nlibrary => b" or anchor apple',
    "an escaped quote before the break": f'certificate leaf = H"{REC}" and identifier "a\\"b\nlibrary => c" or anchor apple',
    "an operator before the break": f'anchor apple generic or identifier "a\nlibrary => b" and certificate leaf = H"{REC}"',
}
ALONE = {  # each holds the signer to the recorded certificate, in P4's form
    "the implicit leaf requirement": f'identifier "com.escuchito.desktop" and certificate leaf = H"{REC}"',
    "the implicit root requirement": f'identifier "com.escuchito.desktop" and certificate root = H"{REC}"',
    "a quoted numpy.or.lib": f'identifier "numpy.or.lib" and certificate root = H"{REC}"',
    "operators only in strings and comments": f'identifier "a\\" or /* !" /* or */ and certificate leaf = H"{REC}"',
}


class FixedRequirementsTest(unittest.TestCase):
    """Both gates' expressions and the forms beside them, as ``codesign -d -r-`` prints a line."""

    def test_a_requirement_allowing_another_signer_is_refused(self):
        for name, line in ANOTHER.items():
            with self.subTest(name, line=line):
                self.assertEqual(judged(line), (True, False))
                self.assertIsNotNone(package_mac.requirement_problem(f"designated => {line}\n", REC))

    def test_a_requirement_running_past_its_line_is_refused(self):
        """RG2-1: codesign prints a line break in a name raw, so the next line can hold an
        ``or`` or a ``!``. Read whole (the break kept in the name, as Apple reads it), none
        is in P4's form; the reference reader cannot read a raw break; the check refuses."""
        for name, line in RUNS_ON.items():
            for label, brk in BREAKS.items():
                text = line.replace("\n", brk)
                with self.subTest(name, brk=label):
                    self.assertFalse(judged(line.replace("\n", " "))[1])
                    self.assertRaises(Broken, judged, text)
                    self.assertIn("cannot be read", package_mac.requirement_problem(f"designated => {text}\n", REC) or "")

    def test_a_requirement_holding_the_recorded_certificate_alone_is_accepted(self):
        for name, line in ALONE.items():
            with self.subTest(name, line=line):
                self.assertEqual(judged(line), (False, True))
                self.assertIsNone(package_mac.requirement_problem(f"designated => {line}\n", REC))

    def test_the_requirement_a_correct_build_prints_is_accepted(self):
        for file, identifier in (("Escuchito.app/Contents/MacOS/escuchito", "com.escuchito.desktop"),
                                 ("Escuchito.app/Contents/Resources/core/_internal/libpython3.12.dylib", "libpython3.12"),
                                 ("Escuchito.app/Contents/Resources/core/escuchito-core", "escuchito-core")):
            printed = (f"Executable=/Applications/{file}\n"
                       f'# designated => identifier "{identifier}" and certificate root = H"{REC}"\n')
            with self.subTest(file):
                self.assertIsNone(package_mac.requirement_problem(printed, REC))

    def test_a_requirement_set_codesign_prints_whole_is_accepted(self):
        """Each entry on its own line, ``Executable=`` from stderr after them, as ``codesign
        -d -r-`` printed a file signed with three requirements."""
        printed = ("host => anchor apple\n"
                   f'designated => identifier "com.escuchito.desktop" and certificate leaf = H"{REC}"\n'
                   "library => anchor apple generic\n"
                   "Executable=/Applications/Escuchito.app/Contents/MacOS/escuchito\n")
        self.assertIsNone(package_mac.requirement_problem(printed, REC))


@unittest.skipUnless(shutil.which("csreq"), "Apple's csreq decides which generated lines compile")
class RequirementGrammarSweepTest(unittest.TestCase):
    def test_generated_requirements_are_judged_as_the_reference_reader_judges_them(self):
        for seed in (*SEEDS, _fresh_seed()):
            lines, dropped = sweep(seed)
            broken = sum(any(b in line for b in BREAKS.values()) for line in dropped)
            print(f"seed {seed}: {len(lines)} lines csreq compiles, {len(dropped)} dropped ({broken} with a raw break)")
            for line, decompiled in lines:
                for text in (line, decompiled):
                    with self.subTest(seed=seed, text=text):
                        try:
                            allows, accept = judged(text)
                        except Broken as reason:
                            allows, accept = f"unreadable, {reason}", False
                        got = package_mac.requirement_problem(f"designated => {text}\n", REC)
                        self.assertEqual(got is None, accept, f"seed {seed}: allows another signer: {allows}; got {got!r}")


if __name__ == "__main__":
    unittest.main()
