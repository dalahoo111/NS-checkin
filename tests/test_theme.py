"""主题（日间/夜间/跟随系统）回归守卫。

2026-10-18 新增主题切换，这里钉死三件事：
  ① 调色板完备：暗色块必须覆盖浅色块定义的**同一套变量**，且 CSS 里用到的每个 var(--x)
     都在两块里有定义 —— 否则暗色下会有元素沿用浅色底/字色，出现看不清的文字。
  ② 不允许出现游离的写死颜色（#fff 之类）：所有颜色必须走变量，才能被主题覆盖。
  ③ 页面接线：两个页面都要有首帧引导（防闪白）与 theme.js，且都有三态下拉。
"""

from __future__ import annotations

import os
import re
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CSS_PATH = os.path.join(BASE, "nscheckin", "static", "style.css")
TEMPLATES = os.path.join(BASE, "nscheckin", "templates")

LIGHT_RE = re.compile(r":root\s*\{(.*?)\n\}", re.S)
DARK_RE = re.compile(r':root\[data-theme="dark"\]\s*\{(.*?)\n\}', re.S)
VAR_DEF_RE = re.compile(r"(--[a-z0-9-]+)\s*:")
VAR_USE_RE = re.compile(r"var\((--[a-z0-9-]+)\)")
HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


def read_css() -> str:
    with open(CSS_PATH, encoding="utf-8") as fh:
        return fh.read()


class TestPalette(unittest.TestCase):
    def setUp(self) -> None:
        self.css = read_css()
        light = LIGHT_RE.search(self.css)
        dark = DARK_RE.search(self.css)
        self.assertIsNotNone(light, "缺少 :root 浅色调色板")
        self.assertIsNotNone(dark, "缺少 :root[data-theme=\"dark\"] 暗色调色板")
        self.light = set(VAR_DEF_RE.findall(light.group(1)))
        self.dark = set(VAR_DEF_RE.findall(dark.group(1)))

    def test_dark_defines_every_light_variable(self):
        missing = sorted(self.light - self.dark)
        self.assertEqual(missing, [], f"暗色调色板缺少变量：{missing}")

    def test_dark_has_no_orphan_variables(self):
        extra = sorted(self.dark - self.light)
        self.assertEqual(extra, [], f"暗色调色板多出浅色没有的变量（暗色会误用）：{extra}")

    def test_every_used_variable_is_defined(self):
        used = set(VAR_USE_RE.findall(self.css))
        undefined = sorted(used - self.light - self.dark)
        self.assertEqual(undefined, [], f"这些变量被使用却没有定义：{undefined}")

    def test_no_hardcoded_colors_outside_palettes(self):
        stripped = DARK_RE.sub("", LIGHT_RE.sub("", self.css))
        found = HEX_RE.findall(stripped)
        self.assertEqual(found, [], f"调色板之外出现写死颜色（暗色下不会跟随主题）：{found}")

    def test_color_scheme_declared_for_both(self):
        self.assertIn("color-scheme: light", self.css)
        self.assertIn("color-scheme: dark", self.css)


class TestTemplates(unittest.TestCase):
    def test_index_and_login_wire_theme(self):
        for name in ("index.html", "login.html"):
            with open(os.path.join(TEMPLATES, name), encoding="utf-8") as fh:
                html = fh.read()
            self.assertIn('include "_theme_boot.html"', html, f"{name} 缺首帧主题引导")
            self.assertIn("theme.js", html, f"{name} 没加载 theme.js")
            self.assertIn('id="theme-select"', html, f"{name} 缺主题下拉")
            for value in ("system", "light", "dark"):
                self.assertIn(f'value="{value}"', html, f"{name} 缺 {value} 选项")

    def test_boot_snippet_matches_theme_js_keys(self):
        with open(os.path.join(TEMPLATES, "_theme_boot.html"), encoding="utf-8") as fh:
            boot = fh.read()
        with open(os.path.join(BASE, "nscheckin", "static", "theme.js"), encoding="utf-8") as fh:
            js = fh.read()
        self.assertIn("ns-theme", boot)
        self.assertIn("ns-theme", js)
        for value in ("light", "dark", "system"):
            self.assertIn(value, boot)
            self.assertIn(value, js)


if __name__ == "__main__":
    unittest.main(verbosity=2)
