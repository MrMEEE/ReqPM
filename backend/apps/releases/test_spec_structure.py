from django.test import SimpleTestCase

from backend.apps.releases.spec_structure import edit_spec_fields, spec_packages, update_dependency_headers


SPEC = '''Name: demo
Version: 1
Release: 1
Summary: Demo
# ReqPM:project-requires-begin
Requires: python3dist(managed)
# ReqPM:project-requires-end
Requires: python3dist(other) >= 1
%description
Description
%package -n demo-core
Version: 2
Summary: Core
Requires: %{name} = %{version}
%if 0%{?foo}
Requires: conditional
%endif
%description -n demo-core
Core
%files -n demo-core
/usr/bin/demo
'''


class SpecStructureTests(SimpleTestCase):
    def test_edit_literals_preserves_every_other_line(self):
        packages = spec_packages(SPEC)
        main, core = packages
        self.assertEqual(core['name'], 'demo-core')
        summary = next(field for field in core['fields'] if field['tag'] == 'Summary')
        version = next(field for field in core['fields'] if field['tag'] == 'Version')
        result = edit_spec_fields(SPEC, [
            {'line': summary['line'], 'value': 'New summary'},
            {'line': version['line'], 'value': '3'},
        ])
        self.assertEqual(result, SPEC.replace('Version: 2', 'Version: 3').replace(
            'Summary: Core', 'Summary: New summary'))
        self.assertFalse(next(field for field in main['fields'] if field['tag'] == 'Version')['editable'])

    def test_managed_conditional_and_macro_values_are_not_editable(self):
        fields = [field for package in spec_packages(SPEC) for field in package['fields']]
        for value in ('python3dist(managed)', '%{name} = %{version}', 'conditional'):
            field = next(field for field in fields if field['value'] == value)
            self.assertFalse(field['editable'])
            with self.assertRaises(ValueError):
                edit_spec_fields(SPEC, [{'line': field['line'], 'value': 'changed'}])

    def test_rejects_multiline_and_macro_injection(self):
        field = next(f for f in spec_packages(SPEC)[0]['fields'] if f['tag'] == 'Summary')
        for value in ('bad\n%build', '%{unsafe}', 'x # comment', 'continued\\', ''):
            with self.assertRaises(ValueError):
                edit_spec_fields(SPEC, [{'line': field['line'], 'value': value}])

    def test_suffix_names_and_continuations(self):
        packages = spec_packages('Name: demo\nSummary: first \\\n second\n%package core\nSummary: Core\n')
        self.assertEqual([package['name'] for package in packages], ['demo', 'demo-core'])
        self.assertFalse(packages[0]['fields'][1]['editable'])

    def test_add_remove_and_edit_preserves_managed_blocks_and_package_scope(self):
        main, core = spec_packages(SPEC)
        main_requires = next(f for f in main['fields'] if f['value'] == 'python3dist(other) >= 1')
        summary = next(f for f in core['fields'] if f['tag'] == 'Summary')
        result = edit_spec_fields(SPEC, [
            {'op': 'remove', 'line': main_requires['line']},
            {'line': summary['line'], 'value': 'New core'},
            {'op': 'add', 'package': main['id'], 'tag': 'Requires', 'value': 'main-dependency'},
            {'op': 'add', 'package': core['id'], 'tag': 'Requires', 'value': 'core-dependency'},
            {'op': 'add', 'package': core['id'], 'tag': 'Recommends', 'value': 'optional'},
        ])
        self.assertIn('Name: demo\nRequires: main-dependency\n', result)
        self.assertIn('%package -n demo-core\nRequires: core-dependency\nRecommends: optional\n', result)
        self.assertIn('# ReqPM:project-requires-begin\nRequires: python3dist(managed)\n', result)
        self.assertIn('Summary: New core\n', result)
        self.assertNotIn('python3dist(other)', result)

    def test_rejects_unsafe_additions_and_deletions(self):
        main, core = spec_packages(SPEC)
        protected = [f for p in (main, core) for f in p['fields'] if not f['editable']]
        for field in protected:
            with self.assertRaises(ValueError):
                edit_spec_fields(SPEC, [{'op': 'remove', 'line': field['line']}])
        for change in (
            {'op': 'add', 'package': -1, 'tag': 'Name', 'value': 'bad'},
            {'op': 'add', 'package': -1, 'tag': 'Summary', 'value': 'duplicate'},
            {'op': 'add', 'package': -1, 'tag': 'Version', 'value': '2'},
            {'op': 'add', 'package': core['id'], 'tag': 'BuildRequires', 'value': 'gcc'},
            {'op': 'add', 'package': 999, 'tag': 'Requires', 'value': 'x'},
            {'op': 'add', 'package': -1, 'tag': 'Requires', 'value': 'x\n%build'},
            {'op': 'add', 'package': -1, 'tag': 'Requires', 'value': '%{name}'},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                edit_spec_fields(SPEC, [change])

    def test_conditional_package_edits_stay_in_its_branch(self):
        spec = ('Name: demo\n%if 1\n%package core\nSummary: Core\n%else\n'
                'Requires: other-branch\n%endif\n%description\nDemo\n')
        core = spec_packages(spec)[1]
        self.assertEqual([field['value'] for field in core['fields']], ['Core'])
        self.assertTrue(core['fields'][0]['editable'])
        result = edit_spec_fields(spec, [
            {'op': 'add', 'package': core['id'], 'tag': 'Requires', 'value': 'core-dependency'},
            {'op': 'remove', 'line': core['fields'][0]['line']},
        ])
        self.assertEqual(result, spec.replace('%package core\nSummary: Core\n',
                                              '%package core\nRequires: core-dependency\n'))
        with self.assertRaises(ValueError):
            edit_spec_fields(spec, [{'op': 'remove', 'line': 5}])

    def test_crlf_and_multiple_additions(self):
        spec = 'Name: demo\r\nSummary: Demo\r\n%description\r\nText\r\n'
        result = edit_spec_fields(spec, [
            {'op': 'add', 'package': -1, 'tag': 'Requires', 'value': 'one'},
            {'op': 'add', 'package': -1, 'tag': 'requires', 'value': 'two'},
        ])
        self.assertEqual(result, spec.replace('Name: demo\r\n',
                                              'Name: demo\r\nRequires: one\r\nRequires: two\r\n'))

    def test_rejects_duplicate_edit_remove_and_duplicate_new_singletons(self):
        field = next(f for f in spec_packages(SPEC)[0]['fields'] if f['tag'] == 'Summary')
        with self.assertRaises(ValueError):
            edit_spec_fields(SPEC, [{'line': field['line'], 'value': 'new'},
                                    {'op': 'remove', 'line': field['line']}])
        with self.assertRaises(ValueError):
            edit_spec_fields(SPEC, [{'op': 'add', 'package': -1, 'tag': 'URL', 'value': 'a'},
                                    {'op': 'add', 'package': -1, 'tag': 'url', 'value': 'b'}])

    def test_dependency_headers_follow_the_source_and_everything_else_is_kept(self):
        saved = (
            '%global helper 2.5\nName: demo\nVersion: 24.6\nSummary: Edited\nRequires: old-main\n'
            '%if %{with_ui}\nBuildRequires: nodejs\n'
            '# ReqPM:project-buildrequires-begin\nBuildRequires: python3dist(built)\n'
            '# ReqPM:project-buildrequires-end\n%endif\n'
            '%description\nDemo\n'
            '%package core\nSummary: Core\nRequires: hand-added\n%description core\nCore\n'
            '%package extra\nRequires: only-in-saved\n%description extra\nExtra\n'
            '%install\nmake install FIXED=1\nRequires: not-a-header\n'
        )
        source = (
            '%global helper 1.0\nName: demo\nVersion: 0.1\nSummary: Demo\nRequires: new-main >= 2\n'
            '%if %{with_ui}\nBuildRequires: nodejs\nBuildRequires: npm\n'
            '# ReqPM:project-buildrequires-begin\n# ReqPM:project-buildrequires-end\n%endif\n'
            '%if 0%{?rhel} >= 10\n# Newer releases only\nBuildRequires: golang\n%endif\n'
            '%description\nDemo\n'
            '%package core\nSummary: Core\n# Undeclared import\nRequires(post): systemd\n%description core\nCore\n'
            '%package new\nRequires: only-in-source\n%description new\nNew\n'
            '%install\nmake install\n'
        )
        self.assertEqual(update_dependency_headers(saved, source), (
            '%global helper 2.5\nName: demo\nVersion: 24.6\nSummary: Edited\nRequires: new-main >= 2\n'
            '%if %{with_ui}\nBuildRequires: nodejs\nBuildRequires: npm\n'
            '# ReqPM:project-buildrequires-begin\nBuildRequires: python3dist(built)\n'
            '# ReqPM:project-buildrequires-end\n%endif\n'
            '%if 0%{?rhel} >= 10\n# Newer releases only\nBuildRequires: golang\n%endif\n'
            '%description\nDemo\n'
            '%package core\nSummary: Core\n# Undeclared import\nRequires(post): systemd\n%description core\nCore\n'
            '%package extra\nRequires: only-in-saved\n%description extra\nExtra\n'
            '%install\nmake install FIXED=1\nRequires: not-a-header\n'
        ))

    def test_dependency_next_to_another_changed_header_is_still_updated(self):
        saved = 'Name: demo\nSummary: Edited\nRequires: old\nURL: https://edited.example\n%description\nDemo\n'
        source = 'Name: demo\nSummary: Demo\nRequires: new\nURL: https://example\n%description\nDemo\n'
        self.assertEqual(
            update_dependency_headers(saved, source),
            'Name: demo\nSummary: Edited\nURL: https://edited.example\nRequires: new\n%description\nDemo\n',
        )
