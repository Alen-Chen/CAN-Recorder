"""Version constants and the generated Windows version resource."""
import unittest

from canrecorder.version import (APP_NAME, __version__, app_title,
                                 format_version_line, version_tuple)
from tools.make_version_file import render


class VersionTest(unittest.TestCase):
    def test_version_shape(self):
        self.assertRegex(__version__, r'^\d+\.\d+\.\d+$')
        self.assertEqual(version_tuple(),
                         tuple(int(x) for x in __version__.split('.')))
        self.assertEqual(version_tuple('2.3.4'), (2, 3, 4))
        with self.assertRaises(ValueError):
            version_tuple('1.0')

    def test_strings(self):
        self.assertIn(APP_NAME, app_title())
        self.assertIn(__version__, app_title())
        self.assertEqual(format_version_line(), f'{APP_NAME} {__version__}')
        # No vendor or legal branding may leak into user-visible strings.
        for text in (app_title(), format_version_line()):
            self.assertNotIn('AICO', text)
            self.assertNotIn('Copyright', text)

    def test_version_file(self):
        text = render()
        self.assertIn('VSVersionInfo', text)
        # The exe Properties sheet carries no company name and no
        # copyright notice.
        for banned in ('CompanyName', 'LegalCopyright', 'AICO', 'Copyright'):
            self.assertNotIn(banned, text)
        # It must stay valid Python that PyInstaller can exec.
        def _any(*a, **k):
            return a
        ns = {name: _any for name in
              ('VSVersionInfo', 'FixedFileInfo', 'StringFileInfo',
               'StringTable', 'StringStruct', 'VarFileInfo', 'VarStruct')}
        exec(compile(text, 'version_file', 'exec'), ns)


if __name__ == '__main__':
    unittest.main()
