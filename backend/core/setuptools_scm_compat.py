"""Compatibility for the verified EL10 setuptools-scm 9.2.2 package."""

import re


def fix_setuptools_scm_compat(spec: str, package_name: str, version: str, rhel_version) -> str:
    if (re.sub(r'[-_.]+', '-', package_name.lower()) != 'setuptools-scm'
            or version != '9.2.2' or str(rhel_version) != '10'):
        return spec
    if not re.search(r'^Name:\s*python3-setuptools-scm\s*$', spec, re.MULTILINE):
        return spec

    fields = [
        ('Provides', 'python3-setuptools_scm', '= %{version}-%{release}'),
        ('Obsoletes', 'python3-setuptools_scm', '< %{version}-%{release}'),
        ('Provides', 'python3-setuptools_scm+toml', '= %{version}-%{release}'),
        ('Obsoletes', 'python3-setuptools_scm+toml', '< %{version}-%{release}'),
        ('Provides', 'python3dist(setuptools-scm[toml])', '= %{version}'),
        ('Provides', 'python%{python3_version}dist(setuptools-scm[toml])', '= %{version}'),
    ]
    missing = []
    for tag, name, value in fields:
        if not re.search(rf'^{tag}:\s*{re.escape(name)}(?:\s|$)', spec, re.MULTILINE):
            missing.append(f'{tag}: {name} {value}')
    if not missing:
        return spec
    return re.sub(r'^(Name:[^\n]*\n)', lambda m: m.group(1) + '\n'.join(missing) + '\n',
                  spec, count=1, flags=re.MULTILINE)
