import os
import tempfile
import unittest

from core.application import ArtifactReadError
from core.apply.execution import CountedLines
from core.apply.pieces import read_range


class ReadRangeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, data: bytes) -> str:
        path = os.path.join(self.tmp.name, 'artefato.sql')
        with open(path, 'wb') as artifact:
            artifact.write(data)
        return path

    def lines(self, path, start, end):
        with read_range(path, start, end) as text:
            return list(text)

    def test_whole_file_keeps_line_endings(self):
        data = 'um;\r\ndois\rtrês;\nquatro'.encode('utf-8')
        path = self.write(data)

        self.assertEqual(self.lines(path, 0, len(data)), ['um;\r\n', 'dois\r', 'três;\n', 'quatro'])

    def test_range_in_the_middle(self):
        first = 'SELECT 1;\n'.encode('utf-8')
        middle = "INSERT INTO t VALUES ('ação');\r\n".encode('utf-8')
        path = self.write(first + middle + b'SELECT 3;\n')

        self.assertEqual(
            self.lines(path, len(first), len(first) + len(middle)),
            ["INSERT INTO t VALUES ('ação');\r\n"],
        )

    def test_empty_range(self):
        path = self.write(b'SELECT 1;\n')

        self.assertEqual(self.lines(path, 4, 4), [])

    def test_file_shorter_than_the_range(self):
        path = self.write(b'SELECT 1;\n')

        with self.assertRaises(ArtifactReadError) as raised:
            self.lines(path, 0, 50)
        self.assertIn('byte 50', str(raised.exception))

    def test_invalid_range(self):
        path = self.write(b'SELECT 1;\n')

        with self.assertRaises(ValueError):
            self.lines(path, 5, 2)

    def test_same_lines_as_the_whole_file_read_in_pieces(self):
        data = 'a;\r\nb;\n\rc;\nd'.encode('utf-8')
        path = self.write(data)
        with open(path, encoding='utf-8', newline='') as whole:
            expected = list(whole)

        # Boundaries after complete line breaks.
        cuts = [0, 4, 7, 8, len(data)]
        pieces = []
        for start, end in zip(cuts, cuts[1:]):
            pieces.extend(self.lines(path, start, end))

        self.assertEqual(pieces, expected)


class CountedLinesTest(unittest.TestCase):
    def test_counts_what_was_read(self):
        counted = CountedLines(['a\n', 'b\n', 'c'])

        self.assertEqual(list(counted), ['a\n', 'b\n', 'c'])
        self.assertEqual(counted.count, 3)


if __name__ == '__main__':
    unittest.main()
