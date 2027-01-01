import hashlib
import json
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

import project
import sdmp3_state
import sdmp3_themes


class ThemePaletteTests(unittest.TestCase):
    def test_file_icons_are_readable_and_never_use_danger_for_audio(self):
        for definition in sdmp3_themes._THEME_DEFS:
            with self.subTest(theme=definition['id']):
                tokens = sdmp3_themes.theme_tokens(definition['id'])
                archive = tokens['--file-archive']
                audio = tokens['--file-audio']
                self.assertNotEqual(audio, tokens['--danger'])
                for color in (archive, audio):
                    for surface in ('card', 'field'):
                        self.assertGreaterEqual(
                            sdmp3_themes.contrast_ratio(color, definition[surface]), 3)
                if not definition.get('accent_3'):
                    self.assertIn(archive, ('#b45309', '#fb923c'))

    def test_strict_dark_exposes_exact_contract_variables(self):
        tokens = sdmp3_themes.theme_tokens('strict-dark')
        self.assertEqual(tokens['--bg-main'], '#060B19')
        self.assertEqual(tokens['--bg-surface'], '#0F172A')
        self.assertEqual(tokens['--border-subtle'], '#1E293B')
        self.assertEqual(tokens['--accent-primary'], '#2563EB')
        self.assertEqual(tokens['--accent-secondary'], '#E7C697')
        self.assertEqual(tokens['--accent-2'], '#38BDF8')
        self.assertEqual(tokens['--text-primary'], '#F8FAFC')
        self.assertEqual(tokens['--text-muted'], '#94A3B8')
        self.assertEqual(tokens['--gradient-primary'],
                         'linear-gradient(135deg, #2563EB 0%, #0EA5E9 100%)')

    def test_strict_dark_uses_only_approved_blue_palette_colors(self):
        allowed = {'#060B19', '#0F172A', '#1E293B', '#2563EB',
                   '#38BDF8', '#F8FAFC', '#94A3B8', '#0EA5E9', '#E7C697'}
        tokens = sdmp3_themes.theme_tokens('strict-dark')
        for name, value in tokens.items():
            if name == '--gradient-primary':
                self.assertEqual(value,
                                 'linear-gradient(135deg, #2563EB 0%, #0EA5E9 100%)')
                continue
            for colour in re.findall(r'#[0-9A-Fa-f]{6}', value):
                self.assertIn(colour.upper(), allowed, name)
            match = re.match(r'rgba\((\d+),(\d+),(\d+),', value)
            if match:
                rgb = '#%02X%02X%02X' % tuple(int(part) for part in match.groups())
                self.assertIn(rgb, allowed, name)

    def test_strict_dark_green_restores_green_palette_with_gold_folders(self):
        tokens = sdmp3_themes.theme_tokens('strict-dark-green')
        self.assertEqual(tokens['--bg-main'], '#090D16')
        self.assertEqual(tokens['--bg-surface'], '#111827')
        self.assertEqual(tokens['--accent-primary'], '#10B981')
        self.assertEqual(tokens['--accent-2'], '#06B6D4')
        self.assertEqual(tokens['--accent-secondary'], '#E7C697')
        self.assertEqual(tokens['--text-primary'], '#F3F4F6')
        self.assertEqual(tokens['--text-muted'], '#9CA3AF')
        names = {item['id']: item['name'] for item in sdmp3_themes._THEME_DEFS}
        self.assertEqual(names['strict-dark'], 'داكن صارم أزرق')
        self.assertEqual(names['strict-dark-green'], 'داكن صارم أخضر')

    def test_original_palette_remains_unchanged(self):
        definitions = {item['id']: item for item in sdmp3_themes._THEME_DEFS}
        palette = {key: definitions['coffee-blues'][key]
                   for key in sdmp3_themes.BASE_KEYS}
        actual_hash = hashlib.sha256(
            json.dumps(palette, sort_keys=True, separators=(',', ':')).encode('utf-8')
        ).hexdigest()
        self.assertEqual(
            actual_hash,
            '52fe6ccc9de842332b31148ed585bedf2b1bd4ac61755148b3ee347be6a834a4',
        )

    def test_presets_have_contrast_and_six_preview_colors(self):
        for definition in sdmp3_themes._THEME_DEFS:
            with self.subTest(theme=definition['id']):
                self.assertEqual(sdmp3_themes.check_contrast(definition), [])
                self.assertEqual(sdmp3_themes.check_kind_hues(definition), [])
                theme = sdmp3_themes.get_theme(definition['id'])
                self.assertEqual(len(theme['swatches']), 6)
                self.assertEqual(theme['swatches'], [
                    definition['bg'], definition['card_2'], definition['accent'],
                    definition['kind_internal'], definition['kind_sdcard'],
                    definition['text'],
                ])

    def test_retired_presets_are_absent_and_new_palettes_are_available(self):
        ids = set(sdmp3_themes.theme_ids())
        self.assertTrue(sdmp3_themes.REMOVED_THEME_IDS.issubset({
            'dusk-plum', 'forest-mist', 'deep-charcoal', 'night-oxford',
            'clay-night', 'clay-rose', 'olive-grove', 'midnight-teal', 'slate-sand',
        }))
        self.assertTrue(sdmp3_themes.REMOVED_THEME_IDS.isdisjoint(ids))
        self.assertTrue({
            'aurora-night', 'cobalt-evening', 'sage-evening', 'cloud-azure',
            'strict-dark', 'strict-dark-green',
        }.issubset(ids))
        self.assertNotIn('azurite', ids)
        self.assertNotIn('harbor-night', ids)
        self.assertNotIn('mocha-night', ids)
        self.assertNotIn('arctic-dusk', ids)
        self.assertNotIn('catppuccin-mocha', ids)
        self.assertNotIn('crimson-night', ids)
        for old_id in ('azurite', 'harbor-night', 'mocha-night', 'arctic-dusk', 'catppuccin-mocha', 'crimson-night'):
            self.assertEqual(sdmp3_themes.THEME_ALIASES.get(old_id), 'strict-dark')
        self.assertEqual(sdmp3_themes.DEFAULT_THEME, 'coffee-blues')

    def test_theme_setting_round_trips_and_returns_matching_swatches(self):
        client = project.app.test_client()
        with tempfile.TemporaryDirectory() as state_dir, \
                mock.patch.object(sdmp3_state, 'STATE_DIR', state_dir), \
                mock.patch.object(project, 'APP_SETTINGS', dict(project.APP_SETTINGS)):
            response = client.post('/api/settings', json={'theme': 'aurora-night'})
            self.assertEqual(response.status_code, 200)
            payload = response.get_json()
            self.assertEqual(payload['settings']['theme'], 'aurora-night')
            self.assertNotIn('custom_colors', payload['settings'])
            self.assertEqual(payload['tokens'],
                             sdmp3_themes.theme_tokens('aurora-night'))
            self.assertEqual(payload['swatches'],
                             sdmp3_themes.get_theme('aurora-night')['swatches'])

            restored = sdmp3_state.load_settings(
                sdmp3_themes.theme_ids(), sdmp3_themes.DEFAULT_THEME,
                project.font_ids(), project.DEFAULT_FONT,
                project.font_size_ids(), project.DEFAULT_FONT_SIZE)
            self.assertEqual(restored['theme'], 'aurora-night')

    def test_previous_dark_settings_migrate_to_strict_dark(self):
        with tempfile.TemporaryDirectory() as state_dir, \
                mock.patch.object(sdmp3_state, 'STATE_DIR', state_dir):
            sdmp3_state.save_settings({'theme': 'azurite', 'font': 'system'})
            loaded = sdmp3_state.load_settings(
                sdmp3_themes.theme_ids(), sdmp3_themes.DEFAULT_THEME,
                theme_aliases=sdmp3_themes.THEME_ALIASES)
            self.assertEqual(loaded['theme'], 'strict-dark')
            saved = sdmp3_state.load_settings(
                sdmp3_themes.theme_ids(), sdmp3_themes.DEFAULT_THEME)
            self.assertEqual(saved['theme'], 'strict-dark')
            sdmp3_state.save_settings({'theme': 'harbor-night', 'font': 'system'})
            migrated = sdmp3_state.load_settings(
                sdmp3_themes.theme_ids(), sdmp3_themes.DEFAULT_THEME,
                theme_aliases=sdmp3_themes.THEME_ALIASES)
            self.assertEqual(migrated['theme'], 'strict-dark')
            sdmp3_state.save_settings({'theme': 'crimson-night', 'font': 'system'})
            removed = sdmp3_state.load_settings(
                sdmp3_themes.theme_ids(), sdmp3_themes.DEFAULT_THEME,
                theme_aliases=sdmp3_themes.THEME_ALIASES)
            self.assertEqual(removed['theme'], 'strict-dark')
            sdmp3_state.save_settings({'theme': 'catppuccin-mocha', 'font': 'system'})
            cat = sdmp3_state.load_settings(
                sdmp3_themes.theme_ids(), sdmp3_themes.DEFAULT_THEME,
                theme_aliases=sdmp3_themes.THEME_ALIASES)
            self.assertEqual(cat['theme'], 'strict-dark')

    def test_legacy_custom_colors_and_retired_theme_are_removed(self):
        with tempfile.TemporaryDirectory() as state_dir, \
                mock.patch.object(sdmp3_state, 'STATE_DIR', state_dir):
            legacy = {
                'version': 2,
                'theme': 'clay-night',
                'custom_colors': {'bg': '#171717', 'accent': '#5A5A5A'},
            }
            with open(sdmp3_state.state_file(sdmp3_state.SETTINGS_FILE),
                      'w', encoding='utf-8') as handle:
                json.dump(legacy, handle)

            settings = sdmp3_state.load_settings(
                sdmp3_themes.theme_ids(), sdmp3_themes.DEFAULT_THEME,
                project.font_ids(), project.DEFAULT_FONT,
                project.font_size_ids(), project.DEFAULT_FONT_SIZE)
            self.assertEqual(settings['theme'], sdmp3_themes.DEFAULT_THEME)
            self.assertNotIn('custom_colors', settings)
            stored = sdmp3_state.load_json(
                sdmp3_state.state_file(sdmp3_state.SETTINGS_FILE), {})
            self.assertNotIn('custom_colors', stored)
            self.assertEqual(stored['version'], sdmp3_state.SETTINGS_VERSION)

    def test_custom_palette_input_and_preview_route_are_removed(self):
        client = project.app.test_client()
        with tempfile.TemporaryDirectory() as state_dir, \
                mock.patch.object(sdmp3_state, 'STATE_DIR', state_dir), \
                mock.patch.object(project, 'APP_SETTINGS', dict(project.APP_SETTINGS)):
            response = client.post('/api/settings', json={
                'theme': 'cloud-azure',
                'custom_colors': {'bg': '#000000', 'text': '#000000'},
            })
            self.assertEqual(response.status_code, 200)
            result = response.get_json()
            self.assertNotIn('custom_colors', result['settings'])
            self.assertEqual(result['tokens'],
                             sdmp3_themes.theme_tokens('cloud-azure'))
            self.assertEqual(
                client.post('/api/settings/theme-preview', json={}).status_code,
                404,
            )
            self.assertEqual(
                client.post('/api/settings', json={'theme': 'slate-sand'}).status_code,
                400,
            )

    def test_settings_page_renders_only_builtin_six_color_previews(self):
        with mock.patch.object(project, 'APP_SETTINGS', dict(project.APP_SETTINGS)):
            response = project.app.test_client().get('/')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('id="themeColorPreview"', html)
        self.assertIn('id="themePreviewName"', html)
        self.assertIn('data-swatches=', html)
        preview = html.split('<div id="themeColorPreview"', 1)[1].split('</div>', 1)[0]
        self.assertEqual(preview.count('theme-preview-chip'), 6)
        self.assertNotIn('customTheme', html)
        self.assertNotIn('value="custom"', html)
        self.assertNotIn('/api/settings/theme-preview', html)

    def test_about_panel_has_version_local_notice_and_profile_link(self):
        page = project.app.test_client().get('/').get_data(as_text=True)
        self.assertIn('id="settingsPaneAbout"', page)
        self.assertIn('class="about-version-value num">v', page)
        self.assertIn('إدارة الملفات والنسخ والإعدادات تتم محليًا', page)
        self.assertIn('تحويل النص إلى MP3 يحتاج اتصالًا بالإنترنت', page)
        self.assertIn('href="https://github.com/ilyas1435"', page)
        self.assertIn('aria-label="حساب GitHub لـ ilyas1435"', page)

    def test_settings_controls_keep_ids_and_have_svg_cues(self):
        page = project.app.test_client().get('/').get_data(as_text=True)
        for control_id in ('themeSelect', 'fontSelect', 'sizeSeg', 'jocStart',
                           'jocLimit', 'jocMode', 'jocTemplate', 'jocMp3Index',
                           'ttsVoice', 'ttsRate', 'ttsEngine',
                           'speechifyVoice', 'speechifyApiKey', 'assignDestFolders',
                           'assignDestList'):
            with self.subTest(control=control_id):
                self.assertIn('id="{}"'.format(control_id), page)
        self.assertIn('href="#ico-palette"', page)
        self.assertIn('href="#ico-text-size"', page)
        self.assertIn('href="#ico-voice"', page)
        self.assertIn('href="#ico-review"', page)
        symbols = set(re.findall(r'<symbol id="([^"]+)"', page))
        references = set(re.findall(r'<use href="#([^"]+)"', page))
        dynamic_references = {'ico-...', "' + id + '"}
        self.assertEqual(references - symbols - dynamic_references, set(),
                         'every static SVG cue resolves to a sprite symbol')


class PhotoBackgroundUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = project.app.test_client().get('/').get_data(as_text=True)
        cls.photo_script = cls.html.split(
            '// ---- local background photo -----------------------------------------', 1
        )[1].split('// Typography is two CSS variables', 1)[0]

    def test_settings_include_picker_preview_toggle_and_opacity(self):
        for control_id in (
                'photoBackgroundEnabled', 'photoBackgroundFile',
                'photoBackgroundPreview', 'removePhotoBackgroundBtn',
                'photoOverlayRange', 'photoOverlayValue',
                'surfaceAlphaRange', 'surfaceAlphaValue', 'photoBackgroundState'):
            with self.subTest(control=control_id):
                self.assertIn('id="{}"'.format(control_id), self.html)
        self.assertIn('accept="image/png,image/jpeg,image/webp"', self.html)
        self.assertIn('aria-live="polite"', self.html)
        self.assertIn('min="0" max="85" step="5" value="60"', self.html)

    def test_image_is_saved_restored_and_removed_locally_without_upload(self):
        for feature in (
                "store.put(value, PHOTO_DB_KEY)",
                "store.get(PHOTO_DB_KEY)",
                "store.delete(PHOTO_DB_KEY)",
                "photoDatabaseRequest('put', record)",
                "photoDatabaseRequest('get')",
                "photoDatabaseRequest('delete')",
                "async function initializePhotoBackground()",
                "sdmp3_photo_background_enabled",
                "sdmp3_photo_background_opacity"):
            with self.subTest(feature=feature):
                self.assertIn(feature, self.photo_script)
        self.assertNotIn('fetch(', self.photo_script)
        self.assertNotIn('/api/', self.photo_script)

    def test_surface_opacity_is_local_and_applies_to_every_surface(self):
        for feature in (
                "sdmp3_surface_alpha",
                "function applySurfaceAlpha()",
                "function setSurfaceAlpha(value)",
                "--surface-alpha",
                "applySurfaceAlpha();"):
            with self.subTest(feature=feature):
                self.assertIn(feature, self.photo_script)
        self.assertIn('id="surfaceAlphaRange" min="30" max="100" step="5"', self.html)
        self.assertIn('rgba(var(--card-rgb), var(--surface-alpha))', self.html)
        self.assertIn('rgba(var(--card-2-rgb), var(--surface-alpha))', self.html)
        self.assertIn('rgba(var(--field-rgb), var(--surface-alpha))', self.html)
        self.assertIn('rgba(var(--bar-rgb), var(--surface-alpha))', self.html)

    def test_unsupported_oversized_and_huge_images_show_clear_errors(self):
        self.assertIn('const PHOTO_MAX_BYTES = 8 * 1024 * 1024', self.photo_script)
        self.assertIn('const PHOTO_MAX_PIXELS = 48000000', self.photo_script)
        self.assertIn('const PHOTO_MAX_EDGE = 12000', self.photo_script)
        self.assertIn('نوع الصورة غير مدعوم', self.photo_script)
        self.assertIn('الصورة كبيرة جداً. الحد الأقصى 8 ميجابايت.', self.photo_script)
        self.assertIn('أبعاد الصورة كبيرة جداً', self.photo_script)

    def test_photo_is_a_tinted_page_background_and_preview_fits_mobile_width(self):
        self.assertIn('body { position:relative;', self.html)
        self.assertIn('body.photo-background-enabled::before', self.html)
        # A fixed layer still re-crops its cover image when Android hides the
        # URL bar. An absolute layer is sized to the document and scrolls with
        # it, so neither scrolling nor the URL bar can resize it.
        self.assertIn(
            'position:absolute; inset:0; z-index:-1; pointer-events:none; will-change:transform',
            self.html)
        self.assertNotIn('position:fixed; top:0; left:0; width:100vw', self.html)
        self.assertIn('linear-gradient(var(--photo-overlay), var(--photo-overlay))', self.html)
        self.assertIn('.photo-background-preview { display:block; width:100%;', self.html)
        self.assertIn('background-size:cover, cover', self.html)
        self.assertNotIn('background-attachment:fixed', self.html)

    def test_surface_rgb_tokens_follow_the_active_theme(self):
        tokens = sdmp3_themes.theme_tokens('coffee-blues')
        palette = next(d for d in sdmp3_themes._THEME_DEFS
                       if d['id'] == 'coffee-blues')
        self.assertEqual(tokens['--card-rgb'], sdmp3_themes.rgb_channels(palette['card']))
        self.assertEqual(tokens['--card-2-rgb'],
                         sdmp3_themes.rgb_channels(palette['card_2']))
        self.assertEqual(tokens['--field-rgb'],
                         sdmp3_themes.rgb_channels(palette['field']))
        self.assertEqual(tokens['--bar-rgb'], tokens['--card-rgb'])


class FaviconTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = project.app.test_client().get('/').get_data(as_text=True)

    def test_self_hosted_svg_favicon_is_versioned(self):
        version = project.get_app_version()
        self.assertIn(
            '<link rel="icon" type="image/svg+xml" href="/static/favicon.svg?v='
            + version + '">',
            self.html)
        icon = Path(project.app.static_folder) / 'favicon.svg'
        self.assertTrue(icon.is_file(), 'favicon.svg must live in the static folder')
        svg = icon.read_text(encoding='utf-8')
        ET.fromstring(svg)
        self.assertIn('viewBox="0 0 64 64"', svg)
        self.assertIn('#3d8e9c', svg)
        self.assertIn('#d0b49f', svg)
        self.assertNotIn('href="http', svg)


if __name__ == '__main__':
    unittest.main()
