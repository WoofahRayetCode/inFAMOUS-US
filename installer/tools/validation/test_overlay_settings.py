"""The in-game Settings menu rows stay consistent across files and builds.

A row added to the F2 menu must fit the MItem tables, have a live handler when it
is not a restart setting, and be accepted by main.cpp's settings.ini loader so the
choice survives a restart. These checks catch a row that only touches one file.
They run for every DLSS/FSR SDK combination, because UPSCALER and FSR_FG exist
only in builds made with those SDKs.
"""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[3]
OVERLAY = ROOT / 'ps3recomp/libs/video/rsx_ui_overlay.c'
MAIN = ROOT / 'infamous-recomp/main.cpp'

# Optional graphics SDK macros: on/off combinations of the NVIDIA DLSS (NGX) and AMD FSR SDKs.
COMBOS = [{'PS3RECOMP_NGX': ngx, 'PS3RECOMP_FFX': ffx}
          for ngx in (False, True) for ffx in (False, True)]


def combo_name(macros):
    return '+'.join(name for name, on in macros.items() if on) or 'portable'


def eval_pp(expr, macros):
    expr = re.sub(r'defined\s*\(\s*(\w+)\s*\)',
                  lambda m: 'True' if macros.get(m.group(1), False) else 'False', expr)
    expr = expr.replace('&&', ' and ').replace('||', ' or ')
    expr = re.sub(r'!(?!=)', ' not ', expr)
    keep = {'True', 'False', 'and', 'or', 'not'}
    expr = re.sub(r'\b[A-Za-z_]\w*\b',
                  lambda m: m.group(0) if m.group(0) in keep
                  else ('True' if macros.get(m.group(0), False) else 'False'), expr)
    return bool(eval(expr, {'__builtins__': {}}, {}))


def filter_pp(text, macros):
    """Drop preprocessor-disabled lines, using macros for #if/#ifdef/#elif."""
    out = []
    stack = []   # [parent_active, branch_taken, current_active]
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith('#'):
            directive, _, rest = stripped[1:].strip().partition(' ')
            rest = rest.strip()
            word = rest.split()[0] if rest else ''
            if directive in ('if', 'ifdef', 'ifndef'):
                parent = stack[-1][2] if stack else True
                if directive == 'if':
                    cond = eval_pp(rest.split('/*')[0], macros)
                elif directive == 'ifdef':
                    cond = macros.get(word, False)
                else:
                    cond = not macros.get(word, False)
                active = parent and cond
                stack.append([parent, active, active])
            elif directive == 'elif':
                parent, taken, _ = stack[-1]
                active = parent and not taken and eval_pp(rest.split('/*')[0], macros)
                stack[-1] = [parent, taken or active, active]
            elif directive == 'else':
                parent, taken, _ = stack[-1]
                active = parent and not taken
                stack[-1] = [parent, True, active]
            elif directive == 'endif':
                stack.pop()
            continue
        if not stack or stack[-1][2]:
            out.append(line)
    return '\n'.join(out)


def matching_brace(text, start):
    """Index just after the '}' that closes the first '{' at or after start."""
    open_at = text.index('{', start)
    depth = 0
    for i in range(open_at, len(text)):
        if text[i] == '{':
            depth += 1
        elif text[i] == '}':
            depth -= 1
            if depth == 0:
                return i + 1
    raise ValueError('unbalanced braces')


def function_body(text, signature):
    start = text.index(signature)
    return text[text.index('{', start):matching_brace(text, start)]


ENTRY = re.compile(
    r'\{\s*"([A-Z][A-Z0-9_]*)"\s*,\s*"([^"]*)"\s*,\s*(\d+)\s*,\s*(\d+)\s*,'
    r'\s*\{([^{}]*)\}\s*,\s*\{([^{}]*)\}\s*\}', re.S)


def parse_menu(text, macros):
    start = text.index('static MItem s_mi[] = {')
    end = matching_brace(text, start)
    body = filter_pp(text[text.index('{', start) + 1:end - 1], macros)
    items = []
    for match in ENTRY.finditer(body):
        key, label, restart, count = match.group(1), match.group(2), int(match.group(3)), int(match.group(4))
        values = re.findall(r'"([^"]*)"', match.group(5))
        names = re.findall(r'"([^"]*)"', match.group(6))
        items.append((key, label, restart, count, values, names))
    return items


class OverlaySettingsTests(unittest.TestCase):
    def setUp(self):
        self.overlay = OVERLAY.read_text(encoding='utf-8')
        self.main = MAIN.read_text(encoding='utf-8')
        arrays = re.search(r'const char\* val\[(\d+)\];\s*const char\* name\[(\d+)\];', self.overlay)
        self.assertIsNotNone(arrays, 'MItem value/name array size not found')
        self.capacity = min(int(arrays.group(1)), int(arrays.group(2)))
        body = function_body(self.main, 'static void load_settings_ini(void)')
        loader_block = re.search(r'static const char\* keys\[\]\s*=\s*\{([^}]*)\};', body, re.S)
        self.assertIsNotNone(loader_block, 'keys[] table not found in load_settings_ini')
        self.loader = set(re.findall(r'"([^"]+)"', loader_block.group(1)))
        self.apply_body = function_body(self.overlay, 'static void menu_apply(int i, HWND hwnd, int initializing)')

    def each_menu(self):
        for macros in COMBOS:
            yield macros, parse_menu(self.overlay, macros)

    def test_menu_entries_fit_the_value_tables(self):
        sdk_rows = set()
        for macros, items in self.each_menu():
            build = combo_name(macros)
            with self.subTest(build=build):
                self.assertTrue(items, f'{build}: no settings menu rows found')
                keys = [item[0] for item in items]
                self.assertEqual(len(keys), len(set(keys)), f'{build}: duplicate settings keys')
                sdk_rows.update(key for key in keys if key in ('UPSCALER', 'FSR_FG'))
            for key, label, _restart, count, values, names in items:
                with self.subTest(build=build, key=key):
                    self.assertTrue(label, f'{key} has no label')
                    self.assertGreaterEqual(count, 1)
                    self.assertEqual(count, len(values), f'{key}: n does not match val[]')
                    self.assertEqual(count, len(names), f'{key}: n does not match name[]')
                    self.assertLessEqual(count, self.capacity, f'{key}: more choices than MItem holds')
                    self.assertEqual(len(values), len(set(values)), f'{key}: duplicate values')
        self.assertEqual(sdk_rows, {'UPSCALER', 'FSR_FG'}, 'SDK-gated menu rows missing from all builds')

    def test_every_menu_key_loads_at_startup(self):
        for macros, items in self.each_menu():
            build = combo_name(macros)
            with self.subTest(build=build):
                missing = [key for key, *_ in items if key not in self.loader]
                self.assertFalse(missing, f'{build}: menu keys missing from load_settings_ini: {missing}')

    def test_live_menu_keys_apply_immediately(self):
        for macros, items in self.each_menu():
            build = combo_name(macros)
            with self.subTest(build=build):
                missing = [key for key, _label, restart, *_ in items
                           if not restart and f'"{key}"' not in self.apply_body]
                self.assertFalse(missing, f'{build}: live menu keys without a menu_apply handler: {missing}')


if __name__ == '__main__':
    unittest.main()
