"""Regression tests for scope, verification, and command-line behavior."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures'))

from apimirage import Finding, check_file, check_source
from apimirage.checker import _deprecation_note, _verify_dotted
from apimirage.cli import main


def kinds(source):
    return [f.kind for f in check_source(source).findings]


class TestScopes(unittest.TestCase):
    def test_dotted_binding(self):
        self.assertEqual(kinds("import os.path\nos.path.join('a', 'b')"), [])
        self.assertIn('ghost-api', kinds('import os.path\nos.nope()'))
        self.assertEqual(kinds("import os.path as p\np.join('a', 'b')"), [])

    def test_shadowing(self):
        examples = [
            'def f(os):\n os.nope()', 'os = object()\nos.nope()',
            'for os in []:\n os.nope()', 'with open("x") as os:\n os.nope()',
            'try:\n pass\nexcept Exception as os:\n os.nope()',
            '(os := object())\nos.nope()', '[os.nope() for os in []]',
            'def os(): pass\nos.nope()', 'class os: pass\nos.nope()',
            '(lambda os: os.nope())(1)',
        ]
        for example in examples:
            with self.subTest(example=example): self.assertEqual(kinds('import os\n' + example), [])

    def test_scopes_and_closures(self):
        source = 'def a():\n import os\n def inner():\n  os.nope()\ndef b():\n os.nope()\nos.nope()'
        self.assertEqual(kinds(source), ['ghost-api'])
        self.assertEqual(kinds('import os\nclass C:\n os.nope()\n def f(self):\n  os.nope()'), ['ghost-api', 'ghost-api'])
        self.assertEqual(kinds('class C:\n import os\n def f(self):\n  os.nope()'), [])
        self.assertEqual(kinds('import os\ndef f():\n global os\n os.nope()'), ['ghost-api'])
        self.assertEqual(kinds('def f():\n import os\n def g():\n  nonlocal os\n  os.nope()'), ['ghost-api'])

    def test_mixed_bindings_and_aliases(self):
        self.assertEqual(kinds('try:\n import os as x\nexcept ImportError:\n x = None\nx.nope()'), [])
        self.assertEqual(kinds('import os as o\nk = o\nk.path.join("a", bogus=1)'), ['ghost-param'])
        self.assertEqual(kinds('import os\nk = os.path\nk.nope()'), ['ghost-api'])
        self.assertEqual(kinds('import os\nk = os.path\nk = 3\nk.nope()'), [])

    def test_enclosing_function_expressions(self):
        source = 'import os\n@os.nope\ndef f(os=os.nope, x: os.nope = 1) -> os.nope:\n pass'
        self.assertEqual(kinds(source), ['ghost-api'] * 4)


class TestVerification(unittest.TestCase):
    def test_guarded_imports(self):
        source = 'from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n import absent_xyz\nelse:\n import absent_else_xyz\ntry:\n import absent_try_xyz\nexcept ImportError:\n import absent_fallback_xyz'
        self.assertEqual(kinds(source).count('ghost-module'), 2)
        self.assertEqual(kinds('if False:\n import absent_xyz\nelse:\n import os\n os.nope()'), ['ghost-api'])
        self.assertEqual(kinds('try:\n import absent_xyz\nexcept Exception:\n pass\nabsent_xyz.nope()'), [])
        self.assertEqual(kinds('try:\n import os\nexcept ImportError:\n pass\nos.nope()'), ['ghost-api'])

    def test_attributes_and_targets(self):
        self.assertEqual(kinds('import os\nx = os.path.join.bogus\nos.nope = 1\ndel os.nope\nos.nope += 1'), ['ghost-api'])
        self.assertEqual(kinds('import os\nclass C(os.nope): pass'), ['ghost-api'])

    def test_signature(self):
        self.assertEqual(kinds('import os\nos.path.join("a", bogus=1, **kw)'), ['ghost-param'])
        self.assertEqual(kinds('import math\nmath.sqrt(1, 2)'), ['ghost-param'])
        self.assertEqual(kinds('from fakelib import new_function\nnew_function(1, x=2)'), ['ghost-param'])
        self.assertEqual(kinds('import json\njson.dumps({}, pretty=True)'), [])
        self.assertEqual(kinds('import math\nmath.sqrt(x=1)'), ['ghost-param'])

    def test_verification_exceptions(self):
        with tempfile.TemporaryDirectory(dir=os.getcwd()) as d:
            with open(os.path.join(d, 'brokenmod.py'), 'w') as f: f.write('import missing_dependency_xyz\n')
            with open(os.path.join(d, 'lazymod.py'), 'w') as f: f.write('def __getattr__(name):\n raise RuntimeError("oops")\n')
            sys.path.insert(0, d)
            try:
                self.assertEqual(_verify_dotted('brokenmod')[2], 'unverifiable')
                self.assertEqual(_verify_dotted('lazymod.nope')[2], 'unverifiable')
            finally:
                sys.path.remove(d)
                sys.modules.pop('lazymod', None)

    def test_deprecation_notes(self):
        def old():
            """A function.

            Deprecated since yesterday.
            """
        def fine():
            """This is not deprecated; non-deprecated and no longer deprecated."""
        self.assertIn('Deprecated since', _deprecation_note(old))
        self.assertIsNone(_deprecation_note(fine))
        old.__deprecated__ = 'Use another function'
        self.assertIn('Use another function', _deprecation_note(old))

    def test_safe_output(self):
        f = Finding('ghost-api', 'a\x1b[31m\n', 1, 'x\n', 'bad\x1b')
        self.assertNotIn('\x1b', f.one_line())
        self.assertNotIn('\n', f.one_line())
        self.assertIn('\x1b', f.as_dict()['file'])


class TestIO(unittest.TestCase):
    def test_encodings(self):
        with tempfile.TemporaryDirectory(dir=os.getcwd()) as d:
            for i, data in enumerate([b'# coding: latin-1\n# \xe9\nimport os\n', b'\xef\xbb\xbfimport os\n']):
                path = os.path.join(d, str(i) + '.py')
                with open(path, 'wb') as f: f.write(data)
                self.assertEqual(check_file(path).findings, [])

    def test_directories_json_errors_and_deduplication(self):
        with tempfile.TemporaryDirectory(dir=os.getcwd()) as d:
            path = os.path.join(d, 'bad.py')
            with open(path, 'w') as f: f.write('import os\nos.nope()\n')
            os.mkdir(os.path.join(d, '.hidden'))
            with open(os.path.join(d, '.hidden', 'bad.py'), 'w') as f: f.write('import missing_xyz\n')
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err): code = main(['-f', 'json', d, path, os.path.join(d, 'missing.py')])
            self.assertEqual(code, 2)
            self.assertEqual(len(json.loads(out.getvalue())), 1)
            self.assertIn('2 files', err.getvalue())

    def test_empty_directory_and_bad_files(self):
        with tempfile.TemporaryDirectory(dir=os.getcwd()) as d:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()): self.assertEqual(main([d]), 2)
            for data in (b'\xff', b'\x00'):
                path = os.path.join(d, 'bad.py')
                with open(path, 'wb') as f: f.write(data)
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()): self.assertEqual(main([path]), 2)

    def test_stdin_module_entry(self):
        proc = subprocess.run([sys.executable, '-m', 'apimirage', '-f', 'json', '-'], input=b'import os\nos.nope()\n', stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(json.loads(proc.stdout)[0]['file'], '<stdin>')
        self.assertIn(b'apimirage:', proc.stderr)

    def test_broken_pipe(self):
        stdin = io.TextIOWrapper(io.BytesIO(b'import os\n'))
        with patch('builtins.print', side_effect=BrokenPipeError):
            with patch('sys.stdout', io.StringIO()), patch('sys.stdin', stdin):
                self.assertEqual(main(['-']), 1)


if __name__ == '__main__': unittest.main()
