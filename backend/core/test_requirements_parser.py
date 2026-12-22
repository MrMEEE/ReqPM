from django.test import SimpleTestCase

from backend.core.requirements_parser import RequirementsParseError, RequirementsParser


class RequirementsParserTests(SimpleTestCase):
    def test_git_url_ref_and_extras_are_preserved(self):
        requirement = RequirementsParser().parse_requirement(
            'django-ansible-base[feature-flags,jwt-consumer] @ '
            'git+https://github.com/ansible/django-ansible-base@devel#subdirectory=pkg'
        )
        self.assertEqual(requirement.name, 'django-ansible-base')
        self.assertEqual(requirement.extras, ['feature-flags', 'jwt-consumer'])
        self.assertEqual(
            requirement.source_url,
            'git+https://github.com/ansible/django-ansible-base@devel#subdirectory=pkg',
        )

    def test_inline_comments_do_not_remove_url_fragments(self):
        requirement = RequirementsParser().parse_requirement(
            'demo @ git+https://example.com/demo.git@devel#subdirectory=src  # from git'
        )
        self.assertTrue(requirement.source_url.endswith('#subdirectory=src'))

    def test_invalid_direct_reference_does_not_become_a_pypi_requirement(self):
        self.assertIsNone(RequirementsParser().parse_requirement('demo @'))
        with self.assertRaises(RequirementsParseError):
            RequirementsParser().parse_string('demo==1.0\ndemo @')

    def test_version_specifiers_keep_their_original_order(self):
        requirement = RequirementsParser().parse_requirement('demo>=1.0,<2.0')
        self.assertEqual(requirement.specs, [('>=', '1.0'), ('<', '2.0')])
