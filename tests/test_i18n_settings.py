"""i18n behaviour, catalog coverage, and settings persistence."""
import io
import os
import re
import sys
import tempfile
import unittest

from canrecorder import i18n, settings

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAT = re.compile(r"tr\(\s*'((?:[^'\\]|\\.)*)'")
# Labels handed to tr() through variables (panel _label loops).
LOOP_LABELS = ('Adapter', 'Bitrate', 'Mode', 'Channels', 'Output folder',
               'Max file size (MB)', 'Text', 'ID from', 'ID to', 'Channel',
               'From', 'To', 'No.', 'Date')


def used_msgids():
    ids = set(LOOP_LABELS)
    for base, dirs, files in os.walk(os.path.join(ROOT, 'canrecorder')):
        dirs[:] = [d for d in dirs if d != 'locales']
        for name in files:
            if not name.endswith('.py'):
                continue
            with io.open(os.path.join(base, name), encoding='utf-8') as fh:
                text = fh.read()
            # Join implicit string concatenations, then unescape the two
            # escapes the UI relies on ('\t' accelerators, '\n' dialogs).
            text = re.sub(r"'\s*\n\s*'", '', text)
            for m in PAT.findall(text):
                ids.add(m.replace('\\t', '\t').replace('\\n', '\n'))
    return ids


class I18nTest(unittest.TestCase):
    def tearDown(self):
        i18n.set_language(i18n.EN)

    def test_normalize_and_resolve(self):
        self.assertEqual(i18n.normalize_language('zh-TW'), i18n.ZH_TW)
        self.assertEqual(i18n.normalize_language('zh_Hans_CN'), i18n.ZH_CN)
        self.assertEqual(i18n.normalize_language('EN-us'), i18n.EN)
        self.assertEqual(i18n.normalize_language(''), i18n.AUTO)
        self.assertEqual(i18n.detect_system_language(0x0804), i18n.ZH_CN)
        self.assertEqual(i18n.detect_system_language(0x0404), i18n.ZH_TW)
        self.assertEqual(i18n.detect_system_language(0x0409), i18n.EN)
        self.assertEqual(i18n.resolve_language('nonsense'), i18n.EN)

    def test_tr_fallback_and_params(self):
        i18n.set_language(i18n.ZH_CN)
        self.assertEqual(i18n.tr('Recording'), '侧录中')
        self.assertEqual(i18n.tr('Definitely not in any catalog'),
                         'Definitely not in any catalog')
        self.assertEqual(i18n.tr('frames {n}', n=5), '讯框 5')
        i18n.set_language(i18n.ZH_TW)
        self.assertEqual(i18n.tr('Recording'), '側錄中')
        i18n.set_language(i18n.EN)
        self.assertEqual(i18n.tr('Recording'), 'Recording')

    def test_catalogs_cover_every_msgid(self):
        ids = used_msgids()
        self.assertGreater(len(ids), 60)
        for code in (i18n.ZH_CN, i18n.ZH_TW):
            missing = ids - set(i18n._catalog(code))
            self.assertFalse(missing,
                             f'{code} catalog missing: {sorted(missing)}')

    def test_placeholders_survive(self):
        for code in (i18n.ZH_CN, i18n.ZH_TW):
            cat = i18n._catalog(code)
            for msgid, text in cat.items():
                for field in re.findall(r'\{(\w+)\}', msgid):
                    self.assertIn('{' + field + '}', text,
                                  f'{code}: {msgid!r} lost {field}')


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='canrec-s-')
        self._old = os.environ.get(settings.ENV_DIR_OVERRIDE)
        os.environ[settings.ENV_DIR_OVERRIDE] = self.dir

    def tearDown(self):
        if self._old is None:
            os.environ.pop(settings.ENV_DIR_OVERRIDE, None)
        else:
            os.environ[settings.ENV_DIR_OVERRIDE] = self._old

    def test_round_trip(self):
        self.assertTrue(settings.set_value('language', 'zh_TW'))
        self.assertEqual(settings.get('language'), 'zh_TW')
        self.assertEqual(settings.get('max_file_mb'), 100)   # default

    def test_bad_json_degrades(self):
        with open(settings.settings_path(), 'w', encoding='utf-8') as fh:
            fh.write('{not json')
        self.assertEqual(settings.get('display_limit'), 20000)

    def test_wrong_type_falls_back(self):
        settings.set_value('max_file_mb', 'huge')
        self.assertEqual(settings.get('max_file_mb'), 100)


if __name__ == '__main__':
    unittest.main()
