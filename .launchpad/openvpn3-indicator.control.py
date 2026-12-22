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

DISTROS = ['jammy','noble','resolute','stonking']


os.environ['TZ'] = 'UTC'
os.environ['LC_ALL'] = 'C'

# The build may run as a different user from the one that checked out the sources.
# Limit the exception to this build, without changing the user's Git config.
os.environ['GIT_CONFIG_COUNT'] = '1'
os.environ['GIT_CONFIG_KEY_0'] = 'safe.directory'
os.environ['GIT_CONFIG_VALUE_0'] = str(gitdir)
VERSION = subprocess.check_output(['scripts/semver', '--devel'], cwd=gitdir, text=True).strip()

app_path = gitdir / 'share' / 'applications'
APPS = [ str(p.relative_to(app_path.parent)) for p in app_path.glob('**/*.desktop') if p.is_file() ]


for DISTRO in DISTROS:

    NAME      = 'openvpn3-indicator'
    MAINTAINER = 'Grzegorz Gutowski <grzegorz.gutowski@uj.edu.pl>'
    PRIORITY  = 'optional'
    SECTION   = 'net'
    RELEASE   = DISTRO
    SUMMARY   = 'Simple GTK indicator GUI for OpenVPN3'
    DESCRIPTION = '''This project adds a simple GTK indicator application that can be used to control OpenVPN3 tunnels.
It is based on D-Bus interface provided by OpenVPN3 Linux client and does not require elevated privileges to use.
It should be considered as a temporary work-around until Network Manager implements support for OpenVPN 3, or OpenVPN provides a graphical interface for Linux users.
'''
    # Every line starts with one space, and lintian accepts up to 80 characters.
    DESCRIPTION = textwrap.fill(DESCRIPTION.strip(), width=79, initial_indent=' ', subsequent_indent=' ')
    URL       = 'https://github.com/OpenVPN/openvpn3-indicator'
    COMPAT = '10'
    BUILDREQUIRES = [
            f'debhelper (>= {COMPAT})',
            'desktop-file-utils',
            'python3',
            'zip',
        ]
    # desktop-file-utils owns the trigger that refreshes the desktop database.
    # The GSettings backend stores the settings.
    REQUIRES  = [
            'openvpn3-client | openvpn3',
            'python3',
            'python3-dbus',
            'python3-gi',
            'python3-secretstorage',
            'python3-setproctitle',
            'gir1.2-ayatanaappindicator3-0.1',
            'gir1.2-gtk-3.0',
            'dconf-gsettings-backend | gsettings-backend',
            'desktop-file-utils',
            '${misc:Depends}',
        ]
    # One tray host is enough. apt installs the first alternative when none is
    # present, so the list starts with the two that do not pull in a desktop.
    RECOMMENDS = [
            ' | '.join([
                'ayatana-indicator-application',
                'xapp-sn-watcher',
                'gnome-shell-extension-appindicator',
                'plasma-workspace',
                'xfce4-panel',
                'lxqt-panel',
            ]),
        ]


    SOURCES = [
        'src',
        'scripts',
        'Makefile',
        'LICENSE',
        'README.md',
        'share',
    ]
    SOURCECODE = outdir / f'openvpn3-indicator_{VERSION}.orig.tar.gz'
    SOURCECODE.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(['tar', '--create', '--auto-compress', '--file', SOURCECODE, '--transform', f'flags=r;s|^|openvpn3-indicator-{VERSION}/|', '--directory', str(gitdir)] + SOURCES, check=True)

    NEWLINE='\n'

    changelog_run = subprocess.run(['git', '-C', str(gitdir), 'log', '-n', '1', '--format=format:'+NAME+' ('+VERSION+'-'+re.sub(r'%','%%',RELEASE)+') '+DISTRO+'; urgency=medium%n%n  * %s%n%n -- %an <%ae>  %cd', '--date=format-local:%a, %d %b %Y %H:%M:%S +0000'], capture_output=True, check=True)
    CHANGELOG = str(changelog_run.stdout, 'utf-8').strip()

    pkgdir = outdir / f'openvpn3-indicator-{VERSION}'

    debdir = pkgdir / 'debian'

    debdir.mkdir(parents=True, exist_ok=True)

    (debdir / 'control').write_text(
f'''Source: {NAME}
Maintainer: {MAINTAINER}
Priority: {PRIORITY}
Section: {SECTION}
Build-Depends: {", ".join(sorted(BUILDREQUIRES))}
Standards-Version: 4.0.0
Homepage: {URL}

Package: {NAME}
Architecture: all
Depends: {", ".join(sorted(REQUIRES))}
Recommends: {", ".join(sorted(RECOMMENDS))}
Description: {SUMMARY}
{DESCRIPTION}
''')
    (debdir / 'source').mkdir(parents=True, exist_ok=True)
    (debdir / 'source' / 'format').write_text(
f'''3.0 (quilt)
''')
    VALIDATE = NEWLINE.join(f'    desktop-file-validate debian/{NAME}/{path}' for path in
                            [f'usr/share/{path}' for path in APPS] + [f'etc/xdg/autostart/{NAME}.desktop'])
    # dh_installdocs also installs debian/copyright, which is a copy of LICENSE.
    (debdir / 'rules').write_text(re.sub(r'    ','\t',
f'''#!/usr/bin/make -f
.PHONY: clean build build-arch build-indep binary binary-arch binary-indep
clean:
    dh_clean build/ {NAME}

build: build-indep

build-arch:

build-indep:
    make VERSION={VERSION} HARDCODE_PYTHON=/usr/bin/python3 all

binary: binary-indep

binary-arch:

binary-indep:
    make VERSION={VERSION} DESTDIR=debian/{NAME} BINDIR=/usr/bin DATADIR=/usr/share HARDCODE_PYTHON=/usr/bin/python3 package
{VALIDATE}
    dh_installdocs README.md
    dh_installchangelogs
    dh_compress
    dh_installdeb
    dh_gencontrol
    dh_builddeb
'''))
    # Older PPA packages shipped the autostart entry as a plain file. Only
    # remove the exact old default to avoid a spurious dpkg conffile prompt.
    # Leave local edits, symlinks and existing conffiles to dpkg.
    (debdir / 'preinst').write_text(
f'''#!/bin/sh
set -e

AUTOSTART=/etc/xdg/autostart/{NAME}.desktop
# Installed desktop file from the 1.0.1 PPA, before TryExec was added.
LEGACY_SHA256=b4d3fdac61305a043c5a6c70aa63bcae315cfbbe113b46b78e23830cb54477c4
if [ "$1" = upgrade ] && [ -f "$AUTOSTART" ] && [ ! -L "$AUTOSTART" ]; then
    conffiles=$(dpkg-query -W -f='${{Conffiles}}' {NAME})
    if ! echo "$conffiles" | grep -Fq " $AUTOSTART " &&
       echo "$LEGACY_SHA256  $AUTOSTART" | sha256sum --check --status; then
        rm -f "$AUTOSTART"
    fi
fi

#DEBHELPER#
''')
    (debdir / 'changelog').write_text(
f'''{CHANGELOG}
''')
    (debdir / 'compat').write_text(
f'''{COMPAT}
''')
    (debdir / 'copyright').write_text( (gitdir / 'LICENSE').read_text() )

    subprocess.run(['dpkg-buildpackage', '-us', '-uc', '-ui', '-S'], cwd=pkgdir, check=True)
