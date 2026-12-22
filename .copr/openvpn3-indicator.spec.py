#!/usr/bin/env python3
# vim:ts=4:sts=4:sw=4:expandtab

#
# openvpn3-indicator - Simple GTK indicator GUI for OpenVPN3.
# Copyright (C) 2024 Grzegorz Gutowski <grzegorz.gutowski@uj.edu.pl>
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License,
# or any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
# See the GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.
# If not, see <https://www.gnu.org/licenses/>.
#

import argparse
import os
import pathlib
import re
import subprocess
import textwrap

parser = argparse.ArgumentParser()
parser.add_argument('--scriptdir', default=os.getcwd())
parser.add_argument('--outdir', default=os.getcwd())
args = parser.parse_args()
scriptdir=pathlib.Path(args.scriptdir).resolve()
outdir=pathlib.Path(args.outdir).resolve()
gitdir=scriptdir.parent



os.environ['TZ'] = 'UTC'
os.environ['LC_ALL'] = 'C'

# COPR may run as a different user from the one that checked out the sources.
# Limit the exception to this build, without changing the user's Git config.
os.environ['GIT_CONFIG_COUNT'] = '1'
os.environ['GIT_CONFIG_KEY_0'] = 'safe.directory'
os.environ['GIT_CONFIG_VALUE_0'] = str(gitdir)
VERSION = subprocess.check_output(['scripts/semver', '--devel'], cwd=gitdir, text=True).strip()
VERSION_SIMPLE = re.sub(r'[-]', r'.', VERSION)

icon_path = gitdir / 'share' / 'icons'
ICONS = [ str(p.relative_to(icon_path.parent)) for p in icon_path.glob('**/*.svg') if p.is_file() ]

# Older RPMs run xdg-mime uninstall in %preun, even on upgrade. Install
# under a new basename so that script cannot delete the replacement file.
MIME_DIR = '%{_datadir}/mime/packages'

schema_path = gitdir / 'share' / 'glib-2.0' / 'schemas'
SCHEMAS = [ str(p.relative_to(schema_path.parent.parent)) for p in schema_path.glob('**/*.gschema.xml') if p.is_file() ]

app_path = gitdir / 'share' / 'applications'
APPS = [ str(p.relative_to(app_path.parent)) for p in app_path.glob('**/*.desktop') if p.is_file() ]

man_path = gitdir / 'share' / 'man'
MANS = [ str(p.relative_to(man_path.parent)) for p in man_path.glob('**/*.[1-8]') if p.is_file() ]

NAME      = 'openvpn3-indicator'
RELEASE   = '1' #'1%{?dist}'
SUMMARY   = 'Simple GTK indicator GUI for OpenVPN3'
DESCRIPTION = '''
This project adds a simple GTK indicator application that can be used to control OpenVPN3 tunnels.
It is based on D-Bus interface provided by OpenVPN3 Linux client and does not require elevated privileges to use.
It should be considered as a temporary work-around until Network Manager implements support for OpenVPN 3, or OpenVPN provides a graphical interface for Linux users.
'''
# rpmlint accepts lines of up to 79 characters.
DESCRIPTION = textwrap.fill(DESCRIPTION.strip(), width=79)
# The source files say "either version 3 of the License, or any later version".
LICENSE   = 'AGPL-3.0-or-later'
URL       = 'https://github.com/OpenVPN/openvpn3-indicator'
BUILDARCH = 'noarch'
BUILDREQUIRES = ' '.join(sorted([
        'desktop-file-utils',
        'make',
        'python3',
        'sed',
        'zip',
    ]))
# desktop-file-utils and shared-mime-info own the file triggers that refresh
# the desktop and MIME databases. dconf stores the settings.
REQUIRES  = ' '.join(sorted([
        '(libayatana-appindicator-gtk3 or libappindicator-gtk3)',
        'dconf',
        'desktop-file-utils',
        'gobject-introspection',
        'gtk3',
        'openvpn3-client',
        'python3-dbus',
        'python3-gobject-base',
        'python3-secretstorage',
        'python3-setproctitle',
        'shared-mime-info',
    ]))
# Tray hosts belong to the desktop. The Plasma and Xfce panels already provide
# one. xfce4-statusnotifier-plugin was merged into xfce4-panel 4.16.
RECOMMENDS = ' '.join([
        '(gnome-shell-extension-appindicator if gnome-shell)',
    ])
# With neither indicator library installed, dnf would pick the legacy one.
SUGGESTS  = ' '.join([
        'libayatana-appindicator-gtk3',
    ])

SOURCES = [
    'src',
    'scripts',
    'Makefile',
    'LICENSE',
    'README.md',
    'share',
]
outdir.mkdir(parents=True, exist_ok=True)
SOURCECODE = outdir / f'openvpn3-indicator-{VERSION_SIMPLE}.tar.gz'
subprocess.run(['tar', '--create', '--auto-compress', '--file', SOURCECODE, '--transform', f'flags=r;s|^|openvpn3-indicator-{VERSION_SIMPLE}/|', '--directory', str(gitdir)] + SOURCES, check=True)

PREP = '\n'.join([
        '%setup -q'
    ])

BUILD = '\n'.join([
        f'make VERSION={VERSION} HARDCODE_PYTHON=/usr/bin/python3 all',
    ])

INSTALL = '\n'.join([
        f'make VERSION={VERSION} '+'DESTDIR=%{buildroot} BINDIR=%{_bindir} DATADIR=%{_datadir} HARDCODE_PYTHON=/usr/bin/python3 package',
        'mv %{buildroot}' + MIME_DIR + '/application-x-openvpn-profile.xml '
        '%{buildroot}' + MIME_DIR + '/%{name}.xml',
    ])

CHECK = '\n'.join([
        'desktop-file-validate %{buildroot}%{_datadir}/'+path for path in APPS
    ] + [
        'desktop-file-validate %{buildroot}%{_sysconfdir}/xdg/autostart/%{name}.desktop',
    ])

# RPM owns the files. The providers of the desktop caches run file triggers.
FILES = '\n'.join([
        '%license LICENSE',
        '%doc README.md',
        '%{_bindir}/%{name}',
        # An administrator can edit the entry, for example to turn autostart off.
        '%config(noreplace) %{_sysconfdir}/xdg/autostart/%{name}.desktop',
        MIME_DIR + '/%{name}.xml',
    ] + [
        '%{_datadir}/'+path for path in APPS + ICONS + SCHEMAS
    ] + [
        '%{_datadir}/'+path+'.gz' for path in MANS
    ])


changelog_run = subprocess.run(['git', '-C', str(gitdir), 'log', '-n', '1', '--format=format:* %cd %an <%ae>%n- %s', '--date=format-local:%a %b %d %Y'], capture_output=True, check=True)
# RPM expands macros in %changelog, so escape the text that comes from the commit.
changelog_header, changelog_entry = str(changelog_run.stdout, 'utf-8').replace('%', '%%').split('\n', 1)
CHANGELOG = f'{changelog_header} - {VERSION_SIMPLE}-{RELEASE}\n{changelog_entry}'.strip()

(outdir / 'openvpn3-indicator.spec').write_text(f'''
Name: {NAME}
Version: {VERSION_SIMPLE}
Release: {RELEASE}
Summary: {SUMMARY}
License: {LICENSE}
URL: {URL}
BuildArch: {BUILDARCH}
BuildRequires: {BUILDREQUIRES}
Requires: {REQUIRES}
Recommends: {RECOMMENDS}
Suggests: {SUGGESTS}
Source: {SOURCECODE.name}

%description

{DESCRIPTION}

%prep

{PREP}

%build

{BUILD}

%install

{INSTALL}

%check

{CHECK}

%files

{FILES}

%changelog

{CHANGELOG}

''')
